import uuid
from datetime import timedelta
from unittest import mock
from zoneinfo import ZoneInfo

import swapper
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.formats import get_format
from packaging.version import parse as parse_version
from rest_framework import VERSION as REST_FRAMEWORK_VERSION
from rest_framework import status

from openwisp_firmware_upgrader.api.serializers import (
    BatchUpgradeOperationListSerializer,
    BatchUpgradeOperationSerializer,
    BatchUpgradeRescheduleSerializer,
    BuildSerializer,
    CategorySerializer,
    DeviceFirmwareSerializer,
    DeviceUpgradeOperationSerializer,
    FirmwareImageSerializer,
    UpgradeOperationSerializer,
)
from openwisp_firmware_upgrader.tests.base import (
    FirmwareDownloadPermissionTestMixin,
    TestUpgraderMixin,
)
from openwisp_users.tests.test_api import TestDisabledOrgApiMixin
from openwisp_users.tests.utils import TestMultitenantAdminMixin
from openwisp_utils.tests import AssertNumQueriesSubTestMixin, capture_any_output

from ..swapper import load_model

BatchUpgradeOperation = load_model("BatchUpgradeOperation")
Build = load_model("Build")
Category = load_model("Category")
DeviceFirmware = load_model("DeviceFirmware")
Device = swapper.load_model("config", "Device")
FirmwareImage = load_model("FirmwareImage")
UpgradeOperation = load_model("UpgradeOperation")
Organization = swapper.load_model("openwisp_users", "Organization")
OrganizationUser = swapper.load_model("openwisp_users", "OrganizationUser")
Location = swapper.load_model("geo", "Location")
DeviceLocation = swapper.load_model("geo", "DeviceLocation")
DeviceConnection = swapper.load_model("connection", "DeviceConnection")

user_model = get_user_model()


class TestAPIUpgraderMixin(
    AssertNumQueriesSubTestMixin,
    TestMultitenantAdminMixin,
    TestDisabledOrgApiMixin,
    TestUpgraderMixin,
):
    def setUp(self):
        self.org = self._get_org()
        self.operator = self._create_operator(organizations=[self.org])
        self.administrator = self._create_administrator(organizations=[self.org])
        self._login()

    def _obtain_auth_token(self, username="administrator", password="tester"):
        params = {"username": username, "password": password}
        url = reverse("users:user_auth_token")
        r = self.client.post(url, params)
        self.assertEqual(r.status_code, 200)
        return r.data["token"]

    def _disabled_org_role_user(self, role, organization=None, **kwargs):
        # setUp() already creates an "administrator" user; reuse it instead of
        # hitting the username/email unique constraint in the upstream helper.
        if role == "org_admin" and organization is not None and not kwargs:
            OrganizationUser.objects.get_or_create(
                user=self.administrator,
                organization=organization,
                defaults={"is_admin": True},
            )
            return self.administrator
        return super()._disabled_org_role_user(
            role, organization=organization, **kwargs
        )

    def _login(self, username="administrator", password="tester"):
        token = self._obtain_auth_token(username, password)
        self.client = Client(HTTP_AUTHORIZATION="Bearer " + token)


