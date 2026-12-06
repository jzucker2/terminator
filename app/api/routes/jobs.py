from fastapi import APIRouter, HTTPException, status
from rq.exceptions import NoSuchJobError
from rq.job import Job

from app.api.deps import CurrentUser, QueueDep
from app.models.strava import JobStatus

router = APIRouter(prefix="/jobs", tags=["jobs"])


@router.get("/{job_id}")
async def get_job(job_id: str, user: CurrentUser, queue: QueueDep) -> JobStatus:
    try:
        job = Job.fetch(job_id, connection=queue.connection)
    except NoSuchJobError:
        job = None
    if job is None or job.meta.get("user_id") != str(user.id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Job not found")
    status_ = job.get_status().value
    error = None
    latest = job.latest_result()
    if status_ == "failed" and latest is not None and latest.exc_string:
        error = latest.exc_string.strip().splitlines()[-1]  # last line, e.g. "LookupError: ..."
    return JobStatus(job_id=job.id, status=status_, result=job.return_value(), error=error)
