# Add the system-aborted status to mass upgrades.
from django.db import migrations, models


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
                    ("success", "completed successfully"),
                    ("failed", "completed with some failures"),
                    ("cancelled", "completed with some cancellations"),
                    ("aborted", "aborted"),
                ],
                default="idle",
                max_length=12,
            ),
        ),
    ]
