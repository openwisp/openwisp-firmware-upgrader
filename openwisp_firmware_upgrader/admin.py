import json
import logging
from datetime import date, timedelta

import reversion
import swapper
from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin.actions import delete_selected
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import InvalidPage, Paginator
from django.core.serializers.json import DjangoJSONEncoder
from django.db import router, transaction
from django.forms.formsets import DELETION_FIELD_NAME
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.templatetags.static import static
from django.urls import path, resolve, reverse
from django.utils.formats import date_format, get_format, localize
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django.utils.timezone import get_current_timezone_name, localtime
from django.utils.translation import get_language
from django.utils.translation import gettext_lazy as _
from reversion.admin import VersionAdmin

from openwisp_controller.config.admin import DeactivatedDeviceReadOnlyMixin, DeviceAdmin
from openwisp_users.multitenancy import MultitenantAdminMixin, MultitenantOrgFilter
from openwisp_utils.admin import (
    BlockDeleteAllowCascadeMixin,
    ReadOnlyAdmin,
    TimeReadonlyAdminMixin,
)

from . import settings as app_settings
from .fields import NaiveSplitDateTimeField
from .filters import (
    BuildCategoryFilter,
    BuildCategoryOrganizationFilter,
    BuildFilter,
    CategoryFilter,
    CategoryOrganizationFilter,
    GroupFilter,
    LocationFilter,
)
from .permissions import upgrade_permissions
from .swapper import load_model
from .utils import get_upgrader_schema_for_device, reinterpret_in_timezone
from .widgets import (
    FirmwareSchemaWidget,
    MassUpgradeSelect2Widget,
    ScheduledDateTimeWidget,
)

logger = logging.getLogger(__name__)
BatchUpgradeOperation = load_model("BatchUpgradeOperation")
UpgradeOperation = load_model("UpgradeOperation")
DeviceFirmware = load_model("DeviceFirmware")
FirmwareImage = load_model("FirmwareImage")
Category = load_model("Category")
Build = load_model("Build")
Device = swapper.load_model("config", "Device")
DeviceConnection = swapper.load_model("connection", "DeviceConnection")
Organization = swapper.load_model("openwisp_users", "Organization")
Location = swapper.load_model("geo", "Location")
DeviceGroup = swapper.load_model("config", "DeviceGroup")


def scoped_group_and_location_querysets(user, organization_id):
    groups = DeviceGroup.objects.all()
    locations = Location.objects.all()
    if organization_id:
        groups = groups.filter(organization_id=organization_id)
        locations = locations.filter(organization_id=organization_id)
    if not user.is_superuser:
        managed = user.organizations_managed
        groups = groups.filter(organization_id__in=managed)
        locations = locations.filter(organization_id__in=managed)
    return groups, locations


IN_PROGRESS_DELETE_MESSAGE = _(
    "Some selected operations are still in progress and cannot be deleted. "
    "Remove them from the selection and try again."
)
IN_PROGRESS_STATUS = UpgradeOperation.CANCELLABLE_STATUS

_STATUS_CONFIG = {
    "unconfirmed": {"label": _("Unconfirmed"), "class": "ow-status-grey"},
    "in_progress": {"label": _("In Progress"), "class": "ow-status-warning"},
    "success": {"label": _("Success"), "class": "ow-status-success"},
    "incomplete": {"label": _("Incomplete"), "class": "ow-status-warning"},
    "failed": {"label": _("Failed"), "class": "ow-status-error"},
    "manually_confirmed": {
        "label": _("Manually Confirmed"),
        "class": "ow-status-success",
    },
    "invalid": {"label": _("Invalid"), "class": "ow-status-error"},
}

_BUILD_STATUS_CONFIG = {
    "analyzing": {"label": _("Analyzing"), "class": "ow-status-warning"},
    "success": {"label": _("Success"), "class": "ow-status-success"},
    "incomplete": {"label": _("Incomplete"), "class": "ow-status-warning"},
    "failed": {"label": _("Failed"), "class": "ow-status-error"},
    "invalid": {"label": _("Invalid"), "class": "ow-status-error"},
    "manually_confirmed": {
        "label": _("Manually Confirmed"),
        "class": "ow-status-success",
    },
}

_FAILURE_REASON_TEXT = {
    "unsupported_format": _(
        "Both fwtool and DTB scan were unable to extract metadata. "
        "Fill in the Device Metadata fields below manually."
    ),
    "out_of_memory": _("Decompression exceeded the configured size or ratio limit."),
    "invalid_file": _("This file was rejected as an invalid firmware image."),
    "timeout": _("Metadata extraction timed out. Re-upload the image to try again."),
}


def _status_badge(status, config):
    cfg = config.get(status, {"label": status, "class": "ow-status-grey"})
    return format_html(
        '<span class="ow-status-badge {}">{}</span>', cfg["class"], cfg["label"]
    )


def _extraction_status_badge(status):
    return _status_badge(status, _STATUS_CONFIG)


def _compatible_display_html(obj):
    if not obj.compatible:
        return "-"
    return mark_safe(
        "<br>".join(format_html("{}", item) for item in obj.compatible.splitlines())
    )


class BaseAdmin(MultitenantAdminMixin, TimeReadonlyAdminMixin, admin.ModelAdmin):
    save_on_top = True


class BaseVersionAdmin(MultitenantAdminMixin, TimeReadonlyAdminMixin, VersionAdmin):
    history_latest_first = True
    save_on_top = True


@admin.register(load_model("Category"))
class CategoryAdmin(BaseVersionAdmin):
    list_display = ["name", "organization", "created", "modified"]
    list_filter = [MultitenantOrgFilter]
    list_select_related = ["organization"]
    search_fields = ["name"]
    ordering = ["-name", "-created"]


class FirmwareImageInlineFormSet(forms.BaseInlineFormSet):
    def clean(self):
        super().clean()
        seen_types = set()
        for form in self.forms:
            if form.errors or form.cleaned_data.get(DELETION_FIELD_NAME):
                continue
            image_type = form.instance.type
            if not image_type:
                continue
            if image_type in seen_types:
                form.add_error(
                    "file", _("An image of this type already exists for this build.")
                )
            seen_types.add(image_type)


