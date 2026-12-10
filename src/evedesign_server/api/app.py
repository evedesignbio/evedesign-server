from contextlib import AsyncExitStack
from io import BytesIO
from typing import Any, Annotated
from uuid import UUID
import aioboto3
from loguru import logger
from fastapi import FastAPI, HTTPException, Request, Depends
from fastapi.responses import StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.exc import IntegrityError
from evedesign_server.api.api_schemas import JobSubmissionPayload, JobSubmissionResponse, JobResultResponse, \
    JobListResponse, JobSummary, BalanceResponse, JobUpdatePayload
from evedesign_server.api.auth import CurrentUserDep
from evedesign_server.api.db_session import DBSessionDep, lifespan
from evedesign_server.api.dispatch import JobDispatcher, get_dispatcher
from evedesign_server.db.controller import (
    create_job, get_job_by_id, get_server_user_by_id, list_jobs_for_user, spec_path_for_job_id,
    result_path_for_job_id, balance_for_user, set_job_public
)
from evedesign_server.config import Settings

s = Settings()

web_app = FastAPI(lifespan=lifespan)
web_app.add_middleware(
    CORSMiddleware,  # noqa
    allow_origins=[s.frontend_url],
    allow_methods=["GET", "POST", "PATCH", "OPTIONS"],
    allow_headers=["Authorization"],
)

def get_client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None

ClientIPDep = Annotated[str | None, Depends(get_client_ip)]


def s3_client():
    # TODO: could move client creation to lifespan to avoid re-creation
    return aioboto3.Session().client(
        "s3",
        region_name=s.aws_region_name,
        aws_access_key_id=s.aws_access_key_id,
        aws_secret_access_key=s.aws_secret_access_key,
    )


async def delete_s3_object_safe(key: str) -> None:
    """
    Best-effort removal of an S3 object, e.g. a spec uploaded for a submission that
    was subsequently aborted. Failures are logged but never raised so the
    original error is not masked.
    """
    try:
        async with s3_client() as client:
            await client.delete_object(Bucket=s.aws_s3_bucket_name, Key=key)
        logger.info(f"Removed orphaned S3 object {key}")
    except Exception:
        logger.exception(f"Failed to remove orphaned S3 object {key}")

# job dispatcher selected via DESIGNSERVER_JOB_DISPATCHER (defaults to evedesign job queue);
# can also be replaced via web_app.dependency_overrides[get_dispatcher]
DispatcherDep = Annotated[JobDispatcher, Depends(get_dispatcher)]

@web_app.post("/job")
async def submit_job(
    job_definition: JobSubmissionPayload,
    current_user: CurrentUserDep,
    session: DBSessionDep,
    client_ip: ClientIPDep,
    dispatcher: DispatcherDep,
) -> JobSubmissionResponse:
    logger.info(f"Job submission from {client_ip} {current_user.id}")

    if job_definition.project_id is not None:
        raise HTTPException(
            status_code=422, detail="Project ID cannot be set at this time"
        )

    # check available user credits here or halt job submission
    # with "insufficient credits" error;
    # note this may be None if no server user entry added to correspond
    # to auth table
    user = await get_server_user_by_id(
        user_id=current_user.id, session=session
    )

    if user is None:
        raise HTTPException(
            status_code=403, detail="User not activated for job submission"
        )

    # deny submission if not enough credit
    balance = await balance_for_user(
        current_user.id, session,
    )

    # commit any changes to balance right away, start new transaction for submission
    if session.dirty:
        await session.commit()

    # note this is only a very rudimentary check for now, concurrent submissions
    # or longer-running jobs may move balance to smaller than 0 for now
    if balance is None or balance <= 0:
        raise HTTPException(
            status_code=403, detail="Insufficient compute credit"
        )

    # check parent job permissions
    if job_definition.parent_job_id is not None:
        parent = await get_job_by_id(
            job_definition.parent_job_id, current_user_id=current_user.id, session=session
        )
        if parent is None:
            raise HTTPException(status_code=422, detail="Invalid parent job")

    try:
        # initialize compute job
        job = await create_job(
            name=job_definition.name,
            spec=job_definition.spec,
            project_id=None,  # note create_job() only accepts None for now
            public=job_definition.public,
            parent_job_id=job_definition.parent_job_id,
            ip_address=client_ip,
            user_id=current_user.id,
            session=session,
        )

        # upload input spec to s3 first so any dispatcher sees a complete job
        spec_dumped = job_definition.spec.model_dump_json().encode()
        spec_key = spec_path_for_job_id(job.id)
        async with s3_client() as client:
            await client.upload_fileobj(
                BytesIO(spec_dumped),
                s.aws_s3_bucket_name,
                spec_key,
            )

        try:
            # hand job to dispatcher within submission transaction
            # (default: add to evedesign job queue)
            await dispatcher.dispatch(job, spec_dumped, user, session)
            await session.commit()
        except BaseException:
            # job was never persisted, so the uploaded spec has no owner; remove it
            # (BaseException so that cancelled requests are cleaned up as well)
            await delete_s3_object_safe(spec_key)
            raise

        # notify external systems only once job is persisted
        await dispatcher.after_commit(job, spec_dumped, user)

        return JobSubmissionResponse(
            job_id=job.id
        )
    except HTTPException:
        # allow dispatchers to reject submissions with their own status/message
        raise
    except IntegrityError:
        logger.exception("Job submission violates database integrity")
        # will be raised e.g. for invalid parent project id
        raise HTTPException(
            status_code=422, detail="Inconsistent references in job definition"
        )
    except Exception:
        logger.exception(f"Job submission failure for user {current_user.id}")
        raise HTTPException(
            status_code=500, detail="Error processing submission request"
        )

