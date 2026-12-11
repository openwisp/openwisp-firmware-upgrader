import logging

import swapper
from django.core.exceptions import ValidationError
from django.http import Http404
from django.utils.translation import gettext_lazy as _
from django_filters.rest_framework import DjangoFilterBackend, FilterSet
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import filters, generics, serializers, status
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.request import clone_request
from rest_framework.response import Response
from rest_framework.utils.serializer_helpers import ReturnDict

from openwisp_firmware_upgrader import private_storage
from openwisp_firmware_upgrader.constants import DEACTIVATED_DEVICE_FIRMWARE_ERROR
from openwisp_users.api.mixins import FilterByOrganizationManaged, IsOrganizationManager
from openwisp_users.api.mixins import ProtectedAPIMixin as BaseProtectedAPIMixin
from openwisp_users.api.permissions import DjangoModelPermissions
from openwisp_utils.api.pagination import OpenWispPagination

from ..swapper import load_model
from .filters import DeviceUpgradeOperationFilter, UpgradeOperationFilter
from .serializers import (
    BatchUpgradeOperationListSerializer,
    BatchUpgradeOperationSerializer,
    BatchUpgradeRescheduleSerializer,
    BatchUpgradeSerializer,
    BuildSerializer,
    CategorySerializer,
    DeviceFirmwareSerializer,
    DeviceUpgradeOperationSerializer,
    FirmwareImageSerializer,
    UpgradeOperationSerializer,
)

logger = logging.getLogger(__name__)

BatchUpgradeOperation = load_model("BatchUpgradeOperation")
UpgradeOperation = load_model("UpgradeOperation")
Build = load_model("Build")
Category = load_model("Category")
FirmwareImage = load_model("FirmwareImage")
DeviceFirmware = load_model("DeviceFirmware")
Device = swapper.load_model("config", "Device")


def _message_response(description):
    return openapi.Response(
        description=description,
        schema=openapi.Schema(
            type=openapi.TYPE_OBJECT,
            properties={
                "message": openapi.Schema(
                    type=openapi.TYPE_STRING, description=_("Success message")
                )
            },
        ),
    )


def _error_response_schema(description):
    return openapi.Response(
        description=description,
        schema=openapi.Schema(
            type=openapi.TYPE_OBJECT,
            properties={
                "error": openapi.Schema(
                    type=openapi.TYPE_STRING, description=_("Error message")
                )
            },
        ),
    )


def _error_response(message, status_code):
    return Response({"error": message}, status=status_code)


class ProtectedAPIMixin(BaseProtectedAPIMixin, FilterByOrganizationManaged):
    throttle_scope = "firmware_upgrader"
    pagination_class = OpenWispPagination

    def get_queryset(self):
        qs = super().get_queryset()
        org_filtered = self.request.query_params.get("organization", None)
        try:
            if org_filtered:
                organization_filter = {self.organization_field + "__slug": org_filtered}
                qs = qs.filter(**organization_filter)
        except ValidationError:
            # when uuid is not valid
            qs = []
        return qs


class RelatedDeviceAPIMixin(ProtectedAPIMixin):
    """
    Resolve and cache the device used by nested device firmware API views.
    """

    def get_device(self):
        device = getattr(self, "_device", None)
        if device is not None:
            return device
        parent_queryset = self.get_parent_queryset()
        if not self.request.user.is_superuser:
            parent_queryset = parent_queryset.filter(
                organization__in=self.request.user.organizations_managed
            )
        device = parent_queryset.first()
        self._device = device
        return device

    def assert_parent_exists(self):
        device = self.get_device()
        if not device:
            raise NotFound(detail=_("device not found"))


class BuildListView(ProtectedAPIMixin, generics.ListCreateAPIView):
    queryset = Build.objects.all().select_related("category")
    serializer_class = BuildSerializer
    organization_field = "category__organization"
    filter_backends = [filters.OrderingFilter, DjangoFilterBackend]
    filterset_fields = ["category", "version", "os"]
    ordering_fields = ["version", "created", "modified"]
    ordering = ["-created", "-version"]


class BuildDetailView(ProtectedAPIMixin, generics.RetrieveUpdateDestroyAPIView):
    queryset = Build.objects.all().select_related("category")
    serializer_class = BuildSerializer
    lookup_fields = ["pk"]
    organization_field = "category__organization"


