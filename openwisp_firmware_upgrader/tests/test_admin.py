import json
import re
from datetime import datetime, timedelta
from datetime import timezone as datetime_timezone
from unittest import mock, skipUnless
from zoneinfo import ZoneInfo

import django
import swapper
from django.conf import settings
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import transaction
from django.test import RequestFactory, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import get_format, localize
from django.utils.timezone import localtime

from openwisp_controller.config.tests.test_admin import TestAdmin as TestConfigAdmin
from openwisp_controller.connection import settings as conn_settings
from openwisp_firmware_upgrader.admin import (
    MAX_CREDENTIALLESS_DEVICES,
    BatchUpgradeConfirmationForm,
    BatchUpgradeOperationAdmin,
    BuildAdmin,
    DeviceAdmin,
    DeviceFirmwareForm,
    DeviceFirmwareInline,
    DeviceUpgradeOperationInline,
    FirmwareImageInline,
    UpgradeOperationAdmin,
    admin,
)
from openwisp_users.tests.utils import TestMultitenantAdminMixin
from openwisp_utils.tests import capture_stderr

from .. import settings as app_settings
from ..hardware import REVERSE_FIRMWARE_IMAGE_MAP
from ..swapper import load_model
from ..upgraders.openwisp import OpenWisp1
from .base import TestUpgraderMixin, time_travel

User = get_user_model()

Build = load_model("Build")
Category = load_model("Category")
DeviceFirmware = load_model("DeviceFirmware")
FirmwareImage = load_model("FirmwareImage")
UpgradeOperation = load_model("UpgradeOperation")
BatchUpgradeOperation = load_model("BatchUpgradeOperation")
Device = swapper.load_model("config", "Device")
Organization = swapper.load_model("openwisp_users", "Organization")
Location = swapper.load_model("geo", "Location")
DeviceLocation = swapper.load_model("geo", "DeviceLocation")
DeviceConnection = swapper.load_model("connection", "DeviceConnection")


class MockRequest:
    pass


class BaseTestAdmin(TestMultitenantAdminMixin, TestUpgraderMixin):
    app_label = Build._meta.app_label
    config_app_label = Device._meta.app_label
    _device_params = TestConfigAdmin._device_params.copy()
    _device_params.update(
        {
            "devicefirmware-0-image": "",
            "devicefirmware-0-id": "",
            "devicefirmware-TOTAL_FORMS": 0,
            "devicefirmware-INITIAL_FORMS": 0,
            "devicefirmware-MIN_NUM_FORMS": 0,
            "devicefirmware-MAX_NUM_FORMS": 1,
            "deviceconnection_set-TOTAL_FORMS": 1,
            "deviceconnection_set-INITIAL_FORMS": 1,
            "devicelocation-TOTAL_FORMS": 1,
            "devicelocation-INITIAL_FORMS": 0,
            "devicelocation-MIN_NUM_FORMS": 0,
            "devicelocation-MAX_NUM_FORMS": 1,
            "config-INITIAL_FORMS": 1,
        }
    )

    def _get_device_params(
        self, device, device_conn, fw_image, device_fw=None, upgrade_options=""
    ):
        device_params = self._device_params.copy()
        device_params.update(
            {
                "model": device.model,
                "organization": str(device.organization.id),
                "config-0-id": str(device.config.pk),
                "config-0-device": str(device.id),
                "deviceconnection_set-0-credentials": str(device_conn.credentials_id),
                "deviceconnection_set-0-id": str(device_conn.id),
                "deviceconnection_set-0-update_strategy": device_conn.update_strategy,
                "devicefirmware-0-image": str(fw_image.id),
                "devicefirmware-0-upgrade_options": upgrade_options,
                "deviceconnection_set-0-enabled": True,
                "devicefirmware-TOTAL_FORMS": 1,
                "devicefirmware-INITIAL_FORMS": 0,
                "upgradeoperation_set-TOTAL_FORMS": 0,
                "upgradeoperation_set-INITIAL_FORMS": 0,
                "upgradeoperation_set-MIN_NUM_FORMS": 0,
                "upgradeoperation_set-MAX_NUM_FORMS": 0,
                "_continue": True,
            }
        )
        if device_fw:
            device_params.update(
                {
                    "devicefirmware-0-id": str(device_fw.id),
                    "devicefirmware-TOTAL_FORMS": 1,
                    "devicefirmware-INITIAL_FORMS": 1,
                }
            )
        return device_params

    def setUp(self, *args, **kwargs):
        super().setUp(*args, **kwargs)
        self.factory = RequestFactory()

    def make_device_admin_request(self, pk):
        return self.factory.get(
            reverse(f"admin:{self.config_app_label}_device_change", args=[pk])
        )

    @property
    def build_list_url(self):
        return reverse(f"admin:{self.app_label}_build_changelist")


