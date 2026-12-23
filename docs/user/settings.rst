Settings
========

.. include:: /partials/settings-note.rst

``OPENWISP_FIRMWARE_UPGRADER_RETRY_OPTIONS``
--------------------------------------------

============ =========
**type**:    ``dict``
**default**: see below
============ =========

.. code-block:: python

    # default value of OPENWISP_FIRMWARE_UPGRADER_RETRY_OPTIONS:

    dict(
        max_retries=4,
        retry_backoff=60,
        retry_backoff_max=600,
        retry_jitter=True,
    )

Retry settings for recoverable failures during firmware upgrades.

By default if an upgrade operation fails before the firmware is flashed
(e.g.: because of a network issue during the upload of the image), the
upgrade operation will be retried 4 more times with an exponential random
backoff and a maximum delay of 10 minutes.

For more information regarding these settings, consult the `celery
documentation regarding automatic retries for known errors
<https://docs.celeryproject.org/en/stable/userguide/tasks.html#automatic-retry-for-known-exceptions>`_.

``OPENWISP_FIRMWARE_UPGRADER_TASK_TIMEOUT``
-------------------------------------------

============ ========
**type**:    ``int``
**default**: ``1500``
============ ========

Timeout for the background tasks which perform firmware upgrades.

If for some unexpected reason an upgrade remains stuck for more than 25
minutes, the upgrade operation will be flagged as failed and the task will
be killed.

This should not happen, but a global task time out is a best practice when
using background tasks because it prevents the situation in which an
unexpected bug causes a specific task to hang, which will quickly fill all
the available slots in a background queue and prevent other tasks from
being executed, which will end up affecting negatively the rest of the
application.

``OPENWISP_FIRMWARE_UPGRADER_PERSISTENT_RETRY_OPTIONS``
-------------------------------------------------------

============ =========
**type**:    ``dict``
**default**: see below
============ =========

.. code-block:: python

    # default value of OPENWISP_FIRMWARE_UPGRADER_PERSISTENT_RETRY_OPTIONS:

    dict(
        base_delay=600,
        multiplier=2,
        jitter=0.25,
        max_delay=43200,
        dispatch_jitter=300,
        signal_jitter=120,
        claim_timeout=3600,
    )

Backoff settings for :doc:`persistent retries <persistent-mass-upgrades>`.

When an upgrade operation has its ``is_persistent`` flag set and the
device is unreachable, the operation transitions to ``pending`` rather
than ``failed``. ``next_retry_at`` is then scheduled using the values in
this dict:

- ``base_delay`` (seconds): delay before the first persistent retry.
- ``multiplier``: exponential factor applied per retry. With the defaults
  the delays grow 10m → 20m → 40m → ...
- ``jitter`` (0-1): random fraction added or subtracted from each delay,
  so retries for many devices don't all fire at the same instant.
- ``max_delay`` (seconds): upper bound for any single retry delay.
- ``dispatch_jitter`` (seconds): when the Beat scanner fans out a batch of
  due retries, each one is delayed by a random ``[0, dispatch_jitter]``
  interval so the worker isn't slammed all at once.
- ``signal_jitter`` (seconds): same idea as ``dispatch_jitter`` but for
  the openwisp-monitoring ``health_status_changed`` wake-up path: when a
  network outage recovers and many devices come back online together, each
  pending op's retry is delayed by a random ``[0, signal_jitter]``
  interval. Smaller than ``dispatch_jitter`` because the signal wake-up is
  meant to feel fast. Has no effect when ``openwisp-monitoring`` is not
  installed.
- ``claim_timeout`` (seconds): a persistent upgrade left ``in-progress``
  longer than this is treated as stranded by a terminated worker and
  returned to ``pending``. The claim is renewed on every attempt, so a
  running upgrade is never reclaimed. Must be greater than
  ``OPENWISP_FIRMWARE_UPGRADER_TASK_TIMEOUT`` plus the
  ``retry_backoff_max`` of ``OPENWISP_FIRMWARE_UPGRADER_RETRY_OPTIONS``.

.. _firmware_upgrader_persistent_reminder_period:

``OPENWISP_FIRMWARE_UPGRADER_PERSISTENT_REMINDER_PERIOD``
---------------------------------------------------------

