import asyncio
import time
from pdfco.mcp.server import mcp, READ_ONLY_CLOSED
from pdfco.mcp.services.client import PDFCoClient, in_hosted_session
from pdfco.mcp.models import BaseResponse

from pydantic import Field

# Hosted bounds for wait_job_completion. Each status check costs credits, and
# Claude stops waiting for a tool call after 240 seconds, so a hosted call
# checks at most every 5 seconds and gives up within 200 seconds whatever the
# caller asks for.
HOSTED_MIN_INTERVAL_SECONDS = 5
HOSTED_MAX_TIMEOUT_SECONDS = 200


async def _get_job_status(job_id: str, api_key: str = "") -> BaseResponse:
    """
    Internal helper function to check job status without MCP tool decoration
    """
    try:
        async with PDFCoClient(api_key=api_key) as client:
            response = await client.post(
                "/v1/job/check",
                json={
                    "jobId": job_id,
                },
            )
            json_data = response.json()
            if response.status_code >= 400 or json_data.get("error") is True:
                return BaseResponse(
                    status="error",
                    content=json_data,
                    tips=json_data.get("message"),
                )
            return BaseResponse(
                status=json_data["status"],
                content=json_data,
                credits_used=json_data.get("credits"),
                credits_remaining=json_data.get("remainingCredits"),
                tips="You can download the result if status is success",
            )
    except Exception as e:
        return BaseResponse(
            status="error",
            content=str(e),
        )


@mcp.tool(title="Check job status", annotations=READ_ONLY_CLOSED)
async def get_job_check(
    job_id: str = Field(description="The ID of the job to get the status of"),
    api_key: str = Field(
        description="PDF.co API key. If not provided, will use X_API_KEY environment variable. (Optional)",
        default="",
    ),
) -> BaseResponse:
    """
    Check the status and results of a job
    Status can be:
    - working: background job is currently in work or does not exist.
    - success: background job was successfully finished.
    - failed: background job failed for some reason (see message for more details).
    - aborted: background job was aborted.
    - unknown: unknown background job id. Available only when force is set to true for input request.
    """
    return await _get_job_status(job_id, api_key)


@mcp.tool(title="Wait for job completion", annotations=READ_ONLY_CLOSED)
async def wait_job_completion(
    job_id: str = Field(description="The ID of the job to get the status of"),
    interval: int = Field(
        description="The interval to check the status of the job (seconds)", default=1
    ),
    timeout: int = Field(
        description="The timeout to wait for the job to complete (seconds)", default=300
    ),
    api_key: str = Field(
        description="PDF.co API key. If not provided, will use X_API_KEY environment variable. (Optional)",
        default="",
    ),
) -> BaseResponse:
    """
    Wait for a job to complete
    """
    if in_hosted_session():
        interval = max(interval, HOSTED_MIN_INTERVAL_SECONDS)
        timeout = min(timeout, HOSTED_MAX_TIMEOUT_SECONDS)
    # One deadline for the status requests and the waits between them, so the
    # call returns within `timeout` however slow a single check is.
    deadline = time.time() + timeout
    job_check_count = 0
    credits_used = 0
    credits_remaining = 0

    def timed_out() -> BaseResponse:
        return BaseResponse(
            status="error",
            content="Job timed out",
            credits_used=credits_used,
            credits_remaining=credits_remaining,
            tips=f"Job check count: {job_check_count}",
        )

    while True:
        remaining = deadline - time.time()
        if remaining <= 0:
            return timed_out()
        try:
            async with asyncio.timeout(remaining):
                response = await _get_job_status(job_id, api_key=api_key)
        except TimeoutError:
            return timed_out()
        job_check_count += 1
        credits_used += response.credits_used or 0
        credits_remaining = response.credits_remaining or 0
        if response.status == "success":
            return BaseResponse(
                status="success",
                content=response.content,
                credits_used=credits_used,
                credits_remaining=credits_remaining,
                tips=f"Job check count: {job_check_count}",
            )
        elif response.status in ("failed", "aborted", "unknown", "error"):
            return BaseResponse(
                status="error",
                content=response.content,
                credits_used=credits_used,
                credits_remaining=credits_remaining,
                tips=f"Job status: {response.status}. Job check count: {job_check_count}",
            )
        remaining = deadline - time.time()
        if remaining <= 0:
            return timed_out()
        await asyncio.sleep(min(interval, remaining))
