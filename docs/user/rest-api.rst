REST API Reference
==================

.. contents:: **Table of contents**:
    :depth: 1
    :local:

.. _firmware_upgrader_live_documentation:

Live Documentation
------------------

.. image:: https://raw.githubusercontent.com/openwisp/openwisp-firmware-upgrader/docs/docs/images/api-docs.png
    :target: https://raw.githubusercontent.com/openwisp/openwisp-firmware-upgrader/docs/docs/images/api-docs.png

A general live API documentation (following the OpenAPI specification) at
``/api/v1/docs/``.

.. _firmware_upgrader_browsable_web_interface:

Browsable Web Interface
-----------------------

.. image:: https://raw.githubusercontent.com/openwisp/openwisp-firmware-upgrader/docs/docs/images/api-ui.png
    :target: https://raw.githubusercontent.com/openwisp/openwisp-firmware-upgrader/docs/docs/images/api-ui.png

Additionally, opening any of the endpoints :ref:`listed below
<firmware_upgrader_list_endpoints>` directly in the browser will show the
`browsable API interface of Django-REST-Framework
<https://www.django-rest-framework.org/topics/browsable-api/>`_, which
makes it even easier to find out the details of each endpoint.

Authentication
--------------

See openwisp-users: :ref:`authenticating with the user token
<authenticating_rest_api>`.

When browsing the API via the :ref:`firmware_upgrader_live_documentation`
or the :ref:`firmware_upgrader_browsable_web_interface`, you can also use
the session authentication by logging in the django admin.

Pagination
----------

All *list* endpoints support the ``page_size`` parameter that allows
paginating the results in conjunction with the ``page`` parameter.

.. code-block:: text

    GET /api/v1/firmware-upgrader/build/?page_size=10
    GET /api/v1/firmware-upgrader/build/?page_size=10&page=2

Filtering by Organization Slug
------------------------------

Most endpoints allow to filter by organization slug, e.g.:

.. code-block:: text

    GET /api/v1/firmware-upgrader/build/?organization=org-slug

.. _firmware_upgrader_list_endpoints:

List of Endpoints
-----------------

Since the detailed explanation is contained in the
:ref:`firmware_upgrader_live_documentation` and in the
:ref:`firmware_upgrader_browsable_web_interface` of each point, here we'll
provide just a list of the available endpoints, for further information
please open the URL of the endpoint in your browser.

List Mass Upgrade Operations
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    GET /api/v1/firmware-upgrader/batch-upgrade-operation/

**Available filters**

The list of batch upgrade operations provides the following filters:

- ``build`` (Firmware build ID)
- ``status`` (One of: idle, scheduled, in-progress, success, failed,
  cancelled, aborted)
- ``is_persistent`` (true or false)
- ``scheduled_at`` (launch time of a scheduled batch); also accepts the
  ``scheduled_at__gte`` and ``scheduled_at__lte`` range lookups
- ``created`` (creation timestamp of the batch)

Here's a few examples:

.. code-block:: text

    GET /api/v1/firmware-upgrader/batch-upgrade-operation/?build={build_id}
    GET /api/v1/firmware-upgrader/batch-upgrade-operation/?status={status}
    GET /api/v1/firmware-upgrader/batch-upgrade-operation/?is_persistent=true
    GET /api/v1/firmware-upgrader/batch-upgrade-operation/?status=scheduled
    GET /api/v1/firmware-upgrader/batch-upgrade-operation/?ordering=scheduled_at
    GET /api/v1/firmware-upgrader/batch-upgrade-operation/?scheduled_at__gte={from_iso8601}&scheduled_at__lte={to_iso8601}

Get Mass Upgrade Operation Detail
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    GET /api/v1/firmware-upgrader/batch-upgrade-operation/{id}/

The response includes the scheduled launch time (``scheduled_at``) and
current ``status``. See :doc:`scheduled-mass-upgrades` for launch behavior
and :doc:`upgrade-status` for the individual device upgrade statuses.

Reschedule a Mass Upgrade
~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    POST /api/v1/firmware-upgrader/batch-upgrade-operation/{id}/reschedule/

Edits a batch while it is in the ``scheduled`` status. You can change:

- ``scheduled_at``: when the upgrade should run
- ``group``: limit the upgrade to a device group
- ``location``: limit the upgrade to a location
- ``is_persistent``: whether to keep retrying offline devices
- ``upgrade_all``: whether to include devices with no firmware on record

