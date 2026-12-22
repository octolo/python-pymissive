"""Pending campaign targets, one row per (campaign step, object).

A selection row is the checkbox: "this object must receive the campaign on
this channel". The missive is built later, one row at a time, by
:func:`django_pymissive.services.drafts.materialize_missive`.

For 1500 targets on one channel, preparing drafts up front writes 1500
``Missive``, as many ``MissiveRecipient``, 1500 ``MissiveRelatedObject``,
plus whatever rendering the project does. ``CampaignTarget`` replaces that
prepare step with one ``bulk_create``. After the send the row stays, so the
history of who was selected remains; the checkbox only reads rows that
still have no missive and are not abandoned, which is what lets the same
target be checked again.
"""

from __future__ import annotations

from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models.deletion import ProtectedError
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from pymissive.config import normalize_missive_type

from ..fields import JSONField
from ..managers.campaign_target import CampaignTargetManager
from ..managers.related_object import object_id_value
from ..utils import validate_import_paths
from .choices import PENDING_STATUSES, MissiveRecipientType, MissiveStatus, pending_missive_q


def _target_slot(row):
    """Identity of the live checkbox."""
    return (row.campaign_id, row.content_type_id, row.object_id, row.campaign_step_id)


def _partition_deleted_targets(rows, drafts, taken):
    released, dropped = [], []
    for row in rows:
        key = _target_slot(row)
        if row.missive_id in drafts and key not in taken:
            taken.add(key)
            released.append(row)
        else:
            dropped.append(row)
    return released, dropped


def _deleted_draft_ids(rows, using):
    from .missive import Missive

    return set(
        Missive._base_manager.using(using)
        .filter(pk__in={row.missive_id for row in rows}, status=MissiveStatus.DRAFT)
        .values_list("pk", flat=True)
    )


def _active_target_slots(rows, using):
    active = (
        CampaignTarget._base_manager.using(using)
        .filter(
            CampaignTarget.active_q(),
            campaign_id__in={row.campaign_id for row in rows},
            content_type_id__in={row.content_type_id for row in rows},
            object_id__in={row.object_id for row in rows},
            campaign_step_id__in={row.campaign_step_id for row in rows},
        )
        .values_list("campaign_id", "content_type_id", "object_id", "campaign_step_id")
    )
    return set(active)


def _apply_target_deletion(collector, field, rows, using, on_delete) -> None:
    if rows:
        on_delete(collector, field, rows, using)


def release_or_delete_target(collector, field, sub_objs, using):
    """``on_delete`` of :attr:`CampaignTarget.missive`.

    A deleted draft gives the checkbox back: its row loses the missive and
    is selected again, unless another live row already holds that slot. A
    deleted missive that left draft takes its row along, so a target that
    was sent is never queued again in silence.
    """
    rows = list(sub_objs)
    if not rows:
        return
    drafts = _deleted_draft_ids(rows, using)
    taken = _active_target_slots(rows, using)
    released, dropped = _partition_deleted_targets(rows, drafts, taken)
    _apply_target_deletion(collector, field, released, using, models.SET_NULL)
    _apply_target_deletion(collector, field, dropped, using, models.CASCADE)


