from importlib import import_module
from unittest import mock

from django.apps import apps
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.models.signals import post_migrate
from django.test import TransactionTestCase

from ..hardware import OPENWRT_FIRMWARE_IMAGE_MAP

_MULTI_BOARD_TYPE = "ar71xx-generic-cpe210-220-v1-squashfs-sysupgrade.bin"
_SINGLE_BOARD_TYPE = "ath79-generic-tplink_tl-wdr4300-v1-squashfs-sysupgrade.bin"
_MOCK_NOTIFY = "openwisp_notifications.signals.notify.send"
_MOCK_EXTRACT_DELAY = "openwisp_firmware_upgrader.tasks.extract_firmware_metadata.delay"
_MOCK_QUEUE_DELAY = (
    "openwisp_firmware_upgrader.tasks.queue_unconfirmed_extractions.delay"
)
_LOCK_KEY = "firmware_upgrader.queue_unconfirmed_lock"


class TestMultiBoardReconciliationMigration(TransactionTestCase):
    app_label = "firmware_upgrader"
    migrate_from = "0020_batchupgradeoperation_initiated_by"
    migrate_to = "0027_firmwareimage_extraction_claimed_at"
    migrate_to_dependency = "0025_alter_firmwareimage_compatible"
    reconciliation_migration = (
        "openwisp_firmware_upgrader.migrations." "0026_backfill_board_from_hardware_map"
    )
    backfill_migration = (
        "openwisp_firmware_upgrader.migrations.0022_backfill_extraction_status"
    )

    def setUp(self):
        cache.delete(_LOCK_KEY)
        self.addCleanup(cache.delete, _LOCK_KEY)
        boards = OPENWRT_FIRMWARE_IMAGE_MAP[_MULTI_BOARD_TYPE]["boards"]
        assert len(boards) > 1, "fixture type must map to multiple boards"

        executor = MigrationExecutor(connection)
        self.addCleanup(call_command, "migrate", self.app_label, verbosity=0)
        executor.migrate([(self.app_label, self.migrate_from)])

        old_apps = executor.loader.project_state(
            (self.app_label, self.migrate_from)
        ).apps
        Organization = old_apps.get_model("openwisp_users", "Organization")
        Category = old_apps.get_model(self.app_label, "Category")
        Build = old_apps.get_model(self.app_label, "Build")
        FirmwareImage = old_apps.get_model(self.app_label, "FirmwareImage")

        org = Organization.objects.create(name="test-org", slug="test-org")
        category = Category.objects.create(name="Test Category", organization=org)
        build = Build.objects.create(category=category, version="0.1")
        self.image_pk = FirmwareImage.objects.create(
            build=build,
            type=_MULTI_BOARD_TYPE,
            file="firmware/fake-legacy-image.bin",
        ).pk
        self.assertFalse(hasattr(FirmwareImage(), "extraction_status"))

    def tearDown(self):
        migration = import_module(self.reconciliation_migration)
        post_migrate.disconnect(dispatch_uid=migration._DISPATCH_UID)
        backfill_migration = import_module(self.backfill_migration)
        post_migrate.disconnect(backfill_migration._queue_legacy_extractions)
        super().tearDown()

    def test_legacy_multi_board_image_is_reconciled(self):
        with mock.patch(_MOCK_EXTRACT_DELAY) as mock_delay, mock.patch(
            _MOCK_NOTIFY
        ) as mock_notify, mock.patch(_MOCK_QUEUE_DELAY):
            call_command("migrate", self.app_label, self.migrate_to, verbosity=0)

            FirmwareImage = apps.get_model(self.app_label, "FirmwareImage")
            image = FirmwareImage.objects.get(pk=self.image_pk)

            with self.subTest("final status is incomplete"):
                self.assertEqual(image.extraction_status, "incomplete")

            with self.subTest("reconciliation log is retained"):
                self.assertIn("compatible with multiple boards", image.extraction_log)

            with self.subTest("image is not queued for extraction"):
                queued_pks = {str(call.args[0]) for call in mock_delay.call_args_list}
                self.assertNotIn(str(image.pk), queued_pks)

            with self.subTest("notification eligibility"):
                mock_notify.assert_called()
                call_kwargs = mock_notify.call_args.kwargs
                self.assertEqual(call_kwargs["level"], "warning")
                self.assertIn("multiple boards", str(call_kwargs["message"]))

            with self.subTest("build status reflects the incomplete image"):
                self.assertEqual(
                    image.build.status,
                    "incomplete",
                    "build status was not recomputed after reconciliation",
                )

    def test_build_status_recomputed_without_post_migrate_signal(self):
        with mock.patch(_MOCK_EXTRACT_DELAY), mock.patch(
            _MOCK_NOTIFY
        ) as mock_notify, mock.patch(_MOCK_QUEUE_DELAY):
            executor = MigrationExecutor(connection)
            executor.migrate([(self.app_label, self.migrate_to)])

            FirmwareImage = apps.get_model(self.app_label, "FirmwareImage")
            image = FirmwareImage.objects.get(pk=self.image_pk)

            with self.subTest("build status recomputed without post_migrate"):
                self.assertEqual(image.extraction_status, "incomplete")
                image.build.refresh_from_db()
                self.assertEqual(image.build.status, "incomplete")

            with self.subTest("notification not sent, since post_migrate never fired"):
                multi_board_calls = [
                    call
                    for call in mock_notify.call_args_list
                    if "multiple boards" in str(call.kwargs.get("message", ""))
                ]
                self.assertEqual(multi_board_calls, [])

    def test_legacy_multi_board_image_reconciliation_is_idempotent(self):
        with mock.patch(_MOCK_EXTRACT_DELAY), mock.patch(_MOCK_NOTIFY), mock.patch(
            _MOCK_QUEUE_DELAY
        ):
            call_command("migrate", self.app_label, self.migrate_to, verbosity=0)
            FirmwareImage = apps.get_model(self.app_label, "FirmwareImage")
            image = FirmwareImage.objects.get(pk=self.image_pk)
            first_log = image.extraction_log
            self.assertEqual(first_log.count("compatible with multiple boards"), 1)
            call_command(
                "migrate", self.app_label, self.migrate_to_dependency, verbosity=0
            )
            call_command("migrate", self.app_label, self.migrate_to, verbosity=0)
            image.refresh_from_db()
            self.assertEqual(
                image.extraction_log.count("compatible with multiple boards"), 1
            )
            self.assertEqual(image.extraction_log, first_log)

    def test_build_status_recompute_failure_is_caught_and_logged_without_failing_migrate(
        self,
    ):
        migration = import_module(self.reconciliation_migration)
        with mock.patch(_MOCK_EXTRACT_DELAY), mock.patch(_MOCK_NOTIFY), mock.patch(
            _MOCK_QUEUE_DELAY
        ), mock.patch.object(
            migration,
            "_compute_build_status",
            side_effect=Exception("simulated build status recompute failure"),
        ):
            with self.assertLogs(level="ERROR") as cm:
                call_command("migrate", self.app_label, self.migrate_to, verbosity=0)
        self.assertTrue(
            any(
                "Failed to update extraction status for build" in msg
                for msg in cm.output
            )
        )