class BatchUpgradePermission(DjangoModelPermissions):
    def get_required_permissions(self, method, model_cls):
        """Authorize batch creation while retaining the Build's read permissions."""
        if method == "POST":
            model_cls = BatchUpgradeOperation
        return super().get_required_permissions(method, model_cls)


class BuildBatchUpgradeView(ProtectedAPIMixin, generics.GenericAPIView):
    model = Build
    queryset = Build.objects.all().select_related("category")
    serializer_class = BatchUpgradeSerializer
    lookup_fields = ["pk"]
    organization_field = "category__organization"
    permission_classes = (IsOrganizationManager, BatchUpgradePermission)

    def post(self, request, pk):
        """
        Upgrades all the devices related to the specified build ID.
        """
        instance = self.get_object()
        serializer = self.get_serializer(
            data=request.data,
        )
        serializer.is_valid(raise_exception=True)
        upgrade_all = serializer.validated_data.get("upgrade_all", False)
        is_persistent = serializer.validated_data.get("is_persistent", True)
        group = serializer.validated_data.get("group")
        location = serializer.validated_data.get("location")
        scheduled_at = serializer.validated_data.get("scheduled_at")
        try:
            batch = instance.batch_upgrade(
                firmwareless=upgrade_all,
                group=group,
                location=location,
                is_persistent=is_persistent,
                scheduled_at=scheduled_at,
                initiated_by=request.user,
            )
        except ValidationError as e:
            return Response(
                {"error": str(e.messages[0])}, status=status.HTTP_400_BAD_REQUEST
            )
        return Response({"batch": str(batch.pk)}, status=201)

    def get(self, request, pk):
        """
        Returns a list of objects (DeviceFirmware and Device)
        which would be upgraded if POST is used.
        """
        self.instance = self.get_object()
        serializer = self.get_serializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        group = serializer.validated_data.get("group")
        location = serializer.validated_data.get("location")
        data = BatchUpgradeOperation.dry_run(
            build=self.instance, group=group, location=location
        )
        data["device_firmwares"] = [
            str(device_fw.pk) for device_fw in data["device_firmwares"]
        ]
        data["devices"] = [str(device.pk) for device in data["devices"]]
        return Response(data)


class CategoryListView(ProtectedAPIMixin, generics.ListCreateAPIView):
    queryset = Category.objects.all()
    serializer_class = CategorySerializer
    organization_field = "organization"
    filter_backends = [filters.OrderingFilter]
    ordering_fields = ["name", "created", "modified"]
    ordering = ["-name", "-created"]


class CategoryDetailView(ProtectedAPIMixin, generics.RetrieveUpdateDestroyAPIView):
    queryset = Category.objects.all()
    serializer_class = CategorySerializer
    lookup_fields = ["pk"]
    organization_field = "organization"


class BatchUpgradeOperationFilter(FilterSet):
    class Meta:
        model = BatchUpgradeOperation
        fields = {
            "build": ["exact"],
            "status": ["exact"],
            "is_persistent": ["exact"],
            "created": ["exact"],
            "scheduled_at": ["exact", "gte", "lte"],
        }


class BatchUpgradeOperationListView(ProtectedAPIMixin, generics.ListAPIView):
    queryset = BatchUpgradeOperation.objects.all().select_related(
        "build", "build__category"
    )
    serializer_class = BatchUpgradeOperationListSerializer
    organization_field = "build__category__organization"
    filter_backends = [filters.OrderingFilter, DjangoFilterBackend]
    filterset_class = BatchUpgradeOperationFilter
    ordering_fields = ["created", "modified", "scheduled_at"]
    ordering = ["-created"]


class BatchUpgradeOperationDetailView(ProtectedAPIMixin, generics.RetrieveAPIView):
    queryset = (
        BatchUpgradeOperation.objects.all()
        .select_related("build", "build__category")
        .prefetch_related("upgradeoperation_set")
    )
    serializer_class = BatchUpgradeOperationSerializer
    lookup_fields = ["pk"]
    organization_field = "build__category__organization"


class FirmwareImageMixin(ProtectedAPIMixin):
    queryset = FirmwareImage.objects.all()
    parent = None

    def get_parent_queryset(self):
        return Build.objects.filter(pk=self.kwargs["build_pk"])

    def assert_parent_exists(self):
        try:
            assert self.get_parent_queryset().exists()
        except (AssertionError, ValidationError):
            raise NotFound(detail="build not found")

    def get_queryset(self):
        return super().get_queryset().filter(build=self.kwargs["build_pk"])

    def initial(self, *args, **kwargs):
        self.assert_parent_exists()
        super().initial(*args, **kwargs)