class TestBuildViews(TestAPIUpgraderMixin, TestCase):
    def _serialize_build(self, build):
        serializer = BuildSerializer()
        return dict(serializer.to_representation(build))

    def test_build_unauthorized(self):
        build = self._create_build()
        org2 = self._create_org(name="org2", slug="org2")
        OrganizationUser.objects.create(user=self.operator, organization=org2)

        client = Client()
        url = reverse("upgrader:api_build_list")
        with self.subTest(url=url):
            with self.assertNumQueries(0):
                r = client.get(url)
            self.assertEqual(r.status_code, 401)

        url = reverse("upgrader:api_build_detail", args=[build.pk])
        with self.subTest(url=url):
            with self.assertNumQueries(0):
                r = client.get(url)
            self.assertEqual(r.status_code, 401)

    def test_build_list(self):
        self._create_build(organization=self.org)
        self._create_build(version="0.2", organization=self.org)
        serialized_list = [
            self._serialize_build(build)
            for build in Build.objects.all().order_by("-created")
        ]
        url = reverse("upgrader:api_build_list")
        with self.assertNumQueries(5):
            r = self.client.get(url)
        self.assertEqual(r.data["results"], serialized_list)

    def test_build_list_django_filters(self):
        category1 = self._create_category()
        category2 = self._create_category(name="New category")

        build1 = self._create_build(category=category1)
        build2 = self._create_build(version="0.2", category=category2)
        build3 = self._create_build(version="0.2.1", category=category2)
        url = reverse("upgrader:api_build_list")

        filter_params = dict(category=category1.pk)
        with self.assertNumQueries(6):
            r = self.client.get(url, filter_params)
        self.assertEqual(r.data["results"], [self._serialize_build(build1)])

        filter_params = dict(category=category2.pk)
        with self.assertNumQueries(6):
            r = self.client.get(url, filter_params)
        self.assertEqual(
            r.data["results"],
            [self._serialize_build(build3), self._serialize_build(build2)],
        )

        with self.subTest("test version filter"):
            with self.assertNumQueries(5):
                r = self.client.get(url, {"version": "0.2"})
            self.assertEqual(r.data["results"], [self._serialize_build(build2)])

            with self.assertNumQueries(5):
                r = self.client.get(url, {"version": "0.2.1"})
            self.assertEqual(r.data["results"], [self._serialize_build(build3)])

        with self.subTest("test os filter"):
            build1.os = "abcdefg"
            build1.save(update_fields=("os",))
            build2.os = "abcdefg-old"
            build2.save(update_fields=("os",))
            with self.assertNumQueries(5):
                r = self.client.get(url, {"os": build1.os})
            self.assertEqual(r.data["results"], [self._serialize_build(build1)])

        with self.subTest("test version, os, category should AND"):
            filter_params.update({"version": "0.2", "os": "abcdefg-old"})
            with self.assertNumQueries(6):
                r = self.client.get(url, filter_params)
            self.assertEqual(r.data["results"], [self._serialize_build(build2)])

    def test_build_list_filter_org(self):
        org2 = self._create_org(name="New org", slug="new-org")
        self._create_operator(
            organizations=[org2], username="operator2", email="operator2@test.com"
        )
        cat2 = self._create_category(name="New category", organization=org2)

        build = self._create_build(organization=self.org)
        build2 = self._create_build(version="0.2", category=cat2)

        url = reverse("upgrader:api_build_list")

        self._login("operator", "tester")
        serialized_list = [
            self._serialize_build(build),
        ]
        with self.assertNumQueries(5):
            r = self.client.get(url)
        self.assertEqual(r.data["results"], serialized_list)

        self._login("operator2", "tester")
        serialized_list = [
            self._serialize_build(build2),
        ]
        with self.assertNumQueries(5):
            r = self.client.get(url)
        self.assertEqual(r.data["results"], serialized_list)

    def test_build_list_filter_org_admin(self):
        org2 = self._create_org(name="New org", slug="new-org")
        cat2 = self._create_category(name="New category", organization=org2)
        self._create_operator(
            username="admin", email="admin@test.com", is_superuser=True
        )

        self._create_build(organization=self.org)
        build2 = self._create_build(version="0.2", category=cat2)

        url = reverse("upgrader:api_build_list")

        self._login("admin", "tester")
        serialized_list = [
            self._serialize_build(build)
            for build in Build.objects.all().order_by("-created")
        ]
        with self.assertNumQueries(3):
            r = self.client.get(url)
        self.assertEqual(r.data["results"], serialized_list)

        data_filter = {"organization": "new-org"}
        serialized_list = [
            self._serialize_build(build2),
        ]
        with self.assertNumQueries(3):
            r = self.client.get(url, data_filter)
        self.assertEqual(r.data["results"], serialized_list)

    def test_build_list_filter_html(self):
        self._create_build(organization=self.org)
        url = reverse("upgrader:api_build_list")
        r = self.client.get(url, HTTP_ACCEPT="text/html")
        # fails if django_filter is not in INSTALLED_APPS
        self.assertEqual(r.status_code, 200)

    def test_build_create(self):
        category = self._get_category()
        url = reverse("upgrader:api_build_list")
        data = {
            "category": category.pk,
            "version": "asd",
        }
        with self.assertNumQueries(9):
            r = self.client.post(url, data)
        self.assertEqual(Build.objects.count(), 1)
        build = Build.objects.first()
        serialized = self._serialize_build(build)
        self.assertEqual(r.data, serialized)

    def test_build_view(self):
        build = self._create_build()
        serialized = self._serialize_build(build)
        url = reverse("upgrader:api_build_detail", args=[build.pk])
        with self.assertNumQueries(4):
            r = self.client.get(url)
        self.assertEqual(r.data, serialized)

    def test_build_update(self):
        build = self._create_build()
        category = self._get_category()
        url = reverse("upgrader:api_build_detail", args=[build.pk])
        data = {
            "category": str(category.pk),
            "version": "20.04",
            "changelog": "PUT update",
        }
        with self.assertNumQueries(9):
            r = self.client.put(url, data, content_type="application/json")
        self.assertEqual(r.data["id"], str(build.pk))
        self.assertEqual(r.data["category"], build.category.pk)
        self.assertEqual(r.data["version"], "20.04")
        self.assertEqual(r.data["changelog"], "PUT update")

    def test_build_update_partial(self):
        build = self._create_build()
        url = reverse("upgrader:api_build_detail", args=[build.pk])
        data = dict(changelog="PATCH update")
        expected_queries = (
            7 if parse_version(REST_FRAMEWORK_VERSION) >= parse_version("3.15") else 8
        )
        with self.assertNumQueries(expected_queries):
            r = self.client.patch(url, data, content_type="application/json")
        self.assertEqual(r.data["id"], str(build.pk))
        self.assertEqual(r.data["category"], build.category.pk)
        self.assertEqual(r.data["version"], build.version)
        self.assertEqual(r.data["changelog"], "PATCH update")

    def test_build_delete(self):
        build = self._create_build()
        self.assertEqual(Build.objects.count(), 1)
        url = reverse("upgrader:api_build_detail", args=[build.pk])
        r = self.client.delete(url)
        self.assertEqual(r.status_code, 204)
        self.assertEqual(Build.objects.count(), 0)

    def test_shared_build(self):
        self._create_admin(username="admin", password="tester")
        category = self._get_category(organization=None)
        list_view_path = reverse("upgrader:api_build_list")

        with self.subTest("Test superuser can create shared build"):
            self._login(username="admin", password="tester")
            response = self.client.post(
                list_view_path, {"version": "1.0", "category": category.pk}
            )
            self.assertEqual(response.status_code, 201)
            self.assertEqual(Build.objects.count(), 1)
            build = Build.objects.first()
            self.assertEqual(build.category, category)

        build_details_path = reverse("upgrader:api_build_detail", args=[build.pk])

        with self.subTest("Test superuser can view shared build"):
            response = self.client.get(list_view_path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["results"], [self._serialize_build(build)])

        with self.subTest("Test superuser can update shared build"):
            response = self.client.patch(
                build_details_path,
                {"changelog": "Shared build"},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 200)
            build.refresh_from_db()
            self.assertEqual(build.changelog, "Shared build")

        self._logout()
        self._login()
        with self.subTest("Test org admin cannot create shared build"):
            response = self.client.post(
                list_view_path, {"version": "2.0", "category": category.pk}
            )
            self.assertEqual(response.status_code, 400)
            self.assertEqual(str(response.data["category"][0].code), "does_not_exist")

        with self.subTest("Test org admin can view shared builds"):
            response = self.client.get(list_view_path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["results"], [self._serialize_build(build)])

        with self.subTest("Test org admin cannot update shared build"):
            response = self.client.patch(
                build_details_path, {"changelog": "Changed by org admin"}
            )
            self.assertEqual(response.status_code, 403)

    def test_api_batch_upgrade(self):
        env = self._create_upgrade_env()
        build = env["build2"]
        self.assertEqual(BatchUpgradeOperation.objects.count(), 0)
        with self.subTest("Existing build"):
            url = reverse("upgrader:api_build_batch_upgrade", args=[build.pk])
            with self.assertNumQueries(15):
                r = self.client.post(url)
            self.assertEqual(BatchUpgradeOperation.objects.count(), 1)
            batch = BatchUpgradeOperation.objects.first()
            self.assertEqual(r.status_code, 201)
            self.assertEqual(r.data, {"batch": str(batch.pk)})

        with self.subTest("Non existing build"):
            url = reverse("upgrader:api_build_batch_upgrade", args=[uuid.uuid4()])
            with self.assertNumQueries(4):
                r = self.client.post(url)
            self.assertEqual(r.status_code, 404)

    def test_api_batch_upgrade_conflict(self):
        env = self._create_upgrade_env()
        url = reverse("upgrader:api_build_batch_upgrade", args=[env["build2"].pk])
        self.assertEqual(self.client.post(url).status_code, 201)
        batch = BatchUpgradeOperation.objects.get(build=env["build2"])
        r = self.client.post(url)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(
            r.data["error"],
            f"A conflicting mass upgrade already exists: operation {batch.pk} "
            "(status: idle, scheduled for immediate execution).",
        )

    def test_api_create_scheduled_batch(self):
        env = self._create_upgrade_env()
        due = (timezone.now() + timedelta(days=1)).replace(microsecond=0)
        url = reverse("upgrader:api_build_batch_upgrade", args=[env["build2"].pk])
        r = self.client.post(
            url, {"upgrade_all": True, "scheduled_at": due.isoformat()}
        )
        self.assertEqual(r.status_code, 201)
        batch = BatchUpgradeOperation.objects.get(pk=r.data["batch"])
        self.assertEqual(batch.status, "scheduled")
        self.assertTrue(batch.firmwareless)
        self.assertEqual(batch.scheduled_at, due)
        detail = reverse("upgrader:api_batchupgradeoperation_detail", args=[batch.pk])
        rd = self.client.get(detail)
        self.assertEqual(parse_datetime(rd.data["scheduled_at"]), due)

    def test_api_scheduled_at_past_returns_400(self):
        env = self._create_upgrade_env()
        past = timezone.now() - timedelta(hours=1)
        url = reverse("upgrader:api_build_batch_upgrade", args=[env["build2"].pk])
        r = self.client.post(
            url, {"upgrade_all": True, "scheduled_at": past.isoformat()}
        )
        self.assertEqual(r.status_code, 400)
        self.assertEqual(
            r.data["error"],
            "The scheduled time must be at least 10 minutes in the future.",
        )

    def test_api_create_naive_scheduled_at_returns_400(self):
        env = self._create_upgrade_env()
        due = (timezone.localtime() + timedelta(days=1)).replace(
            second=0, microsecond=0
        )
        url = reverse("upgrader:api_build_batch_upgrade", args=[env["build2"].pk])
        r = self.client.post(
            url,
            {"upgrade_all": True, "scheduled_at": due.strftime("%Y-%m-%dT%H:%M")},
        )
        self.assertEqual(r.status_code, 400)
        self.assertEqual(
            r.data["scheduled_at"],
            [
                "The scheduled time must include a timezone offset, e.g. '2026-08-25T09:00:00Z'."
            ],
        )

    def test_build_upgradeable(self):
        env = self._create_upgrade_env()
        self.assertEqual(BatchUpgradeOperation.objects.count(), 0)

        url = reverse("upgrader:api_build_batch_upgrade", args=[env["build2"].pk])
        with self.assertNumQueries(9):
            r = self.client.get(url)
        self.assertEqual(r.status_code, 200)
        device_fw_list = [
            str(device_fw.pk)
            for device_fw in DeviceFirmware.objects.all().order_by("-created")
        ]
        self.assertEqual(r.data, {"device_firmwares": device_fw_list, "devices": []})
        self.assertEqual(BatchUpgradeOperation.objects.count(), 0)

    def test_build_upgradeable_excludes_deactivated_devices(self):
        env = self._create_upgrade_env()
        env["d1"].deactivate()
        firmwareless_device = self._create_device(
            name="deactivated-firmwareless",
            organization=env["d1"].organization,
            model=env["image2a"].boards[0],
            mac_address="00:11:22:33:44:57",
        )
        self._create_config(device=firmwareless_device)
        firmwareless_device.deactivate()
        active_firmwareless_device = self._create_device(
            name="active-firmwareless",
            organization=env["d1"].organization,
            model=env["image2a"].boards[0],
            mac_address="00:11:22:33:44:58",
        )
        self._create_config(device=active_firmwareless_device)
        url = reverse("upgrader:api_build_batch_upgrade", args=[env["build2"].pk])
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn(str(env["device_fw1"].pk), r.data["device_firmwares"])
        self.assertIn(str(env["device_fw2"].pk), r.data["device_firmwares"])
        self.assertNotIn(str(firmwareless_device.pk), r.data["devices"])
        self.assertIn(str(active_firmwareless_device.pk), r.data["devices"])

    def test_build_batch_upgrade_disabled_organization(self):
        env = self._create_upgrade_env()
        org = env["category"].organization
        org.is_active = False
        org.save(update_fields=["is_active"])
        url = reverse("upgrader:api_build_batch_upgrade", args=[env["build2"].pk])

        with self.subTest("Test org manager cannot mass upgrade disabled organization"):
            r = self.client.post(url)
            self.assertEqual(r.status_code, 403)

        with self.subTest("Test superuser cannot mass upgrade disabled organization"):
            superuser = self._create_operator(
                username="superuser", email="superuser@test.com", is_superuser=True
            )
            self._login(username=superuser.username)
            r = self.client.post(url)
            self.assertEqual(r.status_code, 403)
            self.assertIn(
                "This object belongs to a disabled organization:"
                " it can be viewed or deleted, but not modified.",
                r.data["detail"],
            )

        self.assertEqual(BatchUpgradeOperation.objects.count(), 0)

    def test_api_shared_build_batch_upgrade(self):
        shared_image = self._create_firmware_image(organization=None)
        org1_device = self._create_device_with_connection(
            organization=self._create_org(name="org1"),
            model=shared_image.boards[0],
        )
        org2_device = self._create_device_with_connection(
            organization=self._create_org(name="org2"),
            model=shared_image.boards[0],
        )
        shared_build = shared_image.build
        self.assertEqual(BatchUpgradeOperation.objects.count(), 0)
        path = reverse("upgrader:api_build_batch_upgrade", args=[shared_build.pk])

        self._login(username=self.administrator.username)
        with self.subTest("Test org admin check upgradeable devices for shared build"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                response.data,
                {
                    "device_firmwares": [],
                    "devices": [
                        str(org2_device.pk),
                        str(org1_device.pk),
                    ],
                },
            )

        with self.subTest("Test org admin cannot mass upgrade shared build"):
            response = self.client.post(path)
            self.assertEqual(response.status_code, 403)
            self.assertEqual(BatchUpgradeOperation.objects.count(), 0)
            self.assertEqual(UpgradeOperation.objects.count(), 0)

        self._logout()
        admin = self._create_admin()
        self._login(username=admin.username)
        with self.subTest("Test org admin check upgradeable devices for shared build"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                response.data,
                {
                    "device_firmwares": [],
                    "devices": [
                        str(org2_device.pk),
                        str(org1_device.pk),
                    ],
                },
            )

        with self.subTest(
            "Test superuser cannot mass upgrade shared build without upgrade_all"
        ):
            response = self.client.post(path)
            self.assertEqual(response.status_code, 400)
            self.assertIn("No devices found", response.data["error"])

        with self.subTest(
            "Test superuser can mass upgrade shared build with upgrade_all"
        ):
            with self.assertNumQueries(15):
                response = self.client.post(path, {"upgrade_all": True})
            self.assertEqual(response.status_code, 201)
            batch = BatchUpgradeOperation.objects.first()
            self.assertEqual(response.data, {"batch": str(batch.pk)})

    def test_build_upgradeable_404(self):
        url = reverse("upgrader:api_build_batch_upgrade", args=[uuid.uuid4()])
        with self.assertNumQueries(4):
            r = self.client.get(url)
        self.assertEqual(r.status_code, 404)
        self.assertEqual(BatchUpgradeOperation.objects.count(), 0)

    def test_api_batch_upgrade_with_group(self):
        """Test batch upgrade API with group filtering."""
        env = self._create_upgrade_env()
        build = env["build2"]
        org = build.category.organization
        group1 = self._create_device_group(name="Group 1", organization=org)
        group2 = self._create_device_group(name="Group 2", organization=org)
        env["d1"].group = group1
        env["d1"].save()
        env["d2"].group = group2
        env["d2"].save()
        image2a = env["image2a"]
        device3 = self._create_device(
            name="Device3",
            organization=org,
            group=group1,
            model=image2a.boards[0],
            mac_address="00:11:22:33:66:03",
        )
        self._create_config(device=device3)
        credentials = self._get_credentials(organization=None, auto_add=True)
        self._create_device_connection(device=device3, credentials=credentials)
        url = reverse("upgrader:api_build_batch_upgrade", args=[build.pk])
        with self.subTest("Test POST with group filter"):
            r = self.client.post(url, {"upgrade_all": "true", "group": group1.pk})
            self.assertEqual(r.status_code, 201)
            batch = BatchUpgradeOperation.objects.first()
            self.assertIsNotNone(batch)
            self.assertEqual(batch.group, group1)
            with mock.patch(
                "openwisp_firmware_upgrader.tasks.batch_upgrade_operation.delay"
            ):
                batch.upgrade(firmwareless=True)
            upgrade_ops = batch.upgradeoperation_set.all()
            upgraded_device_names = [op.device.name for op in upgrade_ops]
            self.assertEqual(len(upgraded_device_names), 2)
            self.assertIn("device1", upgraded_device_names)  # env["d1"] name
            self.assertIn("Device3", upgraded_device_names)
            self.assertNotIn("device2", upgraded_device_names)

        BatchUpgradeOperation.objects.all().delete()
        UpgradeOperation.objects.all().delete()
        with self.subTest("Test POST with invalid group"):
            r = self.client.post(
                url,
                {
                    "upgrade_all": "true",
                    "group": "00000000-0000-0000-0000-000000000000",
                },
            )
            self.assertEqual(r.status_code, 400)
            self.assertEqual(BatchUpgradeOperation.objects.count(), 0)

        BatchUpgradeOperation.objects.all().delete()
        UpgradeOperation.objects.all().delete()
        with self.subTest("Test GET with group filter"):
            r = self.client.get(url, {"group": group1.pk})
            self.assertEqual(r.status_code, 200)
            device_ids = r.data["devices"]
            device_fw_ids = r.data["device_firmwares"]
            self.assertTrue(len(device_ids) > 0 or len(device_fw_ids) > 0)
            if device_fw_ids:
                device_fws = DeviceFirmware.objects.filter(pk__in=device_fw_ids)
                device_fw_names = [df.device.name for df in device_fws]
                self.assertIn("device1", device_fw_names)
            if device_ids:
                devices = Device.objects.filter(pk__in=device_ids)
                device_names = [d.name for d in devices]
                self.assertIn("Device3", device_names)

        with self.subTest("Test GET without group filter"):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200)
            device_ids = r.data["devices"]
            device_fw_ids = r.data["device_firmwares"]
            self.assertTrue(len(device_ids) > 0 or len(device_fw_ids) > 0)
            if device_fw_ids:
                device_fws = DeviceFirmware.objects.filter(pk__in=device_fw_ids)
                device_fw_names = [df.device.name for df in device_fws]
                self.assertIn("device1", device_fw_names)
                self.assertIn("device2", device_fw_names)
            if device_ids:
                devices = Device.objects.filter(pk__in=device_ids)
                device_names = [d.name for d in devices]
                self.assertIn("Device3", device_names)

    def test_api_batch_upgrade_location(self):
        """Test batch upgrade API with location filtering."""
        env = self._create_upgrade_env()
        build = env["build2"]
        org = self.org
        # Create location
        location = Location.objects.create(
            name="Test Location", address="123 Test St", organization=org
        )
        # Create device with location
        device_with_location = self._create_device(
            name="DeviceWithLocation",
            organization=org,
            model=env["image2a"].boards[0],
            mac_address="00:11:22:33:77:01",
        )
        DeviceLocation.objects.create(
            content_object=device_with_location, location=location
        )
        self._create_config(device=device_with_location)
        credentials = self._get_credentials(organization=org)
        if not DeviceConnection.objects.filter(
            device=device_with_location, credentials=credentials
        ).exists():
            self._create_device_connection(
                device=device_with_location, credentials=credentials
            )
        # Create device firmware
        with mock.patch(
            "openwisp_firmware_upgrader.base.models.AbstractDeviceFirmware.create_upgrade_operation"
        ):
            DeviceFirmware.objects.create(
                device=device_with_location, image=env["image1a"], installed=True
            )
        url = reverse("upgrader:api_build_batch_upgrade", args=[build.pk])
        with self.subTest("Test POST with location filter"):
            r = self.client.post(url, {"upgrade_all": "true", "location": location.pk})
            self.assertEqual(r.status_code, 201)

            batch = BatchUpgradeOperation.objects.first()
            self.assertIsNotNone(batch)
            self.assertEqual(batch.location, location)

        BatchUpgradeOperation.objects.all().delete()
        UpgradeOperation.objects.all().delete()
        with self.subTest("Test GET with location filter"):
            r = self.client.get(url, {"location": location.pk})
            self.assertEqual(r.status_code, 200)

            device_fw_ids = r.data["device_firmwares"]

            # Check that only devices at the location are returned
            if device_fw_ids:
                device_fws = DeviceFirmware.objects.filter(pk__in=device_fw_ids)
                device_fw_names = [df.device.name for df in device_fws]
                self.assertIn("DeviceWithLocation", device_fw_names)

    def test_api_batch_upgrade_location_and_group(self):
        """Test batch upgrade API with both location and group filtering."""
        env = self._create_upgrade_env()
        build = env["build2"]
        org = self.org
        # Create location and group
        location = Location.objects.create(
            name="Test Location", address="123 Test St", organization=org
        )
        group = self._create_device_group(name="Test Group", organization=org)
        # Create device with both location and group
        device_both = self._create_device(
            name="DeviceBothLocationGroup",
            organization=org,
            group=group,
            model=env["image2a"].boards[0],
            mac_address="00:11:22:33:77:02",
        )
        DeviceLocation.objects.create(content_object=device_both, location=location)
        self._create_config(device=device_both)
        credentials = self._get_credentials(organization=org)
        if not DeviceConnection.objects.filter(
            device=device_both, credentials=credentials
        ).exists():
            self._create_device_connection(device=device_both, credentials=credentials)

        url = reverse("upgrader:api_build_batch_upgrade", args=[build.pk])
        with self.subTest("Test POST with both location and group filters"):
            r = self.client.post(
                url, {"upgrade_all": "true", "location": location.pk, "group": group.pk}
            )
            self.assertEqual(r.status_code, 201)

            batch = BatchUpgradeOperation.objects.first()
            self.assertIsNotNone(batch)
            self.assertEqual(batch.location, location)
            self.assertEqual(batch.group, group)

        BatchUpgradeOperation.objects.all().delete()
        with self.subTest("Test GET with both location and group filters"):
            r = self.client.get(url, {"location": location.pk, "group": group.pk})
            self.assertEqual(r.status_code, 200)

    def test_api_batch_upgrade_invalid_location(self):
        """Test batch upgrade API with invalid location ID."""
        env = self._create_upgrade_env()
        build = env["build2"]
        url = reverse("upgrader:api_build_batch_upgrade", args=[build.pk])
        with self.subTest("Test POST with invalid location"):
            r = self.client.post(
                url,
                {
                    "upgrade_all": "true",
                    "location": "00000000-0000-0000-0000-000000000000",
                },  # Non-existent location UUID
            )
            self.assertEqual(r.status_code, 400)
            self.assertEqual(BatchUpgradeOperation.objects.count(), 0)

        BatchUpgradeOperation.objects.all().delete()
        with self.subTest("Test GET with invalid location"):
            r = self.client.get(
                url, {"location": "00000000-0000-0000-0000-000000000000"}
            )
            self.assertEqual(r.status_code, 400)

    def test_api_batch_upgrade_no_devices_with_filters(self):
        """Test API error handling when filters don't match any devices."""
        env = self._create_upgrade_env()
        build = env["build2"]
        org = self.org
        # Create location and group but no devices matching them
        location = Location.objects.create(
            name="Empty Location", address="456 Empty St", organization=org
        )
        group = self._create_device_group(name="Empty Group", organization=org)
        url = reverse("upgrader:api_build_batch_upgrade", args=[build.pk])
        with self.subTest("Test POST with filters matching no devices"):
            r = self.client.post(
                url, {"upgrade_all": "true", "location": location.pk, "group": group.pk}
            )
            # Should return 400 Bad Request
            self.assertEqual(r.status_code, 400)
            self.assertIn("No devices found matching", str(r.data["error"]))

            # No batch should be created
            self.assertEqual(BatchUpgradeOperation.objects.count(), 0)

        with self.subTest("Test GET dry run with filters matching no devices"):
            r = self.client.get(url, {"location": location.pk, "group": group.pk})
            self.assertEqual(r.status_code, 200)

            # Should return empty results
            self.assertEqual(len(r.data["device_firmwares"]), 0)
            self.assertEqual(len(r.data["devices"]), 0)

    def test_batch_upgrade_persistence(self):
        env = self._create_upgrade_env()
        url = reverse("upgrader:api_build_batch_upgrade", args=[env["build2"].pk])

        with self.subTest("is_persistent defaults to True when omitted"):
            r = self.client.post(url)
            self.assertEqual(r.status_code, 201)
            batch = BatchUpgradeOperation.objects.get(pk=r.data["batch"])
            self.assertTrue(batch.is_persistent)

        with self.subTest("is_persistent=False is honored"):
            BatchUpgradeOperation.objects.all().delete()
            r = self.client.post(url, {"is_persistent": False})
            self.assertEqual(r.status_code, 201)
            batch = BatchUpgradeOperation.objects.get(pk=r.data["batch"])
            self.assertFalse(batch.is_persistent)

        with self.subTest("is_persistent=True is honored explicitly"):
            BatchUpgradeOperation.objects.all().delete()
            r = self.client.post(url, {"is_persistent": True})
            self.assertEqual(r.status_code, 201)
            batch = BatchUpgradeOperation.objects.get(pk=r.data["batch"])
            self.assertTrue(batch.is_persistent)

    def test_api_batch_upgrade_requires_batch_add_permission(self):
        environment = self._create_upgrade_env()
        build = environment["build2"]
        url = reverse("upgrader:api_build_batch_upgrade", args=[build.pk])

        with self.subTest("Anonymous users cannot create a batch"):
            response = Client().post(url)
            self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
            self.assertEqual(BatchUpgradeOperation.objects.count(), 0)

        # Custom roles must separate batch creation from Build management;
        # the default Administrator group grants both.
        self.operator.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label=build._meta.app_label,
                codename__in=("add_build", "change_build"),
            )
        )
        self._login(username=self.operator.username)

        with self.subTest("Build permissions do not authorize batch creation"):
            response = self.client.get(url)
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            response = self.client.post(url)
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(BatchUpgradeOperation.objects.count(), 0)
            self.assertEqual(UpgradeOperation.objects.count(), 0)

        self.operator.user_permissions.clear()
        self.operator.user_permissions.add(
            Permission.objects.get(
                content_type__app_label=BatchUpgradeOperation._meta.app_label,
                codename=f"add_{BatchUpgradeOperation._meta.model_name}",
            )
        )
        self._login(username=self.operator.username)

        with self.subTest("Batch creation does not require Build management"):
            response = self.client.post(url)
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            batch = BatchUpgradeOperation.objects.get(pk=response.data["batch"])
            self.assertEqual(batch.build, build)
            self.assertEqual(batch.initiated_by, self.operator)

        unmanaged_org = self._create_org(name="Unmanaged", slug="unmanaged")
        unmanaged_build = self._create_build(organization=unmanaged_org)

        with self.subTest("Batch permission does not grant cross-organization access"):
            response = self.client.post(
                reverse("upgrader:api_build_batch_upgrade", args=[unmanaged_build.pk])
            )
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
            self.assertEqual(BatchUpgradeOperation.objects.count(), 1)
            self.assertEqual(UpgradeOperation.objects.count(), 0)


