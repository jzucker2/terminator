"""Run the RQ worker: `python -m app.worker`."""

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.worker.queue import get_queue, get_redis
from app.worker.worker import TerminatorWorker


def main() -> None:
    configure_logging()
    worker = TerminatorWorker([get_queue()], connection=get_redis(), name=None)
    worker.work(with_scheduler=True, logging_level=get_settings().log_level.upper())


if __name__ == "__main__":
    main()
