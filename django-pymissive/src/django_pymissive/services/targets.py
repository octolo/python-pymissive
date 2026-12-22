"""Who receives a campaign, without building missives.

Selecting 1500 targets is one ``bulk_create`` of lightweight rows. The
missive is built at send time by
:func:`django_pymissive.services.drafts.materialize_missive`.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar

from django.contrib.contenttypes.models import ContentType
from django.db import models, transaction
from django.db.models import Count, Q
from django.db.models.signals import pre_delete
from pymissive.config import normalize_missive_type

from ..managers.related_object import object_id_value
from ..models.campaign_target import CampaignTarget

#: Rows per ``bulk_create`` batch. A full campaign is a couple of round-trips,
#: and each statement stays under the database parameter limit.
BATCH_SIZE = 1000

#: Rows loaded at a time while streaming a selection. Generic foreign keys
#: cannot be ``select_related``, so each chunk is prefetched on its own.
CHUNK_SIZE = 500

_suppress_target_cleanup = ContextVar("pymissive_suppress_target_cleanup", default=False)


def require_missive_type(missive_type: str) -> str:
    """Return the canonical missive type, or raise ``ValueError``."""
    key = normalize_missive_type(missive_type)
    if not key:
        raise ValueError(f"Unknown missive type: {missive_type!r}")
    return key


def selection_qs(
    campaign,
    *,
    missive_type: str | None = None,
    active_only: bool = False,
    campaign_step=None,
):
    """Return the selection rows of *campaign*.

    ``active_only`` keeps rows with no missive yet and not abandoned, which
    is what the checkbox lists. ``campaign_step`` keeps one step.
    """
    qs = CampaignTarget.objects.filter(campaign=campaign)
    if missive_type is not None:
        qs = qs.filter(campaign_step__missive_type=require_missive_type(missive_type))
    if campaign_step is not None:
        qs = qs.filter(campaign_step=campaign_step)
    if active_only:
        qs = qs.filter(CampaignTarget.active_q())
    return qs


def select(campaign, missive_type: str, targets, *, campaign_step=None) -> int:
    """Select *targets* for ``(campaign, missive_type)``.

    *targets* is a saved instance, an iterable of them, or a queryset.
    Already-selected targets (a live row, missive still null) are skipped,
    so the call is idempotent. A target whose previous row already points at
    a missive is selected again: that is a new send.

    Returns how many targets were missing a live row. A concurrent selection
    can still make ``bulk_create`` drop a duplicate; that row stays in the
    count.
    """
    channel = require_missive_type(missive_type)
    campaign_step = _selection_step(campaign, channel, campaign_step)
    grouped = group_targets(targets)
    if not grouped:
        return 0

    return sum(_select_model(campaign, campaign_step, channel, model, pairs) for model, pairs in grouped.items())


def _selection_step(campaign, channel: str, campaign_step):
    if campaign_step is None:
        steps = list(
            campaign.to_campaignstep.filter(missive_type=channel).order_by("position", "pk")[:2],
        )
        if len(steps) != 1:
            raise ValueError(
                f"Campaign must define exactly one {channel!r} step when campaign_step is omitted.",
            )
        campaign_step = steps[0]
    if campaign_step.campaign_id != getattr(campaign, "pk", None):
        raise ValueError("The step does not belong to this campaign.")
    if campaign_step.missive_type != channel:
        raise ValueError(f"Step missive type {campaign_step.missive_type!r} does not match {channel!r}.")
    return campaign_step


def _select_model(campaign, campaign_step, channel, model, pairs) -> int:
    created = 0
    content_type = ContentType.objects.get_for_model(model)
    for start in range(0, len(pairs), BATCH_SIZE):
        batch = pairs[start : start + BATCH_SIZE]
        rows = _missing_target_rows(campaign, campaign_step, channel, content_type, batch)
        if rows:
            CampaignTarget.objects.bulk_create(rows, ignore_conflicts=True)
            created += len(rows)
    return created


def _missing_target_rows(campaign, campaign_step, channel, content_type, batch):
    # The database does not report which rows ``ignore_conflicts`` dropped,
    # so exclude existing rows first to preserve the return count.
    already = set(
        selection_qs(
            campaign,
            missive_type=channel,
            active_only=True,
            campaign_step=campaign_step,
        )
        .filter(
            content_type=content_type,
            object_id__in=[object_id for object_id, _target in batch],
        )
        .values_list("object_id", flat=True)
    )
    return [
        CampaignTarget(
            campaign=campaign,
            campaign_step=campaign_step,
            content_type=content_type,
            object_id=object_id,
            object_str=_label(target),
        )
        for object_id, target in batch
        if object_id not in already
    ]


def unselect(campaign, missive_type: str, targets=None, *, campaign_step=None) -> int:
    """Remove live selection rows for ``(campaign, missive_type)``.

    Sent rows stay. Pass *targets* to uncheck those objects only; omit it
    to clear the whole channel. Pass *campaign_step* to limit the removal
    to one step. An empty target list removes nothing.

    Returns the number of rows deleted.
    """
    qs = selection_qs(
        campaign,
        missive_type=missive_type,
        active_only=True,
        campaign_step=campaign_step,
    )
    if targets is not None:
        grouped = group_targets(targets)
        if not grouped:
            return 0
        window = Q()
        for model, pairs in grouped.items():
            content_type = ContentType.objects.get_for_model(model)
            window |= Q(
                content_type=content_type,
                object_id__in=[object_id for object_id, _target in pairs],
            )
        qs = qs.filter(window)
    _total, per_model = qs.delete()
    return per_model.get(CampaignTarget._meta.label, 0)


def delete_pending_targets(targets, *, using: str | None = None) -> int:
    """Delete selections without a missive for the supplied business objects.

    This grouped form is intended for bulk cleanup. Rows already linked to a
    missive remain as history, with their saved ``object_str``.
    """
    grouped = group_targets(targets)
    deleted = 0
    manager = CampaignTarget._base_manager.db_manager(using) if using else CampaignTarget._base_manager
    content_types = ContentType.objects.db_manager(using)
    for model, pairs in grouped.items():
        content_type = content_types.get_for_model(model)
        object_ids = [object_id for object_id, _target in pairs]
        for start in range(0, len(object_ids), BATCH_SIZE):
            _total, per_model = manager.filter(
                content_type=content_type,
                object_id__in=object_ids[start : start + BATCH_SIZE],
                missive__isnull=True,
            ).delete()
            deleted += per_model.get(CampaignTarget._meta.label, 0)
    return deleted


def delete_pending_targets_on_delete(sender, instance, using, **kwargs) -> None:
    """``pre_delete`` handler for a model used as a campaign target."""
    if _suppress_target_cleanup.get():
        return
    delete_pending_targets([instance], using=using)


@contextmanager
def suppress_target_cleanup():
    """Skip the per-instance handler while grouped cleanup is in progress."""
    token = _suppress_target_cleanup.set(True)
    try:
        yield
    finally:
        _suppress_target_cleanup.reset(token)


def delete_target_objects(queryset):
    """Delete a queryset and its pending selections with grouped queries.

    Use this instead of ``queryset.delete()`` for a large deletion on a model
    registered with :func:`connect_target_cleanup`.
    """
    using = queryset.db
    with transaction.atomic(using=using):
        targets = list(queryset)
        delete_pending_targets(targets, using=using)
        with suppress_target_cleanup():
            return queryset.delete()


def connect_target_cleanup(*models_to_connect) -> None:
    """Delete pending selections when instances of these models are deleted."""
    for model in models_to_connect:
        pre_delete.connect(
            delete_pending_targets_on_delete,
            sender=model,
            weak=False,
            dispatch_uid=f"django_pymissive.target_cleanup.{model._meta.label_lower}",
        )


def disconnect_target_cleanup(*models_to_disconnect) -> None:
    """Disconnect cleanup previously installed by :func:`connect_target_cleanup`."""
    for model in models_to_disconnect:
        pre_delete.disconnect(
            sender=model,
            dispatch_uid=f"django_pymissive.target_cleanup.{model._meta.label_lower}",
        )


def set_target_recipients(
    campaign,
    missive_type: str,
    values_by_target,
    *,
    recipient_type=None,
    clear_other_roles: bool = False,
    campaign_step=None,
) -> int:
    """Replace one role on many editable targets in a single transaction.

    Editable rows are live checkboxes and rows whose missive is still a
    draft. *values_by_target* maps a :class:`CampaignTarget`, a saved
    business object, or a ``(model, object_id)`` pair to the contacts that
    role must hold. A bare object id is refused because two target models
    may share it. Values are stored as given after
    :func:`stored_recipient_values` deduplication.
    Other roles are left in place unless ``clear_other_roles`` is set. A
    target that is not an editable row of this campaign and type is skipped
    when it was named by object; a :class:`CampaignTarget` from another
    campaign or channel raises ``ValueError``.

    Returns how many editable targets were addressed. An empty mapping
    issues no query. This does not rewrite the draft missive: call
    :func:`~django_pymissive.services.drafts.sync_draft_recipients` after.
    """
    from ..models.campaign_target import CampaignRecipientTarget, stored_recipient_values
    from ..processors.build_target import default_recipient_type

    if not values_by_target:
        return 0
    channel = require_missive_type(missive_type)
    role = recipient_type or default_recipient_type(channel)
    with transaction.atomic():
        rows, values_by_pk = _recipient_rows(campaign, channel, values_by_target, campaign_step)
        if not rows:
            return 0
        target_ids = [row.pk for row in rows]
        if clear_other_roles:
            CampaignRecipientTarget.objects.filter(target_id__in=target_ids).exclude(recipient_type=role).delete()
        existing = {
            item.target_id: item
            for item in CampaignRecipientTarget.objects.select_for_update().filter(
                target_id__in=target_ids,
                recipient_type=role,
            )
        }
        created = []
        updated = []
        for row in rows:
            values = stored_recipient_values(values_by_pk[row.pk], channel)
            current = existing.get(row.pk)
            if current is None:
                created.append(CampaignRecipientTarget(target=row, recipient_type=role, values=values))
            elif list(current.values or []) != values:
                current.values = values
                updated.append(current)
        if created:
            CampaignRecipientTarget.objects.bulk_create(created)
        if updated:
            CampaignRecipientTarget.objects.bulk_update(updated, ["values"])
    return len(rows)


def _recipient_rows(campaign, channel: str, values_by_target, campaign_step):
    from ..models.campaign_target import CampaignTarget

    by_pk: dict[int, object] = {}
    by_identity: dict[tuple[type[models.Model], str], object] = {}
    for key, values in values_by_target.items():
        if isinstance(key, CampaignTarget):
            if key.campaign_id != getattr(campaign, "pk", None) or key.missive_type != channel:
                raise ValueError("Recipient target does not belong to this campaign and missive type.")
            if campaign_step is not None and key.campaign_step_id != campaign_step.pk:
                raise ValueError("Recipient target does not belong to this campaign step.")
            by_pk[key.pk] = values
            continue
        if isinstance(key, models.Model):
            model = _require_instance(key)
            by_identity[(model, object_id_value(key.pk, pk_field=model._meta.pk))] = values
            continue
        if isinstance(key, tuple) and len(key) == 2:
            model, object_id = key
            meta = getattr(model, "_meta", None)
            if not isinstance(model, type) or meta is None:
                raise TypeError("A target identity must be (model, object_id).")
            model = meta.concrete_model
            by_identity[(model, object_id_value(object_id, pk_field=model._meta.pk))] = values
            continue
        raise TypeError(
            "Recipient target keys must be CampaignTarget rows, saved model instances, or (model, object_id) pairs."
        )

    rows: dict[int, CampaignTarget] = {}
    # Lock the target rows themselves. Filtering through the nullable missive
    # join would make PostgreSQL reject FOR UPDATE on the outer side.
    editable_ids = (
        selection_qs(
            campaign,
            missive_type=channel,
            campaign_step=campaign_step,
        )
        .filter(CampaignTarget.editable_recipients_q())
        .values("pk")
    )
    qs = CampaignTarget.objects.filter(pk__in=editable_ids).select_for_update()
    if by_pk:
        for row in qs.filter(pk__in=by_pk):
            rows[row.pk] = row
        missing = set(by_pk) - set(rows)
        if missing:
            raise ValueError("Recipient target is not an editable selection row of this campaign.")
    values_by_content_type: dict[tuple[int, str], object] = {}
    window = Q()
    for model in {model for model, _object_id in by_identity}:
        content_type = ContentType.objects.get_for_model(model)
        object_ids = [object_id for candidate, object_id in by_identity if candidate is model]
        window |= Q(content_type=content_type, object_id__in=object_ids)
        for object_id in object_ids:
            values_by_content_type[(content_type.pk, object_id)] = by_identity[(model, object_id)]
    if window:
        for row in qs.filter(window):
            rows.setdefault(row.pk, row)

    values_by_pk = {}
    ordered = []
    for row in rows.values():
        if row.pk in by_pk:
            values_by_pk[row.pk] = by_pk[row.pk]
        elif (row.content_type_id, row.object_id) in values_by_content_type:
            values_by_pk[row.pk] = values_by_content_type[(row.content_type_id, row.object_id)]
        else:
            continue
        ordered.append(row)
    return ordered, values_by_pk


def is_selected(campaign, target, missive_type: str) -> bool:
    """True when *target* has a live (not-yet-materialized) selection row."""
    content_type, object_id = identity(target)
    return (
        selection_qs(
            campaign,
            missive_type=missive_type,
            active_only=True,
        )
        .filter(content_type=content_type, object_id=object_id)
        .exists()
    )


def counts(
    campaign,
    *,
    missive_types=None,
    active_only: bool = False,
) -> dict[str, int]:
    """Return the number of selection rows per missive type.

    One ``GROUP BY``. *missive_types*, when given, is filled with zeroes for
    the types that have no row, in the order it was passed.
    """
    rows = (
        selection_qs(campaign, active_only=active_only)
        .values(missive_type=models.F("campaign_step__missive_type"))
        .order_by()
        .annotate(total=Count("id"))
    )
    if missive_types is None:
        return {row["missive_type"]: row["total"] for row in rows}
    result = {require_missive_type(value): 0 for value in missive_types}
    for row in rows:
        if row["missive_type"] in result:
            result[row["missive_type"]] = row["total"]
    return result


def iter_targets(
    campaign,
    missive_type: str,
    *,
    active_only: bool = False,
    chunk_size: int = CHUNK_SIZE,
    campaign_step=None,
):
    """Yield selection rows, prefetching the generic target per chunk."""
    qs = selection_qs(
        campaign,
        missive_type=missive_type,
        active_only=active_only,
        campaign_step=campaign_step,
    )
    yield from iter_chunks(qs, chunk_size=chunk_size)


def iter_chunks(qs, *, chunk_size: int = CHUNK_SIZE):
    """Walk *qs* by primary key and prefetch contacts on each chunk.

    The generic object and the sub-targets are loaded once per chunk, not
    once per row.
    """
    last_pk = 0
    ordered = qs.order_by("pk")
    if hasattr(ordered, "with_contacts"):
        ordered = ordered.with_contacts()
    else:
        ordered = ordered.prefetch_related("target", "to_campaignrecipienttarget")
    while True:
        chunk = list(ordered.filter(pk__gt=last_pk)[:chunk_size])
        if not chunk:
            break
        last_pk = chunk[-1].pk
        yield from chunk


def identity(target):
    """Return ``(content_type, object_id)`` for a saved model instance."""
    model = _require_instance(target)
    return (
        ContentType.objects.get_for_model(model),
        object_id_value(target.pk),
    )


def group_targets(targets) -> dict:
    """Group saved instances by concrete model.

    Each value is a list of ``(object_id, instance)``, deduplicated on the
    primary key. A single instance is accepted, as is a queryset. No label
    is computed here: ``str()`` may hit the database, and only
    :func:`select` stores it.
    """
    grouped: dict = {}
    seen: set = set()
    for target in _iterate(targets):
        model = _require_instance(target)
        object_id = object_id_value(target.pk)
        key = (model._meta.label_lower, object_id)
        if key in seen:
            continue
        seen.add(key)
        grouped.setdefault(model, []).append((object_id, target))
    return grouped


def _iterate(targets):
    if targets is None:
        return []
    if isinstance(targets, models.Model):
        return [targets]
    return targets


def _require_instance(target):
    meta = getattr(target, "_meta", None)
    if meta is None or not getattr(target, "pk", None):
        raise ValueError("targets must be saved model instances")
    return meta.concrete_model


def _label(target) -> str:
    try:
        return str(target)[:500]
    except Exception:  # noqa: BLE001
        return ""