@override_settings(LANGUAGE_CODE="en")
class TestAdmin(BaseTestAdmin, TestCase):
    _mock_upgrade = "openwisp_firmware_upgrader.upgraders.openwrt.OpenWrt.upgrade"
    _mock_connect = "openwisp_controller.connection.models.DeviceConnection.connect"

    def test_build_list(self):
        self._login()
        build = self._create_build()
        r = self.client.get(self.build_list_url)
        self.assertContains(r, str(build))

    def test_build_list_upgrade_action(self):
        self._login()
        self._create_build()
        r = self.client.get(self.build_list_url)
        self.assertContains(r, '<option value="upgrade_selected">')

    def test_upgrade_build_admin(self):
        self._login()
        b = self._create_build()
        path = reverse(f"admin:{self.app_label}_build_change", args=[b.pk])
        r = self.client.get(path)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Launch mass upgrade operation")

    def test_upgrade_selected_error(self):
        self._login()
        b1 = self._create_build()
        b2 = self._create_build(version="0.2", category=b1.category)
        r = self.client.post(
            self.build_list_url,
            {"action": "upgrade_selected", ACTION_CHECKBOX_NAME: (b1.pk, b2.pk)},
            follow=True,
        )
        self.assertContains(r, '<li class="error">')
        self.assertContains(
            r, "only a single mass upgrade operation at time is supported"
        )

    def test_upgrade_intermediate_page_related(self):
        self._login()
        env = self._create_upgrade_env()
        with self.assertNumQueries(19):
            r = self.client.post(
                self.build_list_url,
                {
                    "action": "upgrade_selected",
                    ACTION_CHECKBOX_NAME: (env["build2"].pk,),
                },
                follow=True,
            )
        self.assertNotContains(r, '<input type="submit" name="upgrade_related"')

    def test_upgrade_intermediate_page_firmwareless(self):
        self._login()
        env = self._create_upgrade_env(device_firmware=False)
        with self.assertNumQueries(18):
            r = self.client.post(
                self.build_list_url,
                {
                    "action": "upgrade_selected",
                    ACTION_CHECKBOX_NAME: (env["build2"].pk,),
                },
                follow=True,
            )
        self.assertNotContains(
            r,
            'name="upgrade_related"',
        )
        self.assertContains(r, 'name="upgrade_all"')

    def _post_confirmation(self, build, **data):
        data.update({"action": "upgrade_selected", ACTION_CHECKBOX_NAME: (build.pk,)})
        return self.client.post(self.build_list_url, data, follow=True)

    def _device_url(self, device):
        return reverse(f"admin:{self.config_app_label}_device_change", args=[device.pk])

    def test_upgrade_intermediate_page_credentialless(self):
        self._login()
        for device_firmware in (True, False):
            for target in ("d1", "d2"):
                with self.subTest(device_firmware=device_firmware, target=target):
                    env = self._create_upgrade_env(
                        device_firmware=device_firmware,
                        organization=self._create_org(
                            name=f"org-{device_firmware}-{target}"
                        ),
                    )
                    bad = env[target]
                    other = env["d2" if target == "d1" else "d1"]
                    bad.deviceconnection_set.all().delete()
                    r = self._post_confirmation(env["build2"])
                    self.assertEqual(r.status_code, 200)
                    self.assertContains(
                        r, "no enabled credentials with a supported update strategy"
                    )
                    self.assertContains(r, f'<a href="{self._device_url(bad)}">')
                    self.assertContains(r, bad.name)
                    self.assertNotContains(r, self._device_url(other))
                    self.assertNotContains(r, "not shown")

    def test_upgrade_intermediate_page_credentialless_filtered(self):
        self._login()
        for device_firmware in (True, False):
            for field in ("group", "location"):
                with self.subTest(device_firmware=device_firmware, field=field):
                    org = self._create_org(name=f"org-{device_firmware}-{field}")
                    env = self._create_upgrade_env(
                        device_firmware=device_firmware, organization=org
                    )
                    inside, outside = env["d1"], env["d2"]
                    DeviceConnection.objects.filter(
                        device__in=[inside, outside]
                    ).delete()
                    if field == "group":
                        value = self._create_device_group(organization=org)
                        inside.group = value
                        inside.save()
                    else:
                        value = Location.objects.create(
                            name=f"loc-{device_firmware}", address="x", organization=org
                        )
                        DeviceLocation.objects.create(
                            content_object=inside, location=value
                        )
                    # every filtered device lacks credentials, so the
                    # confirmation fails and the page renders with the filter
                    r = self._post_confirmation(
                        env["build2"], upgrade_all="on", **{field: value.pk}
                    )
                    self.assertEqual(r.status_code, 200)
                    self.assertContains(r, f'<a href="{self._device_url(inside)}">')
                    self.assertNotContains(r, self._device_url(outside))

    def test_upgrade_intermediate_page_credentialless_cap(self):
        self._login()
        org = self._get_org()
        image = self._create_firmware_image(organization=org)
        devices = [
            self._create_device(
                name=f"nocred{i:02}",
                organization=org,
                mac_address=f"00:11:22:33:44:{i:02x}",
                model=image.boards[0],
            )
            for i in range(MAX_CREDENTIALLESS_DEVICES)
        ]
        self.assertEqual(len(devices), MAX_CREDENTIALLESS_DEVICES)
        with self.subTest("exactly the maximum"):
            with self.assertNumQueries(15):
                r = self._post_confirmation(image.build)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(
                len(r.context["credentialless_devices"]), MAX_CREDENTIALLESS_DEVICES
            )
            self.assertNotContains(r, "not shown")
        with self.subTest("above the maximum"):
            extra = self._create_device(
                name="nocred99",
                organization=org,
                mac_address="00:11:22:33:44:ff",
                model=image.boards[0],
            )
            r = self._post_confirmation(image.build)
            self.assertEqual(
                len(r.context["credentialless_devices"]), MAX_CREDENTIALLESS_DEVICES
            )
            self.assertContains(r, "not shown")
            self.assertNotContains(r, self._device_url(extra))

    def test_upgrade_credentialless_only_confirmation(self):
        self._login()
        env = self._create_upgrade_env()
        for case, changes in (
            ("disabled", {"enabled": False}),
            ("unmapped", {"update_strategy": "unmapped.Connector"}),
            ("deleted", None),
        ):
            # roll back each case so connections never leak between cases
            with transaction.atomic():
                if changes:
                    DeviceConnection.objects.update(**changes)
                else:
                    DeviceConnection.objects.all().delete()
                for button in ("upgrade_all", "upgrade_related"):
                    with self.subTest(case=case, button=button):
                        r = self._post_confirmation(
                            env["build2"],
                            upgrade_options='{"c": true}',
                            **{button: button},
                        )
                        self.assertEqual(r.status_code, 200)
                        self.assertContains(r, "none of the matching devices")
                        self.assertNotContains(r, "already updated")
                        self.assertContains(
                            r, "no enabled credentials with a supported"
                        )
                        for device in (env["d1"], env["d2"]):
                            self.assertContains(r, self._device_url(device))
                        self.assertNotContains(r, 'name="upgrade_related"')
                        # filters stay editable and resubmittable to correct
                        # the selection
                        self.assertContains(r, 'name="upgrade_all"')
                        self.assertContains(r, 'name="group"')
                        self.assertContains(r, 'name="location"')
                        self.assertEqual(BatchUpgradeOperation.objects.count(), 0)
                transaction.set_rollback(True)

    def test_upgrade_intermediate_page_keeps_known_only_choice(self):
        self._login()
        env = self._create_upgrade_env()
        # matching device without firmware record and without credentials
        self._create_device(
            name="nocred",
            organization=self._get_org(),
            mac_address="00:11:22:33:44:55",
            model=env["image2a"].boards[0],
        )
        r = self._post_confirmation(env["build2"])
        self.assertEqual(r.context["firmwareless_count"], 0)
        self.assertEqual(r.context["related_count"], 2)
        self.assertContains(r, 'name="upgrade_related"')
        self.assertContains(r, 'name="upgrade_all"')

    def test_upgrade_intermediate_page_hides_unmanaged_devices(self):
        org1 = self._get_org()
        org2 = self._create_org(name="Org 2", slug="org2")
        # a shared category later gets an owner while the firmware records
        # still point to devices of another organization
        category = self._create_category(organization=None)
        env = self._create_upgrade_env(organization=org2, category=category)
        Category.objects.filter(pk=category.pk).update(organization=org1)
        env["d1"].deviceconnection_set.all().delete()
        self._create_administrator(organizations=[org1])
        self._login(username="administrator", password="tester")
        r = self._post_confirmation(env["build2"])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context["related_count"], 0)
        self.assertEqual(r.context["credentialless_devices"], [])
        self.assertFalse(r.context["has_firmwareless"])
        for device in (env["d1"], env["d2"]):
            self.assertNotContains(r, self._device_url(device))
            self.assertNotContains(r, device.name)

    def test_view_device_administrator(self):
        device_fw = self._create_device_firmware()
        org = self._get_org()
        self._create_administrator(organizations=[org])
        self._login(username="administrator", password="tester")
        url = reverse(
            f"admin:{self.config_app_label}_device_change", args=[device_fw.device_id]
        )
        r = self.client.get(url)
        self.assertContains(r, str(device_fw.image_id))

    def test_confirmation_persistence(self):
        self._login()
        env = self._create_upgrade_env()
        r = self.client.post(
            self.build_list_url,
            {
                "action": "upgrade_selected",
                ACTION_CHECKBOX_NAME: (env["build2"].pk,),
            },
            follow=True,
        )
        self.assertContains(r, 'name="is_persistent"')
        self.assertTrue(r.context["form"].fields["is_persistent"].initial)

    def test_confirmation_schedule(self):
        self._login()
        env = self._create_upgrade_env()
        r = self.client.post(
            self.build_list_url,
            {
                "action": "upgrade_selected",
                ACTION_CHECKBOX_NAME: (env["build2"].pk,),
            },
            follow=True,
        )
        self.assertContains(r, 'name="scheduled_at_0"')
        self.assertContains(r, 'name="scheduled_at_1"')
        self.assertContains(r, 'class="vDateField"')
        self.assertContains(r, 'class="vTimeField"')
        self.assertContains(r, 'aria-label="Scheduled date"')
        self.assertContains(r, 'aria-label="Scheduled time"')

    @mock.patch(
        "django.utils.timezone.now",
        return_value=datetime(2026, 1, 15, 12, tzinfo=datetime_timezone.utc),
    )
    def test_scheduled_upgrade_creates_batch(self, mocked_now):
        self._login()
        env = self._create_upgrade_env()
        due = (timezone.localtime() + timedelta(days=1)).replace(
            second=0, microsecond=0
        )
        r = self.client.post(
            self.build_list_url,
            {
                "action": "upgrade_selected",
                ACTION_CHECKBOX_NAME: (env["build2"].pk,),
                "upgrade_all": "on",
                "scheduled_at_0": due.strftime("%Y-%m-%d"),
                "scheduled_at_1": due.strftime("%H:%M"),
            },
            follow=True,
        )
        self.assertContains(r, "This mass upgrade has been scheduled")
        batch = BatchUpgradeOperation.objects.get(build=env["build2"])
        self.assertEqual(batch.status, "scheduled")
        self.assertTrue(batch.firmwareless)
        self.assertEqual(batch.scheduled_at, due)

    @mock.patch(
        "django.utils.timezone.now",
        return_value=datetime(2026, 1, 15, 12, tzinfo=datetime_timezone.utc),
    )
    def test_schedule_past_rejected(self, mocked_now):
        self._login()
        env = self._create_upgrade_env()
        past = timezone.localtime() - timedelta(hours=1)
        r = self.client.post(
            self.build_list_url,
            {
                "action": "upgrade_selected",
                ACTION_CHECKBOX_NAME: (env["build2"].pk,),
                "upgrade_all": "on",
                "scheduled_at_0": past.strftime("%Y-%m-%d"),
                "scheduled_at_1": past.strftime("%H:%M"),
            },
            follow=True,
        )
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "in the future")
        self.assertFalse(
            BatchUpgradeOperation.objects.filter(build=env["build2"]).exists()
        )

    @mock.patch(
        "django.utils.timezone.now",
        return_value=datetime(2026, 1, 15, 12, tzinfo=datetime_timezone.utc),
    )
    def test_scheduled_upgrade_related_persists_firmwareless_false(self, mocked_now):
        self._login()
        env = self._create_upgrade_env()
        due = timezone.localtime() + timedelta(days=1)
        self.client.post(
            self.build_list_url,
            {
                "action": "upgrade_selected",
                ACTION_CHECKBOX_NAME: (env["build2"].pk,),
                "upgrade_related": "on",
                "scheduled_at_0": due.strftime("%Y-%m-%d"),
                "scheduled_at_1": due.strftime("%H:%M"),
            },
            follow=True,
        )
        batch = BatchUpgradeOperation.objects.get(build=env["build2"])
        self.assertEqual(batch.status, "scheduled")
        self.assertFalse(batch.firmwareless)

    @override_settings(TIME_ZONE="Asia/Kolkata")
    @mock.patch(
        "django.utils.timezone.now",
        return_value=datetime(2026, 1, 15, 12, tzinfo=datetime_timezone.utc),
    )
    def test_schedule_server_timezone(self, mocked_now):
        # The admin datetime widget submits a naive wall-clock; it must be read
        # in the server timezone, not as UTC. Kolkata's +05:30 offset makes a
        # UTC misinterpretation land on a different instant.
        self._login()
        env = self._create_upgrade_env()
        due = (timezone.localtime() + timedelta(days=1)).replace(
            second=0, microsecond=0
        )
        self.client.post(
            self.build_list_url,
            {
                "action": "upgrade_selected",
                ACTION_CHECKBOX_NAME: (env["build2"].pk,),
                "upgrade_all": "on",
                "scheduled_at_0": due.strftime("%Y-%m-%d"),
                "scheduled_at_1": due.strftime("%H:%M"),
            },
            follow=True,
        )
        batch = BatchUpgradeOperation.objects.get(build=env["build2"])
        self.assertEqual(batch.scheduled_at, due)

    @override_settings(TIME_ZONE="Asia/Kolkata")
    @mock.patch(
        "django.utils.timezone.now",
        return_value=datetime(2026, 1, 15, 12, tzinfo=datetime_timezone.utc),
    )
    def test_schedule_browser_timezone(self, mocked_now):
        self._login()
        env = self._create_upgrade_env()
        browser_tz = ZoneInfo("America/New_York")
        due = (timezone.now().astimezone(browser_tz) + timedelta(days=1)).replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        date_format = get_format("DATE_INPUT_FORMATS")[0]
        self.client.post(
            self.build_list_url,
            {
                "action": "upgrade_selected",
                ACTION_CHECKBOX_NAME: (env["build2"].pk,),
                "upgrade_all": "on",
                "scheduled_at_0": due.strftime(date_format),
                "scheduled_at_1": due.strftime("%H:%M"),
                "scheduled_at_tz": "America/New_York",
            },
            follow=True,
        )
        batch = BatchUpgradeOperation.objects.get(build=env["build2"])
        self.assertEqual(batch.scheduled_at, due)

    @mock.patch(
        "django.utils.timezone.now",
        return_value=datetime(2026, 1, 15, 12, tzinfo=datetime_timezone.utc),
    )
    def test_schedule_invalid_timezone_rejected(self, mocked_now):
        self._login()
        env = self._create_upgrade_env()
        due = (timezone.localtime() + timedelta(days=1)).replace(
            second=0, microsecond=0
        )
        response = self.client.post(
            self.build_list_url,
            {
                "action": "upgrade_selected",
                ACTION_CHECKBOX_NAME: (env["build2"].pk,),
                "upgrade_all": "on",
                "scheduled_at_0": due.strftime("%Y-%m-%d"),
                "scheduled_at_1": due.strftime("%H:%M"),
                "scheduled_at_tz": "Not/AZone",
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Invalid timezone")
        self.assertFalse(
            BatchUpgradeOperation.objects.filter(build=env["build2"]).exists()
        )

    def test_batch_list_schedule(self):
        self._login()
        env = self._create_upgrade_env()
        due = timezone.now() + timedelta(days=1)
        scheduled = BatchUpgradeOperation.objects.create(
            build=env["build1"], status="scheduled", scheduled_at=due
        )
        idle = BatchUpgradeOperation.objects.create(build=env["build2"])
        url = reverse(f"admin:{self.app_label}_batchupgradeoperation_changelist")
        r = self.client.get(url)
        self.assertContains(r, f"({settings.TIME_ZONE})")
        self.assertContains(r, 'class="ow-browser-datetime"')
        self.assertContains(r, "field-created_display")
        self.assertContains(r, "field-group")
        self.assertContains(r, "field-location")
        self.assertNotContains(r, "field-firmwareless")
        self.assertNotContains(r, "field-modified")
        self.assertContains(r, "field-scheduled_at_display")
        r = self.client.get(url, {"status__exact": "scheduled"})
        self.assertContains(r, str(scheduled.pk))
        self.assertNotContains(r, str(idle.pk))

    def test_batch_detail_schedule(self):
        self._login()
        build = self._create_build()
        due = timezone.now() + timedelta(days=1)
        batch = BatchUpgradeOperation.objects.create(
            build=build, status="scheduled", scheduled_at=due, firmwareless=True
        )
        url = reverse(
            f"admin:{self.app_label}_batchupgradeoperation_change", args=[batch.pk]
        )
        r = self.client.get(url)
        self.assertContains(r, localize(localtime(due)))
        with mock.patch(
            "openwisp_firmware_upgrader.admin.get_language", return_value="it"
        ):
            r = self.client.get(url)
        self.assertContains(r, 'window.djangoLocale = "it";')

    def test_batch_action_buttons(self):
        self._login()
        build = self._create_build()
        due = timezone.now() + timedelta(days=1)

        def get_change(batch):
            url = reverse(
                f"admin:{self.app_label}_batchupgradeoperation_change", args=[batch.pk]
            )
            return self.client.get(url)

        with self.subTest("scheduled shows edit and cancel"):
            batch = BatchUpgradeOperation.objects.create(
                build=build, status="scheduled", scheduled_at=due
            )
            r = get_change(batch)
            self.assertContains(r, 'id="batch-reschedule-btn"')
            self.assertContains(r, 'id="batch-cancel-btn"')
            self.assertContains(r, 'id="ow-batch-cancel-modal"')
            self.assertContains(r, f"batchupgradeoperation/{batch.pk}/reschedule/")
            self.assertContains(r, 'id="batch-reschedule-group"')
            self.assertContains(r, 'id="batch-reschedule-location"')
            self.assertContains(r, 'id="batch-reschedule-persistent"')
            self.assertContains(r, 'id="batch-reschedule-firmwareless"')
            self.assertContains(r, "select2-input")
            self.assertContains(r, "mass-upgrade-select2.js")
            batch.delete()

        with self.subTest("in-progress shows cancel only"):
            batch = BatchUpgradeOperation.objects.create(
                build=build, status="in-progress"
            )
            r = get_change(batch)
            self.assertNotContains(r, 'id="batch-reschedule-btn"')
            self.assertContains(r, 'id="batch-cancel-btn"')
            self.assertContains(r, 'id="ow-batch-cancel-modal"')
            batch.delete()

        with self.subTest("terminal shows neither"):
            batch = BatchUpgradeOperation.objects.create(build=build, status="success")
            r = get_change(batch)
            self.assertNotContains(r, 'id="batch-cancel-btn"')
            self.assertNotContains(r, 'id="batch-reschedule-btn"')
            self.assertNotContains(r, 'id="ow-batch-cancel-modal"')

    def test_scheduled_batch_renders_operations_table(self):
        self._login()
        build = self._create_build()

        def get_change(batch):
            url = reverse(
                f"admin:{self.app_label}_batchupgradeoperation_change", args=[batch.pk]
            )
            return self.client.get(url)

        with self.subTest("scheduled keeps the table in the DOM but hidden"):
            batch = BatchUpgradeOperation.objects.create(
                build=build,
                status="scheduled",
                scheduled_at=timezone.now() + timedelta(days=1),
            )
            r = get_change(batch)
            self.assertContains(r, 'id="upgrade-operations-section" class="ow-hide"')
            self.assertContains(r, 'id="result_list"')
            batch.delete()

        with self.subTest("in-progress shows the operations section"):
            batch = BatchUpgradeOperation.objects.create(
                build=build, status="in-progress"
            )
            r = get_change(batch)
            self.assertContains(r, 'id="upgrade-operations-section"')
            self.assertNotContains(r, 'id="upgrade-operations-section" class="ow-hide"')
            self.assertContains(r, 'id="result_list"')
            self.assertContains(r, 'class="search-section"')

    def test_batch_actions_hidden_for_view_only_user(self):
        org = self._get_org()
        build = self._create_build(organization=org)
        batch = BatchUpgradeOperation.objects.create(
            build=build,
            status="scheduled",
            scheduled_at=timezone.now() + timedelta(days=1),
        )
        operator = self._create_operator(organizations=[org])
        self.client.force_login(operator)
        url = reverse(
            f"admin:{self.app_label}_batchupgradeoperation_change", args=[batch.pk]
        )
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, 'id="batch-cancel-btn"')
        self.assertNotContains(r, 'id="batch-reschedule-btn"')
        self.assertNotContains(r, "batch-actions.js")
        self.assertNotContains(r, 'id="ow-batch-cancel-modal"')

    @mock.patch(
        "django.utils.timezone.now",
        return_value=datetime(2026, 1, 15, 12, tzinfo=datetime_timezone.utc),
    )
    def test_batch_actions_without_api(self, mocked_now):
        self._login()
        build = self._create_build()
        group = self._create_device_group(organization=build.category.organization)
        location = Location.objects.create(
            name="Office",
            address="123 Main St",
            organization=build.category.organization,
        )
        batch = BatchUpgradeOperation.objects.create(
            build=build,
            status="scheduled",
            scheduled_at=timezone.now() + timedelta(days=1),
            group=group,
            location=location,
            is_persistent=True,
            firmwareless=True,
        )
        change_url = reverse(
            f"admin:{self.app_label}_batchupgradeoperation_change", args=[batch.pk]
        )
        reschedule_url = reverse(
            f"admin:{self.app_label}_batchupgradeoperation_reschedule", args=[batch.pk]
        )
        cancel_url = reverse(
            f"admin:{self.app_label}_batchupgradeoperation_cancel", args=[batch.pk]
        )
        with mock.patch(
            "openwisp_firmware_upgrader.admin.app_settings.FIRMWARE_UPGRADER_API",
            False,
        ):
            response = self.client.get(change_url)
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, 'id="batch-cancel-btn"')
            self.assertContains(response, "batch-actions.js")
            new_time = (timezone.localtime() + timedelta(days=2)).replace(
                second=0, microsecond=0
            )
            response = self.client.post(
                reschedule_url,
                data=json.dumps(
                    {
                        "scheduled_at_0": new_time.strftime("%Y-%m-%d"),
                        "scheduled_at_1": new_time.strftime("%H:%M"),
                        "scheduled_at_tz": "",
                    }
                ),
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 200)
            batch.refresh_from_db()
            self.assertEqual(batch.scheduled_at, new_time)
            self.assertEqual(batch.group, group)
            self.assertEqual(batch.location, location)
            self.assertEqual(batch.is_persistent, True)
            self.assertEqual(batch.firmwareless, True)
            unmanaged_org = self._create_org(name="Unmanaged organization")
            unmanaged_group = self._create_device_group(organization=unmanaged_org)
            unmanaged_location = Location.objects.create(
                name="Unmanaged office",
                address="456 Main St",
                organization=unmanaged_org,
            )

            with self.subTest("group from another organization is rejected"):
                response = self.client.post(
                    reschedule_url,
                    data=json.dumps({"group": str(unmanaged_group.pk)}),
                    content_type="application/json",
                )
                self.assertEqual(response.status_code, 400)
                self.assertEqual(
                    response.json(),
                    {"error": "The selected group or location is not valid."},
                )
                batch.refresh_from_db()
                self.assertEqual(batch.group, group)

            with self.subTest("location from another organization is rejected"):
                response = self.client.post(
                    reschedule_url,
                    data=json.dumps({"location": str(unmanaged_location.pk)}),
                    content_type="application/json",
                )
                self.assertEqual(response.status_code, 400)
                self.assertEqual(
                    response.json(),
                    {"error": "The selected group or location is not valid."},
                )
                batch.refresh_from_db()
                self.assertEqual(batch.location, location)
            response = self.client.post(
                reschedule_url,
                data=json.dumps(
                    {
                        "group": None,
                        "location": None,
                        "is_persistent": False,
                        "upgrade_all": False,
                    }
                ),
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 200)
            batch.refresh_from_db()
            self.assertEqual(batch.scheduled_at, new_time)
            self.assertEqual(batch.group, None)
            self.assertEqual(batch.location, None)
            self.assertEqual(batch.is_persistent, False)
            self.assertEqual(batch.firmwareless, False)
            cancelled_at = timezone.now() + timedelta(hours=1)
            with time_travel(cancelled_at):
                response = self.client.post(
                    cancel_url, data="{}", content_type="application/json"
                )
            self.assertEqual(response.status_code, 200)
            batch.refresh_from_db()
            self.assertEqual(batch.status, "cancelled")
            self.assertEqual(batch.modified, cancelled_at)

    def test_upgrade_operation_filter_by_persistence(self):
        self._login()
        env = self._create_upgrade_env()
        persistent_op = UpgradeOperation.objects.create(
            device=env["d1"],
            image=env["image1a"],
            status="in-progress",
            is_persistent=True,
        )
        non_persistent_op = UpgradeOperation.objects.create(
            device=env["d2"],
            image=env["image1b"],
            status="in-progress",
            is_persistent=False,
        )
        url = reverse(f"admin:{self.app_label}_upgradeoperation_changelist")
        r = self.client.get(url, {"is_persistent__exact": "1"})
        self.assertContains(r, str(persistent_op.pk))
        self.assertNotContains(r, str(non_persistent_op.pk))

    def test_upgrade_operation_filter_by_pending(self):
        self._login()
        env = self._create_upgrade_env()
        pending_op = UpgradeOperation.objects.create(
            device=env["d1"],
            image=env["image1a"],
            status="pending",
            is_persistent=True,
        )
        running_op = UpgradeOperation.objects.create(
            device=env["d2"],
            image=env["image1b"],
            status="in-progress",
            is_persistent=True,
        )
        url = reverse(f"admin:{self.app_label}_upgradeoperation_changelist")
        r = self.client.get(url, {"status__exact": "pending"})
        self.assertContains(r, str(pending_op.pk))
        self.assertNotContains(r, str(running_op.pk))

    def test_upgrade_operation_detail_persistence(self):
        self._login()
        env = self._create_upgrade_env()
        op = UpgradeOperation.objects.create(
            device=env["d1"],
            image=env["image1a"],
            status="pending",
            is_persistent=True,
            retry_count=3,
            next_retry_at=localtime() + timedelta(minutes=10),
        )
        url = reverse(f"admin:{self.app_label}_upgradeoperation_change", args=[op.pk])
        r = self.client.get(url)
        self.assertContains(r, "field-is_persistent")
        self.assertContains(r, "field-retry_count")
        self.assertContains(r, "field-next_retry_at")

    def test_upgrade_operation_detail_empty_next_retry(self):
        self._login()
        env = self._create_upgrade_env()
        op = UpgradeOperation.objects.create(
            device=env["d1"],
            image=env["image1a"],
            status="in-progress",
            is_persistent=True,
            retry_count=1,
        )
        url = reverse(f"admin:{self.app_label}_upgradeoperation_change", args=[op.pk])
        r = self.client.get(url)
        self.assertContains(r, "field-retry_count")
        self.assertContains(r, "field-next_retry_at")

    def test_upgrade_operation_detail_hides_retry_fields(self):
        self._login()
        env = self._create_upgrade_env()
        op = UpgradeOperation.objects.create(
            device=env["d1"],
            image=env["image1a"],
            status="failed",
            is_persistent=False,
        )
        url = reverse(f"admin:{self.app_label}_upgradeoperation_change", args=[op.pk])
        r = self.client.get(url)
        self.assertNotContains(r, "field-retry_count")
        self.assertNotContains(r, "field-next_retry_at")

    def test_upgrade_operation_retry_count_display(self):
        model_admin = UpgradeOperationAdmin(UpgradeOperation, admin.site)
        persistent = UpgradeOperation(is_persistent=True, retry_count=7)
        non_persistent = UpgradeOperation(is_persistent=False, retry_count=0)
        self.assertEqual(model_admin.retry_count_display(persistent), 7)
        self.assertEqual(model_admin.retry_count_display(non_persistent), "")

    def test_batch_list_persistence(self):
        self._login()
        env = self._create_upgrade_env()
        BatchUpgradeOperation.objects.create(
            build=env["build2"], status="in-progress", is_persistent=True
        )
        url = reverse(f"admin:{self.app_label}_batchupgradeoperation_changelist")
        r = self.client.get(url)
        self.assertContains(r, "column-is_persistent")

    def test_batch_change_page_retry_columns(self):
        self._login()
        env = self._create_upgrade_env()
        batch = self._create_batch_upgrade_operation(
            build=env["build1"], status="in-progress", is_persistent=True
        )
        self._create_upgrade_operation(
            device_fw=env["device_fw1"], batch=batch, status="pending"
        )
        url = reverse(
            f"admin:{self.app_label}_batchupgradeoperation_change", args=[batch.pk]
        )
        r = self.client.get(url)
        self.assertContains(r, "Retry Count")
        self.assertContains(r, "Next Retry")

    def test_batch_change_page_retry_columns_without_pending(self):
        self._login()
        env = self._create_upgrade_env()
        batch = self._create_batch_upgrade_operation(
            build=env["build1"], status="in-progress", is_persistent=True
        )
        self._create_upgrade_operation(
            device_fw=env["device_fw1"], batch=batch, status="in-progress"
        )
        url = reverse(
            f"admin:{self.app_label}_batchupgradeoperation_change", args=[batch.pk]
        )
        r = self.client.get(url)
        self.assertContains(r, "Retry Count")
        self.assertContains(r, "Next Retry")

    def test_batch_change_page_retry_columns_when_filtered(self):
        self._login()
        env = self._create_upgrade_env()
        batch = self._create_batch_upgrade_operation(
            build=env["build1"], status="in-progress", is_persistent=True
        )
        self._create_upgrade_operation(
            device_fw=env["device_fw1"], batch=batch, status="success"
        )
        self._create_upgrade_operation(
            device_fw=env["device_fw2"], batch=batch, status="pending"
        )
        url = reverse(
            f"admin:{self.app_label}_batchupgradeoperation_change", args=[batch.pk]
        )
        r = self.client.get(url, {"status": "success"})
        self.assertContains(r, "Retry Count")
        self.assertContains(r, "Next Retry")

    def test_batch_change_page_hides_retry_columns(self):
        self._login()
        env = self._create_upgrade_env()
        batch = self._create_batch_upgrade_operation(
            build=env["build1"], status="in-progress", is_persistent=False
        )
        self._create_upgrade_operation(
            device_fw=env["device_fw1"], batch=batch, status="pending"
        )
        url = reverse(
            f"admin:{self.app_label}_batchupgradeoperation_change", args=[batch.pk]
        )
        r = self.client.get(url)
        self.assertNotContains(r, "Retry Count")
        self.assertNotContains(r, "Next Retry")

    def test_batch_change_page_tenant_isolation(self):
        env = self._create_upgrade_env()
        org1 = env["d1"].organization
        org2 = self._create_org(name="org2", slug="org2")
        org2_device = self._create_device(
            name="org2dev",
            organization=org2,
            mac_address="00:22:bb:33:cc:99",
            model=env["image1a"].boards[0],
        )
        batch = BatchUpgradeOperation.objects.create(
            build=env["build1"], status="in-progress", is_persistent=True
        )
        UpgradeOperation.objects.create(
            device=env["d1"], image=env["image1a"], batch=batch, status="success"
        )
        UpgradeOperation.objects.create(
            device=org2_device, image=env["image1a"], batch=batch, status="pending"
        )
        url = reverse(
            f"admin:{self.app_label}_batchupgradeoperation_change", args=[batch.pk]
        )

        with self.subTest("Org admin does not see pending op from another org"):
            org1_admin = self._create_administrator(organizations=[org1])
            self.client.force_login(org1_admin)
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200)
            self.assertNotContains(r, org2_device.name)

        with self.subTest("Superuser sees the pending op"):
            self._login()
            r = self.client.get(url)
            self.assertContains(r, org2_device.name)

    def test_firmware_image_has_change_permission(self):
        request = MockRequest()
        request.user = User.objects.first()
        env = self._create_upgrade_env()
        self.assertIn(FirmwareImageInline, BuildAdmin.inlines)
        inline = FirmwareImageInline(FirmwareImage, admin.site)
        self.assertIsInstance(inline, FirmwareImageInline)
        self.assertIs(inline.has_change_permission(request), True)
        self.assertIs(inline.has_change_permission(request, obj=env["image1a"]), False)

    def test_device_firmware_inline_has_add_permission(self):
        device_fw = self._create_device_firmware()
        device = device_fw.device
        request = self.make_device_admin_request(device.pk)
        request.user = User.objects.first()
        inline = DeviceFirmwareInline(Device, admin.site)
        self.assertTrue(inline.has_add_permission(request, obj=None))
        self.assertTrue(inline.has_add_permission(request, obj=device))
        self.assertIsInstance(inline, DeviceFirmwareInline)
        deviceadmin = DeviceAdmin(model=Device, admin_site=admin.site)
        self.assertIn(
            DeviceFirmwareInline, deviceadmin.get_inlines(request, obj=device)
        )

    def test_device_firmware_inline(self):
        device_fw = self._create_device_firmware()
        device = device_fw.device
        request = self.make_device_admin_request(device.pk)
        request.user = User.objects.first()
        deviceadmin = DeviceAdmin(model=Device, admin_site=admin.site)
        self.assertNotIn(
            DeviceFirmwareInline, deviceadmin.get_inlines(request, obj=None)
        )
        self.assertIn(
            DeviceFirmwareInline, deviceadmin.get_inlines(request, obj=device)
        )

    def _prepare_image_qs_test_env(self):
        device_fw = self._create_device_firmware()
        device = device_fw.device
        request = self.make_device_admin_request(device.pk)
        request.user = User.objects.first()
        org2 = self._create_org(name="org2", slug="org2")
        category_org2 = self._create_category(organization=org2, name="org2")
        build_org2 = self._create_build(category=category_org2)
        img_org2 = self._create_firmware_image(build=build_org2)
        yuncore = self._create_firmware_image(
            build=device_fw.image.build,
            type=REVERSE_FIRMWARE_IMAGE_MAP["YunCore XD3200"],
        )
        mesh_category = self._create_category(
            name="mesh", organization=device.organization
        )
        mesh_build = self._create_build(category=mesh_category)
        mesh_image = self._create_firmware_image(build=mesh_build)
        return device, device_fw, img_org2, yuncore, mesh_image

    def test_image_queryset_existing_device_firmware(self):
        (
            device,
            device_fw,
            img_org2,
            yuncore,
            mesh_image,
        ) = self._prepare_image_qs_test_env()
        # existing DeviceFirmware
        # restricts images to category of image in used
        form = DeviceFirmwareForm(device=device, instance=device_fw)
        self.assertEqual(form.fields["image"].queryset.count(), 1)
        self.assertIn(device_fw.image, form.fields["image"].queryset)
        self.assertNotIn(img_org2, form.fields["image"].queryset)

    def test_image_queryset_new_device_firmware(self):
        (
            device,
            device_fw,
            img_org2,
            yuncore,
            mesh_image,
        ) = self._prepare_image_qs_test_env()
        # new DeviceFirmware
        # shows all the categories related to the model
        form = DeviceFirmwareForm(device=device)
        self.assertEqual(form.fields["image"].queryset.count(), 2)
        self.assertIn(device_fw.image, form.fields["image"].queryset)
        self.assertIn(mesh_image, form.fields["image"].queryset)
        self.assertNotIn(img_org2, form.fields["image"].queryset)

    def test_image_queryset_no_model(self):
        (
            device,
            device_fw,
            img_org2,
            yuncore,
            mesh_image,
        ) = self._prepare_image_qs_test_env()
        # existing DeviceFirmware
        # if no model specified, get all models available
        device.model = ""
        device.save()
        form = DeviceFirmwareForm(device=device, instance=device_fw)
        self.assertEqual(form.fields["image"].queryset.count(), 2)
        self.assertIn(yuncore, form.fields["image"].queryset)
        self.assertNotIn(img_org2, form.fields["image"].queryset)

    def test_image_queryset_no_model_nor_device_firmware(self):
        (
            device,
            device_fw,
            img_org2,
            yuncore,
            mesh_image,
        ) = self._prepare_image_qs_test_env()
        # new DeviceFirmware, no model
        # returns all devices of the org
        device.model = ""
        device.save()
        form = DeviceFirmwareForm(device=device)
        self.assertEqual(form.fields["image"].queryset.count(), 3)
        self.assertIn(device_fw.image, form.fields["image"].queryset)
        self.assertIn(mesh_image, form.fields["image"].queryset)
        self.assertIn(yuncore, form.fields["image"].queryset)
        self.assertNotIn(img_org2, form.fields["image"].queryset)

    def test_image_queryset_shared_firmware(self):
        (
            device,
            device_fw,
            _,
            _,
            _,
        ) = self._prepare_image_qs_test_env()
        shared_image = self._create_firmware_image(
            build=self._create_build(
                category=self._create_category(organization=None, name="Shared")
            )
        )
        form = DeviceFirmwareForm(device=device)
        self.assertEqual(form.fields["image"].queryset.count(), 3)
        self.assertIn(device_fw.image, form.fields["image"].queryset)
        self.assertIn(shared_image, form.fields["image"].queryset)

    def test_admin_menu_groups(self):
        # Test menu group (openwisp-utils menu group) for Build, Category,
        # BatchUpgradeOperation models
        self._login()
        models = ["build", "category", "batchupgradeoperation"]
        response = self.client.get(reverse("admin:index"))
        for model in models:
            with self.subTest(f"test menu group link {model} model"):
                url = reverse(f"admin:{self.app_label}_{model}_changelist")
                self.assertContains(response, f'class="mg-link" href="{url}"')
        with self.subTest("test firmware group is registered"):
            self.assertContains(
                response,
                '<div class="mg-dropdown-label">Firmware </div>',
                html=True,
            )

    def test_save_device_with_deleted_devicefirmware(self):
        self._login()
        device_fw = self._create_device_firmware()
        device = device_fw.device
        device_conn = device.deviceconnection_set.first()
        device_params = self._get_device_params(
            device, device_conn, device_fw.image, device_fw
        )
        FirmwareImage.objects.all().delete()
        response = self.client.post(
            reverse(f"admin:{self.config_app_label}_device_change", args=[device.id]),
            data=device_params,
            follow=True,
        )
        self.assertEqual(response.status_code, 200)

    @capture_stderr()
    @mock.patch(
        "openwisp_firmware_upgrader.utils.get_upgrader_class_from_device_connection"
    )
    def test_device_firmware_upgrade_without_device_connection(
        self, captured_stderr, mocked_func
    ):
        self._login()
        device_fw = self._create_device_firmware()
        device = device_fw.device
        device.deviceconnection_set.all().delete()
        response = self.client.get(
            reverse(f"admin:{self.config_app_label}_device_change", args=[device.id])
        )
        self.assertNotIn(
            "'NoneType' object has no attribute 'update_strategy'",
            captured_stderr.getvalue(),
        )
        mocked_func.assert_not_called()
        self.assertEqual(response.status_code, 200)

    def test_save_device_after_credentials_deleted(self):
        """Regression test for #250."""
        self._login()
        device_fw = self._create_device_firmware(installed=True)
        device = device_fw.device
        device_conn = device.deviceconnection_set.first()
        device_params = self._get_device_params(
            device, device_conn, device_fw.image, device_fw
        )
        device.deviceconnection_set.all().delete()
        device_params["deviceconnection_set-TOTAL_FORMS"] = 0
        device_params["deviceconnection_set-INITIAL_FORMS"] = 0
        del device_params["deviceconnection_set-0-credentials"]
        del device_params["deviceconnection_set-0-id"]
        del device_params["deviceconnection_set-0-update_strategy"]
        del device_params["deviceconnection_set-0-enabled"]
        response = self.client.post(
            reverse(f"admin:{self.config_app_label}_device_change", args=[device.id]),
            data=device_params,
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Please correct the error")

    def test_change_image_and_add_credentials_together(self):
        """Regression test for #250."""
        self._login()
        device_fw = self._create_device_firmware()
        device = device_fw.device
        device_conn = device.deviceconnection_set.first()
        credentials_id = device_conn.credentials_id
        update_strategy = device_conn.update_strategy
        # create a new image to switch to
        build = self._create_build(version="0.2")
        new_image = self._create_firmware_image(build=build)
        # delete existing connection
        device.deviceconnection_set.all().delete()
        # build form data: new image + new credentials in same submit
        device_params = self._get_device_params(
            device, device_conn, new_image, device_fw
        )
        device_params.update(
            {
                "devicefirmware-0-image": str(new_image.id),
                "deviceconnection_set-TOTAL_FORMS": 1,
                "deviceconnection_set-INITIAL_FORMS": 0,
                "deviceconnection_set-0-credentials": str(credentials_id),
                "deviceconnection_set-0-update_strategy": update_strategy,
                "deviceconnection_set-0-enabled": True,
            }
        )
        # `_get_device_params` populated `-0-id` from the now-deleted connection;
        # with INITIAL_FORMS=0 the formset must treat row 0 as new, not as an edit.
        del device_params["deviceconnection_set-0-id"]
        response = self.client.post(
            reverse(f"admin:{self.config_app_label}_device_change", args=[device.id]),
            data=device_params,
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Please correct the error")
        device_fw.refresh_from_db()
        self.assertEqual(device_fw.image, new_image)
        self.assertEqual(device.deviceconnection_set.count(), 1)

    def test_add_credentials_with_cancelled_upgrade_operation(self):
        """Regression test for adding credentials while a cancelled upgrade is shown."""
        with mock.patch(self._mock_connect, return_value=True), mock.patch(
            self._mock_upgrade, return_value=True
        ):
            self._login()
            device = self._create_config(organization=self._get_org()).device
            device_conn = self._create_device_connection(device=device)
            credentials_id = device_conn.credentials_id
            update_strategy = device_conn.update_strategy
            image = self._create_firmware_image(organization=device.organization)
            device_params = self._get_device_params(
                device,
                device_conn,
                image,
                upgrade_options=json.dumps({"c": True}),
            )
            response = self.client.post(
                reverse(
                    f"admin:{self.config_app_label}_device_change", args=[device.id]
                ),
                data=device_params,
                follow=True,
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(device.upgradeoperation_set.count(), 1)
            # cancel upgrade operation and remove DeviceConnection object
            upgrade_operation = device.upgradeoperation_set.get()
            upgrade_operation.cancel()
            device_fw = device.devicefirmware
            device.deviceconnection_set.all().delete()
            # submit form creating a new credential
            device_params = self._get_device_params(
                device, device_conn, image, device_fw
            )
            device_params.update(
                {
                    "deviceconnection_set-TOTAL_FORMS": 1,
                    "deviceconnection_set-INITIAL_FORMS": 0,
                    "deviceconnection_set-0-credentials": str(credentials_id),
                    "deviceconnection_set-0-update_strategy": update_strategy,
                    "deviceconnection_set-0-enabled": True,
                    "upgradeoperation_set-TOTAL_FORMS": 1,
                    "upgradeoperation_set-INITIAL_FORMS": 1,
                    "upgradeoperation_set-0-id": str(upgrade_operation.id),
                    "upgradeoperation_set-0-device": str(device.id),
                }
            )
            del device_params["deviceconnection_set-0-id"]
            response = self.client.post(
                reverse(
                    f"admin:{self.config_app_label}_device_change", args=[device.id]
                ),
                data=device_params,
                follow=True,
            )
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(
                response, "No related connection or credentials found for this device."
            )
            self.assertEqual(device.deviceconnection_set.count(), 1)

    def test_deactivated_firmware_image_inline(self):
        self._login()
        device = self._create_config(organization=self._get_org()).device
        self._create_device_firmware(device=device)
        device.deactivate()
        response = self.client.get(
            reverse(f"admin:{self.config_app_label}_device_change", args=[device.id])
        )
        # Check that it is not possible to add a DeviceFirmwareImage to a
        # deactivated device in the admin interface.
        self.assertContains(
            response,
            '<input type="hidden" name="devicefirmware-MAX_NUM_FORMS"'
            ' value="0" id="id_devicefirmware-MAX_NUM_FORMS">',
        )
        # Ensure that a deactivated device's existing DeviceFirmwareImage
        # is displayed as readonly in the admin interface.
        self.assertContains(
            response,
            '<div class="readonly">Test Category v0.1:'
            " TP-Link WDR4300 v1 (OpenWrt 19.07 and later)</div>",
        )
        self.assertNotContains(
            response,
            '<select name="devicefirmware-0-image" id="id_devicefirmware-0-image">',
        )

    def test_deactivated_device_upgrade_operation_readonly(self):
        self._login()
        device = self._create_config(organization=self._get_org()).device
        device.deactivate()
        operation = UpgradeOperation.objects.create(device=device, status="failed")
        response = self.client.get(
            reverse(f"admin:{self.config_app_label}_device_change", args=[device.id])
        )
        self.assertContains(response, str(operation.pk))
        # deactivated devices are readonly
        self.assertNotContains(response, 'name="upgradeoperation_set-0-DELETE"')

    def test_device_upgrade_shared_firmware(self):
        org = self._get_org()
        administrator = self._create_administrator(organizations=[org])
        shared_image = self._create_firmware_image(organization=None)
        device = self._create_device_with_connection()
        device_conn = device.deviceconnection_set.first()
        device_params = self._get_device_params(device, device_conn, shared_image)
        path = reverse(f"admin:{self.config_app_label}_device_change", args=[device.id])

        with self.subTest("Test with administrator account"):
            self.client.force_login(administrator)
            response = self.client.post(
                path,
                data=device_params,
                follow=True,
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(device.upgradeoperation_set.count(), 1)
            self.assertEqual(
                DeviceFirmware.objects.filter(
                    image=shared_image, device=device
                ).count(),
                1,
            )

        DeviceFirmware.objects.all().delete()
        self.client.logout()
        with self.subTest("Test with superuser account"):
            self._login()
            response = self.client.post(
                path,
                data=device_params,
                follow=True,
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(device.upgradeoperation_set.count(), 2)
            self.assertEqual(
                DeviceFirmware.objects.filter(
                    image=shared_image, device=device
                ).count(),
                1,
            )

    def test_admin_multitenancy(self):
        shared_category = self._get_category(name="Shared", organization=None)
        shared_build = self._create_build(category=shared_category, version="0.1")
        org = self._get_org()
        org_category = self._get_category(name="Org", organization=org)
        org_build = self._create_build(category=org_category, version="0.2")
        self._create_administrator(organizations=[org])
        self._test_multitenant_admin(
            reverse(f"admin:{self.app_label}_category_changelist"),
            visible=[
                '<a href="{}">{}</a>'.format(
                    reverse(
                        f"admin:{self.app_label}_category_change",
                        args=[org_category.pk],
                    ),
                    org_category.name,
                )
            ],
            hidden=[
                '<a href="{}">{}</a>'.format(
                    reverse(
                        f"admin:{self.app_label}_category_change",
                        args=[shared_category.pk],
                    ),
                    shared_category.name,
                )
            ],
            administrator=True,
        )
        self._test_multitenant_admin(
            self.build_list_url,
            visible=[
                '<a href="{}">{}</a>'.format(
                    reverse(
                        f"admin:{self.app_label}_build_change", args=[org_build.pk]
                    ),
                    str(org_build),
                )
            ],
            hidden=[
                '<a href="{}">{}</a>'.format(
                    reverse(
                        f"admin:{self.app_label}_build_change", args=[shared_build.pk]
                    ),
                    str(shared_build),
                )
            ],
            administrator=True,
        )

    def test_empty_device_firmware_image(self):
        self._login()
        device = self._create_device_with_connection()
        device_conn = device.deviceconnection_set.first()
        fw_image = self._create_firmware_image()
        url = reverse(f"admin:{self.config_app_label}_device_change", args=[device.id])
        data = self._get_device_params(device, device_conn, fw_image=fw_image)
        data.update(
            {
                "devicefirmware-0-image": "",
                "devicefirmware-TOTAL_FORMS": 1,
                "devicefirmware-INITIAL_FORMS": 0,
            }
        )
        response = self.client.post(url, data, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="errorlist"')
        self.assertContains(response, "This field is required.")
        self.assertFalse(DeviceFirmware.objects.filter(device=device).exists())

    def test_batch_upgrade_operation_detail_organization_filter(self):
        category = self._create_category(name="Shared", organization=None)
        env = self._create_upgrade_env(category=category)
        org1 = env["d1"].organization
        org2 = self._create_org(name="org2", slug="org2")
        org1_admin = self._create_administrator(organizations=[org1])
        batch = env["build2"].batch_upgrade(firmwareless=True)
        url = reverse(
            f"admin:{self.app_label}_batchupgradeoperation_change", args=[batch.pk]
        )

        def _get_org_option(org):
            return (
                f'<a title="{org.name}" '
                f'href="?organization={org.id}#upgrade-operations">{org.name}</a>'
            )

        org1_option = _get_org_option(org1)
        org2_option = _get_org_option(org2)
        with self.subTest(
            "Superuser: Organization filter is visible for shared category"
        ):
            self._login()
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "By organization")
            self.assertContains(
                response,
                org1_option,
                html=True,
            )
            self.assertContains(
                response,
                org2_option,
                html=True,
            )

        with self.subTest("Org admin: Cannot view shared mass upgrade operation"):
            self.client.force_login(org1_admin)
            response = self.client.get(url, follow=True)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.request["PATH_INFO"], reverse("admin:index"))
            self.assertContains(
                response,
                f'<li class="warning">Mass upgrade operation with ID “{batch.pk}”'
                " doesn’t exist. Perhaps it was deleted?</li>",
                html=True,
            )

        env["category"].organization = org1
        env["category"].save()
        with self.subTest(
            "Superuser: Organization filter hidden when category belongs to org"
        ):
            self._login()
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, "By organization")

        with self.subTest(
            "Org admin: Organization filter hidden when category belongs to org"
        ):
            self.client.force_login(org1_admin)
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, "By organization")

    def test_batch_upgrade_operation_filters(self):
        """Test that filter UI elements are displayed correctly for organization admin"""
        env = self._create_upgrade_env()
        org_admin = self._create_administrator(organizations=[env["d1"].organization])
        self.client.force_login(org_admin)
        batch = env["build2"].batch_upgrade(firmwareless=True)
        url = reverse(
            f"admin:{self.app_label}_batchupgradeoperation_change", args=[batch.pk]
        )

        with self.subTest("Test filter UI elements are present"):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            # Check status filter options
            self.assertContains(response, "By status")
            self.assertContains(response, 'title="in progress"')
            self.assertContains(response, 'title="success"')
            self.assertContains(response, 'title="failed"')
            # Organization filter should not be present because the build's category is not shared
            self.assertNotContains(response, "By organization")

        with self.subTest("Test active filter indication"):
            # Test with status filter active
            response = self.client.get(url + "?status=in-progress")
            self.assertEqual(response.status_code, 200)
            # Check that the in-progress status is selected
            self.assertContains(
                response,
                (
                    '<a class="selected" title="in progress" '
                    'href="?status=in-progress#upgrade-operations">'
                    "in progress</a>"
                ),
                html=True,
            )

        with self.subTest("Filter link building preserves other GET params"):
            # Apply search and status simultaneously and verify the generated
            # "All" choice keeps the search parameter when building its
            # query string. The href for the idle option will still contain
            # both params, but the important part is the all link.
            response = self.client.get(url + "?q=testsearch&status=idle")
            self.assertEqual(response.status_code, 200)
            content = response.content.decode()
            self.assertIn('href="?q=testsearch#upgrade-operations"', content)
            self.assertContains(
                response,
                '<a title="All" href="?q=testsearch#upgrade-operations">All</a>',
                html=True,
            )
            self.assertContains(
                response,
                '<a class="filter-clear-link" '
                f'href="{url}?q=testsearch#upgrade-operations">'
                "&#10006; Clear all filters</a>",
                html=True,
            )

        with self.subTest("Pagination links keep the other GET params"):
            for device, image in [("d1", "image2a"), ("d2", "image2b")]:
                UpgradeOperation.objects.create(
                    device=env[device], image=env[image], batch=batch, status="success"
                )
            with mock.patch.object(
                BatchUpgradeOperationAdmin, "device_upgrades_per_page", 1
            ):
                response = self.client.get(url, {"q": "device", "page": 1})
                self.assertContains(
                    response, 'href="?q=device&amp;page=2#upgrade-operations"'
                )
                response = self.client.get(url, {"q": "device", "page": 2})
                self.assertContains(
                    response, 'href="?q=device&amp;page=1#upgrade-operations"'
                )

    def _get_device_upgrade_operation_delete_params(
        self, device, device_conn, device_fw, operation
    ):
        params = self._get_device_params(
            device, device_conn, device_fw.image, device_fw
        )
        params.update(
            {
                "upgradeoperation_set-TOTAL_FORMS": 1,
                "upgradeoperation_set-INITIAL_FORMS": 1,
                "upgradeoperation_set-MIN_NUM_FORMS": 0,
                "upgradeoperation_set-MAX_NUM_FORMS": 0,
                "upgradeoperation_set-0-id": str(operation.pk),
                "upgradeoperation_set-0-DELETE": "on",
            }
        )
        return params

    def _get_input_tag(self, content, name):
        match = re.search(rf'<input\b[^>]*\bname="{re.escape(name)}"[^>]*>', content)
        if not match:
            raise ValueError(f'Input with name="{name}" not found')
        return match.group(0)

    def test_device_bulk_delete_with_upgrade_operation(self):
        self._login()
        org = self._create_org(name="bulk-delete-org", slug="bulk-delete-org")
        device = self._create_device_with_connection(organization=org)
        device.deactivate()
        device.config.set_status_deactivated()
        operation = UpgradeOperation.objects.create(device=device)
        changelist_url = reverse(f"admin:{self.config_app_label}_device_changelist")
        payload = {
            "action": "delete_selected",
            ACTION_CHECKBOX_NAME: [str(device.pk)],
        }

        with self.subTest("in-progress operation blocks device bulk delete"):
            response = self.client.post(changelist_url, data=payload)
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Cannot delete Device")
            self.assertContains(response, "upgrade operation")
            self.assertIn("upgrade operation", response.context["perms_lacking"])
            self.assertTrue(Device.objects.filter(pk=device.pk).exists())
            self.assertTrue(UpgradeOperation.objects.filter(pk=operation.pk).exists())

        with self.subTest("failed operation allows device bulk delete"):
            operation.status = "failed"
            operation.save(update_fields=["status"])
            response = self.client.post(changelist_url, data=payload)
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, "Cannot delete")
            self.assertNotContains(response, "upgrade operation")
            self.assertEqual(response.context["perms_lacking"], set())
            payload["post"] = "yes"
            response = self.client.post(changelist_url, data=payload, follow=True)
            self.assertEqual(response.status_code, 200)
            self.assertFalse(Device.objects.filter(pk=device.pk).exists())
            self.assertFalse(UpgradeOperation.objects.filter(pk=operation.pk).exists())

    def test_upgrade_operation_admin_delete_selected_action_present(self):
        self._login()
        device = self._create_device_with_connection()
        UpgradeOperation.objects.create(device=device, status="failed")
        url = reverse(f"admin:{self.app_label}_upgradeoperation_changelist")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<option value="delete_selected">')

    @skipUnless(
        django.VERSION >= (6, 1),
        "ActionLocation is only available on Django 6.1 and later",
    )
    def test_upgrade_operation_admin_delete_selected_by_action_location(self):
        # ActionLocation was added in Django 6.1, so it is imported inside
        # this version-guarded test to avoid an ImportError on older Django
        from django.contrib.admin import ActionLocation

        model_admin = admin.site._registry[UpgradeOperation]
        request = self.factory.get(
            reverse(f"admin:{self.app_label}_upgradeoperation_changelist")
        )
        request.user = self._get_admin()
        self.assertIn(
            "delete_selected",
            model_admin.get_actions(request, ActionLocation.CHANGE_LIST),
        )
        self.assertNotIn(
            "delete_selected",
            model_admin.get_actions(request, ActionLocation.CHANGE_FORM),
        )

    def test_upgrade_operation_admin_delete_by_status(self):
        self._login()
        device = self._create_device_with_connection()
        operation = UpgradeOperation.objects.create(device=device)
        change_url = reverse(
            f"admin:{self.app_label}_upgradeoperation_change", args=[operation.pk]
        )
        delete_url = reverse(
            f"admin:{self.app_label}_upgradeoperation_delete", args=[operation.pk]
        )

        with self.subTest("in-progress operation does not show delete button"):
            response = self.client.get(change_url)
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, delete_url)

        with self.subTest("pending operation does not show delete button"):
            operation.status = "pending"
            operation.save(update_fields=["status"])
            response = self.client.get(change_url)
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, delete_url)

        with self.subTest("failed operation can be deleted"):
            operation.status = "failed"
            operation.save(update_fields=["status"])
            response = self.client.get(change_url)
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, delete_url)
            response = self.client.post(delete_url, {"post": "yes"}, follow=True)
            self.assertEqual(response.status_code, 200)
            self.assertFalse(UpgradeOperation.objects.filter(pk=operation.pk).exists())

    def test_upgrade_operation_admin_bulk_delete_in_progress_not_allowed(self):
        self._login()
        device = self._create_device_with_connection()
        operation = UpgradeOperation.objects.create(device=device)
        pending_operation = UpgradeOperation.objects.create(
            device=device, status="pending"
        )
        failed_operation = UpgradeOperation.objects.create(
            device=device, status="failed"
        )
        url = reverse(f"admin:{self.app_label}_upgradeoperation_changelist")
        response = self.client.post(
            url,
            data={
                "action": "delete_selected",
                ACTION_CHECKBOX_NAME: [
                    str(operation.pk),
                    str(pending_operation.pk),
                    str(failed_operation.pk),
                ],
                "post": "yes",
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            "Some selected operations are still in progress and cannot be deleted. "
            "Remove them from the selection and try again.",
        )
        self.assertTrue(UpgradeOperation.objects.filter(pk=operation.pk).exists())
        self.assertTrue(
            UpgradeOperation.objects.filter(pk=pending_operation.pk).exists()
        )
        self.assertTrue(
            UpgradeOperation.objects.filter(pk=failed_operation.pk).exists()
        )

        with self.subTest("pending is the only protected status"):
            response = self.client.post(
                url,
                data={
                    "action": "delete_selected",
                    ACTION_CHECKBOX_NAME: [
                        str(pending_operation.pk),
                        str(failed_operation.pk),
                    ],
                    "post": "yes",
                },
                follow=True,
            )
            self.assertContains(
                response,
                "Some selected operations are still in progress and cannot be deleted. "
                "Remove them from the selection and try again.",
            )
            self.assertEqual(
                UpgradeOperation.objects.filter(pk=pending_operation.pk).exists(), True
            )
            self.assertEqual(
                UpgradeOperation.objects.filter(pk=failed_operation.pk).exists(), True
            )

    def test_batch_upgrade_operation_admin_delete_selected_action_present(self):
        self._login()
        build = self._create_build()
        BatchUpgradeOperation.objects.create(build=build, status="failed")
        url = reverse(f"admin:{self.app_label}_batchupgradeoperation_changelist")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<option value="delete_selected">')

    def test_batch_upgrade_operation_admin_delete_by_status(self):
        self._login()
        build = self._create_build()
        batch = BatchUpgradeOperation.objects.create(build=build, status="in-progress")
        change_url = reverse(
            f"admin:{self.app_label}_batchupgradeoperation_change", args=[batch.pk]
        )
        delete_url = reverse(
            f"admin:{self.app_label}_batchupgradeoperation_delete", args=[batch.pk]
        )

        with self.subTest("in-progress batch does not show delete button"):
            response = self.client.get(change_url)
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, delete_url)

        with self.subTest("failed batch can be deleted"):
            batch.status = "failed"
            batch.save(update_fields=["status"])
            response = self.client.get(change_url)
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, delete_url)
            response = self.client.post(delete_url, {"post": "yes"}, follow=True)
            self.assertEqual(response.status_code, 200)
            self.assertFalse(BatchUpgradeOperation.objects.filter(pk=batch.pk).exists())

    def test_batch_upgrade_operation_admin_bulk_delete_by_status(self):
        self._login()
        org = self._get_org()
        build = self._create_build(category=self._create_category(organization=org))
        batch = BatchUpgradeOperation.objects.create(build=build, status="in-progress")
        device = self._create_device_with_connection(organization=org)
        operation = UpgradeOperation.objects.create(device=device, batch=batch)
        url = reverse(f"admin:{self.app_label}_batchupgradeoperation_changelist")
        payload = {
            "action": "delete_selected",
            ACTION_CHECKBOX_NAME: [str(batch.pk)],
        }

        with self.subTest("in-progress batch cannot be deleted"):
            failed_batch = BatchUpgradeOperation.objects.create(
                build=build, status="failed"
            )
            payload[ACTION_CHECKBOX_NAME].append(str(failed_batch.pk))
            payload["post"] = "yes"
            response = self.client.post(url, data=payload, follow=True)
            self.assertEqual(response.status_code, 200)
            self.assertContains(
                response,
                "Some selected operations are still in progress and cannot be deleted. "
                "Remove them from the selection and try again.",
            )
            self.assertTrue(BatchUpgradeOperation.objects.filter(pk=batch.pk).exists())
            self.assertTrue(
                BatchUpgradeOperation.objects.filter(pk=failed_batch.pk).exists()
            )
            self.assertTrue(UpgradeOperation.objects.filter(pk=operation.pk).exists())
            payload[ACTION_CHECKBOX_NAME].remove(str(failed_batch.pk))
            payload.pop("post")
            failed_batch.delete()

        with self.subTest("failed batch can be deleted"):
            operation.status = "failed"
            operation.save(update_fields=["status"])
            batch.refresh_from_db()
            self.assertEqual(batch.status, "failed")
            response = self.client.post(url, data=payload)
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, "Cannot delete")
            payload["post"] = "yes"
            response = self.client.post(url, data=payload, follow=True)
            self.assertEqual(response.status_code, 200)
            self.assertFalse(BatchUpgradeOperation.objects.filter(pk=batch.pk).exists())
            self.assertFalse(UpgradeOperation.objects.filter(pk=operation.pk).exists())

    def test_device_upgrade_operation_inline_delete_by_status(self):
        self._login()
        device = self._create_device_with_connection()
        device_conn = device.deviceconnection_set.first()
        device_fw = self._create_device_firmware(device=device, device_connection=False)
        operation = UpgradeOperation.objects.create(device=device)
        url = reverse(f"admin:{self.config_app_label}_device_change", args=[device.pk])

        with self.subTest("in-progress operation cannot be deleted inline"):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            delete_input = self._get_input_tag(
                response.content.decode(), "upgradeoperation_set-0-DELETE"
            )
            self.assertIn("disabled", delete_input)
            response = self.client.post(
                url,
                data=self._get_device_upgrade_operation_delete_params(
                    device, device_conn, device_fw, operation
                ),
                follow=True,
            )
            self.assertEqual(response.status_code, 200)
            self.assertTrue(UpgradeOperation.objects.filter(pk=operation.pk).exists())

        with self.subTest("pending operation cannot be deleted inline"):
            operation.status = "pending"
            operation.save(update_fields=["status"])
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            delete_input = self._get_input_tag(
                response.content.decode(), "upgradeoperation_set-0-DELETE"
            )
            self.assertIn("disabled", delete_input)
            response = self.client.post(
                url,
                data=self._get_device_upgrade_operation_delete_params(
                    device, device_conn, device_fw, operation
                ),
                follow=True,
            )
            self.assertEqual(response.status_code, 200)
            self.assertTrue(UpgradeOperation.objects.filter(pk=operation.pk).exists())

        with self.subTest("failed operation can be deleted inline"):
            operation.status = "failed"
            operation.save(update_fields=["status"])
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, 'name="upgradeoperation_set-0-DELETE"')
            response = self.client.post(
                url,
                data=self._get_device_upgrade_operation_delete_params(
                    device, device_conn, device_fw, operation
                ),
                follow=True,
            )
            self.assertEqual(response.status_code, 200)
            self.assertFalse(UpgradeOperation.objects.filter(pk=operation.pk).exists())

    def test_device_upgrade_operation_inline_delete_mixed_statuses(self):
        self._login()
        device = self._create_device_with_connection()
        self._create_device_firmware(device=device, device_connection=False)
        in_progress_operation = UpgradeOperation.objects.create(device=device)
        failed_operation = UpgradeOperation.objects.create(
            device=device, status="failed"
        )
        url = reverse(f"admin:{self.config_app_label}_device_change", args=[device.pk])
        response = self.client.get(url)
        content = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertIn(f'value="{failed_operation.pk}"', content)
        self.assertIn(f'value="{in_progress_operation.pk}"', content)
        failed_index = content.index(f'value="{failed_operation.pk}"')
        in_progress_index = content.index(f'value="{in_progress_operation.pk}"')
        failed_delete_input = self._get_input_tag(
            content, "upgradeoperation_set-0-DELETE"
        )
        in_progress_delete_input = self._get_input_tag(
            content, "upgradeoperation_set-1-DELETE"
        )
        self.assertNotIn("disabled", failed_delete_input)
        self.assertIn("disabled", in_progress_delete_input)
        self.assertLess(failed_index, in_progress_index)

    def test_upgrade_operation_change_view_api_disabled(self):
        self._login()
        device = self._create_device_with_connection()
        operation = UpgradeOperation.objects.create(device=device)
        change_url = reverse(
            f"admin:{self.app_label}_upgradeoperation_change", args=[operation.pk]
        )
        with mock.patch.object(app_settings, "FIRMWARE_UPGRADER_API", False):
            response = self.client.get(change_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context.get("upgrade_operation_cancel_url"), "")
        self.assertContains(response, 'var owUpgradeOperationCancelUrl = "";')

    def test_device_change_page_api_disabled(self):
        self._login()
        device_fw = self._create_device_firmware()
        device = device_fw.device
        change_url = reverse(
            f"admin:{self.config_app_label}_device_change", args=[device.pk]
        )
        with mock.patch.object(app_settings, "FIRMWARE_UPGRADER_API", False):
            response = self.client.get(change_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'var owUpgradeOperationCancelUrl = "";')

    def test_reschedule_rejects_string_booleans(self):
        self._login()
        batch = self._create_scheduled_batch(is_persistent=False, firmwareless=False)
        url = reverse(
            f"admin:{self.app_label}_batchupgradeoperation_reschedule", args=[batch.pk]
        )

        with self.subTest("persistence must be a JSON boolean"):
            response = self.client.post(
                url,
                data={"is_persistent": "false", "upgrade_all": True},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 400)
            self.assertEqual(
                response.json(), {"error": "is_persistent must be a boolean."}
            )
            batch.refresh_from_db()
            self.assertEqual(batch.is_persistent, False)
            self.assertEqual(batch.firmwareless, False)

        with self.subTest("firmwareless selection must be a JSON boolean"):
            response = self.client.post(
                url,
                data={"is_persistent": True, "upgrade_all": "false"},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 400)
            self.assertEqual(
                response.json(), {"error": "upgrade_all must be a boolean."}
            )
            batch.refresh_from_db()
            self.assertEqual(batch.is_persistent, False)
            self.assertEqual(batch.firmwareless, False)

    def test_reschedule_accepts_true_booleans(self):
        self._login()
        batch = self._create_scheduled_batch(is_persistent=False, firmwareless=False)
        url = reverse(
            f"admin:{self.app_label}_batchupgradeoperation_reschedule", args=[batch.pk]
        )
        response = self.client.post(
            url,
            data={"is_persistent": True, "upgrade_all": True},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        batch.refresh_from_db()
        self.assertEqual(batch.is_persistent, True)
        self.assertEqual(batch.firmwareless, True)

    def test_device_firmware_inline_requires_firmware_and_upgrade_permissions(self):
        env = self._create_upgrade_env(device_firmware=False)
        device = env["d1"]
        connection = device.deviceconnection_set.first()
        operator = self._create_operator(organizations=[device.organization])
        # This test checks that an Operator cannot start an upgrade even with
        # permission to edit the device and add or change its firmware. Operators
        # do not have those permissions by default, so grant them here.
        change_device = Permission.objects.get(
            content_type__app_label=Device._meta.app_label,
            codename=f"change_{Device._meta.model_name}",
        )
        firmware_permissions = list(
            Permission.objects.filter(
                content_type__app_label=DeviceFirmware._meta.app_label,
                codename__in=(
                    f"add_{DeviceFirmware._meta.model_name}",
                    f"change_{DeviceFirmware._meta.model_name}",
                ),
            )
        )
        upgrade_add = Permission.objects.get(
            content_type__app_label=UpgradeOperation._meta.app_label,
            codename=f"add_{UpgradeOperation._meta.model_name}",
        )
        operator.user_permissions.add(change_device, *firmware_permissions)
        self.client.force_login(operator)
        url = reverse(f"admin:{self.config_app_label}_device_change", args=[device.pk])

        with self.subTest("Firmware creation is blocked"):
            payload = self._get_device_params(device, connection, env["image1a"])
            self.client.post(url, payload)
            self.assertFalse(DeviceFirmware.objects.filter(device=device).exists())
            self.assertFalse(UpgradeOperation.objects.exists())

        with self.subTest("The parent device can still be edited"):
            payload.update({"devicefirmware-TOTAL_FORMS": 0, "name": "renamed-device"})
            response = self.client.post(url, payload)
            self.assertEqual(
                response.status_code,
                302,
                response.context["errors"] if response.context else None,
            )
            device.refresh_from_db()
            self.assertEqual(device.name, "renamed-device")

        firmware = self._create_device_firmware(
            device=device, image=env["image1a"], device_connection=False, installed=True
        )
        payload = self._get_device_params(
            device, connection, env["image2a"], device_fw=firmware
        )

        required = [*firmware_permissions, upgrade_add]
        for missing in required:
            with self.subTest(missing=missing.codename):
                operator.user_permissions.set(
                    [change_device, *(perm for perm in required if perm != missing)]
                )
                response = self.client.get(url)
                firmware_inline = next(
                    inline
                    for inline in response.context["inline_admin_formsets"]
                    if inline.opts.model is DeviceFirmware
                )
                self.assertFalse(firmware_inline.has_add_permission)
                self.assertFalse(firmware_inline.has_change_permission)
                self.client.post(url, payload)
                firmware.refresh_from_db()
                self.assertEqual(firmware.image, env["image1a"])
                self.assertFalse(UpgradeOperation.objects.exists())

        with self.subTest("All three permissions allow changing the image"):
            operator.user_permissions.set([change_device, *required])
            response = self.client.post(url, payload)
            self.assertEqual(response.status_code, 302)
            firmware.refresh_from_db()
            self.assertEqual(firmware.image, env["image2a"])
            self.assertEqual(UpgradeOperation.objects.count(), 1)


class TestAdminTransaction(BaseTestAdmin, TransactionTestCase):
    _mock_upgrade = "openwisp_firmware_upgrader.upgraders.openwrt.OpenWrt.upgrade"
    _mock_connect = "openwisp_controller.connection.models.DeviceConnection.connect"

    @mock.patch(_mock_upgrade, return_value=True)
    def test_upgrade_selected_action_perms(self, *args):
        with mock.patch(self._mock_connect, return_value=True):
            env = self._create_upgrade_env()
            build = env["build2"]
            operator = self._create_operator(
                organizations=[build.category.organization]
            )
            # Default groups cannot express batch creation independently of
            # Build management, so exercise custom roles explicitly.
            operator.user_permissions.add(
                *Permission.objects.filter(
                    content_type__app_label=Build._meta.app_label,
                    codename__in=("add_build", "change_build"),
                )
            )
            self.client.force_login(operator)
            detail_url = reverse(
                f"admin:{self.app_label}_build_change", args=[build.pk]
            )
            payload = {
                "action": "upgrade_selected",
                ACTION_CHECKBOX_NAME: (build.pk,),
                "upgrade_related": "upgrade_related",
            }

            with self.subTest("Build permissions do not authorize batch creation"):
                response = self.client.get(self.build_list_url)
                self.assertNotContains(response, '<option value="upgrade_selected">')
                response = self.client.get(detail_url)
                self.assertNotContains(response, "Launch mass upgrade operation")
                response = self.client.post(self.build_list_url, payload, follow=True)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(BatchUpgradeOperation.objects.count(), 0)
                self.assertEqual(UpgradeOperation.objects.count(), 0)

            operator.user_permissions.clear()
            operator.user_permissions.add(
                Permission.objects.get(
                    content_type__app_label=BatchUpgradeOperation._meta.app_label,
                    codename=f"add_{BatchUpgradeOperation._meta.model_name}",
                ),
                Permission.objects.get(
                    content_type__app_label=BatchUpgradeOperation._meta.app_label,
                    codename=f"view_{BatchUpgradeOperation._meta.model_name}",
                ),
                Permission.objects.get(
                    content_type__app_label=Build._meta.app_label,
                    codename=f"view_{Build._meta.model_name}",
                ),
            )

            with self.subTest(
                "Batch add permission alone cannot launch a mass upgrade"
            ):
                response = self.client.get(self.build_list_url)
                self.assertNotContains(response, '<option value="upgrade_selected">')
                response = self.client.post(self.build_list_url, payload, follow=True)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(BatchUpgradeOperation.objects.count(), 0)

            operator.user_permissions.add(
                Permission.objects.get(
                    content_type__app_label=UpgradeOperation._meta.app_label,
                    codename=f"add_{UpgradeOperation._meta.model_name}",
                )
            )

            with self.subTest("Batch creation does not require Build management"):
                response = self.client.get(self.build_list_url)
                self.assertContains(response, '<option value="upgrade_selected">')
                response = self.client.get(detail_url)
                self.assertContains(response, "Launch mass upgrade operation")
                response = self.client.post(self.build_list_url, payload, follow=True)
                self.assertContains(
                    response,
                    (
                        "You can track the progress of this mass upgrade operation "
                        "in this page."
                    ),
                )
                batch = BatchUpgradeOperation.objects.get()
                self.assertEqual(batch.initiated_by, operator)
                self.assertEqual(batch.build, build)
                self.assertEqual(batch.status, "success")

            unmanaged_org = self._create_org(name="Unmanaged", slug="unmanaged")
            unmanaged_build = self._create_build(organization=unmanaged_org)

            with self.subTest(
                "Batch permission does not grant cross-organization access"
            ):
                response = self.client.post(
                    self.build_list_url,
                    {
                        **payload,
                        ACTION_CHECKBOX_NAME: (
                            env["build1"].pk,
                            unmanaged_build.pk,
                        ),
                    },
                    follow=True,
                )
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, str(unmanaged_build.pk))
                self.assertEqual(BatchUpgradeOperation.objects.count(), 2)
                self.assertEqual(
                    BatchUpgradeOperation.objects.filter(
                        build=unmanaged_build
                    ).exists(),
                    False,
                )

    @mock.patch(_mock_upgrade, return_value=True)
    def test_upgrade_related(self, *args):
        with mock.patch(self._mock_connect, return_value=True):
            self._login()
            env = self._create_upgrade_env()
            self._create_firmwareless_device(organization=env["d1"].organization)
            # check state is good before proceeding
            fw = DeviceFirmware.objects.filter(
                image__build_id=env["build2"].pk
            ).select_related("image")
            self.assertEqual(Device.objects.count(), 3)
            self.assertEqual(UpgradeOperation.objects.count(), 0)
            self.assertEqual(fw.count(), 0)

            with self.subTest("Invalid upgrade_options"):
                response = self.client.post(
                    self.build_list_url,
                    {
                        "action": "upgrade_selected",
                        "upgrade_related": "upgrade_related",
                        "upgrade_options": "invalid",
                        ACTION_CHECKBOX_NAME: (env["build2"].pk,),
                    },
                    follow=True,
                )
                self.assertContains(
                    response,
                    '<ul class="errorlist" id="id_upgrade_options_error">'
                    "<li>Enter a valid JSON.</li></ul>",
                )

            with self.subTest("Test with valid upgrade_options"):
                r = self.client.post(
                    self.build_list_url,
                    {
                        "action": "upgrade_selected",
                        "upgrade_related": "upgrade_related",
                        "upgrade_options": '{"c": true}',
                        ACTION_CHECKBOX_NAME: (env["build2"].pk,),
                    },
                    follow=True,
                )
                self.assertContains(r, '<li class="success">')
                self.assertContains(r, "track the progress")
                self.assertEqual(
                    UpgradeOperation.objects.filter(
                        upgrade_options={"c": True}
                    ).count(),
                    2,
                )
                self.assertEqual(fw.count(), 2)

    @mock.patch(_mock_upgrade, return_value=True)
    def test_upgrade_all(self, *args):
        with mock.patch(self._mock_connect, return_value=True):
            self._login()
            env = self._create_upgrade_env()
            self._create_firmwareless_device(organization=env["d1"].organization)
            # check state is good before proceeding
            fw = DeviceFirmware.objects.filter(
                image__build_id=env["build2"].pk
            ).select_related("image")
            self.assertEqual(Device.objects.count(), 3)
            self.assertEqual(UpgradeOperation.objects.count(), 0)
            self.assertEqual(fw.count(), 0)

            with self.subTest("Invalid upgrade_options"):
                response = self.client.post(
                    self.build_list_url,
                    {
                        "action": "upgrade_selected",
                        "upgrade_all": "upgrade_all",
                        "upgrade_options": "invalid",
                        ACTION_CHECKBOX_NAME: (env["build2"].pk,),
                    },
                    follow=True,
                )
                self.assertEqual(response.status_code, 200)
                self.assertContains(
                    response,
                    '<ul class="errorlist" id="id_upgrade_options_error">'
                    "<li>Enter a valid JSON.</li></ul>",
                )

            with self.subTest("Test with valid upgrade_options"):
                response = self.client.post(
                    self.build_list_url,
                    {
                        "action": "upgrade_selected",
                        "upgrade_all": "upgrade_all",
                        "upgrade_options": '{"c": true}',
                        ACTION_CHECKBOX_NAME: (env["build2"].pk,),
                    },
                    follow=True,
                )
                self.assertContains(response, '<li class="success">')
                self.assertContains(response, "track the progress")
                self.assertEqual(
                    UpgradeOperation.objects.filter(
                        upgrade_options={"c": True}
                    ).count(),
                    3,
                )
                self.assertEqual(fw.count(), 3)
                self.assertContains(
                    response,
                    (
                        '<div class="readonly"><ul class="readonly-upgrade-options">'
                        '<li><img src="/static/admin/img/icon-yes.svg" alt="yes">'
                        "Attempt to preserve all changed files in /etc/ (-c)</li>"
                        '<li><img src="/static/admin/img/icon-no.svg" alt="no">'
                        "Attempt to preserve all changed files in /, except those from "
                        "packages but including changed confs. (-o)</li>"
                        '<li><img src="/static/admin/img/icon-no.svg" alt="no">'
                        "Do not save configuration over reflash (-n)</li>"
                        '<li><img src="/static/admin/img/icon-no.svg" alt="no">'
                        "Skip from backup files that are equal to those in /rom (-u)</li>"
                        '<li><img src="/static/admin/img/icon-no.svg" alt="no">'
                        "Do not attempt to restore the partition table after flash. (-p)</li>"
                        '<li><img src="/static/admin/img/icon-no.svg" alt="no">'
                        "Include in backup a list of current installed packages at "
                        "/etc/backup/installed_packages.txt (-k)</li>"
                        '<li><img src="/static/admin/img/icon-no.svg" alt="no">'
                        "Flash image even if image checks fail, this is dangerous! (-F)</li></ul></div>"
                    ),
                    html=True,
                )

    @mock.patch(_mock_upgrade, return_value=True)
    def test_mass_upgrade_shared_image(self, *args):
        with mock.patch(self._mock_connect, return_value=True):
            self._login()
            shared_image = self._create_firmware_image(organization=None)
            shared_build = shared_image.build
            self._create_device_with_connection(
                organization=self._create_org(name="org1"),
                model=shared_image.boards[0],
            )
            self._create_device_with_connection(
                organization=self._create_org(name="org2"),
                model=shared_image.boards[0],
            )
            fw = DeviceFirmware.objects.filter(
                image__build_id=shared_build.pk
            ).select_related("image")
            self.assertEqual(Device.objects.count(), 2)
            self.assertEqual(UpgradeOperation.objects.count(), 0)
            self.assertEqual(fw.count(), 0)

            response = self.client.post(
                self.build_list_url,
                {
                    "action": "upgrade_selected",
                    "upgrade_all": "upgrade_all",
                    "upgrade_options": '{"c": true}',
                    ACTION_CHECKBOX_NAME: (shared_build.pk,),
                },
                follow=True,
            )
            self.assertContains(response, '<li class="success">')
            self.assertContains(response, "track the progress")
            self.assertEqual(
                UpgradeOperation.objects.filter(upgrade_options={"c": True}).count(), 2
            )
            self.assertEqual(fw.count(), 2)

    @mock.patch(_mock_upgrade, return_value=True)
    def test_batch_page_without_connections(self, *args):
        self.test_upgrade_all()
        batch = BatchUpgradeOperation.objects.first()
        DeviceConnection.objects.all().delete()
        url = reverse(
            f"admin:{self.app_label}_batchupgradeoperation_change", args=[batch.pk]
        )
        self.assertEqual(self.client.get(url).status_code, 200)

    @mock.patch(_mock_upgrade, return_value=True)
    def test_upgrade_operation_page_without_upgradable_connection(self, *args):
        self.test_upgrade_all()
        url = reverse(
            f"admin:{self.app_label}_upgradeoperation_change",
            args=[UpgradeOperation.objects.first().pk],
        )

        with self.subTest("update strategy not in UPGRADERS_MAP"):
            DeviceConnection.objects.update(update_strategy="custom.Connector")
            self.assertContains(
                self.client.get(url),
                "Upgrade options are not supported for this upgrader.",
            )

        with self.subTest("connections deleted"):
            DeviceConnection.objects.all().delete()
            self.assertContains(
                self.client.get(url),
                "Upgrade options are not supported for this upgrader.",
            )

    @mock.patch(_mock_upgrade, return_value=True)
    def test_massive_upgrade_operation_page(self, *args):
        with mock.patch(self._mock_connect, return_value=True):
            self.test_upgrade_all()
            uo = UpgradeOperation.objects.first()
            url = reverse(
                f"admin:{self.app_label}_batchupgradeoperation_change",
                args=[uo.batch.pk],
            )
            response = self.client.get(url)
            self.assertContains(response, "Success rate")
            self.assertContains(response, "Failure rate")
            self.assertContains(response, "Abortion rate")

    @mock.patch(_mock_upgrade, return_value=True)
    def test_upgrade_operation_change_breadcrumb_with_batch(self, *args):
        with mock.patch(self._mock_connect, return_value=True):
            self.test_upgrade_all()
            uo = UpgradeOperation.objects.first()
            url = reverse(
                f"admin:{self.app_label}_upgradeoperation_change", args=[uo.pk]
            )
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            batch_changelist_url = reverse(
                f"admin:{self.app_label}_batchupgradeoperation_changelist"
            )
            batch_change_url = reverse(
                f"admin:{self.app_label}_batchupgradeoperation_change",
                args=[uo.batch.pk],
            )
            self.assertTrue(response.context["batch_has_view_permission"])
            self.assertEqual(response.context["batch"], uo.batch)
            self.assertContains(response, batch_changelist_url)
            self.assertContains(response, batch_change_url)
            self.assertContains(response, str(uo.batch))
            generic_upgrade_changelist_url = reverse(
                f"admin:{self.app_label}_upgradeoperation_changelist"
            )
            self.assertNotContains(response, f'href="{generic_upgrade_changelist_url}"')

    @mock.patch(_mock_upgrade, return_value=True)
    def test_upgrade_operation_change_breadcrumb_without_batch(self, *args):
        with mock.patch(self._mock_connect, return_value=True):
            self._login()
            device_fw = self._create_device_firmware()
            device_fw.save(upgrade=True)
            uo = device_fw.device.upgradeoperation_set.first()
            self.assertIsNone(uo.batch_id)
            url = reverse(
                f"admin:{self.app_label}_upgradeoperation_change", args=[uo.pk]
            )
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertIsNone(response.context.get("batch"))
            generic_upgrade_changelist_url = reverse(
                f"admin:{self.app_label}_upgradeoperation_changelist"
            )
            self.assertContains(response, f'href="{generic_upgrade_changelist_url}"')

    @mock.patch(_mock_upgrade, return_value=True)
    def test_upgrade_operation_change_breadcrumb_with_batch_no_permission(self, *args):
        with mock.patch(self._mock_connect, return_value=True):
            self.test_upgrade_all()
            uo = UpgradeOperation.objects.first()
            url = reverse(
                f"admin:{self.app_label}_upgradeoperation_change", args=[uo.pk]
            )
            with mock.patch(
                "openwisp_firmware_upgrader.admin.BatchUpgradeOperationAdmin.has_view_permission",
                return_value=False,
            ):
                response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            batch_changelist_url = reverse(
                f"admin:{self.app_label}_batchupgradeoperation_changelist"
            )
            batch_change_url = reverse(
                f"admin:{self.app_label}_batchupgradeoperation_change",
                args=[uo.batch.pk],
            )
            self.assertFalse(response.context["batch_has_view_permission"])
            self.assertEqual(response.context["batch"], uo.batch)
            breadcrumbs = (
                response.content.decode()
                .split('<div class="breadcrumbs">', 1)[1]
                .split("</div>", 1)[0]
            )
            self.assertNotIn(f'href="{batch_changelist_url}"', breadcrumbs)
            self.assertNotIn(f'href="{batch_change_url}"', breadcrumbs)
            generic_upgrade_changelist_url = reverse(
                f"admin:{self.app_label}_upgradeoperation_changelist"
            )
            self.assertNotIn(f'href="{generic_upgrade_changelist_url}"', breadcrumbs)
            self.assertIn(str(uo.batch), breadcrumbs)

    @mock.patch(_mock_upgrade, return_value=True)
    def test_recent_upgrades(self, *args):
        with mock.patch(self._mock_connect, return_value=True):
            self._login()
            env = self._create_upgrade_env()
            url = reverse(
                f"admin:{self.config_app_label}_device_change", args=[env["d2"].pk]
            )
            r = self.client.get(url)
            self.assertNotContains(r, "Recent Firmware Upgrades")
            env["build2"].batch_upgrade(firmwareless=True)
            r = self.client.get(url)
            self.assertContains(r, "Recent Firmware Upgrades")

    @mock.patch(_mock_upgrade, return_value=True)
    def test_upgrade_operation_inline(self, *args):
        with mock.patch(self._mock_connect, return_value=True):
            device_fw = self._create_device_firmware()
            device_fw.save(upgrade=True)
            device = device_fw.device
            request = self.make_device_admin_request(device.pk)
            request.user = User.objects.first()
            deviceadmin = DeviceAdmin(model=Device, admin_site=admin.site)
            self.assertNotIn(
                DeviceUpgradeOperationInline, deviceadmin.get_inlines(request, obj=None)
            )
            self.assertIn(
                DeviceUpgradeOperationInline,
                deviceadmin.get_inlines(request, obj=device),
            )

    @mock.patch(_mock_upgrade, return_value=True)
    def test_upgrade_operation_inline_queryset(self, *args):
        with mock.patch(self._mock_connect, return_value=True):
            device_fw = self._create_device_firmware()
            device_fw.save(upgrade=True)
            # expect only 1
            uo = device_fw.device.upgradeoperation_set.get()
            device = device_fw.device
            request = self.make_device_admin_request(device.pk)
            request.user = User.objects.first()
            inline = DeviceUpgradeOperationInline(Device, admin.site)
            qs = inline.get_queryset(request)
            self.assertEqual(qs.count(), 1)
            self.assertIn(uo, qs)
            uo.created = localtime() - timedelta(days=30)
            uo.modified = uo.created
            uo.save()
            qs = inline.get_queryset(request)
            self.assertEqual(qs.count(), 0)

    @mock.patch(_mock_upgrade, return_value=True)
    def test_device_firmware_upgrade_options(self, *args):
        with mock.patch(self._mock_connect, return_value=True):
            self._login()
            device_fw = self._create_device_firmware()
            device = device_fw.device
            device_conn = device.deviceconnection_set.first()
            build = self._create_build(version="0.2")
            image = self._create_firmware_image(build=build)
            upgrade_options = {
                "c": True,
                "o": False,
                "u": False,
                "n": False,
                "p": False,
                "k": False,
                "F": True,
            }
            device_params = self._get_device_params(
                device, device_conn, image, device_fw, json.dumps(upgrade_options)
            )
            response = self.client.post(
                reverse(
                    f"admin:{self.config_app_label}_device_change", args=[device.id]
                ),
                data=device_params,
                follow=True,
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(device.upgradeoperation_set.count(), 1)
            upgrade_operation = device.upgradeoperation_set.first()
            self.assertEqual(upgrade_operation.upgrade_options, upgrade_options)
            self.assertContains(
                response,
                (
                    '<div class="readonly"><ul class="readonly-upgrade-options"><li>'
                    '<img src="/static/admin/img/icon-yes.svg" alt="yes">'
                    "Attempt to preserve all changed files in /etc/ (-c)</li>"
                    '<li><img src="/static/admin/img/icon-no.svg" alt="no">'
                    "Attempt to preserve all changed files in /, except those from packages "
                    "but including changed confs. (-o)</li>"
                    '<li><img src="/static/admin/img/icon-no.svg" '
                    'alt="no">Do not save configuration over reflash (-n)</li>'
                    '<li><img src="/static/admin/img/icon-no.svg" alt="no">Skip from backup files '
                    "that are equal to those in /rom (-u)</li>"
                    '<li><img src="/static/admin/img/icon-no.svg" alt="no">'
                    "Do not attempt to restore the partition table after flash. (-p)</li>"
                    '<li><img src="/static/admin/img/icon-no.svg" alt="no">'
                    "Include in backup a list of current installed packages at "
                    "/etc/backup/installed_packages.txt (-k)</li>"
                    '<li><img src="/static/admin/img/icon-yes.svg" alt="yes">'
                    "Flash image even if image checks fail, this is dangerous! (-F)</li></ul></div>"
                ),
                html=True,
            )

    @mock.patch(_mock_upgrade, return_value=True)
    @mock.patch.object(OpenWisp1, "SCHEMA", None)
    def test_using_upgrade_options_with_unsupported_upgrader(self, *args):
        with mock.patch(self._mock_connect, return_value=True):
            self._login()
            device_fw = self._create_device_firmware()
            device = device_fw.device
            device.config.backend = "netjsonconfig.OpenWisp"
            device.config.save()
            device_conn = device.deviceconnection_set.first()
            device_conn.update_strategy = conn_settings.DEFAULT_UPDATE_STRATEGIES[1][0]
            device_conn.save()
            build = self._create_build(version="0.2")
            image = self._create_firmware_image(build=build)
            upgrade_options = {
                "c": True,
                "o": False,
                "u": False,
                "n": False,
                "p": False,
                "k": False,
                "F": True,
            }

            device_params = self._get_device_params(
                device, device_conn, image, device_fw, json.dumps(upgrade_options)
            )
            device_params.update(
                {
                    "model": device.model,
                    "devicefirmware-0-image": str(image.id),
                    "devicefirmware-0-id": str(device_fw.id),
                    "devicefirmware-0-upgrade_options": json.dumps(upgrade_options),
                    "organization": str(device.organization.id),
                    "config-0-id": str(device.config.pk),
                    "config-0-device": str(device.id),
                    "deviceconnection_set-0-credentials": str(
                        device_conn.credentials_id
                    ),
                    "deviceconnection_set-0-id": str(device_conn.id),
                    "deviceconnection_set-0-update_strategy": (
                        conn_settings.DEFAULT_UPDATE_STRATEGIES[1][0]
                    ),
                    "deviceconnection_set-0-enabled": True,
                    "devicefirmware-TOTAL_FORMS": 1,
                    "devicefirmware-INITIAL_FORMS": 1,
                    "upgradeoperation_set-TOTAL_FORMS": 0,
                    "upgradeoperation_set-INITIAL_FORMS": 0,
                    "upgradeoperation_set-MIN_NUM_FORMS": 0,
                    "upgradeoperation_set-MAX_NUM_FORMS": 0,
                    "_continue": True,
                }
            )

            with self.subTest("Test DeviceFirmwareInline does not have schema defined"):
                response = self.client.get(
                    reverse(
                        f"admin:{self.config_app_label}_device_change", args=[device.id]
                    )
                )
                self.assertContains(
                    response, "<script>\nvar firmwareUpgraderSchema = null\n"
                )

            with self.subTest("Test using upgrade options with unsupported upgrader"):
                response = self.client.post(
                    reverse(
                        f"admin:{self.config_app_label}_device_change", args=[device.id]
                    ),
                    data=device_params,
                    follow=True,
                )
                self.assertContains(
                    response,
                    (
                        '<ul class="errorlist nonfield"><li>Using upgrade '
                        "options is not allowed with this upgrader.</li></ul>"
                    ),
                )

            with self.subTest("Test upgrading without upgrade options"):
                del device_params["devicefirmware-0-upgrade_options"]
                response = self.client.post(
                    reverse(
                        f"admin:{self.config_app_label}_device_change", args=[device.id]
                    ),
                    data=device_params,
                    follow=True,
                )
                self.assertContains(
                    response,
                    (
                        '<div class="readonly">Upgrade options are '
                        "not supported for this upgrader.</div>"
                    ),
                )

    @mock.patch(_mock_upgrade, return_value=True)
    def test_batch_upgrade_operation_status_filter(self, *args):
        """Test status filtering in batch upgrade operation admin page"""
        with mock.patch(self._mock_connect, return_value=True):
            self._login()
            env = self._create_upgrade_env()
            env["category"].organization = None
            env["category"].save()
            batch = env["build2"].batch_upgrade(firmwareless=True)
            # Create upgrade operations with different statuses
            upgrade_ops = list(batch.upgradeoperation_set.all())
            if len(upgrade_ops) >= 2:
                upgrade_ops[0].status = "success"
                upgrade_ops[0].save()
                upgrade_ops[1].status = "failed"
                upgrade_ops[1].save()
            url = reverse(
                f"admin:{self.app_label}_batchupgradeoperation_change", args=[batch.pk]
            )

            with self.subTest("Test no filter - shows all operations"):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "ow-filter status")
                self.assertContains(response, "By status")
                self.assertContains(response, "By organization")

            with self.subTest("Test status success filter"):
                response = self.client.get(url + "?status=success")
                self.assertEqual(response.status_code, 200)
                success_ops = batch.upgradeoperation_set.filter(status="success")
                for op in success_ops:
                    self.assertContains(response, op.device.name)

            with self.subTest("Test status failed filter"):
                response = self.client.get(url + "?status=failed")
                self.assertEqual(response.status_code, 200)
                failed_ops = batch.upgradeoperation_set.filter(status="failed")
                for op in failed_ops:
                    self.assertContains(response, op.device.name)

            with self.subTest("Test status idle filter"):
                response = self.client.get(url + "?status=idle")
                self.assertEqual(response.status_code, 200)
                idle_ops = batch.upgradeoperation_set.filter(status="idle")
                for op in idle_ops:
                    self.assertContains(response, op.device.name)

    @mock.patch(_mock_upgrade, return_value=True)
    def test_batch_upgrade_operation_organization_filter(self, *args):
        """Test organization filtering in batch upgrade operation admin page"""
        with mock.patch(self._mock_connect, return_value=True):
            self._login()
            # Create devices from different organizations
            org1 = self._create_org(name="Org1", slug="org1")
            org2 = self._create_org(name="Org2", slug="org2")
            device1 = self._create_device(organization=org1, name="device1-org-filter")
            device2 = self._create_device(organization=org2, name="device2-org-filter")
            self._create_config(device=device1)
            self._create_config(device=device2)
            cred1 = self._get_credentials(organization=org1)
            cred2 = self._get_credentials(organization=org2)
            self._create_device_connection(device=device1, credentials=cred1)
            self._create_device_connection(device=device2, credentials=cred2)
            shared_category = self._create_category(
                organization=None, name="Shared Category"
            )
            build = self._create_build(category=shared_category)
            image = self._create_firmware_image(build=build)
            self._create_device_firmware(
                device=device1, image=image, device_connection=False
            )
            self._create_device_firmware(
                device=device2, image=image, device_connection=False
            )
            batch = build.batch_upgrade(firmwareless=False)
            url = reverse(
                f"admin:{self.app_label}_batchupgradeoperation_change", args=[batch.pk]
            )

            with self.subTest("Test no organization filter - shows all operations"):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, device1.name)
                self.assertContains(response, device2.name)
                self.assertContains(response, "By organization")

            with self.subTest("Test organization filter for org1"):
                response = self.client.get(url + f"?organization={org1.id}")
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, device1.name)
                self.assertNotContains(response, device2.name)

            with self.subTest("Test organization filter for org2"):
                response = self.client.get(url + f"?organization={org2.id}")
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, device1.name)
                self.assertContains(response, device2.name)

    @mock.patch(_mock_upgrade, return_value=True)
    def test_batch_upgrade_operation_combined_filters(self, *args):
        """Test combining status and organization filters"""
        with mock.patch(self._mock_connect, return_value=True):
            self._login()
            # Create devices from different organizations
            org1 = self._create_org(name="Org1", slug="org1")
            org2 = self._create_org(name="Org2", slug="org2")
            device1 = self._create_device(
                organization=org1, name="device1-combined-filter"
            )
            device2 = self._create_device(
                organization=org2, name="device2-combined-filter"
            )
            self._create_config(device=device1)
            self._create_config(device=device2)
            cred1 = self._get_credentials(organization=org1)
            cred2 = self._get_credentials(organization=org2)
            self._create_device_connection(device=device1, credentials=cred1)
            self._create_device_connection(device=device2, credentials=cred2)

            # Create shared build and batch upgrade that works with any organization
            shared_category = self._create_category(
                organization=None, name="Shared Category"
            )
            build = self._create_build(category=shared_category)
            image = self._create_firmware_image(build=build)
            self._create_device_firmware(
                device=device1, image=image, device_connection=False
            )
            self._create_device_firmware(
                device=device2, image=image, device_connection=False
            )
            batch = build.batch_upgrade(firmwareless=False)
            # Set different statuses for devices from different orgs
            upgrade_ops = list(batch.upgradeoperation_set.all())
            org1_op = (
                upgrade_ops[0]
                if upgrade_ops[0].device.organization == org1
                else upgrade_ops[1]
            )
            org2_op = (
                upgrade_ops[1]
                if upgrade_ops[1].device.organization == org2
                else upgrade_ops[0]
            )
            org1_op.status = "success"
            org1_op.save()
            org2_op.status = "failed"
            org2_op.save()
            url = reverse(
                f"admin:{self.app_label}_batchupgradeoperation_change", args=[batch.pk]
            )

            with self.subTest("Test combined filter: org1 + success"):
                response = self.client.get(
                    url + f"?organization={org1.id}&status=success"
                )
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, org1_op.device.name)
                self.assertNotContains(response, org2_op.device.name)

            with self.subTest("Test combined filter: org2 + failed"):
                response = self.client.get(
                    url + f"?organization={org2.id}&status=failed"
                )
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, org1_op.device.name)
                self.assertContains(response, org2_op.device.name)

            with self.subTest("Test combined filter: org1 + failed (no results)"):
                response = self.client.get(
                    url + f"?organization={org1.id}&status=failed"
                )
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, org1_op.device.name)
                self.assertNotContains(response, org2_op.device.name)

            with self.subTest(
                "Combined filters preserve each other in generated links"
            ):
                response = self.client.get(
                    url + f"?organization={org1.id}&status=success"
                )
                # Organization 'All' should keep status
                self.assertContains(
                    response,
                    '<a title="All" href="?status=success#upgrade-operations">All</a>',
                    html=True,
                )
                # Status 'All' should keep organization
                self.assertContains(
                    response,
                    f'<a title="All" href="?organization={org1.id}#upgrade-operations">'
                    "All</a>",
                    html=True,
                )

    @mock.patch(_mock_upgrade, return_value=True)
    def test_batch_upgrade_operation_filter_search_combination(self, *args):
        """Test combining search with filters"""
        with mock.patch(self._mock_connect, return_value=True):
            self._login()
            env = self._create_upgrade_env()
            batch = env["build2"].batch_upgrade(firmwareless=True)

            upgrade_op = batch.upgradeoperation_set.first()
            upgrade_op.device.name = "unique-test-device"
            upgrade_op.device.save()
            upgrade_op.status = "success"
            upgrade_op.save()

            url = reverse(
                f"admin:{self.app_label}_batchupgradeoperation_change", args=[batch.pk]
            )
            with self.subTest("Test search + status filter"):
                with self.assertNumQueries(22):
                    response = self.client.get(url + "?q=unique-test&status=success")
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "unique-test-device")
                self.assertContains(
                    response,
                    '<a title="All" href="?q=unique-test#upgrade-operations">All</a>',
                    html=True,
                )

            with self.subTest("Test search + status filter (no match)"):
                response = self.client.get(url + "?q=unique-test&status=failed")
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, "unique-test-device")

    @mock.patch(_mock_upgrade, return_value=True)
    def test_batch_upgrade_confirmation_form_multitenancy(self, *args):
        """Test BatchUpgradeConfirmationForm multitenancy for organization admin vs superuser."""
        with mock.patch(self._mock_connect, return_value=True):
            # Setup common objects
            org1 = self._get_org()
            org2 = self._create_org(name="Org 2", slug="org2")
            group1 = self._create_device_group(name="Group Org1", organization=org1)
            group2 = self._create_device_group(name="Group Org2", organization=org2)
            location1 = Location.objects.create(
                name="Location Org1", address="123 Test St", organization=org1
            )
            location2 = Location.objects.create(
                name="Location Org2", address="456 Test St", organization=org2
            )
            category_org1 = self._create_category(organization=org1)
            build_org1 = self._create_build(category=category_org1)
            category_shared = self._create_category(organization=None)
            build_shared = self._create_build(category=category_shared)
            category_org2 = self._create_category(organization=org2)
            build_org2 = self._create_build(category=category_org2)
            superuser = self._get_admin()
            org_admin = self._create_administrator(organizations=[org1])

            with self.subTest("Superuser: Org build should shown related org objects"):
                form = BatchUpgradeConfirmationForm(
                    initial={"build": build_org1}, user=superuser
                )
                self.assertIn(group1, form.fields["group"].queryset)
                self.assertNotIn(group2, form.fields["group"].queryset)
                self.assertIn(location1, form.fields["location"].queryset)
                self.assertNotIn(location2, form.fields["location"].queryset)

            with self.subTest("Superuser: Shared build should show all org objects"):
                form = BatchUpgradeConfirmationForm(
                    initial={"build": build_shared}, user=superuser
                )
                self.assertIn(group1, form.fields["group"].queryset)
                self.assertIn(group2, form.fields["group"].queryset)
                self.assertIn(location1, form.fields["location"].queryset)
                self.assertIn(location2, form.fields["location"].queryset)

            with self.subTest(
                "Org admin: Shared build should show only managed org objects"
            ):
                form = BatchUpgradeConfirmationForm(
                    initial={"build": build_shared}, user=org_admin
                )
                self.assertIn(group1, form.fields["group"].queryset)
                self.assertNotIn(group2, form.fields["group"].queryset)
                self.assertIn(location1, form.fields["location"].queryset)
                self.assertNotIn(location2, form.fields["location"].queryset)

            with self.subTest("Org admin: Org build should show only that org objects"):
                form = BatchUpgradeConfirmationForm(
                    initial={"build": build_org1}, user=org_admin
                )
                self.assertIn(group1, form.fields["group"].queryset)
                self.assertNotIn(group2, form.fields["group"].queryset)
                self.assertIn(location1, form.fields["location"].queryset)
                self.assertNotIn(location2, form.fields["location"].queryset)

            with self.subTest("Org admin: Different org build should show no objects"):
                form = BatchUpgradeConfirmationForm(
                    initial={"build": build_org2}, user=org_admin
                )
                self.assertEqual(form.fields["group"].queryset.count(), 0)
                self.assertEqual(form.fields["location"].queryset.count(), 0)

            with self.subTest("Location field exists and is not required"):
                form = BatchUpgradeConfirmationForm(
                    initial={"build": build_org1}, user=superuser
                )
                self.assertIn("location", form.fields)
                self.assertFalse(form.fields["location"].required)
                self.assertIn("location", form.fields["location"].help_text)

    @mock.patch(_mock_upgrade, return_value=True)
    def test_batch_upgrade_with_location_admin_action(self, *args):
        """Test mass upgrade admin action with location filtering."""
        with mock.patch(self._mock_connect, return_value=True):
            self._login()
            org = self._get_org()
            category = self._create_category(organization=org)
            build = self._create_build(category=category)
            image = self._create_firmware_image(build=build)
            # Create location
            location = Location.objects.create(
                name="Test Location", address="123 Test St", organization=org
            )
            # Create devices
            device1 = self._create_device(
                name="Device1-WithLocation",
                organization=org,
                model=image.boards[0],
                mac_address="00:11:22:33:55:71",
            )
            device2 = self._create_device(
                name="Device2-NoLocation",
                organization=org,
                model=image.boards[0],
                mac_address="00:11:22:33:55:72",
            )
            # Set location for device1 only
            DeviceLocation.objects.create(content_object=device1, location=location)
            # Create configs and connections
            self._create_config(device=device1)
            self._create_config(device=device2)
            cred1 = self._get_credentials(organization=org)
            if not DeviceConnection.objects.filter(
                device=device1, credentials=cred1
            ).exists():
                self._create_device_connection(device=device1, credentials=cred1)
            if not DeviceConnection.objects.filter(
                device=device2, credentials=cred1
            ).exists():
                self._create_device_connection(device=device2, credentials=cred1)
            url = reverse(f"admin:{self.app_label}_build_changelist")
            data = {
                ACTION_CHECKBOX_NAME: [build.pk],
                "action": "upgrade_selected",
                "location": location.pk,
                "upgrade_related": "on",
            }
            with self.subTest("Test upgrade confirmation page with location"):
                response = self.client.post(url, data, follow=True)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, location.name)
            # Submit the actual upgrade with location filter
            data.update(
                {
                    "upgrade_all": "on",
                    "location": location.pk,
                }
            )
            with self.subTest("Test actual batch upgrade with location"):
                with mock.patch(
                    "openwisp_firmware_upgrader.tasks.upgrade_firmware.apply_async"
                ):
                    response = self.client.post(url, data, follow=True)
                    self.assertEqual(response.status_code, 200)
                # Check that batch was created with location
                batch = BatchUpgradeOperation.objects.first()
                self.assertIsNotNone(batch)
                self.assertEqual(batch.location, location)

    @mock.patch(_mock_upgrade, return_value=True)
    def test_batch_upgrade_operation_admin_location_field(self, *args):
        """Test location field in BatchUpgradeOperationAdmin."""
        with mock.patch(self._mock_connect, return_value=True):
            self._login()
            org = self._get_org()
            category = self._create_category(organization=org)
            build = self._create_build(category=category)
            location = Location.objects.create(
                name="Test Location", address="123 Test St", organization=org
            )
            batch = BatchUpgradeOperation.objects.create(build=build, location=location)
            url = reverse(
                f"admin:{self.app_label}_batchupgradeoperation_change", args=[batch.pk]
            )
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, location.name)

    @mock.patch(_mock_upgrade, return_value=True)
    def test_batch_upgrade_no_devices_error_handling(self, *args):
        """Test admin error handling when filters don't match any devices."""
        with mock.patch(self._mock_connect, return_value=True):
            self._login()
            org = self._get_org()
            category = self._create_category(organization=org)
            build = self._create_build(category=category, version="error-test")
            # Create location and group but no devices matching both
            location = Location.objects.create(
                name="Empty Location", address="456 Empty St", organization=org
            )
            group = self._create_device_group(name="Empty Group", organization=org)
            url = reverse(f"admin:{self.app_label}_build_changelist")
            data = {
                ACTION_CHECKBOX_NAME: [build.pk],
                "action": "upgrade_selected",
                "location": location.pk,
                "group": group.pk,
                "upgrade_all": "on",
            }
            with self.subTest("Test error message when no devices match filters"):
                response = self.client.post(url, data, follow=True)
                self.assertEqual(response.status_code, 200)
                # Should stay on confirmation page with error message
                self.assertContains(response, "No devices found matching")
                self.assertContains(
                    response, "adjust your group and/or location filters"
                )
                # No batch should be created
                self.assertEqual(BatchUpgradeOperation.objects.count(), 0)

    @mock.patch(_mock_upgrade, return_value=True)
    def test_batch_upgrade_operation_list_location_filter(self, *args):
        """Test location filter in BatchUpgradeOperation list view."""
        with mock.patch(self._mock_connect, return_value=True):
            self._login()
            org = self._get_org()
            category = self._create_category(
                name="Location Filter Test Category", organization=org
            )
            build = self._create_build(category=category, version="location-test-1.0")
            location1 = Location.objects.create(
                name="Location 1", address="123 Main St", organization=org
            )
            location2 = Location.objects.create(
                name="Location 2", address="456 Oak Ave", organization=org
            )
            # Create batch operations with different locations
            batch1 = BatchUpgradeOperation.objects.create(
                build=build, location=location1
            )
            batch2 = BatchUpgradeOperation.objects.create(
                build=build, location=location2
            )
            batch3 = BatchUpgradeOperation.objects.create(
                build=build, location=None  # No location
            )
            url = reverse(f"admin:{self.app_label}_batchupgradeoperation_changelist")
            with self.subTest("Test no location filter - shows all batches"):
                with self.assertNumQueries(5):
                    response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, str(batch1.pk))
                self.assertContains(response, str(batch2.pk))
                self.assertContains(response, str(batch3.pk))

            with self.subTest("Test location1 filter"):
                with self.assertNumQueries(4):
                    response = self.client.get(url + f"?location={location1.pk}")
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, str(batch1.pk))
                self.assertNotContains(response, str(batch2.pk))
                self.assertNotContains(response, str(batch3.pk))

    @mock.patch(
        "openwisp_controller.connection.apps.ConnectionConfig._launch_update_config"
    )
    def test_device_firmware_inline_deactivated_device(self, *args):
        self._login()
        device_fw = self._create_device_firmware()
        device = device_fw.device
        device_conn = device.deviceconnection_set.first()
        device.deactivate()
        # Record initial state before attempting to modify deactivated device
        initial_device_fw_count = DeviceFirmware.objects.filter(device=device).count()
        initial_upgrade_op_count = UpgradeOperation.objects.filter(
            device=device
        ).count()
        initial_total_device_fw_count = DeviceFirmware.objects.count()
        initial_total_upgrade_op_count = UpgradeOperation.objects.count()
        # Try to add a new DeviceFirmware via admin interface
        device_params = self._get_device_params(device, device_conn, device_fw.image)
        device_params.update(
            {
                "devicefirmware-0-image": str(device_fw.image.id),
                "devicefirmware-TOTAL_FORMS": 1,
                "devicefirmware-INITIAL_FORMS": 0,
            }
        )
        response = self.client.post(
            reverse(f"admin:{self.config_app_label}_device_change", args=[device.id]),
            data=device_params,
            follow=True,
        )
        self.assertEqual(response.status_code, 403)
        # Verify no database side effects occurred
        self.assertEqual(
            DeviceFirmware.objects.filter(device=device).count(),
            initial_device_fw_count,
            "DeviceFirmware count for deactivated device should remain unchanged",
        )
        self.assertEqual(
            UpgradeOperation.objects.filter(device=device).count(),
            initial_upgrade_op_count,
            "UpgradeOperation count for deactivated device should remain unchanged",
        )
        self.assertEqual(
            DeviceFirmware.objects.count(),
            initial_total_device_fw_count,
            "Total DeviceFirmware count should remain unchanged",
        )
        self.assertEqual(
            UpgradeOperation.objects.count(),
            initial_total_upgrade_op_count,
            "Total UpgradeOperation count should remain unchanged",
        )

    @mock.patch(_mock_upgrade, return_value=True)
    def test_persistent_upgrade(self, *args):
        with mock.patch(self._mock_connect, return_value=True):
            self._login()
            env = self._create_upgrade_env()
            r = self.client.post(
                self.build_list_url,
                {
                    "action": "upgrade_selected",
                    "upgrade_related": "upgrade_related",
                    "is_persistent": "on",
                    ACTION_CHECKBOX_NAME: (env["build2"].pk,),
                },
                follow=True,
            )
            self.assertContains(r, '<li class="success">')
            batch = BatchUpgradeOperation.objects.first()
            self.assertTrue(batch.is_persistent)
            child_flags = list(
                batch.upgradeoperation_set.values_list("is_persistent", flat=True)
            )
            self.assertTrue(child_flags)
            self.assertTrue(all(child_flags))

    @mock.patch(_mock_upgrade, return_value=True)
    def test_nonpersistent_upgrade(self, *args):
        with mock.patch(self._mock_connect, return_value=True):
            self._login()
            env = self._create_upgrade_env()
            r = self.client.post(
                self.build_list_url,
                {
                    "action": "upgrade_selected",
                    "upgrade_related": "upgrade_related",
                    ACTION_CHECKBOX_NAME: (env["build2"].pk,),
                },
                follow=True,
            )
            self.assertContains(r, '<li class="success">')
            batch = BatchUpgradeOperation.objects.first()
            self.assertFalse(batch.is_persistent)
            child_flags = list(
                batch.upgradeoperation_set.values_list("is_persistent", flat=True)
            )
            self.assertTrue(child_flags)
            self.assertFalse(any(child_flags))


