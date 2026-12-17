"""Async twin: typed 422 / 413 / busy errors for split; every one is still a SplitError."""


import httpx
import pytest

from hyperapi import (
    DocumentTooLargeError,
    InvalidOptionsError,
    SplitDocumentTooLargeError,
    SplitError,
    SplitInvalidOptionsError,
    SplitServiceBusyError,
)
from tests._helpers import seed_failed, seed_upload

UNSUPPORTED = "options.segment_classes not supported in agentic mode: send the rule as options.document_definition"
TOO_MANY = "too many pages (121): agentic split takes at most 120 pages"
BUSY = "The service is at capacity. Retry later."


async def test_async_job_invalid_options_is_typed(mock_api, async_client, tiny_pdf):
    seed_failed(mock_api, "k1", "/v1/split", job_id="j1", error=UNSUPPORTED,
                status_code=422, error_code="INVALID_OPTIONS", retry_after_seconds=None)
    with pytest.raises(SplitInvalidOptionsError) as ei:
        await async_client.split(tiny_pdf, mode="agentic")
    assert isinstance(ei.value, InvalidOptionsError) and ei.value.status_code == 422


async def test_async_submit_413_is_too_large(mock_api, async_client, tiny_pdf):
    seed_upload(mock_api, "k4")
    mock_api.post("/v1/split").mock(return_value=httpx.Response(
        413, json={"error": {"code": "PAYLOAD_TOO_LARGE", "message": TOO_MANY}}))
    with pytest.raises(SplitDocumentTooLargeError) as ei:
        await async_client.split(tiny_pdf, mode="agentic")
    assert isinstance(ei.value, DocumentTooLargeError)


async def test_async_busy_job_is_service_busy(mock_api, async_client, tiny_pdf):
    seed_failed(mock_api, "k5", "/v1/split", job_id="j5", error=BUSY,
                status_code=503, error_code="BACKEND_SATURATED", retry_after_seconds=30)
    with pytest.raises(SplitServiceBusyError) as ei:
        await async_client.split(tiny_pdf, mode="agentic", busy_retries=0)
    assert ei.value.retry_after == 30


async def test_async_submit_503_busy_reads_retry_after_header(mock_api, async_client, tiny_pdf):
    seed_upload(mock_api, "k6")
    mock_api.post("/v1/split").mock(return_value=httpx.Response(
        503, headers={"Retry-After": "30"},
        json={"error": {"code": "BACKEND_SATURATED", "message": BUSY}}))
    with pytest.raises(SplitServiceBusyError) as ei:
        await async_client.split(tiny_pdf, mode="agentic", busy_retries=0)
    assert ei.value.retry_after == 30


async def test_async_busy_job_without_code_is_plain_split_error(mock_api, async_client, tiny_pdf):
    seed_failed(mock_api, "k7", "/v1/split", job_id="j7", error="busy",
                status_code=None, error_code=None, retry_after_seconds=None)
    with pytest.raises(SplitError) as ei:
        await async_client.split(tiny_pdf, mode="agentic")
    assert type(ei.value) is SplitError