The ``build`` and ``upgrade_options`` cannot be changed. Send only
``scheduled_at`` to move the launch time without changing the other
fields.

.. note::

    This endpoint returns a 409 status code if the batch has already left
    the ``scheduled`` status.

Cancel a Mass Upgrade
~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    POST /api/v1/firmware-upgrader/batch-upgrade-operation/{id}/cancel/

Use this endpoint to stop a planned upgrade or prevent remaining devices
from being upgraded in a running batch:

- A ``scheduled`` batch is marked ``cancelled`` and will not run.
- An ``in-progress`` batch cancels device operations that have not yet
  started flashing, including offline devices waiting for retry. Devices
  already flashing are left running, because interrupting them could make
  the device unusable.

.. note::

    This endpoint returns a 409 status code if the batch is already in a
    terminal state.

List Firmware Builds
~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    GET /api/v1/firmware-upgrader/build/

**Available filters**

The list of firmware builds provides the following filters:

- ``category`` (Firmware category ID)
- ``version`` (Firmware build version)
- ``os`` (Firmware build os identifier)

Here's a few examples:

.. code-block:: text

    GET /api/v1/firmware-upgrader/build/?category={category_id}
    GET /api/v1/firmware-upgrader/build/?version={version}
    GET /api/v1/firmware-upgrader/build/?os={os}

Create Firmware Build
~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    POST /api/v1/firmware-upgrader/build/

Get Firmware Build Details
~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    GET /api/v1/firmware-upgrader/build/{id}/

Change Details of Firmware Build
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    PUT /api/v1/firmware-upgrader/build/{id}/

Patch Details of Firmware Build
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    PATCH /api/v1/firmware-upgrader/build/{id}/

Delete Firmware Build
~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    DELETE /api/v1/firmware-upgrader/build/{id}/

Get List of Images of a Firmware Build
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    GET /api/v1/firmware-upgrader/build/{id}/image/

**Available filters**

The list of images of a firmware build can be filtered by using ``type``
(any one of the available firmware image types).

.. code-block:: text

    GET /api/v1/firmware-upgrader/build/{id}/image/?type={type}

Upload New Firmware Image to the Build
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    POST /api/v1/firmware-upgrader/build/{id}/image/

Get Firmware Image Details
~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    GET /api/v1/firmware-upgrader/build/{build_id}/image/{id}/

Delete Firmware Image
~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    DELETE /api/v1/firmware-upgrader/build/{build_id}/image/{id}/

Download Firmware Image
~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    GET /api/v1/firmware-upgrader/build/{build_id}/image/{id}/download/

.. _firmware_upgrader_perform_batch_upgrade:

Perform Batch Upgrade
~~~~~~~~~~~~~~~~~~~~~

Upgrades all the devices related to the specified build ID.

.. code-block:: text

    POST /api/v1/firmware-upgrader/build/{id}/upgrade/

.. note::

    Batch upgrades for builds belonging to disabled organizations are
    rejected with ``403 Forbidden``. For shared builds, devices belonging
    to disabled organizations or deactivated devices are skipped.

**Optional Parameters**

The batch upgrade operation accepts the following optional parameters in
the request body:

- ``group`` (Device group ID): limit the upgrade to devices belonging to a
  specific group
- ``location`` (Location ID): limit the upgrade to devices at a specific
  geographic location
- ``is_persistent`` (boolean, default ``true``): keep retrying offline
  devices until they come back online or the operation is cancelled. See
  :doc:`persistent-mass-upgrades`.
- ``upgrade_all`` (boolean, default ``false``): also upgrade devices that
  have no firmware image on record, letting the system pick an image from
  the hardware model
- ``scheduled_at`` (ISO 8601 datetime with timezone offset): run the
  upgrade at this time instead of immediately. The batch is created in the
  ``scheduled`` status and launched when the time arrives. Omit it to
  upgrade now.

Example with filters:

.. code-block:: json

    {
        "group": "{group_id}",
        "location": "{location_id}"
    }

Example scheduling the upgrade for later:

.. code-block:: json

    {
        "scheduled_at": "2026-12-15T02:00:00+05:30"
    }

The ``scheduled_at`` value must be a timezone-aware ISO 8601 timestamp in
the future that satisfies the configured :ref:`minimum delay
<firmware_upgrader_schedule_min_delay>` and :ref:`maximum scheduling
horizon <firmware_upgrader_schedule_max_horizon>`. Replace the example
date with your future maintenance window. Naive timestamps (without a UTC
offset) are rejected with an HTTP 400 response.

