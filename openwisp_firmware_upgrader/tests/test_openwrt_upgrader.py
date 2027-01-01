import io
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from functools import partial
from time import sleep
from unittest.mock import patch

from billiard import Queue
from celery.exceptions import Retry, SoftTimeLimitExceeded
from django.test import TransactionTestCase
from django.utils import timezone
from paramiko.ssh_exception import NoValidConnectionsError, SSHException

from openwisp_controller.connection.connectors.exceptions import CommandFailedException
from openwisp_controller.connection.connectors.openwrt.ssh import (
    OpenWrt as OpenWrtSshConnector,
)
from openwisp_controller.connection.exceptions import NoWorkingDeviceConnectionError
from openwisp_controller.connection.tests.utils import SshServer
from openwisp_utils.tests import catch_signal

from ..exceptions import UpgradeCancelled
from ..signals import firmware_upgrader_log_updated
from ..swapper import load_model, swapper_load_model
from ..tasks import upgrade_firmware
from ..upgraders.openwrt import OpenWrt
from ..utils import UpgradeProgress
from ..websockets import UpgradeProgressPublisher
from .base import TestUpgraderMixin, spy_mock, time_travel

DeviceFirmware = load_model("DeviceFirmware")
DeviceConnection = swapper_load_model("connection", "DeviceConnection")
Device = swapper_load_model("config", "Device")


TEST_CHECKSUM = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def mocked_exec_upgrade_not_needed(command, exit_codes=None):
    cases = {
        f"test -f {OpenWrt.CHECKSUM_FILE}": ["", 0],
        f"cat {OpenWrt.CHECKSUM_FILE}": [TEST_CHECKSUM, 0],
    }
    # Handle the UUID command dynamically
    if command == "uci get openwisp.http.uuid":
        device_fw = DeviceFirmware.objects.order_by("created").last()
        if device_fw:
            return [str(device_fw.device.pk).replace("-", ""), 0]
    return cases[command]


def mocked_exec_upgrade_success(
    command, exit_codes=None, timeout=None, raise_unexpected_exit=None
):
    defaults = ["", 0]
    _sysupgrade = OpenWrt._SYSUPGRADE
    _checksum = OpenWrt.CHECKSUM_FILE
    cases = {
        "rm -rf /tmp/opkg-lists/": defaults,
        "sync && echo 3 > /proc/sys/vm/drop_caches": defaults,
        "cat /proc/meminfo | grep MemAvailable": ["MemAvailable:      66984 kB", 0],
        f"test -f {_checksum}": defaults,
        f"cat {_checksum}": defaults,
        "mkdir -p /etc/openwisp": defaults,
        f"echo {TEST_CHECKSUM} > {_checksum}": defaults,
        f"{_sysupgrade} --help": ["--test", 1],
        "rm /etc/openwisp/checksum 2> /dev/null": defaults,
        # used in memory check tests
        "test -f /sbin/wifi && /sbin/wifi down": defaults,
        "test -f /sbin/wifi && /sbin/wifi up": defaults,
    }

    # Handle service control commands for cancellation tests
    services = [
        "uhttpd",
        "dnsmasq",
        "openwisp_config",
        "openwisp-config",
        "openwisp-monitoring",
        "cron",
        "rpcd",
        "rssileds",
        "odhcpd",
        "log",
    ]
    for service in services:
        initd = f"/etc/init.d/{service}"
        cases[f"test -f {initd} && {initd} stop"] = defaults
        cases[f"test -f {initd} && {initd} start"] = defaults

    # Handle the UUID command dynamically
    if command == "uci get openwisp.http.uuid":
        device_fw = DeviceFirmware.objects.order_by("created").last()
        if device_fw:
            return [str(device_fw.device.pk), 0]
    if command.startswith(f"{_sysupgrade} --test /tmp/openwrt-"):
        return defaults
    if command.startswith(f"{_sysupgrade} -v -c /tmp/openwrt-"):
        return [
            (
                "Image metadata not found\n"
                "Reading partition table from bootdisk...\n"
                "Reading partition table from image...\n"
            ),
            -1,
        ]
    try:
        return cases[command]
    except KeyError:
        raise CommandFailedException()


def mocked_exec_uuid_mismatch(command, exit_codes=None, timeout=None):
    if command == "uci get openwisp.http.uuid":
        return ["93e76d30-8bfd-4db1-9a24-9875098c9e61", 0]
    return mocked_exec_upgrade_success(command, exit_codes, timeout)


def mocked_exec_uuid_not_found(command, exit_codes=None, timeout=None):
    if command == "uci get openwisp.http.uuid":
        return [
            "",
            1,
        ]  # Return empty output with exit code 1 to simulate UUID not found
    return mocked_exec_upgrade_success(command, exit_codes, timeout)


def mocked_sysupgrade_failure(command, exit_codes=None, timeout=None):
    if command.startswith(f"{OpenWrt._SYSUPGRADE} -v -c"):
        raise CommandFailedException(
            "Invalid image type\nImage check 'platform_check_image' failed."
        )
    return mocked_exec_upgrade_success(command, exit_codes, timeout)


def mocked_sysupgrade_test_failure(command, exit_codes=None, timeout=None):
    if command.startswith(f"{OpenWrt._SYSUPGRADE} --test"):
        raise CommandFailedException("Invalid image type")
    return mocked_exec_upgrade_success(command, exit_codes, timeout)


def mocked_exec_upgrade_memory_success(
    command, exit_codes=None, timeout=None, raise_unexpected_exit=None
):
    global _mock_memory_success_called
    if command.startswith("test -f /etc/init.d/"):
        return ["", 0]
    elif (
        not _mock_memory_success_called
        and command == "cat /proc/meminfo | grep MemAvailable"
    ):
        _mock_memory_success_called = True
        return ["MemAvailable:      0 kB", 0]
    return mocked_exec_upgrade_success(
        command, exit_codes, timeout, raise_unexpected_exit
    )