============ =====================
**type**:    ``int``
**default**: ``5184000`` (60 days)
============ =====================

Seconds between consecutive reminders for a single :doc:`persistent
<persistent-mass-upgrades>` batch that still has pending children. The
first reminder fires when the batch is older than this period; subsequent
reminders fire when the same period has elapsed since the previous send.
The reminder itself goes out as a ``generic_message`` notification to the
batch's organization admins and all superusers, linking to the batch
filtered to its pending devices.

The Beat task that drives these reminders
(``send_pending_upgrade_reminders``) is registered in the deployment's own
``CELERY_BEAT_SCHEDULE``; see the docker-openwisp and ansible-openwisp2
recipes for the snippet.

.. _firmware_upgrader_schedule_min_delay:

``OPENWISP_FIRMWARE_UPGRADER_SCHEDULE_MIN_DELAY``
-------------------------------------------------

============ ====================
**type**:    ``int``
**default**: ``600`` (10 minutes)
============ ====================

Minimum delay, in seconds, between the moment a scheduled mass upgrade is
created and its ``scheduled_at`` time. A schedule closer than this is
rejected; the floor keeps a schedule from slipping past before the scanner
runs again. The validation bound and its error message are derived from
the configured value: with the default of 600 seconds the message reads
*The scheduled time must be at least 10 minutes in the future.*

.. _firmware_upgrader_schedule_max_horizon:

``OPENWISP_FIRMWARE_UPGRADER_SCHEDULE_MAX_HORIZON``
---------------------------------------------------

============ =======================
**type**:    ``int``
**default**: ``15552000`` (180 days)
============ =======================

Furthest into the future, in seconds, that a mass upgrade may be
scheduled, catching dates entered by mistake. The validation bound and its
error message are derived from the configured value: with the default of
15552000 seconds the message reads *The scheduled time cannot be more than
180 days in the future.*

The Beat task that launches due scheduled upgrades
(``execute_scheduled_upgrades``) is registered in the deployment's own
``CELERY_BEAT_SCHEDULE`` on a short cadence (60 seconds in production);
see the docker-openwisp and ansible-openwisp2 recipes for the snippet.

``OPENWISP_FIRMWARE_UPGRADER_SCHEDULE_LAUNCH_TIMEOUT``
------------------------------------------------------

============ ===================
**type**:    ``int``
**default**: ``300`` (5 minutes)
============ ===================

Grace period, in seconds, that a due scheduled upgrade may stay
``in-progress`` without having created any upgrade operation before it is
treated as a stalled launch and reset to ``scheduled`` for a later scan to
dispatch again. This recovers batches whose launch task was lost, for
example when a worker crashes between claiming the batch and running it.

Keep it above the worst-case delay between dispatching the launch task and
a worker picking it up. If it is shorter than that latency, a batch can be
reset before its task runs, and every dispatch keeps timing out without
ever launching.

.. _openwisp_custom_openwrt_images:

``OPENWISP_CUSTOM_OPENWRT_IMAGES``
----------------------------------

============ =========
**type**:    ``tuple``
**default**: ``None``
============ =========

This setting can be used to extend the list of firmware image types
included in *OpenWISP Firmware Upgrader*. This setting is suited to add
support for custom OpenWrt images.

.. code-block:: python

    OPENWISP_CUSTOM_OPENWRT_IMAGES = (
        (
            # Firmware image file name.
            "customimage-squashfs-sysupgrade.bin",
            {
                # Human readable name of the model which is displayed on
                # the UI
                "label": "Custom WAP-1200",
                # Tuple of board names with which the different versions of
                # the hardware are identified on OpenWrt
                "boards": ("CWAP1200",),
            },
        ),
    )

Kindly read :doc:`automatic-device-firmware-detection` section of this
documentation to know how *OpenWISP Firmware Upgrader* uses this setting
in upgrades.

``OPENWISP_FIRMWARE_UPGRADER_OPENWRT_AR71XX_ENABLED``
-----------------------------------------------------

============ ========
**type**:    ``bool``
**default**: ``True``
============ ========

Since OpenWrt 19.07, the ``ath79`` target replaces the legacy ``ar71xx``
target, therefore some hardware models have two image types: one for
OpenWrt 19.07 and earlier (``ar71xx``) and one for OpenWrt 19.07 and later
(``ath79``).