class TestBuildViewsTransaction(TestAPIUpgraderMixin, TransactionTestCase):
    def setUp(self):
        self._ensure_default_group_permissions()
        super().setUp()

    def test_build_disabled_organization_crud(self):
        org = self._get_org()
        category = self._create_category(organization=org)
        build = self._create_build(category=category, version="1.0")
        org.is_active = False
        org.save(update_fields=["is_active"])
        self._test_disabled_org_api_crud(
            build,
            detail_url=reverse("upgrader:api_build_detail", args=[build.pk]),
            list_url=reverse("upgrader:api_build_list"),
            create_payload={"category": category.pk, "version": "2.0"},
            update_payload={"changelog": "changed"},
            unchanged_field="version",
            organization=org,
            # Build has no "organization" field: the disabled org is reached
            # through "category", which _filter_related_field filters out
            # without customizing the DRF "does_not_exist" error message.
            superuser_expected={
                "create": {
                    "status": 400,
                    "error_field": "category",
                    "error_contains": "does not exist",
                }
            },
        )


class TestCategoryViews(TestAPIUpgraderMixin, TestCase):
    def _serialize_category(self, category):
        serializer = CategorySerializer()
        return dict(serializer.to_representation(category))

    def test_category_unauthorized(self):
        category = self._create_category()
        org2 = self._create_org(name="org2", slug="org2")
        self.tearDown()
        self.operator.openwisp_users_organization.all().delete()
        OrganizationUser.objects.create(
            user=self.administrator, organization=org2, is_admin=True
        )
        url = reverse("upgrader:api_category_detail", args=[category.pk])
        with self.assertNumQueries(4):
            r = self.client.get(url)
        self.assertEqual(r.status_code, 404)
        client = Client()
        url = reverse("upgrader:api_category_list")
        with self.assertNumQueries(0):
            r = client.get(url)
        self.assertEqual(r.status_code, 401)
        url = reverse("upgrader:api_category_detail", args=[category.pk])
        with self.assertNumQueries(0):
            r = client.get(url)
        self.assertEqual(r.status_code, 401)

    def test_shared_category(self):
        self._create_admin(username="admin", password="tester")
        list_view_path = reverse("upgrader:api_category_list")

        with self.subTest("Test superuser can create shared category"):
            self._login(username="admin", password="tester")
            response = self.client.post(
                list_view_path, {"name": "Shared", "organization": ""}
            )
            self.assertEqual(response.status_code, 201)
            self.assertEqual(Category.objects.count(), 1)
            category = Category.objects.first()
            self.assertEqual(category.organization, None)

        category_details_path = reverse(
            "upgrader:api_category_detail", args=[category.pk]
        )
        with self.subTest("Test superuser can view shared category"):
            response = self.client.get(list_view_path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                response.data["results"], [self._serialize_category(category)]
            )

        with self.subTest("Test superuser can update shared object"):
            response = self.client.patch(
                category_details_path,
                {"description": "Shared category"},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 200)
            category.refresh_from_db()
            self.assertEqual(category.description, "Shared category")

        self._logout()
        self._login()
        with self.subTest("Test org admin cannot create shared category"):
            response = self.client.post(
                list_view_path, {"name": "Shared 2", "organization": ""}
            )
            self.assertEqual(response.status_code, 400)

        with self.subTest("Test org admin can view shared categories"):
            response = self.client.get(list_view_path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                response.data["results"], [self._serialize_category(category)]
            )

        with self.subTest("Test org admin cannot update shared category"):
            response = self.client.patch(
                category_details_path, {"description": "Changed by org admin"}
            )
            self.assertEqual(response.status_code, 403)

        with self.subTest("Organization is required on creation"):
            response = self.client.post(list_view_path, {"name": "New category"})
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.data["organization"][0].code, "required")
            self.assertEqual(Category.objects.count(), 1)

        with self.subTest("Organization is required on full update"):
            owned_category = self._create_category(name="Owned category")
            url = reverse("upgrader:api_category_detail", args=[owned_category.pk])
            response = self.client.put(
                url, {"name": "Updated category"}, content_type="application/json"
            )
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.data["organization"][0].code, "required")
            self.assertEqual(
                Category.objects.get(pk=owned_category.pk).organization_id,
                owned_category.organization_id,
            )

        with self.subTest("Organization cannot be cleared on partial update"):
            self._login()
            owned_category = self._create_category(name="Another owned category")
            organization_id = owned_category.organization_id
            url = reverse("upgrader:api_category_detail", args=[owned_category.pk])
            response = self.client.patch(
                url, {"organization": None}, content_type="application/json"
            )
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.data["organization"][0].code, "null")
            owned_category.refresh_from_db()
            self.assertEqual(owned_category.organization_id, organization_id)

    def test_category_list(self):
        self._create_category()
        self._create_category(name="New category")
        serialized_list = [
            self._serialize_category(category)
            for category in Category.objects.all().order_by("-name")
        ]
        url = reverse("upgrader:api_category_list")
        with self.assertNumQueries(5):
            r = self.client.get(url)
        self.assertEqual(r.data["results"], serialized_list)

    def test_category_list_filter_org(self):
        org2 = self._create_org(name="New org", slug="new-org")
        self._create_administrator(
            organizations=[org2],
            username="administrator2",
            email="administrator2@test.com",
        )
        category = self._create_category()
        category2 = self._create_category(name="New category", organization=org2)
        url = reverse("upgrader:api_category_list")
        self._login("administrator", "tester")
        serialized_list = [
            self._serialize_category(category),
        ]
        with self.assertNumQueries(5):
            r = self.client.get(url)
        self.assertEqual(r.data["results"], serialized_list)
        self._login("administrator2", "tester")
        serialized_list = [
            self._serialize_category(category2),
        ]
        with self.assertNumQueries(5):
            r = self.client.get(url)
        self.assertEqual(r.data["results"], serialized_list)

    def test_category_list_filter_org_admin(self):
        org2 = self._create_org(name="New org", slug="new-org")
        self._create_operator(
            username="admin", email="admin@test.com", is_superuser=True
        )
        self._create_category()
        category2 = self._create_category(name="New category", organization=org2)
        url = reverse("upgrader:api_category_list")
        self._login("admin", "tester")
        serialized_list = [
            self._serialize_category(category)
            for category in Category.objects.all().order_by("-name")
        ]
        with self.assertNumQueries(3):
            r = self.client.get(url)
        self.assertEqual(r.data["results"], serialized_list)
        data_filter = {"organization": "new-org"}
        serialized_list = [
            self._serialize_category(category2),
        ]
        with self.assertNumQueries(3):
            r = self.client.get(url, data_filter)
        self.assertEqual(r.data["results"], serialized_list)

    def test_category_create(self):
        url = reverse("upgrader:api_category_list")
        data = {
            "name": "Dummy category",
            "organization": self.org.pk,
        }
        with self.assertNumQueries(9):
            r = self.client.post(url, data)
        self.assertEqual(Category.objects.count(), 1)
        category = Category.objects.first()
        serialized = self._serialize_category(category)
        self.assertEqual(r.data, serialized)

    def test_category_view(self):
        category = self._get_category()
        serialized = self._serialize_category(category)
        url = reverse("upgrader:api_category_detail", args=[category.pk])
        with self.assertNumQueries(4):
            r = self.client.get(url)
        self.assertEqual(r.data, serialized)

    def test_category_update(self):
        category = self._get_category()
        url = reverse("upgrader:api_category_detail", args=[category.pk])
        data = {
            "name": "New name",
            "organization": category.organization.pk,
        }
        with self.assertNumQueries(9):
            r = self.client.put(url, data, content_type="application/json")
        self.assertEqual(r.data["id"], str(category.pk))
        self.assertEqual(r.data["name"], "New name")
        self.assertEqual(r.data["organization"], category.organization.pk)

    def test_category_update_partial(self):
        category = self._get_category()
        url = reverse("upgrader:api_category_detail", args=[category.pk])
        data = dict(name="New name")
        with self.assertNumQueries(8):
            r = self.client.patch(url, data, content_type="application/json")
        self.assertEqual(r.data["id"], str(category.pk))
        self.assertEqual(r.data["name"], "New name")
        self.assertEqual(r.data["organization"], category.organization.pk)

    def test_category_delete(self):
        category = self._get_category()
        self.assertEqual(Category.objects.count(), 1)
        url = reverse("upgrader:api_category_detail", args=[category.pk])
        r = self.client.delete(url)
        self.assertEqual(r.status_code, 204)
        self.assertEqual(Category.objects.count(), 0)

    def test_category_update_cannot_share_owned_build(self):
        category = self._create_category()
        build = self._create_build(category=category)
        other_org = self._create_org(name="Other", slug="other")
        self._create_administrator(
            organizations=[other_org], username="other", email="other@example.com"
        )
        build_url = reverse("upgrader:api_build_detail", args=[build.pk])
        self._login("other")
        self.assertEqual(self.client.get(build_url).status_code, 404)
        self._login()
        category_url = reverse("upgrader:api_category_detail", args=[category.pk])
        response = self.client.put(
            category_url, {"name": "Renamed"}, content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)
        category.refresh_from_db()
        self.assertEqual(category.organization_id, self.org.pk)
        self._login("other")
        self.assertEqual(self.client.get(build_url).status_code, 404)


class TestCategoryViewsTransaction(TestAPIUpgraderMixin, TransactionTestCase):
    def setUp(self):
        self._ensure_default_group_permissions()
        super().setUp()

    def test_category_disabled_organization_crud(self):
        org = self._get_org()
        category = self._create_category(organization=org)
        org.is_active = False
        org.save(update_fields=["is_active"])
        self._test_disabled_org_api_crud(
            category,
            detail_url=reverse("upgrader:api_category_detail", args=[category.pk]),
            list_url=reverse("upgrader:api_category_list"),
            create_payload={"name": "new-category", "organization": org.pk},
            update_payload={"name": "changed"},
            unchanged_field="name",
            organization=org,
        )