class TestSingleBoardReconciliationMigration(TransactionTestCase):
    app_label = "firmware_upgrader"
    migrate_from = "0020_batchupgradeoperation_initiated_by"
    migrate_to = "0027_firmwareimage_extraction_claimed_at"
    backfill_migration = (
        "openwisp_firmware_upgrader.migrations.0022_backfill_extraction_status"
    )

    def setUp(self):
        cache.delete(_LOCK_KEY)
        self.addCleanup(cache.delete, _LOCK_KEY)
        boards = OPENWRT_FIRMWARE_IMAGE_MAP[_SINGLE_BOARD_TYPE]["boards"]
        assert len(boards) == 1, "fixture type must map to exactly one board"

        executor = MigrationExecutor(connection)
        self.addCleanup(call_command, "migrate", self.app_label, verbosity=0)
        executor.migrate([(self.app_label, self.migrate_from)])

        old_apps = executor.loader.project_state(
            (self.app_label, self.migrate_from)
        ).apps
        Organization = old_apps.get_model("openwisp_users", "Organization")
        Category = old_apps.get_model(self.app_label, "Category")
        Build = old_apps.get_model(self.app_label, "Build")
        FirmwareImage = old_apps.get_model(self.app_label, "FirmwareImage")

        org = Organization.objects.create(name="test-org", slug="test-org")
        category = Category.objects.create(name="Test Category", organization=org)
        build = Build.objects.create(category=category, version="0.1")
        self.image_pk = FirmwareImage.objects.create(
            build=build,
            type=_SINGLE_BOARD_TYPE,
            file="firmware/fake-single-board-image.bin",
        ).pk

    def tearDown(self):
        backfill_migration = import_module(self.backfill_migration)
        post_migrate.disconnect(backfill_migration._queue_legacy_extractions)
        super().tearDown()

    def test_single_board_image_is_set_to_success(self):
        with mock.patch(_MOCK_EXTRACT_DELAY), mock.patch(_MOCK_NOTIFY), mock.patch(
            _MOCK_QUEUE_DELAY
        ):
            call_command("migrate", self.app_label, self.migrate_to, verbosity=0)

            FirmwareImage = apps.get_model(self.app_label, "FirmwareImage")
            image = FirmwareImage.objects.get(pk=self.image_pk)

            with self.subTest("board is backfilled from the hardware map"):
                self.assertEqual(
                    image.board,
                    OPENWRT_FIRMWARE_IMAGE_MAP[_SINGLE_BOARD_TYPE]["boards"][0],
                )

            with self.subTest("status is success, not manually_confirmed"):
                self.assertEqual(image.extraction_status, "success")

            with self.subTest("source records the hardware map origin"):
                self.assertEqual(image.source, "hardware map")

            with self.subTest("build status reflects the successful image"):
                self.assertEqual(image.build.status, "success")

    def test_custom_hardware_map_backfill(self):
        custom_type = "custom-board-sysupgrade.bin"
        empty_type = "custom-no-board-sysupgrade.bin"
        custom_images = {
            _SINGLE_BOARD_TYPE: {
                "label": "Custom override",
                "boards": ("Custom override",),
            },
            custom_type: {"label": "Custom board", "boards": ("Custom board",)},
            empty_type: {"label": "No board", "boards": ()},
        }
        executor = MigrationExecutor(connection)
        old_apps = executor.loader.project_state(
            (self.app_label, self.migrate_from)
        ).apps
        FirmwareImage = old_apps.get_model(self.app_label, "FirmwareImage")
        build_id = FirmwareImage.objects.get(pk=self.image_pk).build_id
        custom_pk = FirmwareImage.objects.create(
            build_id=build_id,
            type=custom_type,
            file="firmware/fake-custom-board-image.bin",
        ).pk
        empty_pk = FirmwareImage.objects.create(
            build_id=build_id,
            type=empty_type,
            file="firmware/fake-no-board-image.bin",
        ).pk
        # the combined hardware map is populated when hardware.py is imported
        with (
            self.settings(OPENWISP_CUSTOM_OPENWRT_IMAGES=custom_images),
            mock.patch.dict(
                OPENWRT_FIRMWARE_IMAGE_MAP,
                {
                    custom_type: custom_images[custom_type],
                    empty_type: custom_images[empty_type],
                },
            ),
            mock.patch(_MOCK_EXTRACT_DELAY),
            mock.patch(_MOCK_NOTIFY),
            mock.patch(_MOCK_QUEUE_DELAY),
        ):
            call_command("migrate", self.app_label, self.migrate_to, verbosity=0)
        FirmwareImage = apps.get_model(self.app_label, "FirmwareImage")
        with self.subTest("custom-only entry records the custom source"):
            image = FirmwareImage.objects.get(pk=custom_pk)
            self.assertEqual(image.board, "Custom board")
            self.assertEqual(image.source, "custom hardware map")
            self.assertEqual(image.extraction_status, "success")

        with self.subTest("built-in entry takes precedence"):
            image = FirmwareImage.objects.get(pk=self.image_pk)
            self.assertEqual(
                image.board, OPENWRT_FIRMWARE_IMAGE_MAP[_SINGLE_BOARD_TYPE]["boards"][0]
            )
            self.assertEqual(image.source, "hardware map")

        with self.subTest("entry without boards stays unconfirmed"):
            image = FirmwareImage.objects.get(pk=empty_pk)
            self.assertEqual(image.board, "")
            self.assertEqual(image.extraction_status, "unconfirmed")