class FirmwareImageInline(admin.StackedInline):
    model = FirmwareImage
    formset = FirmwareImageInlineFormSet
    extra = 0
    show_change_link = True
    template = "admin/firmware_upgrader/firmwareimage_inline.html"
    fields = [
        "file",
        "extraction_status_display",
        "extraction_log_display",
        "board",
        "compatible_display",
        "target",
        "fw_version",
        "source",
    ]
    readonly_fields = [
        "board",
        "compatible_display",
        "target",
        "fw_version",
        "source",
        "extraction_status_display",
        "extraction_log_display",
    ]

    @admin.display(description=_("Extraction Status"))
    def extraction_status_display(self, obj):
        return _extraction_status_badge(obj.extraction_status)

    @admin.display(description=_("Extraction Log"))
    def extraction_log_display(self, obj):
        if not obj.extraction_log:
            return "-"
        return format_html(
            '<pre style="white-space: pre-wrap;">{}</pre>', obj.extraction_log
        )

    @admin.display(description=_("Compatible"))
    def compatible_display(self, obj):
        return _compatible_display_html(obj)

    class Media:
        extra = "" if getattr(settings, "DEBUG", False) else ".min"
        i18n_name = admin.widgets.SELECT2_TRANSLATIONS.get(get_language())
        i18n_file = (
            ("admin/js/vendor/select2/i18n/%s.js" % i18n_name,) if i18n_name else ()
        )
        js = (
            (
                "admin/js/vendor/jquery/jquery%s.js" % extra,
                "admin/js/vendor/select2/select2.full%s.js" % extra,
            )
            + i18n_file
            + ("admin/js/jquery.init.js", "firmware-upgrader/js/build.js")
        )

        css = {
            "screen": (
                "admin/css/vendor/select2/select2%s.css" % extra,
                "firmware-upgrader/css/extraction-status.css",
            ),
        }

    def has_change_permission(self, request, obj=None):
        if obj:
            return False
        return True


class FirmwareImageAdminForm(forms.ModelForm):
    def clean(self):
        cleaned_data = super().clean()
        image = self.instance
        if image._state.adding:
            return cleaned_data
        model = self._meta.model
        using = router.db_for_write(model)
        stale_message = _("The firmware image changed. Reload the form and try again.")
        try:
            Build.objects.using(using).select_for_update().get(pk=image.build_id)
            current = model.objects.using(using).select_for_update().get(pk=image.pk)
        except (Build.DoesNotExist, model.DoesNotExist):
            raise ValidationError(stale_message)
        if (
            current.extraction_status != image.extraction_status
            or current.extraction_claimed_at != image.extraction_claimed_at
            or current.file.name != image.file.name
        ):
            raise ValidationError(stale_message)
        self.instance = current
        return cleaned_data