class TestBatchUpgradeOperationViews(TestAPIUpgraderMixin, TestCase):
    def _serialize_upgrade_env(self, upgrade_env, action="list"):
        serializer = {
            "list": BatchUpgradeOperationListSerializer,
            "detail": BatchUpgradeOperationSerializer,
        }[action]()
        return dict(serializer.to_representation(upgrade_env))

    def test_batchupgradeoperation_unauthorized(self):
        env = self._create_upgrade_env()
        env["build2"].batch_upgrade(firmwareless=False)
        org2 = self._create_org(name="org2", slug="org2")
        self.tearDown()
        self.administrator.openwisp_users_organization.all().delete()
        OrganizationUser.objects.create(
            user=self.administrator, organization=org2, is_admin=True
        )
        url = reverse(
            "upgrader:api_batchupgradeoperation_detail", args=[env["build2"].pk]
        )
        with self.assertNumQueries(4):
            r = self.client.get(url)
        self.assertEqual(r.status_code, 404)

        client = Client()
        url = reverse("upgrader:api_batchupgradeoperation_list")
        with self.assertNumQueries(0):
            r = client.get(url)
        self.assertEqual(r.status_code, 401)
        url = reverse(
            "upgrader:api_batchupgradeoperation_detail", args=[env["build2"].pk]
        )
        with self.assertNumQueries(0):
            r = client.get(url)
        self.assertEqual(r.status_code, 401)

    def test_batchupgradeoperation_list(self):
        env = self._create_upgrade_env()
        env["build2"].batch_upgrade(firmwareless=False, is_persistent=False)
        operation = BatchUpgradeOperation.objects.get(build=env["build2"])
        serialized_list = [self._serialize_upgrade_env(operation)]
        url = reverse("upgrader:api_batchupgradeoperation_list")
        with self.assertNumQueries(5):
            r = self.client.get(url)
        self.assertEqual(r.data["results"], serialized_list)
        self.assertEqual(r.data["count"], 1)
        self.assertEqual(r.data["results"][0]["is_persistent"], False)

    def test_reschedule_scheduled_batch(self):
        env = self._create_upgrade_env()
        batch = self._create_scheduled_batch(env["build2"])
        new_due = (timezone.now() + timedelta(days=2)).replace(microsecond=0)
        url = reverse("upgrader:api_batchupgradeoperation_reschedule", args=[batch.pk])
        with self.assertNumQueries(15):
            r = self.client.post(url, {"scheduled_at": new_due.isoformat()})
        self.assertEqual(r.status_code, 200)
        batch.refresh_from_db()
        self.assertEqual(batch.scheduled_at, new_due)

    @override_settings(TIME_ZONE="Asia/Kolkata")
    def test_reschedule_browser_timezone(self):
        env = self._create_upgrade_env()
        batch = self._create_scheduled_batch(env["build2"])
        browser_tz = ZoneInfo("America/New_York")
        new_due = (timezone.now().astimezone(browser_tz) + timedelta(days=2)).replace(
            second=0, microsecond=0
        )
        date_format = get_format("DATE_INPUT_FORMATS")[0]
        url = reverse("upgrader:api_batchupgradeoperation_reschedule", args=[batch.pk])
        data = {
            "scheduled_at_0": new_due.strftime(date_format),
            "scheduled_at_1": new_due.strftime("%H:%M"),
            "scheduled_at_tz": "America/New_York",
        }
        serializer = BatchUpgradeRescheduleSerializer(data=data, partial=True)
        self.assertEqual(serializer.is_valid(), True, serializer.errors)
        self.assertEqual(serializer.validated_data.get("scheduled_at"), new_due)
        self.assertEqual(data["scheduled_at_tz"], "America/New_York")
        r = self.client.post(url, data)
        self.assertEqual(r.status_code, 200)
        batch.refresh_from_db()
        self.assertEqual(batch.scheduled_at, new_due)

    def test_reschedule_invalid_browser_timezone(self):
        batch = self._create_scheduled_batch()
        original_time = batch.scheduled_at
        data = {
            "scheduled_at_0": original_time.strftime(
                get_format("DATE_INPUT_FORMATS")[0]
            ),
            "scheduled_at_1": original_time.strftime("%H:%M"),
            "scheduled_at_tz": "Not/AZone",
        }
        serializer = BatchUpgradeRescheduleSerializer(data=data, partial=True)
        self.assertEqual(serializer.is_valid(), False)
        self.assertEqual(serializer.errors, {"error": "Invalid timezone."})
        url = reverse("upgrader:api_batchupgradeoperation_reschedule", args=[batch.pk])
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {"error": "Invalid timezone."})
        batch.refresh_from_db()
        self.assertEqual(batch.scheduled_at, original_time)

    @override_settings(TIME_ZONE="Asia/Kolkata")
    def test_reschedule_naive_scheduled_at_returns_400(self):
        env = self._create_upgrade_env()
        batch = self._create_scheduled_batch(env["build2"])
        original = batch.scheduled_at
        due = (timezone.localtime() + timedelta(days=2)).replace(
            second=0, microsecond=0
        )
        url = reverse("upgrader:api_batchupgradeoperation_reschedule", args=[batch.pk])
        r = self.client.post(url, {"scheduled_at": due.strftime("%Y-%m-%dT%H:%M")})
        self.assertEqual(r.status_code, 400)
        self.assertIn("timezone", str(r.data).lower())
        batch.refresh_from_db()
        self.assertEqual(batch.scheduled_at, original)

    def test_reschedule_updates_editable_fields(self):
        env = self._create_upgrade_env()
        batch = self._create_scheduled_batch(env["build2"], is_persistent=True)
        group = self._create_device_group(organization=self.org)
        url = reverse("upgrader:api_batchupgradeoperation_reschedule", args=[batch.pk])
        r = self.client.post(
            url, {"is_persistent": False, "upgrade_all": True, "group": group.pk}
        )
        self.assertEqual(r.status_code, 200)
        batch.refresh_from_db()
        self.assertFalse(batch.is_persistent)
        self.assertTrue(batch.firmwareless)
        self.assertEqual(batch.group_id, group.pk)

    def test_reschedule_group_wrong_org_returns_400(self):
        env = self._create_upgrade_env()
        batch = self._create_scheduled_batch(env["build2"])
        org2 = self._create_org(name="org2", slug="org2")
        group = self._create_device_group(name="Other Group", organization=org2)
        url = reverse("upgrader:api_batchupgradeoperation_reschedule", args=[batch.pk])
        r = self.client.post(url, {"group": group.pk})
        self.assertEqual(r.status_code, 400)
        batch.refresh_from_db()
        self.assertIsNone(batch.group_id)

    def test_reschedule_past_returns_400(self):
        env = self._create_upgrade_env()
        batch = self._create_scheduled_batch(env["build2"])
        past = (timezone.now() - timedelta(hours=1)).isoformat()
        url = reverse("upgrader:api_batchupgradeoperation_reschedule", args=[batch.pk])
        r = self.client.post(url, {"scheduled_at": past})
        self.assertEqual(r.status_code, 400)

    def test_reschedule_null_scheduled_at_returns_400(self):
        env = self._create_upgrade_env()
        batch = self._create_scheduled_batch(env["build2"])
        url = reverse("upgrader:api_batchupgradeoperation_reschedule", args=[batch.pk])
        r = self.client.post(
            url, data='{"scheduled_at": null}', content_type="application/json"
        )
        self.assertEqual(r.status_code, 400)
        batch.refresh_from_db()
        self.assertEqual(batch.status, "scheduled")
        self.assertIsNotNone(batch.scheduled_at)

    def test_reschedule_after_launch_returns_409(self):
        env = self._create_upgrade_env()
        batch = BatchUpgradeOperation.objects.create(
            build=env["build2"], status="in-progress"
        )
        due = (timezone.now() + timedelta(days=1)).isoformat()
        url = reverse("upgrader:api_batchupgradeoperation_reschedule", args=[batch.pk])
        r = self.client.post(url, {"scheduled_at": due})
        self.assertEqual(r.status_code, 409)
        self.assertIn("in-progress", r.data["error"])

    @capture_any_output()
    def test_reschedule_unexpected_error_returns_500(
        self, captured_stdout, captured_stderr
    ):
        env = self._create_upgrade_env()
        batch = self._create_scheduled_batch(env["build2"])
        due = (timezone.now() + timedelta(days=2)).isoformat()
        url = reverse("upgrader:api_batchupgradeoperation_reschedule", args=[batch.pk])
        with mock.patch.object(
            BatchUpgradeOperation, "reschedule", side_effect=Exception("boom")
        ):
            r = self.client.post(url, {"scheduled_at": due})
        self.assertEqual(r.status_code, 500)
        self.assertIn("Failed to reschedule mass upgrade", captured_stderr.getvalue())

    def test_cancel_scheduled_batch(self):
        env = self._create_upgrade_env()
        batch = self._create_scheduled_batch(env["build2"])
        url = reverse("upgrader:api_batchupgradeoperation_cancel", args=[batch.pk])
        with self.assertNumQueries(8):
            r = self.client.post(url)
        self.assertEqual(r.status_code, 200)
        batch.refresh_from_db()
        self.assertEqual(batch.status, "cancelled")

    def test_cancel_terminal_returns_409(self):
        env = self._create_upgrade_env()
        batch = BatchUpgradeOperation.objects.create(
            build=env["build2"], status="success"
        )
        url = reverse("upgrader:api_batchupgradeoperation_cancel", args=[batch.pk])
        r = self.client.post(url)
        self.assertEqual(r.status_code, 409)

    def test_cancel_in_progress_cancels_children(self):
        env = self._create_upgrade_env()
        batch = BatchUpgradeOperation.objects.create(
            build=env["build2"], status="in-progress"
        )
        op = UpgradeOperation.objects.create(
            device=env["d1"],
            image=env["image1a"],
            status="pending",
            batch=batch,
            progress=0,
        )
        url = reverse("upgrader:api_batchupgradeoperation_cancel", args=[batch.pk])
        r = self.client.post(url)
        self.assertEqual(r.status_code, 200)
        op.refresh_from_db()
        self.assertEqual(op.status, "cancelled")
        batch.refresh_from_db()
        self.assertEqual(batch.status, "cancelled")

    def test_cancel_in_progress_leaves_reflashing_child(self):
        env = self._create_upgrade_env()
        batch = BatchUpgradeOperation.objects.create(
            build=env["build2"], status="in-progress"
        )
        reflashing = UpgradeOperation.objects.create(
            device=env["d1"],
            image=env["image1a"],
            status="in-progress",
            batch=batch,
            progress=70,
        )
        url = reverse("upgrader:api_batchupgradeoperation_cancel", args=[batch.pk])
        r = self.client.post(url)
        self.assertEqual(r.status_code, 409)
        self.assertIn("could be cancelled", str(r.data["error"]))
        reflashing.refresh_from_db()
        self.assertEqual(reflashing.status, "in-progress")
        batch.refresh_from_db()
        self.assertEqual(batch.status, "in-progress")

    def test_list_scheduled_filter_and_ordering(self):
        env = self._create_upgrade_env()
        soon = self._create_scheduled_batch(env["build2"])
        later = self._create_scheduled_batch(
            env["build1"], scheduled_at=timezone.now() + timedelta(days=5)
        )
        idle = BatchUpgradeOperation.objects.create(build=env["build1"])
        url = reverse("upgrader:api_batchupgradeoperation_list")
        r = self.client.get(url, {"status": "scheduled"})
        ids = [b["id"] for b in r.data["results"]]
        self.assertIn(str(soon.pk), ids)
        self.assertIn(str(later.pk), ids)
        self.assertNotIn(str(idle.pk), ids)
        r = self.client.get(url, {"status": "scheduled", "ordering": "scheduled_at"})
        ordered = [b["id"] for b in r.data["results"]]
        self.assertEqual(ordered, [str(soon.pk), str(later.pk)])

    def test_list_scheduled_at_range_filter(self):
        env = self._create_upgrade_env()
        soon = self._create_scheduled_batch(
            env["build2"], scheduled_at=timezone.now() + timedelta(days=1)
        )
        later = self._create_scheduled_batch(
            env["build1"], scheduled_at=timezone.now() + timedelta(days=5)
        )
        url = reverse("upgrader:api_batchupgradeoperation_list")
        boundary = (timezone.now() + timedelta(days=3)).isoformat()
        r = self.client.get(url, {"scheduled_at__lte": boundary})
        ids = [b["id"] for b in r.data["results"]]
        self.assertIn(str(soon.pk), ids)
        self.assertNotIn(str(later.pk), ids)
        r = self.client.get(url, {"scheduled_at__gte": boundary})
        ids = [b["id"] for b in r.data["results"]]
        self.assertIn(str(later.pk), ids)
        self.assertNotIn(str(soon.pk), ids)

    def test_reschedule_other_org_returns_404(self):
        org2 = self._create_org(name="org2-resched", slug="org2-resched")
        build = self._create_build(
            category=self._create_category(name="cat2", organization=org2)
        )
        batch = self._create_scheduled_batch(build)
        due = (timezone.now() + timedelta(days=2)).isoformat()
        url = reverse("upgrader:api_batchupgradeoperation_reschedule", args=[batch.pk])
        r = self.client.post(url, {"scheduled_at": due})
        self.assertEqual(r.status_code, 404)

    def test_cancel_other_org_returns_404(self):
        org2 = self._create_org(name="org2-cancel", slug="org2-cancel")
        build = self._create_build(
            category=self._create_category(name="cat3", organization=org2)
        )
        batch = self._create_scheduled_batch(build)
        url = reverse("upgrader:api_batchupgradeoperation_cancel", args=[batch.pk])
        r = self.client.post(url)
        self.assertEqual(r.status_code, 404)

    def test_reschedule_empty_body_returns_400(self):
        env = self._create_upgrade_env()
        batch = self._create_scheduled_batch(env["build2"])
        url = reverse("upgrader:api_batchupgradeoperation_reschedule", args=[batch.pk])
        r = self.client.post(url, {})
        self.assertEqual(r.status_code, 400)
        self.assertIn("No editable fields", str(r.data["error"]))
        batch.refresh_from_db()
        self.assertEqual(batch.status, "scheduled")

    def test_reschedule_location(self):
        env = self._create_upgrade_env()
        batch = self._create_scheduled_batch(env["build2"])
        location = Location.objects.create(
            name="Reschedule Location", address="1 Reschedule St", organization=self.org
        )
        url = reverse("upgrader:api_batchupgradeoperation_reschedule", args=[batch.pk])
        r = self.client.post(url, {"location": location.pk})
        self.assertEqual(r.status_code, 200)
        batch.refresh_from_db()
        self.assertEqual(batch.location_id, location.pk)

    def test_reschedule_into_conflict_returns_400(self):
        env = self._create_upgrade_env()
        scheduled_at = timezone.now() + timedelta(days=1)
        batch = self._create_scheduled_batch(env["build2"], scheduled_at=scheduled_at)
        BatchUpgradeOperation.objects.create(build=env["build2"], status="in-progress")
        new_due = (timezone.now() + timedelta(days=2)).replace(microsecond=0)
        url = reverse("upgrader:api_batchupgradeoperation_reschedule", args=[batch.pk])
        r = self.client.post(url, {"scheduled_at": new_due.isoformat()})
        self.assertEqual(r.status_code, 400)
        self.assertIn("conflicting mass upgrade", str(r.data["error"]))
        batch.refresh_from_db()
        self.assertEqual(batch.scheduled_at, scheduled_at)

    def test_reschedule_without_change_permission_returns_403(self):
        env = self._create_upgrade_env()
        batch = self._create_scheduled_batch(env["build2"])
        self._login("operator", "tester")
        due = (timezone.now() + timedelta(days=2)).isoformat()
        url = reverse("upgrader:api_batchupgradeoperation_reschedule", args=[batch.pk])
        r = self.client.post(url, {"scheduled_at": due})
        self.assertEqual(r.status_code, 403)
        batch.refresh_from_db()
        self.assertEqual(batch.status, "scheduled")

    def test_cancel_without_change_permission_returns_403(self):
        env = self._create_upgrade_env()
        batch = self._create_scheduled_batch(env["build2"])
        self._login("operator", "tester")
        url = reverse("upgrader:api_batchupgradeoperation_cancel", args=[batch.pk])
        r = self.client.post(url)
        self.assertEqual(r.status_code, 403)
        batch.refresh_from_db()
        self.assertEqual(batch.status, "scheduled")

    def test_batchupgradeoperation_list_django_filters(self):
        env = self._create_upgrade_env(organization=self.org)
        env["build1"].batch_upgrade(firmwareless=False)
        BatchUpgradeOperation.objects.filter(build=env["build1"]).update(
            status="cancelled"
        )
        env["build2"].batch_upgrade(firmwareless=False)
        url = reverse("upgrader:api_batchupgradeoperation_list")
        serialized_list = [
            self._serialize_upgrade_env(operation)
            for operation in BatchUpgradeOperation.objects.order_by("-created")
        ]
        with self.assertNumQueries(5):
            r = self.client.get(url)
        self.assertEqual(r.data["results"], serialized_list)
        operation = BatchUpgradeOperation.objects.get(build=env["build1"])
        serialized_list = [self._serialize_upgrade_env(operation)]
        filter_params = dict(build=env["build1"].pk)
        with self.assertNumQueries(6):
            r = self.client.get(url, filter_params)
        self.assertEqual(r.data["results"], serialized_list)
        operation = BatchUpgradeOperation.objects.get(build=env["build2"])
        serialized_list = [self._serialize_upgrade_env(operation)]
        filter_params = dict(build=env["build2"].pk)
        with self.assertNumQueries(6):
            r = self.client.get(url, filter_params)
        self.assertEqual(r.data["results"], serialized_list)
        serialized_list = [
            self._serialize_upgrade_env(operation)
            for operation in BatchUpgradeOperation.objects.filter(
                status="in-progress"
            ).order_by("-created")
        ]
        filter_params = dict(status="in-progress")
        with self.assertNumQueries(4):
            r = self.client.get(url, filter_params)
        self.assertEqual(r.data["results"], serialized_list)
        serialized_list = [
            self._serialize_upgrade_env(operation)
            for operation in BatchUpgradeOperation.objects.filter(
                status="success"
            ).order_by("-created")
        ]
        filter_params = dict(status="success")
        with self.assertNumQueries(4):
            r = self.client.get(url, filter_params)
        self.assertEqual(r.data["results"], serialized_list)

    def test_batchupgradeoperation_list_filter_org(self):
        org2 = self._create_org(name="New org", slug="new-org")
        category2 = self._create_category(name="New category", organization=org2)
        self._create_operator(
            organizations=[org2], username="operator2", email="operator2@test.com"
        )
        env = self._create_upgrade_env(organization=self.org)
        env2 = self._create_upgrade_env(category=category2, organization=org2)
        env["build2"].batch_upgrade(firmwareless=False)
        env2["build2"].batch_upgrade(firmwareless=False)
        url = reverse("upgrader:api_batchupgradeoperation_list")
        self._login("operator", "tester")
        operation = BatchUpgradeOperation.objects.get(build=env["build2"])
        serialized_list = [self._serialize_upgrade_env(operation)]
        with self.assertNumQueries(5):
            r = self.client.get(url)
        self.assertEqual(r.data["results"], serialized_list)
        self._login("operator2", "tester")
        operation2 = BatchUpgradeOperation.objects.get(build=env2["build2"])
        serialized_list = [self._serialize_upgrade_env(operation2)]
        with self.assertNumQueries(5):
            r = self.client.get(url)
        self.assertEqual(r.data["results"], serialized_list)

    def test_batchupgradeoperation_list_filter_org_admin(self):
        org2 = self._create_org(name="New org", slug="new-org")
        category2 = self._create_category(name="New category", organization=org2)
        self._create_operator(
            username="admin", email="admin@test.com", is_superuser=True
        )
        env = self._create_upgrade_env(organization=self.org)
        env2 = self._create_upgrade_env(category=category2, organization=org2)
        env["build2"].batch_upgrade(firmwareless=False)
        env2["build2"].batch_upgrade(firmwareless=False)
        BatchUpgradeOperation.objects.get(build=env["build2"])
        operation2 = BatchUpgradeOperation.objects.get(build=env2["build2"])
        url = reverse("upgrader:api_batchupgradeoperation_list")
        self._login("admin", "tester")
        serialized_list = [
            self._serialize_upgrade_env(operation)
            for operation in BatchUpgradeOperation.objects.all().order_by("-created")
        ]
        with self.assertNumQueries(3):
            r = self.client.get(url)
        self.assertEqual(r.data["results"], serialized_list)
        data_filter = {"organization": "new-org"}
        serialized_list = [self._serialize_upgrade_env(operation2)]
        with self.assertNumQueries(3):
            r = self.client.get(url, data_filter)
        self.assertEqual(r.data["results"], serialized_list)

    def test_batchupgradeoperation_view(self):
        env = self._create_upgrade_env()
        env["build2"].batch_upgrade(firmwareless=False, is_persistent=False)
        operation = BatchUpgradeOperation.objects.get(build=env["build2"])
        serialized = self._serialize_upgrade_env(operation, action="detail")
        url = reverse("upgrader:api_batchupgradeoperation_detail", args=[operation.pk])
        with self.assertNumQueries(6):
            r = self.client.get(url)
        self.assertEqual(r.data, serialized)
        self.assertEqual(r.data["is_persistent"], False)

    def test_disabled_organization_batch_can_be_cancelled_but_not_rescheduled(self):
        env = self._create_upgrade_env()
        batch = self._create_scheduled_batch(env["build2"])
        original_time = batch.scheduled_at
        organization = env["category"].organization
        Organization.objects.filter(pk=organization.pk).update(is_active=False)
        self._login(self._get_admin().username)

        reschedule_url = reverse(
            "upgrader:api_batchupgradeoperation_reschedule", args=[batch.pk]
        )
        new_time = timezone.now() + timedelta(days=2)
        response = self.client.post(
            reschedule_url, {"scheduled_at": new_time.isoformat()}
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        batch.refresh_from_db()
        self.assertEqual(batch.scheduled_at, original_time)
        self.assertEqual(batch.status, "scheduled")

        cancel_url = reverse(
            "upgrader:api_batchupgradeoperation_cancel", args=[batch.pk]
        )
        response = self.client.post(cancel_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        batch.refresh_from_db()
        self.assertEqual(batch.status, "cancelled")


class TestFirmwareImageViews(TestAPIUpgraderMixin, TestCase):
    def _serialize_image(self, firmware):
        serializer = FirmwareImageSerializer()
        data = dict(serializer.to_representation(firmware))
        # The file URL should now point to the API endpoint
        data["file"] = "http://testserver" + reverse(
            "upgrader:api_firmware_download",
            args=[firmware.build.pk, firmware.pk],
        )
        return data

    def test_firmware_unauthorized(self):
        image = self._create_firmware_image()
        org2 = self._create_org(name="org2", slug="org2")
        OrganizationUser.objects.create(user=self.operator, organization=org2)
        client = Client()
        url = reverse("upgrader:api_firmware_list", args=[image.build.pk])
        with self.subTest(url=url):
            with self.assertNumQueries(1):
                r = client.get(url)
            self.assertEqual(r.status_code, 401)

        url = reverse("upgrader:api_firmware_detail", args=[image.build.pk, image.pk])
        with self.subTest(url=url):
            with self.assertNumQueries(1):
                r = client.get(url)
            self.assertEqual(r.status_code, 401)

        # The download URL is handled by private_storage view which returns 401 for unauthenticated users
        url = reverse("upgrader:api_firmware_download", args=[image.build.pk, image.pk])
        with self.subTest(url=url):
            with self.assertNumQueries(1):
                r = client.get(url)
            self.assertEqual(r.status_code, 401)

    def test_firmware_list(self):
        image = self._create_firmware_image()
        self._create_firmware_image(type=self.TPLINK_4300_IL_IMAGE)
        url = reverse("upgrader:api_firmware_list", args=[image.build.pk])
        with self.assertNumQueries(6):
            r = self.client.get(url)

        # Verify file URLs point to API endpoint
        for result in r.data["results"]:
            expected_url = reverse(
                "upgrader:api_firmware_download",
                args=[image.build.pk, result["id"]],
            )
            self.assertTrue(result["file"].endswith(expected_url))
            self.assertNotIn("private-media", result["file"])

        # Verify rest of the serialized data
        serialized_list = [
            self._serialize_image(image)
            for image in FirmwareImage.objects.all().order_by("-created")
        ]
        self.assertEqual(r.data["results"], serialized_list)

    def test_firmware_list_404(self):
        pk = uuid.uuid4()
        url = reverse("upgrader:api_firmware_list", args=[pk])
        r = self.client.get(url)
        with self.subTest(pk=pk):
            self.assertEqual(r.status_code, 404)

    def test_firmware_list_django_filters(self):
        image = self._create_firmware_image(type=self.TPLINK_4300_IMAGE)
        image2 = self._create_firmware_image(type=self.TPLINK_4300_IL_IMAGE)
        url = reverse("upgrader:api_firmware_list", args=[image.build.pk])
        filter_params = dict(type=self.TPLINK_4300_IMAGE)
        with self.assertNumQueries(6):
            r = self.client.get(url, filter_params)
        self.assertEqual(r.data["results"], [self._serialize_image(image)])
        url = reverse("upgrader:api_firmware_list", args=[image.build.pk])
        filter_params = dict(type=self.TPLINK_4300_IL_IMAGE)
        with self.assertNumQueries(6):
            r = self.client.get(url, filter_params)
        self.assertEqual(r.data["results"], [self._serialize_image(image2)])

    def test_firmware_list_filter_org(self):
        org2 = self._create_org(name="New org", slug="new-org")
        self._create_operator(
            organizations=[org2], username="operator2", email="operator2@test.com"
        )
        cat2 = self._create_category(name="New category", organization=org2)
        image = self._create_firmware_image()
        build2 = self._create_build(version="0.2", category=cat2)
        image2 = self._create_firmware_image(build=build2)

        url = reverse("upgrader:api_firmware_list", args=[image.build.pk])
        self._login("operator", "tester")
        serialized_list = [self._serialize_image(image)]
        with self.assertNumQueries(6):
            r = self.client.get(url)
        self.assertEqual(r.data["results"], serialized_list)

        url = reverse("upgrader:api_firmware_list", args=[image2.build.pk])
        self._login("operator2", "tester")
        serialized_list = [self._serialize_image(image2)]
        with self.assertNumQueries(6):
            r = self.client.get(url)
        self.assertEqual(r.data["results"], serialized_list)

    def test_firmware_list_filter_org_admin(self):
        org2 = self._create_org(name="New org", slug="new-org")
        self._create_operator(
            username="admin", email="admin@test.com", is_superuser=True
        )
        cat2 = self._create_category(name="New category", organization=org2)

        image = self._create_firmware_image()
        build2 = self._create_build(version="0.2", category=cat2)
        image2 = self._create_firmware_image(build=build2)

        url = reverse("upgrader:api_firmware_list", args=[image.build.pk])

        self._login("admin", "tester")
        serialized_list = [
            self._serialize_image(image),
        ]

        with self.assertNumQueries(4):
            r = self.client.get(url)
        self.assertEqual(r.data["results"], serialized_list)

        url = reverse("upgrader:api_firmware_list", args=[image2.build.pk])

        data_filter = {"org": "New org"}
        serialized_list = [self._serialize_image(image2)]
        with self.assertNumQueries(4):
            r = self.client.get(url, data_filter)
        self.assertEqual(r.data["results"], serialized_list)

    def test_firmware_create(self):
        build = self._create_build()
        url = reverse("upgrader:api_firmware_list", args=[build.pk])
        data = {
            # It requires a non-empty file to be uploaded
            "file": self._get_simpleuploadedfile(self.FAKE_IMAGE_PATH2),
            "type": self.TPLINK_4300_IMAGE,
        }
        with self.assertNumQueries(9):
            r = self.client.post(url, data)
        self.assertEqual(r.status_code, 201)
        self.assertEqual(FirmwareImage.objects.count(), 1)
        image = FirmwareImage.objects.first()
        serialized = self._serialize_image(image)
        self.assertEqual(r.data, serialized)

    def test_firmware_create_404(self):
        pk = uuid.uuid4()
        url = reverse("upgrader:api_firmware_list", args=[pk])
        r = self.client.post(
            url,
            {
                "file": self._get_simpleuploadedfile(self.FAKE_IMAGE_PATH2),
                "type": self.TPLINK_4300_IMAGE,
            },
        )
        with self.subTest(pk=pk):
            self.assertEqual(r.status_code, 404)

    def test_firmware_create_uses_url_build(self):
        build = self._create_build()
        unmanaged_org = self._create_org(name="unmanaged-org")
        unmanaged_build = self._create_build(organization=unmanaged_org)
        response = self.client.post(
            reverse("upgrader:api_firmware_list", args=[build.pk]),
            {
                "file": self._get_simpleuploadedfile(self.FAKE_IMAGE_PATH2),
                "type": self.TPLINK_4300_IMAGE,
                "build": unmanaged_build.pk,
            },
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(FirmwareImage.objects.get().build, build)

    def test_firmware_view(self):
        image = self._create_firmware_image()
        serialized = self._serialize_image(image)
        url = reverse("upgrader:api_firmware_detail", args=[image.build.pk, image.pk])
        with self.assertNumQueries(5):
            r = self.client.get(url)
        self.assertEqual(r.data, serialized)

    def test_firmware_delete(self):
        image = self._create_firmware_image()
        self.assertEqual(FirmwareImage.objects.count(), 1)
        url = reverse("upgrader:api_firmware_detail", args=[image.build.pk, image.pk])
        with self.assertNumQueries(8):
            r = self.client.delete(url)
        self.assertEqual(r.status_code, 204)
        self.assertEqual(FirmwareImage.objects.count(), 0)

    def test_firmware_download(self):
        image = self._create_firmware_image()
        with open(self.FAKE_IMAGE_PATH, "rb") as f:
            content = f.read()
        url = reverse("upgrader:api_firmware_download", args=[image.build.pk, image.pk])
        with self.subTest("Test as operator"):
            self._login("operator", "tester")
            with self.assertNumQueries(8):
                response = self.client.get(url)
            self.assertEqual(response.getvalue(), content)
        with self.subTest("Test as superuser"):
            self._get_admin()
            self._login("admin", "tester")
            with self.assertNumQueries(3):
                response = self.client.get(url)
            self.assertEqual(response.getvalue(), content)

    def test_firmware_no_update(self):
        image = self._create_firmware_image()
        url = reverse("upgrader:api_firmware_detail", args=[image.build.pk, image.pk])
        data = {
            "type": self.TPLINK_4300_IL_IMAGE,
            "file": self._get_simpleuploadedfile(),
        }
        r = self.client.put(url, data, content_type="multipart/form-data")
        self.assertEqual(r.status_code, 405)

    def test_firmware_no_update_partial(self):
        image = self._create_firmware_image()
        url = reverse("upgrader:api_firmware_detail", args=[image.build.pk, image.pk])
        data = dict(type=self.TPLINK_4300_IL_IMAGE)
        r = self.client.patch(url, data, content_type="application/json")
        self.assertEqual(r.status_code, 405)


class TestFirmwareImageViewsTransaction(TestAPIUpgraderMixin, TransactionTestCase):
    def setUp(self):
        self._ensure_default_group_permissions()
        super().setUp()

    def test_firmware_disabled_organization_crud(self):
        org = self._get_org()
        image = self._create_firmware_image(organization=org)
        org.is_active = False
        org.save(update_fields=["is_active"])
        self._test_disabled_org_api_crud(
            image,
            detail_url=reverse(
                "upgrader:api_firmware_detail", args=[image.build.pk, image.pk]
            ),
            list_url=reverse("upgrader:api_firmware_list", args=[image.build.pk]),
            # The detail endpoint has no update operation. Multipart creation
            # is covered separately below.
            operations=("list", "retrieve", "delete"),
            organization=org,
        )

    def test_firmware_create_disabled_organization(self):
        org = self._get_org()
        build = self._create_build(organization=org)
        url = reverse("upgrader:api_firmware_list", args=[build.pk])
        # Keep an active managed organization so validation is reached.
        active_org = self._create_org(name="other-active-org")
        self._create_org_user(
            user=self.administrator, organization=active_org, is_admin=True
        )
        org.is_active = False
        org.save(update_fields=["is_active"])

        with self.subTest("Operator cannot upload to a disabled organization"):
            self._login(username=self.operator.username)
            response = self.client.post(
                url,
                data={
                    "file": self._get_simpleuploadedfile(self.FAKE_IMAGE_PATH2),
                    "type": self.TPLINK_4300_IL_IMAGE,
                },
            )
            self.assertEqual(response.status_code, 403)
            self.assertEqual(FirmwareImage.objects.filter(build=build).count(), 0)

        with self.subTest(
            "Administrator cannot upload firmware to a disabled organization"
        ):
            self._login(username=self.administrator.username)
            response = self.client.post(
                url,
                data={
                    "file": self._get_simpleuploadedfile(self.FAKE_IMAGE_PATH2),
                    "type": self.TPLINK_4300_IL_IMAGE,
                },
            )
            self.assertEqual(response.status_code, 403)
            self.assertEqual(
                response.data["detail"],
                "Firmware upgrades are not allowed for disabled organizations.",
            )
            self.assertEqual(FirmwareImage.objects.filter(build=build).count(), 0)

        with self.subTest(
            "Superuser cannot upload firmware to a disabled organization"
        ):
            self._login(username=self._get_admin().username)
            response = self.client.post(
                url,
                data={
                    "file": self._get_simpleuploadedfile(self.FAKE_IMAGE_PATH2),
                    "type": self.TPLINK_4300_IMAGE,
                },
            )
            self.assertEqual(response.status_code, 403)
            self.assertEqual(
                response.data["detail"],
                "Firmware upgrades are not allowed for disabled organizations.",
            )
            self.assertEqual(FirmwareImage.objects.filter(build=build).count(), 0)


class TestDeviceFirmwareImageViews(TestAPIUpgraderMixin, TestCase):
    def _serialize_device_firmware(self, device_fw):
        serializer = DeviceFirmwareSerializer()
        return dict(serializer.to_representation(device_fw))

    def _create_device_firmware_multi_env(self):
        org1 = self._get_org()
        org2 = self._create_org(name="New org", slug="new-org")
        cat2 = self._create_category(name="New category2", organization=org2)
        build1 = self._get_build()
        build2 = self._create_build(version="0.2", category=cat2)
        image1 = self._create_firmware_image(build=build1)
        image2 = self._create_firmware_image(build=build2)
        d1 = self._create_device(
            name="device1",
            organization=org1,
            mac_address="00:22:bb:33:cc:44",
            model=image1.boards[0],
        )
        d2 = self._create_device(
            name="device2",
            organization=org2,
            mac_address="00:11:bb:22:cc:33",
            model=image2.boards[0],
        )
        ssh_credentials1 = self._get_credentials(organization=org1)
        ssh_credentials2 = self._get_credentials(organization=org2)
        self._create_config(device=d1)
        self._create_config(device=d2)
        self._create_device_connection(device=d1, credentials=ssh_credentials1)
        self._create_device_connection(device=d2, credentials=ssh_credentials2)
        device_fw1 = self._create_device_firmware(
            device=d1, image=image1, device_connection=False
        )
        device_fw2 = self._create_device_firmware(
            device=d2, image=image2, device_connection=False
        )
        self._create_operator(
            organizations=[org1],
            username="org1_manager",
            email="orgmanager@test.com",
        )
        self._create_operator(username="org1_member", email="orgmember@test.com")
        self._create_operator(
            username="org_admin", email="org_admin@test.com", is_superuser=True
        )
        return d1, d2, image1, image2, device_fw1, device_fw2

    def test_device_firmware_detail_unauthorized(self):
        device_fw = self._create_device_firmware()
        client = Client()
        org2 = self._create_org(name="org2", slug="org2")
        OrganizationUser.objects.create(user=self.operator, organization=org2)
        url = reverse("upgrader:api_devicefirmware_detail", args=[device_fw.device.pk])
        with self.subTest(url=url):
            with self.assertNumQueries(0):
                r = client.get(url)
            self.assertEqual(r.status_code, 401)

    def test_device_firmware_detail_404(self):
        device_pk = uuid.uuid4()
        url = reverse("upgrader:api_devicefirmware_detail", args=[device_pk])
        with self.assertNumQueries(4):
            r = self.client.get(url)
        self.assertEqual(r.status_code, 404)

    def test_device_firmware_detail_400(self):
        env = self._create_upgrade_env()
        device1 = env["d1"]
        device2 = env["d2"]
        image1a = env["image1a"]
        device1.model = "test model"
        device1.full_clean()
        device1.save()

        with self.subTest("Test device and image model validation"):
            url = reverse("upgrader:api_devicefirmware_detail", args=[device1.pk])
            with self.assertNumQueries(12):
                # Try to make a request when the
                # device model does not match the image model
                data = {"image": image1a.pk}
                r = self.client.put(url, data, content_type="application/json")
            self.assertEqual(r.status_code, 400)
            err = "Device model and image model do not match"
            self.assertIn(err, r.json()["__all__"][0])

        with self.subTest("Test image pk validation"):
            url = reverse("upgrader:api_devicefirmware_detail", args=[device2.pk])
            with self.assertNumQueries(7):
                # image with different "type"
                data = {"image": image1a.pk}
                r = self.client.put(url, data, content_type="application/json")
            self.assertEqual(r.status_code, 400)
            self.assertIn("Invalid pk", r.json()["image"][0])

    def test_deactivated_device(self):
        device_fw = self._create_device_firmware()
        device_fw.device.deactivate()
        url = reverse("upgrader:api_devicefirmware_detail", args=[device_fw.device.pk])

        with self.subTest("Test retrieving DeviceFirmwareImage"):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)

        with self.subTest("Test updating DeviceFirmwareImage"):
            response = self.client.put(
                url,
                data={"image": device_fw.image.pk},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 403)
            self.assertEqual(
                response.data["detail"],
                "Firmware upgrades are not allowed for deactivated devices.",
            )

        with self.subTest("Test deleting DeviceFirmwareImage"):
            response = self.client.delete(url)
            self.assertEqual(response.status_code, 403)
            self.assertEqual(
                response.data["detail"],
                "Firmware upgrades are not allowed for deactivated devices.",
            )

    def test_deactivated_device_put_as_create(self):
        env = self._create_upgrade_env(device_firmware=False)
        url = reverse("upgrader:api_devicefirmware_detail", args=[env["d1"].pk])
        env["d1"].deactivate()
        response = self.client.put(
            url,
            data={"image": env["image1a"].pk},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            response.data["detail"],
            "Firmware upgrades are not allowed for deactivated devices.",
        )
        self.assertEqual(DeviceFirmware.objects.count(), 0)
        self.assertEqual(UpgradeOperation.objects.count(), 0)

    def test_device_firmware_detail_delete(self):
        device_fw = self._create_device_firmware()
        self.assertEqual(DeviceFirmware.objects.count(), 1)
        url = reverse("upgrader:api_devicefirmware_detail", args=[device_fw.device.pk])
        r = self.client.delete(url)
        self.assertEqual(r.status_code, 204)
        self.assertEqual(DeviceFirmware.objects.count(), 0)

    def test_device_firmware_detail_get(self):
        env = self._create_upgrade_env()
        device1 = env["d1"]
        image1a = env["image1a"]
        image1b = env["image1b"]
        image2a = env["image2a"]
        image2b = env["image2b"]
        device_fw1 = env["device_fw1"]
        category2 = self._get_category(
            organization=self._get_org(), cat_name="Test Category2"
        )
        build2 = self._create_build(category=category2, version="0.2")
        image2 = self._create_firmware_image(build=build2, type=self.TPLINK_4300_IMAGE)

        with self.subTest("Test when device firmware exists"):
            url = reverse(
                "upgrader:api_devicefirmware_detail", args=[device_fw1.device.pk]
            )
            with self.assertNumQueries(7):
                r = self.client.get(url, {"format": "api"})
            self.assertEqual(r.status_code, 200)
            serializer_detail = self._serialize_device_firmware(device_fw1)
            self.assertEqual(r.data, serializer_detail)
            self.assertContains(r, f"{image1a}</option>")
            self.assertContains(r, f"{image2a}</option>")
            # The "image" field in the browsable API only
            # shows images that are available to the device.
            # This behavior is similar to the "device firmware"
            # inline in the admin interface.
            self.assertNotContains(r, f"{image1b}</option>")
            self.assertNotContains(r, f"{image2b}</option>")
            self.assertNotContains(r, f"{image2}</option>")

        with self.subTest("Test when device firmware does not exist"):
            DeviceFirmware.objects.all().delete()
            url = reverse("upgrader:api_devicefirmware_detail", args=[device1.pk])
            with self.assertNumQueries(6):
                r = self.client.get(url, {"format": "api"})
            self.assertEqual(r.status_code, 404)
            repsonse = r.content.decode()
            self.assertIn(f"{image1a}</option>", repsonse)
            self.assertIn(f"{image2a}</option>", repsonse)
            self.assertIn(f"{image2}</option>", repsonse)
            # The "image" field in the browsable API only
            # shows images that are available to the device.
            # This behavior is similar to the "device firmware"
            # inline in the admin interface.
            self.assertNotIn(f"{image1b}</option>", repsonse)
            self.assertNotIn(f"{image2b}</option>", repsonse)

    def test_device_firmware_detail_create(self):
        env = self._create_upgrade_env(device_firmware=False)
        device1 = env["d1"]
        image1a = env["image1a"]
        image1b = env["image1b"]
        image2a = env["image2a"]
        image2b = env["image2b"]
        category2 = self._get_category(
            organization=self._get_org(), cat_name="Test Category2"
        )
        build2 = self._create_build(category=category2, version="0.2")
        image2 = self._create_firmware_image(build=build2, type=self.TPLINK_4300_IMAGE)
        url = reverse("upgrader:api_devicefirmware_detail", args=[device1.pk])
        self.assertEqual(DeviceFirmware.objects.count(), 0)
        self.assertEqual(UpgradeOperation.objects.count(), 0)

        with self.assertNumQueries(26):
            data = {"image": image1a.pk}
            # This API view allows the creation
            # of new devicefirmware objects with
            # a PUT request when the object
            # doesn't already exist.
            r = self.client.put(
                f"{url}?format=api", data, content_type="application/json"
            )

        self.assertEqual(r.status_code, 201)
        self.assertEqual(DeviceFirmware.objects.count(), 1)
        self.assertEqual(UpgradeOperation.objects.count(), 1)
        device_fw1 = DeviceFirmware.objects.first()
        uo1 = UpgradeOperation.objects.first()
        serializer_detail = self._serialize_device_firmware(device_fw1)
        serializer_detail.update({"upgrade_operation": {"id": uo1.id}})
        self.assertEqual(r.data, serializer_detail)
        repsonse = r.content.decode()
        self.assertIn(f"{image1a}</option>", repsonse)
        self.assertIn(f"{image2a}</option>", repsonse)
        self.assertNotIn(f"{image1b}</option>", repsonse)
        self.assertNotIn(f"{image2b}</option>", repsonse)
        self.assertNotIn(f"{image2}</option>", repsonse)

    def test_upgrade_persistence(self):
        env = self._create_upgrade_env(device_firmware=False)
        url = reverse("upgrader:api_devicefirmware_detail", args=[env["d1"].pk])

        with self.subTest("is_persistent=true opts the standalone upgrade in"):
            r = self.client.put(
                url,
                {"image": env["image1a"].pk, "is_persistent": True},
                content_type="application/json",
            )
            self.assertEqual(r.status_code, 201)
            self.assertTrue(UpgradeOperation.objects.get().is_persistent)
        UpgradeOperation.objects.all().delete()
        DeviceFirmware.objects.all().delete()

        with self.subTest("defaults to false when omitted"):
            r = self.client.put(
                url,
                {"image": env["image1a"].pk},
                content_type="application/json",
            )
            self.assertEqual(r.status_code, 201)
            self.assertFalse(UpgradeOperation.objects.get().is_persistent)

    def test_device_firmware_detail_create_shared_image(self):
        """
        Tests administrator can upgrade the device with shared image
        """
        env = self._create_upgrade_env(device_firmware=False)
        shared_image = self._create_firmware_image(
            type=self.TPLINK_4300_IMAGE, organization=None
        )
        path = reverse("upgrader:api_devicefirmware_detail", args=[env["d1"].pk])
        self.assertEqual(DeviceFirmware.objects.count(), 0)
        self.assertEqual(UpgradeOperation.objects.count(), 0)

        self.client.force_login(self.administrator)
        with self.assertNumQueries(25):
            data = {"image": shared_image.pk}
            r = self.client.put(
                f"{path}?format=api", data, content_type="application/json"
            )
        self.assertEqual(r.status_code, 201)
        self.assertEqual(DeviceFirmware.objects.count(), 1)
        self.assertEqual(UpgradeOperation.objects.count(), 1)
        device_fw = DeviceFirmware.objects.first()
        self.assertEqual(device_fw.image, shared_image)
        repsonse = r.content.decode()
        self.assertIn(f"{shared_image}</option>", repsonse)

    def test_device_firmware_detail_update(self):
        env = self._create_upgrade_env()
        image1a = env["image1a"]
        image1b = env["image1b"]
        image2a = env["image2a"]
        image2b = env["image2b"]
        device_fw1 = env["device_fw1"]
        category2 = self._get_category(
            organization=self._get_org(), cat_name="Test Category2"
        )
        build2 = self._create_build(category=category2, version="0.2")
        image2 = self._create_firmware_image(build=build2, type=self.TPLINK_4300_IMAGE)
        url = reverse("upgrader:api_devicefirmware_detail", args=[device_fw1.device.pk])
        self.assertEqual(device_fw1.image.pk, image1a.pk)
        self.assertEqual(DeviceFirmware.objects.count(), 2)
        self.assertEqual(UpgradeOperation.objects.count(), 0)

        with self.assertNumQueries(23):
            data = {"image": image2a.pk}
            r = self.client.put(
                f"{url}?format=api", data, content_type="application/json"
            )

        device_fw1.refresh_from_db()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(device_fw1.image.pk, image2a.pk)
        self.assertEqual(DeviceFirmware.objects.count(), 2)
        self.assertEqual(UpgradeOperation.objects.count(), 1)
        uo1 = UpgradeOperation.objects.first()
        serializer_detail = self._serialize_device_firmware(device_fw1)
        serializer_detail.update({"upgrade_operation": {"id": uo1.id}})
        self.assertEqual(r.data, serializer_detail)
        repsonse = r.content.decode()
        self.assertIn(f"{image1a}</option>", repsonse)
        self.assertIn(f"{image2a}</option>", repsonse)
        self.assertNotIn(f"{image1b}</option>", repsonse)
        self.assertNotIn(f"{image2b}</option>", repsonse)
        self.assertNotIn(f"{image2}</option>", repsonse)

    def test_device_firmware_detail_partial_update(self):
        env = self._create_upgrade_env()
        image1a = env["image1a"]
        image1b = env["image1b"]
        image2a = env["image2a"]
        image2b = env["image2b"]
        device_fw1 = env["device_fw1"]
        category2 = self._get_category(
            organization=self._get_org(), cat_name="Test Category2"
        )
        build2 = self._create_build(category=category2, version="0.2")
        image2 = self._create_firmware_image(build=build2, type=self.TPLINK_4300_IMAGE)
        url = reverse("upgrader:api_devicefirmware_detail", args=[device_fw1.device.pk])
        self.assertEqual(device_fw1.image.pk, image1a.pk)
        self.assertEqual(DeviceFirmware.objects.count(), 2)
        self.assertEqual(UpgradeOperation.objects.count(), 0)

        with self.assertNumQueries(23):
            data = {"image": image2a.pk}
            r = self.client.patch(
                f"{url}?format=api", data, content_type="application/json"
            )

        device_fw1.refresh_from_db()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(device_fw1.image.pk, image2a.pk)
        self.assertEqual(DeviceFirmware.objects.count(), 2)
        self.assertEqual(UpgradeOperation.objects.count(), 1)
        uo1 = UpgradeOperation.objects.first()
        serializer_detail = self._serialize_device_firmware(device_fw1)
        serializer_detail.update({"upgrade_operation": {"id": uo1.id}})
        self.assertEqual(r.data, serializer_detail)
        repsonse = r.content.decode()
        self.assertIn(f"{image1a}</option>", repsonse)
        self.assertIn(f"{image2a}</option>", repsonse)
        self.assertNotIn(f"{image1b}</option>", repsonse)
        self.assertNotIn(f"{image2b}</option>", repsonse)
        self.assertNotIn(f"{image2}</option>", repsonse)

    def test_device_firmware_detail_multitenancy(self):
        (
            d1,
            d2,
            image1,
            image2,
            device_fw1,
            device_fw2,
        ) = self._create_device_firmware_multi_env()

        with self.subTest("Test device firmware detail org manager"):
            self._login("org1_manager", "tester")
            url = reverse("upgrader:api_devicefirmware_detail", args=[d1.pk])
            with self.assertNumQueries(6):
                r = self.client.get(url, {"format": "api"})
            self.assertEqual(r.status_code, 200)
            serializer_detail = self._serialize_device_firmware(device_fw1)
            self.assertEqual(r.data, serializer_detail)
            # The 'org1_manager' user is only
            # authorized to view firmware objects
            self.assertNotContains(r, f"{image1}</option>")
            self.assertNotContains(r, f"{image2}</option>")
            # Only device firmware objects belonging to the
            # same organization as org1_manager can be accessed
            url = reverse("upgrader:api_devicefirmware_detail", args=[d2.pk])
            with self.assertNumQueries(4):
                r = self.client.get(url)
            self.assertEqual(r.status_code, 404)

        with self.subTest("Test device firmware detail org member (403 forbidden)"):
            self._login("org1_member", "tester")
            url = reverse("upgrader:api_devicefirmware_detail", args=[d1.pk])
            err = "User is not a manager of the organization"
            with self.assertNumQueries(1):
                r = self.client.get(url)
            self.assertEqual(r.status_code, 403)
            self.assertIn(err, r.json()["detail"])
            url = reverse("upgrader:api_devicefirmware_detail", args=[d2.pk])
            with self.assertNumQueries(1):
                r = self.client.get(url)
            self.assertEqual(r.status_code, 403)
            self.assertIn(err, r.json()["detail"])

        with self.subTest("Test device firmware detail org admin"):
            self._login("org_admin", "tester")
            url = reverse("upgrader:api_devicefirmware_detail", args=[d1.pk])
            with self.assertNumQueries(5):
                r = self.client.get(url, {"format": "api"})
            self.assertEqual(r.status_code, 200)
            serializer_detail = self._serialize_device_firmware(device_fw1)
            self.assertEqual(r.data, serializer_detail)
            self.assertContains(r, f"{image1}</option>")
            self.assertNotContains(r, f"{image2}</option>")
            url = reverse("upgrader:api_devicefirmware_detail", args=[d2.pk])
            with self.assertNumQueries(5):
                r = self.client.get(url, {"format": "api"})
            self.assertEqual(r.status_code, 200)
            serializer_detail = self._serialize_device_firmware(device_fw2)
            self.assertEqual(r.data, serializer_detail)
            self.assertContains(r, f"{image2}</option>")
            self.assertNotContains(r, f"{image1}</option>")

    def test_serializer_validation_deactivated_device(self):
        device_fw = self._create_device_firmware()
        device_fw.device.deactivate()
        serializer = DeviceFirmwareSerializer(
            instance=device_fw,
            data={"image": device_fw.image.pk},
            context={"device": device_fw.device},
            partial=True,
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn(
            "Firmware upgrades are not allowed for deactivated devices.",
            str(serializer.errors),
        )


class TestDeviceFirmwareImageViewsTransaction(
    TestAPIUpgraderMixin, TransactionTestCase
):
    def setUp(self):
        self._ensure_default_group_permissions()
        super().setUp()

    def test_disabled_organization_device_firmware_put_as_create(self):
        env = self._create_upgrade_env(device_firmware=False)
        url = reverse("upgrader:api_devicefirmware_detail", args=[env["d1"].pk])
        org = env["category"].organization
        org.is_active = False
        org.save(update_fields=["is_active"])

        with self.subTest("Test org manager cannot create DeviceFirmwareImage"):
            response = self.client.put(
                url,
                data={"image": env["image1a"].pk},
                content_type="application/json",
            )
            # Disabled organizations are excluded from user.organizations_managed,
            # so their managers no longer have access to these resources.
            self.assertEqual(response.status_code, 403)
            self.assertEqual(
                response.data["detail"],
                "User is not a manager of the organization to which the "
                "requested resource belongs.",
            )

        with self.subTest("Test superuser cannot create DeviceFirmwareImage"):
            superuser = self._create_operator(
                username="superuser", email="superuser@test.com", is_superuser=True
            )
            self._login(username=superuser.username)
            response = self.client.put(
                url,
                data={"image": env["image1a"].pk},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 403)
            self.assertEqual(
                response.data["detail"],
                "Firmware upgrades are not allowed for disabled organizations.",
            )

        self.assertEqual(DeviceFirmware.objects.count(), 0)
        self.assertEqual(UpgradeOperation.objects.count(), 0)

    def test_disabled_organization_device_firmware(self):
        device_fw = self._create_device_firmware()
        org = device_fw.device.organization
        org.is_active = False
        org.save(update_fields=["is_active"])
        url = reverse("upgrader:api_devicefirmware_detail", args=[device_fw.device.pk])

        with self.subTest("Test org manager cannot retrieve DeviceFirmwareImage"):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 403)

        with self.subTest("Test org manager cannot update DeviceFirmwareImage"):
            response = self.client.put(
                url,
                data={"image": device_fw.image.pk},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 403)
            self.assertEqual(
                response.data["detail"],
                "User is not a manager of the organization to which the "
                "requested resource belongs.",
            )

        with self.subTest("Test org manager cannot delete DeviceFirmwareImage"):
            response = self.client.delete(url)
            self.assertEqual(response.status_code, 403)
            self.assertEqual(DeviceFirmware.objects.count(), 1)

        superuser = self._create_operator(
            username="superuser", email="superuser@test.com", is_superuser=True
        )
        self._login(username=superuser.username)
        with self.subTest("Test superuser can retrieve DeviceFirmwareImage"):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)

        with self.subTest("Test superuser cannot update DeviceFirmwareImage"):
            response = self.client.put(
                url,
                data={"image": device_fw.image.pk},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 403)

        device_fw.device.deactivate()
        with self.subTest(
            "Test superuser can delete DeviceFirmwareImage of a disabled organization and deactivated device"
        ):
            response = self.client.delete(url)
            self.assertEqual(response.status_code, 204)
            self.assertEqual(DeviceFirmware.objects.count(), 0)


class TestDeviceUpgradeOperationViews(TestAPIUpgraderMixin, TestCase):
    def _serialize_device_upgrade_operation(self, device_uo):
        serializer = DeviceUpgradeOperationSerializer()
        return dict(serializer.to_representation(device_uo))

    def _create_device_uo_multi_env(self):
        org1 = self._get_org()
        org2 = self._create_org(name="New org", slug="new-org")
        cat2 = self._create_category(name="New category2", organization=org2)
        build1 = self._get_build()
        build2 = self._create_build(version="0.2", category=cat2)
        image1 = self._create_firmware_image(build=build1)
        image2 = self._create_firmware_image(build=build2)
        d1 = self._create_device(
            name="device1",
            organization=org1,
            mac_address="00:22:bb:33:cc:44",
            model=image1.boards[0],
        )
        d2 = self._create_device(
            name="device2",
            organization=org2,
            mac_address="00:11:bb:22:cc:33",
            model=image2.boards[0],
        )
        ssh_credentials1 = self._get_credentials(organization=org1)
        ssh_credentials2 = self._get_credentials(organization=org2)
        self._create_config(device=d1)
        self._create_config(device=d2)
        self._create_device_connection(device=d1, credentials=ssh_credentials1)
        self._create_device_connection(device=d2, credentials=ssh_credentials2)
        self._create_device_firmware(
            device=d1, image=image1, upgrade=True, device_connection=False
        )
        self._create_device_firmware(
            device=d2, image=image2, upgrade=True, device_connection=False
        )
        self.assertEqual(UpgradeOperation.objects.count(), 2)
        device_uo1 = UpgradeOperation.objects.get(device=d1)
        device_uo2 = UpgradeOperation.objects.get(device=d2)
        self._create_operator(
            organizations=[org1],
            username="org1_manager",
            email="orgmanager@test.com",
        )
        self._create_operator(username="org1_member", email="orgmember@test.com")
        self._create_operator(
            username="org_admin", email="org_admin@test.com", is_superuser=True
        )
        return d1, d2, device_uo1, device_uo2

    def test_device_uo_list_unauthorized(self):
        device_fw = self._create_device_firmware(upgrade=True)
        client = Client()
        org2 = self._create_org(name="org2", slug="org2")
        OrganizationUser.objects.create(user=self.operator, organization=org2)
        url = reverse(
            "upgrader:api_deviceupgradeoperation_list", args=[device_fw.device.pk]
        )
        with self.subTest(url=url):
            with self.assertNumQueries(1):
                r = client.get(url)
            self.assertEqual(r.status_code, 401)

    def test_device_uo_list_404(self):
        device_pk = uuid.uuid4()
        url = reverse("upgrader:api_deviceupgradeoperation_list", args=[device_pk])
        with self.assertNumQueries(1):
            r = self.client.get(url)
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.json(), {"detail": "device not found"})

    def test_device_uo_list_get(self):
        env = self._create_upgrade_env(upgrade_operation=True)
        device1 = env["d1"]
        self.assertEqual(UpgradeOperation.objects.count(), 2)
        device_uo1 = UpgradeOperation.objects.get(device=device1)

        with self.subTest("Test when device upgrade operations exist"):
            url = reverse("upgrader:api_deviceupgradeoperation_list", args=[device1.pk])
            with self.assertNumQueries(6):
                r = self.client.get(url)
            self.assertEqual(r.status_code, 200)
            serializer_list = self._serialize_device_upgrade_operation(device_uo1)
            self.assertEqual(r.data["results"], [serializer_list])

        with self.subTest("Test when device upgrade operations does not exist"):
            UpgradeOperation.objects.all().delete()
            url = reverse("upgrader:api_deviceupgradeoperation_list", args=[device1.pk])
            with self.assertNumQueries(5):
                r = self.client.get(url)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.data["results"], [])

    def test_device_uo_list_django_filters(self):
        env = self._create_upgrade_env(upgrade_operation=True)
        device1 = env["d1"]
        self.assertEqual(UpgradeOperation.objects.count(), 2)
        device_uo1 = UpgradeOperation.objects.get(device=device1)

        with self.subTest("Test filtering using status"):
            url = reverse("upgrader:api_deviceupgradeoperation_list", args=[device1.pk])
            with self.assertNumQueries(6):
                r = self.client.get(url, {"status": "in-progress"})
            self.assertEqual(r.status_code, 200)
            serializer_list = self._serialize_device_upgrade_operation(device_uo1)
            self.assertEqual(r.data["results"], [serializer_list])
            with self.assertNumQueries(5):
                r = self.client.get(url, {"status": "failed"})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.data["results"], [])

    def test_device_uo_list_multitenancy(self):
        d1, d2, device_uo1, device_uo2 = self._create_device_uo_multi_env()

        with self.subTest("Test device upgrade operation detail org manager"):
            self._login("org1_manager", "tester")
            url = reverse("upgrader:api_deviceupgradeoperation_list", args=[d1.pk])
            with self.assertNumQueries(6):
                r = self.client.get(url)
            self.assertEqual(r.status_code, 200)
            serializer_list = self._serialize_device_upgrade_operation(device_uo1)
            self.assertEqual(r.data["results"], [serializer_list])
            url = reverse("upgrader:api_deviceupgradeoperation_list", args=[d2.pk])
            with self.assertNumQueries(5):
                r = self.client.get(url)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.data["results"], [])

        with self.subTest("Test device upgrade operation org member (403 forbidden)"):
            self._login("org1_member", "tester")
            url = reverse("upgrader:api_deviceupgradeoperation_list", args=[d1.pk])
            err = "User is not a manager of the organization"
            with self.assertNumQueries(2):
                r = self.client.get(url)
            self.assertEqual(r.status_code, 403)
            self.assertIn(err, r.json()["detail"])
            url = reverse("upgrader:api_deviceupgradeoperation_list", args=[d2.pk])
            with self.assertNumQueries(2):
                r = self.client.get(url)
            self.assertEqual(r.status_code, 403)
            self.assertIn(err, r.json()["detail"])

        with self.subTest("Test device upgrade operation org admin"):
            self._login("org_admin", "tester")
            url = reverse("upgrader:api_deviceupgradeoperation_list", args=[d1.pk])
            with self.assertNumQueries(4):
                r = self.client.get(url)
            self.assertEqual(r.status_code, 200)
            serializer_list = self._serialize_device_upgrade_operation(device_uo1)
            self.assertEqual(r.data["results"], [serializer_list])
            url = reverse("upgrader:api_deviceupgradeoperation_list", args=[d2.pk])
            with self.assertNumQueries(4):
                r = self.client.get(url)
            self.assertEqual(r.status_code, 200)
            serializer_list = self._serialize_device_upgrade_operation(device_uo2)
            self.assertEqual(r.data["results"], [serializer_list])