class TestConvertCompatibleToTextMigration(TransactionTestCase):
    app_label = "firmware_upgrader"
    migrate_from = "0024_firmwareimage_remove_type_choices"
    migrate_to = "0027_firmwareimage_extraction_claimed_at"

    def setUp(self):
        executor = MigrationExecutor(connection)
        self.addCleanup(call_command, "migrate", self.app_label, verbosity=0)
        executor.migrate([(self.app_label, self.migrate_from)])

        old_apps = executor.loader.project_state(
            (self.app_label, self.migrate_from)
        ).apps
        Organization = old_apps.get_model("openwisp_users", "Organization")
        Category = old_apps.get_model(self.app_label, "Category")
        Build = old_apps.get_model(self.app_label, "Build")
        FirmwareImage = old_apps.get_model(self.app_label, "FirmwareImage")

        org = Organization.objects.create(name="test-org", slug="test-org")
        category = Category.objects.create(name="Test Category", organization=org)
        build = Build.objects.create(category=category, version="0.1")

        self.valid_list_pk = FirmwareImage.objects.create(
            build=build, type="t1", file="firmware/1.bin", compatible=["a", "b"]
        ).pk
        self.mixed_items_pk = FirmwareImage.objects.create(
            build=build, type="t2", file="firmware/2.bin", compatible=["a", 123, "b"]
        ).pk
        self.not_a_list_pk = FirmwareImage.objects.create(
            build=build, type="t3", file="firmware/3.bin", compatible="just a string"
        ).pk
        self.malformed_pk = FirmwareImage.objects.create(
            build=build, type="t4", file="firmware/4.bin", compatible=[]
        ).pk
        # bypass the JSONField's own encoding, which would otherwise
        # always produce syntactically valid JSON, to simulate a
        # genuinely corrupted/unparseable stored value. compatible is
        # still a JSONField here (AlterField to TextField happens inside
        # the compatible conversion migration), so SQLite's own JSON_VALID CHECK
        # constraint must be disabled for this one write
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA ignore_check_constraints = 1")
            try:
                cursor.execute(
                    f"UPDATE {self.app_label}_firmwareimage "
                    "SET compatible = %s WHERE id = %s",
                    ["not valid json {{{", self.malformed_pk.hex],
                )
            finally:
                cursor.execute("PRAGMA ignore_check_constraints = 0")

    def test_convert_compatible_to_text(self):
        with self.assertLogs(level="WARNING") as cm:
            call_command("migrate", self.app_label, self.migrate_to, verbosity=0)
        FirmwareImage = apps.get_model(self.app_label, "FirmwareImage")

        with self.subTest("valid list of strings is converted"):
            image = FirmwareImage.objects.get(pk=self.valid_list_pk)
            self.assertEqual(image.compatible, "a\nb")

        with self.subTest("non-string items are dropped and logged"):
            image = FirmwareImage.objects.get(pk=self.mixed_items_pk)
            self.assertEqual(image.compatible, "a\nb")
            self.assertTrue(
                any(f"pk={self.mixed_items_pk}" in msg for msg in cm.output)
            )

        with self.subTest("valid JSON but not a list is left unchanged and logged"):
            image = FirmwareImage.objects.get(pk=self.not_a_list_pk)
            self.assertEqual(image.compatible, '"just a string"')
            self.assertTrue(any(f"pk={self.not_a_list_pk}" in msg for msg in cm.output))

        with self.subTest("unparseable JSON is left unchanged and logged"):
            image = FirmwareImage.objects.get(pk=self.malformed_pk)
            self.assertEqual(image.compatible, "not valid json {{{")
            self.assertTrue(
                any(
                    f"pk={self.malformed_pk}" in msg and "could not parse" in msg
                    for msg in cm.output
                )
            )

    def test_convert_compatible_to_json_reverse(self):
        call_command("migrate", self.app_label, self.migrate_to, verbosity=0)
        executor = MigrationExecutor(connection)
        executor.migrate([(self.app_label, self.migrate_from)])
        old_apps = executor.loader.project_state(
            (self.app_label, self.migrate_from)
        ).apps
        FirmwareImage = old_apps.get_model(self.app_label, "FirmwareImage")
        image = FirmwareImage.objects.get(pk=self.valid_list_pk)
        self.assertEqual(image.compatible, ["a", "b"])