class CampaignTarget(models.Model):
    """One object retained for one campaign step.

    The step determines the channel (``email``, ``sms``, ``letter``, …).
    The business object is a generic link (``content_type`` + ``object_id``),
    so every project shares this table instead of subclassing it.

    The unique constraint covers only rows whose missive is still null.
    Once a send attaches a missive, a later selection can insert a new row
    for the same object and channel.

    Optional :class:`CampaignRecipientTarget` rows are the checked contacts.
    With none, every contact of the channel is used. :attr:`targets` is
    that choice as a plain list, so another project can match its own
    emails or phones against it.
    """

    campaign = models.ForeignKey(
        "django_pymissive.MissiveCampaign",
        on_delete=models.CASCADE,
        related_name="to_campaigntarget",
        verbose_name=_("Campaign"),
    )
    campaign_step = models.ForeignKey(
        "django_pymissive.CampaignStep",
        on_delete=models.CASCADE,
        related_name="to_campaigntarget",
        verbose_name=_("Campaign step"),
        help_text=_("Step this target is selected on."),
    )
    content_type = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
        verbose_name=_("Content type"),
    )
    object_id = models.CharField(
        max_length=255,
        verbose_name=_("Object ID"),
        help_text=_("Primary key of the target (integer or UUID, stored as text)."),
    )
    target = GenericForeignKey("content_type", "object_id")
    object_str = models.CharField(
        max_length=500,
        blank=True,
        default="",
        editable=False,
        verbose_name=_("Object"),
        help_text=_("String form of the target, kept if the object is later deleted."),
    )
    # Denormalized pointer at the current missive. The full resend history
    # stays on MissiveRelatedObject; this column is what the checkbox and
    # the worker read without walking that generic link.
    missive = models.ForeignKey(
        "django_pymissive.Missive",
        on_delete=release_or_delete_target,
        null=True,
        blank=True,
        related_name="to_campaigntarget",
        verbose_name=_("Missive"),
    )
    build_target_processors = JSONField(
        default=list,
        blank=True,
        verbose_name=_("Build target processors"),
        help_text=_(
            "Processors that build this target's missive before it is sent. "
            "When non-empty, REPLACES the run, the campaign, and "
            "PYMISSIVE_DEFAULT_BUILD_TARGET_PROCESSORS. Each entry may be a dotted "
            "path, a [path, kwargs] pair, or a "
            '{"processor": path, "kwargs": {...}} dict. '
            "The first processor that returns a missive is used."
        ),
    )
    abandoned_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        verbose_name=_("Abandoned at"),
        help_text=_(
            "Set when the target is given up without a missive. The row leaves the selection and stays as a trace."
        ),
    )
    abandon_reason = models.TextField(
        blank=True,
        default="",
        editable=False,
        verbose_name=_("Abandon reason"),
    )
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    objects = CampaignTargetManager()

    class Meta:
        verbose_name = _("Campaign target")
        verbose_name_plural = _("Campaign targets")
        ordering = ["created_at", "id"]
        indexes = [
            models.Index(fields=["campaign", "campaign_step"], name="campaigntarget_camp_step"),
            models.Index(fields=["content_type", "object_id"], name="campaigntarget_ct_oid"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["campaign", "content_type", "object_id", "campaign_step"],
                condition=models.Q(missive__isnull=True, abandoned_at__isnull=True),
                name="uniq_campaigntarget_pending_step",
            ),
        ]

    @property
    def missive_type(self) -> str:
        return self.campaign_step.missive_type

    def __str__(self):
        label = self.object_str or self.object_id or "?"
        return f"{label} — {self.missive_type}"

    def clean(self):
        super().clean()
        validate_import_paths(self, "build_target_processors")
        if not self.campaign_step_id:
            return
        step = self.campaign_step
        if self.campaign_id and step.campaign_id != self.campaign_id:
            raise ValidationError({"campaign_step": _("The step must belong to this campaign.")})

    def _normalize_object_id(self) -> None:
        model = self.content_type.model_class()
        self.object_id = object_id_value(
            self.object_id,
            pk_field=model._meta.pk if model is not None else None,
        )

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        if self.object_id not in (None, "") and (update_fields is None or "object_id" in update_fields):
            self._normalize_object_id()
        if not self.object_str and (update_fields is None or "object_str" in update_fields):
            label = _label_from_target(self)
            if label:
                self.object_str = label
                if update_fields is not None and "object_str" not in update_fields:
                    kwargs["update_fields"] = [*update_fields, "object_str"]
        super().save(*args, **kwargs)

    @classmethod
    def active_q(cls):
        """Rows that still drive the checkbox: no missive attached yet, not abandoned."""
        return models.Q(missive__isnull=True, abandoned_at__isnull=True)

    @classmethod
    def editable_recipients_q(cls):
        """Rows whose stored contacts may still be changed.

        Live checkboxes, and rows whose missive is still a draft. A missive
        that left draft keeps the contacts it was sent with.
        """
        return models.Q(abandoned_at__isnull=True) & (
            models.Q(missive__isnull=True) | pending_missive_q("missive")
        )

    def abandon(self, reason: str = "") -> bool:
        """Give this row up and keep it as a trace. False when it was no longer active."""
        now = timezone.now()
        updated = (
            type(self)
            ._base_manager.filter(pk=self.pk)
            .filter(self.active_q())
            .update(abandoned_at=now, abandon_reason=reason, updated_at=now)
        )
        if updated:
            self.abandoned_at = now
            self.abandon_reason = reason
        return bool(updated)

    @property
    def can_remove(self) -> bool:
        """True while this row has no missive, or that missive is still a draft."""
        missive = self.missive
        if missive is None:
            return True
        return not missive.status or missive.status in PENDING_STATUSES

    def delete(self, using=None, keep_parents=False):
        if not self.can_remove:
            missive = self.missive
            protected: set[models.Model] = {self} if missive is None else {missive}
            raise ProtectedError(
                str(_("Cannot delete a campaign target whose missive has left the draft state.")),
                protected,
            )
        return super().delete(using=using, keep_parents=keep_parents)

    def attach_missive(self, missive) -> None:
        """Point this row at *missive* so its status is readable in one join."""
        if self.missive_id == getattr(missive, "pk", None):
            return
        self.missive = missive
        self.save(update_fields=["missive", "updated_at"])

    def is_active(self) -> bool:
        """True while this row is the live checkbox (no missive yet, not abandoned)."""
        return not self.missive_id and not self.abandoned_at

    def recipients_editable(self) -> bool:
        """True while stored contacts may still be replaced or cleared."""
        if self.abandoned_at:
            return False
        if not self.missive_id:
            return True
        missive = self.missive
        if missive is None:
            return True
        return not missive.status or missive.status in PENDING_STATUSES

    def get_browser_preview_path(self) -> str:
        """Preview URL, the same one a missive exposes once this row has one.

        Before that, the path is this row's own preview. Its pk is sequential,
        so that page is staff-only (see ``PreviewView``). Returns ``""`` when
        the row is not saved yet.
        """
        missive = self.missive
        if missive is not None:
            return missive.get_browser_preview_path()
        if not self.pk:
            return ""
        return reverse("django_pymissive:preview_target", args=[self.pk])

    @property
    def targets(self) -> list:
        """Contacts this row will use, as a list.

        No sub-target: the contacts of the channel on the linked object.
        All of them when full targets is on, so four emails stay checked
        until one is left out of a sub-target list. A sub-target replaces
        its recipient type; the other types are appended.
        """
        from ..processors.build_target import contacts_of_target

        return contacts_of_target(self)

    def add_recipient(self, recipients, recipient_type=None) -> list:
        """Append chosen contacts to one recipient role.

        *recipients* is a contact or a list of them. A contact is the channel
        value itself (an email, a phone, an address) or a dict with ``name``
        and ``email``, ``phone``, ``address``, ``notification_id``. The same
        contact is not stored twice. Returns the role's list.
        """
        from ..processors.build_target import contact_identity

        if self.pk is None:
            raise ValueError("Save the campaign target before adding recipients.")
        if recipient_type is None:
            recipient_type = MissiveRecipientType.RECIPIENT
        if isinstance(recipients, (str, dict)) or not isinstance(recipients, (list, tuple)):
            recipients = [recipients]
        row = self._recipient_row(recipient_type)
        values = list(row.values)
        seen = {contact_identity(item, self.missive_type) for item in values}
        for item in recipients:
            if item in (None, "", {}, []):
                continue
            key = contact_identity(item, self.missive_type)
            if not key or key in seen:
                continue
            seen.add(key)
            values.append(item)
        row.values = values
        row.save(update_fields=["values"])
        return values

    def set_recipients(self, values, *, recipient_type=None, clear_other_roles: bool = False) -> list:
        """Replace one role with *values*. Other roles stay unless asked.

        *values* may be a contact or a list of them, already chosen by the
        integration. Duplicates use :func:`contact_identity`. An empty list
        keeps the row, so the role stays owned and the object's own contacts
        are not filled back in. ``clear_other_roles`` deletes every other role
        in the same transaction.
        """
        from ..processors.build_target import default_recipient_type

        if self.pk is None:
            raise ValueError("Save the campaign target before replacing recipients.")
        if recipient_type is None:
            recipient_type = default_recipient_type(self.missive_type)
        stored = stored_recipient_values(values, self.missive_type)
        with transaction.atomic():
            locked = type(self)._base_manager.select_for_update().get(pk=self.pk)
            if not locked.recipients_editable():
                raise ValueError("Recipients can only be replaced while the missive is still a draft.")
            list(locked.to_campaignrecipienttarget.select_for_update())
            if clear_other_roles:
                locked.to_campaignrecipienttarget.exclude(recipient_type=recipient_type).delete()
            row = locked._recipient_row(recipient_type)
            row.values = stored
            row.save(update_fields=["values"])
        return stored

    def clear_recipients(self, *, recipient_type=None, all_roles: bool = False) -> None:
        """Drop stored contacts so the object can fill the role again.

        Without ``recipient_type``, the channel's default role is removed.
        ``all_roles`` removes every role.
        """
        from ..processors.build_target import default_recipient_type

        if self.pk is None:
            raise ValueError("Save the campaign target before clearing recipients.")
        with transaction.atomic():
            locked = type(self)._base_manager.select_for_update().get(pk=self.pk)
            if not locked.recipients_editable():
                raise ValueError("Recipients can only be cleared while the missive is still a draft.")
            rows = locked.to_campaignrecipienttarget.select_for_update()
            if not all_roles:
                if recipient_type is None:
                    recipient_type = default_recipient_type(locked.missive_type)
                rows = rows.filter(recipient_type=recipient_type)
            rows.delete()

    def sync_recipients(self, *, first: bool = False) -> list:
        """Replace the default role with the contacts read on the linked object.

        ``first=True`` reads the singular attribute (``email``, ``phone``,
        ``address``, ``notification_id``). ``first=False`` reads the plural
        (``emails``, ``phones``, ``addresses``, ``notification_ids``).
        """
        from ..processors.build_target import contacts_for_channel, default_recipient_type

        if self.pk is None:
            raise ValueError("Save the campaign target before syncing recipients.")
        obj = _linked_business_object(self)
        values = contacts_for_channel(obj, self.missive_type, first=first) if obj is not None else []
        return self.set_recipients(
            values,
            recipient_type=default_recipient_type(self.missive_type),
        )

    def sync_draft_recipients(self):
        """Copy stored recipient roles onto the attached draft missive.

        Only ``CampaignRecipientTarget`` values are written: contacts of the
        linked object are not added. A target with no stored role is left
        unchanged. Returns the draft, or ``None`` when there is nothing to
        sync. Raises ``ValueError`` when the missive has left draft.
        """
        from ..services.drafts import sync_draft_recipients

        return sync_draft_recipients(self)

    def _recipient_row(self, recipient_type):
        row, _created = CampaignRecipientTarget.objects.get_or_create(
            target=self,
            recipient_type=recipient_type,
            defaults={"values": []},
        )
        if not isinstance(row.values, list):
            row.values = []
        return row

    def history(self):
        """Every row of this target on this campaign and channel, newest first.

        A target checked again gets a new row; the older ones are its history.
        A step scopes that history, so two emails of the same person stay apart.
        """
        window = {
            "campaign_id": self.campaign_id,
            "content_type_id": self.content_type_id,
            "object_id": self.object_id,
            "campaign_step_id": self.campaign_step_id,
        }
        return type(self).objects.filter(**window).select_related("missive").order_by("-created_at", "-id")

    def thread_missives(self):
        """Every missive of this target's thread (sends, resends, retries), newest first.

        A resend keeps the thread of the previous missive, so one thread covers
        all the rows of :meth:`history`.
        """
        from .missive import Missive

        missive = self.missive
        thread_id = (
            missive.thread_id
            if missive is not None
            else self.history().filter(missive__isnull=False).values_list("missive__thread_id", flat=True).first()
        )
        if thread_id is None:
            return Missive.objects.none()
        return Missive.objects.filter(thread_id=thread_id).order_by("-created_at")


