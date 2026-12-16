import importlib
import io
import uuid
from contextlib import redirect_stdout
from datetime import timedelta
from unittest import mock
from unittest.mock import MagicMock, patch

import swapper
from celery.exceptions import Retry
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from openwisp_controller.connection.exceptions import NoWorkingDeviceConnectionError
from openwisp_utils.tests import capture_any_output

from .. import settings as app_settings
from ..exceptions import (
    ReconnectionFailed,
    RecoverableFailure,
    UpgradeAborted,
    UpgradeCancelled,
)
from ..hardware import FIRMWARE_IMAGE_MAP, REVERSE_FIRMWARE_IMAGE_MAP
from ..swapper import load_model
from ..tasks import upgrade_firmware
from ..upgraders.openwrt import OpenWrt
from .base import TestUpgraderMixin, time_travel

Group = swapper.load_model("openwisp_users", "Group")
BatchUpgradeOperation = load_model("BatchUpgradeOperation")
Build = load_model("Build")
Category = load_model("Category")
DeviceFirmware = load_model("DeviceFirmware")
FirmwareImage = load_model("FirmwareImage")
UpgradeOperation = load_model("UpgradeOperation")
DeviceConnection = swapper.load_model("connection", "DeviceConnection")
Credentials = swapper.load_model("connection", "Credentials")
Device = swapper.load_model("config", "Device")
Location = swapper.load_model("geo", "Location")
DeviceLocation = swapper.load_model("geo", "DeviceLocation")


