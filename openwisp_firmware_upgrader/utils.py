import logging
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import swapper
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.module_loading import import_string
from django.utils.translation import gettext_lazy as _

from openwisp_controller.connection.exceptions import NoWorkingDeviceConnectionError

from . import settings as app_settings

logger = logging.getLogger(__name__)
SSH_CONNECTOR = "openwisp_controller.connection.connectors.ssh.Ssh"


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


def scope_to_managed(qs, user, lookup):
    """
    Restricts ``qs`` to the organizations managed by ``user``
    (``lookup`` is the organization field); no-op without user or for superusers.
    Shared builds target every organization, so callers must scope them.
    """
    if user and not user.is_superuser:
        qs = qs.filter(**{f"{lookup}__in": user.organizations_managed})
    return qs


def get_upgrade_connections():
    """
    Returns the enabled SSH DeviceConnection objects whose update strategy
    has an upgrader configured in "UPGRADERS_MAP".
    """
    DeviceConnection = swapper.load_model("connection", "DeviceConnection")
    return DeviceConnection.objects.filter(
        enabled=True,
        update_strategy__in=list(app_settings.UPGRADERS_MAP),
        # upgraders flash the image over SSH
        credentials__connector=SSH_CONNECTOR,
    )


def get_working_upgrade_connection(device):
    """
    Like ``DeviceConnection.get_working_connection``, but only tries
    the connections returned by ``get_upgrade_connections``.
    """
    device_conn = None
    qs = (
        get_upgrade_connections()
        .filter(device=device)
        .select_related("device", "credentials")
        .order_by("-is_working")
    )
    for device_conn in qs.iterator():
        if device_conn.connect():
            return device_conn
    raise NoWorkingDeviceConnectionError(connection=device_conn)


def get_upgrader_class_for_device(device):
    """
    Returns firmware upgrader class for a device depending
    on update_strategy of device's DeviceConnection.

    It only takes the first upgradable DeviceConnection object
    into consideration (see ``get_upgrade_connections``).
    This function makes the following assumptions:
        - a device cannot have DeviceConnection objects of
          two different update_strategy.
        - an upgrade cannot be performed on a device without a
          device connection

    Raises ``DeviceConnection.DoesNotExist`` if there is none.
    """
    device_conn = get_upgrade_connections().filter(device=device).first()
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