def is_hidden_result_list_user(user_id: UUID) -> bool:
    return (
        s.hidden_result_list_user_ids is not None and
        str(user_id) in s.hidden_result_list_user_ids
    )

@web_app.get("/job")
async def list_jobs(
    current_user: CurrentUserDep,
    session: DBSessionDep,
) -> JobListResponse:
    # return empty job list for public account etc. if specified
    if is_hidden_result_list_user(current_user.id):
        jobs = []
    else:
        jobs = await list_jobs_for_user(
            current_user_id=current_user.id, session=session
        )

    return JobListResponse(
        jobs=[
            JobSummary.model_validate(job) for job in jobs
        ]
    )

@web_app.patch("/job/{job_id}")
async def update_job(
    job_id: UUID,
    job_update: JobUpdatePayload,
    current_user: CurrentUserDep,
    session: DBSessionDep,
) -> JobSummary:
    # public/shared accounts must not be able to change visibility of jobs,
    # as anyone using the account could expose or hide jobs of others
    if is_hidden_result_list_user(current_user.id):
        raise HTTPException(
            status_code=403, detail="Changing job visibility not allowed for this account"
        )

    job = await set_job_public(
        job_id, public=job_update.public, current_user_id=current_user.id, session=session
    )
    if job is None:
        raise HTTPException(
            status_code=404, detail="Invalid job or missing permissions"
        )

    await session.commit()
    logger.info(f"Job {job_id} visibility set to public={job.public} by {current_user.id}")

    return JobSummary.model_validate(job)

@web_app.get("/job/{job_id}")
async def get_job_results(
    job_id: UUID,
    current_user: CurrentUserDep,
    session: DBSessionDep,
) -> JobResultResponse | Any:
    job = await get_job_by_id(
        job_id, current_user_id=current_user.id, session=session
    )
    if job is None:
        raise HTTPException(
            status_code=404, detail="Invalid job or missing permissions"
        )

    summary_response = JobResultResponse.model_validate(job)

    if job.status != "finished":
        return summary_response

    stack = AsyncExitStack()  # noqa
    try:
        client = await stack.enter_async_context(s3_client())
        result = await client.get_object(Bucket=s.aws_s3_bucket_name, Key=result_path_for_job_id(job_id))
    except Exception as exc:
        await stack.aclose()
        logger.exception(f"Fetching results for job {job_id} failed")
        raise HTTPException(status_code=500, detail="Error returning job results") from exc

    async def s3_stream():
        try:
            yield (summary_response.model_dump_json()[:-1] + ', "results": ').encode()
            async for chunk in result["Body"].iter_chunks(64 * 1024):
                yield chunk
            yield b"}"
        finally:
            await stack.aclose()

    return StreamingResponse(s3_stream(), media_type="application/json")

# # alternative with regular boto3:
# # define outside function
# s3 = boto3.client(
#     "s3", aws_access_key_id="...", aws_secret_access_key="..."
# )
# result = s3.get_object(
#     Bucket="designserver-storage", Key="demofile1"
# )
# return StreamingResponse(
#     content=result["Body"].iter_chunks()
# )
# """

@web_app.get("/balance")
async def get_balance(
    current_user: CurrentUserDep,
    session: DBSessionDep,
) -> BalanceResponse:
    balance = await balance_for_user(
        current_user.id, session
    )
    # commit updated balance
    await session.commit()

    if balance is None:
        balance = 0

    # return balance as available compute time in minutes rather than raw budget
    balance = balance / (s.compute_cost_per_second["pipeline"] * 60)

    return BalanceResponse(
        balance=balance
    )

@web_app.get("/")
async def index(
    current_user: CurrentUserDep,
):
    return {
        "user": current_user.id,
    }