@admin.register(FirmwareImage)
class FirmwareImageAdmin(BaseAdmin):
    form = FirmwareImageAdminForm
    change_form_template = "admin/firmware_upgrader/firmwareimage_change_form.html"
    list_display = [
        "__str__",
        "build",
        "extraction_status_display",
        "created",
        "modified",
    ]
    list_select_related = ["build", "build__category", "build__category__organization"]
    list_filter = [
        BuildCategoryOrganizationFilter,
        "extraction_status",
        BuildCategoryFilter,
    ]
    search_fields = ["board", "target", "file", "type"]
    ordering = ["-created"]
    multitenant_parent = "build__category"
    actions = ["re_extract_metadata"]
    readonly_fields = [
        "created",
        "modified",
        "extraction_status_display",
        "failure_reason_display",
        "extraction_log_display",
        "compatible_display",
        "source",
        "compat_version",
    ]
    fieldsets = [
        (
            None,
            {
                "fields": ["build", "file", "created", "modified"],
            },
        ),
        (
            _("Extraction Status"),
            {
                "fields": [
                    "extraction_status_display",
                    "failure_reason_display",
                    "extraction_log_display",
                ],
                "description": _(
                    "Metadata is extracted automatically on upload using fwtool "
                    "(primary) and DTB scan (fallback). "
                    "If both fail, fill in the Device Metadata fields below manually."
                ),
            },
        ),
        (
            _("Firmware Metadata"),
            {
                "classes": ["device-metadata"],
                "fields": [
                    "board",
                    "compatible_display",
                    "target",
                    "compat_version",
                    "fw_version",
                    "source",
                ],
            },
        ),
    ]

    class Media:
        css = {"all": ["firmware-upgrader/css/extraction-status.css"]}

    @transaction.atomic
    def delete_queryset(self, request, queryset):
        # Keep the selected images' file paths stable until they are deleted
        image_ids = list(
            self.model.objects.select_for_update()
            .filter(pk__in=queryset.values("pk"))
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        self.model.schedule_firmware_file_deletion(pk__in=image_ids)
        super().delete_queryset(request, self.model.objects.filter(pk__in=image_ids))

    def get_readonly_fields(self, request, obj=None):
        readonly = list(self.readonly_fields)
        if obj:
            readonly.append("build")
            status = obj.extraction_status
            if status in (
                FirmwareImage.STATUS_UNCONFIRMED,
                FirmwareImage.STATUS_IN_PROGRESS,
                FirmwareImage.STATUS_MANUALLY_CONFIRMED,
            ):
                readonly += [
                    "board",
                    "compatible",
                    "target",
                    "fw_version",
                ]
            elif status == FirmwareImage.STATUS_INCOMPLETE:
                if obj.source == "dtb":
                    # board/compatible came confidently from a DTB scan
                    readonly += ["board", "compatible"]
                # a fwtool-sourced incomplete image has an unconfirmed
                # board, so board/compatible stay editable for correction
            elif status == FirmwareImage.STATUS_SUCCESS:
                readonly += [
                    "board",
                    "compatible",
                    "target",
                    "fw_version",
                ]
        return readonly

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "build" and not request.user.is_superuser:
            kwargs["queryset"] = Build.objects.filter(
                category__organization__in=request.user.organizations_managed
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def get_fieldsets(self, request, obj=None):
        fieldsets = list(super().get_fieldsets(request, obj))
        has_failure_reason = obj and bool(obj.failure_reason)
        is_failed = obj and obj.extraction_status in (
            FirmwareImage.STATUS_FAILED,
            FirmwareImage.STATUS_INVALID,
        )
        is_incomplete_editable = (
            obj
            and obj.extraction_status == FirmwareImage.STATUS_INCOMPLETE
            and obj.source != "dtb"
        )
        result = []
        for title, opts in fieldsets:
            fields = list(opts["fields"])
            if not has_failure_reason:
                fields = [f for f in fields if f != "failure_reason_display"]
            if is_failed or is_incomplete_editable:
                fields = [
                    "compatible" if f == "compatible_display" else f for f in fields
                ]
            result.append((title, {**opts, "fields": fields}))
        return result

    @admin.display(description=_("Extraction Status"))
    def extraction_status_display(self, obj):
        return _extraction_status_badge(obj.extraction_status)

    @admin.display(description=_("Compatible"))
    def compatible_display(self, obj):
        return _compatible_display_html(obj)

    @admin.display(description=_("Failure Reason"))
    def failure_reason_display(self, obj):
        if not obj.failure_reason:
            return "-"
        return _FAILURE_REASON_TEXT.get(obj.failure_reason, obj.failure_reason)

    @admin.display(description=_("Extraction Log"))
    def extraction_log_display(self, obj):
        if not obj.extraction_log:
            return "-"
        return format_html(
            '<pre style="white-space: pre-wrap;">{}</pre>',
            obj.extraction_log,
        )

    def save_model(self, request, obj, form, change):
        should_confirm = False
        confirm_source = None
        if change:
            if obj.extraction_status in (
                FirmwareImage.STATUS_FAILED,
                FirmwareImage.STATUS_INVALID,
            ):
                metadata_fields = ["board", "compatible", "target", "fw_version"]
                should_confirm = any(f in form.changed_data for f in metadata_fields)
                confirm_source = "manual"
            elif obj.extraction_status == FirmwareImage.STATUS_INCOMPLETE:
                metadata_fields = ["target", "fw_version"]
                if obj.source != "dtb":
                    metadata_fields += ["board", "compatible"]
                should_confirm = any(
                    field in form.changed_data for field in metadata_fields
                )
        if should_confirm:
            try:
                obj.confirm_metadata(source=confirm_source)
            except ValidationError as e:
                self.message_user(
                    request,
                    " ".join(e.messages),
                    messages.WARNING,
                )
                super().save_model(request, obj, form, change)
            return
        super().save_model(request, obj, form, change)

    @admin.action(
        description=_("Re-extract metadata from selected images"),
        permissions=["change"],
    )
    def re_extract_metadata(self, request, queryset):
        blocked_pks = list(
            queryset.filter(upgradeoperation__status__in=IN_PROGRESS_STATUS)
            .values_list("pk", flat=True)
            .distinct()
        )
        if blocked_pks:
            self.message_user(
                request,
                _(
                    "%(count)d image(s) were skipped because they are currently "
                    "being flashed to one or more devices."
                )
                % {"count": len(blocked_pks)},
                messages.WARNING,
            )
            queryset = queryset.exclude(pk__in=blocked_pks)
        locked_pks = list(
            queryset.filter(
                extraction_status__in=FirmwareImage.LOCKED_STATUSES,
            ).values_list("pk", flat=True)
        )
        if locked_pks:
            self.message_user(
                request,
                _(
                    "%(count)d image(s) were skipped because their metadata is "
                    "already confirmed."
                )
                % {"count": len(locked_pks)},
                messages.WARNING,
            )
            queryset = queryset.exclude(pk__in=locked_pks)
        incomplete_pks = list(
            queryset.filter(
                extraction_status=FirmwareImage.STATUS_INCOMPLETE,
            ).values_list("pk", flat=True)
        )
        if incomplete_pks:
            self.message_user(
                request,
                _(
                    "%(count)d image(s) were skipped because re-extraction would "
                    "not recover the missing metadata, please enter it manually."
                )
                % {"count": len(incomplete_pks)},
                messages.WARNING,
            )
            queryset = queryset.exclude(pk__in=incomplete_pks)
        referenced_pks = list(
            DeviceFirmware.objects.filter(image__in=queryset)
            .values_list("image_id", flat=True)
            .distinct()
        )
        if referenced_pks:
            self.message_user(
                request,
                _(
                    "%(count)d image(s) were skipped because they are currently "
                    "assigned to one or more devices."
                )
                % {"count": len(referenced_pks)},
                messages.WARNING,
            )
            queryset = queryset.exclude(pk__in=referenced_pks)
        image_count = queryset.count()
        if not image_count:
            return
        FirmwareImage.reset_metadata_and_schedule_extraction(queryset)
        self.message_user(
            request,
            _("Metadata re-extraction scheduled for %(count)d image(s).")
            % {"count": image_count},
            messages.SUCCESS,
        )


class BatchUpgradeConfirmationForm(forms.ModelForm):
    upgrade_options = forms.JSONField(widget=FirmwareSchemaWidget(), required=False)
    build = forms.ModelChoiceField(
        widget=forms.HiddenInput(), required=False, queryset=Build.objects.all()
    )
    group = forms.ModelChoiceField(
        queryset=DeviceGroup.objects.none(),
        required=False,
        help_text=_("Limit the upgrade to devices belonging to this group"),
        widget=MassUpgradeSelect2Widget(placeholder=_("Select a group")),
    )
    location = forms.ModelChoiceField(
        queryset=Location.objects.none(),
        required=False,
        help_text=_("Limit the upgrade to devices at this location"),
        widget=MassUpgradeSelect2Widget(placeholder=_("Select a location")),
    )
    is_persistent = forms.BooleanField(
        initial=True,
        required=False,
        label=_(
            "Keep retrying offline devices in the background "
            "until they come online or the operation is cancelled"
        ),
    )
    scheduled_at = NaiveSplitDateTimeField(
        required=False,
        widget=ScheduledDateTimeWidget(),
        help_text=_(
            "Leave empty to execute immediately, or pick a future date and "
            "time to schedule this mass upgrade."
        ),
    )

    class Meta:
        model = BatchUpgradeOperation
        fields = (
            "build",
            "group",
            "location",
            "upgrade_options",
            "is_persistent",
            "scheduled_at",
        )

    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop("user")
        super().__init__(*args, **kwargs)
        build = self.initial.get("build")
        organization_id = build.category.organization_id if build else None
        device_group_qs, location_qs = scoped_group_and_location_querysets(
            self.user, organization_id
        )
        self.fields["group"].queryset = device_group_qs
        self.fields["location"].queryset = location_qs

    def clean(self):
        cleaned_data = super().clean()
        scheduled_at = cleaned_data.get("scheduled_at")
        if scheduled_at:
            tz_name = self.data.get("scheduled_at_tz") or get_current_timezone_name()
            try:
                cleaned_data["scheduled_at"] = reinterpret_in_timezone(
                    scheduled_at, tz_name
                )
            except ValidationError as error:
                self.add_error("scheduled_at", error)
        return cleaned_data

    class Media:
        # We don't need to include any select2 JS/CSS files as they are
        # included by the JSONSchemaWidget used for upgrade_options.
        js = [
            "admin/js/jquery.init.js",
            "firmware-upgrader/js/schedule-utils.js",
            "firmware-upgrader/js/upgrade-selected-confirmation.js",
            "firmware-upgrader/js/mass-upgrade-select2.js",
        ]
        css = {
            "all": [
                "admin/css/forms.css",
                "admin/css/widgets.css",
                "admin/css/autocomplete.css",
                "admin/css/ow-auto-filter.css",
                "firmware-upgrader/css/upgrade-selected-confirmation.css",
            ]
        }


class BatchRescheduleForm(forms.Form):
    scheduled_at = NaiveSplitDateTimeField(
        required=False,
        widget=ScheduledDateTimeWidget(),
    )
    group = forms.ModelChoiceField(
        queryset=DeviceGroup.objects.none(),
        required=False,
        widget=MassUpgradeSelect2Widget(
            attrs={"id": "batch-reschedule-group"},
            placeholder=_("All groups"),
        ),
    )
    location = forms.ModelChoiceField(
        queryset=Location.objects.none(),
        required=False,
        widget=MassUpgradeSelect2Widget(
            attrs={"id": "batch-reschedule-location"},
            placeholder=_("All locations"),
        ),
    )

    def __init__(self, *args, user, organization_id=None, **kwargs):
        super().__init__(*args, **kwargs)
        device_group_qs, location_qs = scoped_group_and_location_querysets(
            user, organization_id
        )
        self.fields["group"].queryset = device_group_qs
        self.fields["location"].queryset = location_qs

    class Media:
        extra = "" if getattr(settings, "DEBUG", False) else ".min"
        i18n_name = admin.widgets.SELECT2_TRANSLATIONS.get(get_language())
        i18n_file = (
            ("admin/js/vendor/select2/i18n/%s.js" % i18n_name,) if i18n_name else ()
        )
        js = (
            (
                "admin/js/vendor/jquery/jquery%s.js" % extra,
                "admin/js/vendor/select2/select2.full%s.js" % extra,
            )
            + i18n_file
            + (
                "admin/js/jquery.init.js",
                "firmware-upgrader/js/mass-upgrade-select2.js",
            )
        )
        css = {
            "screen": (
                "admin/css/vendor/select2/select2%s.css" % extra,
                "admin/css/autocomplete.css",
            )
        }


@admin.register(load_model("Build"))
class BuildAdmin(BaseAdmin):
    list_display = [
        "__str__",
        "organization",
        "category",
        "build_status_display",
        "created",
        "modified",
    ]
    list_filter = [CategoryOrganizationFilter, CategoryFilter]
    list_select_related = ["category", "category__organization"]
    search_fields = ["category__name", "version", "os"]
    ordering = ["-created", "-version"]
    inlines = [FirmwareImageInline]
    actions = ["upgrade_selected"]
    multitenant_parent = "category"
    autocomplete_fields = ["category"]
    readonly_fields = ["build_status_display", "created", "modified"]
    fieldsets = [
        (
            None,
            {
                "fields": [
                    "category",
                    "version",
                    "os",
                    "changelog",
                    "build_status_display",
                    "created",
                    "modified",
                ],
            },
        ),
    ]

    # Allows apps that extend this modules to use this template with less hacks
    change_form_template = "admin/firmware_upgrader/change_form.html"

    class Media:
        css = {"all": ["firmware-upgrader/css/extraction-status.css"]}

    def organization(self, obj):
        return obj.category.organization

    def get_fieldsets(self, request, obj=None):
        fieldsets = list(super().get_fieldsets(request, obj))
        if obj is not None:
            return fieldsets
        result = []
        for title, opts in fieldsets:
            fields = [f for f in opts["fields"] if f != "build_status_display"]
            result.append((title, {**opts, "fields": fields}))
        return result

    organization.short_description = _("organization")

    @admin.display(description=_("Extraction status"))
    def build_status_display(self, obj):
        return _status_badge(obj.status, _BUILD_STATUS_CONFIG)

    @admin.action(
        description=_("Mass-upgrade devices related to the selected build"),
        permissions=["batch_upgrade"],
    )
    def upgrade_selected(self, request, queryset):
        if not self.has_batch_upgrade_permission(request):
            raise PermissionDenied
        opts = self.model._meta
        app_label = opts.app_label
        # multiple concurrent batch upgrades are not supported
        # (it's not yet possible to select more builds and upgrade
        #  all of them at the same time)
        if queryset.count() > 1:
            self.message_user(
                request,
                _(
                    "Multiple mass upgrades requested but at the moment only "
                    "a single mass upgrade operation at time is supported."
                ),
                messages.ERROR,
            )
            # returning None will display the change list page again
            return None
        upgrade_all = request.POST.get("upgrade_all")
        upgrade_related = request.POST.get("upgrade_related")
        upgrade_options = request.POST.get("upgrade_options")
        group_id = request.POST.get("group")
        location_id = request.POST.get("location")
        is_persistent = request.POST.get("is_persistent")
        scheduled_at_date = request.POST.get("scheduled_at_0")
        scheduled_at_time = request.POST.get("scheduled_at_1")
        build = queryset.first()
        form = BatchUpgradeConfirmationForm(initial={"build": build}, user=request.user)
        # upgrade has been confirmed
        if upgrade_all or upgrade_related:
            form = BatchUpgradeConfirmationForm(
                data={
                    "upgrade_options": upgrade_options,
                    "build": build,
                    "group": group_id,
                    "location": location_id,
                    "is_persistent": is_persistent,
                    "scheduled_at_0": scheduled_at_date,
                    "scheduled_at_1": scheduled_at_time,
                    "scheduled_at_tz": request.POST.get("scheduled_at_tz"),
                },
                user=request.user,
            )
            form.full_clean()
            if not form.errors:
                upgrade_options = form.cleaned_data["upgrade_options"]
                group = form.cleaned_data.get("group")
                location = form.cleaned_data.get("location")
                scheduled_at = form.cleaned_data.get("scheduled_at")
                try:
                    batch = build.batch_upgrade(
                        firmwareless=upgrade_all,
                        upgrade_options=upgrade_options,
                        group=group,
                        location=location,
                        is_persistent=form.cleaned_data["is_persistent"],
                        scheduled_at=scheduled_at,
                        initiated_by=request.user,
                    )
                    if scheduled_at:
                        text = _(
                            "This mass upgrade has been scheduled. You can review "
                            "or edit the schedule on this page."
                        )
                    else:
                        text = _(
                            "You can track the progress of this mass upgrade "
                            "operation in this page."
                        )
                    self.message_user(request, mark_safe(text), messages.SUCCESS)
                    url = reverse(
                        f"admin:{app_label}_batchupgradeoperation_change",
                        args=[batch.pk],
                    )
                    return redirect(url)
                except ValidationError as e:
                    self.message_user(
                        request, str(e.messages[0] if e.messages else e), messages.ERROR
                    )
        dry_run_kwargs = {
            "build": build,
        }
        if form.is_bound:
            group = form.cleaned_data.get("group") if not form.errors else None
            location = form.cleaned_data.get("location") if not form.errors else None
            dry_run_kwargs["group"] = group
            dry_run_kwargs["location"] = location
        result = BatchUpgradeOperation.dry_run(
            **dry_run_kwargs,
        )
        related_device_fw = result["device_firmwares"]
        firmwareless_devices = result["devices"]
        title = _("Confirm mass upgrade operation")
        context = self.admin_site.each_context(request)
        upgrader_schema = BatchUpgradeOperation(build=build)._get_upgrader_schema(
            related_device_fw=related_device_fw,
            firmwareless_devices=firmwareless_devices,
        )
        context.update(
            {
                "title": title,
                "related_device_fw": related_device_fw,
                "related_count": len(related_device_fw),
                "firmwareless_devices": firmwareless_devices,
                "firmwareless_count": len(firmwareless_devices),
                "form": form,
                "firmware_upgrader_schema": json.dumps(
                    upgrader_schema, cls=DjangoJSONEncoder
                ),
                "upgrade_operation_path": reverse(
                    f"admin:{app_label}_upgradeoperation_change",
                    args=["00000000-0000-0000-0000-000000000000"],
                ),
                "build": build,
                "opts": opts,
                "action_checkbox_name": ACTION_CHECKBOX_NAME,
                "media": self.media + form.media,
                "schedule_min_delay": app_settings.SCHEDULE_MIN_DELAY,
                "schedule_max_horizon": app_settings.SCHEDULE_MAX_HORIZON,
                "server_timezone": settings.TIME_ZONE,
            }
        )
        request.current_app = self.admin_site.name
        return TemplateResponse(
            request,
            [
                "admin/%s/%s/upgrade_selected_confirmation.html"
                % (app_label, opts.model_name),
                "admin/%s/upgrade_selected_confirmation.html" % app_label,
                "admin/upgrade_selected_confirmation.html",
            ],
            context,
        )

    def change_view(self, request, object_id, extra_context=None, **kwargs):
        app_label = self.model._meta.app_label
        extra_context = extra_context or {}
        upgrade_url = f"{app_label}_build_changelist"
        extra_context["upgrade_url"] = (
            upgrade_url if self.has_batch_upgrade_permission(request) else None
        )
        extra_context["django_locale"] = get_language()
        return super().change_view(
            request, object_id, extra_context=extra_context, **kwargs
        )

    def has_batch_upgrade_permission(self, request):
        return request.user.has_perms(upgrade_permissions(batch=True))


class UpgradeOperationForm(forms.ModelForm):
    class Meta:
        fields = ["image", "status", "log", "modified"]
        labels = {"modified": _("last updated")}


class UpgradeOperationInline(admin.StackedInline):
    model = UpgradeOperation
    form = UpgradeOperationForm
    readonly_fields = UpgradeOperationForm.Meta.fields
    extra = 0

    def has_add_permission(self, request, obj):
        return False

    class Media:
        css = {"all": ["firmware-upgrader/css/upgrade-options.css"]}


class ReadonlyUpgradeOptionsMixin:

    class Media:
        css = {"all": ["firmware-upgrader/css/upgrade-options.css"]}

    @admin.display(description=_("Upgrade options"))
    def readonly_upgrade_options(self, obj):
        upgrader_schema = obj.upgrader_schema
        if not upgrader_schema:
            return _("Upgrade options are not supported for this upgrader.")
        options = []
        for key, value in upgrader_schema["properties"].items():
            option_used = "yes" if obj.upgrade_options.get(key, False) else "no"
            option_title = value["title"]
            icon_url = static(f"admin/img/icon-{option_used}.svg")
            options.append(
                format_html(
                    '<li><img src="{}" alt="{}">{}</li>',
                    icon_url,
                    _(option_used),
                    option_title,
                )
            )
        return format_html(
            '<ul class="readonly-upgrade-options">{}</ul>',
            mark_safe("".join(options)),
        )


class BaseUpgradeAdmin(ReadonlyUpgradeOptionsMixin, ReadOnlyAdmin, BaseAdmin):
    actions = ["delete_selected"]

    def get_actions(self, request, action_location=None):
        # skip ReadOnlyAdmin
        # for Django <= 6.0, which does not accept action_location
        kwargs = {"action_location": action_location} if action_location else {}
        return super(ReadOnlyAdmin, self).get_actions(request, **kwargs)

    def delete_model(self, request, obj):
        # skip ReadOnlyAdmin
        super(ReadOnlyAdmin, self).delete_model(request, obj)

    def has_delete_permission(self, request, obj=None):
        # allow deleting except if in-progress, in which case operation must
        # be cancelled first or wait until resolved (success/failed).
        if not super(ReadOnlyAdmin, self).has_delete_permission(request, obj):
            return False
        if obj and obj.status in IN_PROGRESS_STATUS:
            if BlockDeleteAllowCascadeMixin.is_admin_cascade_delete_request(
                self, request
            ):
                self._add_in_progress_upgrade_delete_error(request)
            return False
        return True

    def _add_in_progress_upgrade_delete_error(self, request):
        if getattr(request, "_in_progress_upgrade_delete_error", False):
            return
        self.message_user(
            request,
            _(
                "This deletion is blocked because one or more upgrade operations are "
                "in progress. Cancel them or wait for them to finish before "
                "continuing."
            ),
            messages.ERROR,
        )
        request._in_progress_upgrade_delete_error = True

    @admin.action(description=delete_selected.short_description, permissions=["delete"])
    def delete_selected(self, request, queryset):
        """Overrides default delete_selected action of from Django admin"""
        if queryset.filter(status__in=IN_PROGRESS_STATUS).exists():
            self.message_user(request, IN_PROGRESS_DELETE_MESSAGE, messages.ERROR)
            return None
        return delete_selected(self, request, queryset)


@admin.register(UpgradeOperation)
class UpgradeOperationAdmin(BaseUpgradeAdmin):
    form = UpgradeOperationForm
    list_display = [
        "device",
        "status",
        "image",
        "is_persistent",
        "retry_count_display",
        "modified",
    ]
    list_filter = ["status", "is_persistent"]
    search_fields = ["device__name"]
    readonly_fields = [
        "device",
        "image",
        "status",
        "log",
        "is_persistent",
        "retry_count",
        "next_retry_at",
        "modified",
    ]
    ordering = ["-modified"]
    fields = [
        "device",
        "image",
        "status",
        "is_persistent",
        "retry_count",
        "next_retry_at",
        "log",
        "readonly_upgrade_options",
        "modified",
    ]
    change_form_template = "admin/firmware_upgrader/upgrade_operation_change_form.html"

    def _should_display_batch(self, obj, fields):
        return (
            obj
            and hasattr(obj, "batch")
            and obj.batch is not None
            and "batch" not in fields
        )

    def get_readonly_fields(self, request, obj=None):
        # Since "readonly_upgrade_options" is dynamically added, we need to
        # override get_readonly_fields to include it.
        fields = super().get_readonly_fields(request, obj).copy()
        if "readonly_upgrade_options" not in fields:
            fields.append("readonly_upgrade_options")
        if self._should_display_batch(obj, fields):
            fields.append("batch")
        return fields

    def change_view(self, request, object_id, extra_context=None, **kwargs):
        extra_context = extra_context or {}
        extra_context["upgrade_operation_cancel_url"] = (
            reverse(
                "upgrader:api_upgradeoperation_cancel",
                args=["00000000-0000-0000-0000-000000000000"],
            )
            if app_settings.FIRMWARE_UPGRADER_API
            else ""
        )
        extra_context["django_locale"] = get_language()
        obj = self.get_object(request, object_id)
        extra_context["upgrade_operation_state"] = {
            "retry_count": obj.retry_count if obj else 0,
            "next_retry_at": obj.next_retry_at if obj else None,
        }
        # for custom breadcrumbs
        if obj and obj.batch_id:
            batch_opts = BatchUpgradeOperation._meta
            batch_admin_prefix = f"admin:{batch_opts.app_label}_{batch_opts.model_name}"
            extra_context["batch"] = obj.batch
            extra_context["batch_changelist_url"] = reverse(
                f"{batch_admin_prefix}_changelist"
            )
            extra_context["batch_change_url"] = reverse(
                f"{batch_admin_prefix}_change",
                args=[obj.batch_id],
            )
            batch_admin = self.admin_site._registry.get(BatchUpgradeOperation)
            extra_context["batch_has_view_permission"] = (
                batch_admin.has_view_permission(request) if batch_admin else False
            )
        return super().change_view(
            request, object_id, extra_context=extra_context, **kwargs
        )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("batch")

    def get_object(self, request, object_id, from_field=None):
        """Avoids duplicating queries in change_view custom logic"""
        cache_attr = f"_cached_object_{object_id}_{from_field}"
        if not hasattr(request, cache_attr):
            setattr(
                request, cache_attr, super().get_object(request, object_id, from_field)
            )
        return getattr(request, cache_attr)

    def get_fields(self, request, obj=None):
        fields = super().get_fields(request, obj).copy()
        if self._should_display_batch(obj, fields):
            fields.insert(1, "batch")
        if not obj or obj.is_persistent:
            return fields
        return [
            field for field in fields if field not in ("retry_count", "next_retry_at")
        ]

    @admin.display(description=_("retry count"), ordering="retry_count")
    def retry_count_display(self, obj):
        return obj.retry_count if obj.is_persistent else ""

    def has_add_permission(self, request):
        return False


@admin.register(BatchUpgradeOperation)
class BatchUpgradeOperationAdmin(BaseUpgradeAdmin):
    list_display = [
        "build",
        "organization",
        "group",
        "location",
        "status",
        "scheduled_at_display",
        "is_persistent",
        "created_display",
    ]
    list_filter = [
        BuildCategoryOrganizationFilter,
        "status",
        "is_persistent",
        "scheduled_at",
        BuildCategoryFilter,
        BuildFilter,
        GroupFilter,
        LocationFilter,
        "created",
    ]
    list_select_related = ["build__category__organization", "group", "location"]
    ordering = ["-created"]
    multitenant_parent = "build__category"
    fields = [
        "build",
        "group",
        "location",
        "is_persistent",
        "firmwareless",
        "status",
        "scheduled_at_display",
        "completed",
        "success_rate",
        "failed_rate",
        "aborted_rate",
        "cancelled_rate",
        "readonly_upgrade_options",
        "created_display",
        "modified_display",
    ]
    autocomplete_fields = ["build", "group", "location"]
    readonly_fields = [
        "is_persistent",
        "firmwareless",
        "scheduled_at_display",
        "completed",
        "success_rate",
        "failed_rate",
        "aborted_rate",
        "cancelled_rate",
        "readonly_upgrade_options",
        "created_display",
        "modified_display",
    ]
    change_form_template = (
        "admin/firmware_upgrader/batch_upgrade_operation_change_form.html"
    )
    change_list_template = (
        "admin/firmware_upgrader/batch_upgrade_operation_change_list.html"
    )
    device_upgrades_per_page = 20

    class Media:
        js = ["firmware-upgrader/js/schedule-utils.js"]

    def get_upgrade_operations(self, request, obj):
        qs = obj.upgradeoperation_set.select_related("device", "image")
        if request.user.is_superuser:
            return qs
        return qs.filter(device__organization_id__in=request.user.organizations_managed)

    def changelist_view(self, request, extra_context=None):
        extra_context = extra_context or {}
        extra_context["title"] = _("Mass upgrade operations")
        extra_context["batch_datetime_format"] = self._get_datetime_format()
        return super().changelist_view(request, extra_context)

    def _build_filter_specs(self, request, obj, current_status, current_org):
        """Return a list of filter spec objects for the change view.

        ``upgrades_qs`` is not strictly required here but could be passed if
        future filters need to inspect the queryset.  For now the filters are
        based on request parameters and the build's organization.
        """
        filter_specs = []
        # Status filter
        status_choices = []
        # build a base QueryDict with all current GET params
        params = request.GET.copy()
        params.pop("page", None)

        # generic choice builder used by both status and organization filters
        def _make_choice(current_value, display, param_name, value):
            # start with a fresh copy so we don't mutate params
            q = params.copy()
            # always remove existing key for this filter
            q.pop(param_name, None)
            if value:
                q[param_name] = value
            qs = q.urlencode()
            query_string = f"?{qs}#upgrade-operations"
            return {
                "display": display,
                "selected": current_value == value,
                "query_string": query_string,
            }

        for status_value, display_name in (
            ("", _("All")),
        ) + UpgradeOperation.STATUS_CHOICES:
            status_choices.append(
                _make_choice(current_status, display_name, "status", status_value)
            )

        class StatusFilter:
            title = _("status")
            choices = status_choices

        filter_specs.append(StatusFilter())
        # Organization filter (only for shared builds)
        if obj.build.category.organization is None:
            org_choices = []
            # "All" choice is selected when there is no current_org value
            org_choices.append(_make_choice(current_org, _("All"), "organization", ""))
            org_qs = Organization.objects
            if not request.user.is_superuser:
                org_qs = org_qs.filter(id__in=request.user.organizations_managed)
            for org in org_qs.order_by("name"):
                org_choices.append(
                    _make_choice(current_org, org.name, "organization", str(org.id))
                )

            class OrganizationFilter:
                title = _("organization")
                choices = org_choices

            filter_specs.append(OrganizationFilter())
        return filter_specs

    def _paginate_operations(self, upgrades_qs, page_param, per_page=None):
        """Paginate ``upgrades_qs`` returning (page_obj, paginator, object_list)."""
        per_page = per_page or self.device_upgrades_per_page
        paginator = Paginator(upgrades_qs.order_by("id"), per_page)
        page_number = page_param or 1
        try:
            page_obj = paginator.page(page_number)
        except InvalidPage:
            page_obj = paginator.page(1)
        return page_obj, paginator, page_obj.object_list

    def get_urls(self):
        opts = self.model._meta
        prefix = f"{opts.app_label}_{opts.model_name}"
        custom = [
            path(
                "<path:object_id>/reschedule/",
                self.admin_site.admin_view(self.reschedule_view),
                name=f"{prefix}_reschedule",
            ),
            path(
                "<path:object_id>/cancel/",
                self.admin_site.admin_view(self.cancel_view),
                name=f"{prefix}_cancel",
            ),
        ]
        return custom + super().get_urls()

    def _get_batch_for_action(self, request, object_id):
        if request.method != "POST":
            raise Http404
        if not request.user.has_perm(
            f"{self.model._meta.app_label}.change_batchupgradeoperation"
        ):
            raise PermissionDenied
        return get_object_or_404(self.get_queryset(request), pk=object_id)

    def reschedule_view(self, request, object_id):
        batch = self._get_batch_for_action(request, object_id)
        try:
            data = json.loads(request.body or "{}")
        except json.JSONDecodeError:
            return JsonResponse({"error": _("Invalid request body.")}, status=400)
        for field_name in ("is_persistent", "upgrade_all"):
            if field_name in data and not isinstance(data[field_name], bool):
                return JsonResponse(
                    {
                        "error": _("%(field)s must be a boolean.")
                        % {"field": field_name}
                    },
                    status=400,
                )
        tz_name = data.get("scheduled_at_tz") or get_current_timezone_name()
        field = NaiveSplitDateTimeField(required=False)
        fields = {}
        try:
            if "scheduled_at_0" in data or "scheduled_at_1" in data:
                parsed = field.clean(
                    [data.get("scheduled_at_0"), data.get("scheduled_at_1")]
                )
                fields["scheduled_at"] = (
                    reinterpret_in_timezone(parsed, tz_name) if parsed else None
                )
        except ValidationError as error:
            return JsonResponse({"error": error.messages[0]}, status=400)
        groups, locations = scoped_group_and_location_querysets(
            request.user, batch.build.category.organization_id
        )
        try:
            if "group" in data:
                fields["group"] = (
                    groups.get(pk=data["group"]) if data.get("group") else None
                )
            if "location" in data:
                fields["location"] = (
                    locations.get(pk=data["location"]) if data.get("location") else None
                )
        except (DeviceGroup.DoesNotExist, Location.DoesNotExist, ValidationError):
            return JsonResponse(
                {"error": _("The selected group or location is not valid.")}, status=400
            )
        if "is_persistent" in data:
            fields["is_persistent"] = data["is_persistent"]
        if "upgrade_all" in data:
            fields["firmwareless"] = data["upgrade_all"]
        try:
            batch.reschedule(**fields)
        except ValueError as error:
            return JsonResponse({"error": str(error)}, status=409)
        except ValidationError as error:
            return JsonResponse({"error": error.messages[0]}, status=400)
        return JsonResponse({"message": _("Mass upgrade rescheduled")})

    def cancel_view(self, request, object_id):
        batch = self._get_batch_for_action(request, object_id)
        try:
            batch.cancel()
        except ValueError as error:
            return JsonResponse({"error": str(error)}, status=409)
        return JsonResponse({"message": _("Mass upgrade cancelled")})

    def _get_batch_action_context(self, request, obj):
        opts = self.model._meta
        can_change = request.user.has_perm(f"{opts.app_label}.change_{opts.model_name}")
        show_actions = can_change and obj.status in ("scheduled", "in-progress")
        context = {"show_batch_actions": show_actions}
        if not show_actions:
            return context
        prefix = f"admin:{opts.app_label}_{opts.model_name}"
        context["batch_reschedule_url"] = reverse(f"{prefix}_reschedule", args=[obj.pk])
        context["batch_cancel_url"] = reverse(f"{prefix}_cancel", args=[obj.pk])
        if obj.status == "scheduled":
            context["reschedule_form"] = BatchRescheduleForm(
                user=request.user,
                organization_id=obj.build.category.organization_id,
                initial={
                    "scheduled_at": obj.scheduled_at,
                    "group": obj.group_id,
                    "location": obj.location_id,
                },
            )
        return context

    def change_view(self, request, object_id, form_url="", extra_context=None):
        extra_context = extra_context or {}
        extra_context["django_locale"] = get_language()
        extra_context["batch_datetime_format"] = self._get_datetime_format()
        obj = self.get_object(request, object_id)
        if obj:
            upgrades_qs = self.get_upgrade_operations(request, obj)
            search_query = request.GET.get("q", "")
            if search_query:
                upgrades_qs = upgrades_qs.filter(device__name__icontains=search_query)
            # Get current filter values
            current_status = request.GET.get("status", "")
            current_org = request.GET.get("organization", "")
            # apply filters to queryset
            if current_status:
                upgrades_qs = upgrades_qs.filter(status=current_status)
            if current_org:
                upgrades_qs = upgrades_qs.filter(device__organization_id=current_org)
            show_next_retry = obj.is_persistent
            # build filter specs and paginate results
            filter_specs = self._build_filter_specs(
                request, obj, current_status, current_org
            )
            page_obj, paginator, upgrade_operations = self._paginate_operations(
                upgrades_qs, request.GET.get("page", 1)
            )
            upgrade_operation_app_label = UpgradeOperation._meta.app_label
            extra_context.update(
                {
                    "upgrade_operations": upgrade_operations,
                    "page_obj": page_obj,
                    "paginator": paginator,
                    "filter_specs": filter_specs,
                    "has_active_filters": any(
                        request.GET.get(param) for param in ["status", "organization"]
                    ),
                    "upgrade_operation_app_label": upgrade_operation_app_label,
                    "is_persistent": obj.is_persistent,
                    "show_next_retry": show_next_retry,
                    "batch": obj,
                    "server_timezone": settings.TIME_ZONE,
                }
            )
            extra_context.update(self._get_batch_action_context(request, obj))
        return super().change_view(request, object_id, extra_context=extra_context)

    def get_fields(self, request, obj=None):
        fields = super().get_fields(request, obj)
        if not obj:
            return fields
        empty = {
            name for name in ("group", "location") if not getattr(obj, f"{name}_id")
        }
        return [field for field in fields if field not in empty]

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        return fields + self.__class__.readonly_fields

    def organization(self, obj):
        return obj.build.category.organization

    organization.short_description = _("organization")

    def completed(self, obj):
        return obj.progress_report

    def success_rate(self, obj):
        return self.__get_rate(obj.success_rate)

    def failed_rate(self, obj):
        return self.__get_rate(obj.failed_rate)

    def aborted_rate(self, obj):
        return self.__get_rate(obj.aborted_rate)

    def cancelled_rate(self, obj):
        return self.__get_rate(obj.cancelled_rate)

    def scheduled_at_display(self, obj):
        if not obj.scheduled_at:
            return _("N/A")
        return self.__get_browser_datetime(obj.scheduled_at, show_timezone=True)

    @admin.display(description=_("created"), ordering="created")
    def created_display(self, obj):
        return self.__get_browser_datetime(obj.created)

    @admin.display(description=_("modified"), ordering="modified")
    def modified_display(self, obj):
        return self.__get_browser_datetime(obj.modified)

    def __get_browser_datetime(self, value, show_timezone=False):
        local = localtime(value)
        if show_timezone:
            return format_html(
                '<time class="ow-browser-datetime" datetime="{}" data-show-timezone>'
                "{} ({})</time>",
                value.isoformat(),
                localize(local),
                local.tzinfo,
            )
        return format_html(
            '<time class="ow-browser-datetime" datetime="{}">{}</time>',
            value.isoformat(),
            localize(local),
        )

    def __get_rate(self, value):
        if value:
            return f"{value}%"
        return _("N/A")

    @staticmethod
    def _get_datetime_format():
        # Controller's batch commands use Django's DATETIME_FORMAT. Pass its
        # pattern and translated names to the browser so mass upgrades can
        # match it while still showing the operator's local clock time.
        return {
            "pattern": get_format("DATETIME_FORMAT"),
            "months": {
                token: [
                    date_format(date(2000, month, 1), token) for month in range(1, 13)
                ]
                for token in "bEFMN"
            },
            "weekdays": {
                token: [date_format(date(2000, 1, day), token) for day in range(2, 9)]
                for token in "Dl"
            },
            "am": _("a.m."),
            "pm": _("p.m."),
            "AM": _("AM"),
            "PM": _("PM"),
            "midnight": _("midnight"),
            "noon": _("noon"),
        }

    completed.short_description = _("completed")
    success_rate.short_description = _("success rate")
    failed_rate.short_description = _("failure rate")
    aborted_rate.short_description = _("abortion rate")
    cancelled_rate.short_description = _("cancellation rate")
    scheduled_at_display.short_description = _("scheduled at")


class DeviceFirmwareForm(forms.ModelForm):
    upgrade_options = forms.JSONField(widget=FirmwareSchemaWidget, required=False)

    class Meta:
        model = DeviceFirmware
        fields = "__all__"

    class Media:
        js = ["admin/js/jquery.init.js", "firmware-upgrader/js/device-firmware.js"]
        css = {"all": ["firmware-upgrader/css/device-firmware.css"]}

    def __init__(self, device, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["image"].queryset = DeviceFirmware.get_image_queryset_for_device(
            device, device_firmware=self.instance
        )

    def _has_credentials_in_form(self):
        if not self.data:
            return False
        try:
            total = int(self.data.get("deviceconnection_set-TOTAL_FORMS", 0))
        except (TypeError, ValueError):
            return False
        for i in range(total):
            prefix = f"deviceconnection_set-{i}"
            has_cred = self.data.get(f"{prefix}-credentials")
            is_deleted = self.data.get(f"{prefix}-DELETE")
            if has_cred and not is_deleted:
                return True
        return False

    def full_clean(self):
        if self._has_credentials_in_form():
            self.instance._skip_connection_check = True
        super().full_clean()
        if not self.is_bound:
            return
        if self.errors:
            return
        cleaned_data = getattr(self, "cleaned_data", {})
        device = cleaned_data.get("device")
        image = cleaned_data.get("image")
        upgrade_options = cleaned_data.get("upgrade_options")
        if not image:
            self.add_error("image", _("This field is required."))
            return
        if not device:
            return
        upgrade_op = UpgradeOperation(
            device=device,
            image=image,
            upgrade_options=upgrade_options,
        )
        try:
            upgrade_op.full_clean()
        except ValidationError as error:
            self.add_error(None, error)

    def save(self, commit=True):
        """
        Adapted from ModelForm.save()
        Passes "upgrade_options to DeviceFirmware.save()
        """
        if commit:
            # If committing, save the instance and the m2m data immediately.
            self.instance.save(upgrade_options=self.cleaned_data["upgrade_options"])
        return self.instance


class DeviceFormSet(forms.BaseInlineFormSet):
    def get_form_kwargs(self, index):
        kwargs = super().get_form_kwargs(index)
        kwargs["device"] = self.instance
        return kwargs


class DeviceUpgradeOperationFormSet(DeviceFormSet):
    """Disable inline deletion of in-progress operations server-side."""

    def add_fields(self, form, index):
        super().add_fields(form, index)
        if (
            form.instance.pk
            and form.instance.status in IN_PROGRESS_STATUS
            and DELETION_FIELD_NAME in form.fields
        ):
            form.fields[DELETION_FIELD_NAME].disabled = True


class DeviceFirmwareInline(
    MultitenantAdminMixin, DeactivatedDeviceReadOnlyMixin, admin.StackedInline
):
    model = DeviceFirmware
    formset = DeviceFormSet
    form = DeviceFirmwareForm
    fields = [
        "image",
        "upgrade_options",
        "installed",
        "modified",
    ]
    readonly_fields = [
        "installed",
        "modified",
    ]
    verbose_name = _("Firmware")
    verbose_name_plural = verbose_name
    extra = 0
    multitenant_shared_relations = ["device"]
    template = "admin/firmware_upgrader/device_firmware_inline.html"
    # hack for openwisp-monitoring integartion
    # TODO: remove when this issue solved:
    # https://github.com/theatlantic/django-nested-admin/issues/128#issuecomment-665833142
    sortable_options = {"disabled": True}

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("image")

    class Media:
        js = [
            "connection/js/lib/reconnecting-websocket.min.js",
            "firmware-upgrader/js/upgrade-utils.js",
            "firmware-upgrader/js/upgrade-progress.js",
        ]
        css = {
            "all": [
                "firmware-upgrader/css/upgrade-progress.css",
            ]
        }

    def _get_conditional_queryset(self, request, obj, select_related=False):
        return bool(obj)

    def _can_upgrade(self, request, obj):
        """Check whether the user can start an upgrade from the firmware inline.

        Adding or changing the firmware can start an upgrade, so both
        actions use the same permission check.
        """
        # Changing DeviceFirmware can start an upgrade. We use the permission
        # to add UpgradeOperation objects to decide who can launch upgrades.
        # DeviceFirmware change permission alone must not allow users to bypass it.
        return (
            super().has_add_permission(request, obj)
            and super().has_change_permission(request, obj)
            and request.user.has_perms(upgrade_permissions())
        )

    def has_add_permission(self, request, obj=None):
        return self._can_upgrade(request, obj)

    def has_change_permission(self, request, obj=None):
        return self._can_upgrade(request, obj)

    def get_formset(self, request, obj=None, **kwargs):
        formset = super().get_formset(request, obj=obj, **kwargs)
        if app_settings.FIRMWARE_UPGRADER_API:
            formset.upgrade_operation_cancel_url = reverse(
                "upgrader:api_upgradeoperation_cancel",
                args=["00000000-0000-0000-0000-000000000000"],
            )
        else:
            formset.upgrade_operation_cancel_url = ""
        if obj:
            try:
                schema = get_upgrader_schema_for_device(obj)
                formset.extra_context = json.dumps(schema, cls=DjangoJSONEncoder)
            except DeviceConnection.DoesNotExist:
                # We cannot retrieve the schema for upgrade options because this
                # device does not have any related DeviceConnection object.
                pass
        return formset


class DeviceUpgradeOperationForm(UpgradeOperationForm):
    class Meta(UpgradeOperationForm.Meta):
        pass

    def __init__(self, device, *args, **kwargs):
        self.device = device
        super().__init__(*args, **kwargs)


class DeviceUpgradeOperationInline(ReadonlyUpgradeOptionsMixin, UpgradeOperationInline):
    verbose_name = _("Recent Firmware Upgrades")
    verbose_name_plural = verbose_name
    formset = DeviceUpgradeOperationFormSet
    form = DeviceUpgradeOperationForm
    # hack for openwisp-monitoring integration
    # TODO: remove when this issue solved:
    # https://github.com/theatlantic/django-nested-admin/issues/128#issuecomment-665833142
    sortable_options = {"disabled": True}
    fields = [
        "device",
        "image",
        "status",
        "log",
        "readonly_upgrade_options",
        "modified",
    ]
    readonly_fields = fields

    class Media:
        js = [
            "connection/js/lib/reconnecting-websocket.min.js",
            "firmware-upgrader/js/upgrade-utils.js",
            "firmware-upgrader/js/upgrade-progress.js",
        ]
        css = {
            "all": [
                "firmware-upgrader/css/upgrade-progress.css",
                "firmware-upgrader/css/upgrade-options.css",
            ]
        }

    def get_queryset(self, request, select_related=True):
        """
        Return recent upgrade operations for this device
        (created within the last 7 days)
        """
        qs = super().get_queryset(request)
        resolved = resolve(request.path_info)
        if "object_id" in resolved.kwargs:
            seven_days = localtime() - timedelta(days=7)
            qs = qs.filter(
                device_id=resolved.kwargs["object_id"], created__gte=seven_days
            ).order_by("-created")
        if select_related:
            qs = qs.select_related("device__organization")
        return qs

    def _get_conditional_queryset(self, request, obj, select_related=False):
        if obj:
            return self.get_queryset(request, select_related=False).exists()
        return False


# DeviceAdmin.get_inlines = device_admin_get_inlines
DeviceAdmin.conditional_inlines += [DeviceFirmwareInline, DeviceUpgradeOperationInline]

reversion.register(model=DeviceFirmware, follow=["device"])
reversion.register(model=UpgradeOperation)
DeviceAdmin.add_reversion_following(follow=["devicefirmware", "upgradeoperation_set"])