class TestUpgradeOperationInlineDeletePermission(BaseTestAdmin, TestCase):
    def test_cascade_delete_integration(self):
        self._login()
        org = self._create_org(name="cascade-org", slug="cascade-org")
        category = self._create_category(name="Cascade Category", organization=org)
        build = self._create_build(category=category, version="9.9")
        batch = BatchUpgradeOperation.objects.create(build=build)
        device = self._create_device_with_connection(organization=org)
        device.deactivate()
        device.config.set_status_deactivated()
        operation = UpgradeOperation.objects.create(
            device=device, batch=batch, status="success"
        )
        delete_url = reverse(
            f"admin:{Organization._meta.app_label}"
            f"_{Organization._meta.model_name}_delete",
            args=[org.pk],
        )
        response = self.client.post(delete_url, data={"post": "yes"}, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Organization.objects.filter(pk=org.pk).exists())
        self.assertFalse(BatchUpgradeOperation.objects.filter(pk=batch.pk).exists())
        self.assertFalse(UpgradeOperation.objects.filter(pk=operation.pk).exists())

    def test_cascade_delete_with_in_progress_operation(self):
        self._login()
        org = self._create_org(
            name="in-progress-cascade-org", slug="in-progress-cascade-org"
        )
        category = self._create_category(name="Cascade Category", organization=org)
        build = self._create_build(category=category, version="9.9")
        batch = BatchUpgradeOperation.objects.create(build=build, status="success")
        device = self._create_device_with_connection(organization=org)
        device.deactivate()
        device.config.set_status_deactivated()
        operation = UpgradeOperation.objects.create(device=device, batch=batch)
        second_operation = UpgradeOperation.objects.create(device=device, batch=batch)
        delete_url = reverse(
            f"admin:{Organization._meta.app_label}"
            f"_{Organization._meta.model_name}_delete",
            args=[org.pk],
        )
        response = self.client.get(delete_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            "This deletion is blocked because one or more upgrade operations are "
            "in progress. Cancel them or wait for them to finish before continuing.",
            count=1,
        )
        self.assertContains(response, "your account doesn't have permission to delete")
        self.assertTrue(Organization.objects.filter(pk=org.pk).exists())
        self.assertTrue(BatchUpgradeOperation.objects.filter(pk=batch.pk).exists())
        self.assertTrue(UpgradeOperation.objects.filter(pk=operation.pk).exists())
        self.assertTrue(
            UpgradeOperation.objects.filter(pk=second_operation.pk).exists()
        )

    def test_build_delete_with_in_progress_operation(self):
        self._login()
        category = self._create_category(name="Cascade Category")
        build = self._create_build(category=category, version="9.9")
        batch = BatchUpgradeOperation.objects.create(build=build, status="success")
        device = self._create_device_with_connection()
        operation = UpgradeOperation.objects.create(device=device, batch=batch)
        second_operation = UpgradeOperation.objects.create(device=device, batch=batch)
        delete_url = reverse(
            f"admin:{Build._meta.app_label}_{Build._meta.model_name}_delete",
            args=[build.pk],
        )
        response = self.client.get(delete_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            "This deletion is blocked because one or more upgrade operations are "
            "in progress. Cancel them or wait for them to finish before continuing.",
            count=1,
        )
        self.assertContains(response, "your account doesn't have permission to delete")
        self.assertTrue(Build.objects.filter(pk=build.pk).exists())
        self.assertTrue(BatchUpgradeOperation.objects.filter(pk=batch.pk).exists())
        self.assertTrue(UpgradeOperation.objects.filter(pk=operation.pk).exists())
        self.assertTrue(
            UpgradeOperation.objects.filter(pk=second_operation.pk).exists()
        )


del TestConfigAdmin
