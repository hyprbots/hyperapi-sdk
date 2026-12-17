"""split(mode=...) returns the reply model of that mode; a reply fetched by id is typed by its marker."""

import pytest
import typing_extensions

from hyperapi import HyperAPIClient
from hyperapi.types import (
    AgenticSplitOptions,
    AgenticSplitResponse,
    GenericResponse,
    NestedSplitResponse,
    SplitResponse,
)
from tests._helpers import load_fixture, seed, seed_completed_job


def test_split_nested_returns_nested_model(mock_api, client, tiny_pdf):
    submit = seed(mock_api, "doc_n", "/v1/split", job_id="job_n", result=load_fixture("split_nested.json"))
    r = client.split(tiny_pdf, mode="nested", options={"mode": "quick"})
    assert isinstance(r, NestedSplitResponse)
    assert submit.calls[0].request.url.params["mode"] == "nested"


def test_split_agentic_returns_agentic_model(mock_api, client, tiny_pdf):
    submit = seed(mock_api, "doc_a", "/v1/split", job_id="job_a", result=load_fixture("split_agentic.json"))
    r = client.split(tiny_pdf, mode="agentic", options={"document_definition": "One document per form."})
    assert isinstance(r, AgenticSplitResponse)
    assert submit.calls[0].request.url.params["mode"] == "agentic"


def test_agentic_options_offer_only_document_definition():
    # agentic mode takes one public option: the caller's own rule in plain language
    assert set(AgenticSplitOptions.__annotations__) == {"document_definition"}


def test_split_default_still_returns_split_response(mock_api, client, tiny_pdf):
    seed(mock_api, "doc_d", "/v1/split", job_id="job_d", result=load_fixture("split_default.json"))
    assert isinstance(client.split(tiny_pdf), SplitResponse)


def test_agentic_mode_types_a_reply_without_marker(mock_api, client, tiny_pdf):
    # a cached reply from before the marker existed: the mode the SDK sent decides
    raw = load_fixture("split_agentic.json")
    del raw["result"]["metadata"]
    seed(mock_api, "doc_a0", "/v1/split", job_id="job_a0", result=raw)
    assert isinstance(client.split(tiny_pdf, mode="agentic"), AgenticSplitResponse)


@pytest.mark.parametrize(
    ("name", "model"),
    [("split_nested.json", NestedSplitResponse), ("split_agentic.json", AgenticSplitResponse),
     ("split_default.json", SplitResponse)],
)
def test_wait_for_job_by_id_types_by_marker(mock_api, client, name, model):
    seed_completed_job(mock_api, "job_x", load_fixture(name))
    assert isinstance(client.wait_for_job("job_x"), model)


def test_reply_without_marker_by_id_does_not_raise(mock_api, client):
    raw = load_fixture("split_agentic.json")
    del raw["result"]["metadata"]
    seed_completed_job(mock_api, "job_x", raw)
    r = client.wait_for_job("job_x")
    assert isinstance(r, (SplitResponse, GenericResponse))
    assert r["result"]["segmentation"]["splits"][0]["start_page"] >= 1


def test_unknown_mode_types_by_marker(mock_api, client, tiny_pdf):
    seed(mock_api, "doc_u", "/v1/split", job_id="job_u", result=load_fixture("split_default.json"))
    assert isinstance(client.split(tiny_pdf, mode="agentik"), SplitResponse)


def test_submit_split_job_carries_mode(mock_api, client, tiny_pdf):
    seed(mock_api, "doc_j", "/v1/split", job_id="job_j", result={})
    assert client.submit_split(tiny_pdf, mode="agentic").mode == "agentic"
    assert client.submit_split(tiny_pdf).mode == "default"


def test_wait_for_jobs_types_each_by_its_mode(mock_api, client, tiny_pdf):
    seed(mock_api, "doc_w", "/v1/split", job_id="job_w", result=load_fixture("split_nested.json"))
    job = client.submit_split(tiny_pdf, mode="nested")
    (r,) = client.wait_for_jobs([job])
    assert isinstance(r, NestedSplitResponse)


def test_split_overloads_register():
    assert len(typing_extensions.get_overloads(HyperAPIClient.split)) == 4
