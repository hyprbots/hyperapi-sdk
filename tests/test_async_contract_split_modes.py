"""Async twin of test_contract_split_modes.py."""

import pytest
import typing_extensions

from hyperapi import AsyncHyperAPIClient
from hyperapi.types import (
    AgenticSplitResponse,
    NestedSplitResponse,
)
from tests._helpers import load_fixture, seed, seed_completed_job


async def test_async_split_nested_returns_nested_model(mock_api, async_client, tiny_pdf):
    submit = seed(mock_api, "doc_n", "/v1/split", job_id="job_n", result=load_fixture("split_nested.json"))
    r = await async_client.split(tiny_pdf, mode="nested")
    assert isinstance(r, NestedSplitResponse)
    assert submit.calls[0].request.url.params["mode"] == "nested"


async def test_async_split_agentic_returns_agentic_model(mock_api, async_client, tiny_pdf):
    seed(mock_api, "doc_a", "/v1/split", job_id="job_a", result=load_fixture("split_agentic.json"))
    assert isinstance(await async_client.split(tiny_pdf, mode="agentic"), AgenticSplitResponse)


@pytest.mark.parametrize(
    ("name", "model"),
    [("split_nested.json", NestedSplitResponse), ("split_agentic.json", AgenticSplitResponse)],
)
async def test_async_wait_for_job_by_id_types_by_marker(mock_api, async_client, name, model):
    seed_completed_job(mock_api, "job_x", load_fixture(name))
    assert isinstance(await async_client.wait_for_job("job_x"), model)


async def test_async_submit_split_job_carries_mode(mock_api, async_client, tiny_pdf):
    seed(mock_api, "doc_j", "/v1/split", job_id="job_j", result={})
    assert (await async_client.submit_split(tiny_pdf, mode="nested")).mode == "nested"


async def test_async_wait_for_jobs_types_each_by_its_mode(mock_api, async_client, tiny_pdf):
    seed(mock_api, "doc_w", "/v1/split", job_id="job_w", result=load_fixture("split_agentic.json"))
    job = await async_client.submit_split(tiny_pdf, mode="agentic")
    (r,) = await async_client.wait_for_jobs([job])
    assert isinstance(r, AgenticSplitResponse)


def test_async_split_overloads_register():
    assert len(typing_extensions.get_overloads(AsyncHyperAPIClient.split)) == 4