class FirmwareImageListView(FirmwareImageMixin, generics.ListCreateAPIView):
    serializer_class = FirmwareImageSerializer
    organization_field = "build__category__organization"
    ordering_fields = ["type", "created", "modified"]
    filter_backends = [filters.OrderingFilter, DjangoFilterBackend]
    filterset_fields = ["type"]
    ordering_fields = ["type", "created", "modified"]
    ordering = ["-created"]


class FirmwareImageDetailView(FirmwareImageMixin, generics.RetrieveDestroyAPIView):
    queryset = FirmwareImage.objects.all()
    serializer_class = FirmwareImageSerializer
    lookup_fields = ["pk"]
    organization_field = "build__category__organization"


class FirmwareImageDownloadView(FirmwareImageMixin, generics.RetrieveAPIView):
    serializer_class = FirmwareImageSerializer
    lookup_fields = ["pk"]
    organization_field = "build__category__organization"
    queryset = FirmwareImage.objects.none()
    permission_classes = [DjangoModelPermissions]

    def retrieve(self, request, *args, **kwargs):
        return private_storage.views.firmware_image_download(
            request, build_pk=kwargs["build_pk"], pk=kwargs["pk"]
        )


class DeviceUpgradeOperationMixin(ProtectedAPIMixin):
    queryset = UpgradeOperation.objects.all()
    parent = None

    def get_parent_queryset(self):
        return Device.objects.filter(pk=self.kwargs["pk"])

    def assert_parent_exists(self):
        try:
            assert self.get_parent_queryset().exists()
        except (AssertionError, ValidationError):
            raise NotFound(detail="device not found")

    def get_queryset(self):
        return super().get_queryset().filter(device=self.kwargs["pk"])

    def initial(self, *args, **kwargs):
        self.assert_parent_exists()
        super().initial(*args, **kwargs)


class UpgradeOperationListView(ProtectedAPIMixin, generics.ListAPIView):
    queryset = UpgradeOperation.objects.select_related("device", "image")
    serializer_class = UpgradeOperationSerializer
    organization_field = "device__organization"
    filter_backends = [filters.OrderingFilter, DjangoFilterBackend]
    ordering_fields = ["device_id", "created", "modified"]
    ordering = ["-created"]
    filterset_class = UpgradeOperationFilter


class UpgradeOperationDetailView(ProtectedAPIMixin, generics.RetrieveAPIView):
    queryset = UpgradeOperation.objects.select_related("device", "image").order_by(
        "-created"
    )
    serializer_class = UpgradeOperationSerializer
    lookup_fields = ["pk"]
    organization_field = "device__organization"


class DeviceUpgradeOperationListView(DeviceUpgradeOperationMixin, generics.ListAPIView):
    queryset = UpgradeOperation.objects.select_related("device", "image").order_by(
        "-created"
    )
    serializer_class = DeviceUpgradeOperationSerializer
    organization_field = "device__organization"
    filter_backends = [DjangoFilterBackend]
    filterset_class = DeviceUpgradeOperationFilter

    def get_queryset(self):
        qs = super().get_queryset()
        return qs.filter(device__pk=self.kwargs["pk"])


class SingleUpgradePermission(DjangoModelPermissions):
    def get_required_permissions(self, method, model_cls):
        """Require upgrade creation permission when modifying device firmware."""
        perms = super().get_required_permissions(method, model_cls)
        if method in ("POST", "PUT", "PATCH"):
            opts = UpgradeOperation._meta
            return [*perms, f"{opts.app_label}.add_{opts.model_name}"]
        return perms


