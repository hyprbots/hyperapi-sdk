"""Typed split replies: one model per mode, validated against trimmed real replies."""

import json
from pathlib import Path

import pytest

from hyperapi.types import (
    AgenticSplitResponse,
    JobEnvelope,
    NestedSplitResponse,
    SplitResponse,
)
from hyperapi.types._coerce import coerce

FIXTURES = Path(__file__).parent / "fixtures"


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def env(result: dict) -> dict:
    """A minimal completed split reply around `result`."""
    return {
        "status": "success",
        "request_id": "r",
        "task": "split",
        "model_used": "HyperLM",
        "cached": False,
        "result": result,
        "ocr_text": "",
        "duration_ms": 1,
        "metadata": {"pages": 1},
    }


def test_default_fixture_is_split_response(caplog):
    r = coerce(SplitResponse, load("split_default.json"))
    assert isinstance(r, SplitResponse) and "response_model_mismatch" not in caplog.text
    assert r.result.metadata["version"] == "split-legacy/1"
    assert r.result.segmentation.splits[0].confidence is None


def test_nested_fixture_is_typed_tree(caplog):
    r = coerce(NestedSplitResponse, load("split_nested.json"))
    assert isinstance(r, NestedSplitResponse) and "response_model_mismatch" not in caplog.text
    d = r.result.documents[0]
    assert d.class_ == d["class"] and r.result.version == "split-nested/1"
    assert isinstance(r.result.pages[0].repaired, bool)
    assert any(len(x.documents) for x in r.result.documents)  # the fixture keeps one child
    child = r.result.documents[1].documents[0]
    assert child.parent == r.result.documents[1].id and child.depth == 1


def test_agentic_fixture_is_typed(caplog):
    r = coerce(AgenticSplitResponse, load("split_agentic.json"))
    assert isinstance(r, AgenticSplitResponse) and "response_model_mismatch" not in caplog.text
    s = r.result.segmentation.splits[0]
    assert s.split_label == "document" and 0 <= s.confidence <= 1
    assert r.result.metadata["version"] == "split-agentic/1"


@pytest.mark.parametrize("model", [SplitResponse, NestedSplitResponse, AgenticSplitResponse])
def test_every_mode_accepts_not_required(model, caplog):
    r = coerce(model, env({"not_required": True, "reason": "single page"}))
    assert isinstance(r, model) and "response_model_mismatch" not in caplog.text
    assert r.result.not_required is True


def test_new_fields_are_kept():
    raw = load("split_nested.json")
    raw["result"]["documents"][0]["new_field"] = 1
    assert coerce(NestedSplitResponse, raw).result.documents[0]["new_field"] == 1


@pytest.mark.parametrize(
    ("name", "model"),
    [
        ("split_default.json", SplitResponse),
        ("split_nested.json", NestedSplitResponse),
        ("split_agentic.json", AgenticSplitResponse),
    ],
)
def test_job_envelope_picks_the_split_model(name, model):
    job = coerce(
        JobEnvelope,
        {
            "job_id": "j",
            "status": "completed",
            "request_id": "r",
            "created_at": 1.0,
            "completed_at": 2.0,
            "filename": None,
            "endpoint": "/v1/split",
            "document_key": None,
            "source": "api",
            "is_test": True,
            "error": None,
            "status_code": None,
            "retry_after_seconds": None,
            "result": load(name),
        },
    )
    assert isinstance(job, JobEnvelope)
    assert type(job.result) is model


def test_default_split_options_types_match_the_api():
    # segment_classes maps a label to {description, standalone}; extend_segment_classes is a flag
    import typing_extensions

    from hyperapi.types import DefaultSplitOptions

    hints = typing_extensions.get_type_hints(DefaultSplitOptions)
    assert hints["segment_classes"] == dict[str, dict]
    assert hints["extend_segment_classes"] is bool


def test_agentic_models_have_stable_public_names():
    import hyperapi.types as t

    assert "Metadata" not in t.__all__ and "Segmentation1" not in t.__all__
    assert t.AgenticSplitResult.model_fields["segmentation"].annotation is t.AgenticSegmentation
    assert "AgenticSplitMetadata" in t.__all__
    assert "Segmentation" in t.__all__  # a 0.8.0 name; it stays