def mocked_exec_upgrade_memory_success_legacy(
    command, exit_codes=None, timeout=None, raise_unexpected_exit=None
):
    global _mock_memory_success_called
    if command == "cat /proc/meminfo | grep MemAvailable":
        return ["", 1]
    elif command == "cat /proc/meminfo | grep MemFree":
        if not _mock_memory_success_called:
            _mock_memory_success_called = True
            return ["MemFree:      0 kB", 0]
        else:
            return ["MemFree:      66984 kB", 0]
    return mocked_exec_upgrade_memory_success(
        command, exit_codes, timeout, raise_unexpected_exit
    )


def mocked_exec_upgrade_memory_failure(
    command, exit_codes=None, timeout=None, raise_unexpected_exit=None
):
    if command == "cat /proc/meminfo | grep MemAvailable":
        return ["MemAvailable:      0 kB", 0]
    return mocked_exec_upgrade_memory_success(
        command, exit_codes, timeout, raise_unexpected_exit
    )


def mocked_exec_upgrade_memory_aborted(
    command, exit_codes=None, timeout=None, raise_unexpected_exit=None
):
    if command.startswith(f"{OpenWrt._SYSUPGRADE} --test"):
        raise CommandFailedException("Invalid image type")
    return mocked_exec_upgrade_memory_success(command, exit_codes=None, timeout=None)


def mocked_exec_upgrade_success_false_positives(
    command,
    exit_codes=None,
    timeout=None,
    raise_unexpected_exit=None,
    options='"save_partitions": 1',
    error_suffix="",
):
    if command.startswith(f"{OpenWrt._SYSUPGRADE} -v -c /tmp/openwrt-"):
        filename = command.split()[-1].split("/")[-1]
        raise CommandFailedException(
            "Command failed: ubus call system sysupgrade "
            '{ "prefix": "\/tmp\/root", '
            f'"path": "\/tmp\/{filename}", '
            '"backup": "\/tmp\/sysupgrade.tgz", '
            '"command": "\/lib\/upgrade\/do_stage2", '
            f'"options": {{ {options} }} }} '
            "(Connection failed)"
            f"{error_suffix}"
        )
    return mocked_exec_upgrade_success(
        command, exit_codes, timeout, raise_unexpected_exit
    )


def connect_fail_on_write_checksum_pre_action(*args, **kwargs):
    if connect_fail_on_write_checksum.mock.call_count >= 3:
        raise NoValidConnectionsError(errors={"127.0.0.1": "mocked error"})


_mock_memory_success_called = False
connect_fail_on_write_checksum = spy_mock(
    OpenWrtSshConnector.connect, connect_fail_on_write_checksum_pre_action
)


