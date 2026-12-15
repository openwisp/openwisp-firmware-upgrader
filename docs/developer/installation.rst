Developer Installation Instructions
===================================

.. include:: ../partials/developer-docs.rst

The following diagram illustrates the role of the Firmware Upgrader module
within the OpenWISP architecture.

.. figure:: ../images/architecture-v2-openwisp-firmware-upgrader.png
    :target: ../../_images/architecture-v2-openwisp-firmware-upgrader.png
    :align: center
    :alt: OpenWISP Architecture: Firmware Upgrader module

    **OpenWISP Architecture: highlighted firmware upgrader module**

.. important::

    For an enhanced viewing experience, open the image above in a new
    browser tab.

    Refer to :doc:`/general/architecture` for more information.

.. contents:: **Table of contents**:
    :depth: 2
    :local:

Requirements
------------

- Python >= 3.11
- :doc:`OpenWISP Controller (and its dependencies)
  </controller/developer/installation>` >= 1.0.0

Install Dependencies
--------------------

Install spatialite and sqlite:

.. code-block:: shell

    sudo apt-get install sqlite3 libsqlite3-dev openssl libssl-dev
    sudo apt-get install gdal-bin libproj-dev libgeos-dev libspatialite-dev libsqlite3-mod-spatialite

    # For running E2E Selenium tests (Firefox is the default browser)
    sudo apt install firefox chromium

Installing for Development
--------------------------

Fork the `openwisp-firmware-upgrader repository
<https://github.com/openwisp/openwisp-firmware-upgrader>`_ on GitHub, then
clone your fork. Replace ``YOUR_GITHUB_USERNAME`` with your GitHub
username:

.. code-block:: shell

    git clone git@github.com:YOUR_GITHUB_USERNAME/openwisp-firmware-upgrader.git

Navigate into the cloned repository:

.. code-block:: shell

    cd openwisp-firmware-upgrader/

.. _firmware_upgrader_dev_docker:

Launch Redis:

.. code-block:: shell

    docker compose up -d redis

Setup and activate a virtual-environment (we'll be using `virtualenv
<https://pypi.org/project/virtualenv/>`_):

.. code-block:: shell

    python -m virtualenv env
    source env/bin/activate

Make sure that your base python packages are up to date before moving to
the next step:

.. code-block:: shell

    pip install -U pip wheel setuptools

Install development dependencies:

.. code-block:: shell

    pip install -e .
    pip install -r requirements-test.txt
    sudo npm install -g prettier

Install WebDriver for Chromium for your browser version from
https://chromedriver.chromium.org/home and Extract ``chromedriver`` to one
of directories from your ``$PATH`` (example: ``~/.local/bin/``).

Create database:

.. code-block:: shell

    cd tests/
    ./manage.py migrate
    ./manage.py createsuperuser

Launch development server:

.. code-block:: shell

    ./manage.py runserver 0.0.0.0:8000

You can access the admin interface at ``http://127.0.0.1:8000/admin/``.

Run celery and celery-beat with the following commands (separate terminal
windows are needed):

.. code-block:: shell

    # (cd tests)
    celery -A openwisp2 worker -l info
    celery -A openwisp2 beat -l info

Run QA checks with:

.. code-block:: shell

    ./run-qa-checks

Run tests with (make sure you have the :ref:`selenium dependencies
<selenium_dependencies>` installed locally first):

.. code-block:: shell

    ./runtests

``./runtests`` is a wrapper that runs tests for both
``openwisp_firmware_upgrader`` and the SAMPLE_APP. To run only the
SAMPLE_APP tests:

.. code-block:: shell

    SAMPLE_APP=1 ./runtests --suite --keepdb --failfast

To run a focused Django test, pass its dotted module, class, or method
path to ``./runtests``. Run sample app tests separately because they use
different models.

.. important::

    If you want to add ``openwisp-firmware-upgrader`` to an existing
    Django project, then you can take reference from the `test project in
    openwisp-firmware-upgrader repository
    <https://github.com/openwisp/openwisp-firmware-upgrader/tree/master/tests/openwisp2>`_
