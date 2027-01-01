import uuid
from datetime import timedelta
from unittest import mock

from celery.exceptions import SoftTimeLimitExceeded
from django.db.models.query import QuerySet
from django.test import TransactionTestCase
from django.utils import timezone
from openwisp_notifications.swapper import load_model as load_notification_model

from openwisp_utils.tests import capture_any_output

from .. import settings as app_settings
from .. import tasks, utils
from ..exceptions import RecoverableFailure
from ..extractors.exceptions import DecompressionLimitExceeded, UnsupportedImageError
from ..swapper import load_model
from ..upgraders.openwisp import OpenWisp1
from ..upgraders.openwrt import OpenWrt
from ..utils import UpgradeProgress
from .base import TestUpgraderMixin, time_travel

BatchUpgradeOperation = load_model("BatchUpgradeOperation")
DeviceFirmware = load_model("DeviceFirmware")
FirmwareImage = load_model("FirmwareImage")
UpgradeOperation = load_model("UpgradeOperation")
Notification = load_notification_model("Notification")
NotificationSetting = load_notification_model("NotificationSetting")

_MOCK_EXTRACTOR = (
    "openwisp_firmware_upgrader.upgraders.openwrt.OpenWrt.metadata_extractor_class"
)
_MOCK_NOTIFY = "openwisp_notifications.signals.notify.send"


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
        self.assertEqual(
            operation.log,
            f"Operation timed out.\nAttempt ended at {timed_out_at:%Y-%m-%d %H:%M:%S} UTC.",
        )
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
        self.assertEqual(op.log, "")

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

    @mock.patch(_MOCK_EXTRACTOR)
    @capture_any_output()
    def test_extract_firmware_metadata_success(self, MockExtractor, *args):
        MockExtractor.return_value.extract.return_value = {
            "model": "TP-Link WDR4300",
            "compatible": ["tplink,tl-wdr4300-v1"],
            "target": "ath79/generic",
            "version": "23.05.5",
            "compat_version": "1.0",
            "source": "fwtool",
            "model_confirmed": True,
        }
        image = self._create_firmware_image()
        FirmwareImage.objects.filter(pk=image.pk).update(
            extraction_status=FirmwareImage.STATUS_UNCONFIRMED
        )
        tasks.extract_firmware_metadata.run(str(image.pk))
        image.refresh_from_db()
        self.assertEqual(image.extraction_status, FirmwareImage.STATUS_SUCCESS)
        self.assertEqual(image.board, "TP-Link WDR4300")
        self.assertEqual(image.target, "ath79/generic")
        self.assertEqual(image.source, "fwtool")
        self.assertIn("success", image.extraction_log)
        self.assertIn("[+] fwtool: metadata trailer found", image.extraction_log)
        self.assertEqual(image.fw_version, "23.05.5")
        self.assertEqual(image.compat_version, "1.0")
        self.assertEqual(image.compatible, "tplink,tl-wdr4300-v1")

    @mock.patch(_MOCK_EXTRACTOR)
    @capture_any_output()
    def test_extract_firmware_metadata_unconfirmed_board_stays_incomplete(self, *args):
        MockExtractor = args[0]
        MockExtractor.return_value.extract.return_value = {
            "model": "tplink_archer-c6-v3",
            "compatible": ["tplink,archer-c6-v3"],
            "target": "ath79/generic",
            "version": "23.05.5",
            "compat_version": "1.0",
            "source": "fwtool",
            "model_confirmed": False,
        }
        image = self._create_firmware_image()
        FirmwareImage.objects.filter(pk=image.pk).update(
            extraction_status=FirmwareImage.STATUS_UNCONFIRMED
        )
        tasks.extract_firmware_metadata.run(str(image.pk))
        image.refresh_from_db()
        self.assertEqual(image.extraction_status, FirmwareImage.STATUS_INCOMPLETE)
        self.assertEqual(image.board, "tplink_archer-c6-v3")

    @mock.patch(_MOCK_EXTRACTOR)
    @capture_any_output()
    def test_extract_firmware_metadata_dtb_fallback(self, *args):
        MockExtractor = args[0]
        MockExtractor.return_value.extract.return_value = {
            "model": "Xunlong Orange Pi Zero",
            "compatible": ["xunlong,orangepi-zero"],
            "target": "",
            "version": "",
            "compat_version": "1.0",
            "source": "dtb",
        }
        image = self._create_firmware_image()
        FirmwareImage.objects.filter(pk=image.pk).update(
            extraction_status=FirmwareImage.STATUS_UNCONFIRMED
        )
        tasks.extract_firmware_metadata.run(str(image.pk))
        image.refresh_from_db()
        self.assertEqual(image.extraction_status, FirmwareImage.STATUS_INCOMPLETE)
        self.assertEqual(image.source, "dtb")
        self.assertEqual(image.board, "Xunlong Orange Pi Zero")
        self.assertEqual(image.target, "")
        self.assertEqual(image.compatible, "xunlong,orangepi-zero")
        self.assertEqual(image.compat_version, "1.0")
        self.assertIn(
            "[-] fwtool: no metadata trailer found, fell back to DTB scan",
            image.extraction_log,
        )
        self.assertIn(
            "[+] DTB scan: board and compatible extracted", image.extraction_log
        )
        self.assertIn("Manual input is required", image.extraction_log)

    @mock.patch(_MOCK_EXTRACTOR)
    @capture_any_output()
    def test_extract_firmware_metadata_unsupported_error(self, *args):
        MockExtractor = args[0]
        MockExtractor.return_value.extract.side_effect = UnsupportedImageError(
            "armsr image type not supported"
        )
        image = self._create_firmware_image()
        FirmwareImage.objects.filter(pk=image.pk).update(
            extraction_status=FirmwareImage.STATUS_UNCONFIRMED
        )
        tasks.extract_firmware_metadata.run(str(image.pk))
        image.refresh_from_db()
        self.assertEqual(image.extraction_status, FirmwareImage.STATUS_FAILED)
        self.assertEqual(image.failure_reason, FirmwareImage.FAILURE_UNSUPPORTED)
        self.assertIn("Extraction failed", image.extraction_log)

    @mock.patch(_MOCK_EXTRACTOR)
    @capture_any_output()
    def test_extract_firmware_metadata_decompression_limit(self, *args):
        MockExtractor = args[0]
        MockExtractor.return_value.extract.side_effect = DecompressionLimitExceeded(
            "exceeded max decompressed size"
        )
        image = self._create_firmware_image()
        FirmwareImage.objects.filter(pk=image.pk).update(
            extraction_status=FirmwareImage.STATUS_UNCONFIRMED
        )
        tasks.extract_firmware_metadata.run(str(image.pk))
        image.refresh_from_db()
        self.assertEqual(image.extraction_status, FirmwareImage.STATUS_FAILED)
        self.assertEqual(image.failure_reason, FirmwareImage.FAILURE_OOM)

    @mock.patch(_MOCK_EXTRACTOR)
    @capture_any_output()
    def test_extract_firmware_metadata_timeout(self, *args):
        MockExtractor = args[0]
        MockExtractor.return_value.extract.side_effect = SoftTimeLimitExceeded()
        image = self._create_firmware_image()
        FirmwareImage.objects.filter(pk=image.pk).update(
            extraction_status=FirmwareImage.STATUS_UNCONFIRMED
        )
        tasks.extract_firmware_metadata.run(str(image.pk))
        image.refresh_from_db()
        self.assertEqual(image.extraction_status, FirmwareImage.STATUS_FAILED)
        self.assertEqual(image.failure_reason, FirmwareImage.FAILURE_TIMEOUT)

    @mock.patch(_MOCK_EXTRACTOR)
    @capture_any_output()
    def test_extract_firmware_metadata_invalid_exception(self, *args):
        MockExtractor = args[0]
        MockExtractor.return_value.extract.side_effect = RuntimeError("unexpected")
        image = self._create_firmware_image()
        FirmwareImage.objects.filter(pk=image.pk).update(
            extraction_status=FirmwareImage.STATUS_UNCONFIRMED
        )
        tasks.extract_firmware_metadata.run(str(image.pk))
        image.refresh_from_db()
        self.assertEqual(image.extraction_status, FirmwareImage.STATUS_INVALID)
        self.assertEqual(image.failure_reason, FirmwareImage.FAILURE_INVALID)

    @mock.patch("logging.Logger.warning")
    def test_extract_firmware_metadata_image_not_found(self, mock_warning):
        fake_pk = str(uuid.uuid4())
        tasks.extract_firmware_metadata.run(fake_pk)
        mock_warning.assert_called_once()
        self.assertTrue(
            any(fake_pk in str(arg) for arg in mock_warning.call_args.args),
            f"warning should reference the missing image pk {fake_pk}, "
            f"got {mock_warning.call_args.args}",
        )

    @mock.patch(_MOCK_EXTRACTOR)
    def test_extract_firmware_metadata_skips_non_unconfirmed(self, MockExtractor):
        image = self._create_firmware_image()
        FirmwareImage.objects.filter(pk=image.pk).update(
            extraction_status=FirmwareImage.STATUS_IN_PROGRESS
        )
        tasks.extract_firmware_metadata.run(str(image.pk))
        MockExtractor.assert_not_called()
        image.refresh_from_db()
        self.assertEqual(image.extraction_status, FirmwareImage.STATUS_IN_PROGRESS)

    @mock.patch("openwisp_firmware_upgrader.tasks.extract_firmware_metadata.delay")
    @capture_any_output()
    def test_extract_firmware_metadata_releases_claim_on_concurrent_replace(
        self, mock_delay
    ):
        image = self._create_firmware_image()
        FirmwareImage.objects.filter(pk=image.pk).update(
            extraction_status=FirmwareImage.STATUS_UNCONFIRMED
        )
        mock_delay.reset_mock()
        original_get = QuerySet.get

        def flaky_get(self, *args, **kwargs):
            if (
                self.model is FirmwareImage
                and str(kwargs.get("pk")) == str(image.pk)
                and "file" in kwargs
            ):
                # simulate the file being replaced concurrently, after the
                # claim succeeded but before the re-fetch
                FirmwareImage.objects.filter(pk=image.pk).update(
                    file="firmware/replaced.bin"
                )
            return original_get(self, *args, **kwargs)

        with mock.patch.object(QuerySet, "get", flaky_get):
            tasks.extract_firmware_metadata.run(str(image.pk))

        image.refresh_from_db()
        self.assertEqual(image.extraction_status, FirmwareImage.STATUS_UNCONFIRMED)
        self.assertIsNone(image.extraction_claimed_at)
        mock_delay.assert_called_once_with(str(image.pk))

    @mock.patch(_MOCK_NOTIFY)
    @mock.patch(_MOCK_EXTRACTOR)
    @capture_any_output()
    def test_extract_firmware_metadata_failure_sends_notification(self, *args):
        MockExtractor, mock_notify = args[0], args[1]
        MockExtractor.return_value.extract.side_effect = UnsupportedImageError(
            "x86 image type not supported"
        )
        image = self._create_firmware_image()
        FirmwareImage.objects.filter(pk=image.pk).update(
            extraction_status=FirmwareImage.STATUS_UNCONFIRMED
        )
        tasks.extract_firmware_metadata.run(str(image.pk))
        self.assertEqual(mock_notify.call_count, 2)
        call_kwargs = mock_notify.call_args_list[0].kwargs
        self.assertEqual(call_kwargs["level"], "error")
        self.assertIn("#device-metadata", call_kwargs["url"])

    @mock.patch(_MOCK_EXTRACTOR)
    @capture_any_output()
    def test_extract_firmware_metadata_failure_notifies_org_admin(self, *args):
        MockExtractor = args[0]
        MockExtractor.return_value.extract.side_effect = UnsupportedImageError(
            "unsupported image"
        )
        org = self._get_org()
        org_admin = self._create_administrator(organizations=[org])
        superuser = self._get_admin()
        NotificationSetting.objects.filter(
            user=org_admin, organization=org, type="generic_message"
        ).update(web=True, deleted=False)
        image = self._create_firmware_image(organization=org)
        FirmwareImage.objects.filter(pk=image.pk).update(
            extraction_status=FirmwareImage.STATUS_UNCONFIRMED
        )
        tasks.extract_firmware_metadata.run(str(image.pk))

        with self.subTest("org admin is notified"):
            self.assertTrue(
                Notification.objects.filter(
                    recipient=org_admin, type="generic_message"
                ).exists()
            )

        with self.subTest("superuser is still notified"):
            self.assertTrue(
                Notification.objects.filter(
                    recipient=superuser, type="generic_message"
                ).exists()
            )

    @mock.patch(_MOCK_NOTIFY)
    @mock.patch(_MOCK_EXTRACTOR)
    @capture_any_output()
    def test_extract_firmware_metadata_invalid_sends_notifications(self, *args):
        MockExtractor, mock_notify = args[0], args[1]
        MockExtractor.return_value.extract.side_effect = RuntimeError("unexpected")
        image = self._create_firmware_image()
        FirmwareImage.objects.filter(pk=image.pk).update(
            extraction_status=FirmwareImage.STATUS_UNCONFIRMED
        )
        tasks.extract_firmware_metadata.run(str(image.pk))
        mock_notify.assert_called()
        call_kwargs = mock_notify.call_args_list[0].kwargs
        self.assertEqual(call_kwargs["level"], "error")
        self.assertIn("#device-metadata", call_kwargs["url"])

    @mock.patch(_MOCK_NOTIFY)
    @mock.patch(_MOCK_EXTRACTOR)
    @capture_any_output()
    def test_extract_firmware_metadata_dtb_sends_notification(self, *args):
        MockExtractor, mock_notify = args[0], args[1]
        MockExtractor.return_value.extract.return_value = {
            "model": "Xunlong Orange Pi Zero",
            "compatible": ["xunlong,orangepi-zero"],
            "target": "",
            "version": "",
            "compat_version": "1.0",
            "source": "dtb",
        }
        image = self._create_firmware_image()
        FirmwareImage.objects.filter(pk=image.pk).update(
            extraction_status=FirmwareImage.STATUS_UNCONFIRMED
        )
        tasks.extract_firmware_metadata.run(str(image.pk))
        self.assertEqual(mock_notify.call_count, 2)
        call_kwargs = mock_notify.call_args_list[0].kwargs
        self.assertEqual(call_kwargs["level"], "warning")
        self.assertIn("#device-metadata", call_kwargs["url"])

    @mock.patch(_MOCK_NOTIFY)
    @mock.patch(_MOCK_EXTRACTOR)
    @capture_any_output()
    def test_extract_firmware_metadata_fwtool_success_no_dtb_notification(self, *args):
        MockExtractor, mock_notify = args[0], args[1]
        MockExtractor.return_value.extract.return_value = {
            "model": "TP-Link WDR4300",
            "compatible": ["tplink,tl-wdr4300-v1"],
            "target": "ath79/generic",
            "version": "23.05.5",
            "compat_version": "1.0",
            "source": "fwtool",
            "model_confirmed": True,
        }
        image = self._create_firmware_image()
        FirmwareImage.objects.filter(pk=image.pk).update(
            extraction_status=FirmwareImage.STATUS_UNCONFIRMED
        )
        tasks.extract_firmware_metadata.run(str(image.pk))
        mock_notify.assert_called_once()
        call_kwargs = mock_notify.call_args.kwargs
        self.assertEqual(call_kwargs["level"], "info")
        self.assertNotIn("#device-metadata", call_kwargs["url"])

    @mock.patch(_MOCK_EXTRACTOR)
    @capture_any_output()
    def test_extract_firmware_metadata_fwtool_success_without_model(self, *args):
        MockExtractor = args[0]
        MockExtractor.return_value.extract.return_value = {
            "model": "",
            "compatible": ["tplink,tl-wdr4300-v1"],
            "target": "ath79/generic",
            "version": "23.05.5",
            "compat_version": "1.0",
            "source": "fwtool",
        }
        image = self._create_firmware_image()
        FirmwareImage.objects.filter(pk=image.pk).update(
            extraction_status=FirmwareImage.STATUS_UNCONFIRMED
        )
        tasks.extract_firmware_metadata.run(str(image.pk))
        image.refresh_from_db()
        self.assertEqual(image.extraction_status, FirmwareImage.STATUS_FAILED)
        self.assertEqual(image.board, "")
        self.assertEqual(image.target, "ath79/generic")
        self.assertEqual(image.fw_version, "23.05.5")
        self.assertEqual(image.source, "fwtool")

    @mock.patch(_MOCK_EXTRACTOR)
    @capture_any_output()
    def test_extract_firmware_metadata_dtb_success_without_model(self, *args):
        MockExtractor = args[0]
        MockExtractor.return_value.extract.return_value = {
            "model": None,
            "compatible": ["xunlong,orangepi-zero"],
            "target": "",
            "version": "",
            "compat_version": "1.0",
            "source": "dtb",
        }
        image = self._create_firmware_image()
        FirmwareImage.objects.filter(pk=image.pk).update(
            extraction_status=FirmwareImage.STATUS_UNCONFIRMED
        )
        tasks.extract_firmware_metadata.run(str(image.pk))
        image.refresh_from_db()
        self.assertEqual(image.extraction_status, FirmwareImage.STATUS_FAILED)
        self.assertEqual(image.board, "")
        self.assertEqual(image.compatible, "xunlong,orangepi-zero")
        self.assertEqual(image.source, "dtb")

    def test_compat_blocks_pairing_above_1_0(self):
        self.assertTrue(utils.compat_blocks_pairing("1.1"))
        self.assertTrue(utils.compat_blocks_pairing("2.0"))

    def test_compat_blocks_pairing_at_or_below_1_0(self):
        self.assertFalse(utils.compat_blocks_pairing("1.0"))
        self.assertFalse(utils.compat_blocks_pairing("0.9"))

    def test_compat_blocks_pairing_invalid_values(self):
        self.assertFalse(utils.compat_blocks_pairing(""))
        self.assertFalse(utils.compat_blocks_pairing(None))

        for value in ("bad", "2", "1.0.1"):
            with self.subTest(value=value):
                self.assertTrue(utils.compat_blocks_pairing(value))

    def test_get_extractor_class_for_os_matches_custom_upgrader(self):
        class FakeExtractor:
            pass

        with mock.patch.object(
            OpenWisp1, "SUPPORTED_OS", ("FakeOS",)
        ), mock.patch.object(OpenWisp1, "metadata_extractor_class", FakeExtractor):
            extractor_class = tasks.get_extractor_class_for_os("FakeOS 1.0")
        self.assertIs(extractor_class, FakeExtractor)

    def test_get_extractor_class_for_os_blank_falls_back_to_default(self):
        self.assertIs(
            tasks.get_extractor_class_for_os(""), OpenWrt.metadata_extractor_class
        )

    def test_get_extractor_class_for_os_unmatched_falls_back_to_default(self):
        self.assertIs(
            tasks.get_extractor_class_for_os("SomeUnknownOS 1.0"),
            OpenWrt.metadata_extractor_class,
        )

    def test_get_extractor_class_for_os_skips_unimportable_upgrader(self):
        with mock.patch.object(
            app_settings,
            "UPGRADERS_MAP",
            {"broken": "openwisp_firmware_upgrader.upgraders.invalid.DoesNotExist"},
        ):
            extractor_class = tasks.get_extractor_class_for_os("OpenWrt 21.03")
        self.assertIs(extractor_class, OpenWrt.metadata_extractor_class)

    @mock.patch(
        "openwisp_firmware_upgrader.base.models.AbstractDeviceFirmware.create_for_device"
    )
    @capture_any_output()
    def test_create_all_device_firmwares_skips_pairing_for_high_compat(
        self, mock_create_for_device
    ):
        Build = load_model("Build")
        image = self._create_firmware_image()
        Build.objects.filter(pk=image.build.pk).update(os="OpenWrt 23.05.5")
        self._create_device(
            os="OpenWrt 23.05.5",
            organization=image.build.category.organization,
            model=image.board,
        )
        FirmwareImage.objects.filter(pk=image.pk).update(compat_version="2.0")
        tasks.create_all_device_firmwares.run(str(image.pk))
        mock_create_for_device.assert_not_called()

    @mock.patch(
        "openwisp_firmware_upgrader.base.models.AbstractDeviceFirmware.create_for_device"
    )
    @capture_any_output()
    def test_create_all_device_firmwares_filters_by_organization(
        self, mock_create_for_device
    ):
        Build = load_model("Build")
        image = self._create_firmware_image()
        Build.objects.filter(pk=image.build.pk).update(os="OpenWrt 23.05.5")
        same_org_device = self._create_device(
            os="OpenWrt 23.05.5",
            organization=image.build.category.organization,
            model=image.board,
        )
        other_org = self._create_org(name="other-org", slug="other-org")
        other_org_device = self._create_device(
            os="OpenWrt 23.05.5",
            organization=other_org,
            model=image.board,
        )
        tasks.create_all_device_firmwares.run(str(image.pk))
        called_devices = [
            call.args[0] for call in mock_create_for_device.call_args_list
        ]
        self.assertIn(same_org_device, called_devices)
        self.assertNotIn(other_org_device, called_devices)

    @mock.patch(
        "openwisp_firmware_upgrader.base.models.AbstractDeviceFirmware.create_for_device"
    )
    @capture_any_output()
    def test_create_all_device_firmwares_shared_image_pairs_all_orgs(
        self, mock_create_for_device
    ):
        Build = load_model("Build")
        image = self._create_firmware_image(organization=None)
        Build.objects.filter(pk=image.build.pk).update(os="OpenWrt 23.05.5")
        org1 = self._get_org()
        org1_device = self._create_device(
            os="OpenWrt 23.05.5", organization=org1, model=image.board
        )
        org2 = self._create_org(name="org2", slug="org2")
        org2_device = self._create_device(
            os="OpenWrt 23.05.5", organization=org2, model=image.board
        )
        tasks.create_all_device_firmwares.run(str(image.pk))
        called_devices = [
            call.args[0] for call in mock_create_for_device.call_args_list
        ]
        self.assertIn(org1_device, called_devices)
        self.assertIn(org2_device, called_devices)

    @mock.patch(
        "openwisp_firmware_upgrader.base.models.AbstractDeviceFirmware.create_for_device"
    )
    @capture_any_output()
    def test_create_all_device_firmwares_excludes_ineligible_devices(
        self, mock_create_for_device
    ):
        Build = load_model("Build")
        image = self._create_firmware_image()
        Build.objects.filter(pk=image.build.pk).update(os="OpenWrt 23.05.5")
        org = image.build.category.organization
        already_paired_device = self._create_device_with_connection(
            name="already-paired-device",
            mac_address="00:11:22:33:44:01",
            os="OpenWrt 23.05.5",
            organization=org,
            model=image.board,
        )
        self._create_device_firmware(
            device=already_paired_device, image=image, device_connection=False
        )
        mock_create_for_device.reset_mock()
        deactivated_device = self._create_device(
            name="deactivated-device",
            mac_address="00:11:22:33:44:02",
            os="OpenWrt 23.05.5",
            organization=org,
            model=image.board,
        )
        deactivated_device.deactivate()
        eligible_device = self._create_device(
            name="eligible-device",
            mac_address="00:11:22:33:44:03",
            os="OpenWrt 23.05.5",
            organization=org,
            model=image.board,
        )
        tasks.create_all_device_firmwares.run(str(image.pk))
        called_devices = [
            call.args[0] for call in mock_create_for_device.call_args_list
        ]
        self.assertNotIn(already_paired_device, called_devices)
        self.assertNotIn(deactivated_device, called_devices)
        self.assertIn(eligible_device, called_devices)

    @mock.patch("logging.Logger.warning")
    def test_create_all_device_firmwares_image_not_found(self, mock_warning):
        fake_pk = str(uuid.uuid4())
        tasks.create_all_device_firmwares.run(fake_pk)
        mock_warning.assert_called_once()
        self.assertTrue(
            any(fake_pk in str(arg) for arg in mock_warning.call_args.args),
            f"warning should reference the missing image pk {fake_pk}, "
            f"got {mock_warning.call_args.args}",
        )

    @mock.patch(_MOCK_EXTRACTOR)
    @mock.patch("openwisp_firmware_upgrader.tasks.create_all_device_firmwares")
    @capture_any_output()
    def test_extract_firmware_metadata_triggers_pairing_for_low_compat(
        self, mock_create_firmwares, MockExtractor
    ):
        MockExtractor.return_value.extract.return_value = {
            "model": "Test Device",
            "compatible": ["test,device"],
            "target": "test/target",
            "version": "23.05.5",
            "compat_version": "1.0",
            "source": "fwtool",
            "model_confirmed": True,
        }
        image = self._create_firmware_image()
        FirmwareImage.objects.filter(pk=image.pk).update(
            extraction_status=FirmwareImage.STATUS_UNCONFIRMED
        )
        tasks.extract_firmware_metadata.run(str(image.pk))
        image.refresh_from_db()
        self.assertEqual(image.extraction_status, FirmwareImage.STATUS_SUCCESS)
        mock_create_firmwares.delay.assert_called_once_with(str(image.pk))

    @mock.patch(
        "openwisp_firmware_upgrader.tasks._dispatch_unconfirmed_extractions_chunk.delay"
    )
    def test_queue_unconfirmed_extractions_dispatch_in_chunks(self, mock_delay):
        image1 = self._create_firmware_image()
        image2 = self._create_firmware_image(build=self._create_build(version="0.2"))
        image3 = self._create_firmware_image(build=self._create_build(version="0.3"))
        FirmwareImage.objects.filter(pk__in=[image1.pk, image2.pk, image3.pk]).update(
            extraction_status=FirmwareImage.STATUS_UNCONFIRMED
        )
        with mock.patch.object(app_settings, "QUEUE_UNCONFIRMED_CHUNK_SIZE", 2):
            tasks.queue_unconfirmed_extractions.run()
        self.assertEqual(mock_delay.call_count, 2)
        dispatched_pks = [
            pk for call in mock_delay.call_args_list for pk in call.args[0]
        ]
        self.assertEqual(set(dispatched_pks), {image1.pk, image2.pk, image3.pk})
        self.assertEqual(len(dispatched_pks), 3)
        chunk_size = sorted(len(call.args[0]) for call in mock_delay.call_args_list)
        self.assertEqual(chunk_size, [1, 2])

    @mock.patch(_MOCK_EXTRACTOR)
    @mock.patch("openwisp_firmware_upgrader.tasks.create_all_device_firmwares")
    @capture_any_output()
    def test_extract_firmware_metadata_dtb_incomplete_triggers_pairing(
        self, mock_create_firmwares, MockExtractor
    ):
        MockExtractor.return_value.extract.return_value = {
            "model": "Xunlong Orange Pi Zero",
            "compatible": ["xunlong,orangepi-zero"],
            "target": "",
            "version": "",
            "compat_version": "1.0",
            "source": "dtb",
        }
        image = self._create_firmware_image()
        FirmwareImage.objects.filter(pk=image.pk).update(
            extraction_status=FirmwareImage.STATUS_UNCONFIRMED
        )
        tasks.extract_firmware_metadata.run(str(image.pk))
        image.refresh_from_db()
        self.assertEqual(image.extraction_status, FirmwareImage.STATUS_INCOMPLETE)
        mock_create_firmwares.delay.assert_called_once_with(str(image.pk))

    @capture_any_output()
    def test_extract_firmware_metadata_persist_failure_notifies_and_publishes(self):
        image = self._create_firmware_image()
        FirmwareImage.objects.filter(pk=image.pk).update(
            extraction_status=FirmwareImage.STATUS_UNCONFIRMED
        )
        original_update = QuerySet.update

        def flaky_update(self, *args, **kwargs):
            if self.model is FirmwareImage and "board" in kwargs:
                raise Exception("simulated persist failure")
            return original_update(self, *args, **kwargs)

        with mock.patch(_MOCK_EXTRACTOR) as MockExtractor, mock.patch.object(
            QuerySet, "update", flaky_update
        ), mock.patch(
            "openwisp_firmware_upgrader.tasks.FirmwareExtractionPublisher"
        ) as MockPublisher, mock.patch(
            _MOCK_NOTIFY
        ) as mock_notify:
            MockExtractor.return_value.extract.return_value = {
                "model": "TP-Link WDR4300",
                "compatible": ["tplink,tl-wdr4300-v1"],
                "target": "ath79/generic",
                "version": "23.05.5",
                "compat_version": "1.0",
                "source": "fwtool",
            }
            tasks.extract_firmware_metadata.run(str(image.pk))

        image.refresh_from_db()
        self.assertEqual(image.extraction_status, FirmwareImage.STATUS_INVALID)
        self.assertEqual(image.failure_reason, FirmwareImage.FAILURE_INVALID)
        self.assertTrue(image.extraction_log)
        MockPublisher.return_value.publish_status.assert_called_once_with(
            FirmwareImage.STATUS_INVALID
        )
        mock_notify.assert_called_once()
        self.assertEqual(mock_notify.call_args.kwargs["level"], "error")

    @capture_any_output()
    def test_extract_firmware_metadata_persist_failure_does_not_clobber_newer_claim(
        self,
    ):
        image = self._create_firmware_image()
        FirmwareImage.objects.filter(pk=image.pk).update(
            extraction_status=FirmwareImage.STATUS_UNCONFIRMED
        )
        original_update = QuerySet.update
        newer_claimed_at = timezone.now() + timedelta(minutes=5)

        def flaky_update(self, *args, **kwargs):
            if self.model is FirmwareImage and "board" in kwargs:
                # simulate a newer worker claiming this same row (e.g. after
                # a concurrent file replacement) while this stale worker is
                # still trying, and about to fail, to persist its results
                FirmwareImage.objects.filter(pk=image.pk).update(
                    extraction_status=FirmwareImage.STATUS_IN_PROGRESS,
                    extraction_claimed_at=newer_claimed_at,
                )
                raise Exception("simulated persist failure")
            return original_update(self, *args, **kwargs)

        with mock.patch(_MOCK_EXTRACTOR) as MockExtractor, mock.patch.object(
            QuerySet, "update", flaky_update
        ):
            MockExtractor.return_value.extract.return_value = {
                "model": "TP-Link WDR4300",
                "compatible": ["tplink,tl-wdr4300-v1"],
                "target": "ath79/generic",
                "version": "23.05.5",
                "compat_version": "1.0",
                "source": "fwtool",
            }
            tasks.extract_firmware_metadata.run(str(image.pk))

        image.refresh_from_db()
        self.assertEqual(image.extraction_status, FirmwareImage.STATUS_IN_PROGRESS)
        self.assertEqual(image.extraction_claimed_at, newer_claimed_at)

    @capture_any_output()
    def test_reclaim_stale_extractions_recovers_stuck_image(self):
        image = self._create_firmware_image()
        stale_claim = timezone.now() - timedelta(
            seconds=app_settings.EXTRACTION_CLAIM_TIMEOUT + 60
        )
        FirmwareImage.objects.filter(pk=image.pk).update(
            extraction_status=FirmwareImage.STATUS_IN_PROGRESS,
            extraction_claimed_at=stale_claim,
        )
        with mock.patch(
            "openwisp_firmware_upgrader.tasks.FirmwareExtractionPublisher"
        ) as MockPublisher, mock.patch(_MOCK_NOTIFY) as mock_notify:
            tasks.reclaim_stale_extractions.run()

        image.refresh_from_db()
        self.assertEqual(image.extraction_status, FirmwareImage.STATUS_FAILED)
        self.assertEqual(image.failure_reason, FirmwareImage.FAILURE_TIMEOUT)
        self.assertTrue(image.extraction_log)
        MockPublisher.return_value.publish_status.assert_called_once_with(
            FirmwareImage.STATUS_FAILED
        )
        self.assertEqual(mock_notify.call_count, 2)
        call_kwargs = mock_notify.call_args_list[0].kwargs
        self.assertEqual(call_kwargs["level"], "error")
        image.build.refresh_from_db()
        self.assertEqual(image.build.status, image.build.BUILD_STATUS_FAILED)

    @mock.patch("logging.Logger.warning")
    @capture_any_output()
    def test_reclaim_stale_extractions_logs_reclaimed_claim(self, mock_warning):
        image = self._create_firmware_image()
        stale_claim = timezone.now() - timedelta(
            seconds=app_settings.EXTRACTION_CLAIM_TIMEOUT + 60
        )
        FirmwareImage.objects.filter(pk=image.pk).update(
            extraction_status=FirmwareImage.STATUS_IN_PROGRESS,
            extraction_claimed_at=stale_claim,
        )
        tasks.reclaim_stale_extractions.run()
        self.assertTrue(
            any(
                str(image.pk) in str(call.args) for call in mock_warning.call_args_list
            ),
            f"warning should reference the reclaimed image pk {image.pk}. "
            f"got {mock_warning.call_args_list}",
        )

    @capture_any_output()
    def test_reclaim_stale_extractions_ignores_fresh_claim(self):
        image = self._create_firmware_image()
        FirmwareImage.objects.filter(pk=image.pk).update(
            extraction_status=FirmwareImage.STATUS_IN_PROGRESS,
            extraction_claimed_at=timezone.now(),
        )
        tasks.reclaim_stale_extractions.run()
        image.refresh_from_db()
        self.assertEqual(image.extraction_status, FirmwareImage.STATUS_IN_PROGRESS)

    @capture_any_output()
    def test_reclaim_stale_extractions_ignores_non_in_progress_images(self):
        image = self._create_firmware_image()
        stale_claim = timezone.now() - timedelta(
            seconds=app_settings.EXTRACTION_CLAIM_TIMEOUT + 60
        )
        FirmwareImage.objects.filter(pk=image.pk).update(
            extraction_status=FirmwareImage.STATUS_UNCONFIRMED,
            extraction_claimed_at=stale_claim,
        )
        tasks.reclaim_stale_extractions.run()
        image.refresh_from_db()
        self.assertEqual(image.extraction_status, FirmwareImage.STATUS_UNCONFIRMED)

    @capture_any_output()
    def test_reclaim_stale_extractions_reclaims_null_claimed_at(self):
        image = self._create_firmware_image()
        FirmwareImage.objects.filter(pk=image.pk).update(
            extraction_status=FirmwareImage.STATUS_IN_PROGRESS,
            extraction_claimed_at=None,
        )
        tasks.reclaim_stale_extractions.run()
        image.refresh_from_db()
        self.assertEqual(image.extraction_status, FirmwareImage.STATUS_FAILED)
        self.assertEqual(image.failure_reason, FirmwareImage.FAILURE_TIMEOUT)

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