class TestOpenwrtUpgrader(TestUpgraderMixin, TransactionTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.mock_ssh_server = SshServer(
            {"root": cls._TEST_RSA_PRIVATE_KEY_PATH}
        ).__enter__()
        cls.ssh_server.port = cls.mock_ssh_server.port

    @classmethod
    def tearDownClass(cls):
        cls.mock_ssh_server.__exit__()

    def _trigger_upgrade(self, upgrade=True, exception=None, organization=None):
        credentials_options = {"port": self.ssh_server.port}
        if organization:
            credentials_options["organization"] = organization
        ckey = self._create_credentials_with_key(**credentials_options)
        device_conn = self._create_device_connection(credentials=ckey)
        build = self._create_build(organization=device_conn.device.organization)
        image = self._create_firmware_image(build=build)
        output = io.StringIO()
        task_signature = None
        try:
            with redirect_stdout(output):
                device_fw = self._create_device_firmware(
                    image=image,
                    device=device_conn.device,
                    device_connection=False,
                    upgrade=upgrade,
                )
        except Exception as e:
            if exception and isinstance(e, exception):
                device_fw = DeviceFirmware.objects.order_by("created").last()
                if hasattr(e, "sig"):
                    task_signature = e.sig
            else:
                raise e
        else:
            if exception:
                self.fail(f"{exception.__name__} not raised")

        if not upgrade:
            return device_fw, device_conn, output

        device_conn.refresh_from_db()
        device_fw.refresh_from_db()
        self.assertEqual(device_fw.image.upgradeoperation_set.count(), 1)
        upgrade_op = device_fw.image.upgradeoperation_set.first()
        return device_fw, device_conn, upgrade_op, output, task_signature

    @patch("scp.SCPClient.putfo")
    @patch.object(OpenWrt, "RECONNECT_DELAY", 0)
    @patch.object(OpenWrt, "RECONNECT_RETRY_DELAY", 0)
    @patch("billiard.Process.is_alive", return_value=True)
    @patch.object(OpenWrt, "exec_command", side_effect=mocked_exec_uuid_mismatch)
    def test_verify_device_uuid_mismatch(self, exec_command, is_alive, putfo):
        device_fw, device_conn, upgrade_op, output, _ = self._trigger_upgrade()
        self.assertTrue(device_conn.is_working)
        self.assertEqual(upgrade_op.status, "aborted")
        self.assertEqual(exec_command.call_count, 1)
        uuid = "93e76d30-8bfd-4db1-9a24-9875098c9e61"
        lines = [
            "Connection successful, starting upgrade...",
            f"Device UUID mismatch: expected {device_fw.device.pk}, found {uuid} in device configuration",
        ]
        for line in lines:
            self.assertIn(line, upgrade_op.log)
        self.assertFalse(device_fw.installed)

    @patch("scp.SCPClient.putfo")
    @patch.object(OpenWrt, "RECONNECT_DELAY", 0)
    @patch.object(OpenWrt, "RECONNECT_RETRY_DELAY", 0)
    @patch("billiard.Process.is_alive", return_value=True)
    @patch.object(OpenWrt, "exec_command", side_effect=mocked_exec_uuid_not_found)
    def test_verify_device_uuid_not_found(self, exec_command, is_alive, putfo):
        device_fw, device_conn, upgrade_op, output, _ = self._trigger_upgrade()
        self.assertTrue(device_conn.is_working)
        self.assertEqual(upgrade_op.status, "aborted")
        self.assertEqual(exec_command.call_count, 1)
        lines = [
            "Connection successful, starting upgrade...",
            "Could not read device UUID from configuration",
        ]
        for line in lines:
            self.assertIn(line, upgrade_op.log)
        self.assertFalse(device_fw.installed)

    @patch("scp.SCPClient.putfo")
    @patch.object(OpenWrt, "RECONNECT_DELAY", 0)
    @patch.object(OpenWrt, "RECONNECT_RETRY_DELAY", 0)
    @patch("billiard.Process.is_alive", return_value=True)
    @patch.object(OpenWrt, "exec_command", side_effect=mocked_sysupgrade_test_failure)
    def test_image_test_failed(self, exec_command, is_alive, putfo):
        device_fw, device_conn, upgrade_op, output, _ = self._trigger_upgrade()
        self.assertTrue(device_conn.is_working)
        self.assertEqual(exec_command.call_count, 7)
        putfo.assert_called_once()
        self.assertEqual(upgrade_op.status, "aborted")
        self.assertIn("Invalid image type", upgrade_op.log)
        self.assertFalse(device_fw.installed)

    @patch.object(
        OpenWrt,
        "exec_command",
        side_effect=mocked_exec_upgrade_not_needed,
    )
    def test_upgrade_not_needed(self, mocked):
        device_fw, device_conn, upgrade_op, output, _ = self._trigger_upgrade()
        self.assertTrue(device_conn.is_working)
        self.assertEqual(mocked.call_count, 3)
        self.assertEqual(upgrade_op.status, "success")
        self.assertIn("upgrade not needed", upgrade_op.log)
        self.assertTrue(device_fw.installed)

    @patch("scp.SCPClient.putfo")
    @patch.object(OpenWrt, "RECONNECT_DELAY", 0)
    @patch.object(OpenWrt, "RECONNECT_RETRY_DELAY", 0)
    @patch("billiard.Process.is_alive", return_value=True)
    @patch.object(OpenWrt, "exec_command", side_effect=mocked_exec_upgrade_success)
    def test_upgrade_success(self, exec_command, is_alive, putfo):
        device_fw, device_conn, upgrade_op, output, _ = self._trigger_upgrade()
        self.assertTrue(device_conn.is_working)
        # should be called 6 times but 1 time is
        # executed in a subprocess and not caught by mock
        self.assertEqual(upgrade_op.status, "success")
        self.assertEqual(exec_command.call_count, 9)
        self.assertEqual(putfo.call_count, 1)
        self.assertEqual(is_alive.call_count, 1)
        self.assertRegex(
            upgrade_op.log,
            r"Upgrade completed successfully\.\nAttempt succeeded at .* UTC\.$",
        )
        lines = [
            "Image checksum file found",
            "Checksum different, proceeding",
            "Device identity verified successfully",
            "Upgrade operation in progress",
            "Trying to reconnect to device at 127.0.0.1 (attempt n.1)",
            "Connected! Writing checksum",
        ]
        for line in lines:
            self.assertIn(line, upgrade_op.log)
        self.assertTrue(device_fw.installed)

    @patch.object(OpenWrt, "_call_reflash_command")
    @patch("scp.SCPClient.putfo")
    @patch.object(OpenWrt, "RECONNECT_DELAY", 0)
    @patch.object(OpenWrt, "RECONNECT_RETRY_DELAY", 0)
    @patch.object(OpenWrt, "exec_command", side_effect=mocked_exec_upgrade_success)
    @patch.object(OpenWrtSshConnector, "connect", connect_fail_on_write_checksum)
    def test_cant_reconnect_on_write_checksum(self, exec_command, putfo, *args):
        start_time = timezone.now()
        with redirect_stderr(io.StringIO()):
            device_fw, device_conn, upgrade_op, output, _ = self._trigger_upgrade()
        self.assertEqual(exec_command.call_count, 7)
        self.assertEqual(putfo.call_count, 1)
        self.assertEqual(connect_fail_on_write_checksum.mock.call_count, 12)
        self.assertEqual(upgrade_op.status, "failed")
        failure_reason = (
            "The system has given up because the device did not reconnect after "
            "the upgrade. The firmware image may have been flashed, but this "
            "could not be verified. On-site inspection is recommended."
        )
        lines = [
            "Checksum different, proceeding",
            "Upgrade operation in progress",
            "Trying to reconnect to device at 127.0.0.1 (attempt n.1)",
            "Device not reachable yet",
            failure_reason,
        ]
        for line in lines:
            self.assertIn(line, upgrade_op.log)
        self.assertTrue(device_fw.installed)
        self.assertFalse(device_conn.is_working)
        self.assertEqual(device_conn.failure_reason, failure_reason)
        self.assertTrue(device_conn.last_attempt > start_time)

    @patch("scp.SCPClient.putfo")
    @patch.object(OpenWrt, "exec_command", side_effect=mocked_exec_upgrade_success)
    @timezone.override("Asia/Tokyo")  # Catch accidental use of local time (UTC+9).
    @patch("openwisp_firmware_upgrader.upgraders.openwrt.sleep")
    @patch("openwisp_firmware_upgrader.tasks.logger.warning")
    def test_timeout_after_flashing(self, mocked_warning, mocked_sleep, *args):
        start = datetime(2026, 12, 30, 14, 25, tzinfo=UTC)

        def timeout(seconds):
            timezone.now.return_value = start + timedelta(minutes=7)
            raise SoftTimeLimitExceeded()

        mocked_sleep.side_effect = timeout
        with time_travel(start), catch_signal(firmware_upgrader_log_updated) as handler:
            device_fw, device_conn, upgrade_op, output, _ = self._trigger_upgrade()
        self.assertEqual(upgrade_op.status, "failed")
        self.assertEqual(upgrade_op.progress, UpgradeProgress.REFLASHING)
        self.assertIn("SSH connection closed, will wait", upgrade_op.log)
        message = (
            "Operation timed out before the upgrade could be verified. "
            "The firmware may have been flashed, check the device to "
            "confirm the outcome."
        )
        lines = upgrade_op.log.splitlines()
        self.assertEqual(lines[0], "Attempt started at 2026-12-30 14:25:00 UTC.")
        self.assertEqual(
            lines[-2:], [message, "Attempt ended at 2026-12-30 14:32:00 UTC."]
        )
        self.assertEqual(handler.call_args.kwargs["line"], message)
        self.assertNotIn("SoftTimeLimitExceeded", upgrade_op.log)
        self.assertIsNone(upgrade_op.claimed_at)
        self.assertFalse(device_fw.installed)
        mocked_warning.assert_called_once_with(
            "SoftTimeLimitExceeded raised in upgrade_firmware task"
        )

    @patch.object(OpenWrt, "_test_checksum", side_effect=SoftTimeLimitExceeded())
    @patch.object(OpenWrt, "exec_command", side_effect=mocked_exec_upgrade_success)
    @patch("openwisp_firmware_upgrader.tasks.logger.warning")
    def test_timeout_before_flashing(self, mocked_warning, *args):
        device_fw, device_conn, upgrade_op, output, _ = self._trigger_upgrade()
        self.assertEqual(upgrade_op.status, "failed")
        self.assertEqual(upgrade_op.progress, UpgradeProgress.DEVICE_VERIFIED)
        self.assertRegex(
            upgrade_op.log, r"\nOperation timed out\.\nAttempt ended at .* UTC\.$"
        )
        self.assertNotIn("SoftTimeLimitExceeded", upgrade_op.log)
        self.assertFalse(device_fw.installed)
        mocked_warning.assert_called_once_with(
            "SoftTimeLimitExceeded raised in upgrade_firmware task"
        )

    @patch("scp.SCPClient.putfo")
    @patch.object(OpenWrt, "RECONNECT_DELAY", 0)
    @patch.object(OpenWrt, "RECONNECT_RETRY_DELAY", 0)
    @patch.object(upgrade_firmware, "max_retries", 1)
    @patch.object(OpenWrt, "exec_command", side_effect=mocked_exec_upgrade_success)
    @patch.object(
        DeviceConnection,
        "get_working_connection",
        side_effect=NoWorkingDeviceConnectionError(connection=DeviceConnection()),
    )
    @patch.object(UpgradeProgressPublisher, "publish_operation_update")
    def test_connection_failure(
        self, publish, get_working_connection, exec_command, putfo
    ):
        (
            device_fw,
            device_conn,
            upgrade_op,
            output,
            task_signature,
        ) = self._trigger_upgrade(exception=Retry)
        publish.assert_called_once()
        self.assertEqual(publish.call_args.args[0]["log"], upgrade_op.log)
        self.assertRegex(upgrade_op.log, r"retried soon\.\nAttempt ended at .* UTC\.$")
        # retry once for testing purposes
        task_signature.replace().delay()
        upgrade_op.refresh_from_db()
        self.assertEqual(upgrade_op.log.count("Attempt started at"), 2)
        self.assertEqual(upgrade_op.log.count("Attempt ended at"), 2)
        self.assertEqual(publish.call_args.args[0]["log"], upgrade_op.log)
        self.assertFalse(device_conn.is_working)
        self.assertEqual(exec_command.call_count, 0)
        self.assertEqual(putfo.call_count, 0)
        self.assertEqual(get_working_connection.call_count, 2)
        self.assertEqual(upgrade_op.status, "unavailable")
        device_conn_error = (
            "Failed to establish connection with the device,"
            " tried all DeviceConnections."
        )
        lines = [
            (
                f"Failed to connect with {device_fw.device} using {device_conn.credentials}."
                f" Error: {device_conn.failure_reason}"
            ),
            f"Detected a recoverable failure: {device_conn_error}",
            "The upgrade operation will be retried soon.",
            f"Max retries exceeded. Could not connect to the device: {device_conn_error}",
        ]
        for line in lines:
            self.assertIn(line, upgrade_op.log)
        self.assertFalse(device_fw.installed)

    @patch("scp.SCPClient.putfo")
    @patch.object(OpenWrt, "RECONNECT_DELAY", 0)
    @patch.object(OpenWrt, "RECONNECT_RETRY_DELAY", 0)
    @patch.object(upgrade_firmware, "max_retries", 0)
    @patch.object(
        OpenWrtSshConnector,
        "connect",
        side_effect=[
            SSHException("Connection failed"),
            SSHException("Authentication failed"),
        ],
    )
    @patch.object(OpenWrt, "exec_command", side_effect=mocked_exec_upgrade_success)
    def test_connection_failure_log_all_failure(
        self, mocked_connect, exec_command, putfo
    ):
        org = self._get_org()
        cred1 = self._create_credentials(name="Cred1", organization=org)
        cred2 = self._create_credentials(name="Cred2", organization=org)
        device = self._create_config(organization=org).device
        conn1 = self._create_device_connection(device=device, credentials=cred1)
        conn2 = self._create_device_connection(device=device, credentials=cred2)
        device_fw = self._create_device_firmware(
            device=device,
            device_connection=False,
            upgrade=True,
        )
        upgrade_op = device_fw.image.upgradeoperation_set.first()
        upgrade_op.refresh_from_db()
        lines = [
            (
                f"Failed to connect with {device} using {conn1.credentials}."
                f" Error: {conn1.failure_reason}"
            ),
            (
                f"Failed to connect with {device} using {conn2.credentials}."
                f" Error: {conn2.failure_reason}"
            ),
            (
                "Max retries exceeded. Could not connect to the device:"
                " Failed to establish connection with the device,"
                " tried all DeviceConnections."
            ),
        ]
        for line in lines:
            self.assertIn(line, upgrade_op.log)
        self.assertFalse(device_fw.installed)

    @patch.object(
        OpenWrtSshConnector,
        "upload",
        side_effect=SSHException("Invalid packet blocking"),
    )
    @patch.object(OpenWrt, "RECONNECT_DELAY", 0)
    @patch.object(OpenWrt, "RECONNECT_RETRY_DELAY", 0)
    @patch.object(upgrade_firmware, "max_retries", 1)
    @patch.object(OpenWrt, "exec_command", side_effect=mocked_exec_upgrade_success)
    def test_upload_failure(self, exec_command, upload):
        (
            device_fw,
            device_conn,
            upgrade_op,
            output,
            task_signature,
        ) = self._trigger_upgrade(exception=Retry)
        task_signature.replace().delay()
        upgrade_op.refresh_from_db()
        self.assertTrue(device_conn.is_working)
        self.assertEqual(upload.call_count, 2)
        self.assertEqual(upgrade_op.status, "failed")
        lines = [
            "Image checksum file found",
            "Checksum different, proceeding",
            "Detected a recoverable failure: Invalid packet blocking.",
            "The upgrade operation will be retried soon.",
            "Max retries exceeded. Upgrade failed: Invalid packet blocking.",
        ]
        for line in lines:
            self.assertIn(line, upgrade_op.log)
        self.assertFalse(device_fw.installed)

    @patch("openwisp_controller.connection.settings.MANAGEMENT_IP_ONLY", False)
    @patch.object(OpenWrt, "_call_reflash_command")
    @patch("scp.SCPClient.putfo")
    @patch.object(OpenWrt, "RECONNECT_DELAY", 0)
    @patch.object(OpenWrt, "RECONNECT_RETRY_DELAY", 0)
    @patch("billiard.Process.is_alive", return_value=True)
    @patch.object(OpenWrt, "exec_command", side_effect=mocked_exec_upgrade_success)
    def test_device_ip_changed_after_reflash(self, exec_command, alive, putfo, *args):
        device_fw, device_conn, output = self._trigger_upgrade(upgrade=False)

        def connect_pre_action(connector):
            if connect_mocked.mock.call_count == 1:
                return
            # simulate case in which IP address of the device
            # has changed after a few attempts
            if connect_mocked.mock.call_count == 4:
                Device.objects.update(management_ip="192.168.99.254")
            if connect_mocked.mock.call_count > 2:
                raise NoValidConnectionsError(errors={"127.0.0.1": "mocked error"})

        connect_mocked = spy_mock(OpenWrtSshConnector.connect, connect_pre_action)

        with patch.object(OpenWrtSshConnector, "connect", connect_mocked):
            with redirect_stderr(io.StringIO()):
                device_fw.save()

        self.assertEqual(device_fw.image.upgradeoperation_set.count(), 1)
        upgrade_op = device_fw.image.upgradeoperation_set.first()
        device_fw.refresh_from_db()

        self.assertEqual(exec_command.call_count, 7)
        self.assertEqual(putfo.call_count, 1)
        self.assertEqual(upgrade_op.status, "failed")
        lines = [
            "Trying to reconnect to device at 127.0.0.1 (attempt n.1)",
            "Trying to reconnect to device at 127.0.0.1 (attempt n.2)",
            "Trying to reconnect to device at 192.168.99.254, 127.0.0.1 (attempt n.3)",
            (
                "The system has given up because the device did not reconnect after "
                "the upgrade. The firmware image may have been flashed, but this "
                "could not be verified. On-site inspection is recommended."
            ),
        ]
        for line in lines:
            self.assertIn(line, upgrade_op.log)

    @patch.object(OpenWrt, "_call_reflash_command")
    @patch("scp.SCPClient.putfo")
    @patch("paramiko.SSHClient.connect")
    @patch.object(OpenWrt, "RECONNECT_DELAY", 0)
    @patch.object(OpenWrt, "RECONNECT_RETRY_DELAY", 0)
    @patch("billiard.Process.is_alive", return_value=True)
    @patch.object(OpenWrt, "exec_command", side_effect=mocked_exec_upgrade_success)
    @patch.object(
        DeviceConnection,
        "get_addresses",
        side_effect=[["127.0.0.1"], ["127.0.0.1"], []],
    )
    @patch.object(OpenWrtSshConnector, "upload")
    def test_device_does_not_have_ip_after_reflash(self, *args):
        _, _, upgrade_op, _, _ = self._trigger_upgrade()
        self.assertNotIn(
            "No valid IP addresses to initiate connections found", upgrade_op.log
        )

    @patch("scp.SCPClient.putfo")
    @patch.object(OpenWrt, "RECONNECT_DELAY", 0)
    @patch.object(OpenWrt, "RECONNECT_RETRY_DELAY", 0)
    @patch("billiard.Process.is_alive", return_value=True)
    @patch.object(OpenWrt, "exec_command", side_effect=mocked_sysupgrade_failure)
    def test_sysupgrade_failure(self, exec_command, is_alive, putfo):
        device_fw, device_conn, upgrade_op, output, _ = self._trigger_upgrade()
        self.assertTrue(device_conn.is_working)
        self.assertEqual(putfo.call_count, 1)
        self.assertEqual(is_alive.call_count, 0)
        self.assertEqual(upgrade_op.status, "failed")
        lines = [
            "Image checksum file found",
            "Checksum different, proceeding",
            "Upgrade operation in progress",
            "Invalid image type",
            "Image check 'platform_check_image' failed.",
        ]
        for line in lines:
            self.assertIn(line, upgrade_op.log)
        self.assertFalse(device_fw.installed)

    def test_openwrt_settings(self):
        self.assertEqual(OpenWrt.RECONNECT_DELAY, 150)
        self.assertEqual(OpenWrt.RECONNECT_RETRY_DELAY, 30)
        self.assertEqual(OpenWrt.RECONNECT_MAX_RETRIES, 10)
        self.assertEqual(OpenWrt.UPGRADE_TIMEOUT, 80)

    @patch("scp.SCPClient.putfo")
    @patch.object(OpenWrt, "RECONNECT_DELAY", 0)
    @patch.object(OpenWrt, "RECONNECT_RETRY_DELAY", 0)
    @patch("billiard.Process.is_alive", return_value=True)
    @patch.object(OpenWrt, "exec_command", side_effect=mocked_exec_upgrade_success)
    def test_get_upgrade_command(self, exec_command, is_alive, putfo):
        device_fw, device_conn, upgrade_op, output, _ = self._trigger_upgrade()

        with self.subTest("Test upgrade command without upgrade options"):
            upgrade_op.upgrate_options = {}
            upgrader = OpenWrt(upgrade_op, device_conn)
            upgrade_command = upgrader.get_upgrade_command("/tmp/test.bin")
            self.assertEqual(upgrade_command, "/sbin/sysupgrade -v -c /tmp/test.bin")

        with self.subTest("Test upgrade command with upgrade options"):
            upgrade_op.upgrade_options = {
                "c": True,
                "o": False,
                "u": False,
                "n": False,
                "p": False,
                "k": False,
                "F": True,
            }
            upgrader = OpenWrt(upgrade_op, device_conn)
            upgrade_command = upgrader.get_upgrade_command("/tmp/test.bin")
            self.assertEqual(upgrade_command, "/sbin/sysupgrade -v -c -F /tmp/test.bin")

        with self.subTest("Test upgrade command with -F and -n"):
            upgrade_op.upgrade_options = {"F": True, "n": True, "c": False}
            upgrader = OpenWrt(upgrade_op, device_conn)
            upgrade_command = upgrader.get_upgrade_command("/tmp/test.bin")
            self.assertEqual(upgrade_command, "/sbin/sysupgrade -v -F -n /tmp/test.bin")

    @patch("scp.SCPClient.putfo")
    @patch.object(OpenWrt, "RECONNECT_DELAY", 0)
    @patch.object(OpenWrt, "RECONNECT_RETRY_DELAY", 0)
    @patch("billiard.Process.is_alive", return_value=True)
    def test_call_reflash_command(self, is_alive, putfo):
        with patch.object(
            OpenWrt, "exec_command", side_effect=mocked_exec_upgrade_success
        ) as exec_command:
            device_fw, device_conn, upgrade_op, output, _ = self._trigger_upgrade()

        upgrader = OpenWrt(upgrade_op, device_conn)
        path = "/tmp/openwrt-image.bin"
        command = f"/sbin/sysupgrade -v -c {path}"

        with self.subTest("success"):
            with patch.object(
                OpenWrt, "exec_command", side_effect=mocked_exec_upgrade_success
            ) as exec_command:
                failure_queue = Queue()
                OpenWrt._call_reflash_command(
                    upgrader, path, upgrader.UPGRADE_TIMEOUT, failure_queue
                )
                self.assertEqual(exec_command.call_count, 2)
                self.assertEqual(
                    exec_command.call_args_list[0][0],
                    ("rm /etc/openwisp/checksum 2> /dev/null",),
                )
                self.assertEqual(
                    exec_command.call_args_list[0][1], dict(exit_codes=[0, -1, 1])
                )
                self.assertEqual(exec_command.call_args_list[1][0], (command,))
                self.assertEqual(
                    exec_command.call_args_list[1][1],
                    dict(timeout=upgrader.UPGRADE_TIMEOUT, exit_codes=[0, -1]),
                )
                self.assertTrue(failure_queue.empty())
                failure_queue.close()

        with self.subTest("failure"):
            with patch.object(
                OpenWrt, "exec_command", side_effect=mocked_sysupgrade_failure
            ) as exec_command:
                failure_queue = Queue()
                OpenWrt._call_reflash_command(
                    upgrader, path, upgrader.UPGRADE_TIMEOUT, failure_queue
                )
                self.assertEqual(exec_command.call_count, 2)
                sleep(0.05)
                self.assertFalse(failure_queue.empty())
                exception = failure_queue.get()
                failure_queue.close()
                self.assertIsInstance(exception, CommandFailedException)
                self.assertEqual(
                    str(exception),
                    "Invalid image type\nImage check 'platform_check_image' failed.",
                )

    @patch("scp.SCPClient.putfo")
    @patch.object(OpenWrt, "RECONNECT_DELAY", 0)
    @patch.object(OpenWrt, "RECONNECT_RETRY_DELAY", 0)
    @patch("billiard.Process.is_alive", return_value=True)
    @patch.object(
        OpenWrt, "exec_command", side_effect=mocked_exec_upgrade_memory_success
    )
    def test_upgrade_free_memory_success(self, exec_command, is_alive, putfo):
        global _mock_memory_success_called
        _mock_memory_success_called = False
        device_fw, device_conn, upgrade_op, output, _ = self._trigger_upgrade()
        self.assertTrue(device_conn.is_working)
        self.assertEqual(upgrade_op.status, "success")
        self.assertEqual(exec_command.call_count, 23)
        self.assertEqual(
            exec_command.call_args_list[6][0][0],
            "test -f /etc/init.d/uhttpd && /etc/init.d/uhttpd stop",
        )
        self.assertEqual(
            exec_command.call_args_list[15][0][0],
            "test -f /etc/init.d/log && /etc/init.d/log stop",
        )
        self.assertEqual(
            exec_command.call_args_list[16][0][0],
            "test -f /sbin/wifi && /sbin/wifi down",
        )
        self.assertEqual(putfo.call_count, 1)
        self.assertEqual(is_alive.call_count, 1)
        lines = [
            "Image checksum file found",
            "Checksum different, proceeding",
            "The image size (0 MiB) is greater than the available memory on the system (0 MiB).",
            "For this reason the upgrade procedure will try to free up",
            "Enough available memory was freed up on the system (65.41 MiB)!",
            "Upgrade operation in progress",
            "Trying to reconnect to device at 127.0.0.1 (attempt n.1)",
            "Connected! Writing checksum",
            "Upgrade completed successfully",
        ]
        for line in lines:
            self.assertIn(line, upgrade_op.log)
        self.assertTrue(device_fw.installed)

    @patch("scp.SCPClient.putfo")
    @patch.object(OpenWrt, "RECONNECT_DELAY", 0)
    @patch.object(OpenWrt, "RECONNECT_RETRY_DELAY", 0)
    @patch("billiard.Process.is_alive", return_value=True)
    @patch.object(
        OpenWrt, "exec_command", side_effect=mocked_exec_upgrade_memory_success_legacy
    )
    def test_upgrade_free_memory_success_legacy(self, exec_command, is_alive, putfo):
        global _mock_memory_success_called
        _mock_memory_success_called = False
        device_fw, device_conn, upgrade_op, output, _ = self._trigger_upgrade()
        self.assertTrue(device_conn.is_working)
        self.assertEqual(upgrade_op.status, "success")
        self.assertEqual(exec_command.call_count, 25)
        self.assertEqual(
            exec_command.call_args_list[5][0][0],
            "cat /proc/meminfo | grep MemAvailable",
        )
        self.assertEqual(
            exec_command.call_args_list[6][0][0], "cat /proc/meminfo | grep MemFree"
        )
        self.assertEqual(putfo.call_count, 1)
        self.assertEqual(is_alive.call_count, 1)
        lines = [
            "Image checksum file found",
            "Checksum different, proceeding",
            "The image size (0 MiB) is greater than the available memory on the system (0 MiB).",
            "For this reason the upgrade procedure will try to free up",
            "Enough available memory was freed up on the system (65.41 MiB)!",
            "Upgrade operation in progress",
            "Trying to reconnect to device at 127.0.0.1 (attempt n.1)",
            "Connected! Writing checksum",
            "Upgrade completed successfully",
        ]
        for line in lines:
            self.assertIn(line, upgrade_op.log)
        self.assertTrue(device_fw.installed)

    @patch("scp.SCPClient.putfo")
    @patch.object(OpenWrt, "RECONNECT_DELAY", 0)
    @patch.object(OpenWrt, "RECONNECT_RETRY_DELAY", 0)
    @patch("billiard.Process.is_alive", return_value=True)
    @patch.object(
        OpenWrt, "exec_command", side_effect=mocked_exec_upgrade_memory_failure
    )
    def test_upgrade_free_memory_failure(self, exec_command, is_alive, putfo):
        device_fw, device_conn, upgrade_op, output, _ = self._trigger_upgrade()
        self.assertTrue(device_conn.is_working)
        self.assertEqual(upgrade_op.status, "aborted")
        self.assertEqual(exec_command.call_count, 31)
        self.assertEqual(
            exec_command.call_args_list[20][0][0],
            "test -f /etc/init.d/uhttpd && /etc/init.d/uhttpd start",
        )
        self.assertEqual(
            exec_command.call_args_list[29][0][0],
            "test -f /etc/init.d/log && /etc/init.d/log start",
        )
        self.assertEqual(
            exec_command.call_args_list[30][0][0],
            "test -f /sbin/wifi && /sbin/wifi up",
        )
        self.assertEqual(putfo.call_count, 0)
        self.assertEqual(is_alive.call_count, 0)
        lines = [
            "Image checksum file found",
            "Checksum different, proceeding",
            "The image size (0 MiB) is greater than the available memory on the system (0 MiB).",
            "For this reason the upgrade procedure will try to free up",
            "There is still not enough available memory on the system (0 MiB)",
            "Starting non critical services again...",
            "Non critical services started, aborting upgrade",
        ]
        for line in lines:
            self.assertIn(line, upgrade_op.log)
        self.assertFalse(device_fw.installed)

    @patch("scp.SCPClient.putfo")
    @patch.object(OpenWrt, "RECONNECT_DELAY", 0)
    @patch.object(OpenWrt, "RECONNECT_RETRY_DELAY", 0)
    @patch("billiard.Process.is_alive", return_value=True)
    @patch.object(
        OpenWrt, "exec_command", side_effect=mocked_exec_upgrade_memory_aborted
    )
    def test_upgrade_free_memory_aborted(self, exec_command, is_alive, putfo):
        global _mock_memory_success_called
        _mock_memory_success_called = False
        device_fw, device_conn, upgrade_op, output, _ = self._trigger_upgrade()
        self.assertTrue(device_conn.is_working)
        self.assertEqual(upgrade_op.status, "aborted")
        self.assertEqual(exec_command.call_count, 32)
        self.assertEqual(
            exec_command.call_args_list[21][0][0],
            "test -f /etc/init.d/uhttpd && /etc/init.d/uhttpd start",
        )
        self.assertEqual(
            exec_command.call_args_list[30][0][0],
            "test -f /etc/init.d/log && /etc/init.d/log start",
        )
        self.assertEqual(
            exec_command.call_args_list[31][0][0],
            "test -f /sbin/wifi && /sbin/wifi up",
        )
        self.assertEqual(putfo.call_count, 1)
        self.assertEqual(is_alive.call_count, 0)
        lines = [
            "Image checksum file found",
            "Checksum different, proceeding",
            "The image size (0 MiB) is greater than the available memory on the system (0 MiB).",
            "For this reason the upgrade procedure will try to free up",
            "Enough available memory was freed up on the system (65.41 MiB)!",
            "Invalid image type",
            "Starting non critical services again...",
        ]
        for line in lines:
            self.assertIn(line, upgrade_op.log)
        self.assertFalse(device_fw.installed)

    @patch("scp.SCPClient.putfo")
    @patch.object(OpenWrt, "RECONNECT_DELAY", 0)
    @patch.object(OpenWrt, "RECONNECT_RETRY_DELAY", 0)
    @patch("billiard.Process.is_alive", return_value=True)
    def test_upgrade_false_positives(self, is_alive, putfo):
        for name, slug, options, error_suffix, expected_status in (
            (
                "legacy sysupgrade response",
                "legacy-sysupgrade",
                '"save_partitions": 1',
                "",
                "success",
            ),
            (
                "newer sysupgrade response with additional options",
                "newer-sysupgrade",
                '"save_partitions": 1, "add_provisioning": 0, "future_option": 1',
                "",
                "success",
            ),
            (
                "sysupgrade response with trailing diagnostics",
                "sysupgrade-trailing-diagnostics",
                '"save_partitions": 1',
                " Additional reflash diagnostic",
                "failed",
            ),
        ):
            with self.subTest(name):
                putfo.reset_mock()
                is_alive.reset_mock()
                with patch.object(
                    OpenWrt,
                    "exec_command",
                    side_effect=partial(
                        mocked_exec_upgrade_success_false_positives,
                        options=options,
                        error_suffix=error_suffix,
                    ),
                ) as exec_command:
                    device_fw, device_conn, upgrade_op, output, _ = (
                        self._trigger_upgrade(
                            organization=self._create_org(name=name, slug=slug)
                        )
                    )
                self.assertTrue(device_conn.is_working)
                # One command executes in a subprocess and is not caught by the mock.
                self.assertEqual(upgrade_op.status, expected_status)
                self.assertEqual(putfo.call_count, 1)
                lines = ["Image checksum file found", "Upgrade operation in progress"]
                if expected_status == "success":
                    self.assertEqual(exec_command.call_count, 9)
                    self.assertEqual(is_alive.call_count, 1)
                    lines.extend(
                        [
                            "Checksum different, proceeding",
                            "Trying to reconnect to device at 127.0.0.1 (attempt n.1)",
                            "Connected! Writing checksum",
                            "Upgrade completed successfully",
                        ]
                    )
                else:
                    self.assertEqual(is_alive.call_count, 0)
                    self.assertIn(error_suffix, upgrade_op.log)
                for line in lines:
                    self.assertIn(line, upgrade_op.log)
                self.assertEqual(device_fw.installed, expected_status == "success")

    @patch("scp.SCPClient.putfo")
    def test_upgrade_cancellation_early_stage(self, _mock_putfo):
        """Test cancellation during early stages of upgrade"""
        _, device_conn, upgrade_op, _, _ = self._trigger_upgrade()
        # Reset to non-terminal state before manually running upgrader
        upgrade_op.status = "in-progress"
        upgrade_op.save()
        ssh = device_conn.connector_instance
        ssh.connect()
        # Mock the connection and exec_command to simulate normal upgrade flow
        ssh.exec_command = mocked_exec_upgrade_success
        upgrader = OpenWrt(upgrade_op, device_conn)
        # Mock the cancellation check to simulate user cancellation
        original_check_cancellation = upgrader._check_cancellation

        def mock_check_cancellation():
            # Cancel after the first check
            if not hasattr(mock_check_cancellation, "called"):
                mock_check_cancellation.called = True
                return original_check_cancellation()
            else:
                upgrade_op.status = "cancelled"
                upgrade_op.save()
                return original_check_cancellation()

        upgrader._check_cancellation = mock_check_cancellation
        with self.assertRaises(UpgradeCancelled):
            upgrader.upgrade(upgrade_op.image.file)
        ssh.disconnect()

    def test_upgrade_cancellation_services_restart(self):
        """Test that non-critical services are restarted when upgrade is cancelled"""
        _, device_conn, upgrade_op, _, _ = self._trigger_upgrade()
        # Reset to non-terminal state before manually running upgrader
        upgrade_op.status = "in-progress"
        upgrade_op.save()
        ssh = device_conn.connector_instance
        ssh.connect()
        # Mock exec_command to track service restart calls
        service_restart_calls = []

        def mock_exec_command(cmd, **_kwargs):
            if "start" in cmd:
                service_restart_calls.append(cmd)
            # Always return success for this test
            return ["", 0]

        ssh.exec_command = mock_exec_command
        upgrader = OpenWrt(upgrade_op, device_conn)
        upgrader._stop_non_critical_services()
        upgrader._non_critical_services_stopped = True
        upgrade_op.status = "cancelled"
        upgrade_op.save()
        # Check cancellation (should restart services)
        with self.assertRaises(UpgradeCancelled):
            upgrader._check_cancellation()
        # Verify services were restarted
        self.assertTrue(len(service_restart_calls) > 0)
        self.assertTrue(
            any("uhttpd start" in call for call in service_restart_calls),
            "Expected uhttpd to be restarted after cancellation",
        )
        ssh.disconnect()

    def test_upgrade_cancellation_check_method(self):
        """Test the _check_cancellation method directly"""
        _, device_conn, upgrade_op, _, _ = self._trigger_upgrade()
        ssh = device_conn.connector_instance
        ssh.connect()
        ssh.exec_command = mocked_exec_upgrade_success
        upgrader = OpenWrt(upgrade_op, device_conn)
        # Test that no exception is raised when operation is in progress
        upgrade_op.status = "in-progress"
        upgrade_op.save()
        upgrader._check_cancellation()
        # Test that UpgradeCancelled is raised when operation is cancelled
        upgrade_op.status = "cancelled"
        upgrade_op.save()

        with self.assertRaises(UpgradeCancelled):
            upgrader._check_cancellation()

        # Test that no exception is raised when operation is aborted
        # (aborted is handled differently - it's set after UpgradeAborted is raised)
        upgrade_op.status = "aborted"
        upgrade_op.save()
        upgrader._check_cancellation()
        ssh.disconnect()
