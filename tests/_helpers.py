"""Shared test helpers: respx seeding for the upload + submit + poll flow, and fixtures."""

from __future__ import annotations

import json
from pathlib import Path

import httpx

FIXTURES = Path(__file__).parent / "fixtures"


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def seed_upload(mock_api, key):
    """Seed the upload-URL request and the file PUT for document `key`."""
    mock_api.post("/v1/documents/upload").mock(
        return_value=httpx.Response(200, json={
            "document_key": key,
            "upload_url": f"https://s3.local/{key}?sig=x",
            "expires_in": 600,
        }),
    )
    mock_api.put(f"https://s3.local/{key}?sig=x").mock(return_value=httpx.Response(200))


def seed(mock_api, key, op_endpoint, *, job_id, result):
    """Seed upload, a 202 submit on `op_endpoint`, and a completed job carrying `result`."""
    seed_upload(mock_api, key)
    submit = mock_api.post(op_endpoint).mock(
        return_value=httpx.Response(202, json={
            "job_id": job_id, "status": "pending", "poll_url": f"/v1/jobs/{job_id}",
        }),
    )
    mock_api.get(f"/v1/jobs/{job_id}").mock(
        return_value=httpx.Response(200, json={
            "status": "completed", "result": result, "request_id": "req-x",
        }),
    )
    return submit


def seed_completed_job(mock_api, job_id, result):
    """Seed only GET /v1/jobs/<job_id> as completed with `result`."""
    mock_api.get(f"/v1/jobs/{job_id}").mock(
        return_value=httpx.Response(200, json={
            "status": "completed", "result": result, "request_id": "req-x",
        }),
    )


def seed_failed(mock_api, key, op_endpoint, *, job_id, **fields):
    """Seed upload, a 202 submit, and a failed job whose record carries `fields`."""
    seed_upload(mock_api, key)
    submit = mock_api.post(op_endpoint).mock(
        return_value=httpx.Response(202, json={
            "job_id": job_id, "status": "pending", "poll_url": f"/v1/jobs/{job_id}",
        }),
    )
    mock_api.get(f"/v1/jobs/{job_id}").mock(
        return_value=httpx.Response(200, json={
            "job_id": job_id, "status": "failed", "request_id": "req-x", "result": None, **fields,
        }),
    )
    return submit