class TestBackfillExtractionStatusMigration(TransactionTestCase):
    app_label = "firmware_upgrader"
    migrate_from = "0020_batchupgradeoperation_initiated_by"
    migrate_to = "0022_backfill_extraction_status"

    def setUp(self):
        cache.delete(_LOCK_KEY)
        self.addCleanup(cache.delete, _LOCK_KEY)
        executor = MigrationExecutor(connection)
        self.addCleanup(call_command, "migrate", self.app_label, verbosity=0)
        executor.migrate([(self.app_label, self.migrate_from)])

        old_apps = executor.loader.project_state(
            (self.app_label, self.migrate_from)
        ).apps
        Organization = old_apps.get_model("openwisp_users", "Organization")
        Category = old_apps.get_model(self.app_label, "Category")
        Build = old_apps.get_model(self.app_label, "Build")
        FirmwareImage = old_apps.get_model(self.app_label, "FirmwareImage")

        org = Organization.objects.create(name="test-org", slug="test-org")
        category = Category.objects.create(name="Test Category", organization=org)
        build = Build.objects.create(category=category, version="0.1")
        self.hardware_map_image_pk = FirmwareImage.objects.create(
            build=build,
            type=_MULTI_BOARD_TYPE,
            file="firmware/fake-legacy-image-1.bin",
        ).pk
        self.custom_type_image_pk = FirmwareImage.objects.create(
            build=build,
            type="custom-locally-derived-type",
            file="firmware/fake-legacy-image-2.bin",
        ).pk

    def test_images_queued_regardless_of_type(self):
        with mock.patch(_MOCK_EXTRACT_DELAY) as mock_extract_delay:
            call_command("migrate", self.app_label, self.migrate_to, verbosity=0)
        queued_pks = {str(call.args[0]) for call in mock_extract_delay.call_args_list}
        self.assertIn(str(self.hardware_map_image_pk), queued_pks)
        self.assertIn(str(self.custom_type_image_pk), queued_pks)

    def test_failed_queueing_releases_lock_and_logs(self):
        with mock.patch(_MOCK_QUEUE_DELAY, side_effect=Exception("broker down")):
            with self.assertLogs(level="ERROR") as cm:
                call_command("migrate", self.app_label, self.migrate_to, verbosity=0)
        self.assertTrue(
            any(
                "Failed to queue legacy unconfirmed firmware image extractions" in msg
                for msg in cm.output
            )
        )
        self.assertIsNone(cache.get(_LOCK_KEY))

    def test_cache_add_failure_does_not_fail_migrate(self):
        with mock.patch.object(
            cache, "add", side_effect=Exception("cache backend unreachable")
        ):
            with self.assertLogs(level="ERROR") as cm:
                call_command("migrate", self.app_label, self.migrate_to, verbosity=0)
        self.assertTrue(
            any(
                "Failed to queue legacy unconfirmed firmware image extractions" in msg
                for msg in cm.output
            )
        )

    def test_cache_delete_failure_during_cleanup_does_not_fail_migrate(self):
        with mock.patch.object(
            cache, "add", side_effect=Exception("cache backend unreachable")
        ), mock.patch.object(
            cache, "delete", side_effect=Exception("cache backend unreachable")
        ):
            with self.assertLogs(level="WARNING") as cm:
                call_command("migrate", self.app_label, self.migrate_to, verbosity=0)
        self.assertTrue(
            any("Failed to release queue_unconfirmed lock" in msg for msg in cm.output)
        )

    def test_queueing_skipped_when_lock_already_held(self):
        cache.add(_LOCK_KEY, True, timeout=60)
        with mock.patch(_MOCK_QUEUE_DELAY) as mock_delay:
            call_command("migrate", self.app_label, self.migrate_to, verbosity=0)
            mock_delay.assert_not_called()