class DeviceFirmwareDetailView(
    RelatedDeviceAPIMixin, generics.RetrieveUpdateDestroyAPIView
):
    serializer_class = DeviceFirmwareSerializer
    queryset = DeviceFirmware.objects.select_related("device", "image")
    lookup_field = "device"
    lookup_url_kwarg = "pk"
    organization_field = "device__organization"
    permission_classes = (IsOrganizationManager, SingleUpgradePermission)

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context.update({"device": getattr(self, "_device", None)})
        return context

    def get_parent_queryset(self):
        return Device.objects.filter(pk=self.kwargs["pk"])

    def get_serializer(self, *args, **kwargs):
        serializer = super().get_serializer(*args, **kwargs)
        instance = kwargs.get("instance") or (args[0] if args else None)
        if instance:
            serializer.context["device"] = instance.device
            image_qs = self._get_image_queryset(
                instance,
                instance.device,
            )
            serializer.fields["image"].queryset = image_qs
        else:
            device = serializer.context.get("device")
            if device is None:
                device = self.get_device()
                serializer.context["device"] = device
            image_qs = self._get_image_queryset(device=device)
            serializer.fields["image"].queryset = image_qs
        return serializer

    def _get_image_queryset(self, device_firmware=None, device=None):
        if not device_firmware and not device:
            return
        return DeviceFirmware.get_image_queryset_for_device(device, device_firmware)

    def _get_response_data(self, serializer, upgrade_operation=None):
        data = {**serializer.data}
        if upgrade_operation:
            data.update({"upgrade_operation": {"id": upgrade_operation.id}})
        return ReturnDict(data, serializer=serializer)

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop("partial", False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)

        if instance is None:
            self.perform_create(serializer)
            instance = self.get_object()
            uo = instance.device.upgradeoperation_set.latest("created")
            data = self._get_response_data(serializer, uo)
            image_qs = self._get_image_queryset(uo, instance.device)
            serializer.fields["image"].queryset = image_qs
            return Response(data, status=status.HTTP_201_CREATED)

        self.perform_update(serializer)
        uo = instance.device.upgradeoperation_set.latest("created")
        data = self._get_response_data(serializer, uo)
        image_qs = self._get_image_queryset(uo, instance.device)
        serializer.fields["image"].queryset = image_qs
        return Response(data, status=status.HTTP_200_OK)

    def perform_create(self, serializer):
        serializer.save()

    def perform_update(self, serializer):
        serializer.save()

    def get_object(self):
        try:
            obj = super().get_object()
        except Http404:
            if self.request.method == "PUT":
                # For PUT-as-create operation, we need to ensure that we have
                # relevant permissions, as if this was a POST request. This
                # will either raise a PermissionDenied exception, or simply
                # return None.
                self.assert_parent_exists()
                if self._device.is_deactivated():
                    raise PermissionDenied(DEACTIVATED_DEVICE_FIRMWARE_ERROR)
                self.check_permissions(clone_request(self.request, "POST"))
                return None
            else:
                # PATCH requests where the object does not exist should still
                # return a 404 response.
                raise
        if self.request.method not in ("GET", "HEAD") and obj.device.is_deactivated():
            raise PermissionDenied(DEACTIVATED_DEVICE_FIRMWARE_ERROR)
        return obj


class UpgradeActionPermission(DjangoModelPermissions):
    perms_map = {
        **DjangoModelPermissions.perms_map,
        "POST": ["%(app_label)s.change_%(model_name)s"],
    }


