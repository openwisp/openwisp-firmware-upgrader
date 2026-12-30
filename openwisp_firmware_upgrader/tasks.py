import logging

import swapper
from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from django.core.exceptions import ObjectDoesNotExist
from django.db import DatabaseError
from django.utils.translation import gettext_lazy as _

from openwisp_utils.tasks import OpenwispCeleryTask

from . import settings as app_settings
from .exceptions import RecoverableFailure
from .swapper import load_model

logger = logging.getLogger(__name__)


@shared_task(
    bind=True,
    autoretry_for=(RecoverableFailure,),
    soft_time_limit=app_settings.TASK_TIMEOUT,
    **app_settings.RETRY_OPTIONS,
)
def upgrade_firmware(self, operation_id):
    """
    Calls the ``upgrade()`` method of an
    ``UpgradeOperation`` instance in the background
    """
    UpgradeOperation = load_model("UpgradeOperation")
    try:
        operation = UpgradeOperation.objects.get(pk=operation_id)
    except ObjectDoesNotExist:
        logger.warning(
            f"The UpgradeOperation object with id {operation_id} has been deleted"
        )
        return
    started = False
    try:
        recoverable = self.request.retries < self.max_retries
        # re-read so a cancellation issued after dispatch is seen by upgrade()
        operation.refresh_from_db()
        started = operation.log_attempt(start=True)
        if not started:
            return
        operation.upgrade(recoverable=recoverable)
    except ObjectDoesNotExist:
        logger.warning(
            f"The UpgradeOperation object with id {operation_id} "
            "or a related object has been deleted"
        )
        return
    except SoftTimeLimitExceeded:
        claimed = UpgradeOperation.objects.filter(
            pk=operation.pk, status="in-progress"
        ).update(status="failed")
        if claimed:
            # The conditional UPDATE changes the row, not this Python instance.
            # Therefore, we explicitly set the operation.status again.
            operation.status = "failed"
            operation.log_line(
                _("Operation timed out."), update_fields=["status", "log", "modified"]
            )
        logger.warning("SoftTimeLimitExceeded raised in upgrade_firmware task")
    finally:
        if started:
            try:
                operation.log_attempt()
            except ObjectDoesNotExist:
                pass
            except DatabaseError:
                logger.exception(
                    "Could not log the end of the attempt for UpgradeOperation %s",
                    operation_id,
                )


@shared_task(bind=True, soft_time_limit=app_settings.TASK_TIMEOUT)
def batch_upgrade_operation(self, batch_id, firmwareless):
    """
    Calls the ``batch_upgrade()`` method of a
    ``Build`` instance in the background
    """
    try:
        batch_operation = load_model("BatchUpgradeOperation").objects.get(pk=batch_id)
        batch_operation.upgrade(firmwareless=firmwareless)
    except SoftTimeLimitExceeded:
        batch_operation.status = "failed"
        batch_operation.save()
        logger.warning("SoftTimeLimitExceeded raised in batch_upgrade_operation task")
    except ObjectDoesNotExist:
        logger.warning(
            f"The BatchUpgradeOperation object with id {batch_id} has been deleted"
        )


@shared_task(base=OpenwispCeleryTask, bind=True)
def create_device_firmware(self, device_id):
    DeviceFirmware = load_model("DeviceFirmware")
    Device = swapper.load_model("config", "Device")

    qs = DeviceFirmware.objects.filter(device_id=device_id)
    if qs.exists():
        return

    device = Device.objects.get(pk=device_id)
    DeviceFirmware.create_for_device(device)


@shared_task(base=OpenwispCeleryTask, bind=True)
def create_all_device_firmwares(self, firmware_image_id):
    DeviceFirmware = load_model("DeviceFirmware")
    FirmwareImage = load_model("FirmwareImage")
    Device = swapper.load_model("config", "Device")

    fw_image = FirmwareImage.objects.select_related("build").get(pk=firmware_image_id)

    queryset = Device.objects.filter(os=fw_image.build.os)
    for device in queryset.iterator():
        DeviceFirmware.create_for_device(device, fw_image)


@shared_task(base=OpenwispCeleryTask)
def delete_firmware_files(files_to_delete):
    """
    Celery task to delete firmware image files and their parent directories if empty.

    Args:
        files_to_delete (list[str]): A list of file paths (relative to the storage backend)
                                     that should be deleted.
    """
    FirmwareImage = load_model("FirmwareImage")
    for file_path in files_to_delete:
        FirmwareImage._remove_file(file_path)


@shared_task(base=OpenwispCeleryTask)
def retry_pending_upgrade(operation_id, expected_retry_count=None):
    load_model("UpgradeOperation").retry_pending(operation_id, expected_retry_count)


@shared_task(base=OpenwispCeleryTask)
def check_pending_upgrades():
    load_model("UpgradeOperation").dispatch_due_pending_retries()


@shared_task(base=OpenwispCeleryTask)
def execute_scheduled_upgrades():
    load_model("BatchUpgradeOperation").execute_due_scheduled()


@shared_task(base=OpenwispCeleryTask)
def send_pending_upgrade_reminders():
    load_model("BatchUpgradeOperation").send_pending_reminders()
