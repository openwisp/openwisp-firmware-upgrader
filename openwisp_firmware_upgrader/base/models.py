import logging
import random
from datetime import UTC, timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path

import jsonschema
import swapper
from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.core.exceptions import NON_FIELD_ERRORS, ObjectDoesNotExist, ValidationError
from django.core.validators import MaxValueValidator
from django.db import models, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from kombu.exceptions import OperationalError
from openwisp_notifications.signals import notify
from private_storage.fields import PrivateFileField

from openwisp_controller.connection.exceptions import NoWorkingDeviceConnectionError
from openwisp_users.mixins import ShareableOrgMixin
from openwisp_utils.base import TimeStampedEditableModel

from .. import settings as app_settings
from ..constants import (
    DEACTIVATED_DEVICE_FIRMWARE_ERROR,
    DEACTIVATED_DEVICE_UPGRADE_OPERATION_ERROR,
)
from ..exceptions import (
    FirmwareUpgradeOptionsException,
    ReconnectionFailed,
    RecoverableFailure,
    UpgradeAborted,
    UpgradeCancelled,
    UpgradeNotNeeded,
)
from ..permissions import upgrade_permissions
from ..signals import firmware_upgrader_log_updated
from ..swapper import get_model_name, load_model
from ..tasks import (
    batch_upgrade_operation,
    create_all_device_firmwares,
    create_device_firmware,
    extract_firmware_metadata,
    retry_pending_upgrade,
    upgrade_firmware,
)
from ..utils import (
    UpgradeProgress,
    compat_blocks_pairing,
    escape_notification_message,
    get_upgrader_class_for_device,
    get_upgrader_class_from_device_connection,
    get_upgrader_schema_for_device,
)

logger = logging.getLogger(__name__)
PROGRESS_MIN = 0
PROGRESS_MAX = 100

_INVALID_HEADERS = [
    (b"\xff\xd8\xff", _("JPEG image")),
    (b"\x89PNG\r\n\x1a\n", _("PNG image")),
    (b"%PDF", _("PDF document")),
    (b"GIF87a", _("GIF image")),
    (b"GIF89a", _("GIF image")),
    (b"PK\x03\x04", _("ZIP archive")),
    (b"\x7fELF", _("ELF binary")),
    (b"<html", _("HTML file")),
    (b"<!DOC", _("HTML document")),
    (b"<?xml", _("XML file")),
]
# only openwrt is supported today, add more distro names here as
# support for other firmware types is added
_KNOWN_DISTROS = frozenset(
    {
        "openwrt",
    }
)


def lock_category(category_id):
    load_model("Category").objects.select_for_update().filter(pk=category_id).first()


def _notify_after_commit(**kwargs):
    """
    Send a notification after the transaction commits.

    Each callback keeps the arguments it was given. If sending fails, Django
    logs the error and continues with other work without retrying the send.
    """
    transaction.on_commit(lambda: notify.send(**kwargs), robust=True)


class UpgradeOptionsMixin(models.Model):
    upgrade_options = models.JSONField(default=dict, blank=True)

    class Meta:
        abstract = True

    def validate_upgrade_options(self):
        if not self.upgrade_options:
            return
        try:
            upgrader_class = self.upgrader_class
        except ObjectDoesNotExist:
            raise ValidationError(
                _("No related connection or credentials found for this device.")
            )
        if not getattr(upgrader_class, "SCHEMA"):
            raise ValidationError(
                _("Using upgrade options is not allowed with this upgrader.")
            )
        try:
            upgrader_class.validate_upgrade_options(self.upgrade_options)
        except jsonschema.ValidationError:
            raise ValidationError("The upgrade options are invalid")
        except FirmwareUpgradeOptionsException as error:
            raise ValidationError(*error.args)

    def clean(self):
        super().clean()
        self.validate_upgrade_options()


class StatusTrackingMixin:
    @classmethod
    def from_db(cls, db, field_names, values, **kwargs):
        instance = super().from_db(db, field_names, values, **kwargs)
        if "status" in field_names:
            instance._previous_status = instance.status
        return instance


class AbstractCategory(ShareableOrgMixin, TimeStampedEditableModel):
    name = models.CharField(max_length=64, db_index=True)
    description = models.TextField(blank=True)

    def __str__(self):
        return self.name

    class Meta:
        abstract = True
        verbose_name = _("Firmware Category")
        verbose_name_plural = _("Firmware Categories")
        unique_together = ("name", "organization")


class AbstractBuild(TimeStampedEditableModel):
    category = models.ForeignKey(
        get_model_name("Category"),
        on_delete=models.CASCADE,
        verbose_name=_("firmware category"),
        help_text=_(
            "if you have different firmware types "
            "eg: (BGP routers, wifi APs, DSL gateways) "
            "create a category for each."
        ),
    )
    version = models.CharField(max_length=32, db_index=True)
    os = models.CharField(
        _("OS identifier"),
        max_length=64,
        blank=True,
        null=True,
        help_text=_(
            "OS identifier as presented by the device, "
            "used to automatically recognize the firmware "
            "image used by new devices that register "
            "into the system"
        ),
    )
    changelog = models.TextField(
        _("change log"),
        blank=True,
        help_text=_(
            "descriptive text indicating what "
            "has changed since the previous "
            "version, if applicable"
        ),
    )

    BUILD_STATUS_ANALYZING = "analyzing"
    BUILD_STATUS_SUCCESS = "success"
    BUILD_STATUS_INCOMPLETE = "incomplete"
    BUILD_STATUS_FAILED = "failed"
    BUILD_STATUS_INVALID = "invalid"
    BUILD_STATUS_MANUALLY_CONFIRMED = "manually_confirmed"

    BUILD_STATUS_CHOICES = [
        (BUILD_STATUS_ANALYZING, _("Analyzing")),
        (BUILD_STATUS_SUCCESS, _("Success")),
        (BUILD_STATUS_INCOMPLETE, _("Incomplete")),
        (BUILD_STATUS_FAILED, _("Failed")),
        (BUILD_STATUS_INVALID, _("Invalid")),
        (BUILD_STATUS_MANUALLY_CONFIRMED, _("Manually Confirmed")),
    ]

    status = models.CharField(
        _("extraction status"),
        max_length=20,
        choices=BUILD_STATUS_CHOICES,
        default=BUILD_STATUS_ANALYZING,
        db_index=True,
    )

    class Meta:
        abstract = True
        verbose_name = _("Firmware Build")
        verbose_name_plural = _("Firmware Builds")
        unique_together = ("category", "version")
        ordering = ("-created",)

    def __str__(self):
        try:
            return f"{self.category} v{self.version}"
        except ObjectDoesNotExist:
            return super().__str__()

    @property
    def organization_id(self):
        return self.category.organization_id

    def clean(self):
        # Make sure that ('category__organization', 'os') is unique too
        try:
            category = self.category
        except ObjectDoesNotExist:
            return
        if not self.os:
            return
        if (
            load_model("Build")
            .objects.filter(category__organization=category.organization, os=self.os)
            .exclude(pk=self.pk)
            .exists()
        ):
            raise ValidationError(
                {
                    "os": _(
                        f'A build with this OS identifier ("{self.os}") and '
                        f'organization ("{category.organization}") already exists'
                    )
                }
            )

    def batch_upgrade(
        self,
        firmwareless,
        upgrade_options=None,
        group=None,
        location=None,
        is_persistent=True,
        scheduled_at=None,
        initiated_by=None,
    ):
        upgrade_options = upgrade_options or {}
        FirmwareImage = load_model("FirmwareImage")
        if not self.firmwareimage_set.exists():
            raise ValidationError(_("This build has no firmware images."))
        unconfirmed = self.firmwareimage_set.exclude(
            extraction_status__in=FirmwareImage.PAIRING_ELIGIBLE_STATUSES
        )
        if unconfirmed.exists():
            raise ValidationError(
                _(
                    "All firmware images must have their metadata extracted "
                    "or manually confirmed before a mass upgrade can be scheduled"
                )
            )
        firmwareless = bool(firmwareless)
        # Check if there are any devices to upgrade with the given filters
        dry_run_result = load_model("BatchUpgradeOperation").dry_run(
            build=self, group=group, location=location
        )
        # If no devices match the filters, don't start the upgrade
        if not (
            dry_run_result["device_firmwares"].exists()
            or (firmwareless and dry_run_result["devices"].exists())
        ):
            raise ValidationError(
                _(
                    "No devices found matching the specified filters. "
                    "Please adjust your group and/or location filters."
                )
            )
        batch = load_model("BatchUpgradeOperation")(
            build=self,
            upgrade_options=upgrade_options,
            group=group,
            location=location,
            is_persistent=is_persistent,
            firmwareless=firmwareless,
            scheduled_at=scheduled_at,
            initiated_by=initiated_by,
            status="scheduled" if scheduled_at else "idle",
        )
        with transaction.atomic():
            lock_category(self.category_id)
            batch.full_clean()
            batch.save()
        if scheduled_at:
            return batch
        transaction.on_commit(
            lambda: batch_upgrade_operation.delay(batch.pk, firmwareless)
        )
        return batch

    def _find_related_device_firmwares(
        self, select_devices=False, group=None, location=None
    ):
        """
        Returns all the DeviceFirmware objects related to the firmware
        category of this build that have not been installed yet
        """
        related = ["image"]
        if select_devices:
            related.append("device")
        qs = (
            load_model("DeviceFirmware")
            .objects.all()
            .select_related(*related)
            .filter(image__build__category_id=self.category_id)
            .exclude(image__build=self, installed=True)
            .exclude(device___is_deactivated=True)
            .order_by("-created")
        )
        if group:
            qs = qs.filter(device__group=group)
        if location:
            qs = qs.filter(device__devicelocation__location=location)
        return qs

    def _find_firmwareless_devices(self, boards=None, group=None, location=None):
        """
        Returns devices which have no related DeviceFirmware
        but that are upgradable to one of the image of this build
        """
        if boards is None:
            boards = []
            for image in self.firmwareimage_set.all():
                boards += image.boards
        Device = swapper.load_model("config", "Device")
        qs = Device.objects.filter(
            devicefirmware__isnull=True,
            model__in=boards,
        ).exclude(_is_deactivated=True)
        if self.category.organization_id:
            qs = qs.filter(organization_id=self.category.organization_id)
        if group:
            qs = qs.filter(group=group)
        if location:
            qs = qs.filter(devicelocation__location=location)
        return qs.order_by("-created")

    @classmethod
    def image_post_delete_handler(cls, sender, instance, origin, using, **kwargs):
        # A parent cascade also deletes the build itself
        if (
            not isinstance(origin, sender)
            and getattr(origin, "model", None) is not sender
        ):
            return
        build_id = instance.build_id

        def update_build_status():
            build = cls.objects.filter(pk=build_id).first()
            if build is not None:
                build.update_extraction_status(notify_complete=False)

        transaction.on_commit(update_build_status, using=using)

    def update_extraction_status(self, notify_complete=True):
        Build = load_model("Build")
        FirmwareImage = load_model("FirmwareImage")
        final_statuses = {
            Build.BUILD_STATUS_SUCCESS,
            Build.BUILD_STATUS_INCOMPLETE,
            Build.BUILD_STATUS_FAILED,
            Build.BUILD_STATUS_INVALID,
            Build.BUILD_STATUS_MANUALLY_CONFIRMED,
        }
        analyzing = {
            FirmwareImage.STATUS_UNCONFIRMED,
            FirmwareImage.STATUS_IN_PROGRESS,
        }
        new_status = None
        # lock the build row and its image rows for the whole
        # read-compute-write cycle, so a concurrent file change
        # (which reset's image status and forces the build back to "analyzing")
        # cannot be silently overwritten by a stale aggregate computed here
        with transaction.atomic():
            try:
                current_status = (
                    Build.objects.select_for_update()
                    .values_list("status", flat=True)
                    .get(pk=self.pk)
                )
            except Build.DoesNotExist:
                return
            statuses = set(
                FirmwareImage.objects.select_for_update()
                .filter(build_id=self.pk)
                .values_list("extraction_status", flat=True)
            )
            if not statuses:
                Build.objects.filter(pk=self.pk).exclude(
                    status=Build.BUILD_STATUS_ANALYZING
                ).update(status=Build.BUILD_STATUS_ANALYZING)
                self.status = Build.BUILD_STATUS_ANALYZING
                return
            if statuses & analyzing and current_status in final_statuses:
                self.status = current_status
                return
            if statuses & analyzing:
                new_status = Build.BUILD_STATUS_ANALYZING
            elif FirmwareImage.STATUS_INVALID in statuses:
                new_status = Build.BUILD_STATUS_INVALID
            elif FirmwareImage.STATUS_FAILED in statuses:
                new_status = Build.BUILD_STATUS_FAILED
            elif FirmwareImage.STATUS_INCOMPLETE in statuses:
                new_status = Build.BUILD_STATUS_INCOMPLETE
            elif FirmwareImage.STATUS_MANUALLY_CONFIRMED in statuses:
                new_status = self.BUILD_STATUS_MANUALLY_CONFIRMED
            else:
                new_status = self.BUILD_STATUS_SUCCESS
            if current_status == new_status:
                self.status = new_status
                return
            Build.objects.filter(pk=self.pk).update(status=new_status)
            self.status = new_status
        if notify_complete:
            transaction.on_commit(partial(self._notify_extraction_complete, new_status))

    def _notify_extraction_complete(self, new_status):
        if new_status == self.BUILD_STATUS_INVALID:
            return
        level = (
            "info"
            if new_status
            in (
                self.BUILD_STATUS_SUCCESS,
                self.BUILD_STATUS_MANUALLY_CONFIRMED,
            )
            else "warning"
        )
        status_display = dict(self.BUILD_STATUS_CHOICES)[new_status]
        try:
            opts = self.__class__._meta
            admin_url = reverse(
                f"admin:{opts.app_label}_{opts.model_name}_change",
                args=[str(self.pk)],
            )
            message = format_html(
                _(
                    'Metadata extraction for build <a href="{url}">{build}</a> '
                    "completed with status: {status}."
                ),
                url=admin_url,
                build=self,
                status=status_display,
            )
            notify.send(
                sender=self.category.organization or self,
                type="generic_message",
                level=level,
                url=admin_url,
                target=self,
                message=message,
            )
        except Exception:
            logger.exception("Failed to send build extraction completion notification")


