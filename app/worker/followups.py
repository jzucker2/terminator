"""Follow-up work for new activities: where it starts from.

Syncs and webhook events call `new_activities` with the ids of activities stored for the first
time, after they're committed (one call per batch; a full sync makes many). Updates to
activities already here don't count.

Nothing follows up yet: this only logs. The plan (see the README, "Follow-up jobs") is to
enqueue jobs here, such as weather (NWS) and air quality (EPA AirNow) for outdoor activities.
Keep this quick and never call third parties from it: it runs inside the sync job, so anything
slow belongs in a job of its own, enqueued with `enqueue_once` and a per-activity key.
"""

import uuid

import structlog

log = structlog.get_logger(__name__)


def new_activities(user_id: uuid.UUID, activity_ids: list[uuid.UUID]) -> None:
    log.info("activities.new", user_id=str(user_id), count=len(activity_ids))