Dry-run Batch Upgrade
~~~~~~~~~~~~~~~~~~~~~

Returns a list representing the ``DeviceFirmware`` and ``Device``
instances that would be upgraded if POST is used.

``Device`` objects are indicated only when no ``DeviceFirmware`` object
exists for a device which would be upgraded.

.. code-block:: text

    GET /api/v1/firmware-upgrader/build/{id}/upgrade/

**Optional Query Parameters**

The dry-run batch upgrade operation accepts the following optional query
parameters:

- ``group`` (Device group ID): limit the preview to devices belonging to a
  specific group
- ``location`` (Location ID): limit the preview to devices at a specific
  geographic location

If both ``group`` and ``location`` are provided, only devices matching
both filters are included.

Example with filters:

.. code-block:: text

    GET /api/v1/firmware-upgrader/build/{id}/upgrade/?group={group_id}&location={location_id}

List Firmware Categories
~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    GET /api/v1/firmware-upgrader/category/

Create New Firmware Category
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    POST /api/v1/firmware-upgrader/category/

Get Firmware Category Details
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    GET /api/v1/firmware-upgrader/category/{id}/

Change the Details of a Firmware Category
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    PUT /api/v1/firmware-upgrader/category/{id}/

Patch the Details of a Firmware Category
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    PATCH /api/v1/firmware-upgrader/category/{id}/

Delete a Firmware Category
~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    DELETE /api/v1/firmware-upgrader/category/{id}/

List Upgrade Operations
~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    GET /api/v1/firmware-upgrader/upgrade-operation/

**Available filters**

The list of upgrade operations provides the following filters:

- ``device__organization`` (Organization ID of the device)
- ``device__organization_slug`` (Organization slug of the device)
- ``device`` (Device ID)
- ``image`` (Firmware image ID)
- ``status`` (One of: in-progress, pending, success, failed, aborted,
  cancelled)

Here's a few examples:

.. code-block:: text

    GET /api/v1/firmware-upgrader/upgrade-operation/?device__organization={organization_id}
    GET /api/v1/firmware-upgrader/upgrade-operation/?device__organization__slug={organization_slug}
    GET /api/v1/firmware-upgrader/upgrade-operation/?device={device_id}
    GET /api/v1/firmware-upgrader/upgrade-operation/?image={image_id}
    GET /api/v1/firmware-upgrader/upgrade-operation/?status={status}

Get Upgrade Operation Details
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    GET /api/v1/firmware-upgrader/upgrade-operation/{id}

Cancel Upgrade Operation
~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    POST /api/v1/firmware-upgrader/upgrade-operation/{id}/cancel/

.. note::

    This endpoint may return a 409 status code if the operation cannot be
    cancelled.

List Device Upgrade Operations
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    GET /api/v1/firmware-upgrader/device/{device_id}/upgrade-operation/

**Available filters**

The list of device upgrade operations can be filtered by ``status`` (one
of: in-progress, pending, success, failed, aborted, cancelled).

.. code-block:: text

    GET /api/v1/firmware-upgrader/device/{device_id}/upgrade-operation/?status={status}

.. _firmware_upgrader_create_device_firmware:

Create Device Firmware
~~~~~~~~~~~~~~~~~~~~~~

Sending a PUT request to the endpoint below will create a new device
firmware if it does not already exist.

.. code-block:: text

    PUT /api/v1/firmware-upgrader/device/{device_id}/firmware/

.. note::

    Requests that create or update firmware for a disabled organization or
    a deactivated device are rejected with ``403 Forbidden``.

The request body accepts an optional ``is_persistent`` (boolean, default
``false``) flag; when enabled, the resulting upgrade keeps retrying the
device until it comes back online or the operation is cancelled. See
:doc:`persistent-mass-upgrades`.

Get Device Firmware Details
~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    GET /api/v1/firmware-upgrader/device/{device_id}/firmware/

Change Details of Device Firmware
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    PUT /api/v1/firmware-upgrader/device/{device_id}/firmware/

Patch Details of Device Firmware
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    PATCH /api/v1/firmware-upgrader/device/{device_id}/firmware/

Delete Device Firmware
~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: text

    DELETE /api/v1/firmware-upgrader/device/{device_pk}/firmware/
