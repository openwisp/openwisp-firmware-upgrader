from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from openwisp_users.api.mixins import FilterSerializerByOrgManaged
from openwisp_utils.api.serializers import ValidatedModelSerializer

from ..fields import NaiveSplitDateTimeField
from ..swapper import load_model
from ..utils import reinterpret_in_timezone

BatchUpgradeOperation = load_model("BatchUpgradeOperation")
Build = load_model("Build")
Category = load_model("Category")
FirmwareImage = load_model("FirmwareImage")
UpgradeOperation = load_model("UpgradeOperation")
DeviceFirmware = load_model("DeviceFirmware")


class BaseMeta:
    read_only_fields = ["created", "modified"]


class BaseSerializer(FilterSerializerByOrgManaged, ValidatedModelSerializer):
    pass


class CategorySerializer(BaseSerializer):
    class Meta(BaseMeta):
        model = Category
        fields = "__all__"


class CategoryRelationSerializer(BaseSerializer):
    class Meta:
        model = Category
        fields = ["name", "organization"]


class FirmwareImageSerializer(BaseSerializer):
    CONFIRMABLE_STATUSES = (
        FirmwareImage.STATUS_FAILED,
        FirmwareImage.STATUS_INVALID,
        FirmwareImage.STATUS_INCOMPLETE,
    )
    METADATA_FIELDS = ("board", "compatible", "target", "fw_version")

    def validate(self, data):
        data["build"] = self.context["view"].get_parent_queryset().get()
        return super().validate(data)

    def get_fields(self):
        fields = super().get_fields()
        status = getattr(self.instance, "extraction_status", None)
        if status not in self.CONFIRMABLE_STATUSES:
            for field in self.METADATA_FIELDS:
                fields[field].read_only = True
        elif (
            status == FirmwareImage.STATUS_INCOMPLETE
            and getattr(self.instance, "source", None) == "dtb"
        ):
            for field in ("board", "compatible"):
                fields[field].read_only = True
        if self.instance is not None:
            fields["type"].read_only = True
        return fields

    @transaction.atomic
    def update(self, instance, validated_data):
        validated_data.pop("build", None)
        update_fields = set(validated_data)
        should_confirm = (
            instance.extraction_status in self.CONFIRMABLE_STATUSES
            and update_fields.intersection(self.METADATA_FIELDS)
        )
        if should_confirm:
            # Match the lock order used by file replacement
            Build.objects.select_for_update().get(pk=instance.build_id)
            current = self.Meta.model.objects.select_for_update().get(pk=instance.pk)
            if (
                current.extraction_status != instance.extraction_status
                or current.extraction_claimed_at != instance.extraction_claimed_at
                or current.file.name != instance.file.name
            ):
                raise serializers.ValidationError(
                    _(
                        "The firmware image changed. Reload it before confirming metadata."
                    )
                )
            instance = current
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        if should_confirm:
            confirm_source = (
                "manual"
                if instance.extraction_status
                in (FirmwareImage.STATUS_FAILED, FirmwareImage.STATUS_INVALID)
                else None
            )
            try:
                instance.confirm_metadata(
                    source=confirm_source, update_fields=update_fields
                )
            except ValidationError as e:
                raise serializers.ValidationError(
                    detail=serializers.as_serializer_error(e)
                )
        elif update_fields:
            instance.save(update_fields=update_fields | {"modified"})
        instance.refresh_from_db()
        return instance

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        request = self.context.get("request")
        if request and getattr(instance, "pk", None):
            ret["file"] = request.build_absolute_uri(
                reverse(
                    "upgrader:api_firmware_download",
                    args=[instance.build.pk, instance.pk],
                )
            )
        elif hasattr(instance, "file"):
            ret["file"] = reverse(
                "upgrader:api_firmware_download",
                args=[instance.build.pk, instance.pk],
            )
        return ret

    class Meta(BaseMeta):
        model = FirmwareImage
        fields = "__all__"
        read_only_fields = BaseMeta.read_only_fields + [
            "build",
            "extraction_status",
            "extraction_claimed_at",
            "failure_reason",
            "extraction_log",
            "compat_version",
            "source",
        ]


class BuildSerializer(BaseSerializer):
    category_relation = CategoryRelationSerializer(read_only=True, source="category")

    class Meta(BaseMeta):
        model = Build
        fields = "__all__"
        read_only_fields = BaseMeta.read_only_fields + ["status"]