class CampaignRecipientTarget(models.Model):
    """Checked contacts of one recipient type. Optional.

    ``values`` is the list an integration matches against: the emails,
    phones, addresses or notification ids that stay checked for this role.
    Leaving one out drops it. No row for a role means the channel's own
    contacts fill the default recipient type.
    """

    target = models.ForeignKey(
        CampaignTarget,
        on_delete=models.CASCADE,
        related_name="to_campaignrecipienttarget",
        verbose_name=_("Campaign target"),
    )
    recipient_type = models.CharField(
        max_length=20,
        choices=MissiveRecipientType.choices,
        default=MissiveRecipientType.RECIPIENT,
        verbose_name=_("Recipient type"),
        help_text=_("Role of every value in the list (recipient, cc, bcc, notification)."),
    )
    values = JSONField(
        default=list,
        blank=True,
        verbose_name=_("Values"),
        help_text=_(
            "JSON list of contacts for this role: emails, phone numbers, "
            "postal addresses or notification ids, depending on the channel."
        ),
    )

    class Meta:
        verbose_name = _("Campaign recipient target")
        verbose_name_plural = _("Campaign recipient targets")
        ordering = ["recipient_type", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["target", "recipient_type"],
                name="uniq_campaignrecipienttarget_type",
            ),
        ]

    def __str__(self):
        count = len(self.values) if isinstance(self.values, list) else 0
        return f"{self.get_recipient_type_display()} ({count})"

    def clean(self):
        super().clean()
        if not isinstance(self.values, list):
            raise ValidationError({"values": _("Enter a JSON list of contacts.")})


