"""Model permissions for launching firmware upgrades."""

from django.contrib.auth import get_permission_codename

from .swapper import load_model


def upgrade_permissions(*, batch=False):
    """Return the permissions needed to start an upgrade.

    A single launch requires ``add_upgradeoperation``. A batch also
    requires ``add_batchupgradeoperation`` because it creates both types
    of operation. Callers still enforce organization access and any
    permissions on the objects being edited.
    """
    model_names = ["UpgradeOperation"]
    if batch:
        model_names.append("BatchUpgradeOperation")
    permissions = []
    for model_name in model_names:
        opts = load_model(model_name)._meta
        permissions.append(f"{opts.app_label}.{get_permission_codename('add', opts)}")
    return permissions