class TimezoneAwareDateTimeField(serializers.DateTimeField):
    def enforce_timezone(self, value):
        if timezone.is_naive(value):
            raise serializers.ValidationError(
                _(
                    "The scheduled time must include a timezone offset, "
                    "e.g. '2026-08-25T09:00:00Z'."
                )
            )
        return super().enforce_timezone(value)


class BatchUpgradeSerializer(FilterSerializerByOrgManaged, serializers.ModelSerializer):
    upgrade_all = serializers.BooleanField(required=False, default=False)
    is_persistent = serializers.BooleanField(required=False, default=True)
    scheduled_at = TimezoneAwareDateTimeField(required=False, allow_null=True)

    class Meta:
        fields = (
            "upgrade_all",
            "is_persistent",
            "group",
            "location",
            "scheduled_at",
        )
        model = BatchUpgradeOperation
        extra_kwargs = {
            "group": {"required": False, "allow_null": True},
            "location": {"required": False, "allow_null": True},
        }


class BatchUpgradeRescheduleSerializer(BatchUpgradeSerializer):
    upgrade_all = serializers.BooleanField(source="firmwareless", required=False)

    def to_internal_value(self, data):
        tz_name = data.get("scheduled_at_tz")
        if tz_name is not None:
            # Normalize split browser input before scheduled_at's ISO validation.
            # Keep the caller's data intact, including QueryDict submissions.
            normalized = data.copy()
            field = NaiveSplitDateTimeField(required=False)
            try:
                parsed = field.clean(
                    [data.get("scheduled_at_0"), data.get("scheduled_at_1")]
                )
                normalized["scheduled_at"] = (
                    reinterpret_in_timezone(parsed, tz_name) if parsed else None
                )
            except ValidationError as error:
                raise serializers.ValidationError({"error": error.messages[0]})
            data = normalized
        return super().to_internal_value(data)

    class Meta(BatchUpgradeSerializer.Meta):
        fields = BatchUpgradeSerializer.Meta.fields + ("build", "upgrade_options")
        read_only_fields = ("build", "upgrade_options")


class UpgradeOperationSerializer(serializers.ModelSerializer):
    class Meta:
        model = UpgradeOperation
        fields = (
            "id",
            "device",
            "image",
            "is_persistent",
            "retry_count",
            "next_retry_at",
            "status",
            "log",
            "progress",
            "modified",
            "created",
        )
        read_only_fields = ("is_persistent", "retry_count", "next_retry_at")


class DeviceUpgradeOperationSerializer(serializers.ModelSerializer):
    class Meta:
        model = UpgradeOperation
        fields = (
            "id",
            "device",
            "image",
            "is_persistent",
            "retry_count",
            "next_retry_at",
            "status",
            "log",
            "progress",
            "modified",
        )
        read_only_fields = ("is_persistent", "retry_count", "next_retry_at")


class BatchUpgradeOperationListSerializer(BaseSerializer):
    build = BuildSerializer(read_only=True)
    initiated_by = serializers.PrimaryKeyRelatedField(read_only=True)

    class Meta:
        model = BatchUpgradeOperation
        fields = "__all__"


class BatchUpgradeOperationSerializer(BatchUpgradeOperationListSerializer):
    progress_report = serializers.CharField(max_length=200)
    success_rate = serializers.IntegerField(read_only=True)
    failed_rate = serializers.IntegerField(read_only=True)
    aborted_rate = serializers.IntegerField(read_only=True)
    cancelled_rate = serializers.IntegerField(read_only=True)
    upgradeoperations = UpgradeOperationSerializer(
        read_only=True, source="upgradeoperation_set", many=True
    )

    class Meta:
        model = BatchUpgradeOperation
        fields = "__all__"


class DeviceFirmwareSerializer(ValidatedModelSerializer):
    is_persistent = serializers.BooleanField(
        required=False, default=False, write_only=True
    )

    class Meta:
        model = DeviceFirmware
        fields = ("id", "image", "installed", "is_persistent", "modified")
        read_only_fields = ("installed", "modified")

    def create(self, validated_data):
        is_persistent = validated_data.pop("is_persistent", False)
        instance = DeviceFirmware(**validated_data)
        instance.save(is_persistent=is_persistent)
        return instance

    def update(self, instance, validated_data):
        is_persistent = validated_data.pop("is_persistent", False)
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save(is_persistent=is_persistent)
        return instance

    def validate(self, data):
        if not data.get("device"):
            data.update({"device": self.context.get("device")})
        return super().validate(data)
