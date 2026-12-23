import logging

from celery.signals import worker_ready
from django.core.cache import cache
from django.db.models.signals import post_delete, post_save, pre_delete
from django.utils.translation import gettext_lazy as _
from swapper import get_model_name, load_model

from openwisp_utils.admin_theme.menu import register_menu_group
from openwisp_utils.api.apps import ApiAppConfig
from openwisp_utils.utils import default_or_test

from . import settings as app_settings
from .websockets import BatchUpgradeProgressPublisher, UpgradeProgressPublisher

logger = logging.getLogger(__name__)


class FirmwareUpdaterConfig(ApiAppConfig):
    name = "openwisp_firmware_upgrader"
    label = "firmware_upgrader"
    verbose_name = _("Firmware Management")
    default_auto_field = "django.db.models.AutoField"

    API_ENABLED = app_settings.FIRMWARE_UPGRADER_API
    REST_FRAMEWORK_SETTINGS = {
        "DEFAULT_THROTTLE_RATES": {
            "firmware_upgrader": default_or_test("1000/minute", None)
        },
    }

    def ready(self, *args, **kwargs):
        super().ready(*args, **kwargs)
        self.register_menu_groups()
        self.connect_device_signals()
        self.connect_upgrade_signals()
        self.connect_delete_signals()
        self.connect_metadata_signals()
        self.connect_worker_ready_signal()
        from . import checks  # noqa

        self.connect_monitoring_signals()

    def register_menu_groups(self):
        register_menu_group(
            position=100,
            config={
                "label": _("Firmware"),
                "items": {
                    1: {
                        "label": _("Builds"),
                        "model": get_model_name(self.label, "Build"),
                        "name": "changelist",
                        "icon": "ow-build",
                    },
                    2: {
                        "label": _("Categories"),
                        "model": get_model_name(self.label, "Category"),
                        "name": "changelist",
                        "icon": "ow-category",
                    },
                    3: {
                        "label": _("Mass Upgrade Operations"),
                        "model": get_model_name(self.label, "BatchUpgradeOperation"),
                        "name": "changelist",
                        "icon": "ow-mass-upgrade",
                    },
                    4: {
                        "label": _("Firmware Images"),
                        "model": get_model_name(self.label, "FirmwareImage"),
                        "name": "changelist",
                        "icon": "ow-firmware",
                    },
                },
                "icon": "ow-firmware",
            },
        )

    def connect_device_signals(self):
        DeviceConnection = load_model("connection", "DeviceConnection")
        DeviceFirmware = load_model("firmware_upgrader", "DeviceFirmware")
        FirmwareImage = load_model("firmware_upgrader", "FirmwareImage")

        post_save.connect(
            DeviceFirmware.auto_add_device_firmware_to_device,
            sender=DeviceConnection,
            dispatch_uid="connection.auto_add_device_firmware",
        )
        post_save.connect(
            DeviceFirmware.auto_create_device_firmwares,
            sender=FirmwareImage,
            dispatch_uid="firmware_image.auto_add_device_firmwares",
        )

    def connect_upgrade_signals(self):
        UpgradeOperation = load_model("firmware_upgrader", "UpgradeOperation")
        BatchUpgradeOperation = load_model("firmware_upgrader", "BatchUpgradeOperation")

        post_save.connect(
            UpgradeProgressPublisher.handle_upgrade_operation_post_save,
            sender=UpgradeOperation,
            dispatch_uid="upgrade_operation.websocket_publish",
        )
        post_save.connect(
            BatchUpgradeProgressPublisher.handle_batch_upgrade_operation_saved,
            sender=BatchUpgradeOperation,
            dispatch_uid="batch_upgrade_operation.websocket_publish",
        )
        post_save.connect(
            UpgradeOperation.notify_on_failed_persistent_upgrade,
            sender=UpgradeOperation,
            dispatch_uid="upgrade_operation.notify_on_failure",
        )
        post_save.connect(
            BatchUpgradeOperation.notify_on_completion,
            sender=BatchUpgradeOperation,
            dispatch_uid="batch_upgrade_operation.notify_on_completion",
        )

    def connect_delete_signals(self):
        """
        Connect signals for handling firmware file deletion
        when related models are deleted.
        """
        Build = load_model("firmware_upgrader", "Build")
        Category = load_model("firmware_upgrader", "Category")
        Organization = load_model("openwisp_users", "Organization")
        FirmwareImage = load_model("firmware_upgrader", "FirmwareImage")
        BatchUpgradeOperation = load_model("firmware_upgrader", "BatchUpgradeOperation")
        DeviceGroup = load_model("config", "DeviceGroup")
        Location = load_model("geo", "Location")

        pre_delete.connect(
            FirmwareImage.build_pre_delete_handler,
            sender=Build,
            dispatch_uid="build.pre_delete.firmware_files",
        )
        pre_delete.connect(
            FirmwareImage.category_pre_delete_handler,
            sender=Category,
            dispatch_uid="category.pre_delete.firmware_files",
        )
        pre_delete.connect(
            FirmwareImage.organization_pre_delete_handler,
            sender=Organization,
            dispatch_uid="organization.pre_delete.firmware_files",
        )
        post_delete.connect(
            Build.image_post_delete_handler,
            sender=FirmwareImage,
            dispatch_uid="firmware_image.post_delete.update_build_status",
        )
        pre_delete.connect(
            BatchUpgradeOperation.fail_scheduled_on_target_delete,
            sender=DeviceGroup,
            dispatch_uid="devicegroup.pre_delete.fail_scheduled_batches",
        )
        pre_delete.connect(
            BatchUpgradeOperation.fail_scheduled_on_target_delete,
            sender=Location,
            dispatch_uid="location.pre_delete.fail_scheduled_batches",
        )

    def connect_monitoring_signals(self):
        """
        Connect the openwisp-monitoring health_status_changed signal so
        persistent upgrades wake up when a device recovers. openwisp-monitoring
        is an optional, swappable dependency.
        """
        if load_model("device_monitoring", "DeviceMonitoring", required=False) is None:
            return
        from openwisp_monitoring.device.signals import health_status_changed

        UpgradeOperation = load_model("firmware_upgrader", "UpgradeOperation")
        health_status_changed.connect(
            UpgradeOperation.handle_health_status_changed,
            dispatch_uid="firmware_upgrader.health_status_changed",
        )

    def connect_metadata_signals(self):
        FirmwareImage = load_model("firmware_upgrader", "FirmwareImage")

        post_save.connect(
            FirmwareImage.trigger_metadata_extraction,
            sender=FirmwareImage,
            dispatch_uid="firmware_image.trigger_metadata_extraction",
        )

    def connect_worker_ready_signal(self):
        worker_ready.connect(
            self.queue_unconfirmed_extractions_on_worker_ready,
            dispatch_uid="firmware_upgrader.queue_unconfirmed_extractions_on_worker_ready",
        )

    @staticmethod
    def queue_unconfirmed_extractions_on_worker_ready(sender=None, **kwargs):
        if not app_settings.QUEUE_UNCONFIRMED_ON_WORKER_READY:
            return
        # multiple worker processes each fire this on their own startup,
        # this lock collapses a restart burst into a single enqueue
        # instead of one per worker process
        lock_acquired = cache.add(
            "firmware_upgrader.queue_unconfirmed_lock",
            True,
            timeout=app_settings.QUEUE_UNCONFIRMED_LOCK_TIMEOUT,
        )
        if not lock_acquired:
            return
        from .tasks import queue_unconfirmed_extractions

        try:
            queue_unconfirmed_extractions.delay()
        except Exception:
            # release the lock so a later worker restart isn't blocked by
            # this attempt's failure
            cache.delete("firmware_upgrader.queue_unconfirmed_lock")
            logger.exception(
                "Failed to queue unconfirmed firmware image extractions "
                "on worker startup. Will be retried on a later worker "
                "restart."
            )


del ApiAppConfig