class TestUpgradeOperationViews(TestAPIUpgraderMixin, TestCase):
    def _serialize_upgrade_operation(self, uo, many=False):
        if many:
            serializer = UpgradeOperationSerializer(uo, many=many)
            return serializer.data
        serializer = UpgradeOperationSerializer()
        return dict(serializer.to_representation(uo))

    def _create_upgrade_operation_multi_env(self):
        org1 = self._get_org()
        org2 = self._create_org(name="New org", slug="new-org")
        cat2 = self._create_category(name="New category2", organization=org2)
        build1 = self._get_build()
        build2 = self._create_build(version="0.2", category=cat2)
        image1 = self._create_firmware_image(build=build1)
        image2 = self._create_firmware_image(build=build2)
        d1 = self._create_device(
            name="device1",
            organization=org1,
            mac_address="00:22:bb:33:cc:44",
            model=image1.boards[0],
        )
        d2 = self._create_device(
            name="device2",
            organization=org2,
            mac_address="00:11:bb:22:cc:33",
            model=image2.boards[0],
        )
        ssh_credentials1 = self._get_credentials(organization=org1)
        ssh_credentials2 = self._get_credentials(organization=org2)
        self._create_config(device=d1)
        self._create_config(device=d2)
        self._create_device_connection(device=d1, credentials=ssh_credentials1)
        self._create_device_connection(device=d2, credentials=ssh_credentials2)
        self._create_device_firmware(
            device=d1, image=image1, upgrade=True, device_connection=False
        )
        self._create_device_firmware(
            device=d2, image=image2, upgrade=True, device_connection=False
        )
        self.assertEqual(UpgradeOperation.objects.count(), 2)
        uo1 = UpgradeOperation.objects.get(device=d1)
        uo2 = UpgradeOperation.objects.get(device=d2)
        self._create_operator(
            organizations=[org1],
            username="org1_manager",
            email="orgmanager@test.com",
        )
        self._create_operator(username="org1_member", email="orgmember@test.com")
        self._create_operator(
            username="org_admin", email="org_admin@test.com", is_superuser=True
        )
        return d1, d2, image1, image2, uo1, uo2

    def _assert_uo_list_django_filters(self, query_num, uo, filter_params={}):
        url = reverse("upgrader:api_upgradeoperation_list")
        with self.assertNumQueries(query_num):
            r = self.client.get(url, filter_params)
            self.assertEqual(r.status_code, 200)
            serializer_list = self._serialize_upgrade_operation(uo)
            self.assertEqual(r.data["results"], [serializer_list])

    def test_uo_list_unauthorized(self):
        self._create_device_firmware(upgrade=True)
        client = Client()
        org2 = self._create_org(name="org2", slug="org2")
        OrganizationUser.objects.create(user=self.operator, organization=org2)
        url = reverse("upgrader:api_upgradeoperation_list")
        with self.subTest(url=url):
            with self.assertNumQueries(0):
                r = client.get(url)
            self.assertEqual(r.status_code, 401)

    def test_uo_detail_unauthorized(self):
        device_fw = self._create_device_firmware(upgrade=True)
        client = Client()
        org2 = self._create_org(name="org2", slug="org2")
        OrganizationUser.objects.create(user=self.operator, organization=org2)
        url = reverse(
            "upgrader:api_upgradeoperation_detail", args=[device_fw.device.pk]
        )
        with self.subTest(url=url):
            with self.assertNumQueries(0):
                r = client.get(url)
            self.assertEqual(r.status_code, 401)

    def test_uo_detail_404(self):
        device_pk = uuid.uuid4()
        url = reverse("upgrader:api_upgradeoperation_detail", args=[device_pk])
        with self.assertNumQueries(4):
            r = self.client.get(url)
        self.assertEqual(r.status_code, 404)

    def test_uo_list_get(self):
        self._create_upgrade_env(upgrade_operation=True)
        self.assertEqual(UpgradeOperation.objects.count(), 2)
        uo_qs = UpgradeOperation.objects.order_by("-created")

        with self.subTest("Test when upgrade operations exist"):
            url = reverse("upgrader:api_upgradeoperation_list")
            with self.assertNumQueries(5):
                r = self.client.get(url)
            self.assertEqual(r.status_code, 200)
            serializer_list = self._serialize_upgrade_operation(uo_qs, many=True)
            self.assertEqual(r.data["results"], serializer_list)

        with self.subTest("Test when upgrade operations does not exist"):
            UpgradeOperation.objects.all().delete()
            url = reverse("upgrader:api_upgradeoperation_list")
            with self.assertNumQueries(4):
                r = self.client.get(url)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.data["results"], [])

    def test_uo_detail_get(self):
        self._create_upgrade_env(upgrade_operation=True)
        self.assertEqual(UpgradeOperation.objects.count(), 2)
        uo1 = UpgradeOperation.objects.first()

        with self.subTest("Test when upgrade operations exist"):
            url = reverse("upgrader:api_upgradeoperation_detail", args=[uo1.pk])
            with self.assertNumQueries(4):
                r = self.client.get(url)
            self.assertEqual(r.status_code, 200)
            serializer_list = self._serialize_upgrade_operation(uo1)
            self.assertEqual(r.data, serializer_list)
            self.assertEqual(r.data["is_persistent"], uo1.is_persistent)
            self.assertEqual(r.data["retry_count"], uo1.retry_count)
            self.assertEqual(r.data["next_retry_at"], None)

    def test_list_filters_pending(self):
        env = self._create_upgrade_env(upgrade_operation=True)
        pending = UpgradeOperation.objects.create(
            device=env["d1"],
            image=env["image2a"],
            status="pending",
            is_persistent=True,
        )
        url = reverse("upgrader:api_upgradeoperation_list")
        r = self.client.get(url, {"status": "pending"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.data["results"]), 1)
        self.assertEqual(r.data["results"][0]["id"], str(pending.pk))

    def test_uo_list_django_filters(self):
        d1, d2, image1, image2, uo1, uo2 = self._create_upgrade_operation_multi_env()
        self.assertEqual(UpgradeOperation.objects.count(), 2)
        self._login("org_admin", "tester")

        with self.subTest("Test filtering using organization id"):
            self._assert_uo_list_django_filters(
                4, uo1, {"device__organization": d1.organization_id}
            )
            self._assert_uo_list_django_filters(
                4, uo2, {"device__organization": d2.organization_id}
            )

        with self.subTest("Test filtering using organization slug"):
            self._assert_uo_list_django_filters(
                3, uo1, {"device__organization__slug": d1.organization.slug}
            )
            self._assert_uo_list_django_filters(
                3, uo2, {"device__organization__slug": d2.organization.slug}
            )

        with self.subTest("Test filtering using device id"):
            self._assert_uo_list_django_filters(3, uo1, {"device": d1.pk})
            self._assert_uo_list_django_filters(3, uo2, {"device": d2.pk})

        with self.subTest("Test filtering using image id"):
            self._assert_uo_list_django_filters(3, uo1, {"image": image1.pk})
            self._assert_uo_list_django_filters(3, uo2, {"image": image2.pk})

        with self.subTest("Test filtering using status"):
            uo2.status = "failed"
            uo2.full_clean()
            uo2.save()
            self._assert_uo_list_django_filters(3, uo1, {"status": "in-progress"})
            self._assert_uo_list_django_filters(3, uo2, {"status": "failed"})

    def test_uo_list_detail_multitenancy(self):
        _, _, _, _, uo1, uo2 = self._create_upgrade_operation_multi_env()

        with self.subTest("Test upgrade operation list org manager"):
            self._login("org1_manager", "tester")
            url = reverse("upgrader:api_upgradeoperation_list")
            with self.assertNumQueries(5):
                r = self.client.get(url)
            self.assertEqual(r.status_code, 200)
            serializer_list = self._serialize_upgrade_operation(uo1)
            self.assertEqual(r.data["results"], [serializer_list])

        with self.subTest("Test upgrade operation detail org manager"):
            self._login("org1_manager", "tester")
            url = reverse("upgrader:api_upgradeoperation_detail", args=[uo1.pk])
            with self.assertNumQueries(4):
                r = self.client.get(url)
            self.assertEqual(r.status_code, 200)
            serializer_detail = self._serialize_upgrade_operation(uo1)
            self.assertEqual(r.data, serializer_detail)
            url = reverse("upgrader:api_upgradeoperation_detail", args=[uo2.pk])
            with self.assertNumQueries(4):
                r = self.client.get(url)
            self.assertEqual(r.status_code, 404)

        with self.subTest("Test upgrade operation list org member (403 forbidden)"):
            self._login("org1_member", "tester")
            url = reverse("upgrader:api_upgradeoperation_list")
            err = "User is not a manager of the organization"
            with self.assertNumQueries(1):
                r = self.client.get(url)
            self.assertEqual(r.status_code, 403)
            self.assertIn(err, r.json()["detail"])

        with self.subTest("Test upgrade operation detail org member (403 forbidden)"):
            self._login("org1_member", "tester")
            url = reverse("upgrader:api_upgradeoperation_detail", args=[uo1.pk])
            err = "User is not a manager of the organization"
            with self.assertNumQueries(1):
                r = self.client.get(url)
            self.assertEqual(r.status_code, 403)
            self.assertIn(err, r.json()["detail"])
            url = reverse("upgrader:api_upgradeoperation_detail", args=[uo2.pk])
            with self.assertNumQueries(1):
                r = self.client.get(url)
            self.assertEqual(r.status_code, 403)
            self.assertIn(err, r.json()["detail"])

        with self.subTest("Test upgrade operation list org admin"):
            # The org admin can view upgrade
            # operations for both organizations.
            uo_qs = UpgradeOperation.objects.order_by("-created")
            self._login("org_admin", "tester")
            url = reverse("upgrader:api_upgradeoperation_list")
            with self.assertNumQueries(3):
                r = self.client.get(url)
            self.assertEqual(r.status_code, 200)
            serializer_list = self._serialize_upgrade_operation(uo_qs, many=True)
            self.assertEqual(r.data["results"], serializer_list)
            url = reverse("upgrader:api_upgradeoperation_list")
            with self.assertNumQueries(3):
                r = self.client.get(url)
            self.assertEqual(r.status_code, 200)
            serializer_list = self._serialize_upgrade_operation(uo_qs, many=True)
            self.assertEqual(r.data["results"], serializer_list)


