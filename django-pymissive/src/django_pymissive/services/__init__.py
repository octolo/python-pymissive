"""Campaign target selection, materialization and sending.

The checkbox is a :class:`~django_pymissive.models.campaign_target.CampaignTarget`
row. The missive is created at send time.

Typical use::

    from django_pymissive.services import select, start_selection

    select(campaign, "email", participants)
    start_selection(
        campaign,
        ["email"],
        build="myapp.campaigns.build_missive",
    )

``build(campaign, target, missive_type)`` returns a saved draft missive, or
``None`` to skip that target. :func:`build_draft` creates the usual one
recipient draft when the project already knows the contact fields.
"""

from .drafts import (
    build_draft,
    delete_drafts,
    existing_draft,
    last_sent,
    link_target,
    materialize_missive,
    resend_draft,
    sync_campaign_draft_recipients,
    sync_draft_recipients,
)
from .send import (
    SELECTION_TASK,
    CampaignAlreadySending,
    build_campaign_send_recap,
    build_send_preview,
    generate_target,
    materialize_selection,
    run_selection,
    selection_build,
    send_target,
    start_selection,
)
from .targets import (
    connect_target_cleanup,
    counts,
    delete_pending_targets,
    delete_target_objects,
    disconnect_target_cleanup,
    is_selected,
    iter_targets,
    select,
    selection_qs,
    set_target_recipients,
    unselect,
)

__all__ = [
    "SELECTION_TASK",
    "CampaignAlreadySending",
    "build_campaign_send_recap",
    "build_draft",
    "build_send_preview",
    "connect_target_cleanup",
    "counts",
    "delete_drafts",
    "delete_pending_targets",
    "delete_target_objects",
    "disconnect_target_cleanup",
    "existing_draft",
    "generate_target",
    "is_selected",
    "iter_targets",
    "last_sent",
    "link_target",
    "materialize_missive",
    "materialize_selection",
    "resend_draft",
    "run_selection",
    "select",
    "selection_build",
    "selection_qs",
    "send_target",
    "set_target_recipients",
    "start_selection",
    "sync_campaign_draft_recipients",
    "sync_draft_recipients",
    "unselect",
]