class TestModels(TestUpgraderMixin, TestCase):
    app_label = "openwisp_firmware_upgrader"
    os = "OpenWrt 19.07-SNAPSHOT r11061-6ffd4d8a4d"
    image_type = REVERSE_FIRMWARE_IMAGE_MAP["YunCore XD3200"]

    def test_category_str(self):
        c = Category(name="WiFi Hotspot")
        self.assertEqual(str(c), c.name)

    def test_build_str(self):
        c = self._create_category()
        b = Build(category=c, version="0.1")
        self.assertIn(c.name, str(b))
        self.assertIn(b.version, str(b))

    def test_build_str_no_category(self):
        b = Build()
        self.assertIsNotNone(str(b))

    def test_build_clean(self):
        org = self._get_org()
        cat1 = self._get_category(organization=org)
        cat2 = self._create_category(name="New category", organization=org)
        b1 = self._create_build(organization=org, category=cat1, os=self.os)

        with self.subTest("validation error should be raised"):
            try:
                self._create_build(organization=org, category=cat2, os=self.os)
            except ValidationError as e:
                self.assertIn("os", e.message_dict)
            else:
                self.fail("ValidationError not raised")

        with self.subTest("1 build object expected"):
            self.assertEqual(Build.objects.count(), 1)

        with self.subTest("validating the same object again should work"):
            b1.full_clean()

        with self.subTest("validation error should be raised on empty category"):
            try:
                b2 = self._create_build(
                    os=self.os + "_2", version="0.2", organization=org
                )
                b2.category = None
                b2.full_clean()
            except ValidationError as e:
                self.assertIn("category", e.message_dict)
            else:
                self.fail("ValidationError not raised when build category is empty")

    def test_fw_str(self):
        fw = self._create_firmware_image()
        self.assertIn(str(fw.build), str(fw))
        self.assertIn(fw.build.category.name, str(fw))

    def test_fw_str_new(self):
        fw = FirmwareImage()
        self.assertIsNotNone(str(fw))

    def test_fw_auto_type(self):
        fw = self._create_firmware_image(type="")
        self.assertEqual(fw.type, self.TPLINK_4300_IMAGE)

    def test_device_firmware_multitenancy(self):
        device_fw = self._create_device_firmware()
        org2 = self._create_org(name="org2")
        shared_image = self._create_firmware_image(organization=None)
        org2_image = self._create_firmware_image(organization=org2)

        with self.subTest("Test with firmware from another organization"):
            device_fw.image = org2_image
            with self.assertRaises(ValidationError) as context:
                device_fw.full_clean()
            self.assertEqual(
                context.exception.message_dict["image"][0],
                "The organization of the image doesn't match the organization of the device",
            )

        with self.subTest("Test with shared firmware"):
            device_fw.image = shared_image
            try:
                device_fw.full_clean()
                device_fw.save()
            except Exception as error:
                self.fail("Test failed with error: {}".format(error))

    def test_device_fw_image_changed(self, *args):
        with mock.patch(
            f"{self.app_label}.models.UpgradeOperation.upgrade", return_value=None
        ):
            device_fw = DeviceFirmware()
            self.assertIsNone(device_fw._old_image)
            # save
            device_fw = self._create_device_firmware(upgrade=False)
            self.assertEqual(device_fw._old_image, device_fw.image)
            self.assertEqual(UpgradeOperation.objects.count(), 0)
            # init
            device_fw = DeviceFirmware.objects.first()
            self.assertEqual(device_fw._old_image, device_fw.image)
            # change
            build2 = self._create_build(
                category=device_fw.image.build.category, version="0.2"
            )
            fw2 = self._create_firmware_image(build=build2, type=device_fw.image.type)
            old_image = device_fw.image
            device_fw.image = fw2
            self.assertNotEqual(device_fw._old_image, device_fw.image)
            self.assertEqual(device_fw._old_image, old_image)
            device_fw.full_clean()
            device_fw.save()
            self.assertEqual(UpgradeOperation.objects.count(), 1)
            self.assertEqual(BatchUpgradeOperation.objects.count(), 0)

    def test_device_fw_created(self, *args):
        with mock.patch(
            f"{self.app_label}.models.UpgradeOperation.upgrade", return_value=None
        ):
            self._create_device_firmware(upgrade=True)
            self.assertEqual(UpgradeOperation.objects.count(), 1)
            self.assertEqual(BatchUpgradeOperation.objects.count(), 0)

    def test_device_fw_image_saved_not_installed(self, *args):
        with mock.patch(
            f"{self.app_label}.models.UpgradeOperation.upgrade", return_value=None
        ):
            device_fw = DeviceFirmware()
            self.assertIsNone(device_fw._old_image)
            # save
            device_fw = self._create_device_firmware(upgrade=False, installed=False)
            self.assertEqual(device_fw._old_image, device_fw.image)
            self.assertEqual(UpgradeOperation.objects.count(), 0)
            device_fw.full_clean()
            device_fw.save()
            self.assertEqual(UpgradeOperation.objects.count(), 1)
            self.assertEqual(BatchUpgradeOperation.objects.count(), 0)

    def test_device_fw_no_connection(self):
        try:
            self._create_device_firmware(device_connection=False)
        except ValidationError as e:
            self.assertIn("related connection", str(e))
        else:
            self.fail("ValidationError not raised")

    def test_device_fw_save_after_credentials_removed(self):
        """Regression test for #250."""
        device_fw = self._create_device_firmware(installed=True)
        device_fw.device.deviceconnection_set.all().delete()
        device_fw.full_clean()
        uo_count = UpgradeOperation.objects.count()
        device_fw.save(upgrade=False)
        self.assertEqual(UpgradeOperation.objects.count(), uo_count)

    def test_device_fw_uninstalled_without_credentials_rejected(self):
        """Reject saves that would start an upgrade with no credentials."""
        device_fw = self._create_device_firmware(installed=False)
        device_fw.device.deviceconnection_set.all().delete()
        with self.assertRaises(ValidationError) as ctx:
            device_fw.full_clean()
        self.assertIn("related connection", str(ctx.exception))

    def test_device_firmware_missing_required_fields(self):
        with self.assertRaises(ValidationError) as cm:
            DeviceFirmware().full_clean()
        self.assertIn("device", cm.exception.message_dict)
        self.assertIn("image", cm.exception.message_dict)

    def test_invalid_board(self):
        image = FIRMWARE_IMAGE_MAP[self.TPLINK_4300_IMAGE]
        boards = image["boards"]
        del image["boards"]
        err = None
        try:
            self._create_firmware_image()
        except ValidationError as e:
            err = e
        image["boards"] = boards
        if err:
            self.assertIn("type", err.message_dict)
            self.assertIn("not find boards", str(err))
        else:
            self.fail("ValidationError not raised")

    def test_custom_image_type_present(self):
        t = FirmwareImage._meta.get_field("type")
        custom_images = app_settings.CUSTOM_OPENWRT_IMAGES
        self.assertEqual(t.choices[0][0], custom_images[0][0])

    def test_device_firmware_image_invalid_model(self):
        device_fw = self._create_device_firmware()
        different_img = self._create_firmware_image(
            build=device_fw.image.build, type=self.TPLINK_4300_IL_IMAGE
        )
        try:
            device_fw.image = different_img
            device_fw.full_clean()
        except ValidationError as e:
            self.assertIn("model do not match", str(e))
        else:
            self.fail("ValidationError not raised")

    def test_upgrade_operation_invalid_upgrade_options(self):
        device_fw = self._create_device_firmware()
        uo = UpgradeOperation(
            device=device_fw.device,
            image=device_fw.image,
        )
        with self.subTest("Test using invalid options"):
            uo.upgrade_options = {"invalid": True}
            with self.assertRaises(ValidationError) as error:
                uo.full_clean()
            self.assertEqual(
                error.exception.message_dict["__all__"],
                ["The upgrade options are invalid"],
            )

        with self.subTest("Test using mutually exclusive options"):
            uo.upgrade_options = {"c": True, "n": True}
            with self.assertRaises(ValidationError) as error:
                uo.full_clean()
            self.assertEqual(
                error.exception.message_dict["upgrade_options"],
                ['The "-n" and "-c" options cannot be used together'],
            )

            uo.upgrade_options = {"o": True, "n": True}
            with self.assertRaises(ValidationError) as error:
                uo.full_clean()
            self.assertEqual(
                error.exception.message_dict["upgrade_options"],
                ['The "-n" and "-o" options cannot be used together'],
            )

    def test_upgrade_operation_credentials_removed(self):
        """Regression test for #250."""
        device_fw = self._create_device_firmware()
        device = device_fw.device
        uo = UpgradeOperation(
            device=device,
            image=device_fw.image,
            upgrade_options={"n": True},
        )
        device.deviceconnection_set.all().delete()
        with self.assertRaises(ValidationError) as ctx:
            uo.full_clean()
        self.assertIn("connection", str(ctx.exception).lower())

    def test_upgrade_operation_log_line(self):
        device_fw = self._create_device_firmware()
        uo = UpgradeOperation(device=device_fw.device, image=device_fw.image)
        uo.log_line("line1", save=False)
        uo.log_line("line2", save=False)
        self.assertEqual(uo.log, "line1\nline2")
        try:
            uo.refresh_from_db()
        except UpgradeOperation.DoesNotExist:
            pass
        else:
            self.fail("item has been saved")

    def test_upgrade_operation_log_line_save(self):
        device_fw = self._create_device_firmware()
        uo = UpgradeOperation(device=device_fw.device, image=device_fw.image)
        uo.log_line("line1")
        uo.log_line("line2")
        uo.refresh_from_db()
        self.assertEqual(uo.log, "line1\nline2")

    def test_upgrade_operation_progress_persist_after_organization_disabled(self):
        device_fw = self._create_device_firmware()
        uo = UpgradeOperation(device=device_fw.device, image=device_fw.image)
        uo.full_clean()
        uo.save()
        org = device_fw.device.organization
        org.is_active = False
        org.save(update_fields=["is_active"])
        uo.log_line("line1")
        uo.update_progress(50)
        uo.refresh_from_db()
        self.assertEqual(uo.log, "line1")
        self.assertEqual(uo.progress, 50)

    def test_upgrade_operation_update_progress(self):
        self._create_device_firmware(upgrade=True)
        uo = UpgradeOperation.objects.first()

        with self.subTest("Valid progress update to 50"):
            uo.update_progress(50)
            self.assertEqual(uo.progress, 50)

        with self.subTest("Valid progress update to 0"):
            uo.update_progress(0)
            self.assertEqual(uo.progress, 0)

        with self.subTest("Valid progress update to 100"):
            uo.update_progress(100)
            self.assertEqual(uo.progress, 100)

        with self.subTest("Invalid progress: non-numeric string"):
            with self.assertRaises(ValidationError) as context:
                uo.update_progress("50")
            self.assertEqual(
                context.exception.message, "Progress must be numeric, got <class 'str'>"
            )

        with self.subTest("Invalid progress: negative value"):
            with self.assertRaises(ValidationError) as context:
                uo.update_progress(-1)
            self.assertEqual(
                context.exception.message, "Progress must be between 0-100, got -1"
            )

        with self.subTest("Invalid progress: value over 100"):
            with self.assertRaises(ValidationError) as context:
                uo.update_progress(101)
            self.assertEqual(
                context.exception.message, "Progress must be between 0-100, got 101"
            )

        with self.subTest("Float value gets converted to int"):
            uo.update_progress(75.7)
            self.assertEqual(uo.progress, 75)

    def test_upgrade_operation_aborts_when_device_deactivated_before_worker_runs(self):
        device_fw = self._create_device_firmware()
        operation = UpgradeOperation(device=device_fw.device, image=device_fw.image)
        operation.full_clean()
        operation.save()
        device_fw.device.deactivate()
        with mock.patch.object(DeviceConnection, "get_working_connection") as mocked:
            operation.upgrade()
        mocked.assert_not_called()
        operation.refresh_from_db()
        self.assertEqual(operation.status, "aborted")
        self.assertIn("deactivated", operation.log)

    def test_upgrade_operation_aborts_when_organization_disabled_before_worker_runs(
        self,
    ):
        device_fw = self._create_device_firmware()
        operation = UpgradeOperation(device=device_fw.device, image=device_fw.image)
        operation.full_clean()
        operation.save()
        org = device_fw.device.organization
        org.is_active = False
        org.save(update_fields=["is_active"])
        with mock.patch.object(DeviceConnection, "get_working_connection") as mocked:
            operation.upgrade()
        mocked.assert_not_called()
        operation.refresh_from_db()
        self.assertEqual(operation.status, "aborted")
        self.assertIn("disabled", operation.log)

    def test_concurrent_cancellation_race_condition(self):
        """Test that concurrent cancellation attempts don't cause errors."""
        self._create_device_firmware(upgrade=True)
        uo = UpgradeOperation.objects.first()
        with mock.patch.object(uo, "save"):
            # First call succeeds
            uo.cancel()
            # Second call should raise ValueError (already cancelled)
            with self.assertRaises(ValueError):
                uo.cancel()

    def test_permissions(self):
        admin = Group.objects.get(name="Administrator")
        operator = Group.objects.get(name="Operator")

        admin_permissions = [
            p["codename"] for p in admin.permissions.values("codename")
        ]
        operator_permissions = [
            p["codename"] for p in operator.permissions.values("codename")
        ]

        operators_read_only_admins_manage = [
            "build",
            "devicefirmware",
            "firmwareimage",
            "batchupgradeoperation",
            "upgradeoperation",
        ]
        admins_can_manage = ["category"]
        manage_operations = ["add", "change", "delete"]

        for action in manage_operations:
            for model_name in admins_can_manage:
                codename = "{}_{}".format(action, model_name)
                self.assertIn(codename, admin_permissions)
                self.assertNotIn(codename, operator_permissions)

        for model_name in operators_read_only_admins_manage:
            codename = "view_{}".format(model_name)
            self.assertIn(codename, operator_permissions)

            for action in manage_operations:
                codename = "{}_{}".format(action, model_name)
                self.assertIn(codename, admin_permissions)

    @capture_any_output()
    def test_create_for_device_validation_error(self):
        device_fw = self._create_device_firmware()
        device_fw.image.build.os = device_fw.device.os
        device_fw.image.build.save()
        result = DeviceFirmware.create_for_device(device_fw.device)
        self.assertIsNone(result)

    def test_upgrade_operation_retention_on_image_delete(self):
        device_fw = self._create_device_firmware()
        uo = UpgradeOperation.objects.create(
            device=device_fw.device, image=device_fw.image
        )
        FirmwareImage.objects.get(pk=device_fw.image.pk).delete()
        self.assertEqual(UpgradeOperation.objects.get(pk=uo.pk).image, None)

    def test_commit_result_updates_modified(self):
        device_fw = self._create_device_firmware()
        uo = UpgradeOperation.objects.create(
            device=device_fw.device, image=device_fw.image, status="in-progress"
        )
        stale = timezone.now() - timedelta(hours=1)
        UpgradeOperation.objects.filter(pk=uo.pk).update(modified=stale)
        uo.refresh_from_db()
        uo.status = "success"
        self.assertTrue(uo._commit_result())
        uo.refresh_from_db()
        self.assertGreater(uo.modified, stale)

    def test_delete_firmware_image_file(self):
        file_storage_backend = FirmwareImage.file.field.storage

        with self.subTest("Test deleting object deletes file"):
            image = self._create_firmware_image()
            file_name = image.file.name
            image.delete()
            self.assertEqual(file_storage_backend.exists(file_name), False)

        with self.subTest("Test deleting object with a deleted file"):
            image = self._create_firmware_image()
            file_name = image.file.name
            # Delete the file from the storage backend before
            # deleting the object
            file_storage_backend.delete(file_name)
            self.assertNotEqual(image.file, None)
            image.delete()

    @patch("django.db.transaction.on_commit")
    @patch.object(FirmwareImage, "objects")
    def test_schedule_firmware_file_deletion_with_files(
        self, mock_fw_image_manager, mock_on_commit
    ):
        mock_image1 = MagicMock()
        mock_image1.file.name = "build/123/image1.bin"
        mock_image2 = MagicMock()
        mock_image2.file.name = "build/123/image2.bin"
        mocked_qs_result = MagicMock()
        mocked_qs_result.iterator.return_value = [mock_image1, mock_image2]
        mock_fw_image_manager.filter.return_value = mocked_qs_result
        FirmwareImage.schedule_firmware_file_deletion(build__id=123)
        mock_fw_image_manager.filter.assert_called_once_with(build__id=123)
        mock_on_commit.assert_called_once()
        # The actual partial function call is complex to test directly,
        # but we can verify it was called with the right pattern
        call_args = mock_on_commit.call_args[0][0]
        self.assertIsNotNone(call_args)

    @patch("django.db.transaction.on_commit")
    @patch.object(FirmwareImage, "objects")
    def test_schedule_firmware_file_deletion_no_files(
        self, mock_fw_image_manager, mock_on_commit
    ):
        mocked_qs_result = MagicMock()
        mocked_qs_result.iterator.return_value = []
        mock_fw_image_manager.filter.return_value = mocked_qs_result
        FirmwareImage.schedule_firmware_file_deletion(build__id=123)
        mock_on_commit.assert_not_called()

    @patch("django.db.transaction.on_commit")
    @patch.object(FirmwareImage, "objects")
    def test_schedule_firmware_file_deletion_files_without_names(
        self, mock_fw_image_manager, mock_on_commit
    ):
        mock_image1 = MagicMock()
        mock_image1.file.name = "build/123/image1.bin"
        mock_image2 = MagicMock()
        mock_image2.file.name = None  # No file name
        mock_image3 = MagicMock()
        mock_image3.file.name = ""  # Empty file name
        mocked_qs_result = MagicMock()
        mocked_qs_result.iterator.return_value = [
            mock_image1,
            mock_image2,
            mock_image3,
        ]
        mock_fw_image_manager.filter.return_value = mocked_qs_result
        FirmwareImage.schedule_firmware_file_deletion(category__id=456)
        mock_fw_image_manager.filter.assert_called_once_with(category__id=456)
        # Should still call transaction.on_commit because image1 has a valid file name
        mock_on_commit.assert_called_once()

    @patch("openwisp_firmware_upgrader.base.models.logger")
    @patch.object(FirmwareImage.file.field, "storage")
    def test_remove_file_success(self, mock_storage, mock_logger):
        mock_storage.listdir.return_value = ([], [])  # Empty directory
        result = FirmwareImage._remove_file("build/123/firmware.bin")
        self.assertTrue(result)
        mock_storage.delete.assert_any_call("build/123/firmware.bin")
        mock_storage.delete.assert_any_call("build/123")
        mock_logger.info.assert_any_call(
            "Deleted firmware file: %s", "build/123/firmware.bin"
        )
        mock_logger.info.assert_any_call("Deleted empty directory: %s", "build/123")
        self.assertEqual(mock_storage.delete.call_count, 2)

    @patch("openwisp_firmware_upgrader.base.models.logger")
    @patch.object(FirmwareImage.file.field, "storage")
    def test_remove_file_non_empty_directory(self, mock_storage, mock_logger):
        mock_storage.listdir.return_value = (["subdir"], ["other_file.bin"])
        result = FirmwareImage._remove_file("build/123/firmware.bin")
        self.assertTrue(result)
        mock_storage.delete.assert_called_once_with("build/123/firmware.bin")
        mock_logger.info.assert_called_once_with(
            "Deleted firmware file: %s", "build/123/firmware.bin"
        )
        mock_logger.debug.assert_called_once_with(
            "Directory %s is not empty, skipping deletion", "build/123"
        )

    @patch("openwisp_firmware_upgrader.base.models.logger")
    @patch.object(FirmwareImage.file.field, "storage")
    def test_remove_file_file_deletion_failure(self, mock_storage, mock_logger):
        mock_storage.delete.side_effect = Exception("Storage error")
        result = FirmwareImage._remove_file("build/123/firmware.bin")
        self.assertFalse(result)
        mock_storage.delete.assert_called_once_with("build/123/firmware.bin")
        mock_logger.error.assert_called_once_with(
            "Error deleting firmware file %s: %s",
            "build/123/firmware.bin",
            "Storage error",
        )
        mock_logger.info.assert_not_called()

    @patch("openwisp_firmware_upgrader.base.models.logger")
    @patch.object(FirmwareImage.file.field, "storage")
    def test_remove_file_directory_listing_failure(self, mock_storage, mock_logger):
        mock_storage.listdir.side_effect = Exception("Directory access error")
        result = FirmwareImage._remove_file("build/123/firmware.bin")
        self.assertTrue(result)  # File deletion succeeded, directory cleanup failed
        mock_storage.delete.assert_called_once_with("build/123/firmware.bin")
        mock_logger.info.assert_called_once_with(
            "Deleted firmware file: %s", "build/123/firmware.bin"
        )
        mock_logger.error.assert_called_once_with(
            "Could not delete directory %s: %s", "build/123", "Directory access error"
        )

    @patch("openwisp_firmware_upgrader.base.models.logger")
    @patch.object(FirmwareImage.file.field, "storage")
    def test_remove_file_directory_not_found(self, mock_storage, mock_logger):
        mock_storage.listdir.side_effect = FileNotFoundError("Directory not found")
        result = FirmwareImage._remove_file("build/123/firmware.bin")
        self.assertTrue(result)  # File deletion succeeded
        mock_storage.delete.assert_called_once_with("build/123/firmware.bin")
        mock_logger.info.assert_called_once_with(
            "Deleted firmware file: %s", "build/123/firmware.bin"
        )
        # Expecting debug, not error
        mock_logger.debug.assert_called_once_with(
            "Directory %s already removed", "build/123"
        )
        mock_logger.error.assert_not_called()

    @patch("openwisp_firmware_upgrader.base.models.logger")
    @patch.object(FirmwareImage.file.field, "storage")
    def test_remove_file_directory_deletion_failure(self, mock_storage, mock_logger):
        mock_storage.listdir.return_value = ([], [])  # Empty directory
        mock_storage.delete.side_effect = [None, Exception("Directory deletion error")]
        result = FirmwareImage._remove_file("build/123/firmware.bin")
        self.assertTrue(result)  # File deletion succeeded, directory cleanup failed
        mock_logger.info.assert_called_once_with(
            "Deleted firmware file: %s", "build/123/firmware.bin"
        )
        mock_logger.error.assert_called_once_with(
            "Could not delete directory %s: %s", "build/123", "Directory deletion error"
        )

    @patch("openwisp_firmware_upgrader.base.models.logger")
    @patch.object(FirmwareImage.file.field, "storage")
    def test_remove_file_root_directory(self, mock_storage, mock_logger):
        result = FirmwareImage._remove_file("firmware.bin")
        self.assertTrue(result)
        mock_storage.delete.assert_called_once_with("firmware.bin")
        # Expecting directory cleanup is skipped
        mock_storage.listdir.assert_not_called()
        mock_logger.info.assert_called_once_with(
            "Deleted firmware file: %s", "firmware.bin"
        )

    def test_batch_upgrade_disabled_organization(self):
        env = self._create_upgrade_env()
        org = env["category"].organization
        org.is_active = False
        org.save(update_fields=["is_active"])
        with self.assertRaises(ValidationError) as cm:
            env["build2"].batch_upgrade(firmwareless=False)
        self.assertIn(
            "Firmware upgrades are not allowed for disabled organizations.",
            str(cm.exception),
        )
        self.assertEqual(BatchUpgradeOperation.objects.count(), 0)

    def test_batch_upgrade_operation_str(self):
        build = self._create_build()
        batch = BatchUpgradeOperation.objects.create(build=build)
        expected = f"{build} ({timezone.localtime(batch.created).strftime('%Y-%m-%d %H:%M:%S')})"
        self.assertEqual(str(batch), expected)

    def test_batch_loaded_from_database_tracks_status(self):
        batch = BatchUpgradeOperation.objects.create(build=self._create_build())
        loaded = BatchUpgradeOperation.objects.get(pk=batch.pk)
        self.assertEqual(loaded.status, batch.status)
        self.assertEqual(loaded._previous_status, batch.status)

    def test_upgrade_operation_str(self):
        with mock.patch(
            f"{self.app_label}.models.UpgradeOperation.upgrade", return_value=None
        ):
            self._create_device_firmware(upgrade=True)
        uo = UpgradeOperation.objects.first()
        expected = f"{uo.device} ({timezone.localtime(uo.created).strftime('%Y-%m-%d %H:%M:%S')})"
        self.assertEqual(str(uo), expected)

    def test_persistence_defaults(self):
        build = self._create_build()
        batch = BatchUpgradeOperation(build=build)
        self.assertTrue(batch.is_persistent)

        device_fw = self._create_device_firmware()
        uo = UpgradeOperation(device=device_fw.device, image=device_fw.image)
        self.assertFalse(uo.is_persistent)
        self.assertEqual(uo.retry_count, 0)
        self.assertIsNone(uo.next_retry_at)

    def test_batch_persistence_propagation(self):
        device_fw = self._create_device_firmware()
        build = device_fw.image.build
        with mock.patch.object(UpgradeOperation, "upgrade", return_value=None):
            with self.subTest("is_persistent=True batch propagates True to child"):
                batch = BatchUpgradeOperation.objects.create(
                    build=build, is_persistent=True
                )
                op = device_fw.create_upgrade_operation(batch, upgrade_options={})
                self.assertTrue(op.is_persistent)
                self.assertEqual(op.batch, batch)

            with self.subTest("is_persistent=False batch propagates False to child"):
                batch = BatchUpgradeOperation.objects.create(
                    build=build, is_persistent=False
                )
                op = device_fw.create_upgrade_operation(batch, upgrade_options={})
                self.assertFalse(op.is_persistent)

            with self.subTest("no batch keeps the per-operation default False"):
                op = device_fw.create_upgrade_operation(batch=None, upgrade_options={})
                self.assertFalse(op.is_persistent)
                self.assertIsNone(op.batch)

    def test_operation_persistence_immutable(self):
        device_fw = self._create_device_firmware()
        with mock.patch.object(UpgradeOperation, "upgrade", return_value=None):
            op = device_fw.create_upgrade_operation(batch=None, upgrade_options={})
        op.is_persistent = True
        with self.assertRaises(ValidationError) as ctx:
            op.full_clean()
        self.assertIn("is_persistent", ctx.exception.message_dict)
        self.assertIn(
            "after the upgrade operation has been saved",
            str(ctx.exception.message_dict["is_persistent"][0]),
        )

    def test_batch_persistence_immutable(self):
        build = self._create_build()
        batch = BatchUpgradeOperation.objects.create(build=build, is_persistent=True)

        with self.subTest("changing is_persistent while batch is idle is allowed"):
            batch.is_persistent = False
            batch.full_clean()

        with self.subTest("changing is_persistent after launch raises"):
            batch.refresh_from_db()
            batch.status = "in-progress"
            batch.save()
            batch.is_persistent = False
            with self.assertRaises(ValidationError) as ctx:
                batch.full_clean()
            self.assertIn("is_persistent", ctx.exception.message_dict)
            self.assertIn(
                "after the mass upgrade has started",
                str(ctx.exception.message_dict["is_persistent"][0]),
            )

    def test_unsaved_full_clean(self):
        """Regression: full_clean() on a brand-new UUID-pk instance must not query for a stored value."""
        device_fw = self._create_device_firmware()

        with self.subTest("brand-new UpgradeOperation"):
            op = UpgradeOperation(device=device_fw.device, image=device_fw.image)
            self.assertTrue(op._state.adding)
            with self.assertNumQueries(3):
                op.full_clean()

        with self.subTest("brand-new BatchUpgradeOperation"):
            batch = BatchUpgradeOperation(build=device_fw.image.build)
            self.assertTrue(batch._state.adding)
            with self.assertNumQueries(4):
                batch.full_clean()

    def test_scheduled_at_and_firmwareless_defaults(self):
        batch = BatchUpgradeOperation(build=self._create_build())
        self.assertIsNone(batch.scheduled_at)
        self.assertFalse(batch.firmwareless)

    def test_scheduled_status_choice(self):
        self.assertIn("scheduled", dict(BatchUpgradeOperation.STATUS_CHOICES))
        batch = BatchUpgradeOperation.objects.create(
            build=self._create_build(), status="scheduled"
        )
        batch.refresh_from_db()
        self.assertEqual(batch.status, "scheduled")

    def test_scheduled_editability_guard(self):
        build = self._create_build()
        other_build = self._create_build(version="0.2", os="OpenWrt 21.03")
        batch = BatchUpgradeOperation.objects.create(
            build=build,
            status="scheduled",
            scheduled_at=timezone.now() + timedelta(days=1),
        )
        with self.subTest("schedule and targeting editable while scheduled"):
            batch.scheduled_at = timezone.now() + timedelta(hours=1)
            batch.firmwareless = True
            batch.full_clean()

        with self.subTest("build frozen while scheduled"):
            batch.refresh_from_db()
            batch.build = other_build
            with self.assertRaises(ValidationError) as ctx:
                batch.full_clean()
            self.assertEqual(
                ctx.exception.message_dict["build"],
                [
                    "The build cannot be changed once the mass upgrade has been scheduled or started"
                ],
            )

        with self.subTest("upgrade_options frozen while scheduled"):
            batch.refresh_from_db()
            batch.upgrade_options = {"reboot": True}
            with self.assertRaises(ValidationError) as ctx:
                batch._validate_scheduled_editability(batch._fetch_stored_row())
            self.assertEqual(
                ctx.exception.message_dict["upgrade_options"],
                [
                    "The upgrade options cannot be changed once the mass upgrade "
                    "has been scheduled or started"
                ],
            )

        with self.subTest("schedule frozen when launching in the same edit"):
            batch.refresh_from_db()
            batch.status = "in-progress"
            batch.scheduled_at = timezone.now() + timedelta(days=2)
            with self.assertRaises(ValidationError) as ctx:
                batch.full_clean()
            self.assertEqual(
                ctx.exception.message_dict["scheduled_at"],
                [
                    "The scheduled time cannot be changed after the mass upgrade has started"
                ],
            )

        with self.subTest("all guarded fields frozen once in-progress"):
            batch.refresh_from_db()
            batch.status = "in-progress"
            batch.save(update_fields=["status"])
            batch.scheduled_at = timezone.now() + timedelta(days=2)
            with self.assertRaises(ValidationError) as ctx:
                batch.full_clean()
            self.assertEqual(
                ctx.exception.message_dict["scheduled_at"],
                [
                    "The scheduled time cannot be changed after the mass upgrade has started"
                ],
            )
            batch.refresh_from_db()
            batch.firmwareless = True
            with self.assertRaises(ValidationError) as ctx:
                batch.full_clean()
            self.assertEqual(
                ctx.exception.message_dict["firmwareless"],
                [
                    "The firmwareless option cannot be changed after the mass upgrade has started"
                ],
            )
            batch.refresh_from_db()
            batch.build = other_build
            with self.assertRaises(ValidationError) as ctx:
                batch.full_clean()
            self.assertEqual(
                ctx.exception.message_dict["build"],
                [
                    "The build cannot be changed once the mass upgrade has been scheduled or started"
                ],
            )

    def test_reschedule_unchanged_time_not_rejected_when_near_due(self):
        build = self._create_build()
        future = (
            timezone.now() + timedelta(seconds=app_settings.SCHEDULE_MIN_DELAY + 120)
        ).replace(second=45, microsecond=123456)
        batch = BatchUpgradeOperation(
            build=build, status="scheduled", scheduled_at=future
        )
        batch.full_clean()
        batch.save()
        near_due = batch.scheduled_at - timedelta(
            seconds=app_settings.SCHEDULE_MIN_DELAY - 60
        )
        with time_travel(near_due):
            batch.refresh_from_db()
            batch.scheduled_at = batch.scheduled_at.replace(second=0, microsecond=0)
            batch.full_clean()
            self.assertEqual(batch.scheduled_at, future)

    def test_is_persistent_editable_while_scheduled(self):
        batch = BatchUpgradeOperation.objects.create(
            build=self._create_build(),
            status="scheduled",
            scheduled_at=timezone.now() + timedelta(days=1),
            is_persistent=True,
        )
        with self.subTest("editable while scheduled"):
            batch.is_persistent = False
            batch.full_clean()
        with self.subTest("frozen once in-progress"):
            batch.refresh_from_db()
            batch.status = "in-progress"
            batch.save(update_fields=["status"])
            batch.is_persistent = False
            with self.assertRaises(ValidationError) as ctx:
                batch.full_clean()
            self.assertIn("is_persistent", ctx.exception.message_dict)

    def test_calculate_and_update_status_preserves_scheduled(self):
        batch = BatchUpgradeOperation.objects.create(
            build=self._create_build(), status="scheduled"
        )
        new_status, stats = batch.calculate_and_update_status()
        self.assertEqual(new_status, "scheduled")
        for key in ("completed", "total_operations", "pending"):
            self.assertIn(key, stats)
        batch.refresh_from_db()
        self.assertEqual(batch.status, "scheduled")

    @mock.patch.object(app_settings, "SCHEDULE_MIN_DELAY", 600)
    @mock.patch.object(app_settings, "SCHEDULE_MAX_HORIZON", 15552000)
    def test_validate_schedule_bounds(self):
        batch = BatchUpgradeOperation(build=self._create_build())
        now = timezone.now()
        with self.subTest("None is a no-op"):
            batch.scheduled_at = None
            batch._validate_schedule(None)
        with self.subTest("a time in the past is rejected"):
            batch.scheduled_at = now - timedelta(minutes=5)
            with self.assertRaises(ValidationError) as ctx:
                batch._validate_schedule(None)
            self.assertIn("scheduled_at", ctx.exception.message_dict)
            self.assertEqual(
                ctx.exception.message_dict["scheduled_at"],
                ["The scheduled time must be at least 10 minutes in the future."],
            )
        with self.subTest("inside the minimum delay is rejected"):
            batch.scheduled_at = now + timedelta(
                seconds=app_settings.SCHEDULE_MIN_DELAY - 60
            )
            with self.assertRaises(ValidationError) as ctx:
                batch._validate_schedule(None)
            self.assertEqual(
                ctx.exception.message_dict["scheduled_at"],
                ["The scheduled time must be at least 10 minutes in the future."],
            )
        with self.subTest("beyond the maximum horizon is rejected"):
            batch.scheduled_at = now + timedelta(
                seconds=app_settings.SCHEDULE_MAX_HORIZON + 86400
            )
            with self.assertRaises(ValidationError) as ctx:
                batch._validate_schedule(None)
            self.assertEqual(
                ctx.exception.message_dict["scheduled_at"],
                ["The scheduled time cannot be more than 180 days in the future."],
            )
        with self.subTest("a single-day horizon uses the singular form"):
            with mock.patch.object(app_settings, "SCHEDULE_MAX_HORIZON", 86400):
                batch.scheduled_at = now + timedelta(days=2)
                with self.assertRaises(ValidationError) as ctx:
                    batch._validate_schedule(None)
                self.assertEqual(
                    ctx.exception.message_dict["scheduled_at"],
                    ["The scheduled time cannot be more than 1 day in the future."],
                )
        with self.subTest("a valid future time passes"):
            batch.scheduled_at = now + timedelta(hours=1)
            batch._validate_schedule(None)

    def test_batch_upgrade_schedule_fork(self):
        scheduled_build = self._create_device_firmware().image.build
        immediate_image = self._create_firmware_image(
            build=self._create_build(
                category=self._create_category(
                    name="Immediate Category",
                    organization=self._create_org(name="immediate-org"),
                )
            )
        )
        self._create_device_firmware(image=immediate_image)
        immediate_build = immediate_image.build
        future = timezone.now() + timedelta(hours=2)
        with self.subTest("scheduled batch is saved as scheduled, not dispatched"):
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                batch = scheduled_build.batch_upgrade(
                    firmwareless=True, scheduled_at=future
                )
            self.assertEqual(batch.status, "scheduled")
            self.assertTrue(batch.firmwareless)
            self.assertEqual(batch.scheduled_at, future)
            self.assertEqual(callbacks, [])

        with self.subTest("immediate batch is dispatched on commit"):
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                batch = immediate_build.batch_upgrade(firmwareless=False)
            self.assertEqual(batch.status, "idle")
            self.assertFalse(batch.firmwareless)
            self.assertEqual(len(callbacks), 1)

    def test_upgrade_reads_firmwareless_from_field(self):
        device_fw = self._create_device_firmware()
        batch = BatchUpgradeOperation.objects.create(
            build=device_fw.image.build, firmwareless=True
        )
        with mock.patch.object(
            BatchUpgradeOperation, "upgrade_firmwareless_devices"
        ) as fwless, mock.patch.object(
            BatchUpgradeOperation, "upgrade_related_devices"
        ):
            with self.subTest("no argument reads the stored field"):
                batch.upgrade()
                fwless.assert_called_once()
            with self.subTest("an explicit argument overrides the field"):
                fwless.reset_mock()
                batch.upgrade(firmwareless=False)
                fwless.assert_not_called()

    def test_upgrade_isolates_invalid_devices(self):
        env = self._create_upgrade_env()
        batch = BatchUpgradeOperation.objects.create(build=env["build2"])
        DeviceConnection.objects.filter(device=env["d2"]).delete()
        batch.upgrade(firmwareless=False)
        operations = batch.upgradeoperation_set.all()
        self.assertEqual(operations.count(), 1)
        self.assertEqual(operations.first().device_id, env["d1"].id)
        self.assertEqual(batch.status, "in-progress")

    def test_upgrade_fails_when_no_target_image(self):
        env = self._create_upgrade_env()
        env["build2"].firmwareimage_set.all().delete()
        batch = BatchUpgradeOperation.objects.create(build=env["build2"])
        batch.upgrade(firmwareless=False)
        self.assertEqual(batch.upgradeoperation_set.count(), 0)
        self.assertEqual(batch.status, "failed")

    def test_filters_overlap_truth_table(self):
        build = self._create_device_firmware().image.build
        org = build.category.organization
        other_build = self._create_build(
            category=self._create_category(name="Other Category")
        )
        g1 = self._create_device_group(name="g1", organization=org)
        g2 = self._create_device_group(name="g2", organization=org)
        loc1, loc2 = uuid.uuid4(), uuid.uuid4()

        def create_batch(group=None, location=None, target=build):
            return BatchUpgradeOperation(
                build=target, group=group, location_id=location
            )

        cases = [
            ("same category, no filters", create_batch(), create_batch(), True),
            ("superset vs group", create_batch(), create_batch(group=g1), True),
            ("different groups", create_batch(group=g1), create_batch(group=g2), False),
            (
                "different locations",
                create_batch(location=loc1),
                create_batch(location=loc2),
                False,
            ),
            (
                "group vs location",
                create_batch(group=g1),
                create_batch(location=loc1),
                True,
            ),
            (
                "different categories",
                create_batch(),
                create_batch(target=other_build),
                False,
            ),
        ]
        for name, first_batch, second_batch, expected_overlap in cases:
            with self.subTest(name):
                self.assertEqual(
                    first_batch._filters_overlap_with(second_batch), expected_overlap
                )

    def test_conflict_with_active_batch(self):
        build = self._create_device_firmware().image.build
        existing = BatchUpgradeOperation.objects.create(build=build, status="scheduled")
        with self.assertRaises(ValidationError) as ctx:
            BatchUpgradeOperation(build=build).full_clean()
        self.assertEqual(
            ctx.exception.messages,
            [
                f"A conflicting mass upgrade already exists: operation {existing.pk} "
                "(status: scheduled, scheduled for immediate execution)."
            ],
        )

    def test_conflict_message_reports_scheduled_time(self):
        build = self._create_device_firmware().image.build
        future = timezone.now() + timedelta(hours=2)
        existing = BatchUpgradeOperation.objects.create(
            build=build, status="scheduled", scheduled_at=future
        )
        with time_travel(future - timedelta(hours=1)), self.assertRaises(
            ValidationError
        ) as ctx:
            BatchUpgradeOperation(build=build).full_clean()
        local = timezone.localtime(future)
        self.assertEqual(
            ctx.exception.messages,
            [
                f"A conflicting mass upgrade already exists: operation {existing.pk} "
                f"(status: scheduled, scheduled for {local:%Y-%m-%d %H:%M} ({local.tzinfo}))."
            ],
        )

    def test_no_conflict_excludes_self(self):
        build = self._create_device_firmware().image.build
        future = timezone.now() + timedelta(hours=2)
        batch = BatchUpgradeOperation.objects.create(
            build=build, status="scheduled", scheduled_at=future
        )
        batch.full_clean()

    def test_no_conflict_across_categories(self):
        first = self._create_device_firmware().image.build
        second = self._create_build(
            category=self._create_category(name="Second Category")
        )
        BatchUpgradeOperation.objects.create(build=first, status="scheduled")
        BatchUpgradeOperation(build=second).full_clean()

    def test_conflict_with_active_device_operation(self):
        device_fw = self._create_device_firmware()
        for status in ("pending", "in-progress"):
            with self.subTest(status):
                op = UpgradeOperation.objects.create(
                    device=device_fw.device, image=device_fw.image, status=status
                )
                with self.assertRaises(ValidationError) as ctx:
                    BatchUpgradeOperation(build=device_fw.image.build).full_clean()
                message = str(ctx.exception)
                self.assertIn(str(op.device_id), message)
                self.assertIn(op.get_status_display(), message)
                op.delete()

    def test_no_conflict_with_terminal_device_operation(self):
        device_fw = self._create_device_firmware()
        UpgradeOperation.objects.create(
            device=device_fw.device, image=device_fw.image, status="success"
        )
        BatchUpgradeOperation(build=device_fw.image.build).full_clean()

    def test_no_conflict_when_device_already_installed(self):
        device_fw = self._create_device_firmware()
        device_fw.installed = True
        device_fw.save()
        UpgradeOperation.objects.create(
            device=device_fw.device, image=device_fw.image, status="pending"
        )
        BatchUpgradeOperation(build=device_fw.image.build).full_clean()

    def test_conflict_excludes_own_children(self):
        device_fw = self._create_device_firmware()
        batch = BatchUpgradeOperation.objects.create(build=device_fw.image.build)
        UpgradeOperation.objects.create(
            device=device_fw.device,
            image=device_fw.image,
            status="pending",
            batch=batch,
        )
        batch.full_clean()
        UpgradeOperation.objects.create(
            device=device_fw.device, image=device_fw.image, status="pending"
        )
        with self.assertRaises(ValidationError):
            batch.full_clean()

    def test_active_batch_blocks_later_scheduled(self):
        build = self._create_device_firmware().image.build
        future = timezone.now() + timedelta(hours=2)
        BatchUpgradeOperation.objects.create(build=build, status="in-progress")
        with self.assertRaises(ValidationError):
            BatchUpgradeOperation(
                build=build, status="scheduled", scheduled_at=future
            ).full_clean()

    def test_schedule_not_revalidated_when_unchanged(self):
        batch = BatchUpgradeOperation.objects.create(
            build=self._create_build(),
            status="scheduled",
            scheduled_at=timezone.now() - timedelta(minutes=1),
        )
        with self.subTest("editing an unrelated field skips stale-schedule check"):
            batch.is_persistent = not batch.is_persistent
            batch.full_clean()
        with self.subTest("launching skips the stale-schedule check"):
            batch.refresh_from_db()
            batch.status = "in-progress"
            batch.full_clean()

    def test_recoverable_handler_reraises(self):
        op = self._create_upgrade_operation(is_persistent=True)
        with self.assertRaises(RecoverableFailure):
            op._recoverable_failure_handler(
                recoverable=True, error=RecoverableFailure("transient")
            )
        self.assertEqual(op.status, "in-progress")
        self.assertEqual(op.retry_count, 0)
        self.assertIsNone(op.next_retry_at)

    def test_persistent_failure_schedules_retry(self):
        op = self._create_upgrade_operation(is_persistent=True)
        before = timezone.now()
        op._recoverable_failure_handler(
            recoverable=False, error=RecoverableFailure("device offline")
        )
        self.assertEqual(op.status, "pending")
        self.assertEqual(op.retry_count, 1)
        self.assertIsNotNone(op.next_retry_at)
        self.assertGreater(op.next_retry_at, before)
        self.assertIn("Scheduled persistent retry", op.log)

    def test_persistent_nonrecoverable_failure(self):
        op = self._create_upgrade_operation(is_persistent=True)
        op._recoverable_failure_handler(
            recoverable=False, error=ValueError("unrecognised failure")
        )
        self.assertEqual(op.status, "failed")
        self.assertEqual(op.retry_count, 0)
        self.assertIsNone(op.next_retry_at)

    def test_nonpersistent_failure(self):
        op = self._create_upgrade_operation(is_persistent=False)
        op._recoverable_failure_handler(
            recoverable=False, error=RecoverableFailure("device offline")
        )
        self.assertEqual(op.status, "failed")
        self.assertEqual(op.retry_count, 0)
        self.assertIsNone(op.next_retry_at)

    def test_retry_backoff(self):
        op = self._create_upgrade_operation(is_persistent=True)
        options = app_settings.PERSISTENT_RETRY_OPTIONS
        base = options["base_delay"]
        multiplier = options["multiplier"]
        jitter = options["jitter"]
        max_delay = options["max_delay"]
        now = timezone.now()
        with time_travel(now):
            for retry_count in (1, 2, 3, 7):
                op.retry_count = retry_count
                delta = (op._calculate_next_retry() - now).total_seconds()
                expected = base * (multiplier ** (retry_count - 1))
                self.assertGreaterEqual(delta, expected * (1 - jitter))
                self.assertLessEqual(delta, expected * (1 + jitter))

            with self.subTest("retry_count=8 is the first to hit the cap"):
                op.retry_count = 8
                self.assertGreater(
                    base * (multiplier ** (op.retry_count - 1)), max_delay
                )
                delta = (op._calculate_next_retry() - now).total_seconds()
                self.assertGreaterEqual(delta, max_delay * (1 - jitter))
                self.assertLessEqual(delta, max_delay * (1 + jitter))
            with self.subTest("delay stays capped well beyond the boundary"):
                op.retry_count = 20
                delta = (op._calculate_next_retry() - now).total_seconds()
                self.assertLessEqual(delta, max_delay * (1 + jitter))

    def test_retry_settings_override(self):
        op = self._create_upgrade_operation(is_persistent=True)
        op.retry_count = 1
        with mock.patch.object(
            app_settings,
            "PERSISTENT_RETRY_OPTIONS",
            dict(
                base_delay=120,
                multiplier=3,
                jitter=0,
                max_delay=999999,
                dispatch_jitter=0,
            ),
        ):
            before = timezone.now()
            scheduled = op._calculate_next_retry()
            self.assertAlmostEqual((scheduled - before).total_seconds(), 120, delta=1)
            op.retry_count = 3
            before = timezone.now()
            scheduled = op._calculate_next_retry()
            self.assertAlmostEqual(
                (scheduled - before).total_seconds(), 120 * 9, delta=1
            )
        with mock.patch.object(
            app_settings,
            "PERSISTENT_RETRY_OPTIONS",
            dict(
                base_delay=600,
                multiplier=2,
                jitter=0,
                max_delay=60,
                dispatch_jitter=0,
            ),
        ):
            op.retry_count = 10
            before = timezone.now()
            scheduled = op._calculate_next_retry()
            self.assertAlmostEqual((scheduled - before).total_seconds(), 60, delta=1)

    def test_claim_timeout_minimum(self):
        self.addCleanup(importlib.reload, app_settings)
        with override_settings(
            OPENWISP_FIRMWARE_UPGRADER_TASK_TIMEOUT=1500,
            OPENWISP_FIRMWARE_UPGRADER_PERSISTENT_RETRY_OPTIONS={"claim_timeout": 1600},
        ), self.assertRaises(ImproperlyConfigured):
            importlib.reload(app_settings)

    def test_valid_claim_timeout(self):
        self.addCleanup(importlib.reload, app_settings)
        with override_settings(
            OPENWISP_FIRMWARE_UPGRADER_TASK_TIMEOUT=1500,
            OPENWISP_FIRMWARE_UPGRADER_PERSISTENT_RETRY_OPTIONS={"claim_timeout": 2200},
        ):
            importlib.reload(app_settings)
            self.assertEqual(
                app_settings.PERSISTENT_RETRY_OPTIONS["claim_timeout"], 2200
            )

    def test_retry_options_invalid(self):
        self.addCleanup(importlib.reload, app_settings)
        for options in (
            {"jitter": 1},
            {"base_delay": 0},
            {"max_delay": 0},
            {"multiplier": 0.5},
            {"dispatch_jitter": 0},
            {"signal_jitter": -1},
        ):
            with self.subTest(options=options), override_settings(
                OPENWISP_FIRMWARE_UPGRADER_PERSISTENT_RETRY_OPTIONS=options,
            ), self.assertRaises(ImproperlyConfigured):
                importlib.reload(app_settings)

    def test_reminder_period_non_positive(self):
        self.addCleanup(importlib.reload, app_settings)
        with override_settings(
            OPENWISP_FIRMWARE_UPGRADER_PERSISTENT_REMINDER_PERIOD=0,
        ), self.assertRaises(ImproperlyConfigured):
            importlib.reload(app_settings)

    def test_schedule_min_delay_below_horizon(self):
        self.addCleanup(importlib.reload, app_settings)
        with override_settings(
            OPENWISP_FIRMWARE_UPGRADER_SCHEDULE_MIN_DELAY=600,
            OPENWISP_FIRMWARE_UPGRADER_SCHEDULE_MAX_HORIZON=300,
        ), self.assertRaises(ImproperlyConfigured):
            importlib.reload(app_settings)

    def test_schedule_min_delay_negative(self):
        self.addCleanup(importlib.reload, app_settings)
        with override_settings(
            OPENWISP_FIRMWARE_UPGRADER_SCHEDULE_MIN_DELAY=-3600,
        ), self.assertRaises(ImproperlyConfigured):
            importlib.reload(app_settings)

    def test_schedule_max_horizon_not_positive(self):
        self.addCleanup(importlib.reload, app_settings)
        with override_settings(
            OPENWISP_FIRMWARE_UPGRADER_SCHEDULE_MAX_HORIZON=0,
        ), self.assertRaises(ImproperlyConfigured):
            importlib.reload(app_settings)

    def test_schedule_launch_timeout_not_positive(self):
        self.addCleanup(importlib.reload, app_settings)
        with override_settings(
            OPENWISP_FIRMWARE_UPGRADER_SCHEDULE_LAUNCH_TIMEOUT=0,
        ), self.assertRaises(ImproperlyConfigured):
            importlib.reload(app_settings)

    def test_retry_schedule_with_zero_attempts(self):
        op = self._create_upgrade_operation(is_persistent=True)
        op.retry_count = 0
        before = timezone.now()
        scheduled = op._calculate_next_retry()
        delta = (scheduled - before).total_seconds()
        options = app_settings.PERSISTENT_RETRY_OPTIONS
        base = options["base_delay"]
        jitter = options["jitter"]
        self.assertGreaterEqual(delta, base * (1 - jitter) - 1)
        self.assertLessEqual(delta, base * (1 + jitter) + 1)

    def test_persistent_operation_pends_without_connection(self):
        op = self._create_upgrade_operation(is_persistent=True)
        UpgradeOperation.objects.filter(pk=op.pk).update(claimed_at=timezone.now())
        op.refresh_from_db()
        with mock.patch.object(
            DeviceConnection,
            "get_working_connection",
            side_effect=NoWorkingDeviceConnectionError(connection=None),
        ):
            op.upgrade(recoverable=False)
        op.refresh_from_db()
        self.assertEqual(op.status, "pending")
        self.assertEqual(op.retry_count, 1)
        self.assertIsNotNone(op.next_retry_at)
        self.assertIsNone(op.claimed_at)

    def test_renews_stale_claim(self):
        op = self._create_upgrade_operation(is_persistent=True)
        stale = timezone.now() - timedelta(hours=2)
        UpgradeOperation.objects.filter(pk=op.pk).update(claimed_at=stale)
        op.refresh_from_db()
        with mock.patch.object(
            DeviceConnection,
            "get_working_connection",
            side_effect=NoWorkingDeviceConnectionError(connection=None),
        ), self.assertRaises(RecoverableFailure):
            op.upgrade(recoverable=True)
        op.refresh_from_db()
        self.assertEqual(op.status, "in-progress")
        self.assertGreater(op.claimed_at, stale)

    def test_connection_failure_preserves_cancellation(self):
        op = self._create_upgrade_operation(is_persistent=True)
        failure_handler = op._recoverable_failure_handler

        def cancel_after_pending(recoverable, error):
            failure_handler(recoverable, error)
            concurrent_op = UpgradeOperation.objects.get(pk=op.pk)
            concurrent_op.cancel()

        with mock.patch.object(
            DeviceConnection,
            "get_working_connection",
            side_effect=NoWorkingDeviceConnectionError(connection=None),
        ), mock.patch.object(
            op,
            "_recoverable_failure_handler",
            side_effect=cancel_after_pending,
        ):
            op.upgrade(recoverable=False)
        op.refresh_from_db()
        self.assertEqual(op.status, "cancelled")
        self.assertIn("cancelled by user", op.log)

    def test_nonpersistent_operation_aborts_without_connection(self):
        op = self._create_upgrade_operation(is_persistent=False)
        with mock.patch.object(
            DeviceConnection,
            "get_working_connection",
            side_effect=NoWorkingDeviceConnectionError(connection=None),
        ):
            op.upgrade(recoverable=False)
        op.refresh_from_db()
        self.assertEqual(op.status, "aborted")

    @mock.patch("openwisp_firmware_upgrader.base.models.upgrade_firmware.apply_async")
    def test_standalone_persistent_operation(self, mocked_dispatch):
        device_fw = self._create_device_firmware()
        with self.captureOnCommitCallbacks(execute=True):
            op = device_fw.create_upgrade_operation(
                batch=None, upgrade_options={}, is_persistent=True
            )
        self.assertTrue(op.is_persistent)
        self.assertIsNotNone(op.claimed_at)
        self.assertEqual(
            mocked_dispatch.call_args.kwargs["expires"],
            app_settings.PERSISTENT_RETRY_OPTIONS["claim_timeout"],
        )
        mocked_dispatch.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            default_op = device_fw.create_upgrade_operation(
                batch=None, upgrade_options={}
            )
        self.assertFalse(default_op.is_persistent)
        self.assertIsNone(default_op.claimed_at)
        self.assertNotIn("expires", mocked_dispatch.call_args.kwargs)

    def test_only_recoverable_failures_pend(self):
        op = self._create_upgrade_operation(is_persistent=True)
        for error_type in (
            UpgradeAborted,
            UpgradeCancelled,
            ReconnectionFailed,
            Exception,
        ):
            with self.subTest(error=error_type.__name__):
                op.status = "in-progress"
                op.retry_count = 0
                op.next_retry_at = None
                op._recoverable_failure_handler(
                    recoverable=False, error=error_type("simulated")
                )
                self.assertEqual(op.status, "failed")
                self.assertEqual(op.retry_count, 0)
                self.assertIsNone(op.next_retry_at)

    def _create_batch_with_pending_operation(self):
        device_fw = self._create_device_firmware()
        batch = self._create_batch_upgrade_operation(
            build=device_fw.image.build, is_persistent=True, status="in-progress"
        )
        self._create_upgrade_operation(
            device_fw=device_fw,
            batch=batch,
            status="success",
        )
        pending_op = self._create_pending_op(device_fw=device_fw, batch=batch)
        return device_fw, batch, pending_op

    def test_pending_batch_status(self):
        _, batch, _ = self._create_batch_with_pending_operation()
        self.assertEqual(str(batch.progress_report), "1 complete, 1 pending")
        self.assertEqual(batch.pending_count, 1)
        new_status, stats = batch.calculate_and_update_status()
        self.assertEqual(new_status, "in-progress")
        self.assertEqual(stats["in_progress"], 0)
        self.assertEqual(stats["pending"], 1)
        self.assertEqual(stats["successful"], 1)
        self.assertEqual(stats["completed"], 1)

    def test_cancel_pending(self):
        _, _, pending_op = self._create_batch_with_pending_operation()
        pending_op.cancel()
        pending_op.refresh_from_db()
        self.assertEqual(pending_op.status, "cancelled")

    def test_pending_operation_blocks_upgrade(self):
        device_fw, batch, _ = self._create_batch_with_pending_operation()
        new_op = UpgradeOperation.objects.create(
            device=device_fw.device,
            image=device_fw.image,
            batch=batch,
            status="in-progress",
        )
        with mock.patch.object(
            DeviceConnection,
            "get_working_connection",
            return_value=mock.MagicMock(),
        ):
            new_op.upgrade()
        new_op.refresh_from_db()
        self.assertEqual(new_op.status, "aborted")
        self.assertIn("Another upgrade operation is in progress", new_op.log)

    def test_progress_report_with_pending(self):
        device_fw = self._create_device_firmware()
        batch = BatchUpgradeOperation.objects.create(
            build=device_fw.image.build, is_persistent=True, status="in-progress"
        )
        UpgradeOperation.objects.create(
            device=device_fw.device,
            image=device_fw.image,
            batch=batch,
            status="success",
        )
        UpgradeOperation.objects.create(
            device=device_fw.device,
            image=device_fw.image,
            batch=batch,
            status="success",
        )

        with self.subTest("no pending children: legacy X out of Y wording"):
            self.assertEqual(str(batch.progress_report), "2 out of 2")

        with self.subTest("at least one pending child: X complete, Y pending"):
            UpgradeOperation.objects.create(
                device=device_fw.device,
                image=device_fw.image,
                batch=batch,
                status="pending",
                is_persistent=True,
            )
            self.assertEqual(str(batch.progress_report), "2 complete, 1 pending")

    def test_pending_count_property(self):
        device_fw = self._create_device_firmware()
        batch = BatchUpgradeOperation.objects.create(
            build=device_fw.image.build, is_persistent=True, status="in-progress"
        )
        self.assertEqual(batch.pending_count, 0)
        UpgradeOperation.objects.create(
            device=device_fw.device,
            image=device_fw.image,
            batch=batch,
            status="success",
        )
        UpgradeOperation.objects.create(
            device=device_fw.device,
            image=device_fw.image,
            batch=batch,
            status="pending",
            is_persistent=True,
        )
        UpgradeOperation.objects.create(
            device=device_fw.device,
            image=device_fw.image,
            batch=batch,
            status="pending",
            is_persistent=True,
        )
        self.assertEqual(batch.pending_count, 2)

    def test_get_status_stats(self):
        device_fw = self._create_device_firmware()
        batch = BatchUpgradeOperation.objects.create(
            build=device_fw.image.build, status="in-progress"
        )
        for status in ("in-progress", "pending", "success", "failed"):
            UpgradeOperation.objects.create(
                device=device_fw.device,
                image=device_fw.image,
                batch=batch,
                status=status,
            )
        self.assertEqual(
            batch.get_status_stats(),
            {
                "total_operations": 4,
                "in_progress": 1,
                "pending": 1,
                "completed": 2,
                "successful": 1,
                "failed": 1,
                "cancelled": 0,
                "aborted": 0,
            },
        )

    def test_cancel_below_threshold(self):
        device_fw = self._create_device_firmware()
        op = UpgradeOperation.objects.create(
            device=device_fw.device,
            image=device_fw.image,
            status="in-progress",
            progress=0,
        )
        op.cancel()
        op.refresh_from_db()
        self.assertEqual(op.status, "cancelled")

    def test_cancel_terminal_status(self):
        device_fw = self._create_device_firmware()
        for terminal_status in ("success", "failed", "aborted", "cancelled"):
            with self.subTest(status=terminal_status):
                op = UpgradeOperation.objects.create(
                    device=device_fw.device,
                    image=device_fw.image,
                    status=terminal_status,
                )
                with self.assertRaises(ValueError) as ctx:
                    op.cancel()
                self.assertIn(terminal_status, str(ctx.exception))