class UpgradeOperationCancelView(ProtectedAPIMixin, generics.GenericAPIView):
    queryset = UpgradeOperation.objects.all()
    serializer_class = serializers.Serializer
    permission_classes = (
        IsOrganizationManager,
        UpgradeActionPermission,
    )
    lookup_field = "pk"
    organization_field = "device__organization"

    @swagger_auto_schema(
        operation_description=_("Cancel an upgrade operation"),
        operation_summary=_("Cancel upgrade operation"),
        responses={
            200: _message_response(_("Upgrade operation cancelled successfully")),
            404: _error_response_schema(_("Upgrade operation not found")),
            409: _error_response_schema(_("Operation cannot be cancelled")),
        },
    )
    def post(self, request, pk):
        """Cancel an upgrade operation if conditions are met."""
        try:
            operation = self.get_object()
        except Http404:
            return _error_response(
                _("Upgrade operation not found"), status.HTTP_404_NOT_FOUND
            )
        try:
            operation.cancel()
        except ValueError as e:
            return _error_response(str(e), status.HTTP_409_CONFLICT)
        except Exception:
            logger.exception("Failed to cancel upgrade operation %s", pk)
            return _error_response(
                _("Failed to cancel upgrade operation"),
                status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
        else:
            logger.info(
                f"Upgrade operation {pk} cancelled successfully by user {request.user}"
            )
            return Response(
                {"message": _("Upgrade operation cancelled successfully")},
                status=status.HTTP_200_OK,
            )


class BatchUpgradeRescheduleView(ProtectedAPIMixin, generics.GenericAPIView):
    queryset = BatchUpgradeOperation.objects.select_related(
        "build__category__organization"
    )
    serializer_class = BatchUpgradeRescheduleSerializer
    permission_classes = (
        IsOrganizationManager,
        UpgradeActionPermission,
    )
    lookup_field = "pk"
    organization_field = "build__category__organization"

    @swagger_auto_schema(
        operation_description=_("Reschedule or edit a scheduled mass upgrade"),
        operation_summary=_("Reschedule mass upgrade"),
        responses={
            200: _message_response(_("Mass upgrade rescheduled")),
            400: _error_response_schema(_("Invalid schedule or field")),
            404: _error_response_schema(_("Mass upgrade not found")),
            409: _error_response_schema(_("Mass upgrade is no longer scheduled")),
        },
    )
    def post(self, request, pk):
        serializer = self.get_serializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        if not serializer.validated_data:
            return _error_response(
                _("No editable fields were provided."),
                status.HTTP_400_BAD_REQUEST,
            )
        try:
            batch = self.get_object()
        except Http404:
            return _error_response(
                _("Mass upgrade not found"), status.HTTP_404_NOT_FOUND
            )
        try:
            batch.reschedule(**serializer.validated_data)
        except ValueError as e:
            return _error_response(str(e), status.HTTP_409_CONFLICT)
        except ValidationError as e:
            return _error_response(str(e.messages[0]), status.HTTP_400_BAD_REQUEST)
        except Exception:
            logger.exception("Failed to reschedule mass upgrade %s", pk)
            return _error_response(
                _("Failed to reschedule mass upgrade"),
                status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
        else:
            logger.info(
                f"Mass upgrade {pk} rescheduled successfully by user {request.user}"
            )
            return Response(
                {"message": _("Mass upgrade rescheduled successfully")},
                status=status.HTTP_200_OK,
            )


class BatchUpgradeCancelView(ProtectedAPIMixin, generics.GenericAPIView):
    queryset = BatchUpgradeOperation.objects.select_related(
        "build__category__organization"
    )
    serializer_class = serializers.Serializer
    permission_classes = (
        IsOrganizationManager,
        UpgradeActionPermission,
    )
    lookup_field = "pk"
    organization_field = "build__category__organization"

    @swagger_auto_schema(
        operation_description=_("Cancel a mass upgrade"),
        operation_summary=_("Cancel mass upgrade"),
        responses={
            200: _message_response(_("Mass upgrade cancelled")),
            404: _error_response_schema(_("Mass upgrade not found")),
            409: _error_response_schema(_("Mass upgrade cannot be cancelled")),
        },
    )
    def post(self, request, pk):
        try:
            batch = self.get_object()
        except Http404:
            return _error_response(
                _("Mass upgrade not found"), status.HTTP_404_NOT_FOUND
            )
        try:
            batch.cancel()
        except ValueError as e:
            return _error_response(str(e), status.HTTP_409_CONFLICT)
        except Exception:
            logger.exception("Failed to cancel mass upgrade %s", pk)
            return _error_response(
                _("Failed to cancel mass upgrade"),
                status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
        else:
            logger.info(
                f"Mass upgrade {pk} cancelled successfully by user {request.user}"
            )
            return Response(
                {"message": _("Mass upgrade cancelled successfully")},
                status=status.HTTP_200_OK,
            )


build_list = BuildListView.as_view()
build_detail = BuildDetailView.as_view()
api_batch_upgrade = BuildBatchUpgradeView.as_view()
category_list = CategoryListView.as_view()
category_detail = CategoryDetailView.as_view()
batch_upgrade_operation_list = BatchUpgradeOperationListView.as_view()
batch_upgrade_operation_detail = BatchUpgradeOperationDetailView.as_view()
batch_upgrade_operation_reschedule = BatchUpgradeRescheduleView.as_view()
batch_upgrade_operation_cancel = BatchUpgradeCancelView.as_view()
firmware_image_list = FirmwareImageListView.as_view()
firmware_image_detail = FirmwareImageDetailView.as_view()
firmware_image_download = FirmwareImageDownloadView.as_view()
upgrade_operation_list = UpgradeOperationListView.as_view()
upgrade_operation_detail = UpgradeOperationDetailView.as_view()
device_upgrade_operation_list = DeviceUpgradeOperationListView.as_view()
device_firmware_detail = DeviceFirmwareDetailView.as_view()
upgrade_operation_cancel = UpgradeOperationCancelView.as_view()