Set this to ``False`` to disable the ``ar71xx`` image types: they are not
offered anymore when adding firmware images and new ``ar71xx`` images are
rejected. The ``(OpenWrt 19.07 and later)`` suffix is also removed from
the labels of the other image types.

Firmware images of an ``ar71xx`` type which were uploaded before the
setting was turned off keep working: the devices which use them can still
be saved and upgraded.

``OPENWISP_FIRMWARE_UPGRADER_MAX_FILE_SIZE``
--------------------------------------------

============ ============================
**type**:    ``int``
**default**: ``30 * 1024 * 1024`` (30 MB)
============ ============================

This setting can be used to set the maximum size limit for firmware
images, e.g.:

.. code-block:: python

    OPENWISP_FIRMWARE_UPGRADER_MAX_FILE_SIZE = 40 * 1024 * 1024  # 40MB

**Notes**:

- Value must be specified in bytes. ``None`` means unlimited.

.. _openwisp_firmware_upgrader_api:

``OPENWISP_FIRMWARE_UPGRADER_API``
----------------------------------

============ ========
**type**:    ``bool``
**default**: ``True``
============ ========

Indicates whether the API for Firmware Upgrader is enabled or not.

``OPENWISP_FIRMWARE_UPGRADER_OPENWRT_SETTINGS``
-----------------------------------------------

============ ========
**type**:    ``dict``
**default**: ``{}``
============ ========

Allows changing the default OpenWrt upgrader settings, e.g.:

.. code-block:: python

    OPENWISP_FIRMWARE_UPGRADER_OPENWRT_SETTINGS = {
        "reconnect_delay": 180,
        "reconnect_retry_delay": 20,
        "reconnect_max_retries": 35,
        "upgrade_timeout": 90,
    }

- ``reconnect_delay``: amount of seconds to wait before trying to connect
  again to the device after the upgrade command has been launched; the
  re-connection step is necessary to verify the upgrade has completed
  successfully; defaults to ``120`` seconds
- ``reconnect_retry_delay``: amount of seconds to wait after a
  re-connection attempt has failed; defaults to ``20`` seconds
- ``reconnect_max_retries``: maximum re-connection attempts defaults to
  ``15`` attempts
- ``upgrade_timeout``: amount of seconds before the shell session is
  closed after the upgrade command is launched on the device, useful in
  case the upgrade command hangs (it happens on older OpenWrt versions);
  defaults to ``90`` seconds

``OPENWISP_FIRMWARE_API_BASEURL``
---------------------------------

============ =============================
**type**:    ``dict``
**default**: ``/`` (points to same server)
============ =============================

If you have a separate instance of OpenWISP Firmware Upgrader API on a
different domain, you can use this option to change the base of the image
download URL, this will enable you to point to your API server's domain,
e.g.: ``https://api.myservice.com``.

.. _openwisp_firmware_upgraders_map:

``OPENWISP_FIRMWARE_UPGRADERS_MAP``
-----------------------------------

============ ================================================================================================================================
**type**:    ``dict``
**default**: .. code-block:: python

                 {
                     "openwisp_controller.connection.connectors.openwrt.ssh.OpenWrt": "openwisp_firmware_upgrader.upgraders.openwrt.OpenWrt",
                 }
============ ================================================================================================================================

A dictionary that maps update strategies to upgraders.

If you want to use a custom update strategy you will need to use this
setting to provide an entry with the class path of your update strategy as
the key.

If you need to use a :doc:`custom upgrader class
<custom-firmware-upgrader>` you will need to use this setting to provide
an entry with the class path of your upgrader as the value.

``OPENWISP_FIRMWARE_PRIVATE_STORAGE_INSTANCE``
----------------------------------------------

============ ==================================================================================
**type**:    ``str``
**default**: ``openwisp_firmware_upgrader.private_storage.storage.file_system_private_storage``
============ ==================================================================================

Dotted path to an instance of any one of the storage classes in
`private_storage
<https://github.com/edoburu/django-private-storage#django-private-storage>`_.
This instance is used to store firmware image files.

By default, an instance of
``private_storage.storage.files.PrivateFileSystemStorage`` is used.