class TestModelsTransaction(TestUpgraderMixin, TransactionTestCase):
    _mock_updrade = "openwisp_firmware_upgrader.upgraders.openwrt.OpenWrt.upgrade"
    _mock_connect = "openwisp_controller.connection.models.DeviceConnection.connect"
    os = TestModels.os
    image_type = TestModels.image_type

    @mock.patch(_mock_updrade, return_value=True)
    def test_dry_run(self, *args):
        with mock.patch(self._mock_connect, return_value=True):
            env = self._create_upgrade_env()
            # check pending upgrades
            result = BatchUpgradeOperation.dry_run(build=env["build1"])
            self.assertEqual(
                list(result["device_firmwares"]),
                list(DeviceFirmware.objects.all().order_by("-created")),
            )
            self.assertEqual(list(result["devices"]), [])
            # upgrade devices
            env["build1"].batch_upgrade(firmwareless=True)
            # check pending upgrades again
            result = BatchUpgradeOperation.dry_run(build=env["build1"])
            self.assertEqual(list(result["device_firmwares"]), [])
            self.assertEqual(list(result["devices"]), [])

    @mock.patch(_mock_updrade, return_value=True)
    def test_upgrade_related_devices(self, *args):
        with mock.patch(self._mock_connect, return_value=True):
            env = self._create_upgrade_env()
            # check everything is as expected
            self.assertEqual(UpgradeOperation.objects.count(), 0)
            self.assertEqual(env["d1"].devicefirmware.image, env["image1a"])
            self.assertEqual(env["d2"].devicefirmware.image, env["image1b"])
            # upgrade all related
            env["build2"].batch_upgrade(firmwareless=False)
            # ensure image is changed
            env["d1"].devicefirmware.refresh_from_db()
            env["d2"].devicefirmware.refresh_from_db()
            self.assertEqual(env["d1"].devicefirmware.image, env["image2a"])
            self.assertEqual(env["d2"].devicefirmware.image, env["image2b"])
            # ensure upgrade operation objects have been created
            self.assertEqual(UpgradeOperation.objects.count(), 2)
            batch_qs = BatchUpgradeOperation.objects.all()
            self.assertEqual(batch_qs.count(), 1)
            batch = batch_qs.first()
            self.assertEqual(batch.upgradeoperation_set.count(), 2)
            self.assertEqual(batch.build, env["build2"])
            self.assertEqual(batch.status, "success")

    @mock.patch("openwisp_firmware_upgrader.base.models.upgrade_firmware.apply_async")
    def test_upgrade_related_devices_query_count(self, _mocked_delay):
        env = self._create_upgrade_env()
        batch = BatchUpgradeOperation.objects.create(build=env["build2"])
        # Each target is reloaded and locked with its organization before launch.
        with self.assertNumQueries(56):
            batch.upgrade(firmwareless=False)
        self.assertEqual(batch.upgradeoperation_set.count(), 2)

    @mock.patch("openwisp_firmware_upgrader.base.models.upgrade_firmware.apply_async")
    def test_upgrade_firmwareless_devices_query_count(self, _mocked_delay):
        env = self._create_upgrade_env(device_firmware=False)
        batch = BatchUpgradeOperation.objects.create(build=env["build2"])
        # Each target is reloaded and locked with its organization before launch.
        with self.assertNumQueries(56):
            batch.upgrade(firmwareless=True)
        self.assertEqual(batch.upgradeoperation_set.count(), 2)

    @mock.patch("openwisp_notifications.signals.notify.send")
    @mock.patch("openwisp_firmware_upgrader.base.models.upgrade_firmware.apply_async")
    def test_batch_waits_for_operations(self, mocked_upgrade, mocked_notify):
        env = self._create_upgrade_env()
        completed = False

        def complete_first_operation(args, **kwargs):
            nonlocal completed
            if completed:
                return
            completed = True
            operation = UpgradeOperation.objects.get(pk=args[0])
            operation.status = "success"
            operation.save()

        mocked_upgrade.side_effect = complete_first_operation
        launched_at = timezone.now() + timedelta(hours=1)
        with time_travel(launched_at):
            env["build2"].batch_upgrade(firmwareless=False)
        batch = BatchUpgradeOperation.objects.get(build=env["build2"])
        operations = batch.upgradeoperation_set
        self.assertEqual(operations.count(), 2)
        self.assertEqual(operations.filter(status="success").count(), 1)
        self.assertEqual(operations.filter(status="in-progress").count(), 1)
        self.assertEqual(batch.status, "in-progress")
        self.assertEqual(batch.modified, launched_at)
        mocked_notify.assert_not_called()

    @mock.patch(_mock_updrade, return_value=True)
    def test_upgrade_firmwareless_devices(self, *args):
        with mock.patch(self._mock_connect, return_value=True):
            env = self._create_upgrade_env(device_firmware=False)
            # check everything is as expected
            self.assertEqual(UpgradeOperation.objects.count(), 0)
            self.assertFalse(hasattr(env["d1"], "devicefirmware"))
            self.assertFalse(hasattr(env["d2"], "devicefirmware"))
            # upgrade all related
            env["build2"].batch_upgrade(firmwareless=True)
            env["d1"].refresh_from_db()
            env["d2"].refresh_from_db()
            self.assertEqual(env["d1"].devicefirmware.image, env["image2a"])
            self.assertEqual(env["d2"].devicefirmware.image, env["image2b"])
            # ensure upgrade operation objects have been created
            self.assertEqual(UpgradeOperation.objects.count(), 2)
            batch_qs = BatchUpgradeOperation.objects.all()
            self.assertEqual(batch_qs.count(), 1)
            batch = batch_qs.first()
            self.assertEqual(batch.upgradeoperation_set.count(), 2)
            self.assertEqual(batch.build, env["build2"])
            self.assertEqual(batch.status, "success")

    @mock.patch.object(upgrade_firmware, "max_retries", 0)
    def test_batch_upgrade_failure(self):
        env = self._create_upgrade_env()
        with redirect_stdout(io.StringIO()):
            env["build2"].batch_upgrade(firmwareless=False)
        batch = BatchUpgradeOperation.objects.first()
        # Default is_persistent=True propagates to children, so a failed
        # connection sends each child to "pending" via the failure handler
        # instead of "failed"; the batch stays at in-progress until the
        # periodic retry pipeline either upgrades or cancels them.
        self.assertEqual(BatchUpgradeOperation.objects.count(), 1)
        self.assertEqual(batch.status, "in-progress")
        for op in batch.upgradeoperation_set.all():
            self.assertEqual(op.status, "pending")
            self.assertGreater(op.retry_count, 0)
            self.assertIsNotNone(op.next_retry_at)

    @mock.patch(_mock_updrade, return_value=True)
    def test_upgrade_related_devices_existing_fw(self, *args):
        with mock.patch(self._mock_connect, return_value=True):
            env = self._create_upgrade_env()
            self.assertEqual(UpgradeOperation.objects.count(), 0)
            self.assertEqual(env["d1"].devicefirmware.image, env["image1a"])
            self.assertEqual(env["d2"].devicefirmware.image, env["image1b"])
            env["d1"].devicefirmware.installed = False
            env["d1"].devicefirmware.save(upgrade=False)
            env["d2"].devicefirmware.installed = False
            env["d2"].devicefirmware.save(upgrade=False)
            env["build1"].batch_upgrade(firmwareless=False)
            env["d1"].devicefirmware.refresh_from_db()
            env["d2"].devicefirmware.refresh_from_db()
            self.assertEqual(env["d1"].devicefirmware.image, env["image1a"])
            self.assertEqual(env["d2"].devicefirmware.image, env["image1b"])
            self.assertEqual(UpgradeOperation.objects.count(), 2)
            batch_qs = BatchUpgradeOperation.objects.all()
            self.assertEqual(batch_qs.count(), 1)
            batch = batch_qs.first()
            self.assertEqual(batch.upgradeoperation_set.count(), 2)
            self.assertEqual(batch.build, env["build1"])
            self.assertEqual(batch.status, "success")

    def test_upgrade_retried(self):
        env = self._create_upgrade_env()
        try:
            with redirect_stdout(io.StringIO()):
                env["build2"].batch_upgrade(firmwareless=False)
        except Retry:
            pass
        except Exception as e:
            self.fail(f"Expected retry, got {e.__class__} instead")
        else:
            self.fail("Retry exception not raised")
        self.assertEqual(BatchUpgradeOperation.objects.count(), 1)
        batch = BatchUpgradeOperation.objects.first()
        self.assertEqual(batch.status, "in-progress")

    def test_upgrade_retry_aborts_after_deactivation_or_disabled_org(self):
        cases = (
            ("deactivated-device", lambda device: device.deactivate()),
            (
                "disabled-organization",
                lambda device: (
                    setattr(device.organization, "is_active", False),
                    device.organization.save(update_fields=["is_active"]),
                ),
            ),
        )
        for label, disable in cases:
            with self.subTest(label):
                # Each case needs its own org/build/device: reusing the
                # defaults across subTests would hit their unique_together
                # constraints, since this is a TransactionTestCase and
                # nothing is rolled back between subTests.
                org = self._create_org(name=label, slug=label)
                category = self._create_category(name=label, organization=org)
                build = self._create_build(category=category, version="0.1")
                image = self._create_firmware_image(build=build)
                device = self._create_device(
                    name=label, organization=org, model=image.boards[0]
                )
                self._create_config(device=device)
                self._create_device_connection(device=device)
                device_fw = DeviceFirmware(device=device, image=image)
                device_fw.full_clean()
                device_fw.save(upgrade=False)
                operation = UpgradeOperation(
                    device=device_fw.device, image=device_fw.image
                )
                operation.full_clean()
                operation.save()
                with mock.patch.object(
                    DeviceConnection,
                    "get_working_connection",
                    side_effect=RecoverableFailure("connection error"),
                ):
                    with self.assertRaises(RecoverableFailure):
                        operation.upgrade()
                operation.refresh_from_db()
                self.assertEqual(operation.status, "in-progress")
                disable(device_fw.device)
                with mock.patch.object(
                    DeviceConnection, "get_working_connection"
                ) as mocked:
                    operation.upgrade()
                mocked.assert_not_called()
                operation.refresh_from_db()
                self.assertEqual(operation.status, "aborted")

    def test_device_fw_not_created_on_device_connection_save(self):
        org = self._get_org()
        category = self._get_category(organization=org)
        build1 = self._create_build(category=category, version="0.1", os=self.os)
        image1a = self._create_firmware_image(build=build1, type=self.image_type)

        with self.subTest("Device doesn't define os"):
            d1 = self._create_device_with_connection(os="", model=image1a.boards[0])
            self.assertEqual(DeviceConnection.objects.count(), 1)
            self.assertEqual(Device.objects.count(), 1)
            self.assertEqual(DeviceFirmware.objects.count(), 0)
            d1.delete(check_deactivated=False)
            Credentials.objects.all().delete()

        with self.subTest("Device doesn't define model"):
            d1 = self._create_device_with_connection(os=self.os, model="")
            self.assertEqual(DeviceConnection.objects.count(), 1)
            self.assertEqual(Device.objects.count(), 1)
            self.assertEqual(DeviceFirmware.objects.count(), 0)
            d1.delete(check_deactivated=False)
            Credentials.objects.all().delete()

        build1.os = None
        build1.save()

        with self.subTest("Build doesn't define os"):
            d1 = self._create_device_with_connection(
                model=image1a.boards[0], os=self.os
            )
            self.assertEqual(DeviceConnection.objects.count(), 1)
            self.assertEqual(Device.objects.count(), 1)
            self.assertEqual(DeviceFirmware.objects.count(), 0)

    def test_device_fw_created_on_device_connection_save(self):
        self.assertEqual(DeviceFirmware.objects.count(), 0)
        self.assertEqual(Device.objects.count(), 0)
        org = self._get_org()
        category = self._get_category(organization=org)
        build1 = self._create_build(category=category, version="0.1", os=self.os)
        image1a = self._create_firmware_image(build=build1, type=self.image_type)
        self._create_device_with_connection(os=self.os, model=image1a.boards[0])
        self.assertEqual(Device.objects.count(), 1)
        self.assertEqual(DeviceFirmware.objects.count(), 1)
        self.assertEqual(DeviceConnection.objects.count(), 1)

    def test_delete_firmware_image_file(self):
        file_storage_backend = FirmwareImage.file.field.storage

        with self.subTest("Test deleting object deletes file"):
            image = self._create_firmware_image()
            file_name = image.file.name
            image.delete()
            self.assertEqual(file_storage_backend.exists(file_name), False)

        with self.subTest("Test deleting object with a deleted file"):
            image = self._create_firmware_image()
            file_name = image.file.name
            # Delete the file from the storage backend before
            # deleting the object
            file_storage_backend.delete(file_name)
            self.assertNotEqual(image.file, None)
            image.delete()

    def test_delete_firmware_files_on_build_delete(self):
        """Test that firmware files are deleted when a build is deleted"""
        file_storage_backend = FirmwareImage.file.field.storage
        build = self._create_build()
        image = self._create_firmware_image(build=build)
        file_name = image.file.name
        # Delete the build
        build.delete()
        # Check that the file was deleted
        self.assertEqual(file_storage_backend.exists(file_name), False)

    def test_delete_firmware_files_on_category_delete(self):
        """Test that firmware files are deleted when a category is deleted"""
        file_storage_backend = FirmwareImage.file.field.storage
        category = self._create_category()
        build = self._create_build(category=category)
        image = self._create_firmware_image(build=build)
        file_name = image.file.name
        # Delete the category
        category.delete()
        # Check that the file was deleted
        self.assertEqual(file_storage_backend.exists(file_name), False)

    def test_delete_firmware_files_on_organization_delete(self):
        """Test that firmware files are deleted when an organization is deleted"""
        file_storage_backend = FirmwareImage.file.field.storage
        org = self._get_org()
        category = self._create_category(organization=org)
        build = self._create_build(category=category)
        image = self._create_firmware_image(build=build)
        file_name = image.file.name
        # Delete the organization
        org.delete()
        # Check that the file was deleted
        self.assertEqual(file_storage_backend.exists(file_name), False)

    def test_delete_firmware_files_of_disabled_organization(self):
        file_storage_backend = FirmwareImage.file.field.storage
        org = self._create_org(name="disabled-org")
        category = self._create_category(organization=org)
        build = self._create_build(category=category)
        image = self._create_firmware_image(build=build)
        file_name = image.file.name
        org.is_active = False
        org.save(update_fields=["is_active"])

        with self.subTest("Direct image delete still removes the file"):
            image.delete()
            self.assertEqual(file_storage_backend.exists(file_name), False)

        with self.subTest("Build delete of a disabled org still schedules cleanup"):
            image2 = self._create_firmware_image(build=build)
            file_name2 = image2.file.name
            build.delete()
            self.assertEqual(file_storage_backend.exists(file_name2), False)

    @mock.patch(_mock_updrade, return_value=True)
    def test_batch_upgrade_with_group_filtering(self, *_args):
        """Test complete batch upgrade workflow with group filtering."""
        with mock.patch(self._mock_connect, return_value=True):
            UpgradeOperation.objects.all().delete()
            org = self._get_org()
            category = self._create_category(organization=org)
            build1 = self._create_build(category=category, version="1.0")
            build2 = self._create_build(category=category, version="2.0")
            image1 = self._create_firmware_image(build=build1)
            image2 = self._create_firmware_image(build=build2)
            group1 = self._create_device_group(name="Group 1", organization=org)
            group2 = self._create_device_group(name="Group 2", organization=org)
            device1 = self._create_device(
                name="Device1",
                organization=org,
                group=group1,
                model=image1.boards[0],
                mac_address="00:11:22:33:55:31",
            )
            device2 = self._create_device(
                name="Device2",
                organization=org,
                group=group2,
                model=image1.boards[0],
                mac_address="00:11:22:33:55:32",
            )
            device3 = self._create_device(
                name="Device3",
                organization=org,
                group=None,
                model=image1.boards[0],
                mac_address="00:11:22:33:55:33",
            )
            # Create configs and connections
            self._create_config(device=device1)
            self._create_config(device=device2)
            self._create_config(device=device3)
            unique_id = str(uuid.uuid4())[:8]
            credentials = self._create_credentials(
                name=f"test-creds-{unique_id}", organization=None, auto_add=True
            )
            for device in [device1, device2, device3]:
                if not DeviceConnection.objects.filter(
                    device=device, credentials=credentials
                ).exists():
                    self._create_device_connection(
                        device=device, credentials=credentials
                    )
            with mock.patch(
                "openwisp_firmware_upgrader.base.models.AbstractDeviceFirmware.create_upgrade_operation"
            ):
                DeviceFirmware.objects.create(
                    device=device1, image=image1, installed=True
                )
                DeviceFirmware.objects.create(
                    device=device2, image=image1, installed=True
                )
                DeviceFirmware.objects.create(
                    device=device3, image=image1, installed=True
                )
            # Create firmwareless device in group1
            device4 = self._create_device(
                name="Device4",
                organization=org,
                group=group1,
                model=image2.boards[0],
                mac_address="00:11:22:33:55:34",
            )
            self._create_config(device=device4)
            if not DeviceConnection.objects.filter(
                device=device4, credentials=credentials
            ).exists():
                self._create_device_connection(device=device4, credentials=credentials)
            # Test batch upgrade with group1 filter
            self.assertEqual(UpgradeOperation.objects.count(), 0)
            batch = build2.batch_upgrade(firmwareless=True, group=group1)
            self.assertEqual(batch.group, group1)
            upgrade_ops = UpgradeOperation.objects.all()
            upgraded_devices = [op.device.name for op in upgrade_ops]
            self.assertIn("Device1", upgraded_devices)
            self.assertIn("Device4", upgraded_devices)
            self.assertNotIn("Device2", upgraded_devices)
            self.assertNotIn("Device3", upgraded_devices)
            self.assertEqual(len(upgrade_ops), 2)
            batch.refresh_from_db()
            self.assertEqual(batch.status, "success")

    @mock.patch(_mock_updrade, return_value=True)
    def test_batch_upgrade_with_location_filtering(self, *_args):
        """Test complete batch upgrade workflow with location filtering."""
        with mock.patch(self._mock_connect, return_value=True):
            UpgradeOperation.objects.all().delete()
            org = self._get_org()
            category = self._create_category(organization=org)
            build1 = self._create_build(category=category, version="1.0")
            build2 = self._create_build(category=category, version="2.0")
            image1 = self._create_firmware_image(build=build1)
            image2 = self._create_firmware_image(build=build2)
            # Create locations
            location1 = Location.objects.create(
                name="Office Building A", address="123 Main St", organization=org
            )
            location2 = Location.objects.create(
                name="Office Building B", address="456 Oak Ave", organization=org
            )
            # Create devices
            device1 = self._create_device(
                name="Device1",
                organization=org,
                model=image1.boards[0],
                mac_address="00:11:22:33:55:41",
            )
            device2 = self._create_device(
                name="Device2",
                organization=org,
                model=image1.boards[0],
                mac_address="00:11:22:33:55:42",
            )
            device3 = self._create_device(
                name="Device3",
                organization=org,
                model=image1.boards[0],
                mac_address="00:11:22:33:55:43",
            )
            # Create device locations
            DeviceLocation.objects.create(content_object=device1, location=location1)
            DeviceLocation.objects.create(content_object=device2, location=location2)
            # device3 has no location
            self._create_config(device=device1)
            self._create_config(device=device2)
            self._create_config(device=device3)
            unique_id = str(uuid.uuid4())[:8]
            credentials = self._create_credentials(
                name=f"test-creds-{unique_id}", organization=None, auto_add=True
            )
            for device in [device1, device2, device3]:
                if not DeviceConnection.objects.filter(
                    device=device, credentials=credentials
                ).exists():
                    self._create_device_connection(
                        device=device, credentials=credentials
                    )

            # Create device firmware objects
            with mock.patch(
                "openwisp_firmware_upgrader.base.models.AbstractDeviceFirmware.create_upgrade_operation"
            ):
                DeviceFirmware.objects.create(
                    device=device1, image=image1, installed=True
                )
                DeviceFirmware.objects.create(
                    device=device2, image=image1, installed=True
                )
                DeviceFirmware.objects.create(
                    device=device3, image=image1, installed=True
                )

            # Create firmwareless device at location1
            device4 = self._create_device(
                name="Device4",
                organization=org,
                model=image2.boards[0],
                mac_address="00:11:22:33:55:44",
            )
            DeviceLocation.objects.create(content_object=device4, location=location1)
            self._create_config(device=device4)
            if not DeviceConnection.objects.filter(
                device=device4, credentials=credentials
            ).exists():
                self._create_device_connection(device=device4, credentials=credentials)

            # Test batch upgrade with location1 filter
            self.assertEqual(UpgradeOperation.objects.count(), 0)
            batch = build2.batch_upgrade(firmwareless=True, location=location1)
            self.assertEqual(batch.location, location1)
            upgrade_ops = UpgradeOperation.objects.all()
            upgraded_devices = [op.device.name for op in upgrade_ops]
            # Only devices at location1 should be upgraded
            self.assertIn("Device1", upgraded_devices)  # at location1
            self.assertIn("Device4", upgraded_devices)  # at location1 (firmwareless)
            self.assertNotIn("Device2", upgraded_devices)  # at location2
            self.assertNotIn("Device3", upgraded_devices)  # no location
            self.assertEqual(len(upgrade_ops), 2)
            batch.refresh_from_db()
            self.assertEqual(batch.status, "success")

    @mock.patch(_mock_updrade, return_value=True)
    def test_batch_upgrade_with_group_and_location_filtering(self, *_args):
        """Test batch upgrade with both group and location filtering."""
        with mock.patch(self._mock_connect, return_value=True):
            UpgradeOperation.objects.all().delete()
            org = self._get_org()
            category = self._create_category(organization=org)
            build2 = self._create_build(category=category, version="2.0")
            image2 = self._create_firmware_image(build=build2)
            # Create group and location
            group1 = self._create_device_group(name="Group 1", organization=org)
            location1 = Location.objects.create(
                name="Office Building A", address="123 Main St", organization=org
            )
            # Create devices
            device1 = self._create_device(
                name="Device1-Group1-Loc1",
                organization=org,
                group=group1,
                model=image2.boards[0],
                mac_address="00:11:22:33:55:51",
            )
            device2 = self._create_device(
                name="Device2-Group1-NoLoc",
                organization=org,
                group=group1,
                model=image2.boards[0],
                mac_address="00:11:22:33:55:52",
            )
            device3 = self._create_device(
                name="Device3-NoGroup-Loc1",
                organization=org,
                group=None,
                model=image2.boards[0],
                mac_address="00:11:22:33:55:53",
            )
            # Set locations
            DeviceLocation.objects.create(content_object=device1, location=location1)
            DeviceLocation.objects.create(content_object=device3, location=location1)
            # device2 has no location
            unique_id = str(uuid.uuid4())[:8]
            credentials = self._create_credentials(
                name=f"test-creds-{unique_id}", organization=None, auto_add=True
            )
            for device in [device1, device2, device3]:
                self._create_config(device=device)
                if not DeviceConnection.objects.filter(
                    device=device, credentials=credentials
                ).exists():
                    self._create_device_connection(
                        device=device, credentials=credentials
                    )
            # Test batch upgrade with both group1 and location1 filters
            batch = build2.batch_upgrade(
                firmwareless=True, group=group1, location=location1
            )
            self.assertEqual(batch.group, group1)
            self.assertEqual(batch.location, location1)

            upgrade_ops = UpgradeOperation.objects.all()
            upgraded_devices = [op.device.name for op in upgrade_ops]
            # Only device1 should be upgraded (in group1 AND at location1)
            self.assertIn("Device1-Group1-Loc1", upgraded_devices)
            self.assertNotIn("Device2-Group1-NoLoc", upgraded_devices)  # wrong location
            self.assertNotIn("Device3-NoGroup-Loc1", upgraded_devices)  # wrong group
            self.assertEqual(len(upgrade_ops), 1)
            batch.refresh_from_db()
            self.assertEqual(batch.status, "success")

    @mock.patch(
        "openwisp_controller.connection.apps.ConnectionConfig._launch_update_config"
    )
    @mock.patch("openwisp_firmware_upgrader.websockets._run_coroutine_safely")
    @mock.patch("openwisp_firmware_upgrader.tasks.upgrade_firmware.apply_async")
    def test_batch_upgrade_excludes_disabled_organization_devices(self, *args):
        shared_category = self._create_category(organization=None)
        active_org = self._get_org()
        disabled_org = self._create_org(name="disabled-org")
        build = self._create_build(category=shared_category, version="0.1")
        image = self._create_firmware_image(build=build)
        self._create_credentials(organization=None, auto_add=True)
        active_device = self._create_device(
            name="active-device",
            organization=active_org,
            model=image.boards[0],
            mac_address="00:11:22:33:66:01",
        )
        disabled_org_device = self._create_device(
            name="disabled-org-device",
            organization=disabled_org,
            model=image.boards[0],
            mac_address="00:11:22:33:66:02",
        )
        self._create_config(device=active_device)
        self._create_config(device=disabled_org_device)
        disabled_org.is_active = False
        disabled_org.save(update_fields=["is_active"])

        with self.subTest("firmwareless target resolution"):
            result = BatchUpgradeOperation.dry_run(build=build)
            self.assertEqual(result["devices"].count(), 1)
            result_device = result["devices"].first()
            self.assertEqual(result_device.pk, active_device.pk)
            self.assertNotEqual(result_device.pk, disabled_org_device.pk)

        with self.subTest("related device_firmware target resolution"):
            build2 = self._create_build(category=shared_category, version="0.2")
            with mock.patch(
                "openwisp_firmware_upgrader.base.models."
                "AbstractDeviceFirmware.create_upgrade_operation"
            ):
                DeviceFirmware.objects.create(
                    device=active_device, image=image, installed=True
                )
                DeviceFirmware.objects.create(
                    device=disabled_org_device, image=image, installed=True
                )
            result = BatchUpgradeOperation.dry_run(build=build2)
            device_ids = [
                fw.device.pk
                for fw in result["device_firmwares"].select_related("device")
            ]
            self.assertIn(active_device.pk, device_ids)
            self.assertNotIn(disabled_org_device.pk, device_ids)

    @mock.patch(
        "openwisp_controller.connection.apps.ConnectionConfig._launch_update_config"
    )
    def test_batch_status_recalculated_with_existing_operations_after_org_disabled(
        self, *_args
    ):
        env = self._create_upgrade_env()
        batch = BatchUpgradeOperation.objects.create(
            build=env["build2"], status="in-progress"
        )
        op1 = UpgradeOperation.objects.create(
            device=env["d1"],
            image=env["image2a"],
            batch=batch,
            status="in-progress",
            progress=100,
        )
        op2 = UpgradeOperation.objects.create(
            device=env["d2"],
            image=env["image2b"],
            batch=batch,
            status="in-progress",
            progress=100,
        )
        org = env["category"].organization
        org.is_active = False
        org.save(update_fields=["is_active"])

        op1.status = "success"
        op1.save()
        batch.refresh_from_db()
        self.assertEqual(batch.status, "in-progress")

        op2.status = "success"
        op2.save()
        batch.refresh_from_db()
        self.assertEqual(batch.status, "success")

    @mock.patch(
        "openwisp_controller.connection.apps.ConnectionConfig._launch_update_config"
    )
    def test_batch_upgrade_aborted_when_organization_disabled_before_worker_runs(
        self, *_args
    ):
        env = self._create_upgrade_env()
        batch = BatchUpgradeOperation(build=env["build2"])
        batch.full_clean()
        batch.save()
        org = env["category"].organization
        org.is_active = False
        org.save(update_fields=["is_active"])
        batch.upgrade(firmwareless=False)
        batch.refresh_from_db()
        self.assertEqual(batch.status, "aborted")
        self.assertEqual(batch.upgradeoperation_set.count(), 0)

    @mock.patch(
        "openwisp_controller.connection.apps.ConnectionConfig._launch_update_config"
    )
    def test_batch_upgrade_zero_operations_marked_failed(self, *_args):
        env = self._create_upgrade_env()
        env["d1"].deactivate()
        env["d2"].deactivate()
        batch = BatchUpgradeOperation(build=env["build2"])
        batch.full_clean()
        batch.save()
        batch.upgrade(firmwareless=False)
        batch.refresh_from_db()
        self.assertEqual(batch.status, "failed")
        self.assertEqual(batch.upgradeoperation_set.count(), 0)

    @mock.patch(
        "openwisp_controller.connection.apps.ConnectionConfig._launch_update_config"
    )
    @mock.patch("openwisp_firmware_upgrader.websockets._run_coroutine_safely")
    @mock.patch("openwisp_firmware_upgrader.tasks.upgrade_firmware.apply_async")
    def test_batch_upgrade_excludes_deactivated_devices(self, *args):
        env = self._create_upgrade_env()
        # Test firmwareless=False case (devices with existing DeviceFirmware)
        env["d1"].deactivate()
        batch = env["build2"].batch_upgrade(firmwareless=False)
        ops = UpgradeOperation.objects.filter(batch=batch)
        # Should only have operations for non-deactivated devices
        device_ids = [op.device.pk for op in ops]
        self.assertNotIn(env["d1"].pk, device_ids)  # deactivated device excluded
        self.assertIn(env["d2"].pk, device_ids)  # active device included

        # Clean up for next test
        UpgradeOperation.objects.all().delete()
        BatchUpgradeOperation.objects.all().delete()

        # Test firmwareless=True case (devices without existing DeviceFirmware)
        # Create a new device without DeviceFirmware and deactivate it
        firmwareless_device = self._create_device(
            name="FirmwarelessDevice",
            organization=env["d1"].organization,
            model=env["image2a"].boards[0],
            mac_address="00:11:22:33:44:55",
        )
        self._create_config(device=firmwareless_device)
        self._create_device_connection(
            device=firmwareless_device,
            credentials=env["d1"].deviceconnection_set.first().credentials,
        )
        firmwareless_device.deactivate()

        active_firmwareless_device = self._create_device(
            name="ActiveFirmwarelessDevice",
            organization=env["d1"].organization,
            model=env["image2a"].boards[0],
            mac_address="00:11:22:33:44:56",
        )
        self._create_config(device=active_firmwareless_device)
        self._create_device_connection(
            device=active_firmwareless_device,
            credentials=env["d1"].deviceconnection_set.first().credentials,
        )

        batch = env["build2"].batch_upgrade(firmwareless=True)
        ops = UpgradeOperation.objects.filter(batch=batch)
        # Deactivated firmwareless device should be excluded
        device_ids = [op.device.pk for op in ops]
        self.assertNotIn(
            firmwareless_device.pk, device_ids
        )  # deactivated firmwareless device excluded
        self.assertIn(
            active_firmwareless_device.pk, device_ids
        )  # active firmwareless device included

    @mock.patch(
        "openwisp_controller.connection.apps.ConnectionConfig._launch_update_config"
    )
    def test_deactivated_device_validation(self, *_args):
        device_fw = self._create_device_firmware()
        device = device_fw.device
        # Test DeviceFirmware validation
        device.deactivate()
        with self.assertRaises(ValidationError) as cm:
            new_device_fw = DeviceFirmware(device=device, image=device_fw.image)
            new_device_fw.full_clean()
        self.assertIn(
            "Firmware upgrades are not allowed for deactivated devices.",
            str(cm.exception),
        )
        # Test UpgradeOperation validation
        with self.assertRaises(ValidationError) as cm:
            operation = UpgradeOperation(device=device, image=device_fw.image)
            operation.full_clean()
        self.assertIn(
            "Upgrade operations are not allowed for deactivated devices.",
            str(cm.exception),
        )

    def test_disabled_organization_validation(self):
        device_fw = self._create_device_firmware()
        device = device_fw.device
        org = device.organization
        org.is_active = False
        org.save(update_fields=["is_active"])

        with self.subTest("DeviceFirmware validation"):
            with self.assertRaises(ValidationError) as cm:
                new_device_fw = DeviceFirmware(device=device, image=device_fw.image)
                new_device_fw.full_clean()
            self.assertIn(
                "Firmware upgrades are not allowed for disabled organizations.",
                str(cm.exception),
            )

        with self.subTest("UpgradeOperation validation"):
            with self.assertRaises(ValidationError) as cm:
                operation = UpgradeOperation(device=device, image=device_fw.image)
                operation.full_clean()
            self.assertIn(
                "Upgrade operations are not allowed for disabled organizations.",
                str(cm.exception),
            )

        with self.subTest("DeviceFirmware.save(upgrade=True) raises and creates no op"):
            uo_count = UpgradeOperation.objects.count()
            previous_image_id = device_fw.image_id
            previous_installed = device_fw.installed
            build = self._create_build(
                category=device_fw.image.build.category, version="0.2"
            )
            device_fw.image = self._create_firmware_image(build=build)
            with self.assertRaises(ValidationError) as cm:
                device_fw.save(upgrade=True)
            self.assertIn(
                "Upgrade operations are not allowed for disabled organizations.",
                str(cm.exception),
            )
            self.assertEqual(UpgradeOperation.objects.count(), uo_count)
            device_fw.refresh_from_db()
            self.assertEqual(device_fw.image_id, previous_image_id)
            self.assertEqual(device_fw.installed, previous_installed)

    @mock.patch("openwisp_notifications.signals.notify.send")
    def test_batch_result_locks_batch_before_child_update(self, notify):
        env = self._create_upgrade_env()
        batch = self._create_batch_upgrade_operation(
            build=env["build2"], status="in-progress"
        )
        first_operation = self._create_upgrade_operation(
            device_fw=env["device_fw1"], batch=batch
        )
        last_operation = self._create_upgrade_operation(
            device_fw=env["device_fw2"], batch=batch
        )
        select_for_update = BatchUpgradeOperation.objects.select_for_update

        def lock_batch():
            stored_operation = UpgradeOperation.objects.get(pk=first_operation.pk)
            self.assertEqual(
                stored_operation.status,
                "in-progress",
                "The batch lock must be requested before saving the child result.",
            )
            return select_for_update()

        first_operation.status = "success"
        with mock.patch.object(
            BatchUpgradeOperation.objects,
            "select_for_update",
            side_effect=lock_batch,
        ) as batch_lock:
            self.assertEqual(first_operation._commit_result(), True)
        batch_lock.assert_called_once_with()
        first_operation.refresh_from_db()
        self.assertEqual(first_operation.status, "success")
        batch.refresh_from_db()
        self.assertEqual(batch.status, "in-progress")
        notify.assert_not_called()
        last_operation.status = "success"
        self.assertEqual(last_operation._commit_result(), True)
        batch.refresh_from_db()
        self.assertEqual(batch.status, "success")
        notify.assert_called_once()

    @capture_any_output()
    def test_batch_cancellation_locks_batch_before_child_update(self):
        device_firmware = self._create_device_firmware()
        batch = self._create_batch_upgrade_operation(
            build=device_firmware.image.build, status="in-progress"
        )
        operation = self._create_upgrade_operation(
            device_fw=device_firmware, batch=batch
        )
        select_for_update = BatchUpgradeOperation.objects.select_for_update

        def lock_batch():
            stored_operation = UpgradeOperation.objects.get(pk=operation.pk)
            self.assertEqual(
                stored_operation.status,
                "in-progress",
                "The batch lock must be requested before cancelling the child.",
            )
            return select_for_update()

        with mock.patch.object(
            BatchUpgradeOperation.objects,
            "select_for_update",
            side_effect=lock_batch,
        ) as batch_lock:
            operation.cancel()
        batch_lock.assert_called_once_with()
        operation.refresh_from_db()
        batch.refresh_from_db()
        self.assertEqual(operation.status, "cancelled")
        self.assertEqual(batch.status, "cancelled")

    def test_worker_progress_and_log_preserve_organization_abort(self):
        device_firmware = self._create_device_firmware()
        operation = UpgradeOperation.objects.create(
            device=device_firmware.device, image=device_firmware.image
        )
        stale = UpgradeOperation.objects.get(pk=operation.pk)
        organization = device_firmware.device.organization
        organization.is_active = False
        organization.save(update_fields=["is_active"])
        operation.refresh_from_db()
        cancellation_log = operation.log
        self.assertEqual(operation.status, "aborted")

        with self.subTest("progress"):
            stale.update_progress(10)
            operation.refresh_from_db()
            self.assertEqual(operation.status, "aborted")
            self.assertEqual(operation.log, cancellation_log)

        with self.subTest("log"):
            UpgradeOperation.objects.filter(pk=operation.pk).update(
                status="aborted", log=cancellation_log
            )
            stale.status = "in-progress"
            stale.log = ""
            stale.log_line("Worker progress")
            operation.refresh_from_db()
            self.assertEqual(operation.status, "aborted")
            self.assertEqual(operation.log, cancellation_log)

    def test_worker_progress_saves_buffered_log(self):
        device_firmware = self._create_device_firmware()
        operation = UpgradeOperation.objects.create(
            device=device_firmware.device, image=device_firmware.image
        )
        operation.log_line("Connected", save=False)
        operation.update_progress(10)
        operation.refresh_from_db()
        self.assertEqual(operation.progress, 10)
        self.assertEqual(operation.log, "Connected")

    def test_organization_disabled_during_connection_stops_upgrade(self):
        device_firmware = self._create_device_firmware()
        operation = UpgradeOperation.objects.create(
            device=device_firmware.device, image=device_firmware.image
        )
        stale = UpgradeOperation.objects.get(pk=operation.pk)
        organization = device_firmware.device.organization
        connection = mock.Mock()

        def disable_organization():
            organization.is_active = False
            organization.save(update_fields=["is_active"])
            return True

        connection.connect.side_effect = disable_organization
        upgrader = OpenWrt(stale, connection)
        with mock.patch.object(
            upgrader,
            "_verify_device_uuid",
            side_effect=AssertionError(
                "Upgrade proceeded after organization was disabled"
            ),
        ) as verify:
            with self.assertRaises(UpgradeAborted):
                upgrader.upgrade(operation.image.file)
        verify.assert_not_called()
        connection.disconnect.assert_called_once()
        operation.refresh_from_db()
        self.assertEqual(operation.status, "aborted")
        self.assertIn(
            "Upgrade aborted because the organization has been disabled.",
            operation.log,
        )

    def test_batch_with_only_aborted_operations_is_aborted(self):
        device_firmware = self._create_device_firmware()
        batch = self._create_batch_upgrade_operation(
            build=device_firmware.image.build, status="in-progress"
        )
        UpgradeOperation.objects.create(
            device=device_firmware.device,
            image=device_firmware.image,
            batch=batch,
            status="aborted",
        )
        batch.refresh_from_db()
        self.assertEqual(batch.status, "aborted")

    @mock.patch("openwisp_notifications.signals.notify.send")
    def test_batch_with_successful_and_aborted_operations_is_aborted(self, notify):
        env = self._create_upgrade_env()
        batch = self._create_batch_upgrade_operation(
            build=env["build2"], status="in-progress"
        )
        successful = UpgradeOperation.objects.create(
            device=env["d1"], image=env["image2a"], batch=batch
        )
        aborted = UpgradeOperation.objects.create(
            device=env["d2"], image=env["image2b"], batch=batch
        )
        successful.status = "success"
        successful.save()
        organization = env["d2"].organization
        organization.is_active = False
        organization.save(update_fields=["is_active"])
        aborted.refresh_from_db()
        batch.refresh_from_db()
        self.assertEqual(aborted.status, "aborted")
        self.assertEqual(batch.status, "aborted")
        self.assertEqual(notify.call_count, 1)
        self.assertIn("organization was disabled", notify.call_args.kwargs["message"])
        self.assertIn("upgrades completed", notify.call_args.kwargs["message"])

    def test_device_upgrade_finishes_after_batch_is_aborted(self):
        device_firmware = self._create_device_firmware()
        batch = self._create_batch_upgrade_operation(
            build=device_firmware.image.build, status="in-progress"
        )
        operation = self._create_upgrade_operation(
            device_fw=device_firmware, batch=batch
        )
        BatchUpgradeOperation.objects.filter(pk=batch.pk).update(status="aborted")
        upgrader = OpenWrt(operation, mock.Mock())
        with mock.patch.multiple(
            upgrader,
            _test_connection=mock.DEFAULT,
            _verify_device_uuid=mock.DEFAULT,
            _test_checksum=mock.DEFAULT,
            get_remote_path=mock.DEFAULT,
            upload=mock.DEFAULT,
            _test_image=mock.DEFAULT,
            _reflash=mock.DEFAULT,
            _write_checksum=mock.DEFAULT,
        ) as methods:
            upgrader.upgrade(operation.image.file)
        methods["_reflash"].assert_called_once()
        operation.status = "success"
        self.assertTrue(operation._commit_result())
        operation.refresh_from_db()
        self.assertEqual(operation.status, "success")
        batch.refresh_from_db()
        self.assertEqual(batch.status, "aborted")

    def test_abort_before_reflashing_does_not_start_process(self):
        device_firmware = self._create_device_firmware()
        operation = self._create_upgrade_operation(device_fw=device_firmware)
        upgrader = OpenWrt(operation, mock.Mock())
        upgrader._non_critical_services_stopped = True
        update_progress = operation.update_progress

        def abort_before_progress(progress):
            UpgradeOperation.objects.filter(pk=operation.pk).update(status="aborted")
            update_progress(progress)

        def restart_services():
            upgrader.connection.disconnect.assert_not_called()

        with mock.patch.object(
            operation, "update_progress", side_effect=abort_before_progress
        ), mock.patch(
            "openwisp_firmware_upgrader.upgraders.openwrt.Process",
            side_effect=AssertionError("Flashing process must not start"),
        ) as process, mock.patch.object(
            upgrader, "_start_non_critical_services", side_effect=restart_services
        ) as restart:
            with self.assertRaises(UpgradeAborted):
                upgrader._reflash("/tmp/firmware")
        process.assert_not_called()
        restart.assert_called_once()

    def test_reconnection_failure_logs_disabled_organization(self):
        device_firmware = self._create_device_firmware()
        operation = self._create_upgrade_operation(device_fw=device_firmware)
        upgrader = OpenWrt(operation, mock.Mock())
        upgrader.addresses = ["192.0.2.1"]
        upgrader.RECONNECT_MAX_RETRIES = 1
        organization = device_firmware.device.organization
        for is_active in (False, True):
            with self.subTest(is_active=is_active):
                type(organization).objects.filter(pk=organization.pk).update(
                    is_active=is_active
                )
                operation.log = ""
                operation.save(update_fields=["log"])
                with mock.patch.object(
                    upgrader,
                    "_refresh_addresses",
                    side_effect=NoWorkingDeviceConnectionError(connection=None),
                ), mock.patch("openwisp_firmware_upgrader.upgraders.openwrt.sleep"):
                    with self.assertRaises(ReconnectionFailed):
                        upgrader._write_checksum("checksum")
                operation.refresh_from_db()
                message = "The organization is disabled, which can prevent reconnection"
                if is_active:
                    self.assertNotIn(message, operation.log)
                else:
                    self.assertIn(message, operation.log)

    def test_notification_failure_does_not_skip_disabling_upgrades(self):
        firmware = self._create_device_firmware()
        operation = self._create_upgrade_operation(device_fw=firmware)
        batch = self._create_scheduled_batch(build=firmware.image.build)
        organization = firmware.device.organization
        with mock.patch(
            "openwisp_notifications.signals.notify.send",
            side_effect=RuntimeError("notification unavailable"),
        ) as notify, mock.patch("django.db.backends.base.base.logger.error") as log:
            organization.is_active = False
            organization.save(update_fields=["is_active"])
        notify.assert_called()
        log.assert_called()
        operation.refresh_from_db()
        batch.refresh_from_db()
        self.assertEqual(batch.status, "aborted")
        self.assertEqual(operation.status, "aborted")

    def test_disabled_organization_before_reflash_stops_upgrade(self):
        firmware = self._create_device_firmware()
        operation = self._create_upgrade_operation(device_fw=firmware)
        upgrader = OpenWrt(operation, mock.Mock())
        organization = firmware.device.organization
        type(organization).objects.filter(pk=organization.pk).update(is_active=False)
        with mock.patch(
            "openwisp_firmware_upgrader.upgraders.openwrt.Process",
            side_effect=AssertionError("Flashing process must not start"),
        ) as process:
            with self.assertRaises(UpgradeAborted):
                upgrader._reflash("/tmp/firmware")
        process.assert_not_called()
        operation.refresh_from_db()
        self.assertEqual(operation.status, "aborted")

    def test_preflash_abort_restores_services_if_receiver_stopped_operation(self):
        firmware = self._create_device_firmware()
        operation = self._create_upgrade_operation(device_fw=firmware)
        upgrader = OpenWrt(operation, mock.Mock())
        upgrader._non_critical_services_stopped = True
        organization = firmware.device.organization
        type(organization).objects.filter(pk=organization.pk).update(is_active=False)
        operation.abort("Organization disabled")
        with mock.patch.object(upgrader, "_start_non_critical_services") as restart:
            with self.assertRaises(UpgradeAborted):
                upgrader._reflash("/tmp/firmware")
        restart.assert_called_once()