def get_build_directory(instance, filename):
    build_pk = str(instance.build.pk)
    return "/".join([build_pk, filename])


class AbstractFirmwareImage(TimeStampedEditableModel):
    build = models.ForeignKey(get_model_name("Build"), on_delete=models.CASCADE)
    file = PrivateFileField(
        "File",
        upload_to=get_build_directory,
        max_file_size=app_settings.MAX_FILE_SIZE,
        storage=app_settings.PRIVATE_STORAGE_INSTANCE,
        max_length=255,
    )
    type = models.CharField(
        blank=True,
        max_length=128,
        help_text=_(
            "firmware image type: model or "
            "architecture. Leave blank to attempt "
            "determining automatically"
        ),
    )

    STATUS_UNCONFIRMED = "unconfirmed"
    STATUS_IN_PROGRESS = "in_progress"
    STATUS_SUCCESS = "success"
    STATUS_INCOMPLETE = "incomplete"
    STATUS_FAILED = "failed"
    STATUS_MANUALLY_CONFIRMED = "manually_confirmed"
    STATUS_INVALID = "invalid"
    LOCKED_STATUSES = (STATUS_SUCCESS, STATUS_MANUALLY_CONFIRMED)
    PAIRING_ELIGIBLE_STATUSES = LOCKED_STATUSES + (STATUS_INCOMPLETE,)

    FAILURE_UNSUPPORTED = "unsupported_format"
    FAILURE_OOM = "out_of_memory"
    FAILURE_INVALID = "invalid_file"
    FAILURE_TIMEOUT = "timeout"

    EXTRACTION_STATUS_CHOICES = [
        (STATUS_UNCONFIRMED, _("Unconfirmed")),
        (STATUS_IN_PROGRESS, _("In Progress")),
        (STATUS_SUCCESS, _("Success")),
        (STATUS_INCOMPLETE, _("Incomplete")),
        (STATUS_FAILED, _("Failed")),
        (STATUS_MANUALLY_CONFIRMED, _("Manually Confirmed")),
        (STATUS_INVALID, _("Invalid")),
    ]

    FAILURE_REASON_CHOICES = [
        (FAILURE_UNSUPPORTED, _("Unsupported format")),
        (FAILURE_OOM, _("Out of memory")),
        (FAILURE_INVALID, _("Invalid file")),
        (FAILURE_TIMEOUT, _("Extraction timed out")),
    ]

    extraction_status = models.CharField(
        _("extraction status"),
        max_length=20,
        choices=EXTRACTION_STATUS_CHOICES,
        default=STATUS_UNCONFIRMED,
        db_index=True,
    )
    extraction_log = models.TextField(_("extraction log"), blank=True)
    failure_reason = models.CharField(
        _("failure reason"),
        max_length=20,
        choices=FAILURE_REASON_CHOICES,
        blank=True,
        default="",
    )
    extraction_claimed_at = models.DateTimeField(
        _("extraction claimed at"), blank=True, null=True
    )
    board = models.CharField(_("board"), max_length=200, blank=True)
    compatible = models.TextField(_("compatible"), default="", blank=True)
    target = models.CharField(_("target"), max_length=100, blank=True)
    fw_version = models.CharField(_("firmware version"), max_length=50, blank=True)
    compat_version = models.CharField(_("compat version"), max_length=10, blank=True)
    source = models.CharField(_("source"), max_length=20, blank=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._sync_original()

    def _sync_original(self, fields=None):
        if fields is None or "extraction_status" in fields:
            self._original_extraction_status = self.__dict__.get("extraction_status")
        if fields is None or "board" in fields:
            self._original_board = self.__dict__.get("board")

    def refresh_from_db(self, using=None, fields=None, **kwargs):
        if fields is not None:
            fields = tuple(fields)
        super().refresh_from_db(using=using, fields=fields, **kwargs)
        self._sync_original(fields=fields)

    def save(self, *args, **kwargs):
        persisted_file = None
        file_changed = False
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            update_fields = tuple(update_fields)
            kwargs["update_fields"] = update_fields
        file_in_save = update_fields is None or "file" in update_fields
        if not self._state.adding and self.pk and file_in_save:
            persisted_file = (
                self.__class__.objects.filter(pk=self.pk)
                .values_list("file", flat=True)
                .first()
            )
            file_changed = (
                persisted_file is not None and persisted_file != self.file.name
            )
        if not file_changed:
            super().save(*args, **kwargs)
            self._sync_original()
            return
        old_file_name = persisted_file
        # lock the build row before writing this image row, matching the
        # lock order used by Build.update_extraction_status(), so the two
        # code paths cannot deadlock against each other
        Build = load_model("Build")
        with transaction.atomic():
            Build.objects.select_for_update().get(pk=self.build_id)
            super().save(*args, **kwargs)
            self.__class__.reset_metadata_and_schedule_extraction(
                self.__class__.objects.filter(pk=self.pk)
            )
        self.extraction_status = self.STATUS_UNCONFIRMED
        self.extraction_log = ""
        self.failure_reason = ""
        self.board = ""
        self.compatible = ""
        self.target = ""
        self.fw_version = ""
        self.compat_version = ""
        self.source = ""
        self._sync_original()
        if old_file_name and old_file_name != self.file.name:
            transaction.on_commit(partial(self._remove_file, old_file_name))

    class Meta:
        abstract = True
        verbose_name = _("Firmware Image")
        verbose_name_plural = _("Firmware Images")
        unique_together = ("build", "type")

    def __str__(self):
        if hasattr(self, "build"):
            label = str(self.build)
            if self.board:
                label += f": {self.board}"
                if self.target:
                    label += f" ({self.target})"
                if self.fw_version and self.fw_version != self.build.version:
                    label += f" v{self.fw_version}"
            elif self.type:
                label += f": {self.type}"
            return label
        return super().__str__()

    @property
    def boards(self):
        return [self.board] if self.board else []

    @property
    def organization_id(self):
        return self.build.category.organization_id

    def clean(self):
        self._clean_type()
        self._validate_unique_type()
        original = None
        if not self._state.adding and self.pk:
            original = (
                self.__class__.objects.filter(pk=self.pk)
                .values(
                    "extraction_status",
                    "board",
                    "compatible",
                    "target",
                    "fw_version",
                    "compat_version",
                    "source",
                    "file",
                    "build_id",
                )
                .first()
            )
        self._validate_locked(original)
        self._validate_file_replacement(original)
        self._validate_build_unchanged(original)
        self._validate_file_header(original)
        self._validate_rootfs()

    def confirm_metadata(self, source=None, update_fields=None):
        if not self.board:
            raise ValidationError(
                {"board": _("Board is required to manually confirm this image.")}
            )
        if source is not None:
            self.source = source
        self.extraction_status = self.STATUS_MANUALLY_CONFIRMED
        self.failure_reason = ""
        if update_fields is not None:
            update_fields = set(update_fields) | {
                "extraction_status",
                "failure_reason",
                "modified",
            }
            if source is not None:
                update_fields.add("source")
        self.save(update_fields=update_fields)
        self.build.update_extraction_status()

    def delete(self, *args, **kwargs):
        super().delete(*args, **kwargs)
        self._remove_file(self.file.name)

    @classmethod
    def _remove_file(cls, file_path):
        """
        Deletes a file and cleans up its parent directory if empty.
        Handles corner cases gracefully and logs accordingly.
        """
        storage = cls.file.field.storage
        try:
            storage.delete(file_path)
            logger.info("Deleted firmware file: %s", file_path)
        except Exception as e:
            logger.error("Error deleting firmware file %s: %s", file_path, str(e))
            return False
        # Delete the directory if empty
        try:
            dir_path = str(Path(file_path).parent)
            if not dir_path or dir_path == ".":
                return True
            dirs, files = storage.listdir(dir_path)
            if dirs or files:
                logger.debug("Directory %s is not empty, skipping deletion", dir_path)
                return True
            storage.delete(dir_path)
        except FileNotFoundError:
            logger.debug("Directory %s already removed", dir_path)
        except Exception as error:
            logger.error("Could not delete directory %s: %s", dir_path, str(error))
        else:
            logger.info("Deleted empty directory: %s", dir_path)
        return True

    def _clean_type(self):
        """
        auto determine type if missing
        """
        if self.type:
            return
        filename = self.file.name
        # expected shape: <distro>-<version>-<target>-<profile>-<suffix>
        # the distro and version tokens are removed so that two releases of
        # the same image share one type; mass upgrade match images by type
        filename = filename.rsplit("/", 1)[-1]
        parts = filename.split("-")
        if parts and parts[0].lower() in _KNOWN_DISTROS:
            parts = parts[1:]
            if parts and parts[0][:1].isdigit():
                parts = parts[1:]
        self.type = "-".join(parts)

    @classmethod
    def reset_metadata_and_schedule_extraction(cls, queryset):
        pks = list(queryset.values_list("pk", flat=True))
        if not pks:
            return
        build_ids = set(queryset.values_list("build_id", flat=True))
        Build = load_model("Build")
        with transaction.atomic():
            # lock the builds before the image rows, in a stable order, matching
            # Build.update_extraction_status() and the file replacement path
            list(
                Build.objects.select_for_update()
                .filter(pk__in=build_ids)
                .order_by("pk")
                .values_list("pk", flat=True)
            )
            queryset.update(
                extraction_status=cls.STATUS_UNCONFIRMED,
                extraction_log="",
                failure_reason="",
                board="",
                compatible="",
                target="",
                fw_version="",
                compat_version="",
                source="",
            )
            Build.objects.filter(pk__in=build_ids).update(
                status=Build.BUILD_STATUS_ANALYZING
            )
        for pk in pks:
            transaction.on_commit(partial(extract_firmware_metadata.delay, str(pk)))

    @classmethod
    def trigger_metadata_extraction(cls, instance, created, **kwargs):
        if not created:
            return
        Build = load_model("Build")
        Build.objects.filter(pk=instance.build_id).update(
            status=Build.BUILD_STATUS_ANALYZING
        )
        transaction.on_commit(
            partial(extract_firmware_metadata.delay, str(instance.pk))
        )

    def _validate_locked(self, original):
        if not original:
            return
        if (
            original["extraction_status"] not in self.LOCKED_STATUSES
            and self.extraction_status not in self.LOCKED_STATUSES
        ):
            return
        for field in (
            "board",
            "compatible",
            "target",
            "fw_version",
            "compat_version",
            "source",
        ):
            original_val = original[field]
            if getattr(self, field) != original_val:
                raise ValidationError(
                    _("Metadata fields are read-only after confirmation.")
                )

    def _validate_file_replacement(self, original):
        if not original or self.file.name == original["file"]:
            return
        DeviceFirmware = load_model("DeviceFirmware")
        if DeviceFirmware.objects.filter(image=self.pk).exists():
            raise ValidationError(
                {
                    "file": _(
                        "The file cannot be replaced because this image is "
                        "currently assigned to one or more devices."
                    )
                }
            )

    def _validate_build_unchanged(self, original):
        if original and original["build_id"] != self.build_id:
            raise ValidationError(
                {
                    "build": _(
                        "The build cannot be changed because the image has been created."
                    )
                }
            )

    def _validate_file_header(self, original):
        if not self.file:
            return
        if original and original["file"] == self.file.name:
            return
        try:
            self.file.seek(0)
            header = self.file.read(16)
            self.file.seek(0)
        except (IOError, OSError):
            return
        for magic, file_type in _INVALID_HEADERS:
            if header[: len(magic)] == magic:
                raise ValidationError(
                    {
                        "file": _(
                            "This file appears to be a %(type)s, not a firmware "
                            "image. Please upload a valid firmware image."
                        )
                        % {"type": file_type}
                    }
                )

    def _validate_rootfs(self):
        if not (self.file and self.file.name):
            return
        # the OpenWrt image kind is the hyphen-separated token before the
        # extension, for example "...-squashfs-rootfs.tar.gz" -> "rootfs"
        filename = self.file.name.lower().rsplit("/", 1)[-1]
        image_type = filename.rsplit("-", 1)[-1].split(".", 1)[0]
        if image_type == "rootfs":
            raise ValidationError(
                {
                    "file": _(
                        "rootfs images are not suitable for upgrades. "
                        "Please upload a sysupgrade image instead."
                    )
                }
            )

    def _validate_unique_type(self):
        if not self.build_id or not self.type:
            return
        if (
            self.__class__.objects.filter(build_id=self.build_id, type=self.type)
            .exclude(pk=self.pk)
            .exists()
        ):
            raise ValidationError(
                {"file": _("An image of this type already exists for this build.")}
            )

    @classmethod
    def build_pre_delete_handler(cls, sender, instance, **kwargs):
        """
        Triggers deletion of firmware image files when a Build is deleted.
        """
        cls.schedule_firmware_file_deletion(build=instance)

    @classmethod
    def category_pre_delete_handler(cls, sender, instance, **kwargs):
        """
        Triggers deletion of firmware image files when a Category is deleted.
        """
        cls.schedule_firmware_file_deletion(build__category=instance)

    @classmethod
    def organization_pre_delete_handler(cls, sender, instance, **kwargs):
        """
        Triggers deletion of firmware image files when an Organization is deleted.
        """
        cls.schedule_firmware_file_deletion(build__category__organization=instance)

    @classmethod
    def schedule_firmware_file_deletion(cls, **filter_kwargs):
        """
        Schedules the deletion of firmware image files in the background.

        Args:
            **filter_kwargs: Django ORM filter arguments
        """
        # Avoid circular import
        from ..tasks import delete_firmware_files

        files_to_delete = []
        # Get all firmware images matching the filter criteria
        queryset = cls.objects.filter(**filter_kwargs)
        for image in queryset.iterator():
            if image.file and image.file.name:
                files_to_delete.append(image.file.name)
        if files_to_delete:
            # Schedule file deletion after the transaction commits.
            def dispatch_file_deletion():
                try:
                    delete_firmware_files.delay(files_to_delete)
                except Exception:
                    logger.exception("Failed to queue firmware file deletion.")

            transaction.on_commit(dispatch_file_deletion)


class AbstractDeviceFirmware(TimeStampedEditableModel):
    device = models.OneToOneField(
        swapper.get_model_name("config", "Device"), on_delete=models.CASCADE
    )
    image = models.ForeignKey(get_model_name("FirmwareImage"), on_delete=models.CASCADE)
    installed = models.BooleanField(default=False)
    _old_image = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._update_old_image()

    class Meta:
        verbose_name = _("Device Firmware")
        abstract = True

    def clean(self):
        if not hasattr(self, "image") or not hasattr(self, "device"):
            return
        if self.device.is_deactivated():
            raise ValidationError(DEACTIVATED_DEVICE_FIRMWARE_ERROR)
        if self.image_has_changed:
            if self.image.extraction_status not in self.image.PAIRING_ELIGIBLE_STATUSES:
                raise ValidationError(
                    {
                        "image": _(
                            "This firmware image's metadata has not been confirmed yet. "
                            "Metadata extraction must complete successfully "
                            "before it can be used for upgrades."
                        )
                    }
                )
            if not self.image.board:
                raise ValidationError(
                    {
                        "image": _(
                            "This firmware image has no board value. "
                            "Set the board field on the image before you use it."
                        )
                    }
                )

        will_start_upgrade = self.image_has_changed or not self.installed
        if (
            will_start_upgrade
            and self.image.board
            and self.device.model != self.image.board
        ):
            raise ValidationError(
                _("Device model and image do not match"),
                code="board_mismatch",
            )

        if (
            self.image.build.category.organization is not None
            and self.image.build.category.organization != self.device.organization
        ):
            raise ValidationError(
                {
                    "image": _(
                        "The organization of the image doesn't "
                        "match the organization of the device"
                    )
                }
            )
        # When an admin adds credentials and changes the firmware image in the
        # same save, the new credentials haven't been persisted yet at the time
        # this check runs, so without `_skip_connection_check` the form would
        # wrongly reject the change with "please add credentials".
        # `DeviceFirmwareForm` sets the flag when it sees credentials in the
        # submitted data.
        skip_connection_check = getattr(self, "_skip_connection_check", False)
        if (
            self.needs_upgrade()
            and not skip_connection_check
            and self.device.deviceconnection_set.count() < 1
        ):
            raise ValidationError(
                _(
                    "This device does not have a related connection object defined "
                    "yet and therefore it would not be possible to upgrade it, "
                    'please add one in the section named "Credentials"'
                )
            )

    @property
    def image_has_changed(self):
        return self._image_has_changed(self.image_id)

    def _image_has_changed(self, image_id):
        return self._state.adding or image_id != self._old_image.id

    def needs_upgrade(self, image_id=None):
        """Predict whether saving firmware with the given image starts an upgrade.

        An uninstalled image is retried even when its ID stays the same.
        """
        if not self.installed:
            return True
        if image_id is None or image_id == self.image_id:
            return self.image_has_changed
        return self._image_has_changed(image_id)

    def save(
        self,
        batch=None,
        upgrade=True,
        upgrade_options=None,
        is_persistent=False,
        *args,
        **kwargs,
    ):
        """Save the firmware assignment and start an upgrade if needed.

        The first save can start an upgrade. To record firmware already
        installed on a device, ``create_for_device()`` saves with
        ``upgrade=False``.
        """
        if upgrade and self.needs_upgrade():
            self.installed = False
            super().save(*args, **kwargs)
            self.create_upgrade_operation(
                batch,
                upgrade_options=upgrade_options or {},
                is_persistent=is_persistent,
            )
        else:
            super().save(*args, **kwargs)
        self._update_old_image()

    def _update_old_image(self):
        if hasattr(self, "image"):
            self._old_image = self.image

    def create_upgrade_operation(
        self, batch, upgrade_options=None, is_persistent=False
    ):
        uo_model = load_model("UpgradeOperation")
        operation = uo_model(
            device=self.device,
            image=self.image,
            upgrade_options=upgrade_options,
            is_persistent=is_persistent,
        )
        if batch:
            operation.batch = batch
            operation.is_persistent = batch.is_persistent
        if operation.is_persistent:
            operation.claimed_at = timezone.now()
        operation.full_clean()
        operation.save()
        # launch ``upgrade_firmware`` in the background (celery)
        # once changes are committed to the database
        transaction.on_commit(operation.dispatch)
        return operation

    @classmethod
    def create_for_device(cls, device, firmware_image=None):
        """
        Creates a ``DeviceFirmware`` instance for the specified device
        If ``firmware_image`` is not supplied, it will be tried
        to be determined automatically.

        May return ``None`` if it was not possible to create the DeviceFirmware.
        """
        DeviceFirmware = load_model("DeviceFirmware")
        FirmwareImage = load_model("FirmwareImage")

        if not firmware_image:
            if not device.model:
                return
            firmware_image = (
                FirmwareImage.objects.filter(
                    Q(build__category__organization_id=device.organization_id)
                    | Q(build__category__organization__isnull=True),
                    build__os=device.os,
                    board=device.model,
                    extraction_status__in=FirmwareImage.PAIRING_ELIGIBLE_STATUSES,
                )
                .order_by("-build__created")
                .first()
            )
            if not firmware_image or compat_blocks_pairing(
                firmware_image.compat_version
            ):
                return

        device_fw = DeviceFirmware(device=device, image=firmware_image, installed=True)
        try:
            device_fw.full_clean()
        except ValidationError as e:
            logger.warning(e)
            return
        device_fw.save(upgrade=False)
        return device_fw

    @classmethod
    def auto_add_device_firmware_to_device(cls, instance, created, **kwargs):
        # Automatically associate DeviceFirmware to the registered Device
        if not created:
            return
        if not instance.device.os or not instance.device.model:
            return
        transaction.on_commit(partial(create_device_firmware.delay, instance.device.pk))

    @classmethod
    def auto_create_device_firmwares(cls, instance, created, **kwargs):
        if created:
            return
        if instance.extraction_status not in instance.PAIRING_ELIGIBLE_STATUSES:
            return
        if (
            instance._original_extraction_status in instance.PAIRING_ELIGIBLE_STATUSES
            and instance._original_board == instance.board
        ):
            return
        transaction.on_commit(
            partial(create_all_device_firmwares.delay, str(instance.pk))
        )

    @classmethod
    def get_image_queryset_for_device(cls, device, device_firmware=None):
        FirmwareImage = cls.image.field.related_model
        org_or_shared = Q(build__category__organization_id=device.organization_id) | Q(
            build__category__organization__isnull=True
        )
        status_filter = Q(extraction_status__in=FirmwareImage.PAIRING_ELIGIBLE_STATUSES)
        current_image = None
        if device_firmware and hasattr(device_firmware, "image"):
            current_image = Q(pk=device_firmware.image_id)
            status_filter |= current_image
        qs = (
            FirmwareImage.objects.filter(org_or_shared, status_filter)
            .order_by("-created")
            .select_related("build", "build__category")
        )
        # if device model is defined restrict the replacement candidates
        # to the ones compatible with it, but keep the current image selectable
        if device.model:
            board_filter = Q(board=device.model)
            if current_image is not None:
                board_filter |= current_image
            qs = qs.filter(board_filter)
        # if DeviceFirmware instance already exists
        # restrict images to the ones of the same category
        if device_firmware and hasattr(device_firmware, "image"):
            qs = qs.filter(build__category_id=device_firmware.image.build.category_id)
        return qs


class AbstractBatchUpgradeOperation(
    StatusTrackingMixin, UpgradeOptionsMixin, TimeStampedEditableModel
):
    build = models.ForeignKey(get_model_name("Build"), on_delete=models.CASCADE)
    group = models.ForeignKey(
        swapper.get_model_name("config", "DeviceGroup"),
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        verbose_name=_("device group"),
    )
    location = models.ForeignKey(
        swapper.get_model_name("geo", "Location"),
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        verbose_name=_("location"),
    )
    STATUS_CHOICES = (
        ("idle", _("idle")),
        ("scheduled", _("scheduled")),
        ("in-progress", _("in progress")),
        ("success", _("completed successfully")),
        ("failed", _("completed with some failures")),
        ("cancelled", _("completed with some cancellations")),
    )
    status = models.CharField(
        max_length=12, choices=STATUS_CHOICES, default=STATUS_CHOICES[0][0]
    )
    is_persistent = models.BooleanField(
        default=True,
        verbose_name=_("persistent"),
        help_text=_(
            "if enabled, the system will keep retrying upgrades "
            "for offline devices until they succeed or are cancelled"
        ),
    )
    last_reminder_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("last reminder at"),
        help_text=_(
            "timestamp of the last pending-upgrade reminder fired for "
            "this batch, null if no reminder has been sent yet"
        ),
    )
    scheduled_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("scheduled at"),
        help_text=_(
            "future date and time at which this mass upgrade is "
            "launched, null for an immediate upgrade"
        ),
    )
    firmwareless = models.BooleanField(
        default=False,
        verbose_name=_("firmwareless"),
        help_text=_(
            "whether to include devices that have no existing firmware "
            "record when this mass upgrade launches"
        ),
    )
    initiated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="+",
        verbose_name=_("initiated by"),
        help_text=_(
            "user who requested this mass upgrade; their access is re-checked "
            "when a scheduled upgrade launches"
        ),
    )

    class Meta:
        abstract = True
        verbose_name = _("Mass upgrade operation")
        verbose_name_plural = _("Mass upgrade operations")
        indexes = [
            models.Index(fields=["status", "scheduled_at"]),
        ]

    def __str__(self):
        return f"{self.build} ({timezone.localtime(self.created).strftime('%Y-%m-%d %H:%M:%S')})"

    def clean(self):
        super().clean()
        if (
            self.group
            and self.build.category.organization
            and self.group.organization != self.build.category.organization
        ):
            raise ValidationError(
                {
                    "group": _(
                        "The organization of the group doesn't match "
                        "the organization of the build category"
                    )
                }
            )
        if (
            self.location
            and self.build.category.organization
            and self.location.organization != self.build.category.organization
        ):
            raise ValidationError(
                {
                    "location": _(
                        "The organization of the location doesn't match "
                        "the organization of the build category"
                    )
                }
            )
        stored = None if self._state.adding else self._fetch_stored_row()
        self._validate_schedule(stored)
        self._validate_is_persistent_immutable(stored)
        self._validate_scheduled_editability(stored)
        self._validate_no_conflict()

    def _fetch_stored_row(self):
        return (
            load_model("BatchUpgradeOperation")
            .objects.values(
                "status",
                "is_persistent",
                "build_id",
                "upgrade_options",
                "scheduled_at",
                "firmwareless",
            )
            .get(pk=self.pk)
        )

    def _validate_schedule(self, stored):
        """
        Enforce the min-delay/max-horizon bounds only when the schedule is set
        or changed; an unchanged stored time is left alone so a now-due batch
        is not rejected at launch.
        """
        if self.scheduled_at is None:
            if self.status == "scheduled":
                raise ValidationError(
                    {
                        "scheduled_at": _(
                            "A scheduled mass upgrade must have a scheduled time; "
                            "cancel it instead of clearing the time."
                        )
                    }
                )
            return
        if stored is not None:
            stored_at = stored["scheduled_at"]
            # The admin submits only hours and minutes. Keeping the same minute
            # must preserve stored seconds, not count as a new schedule.
            if stored_at is not None and self.scheduled_at.replace(
                second=0, microsecond=0
            ) == stored_at.replace(second=0, microsecond=0):
                self.scheduled_at = stored_at
                return
        now = timezone.now()
        min_delay = app_settings.SCHEDULE_MIN_DELAY
        max_horizon = app_settings.SCHEDULE_MAX_HORIZON
        if self.scheduled_at < now + timedelta(seconds=min_delay):
            minutes = max(1, -(-min_delay // 60))
            raise ValidationError(
                {
                    "scheduled_at": ngettext(
                        "The scheduled time must be at least %(minutes)d "
                        "minute in the future.",
                        "The scheduled time must be at least %(minutes)d "
                        "minutes in the future.",
                        minutes,
                    )
                    % {"minutes": minutes}
                }
            )
        if self.scheduled_at > now + timedelta(seconds=max_horizon):
            days = max(1, -(-max_horizon // 86400))
            raise ValidationError(
                {
                    "scheduled_at": ngettext(
                        "The scheduled time cannot be more than %(days)d "
                        "day in the future.",
                        "The scheduled time cannot be more than %(days)d "
                        "days in the future.",
                        days,
                    )
                    % {"days": days}
                }
            )

    def _validate_is_persistent_immutable(self, stored):
        """
        Reject changes to ``is_persistent`` once the batch has left the
        pre-launch states. ``idle`` and ``scheduled`` batches haven't
        dispatched anything yet, so the flag can still flip; after that
        the retry pipeline relies on it staying stable.
        """
        if stored is None or stored["status"] in ("idle", "scheduled"):
            return
        if self.is_persistent != stored["is_persistent"]:
            raise ValidationError(
                {
                    "is_persistent": _(
                        "Persistent cannot be changed after the mass "
                        "upgrade has started"
                    )
                }
            )

    def _validate_scheduled_editability(self, stored):
        """
        Keep the chosen firmware and upgrade options fixed after scheduling.
        Operators can still change when and which devices to upgrade while
        waiting, but once launch starts those choices must stay consistent
        with the device operations that have already been created.
        """
        if stored is None or stored["status"] == "idle":
            return
        if self.build_id != stored["build_id"]:
            raise ValidationError(
                {
                    "build": _(
                        "The build cannot be changed once the mass upgrade "
                        "has been scheduled or started"
                    )
                }
            )
        if self.upgrade_options != stored["upgrade_options"]:
            raise ValidationError(
                {
                    "upgrade_options": _(
                        "The upgrade options cannot be changed once the mass "
                        "upgrade has been scheduled or started"
                    )
                }
            )
        if stored["status"] == "scheduled" and self.status == "scheduled":
            return
        if self.scheduled_at != stored["scheduled_at"]:
            raise ValidationError(
                {
                    "scheduled_at": _(
                        "The scheduled time cannot be changed after the mass "
                        "upgrade has started"
                    )
                }
            )
        if self.firmwareless != stored["firmwareless"]:
            raise ValidationError(
                {
                    "firmwareless": _(
                        "The firmwareless option cannot be changed after the "
                        "mass upgrade has started"
                    )
                }
            )

    def _filters_overlap_with(self, batch):
        if self.build.category_id != batch.build.category_id:
            return False
        group_overlaps = (
            self.group_id is None
            or batch.group_id is None
            or self.group_id == batch.group_id
        )
        location_overlaps = (
            self.location_id is None
            or batch.location_id is None
            or self.location_id == batch.location_id
        )
        return group_overlaps and location_overlaps

    def _validate_no_conflict(self):
        """
        Reject creation or update (including reschedules and status edits)
        when an active batch or an active per-device operation already covers
        this batch's device population: launching a second upgrade over the
        same devices would flash them twice and make progress reporting
        meaningless.
        """
        conflict = self._find_conflict()
        if conflict:
            raise ValidationError(conflict)

    def _find_conflict(self):
        """
        Check whether another active upgrade could target the same devices.

        - Check other waiting or running batches for the same firmware category.
          Their group and location filters may select the same devices. A missing
          filter means all groups or locations are included.
        - Check whether any selected device already has a running upgrade or a
          pending retry, including upgrades started outside a batch.

        Return a message identifying the conflict, or None if there is none.
        Check both when saving the schedule and when launching it, because
        another upgrade may have started while this batch was waiting.
        """
        # Unset group/location filters cover every value, so compare populations
        # rather than requiring two batches to have identical filters.
        Batch = load_model("BatchUpgradeOperation")
        active = (
            Batch.objects.filter(
                status__in=("idle", "scheduled", "in-progress"),
                build__category_id=self.build.category_id,
            )
            .exclude(pk=self.pk)
            .select_related("build")
        )
        for existing in active.iterator():
            if self._filters_overlap_with(existing):
                if existing.scheduled_at:
                    local = timezone.localtime(existing.scheduled_at)
                    when = "%s (%s)" % (local.strftime("%Y-%m-%d %H:%M"), local.tzinfo)
                else:
                    when = _("immediate execution")
                return _(
                    "A conflicting mass upgrade already exists: operation "
                    "%(pk)s (status: %(status)s, scheduled for %(when)s)."
                ) % {
                    "pk": existing.pk,
                    "status": existing.get_status_display(),
                    "when": when,
                }
        # Standalone upgrades have no batch filters. Check their device IDs
        # against both recorded-firmware and optional firmwareless targets.
        UpgradeOperation = load_model("UpgradeOperation")
        device_filter = models.Q(
            device_id__in=self.build._find_related_device_firmwares(
                group=self.group, location=self.location
            ).values_list("device_id", flat=True)
        )
        if self.firmwareless:
            device_filter |= models.Q(
                device_id__in=self.build._find_firmwareless_devices(
                    group=self.group, location=self.location
                ).values_list("pk", flat=True)
            )
        clashing = UpgradeOperation.objects.filter(
            device_filter, status__in=UpgradeOperation.CANCELLABLE_STATUS
        )
        if self.pk is not None:
            # Device upgrades created by this batch belong to this run.
            # Only upgrades started by a different run should block it.
            clashing = clashing.exclude(batch_id=self.pk)
        clash = clashing.first()
        if clash:
            return _(
                "A device in this upgrade already has an active operation "
                "(device %(device)s, status: %(status)s)."
            ) % {"device": clash.device_id, "status": clash.get_status_display()}
        return None

    def upgrade(self, firmwareless=None):
        """Start an upgrade for each device selected by this mass upgrade.

        Stop if the batch was cancelled or its device upgrades already exist.
        Read the saved batch while holding its database lock, so two workers
        cannot start the same batch at the same time.
        """
        with transaction.atomic():
            # Cancelled or completed batches must not be restarted by a queued task.
            locked = (
                self._meta.model.objects.select_for_update()
                .filter(pk=self.pk, status__in=("idle", "in-progress"))
                .first()
            )
            if locked is None or locked.upgradeoperation_set.exists():
                return
            self.refresh_from_db()
            # Recovered scheduled launches may replay tasks with old options.
            # Use the saved selection for both authorization and child creation.
            if self.scheduled_at is not None or firmwareless is None:
                firmwareless = self.firmwareless
            # Authorization may change while a scheduled launch waits in the queue.
            if self.scheduled_at is not None and not self._initiator_can_launch():
                self.status = "failed"
                self.save(update_fields=["status", "modified"])
                self._scheduled_validation_failed(
                    reason=_(
                        "the user who scheduled it no longer has permission to run it"
                    )
                )
                return
            self.status = "in-progress"
            self.save(update_fields=["status", "modified"])
            # Queue children only after the whole batch transaction commits,
            # so early child completion cannot prematurely finish the batch.
            self._creating_upgrade_operations = True
            try:
                created = self.upgrade_related_devices()
                if firmwareless:
                    created += self.upgrade_firmwareless_devices()
            finally:
                self._creating_upgrade_operations = False

            if not created:
                if self.upgradeoperation_set.exists():
                    self.calculate_and_update_status()
                    return
                # Devices may have been removed or upgraded while the batch waited
                self.status = "failed"
                self.save(update_fields=["status", "modified"])
                self._launch_without_eligible_devices()

    @classmethod
    def send_pending_reminders(cls):
        """
        Notifies organization admins about persistent batches that still have
        pending children after the configured reminder period has elapsed.
        """
        period = app_settings.PERSISTENT_REMINDER_PERIOD
        threshold = timezone.now() - timedelta(seconds=period)
        due_condition = Q(last_reminder_at__lte=threshold) | Q(
            last_reminder_at__isnull=True, created__lte=threshold
        )
        qs = (
            cls.objects.filter(
                status="in-progress",
                is_persistent=True,
                upgradeoperation__status="pending",
            )
            .filter(due_condition)
            .distinct()
        )
        for batch in qs.iterator():
            pending_count = batch.upgradeoperation_set.filter(status="pending").count()
            if not pending_count:
                continue
            with transaction.atomic():
                claimed = (
                    cls.objects.filter(
                        pk=batch.pk, status="in-progress", is_persistent=True
                    )
                    .filter(due_condition, upgradeoperation__status="pending")
                    .update(last_reminder_at=timezone.now())
                )
                if not claimed:
                    continue
                description = ngettext(
                    "%(count)d device is still pending in mass upgrade %(batch)s.",
                    "%(count)d devices are still pending in mass upgrade %(batch)s.",
                    pending_count,
                ) % {"count": pending_count, "batch": batch}
                _notify_after_commit(
                    sender=batch,
                    type="generic_message",
                    target=batch,
                    message=escape_notification_message(description),
                    target_url_suffix="?status=pending",
                )

    @staticmethod
    def dry_run(build, group=None, location=None):
        related_device_fw = build._find_related_device_firmwares(
            select_devices=True, group=group, location=location
        )
        firmwareless_devices = build._find_firmwareless_devices(
            group=group, location=location
        )
        return {
            "device_firmwares": related_device_fw,
            "devices": firmwareless_devices,
        }

    def upgrade_related_devices(self):
        """
        upgrades all devices which have an
        existing related DeviceFirmware
        """
        device_firmwares = self.build._find_related_device_firmwares(
            group=self.group, location=self.location
        )
        created = 0
        for device_fw in device_firmwares:
            image = self.build.firmwareimage_set.filter(
                type=device_fw.image.type
            ).first()
            if not image:
                continue
            device_fw.image = image
            if self._launch_device_firmware(device_fw):
                created += 1
        return created

    def upgrade_firmwareless_devices(self):
        """
        upgrades all devices which do not
        have a related DeviceFirmware yet
        (referred as "firmwareless")
        """
        # for each image, find related "firmwareless"
        # devices and perform upgrade one by one
        DeviceFirmware = load_model("DeviceFirmware")
        created = 0
        for image in self.build.firmwareimage_set.all():
            devices = self.build._find_firmwareless_devices(
                image.boards, group=self.group, location=self.location
            )
            for device in devices:
                device_fw = DeviceFirmware(device=device, image=image)
                if self._launch_device_firmware(device_fw):
                    created += 1
        return created

    def _launch_device_firmware(self, device_fw):
        try:
            with transaction.atomic():
                if self.scheduled_at is not None:
                    # Targets can appear after preflight authorization. Lock and
                    # reload each device so its organization cannot change
                    # between this check and committing the child operation.
                    Device = swapper.load_model("config", "Device")
                    try:
                        device = Device.objects.select_for_update().get(
                            pk=device_fw.device_id
                        )
                    except Device.DoesNotExist:
                        logger.warning(
                            "Skipped device %s in mass upgrade %s: device was deleted",
                            device_fw.device_id,
                            self,
                        )
                        return False
                    user = self.initiated_by
                    if user is None or not user.is_active:
                        return False
                    if not user.is_superuser and str(device.organization_id) not in {
                        str(org_id) for org_id in user.organizations_managed
                    }:
                        return False
                    device_fw.device = device
                device_fw.full_clean()
                device_fw.save(self, upgrade_options=self.upgrade_options)
        except ValidationError as error:
            model_errors = error.update_error_dict({}).get(NON_FIELD_ERRORS, ())
            if any(item.code == "board_mismatch" for item in model_errors):
                UpgradeOperation = load_model("UpgradeOperation")
                operation = UpgradeOperation(
                    device=device_fw.device,
                    image=device_fw.image,
                    batch=self,
                    status="aborted",
                    is_persistent=self.is_persistent,
                )
                operation.log_line(
                    _("Aborted: %(reason)s") % {"reason": "; ".join(error.messages)},
                    save=False,
                )
                operation.save()
                return False

            # Other validation failures, such as a missing connection, are skipped
            logger.warning(
                "Skipped device %s in mass upgrade %s: %s",
                device_fw.device,
                self,
                error.messages,
            )
            return False
        return True

    def _launch_without_eligible_devices(self):
        description = _(
            "Mass upgrade %(batch)s failed to start: no selected device could "
            "be upgraded with the target build."
        ) % {"batch": self}
        _notify_after_commit(
            sender=self,
            type="generic_message",
            target=self,
            message=escape_notification_message(description),
        )

    @cached_property
    def upgrade_operations(self):
        return self.upgradeoperation_set.all()

    @cached_property
    def total_operations(self):
        return self.upgrade_operations.count()

    @property
    def organization_id(self):
        return self.build.category.organization_id

    @property
    def pending_count(self):
        return self.upgrade_operations.filter(status="pending").count()

    @property
    def progress_report(self):
        stats = self.upgrade_operations.aggregate(
            completed=models.Count(
                "id", filter=~models.Q(status__in=("in-progress", "pending"))
            ),
            pending=models.Count("id", filter=models.Q(status="pending")),
        )
        if stats["pending"]:
            return _("%(completed)s complete, %(pending)s pending") % {
                "completed": stats["completed"],
                "pending": stats["pending"],
            }
        return _("%(completed)s out of %(total)s") % {
            "completed": stats["completed"],
            "total": self.total_operations,
        }

    @property
    def success_rate(self):
        if not self.total_operations:
            return 0
        success = self.upgrade_operations.filter(status="success").count()
        return self.__get_rate(success)

    @property
    def failed_rate(self):
        if not self.total_operations:
            return 0
        failed = self.upgrade_operations.filter(status="failed").count()
        return self.__get_rate(failed)

    @property
    def aborted_rate(self):
        if not self.total_operations:
            return 0
        aborted = self.upgrade_operations.filter(status="aborted").count()
        return self.__get_rate(aborted)

    @property
    def cancelled_rate(self):
        if not self.total_operations:
            return 0
        cancelled = self.upgrade_operations.filter(status="cancelled").count()
        return self.__get_rate(cancelled)

    @property
    def upgrader_class(self):
        return self._get_upgrader_class()

    @property
    def upgrader_schema(self):
        return self._get_upgrader_schema()

    def _get_upgrader_class(self, related_device_fw=None, firmwareless_devices=None):
        if self.upgrade_operations:
            return get_upgrader_class_for_device(self.upgrade_operations[0].device)
        related_device_fw = (
            related_device_fw
            or self.build._find_related_device_firmwares(select_devices=True)
        )
        if related_device_fw:
            return get_upgrader_class_for_device(related_device_fw.first().device)
        firmwareless_devices = (
            firmwareless_devices or self.build._find_firmwareless_devices()
        )
        if firmwareless_devices:
            return get_upgrader_class_for_device(firmwareless_devices.first())

    def _get_upgrader_schema(self, related_device_fw=None, firmwareless_devices=None):
        upgrader_class = self._get_upgrader_class(
            related_device_fw, firmwareless_devices
        )
        return getattr(upgrader_class, "SCHEMA", None)

    def __get_rate(self, number):
        result = Decimal(number) / Decimal(self.total_operations) * 100
        return round(result, 2)

    def calculate_and_update_status(self):
        """
        Calculate batch status based on operation statuses and update if changed.
        This method consolidates all business logic for determining batch status.
        Returns tuple of (status, stats_dict) for WebSocket publishing.

        Status determination rules:
        - 'in-progress': If any operation is still in progress or pending
        - 'cancelled': If completed and any operation was cancelled
        - 'failed': If completed and any operation failed or aborted
        - 'success': If all operations completed successfully
        - Otherwise: Maintain current status
        """
        stats = self.get_status_stats()
        # Saving a child can recalculate status before all children exist
        if getattr(self, "_creating_upgrade_operations", False):
            return self.status, stats
        # Determine overall batch status based on individual operation statuses
        if stats["in_progress"] > 0 or stats["pending"] > 0:
            new_status = "in-progress"
        elif stats["failed"] > 0 or stats["aborted"] > 0:
            new_status = "failed"
        elif stats["cancelled"] > 0:
            new_status = "cancelled"
        elif (
            stats["successful"] > 0
            and stats["completed"] == stats["total_operations"]
            and stats["total_operations"] > 0
        ):
            new_status = "success"
        else:
            new_status = self.status
        if self.status != new_status:
            with transaction.atomic():
                claimed = self._meta.model.objects.filter(
                    pk=self.pk, status=self.status
                ).update(status=new_status)
                if claimed:
                    self.status = new_status
                    self.save(update_fields=["status"])
                else:
                    self.refresh_from_db(fields=["status"])
        return self.status, stats

    def get_status_stats(self):
        return self.upgradeoperation_set.aggregate(
            total_operations=models.Count("id"),
            in_progress=models.Count(
                models.Case(
                    models.When(status="in-progress", then=1),
                    output_field=models.IntegerField(),
                )
            ),
            pending=models.Count(
                models.Case(
                    models.When(status="pending", then=1),
                    output_field=models.IntegerField(),
                )
            ),
            completed=models.Count(
                models.Case(
                    models.When(
                        ~models.Q(status__in=("in-progress", "pending")), then=1
                    ),
                    output_field=models.IntegerField(),
                )
            ),
            successful=models.Count(
                models.Case(
                    models.When(status="success", then=1),
                    output_field=models.IntegerField(),
                )
            ),
            failed=models.Count(
                models.Case(
                    models.When(status="failed", then=1),
                    output_field=models.IntegerField(),
                )
            ),
            cancelled=models.Count(
                models.Case(
                    models.When(status="cancelled", then=1),
                    output_field=models.IntegerField(),
                )
            ),
            aborted=models.Count(
                models.Case(
                    models.When(status="aborted", then=1),
                    output_field=models.IntegerField(),
                )
            ),
        )

    @classmethod
    def notify_on_completion(cls, sender, instance, created, **kwargs):
        """
        Fires a notification when a mass upgrade reaches a terminal state.
        """
        if (
            created
            or instance.status not in ("success", "failed")
            or not instance.upgradeoperation_set.exists()
        ):
            return
        if getattr(instance, "_previous_status", None) == instance.status:
            return
        description = _("Mass upgrade %(batch)s %(status)s.") % {
            "batch": instance,
            "status": instance.get_status_display(),
        }
        _notify_after_commit(
            sender=instance,
            type="generic_message",
            target=instance,
            message=escape_notification_message(description),
        )
        instance._previous_status = instance.status

    def cancel(self):
        """Stop this mass upgrade where cancellation is still safe.

        - If the batch is scheduled, cancel it so it will not start.
        - If the batch has started but has no device upgrades yet, cancel it
          before those upgrades are created.
        - If device upgrades exist, cancel pending retries and upgrades that
          have not started flashing. Leave devices already flashing alone.
        - If nothing can be cancelled, report an error.
        """
        if self.status == "scheduled":
            # Cancel only if it is still scheduled, not if a worker started it.
            updated = self._meta.model.objects.filter(
                pk=self.pk, status="scheduled"
            ).update(status="cancelled", modified=timezone.now())
            if not updated:
                self.refresh_from_db(fields=["status"])
                raise ValueError(
                    _("Cannot cancel mass upgrade with status: %(status)s")
                    % {"status": self.status}
                )
            self.status = "cancelled"
            # update() does not emit the save signals used by the live display.
            self.save(update_fields=["status", "modified"])
            return
        if self.status == "in-progress":
            UpgradeOperation = load_model("UpgradeOperation")
            with transaction.atomic():
                locked = self._meta.model.objects.select_for_update().get(pk=self.pk)
                if locked.status != "in-progress":
                    self.refresh_from_db(fields=["status"])
                    return
                if not locked.upgradeoperation_set.exists():
                    # The launch task has not created any device upgrades yet.
                    self.status = "cancelled"
                    self.save(update_fields=["status", "modified"])
                    return
            cancelled = 0
            operations = self.upgradeoperation_set.filter(
                status__in=UpgradeOperation.CANCELLABLE_STATUS,
                progress__lt=UpgradeProgress.CANCELLATION_THRESHOLD,
            )
            # Each device rechecks its flashing progress before cancelling,
            # because it may have advanced since the query above.
            for operation in operations.iterator():
                try:
                    operation.cancel()
                except UpgradeOperation.DoesNotExist:
                    continue
                except ValueError as error:
                    logger.warning(
                        "Could not cancel upgrade operation %s of batch %s: %s",
                        operation.pk,
                        self.pk,
                        error,
                    )
                    continue
                cancelled += 1
            if not cancelled:
                # All remaining devices may already be flashing or finished.
                raise ValueError(
                    _("No upgrade operation of this mass upgrade could be cancelled.")
                )
            self.refresh_from_db()
            return cancelled
        raise ValueError(
            _("Cannot cancel mass upgrade with status: %(status)s")
            % {"status": self.status}
        )

    def reschedule(self, **fields):
        """Applies validated schedule changes under a row lock while scheduled."""
        with transaction.atomic():
            obj = self._meta.model.objects.select_for_update().get(pk=self.pk)
            if obj.status != "scheduled":
                raise ValueError(
                    _("Cannot reschedule mass upgrade with status: %(status)s")
                    % {"status": obj.status}
                )
            lock_category(obj.build.category_id)
            for field, value in fields.items():
                setattr(obj, field, value)
            obj.full_clean()
            obj.save()

    @classmethod
    def execute_due_scheduled(cls):
        """
        Claims every scheduled mass upgrade whose ``scheduled_at`` has elapsed
        and dispatches it, failing those no longer eligible or in conflict.
        """
        now = timezone.now()
        cls._recover_orphaned_launches(now)
        due_ids = cls.objects.filter(
            status="scheduled", scheduled_at__lte=now
        ).values_list("pk", flat=True)
        for batch_id in due_ids.iterator():
            with transaction.atomic():
                try:
                    batch = (
                        cls.objects.select_for_update(of=("self",))
                        .select_related("build")
                        .get(pk=batch_id)
                    )
                except ObjectDoesNotExist:
                    continue
                if batch.status != "scheduled" or batch.scheduled_at > now:
                    continue
                lock_category(batch.build.category_id)
                result = cls.dry_run(
                    build=batch.build, group=batch.group, location=batch.location
                )
                eligible = result["device_firmwares"].exists() or (
                    batch.firmwareless and result["devices"].exists()
                )
                conflict = batch._find_conflict()
                authorized = batch._initiator_can_launch()
                if not eligible or conflict or not authorized:
                    failed = cls.objects.filter(
                        pk=batch_id, status="scheduled", scheduled_at__lte=now
                    ).update(status="failed", modified=timezone.now())
                    if failed:
                        if conflict:
                            reason = conflict
                        elif not authorized:
                            reason = _(
                                "the user who scheduled it no longer has "
                                "permission to run it"
                            )
                        else:
                            reason = None
                        batch.status = "failed"
                        batch.save(update_fields=["status", "modified"])
                        batch._scheduled_validation_failed(reason=reason)
                    continue
                claimed = cls.objects.filter(
                    pk=batch_id, status="scheduled", scheduled_at__lte=now
                ).update(status="in-progress", modified=timezone.now())
                if not claimed:
                    continue
                batch.status = "in-progress"
                firmwareless = batch.firmwareless
            try:
                batch_upgrade_operation.delay(batch_id, firmwareless)
            except Exception:
                cls.objects.filter(pk=batch_id, status="in-progress").update(
                    status="scheduled"
                )
                logger.warning(
                    "Failed to dispatch scheduled mass upgrade %s, reverted to "
                    "scheduled",
                    batch_id,
                )
                continue
            batch._scheduled_started()

    @classmethod
    def _recover_orphaned_launches(cls, now):
        """
        Reverts scheduled batches stuck ``in-progress`` with no children past
        the launch timeout back to ``scheduled`` for a later scan to redispatch.
        """
        stale = now - timedelta(seconds=app_settings.SCHEDULE_LAUNCH_TIMEOUT)
        cls.objects.filter(
            status="in-progress",
            scheduled_at__isnull=False,
            modified__lte=stale,
            upgradeoperation__isnull=True,
        ).update(status="scheduled")

    def _scheduled_started(self):
        description = _("Scheduled mass upgrade %(batch)s has started.") % {
            "batch": self
        }
        _notify_after_commit(
            sender=self,
            type="generic_message",
            target=self,
            message=escape_notification_message(description),
        )

    def _scheduled_validation_failed(self, reason=None):
        if reason:
            description = _(
                "Scheduled mass upgrade %(batch)s was not started: %(reason)s"
            ) % {"batch": self, "reason": reason}
        else:
            description = _(
                "Scheduled mass upgrade %(batch)s was not started: no eligible "
                "devices remained at the scheduled time."
            ) % {"batch": self}
        _notify_after_commit(
            sender=self,
            type="generic_message",
            target=self,
            message=escape_notification_message(description),
        )

    def _initiator_can_launch(self):
        """Check whether the scheduling user can still start this mass upgrade.

        A user may lose permissions after scheduling an upgrade. The scheduler
        and worker check the user's current permissions before creating any
        device upgrades. If the user no longer has access, the batch cannot start.
        Shared builds require access to every organization targeted by the batch.
        """
        # A deleted or inactive account cannot authorize an upgrade, even if
        # it had sufficient permissions when the batch was scheduled.
        user = self.initiated_by
        if user is None or not user.is_active:
            return False
        # Active superusers can launch upgrades across all organizations.
        if user.is_superuser:
            return True
        # Managing the organization does not grant permission to start a mass
        # upgrade. The user must be able to add both batch and single operations.
        if not user.has_perms(upgrade_permissions(batch=True)):
            return False
        # Organization-owned builds require continued access to their organization.
        managed_org_ids = [str(org_id) for org_id in user.organizations_managed]
        build_org_id = self.build.category.organization_id
        if build_org_id is not None:
            return str(build_org_id) in managed_org_ids
        # Shared builds can target several organizations. Recheck the actual
        # targets because the user's access may change while the batch is queued.
        targets = self.dry_run(
            build=self.build, group=self.group, location=self.location
        )
        # Reject the whole batch if any device with recorded firmware belongs
        # to an organization the user no longer manages.
        unmanaged_firmwares = targets["device_firmwares"].exclude(
            device__organization_id__in=managed_org_ids
        )
        if unmanaged_firmwares.exists():
            return False
        # Devices without recorded firmware are additional targets only when
        # the batch explicitly enables firmwareless upgrades.
        if self.firmwareless:
            unmanaged_devices = targets["devices"].exclude(
                organization_id__in=managed_org_ids
            )
            if unmanaged_devices.exists():
                return False
        return True

    @classmethod
    def fail_scheduled_on_target_delete(cls, sender, instance, **kwargs):
        """Stop unstarted scheduled batches before deletion removes their filter."""
        field = (
            "group"
            if sender is swapper.load_model("config", "DeviceGroup")
            else "location"
        )
        # The worker holds this lock until all device upgrades are created.
        # Deletion must either stop the launch or leave those upgrades unchanged.
        with transaction.atomic():
            batches = (
                cls.objects.select_for_update(of=("self",))
                .filter(
                    status__in=("scheduled", "in-progress"),
                    scheduled_at__isnull=False,
                    **{field: instance},
                )
                .select_related("build__category")
                .order_by("pk")
            )
            for batch in batches.iterator():
                if batch.upgradeoperation_set.exists():
                    continue
                batch.status = "failed"
                batch.save(update_fields=["status", "modified"])
                batch._scheduled_validation_failed(
                    reason=_(
                        "a device group or location it targeted was deleted, which "
                        "would otherwise have widened the upgrade to unintended "
                        "devices"
                    )
                )


class AbstractUpgradeOperation(
    StatusTrackingMixin, UpgradeOptionsMixin, TimeStampedEditableModel
):

    CANCELLABLE_STATUS = ("in-progress", "pending")
    STATUS_CHOICES = (
        ("in-progress", _("in progress")),
        ("success", _("success")),
        ("failed", _("failed")),  # failed at late stage or can't reconnect
        ("cancelled", _("cancelled")),  # cancelled by the user
        ("aborted", _("aborted")),  # aborted due to prerequisites not met
        ("pending", _("pending")),  # offline device; waiting for periodic retry
    )
    device = models.ForeignKey(
        swapper.get_model_name("config", "Device"), on_delete=models.CASCADE
    )
    image = models.ForeignKey(
        get_model_name("FirmwareImage"), null=True, on_delete=models.SET_NULL
    )
    status = models.CharField(
        max_length=12, choices=STATUS_CHOICES, default=STATUS_CHOICES[0][0]
    )
    log = models.TextField(blank=True)
    progress = models.PositiveSmallIntegerField(
        default=PROGRESS_MIN,
        validators=[
            MaxValueValidator(PROGRESS_MAX),
        ],
    )
    batch = models.ForeignKey(
        get_model_name("BatchUpgradeOperation"),
        on_delete=models.CASCADE,
        blank=True,
        null=True,
    )
    is_persistent = models.BooleanField(
        default=False,
        verbose_name=_("persistent"),
        help_text=_(
            "if enabled, the system will retry offline or recoverable pre-flash "
            "failures until this upgrade succeeds or is cancelled"
        ),
    )
    retry_count = models.PositiveIntegerField(
        default=0,
        verbose_name=_("retry count"),
        help_text=_("number of retry attempts made for this upgrade"),
    )
    next_retry_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        verbose_name=_("next retry at"),
        help_text=_("date and time of the next retry attempt"),
    )
    claimed_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("claimed at"),
        help_text=_("time the persistent upgrade was claimed for dispatch"),
    )

    def clean(self):
        super().clean()
        if hasattr(self, "device") and self.device and self.device.is_deactivated():
            raise ValidationError(DEACTIVATED_DEVICE_UPGRADE_OPERATION_ERROR)
        self._validate_is_persistent_immutable()

    def _validate_is_persistent_immutable(self):
        """
        Reject changes to ``is_persistent`` after the operation is saved.
        Flipping it on an existing row would orphan a pending retry chain
        or silently re-arm a finished operation.
        """
        if self._state.adding:
            return
        stored_is_persistent = (
            load_model("UpgradeOperation")
            .objects.values_list("is_persistent", flat=True)
            .get(pk=self.pk)
        )
        if self.is_persistent != stored_is_persistent:
            raise ValidationError(
                {
                    "is_persistent": _(
                        "Persistent cannot be changed after the "
                        "upgrade operation has been saved"
                    )
                }
            )

    def __str__(self):
        return f"{self.device} ({timezone.localtime(self.created).strftime('%Y-%m-%d %H:%M:%S')})"

    class Meta:
        abstract = True

    def log_line(self, line, save=True, update_fields=None):
        if self.log:
            self.log += f"\n{line}"
        else:
            self.log = line
        logger.info(f"# {line}")
        if save:
            if update_fields is None:
                self.save()
            else:
                self.save(update_fields=update_fields)
            self._emit_log_updated(line)

    def _emit_log_updated(self, line):
        firmware_upgrader_log_updated.send(
            sender=self.__class__, instance=self, line=line
        )

    def _log_timestamp(self, start=False):
        """
        Append the UTC time to the log. The caller saves it with the next
        update so the timestamp does not trigger a separate notification.
        """
        timestamp = timezone.now().astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
        if start:
            message = _("Attempt started at %(time)s.")
        elif self.status == "success":
            message = _("Attempt succeeded at %(time)s.")
        elif self.status == "cancelled":
            # Users can also cancel between attempts while waiting for a retry.
            message = _("Operation ended at %(time)s.")
        else:
            message = _("Attempt ended at %(time)s.")
        self.log_line(message % {"time": timestamp}, save=False)

    def log_attempt_end(self, line, update_fields=None):
        """
        Record why the attempt stopped and when it ended in one save.
        Immediate retries, pre-flash timeouts and cancellations each save
        their own message here because they skip the usual result save.
        """
        self.log_line(line, save=False)
        self._log_timestamp()
        self.save(update_fields=update_fields)
        self._emit_log_updated(line)

    def update_progress(self, progress, save=True):
        """Update progress with validation."""
        if not isinstance(progress, (int, float)):
            raise ValidationError(
                _("Progress must be numeric, got %(progress_type)s")
                % {"progress_type": type(progress)}
            )
        if not PROGRESS_MIN <= progress <= PROGRESS_MAX:
            raise ValidationError(
                _("Progress must be between %(min)s-%(max)s, got %(progress)s")
                % {"min": PROGRESS_MIN, "max": PROGRESS_MAX, "progress": progress}
            )
        self.progress = int(progress)
        if save:
            self.save()

    def cancel(self):
        """Cancels the upgrade operation if conditions are met, atomically."""
        with transaction.atomic():
            # Always lock the batch before its child.
            # Reversing this order can deadlock cancellation against completion.
            if self.batch_id:
                self.batch = (
                    load_model("BatchUpgradeOperation")
                    .objects.select_for_update()
                    .get(pk=self.batch_id)
                )
            # A concurrent upgrade worker can change status/progress
            # between fetch and save(), so cancellation can succeed
            # or fail incorrectly.
            # By using an UPDATE query, we avoid such situation.
            updated = self._meta.model.objects.filter(
                pk=self.pk,
                status__in=self.CANCELLABLE_STATUS,
                progress__lt=UpgradeProgress.CANCELLATION_THRESHOLD,
            ).update(status="cancelled", next_retry_at=None)
            if not updated:
                # The cancellation did not succeed, check why
                self.refresh_from_db(fields=["status", "progress"])
                if self.status not in self.CANCELLABLE_STATUS:
                    raise ValueError(
                        _("Cannot cancel operation with status: %(status)s")
                        % {"status": self.status}
                    )
                if self.progress >= UpgradeProgress.CANCELLATION_THRESHOLD:
                    raise ValueError(
                        _(
                            "Cannot cancel upgrade: firmware reflashing has already started"
                        )
                    )
                raise ValueError(_("Unknown error during cancellation"))
            # Since we use update() to change the status, we need to refresh
            # the instance for 2 reasons:
            # 1. get the updated status
            # 2. get any log ling which may have been written
            #    concurrently in background workers, so we avoid overwriting
            self.refresh_from_db()
            self.log_attempt_end(_("Upgrade operation has been cancelled by user"))

    def _calculate_next_retry(self):
        options = app_settings.PERSISTENT_RETRY_OPTIONS
        exponent = max(self.retry_count - 1, 0)
        delay = min(
            options["base_delay"] * (options["multiplier"] ** exponent),
            options["max_delay"],
        )
        jitter = options["jitter"]
        jittered = delay * random.uniform(1 - jitter, 1 + jitter)
        return timezone.now() + timedelta(seconds=jittered)

    @classmethod
    def handle_health_status_changed(cls, sender, instance, status, **kwargs):
        """
        Dispatches retries for pending upgrades when device health recovers.
        """
        if status != "ok":
            return
        pending_ops = cls.objects.filter(
            device=instance.device, status="pending"
        ).values_list("pk", "retry_count")
        jitter = app_settings.PERSISTENT_RETRY_OPTIONS["signal_jitter"]
        for pk, retry_count in pending_ops.iterator():
            retry_pending_upgrade.apply_async(
                args=[pk],
                kwargs={"expected_retry_count": retry_count},
                countdown=random.uniform(0, jitter),
            )

    @classmethod
    def retry_pending(cls, operation_id, expected_retry_count=None):
        """
        Claims a pending operation and dispatches its upgrade, unless a
        concurrent cancellation or a device deactivation intervened.
        """
        claim = dict(pk=operation_id, status="pending")
        if expected_retry_count is not None:
            claim["retry_count"] = expected_retry_count
        updated = cls.objects.filter(**claim).update(
            status="in-progress", next_retry_at=None, claimed_at=timezone.now()
        )
        if not updated:
            return
        try:
            operation = cls.objects.select_related("device").get(pk=operation_id)
        except ObjectDoesNotExist:
            logger.warning(
                f"The UpgradeOperation object with id {operation_id} has been deleted"
            )
            return
        try:
            if operation.device.is_deactivated():
                aborted = cls.objects.filter(
                    pk=operation_id, status="in-progress"
                ).update(status="aborted")
                if aborted:
                    operation.status = "aborted"
                    operation.log_line(
                        _("Device has been deactivated; persistent retry aborted."),
                        update_fields=["status", "log"],
                    )
                return
            if not cls.objects.filter(pk=operation_id, status="in-progress").exists():
                return
            operation.log_line(
                _("Persistent retry #%(count)s starting.\n")
                % {"count": operation.retry_count},
                update_fields=["log"],
            )
            upgrade_firmware.apply_async(
                (operation.pk,),
                expires=app_settings.PERSISTENT_RETRY_OPTIONS["claim_timeout"],
            )
        except BaseException:
            cls.objects.filter(pk=operation_id, status="in-progress").update(
                status="pending", next_retry_at=timezone.now(), claimed_at=None
            )
            raise

    @classmethod
    def dispatch_due_pending_retries(cls):
        """
        Claims every pending operation whose ``next_retry_at`` has elapsed and
        dispatches it, spreading the dispatches over the configured jitter.
        """
        options = app_settings.PERSISTENT_RETRY_OPTIONS
        jitter = options["dispatch_jitter"]
        now = timezone.now()
        stale_claim = now - timedelta(seconds=options["claim_timeout"])
        cls.objects.filter(
            status="in-progress",
            is_persistent=True,
            claimed_at__lte=stale_claim,
            progress__lt=UpgradeProgress.CANCELLATION_THRESHOLD,
        ).update(
            status="pending",
            next_retry_at=now + timedelta(seconds=options["base_delay"]),
            claimed_at=None,
        )
        due_ops = (
            cls.objects.filter(status="pending", next_retry_at__lte=now)
            .values_list("pk", "retry_count")
            .iterator()
        )
        for op_id, retry_count in due_ops:
            claimed = cls.objects.filter(
                pk=op_id,
                status="pending",
                retry_count=retry_count,
                next_retry_at__lte=now,
            ).update(next_retry_at=now + timedelta(seconds=jitter))
            if claimed:
                retry_pending_upgrade.apply_async(
                    args=[op_id],
                    kwargs={"expected_retry_count": retry_count},
                    countdown=random.uniform(0, jitter),
                )

    @classmethod
    def notify_on_failed_persistent_upgrade(cls, sender, instance, created, **kwargs):
        """
        Fires a notification when a persistent upgrade transitions to failed.
        """
        if created or not instance.is_persistent:
            return
        if instance.status != "failed":
            return
        if getattr(instance, "_previous_status", None) == "failed":
            return
        description = _("Persistent upgrade for device %(device)s failed.") % {
            "device": instance.device
        }
        _notify_after_commit(
            sender=instance,
            type="generic_message",
            target=instance.device,
            target_url_suffix="#upgradeoperation_set-group",
            message=escape_notification_message(description),
        )
        instance._previous_status = instance.status

    def _recoverable_failure_handler(self, recoverable, error):
        cause = str(error)
        if recoverable:
            self.log_line(
                _("Detected a recoverable failure: %(cause)s.\n") % {"cause": cause},
                save=False,
            )
            self.log_attempt_end(
                _("The upgrade operation will be retried soon."),
                update_fields=["log"],
            )
            raise error
        if self.is_persistent and isinstance(error, RecoverableFailure):
            self.status = "pending"
            self.retry_count += 1
            self.next_retry_at = self._calculate_next_retry()
            self.log_line(
                _("All immediate retries exhausted: %(cause)s.\n") % {"cause": cause},
                save=False,
            )
            retry_time = timezone.localtime(self.next_retry_at).strftime(
                "%Y-%m-%d %H:%M:%S %Z"
            )
            self.log_line(
                _("Scheduled persistent retry #%(count)s at %(time)s.\n")
                % {"count": self.retry_count, "time": retry_time},
                save=False,
            )
            return
        self.status = "failed"
        self.log_line(
            _("Max retries exceeded. Upgrade failed: %(cause)s.") % {"cause": cause},
            save=False,
        )

    def _commit_result(self, installed=False):
        with transaction.atomic():
            # Serialize child results before either write or aggregation, so
            # the last completion sees the other children's committed results.
            if self.batch_id:
                self.batch = (
                    load_model("BatchUpgradeOperation")
                    .objects.select_for_update()
                    .get(pk=self.batch_id)
                )
            # Skip trailing newlines and get the last message before appending
            # the time. Otherwise the log signal would send only the timestamp
            # and subscribers would miss messages such as the timeout warning.
            result_line = (self.log or "").rstrip("\n").rsplit("\n", 1)[-1]
            self._log_timestamp()
            claimed = self._meta.model.objects.filter(
                pk=self.pk, status="in-progress"
            ).update(
                status=self.status,
                retry_count=self.retry_count,
                next_retry_at=self.next_retry_at,
                progress=self.progress,
                log=self.log,
                claimed_at=None,
                modified=timezone.now(),
            )
            if not claimed:
                self.refresh_from_db()
                return False
            if installed:
                # Save the installation metadata in the same transaction as the result.
                self.device.devicefirmware.installed = True
                self.device.devicefirmware.save(upgrade=False)
            self.claimed_at = None
            self.save(
                update_fields=[
                    "status",
                    "retry_count",
                    "next_retry_at",
                    "progress",
                    "log",
                    "claimed_at",
                    "modified",
                ]
            )
            self._emit_log_updated(result_line)
            return True

    def upgrade(self, recoverable=True):
        # Do not run if operation is not in-progress (eg: cancelled, aborted, success, failed)
        if self.status != "in-progress":
            return
        self._log_timestamp(start=True)
        if self.claimed_at is not None:
            now = timezone.now()
            self._meta.model.objects.filter(pk=self.pk, status="in-progress").update(
                claimed_at=now
            )
            self.claimed_at = now
        if self.device.is_deactivated():
            self.status = "aborted"
            self.log_line(
                _("Upgrade aborted because the device has been deactivated."),
                save=False,
            )
            self._commit_result()
            return
        DeviceConnection = swapper.load_model("connection", "DeviceConnection")
        try:
            conn = DeviceConnection.get_working_connection(self.device)
        except NoWorkingDeviceConnectionError as error:
            if error.connection is None:
                # a device with no usable connection can never be upgraded here
                self.log_line(_("No device connection available"), save=False)
                if self.is_persistent:
                    self._recoverable_failure_handler(
                        recoverable,
                        RecoverableFailure("No device connection available"),
                    )
                else:
                    self.status = "aborted"
                self._commit_result()
                return

            log_template = (
                "Failed to connect with {device} using {credentials}."
                " Error: {failure_reason}"
            )
            for conn in self.device.deviceconnection_set.select_related("credentials"):
                self.log_line(
                    log_template.format(
                        device=self.device.name,
                        credentials=conn.credentials,
                        failure_reason=conn.failure_reason,
                    ),
                    save=False,
                )
            self._recoverable_failure_handler(
                recoverable,
                RecoverableFailure(
                    (
                        "Failed to establish connection with the device,"
                        " tried all DeviceConnections"
                    )
                ),
            )
            self._commit_result()
            return
        installed = False
        # prevent multiple upgrade operations for
        # the same device running at the same time
        qs = (
            load_model("UpgradeOperation")
            .objects.filter(device=self.device, status__in=("in-progress", "pending"))
            .exclude(pk=self.pk)
        )
        if qs.exists():
            message = _("Another upgrade operation is in progress, aborting...")
            logger.warning(message)
            self.log_line(message, save=False)
            self.status = "aborted"
            self._commit_result()
            return
        upgrader_class = get_upgrader_class_from_device_connection(conn)
        if not upgrader_class:
            return
        upgrader = upgrader_class(self, conn)
        try:
            upgrader.upgrade(self.image.file)
        # this exception is raised when the checksum present in the device
        # equals the checksum of the image we are trying to flash, which
        # means the device was aleady flashed previously with the same image
        except UpgradeNotNeeded:
            self.status = "success"
            self.update_progress(100, save=False)
            installed = True
        # this exception is raised when the test of the image fails,
        # meaning the image file is corrupted or not apt for flashing
        except UpgradeAborted:
            self.status = "aborted"
        # this exception is raised when the upgrade is cancelled by the user
        except UpgradeCancelled:
            self.status = "cancelled"
        # raising this exception will cause celery to retry again
        # the upgrade according to its configuration
        except RecoverableFailure as e:
            self._recoverable_failure_handler(recoverable, e)
        except SoftTimeLimitExceeded:
            if self.progress >= UpgradeProgress.REFLASHING:
                self.log_line(
                    _(
                        "Operation timed out before the upgrade could be "
                        "verified. The firmware may have been flashed, "
                        "check the device to confirm the outcome."
                    ),
                    save=False,
                )
                self.status = "failed"
                self._commit_result()
            raise
        # failure to reconnect to the device after reflashing or any
        # other unexpected exception will flag the upgrade as failed
        except (Exception, ReconnectionFailed) as e:
            cause = str(e)
            self.log_line(cause, save=False)
            self.status = "failed"
            # if the reconnection failed we'll add some more info
            if isinstance(e, ReconnectionFailed):
                # update device connection info
                conn.is_working = False
                conn.failure_reason = cause
                conn.last_attempt = timezone.now()
                conn.save()
                # even if the reconnection failed,
                # the firmware image has been flashed
                installed = True
        # if no exception has been raised, the upgrade was successful
        else:
            installed = True
            self.status = "success"
            self.update_progress(100, save=False)
        self._commit_result(installed=installed)

    def validate_upgrade_options(self):
        """Validate options only for new upgrade operations.

        Pre-existing upgrade operations are readonly, but validation of relationship
        can become complex and generate a lot of edge cases, in order to keep things
        simple this validation step is skipped for pre-existing objects.
        """
        try:
            super().validate_upgrade_options()
        except ValidationError:
            if self._state.adding:
                raise

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        # when an operation is completed
        # trigger an update on the batch operation
        if self.batch and self.status != "in-progress":
            self.batch.calculate_and_update_status()

    @property
    def upgrader_schema(self):
        return get_upgrader_schema_for_device(self.device)

    @property
    def upgrader_class(self):
        return get_upgrader_class_for_device(self.device)

    def dispatch(self):
        """Publish this operation without blocking later batch publications."""
        kwargs = {}
        if self.is_persistent:
            kwargs["expires"] = app_settings.PERSISTENT_RETRY_OPTIONS["claim_timeout"]
        try:
            upgrade_firmware.apply_async((self.pk,), **kwargs)
        except OperationalError:
            if not self.batch_id:
                raise
            # The operation has already committed. Log the publication failure
            # without skipping the remaining children's on-commit callbacks.
            # This does not recover the failed publication or replay the batch.
            logger.exception("Could not dispatch upgrade operation %s", self.pk)