def stored_recipient_values(values, missive_type: str) -> list:
    """*values* deduplicated by :func:`contact_identity`, order kept."""
    from ..processors.build_target import contact_identity

    if isinstance(values, (str, dict)) or not isinstance(values, (list, tuple)):
        values = [values]
    stored = []
    seen: set[str] = set()
    for item in values:
        if item in (None, "", {}, []):
            continue
        key = contact_identity(item, missive_type)
        if not key or key in seen:
            continue
        seen.add(key)
        stored.append(item)
    return stored


def active_campaign_target(campaign, target, missive_type, *, campaign_step=None):
    """The live selection row of this object on this channel, or ``None``.

    *campaign_step* narrows the lookup to that step. Without it, the first
    live row of the channel is returned, which is enough when the campaign
    still has one row per missive type.
    """
    if campaign is None or target is None or getattr(target, "pk", None) is None:
        return None
    channel = normalize_missive_type(missive_type) or str(missive_type or "")
    if not channel or getattr(campaign, "pk", None) is None:
        return None
    rows = CampaignTarget.objects.filter(
        CampaignTarget.active_q(),
        campaign_id=campaign.pk,
        content_type=ContentType.objects.get_for_model(target),
        object_id=object_id_value(target.pk),
        campaign_step__missive_type=channel,
    )
    if campaign_step is not None:
        rows = rows.filter(campaign_step=campaign_step)
    return rows.prefetch_related("to_campaignrecipienttarget").first()


