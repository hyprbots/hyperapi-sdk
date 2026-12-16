"""Models for values the SDK composes itself (not a single API reply)."""

from __future__ import annotations

from typing import Optional, Union

from typing_extensions import Literal, TypedDict

from ._base import HyperAPIModel
from ._coerce import GenericResponse
from ._generated import ExtractResponse


class ProcessResult(HyperAPIModel):
    """What :py:meth:`HyperAPIClient.process` returns: parse text + the extract reply."""

    ocr: Optional[str] = None
    """The parse leg's OCR text (``None`` if the parse result carried none)."""
    data: Union[ExtractResponse, GenericResponse]
    """The extract leg's full reply; the fields are at ``data.result``."""


# ── Split modes and their options ──────────────────────────────────────────

SplitMode = Literal["default", "nested", "agentic"]
"""The ``mode`` of :py:meth:`HyperAPIClient.split`. Each mode returns its own reply
model: ``SplitResponse``, ``NestedSplitResponse`` or ``AgenticSplitResponse``."""


class DefaultSplitOptions(TypedDict, total=False):
    """``options`` for ``mode="default"``."""

    use_thinking: bool
    """True: the slower, more careful path. Omitted or False: the quick path."""
    segment_classes: dict[str, dict]
    """Class label -> ``{"description": str, "standalone": bool}``. ``standalone`` is
    accepted but not applied today (the reply lists it in ``result.metadata.warnings``)."""
    extend_segment_classes: bool
    """Accepted but not applied today (listed in ``result.metadata.warnings``)."""
    custom_domain_guidelines: dict
    """``domain_name`` (required) and optional ``identifier_patterns``,
    ``binding_patterns``, ``heuristics`` and ``examples`` (``examples`` is accepted
    but not applied today)."""


class NestedSplitClass(TypedDict, total=False):
    """One entry of ``NestedSplitOptions.classes``."""

    name: str
    description: str
    identifier_hint: str


class NestedSplitOptions(TypedDict, total=False):
    """``options`` for ``mode="nested"``."""

    mode: Literal["quick", "thorough"]
    """``quick`` (default) or ``thorough`` (slower)."""
    instructions: str
    classes: list[NestedSplitClass]
    include: list[Literal["pages"]]
    """``["pages"]`` adds one entry per page to the reply."""


class AgenticSplitOptions(TypedDict, total=False):
    """``options`` for ``mode="agentic"``: send ``domain`` or ``document_definition``, not both."""

    domain: Literal["us_tax_returns"]
    document_definition: str
