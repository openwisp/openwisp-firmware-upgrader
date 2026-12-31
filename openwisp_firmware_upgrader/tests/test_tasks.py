from datetime import datetime, timedelta
from datetime import timezone as datetime_timezone
from unittest import mock

from celery.exceptions import Retry, SoftTimeLimitExceeded
from django.db import DatabaseError, transaction
from django.test import TransactionTestCase
from django.utils import timezone
from redis.exceptions import ConnectionError as RedisConnectionError

from openwisp_utils.tests import capture_any_output

from .. import settings as app_settings
from .. import tasks
from ..exceptions import RecoverableFailure
from ..swapper import load_model
from ..utils import UpgradeProgress
from ..websockets import BatchUpgradeProgressPublisher, UpgradeProgressPublisher
from .base import TestUpgraderMixin, time_travel

BatchUpgradeOperation = load_model("BatchUpgradeOperation")
UpgradeOperation = load_model("UpgradeOperation")


class TestTasks(TestUpgraderMixin, TransactionTestCase):
    _mock_upgrade = "openwisp_firmware_upgrader.upgraders.openwrt.OpenWrt.upgrade"
    _mock_connect = "openwisp_controller.connection.models.DeviceConnection.connect"

    @mock.patch("openwisp_firmware_upgrader.tasks.logger.warning")
    @mock.patch.object(UpgradeOperation, "upgrade", side_effect=SoftTimeLimitExceeded())
    def test_upgrade_firmware_timeout(self, mocked_upgrade, mocked_warning):
        with mock.patch.object(tasks.upgrade_firmware, "apply_async"):
            device_fw = self._create_device_firmware(upgrade=True)
        self.assertEqual(UpgradeOperation.objects.count(), 1)
        operation = device_fw.image.upgradeoperation_set.get()
        timed_out_at = timezone.now() + timedelta(hours=1)
        with time_travel(timed_out_at):
            tasks.upgrade_firmware.run(operation.pk)
        operation.refresh_from_db()
        self.assertEqual(operation.status, "failed")
        self.assertIn("Operation timed out.", operation.log)
        self.assertEqual(operation.modified, timed_out_at)
        mocked_warning.assert_called_once_with(
            "SoftTimeLimitExceeded raised in upgrade_firmware task"
        )

    @mock.patch(_mock_upgrade, return_value=True)
    @mock.patch(
        "openwisp_firmware_upgrader.base.models.AbstractDeviceFirmware.create_upgrade_operation",
        side_effect=SoftTimeLimitExceeded(),
    )
    @capture_any_output()
    def test_batch_upgrade_timeout(self, *args):
        with mock.patch(self._mock_connect, return_value=True):
            env = self._create_upgrade_env()
            batch = BatchUpgradeOperation.objects.create(build=env["build2"])
            tasks.batch_upgrade_operation.delay(batch_id=batch.pk, firmwareless=False)
            self.assertEqual(BatchUpgradeOperation.objects.count(), 1)
            batch = BatchUpgradeOperation.objects.first()
            self.assertEqual(batch.status, "failed")

    @mock.patch(_mock_upgrade, return_value=True)
    @mock.patch("logging.Logger.warning")
    def test_upgrade_firmware_resilience(self, mocked_logger, *args):
        with mock.patch(self._mock_connect, return_value=True):
            upgrade_op_id = UpgradeOperation().id
            tasks.upgrade_firmware.run(upgrade_op_id)
            mocked_logger.assert_called_with(
                f"The UpgradeOperation object with id {upgrade_op_id} has been deleted"
            )

    @mock.patch(_mock_upgrade, return_value=True)
    def test_upgrade_skips_nonrunning_operation(self, mocked_upgrade):
        device_fw = self._create_device_firmware()
        op = UpgradeOperation.objects.create(
            device=device_fw.device, image=device_fw.image, status="cancelled"
        )
        with mock.patch(self._mock_connect, return_value=True):
            tasks.upgrade_firmware.run(op.pk)
        mocked_upgrade.assert_not_called()
        op.refresh_from_db()
        self.assertEqual(op.status, "cancelled")

    @mock.patch(_mock_upgrade, return_value=True)
    def test_cancellation_before_upgrade_dispatch(self, mocked_upgrade):
        device_fw = self._create_device_firmware()
        op = UpgradeOperation.objects.create(
            device=device_fw.device, image=device_fw.image, status="in-progress"
        )
        real_refresh = UpgradeOperation.refresh_from_db

        def cancel_then_refresh(self, *args, **kwargs):
            type(self).objects.filter(pk=self.pk).update(status="cancelled")
            return real_refresh(self, *args, **kwargs)

        with mock.patch(self._mock_connect, return_value=True), mock.patch.object(
            UpgradeOperation,
            "refresh_from_db",
            autospec=True,
            side_effect=cancel_then_refresh,
        ):
            tasks.upgrade_firmware.run(op.pk)
        mocked_upgrade.assert_not_called()
        op.refresh_from_db()
        self.assertEqual(op.status, "cancelled")

    @mock.patch(_mock_upgrade, return_value=True)
    def test_timeout_preserves_cancellation(self, mocked_upgrade):
        device_fw = self._create_device_firmware()
        op = UpgradeOperation.objects.create(
            device=device_fw.device, image=device_fw.image, status="in-progress"
        )

        def cancel_then_timeout(self, *args, **kwargs):
            type(self).objects.filter(pk=self.pk).update(status="cancelled")
            raise SoftTimeLimitExceeded()

        with mock.patch(self._mock_connect, return_value=True), mock.patch.object(
            UpgradeOperation, "upgrade", autospec=True, side_effect=cancel_then_timeout
        ):
            tasks.upgrade_firmware.run(op.pk)
        op.refresh_from_db()
        self.assertEqual(op.status, "cancelled")

    @mock.patch(_mock_upgrade, return_value=True)
    def test_deletion_before_upgrade_dispatch(self, mocked_upgrade):
        device_fw = self._create_device_firmware()
        op = UpgradeOperation.objects.create(
            device=device_fw.device, image=device_fw.image, status="in-progress"
        )
        real_refresh = UpgradeOperation.refresh_from_db

        def delete_then_refresh(self, *args, **kwargs):
            type(self).objects.filter(pk=self.pk).delete()
            return real_refresh(self, *args, **kwargs)

        with mock.patch(self._mock_connect, return_value=True), mock.patch.object(
            UpgradeOperation,
            "refresh_from_db",
            autospec=True,
            side_effect=delete_then_refresh,
        ):
            tasks.upgrade_firmware.run(op.pk)
        mocked_upgrade.assert_not_called()

    @mock.patch(_mock_upgrade, return_value=True)
    @mock.patch("logging.Logger.warning")
    def test_batch_upgrade_operation_resilience(self, mocked_logger, *args):
        with mock.patch(self._mock_connect, return_value=True):
            batch_id = BatchUpgradeOperation().id
            tasks.batch_upgrade_operation.run(batch_id=batch_id, firmwareless=False)
            mocked_logger.assert_called_with(
                f"The BatchUpgradeOperation object with id {batch_id} has been deleted"
            )

    def _create_pending_op(
        self, device_fw=None, retry_count=1, next_retry_at=None, is_persistent=True
    ):
        return super()._create_pending_op(
            device_fw=device_fw,
            is_persistent=is_persistent,
            retry_count=retry_count,
            next_retry_at=next_retry_at or timezone.now() - timedelta(minutes=1),
        )

    @mock.patch("openwisp_firmware_upgrader.tasks.retry_pending_upgrade.apply_async")
    def test_check_skips_when_nothing_due(self, mocked_dispatch):
        # one op exists but its retry time is in the future
        self._create_pending_op(next_retry_at=timezone.now() + timedelta(hours=1))
        tasks.check_pending_upgrades.run()
        mocked_dispatch.assert_not_called()

    @mock.patch("openwisp_firmware_upgrader.tasks.retry_pending_upgrade.apply_async")
    def test_check_dispatches_due_operations(self, mocked_dispatch):
        device_fw = self._create_device_firmware()
        due = self._create_pending_op(
            device_fw=device_fw,
            next_retry_at=timezone.now() - timedelta(minutes=5),
        )
        self._create_pending_op(
            device_fw=device_fw,
            next_retry_at=timezone.now() + timedelta(hours=1),
        )
        tasks.check_pending_upgrades.run()
        self.assertEqual(mocked_dispatch.call_count, 1)
        dispatched_args = mocked_dispatch.call_args.kwargs
        self.assertEqual(dispatched_args["args"], [due.pk])
        countdown = dispatched_args["countdown"]
        self.assertGreaterEqual(countdown, 0)
        self.assertLessEqual(
            countdown, app_settings.PERSISTENT_RETRY_OPTIONS["dispatch_jitter"]
        )

    @mock.patch("openwisp_firmware_upgrader.tasks.retry_pending_upgrade.apply_async")
    def test_check_reschedules_dispatched_operations(self, mocked_dispatch):
        op = self._create_pending_op(
            next_retry_at=timezone.now() - timedelta(minutes=5)
        )
        tasks.check_pending_upgrades.run()
        op.refresh_from_db()
        self.assertGreater(op.next_retry_at, timezone.now())
        tasks.check_pending_upgrades.run()
        self.assertEqual(mocked_dispatch.call_count, 1)

    @mock.patch("openwisp_firmware_upgrader.tasks.upgrade_firmware.apply_async")
    def test_retry_happy_path(self, mocked_upgrade):
        op = self._create_pending_op(retry_count=2)
        tasks.retry_pending_upgrade.run(op.pk)
        op.refresh_from_db()
        self.assertEqual(op.status, "in-progress")
        self.assertIsNone(op.next_retry_at)
        self.assertIn("Persistent retry #2 starting", op.log)
        mocked_upgrade.assert_called_once_with(
            (op.pk,),
            expires=app_settings.PERSISTENT_RETRY_OPTIONS["claim_timeout"],
        )

    @mock.patch(
        "openwisp_firmware_upgrader.tasks.upgrade_firmware.apply_async",
        side_effect=RuntimeError("broker down"),
    )
    def test_retry_reverts_on_dispatch_failure(self, mocked_upgrade):
        op = self._create_pending_op()
        with self.assertRaises(RuntimeError):
            tasks.retry_pending_upgrade.run(op.pk)
        op.refresh_from_db()
        self.assertEqual(op.status, "pending")
        self.assertIsNotNone(op.next_retry_at)

    @mock.patch(
        "openwisp_firmware_upgrader.tasks.upgrade_firmware.apply_async",
        side_effect=SystemExit("worker terminated"),
    )
    def test_retry_crash_releases_claim(self, mocked_upgrade):
        now = timezone.now()
        with time_travel(now):
            op = self._create_pending_op()
            with self.assertRaises(SystemExit):
                tasks.retry_pending_upgrade.run(op.pk)
        op.refresh_from_db()
        self.assertEqual(op.status, "pending")
        self.assertIsNotNone(op.next_retry_at)
        self.assertLessEqual(op.next_retry_at, now)

    @mock.patch("openwisp_firmware_upgrader.tasks.retry_pending_upgrade.apply_async")
    def test_check_recovers_stale_claim(self, mocked_dispatch):
        options = app_settings.PERSISTENT_RETRY_OPTIONS
        now = timezone.now()
        op = self._create_pending_op()
        UpgradeOperation.objects.filter(pk=op.pk).update(
            status="in-progress",
            next_retry_at=None,
            claimed_at=now - timedelta(seconds=options["claim_timeout"] + 1),
        )
        with time_travel(now):
            tasks.check_pending_upgrades.run()
        op.refresh_from_db()
        self.assertEqual(op.status, "pending")
        self.assertIsNone(op.claimed_at)
        self.assertGreater(op.next_retry_at, now)
        mocked_dispatch.assert_not_called()
        with time_travel(now + timedelta(seconds=options["base_delay"] + 1)):
            tasks.check_pending_upgrades.run()
        mocked_dispatch.assert_called_once()

    @mock.patch("openwisp_firmware_upgrader.tasks.retry_pending_upgrade.apply_async")
    def test_check_leaves_post_flash_claim(self, mocked_dispatch):
        options = app_settings.PERSISTENT_RETRY_OPTIONS
        now = timezone.now()
        stale = now - timedelta(seconds=options["claim_timeout"] + 1)
        op = self._create_pending_op()
        UpgradeOperation.objects.filter(pk=op.pk).update(
            status="in-progress",
            next_retry_at=None,
            claimed_at=stale,
            progress=UpgradeProgress.REFLASHING,
        )
        with time_travel(now):
            tasks.check_pending_upgrades.run()
        op.refresh_from_db()
        self.assertEqual(op.status, "in-progress")
        self.assertEqual(op.claimed_at, stale)
        self.assertIsNone(op.next_retry_at)
        mocked_dispatch.assert_not_called()

    @mock.patch("openwisp_firmware_upgrader.tasks.retry_pending_upgrade.apply_async")
    def test_check_keeps_fresh_claim(self, mocked_dispatch):
        now = timezone.now()
        op = self._create_pending_op()
        UpgradeOperation.objects.filter(pk=op.pk).update(
            status="in-progress", next_retry_at=None, claimed_at=now
        )
        tasks.check_pending_upgrades.run()
        op.refresh_from_db()
        self.assertEqual(op.status, "in-progress")
        mocked_dispatch.assert_not_called()

    @mock.patch("openwisp_firmware_upgrader.tasks.retry_pending_upgrade.apply_async")
    def test_check_ignores_unclaimed_operations(self, mocked_dispatch):
        now = timezone.now()
        timeout = app_settings.PERSISTENT_RETRY_OPTIONS["claim_timeout"]
        op = self._create_pending_op()
        UpgradeOperation.objects.filter(pk=op.pk).update(
            status="in-progress", next_retry_at=None, claimed_at=None
        )
        with time_travel(now + timedelta(seconds=timeout + 1)):
            tasks.check_pending_upgrades.run()
        op.refresh_from_db()
        self.assertEqual(op.status, "in-progress")
        mocked_dispatch.assert_not_called()

    @mock.patch("openwisp_firmware_upgrader.tasks.upgrade_firmware.apply_async")
    def test_retry_raced_out(self, mocked_upgrade):
        op = self._create_pending_op()
        # simulate another worker (or admin cancellation) already flipping the status
        UpgradeOperation.objects.filter(pk=op.pk).update(status="in-progress")
        tasks.retry_pending_upgrade.run(op.pk)
        mocked_upgrade.assert_not_called()
        op.refresh_from_db()
        self.assertEqual(op.status, "in-progress")
        self.assertNotIn("Persistent retry", op.log or "")

    @mock.patch("openwisp_firmware_upgrader.tasks.upgrade_firmware.apply_async")
    def test_retry_skips_stale_attempt(self, mocked_upgrade):
        now = timezone.now()
        with time_travel(now):
            op = self._create_pending_op(retry_count=1)
            stale_retry_count = op.retry_count
            future_retry = now + timedelta(hours=1)
            UpgradeOperation.objects.filter(pk=op.pk).update(
                status="pending",
                retry_count=stale_retry_count + 1,
                next_retry_at=future_retry,
            )
            tasks.retry_pending_upgrade.run(
                op.pk, expected_retry_count=stale_retry_count
            )
        op.refresh_from_db()
        self.assertEqual(op.status, "pending")
        self.assertEqual(op.retry_count, stale_retry_count + 1)
        self.assertEqual(op.next_retry_at, future_retry)
        mocked_upgrade.assert_not_called()

    @mock.patch("openwisp_firmware_upgrader.tasks.upgrade_firmware.apply_async")
    def test_retry_aborts_deactivated_device(self, mocked_upgrade):
        op = self._create_pending_op()
        with mock.patch(
            "openwisp_controller.config.base.device.AbstractDevice.is_deactivated",
            return_value=True,
        ):
            tasks.retry_pending_upgrade.run(op.pk)
        op.refresh_from_db()
        self.assertEqual(op.status, "aborted")
        self.assertIn("Device has been deactivated", op.log)
        mocked_upgrade.assert_not_called()

    @mock.patch("openwisp_firmware_upgrader.tasks.upgrade_firmware.apply_async")
    def test_deactivation_preserves_cancellation(self, mocked_upgrade):
        op = self._create_pending_op()

        def cancel_then_deactivated(*args):
            UpgradeOperation.objects.filter(pk=op.pk).update(status="cancelled")
            return True

        with mock.patch(
            "openwisp_controller.config.base.device.AbstractDevice.is_deactivated",
            side_effect=cancel_then_deactivated,
        ):
            tasks.retry_pending_upgrade.run(op.pk)
        op.refresh_from_db()
        self.assertEqual(op.status, "cancelled")
        mocked_upgrade.assert_not_called()

    @mock.patch("openwisp_firmware_upgrader.tasks.upgrade_firmware.apply_async")
    def test_cancellation_before_retry_dispatch(self, mocked_upgrade):
        op = self._create_pending_op()

        def cancel_then_active(*args):
            UpgradeOperation.objects.filter(pk=op.pk).update(status="cancelled")
            return False

        with mock.patch(
            "openwisp_controller.config.base.device.AbstractDevice.is_deactivated",
            side_effect=cancel_then_active,
        ):
            tasks.retry_pending_upgrade.run(op.pk)
        op.refresh_from_db()
        self.assertEqual(op.status, "cancelled")
        mocked_upgrade.assert_not_called()

    @mock.patch("openwisp_firmware_upgrader.tasks.upgrade_firmware.apply_async")
    @mock.patch("openwisp_firmware_upgrader.base.models.logger.warning")
    def test_retry_handles_deleted_operation(self, mocked_logger, mocked_upgrade):
        op = self._create_pending_op()
        mocked_qs = mock.MagicMock()
        mocked_qs.get.side_effect = UpgradeOperation.DoesNotExist
        with mock.patch.object(
            UpgradeOperation.objects, "select_related", return_value=mocked_qs
        ):
            tasks.retry_pending_upgrade.run(op.pk)
        mocked_logger.assert_called_with(
            f"The UpgradeOperation object with id {op.pk} has been deleted"
        )
        mocked_upgrade.assert_not_called()

    def _create_scheduled_batch(self, build, when=None, firmwareless=False):
        if when is None:
            when = timezone.now() - timedelta(minutes=1)
        return super()._create_scheduled_batch(
            build=build,
            scheduled_at=when,
            firmwareless=firmwareless,
            initiated_by=self._get_admin(),
        )

    @mock.patch("openwisp_firmware_upgrader.tasks.batch_upgrade_operation.delay")
    def test_execute_dispatches_due_batch(self, mocked_dispatch):
        env = self._create_upgrade_env()
        batch = self._create_scheduled_batch(env["build2"], firmwareless=True)
        tasks.execute_scheduled_upgrades.run()
        batch.refresh_from_db()
        self.assertEqual(batch.status, "in-progress")
        mocked_dispatch.assert_called_once_with(batch.pk, True)

    @mock.patch("openwisp_firmware_upgrader.tasks.batch_upgrade_operation.delay")
    def test_execute_skips_future_batch(self, mocked_dispatch):
        env = self._create_upgrade_env()
        batch = self._create_scheduled_batch(
            env["build2"], when=timezone.now() + timedelta(hours=1)
        )
        tasks.execute_scheduled_upgrades.run()
        batch.refresh_from_db()
        self.assertEqual(batch.status, "scheduled")
        mocked_dispatch.assert_not_called()

    @mock.patch("openwisp_firmware_upgrader.tasks.batch_upgrade_operation.delay")
    def test_execute_does_not_relaunch(self, mocked_dispatch):
        env = self._create_upgrade_env()
        self._create_scheduled_batch(env["build2"])
        tasks.execute_scheduled_upgrades.run()
        tasks.execute_scheduled_upgrades.run()
        self.assertEqual(mocked_dispatch.call_count, 1)

    @mock.patch("openwisp_firmware_upgrader.tasks.batch_upgrade_operation.delay")
    def test_execute_fails_without_eligible_devices(self, mocked_dispatch):
        batch = self._create_scheduled_batch(self._create_build())
        tasks.execute_scheduled_upgrades.run()
        batch.refresh_from_db()
        self.assertEqual(batch.status, "failed")
        mocked_dispatch.assert_not_called()

    @mock.patch("openwisp_firmware_upgrader.tasks.batch_upgrade_operation.delay")
    def test_execute_passes_stored_firmwareless(self, mocked_dispatch):
        env = self._create_upgrade_env()
        batch = self._create_scheduled_batch(env["build2"], firmwareless=False)
        tasks.execute_scheduled_upgrades.run()
        mocked_dispatch.assert_called_once_with(batch.pk, False)

    def test_retry_lifecycle(self):
        """Retry an offline persistent upgrade until it succeeds after recovery."""
        # offline op pends, the Beat scan retries it only once due, it pends
        # again with a later next_retry_at, then succeeds once reachable
        device_fw = self._create_device_firmware()
        op = UpgradeOperation.objects.create(
            device=device_fw.device,
            image=device_fw.image,
            status="in-progress",
            is_persistent=True,
        )
        start = timezone.now()
        with time_travel(start):
            op._recoverable_failure_handler(
                recoverable=False, error=RecoverableFailure("device offline")
            )
            op.save()
        op.refresh_from_db()
        self.assertEqual(op.status, "pending")
        self.assertEqual(op.retry_count, 1)
        self.assertGreater(op.next_retry_at, start)
        first_due = op.next_retry_at

        with time_travel(start), mock.patch(
            "openwisp_firmware_upgrader.tasks.retry_pending_upgrade.apply_async"
        ) as dispatch:
            tasks.check_pending_upgrades.run()
            dispatch.assert_not_called()

        def fail_again(args, **kwargs):
            offline = UpgradeOperation.objects.get(pk=args[0])
            offline._recoverable_failure_handler(
                recoverable=False, error=RecoverableFailure("device offline")
            )
            offline.save()

        with time_travel(first_due + timedelta(seconds=1)), mock.patch(
            "openwisp_firmware_upgrader.tasks.upgrade_firmware.apply_async",
            side_effect=fail_again,
        ):
            tasks.check_pending_upgrades.run()
        op.refresh_from_db()
        self.assertEqual(op.status, "pending")
        self.assertEqual(op.retry_count, 2)
        self.assertGreater(op.next_retry_at, first_due)

        def succeed(args, **kwargs):
            online = UpgradeOperation.objects.get(pk=args[0])
            online.status = "success"
            online.save()

        with time_travel(op.next_retry_at + timedelta(seconds=1)), mock.patch(
            "openwisp_firmware_upgrader.tasks.upgrade_firmware.apply_async",
            side_effect=succeed,
        ):
            tasks.check_pending_upgrades.run()
        op.refresh_from_db()
        self.assertEqual(op.status, "success")

    @mock.patch("openwisp_firmware_upgrader.tasks.logger.warning")
    @mock.patch.object(tasks.upgrade_firmware, "retry", side_effect=Retry())
    @timezone.override("Asia/Tokyo")
    def test_upgrade_attempt_timestamps(self, *args):
        device_fw = self._create_device_firmware()
        now = datetime(2026, 12, 30, 14, 25, tzinfo=datetime_timezone.utc)
        for outcome in ("success", "retry", "timeout", "cancelled", "pending", "error"):
            with self.subTest(outcome=outcome):
                op = self._create_upgrade_operation(
                    device_fw=device_fw,
                    status="in-progress",
                )

                def upgrade(operation, **kwargs):
                    timezone.now.return_value = now + timedelta(minutes=7)
                    if outcome == "retry":
                        raise RecoverableFailure("offline")
                    if outcome == "timeout":
                        raise SoftTimeLimitExceeded()
                    if outcome == "error":
                        raise RuntimeError("unexpected error")
                    operation.status = outcome
                    operation.save(update_fields=["status"])

                with time_travel(now), mock.patch.object(
                    UpgradeOperation, "upgrade", autospec=True, side_effect=upgrade
                ):
                    if outcome == "retry":
                        with self.assertRaises(Retry):
                            tasks.upgrade_firmware.run(op.pk)
                    elif outcome == "error":
                        with self.assertRaisesMessage(RuntimeError, "unexpected error"):
                            tasks.upgrade_firmware.run(op.pk)
                    else:
                        tasks.upgrade_firmware.run(op.pk)
                op.refresh_from_db()
                end = "succeeded" if outcome == "success" else "ended"
                self.assertIn("Attempt started at 2026-12-30 14:25:00 UTC.", op.log)
                self.assertIn(f"Attempt {end} at 2026-12-30 14:32:00 UTC.", op.log)
                op.delete()

    def test_timestamp_write_failure_preserves_retry(self):
        op = self._create_upgrade_operation(status="in-progress")
        with mock.patch.object(
            UpgradeOperation,
            "log_attempt",
            side_effect=[True, DatabaseError("database unavailable")],
        ), mock.patch.object(
            UpgradeOperation, "upgrade", side_effect=RecoverableFailure("offline")
        ), mock.patch.object(
            tasks.upgrade_firmware, "retry", side_effect=Retry()
        ) as retry, mock.patch(
            "openwisp_firmware_upgrader.tasks.logger.exception"
        ) as logged:
            with self.assertRaises(Retry):
                tasks.upgrade_firmware.run(op.pk)
        retry.assert_called_once()
        logged.assert_called_once()

    def test_completion_timestamp_sent_to_live_admin(self):
        op = self._create_upgrade_operation(status="in-progress")

        def finish(operation, **kwargs):
            operation.status = "success"
            operation._commit_result()

        with mock.patch.object(
            UpgradeOperation, "upgrade", autospec=True, side_effect=finish
        ), mock.patch.object(
            UpgradeProgressPublisher, "publish_operation_update"
        ) as publish:
            tasks.upgrade_firmware.run(op.pk)
        op.refresh_from_db()
        self.assertIn("Attempt succeeded at", op.log)
        self.assertIn("Attempt succeeded at", publish.call_args.args[0]["log"])

    def test_attempt_timestamp_sent_after_commit(self):
        device_fw = self._create_device_firmware()
        batch = self._create_batch_upgrade_operation(build=device_fw.image.build)
        for commit in (True, False):
            with self.subTest(commit=commit):
                op = self._create_upgrade_operation(
                    device_fw=device_fw, status="in-progress", batch=batch
                )
                with mock.patch.object(
                    UpgradeProgressPublisher, "publish_operation_update"
                ) as publish, mock.patch.object(
                    BatchUpgradeProgressPublisher, "publish_operation_progress"
                ) as batch_progress, mock.patch.object(
                    BatchUpgradeProgressPublisher, "update_batch_status"
                ) as batch_status:
                    with transaction.atomic():
                        op.log_attempt(start=True)
                        publish.assert_not_called()
                        if not commit:
                            transaction.set_rollback(True)
                    op.refresh_from_db()
                    if commit:
                        publish.assert_called_once()
                        self.assertIn(
                            "Attempt started at", publish.call_args.args[0]["log"]
                        )
                    else:
                        publish.assert_not_called()
                        self.assertNotIn("Attempt started at", op.log)
                    batch_progress.assert_not_called()
                    batch_status.assert_not_called()
                op.delete()

    def test_notification_exception_preserves_retry(self):
        op = self._create_upgrade_operation(status="in-progress")
        with mock.patch.object(
            UpgradeOperation,
            "_emit_log_updated",
            side_effect=RedisConnectionError("redis unavailable"),
        ) as notify, mock.patch.object(
            UpgradeOperation, "upgrade", side_effect=RecoverableFailure("offline")
        ), mock.patch.object(
            tasks.upgrade_firmware, "retry", side_effect=Retry()
        ) as retry, mock.patch(
            "django.db.backends.base.base.logger.error"
        ) as logged:
            with self.assertRaises(Retry):
                tasks.upgrade_firmware.run(op.pk)
        self.assertEqual(notify.call_count, 2)
        self.assertEqual(logged.call_count, 2)
        retry.assert_called_once()