def resolve_build_target_processors(row=None, *, scheduler=None, campaign=None, campaign_step=None) -> list:
    """The chain that builds a target's missive; *row* may be ``None`` (no selection row).

    First one set wins: *row*'s, then *scheduler*'s, then the step
    (*campaign_step*, or *row*'s), then the campaign's (*campaign*, or
    *row*'s), then ``settings.PYMISSIVE_DEFAULT_BUILD_TARGET_PROCESSORS``.
    """
    from ..processors.build_target import get_default_build_target_processors

    if campaign is None and row is not None:
        campaign = row.campaign
    step = campaign_step
    if step is None and row is not None and getattr(row, "campaign_step_id", None):
        step = row.campaign_step
    owners = [row, scheduler, step, campaign]
    for owner in owners:
        processors = getattr(owner, "build_target_processors", None)
        if processors:
            return list(processors)
    return get_default_build_target_processors()


def _linked_business_object(row: CampaignTarget):
    if not row.content_type_id or not row.object_id:
        return None
    try:
        return row.target
    except Exception:
        return None


def _label_from_target(row: CampaignTarget) -> str:
    if not row.content_type_id or not row.object_id:
        return ""
    try:
        target = row.target
    except Exception:
        return ""
    if target is None:
        return ""
    try:
        return str(target)[:500]
    except Exception:
        return ""
