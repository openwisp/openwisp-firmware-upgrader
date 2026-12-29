import logging
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.core.exceptions import ValidationError
from django.core.paginator import InvalidPage, Paginator
from django.utils import timezone
from django.utils.module_loading import import_string
from django.utils.translation import gettext_lazy as _

from . import settings as app_settings
from .constants import BATCH_UPGRADE_OPERATIONS_PER_PAGE

logger = logging.getLogger(__name__)


def reinterpret_in_timezone(dt, tz_name):
    """Interpret the entered date and time in the user's browser timezone.

    For example, 02:00 entered in India must mean 02:00 in India, even when
    the server uses UTC. Reject times skipped or repeated by a daylight
    saving change, so an upgrade cannot run at an unintended time.
    """
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        raise ValidationError(_("Invalid timezone."))
    naive = dt.replace(tzinfo=None)
    aware = naive.replace(tzinfo=tz)
    if aware.astimezone(ZoneInfo("UTC")).astimezone(tz).replace(tzinfo=None) != naive:
        raise ValidationError(
            _(
                "The selected time does not exist in the chosen timezone "
                "because of a daylight saving time change."
            )
        )
    if aware.utcoffset() != aware.replace(fold=1).utcoffset():
        raise ValidationError(
            _(
                "The selected time is ambiguous in the chosen timezone "
                "because of a daylight saving time change; pick another time."
            )
        )
    return timezone.make_aware(naive, tz)


def get_upgrader_schema_for_device(device):
    upgrader_class = get_upgrader_class_for_device(device)
    return getattr(upgrader_class, "SCHEMA", None)


def get_upgrader_class_for_device(device):
    """
    Returns firmware upgrader class for a device depending
    on update_strategy of device's DeviceConnection.

    It only takes the first DeviceConnection object into consideration.
    This function makes the following assumptions:
        - a device cannot have DeviceConnection objects of
          two different update_strategy.
        - an upgrade cannot be performed on a device without a
          device connection
    """
    device_conn = device.deviceconnection_set.filter(
        update_strategy__icontains="ssh",
        enabled=True,
    ).first()
    if not device_conn:
        raise device.deviceconnection_set.model.DoesNotExist
    return get_upgrader_class_from_device_connection(device_conn)


def get_upgrader_class_from_device_connection(device_conn):
    try:
        upgrader_class = app_settings.UPGRADERS_MAP[device_conn.update_strategy]
        upgrader_class = import_string(upgrader_class)
    except (AttributeError, ImportError, KeyError) as e:
        logger.exception(e)
        return
    return upgrader_class


class UpgradeProgress:
    CONNECTION_SUCCESS = 10
    DEVICE_VERIFIED = 15
    CHECKSUM_VERIFIED = 20
    REFLASHING = 65
    RECONNECTED = 90
    COMPLETE = 100

    CANCELLATION_THRESHOLD = REFLASHING


def escape_notification_message(message):
    """Keep plain text literal through notification formatting and Markdown.

    HTML entities also prevent names from becoming Markdown links or Python
    format fields. HTML escaping alone would still allow javascript: links.
    """
    return re.sub(r"[^\w ]|_", lambda match: f"&#{ord(match.group())};", str(message))


def get_batch_upgrade_operations_page(
    batch, user, page=1, status="", organization="", search=""
):
    """
    Returns the page of upgrade operations of ``batch`` that ``user`` can see,
    used by both the admin change page and the websocket snapshot so that
    they always show the same rows.
    """
    queryset = batch.upgradeoperation_set.select_related(
        "device", "image__build__category"
    )
    if not user.is_superuser:
        queryset = queryset.filter(
            device__organization_id__in=user.organizations_managed
        )
    if search:
        queryset = queryset.filter(device__name__icontains=search)
    if status:
        queryset = queryset.filter(status=status)
    if organization:
        queryset = queryset.filter(device__organization_id=organization)
    # id is a random UUID: order by creation so that new operations go last
    paginator = Paginator(
        queryset.order_by("created", "id"), BATCH_UPGRADE_OPERATIONS_PER_PAGE
    )
    try:
        return paginator.page(page or 1)
    except InvalidPage:
        return paginator.page(1)
