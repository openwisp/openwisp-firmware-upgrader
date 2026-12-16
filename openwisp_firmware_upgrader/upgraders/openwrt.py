import os
import re
import uuid
from hashlib import sha256
from time import sleep

import jsonschema
from billiard import Process, Queue
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from swapper import load_model

from openwisp_controller.connection.exceptions import NoWorkingDeviceConnectionError

from ..exceptions import (
    FirmwareUpgradeOptionsException,
    ReconnectionFailed,
    RecoverableFailure,
    UpgradeAborted,
    UpgradeCancelled,
    UpgradeNotNeeded,
)
from ..settings import OPENWRT_SETTINGS
from ..utils import UpgradeProgress


class OpenWrt(object):
    CHECKSUM_FILE = "/etc/openwisp/firmware_checksum"
    REMOTE_UPLOAD_DIR = "/tmp"
    RECONNECT_DELAY = OPENWRT_SETTINGS.get("reconnect_delay", 180)
    RECONNECT_RETRY_DELAY = OPENWRT_SETTINGS.get("reconnect_retry_delay", 20)
    RECONNECT_MAX_RETRIES = OPENWRT_SETTINGS.get("reconnect_max_retries", 35)
    UPGRADE_TIMEOUT = OPENWRT_SETTINGS.get("upgrade_timeout", 90)
    UPGRADE_COMMAND = "{sysupgrade} -v {flags} {path}"
    # path to sysupgrade command
    _SYSUPGRADE = "/sbin/sysupgrade"
    SCHEMA = {
        "type": "object",
        "properties": {
            "c": {
                "type": "boolean",
                "title": _("Attempt to preserve all changed files in /etc/ (-c)"),
                "format": "checkbox",
                "default": True,
            },
            "o": {
                "type": "boolean",
                "title": _(
                    "Attempt to preserve all changed files in /, except those from "
                    "packages but including changed confs. (-o)"
                ),
                "format": "checkbox",
            },
            "n": {
                "type": "boolean",
                "title": _("Do not save configuration over reflash (-n)"),
                "format": "checkbox",
            },
            "u": {
                "type": "boolean",
                "title": _(
                    "Skip from backup files that are equal to those in /rom (-u)"
                ),
                "format": "checkbox",
            },
            "p": {
                "type": "boolean",
                "title": _(
                    "Do not attempt to restore the partition table after flash. (-p)"
                ),
                "format": "checkbox",
            },
            "k": {
                "type": "boolean",
                "title": _(
                    "Include in backup a list of current installed packages at"
                    " /etc/backup/installed_packages.txt (-k)"
                ),
                "format": "checkbox",
            },
            "F": {
                "type": "boolean",
                "title": _(
                    "Flash image even if image checks fail, this is dangerous! (-F)"
                ),
                "format": "checkbox",
            },
        },
        "additionalProperties": False,
    }

    log_lines = None

    _false_positives = [
        "Command failed: ubus call system sysupgrade "
        '\{ "prefix": "\\\/tmp\\\/root", "path": "[^"]*", '
        '"backup": "\\\/tmp\\\/sysupgrade.tgz", '
        '"command": "\\\/lib\\\/upgrade\\\/do_stage2", '
        '"options": \{ "save_partitions": 1[^}]*\} \} \(Connection failed\)\\s*\\Z',
        "Command failed: ubus call system sysupgrade "
        '\{ "prefix": "\\\/tmp\\\/root", "path": "[^"]*", '
        '"command": "\\\/lib\\\/upgrade\\\/do_stage2", '
        '"options": \{ "save_partitions": 1[^}]*\} \} \(Connection failed\)\\s*\\Z',
    ]

    def __init__(self, upgrade_operation, connection):
        self.upgrade_operation = upgrade_operation
        self.connection = connection
        self._non_critical_services_stopped = False

    @classmethod
    def validate_upgrade_options(cls, upgrade_options):
        jsonschema.Draft4Validator(cls.SCHEMA).validate(upgrade_options)
        if upgrade_options.get("n", False):
            if upgrade_options.get("o", False):
                raise FirmwareUpgradeOptionsException(
                    {
                        "upgrade_options": _(
                            'The "-n" and "-o" options cannot be used together'
                        )
                    }
                )
            if upgrade_options.get("c", False):
                raise FirmwareUpgradeOptionsException(
                    {
                        "upgrade_options": _(
                            'The "-n" and "-c" options cannot be used together'
                        )
                    }
                )

    def log(self, value, save=True):
        # Convert lazy translations to strings to avoid Redis serialization issues
        value_str = str(value)
        self.upgrade_operation.log_line(value_str, save=save)

    def connect(self):
        """
        Wrapper method to call "connect" method of the connection object
        """
        return self.connection.connect()

    def disconnect(self):
        """
        Wrapper method to call "disconnect" method of the connection object
        """
        return self.connection.disconnect()

    def exec_command(self, *args, **kwargs):
        """
        Wrapper method to call "exec_command" method of the connection object
        """
        return self.connection.connector_instance.exec_command(*args, **kwargs)

    def upload(self, image_file, remote_path):
        """
        Wrapper method to call "upload" method of the connection object
        """
        self.check_memory(image_file)
        try:
            self.connection.connector_instance.upload(image_file, remote_path)
        except Exception as e:
            raise RecoverableFailure(str(e))

    def _verify_device_uuid(self):
        """
        Verifies that the UUID of the device being upgraded matches
        the UUID in the device's configuration
        """
        device_uuid = str(self.upgrade_operation.device.pk)
        # Get UUID from device's openwisp config
        output, exit_code = self.exec_command(
            "uci get openwisp.http.uuid", exit_codes=[0, 1]
        )
        if exit_code == 1 or not output.strip():
            self.log(_("Could not read device UUID from configuration"))
            raise UpgradeAborted()
        config_uuid = output.strip()
        # Convert to strict UUID format for comparison
        try:
            config_uuid = str(uuid.UUID(config_uuid))
        # Should not happen, but if it does,
        # the process will abort below
        except ValueError:
            pass
        # Do not proceed if the UUID in the configuration
        # does not match the device UUID in the database:
        # it's most probably not the right device!
        if device_uuid != config_uuid:
            self.log(
                _(
                    "Device UUID mismatch: expected {expected}, "
                    "found {found} in device configuration"
                ).format(expected=device_uuid, found=config_uuid)
            )
            raise UpgradeAborted()
        self.log(_("Device identity verified successfully"), save=False)
        self.upgrade_operation.update_progress(UpgradeProgress.DEVICE_VERIFIED)

    def upgrade(self, image):
        self._test_connection()
        self._check_cancellation()
        self._verify_device_uuid()
        self._check_cancellation()
        checksum = self._test_checksum(image)
        self._check_cancellation()
        remote_path = self.get_remote_path(image)
        self.upload(image, remote_path)
        self._check_cancellation()
        self._test_image(remote_path)
        self._check_cancellation()
        self._reflash(remote_path)
        self._write_checksum(checksum)

    def _check_cancellation(self):
        """
        Check if the upgrade operation has been stopped.
        """
        self.upgrade_operation.refresh_from_db()
        if self.upgrade_operation.status in ("cancelled", "aborted"):
            if self._non_critical_services_stopped:
                self.log(_("Restarting non-critical services..."))
                self._start_non_critical_services()
            self.disconnect()
            if self.upgrade_operation.status == "aborted":
                raise UpgradeAborted("Upgrade aborted")
            raise UpgradeCancelled("Upgrade cancelled by user")

    def _test_connection(self):
        result = self.connect()
        if not result:
            raise RecoverableFailure("Connection failed")
        self.log(_("Connection successful, starting upgrade..."), save=False)
        self.upgrade_operation.update_progress(UpgradeProgress.CONNECTION_SUCCESS)

    _non_critical_services = [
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

    def check_memory(self, image_file):
        """
        Tries to free up memory before upgrading
        """
        self._free_memory()
        # if there's enouogh available memory, proceed
        current_free_memory = self._get_free_memory()
        if image_file.size < current_free_memory:
            return
        file_size_mib = self._get_mib(image_file.size)
        free_memory_mib = self._get_mib(current_free_memory)
        # otherwise try to free up some more memory by stopping services
        self.log(
            _(
                "The image size ({file_size_mib} MiB) is greater "
                "than the available memory on the system ({free_memory_mib} MiB).\n"
                "For this reason the upgrade procedure will try to free up "
                "memory by stopping non critical services.\n"
                "WARNING: it is recommended to reboot the device if the upgrade "
                "fails unexpectedly because these services will not be restarted "
                "automatically.\n"
                "NOTE: The reboot can be avoided if the status of the upgrade becomes "
                '"aborted" because in this case the system will restart the '
                "services automatically.".format(
                    file_size_mib=file_size_mib, free_memory_mib=free_memory_mib
                )
            )
        )
        self._stop_non_critical_services()
        self._free_memory()
        # check memory again
        # this time abort if there's still not enough free memory
        current_free_memory = self._get_free_memory()
        free_memory_mib = self._get_mib(current_free_memory)
        if image_file.size < current_free_memory:
            self.log(
                _(
                    "Enough available memory was freed up on the system "
                    "({0} MiB)!\n"
                    "Proceeding to upload of the image file...".format(free_memory_mib)
                )
            )
        else:
            self.log(
                _(
                    "There is still not enough available memory on "
                    "the system ({0} MiB).\n"
                    "Starting non critical services again...".format(free_memory_mib)
                )
            )
            self._start_non_critical_services()
            self.log(_("Non critical services started, aborting upgrade."))
            raise UpgradeAborted()

    def _get_mib(self, value):
        """
        Converts bytes to megabytes
        """
        if value == 0:
            return value
        _MiB = 1048576
        return round(value / _MiB, 2)

    def _get_free_memory(self):
        """
        Tries to get the available memory
        If that fails it falls back to use MemFree (should happen only on older systems)
        """
        meminfo_grep = "cat /proc/meminfo | grep"
        output, exit_code = self.exec_command(
            f"{meminfo_grep} MemAvailable", exit_codes=[0, 1]
        )
        if exit_code == 1:
            output, exit_code = self.exec_command(f"{meminfo_grep} MemFree")
        parts = output.split()
        return int(parts[1]) * 1024

    def _free_memory(self):
        """
        Attempts to free up some memory without stopping any service.
        """
        # remove OPKG index
        self.exec_command("rm -rf /tmp/opkg-lists/")
        # free internal cache
        self.exec_command("sync && echo 3 > /proc/sys/vm/drop_caches")

    def _stop_non_critical_services(self):
        """
        Stops non critical services in order to free up memory.
        """
        for service in self._non_critical_services:
            initd = f"/etc/init.d/{service}"
            self.exec_command(
                f"test -f {initd} && {initd} stop", raise_unexpected_exit=False
            )
        self.exec_command("test -f /sbin/wifi && /sbin/wifi down")
        self._non_critical_services_stopped = True

    def _start_non_critical_services(self):
        """
        Starts again non critical services.
        To be used if an upgrade operation is aborted.
        """
        for service in self._non_critical_services:
            initd = f"/etc/init.d/{service}"
            self.exec_command(
                f"test -f {initd} && {initd} start", raise_unexpected_exit=False
            )
        self.exec_command("test -f /sbin/wifi && /sbin/wifi up")
        self._non_critical_services_stopped = False

    def get_remote_path(self, image):
        # discard directory info from image name
        filename = image.name.split("/")[-1]
        return os.path.join(self.REMOTE_UPLOAD_DIR, filename)

    def get_upgrade_command(self, path):
        # Build flags for the command
        flags = []
        for key, value in self.upgrade_operation.upgrade_options.items():
            if value is True:
                flags.append(f"-{key}")
        # Enforce defaults
        for key, property in self.SCHEMA["properties"].items():
            if self.upgrade_operation.upgrade_options.get(
                key, None
            ) is None and property.get("default"):
                flags.append(f"-{key}")
        flags = " ".join(flags)
        return self.UPGRADE_COMMAND.format(
            sysupgrade=self._SYSUPGRADE, flags=flags, path=path
        )

    def _test_checksum(self, image):
        """
        prevents the upgrade if an identical checksum signature file is found on
        the device, which indicates the upgrade has already been performed previously
        """
        # calculate firmware image checksum
        checksum = sha256(image.read()).hexdigest()
        image.seek(0)
        # test for presence of firmware checksum signature file
        output, exit_code = self.exec_command(
            f"test -f {self.CHECKSUM_FILE}", exit_codes=[0, 1]
        )
        if exit_code == 0:
            self.log(_("Image checksum file found"), save=False)
            self.upgrade_operation.update_progress(UpgradeProgress.CHECKSUM_VERIFIED)
            cat = f"cat {self.CHECKSUM_FILE}"
            output, code = self.exec_command(cat)
            if checksum == output.strip():
                message = _(
                    "Firmware already upgraded previously. "
                    "Identical checksum found in the filesystem, "
                    "upgrade not needed."
                )
                self.log(message)
                self.disconnect()
                raise UpgradeNotNeeded(message)
            else:
                self.log(
                    _(
                        "Checksum different, proceeding with "
                        "the upload of the new image..."
                    )
                )
        else:
            self.log(
                _(
                    "Image checksum file not found, proceeding "
                    "with the upload of the new image..."
                )
            )
        return checksum

    def _test_image(self, path):
        try:
            self.exec_command(f"{self._SYSUPGRADE} --test {path}")
        except Exception as e:
            self.log(str(e), save=False)
            # if non critical services were stopped to free up memory, restart them
            if self._non_critical_services_stopped:
                self.log(_("Starting non critical services again..."))
                self._start_non_critical_services()
            self.disconnect()
            raise UpgradeAborted()
        self.log(
            _(
                "Sysupgrade test passed successfully, "
                "proceeding with the upgrade operation..."
            )
        )

    def _reflash(self, path):
        """
        this method will execute the reflashing operation in another process
        because the SSH connection may hang indefinitely while reflashing
        and would block the program; setting a timeout to `exec_command`
        doesn't seem to take effect on some OpenWrt versions
        so at least we can stop the process using
        `subprocess.join(timeout=self.UPGRADE_TIMEOUT)`
        """
        Organization = load_model("openwisp_users", "Organization")
        # Lock organization row to prevent concurrent organization disablement while flashing
        with transaction.atomic():
            organization = Organization.objects.select_for_update().get(
                pk=self.upgrade_operation.device.organization_id
            )
            if organization.is_active:
                self.log(_("Upgrade operation in progress..."), save=False)
                self.upgrade_operation.update_progress(UpgradeProgress.REFLASHING)
        # Abort after releasing the organization lock: it can also lock the batch.
        if not organization.is_active:
            try:
                self.upgrade_operation.abort(
                    _("Upgrade aborted because the organization has been disabled.")
                )
            except ValueError:
                # Another worker may have stopped it before this abort.
                if self.upgrade_operation.status not in ("aborted", "cancelled"):
                    raise
        # A concurrent abort can prevent the progress write; do not flash then.
        self._check_cancellation()
        self.disconnect()

        failure_queue = Queue()
        subprocess = Process(
            target=self._call_reflash_command,
            args=[self, path, self.UPGRADE_TIMEOUT, failure_queue],
        )
        subprocess.start()
        subprocess.join(timeout=self.UPGRADE_TIMEOUT)

        # if the child process catched an exception, raise it here in the
        # parent so it will be logged and will flag the upgrade as failed
        if not failure_queue.empty():
            raise failure_queue.get()
        failure_queue.close()

        self.upgrade_operation.refresh_from_db()
        self.log(
            _(
                "SSH connection closed, will wait {0} "
                "seconds before attempting to reconnect...".format(self.RECONNECT_DELAY)
            )
        )
        sleep(self.RECONNECT_DELAY)
        # kill the subprocess if it has hanged
        if subprocess.is_alive():
            subprocess.terminate()
            subprocess.join()

    @classmethod
    def _call_reflash_command(cls, upgrader, path, timeout, failure_queue):
        try:
            upgrader.connect()
            command = upgrader.get_upgrade_command(path)
            # remove persistent checksum if present (introduced in openwisp-config 0.6.0)
            # otherwise the device will not download the configuration again after reflash
            upgrader.exec_command(
                "rm /etc/openwisp/checksum 2> /dev/null", exit_codes=[0, -1, 1]
            )
            output, exit_code = upgrader.exec_command(
                command, timeout=timeout, exit_codes=[0, -1]
            )
            upgrader.log(output)
        except Exception as e:
            # In some cases, for some unknown reason, the sysupgrade command
            # returns a non zero exit code, but it is carried out anyway.
            # This is a workaround to recognize this false positive and ignore it.
            error = str(e)
            for pattern in cls._false_positives:
                if re.search(pattern, error):
                    break
            else:
                failure_queue.put(e)
        upgrader.disconnect()

    def _refresh_addresses(self):
        """
        reloads the device info from the DB to
        handle cases in which the IP has changed
        """
        self.connection.device.refresh_from_db()
        self.connection = self.connection.get_working_connection(self.connection.device)
        self.addresses = self.connection.get_addresses()

    def _log_reconnecting_error(self, attempt):
        addresses = ", ".join(self.addresses)
        self.log(
            _(
                "Trying to reconnect to device at {addresses} (attempt n.{attempt})...".format(
                    addresses=addresses, attempt=attempt
                )
            ),
            save=False,
        )

    def _write_checksum(self, checksum):
        for attempt in range(1, self.RECONNECT_MAX_RETRIES + 1):
            try:
                self._refresh_addresses()
            except NoWorkingDeviceConnectionError as error:
                if error.connection:
                    self.addresses = error.connection.get_addresses()
                self._log_reconnecting_error(attempt)
                if not str(error):
                    error = _("connection failed")
                self.log(
                    _(
                        "Device not reachable yet, ({0}).\n"
                        "retrying in {1} seconds...".format(
                            error, self.RECONNECT_RETRY_DELAY
                        )
                    )
                )
                sleep(self.RECONNECT_RETRY_DELAY)
                continue
            self._log_reconnecting_error(attempt)
            self.log(
                _("Connected! Writing checksum " f"file to {self.CHECKSUM_FILE}"),
                save=False,
            )
            self.upgrade_operation.update_progress(UpgradeProgress.RECONNECTED)
            checksum_dir = os.path.dirname(self.CHECKSUM_FILE)
            self.exec_command(f"mkdir -p {checksum_dir}")
            self.exec_command(f"echo {checksum} > {self.CHECKSUM_FILE}")
            self.disconnect()
            self.log(_("Upgrade completed successfully."), save=False)
            return
        # if all previous attempts failed
        device = self.upgrade_operation.device
        if (
            type(device)
            .objects.filter(pk=device.pk, organization__is_active=False)
            .exists()
        ):
            self.log(
                _(
                    "The organization is disabled, which can prevent reconnection. "
                    "The firmware result could not be confirmed."
                )
            )
        raise ReconnectionFailed(
            "Giving up, device not reachable anymore after upgrade"
        )
