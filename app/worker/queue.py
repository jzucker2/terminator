import uuid
from collections.abc import Callable
from functools import lru_cache
from typing import Any

from redis import Redis
from rq import Queue
from rq.job import Job

from app.core.config import get_settings


@lru_cache
def get_redis() -> Redis:
    return Redis.from_url(get_settings().redis_url)


@lru_cache
def get_queue() -> Queue:
    settings = get_settings()
    return Queue(settings.queue_name, connection=get_redis(), default_timeout=60 * 30)


def enqueue(
    queue: Queue, func: Callable[..., Any], *args: Any, user_id: uuid.UUID | str | None = None
) -> Job:
    """Enqueue a job the way GET /jobs expects: owner in meta, kept for `job_result_ttl_s`.

    Pass `user_id` for jobs a user may poll; jobs without one are visible only to superusers.
    """
    meta = {"user_id": str(user_id)} if user_id is not None else {}
    return queue.enqueue(func, *args, meta=meta, result_ttl=get_settings().job_result_ttl_s)
