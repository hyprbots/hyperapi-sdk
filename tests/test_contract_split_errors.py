"""Typed 422 / 413 / busy errors for split; every one is still a SplitError."""

import pickle

import httpx
import pytest

from hyperapi import (
    ClassifyError,
    DocumentTooLargeError,
    InvalidOptionsError,
    ServiceBusyError,
    SplitDocumentTooLargeError,
    SplitError,
    SplitInvalidOptionsError,
    SplitServiceBusyError,
)
from tests._helpers import seed_failed, seed_upload

NOT_BOTH = "send options.domain or options.document_definition, not both"
TOO_MANY = "too many pages (121): agentic split takes at most 120 pages"
BUSY = "The service is at capacity. Retry later."


def test_job_invalid_options_is_split_and_options_error(mock_api, client, tiny_pdf):
    seed_failed(mock_api, "k1", "/v1/split", job_id="j1", error=NOT_BOTH,
                status_code=422, error_code="INVALID_OPTIONS", retry_after_seconds=None)
    with pytest.raises(SplitInvalidOptionsError) as ei:
        client.split(tiny_pdf, mode="agentic",
                     options={"domain": "us_tax_returns", "document_definition": "x"})
    e = ei.value
    assert isinstance(e, SplitError) and isinstance(e, InvalidOptionsError)
    assert e.status_code == 422 and e.code == "INVALID_OPTIONS" and "not both" in str(e)


def test_submit_422_invalid_options_is_typed(mock_api, client, tiny_pdf):
    seed_upload(mock_api, "k2")
    mock_api.post("/v1/split").mock(return_value=httpx.Response(
        422, json={"error": {"code": "INVALID_OPTIONS", "message": NOT_BOTH}}))
    with pytest.raises(SplitInvalidOptionsError) as ei:
        client.split(tiny_pdf, mode="agentic")
    assert ei.value.status_code == 422 and isinstance(ei.value, SplitError)


def test_job_too_many_pages_is_too_large(mock_api, client, tiny_pdf):
    seed_failed(mock_api, "k3", "/v1/split", job_id="j3", error=TOO_MANY,
                status_code=413, error_code="PAYLOAD_TOO_LARGE", retry_after_seconds=None)
    with pytest.raises(SplitDocumentTooLargeError) as ei:
        client.split(tiny_pdf, mode="agentic")
    assert isinstance(ei.value, SplitError) and isinstance(ei.value, DocumentTooLargeError)
    assert "120 pages" in str(ei.value)


def test_submit_413_is_too_large(mock_api, client, tiny_pdf):
    seed_upload(mock_api, "k4")
    mock_api.post("/v1/split").mock(return_value=httpx.Response(
        413, json={"error": {"code": "PAYLOAD_TOO_LARGE", "message": TOO_MANY}}))
    with pytest.raises(SplitDocumentTooLargeError) as ei:
        client.split(tiny_pdf, mode="agentic")
    assert ei.value.status_code == 413


def test_busy_job_is_service_busy_with_retry_after(mock_api, client, tiny_pdf):
    seed_failed(mock_api, "k5", "/v1/split", job_id="j5", error=BUSY,
                status_code=503, error_code="BACKEND_SATURATED", retry_after_seconds=30)
    with pytest.raises(SplitServiceBusyError) as ei:
        client.split(tiny_pdf, mode="agentic", busy_retries=0)
    assert ei.value.retry_after == 30 and isinstance(ei.value, SplitError)
    assert isinstance(ei.value, ServiceBusyError)


def test_submit_503_busy_reads_retry_after_header(mock_api, client, tiny_pdf):
    seed_upload(mock_api, "k6")
    mock_api.post("/v1/split").mock(return_value=httpx.Response(
        503, headers={"Retry-After": "30"},
        json={"error": {"code": "BACKEND_SATURATED", "message": BUSY}}))
    with pytest.raises(SplitServiceBusyError) as ei:
        client.split(tiny_pdf, mode="agentic", busy_retries=0)
    assert ei.value.retry_after == 30


def test_busy_error_survives_pickle():
    e = SplitServiceBusyError(BUSY, status_code=503, code="BACKEND_SATURATED", retry_after=30)
    back = pickle.loads(pickle.dumps(e))
    assert type(back) is SplitServiceBusyError and back.retry_after == 30 and back.code == "BACKEND_SATURATED"


def test_old_router_busy_job_is_plain_split_error(mock_api, client, tiny_pdf):
    submit = seed_failed(mock_api, "k7", "/v1/split", job_id="j7",
                         error="Wrapper service split:agentic queue full after 2 retries: {}",
                         status_code=None, error_code=None, retry_after_seconds=None)
    with pytest.raises(SplitError) as ei:
        client.split(tiny_pdf, mode="agentic")
    assert type(ei.value) is SplitError
    assert submit.call_count == 1


def test_classify_422_keeps_classify_error(mock_api, client, tiny_pdf):
    seed_failed(mock_api, "k8", "/v1/classify", job_id="j8", error="bad label",
                status_code=422, error_code="INVALID_OPTIONS", retry_after_seconds=None)
    with pytest.raises(ClassifyError) as ei:
        client.classify(tiny_pdf)
    assert type(ei.value) is ClassifyError
