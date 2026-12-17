"""split() submits again after a busy refusal; submit_split and wait_for_job never do."""

import httpx
import pytest

from hyperapi import SplitInvalidOptionsError, SplitServiceBusyError
from hyperapi.types import AgenticSplitResponse
from tests._helpers import load_fixture, seed_upload

BUSY = "The service is at capacity. Retry later."


def _busy_job(job_id, retry_after=1):
    return httpx.Response(200, json={
        "job_id": job_id, "status": "failed", "request_id": "req-x", "result": None,
        "error": BUSY, "status_code": 503, "error_code": "BACKEND_SATURATED",
        "retry_after_seconds": retry_after,
    })


def _seed_jobs(mock_api, jobs):
    """One submit per entry of `jobs` (job_id -> GET reply); returns the submit route."""
    seed_upload(mock_api, "k")
    ids = list(jobs)
    submit = mock_api.post("/v1/split").mock(side_effect=[
        httpx.Response(202, json={"job_id": j, "status": "pending", "poll_url": f"/v1/jobs/{j}"})
        for j in ids
    ])
    for j, reply in jobs.items():
        mock_api.get(f"/v1/jobs/{j}").mock(return_value=reply)
    return submit


def _done(job_id):
    return httpx.Response(200, json={
        "status": "completed", "result": load_fixture("split_agentic.json"), "request_id": "req-x",
    })


@pytest.fixture
def slept(monkeypatch):
    calls = []
    monkeypatch.setattr("hyperapi.client.time.sleep", lambda s: calls.append(s))
    return calls


def test_split_retries_busy_then_succeeds(mock_api, client, tiny_pdf, slept):
    submit = _seed_jobs(mock_api, {"j1": _busy_job("j1", 1), "j2": _done("j2")})
    r = client.split(tiny_pdf, mode="agentic", poll_timeout=60)
    assert isinstance(r, AgenticSplitResponse)
    assert submit.call_count == 2 and 1 in slept


def test_split_retries_a_busy_submit(mock_api, client, tiny_pdf, slept):
    seed_upload(mock_api, "k")
    submit = mock_api.post("/v1/split").mock(side_effect=[
        httpx.Response(503, headers={"Retry-After": "2"},
                       json={"error": {"code": "BACKEND_SATURATED", "message": BUSY}}),
        httpx.Response(202, json={"job_id": "j2", "status": "pending", "poll_url": "/v1/jobs/j2"}),
    ])
    mock_api.get("/v1/jobs/j2").mock(return_value=_done("j2"))
    assert isinstance(client.split(tiny_pdf, mode="agentic", poll_timeout=60), AgenticSplitResponse)
    assert submit.call_count == 2 and 2 in slept


def test_split_gives_up_after_busy_retries(mock_api, client, tiny_pdf, slept):
    submit = _seed_jobs(mock_api, {f"j{i}": _busy_job(f"j{i}", 1) for i in (1, 2, 3)})
    with pytest.raises(SplitServiceBusyError):
        client.split(tiny_pdf, mode="agentic", poll_timeout=60)
    assert submit.call_count == 3


def test_busy_retries_zero_raises_at_once(mock_api, client, tiny_pdf, slept):
    submit = _seed_jobs(mock_api, {"j1": _busy_job("j1", 1), "j2": _done("j2")})
    with pytest.raises(SplitServiceBusyError):
        client.split(tiny_pdf, mode="agentic", busy_retries=0)
    assert submit.call_count == 1 and 1 not in slept


def test_busy_wait_past_poll_budget_raises(mock_api, client, tiny_pdf, slept):
    submit = _seed_jobs(mock_api, {"j1": _busy_job("j1", 30), "j2": _done("j2")})
    with pytest.raises(SplitServiceBusyError):
        client.split(tiny_pdf, mode="agentic", poll_timeout=5)
    assert submit.call_count == 1 and 30 not in slept


def test_busy_without_retry_after_still_waits(mock_api, client, tiny_pdf, slept):
    submit = _seed_jobs(mock_api, {"j1": _busy_job("j1", None), "j2": _done("j2")})
    client.split(tiny_pdf, mode="agentic", poll_timeout=60)
    assert submit.call_count == 2 and any(s >= 1 for s in slept)


def test_invalid_options_is_not_retried(mock_api, client, tiny_pdf, slept):
    bad = httpx.Response(200, json={
        "job_id": "j1", "status": "failed", "request_id": "req-x", "result": None,
        "error": "options.segment_classes not supported in agentic mode: send the rule as options.document_definition",
        "status_code": 422, "error_code": "INVALID_OPTIONS", "retry_after_seconds": None,
    })
    submit = _seed_jobs(mock_api, {"j1": bad, "j2": _done("j2")})
    with pytest.raises(SplitInvalidOptionsError):
        client.split(tiny_pdf, mode="agentic")
    assert submit.call_count == 1


def test_submit_split_and_wait_never_retry(mock_api, client, tiny_pdf, slept):
    submit = _seed_jobs(mock_api, {"j1": _busy_job("j1", 1), "j2": _done("j2")})
    job = client.submit_split(tiny_pdf, mode="agentic")
    with pytest.raises(SplitServiceBusyError):
        client.wait_for_job(job)
    assert submit.call_count == 1


def test_busy_retry_needs_time_left_after_the_wait(mock_api, client, tiny_pdf, slept):
    # waiting 10 s of a 20 s budget leaves too little for a new job to finish: raise busy instead
    submit = _seed_jobs(mock_api, {"j1": _busy_job("j1", 10), "j2": _done("j2")})
    with pytest.raises(SplitServiceBusyError):
        client.split(tiny_pdf, mode="agentic", poll_timeout=20)
    assert submit.call_count == 1 and 10 not in slept
