import uuid
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import swapper
from channels.testing import ChannelsLiveServerTestCase
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.management import call_command
from django.test import tag
from django.urls import reverse
from django.utils import timezone
from reversion.models import Version
from selenium.common.exceptions import (
    NoSuchElementException,
    StaleElementReferenceException,
    TimeoutException,
)
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import Select, WebDriverWait

from openwisp_firmware_upgrader.hardware import REVERSE_FIRMWARE_IMAGE_MAP
from openwisp_firmware_upgrader.tests.base import SeleniumTestMixin, TestUpgraderMixin
from openwisp_firmware_upgrader.websockets import (
    BatchUpgradeProgressPublisher,
    UpgradeProgressPublisher,
)
from openwisp_utils.tests import capture_any_output

from ..swapper import load_model
from ..upgraders.openwisp import OpenWrt

Device = swapper.load_model("config", "Device")
DeviceConnection = swapper.load_model("connection", "DeviceConnection")
Location = swapper.load_model("geo", "Location")
Build = load_model("Build")
UpgradeOperation = load_model("UpgradeOperation")
DeviceFirmware = load_model("DeviceFirmware")
BatchUpgradeOperation = load_model("BatchUpgradeOperation")


@tag("selenium_tests")
class TestDeviceAdmin(TestUpgraderMixin, SeleniumTestMixin, StaticLiveServerTestCase):
    browser = "chrome"
    config_app_label = Device._meta.app_label
    firmware_app_label = Build._meta.app_label
    os = "OpenWrt 19.07-SNAPSHOT r11061-6ffd4d8a4d"
    image_type = REVERSE_FIRMWARE_IMAGE_MAP["YunCore XD3200"]
    _mock_upgrade = "openwisp_firmware_upgrader.upgraders.openwrt.OpenWrt.upgrade"
    _mock_connect = "openwisp_controller.connection.models.DeviceConnection.connect"

    def _set_up_env(self):
        org = self._get_org()
        category = self._get_category(organization=org)
        build1 = self._create_build(category=category, version="0.1", os=self.os)
        build2 = self._create_build(
            category=category, version="0.2", os="OpenWrt 21.03"
        )
        image1 = self._create_firmware_image(build=build1, type=self.image_type)
        image2 = self._create_firmware_image(build=build2, type=self.image_type)
        self._create_credentials(auto_add=True, organization=org)
        device = self._create_device(
            os=self.os, model=image2.boards[0], organization=org
        )
        self._create_config(device=device)
        return org, category, build1, build2, image1, image2, device

    def setUp(self):
        self.admin = self._create_admin(
            username=self.admin_username, password=self.admin_password
        )

    def _get_device_firmware_dropdown_select(self):
        select_element = self.find_element(
            By.ID, "id_devicefirmware-0-image", wait_for="presence"
        )
        return Select(select_element)

    @capture_any_output()
    def test_restoring_deleted_device(self, *args):
        org = self._get_org()
        category = self._get_category(organization=org)
        build = self._create_build(category=category, version="0.1", os=self.os)
        image = self._create_firmware_image(build=build, type=self.image_type)
        self._create_credentials(auto_add=True, organization=org)
        device = self._create_device(
            os=self.os, model=image.boards[0], organization=org
        )
        config = self._create_config(device=device)
        self.assertEqual(Device.objects.count(), 1)
        self.assertEqual(DeviceConnection.objects.count(), 1)
        self.assertEqual(DeviceFirmware.objects.count(), 1)

        call_command("createinitialrevisions", verbosity=0)

        self.login()
        device.deactivate()
        config.set_status_deactivated()
        # Delete the device
        self.open(
            reverse(f"admin:{self.config_app_label}_device_delete", args=[device.id])
        )
        self.find_element(By.CSS_SELECTOR, '#content form input[type="submit"]').click()
        self.wait_for_admin_success_message()
        self.assertEqual(Device.objects.count(), 0)
        self.assertEqual(DeviceConnection.objects.count(), 0)
        self.assertEqual(DeviceFirmware.objects.count(), 0)

        version_obj = Version.objects.get_deleted(model=Device).first()

        # Restore deleted device
        self.open(
            reverse(
                f"admin:{self.config_app_label}_device_recover", args=[version_obj.id]
            )
        )
        self.wait_for_invisibility(By.ID, "command_set-group")
        self.wait_for_visibility(
            By.XPATH, '//*[@id="device_form"]/div/div[1]/input[1]'
        ).click()
        try:
            device_changelist_url = self.live_server_url + reverse(
                f"admin:{self.config_app_label}_device_changelist"
            )
            self.wait_until(EC.url_to_be(device_changelist_url))
        except TimeoutException:
            self.fail("Deleted device was not restored")

        self.assertEqual(Device.objects.count(), 1)
        self.assertEqual(DeviceConnection.objects.count(), 1)
        self.assertEqual(DeviceFirmware.objects.count(), 1)

    @patch(_mock_upgrade, return_value=True)
    def test_device_firmware_upgrade_options(self, *args):
        def save_device():
            self.find_element(
                by=By.XPATH, value='//*[@id="device_form"]/div/div[1]/input[3]'
            ).click()
            self.wait_for_visibility(By.CSS_SELECTOR, "#devicefirmware-group")
            self.hide_loading_overlay()

        with patch(self._mock_connect, return_value=True):
            _, _, _, _, _, image, device = self._set_up_env()
            self.login()
            self.open(
                "{}#devicefirmware-group".format(
                    reverse(
                        f"admin:{self.config_app_label}_device_change", args=[device.id]
                    )
                )
            )
            self.hide_loading_overlay()
            # JSONSchema Editor should not be rendered without a change in the image field
            self.wait_for_invisibility(
                By.CSS_SELECTOR, "#devicefirmware-group .jsoneditor-wrapper"
            )
            image_select = self._get_device_firmware_dropdown_select()
            image_select.select_by_value(str(image.pk))
            # JSONSchema configuration editor should not be rendered
            self.wait_for_invisibility(
                By.XPATH,
                '//*[@id="id_devicefirmware-0-upgrade_options_jsoneditor"]/div/h3/span[4]/input',
            )
            # Select "None" image should hide JSONSchema Editor
            image_select.select_by_value("")
            self.wait_for_invisibility(
                By.CSS_SELECTOR, "#id_devicefirmware-0-upgrade_options_jsoneditor"
            )

            # Select "build2" image
            image_select.select_by_value(str(image.pk))
            # Enable '-c' option
            self.find_element(
                by=By.XPATH,
                value='//*[@id="id_devicefirmware-0-upgrade_options_jsoneditor"]'
                "/div/div[2]/div/div/div[1]/div/div[1]/label/input",
            ).click()
            # Enable '-F' option
            self.find_element(
                by=By.XPATH,
                value='//*[@id="id_devicefirmware-0-upgrade_options_jsoneditor"]'
                "/div/div[2]/div/div/div[7]/div/div[1]/label/input",
            ).click()
            save_device()

            # Delete DeviceFirmware
            self.find_element(By.CSS_SELECTOR, "#id_devicefirmware-0-DELETE").click()
            save_device()

            # When adding firmware to the device for the first time,
            # JSONSchema editor should be rendered only when the image
            # is selected
            self.find_element(
                by=By.XPATH, value='//*[@id="devicefirmware-group"]/fieldset/div[2]/a'
            ).click()
            # JSONSchema Editor should not be rendered without a change in the image field
            self.wait_for_invisibility(
                By.CSS_SELECTOR, "#devicefirmware-group .jsoneditor-wrapper"
            )
            image_select = self._get_device_firmware_dropdown_select()
            image_select.select_by_index(1)
            self.wait_for_visibility(
                By.CSS_SELECTOR, "#devicefirmware-group .jsoneditor-wrapper"
            )
            save_device()

    @patch(_mock_upgrade, return_value=True)
    def test_batch_upgrade_upgrade_options(self, *args):
        with patch(self._mock_connect, return_value=True):
            original_size = self.web_driver.get_window_size()
            self.addCleanup(self.web_driver.set_window_size, **original_size)
            self.web_driver.set_window_size(1366, 768)
            _, _, _, build2, _, _, _ = self._set_up_env()
            self.login()
            self.open(
                reverse(
                    f"admin:{self.firmware_app_label}_build_change", args=[build2.id]
                )
            )
            # Launch mass upgrade operation
            self.find_element(
                by=By.CSS_SELECTOR,
                value='.title-wrapper .object-tools form button[type="submit"]',
            ).click()

            # Ensure JSONSchema form is rendered
            self.wait_for_visibility(By.CSS_SELECTOR, ".jsoneditor-wrapper")
            option_label = self.find_element(
                By.CSS_SELECTOR,
                '[data-schemapath="root.o"] .form-row > label',
            )
            self.assertGreater(
                option_label.size["width"],
                200,
                "Long upgrade option labels should not be limited to 160px.",
            )
            persistent_label = self.find_element(
                By.CSS_SELECTOR, "#persistence-row label.is-persistent-checkbox"
            )
            self.assertEqual(
                persistent_label.value_of_css_property("padding-left"), "0px"
            )
            # JSONSchema configuration editor should not be rendered
            self.wait_for_invisibility(
                By.XPATH,
                '//*[@id="id_devicefirmware-0-upgrade_options_jsoneditor"]/div/h3/span[4]/input',
            )
            # Disable -c flag
            self.find_element(
                by=By.XPATH,
                value='//*[@id="id_upgrade_options_jsoneditor"]'
                "/div/div[2]/div/div/div[1]/div/div[1]/label/input",
            ).click()
            # Enable -n flag
            self.find_element(
                by=By.XPATH,
                value='//*[@id="id_upgrade_options_jsoneditor"]'
                "/div/div[2]/div/div/div[3]/div/div[1]/label/input",
            ).click()
            # Upgrade all devices
            self.find_element(
                by=By.CSS_SELECTOR, value='input[name="upgrade_all"]'
            ).click()
            try:
                self.wait_until(EC.url_contains("batchupgradeoperation"))
            except TimeoutException:
                self.fail("User was not redirected to Mass upgrade operations page")
            self.assertEqual(
                BatchUpgradeOperation.objects.filter(
                    upgrade_options={
                        "c": False,
                        "o": False,
                        "n": True,
                        "u": False,
                        "p": False,
                        "k": False,
                        "F": False,
                    }
                ).count(),
                1,
            )
            self.assertEqual(
                UpgradeOperation.objects.filter(
                    upgrade_options={
                        "c": False,
                        "o": False,
                        "n": True,
                        "u": False,
                        "p": False,
                        "k": False,
                        "F": False,
                    }
                ).count(),
                1,
            )

    def test_batch_upgrade_operation_all_status_filter(self):
        org, _, _, build2, _, image, device = self._set_up_env()
        other_device = self._create_device(
            os=self.os,
            model=image.boards[0],
            organization=org,
            name="other-device",
            mac_address="00:22:bb:cc:dd:ee",
        )
        batch = BatchUpgradeOperation.objects.create(build=build2)
        UpgradeOperation.objects.create(
            device=device,
            image=image,
            batch=batch,
            status="in-progress",
        )
        UpgradeOperation.objects.create(
            device=other_device,
            image=image,
            batch=batch,
            status="success",
        )
        path = reverse(
            f"admin:{self.firmware_app_label}_batchupgradeoperation_change",
            args=[batch.pk],
        )
        self.login()
        self.open(f"{path}?status=in-progress&page=2")
        self.wait_for_visibility(By.CSS_SELECTOR, "#result_list tbody tr")
        self.assertEqual(
            len(self.find_elements(By.CSS_SELECTOR, "#result_list tbody tr")), 1
        )
        filter_title = self.find_element(
            By.CSS_SELECTOR, ".ow-filter.status .filter-title"
        )
        self.web_driver.execute_script("arguments[0].click();", filter_title)
        all_choice = self.find_element(
            By.CSS_SELECTOR, '.ow-filter.status .filter-options a[title="All"]'
        )
        self.web_driver.execute_script("arguments[0].click();", all_choice)
        self.wait_until(EC.staleness_of(filter_title))
        self.assertNotIn(
            "status=",
            self.web_driver.current_url,
            "Selecting All should clear the active status filter from the URL.",
        )
        self.assertNotIn(
            "page=",
            self.web_driver.current_url,
            "Selecting All should clear the active page from the URL.",
        )
        self.assertEqual(
            len(self.find_elements(By.CSS_SELECTOR, "#result_list tbody tr")),
            2,
            "Selecting All should display every upgrade operation.",
        )
        self.assertTrue(self.web_driver.current_url.endswith("#upgrade-operations"))
        self.assertGreater(
            self.web_driver.execute_script("return window.scrollY;"),
            0,
            "Selecting All should keep the page on the upgrade operations table.",
        )

    def test_batch_progress_without_websocket(self):
        """Without the websocket an in-progress batch still shows its bar."""
        _, _, _, build2, _, image, device = self._set_up_env()
        batch = BatchUpgradeOperation.objects.create(build=build2, status="in-progress")
        UpgradeOperation.objects.create(
            device=device, image=image, batch=batch, status="in-progress"
        )
        self.login()
        self.open(
            reverse(
                f"admin:{self.firmware_app_label}_batchupgradeoperation_change",
                args=[batch.pk],
            )
        )
        self.wait_for_visibility(
            By.CSS_SELECTOR, ".batch-main-progress .upgrade-progress-text", timeout=10
        )
        self.assertEqual(
            self.find_element(
                By.CSS_SELECTOR, ".batch-main-progress .upgrade-progress-text"
            ).text,
            "0%",
        )
        self.wait_for_presence(
            By.CSS_SELECTOR, ".batch-main-progress .upgrade-progress-fill.in-progress"
        )
        self.assertEqual(
            self.web_driver.find_elements(By.CSS_SELECTOR, ".batch-progress-loader"),
            [],
            "The loader should be replaced when the websocket cannot connect.",
        )

    def test_batch_upgrade_operation_clear_filters(self):
        org, _, _, build2, _, image, device = self._set_up_env()
        batch = BatchUpgradeOperation.objects.create(build=build2)
        UpgradeOperation.objects.create(
            device=device, image=image, batch=batch, status="success"
        )
        path = reverse(
            f"admin:{self.firmware_app_label}_batchupgradeoperation_change",
            args=[batch.pk],
        )
        self.login()
        self.open(f"{path}?status=success")
        clear_link = self.find_element(By.CSS_SELECTOR, "#changelist-filter-clear a")
        self.web_driver.execute_script("arguments[0].click();", clear_link)
        self.wait_until(EC.staleness_of(clear_link))
        self.wait_for_visibility(By.CSS_SELECTOR, "#result_list tbody tr")
        self.assertTrue(
            self.web_driver.current_url.endswith(f"{path}#upgrade-operations"),
            "Clearing the filters should keep the table anchor without a query.",
        )
        self.assertEqual(
            self.web_driver.find_elements(By.ID, "changelist-filter-clear"),
            [],
            "No clear button should be shown once the filters are cleared.",
        )

    @patch(_mock_upgrade, return_value=True)
    def test_persistence_checkbox_propagates(self, *args):
        with patch(self._mock_connect, return_value=True):
            _, _, _, build2, _, _, _ = self._set_up_env()
            self.login()
            self.open(
                reverse(
                    f"admin:{self.firmware_app_label}_build_change", args=[build2.id]
                )
            )
            # Launch mass upgrade operation
            self.find_element(
                by=By.CSS_SELECTOR,
                value='.title-wrapper .object-tools form button[type="submit"]',
            ).click()
            # the persistent checkbox is rendered pre-checked
            checkbox = self.wait_for_presence(By.NAME, "is_persistent")
            self.assertTrue(checkbox.is_selected())
            # Upgrade all devices
            self.find_element(
                by=By.CSS_SELECTOR, value='input[name="upgrade_all"]'
            ).click()
            try:
                WebDriverWait(self.web_driver, 5).until(
                    EC.url_contains("batchupgradeoperation")
                )
            except TimeoutException:
                self.fail("User was not redirected to Mass upgrade operations page")
            batch = BatchUpgradeOperation.objects.get(build=build2)
            self.assertTrue(batch.is_persistent)
            children = batch.upgradeoperation_set.all()
            self.assertTrue(children.exists())
            self.assertTrue(all(op.is_persistent for op in children))

    @patch(_mock_upgrade, return_value=True)
    @patch.object(OpenWrt, "SCHEMA", None)
    def test_upgrader_with_unsupported_upgrade_options(self, *args):
        with patch(self._mock_connect, return_value=True):
            _org, _category, _build1, build2, _image1, image2, device = (
                self._set_up_env()
            )
            self.login()

            with self.subTest("Test DeviceFirmware"):
                self.open(
                    "{}#devicefirmware-group".format(
                        reverse(
                            f"admin:{self.config_app_label}_device_change",
                            args=[device.id],
                        )
                    )
                )
                self.hide_loading_overlay()
                image_select = self._get_device_firmware_dropdown_select()
                image_select.select_by_value(str(image2.pk))
                # Ensure JSONSchema editor is not rendered because
                # the upgrader does not define a schema
                self.wait_for_invisibility(
                    By.CSS_SELECTOR, "#devicefirmware-group .jsoneditor-wrapper"
                )
                self.find_element(
                    by=By.XPATH, value='//*[@id="device_form"]/div/div[1]/input[3]'
                ).click()
                self.wait_for_visibility(By.CSS_SELECTOR, "#devicefirmware-group")
                self.assertEqual(
                    UpgradeOperation.objects.filter(upgrade_options={}).count(), 1
                )
            DeviceFirmware.objects.all().delete()
            UpgradeOperation.objects.all().delete()

            with self.subTest("Test BatchUpgradeOperation"):
                self.open(
                    reverse(
                        f"admin:{self.firmware_app_label}_build_change",
                        args=[build2.id],
                    )
                )
                # Launch mass upgrade operation
                self.find_element(
                    by=By.CSS_SELECTOR,
                    value='.title-wrapper .object-tools form button[type="submit"]',
                ).click()
                # Ensure JSONSchema editor is not rendered because
                # the upgrader does not define a schema
                self.wait_for_invisibility(
                    By.CSS_SELECTOR, "#devicefirmware-group .jsoneditor-wrapper"
                )
                # Upgrade all devices
                self.find_element(
                    by=By.CSS_SELECTOR, value='input[name="upgrade_all"]'
                ).click()
                self.wait_for_presence(By.ID, "batchupgradeoperation_form")
                self.wait_for_admin_success_message()
                self.assertEqual(
                    UpgradeOperation.objects.filter(upgrade_options={}).count(), 1
                )
                self.assertEqual(
                    BatchUpgradeOperation.objects.filter(upgrade_options={}).count(), 1
                )

    def test_pending_cancel_button(self):
        org, category, build1, build2, image1, image2, device = self._set_up_env()
        UpgradeOperation.objects.create(
            device=device,
            image=image2,
            status="pending",
            is_persistent=True,
            progress=0,
        )
        self.login()
        self.open(
            "{}#upgradeoperation_set-group".format(
                reverse(
                    f"admin:{self.config_app_label}_device_change", args=[device.id]
                )
            )
        )
        self.hide_loading_overlay()
        self.wait_for_presence(By.ID, "upgradeoperation_set-group")
        # the pending operation renders the dedicated pending progress fill
        WebDriverWait(self.web_driver, 5).until(
            EC.presence_of_element_located(
                (
                    By.CSS_SELECTOR,
                    ".upgrade-status-container .upgrade-progress-fill.pending",
                )
            )
        )
        # and exposes the cancel button (pending is cancellable)
        cancel_button = WebDriverWait(self.web_driver, 5).until(
            EC.element_to_be_clickable((By.CSS_SELECTOR, ".upgrade-cancel-btn"))
        )
        self.assertTrue(cancel_button.is_displayed())

    def test_upgrade_cancel_modal(self):
        """Test upgrade cancel modal functionality"""
        org, category, build1, build2, image1, image2, device = self._set_up_env()
        UpgradeOperation.objects.create(
            device=device,
            image=image2,
            status="in-progress",
            log="Upgrade operation in progress...",
            progress=30,
        )
        self.login()
        self.open(
            "{}#upgradeoperation_set-group".format(
                reverse(
                    f"admin:{self.config_app_label}_device_change", args=[device.id]
                )
            )
        )
        self.hide_loading_overlay()
        # Wait for upgrade operations section to be present
        self.wait_for_presence(By.ID, "upgradeoperation_set-group")
        # Wait for progress bars and status containers to load
        self.wait_until(
            EC.presence_of_element_located(
                (By.CSS_SELECTOR, ".upgrade-status-container")
            )
        )
        # Wait for cancel button to be present and clickable
        cancel_button = self.wait_until(
            EC.element_to_be_clickable((By.CSS_SELECTOR, ".upgrade-cancel-btn"))
        )
        # Verify cancel button properties
        self.assertTrue(cancel_button.is_displayed())
        self.assertEqual(cancel_button.text.strip(), "Cancel")
        # Click cancel button to open modal
        self.web_driver.execute_script("arguments[0].click();", cancel_button)
        # Wait for modal to appear
        self.wait_until(
            EC.visibility_of_element_located((By.ID, "ow-cancel-confirmation-modal"))
        )
        # Verify modal is visible and not hidden
        modal = self.find_element(By.ID, "ow-cancel-confirmation-modal")
        self.assertTrue(modal.is_displayed())
        title_element = self.wait_until(
            EC.presence_of_element_located(
                (
                    By.CSS_SELECTOR,
                    "#ow-cancel-confirmation-modal .ow-cancel-confirmation-title",
                )
            )
        )
        self.assertEqual(title_element.text.strip(), "STOP UPGRADE OPERATION")
        self.assertTrue(title_element.is_displayed())
        # Test closing modal with No button
        no_button = self.wait_until(
            EC.element_to_be_clickable(
                (By.CSS_SELECTOR, "#ow-cancel-confirmation-modal .ow-dialog-close-x")
            )
        )
        self.web_driver.execute_script("arguments[0].click();", no_button)
        # Wait for modal to close
        self.wait_until(
            EC.invisibility_of_element_located((By.ID, "ow-cancel-confirmation-modal"))
        )
        # Open modal again and confirm (main UI flow)
        cancel_button = self.wait_until(
            EC.element_to_be_clickable((By.CSS_SELECTOR, ".upgrade-cancel-btn"))
        )
        self.web_driver.execute_script("arguments[0].click();", cancel_button)
        self.wait_until(
            EC.visibility_of_element_located((By.ID, "ow-cancel-confirmation-modal"))
        )
        yes_button = self.wait_until(
            EC.element_to_be_clickable(
                (
                    By.CSS_SELECTOR,
                    "#ow-cancel-confirmation-modal .ow-cancel-btn-confirm",
                )
            )
        )
        self.web_driver.execute_script("arguments[0].click();", yes_button)
        # Modal should close after confirming
        self.wait_until(
            EC.invisibility_of_element_located((By.ID, "ow-cancel-confirmation-modal"))
        )

    def test_pending_cancellation(self):
        org, category, build1, build2, image1, image2, device = self._set_up_env()
        operation = UpgradeOperation.objects.create(
            device=device,
            image=image2,
            status="pending",
            is_persistent=True,
            progress=0,
        )
        self.login()
        self.open(
            "{}#upgradeoperation_set-group".format(
                reverse(
                    f"admin:{self.config_app_label}_device_change", args=[device.id]
                )
            )
        )
        self.hide_loading_overlay()
        self.wait_for_presence(By.ID, "upgradeoperation_set-group")
        cancel_button = WebDriverWait(self.web_driver, 10).until(
            EC.element_to_be_clickable((By.CSS_SELECTOR, ".upgrade-cancel-btn"))
        )
        self.web_driver.execute_script("arguments[0].click();", cancel_button)
        yes_button = WebDriverWait(self.web_driver, 10).until(
            EC.element_to_be_clickable(
                (
                    By.CSS_SELECTOR,
                    "#ow-cancel-confirmation-modal .ow-cancel-btn-confirm",
                )
            )
        )
        self.web_driver.execute_script("arguments[0].click();", yes_button)
        WebDriverWait(self.web_driver, 10).until(
            lambda driver: UpgradeOperation.objects.filter(
                pk=operation.pk, status="cancelled"
            ).exists()
        )
        operation.refresh_from_db()
        self.assertEqual(operation.status, "cancelled")

    def test_mass_upgrade_confirmation_page_widgets(self):
        """Test mass upgrade confirmation page loads without JS errors and Select2 widgets are initialized"""
        _, _, _, build2, _, _, _ = self._set_up_env()
        self.login()
        self.open(
            reverse(f"admin:{self.firmware_app_label}_build_change", args=[build2.id])
        )
        self.find_element(
            by=By.CSS_SELECTOR,
            value='.title-wrapper .object-tools form button[type="submit"]',
        ).click()
        self.wait_until(EC.presence_of_element_located((By.ID, "id_group")))
        self._assert_no_js_errors(ignore_websockets=True)
        self.find_element(By.CSS_SELECTOR, ".select2-container", wait_for="presence")
        self.assertTrue(
            len(self.web_driver.find_elements(By.CSS_SELECTOR, ".select2-container"))
            >= 2,
            "Both group and location Select2 widgets are initialized",
        )

    @patch(_mock_upgrade, return_value=True)
    def test_mass_upgrade_schedule_widget(self, *args):
        with patch(self._mock_connect, return_value=True):
            _, _, _, build2, _, _, _ = self._set_up_env()
            self.login()
            self.open(
                reverse(
                    f"admin:{self.firmware_app_label}_build_change", args=[build2.id]
                )
            )
            self.find_element(
                by=By.CSS_SELECTOR,
                value='.title-wrapper .object-tools form button[type="submit"]',
            ).click()
            date_input = self.wait_for_presence(By.NAME, "scheduled_at_0")
            time_input = self.find_element(By.NAME, "scheduled_at_1")
            self.assertEqual(date_input.get_attribute("class"), "vDateField")
            self.assertEqual(time_input.get_attribute("class"), "vTimeField")
            self._assert_no_js_errors(ignore_websockets=True)
            scheduled = (timezone.localtime() + timedelta(days=1)).replace(
                hour=12, minute=0, second=0, microsecond=0
            )
            date_input.send_keys(scheduled.strftime("%Y-%m-%d"))
            time_input.send_keys(scheduled.strftime("%H:%M"))
            expected_iso = self.web_driver.execute_script(
                "return new Date(arguments[0] + 'T' + arguments[1]).toISOString();",
                scheduled.strftime("%Y-%m-%d"),
                scheduled.strftime("%H:%M"),
            )
            submit = self.find_element(
                by=By.CSS_SELECTOR, value='input[name="upgrade_all"]'
            )
            self.web_driver.execute_script("arguments[0].click();", submit)
            WebDriverWait(self.web_driver, 5).until(
                EC.url_contains("batchupgradeoperation")
            )
            batch = BatchUpgradeOperation.objects.get(build=build2)
            self.assertEqual(batch.status, "scheduled")
            self.assertEqual(
                batch.scheduled_at,
                datetime.fromisoformat(expected_iso.replace("Z", "+00:00")),
            )

    def test_batch_reschedule_panel_widgets(self):
        org, _, _, build2, _, _, _ = self._set_up_env()
        group = self._create_device_group(organization=org)
        location = Location.objects.create(
            name="Office", address="123 Main St", organization=org
        )
        batch = BatchUpgradeOperation.objects.create(
            build=build2,
            status="scheduled",
            scheduled_at=timezone.now() + timedelta(days=1),
        )
        self.login()
        self.open(
            reverse(
                f"admin:{self.firmware_app_label}_batchupgradeoperation_change",
                args=[batch.id],
            )
        )
        self.hide_loading_overlay()
        toggle = self.find_element(By.ID, "batch-reschedule-btn")
        self.web_driver.execute_script("arguments[0].click();", toggle)
        self.wait_for_visibility(By.ID, "batch-reschedule-form")
        date_input = self.find_element(By.NAME, "scheduled_at_0")
        time_input = self.find_element(By.NAME, "scheduled_at_1")
        self.assertEqual(date_input.get_attribute("class"), "vDateField")
        self.assertEqual(time_input.get_attribute("class"), "vTimeField")
        self.assertTrue(date_input.get_attribute("value"))
        self.assertTrue(time_input.get_attribute("value"))
        original_date = date_input.get_attribute("value")
        original_time = time_input.get_attribute("value")
        date_input.clear()
        date_input.send_keys("01/01/2030")
        time_input.clear()
        time_input.send_keys("03:45")
        self.web_driver.execute_script(
            "django.jQuery('#batch-reschedule-group').val(arguments[0]).trigger('change');"
            "django.jQuery('#batch-reschedule-location').val(arguments[1]).trigger('change');",
            str(group.pk),
            str(location.pk),
        )
        self.find_element(By.ID, "batch-reschedule-persistent").click()
        self.find_element(By.ID, "batch-reschedule-firmwareless").click()
        self.find_element(By.ID, "batch-reschedule-cancel").click()
        self.assertEqual(toggle.get_attribute("aria-expanded"), "false")
        self.assertEqual(self.web_driver.switch_to.active_element, toggle)
        toggle.click()
        self.assertEqual(self.web_driver.switch_to.active_element, date_input)
        self.assertEqual(date_input.get_attribute("value"), original_date)
        self.assertEqual(time_input.get_attribute("value"), original_time)
        self.assertEqual(
            Select(
                self.find_element(By.ID, "batch-reschedule-group")
            ).first_selected_option.get_attribute("value"),
            "",
        )
        self.assertEqual(
            Select(
                self.find_element(By.ID, "batch-reschedule-location")
            ).first_selected_option.get_attribute("value"),
            "",
        )
        self.assertEqual(
            self.web_driver.find_elements(
                By.CSS_SELECTOR, "#batch-reschedule-form .select2-selection__clear"
            ),
            [],
        )
        self.assertEqual(
            self.find_element(By.ID, "batch-reschedule-persistent").is_selected(),
            batch.is_persistent,
        )
        self.assertEqual(
            self.find_element(By.ID, "batch-reschedule-firmwareless").is_selected(),
            batch.firmwareless,
        )
        self.assertGreaterEqual(
            len(self.web_driver.find_elements(By.CSS_SELECTOR, ".select2-container")),
            2,
            "Both group and location Select2 widgets are initialized",
        )
        self._assert_no_js_errors(ignore_websockets=True)
        scheduled = (timezone.localtime() + timedelta(days=2)).replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        expected_iso = self.web_driver.execute_script(
            "return new Date(arguments[0] + 'T' + arguments[1]).toISOString();",
            scheduled.strftime("%Y-%m-%d"),
            scheduled.strftime("%H:%M"),
        )
        date_format = self.web_driver.execute_script(
            "return get_format('DATE_INPUT_FORMATS')[0];"
        )
        scheduled_date = scheduled.strftime(date_format)
        self.web_driver.execute_script(
            "django.jQuery('#batch-reschedule-group').val(arguments[0]).trigger('change');"
            "django.jQuery('#batch-reschedule-location').val(arguments[1]).trigger('change');",
            str(group.pk),
            str(location.pk),
        )
        persistent = self.find_element(By.ID, "batch-reschedule-persistent")
        firmwareless = self.find_element(By.ID, "batch-reschedule-firmwareless")
        persistent.click()
        firmwareless.click()
        date_input.clear()
        invalid_date = (timezone.localtime() - timedelta(days=1)).strftime(date_format)
        date_input.send_keys(invalid_date)
        time_input.clear()
        time_input.send_keys(scheduled.strftime("%H:%M"))
        self.find_element(By.ID, "batch-reschedule-save").click()
        alert = self.wait_until(EC.alert_is_present())
        message = alert.text
        alert.accept()
        self.assertEqual(
            message, "The scheduled time must be at least 10 minutes in the future."
        )
        self.assertEqual(date_input.get_attribute("value"), invalid_date)
        self.assertEqual(time_input.get_attribute("value"), scheduled.strftime("%H:%M"))
        self.assertEqual(
            Select(
                self.find_element(By.ID, "batch-reschedule-group")
            ).first_selected_option.get_attribute("value"),
            str(group.pk),
        )
        self.assertEqual(
            Select(
                self.find_element(By.ID, "batch-reschedule-location")
            ).first_selected_option.get_attribute("value"),
            str(location.pk),
        )
        self.assertEqual(persistent.is_selected(), False)
        self.assertEqual(firmwareless.is_selected(), True)
        date_input.clear()
        date_input.send_keys(scheduled_date)
        self.find_element(By.ID, "batch-reschedule-save").click()
        self.wait_until(EC.staleness_of(date_input))
        self.hide_loading_overlay()
        batch.refresh_from_db()
        self.assertEqual(
            batch.scheduled_at,
            datetime.fromisoformat(expected_iso.replace("Z", "+00:00")),
        )
        self.assertEqual(batch.group, group)
        self.assertEqual(batch.location, location)
        self.assertEqual(batch.is_persistent, False)
        self.assertEqual(batch.firmwareless, True)
        self.find_element(By.ID, "batch-reschedule-btn").click()
        self.wait_for_visibility(By.ID, "batch-reschedule-form")
        self.assertEqual(
            self.find_element(By.NAME, "scheduled_at_0").get_attribute("value"),
            scheduled_date,
        )
        self.assertEqual(
            self.find_element(By.NAME, "scheduled_at_1").get_attribute("value"),
            scheduled.strftime("%H:%M"),
        )
        self.assertEqual(
            Select(
                self.find_element(By.ID, "batch-reschedule-group")
            ).first_selected_option.get_attribute("value"),
            str(group.pk),
        )
        self.assertEqual(
            Select(
                self.find_element(By.ID, "batch-reschedule-location")
            ).first_selected_option.get_attribute("value"),
            str(location.pk),
        )
        self.assertEqual(
            self.find_element(By.ID, "batch-reschedule-persistent").is_selected(), False
        )
        self.assertEqual(
            self.find_element(By.ID, "batch-reschedule-firmwareless").is_selected(),
            True,
        )
        cancel_button = self.find_element(By.ID, "batch-cancel-btn")
        cancel_button.click()
        modal = self.wait_for_visibility(
            By.CSS_SELECTOR, "#ow-batch-cancel-modal.ow-overlay-notification"
        )
        self.assertTrue(modal.is_displayed())
        confirm_button = self.find_element(
            By.CSS_SELECTOR, "#ow-batch-cancel-modal .ow-batch-cancel-confirm"
        )
        close_button = self.find_element(
            By.CSS_SELECTOR, "#ow-batch-cancel-modal .ow-dialog-close-x"
        )
        decline_button = self.find_element(
            By.CSS_SELECTOR,
            "#ow-batch-cancel-modal .ow-dialog-buttons .ow-dialog-close",
        )
        self.assertEqual(self.web_driver.switch_to.active_element, confirm_button)
        decline_button.send_keys(Keys.TAB)
        self.assertEqual(self.web_driver.switch_to.active_element, close_button)
        close_button.send_keys(Keys.SHIFT, Keys.TAB)
        self.assertEqual(self.web_driver.switch_to.active_element, decline_button)
        decline_button.send_keys(Keys.ESCAPE)
        self.assertEqual(modal.is_displayed(), False)
        self.assertEqual(self.web_driver.switch_to.active_element, cancel_button)
        cancel_button.click()
        decline_button.click()
        self.assertEqual(modal.is_displayed(), False)
        self.assertEqual(self.web_driver.switch_to.active_element, cancel_button)
        cancel_button.click()
        confirm_button.click()
        self.wait_until(EC.staleness_of(cancel_button))
        self.hide_loading_overlay()
        batch.refresh_from_db()
        self.assertEqual(batch.status, "cancelled")
        self.assertEqual(self.web_driver.find_elements(By.ID, "batch-cancel-btn"), [])
        self._assert_no_js_errors(ignore_websockets=True)

    def test_batch_dates_use_browser_timezone(self):
        _, _, _, build, _, _, _ = self._set_up_env()
        scheduled = (timezone.now() + timedelta(days=1)).replace(
            second=0, microsecond=0
        )
        batch = BatchUpgradeOperation.objects.create(
            build=build, status="scheduled", scheduled_at=scheduled
        )
        browser = scheduled.astimezone(ZoneInfo("Asia/Singapore"))
        browser_time = browser.strftime("%I:%M").lstrip("0")
        self.login()
        self.web_driver.execute_cdp_cmd(
            "Emulation.setTimezoneOverride", {"timezoneId": "Asia/Singapore"}
        )
        try:
            self.open(
                reverse(
                    f"admin:{self.firmware_app_label}_batchupgradeoperation_changelist"
                )
            )
            scheduled_cell = self.find_element(
                By.CSS_SELECTOR, ".field-scheduled_at_display"
            ).text
            self.assertIn(browser_time, scheduled_cell)
            self.assertIn("(Asia/Singapore)", scheduled_cell)
            created_cell = self.find_element(
                By.CSS_SELECTOR, ".field-created_display"
            ).text
            self.assertIn(
                batch.created.astimezone(ZoneInfo("Asia/Singapore"))
                .strftime("%I:%M")
                .lstrip("0"),
                created_cell,
            )
            self.open(
                reverse(
                    f"admin:{self.firmware_app_label}_batchupgradeoperation_change",
                    args=[batch.pk],
                )
            )
            self.hide_loading_overlay()
            scheduled_field = self.find_element(
                By.CSS_SELECTOR, ".field-scheduled_at_display .readonly"
            ).text
            self.assertIn(browser_time, scheduled_field)
            self.assertIn("(Asia/Singapore)", scheduled_field)
            self.find_element(By.ID, "batch-reschedule-btn").click()
            self.assertEqual(
                self.find_element(By.CSS_SELECTOR, ".ow-schedule-tz-note").text,
                "Entered in your timezone (Asia/Singapore). "
                "The server runs in Europe/Rome.",
            )
            date_format = self.web_driver.execute_script(
                "return get_format('DATE_INPUT_FORMATS')[0];"
            )
            date_input = self.find_element(By.NAME, "scheduled_at_0")
            self.assertEqual(
                date_input.get_attribute("value"), browser.strftime(date_format)
            )
            self.assertEqual(
                self.find_element(By.NAME, "scheduled_at_1").get_attribute("value"),
                browser.strftime("%H:%M"),
            )
            self.find_element(By.ID, "batch-reschedule-save").click()
            self.wait_until(EC.staleness_of(date_input))
            batch.refresh_from_db()
            self.assertEqual(batch.scheduled_at, scheduled)
            self._assert_no_js_errors(ignore_websockets=True)
        finally:
            self.web_driver.execute_cdp_cmd(
                "Emulation.setTimezoneOverride", {"timezoneId": ""}
            )

    def test_batch_schedule_uses_server_timezone_when_browser_timezone_unavailable(
        self,
    ):
        _, _, _, build, _, _, _ = self._set_up_env()
        scheduled = (timezone.now() + timedelta(days=1)).replace(
            second=0, microsecond=0
        )
        batch = BatchUpgradeOperation.objects.create(
            build=build, status="scheduled", scheduled_at=scheduled
        )
        self.login()
        script = self.web_driver.execute_cdp_cmd(
            "Page.addScriptToEvaluateOnNewDocument",
            {
                "source": "Intl.DateTimeFormat = function () {"
                "throw new Error('Timezone detection unavailable'); };"
            },
        )
        try:
            self.open(
                reverse(
                    f"admin:{self.firmware_app_label}_batchupgradeoperation_change",
                    args=[batch.pk],
                )
            )
        finally:
            self.web_driver.execute_cdp_cmd(
                "Page.removeScriptToEvaluateOnNewDocument", script
            )
        self.hide_loading_overlay()
        self.assertIn(
            "(Europe/Rome)",
            self.find_element(
                By.CSS_SELECTOR, ".field-scheduled_at_display .readonly"
            ).text,
        )
        self.find_element(By.ID, "batch-reschedule-btn").click()
        self.assertEqual(
            self.find_element(By.CSS_SELECTOR, ".ow-schedule-tz-note").text,
            "Entered in the server timezone (Europe/Rome).",
        )
        date_format = self.web_driver.execute_script(
            "return get_format('DATE_INPUT_FORMATS')[0];"
        )
        date_input = self.find_element(By.NAME, "scheduled_at_0")
        self.assertEqual(
            date_input.get_attribute("value"),
            timezone.localtime(scheduled).strftime(date_format),
        )
        self.assertEqual(
            self.find_element(By.NAME, "scheduled_at_1").get_attribute("value"),
            timezone.localtime(scheduled).strftime("%H:%M"),
        )
        self.find_element(By.ID, "batch-reschedule-save").click()
        self.wait_until(EC.staleness_of(date_input))
        batch.refresh_from_db()
        self.assertEqual(batch.scheduled_at, scheduled)
        self._assert_no_js_errors(ignore_websockets=True)

    def test_batch_actions_block_duplicate_requests_and_allow_retry(self):
        batch = BatchUpgradeOperation.objects.create(
            build=self._create_build(),
            status="scheduled",
            scheduled_at=timezone.now() + timedelta(days=1),
        )
        self.login()
        self.open(
            reverse(
                f"admin:{self.firmware_app_label}_batchupgradeoperation_change",
                args=[batch.pk],
            )
        )
        self.hide_loading_overlay()
        self.find_element(By.ID, "batch-reschedule-btn").click()
        # Hold the transport open so repeated handlers run before a response.
        request_count = self.web_driver.execute_script("""
            const $ = django.jQuery;
            const originalAjax = $.ajax;
            let requestCount = 0;
            $.ajax = function (options) {
              requestCount += 1;
              window.pendingBatchAction = options;
            };
            try {
              $('#batch-reschedule-save').trigger('click').trigger('click');
              $('#ow-batch-cancel-modal .ow-batch-cancel-confirm').trigger('click');
            } finally {
              $.ajax = originalAjax;
            }
            return requestCount;
            """)
        self.assertEqual(request_count, 1)
        save_button = self.find_element(By.ID, "batch-reschedule-save")
        self.assertEqual(save_button.is_enabled(), False)
        self.assertEqual(
            self.find_element(By.ID, "batch-cancel-btn").is_enabled(), False
        )
        self.web_driver.execute_script("window.pendingBatchAction.error({});")
        alert = self.wait_until(EC.alert_is_present())
        message = alert.text
        alert.accept()
        self.assertEqual(message, "The request could not be completed.")
        self.assertEqual(save_button.is_enabled(), True)
        self.assertEqual(
            self.find_element(By.ID, "batch-cancel-btn").is_enabled(), True
        )
        save_button.click()
        self.wait_until(EC.staleness_of(save_button))
        batch.refresh_from_db()
        self.assertEqual(batch.status, "scheduled")
        self._assert_no_js_errors(ignore_websockets=True)

    def test_scheduled_snapshot_reveals_completed_results(self):
        _, _, _, build2, _, image2, device = self._set_up_env()
        batch = BatchUpgradeOperation.objects.create(
            build=build2,
            status="scheduled",
            scheduled_at=timezone.now() + timedelta(days=1),
        )
        self.login()
        self.open(
            reverse(
                f"admin:{self.firmware_app_label}_batchupgradeoperation_change",
                args=[batch.pk],
            )
        )
        self.hide_loading_overlay()
        self.wait_for_presence(By.ID, "batch-reschedule-btn")
        self.web_driver.execute_script("window.batchUpgradeProgressWebSocket.close();")
        self.assertEqual(
            self.find_element(
                By.ID, "upgrade-operations-section", wait_for="presence"
            ).is_displayed(),
            False,
        )
        self.assertEqual(
            self.find_element(
                By.CSS_SELECTOR,
                ".batch-main-progress .upgrade-progress-fill",
                wait_for="presence",
            ).get_attribute("class"),
            "upgrade-progress-fill scheduled",
        )
        self.assertEqual(
            self.find_element(By.CSS_SELECTOR, ".field-status .readonly").text,
            "scheduled",
        )
        self.web_driver.execute_script(
            "window.snapshotSocket = {addEventListener(type, handler) {"
            "if (type === 'message') {this.message = handler;}}, open() {}};"
            "initBatchUpgradeProgressWebSockets(django.jQuery, window.snapshotSocket);"
            "window.snapshotSocket.message({data: JSON.stringify({type: 'batch_state',"
            "batch_status: {status: 'scheduled', total: 0, completed: 0}, operations: []})});"
        )
        self.assertEqual(
            self.find_element(
                By.CSS_SELECTOR,
                ".batch-main-progress .upgrade-progress-fill",
                wait_for="presence",
            ).get_attribute("class"),
            "upgrade-progress-fill scheduled",
        )
        self.assertEqual(
            self.find_element(By.CSS_SELECTOR, ".field-status .readonly").text,
            "scheduled",
        )
        operation = UpgradeOperation.objects.create(
            device=device, image=image2, batch=batch, status="success", progress=100
        )
        self.web_driver.execute_script(
            "window.snapshotSocket.message({data: JSON.stringify(arguments[0])});",
            {
                "type": "batch_state",
                "batch_status": {"status": "success", "total": 1, "completed": 1},
                "operations": [
                    {
                        "id": str(operation.pk),
                        "status": "success",
                        "progress": 100,
                        "device_id": str(device.pk),
                        "device_name": device.name,
                        "image_name": str(image2),
                    }
                ],
            },
        )
        self.wait_for_visibility(By.ID, "upgrade-operations-section")
        self.assertEqual(
            len(
                self.web_driver.find_elements(
                    By.CSS_SELECTOR, "#result_list tbody td.status-cell"
                )
            ),
            1,
        )
        self.assertEqual(
            self.web_driver.find_elements(By.CSS_SELECTOR, ".batch-actions"), []
        )
        self.assertEqual(
            self.find_element(
                By.CSS_SELECTOR, "#result_list .upgrade-progress-fill"
            ).get_attribute("class"),
            "upgrade-progress-fill success",
        )
        self._assert_no_js_errors(ignore_websockets=True)

    @patch(_mock_upgrade, return_value=True)
    def test_upgrade_operation_admin_no_submit_row(self, *args):
        """Test that UpgradeOperation admin change page does not display submit-row"""
        with patch(self._mock_connect, return_value=True):
            # Create device firmware and upgrade
            self._create_device_firmware(upgrade=True)
            uo = UpgradeOperation.objects.first()
            self.login()
            self.open(
                reverse(
                    f"admin:{self.firmware_app_label}_upgradeoperation_change",
                    args=[uo.pk],
                )
            )
            self.wait_for_invisibility(By.CSS_SELECTOR, ".submit-row")

    def test_mass_upgrade_non_boolean_option_label_width(self):
        schema = {
            "type": "object",
            "properties": {"custom": {"type": "string", "title": "Custom option"}},
        }
        with patch.object(OpenWrt, "SCHEMA", schema):
            _, _, _, build, _, _, _ = self._set_up_env()
            self.login()
            self.open(
                reverse(
                    f"admin:{self.firmware_app_label}_build_change", args=[build.id]
                )
            )
            self.find_element(
                By.CSS_SELECTOR,
                '.title-wrapper .object-tools form button[type="submit"]',
            ).click()
            self.wait_for_visibility(By.CSS_SELECTOR, ".jsoneditor-wrapper")
            option_label = self.find_element(
                By.CSS_SELECTOR, '[data-schemapath="root.custom"] .form-row > label'
            )
            self.assertEqual(option_label.value_of_css_property("width"), "160px")


