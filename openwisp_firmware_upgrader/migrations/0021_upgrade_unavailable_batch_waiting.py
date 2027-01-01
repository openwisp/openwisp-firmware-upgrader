from django.db import migrations, models


def set_waiting_status(apps, schema_editor):
    """Marks in-progress mass upgrades that only wait for retries as waiting."""
    BatchUpgradeOperation = apps.get_model("firmware_upgrader", "BatchUpgradeOperation")
    if BatchUpgradeOperation._meta.swapped:
        return
    BatchUpgradeOperation.objects.filter(
        status="in-progress", upgradeoperation__status="pending"
    ).exclude(upgradeoperation__status="in-progress").update(status="waiting")


def unset_waiting_status(apps, schema_editor):
    BatchUpgradeOperation = apps.get_model("firmware_upgrader", "BatchUpgradeOperation")
    if BatchUpgradeOperation._meta.swapped:
        return
    BatchUpgradeOperation.objects.filter(status="waiting").update(status="in-progress")


class Migration(migrations.Migration):
    dependencies = [
        ("firmware_upgrader", "0020_batchupgradeoperation_initiated_by"),
    ]

    operations = [
        migrations.AlterField(
            model_name="batchupgradeoperation",
            name="status",
            field=models.CharField(
                choices=[
                    ("idle", "idle"),
                    ("scheduled", "scheduled"),
                    ("in-progress", "in progress"),
                    ("waiting", "waiting for devices"),
                    ("success", "completed successfully"),
                    ("failed", "completed with some failures"),
                    ("cancelled", "completed with some cancellations"),
                ],
                default="idle",
                max_length=12,
            ),
        ),
        migrations.AlterField(
            model_name="upgradeoperation",
            name="status",
            field=models.CharField(
                choices=[
                    ("in-progress", "in progress"),
                    ("success", "success"),
                    ("failed", "failed"),
                    ("unavailable", "unavailable"),
                    ("cancelled", "cancelled"),
                    ("aborted", "aborted"),
                    ("pending", "waiting for retry"),
                ],
                default="in-progress",
                max_length=12,
            ),
        ),
        migrations.RunPython(set_waiting_status, reverse_code=unset_waiting_status),
    ]