class TestOrgAPIMixin(TestAPIUpgraderMixin, TestCase):
    def _serialize_build(self, build):
        serializer = BuildSerializer()
        return dict(serializer.to_representation(build))

    def test_user_multiple_organizations(self):
        org2 = self._create_org(name="New org", slug="new-org")
        self._create_operator(
            organizations=[self.org, org2],
            username="operator2",
            email="operator2@test.com",
        )

        self._create_build(version="1.0", organization=self.org)
        self._create_build(version="2.0", organization=org2)

        url = reverse("upgrader:api_build_list")

        self._login("operator2", "tester")
        serialized_list = [
            self._serialize_build(build)
            for build in Build.objects.all().order_by("-created")
        ]
        with self.assertNumQueries(5):
            r = self.client.get(url)
        self.assertEqual(r.data["results"], serialized_list)
        self.assertEqual(r.status_code, 200)


class TestApiMisc(TestAPIUpgraderMixin, TestCase):
    def test_api_docs(self):
        url = reverse("schema-swagger-ui")

        with self.subTest("not authenticated"):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 403)

        with self.subTest("authenticated"):
            self._create_operator(
                username="admin", email="admin@test.com", is_superuser=True
            )
            self._login("admin", "tester")
            response = self.client.get(url)
            self.assertEqual(response.status_code, 403)

    def test_upgrade_operation_cancel_success(self):
        """Test successful cancellation of an upgrade operation"""
        env = self._create_upgrade_env(upgrade_operation=True, organization=self.org)
        device = env["d1"]
        image = env["image2a"]
        operation = UpgradeOperation.objects.create(
            device=device, image=image, status="in-progress", progress=30
        )
        url = reverse(
            "upgrader:api_upgradeoperation_cancel",
            kwargs={"pk": operation.pk},
        )
        response = self.client.post(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("message", response.data)
        operation.refresh_from_db()
        self.assertEqual(operation.status, "cancelled")
        self.assertIn("cancelled by user", operation.log)

    def test_cancel_upgrade_after_reflashing(self):
        """Test cancellation when upgrade has progressed too far"""
        env = self._create_upgrade_env(upgrade_operation=True, organization=self.org)
        device = env["d1"]
        image = env["image2a"]
        operation = UpgradeOperation.objects.create(
            device=device, image=image, status="in-progress", progress=80
        )
        url = reverse(
            "upgrader:api_upgradeoperation_cancel",
            kwargs={"pk": operation.pk},
        )
        response = self.client.post(url)
        self.assertEqual(response.status_code, 409)
        self.assertIn("firmware reflashing has already started", response.data["error"])

    def test_upgrade_operation_cancel_not_found(self):
        """Test cancellation of a non-existent operation"""
        url = reverse(
            "upgrader:api_upgradeoperation_cancel",
            kwargs={"pk": "00000000-0000-0000-0000-000000000000"},
        )
        response = self.client.post(url)
        self.assertEqual(response.status_code, 404)
        self.assertIn("not found", response.data["error"])

    def test_upgrade_operation_cancel_allowed_for_deactivated_device(self):
        env = self._create_upgrade_env(upgrade_operation=True, organization=self.org)
        device = env["d1"]
        operation = UpgradeOperation.objects.create(
            device=device, image=env["image2a"], status="in-progress", progress=30
        )
        device.deactivate()
        url = reverse(
            "upgrader:api_upgradeoperation_cancel", kwargs={"pk": operation.pk}
        )
        response = self.client.post(url)
        self.assertEqual(response.status_code, 200)
        operation.refresh_from_db()
        self.assertEqual(operation.status, "cancelled")

    def test_cancel_pending(self):
        env = self._create_upgrade_env(upgrade_operation=True, organization=self.org)
        operation = UpgradeOperation.objects.create(
            device=env["d1"],
            image=env["image2a"],
            status="pending",
            is_persistent=True,
        )
        url = reverse(
            "upgrader:api_upgradeoperation_cancel", kwargs={"pk": operation.pk}
        )
        response = self.client.post(url)
        self.assertEqual(response.status_code, 200)
        operation.refresh_from_db()
        self.assertEqual(operation.status, "cancelled")

    def test_upgrade_operation_cancel_allowed_for_disabled_org_device(self):
        env = self._create_upgrade_env(upgrade_operation=True, organization=self.org)
        device = env["d2"]
        operation = UpgradeOperation.objects.create(
            device=device, image=env["image2b"], status="in-progress", progress=30
        )
        deactivated_device = env["d1"]
        deactivated_operation = UpgradeOperation.objects.create(
            device=deactivated_device,
            image=env["image2a"],
            status="in-progress",
            progress=30,
        )
        org = device.organization
        org.is_active = False
        org.save(update_fields=["is_active"])
        self._login(self._get_admin().username)

        with self.subTest(
            "Superuser can cancel for an active device in a disabled organization"
        ):
            self.assertEqual(device.is_deactivated(), False)
            url = reverse(
                "upgrader:api_upgradeoperation_cancel", kwargs={"pk": operation.pk}
            )
            response = self.client.post(url)
            self.assertEqual(response.status_code, 200)
            operation.refresh_from_db()
            self.assertEqual(operation.status, "cancelled")

        with self.subTest(
            "Superuser can cancel for a deactivated device in a disabled organization"
        ):
            deactivated_device.deactivate()
            url = reverse(
                "upgrader:api_upgradeoperation_cancel",
                kwargs={"pk": deactivated_operation.pk},
            )
            response = self.client.post(url)
            self.assertEqual(response.status_code, 200)
            deactivated_operation.refresh_from_db()
            self.assertEqual(deactivated_operation.status, "cancelled")

    def test_cancel_terminal(self):
        env = self._create_upgrade_env(upgrade_operation=True, organization=self.org)
        operation = UpgradeOperation.objects.create(
            device=env["d1"],
            image=env["image2a"],
            status="success",
        )
        url = reverse(
            "upgrader:api_upgradeoperation_cancel", kwargs={"pk": operation.pk}
        )
        response = self.client.post(url)
        self.assertEqual(response.status_code, 409)

    def test_batch_serializer_allows_idle_persistence_update(self):
        env = self._create_upgrade_env()
        env["build2"].batch_upgrade(firmwareless=False)
        batch = BatchUpgradeOperation.objects.get(build=env["build2"])
        self.assertEqual(batch.status, "idle")
        serializer = BatchUpgradeOperationSerializer(
            batch, data={"is_persistent": not batch.is_persistent}, partial=True
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        serializer.save()

    def test_batch_serializer_rejects_persistence_update(self):
        env = self._create_upgrade_env()
        env["build2"].batch_upgrade(firmwareless=False)
        batch = BatchUpgradeOperation.objects.get(build=env["build2"])
        batch.status = "in-progress"
        batch.save(update_fields=["status"])
        serializer = BatchUpgradeOperationSerializer(
            batch, data={"is_persistent": not batch.is_persistent}, partial=True
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("is_persistent", serializer.errors)


class TestFirmwareDownloadPermissions(
    FirmwareDownloadPermissionTestMixin, TestAPIUpgraderMixin, TestCase
):
    expected_queries = {
        "unauthenticated": 1,
        "no_permissions": 5,
        "authenticated_no_permission": 5,
        "different_org": 5,
        "staff_no_permissions": 5,
        "staff_different_org": 4,
        "staff_with_permission": 9,
        "operator_same_org": 8,
        "superuser": 3,
    }

    def get_download_url(self):
        """Return the API firmware download URL"""
        return reverse(
            "upgrader:api_firmware_download",
            args=[self.image.build.pk, self.image.pk],
        )