@tag("selenium_tests")
@tag("channels")
class TestRealTimeProgress(
    TestUpgraderMixin,
    SeleniumTestMixin,
    ChannelsLiveServerTestCase,
):
    """Test real-time progress functionality with Selenium"""

    browser = "chrome"
    config_app_label = Device._meta.app_label
    firmware_app_label = Build._meta.app_label
    os = "OpenWrt 19.07-SNAPSHOT r11061-6ffd4d8a4d"
    image_type = REVERSE_FIRMWARE_IMAGE_MAP["YunCore XD3200"]
    maxDiff = None

    def _wait_for_realtime_update(self, condition):
        return self.wait_until(condition, timeout=5)

    def _wait_for_realtime_script(self, script):
        return self.wait_for_script(script, timeout=5)

    def setUp(self):
        org = self._get_org()
        unique_suffix = str(uuid.uuid4())[:8]
        self.admin = self._create_admin(
            username=f"admin_{unique_suffix}",
            password=self.admin_password,
            email=f"admin_{unique_suffix}@example.com",
        )
        category = self._get_category(organization=org)
        build1 = self._create_build(category=category, version="0.1", os=self.os)
        build2 = self._create_build(
            category=category, version="0.2", os="OpenWrt 21.03"
        )
        image1 = self._create_firmware_image(build=build1, type=self.image_type)
        image2 = self._create_firmware_image(build=build2, type=self.image_type)
        self._create_credentials(auto_add=True, organization=org)
        device = self._create_device(
            os=self.os,
            model=image2.boards[0],
            organization=org,
            name=f"test-device-{unique_suffix}",
            mac_address=f"00:11:aa:bb:cc:{unique_suffix[:2]}",
        )
        self._create_config(device=device)
        # Create additional devices for batch testing
        device1 = self._create_device(
            os=self.os,
            model=image2.boards[0],
            organization=org,
            name=f"test-device-1-{unique_suffix}",
            mac_address=f"00:22:bb:cc:dd:{unique_suffix[:2]}",
        )
        device2 = self._create_device(
            os=self.os,
            model=image2.boards[0],
            organization=org,
            name=f"test-device-2-{unique_suffix}",
            mac_address=f"00:33:cc:dd:ee:{unique_suffix[:2]}",
        )
        device3 = self._create_device(
            os=self.os,
            model=image2.boards[0],
            organization=org,
            name=f"test-device-3-{unique_suffix}",
            mac_address=f"00:44:dd:ee:ff:{unique_suffix[:2]}",
        )
        self._create_config(device=device1)
        self._create_config(device=device2)
        self._create_config(device=device3)
        # Store references for tests
        self.org = org
        self.category = category
        self.build1 = build1
        self.build2 = build2
        self.image1 = image1
        self.image2 = image2
        self.device = device
        self.device1 = device1
        self.device2 = device2
        self.device3 = device3

    def _prepare(self):
        path = reverse(
            f"admin:{self.config_app_label}_device_change", args=[self.device.pk]
        )
        self.login(username=self.admin.username, password=self.admin_password)
        self.open(f"{path}#upgradeoperation_set-group")
        self.hide_loading_overlay()
        self.wait_for_presence(By.ID, "upgradeoperation_set-group")
        self._wait_for_realtime_script(
            "return window.upgradeProgressWebSocket && window.upgradeProgressWebSocket.readyState === 1;",
        )

    def _check_progress_text(self, expected_text):
        """Helper method to safely check progress text without stale element issues"""
        # Wait for websocket message to propagate and update DOM
        self._wait_for_realtime_update(
            EC.text_to_be_present_in_element(
                (By.CSS_SELECTOR, ".batch-main-progress .upgrade-progress-text"),
                expected_text,
            ),
        )

    def _check_operation_progress(self, status_class, progress_width):
        """Helper method to safely check individual operation progress without stale element issues"""
        try:
            containers = self.find_elements(
                By.CSS_SELECTOR, "#result_list .upgrade-status-container"
            )
            for container in containers:
                progress_fill = container.find_element(
                    By.CSS_SELECTOR, ".upgrade-progress-fill"
                )
                if status_class in progress_fill.get_attribute(
                    "class"
                ) and progress_width in progress_fill.get_attribute("style"):
                    return True
            return False
        except StaleElementReferenceException:
            return False

    def _check_row_count(self, expected_count):
        """Helper method to safely check row count without stale element issues"""
        try:
            rows = self.find_elements(By.CSS_SELECTOR, "#result_list tbody tr")
            return len(rows) == expected_count
        except (StaleElementReferenceException, NoSuchElementException):
            return False

    def _prepare_batch(self, batch_operation):
        """Navigate to batch upgrade page and wait for websocket connection"""
        path = reverse(
            f"admin:{self.firmware_app_label}_batchupgradeoperation_change",
            args=[batch_operation.pk],
        )
        self.login(username=self.admin.username, password=self.admin_password)
        self.open(path)
        self.wait_for_visibility(By.ID, "result_list")
        self._wait_for_realtime_script(
            "return window.batchUpgradeProgressWebSocket && "
            "window.batchUpgradeProgressWebSocket.readyState === 1;",
        )

    def test_progress_updates(self):
        """Test real-time progress updates via websocket"""
        operation = UpgradeOperation.objects.create(
            device=self.device,
            image=self.image2,
            status="cancelled",
            log="Cancelled.",
            progress=0,
        )
        operation = UpgradeOperation.objects.create(
            device=self.device,
            image=self.image2,
            status="in-progress",
            log="Starting upgrade process...",
            progress=25,
        )
        self._prepare()
        self.wait_until(
            EC.presence_of_element_located((By.CSS_SELECTOR, ".upgrade-progress-text"))
        )
        # Test initial progress bar visibility and components
        progress_container = self.find_element(
            By.CSS_SELECTOR, ".upgrade-status-container"
        )
        self.assertTrue(
            progress_container.is_displayed(), "Progress container should be visible"
        )
        self.wait_until(
            EC.visibility_of_element_located((By.CSS_SELECTOR, ".upgrade-progress-bar"))
        )
        self.wait_until(
            EC.visibility_of_element_located(
                (By.CSS_SELECTOR, ".upgrade-progress-fill[style*='width: 25%']")
            )
        )
        progress_text = self.wait_until(
            EC.visibility_of_element_located(
                (By.CSS_SELECTOR, ".upgrade-progress-text")
            )
        )
        # Verify initial state
        initial_progress_text = progress_text.text
        self.assertEqual(initial_progress_text, "25%")
        # Update operation to 75% progress
        operation.progress = 75
        operation.log = (
            "Starting upgrade process...\n"
            "Device identity verified successfully\n"
            "Uploading firmware image...\n"
            "Upload progress: 75%"
        )
        operation.save()
        # Publish websocket update
        publisher = UpgradeProgressPublisher(self.device.pk, operation.pk)
        publisher.publish_operation_update(
            {
                "id": str(operation.pk),
                "device": str(self.device.pk),
                "status": "in-progress",
                "log": operation.log,
                "progress": 75,
                "image": str(self.image2.pk),
                "modified": operation.modified.isoformat(),
                "created": operation.created.isoformat(),
            }
        )
        # Verify real-time UI updates
        self._wait_for_realtime_update(
            EC.text_to_be_present_in_element(
                (By.CSS_SELECTOR, ".upgrade-progress-text"), "75%"
            ),
        )
        self._wait_for_realtime_update(
            EC.text_to_be_present_in_element_attribute(
                (By.CSS_SELECTOR, ".upgrade-progress-fill"), "style", "width: 75%"
            ),
        )
        # Verify log updates in real-time
        self._wait_for_realtime_update(
            lambda driver: all(
                text
                in driver.find_element(
                    By.CSS_SELECTOR, ".field-log .readonly"
                ).get_attribute("innerHTML")
                for text in [
                    "Device identity verified successfully",
                    "Uploading firmware image",
                    "Upload progress: 75%",
                ]
            ),
        )
        self._assert_no_js_errors()

    def test_status_change_to_success(self):
        """Test real-time status change from in-progress to success"""
        # preparation
        operation = UpgradeOperation.objects.create(
            device=self.device,
            image=self.image2,
            status="in-progress",
            log="Starting upgrade process...\nUploading firmware...",
            progress=75,
        )
        self._prepare()
        # Wait for initial state
        self.wait_until(
            EC.presence_of_element_located((By.CSS_SELECTOR, ".upgrade-progress-text"))
        )
        initial_progress_text = self.find_element(
            By.CSS_SELECTOR, ".upgrade-progress-text"
        ).text
        self.assertEqual(initial_progress_text, "75%")
        # Update operation status to success with realistic log
        operation.status = "success"
        operation.progress = 100
        operation.log = (
            "Connection successful, starting upgrade...\n"
            "Device identity verified successfully\n"
            "Image checksum file not found, proceeding with the upload of the new image...\n"
            "The image size (8.5 MiB) is within available memory (64.2 MiB)\n"
            "Sysupgrade test passed successfully, proceeding with the upgrade operation...\n"
            "Upgrade operation in progress...\n"
            "SSH connection closed, will wait 180 seconds before attempting to reconnect...\n"
            "Trying to reconnect to device at 192.168.1.1 (attempt n.1)...\n"
            "Connection re-established successfully\n"
            "Firmware upgrade completed successfully"
        )
        operation.save()
        # Publish websocket update
        publisher = UpgradeProgressPublisher(self.device.pk, operation.pk)
        publisher.publish_operation_update(
            {
                "id": str(operation.pk),
                "device": str(self.device.pk),
                "status": "success",
                "log": operation.log,
                "progress": 100,
                "image": str(self.image2.pk),
                "modified": operation.modified.isoformat(),
                "created": operation.created.isoformat(),
            }
        )
        # Verify real-time UI updates for success status
        self._wait_for_realtime_update(
            EC.presence_of_element_located(
                (By.CSS_SELECTOR, ".upgrade-status-success")
            ),
        )
        status_element = self.find_element(By.CSS_SELECTOR, ".upgrade-status-success")
        self.assertEqual(status_element.text, "success")
        progress_text = self.find_element(By.CSS_SELECTOR, ".upgrade-progress-text")
        self.assertEqual(progress_text.text, "100%")
        progress_fill = self.find_element(
            By.CSS_SELECTOR, ".upgrade-progress-fill.success"
        )
        style = progress_fill.get_attribute("style")
        self.assertIn("width: 100%", style)
        # Verify comprehensive success log display
        log_element = self.find_element(By.CSS_SELECTOR, ".field-log .readonly")
        log_html = log_element.get_attribute("innerHTML")
        self.assertIn("Connection successful", log_html)
        self.assertIn("Device identity verified", log_html)
        self.assertIn("Sysupgrade test passed", log_html)
        self.assertIn("completed successfully", log_html)
        self._assert_no_js_errors()

    def test_log_updates(self):
        """Test real-time log line appending during upgrade"""
        # preparation
        operation = UpgradeOperation.objects.create(
            device=self.device,
            image=self.image2,
            status="in-progress",
            log="Starting upgrade process...",
            progress=20,
        )
        self._prepare()
        # Wait for initial state
        self.wait_until(
            EC.presence_of_element_located((By.CSS_SELECTOR, ".field-log .readonly"))
        )
        initial_log = self.find_element(
            By.CSS_SELECTOR, ".field-log .readonly"
        ).get_attribute("innerHTML")
        self.assertIn("Starting upgrade process", initial_log)
        # Update operation log
        new_log_line = "Device identity verified successfully"
        operation.log = f"{operation.log}\n{new_log_line}"
        operation.save()
        # Verify UI update
        self._wait_for_realtime_update(
            lambda driver: "Device identity verified successfully"
            in driver.find_element(
                By.CSS_SELECTOR, ".field-log .readonly"
            ).get_attribute("innerHTML"),
        )
        self._assert_no_js_errors()

    def test_status_change_to_failed(self):
        """Test real-time status change to failed"""
        # preparation
        operation = UpgradeOperation.objects.create(
            device=self.device,
            image=self.image2,
            status="in-progress",
            log="Starting upgrade process...",
            progress=50,
        )
        self._prepare()
        # Wait for initial state
        self.wait_until(
            EC.presence_of_element_located((By.CSS_SELECTOR, ".upgrade-progress-text"))
        )
        operation.status = "failed"
        operation.progress = 50  # Failed operations don't reach 100%
        operation.log = (
            "Connection successful, starting upgrade...\n"
            "Device identity verified successfully\n"
            "Image checksum file not found, proceeding with the upload of the new image...\n"
            "The image size (12.3 MiB) is greater than the available memory on the system (8.1 MiB).\n"
            "Enough available memory was freed up on the system (11.2 MiB)!\n"
            "Proceeding to upload of the image file...\n"
            "Sysupgrade test failed: Image check failed\n"
            "Starting non critical services again...\n"
            "Non critical services started, aborting upgrade.\n"
            "Upgrade operation failed"
        )
        operation.save()
        # Publish websocket update
        publisher = UpgradeProgressPublisher(self.device.pk, operation.pk)
        publisher.publish_operation_update(
            {
                "id": str(operation.pk),
                "device": str(self.device.pk),
                "status": "failed",
                "log": operation.log,
                "progress": 50,
                "image": str(self.image2.pk),
                "modified": operation.modified.isoformat(),
                "created": operation.created.isoformat(),
            }
        )
        self._wait_for_realtime_update(
            EC.presence_of_element_located(
                (By.CSS_SELECTOR, ".upgrade-progress-fill.failed")
            ),
        )
        progress_fill = self.find_element(
            By.CSS_SELECTOR, ".upgrade-progress-fill.failed"
        )
        class_list = progress_fill.get_attribute("class")
        self.assertIn("failed", class_list)
        log_element = self.find_element(By.CSS_SELECTOR, ".field-log .readonly")
        log_html = log_element.get_attribute("innerHTML")
        self.assertIn("Image check failed", log_html)
        self.assertIn("aborting upgrade", log_html)
        self.assertIn("operation failed", log_html)
        self.assertIn("Starting non critical services", log_html)

        self._assert_no_js_errors()

    def test_status_change_to_aborted(self):
        """Test real-time status change to aborted"""
        # preparation
        operation = UpgradeOperation.objects.create(
            device=self.device,
            image=self.image2,
            status="in-progress",
            log="Starting upgrade process...",
            progress=30,
        )
        self._prepare()
        # Wait for initial state
        self.wait_until(
            EC.presence_of_element_located((By.CSS_SELECTOR, ".upgrade-progress-text"))
        )
        operation.status = "aborted"
        operation.progress = 30  # Aborted operations stop at current progress
        operation.log = (
            "Connection successful, starting upgrade...\n"
            "Could not read device UUID from configuration\n"
            'Device UUID mismatch: expected "12345678-1234-1234-1234-123456789abc", '
            'found "87654321-4321-4321-4321-cba987654321" in device configuration\n'
            "Upgrade operation aborted for security reasons\n"
            "Starting non critical services again...\n"
            "Non critical services started, aborting upgrade."
        )
        operation.save()
        # Publish websocket update
        publisher = UpgradeProgressPublisher(self.device.pk, operation.pk)
        publisher.publish_operation_update(
            {
                "id": str(operation.pk),
                "device": str(self.device.pk),
                "status": "aborted",
                "log": operation.log,
                "progress": 30,
                "image": str(self.image2.pk),
                "modified": operation.modified.isoformat(),
                "created": operation.created.isoformat(),
            }
        )
        # Wait for log updates with explicit waits
        self._wait_for_realtime_update(
            lambda driver: all(
                text
                in driver.find_element(
                    By.CSS_SELECTOR, ".field-log .readonly"
                ).get_attribute("innerHTML")
                for text in [
                    "UUID mismatch",
                    "Could not read device UUID",
                    "aborted for security reasons",
                    "aborting upgrade",
                ]
            ),
        )
        self._assert_no_js_errors()

    def test_batch_main_progress_bar_updates(self):
        """Test batch main progress bar updates via websocket"""
        batch_operation = BatchUpgradeOperation.objects.create(
            build=self.build2, status="in-progress"
        )
        UpgradeOperation.objects.create(
            device=self.device1,
            image=self.image2,
            batch=batch_operation,
            status="in-progress",
            progress=25,
        )
        UpgradeOperation.objects.create(
            device=self.device2,
            image=self.image2,
            batch=batch_operation,
            status="in-progress",
            progress=0,
        )
        self._prepare_batch(batch_operation)
        self.wait_until(
            EC.presence_of_element_located((By.CSS_SELECTOR, ".batch-main-progress"))
        )
        main_progress_element = self.find_element(
            By.CSS_SELECTOR, ".batch-main-progress"
        )
        self.assertTrue(
            main_progress_element.is_displayed(), "Main progress should be visible"
        )
        publisher = BatchUpgradeProgressPublisher(batch_operation.pk)
        publisher.publish_batch_status(status="in-progress", completed=1, total=2)
        self._check_progress_text("50%")
        progress_fill = self.find_element(
            By.CSS_SELECTOR, ".batch-main-progress .upgrade-progress-fill"
        )
        style = progress_fill.get_attribute("style")
        self.assertIn("width: 50%", style)
        publisher.publish_batch_status(status="success", completed=2, total=2)
        self._check_progress_text("100%")
        self._wait_for_realtime_update(
            EC.presence_of_element_located(
                (
                    By.CSS_SELECTOR,
                    ".batch-main-progress .upgrade-progress-fill.completed-successfully",
                )
            ),
        )
        self._wait_for_realtime_update(
            EC.presence_of_element_located(
                (
                    By.CSS_SELECTOR,
                    ".batch-main-progress"
                    " .upgrade-progress-fill.completed-successfully[style*='width: 100%']",
                )
            ),
        )
        progress_fill = self.find_element(
            By.CSS_SELECTOR,
            ".batch-main-progress .upgrade-progress-fill.completed-successfully",
        )
        style = progress_fill.get_attribute("style")
        self.assertIn("width: 100%", style)
        self._assert_no_js_errors()

    def test_scheduled_batch_reveals_operations_when_started(self):
        """A scheduled batch keeps the operations table in the DOM but hidden.
        When it leaves the scheduled state, the page reveals the table and pulls
        the current-state snapshot over the websocket, so the device operations
        appear live without a manual refresh."""
        batch_operation = BatchUpgradeOperation.objects.create(
            build=self.build2,
            status="scheduled",
            scheduled_at=timezone.now() + timedelta(days=1),
        )
        self.login(username=self.admin.username, password=self.admin_password)
        self.open(
            reverse(
                f"admin:{self.firmware_app_label}_batchupgradeoperation_change",
                args=[batch_operation.pk],
            )
        )
        self.hide_loading_overlay()
        self._wait_for_realtime_script(
            "return window.batchUpgradeProgressWebSocket && "
            "window.batchUpgradeProgressWebSocket.readyState === 1;",
        )
        self.assertFalse(
            self.find_element(
                By.ID, "upgrade-operations-section", wait_for="presence"
            ).is_displayed(),
            "The operations table should be hidden while the batch is scheduled",
        )
        batch_operation.status = "in-progress"
        batch_operation.save(update_fields=["status"])
        UpgradeOperation.objects.create(
            device=self.device1,
            image=self.image2,
            batch=batch_operation,
            status="in-progress",
            progress=0,
        )
        publisher = BatchUpgradeProgressPublisher(batch_operation.pk)
        publisher.publish_batch_status(status="in-progress", completed=0, total=1)
        self._wait_for_realtime_update(
            EC.presence_of_element_located(
                (By.CSS_SELECTOR, "#result_list tbody tr.row1 .device-link")
            )
        )
        self.assertTrue(
            self.find_element(By.ID, "upgrade-operations-section").is_displayed()
        )
        self.assertEqual(
            len(self.find_elements(By.CSS_SELECTOR, "#result_list tbody tr.row1")),
            1,
        )
        self._assert_no_js_errors(ignore_websockets=True)

    def test_pending_completion_text(self):
        """Check initial and WebSocket-updated completion text with pending operations."""
        batch_operation = BatchUpgradeOperation.objects.create(
            build=self.build2, status="in-progress"
        )
        UpgradeOperation.objects.create(
            device=self.device1,
            image=self.image2,
            batch=batch_operation,
            status="success",
        )
        UpgradeOperation.objects.create(
            device=self.device2,
            image=self.image2,
            batch=batch_operation,
            status="in-progress",
        )
        UpgradeOperation.objects.create(
            device=self.device3,
            image=self.image2,
            batch=batch_operation,
            status="pending",
            is_persistent=True,
        )
        self._prepare_batch(batch_operation)
        WebDriverWait(self.web_driver, 10).until(
            EC.text_to_be_present_in_element(
                (By.CSS_SELECTOR, ".field-completed .readonly"),
                "1 complete, 1 pending",
            )
        )
        publisher = BatchUpgradeProgressPublisher(batch_operation.pk)
        publisher.publish_batch_status(
            status="in-progress", completed=1, total=3, pending=2
        )
        WebDriverWait(self.web_driver, 10).until(
            EC.text_to_be_present_in_element(
                (By.CSS_SELECTOR, ".field-completed .readonly"),
                "1 complete, 2 pending",
            )
        )
        publisher.publish_batch_status(
            status="success", completed=3, total=3, pending=0
        )
        WebDriverWait(self.web_driver, 10).until(
            EC.text_to_be_present_in_element(
                (By.CSS_SELECTOR, ".field-completed .readonly"),
                "3 out of 3",
            )
        )
        self._assert_no_js_errors()

    def test_pending_indicator(self):
        """Render pending operations with the orange status indicator."""
        batch_operation = BatchUpgradeOperation.objects.create(
            build=self.build2, status="in-progress"
        )
        UpgradeOperation.objects.create(
            device=self.device1,
            image=self.image2,
            batch=batch_operation,
            status="pending",
            is_persistent=True,
        )
        self._prepare_batch(batch_operation)
        WebDriverWait(self.web_driver, 10).until(
            EC.presence_of_element_located(
                (
                    By.CSS_SELECTOR,
                    "#result_list .status-cell .upgrade-progress-fill.pending",
                )
            )
        )
        self._assert_no_js_errors()

    def test_individual_operation_progress_updates(self):
        """Test individual operation progress updates within batch upgrade"""
        batch_operation = BatchUpgradeOperation.objects.create(
            build=self.build2, status="in-progress"
        )
        operation1 = UpgradeOperation.objects.create(
            device=self.device1,
            image=self.image2,
            batch=batch_operation,
            status="in-progress",
            progress=0,
        )
        UpgradeOperation.objects.create(
            device=self.device2,
            image=self.image2,
            batch=batch_operation,
            status="in-progress",
            progress=10,
        )
        self._prepare_batch(batch_operation)
        status_containers = self.wait_until(
            EC.presence_of_all_elements_located(
                (By.CSS_SELECTOR, "#result_list .status-cell .upgrade-status-container")
            )
        )
        self.assertEqual(len(status_containers), 2)
        publisher = BatchUpgradeProgressPublisher(batch_operation.pk)
        device_info = {
            "device_id": self.device1.pk,
            "device_name": self.device1.name,
            "image_name": str(self.image2),
        }
        publisher.publish_operation_progress(
            operation_id=str(operation1.pk),
            status="in-progress",
            progress=50,
            modified=operation1.modified,
            device_info=device_info,
        )
        # Wait for websocket message to propagate and update individual operation progress
        self._wait_for_realtime_update(
            lambda driver: self._check_operation_progress("in-progress", "width: 50%"),
        )
        self.assertCountEqual(
            [
                label.get_attribute("textContent")
                for label in self.find_elements(
                    By.CSS_SELECTOR,
                    "#result_list .upgrade-progress-text:not(.on-fill)",
                )
            ],
            ["in progress 50%", "in progress 10%"],
        )
        publisher.publish_operation_progress(
            operation_id=str(operation1.pk),
            status="success",
            progress=100,
            modified=operation1.modified,
            device_info=device_info,
        )
        self._wait_for_realtime_update(
            lambda driver: self._check_operation_progress("success", "width: 100%"),
        )
        self.assertCountEqual(
            [
                label.get_attribute("textContent")
                for label in self.find_elements(
                    By.CSS_SELECTOR,
                    "#result_list .upgrade-progress-text:not(.on-fill)",
                )
            ],
            ["success", "in progress 10%"],
        )
        self._assert_no_js_errors()

        # open individual upgrade page and ensure real time updates work there too
        links = self.find_elements(By.CSS_SELECTOR, ".results-container .device-link")
        self.assertEqual(len(links), 2)
        self.open(
            reverse(
                f"admin:{self.firmware_app_label}_upgradeoperation_change",
                args=[operation1.id],
            )
        )
        self.wait_for_presence(
            By.CSS_SELECTOR, ".upgrade-status-container .upgrade-progress-fill"
        )
        self.wait_until(
            EC.text_to_be_present_in_element_attribute(
                (By.CSS_SELECTOR, ".upgrade-status-container .upgrade-progress-fill"),
                "style",
                "width: 0%",
            )
        )
        self._assert_no_js_errors()

        with self.subTest("Ensure progress update is rendered correctly"):
            operation1.progress = 50
            operation1.log = "significant progress"
            operation1.save()
            progress_fill = self.find_element(
                By.CSS_SELECTOR, ".upgrade-status-container .upgrade-progress-fill"
            )
            self._wait_for_realtime_update(
                lambda d: "50%" in progress_fill.get_attribute("style")
            )
            progress_text = self.find_element(
                By.CSS_SELECTOR, ".upgrade-status-container .upgrade-progress-text"
            ).text
            self.assertEqual(progress_text, "50%")
            status_field = self.find_element(By.CSS_SELECTOR, ".field-status .readonly")
            status_text = status_field.get_attribute("textContent").strip()
            self.assertIn("in progress", status_text)
            log = self.find_element(By.CSS_SELECTOR, ".field-log .readonly").text
            self.assertEqual(log, "significant progress")
            self._assert_no_js_errors()

        with self.subTest("Ensure abortion is rendered correctly"):
            operation1.progress = 0
            operation1.log = "Aborted for testing purposes."
            operation1.status = "aborted"
            operation1.save()
            progress_fill = self.find_element(
                By.CSS_SELECTOR,
                ".upgrade-status-container .upgrade-progress-fill.aborted",
            )
            self._wait_for_realtime_update(
                lambda d: "100%" in progress_fill.get_attribute("style")
            )
            progress_text = self.web_driver.find_elements(
                By.CSS_SELECTOR, ".upgrade-status-container .upgrade-progress-text"
            )
            self.assertEqual(progress_text, [])
            status_field = self.find_element(By.CSS_SELECTOR, ".field-status .readonly")
            status_text = status_field.get_attribute("textContent").strip()
            self.assertIn("aborted", status_text)
            log = self.find_element(By.CSS_SELECTOR, ".field-log .readonly").text
            self.assertEqual(log, "Aborted for testing purposes.")
            self._assert_no_js_errors()

        with self.subTest("Ensure cancellation is rendered correctly"):
            operation1.log = "Cancelled for testing purposes."
            operation1.status = "cancelled"
            operation1.save()
            progress_fill = self.find_element(
                By.CSS_SELECTOR,
                ".upgrade-status-container .upgrade-progress-fill.cancelled",
            )
            self._wait_for_realtime_update(
                lambda d: "100%" in progress_fill.get_attribute("style")
            )
            progress_text = self.web_driver.find_elements(
                By.CSS_SELECTOR, ".upgrade-status-container .upgrade-progress-text"
            )
            self.assertEqual(progress_text, [])
            status_field = self.find_element(By.CSS_SELECTOR, ".field-status .readonly")
            status_text = status_field.get_attribute("textContent").strip()
            self.assertIn("cancelled", status_text)
            log = self.find_element(By.CSS_SELECTOR, ".field-log .readonly").text
            self.assertEqual(log, "Cancelled for testing purposes.")
            self._assert_no_js_errors()

        with self.subTest("Ensure failure is rendered correctly"):
            operation1.log = "Failed because whatever."
            operation1.status = "failed"
            operation1.save()
            progress_fill = self.find_element(
                By.CSS_SELECTOR,
                ".upgrade-status-container .upgrade-progress-fill.failed",
            )
            self._wait_for_realtime_update(
                lambda d: "100%" in progress_fill.get_attribute("style")
            )
            progress_text = self.web_driver.find_elements(
                By.CSS_SELECTOR, ".upgrade-status-container .upgrade-progress-text"
            )
            self.assertEqual(progress_text, [])
            status_field = self.find_element(By.CSS_SELECTOR, ".field-status .readonly")
            status_text = status_field.get_attribute("textContent").strip()
            self.assertIn("failed", status_text)
            log = self.find_element(By.CSS_SELECTOR, ".field-log .readonly").text
            self.assertEqual(log, "Failed because whatever.")
            self._assert_no_js_errors()

        with self.subTest("Ensure success is rendered correctly"):
            operation1.log = "Succeeded because you're very smart!"
            operation1.status = "success"
            operation1.save()
            progress_fill = self.find_element(
                By.CSS_SELECTOR,
                ".upgrade-status-container .upgrade-progress-fill.success",
            )
            self._wait_for_realtime_update(
                lambda d: "100%" in progress_fill.get_attribute("style")
            )
            progress_text = self.find_element(
                By.CSS_SELECTOR, ".upgrade-status-container .upgrade-progress-text"
            ).text
            self.assertEqual(progress_text, "100%")
            status_field = self.find_element(By.CSS_SELECTOR, ".field-status .readonly")
            status_text = status_field.get_attribute("textContent").strip()
            self.assertIn("success", status_text)
            log = self.find_element(By.CSS_SELECTOR, ".field-log .readonly").text
            self.assertEqual(log, "Succeeded because you're very smart!")
            self._assert_no_js_errors()

    def test_batch_retry_details_update_live(self):
        batch = BatchUpgradeOperation.objects.create(
            build=self.build2, status="in-progress", is_persistent=True
        )
        operation = UpgradeOperation.objects.create(
            device=self.device1,
            image=self.image2,
            batch=batch,
            status="in-progress",
            is_persistent=True,
            retry_count=0,
        )
        UpgradeOperation.objects.filter(pk=operation.pk).update(
            modified=timezone.now() - timedelta(hours=1)
        )
        operation.refresh_from_db()
        self._prepare_batch(batch)
        row_selector = f'#result_list .status-cell[data-operation-id="{operation.pk}"]'
        original_modified = (
            self.find_element(By.CSS_SELECTOR, row_selector)
            .find_element(By.XPATH, "..")
            .find_element(By.CSS_SELECTOR, "td.last-updated-cell")
            .text
        )
        next_retry_at = timezone.now() + timedelta(hours=1)
        operation.status = "pending"
        operation.retry_count = 2
        operation.next_retry_at = next_retry_at
        operation.save()
        expected_next_retry = self.web_driver.execute_script(
            "return getFormattedDateTimeString(arguments[0]);",
            next_retry_at.isoformat(),
        )
        expected_modified = self.web_driver.execute_script(
            "return getFormattedDateTimeString(arguments[0]);",
            operation.modified.isoformat(),
        )

        def retry_details_are_updated(driver):
            row = driver.find_element(By.CSS_SELECTOR, row_selector).find_element(
                By.XPATH, ".."
            )
            retry_count = row.find_element(By.CSS_SELECTOR, "td.retry-count-cell").text
            next_retry = row.find_element(By.CSS_SELECTOR, "td.next-retry-cell").text
            modified = row.find_element(By.CSS_SELECTOR, "td.last-updated-cell").text
            return (
                retry_count == "2"
                and next_retry == expected_next_retry
                and modified == expected_modified
                and modified != original_modified
            )

        WebDriverWait(self.web_driver, 10).until(retry_details_are_updated)
        self._assert_no_js_errors()

    def test_detail_retry_fields_update_live(self):
        operation = UpgradeOperation.objects.create(
            device=self.device,
            image=self.image2,
            status="in-progress",
            is_persistent=True,
            retry_count=0,
        )
        self.login(username=self.admin.username, password=self.admin_password)
        self.open(
            reverse(
                f"admin:{self.firmware_app_label}_upgradeoperation_change",
                args=[operation.pk],
            )
        )
        WebDriverWait(self.web_driver, 10).until(
            lambda driver: driver.execute_script(
                "return window.upgradeProgressWebSocket && window.upgradeProgressWebSocket.readyState === 1;"
            )
        )
        # A persistent operation without retries does not show retry details.
        retry_count_row = self.web_driver.find_element(
            By.CSS_SELECTOR, ".field-retry_count"
        )
        next_retry_row = self.web_driver.find_element(
            By.CSS_SELECTOR, ".field-next_retry_at"
        )
        self.assertFalse(retry_count_row.is_displayed())
        self.assertFalse(next_retry_row.is_displayed())
        # A scheduled retry reveals and populates both fields.
        next_retry_at = timezone.now() + timedelta(hours=1)
        operation.status = "pending"
        operation.retry_count = 1
        operation.next_retry_at = next_retry_at
        operation.save()
        expected_next_retry = self.web_driver.execute_script(
            "return getFormattedDateTimeString(arguments[0]);",
            next_retry_at.isoformat(),
        )
        WebDriverWait(self.web_driver, 10).until(
            lambda driver: (
                driver.find_element(
                    By.CSS_SELECTOR, ".field-retry_count"
                ).is_displayed()
                and driver.find_element(
                    By.CSS_SELECTOR, ".field-retry_count .readonly"
                ).text
                == "1"
                and driver.find_element(
                    By.CSS_SELECTOR, ".field-next_retry_at"
                ).is_displayed()
                and driver.find_element(
                    By.CSS_SELECTOR, ".field-next_retry_at .readonly"
                ).text
                == expected_next_retry
            )
        )
        # Dispatching the retry clears both fields again.
        operation.status = "in-progress"
        operation.retry_count = 0
        operation.next_retry_at = None
        operation.save()
        WebDriverWait(self.web_driver, 10).until(
            lambda driver: not driver.find_element(
                By.CSS_SELECTOR, ".field-retry_count"
            ).is_displayed()
            and not driver.find_element(
                By.CSS_SELECTOR, ".field-next_retry_at"
            ).is_displayed()
        )
        self._assert_no_js_errors()

    def test_batch_completion_with_mixed_results(self):
        """Test batch completion with partial success scenario"""
        batch_operation = BatchUpgradeOperation.objects.create(
            build=self.build2, status="in-progress"
        )
        UpgradeOperation.objects.create(
            device=self.device1,
            image=self.image2,
            batch=batch_operation,
            status="success",
            progress=100,
        )
        UpgradeOperation.objects.create(
            device=self.device2,
            image=self.image2,
            batch=batch_operation,
            status="failed",
            progress=45,
        )
        self._prepare_batch(batch_operation)
        self.wait_until(
            EC.presence_of_element_located((By.CSS_SELECTOR, ".batch-main-progress"))
        )
        publisher = BatchUpgradeProgressPublisher(batch_operation.pk)
        publisher.publish_batch_status(status="failed", total=2, completed=2)
        self._wait_for_realtime_update(
            EC.visibility_of_element_located(
                (
                    By.CSS_SELECTOR,
                    ".batch-main-progress .upgrade-progress-fill.partial-success[style*='width: 100%']",
                )
            ),
        )
        status_field = self.find_element(By.CSS_SELECTOR, ".field-status .readonly")
        status_text = status_field.get_attribute("textContent").strip()
        self.assertIn("completed with some failures", status_text)
        self._assert_no_js_errors()

    def test_batch_waiting_status(self):
        batch_operation = BatchUpgradeOperation.objects.create(
            build=self.build2, status="in-progress", is_persistent=True
        )
        UpgradeOperation.objects.create(
            device=self.device1,
            image=self.image2,
            batch=batch_operation,
            status="success",
            progress=100,
        )
        UpgradeOperation.objects.create(
            device=self.device2,
            image=self.image2,
            batch=batch_operation,
            status="pending",
            is_persistent=True,
        )
        self._prepare_batch(batch_operation)
        self.wait_until(
            EC.text_to_be_present_in_element(
                (By.CSS_SELECTOR, ".field-status .readonly"), "waiting for devices"
            )
        )
        self.find_element(
            By.CSS_SELECTOR, ".batch-main-progress .upgrade-progress-fill.pending"
        )
        self.assertEqual(
            self.find_element(
                By.CSS_SELECTOR, ".batch-main-progress .upgrade-progress-text"
            ).text,
            "50%",
        )
        publisher = BatchUpgradeProgressPublisher(batch_operation.pk)
        publisher.publish_batch_status(
            status="in-progress", total=2, completed=0, pending=2
        )
        self._wait_for_realtime_update(
            lambda driver: not driver.find_elements(
                By.CSS_SELECTOR, ".batch-main-progress .upgrade-progress-text"
            ),
        )
        self.wait_for_presence(
            By.CSS_SELECTOR, ".batch-main-progress .upgrade-progress-fill.pending"
        )
        publisher.publish_batch_status(
            status="in-progress", total=2, completed=1, pending=0
        )
        self._wait_for_realtime_update(
            EC.visibility_of_element_located(
                (
                    By.CSS_SELECTOR,
                    ".batch-main-progress .upgrade-progress-fill.in-progress",
                )
            ),
        )
        status_text = self.find_element(
            By.CSS_SELECTOR, ".field-status .readonly"
        ).get_attribute("textContent")
        self.assertIn("in progress", status_text)
        self.assertNotIn("waiting for devices", status_text)
        self._assert_no_js_errors()

    def test_batch_completion_all_successful(self):
        """Test batch completion where all operations succeed"""
        batch_operation = BatchUpgradeOperation.objects.create(
            build=self.build2, status="in-progress"
        )
        UpgradeOperation.objects.create(
            device=self.device1,
            image=self.image2,
            batch=batch_operation,
            status="success",
            progress=100,
        )
        UpgradeOperation.objects.create(
            device=self.device2,
            image=self.image2,
            batch=batch_operation,
            status="success",
            progress=100,
        )
        self._prepare_batch(batch_operation)
        self.wait_until(
            EC.presence_of_element_located((By.CSS_SELECTOR, ".batch-main-progress"))
        )
        publisher = BatchUpgradeProgressPublisher(batch_operation.pk)
        publisher.publish_batch_status(status="success", total=2, completed=2)
        self._wait_for_realtime_update(
            EC.visibility_of_element_located(
                (
                    By.CSS_SELECTOR,
                    ".batch-main-progress .upgrade-progress-fill.completed-successfully",
                )
            ),
        )
        progress_text = self.find_element(
            By.CSS_SELECTOR, ".batch-main-progress .upgrade-progress-text"
        ).text
        self.assertEqual(progress_text, "100%")
        status_field = self.find_element(By.CSS_SELECTOR, ".field-status .readonly")
        status_text = status_field.get_attribute("textContent").strip()
        self.assertIn("completed successfully", status_text)
        self._assert_no_js_errors()

    def test_dynamic_operation_addition_to_batch(self):
        """Test dynamic addition of new operations to batch upgrade view"""
        batch_operation = BatchUpgradeOperation.objects.create(
            build=self.build2, status="in-progress"
        )
        UpgradeOperation.objects.create(
            device=self.device1,
            image=self.image2,
            batch=batch_operation,
            status="in-progress",
            progress=50,
        )
        self._prepare_batch(batch_operation)
        initial_rows = self.wait_until(
            EC.presence_of_all_elements_located(
                (By.CSS_SELECTOR, "#result_list tbody tr")
            )
        )
        self.assertEqual(len(initial_rows), 1)
        publisher = BatchUpgradeProgressPublisher(batch_operation.pk)
        operation2 = UpgradeOperation.objects.create(
            device=self.device2,
            image=self.image2,
            batch=batch_operation,
            status="in-progress",
            progress=0,
        )
        device_info_2 = {
            "device_id": self.device2.pk,
            "device_name": self.device2.name,
            "image_name": str(self.image2),
        }
        publisher.publish_operation_progress(
            str(operation2.pk), "in-progress", 0, operation2.modified, device_info_2
        )
        # Wait for websocket message to propagate and add new row
        self._wait_for_realtime_update(lambda driver: self._check_row_count(2))
        device_links = self.find_elements(By.CSS_SELECTOR, "#result_list .device-link")
        device_names = [link.text for link in device_links]
        self.assertIn(self.device2.name, device_names)
        status_containers = self.find_elements(
            By.CSS_SELECTOR, "#result_list .status-cell .upgrade-status-container"
        )
        self.assertEqual(len(status_containers), 2)
        self._assert_no_js_errors()
