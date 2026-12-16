"""HyperAPI Async Client.

Async-native twin of :class:`hyperapi.client.HyperAPIClient`. The HTTP contract
is identical (submit + poll, same envelopes, same error mapping); the only
difference is that every public method is a coroutine and the polling loop
yields to the event loop via ``asyncio.sleep`` instead of blocking the thread
with ``time.sleep``.

Use this client when your code already runs inside an event loop:

* FastAPI / Starlette / aiohttp request handlers
* LLM agent loops that interleave HyperAPI with other ``await`` calls
* Discord / Slack / Telegram bots
* High-concurrency processors that fan out with ``asyncio.gather``

For batch scripts, Airflow tasks, Celery workers, and Jupyter notebooks the
sync :class:`hyperapi.client.HyperAPIClient` is the right choice — async adds
boilerplate without benefit in those contexts.

Quickstart
==========

::

    import asyncio
    from hyperapi import AsyncHyperAPIClient

    async def main():
        async with AsyncHyperAPIClient(api_key="hk_live_…") as client:
            result = await client.extract("invoice.pdf")
            print(result["result"])

    asyncio.run(main())

Inside FastAPI::

    from fastapi import FastAPI, UploadFile
    from hyperapi import AsyncHyperAPIClient

    app = FastAPI()
    client = AsyncHyperAPIClient()  # reads HYPERAPI_KEY from env

    @app.post("/extract")
    async def extract(file: UploadFile):
        # Save UploadFile to a tmp path, then:
        return await client.extract(tmp_path)

    @app.on_event("shutdown")
    async def shutdown():
        await client.aclose()
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
import time
import uuid
import warnings
from pathlib import Path
from typing import Any, Literal

from typing_extensions import overload
from collections.abc import Awaitable, Callable, Iterable

import httpx

# Reuse the sync client's pure helpers + constants + Job + op→error registry.
# Importing rather than duplicating keeps the two clients behaviorally aligned
# and means bug fixes in error parsing / scrubbing land in both.
from .client import (
    CONTENT_TYPES,
    ExtractCategory,
    Job,
    ParseMode,
    _DEFAULT_POLL_INTERVAL_S,
    _DEFAULT_POLL_MAX_TRANSIENT_RETRIES,
    _DEFAULT_POLL_TIMEOUT_S,
    _DEFAULT_POLL_TRANSIENT_RETRY_DELAY_S,
    _DEFAULT_MAX_PAGE_BYTES,
    _DEFAULT_TIMEOUT,
    _OP_TO_ERROR,
    _TRANSFER_CONCURRENCY,
    _cancelled_job_error,
    _check_download_reply,
    _check_page_cap,
    _check_server_url,
    _typed_result,
    _typed_error,
    _busy_wait,
    _retry_after_header,
    _next_presigned_hop,
    _clean_api_key,
    _download_transport_error,
    _error_fields,
    _json_object,
    _load_schema,
    _page_targets,
    _parse_ocr_text,
    _page_too_large,
    _parse_params,
    _partial_path,
    _path_id,
    _rate_limit_error_from,
    _rate_limit_wait,
    _regular_file,
    _request_id_of,
    _resolve_base_url,
    _transient_delay,
    _server_message,
)
from .types import (
    BatchCreateResponse,
    BatchListResponse,
    BatchStatusResponse,
    AgenticSplitOptions,
    AgenticSplitResponse,
    ClassifyResponse,
    DefaultSplitOptions,
    ExtractResponse,
    GenericResponse,
    HyperAPIModel,
    JobEnvelope,
    NestedSplitOptions,
    NestedSplitResponse,
    ParseResponse,
    ProcessResult,
    RecentJob,
    RedactResponse,
    SplitMode,
    SplitResponse,
    UploadLimits,
)
from .types._coerce import coerce
from .exceptions import (
    AuthenticationError,
    DocumentUploadError,
    HyperAPIError,
    JobTimeoutError,
    RateLimitError,
    ServiceBusyError,
    _strip_api_key,
)


logger = logging.getLogger("hyperapi")


async def _bounded_map(
    fn: Callable[..., Awaitable[Any]], items: Iterable[Any], limit: int
) -> list[Any]:
    """``await fn(item)`` for every item, at most ``limit`` at once, in input order.

    Each coroutine is created only once a slot is free, so nothing is left
    un-awaited when the rest are cancelled. On the first failure the remaining
    tasks are cancelled (and drained), so a failed batch upload or page
    download does not keep transferring after the caller has its exception.
    """
    sem = asyncio.Semaphore(limit)

    async def _run(item: Any) -> Any:
        async with sem:
            return await fn(item)

    tasks = [asyncio.ensure_future(_run(item)) for item in items]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


@contextlib.asynccontextmanager
async def _stream_presigned_get(client: httpx.AsyncClient, url: str, *, base_url: str):
    """Async twin of ``client._stream_presigned_get``: every redirect hop is
    checked for https before it is requested."""
    resp = await client.send(
        client.build_request("GET", url), stream=True, follow_redirects=False
    )
    try:
        hops = 0
        while resp.next_request is not None:
            hops += 1
            nxt = _next_presigned_hop(resp, hops, base_url=base_url)
            await resp.aclose()
            resp = await client.send(nxt, stream=True, follow_redirects=False)
        yield resp
    finally:
        await resp.aclose()

class AsyncHyperAPIClient:
    """Async client for the HyperAPI document intelligence platform.

    Mirrors :class:`hyperapi.client.HyperAPIClient` one-to-one — same
    constructor signature, same method names, same return shapes, same typed
    exceptions. Pick this client when your runtime is async (FastAPI, agent
    loops, asyncio-based services); otherwise use the sync client.

    Lifecycle
    ---------
    The underlying :class:`httpx.AsyncClient` holds a connection pool that
    must be released. Use as an async context manager::

        async with AsyncHyperAPIClient() as client:
            ...

    Or close manually::

        client = AsyncHyperAPIClient()
        try:
            ...
        finally:
            await client.aclose()

    Concurrency
    -----------
    A single ``AsyncHyperAPIClient`` instance can be shared across many
    concurrent ``asyncio.gather`` operations — ``httpx.AsyncClient`` is
    coroutine-safe. Construct one client per application, not per request.
    """

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float = _DEFAULT_TIMEOUT,
        *,
        poll_interval: float = _DEFAULT_POLL_INTERVAL_S,
        poll_timeout: float = _DEFAULT_POLL_TIMEOUT_S,
        poll_max_transient_retries: int = _DEFAULT_POLL_MAX_TRANSIENT_RETRIES,
        poll_transient_retry_delay: float = _DEFAULT_POLL_TRANSIENT_RETRY_DELAY_S,
    ):
        """Initialize an async HyperAPI client.

        Args mirror :class:`hyperapi.client.HyperAPIClient` exactly — see
        that class for full descriptions.
        """
        self._api_key = _clean_api_key(api_key or os.environ.get("HYPERAPI_KEY"))

        self.base_url = _resolve_base_url(base_url)
        self.timeout = timeout
        self._poll_interval = poll_interval
        self._poll_timeout = poll_timeout
        self._poll_max_transient_retries = poll_max_transient_retries
        self._poll_transient_retry_delay = poll_transient_retry_delay

        from . import __version__  # local import to avoid circular at module load

        py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
        # Note the "-async" suffix in the User-Agent so server-side analytics can
        # distinguish sync vs async client usage without sniffing other signals.
        self._user_agent = (
            f"hyperapi-sdk-python/{__version__}-async "
            f"(httpx/{httpx.__version__}; Python/{py_ver})"
        )
        self._client = httpx.AsyncClient(
            timeout=timeout,
            headers={"User-Agent": self._user_agent},
        )

    @property
    def api_key(self) -> str:
        """The API key this client sends (read-only; whitespace-stripped)."""
        return self._api_key

    # ── Repr ─────────────────────────────────────────────────────────────

    def __repr__(self) -> str:
        tail = self._api_key[-4:]
        return (
            f"AsyncHyperAPIClient(api_key='hk_***{tail}', base_url='{self.base_url}')"
        )

    # ── Headers ──────────────────────────────────────────────────────────

    def _get_headers(self, *, async_mode: bool = False) -> dict[str, str]:
        """Per-request headers. Generates a fresh X-Request-ID per call.

        ``async_mode`` here refers to the HTTP-contract flag (``X-Async: true``)
        that tells the server to return a job handle, not Python's async/await.
        """
        headers = {
            "X-API-Key": self._api_key,
            "X-Request-ID": str(uuid.uuid4()),
        }
        if async_mode:
            headers["X-Async"] = "true"
        return headers

    # ── Path helpers ─────────────────────────────────────────────────────

    def _resolve_path(
        self,
        file_path: str | Path | None,
        image_path: str | Path | None = None,
    ) -> Path:
        """Resolve and validate file path."""
        raw = file_path or image_path
        if raw is None:
            raise ValueError("file_path is required")
        path = Path(raw)
        if not path.exists():
            raise FileNotFoundError(f"File not found: {path}")
        return path

    # ── Upload ───────────────────────────────────────────────────────────

    async def upload_document(
        self,
        file_path: str | Path,
        content_type: str | None = None,
    ) -> str:
        """Upload a document via the presigned-URL flow and return its document_key.

        Two awaits under the hood: a presigned-URL fetch and the direct upload
        PUT. The returned ``document_key`` is reusable across subsequent
        inference calls without re-uploading.

        Raises:
            FileNotFoundError: If the file does not exist.
            ValueError: If the path is not a regular file (a directory, pipe or device).
            AuthenticationError: 401 from the server.
            DocumentUploadError: Any other failure on the upload-URL request or the file upload,
                including a presigned URL that is not https.
        """
        path = _regular_file(file_path)

        if content_type is None:
            content_type = CONTENT_TYPES.get(
                path.suffix.lower(), "application/octet-stream"
            )

        headers = self._get_headers()
        request_id = headers["X-Request-ID"]

        # Send the file size so the server can pre-flight the size limit and
        # reject oversized files with a 413 here, before the upload, instead of
        # failing later at the PUT. Best-effort: skipped if stat() fails.
        body: dict[str, object] = {"filename": path.name, "content_type": content_type}
        try:
            body["content_length"] = path.stat().st_size
        except OSError:
            pass

        # Step 1 — request an authenticated presigned upload URL.
        try:
            resp = await self._client.post(
                f"{self.base_url}/v1/documents/upload",
                json=body,
                headers=headers,
            )
        except httpx.RequestError as e:
            raise DocumentUploadError(
                f"Failed to get upload URL: {e}", request_id=request_id
            ) from None

        self._raise_for_known_status(
            resp,
            request_id=request_id,
            error_cls=DocumentUploadError,
            op_name="upload",
        )
        if resp.status_code != 200:
            raise DocumentUploadError(
                _server_message(resp, "Upload URL request failed"),
                status_code=resp.status_code,
                request_id=_request_id_of(resp, request_id),
            )

        upload_data = _json_object(
            resp,
            request_id=_request_id_of(resp, request_id),
            error_cls=DocumentUploadError,
            required=("document_key", "upload_url"),
            what="upload-URL",
        )
        document_key = upload_data["document_key"]
        upload_url = upload_data["upload_url"]
        _check_server_url(
            upload_url,
            base_url=self.base_url,
            what="presigned upload URL",
            error_cls=DocumentUploadError,
        )

        # Step 2 — upload bytes directly to object storage using the signed URL.
        # The file is read in a worker thread so the event loop keeps running.
        file_bytes = await asyncio.to_thread(path.read_bytes)
        try:
            s3_resp = await self._client.put(
                upload_url,
                content=file_bytes,
                headers={
                    "Content-Type": content_type,
                    "x-amz-server-side-encryption": "AES256",
                },
            )
        except httpx.RequestError as e:
            raise DocumentUploadError(
                f"Upload failed: {e}", request_id=request_id
            ) from None

        if s3_resp.status_code not in (200, 204):
            raise DocumentUploadError(
                f"Upload failed (status {s3_resp.status_code}).",
                status_code=s3_resp.status_code,
                request_id=request_id,
            )

        logger.info(
            "document_uploaded",
            extra={"request_id": request_id, "document_key": document_key},
        )
        return document_key

    # ── Limits ───────────────────────────────────────────────────────────

    async def get_limits(self) -> UploadLimits:
        """This key's per-task ceilings (``GET /v1/limits``) — a pure read.

        Limits vary by plan, so pre-flight against this rather than hard-coding
        a number. The response is::

            {
              "max_upload_bytes": int,            # what upload itself admits
              "parse_fast":      {"max_bytes": int, "max_pages": int | None},
              "parse_advanced":  {"max_bytes": int, "max_pages": int | None},
              "bulk_parse":      {...},            # only when offered to you
              "extract_fast":    {...},
              "extract_advanced":{...},            # only when offered to you
              "classify":        {...},
              "split":           {...},
              "redact":          {"max_bytes": int, "max_pages": int | None,
                                  "urls_max_pages": int | None}
            }

        ``max_pages`` is ``None`` where the task does not reject on page
        count. The optional blocks (``bulk_parse``, ``extract_advanced``) are
        absent when that mode is not available to this key — absent means
        "not offered", never "unlimited". Likewise ``redact.urls_max_pages``
        is present only while ``output="urls"`` is accepted; its presence is
        the feature detection for that mode (see :py:meth:`submit_redact`).

        Returns:
            The decoded JSON body as a dict.

        Raises:
            AuthenticationError: 401 (bad key).
            RateLimitError: 429.
            HyperAPIError: Any other ≥400, or a malformed body.
        """
        headers = self._get_headers()
        request_id = headers["X-Request-ID"]

        try:
            resp = await self._client.get(
                f"{self.base_url}/v1/limits", headers=headers
            )
        except httpx.RequestError as e:
            raise HyperAPIError(f"Limits request failed: {e}", request_id=request_id) from None

        rid = _request_id_of(resp, request_id)
        if resp.status_code == 401:
            raise AuthenticationError(
                "Invalid API key.", status_code=401, request_id=rid
            )
        if resp.status_code == 429:
            raise _rate_limit_error_from(resp, rid)
        if resp.status_code >= 400:
            raise HyperAPIError(
                _server_message(resp, f"Limits request failed (HTTP {resp.status_code})"),
                status_code=resp.status_code,
                request_id=rid,
                **_error_fields(resp),
            )
        try:
            body = resp.json()
            if not isinstance(body, dict):
                raise TypeError(f"body is {type(body).__name__}, expected object")
            return coerce(UploadLimits, body)
        except (json.JSONDecodeError, ValueError, TypeError) as e:
            raise HyperAPIError(
                f"Malformed limits response: {e}",
                status_code=200,
                request_id=rid,
            ) from e

    # ── HTTP error classification ────────────────────────────────────────

    def _raise_for_known_status(
        self,
        resp: httpx.Response,
        *,
        request_id: str | None,
        error_cls: type,
        op_name: str,
    ) -> None:
        """Raise the appropriate typed exception for well-known HTTP statuses.

        Returns silently for 200/202 (success) and any other status that the
        caller wants to handle explicitly. Mirrors the sync client's mapping
        byte-for-byte.
        """
        sc = resp.status_code
        rid = _request_id_of(resp, request_id)

        if sc == 401:
            # Same env-aware behavior as the sync client: reference self.base_url
            # so customers on staging / on-prem aren't pointed at the prod dashboard.
            raise AuthenticationError(
                f"Invalid API key for {self.base_url}. "
                "Check your HyperAPI dashboard for the correct key.",
                status_code=401,
                request_id=rid,
            )
        if sc == 402:
            raise error_cls(
                f"Insufficient credits for {self.base_url}. "
                "Add credits via your HyperAPI dashboard.",
                status_code=402,
                request_id=rid,
                **_error_fields(resp),
            )
        if sc == 429:
            raise _rate_limit_error_from(resp, rid)
        if sc == 413:
            # Two different refusals share this status. On the upload endpoint
            # it is the file-size ceiling (error_cls is DocumentUploadError
            # there). On an operation endpoint it is that operation's page
            # cap, so it is raised as the operation's own error class.
            fallback = (
                "File exceeds upload size limit"
                if error_cls is DocumentUploadError
                else f"Document exceeds the page or size limit for {op_name}"
            )
            raise _typed_error(
                error_cls,
                _server_message(resp, fallback),
                status_code=413,
                request_id=rid,
                **_error_fields(resp),
            )
        if sc == 415:
            raise DocumentUploadError(
                _server_message(resp, "Unsupported file type"),
                status_code=415,
                request_id=rid,
                **_error_fields(resp),
            )
        if sc == 408:
            raise error_cls(
                _server_message(resp, "Service deadline exceeded"),
                status_code=408,
                request_id=rid,
                **_error_fields(resp),
            )
        if sc == 403:
            raise HyperAPIError(
                _server_message(resp, "Forbidden"),
                status_code=403,
                request_id=rid,
                **_error_fields(resp),
            )

    # ── Async submission (X-Async: true) ─────────────────────────────────

    async def _submit_via_path(
        self,
        endpoint: str,
        op_name: str,
        file_path: Path,
        *,
        params: dict[str, Any],
        use_presigned: bool,
        force_refresh: bool = False,
        data: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Job:
        """Submit a pipeline op asynchronously. Returns a Job handle.

        ``force_refresh=True`` adds ``?force_refresh=true``, which makes the
        API reprocess the document instead of returning the stored result
        (results are kept for 24 hours). Without it an identical (document +
        task + params) returns the STORED result, so a retry can look like a
        no-op. Only send it when the caller explicitly asked to re-run: a
        reprocess is billed at full price, where a stored result costs nothing.

        Omitted entirely when False so an ordinary request is byte-identical to
        before this parameter existed.

        ``data`` carries extra form fields beyond ``document_key`` (e.g. redact's
        ``pii_config``), sent in the form body alongside ``document_key``.

        The op always uploads via the upload-URL flow: the API has no
        direct-upload path and only accepts a ``document_key``. ``use_presigned``
        is retained for backward compatibility; ``use_presigned=False`` emits a
        ``DeprecationWarning`` and falls back to the presigned flow.
        """
        request_timeout = timeout or self.timeout
        error_cls = _OP_TO_ERROR[op_name]
        content_type = CONTENT_TYPES.get(
            file_path.suffix.lower(), "application/octet-stream"
        )
        headers = self._get_headers(async_mode=True)
        request_id = headers["X-Request-ID"]
        extra_form = data or {}

        if not use_presigned:
            warnings.warn(
                "use_presigned=False is no longer supported: the API has no "
                "direct-upload path and only accepts a presigned document_key. "
                "Falling back to the presigned upload flow.",
                DeprecationWarning,
                stacklevel=2,
            )

        try:
            document_key = await self.upload_document(
                file_path, content_type=content_type
            )
            response = await self._client.post(
                f"{self.base_url}{endpoint}",
                data={"document_key": document_key, **extra_form},
                params={**params, "force_refresh": "true"} if force_refresh else params,
                headers=headers,
                timeout=request_timeout,
            )
        except httpx.TimeoutException:
            raise error_cls(
                "Request timed out",
                status_code=504,
                request_id=request_id,
            ) from None
        except httpx.RequestError as e:
            raise error_cls(f"Request failed: {e}", request_id=request_id) from None

        self._raise_for_known_status(
            response, request_id=request_id, error_cls=error_cls, op_name=op_name
        )
        if response.status_code not in (200, 202):
            raise _typed_error(
                error_cls,
                _server_message(response, f"{op_name} submission failed"),
                status_code=response.status_code,
                request_id=_request_id_of(response, request_id),
                retry_after=_retry_after_header(response),
                **_error_fields(response),
            )

        return self._job_from_envelope(
            self._submit_reply(response, request_id, error_cls, op_name), op=op_name
        )

    async def _submit_via_doc_key(
        self,
        endpoint: str,
        op_name: str,
        document_key: str,
        *,
        params: dict[str, Any],
        timeout: float | None = None,
    ) -> Job:
        """Submit a pipeline op asynchronously when the document_key is already
        in hand (used by ``process()`` to share one upload between parse + extract)."""
        request_timeout = timeout or self.timeout
        error_cls = _OP_TO_ERROR[op_name]
        headers = self._get_headers(async_mode=True)
        request_id = headers["X-Request-ID"]

        try:
            response = await self._client.post(
                f"{self.base_url}{endpoint}",
                data={"document_key": document_key},
                params=params,
                headers=headers,
                timeout=request_timeout,
            )
        except httpx.TimeoutException:
            raise error_cls(
                "Request timed out", status_code=504, request_id=request_id
            ) from None
        except httpx.RequestError as e:
            raise error_cls(f"Request failed: {e}", request_id=request_id) from None

        self._raise_for_known_status(
            response, request_id=request_id, error_cls=error_cls, op_name=op_name
        )
        if response.status_code not in (200, 202):
            raise _typed_error(
                error_cls,
                _server_message(response, f"{op_name} submission failed"),
                status_code=response.status_code,
                request_id=_request_id_of(response, request_id),
                retry_after=_retry_after_header(response),
                **_error_fields(response),
            )

        return self._job_from_envelope(
            self._submit_reply(response, request_id, error_cls, op_name), op=op_name
        )

    @staticmethod
    def _submit_reply(
        response: httpx.Response, request_id: str, error_cls: type, op_name: str
    ) -> dict:
        """The submit reply as a dict that carries a ``job_id``, or ``error_cls``."""
        return _json_object(
            response,
            request_id=_request_id_of(response, request_id),
            error_cls=error_cls,
            required=("job_id",),
            what=f"{op_name} submission",
        )

    @staticmethod
    def _job_from_envelope(envelope: dict, *, op: str) -> Job:
        return Job(
            job_id=envelope["job_id"],
            status=envelope.get("status", "pending"),
            poll_url=envelope.get(
                "poll_url", f"/v1/jobs/{_path_id(envelope['job_id'], name='job_id')}"
            ),
            op=op,
        )

    # ── Polling ──────────────────────────────────────────────────────────

    async def get_job(self, job_id: str) -> JobEnvelope:
        """Single-shot poll; the job envelope as a :class:`~hyperapi.types.JobEnvelope`."""
        return coerce(JobEnvelope, await self._get_job_raw(job_id))

    async def _get_job_raw(self, job_id: str) -> dict:
        """Single-shot async poll. No retry, no waiting. Raises on 4xx; returns
        the raw envelope on 200 (``{status, result?, error?, ...}``)."""
        headers = self._get_headers()
        request_id = headers["X-Request-ID"]

        try:
            resp = await self._client.get(
                f"{self.base_url}/v1/jobs/{_path_id(job_id, name='job_id')}",
                headers=headers,
            )
        except httpx.RequestError as e:
            raise HyperAPIError(f"Job poll failed: {e}", request_id=request_id) from None

        rid = _request_id_of(resp, request_id)
        if resp.status_code == 401:
            raise AuthenticationError(
                "Invalid API key.", status_code=401, request_id=rid
            )
        if resp.status_code == 404:
            raise HyperAPIError(
                "Job not found or expired.",
                status_code=404,
                request_id=rid,
            )
        if resp.status_code == 429:
            # Surface poll-time and submit-time 429 responses consistently.
            raise _rate_limit_error_from(resp, rid)
        if resp.status_code >= 400:
            raise HyperAPIError(
                _server_message(resp, f"Poll failed (HTTP {resp.status_code})"),
                status_code=resp.status_code,
                request_id=rid,
                **_error_fields(resp),
            )
        return _json_object(resp, request_id=rid, what="job-status")

    # ── Jobs management ──────────────────────────────────────────────────

    async def list_recent_jobs(
        self,
        *,
        limit: int = 20,
        source: str | None = None,
    ) -> list[RecentJob]:
        """List the org's recent jobs (summary rows, newest first).

        Args:
            limit: Maximum rows to return. Valid range [1, 100]; out-of-range
                values are NOT clamped — the server silently falls back to
                the default 20 (e.g. ``limit=200`` returns 20 rows, not 100).
            source: Optional filter — ``"api"`` or ``"playground"``. Unknown
                values are ignored server-side (no error).

        Returns:
            A list of summary dicts (``job_id``, ``request_id``, ``status``,
            ``task``, ``endpoint``, ``pages``, ``filename``, ``document_key``,
            ``source``, ``is_test``, ``created_at``, ``completed_at``,
            ``error``).
            ``status`` may be ``"cancelled"`` for jobs stopped via
            :py:meth:`delete_job`. Summaries never include results — fetch
            the full envelope for one job with :py:meth:`get_job`.

            ``document_key`` is the server-side handle for that job's
            document, and is what to match on when reconciling a batch —
            ``filename`` is whatever was sent at upload and carries no
            uniqueness guarantee, so fifty documents named ``invoice.pdf``
            yield fifty rows you cannot tell apart. Note that ``submit_*``
            uploads internally and does not surface the ``document_key`` it
            used, and no public method accepts a pre-uploaded one, so retain
            the ``job_id`` if you need your own file→job map. ``None`` on older
            jobs.
        """
        headers = self._get_headers()
        request_id = headers["X-Request-ID"]
        params: dict[str, Any] = {"limit": limit}
        if source is not None:
            params["source"] = source

        try:
            resp = await self._client.get(
                f"{self.base_url}/v1/jobs/recent", params=params, headers=headers
            )
        except httpx.RequestError as e:
            raise HyperAPIError(
                f"Recent-jobs request failed: {e}", request_id=request_id
            ) from None

        rid = _request_id_of(resp, request_id)
        if resp.status_code == 401:
            raise AuthenticationError(
                "Invalid API key.", status_code=401, request_id=rid
            )
        if resp.status_code == 429:
            raise _rate_limit_error_from(resp, rid)
        if resp.status_code >= 400:
            raise HyperAPIError(
                _server_message(
                    resp, f"Recent-jobs request failed (HTTP {resp.status_code})"
                ),
                status_code=resp.status_code,
                request_id=rid,
            )
        try:
            jobs = resp.json()["jobs"]
            if not isinstance(jobs, list):
                raise TypeError(f"'jobs' is {type(jobs).__name__}, expected list")
            return [coerce(RecentJob, j) for j in jobs]
        except (json.JSONDecodeError, ValueError, KeyError, TypeError) as e:
            raise HyperAPIError(
                f"Malformed recent-jobs response: {e}",
                status_code=200,
                request_id=rid,
            ) from e

    async def delete_job(self, job_id: str) -> None:
        """Cancel a job (``DELETE /v1/jobs/{job_id}``).

        Despite the HTTP verb, the server semantics are *cancel*, not erase:
        a pending or running job is stopped; a job that already completed or
        failed is left untouched and keeps its result. Idempotent — missing,
        expired, and already-terminal job ids all return success, so calling
        this twice is safe.

        How a cancelled job reports afterwards: ``GET /v1/jobs/{job_id}``
        (:py:meth:`get_job`) returns ``status="failed"`` with an ``error``
        beginning ``"cancelled:"`` — there is no separate ``"cancelled"``
        status on the job itself. :py:meth:`wait_for_job` and
        :py:meth:`wait_for_jobs` decode that and raise
        :class:`~hyperapi.JobCancelledError` rather than the per-op failure
        class. The summaries from :py:meth:`list_recent_jobs` do show such
        jobs as ``status="cancelled"``.

        Raises:
            AuthenticationError: 401 (bad key).
            HyperAPIError: 404 (job belongs to a different org), or any other
                ≥400. A missing/expired job is *not* a 404 here — DELETE is
                idempotent and returns 204 (success) for ids that no longer
                exist; the only 404 is a cross-org id.
        """
        headers = self._get_headers()
        request_id = headers["X-Request-ID"]

        try:
            resp = await self._client.delete(
                f"{self.base_url}/v1/jobs/{_path_id(job_id, name='job_id')}",
                headers=headers,
            )
        except httpx.RequestError as e:
            raise HyperAPIError(f"Job cancel failed: {e}", request_id=request_id) from None

        rid = _request_id_of(resp, request_id)
        if resp.status_code in (200, 204):
            return
        if resp.status_code == 401:
            raise AuthenticationError(
                "Invalid API key.", status_code=401, request_id=rid
            )
        if resp.status_code == 404:
            # On DELETE, a 404 means the job belongs to a different org
            # (opaque enumeration guard). Missing/expired ids short-circuit to
            # 204 above, so they never reach here.
            raise HyperAPIError(
                "Job not found.",
                status_code=404,
                request_id=rid,
            )
        if resp.status_code == 429:
            raise _rate_limit_error_from(resp, rid)
        raise HyperAPIError(
            _server_message(resp, f"Job cancel failed (HTTP {resp.status_code})"),
            status_code=resp.status_code,
            request_id=rid,
        )

    async def _retry_transient(
        self,
        fetch: Callable[[], Awaitable[dict]],
        *,
        kind: str,
        ident: str,
        deadline: float | None = None,
        start: float | None = None,
    ) -> dict:
        """Run one status poll, retrying transient failures (network errors, 5xx).

        Same policy as the sync client: every 4xx and 429 fails fast, retries
        stop at ``poll_max_transient_retries`` and never run past ``deadline``
        (then :class:`JobTimeoutError`).
        """
        attempt = 0
        while True:
            try:
                return await fetch()
            except (AuthenticationError, RateLimitError):
                raise
            except HyperAPIError as e:
                await asyncio.sleep(
                    _transient_delay(
                        e,
                        attempt=attempt,
                        max_retries=self._poll_max_transient_retries,
                        delay=self._poll_transient_retry_delay,
                        deadline=deadline,
                        kind=kind,
                        ident=ident,
                        start=start,
                    )
                )
                attempt += 1

    async def _poll_with_retry(
        self, job_id: str, *, deadline: float | None = None, start: float | None = None
    ) -> dict:
        """One job poll with the transient-retry policy of :meth:`_retry_transient`."""
        return await self._retry_transient(
            lambda: self._get_job_raw(job_id),
            kind="Job",
            ident=job_id,
            deadline=deadline,
            start=start,
        )

    async def wait_for_job(
        self,
        job: Job | str,
        *,
        timeout: float | None = None,
        interval: float | None = None,
    ) -> HyperAPIModel:
        """Poll a job until it completes, fails, or the timeout elapses.

        Yields to the event loop between polls (``await asyncio.sleep``)
        instead of blocking the thread; otherwise identical to the sync client.

        Args:
            job: A :py:class:`Job` returned by ``submit_<op>`` (preferred — the
                ``op`` field lets us raise the right typed exception on
                failure), or a raw ``job_id`` string (falls back to generic
                ``HyperAPIError`` on failure).
            timeout: Total wall-clock seconds. Defaults to the constructor's
                ``poll_timeout``.
            interval: Seconds between polls. Defaults to the constructor's
                ``poll_interval``.

        Returns:
            The final ``result`` envelope from the server when ``status=completed``.

        Raises:
            JobTimeoutError: If ``timeout`` elapses with the job still pending.
            JobCancelledError: If the job was cancelled via
                :py:meth:`delete_job` while this call was waiting (the job
                reports ``status=failed`` with an ``error`` beginning
                ``"cancelled:"``; this is decoded for you).
            RateLimitError: If a poll is answered with a 429 that this call
                cannot wait out — either ``retry_after`` exceeds the remaining
                budget, or the 429 is an exhausted monthly page quota
                (``e.is_quota_exhausted``), which waiting would not clear.
                Ordinary rate-window 429s are absorbed by backing off.
            HyperAPIError (or subclass): If the job ends with ``status=failed``,
                or the poll itself fails after exhausting transient retries.
        """
        if isinstance(job, Job):
            job_id = job.job_id
            op = job.op
            mode = job.mode
            start = job.submitted_at
        else:
            job_id = job
            op = "unknown"
            mode = None
            start = time.monotonic()

        loop_start = time.monotonic()
        budget = timeout if timeout is not None else self._poll_timeout
        deadline = loop_start + budget
        wait_s = interval if interval is not None else self._poll_interval

        while True:
            try:
                envelope = await self._poll_with_retry(
                    job_id, deadline=deadline, start=start
                )
            except RateLimitError as e:
                # Status polls have their own per-organization limit, but a
                # very large number of concurrently polled jobs can still be
                # throttled. Back off and resume within the deadline instead
                # of failing the wait.
                wait = _rate_limit_wait(e, deadline - time.monotonic())
                if wait is None:
                    raise
                logger.info(
                    "poll_rate_limited",
                    extra={
                        "job_id": job_id,
                        "retry_after": wait,
                        "degraded": e.degraded,
                    },
                )
                await asyncio.sleep(wait)
                continue
            status = envelope.get("status")
            if status == "completed":
                logger.info(
                    "job_completed",
                    extra={
                        "job_id": job_id,
                        "op": op,
                        "duration_ms": envelope.get("duration_ms"),
                    },
                )
                # Return only the `result` payload — never the raw envelope,
                # which carries server-side status/timing/receipt fields. Coerce
                # a missing/null result to {} so the return is always a dict:
                # `.get("result")` never hits None (a bare `["result"]` still
                # KeyErrors, but never the old None TypeError). Matches wait_for_jobs.
                res = envelope.get("result")
                return _typed_result(op, res, mode)
            if status == "failed":
                raise self._exception_for_failed_job(op, envelope, job_id)

            if time.monotonic() >= deadline:
                raise JobTimeoutError(
                    (
                        f"Job {job_id} did not complete within {budget}s. "
                        "Pass a larger poll_timeout or use submit_<op>+wait_for_job "
                        "to manage polling yourself."
                    ),
                    job_id=job_id,
                    elapsed_s=time.monotonic() - start,
                )

            remaining = deadline - time.monotonic()
            await asyncio.sleep(min(wait_s, max(0.0, remaining)))

    async def wait_for_jobs(
        self,
        jobs: Iterable[Job],
        *,
        timeout: float | None = None,
        interval: float | None = None,
    ) -> list[HyperAPIModel]:
        """Poll multiple jobs concurrently and return results in input order.

        Uses ``asyncio.gather`` for true concurrent polling — each job runs on
        its own task in the event loop. This is the natural async fan-out and
        is strictly more concurrent than the sync client's round-robin loop.

        Behavior matches the sync client otherwise: shared timeout budget per
        job, first failure raises (others are cancelled), returns ``[]`` for
        empty input.

        Raises:
            JobTimeoutError: If any job exceeds ``timeout``.
            HyperAPIError (or subclass): If any job ends with status=failed.
        """
        jobs_list = list(jobs)
        if not jobs_list:
            return []

        # Each task waits up to `budget`. `gather` propagates the first failure
        # but does NOT cancel its siblings — so on failure we cancel them
        # explicitly. This matters more now that a rate-limited poll backs off
        # (sleeps Retry-After) instead of fast-failing: without the cancel, one
        # failed/timed-out job would leave the others polling for up to the full
        # poll_timeout. Cancelling gives the sync round-robin's "first failure
        # wins; pending jobs abandoned" semantics.
        budget = timeout if timeout is not None else self._poll_timeout

        tasks = [
            asyncio.ensure_future(
                self.wait_for_job(j, timeout=budget, interval=interval)
            )
            for j in jobs_list
        ]
        try:
            results = await asyncio.gather(*tasks)
        except BaseException:
            for t in tasks:
                t.cancel()
            # Drain the cancellations so they don't surface as "Task exception
            # was never retrieved" on the event loop.
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

        # `wait_for_job` returns the envelope's `result` payload ({} if missing
        # or null). Coerce non-dicts to {} so positional ordering is preserved
        # exactly like the sync version.
        return [
            res if isinstance(res, HyperAPIModel) else GenericResponse() for res in results
        ]

    def _exception_for_failed_job(
        self, op: str, envelope: dict, job_id: str
    ) -> HyperAPIError:
        """Build the right typed exception for a ``status: failed`` envelope.

        Same registry as the sync client — per-op subclass when known
        (ParseError, ExtractError, …), HyperAPIError otherwise.
        """
        cancelled = _cancelled_job_error(envelope, job_id)
        if cancelled is not None:
            return cancelled
        raw = _strip_api_key(envelope.get("error")) or "Job failed"
        status_code = envelope.get("status_code")
        message = f"(HTTP {status_code}) {raw}" if status_code else raw
        cls = _OP_TO_ERROR.get(op, HyperAPIError)
        code = envelope.get("error_code")
        retry_after = envelope.get("retry_after_seconds")
        return _typed_error(
            cls,
            message,
            status_code=status_code,
            request_id=envelope.get("request_id"),
            code=code if isinstance(code, str) else None,
            retry_after=retry_after if isinstance(retry_after, int) else None,
        )

    # ── Public submit_<op> methods ───────────────────────────────────────

    async def submit_parse(
        self,
        file_path: str | Path | None = None,
        *,
        image_path: str | Path | None = None,
        mode: ParseMode | None = None,
        include_boxes: bool | None = None,
        include_image: bool | None = None,
        include_layout: bool | None = None,
        parse_figures: str | None = None,
        groups_profile: str | None = None,
        force_refresh: bool = False,
        use_presigned: bool = True,
    ) -> Job:
        """Submit a parse job asynchronously and return immediately.

        ``image_path`` is a deprecated alias for ``file_path`` retained for
        v0.1.x backward compatibility — pass exactly one.

        Omit ``mode`` to use the organization default (platform default:
        ``"fast"``). ``mode="advanced"`` explicitly runs layout-aware structured OCR: each
        ``result["result"]["pages"]`` entry gains a ``structured`` dict with ``html``,
        ``markdown``, and ``regions``. Only meaningful on the default OCR
        engine; noticeably slower than ``"fast"`` but, for documents under the
        page cap, well within the default ``poll_timeout``.

        Output flags
        ------------
        ``include_boxes``, ``include_image`` and ``include_layout`` are
        tri-state. **Leave one at ``None`` (the default) and the SDK does not
        send it, so the API's own default applies — which, in ``"fast"`` mode,
        is ON for all three.** Pass ``False`` to opt out of that piece of
        output explicitly; pass ``True`` to ask for it regardless of the
        server default. Only a flag you set reaches the wire.

        ``include_boxes`` controls, on each entry of ``result["result"]["pages"]``,
        a ``boxes`` list of line boxes (``{"text", "bbox": [left, top, right,
        bottom], "confidence"}``) and, for PDF, XPS and image inputs, a
        ``word_boxes`` list with one entry per word carrying typography:
        ``font``, ``size`` (in ``page_size["unit"]``), ``color``, ``bold``,
        ``italic``, ``background`` (only where it differs from the page) and
        ``font_source`` (``"document"`` when declared by the file's text layer,
        ``"model"`` when estimated from the pixels, which can be wrong). Keys are
        omitted when not stated; ``word_boxes`` is ``[]`` when none were
        produced. Box coordinates are pixels in the page's ``dimensions``
        space. Office documents (docx, pptx) return ``boxes`` only with page
        images on; ``mode="advanced"`` returns no boxes.

        PDF, XPS and image pages from ``mode="fast"`` always carry
        ``dimensions`` (``{"width", "height"}`` in pixels), ``page_size``
        (``{"width", "height", "unit"}``, ``"pt"`` for PDF/XPS, ``"px"`` for
        images) and ``background`` (the page's background colour, hex).

        ``include_image`` controls a presigned ``image_url`` on each
        ``result["result"]["pages"]`` entry, pointing to the deskew-corrected
        page image (plus ``dimensions`` where the page does not already carry
        it). The URL is valid for about 15 minutes; a page whose image cannot
        be presigned is returned without ``image_url`` rather than failing.

        ``include_layout`` (``"fast"`` mode only) controls, per page, ``layout``
        (the detected regions in reading order, ``bbox`` in the same pixel
        space as ``boxes``) and ``layout_text``, plus ``result["result"]
        ["layout_text"]``, the text rebuilt around the regions. ``False`` also
        turns figure parsing off. ``mode="advanced"`` has its own
        ``structured`` layout; sending ``include_layout=True`` with it is a
        ``400``.

        ``parse_figures`` (``"fast"`` mode, needs the layout on) is a
        comma-separated list of region kinds to parse further — any of
        ``"image"``, ``"chart"``, ``"table"`` (e.g. ``"table"`` or
        ``"image,chart,table"``). Each matching region gains ``content`` (a
        chart's data as a markdown table, an image's caption or text, a table
        as HTML) and a ``parse_status``; ``result["result"]["figure_parse"]``
        summarises the run. Best-effort: OCR and layout are returned even when
        a region cannot be parsed. Omitted, the API parses all three kinds
        when the layout is on. Pass ``"none"`` to opt out. An explicit list
        with ``include_layout=False`` is a ``400``.

        ``groups_profile`` (``"fast"`` mode, layout on) selects how the
        document outline in ``result["result"]["groups"]`` is built: ``"A"``
        (the API default — every block in exactly one group, the tree in
        reading order, a ``preamble`` group before the first heading, one
        ``page_header`` / ``page_footer`` group per page) or ``"B"`` (headings
        ranked by measured type size, running titles marked ``furniture:
        true``, captions bound to their figure or table, tables joined across
        pages, no ``list`` groups; not in reading order — use
        ``blocks[].order``). Case-insensitive; unknown values are treated as
        ``"A"``. ``result["result"]["metadata"]["groups_profile"]`` reports the
        profile applied.

        ``force_refresh=True`` re-runs the parse instead of returning a stored
        result from the last 24 hours. Without it a retry after a bad parse
        returns the same bad parse for the rest of the day. Covers both
        ``mode="fast"`` and ``mode="advanced"``. A forced run is billed at full price where
        a cached one costs nothing, so send it only when the caller explicitly
        asked to re-run.

        Large documents
        ---------------
        ``"fast"`` mode has no page limit. ``"advanced"`` mode accepts up to 60
        pages per the public reference (500 for eligible plans when submitted
        asynchronously, as this method always does) and answers ``413`` above
        that; the byte cap and the exact page figures for *your* key are
        returned by :py:meth:`get_limits` (``parse_advanced`` and, when
        offered, ``bulk_parse``). The server does not report which condition
        kept a document out of the larger allowance.

        Such a document runs as page-range segments but stays ONE job. Its
        completed result differs in shape, so branch on it:

        - ``pages`` / ``ocr`` are NOT inline. The payload is delivered via a
          presigned ``result["result_url"]``, re-signed on every poll and valid
          for minutes — fetch it promptly or re-poll for a fresh one.
        - ``result["metadata"]["gaps"]`` lists page ranges that failed after
          retries. The document still completes; only pages that actually
          processed are billed. Always present, empty when nothing failed.
        - Segment progress (``segments_total`` / ``segments_done`` /
          ``segments_failed``) sits on the job envelope from
          :py:meth:`get_job`, not on the result :py:meth:`wait_for_job` returns.

        These can run past the default 3600 s ``poll_timeout``. Exceeding it
        raises ``JobTimeoutError`` but does NOT stop the job — re-attach with
        :py:meth:`get_job` (jobs live 24 h) or pass a larger ``poll_timeout``.
        """
        path = self._resolve_path(file_path, image_path)
        return await self._submit_via_path(
            "/v1/parse",
            "parse",
            path,
            params=_parse_params(
                mode=mode,
                include_boxes=include_boxes,
                include_image=include_image,
                include_layout=include_layout,
                parse_figures=parse_figures,
                groups_profile=groups_profile,
            ),
            force_refresh=force_refresh,
            use_presigned=use_presigned,
        )

    async def submit_extract(
        self,
        file_path: str | Path,
        *,
        category: ExtractCategory | None = None,
        parse_mode: ParseMode | None = None,
        schema: dict | str | Path | None = None,
        force_refresh: bool = False,
        use_presigned: bool = True,
    ) -> Job:
        """Submit a Basic extract job asynchronously and return immediately.

        ``category`` selects the Basic extractor. Omit it to use the organization
        default (platform default: ``"financial"``). ``"financial"`` (
        the built-in invoice and receipt fields) or ``"non_financial"``
        (template-driven — see ``schema`` below). For auto-detecting Advanced
        extraction, use :py:meth:`submit_extract_advanced`.

        ``parse_mode`` explicitly selects the parse mode, independent of
        ``category``: ``"fast"`` (fast text extraction) or
        ``"advanced"`` (advanced layout-aware parsing for dense tables/forms —
        higher accuracy, slower, costs more; Plus plan or higher). Omit it
        to use the organization default (platform default: ``"fast"``).

        ``schema``: a blank template — the exact shape you want back, with
        ``None``/``False``/``"unselected"`` as placeholders, e.g.
        ``{"patient_name": None, "insurance": {"Medicare": "unselected",
        "Self-Pay": "unselected"}}``. Pass it as an already-loaded dict, a
        ``str`` of JSON text, or a ``pathlib.Path`` to a JSON file. A ``str``
        is always parsed as JSON and never read as a file name — to load a
        file, pass ``pathlib.Path("template.json")``. With
        ``category="non_financial"`` the template is filled directly from the
        document. With ``category="financial"`` the invoice extractor runs and
        its output is remapped into your template. A ``schema`` with no
        ``category`` is sent as ``"non_financial"``. Ephemeral — used for this
        call only, nothing is stored server-side; pass a different ``schema``
        next call for a different shape, no merge/versioning to reason about.
        Omit entirely to use this org's stored default template instead (set
        up separately, offline).
        """
        path = self._resolve_path(file_path)
        resolved_schema = _load_schema(schema)
        # `schema` is honoured on both categories: non_financial fills the
        # template directly, financial runs the invoice extractor and remaps
        # its output into the template. An explicit category is sent as given.
        #
        # A schema with no declared category: send non_financial explicitly
        # rather than deferring. The two categories treat a template
        # differently, and the SDK cannot read the organization default, so
        # deferring would make the same call behave differently per account.
        # Filling the template directly is the plain reading of "here is the
        # shape I want"; callers who want the invoice extractor say so.
        effective_category = (
            "non_financial" if category is None and resolved_schema is not None else category
        )
        data = (
            {"schema": json.dumps(resolved_schema)}
            if resolved_schema is not None
            else None
        )
        return await self._submit_via_path(
            "/v1/extract",
            "extract",
            path,
            params={
                # Omitted when None so the server-side default applies — same
                # mechanism `parse_mode` below already uses. Sending a value
                # unconditionally is what made an organization's configured
                # default category unreachable from the SDK.
                **({"category": effective_category} if effective_category is not None else {}),
                **({"parse_mode": parse_mode} if parse_mode is not None else {}),
            },
            data=data,
            force_refresh=force_refresh,
            use_presigned=use_presigned,
        )

    async def submit_extract_advanced(
        self,
        file_path: str | Path,
        *,
        parse_mode: ParseMode | None = None,
        force_refresh: bool = False,
        use_presigned: bool = True,
    ) -> Job:
        """Submit an Advanced extract job asynchronously and return immediately.

        Advanced extraction auto-detects the document type (no ``category``
        needed): invoice-family documents use the built-in invoice and receipt
        fields, everything else schema-less grounded extraction. Returns the same
        envelope shape as :py:meth:`submit_extract`.

        ``parse_mode`` selects the parse mode (``"fast"``/``"advanced"``,
        same meaning as :py:meth:`submit_extract`).

        ``force_refresh=True`` reprocesses instead of returning the stored
        result for an identical document and options (same meaning and same
        billing caveat as on :py:meth:`submit_extract`).
        """
        path = self._resolve_path(file_path)
        # op_name="extract" is deliberate error-taxonomy reuse (same ExtractError,
        # same response envelope) — NOT a typo. There is no "extract-omni" key in
        # _OP_TO_ERROR; do not "fix" this to one (it would KeyError).
        return await self._submit_via_path(
            "/v1/extract-omni",
            "extract",
            path,
            params={"parse_mode": parse_mode} if parse_mode is not None else {},
            force_refresh=force_refresh,
            use_presigned=use_presigned,
        )

    async def submit_classify(
        self,
        file_path: str | Path,
        *,
        mode: str = "default",
        options: dict | None = None,
        force_refresh: bool = False,
        use_presigned: bool = True,
    ) -> Job:
        """Submit a classify job asynchronously and return immediately.

        ``options`` is an optional dict of classifier knobs, sent as a JSON
        form field and validated server-side. Accepted keys:

        - ``mode`` (``"fast"`` | ``"balanced"`` | ``"thorough"``) — the
          pipeline depth, distinct from this method's ``mode=`` task selector.
        - ``active_classes`` — explicit list of class labels to consider.
        - ``active_classes_type`` (``"default"`` | ``"minimal"``, default
          ``"default"``) — picks the built-in label set (default = full set,
          minimal = reduced set).
        - ``custom_llm_classes`` — additional caller-defined class labels.
        - ``system_instruction`` — extra prompt guidance.
        - ``domain_options`` (str, optional) — pipe-separated list of allowed
          first-stage domain labels.
        - ``non_domain_label`` (str, optional, effective default
          ``"non_financial"``) — label used when the document falls outside
          the configured domain.
        - ``non_domain_exit_label`` (str, optional, effective default
          ``"other_non_financial"``) — terminal label for out-of-domain exits.
        - ``confusion_neighbors`` (dict of ``{label: [neighbor_label, ...]}``,
          optional) — disambiguation hints between easily-confused classes.
        - Token/page budgets: ``start_token_budget`` (default 3200, range
          256–8192), ``end_token_budget`` (default 1600, range 256–8192),
          ``max_start_pages`` (default 4, range 1–20), ``max_end_pages``
          (default 2, range 0–10).
        """
        path = self._resolve_path(file_path)
        data = {"options": json.dumps(options)} if options is not None else None
        return await self._submit_via_path(
            "/v1/classify",
            "classify",
            path,
            params={"mode": mode},
            data=data,
            force_refresh=force_refresh,
            use_presigned=use_presigned,
        )

    async def submit_split(
        self,
        file_path: str | Path,
        *,
        mode: SplitMode | str = "default",
        options: DefaultSplitOptions | NestedSplitOptions | AgenticSplitOptions | dict | None = None,
        force_refresh: bool = False,
        use_presigned: bool = True,
    ) -> Job:
        """Submit a split job asynchronously and return immediately.

        ``mode`` picks the splitter: ``"default"``, ``"nested"`` or
        ``"agentic"`` (see :py:meth:`split` for what each returns). An unknown
        value runs ``"default"``. The returned :class:`Job` records the mode,
        so :py:meth:`wait_for_job` returns that mode's reply model. This
        method never retries a busy refusal; :py:meth:`split` does.

        With ``mode="nested"``, ``options`` takes ``mode`` (``"quick"``, the
        default, or ``"thorough"``, slower), ``instructions``, ``classes`` and
        ``include`` (``["pages"]`` adds one entry per page); see
        :class:`~hyperapi.types.NestedSplitOptions`.

        With ``mode="default"``, ``options`` is an optional dict of splitter
        knobs, sent as a JSON form field and validated server-side:
        ``use_thinking`` (True: the slower, more careful path; omitted or
        False: the quick path), ``segment_classes`` (label -> ``{description,
        standalone}``), ``extend_segment_classes`` (bool), and
        ``custom_domain_guidelines`` — a nested object whose ``domain_name``
        sub-field is **required** when ``custom_domain_guidelines`` is given;
        the remaining sub-fields (``identifier_patterns``, ``binding_patterns``,
        ``heuristics``, ``examples``) are optional.

        With ``mode="agentic"`` the splitter takes one of two options.
        ``domain`` selects a curated set of splitting rules for that kind of
        bundle. For US tax returns (IRS and state forms, schedules and
        supporting statements) use ``options={"domain": "us_tax_returns"}``.
        ``document_definition`` is a plain-language rule of your own (what
        counts as one document, which kinds to expect). With neither, general
        rules apply. Send one or the other: a request with both is rejected
        with ``INVALID_OPTIONS`` (HTTP 422; for a submitted job, the job fails
        with that ``status_code`` and ``error_code``). An unknown ``domain`` is
        rejected the same way, with the list of available ones, and so are
        ``custom_domain_guidelines``, ``segment_classes`` and
        ``extend_segment_classes``, which apply to ``mode="default"`` only.
        """
        path = self._resolve_path(file_path)
        data = {"options": json.dumps(options)} if options is not None else None
        job = await self._submit_via_path(
            "/v1/split",
            "split",
            path,
            params={"mode": mode},
            data=data,
            force_refresh=force_refresh,
            use_presigned=use_presigned,
        )
        job.mode = mode
        return job

    async def submit_redact(
        self,
        file_path: str | Path,
        *,
        mode: str = "redact",
        pii_config: dict | None = None,
        include_logos: bool = False,
        output: str = "inline",
        force_refresh: bool = False,
        use_presigned: bool = True,
    ) -> Job:
        """Submit a redact/deidentify job asynchronously and return immediately.


        A page cap applies to inline output; ``output="urls"`` raises it where
        your account offers that mode. Read the current values with
        :py:meth:`get_limits`: ``limits["redact"]["max_pages"]`` for inline
        and ``limits["redact"]["urls_max_pages"]`` for URL output (absent
        means URL output is not offered — feature-detect on that key).
        ``output="urls"`` returns masked pages as short-lived presigned links
        in ``result["result"]["pages"]`` (``{page_number, image_url}``)
        instead of inline base64 ``result["result"]["images"]`` —
        ``download_pages()`` accepts that result directly. An over-cap
        document is refused with ``413`` up front, before any OCR is billed,
        and raises ``RedactError`` (``status_code == 413``);
        ``output="urls"`` cannot be combined with ``include_logos`` (``400``).

        ``mode="redact"`` applies black boxes; ``mode="deidentify"`` overlays
        synthetic values. ``pii_config`` (``{"mode": "extend"|"replace",
        "types": [...]}``) customizes the detected PII types. Built-in types
        include PERSON_NAME, COMPANY_NAME, EMAIL, ADDRESS, WEBSITE, PHONE,
        and CREDENTIALS (passwords, API keys, tokens, secrets) — all with
        synthetic replacements, so each works in both modes.
        """
        if output not in ("inline", "urls"):
            # Fail loudly client-side: only the non-default literal goes on the
            # wire, so a typo ("url", "URLS") would otherwise silently run
            # inline at the inline page cap with no server-side rejection possible.
            raise ValueError(f'output must be "inline" or "urls", got {output!r}')
        path = self._resolve_path(file_path)
        data = (
            {"pii_config": json.dumps(pii_config)} if pii_config is not None else None
        )
        return await self._submit_via_path(
            "/v1/redact",
            "redact",
            path,
            params={"mode": mode, "include_logos": include_logos, **({"output": "urls"} if output == "urls" else {})},
            data=data,
            force_refresh=force_refresh,
            use_presigned=use_presigned,
        )

    # ── Batch API (async, deferred) ──────────────────────────────────────

    _BATCH_TERMINAL = frozenset(
        {"completed", "completed_with_errors", "failed", "canceled"}
    )

    async def _batch_request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict | None = None,
        params: dict | None = None,
        extra_headers: dict[str, str] | None = None,
        required: tuple[str, ...] = (),
    ) -> dict:
        """Shared request+error handling for the /v1/batch endpoints.

        Every batch reply must be a JSON object carrying the ``required`` keys.
        """
        headers = self._get_headers()
        request_id = headers["X-Request-ID"]
        if extra_headers:
            headers.update(extra_headers)
        try:
            resp = await self._client.request(
                method,
                f"{self.base_url}{path}",
                headers=headers,
                json=json_body,
                params=params,
            )
        except httpx.RequestError as e:
            raise HyperAPIError(
                f"Batch request failed: {e}", request_id=request_id
            ) from None

        rid = _request_id_of(resp, request_id)
        if resp.status_code == 401:
            raise AuthenticationError(
                "Invalid API key.", status_code=401, request_id=rid
            )
        if resp.status_code == 404 and path != "/v1/batch":
            # Only an id-addressed call (GET/DELETE /v1/batch/{id}) can mean
            # "no such batch". A 404 on the collection itself falls through
            # and reports what the server said.
            raise HyperAPIError(
                "Batch not found.",
                status_code=404,
                request_id=rid,
                **_error_fields(resp),
            )
        if resp.status_code == 429:
            raise _rate_limit_error_from(resp, rid)
        if resp.status_code >= 400:
            raise HyperAPIError(
                _server_message(
                    resp, f"Batch request failed (HTTP {resp.status_code})"
                ),
                status_code=resp.status_code,
                request_id=rid,
                **_error_fields(resp),
            )
        return _json_object(resp, request_id=rid, required=required, what="batch")

    async def create_batch(
        self,
        *,
        endpoint: str,
        document_keys: list[str],
        options: dict | None = None,
        parse_mode: str | None = None,
        webhook_url: str | None = None,
        metadata: dict | None = None,
        estimated_pages_per_doc: int = 1,
        idempotency_key: str | None = None,
    ) -> BatchCreateResponse:
        """Submit a batch of already-uploaded documents for async processing.

        Returns immediately with ``{batch_id, status, total_items}``; the work
        runs in the background. Poll :meth:`get_batch` (or :meth:`wait_for_batch`)
        for per-document results (keyed by ``doc_index``).

        Args:
            endpoint: One of ``/v1/parse``, ``/v1/extract``,
                ``/v1/extract-omni`` (advanced extract), ``/v1/classify``,
                ``/v1/split``, ``/v1/redact``. The API rejects any other
                value with a ``400``.
            document_keys: Keys from :meth:`upload_document`, one per document.
            options: Task-specific options, forwarded to each document's run.
            parse_mode: ``fast`` (default) or ``advanced``, for ``/v1/parse`` only.
                ``advanced`` runs layout-aware parsing. Advanced parse may not
                be available for batch on your plan: the API then rejects the
                batch with a ``400`` or ``403`` whose message says why. Batch
                advanced parse may take longer under load (24h SLA).
                Ignored by non-``/v1/parse`` endpoints.
            webhook_url: Optional completion webhook (delivered when available).
            metadata: Optional caller-supplied key/value tags stored with the
                batch and echoed back on :meth:`get_batch` / :meth:`list_batches`
                and in the completion webhook payload.
            estimated_pages_per_doc: Hint for the up-front quota check.
            idempotency_key: Resubmitting with the same key returns the existing
                batch instead of creating a duplicate.
        """
        body: dict = {
            "endpoint": endpoint,
            "document_keys": document_keys,
            "options": options or {},
            "estimated_pages_per_doc": estimated_pages_per_doc,
        }
        if parse_mode is not None:
            body["parse_mode"] = parse_mode
        if webhook_url is not None:
            body["webhook_url"] = webhook_url
        if metadata is not None:
            body["metadata"] = metadata
        extra = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return coerce(
            BatchCreateResponse,
            await self._batch_request(
                "POST",
                "/v1/batch",
                json_body=body,
                extra_headers=extra,
                required=("batch_id",),
            ),
        )

    async def create_batch_from_files(
        self,
        *,
        endpoint: str,
        file_paths: list[str | Path],
        **kwargs,
    ) -> BatchCreateResponse:
        """Upload the files concurrently (presigned flow) then :meth:`create_batch`.

        At most 8 uploads run at once; if one fails the others are cancelled.
        """
        document_keys = await _bounded_map(
            self.upload_document, file_paths, _TRANSFER_CONCURRENCY
        )
        return await self.create_batch(
            endpoint=endpoint, document_keys=document_keys, **kwargs
        )

    async def get_batch(
        self, batch_id: str, *, limit: int = 200, offset: int = 0
    ) -> BatchStatusResponse:
        """Batch status: ``{status, counts, items:[{doc_index, status, ...}]}``."""
        return coerce(
            BatchStatusResponse,
            await self._get_batch_raw(batch_id, limit=limit, offset=offset),
        )

    async def _get_batch_raw(
        self, batch_id: str, *, limit: int = 200, offset: int = 0
    ) -> dict:
        return await self._batch_request(
            "GET",
            f"/v1/batch/{_path_id(batch_id, name='batch_id')}",
            params={"limit": limit, "offset": offset},
        )

    async def list_batches(self, *, limit: int = 50, offset: int = 0) -> BatchListResponse:
        """List the org's batches, newest first."""
        return coerce(
            BatchListResponse,
            await self._batch_request(
                "GET", "/v1/batch", params={"limit": limit, "offset": offset}
            ),
        )

    async def cancel_batch(self, batch_id: str) -> BatchStatusResponse:
        """Cancel a batch — stops queued items; in-flight items finish."""
        return coerce(
            BatchStatusResponse,
            await self._batch_request(
                "DELETE", f"/v1/batch/{_path_id(batch_id, name='batch_id')}"
            ),
        )

    async def wait_for_batch(
        self,
        batch_id: str,
        *,
        timeout: float = 3600.0,
        poll_interval: float = 5.0,
    ) -> BatchStatusResponse:
        """Poll :meth:`get_batch` until the batch reaches a terminal state.

        Raises :class:`JobTimeoutError` if ``timeout`` elapses (the batch keeps
        running server-side).
        """
        start = time.monotonic()
        deadline = start + timeout
        while True:
            try:
                status = await self._retry_transient(
                    lambda: self._get_batch_raw(batch_id),
                    kind="Batch",
                    ident=batch_id,
                    deadline=deadline,
                    start=start,
                )
            except RateLimitError as e:
                wait = _rate_limit_wait(e, deadline - time.monotonic())
                if wait is None:
                    raise
                logger.info(
                    "batch_poll_rate_limited",
                    extra={
                        "batch_id": batch_id,
                        "retry_after": wait,
                        "degraded": e.degraded,
                    },
                )
                await asyncio.sleep(wait)
                continue
            if status.get("status") in self._BATCH_TERMINAL:
                return coerce(BatchStatusResponse, status)
            if time.monotonic() >= deadline:
                raise JobTimeoutError(
                    f"Batch {batch_id} did not complete within {timeout}s.",
                    job_id=batch_id,
                    elapsed_s=time.monotonic() - start,
                )
            await asyncio.sleep(
                min(poll_interval, max(0.0, deadline - time.monotonic()))
            )

    # ── Public convenience methods (submit + wait) ───────────────────────

    async def parse(
        self,
        file_path: str | Path | None = None,
        *,
        image_path: str | Path | None = None,
        mode: ParseMode | None = None,
        include_boxes: bool | None = None,
        include_image: bool | None = None,
        include_layout: bool | None = None,
        parse_figures: str | None = None,
        groups_profile: str | None = None,
        force_refresh: bool = False,
        use_presigned: bool = True,
        poll_timeout: float | None = None,
        poll_interval: float | None = None,
    ) -> ParseResponse:
        """Parse a document using OCR. Submits asynchronously and polls until done.

        The returned dict is the response envelope; the parse payload is nested
        one level under ``result`` — OCR text at ``result["result"]["ocr"]`` and
        the page list at ``result["result"]["pages"]``.

        Args:
            file_path: Path to the file (PDF, PNG, JPG, WEBP, TIFF, GIF).
            image_path: Deprecated alias for file_path.
            mode: Explicit ``"fast"`` or ``"advanced"``. Omit to use the
                organization default (platform default: ``"fast"``). Advanced
                is layout-aware structured OCR: each ``result["result"]["pages"]``
                entry gains a ``structured`` dict with ``html``, ``markdown``,
                and ``regions``). Advanced only applies on the default OCR
                engine and is noticeably slower.
            include_boxes: Tri-state. ``None`` (default) sends nothing, so the
                API default applies — ON in ``"fast"`` mode. ``False`` opts
                out; ``True`` asks explicitly. When on, each
                ``result["result"]["pages"]`` entry includes a ``boxes`` list
                of line boxes (``{"text", "bbox": [left, top, right, bottom],
                "confidence"}``) and, for PDF, XPS and image inputs, a
                ``word_boxes`` list of per-word boxes with ``font``, ``size``,
                ``color``, ``bold``, ``italic``, ``background`` and
                ``font_source`` (``"document"`` or ``"model"``). Coordinates
                are pixels in the page's ``dimensions`` space.
                ``mode="advanced"`` returns no boxes. See :py:meth:`submit_parse`.
            include_image: Tri-state, same convention; the API default is ON.
                When on, each ``result["result"]["pages"]`` entry includes an
                ``image_url`` (presigned GET for the deskew-corrected page,
                valid about 15 minutes). ``dimensions`` (``{"width",
                "height"}`` in that image's pixel space, which matches the box
                coordinate space) is present on PDF, XPS and image pages in
                fast mode regardless, alongside ``page_size`` and
                ``background``.
            include_layout: Tri-state, same convention; the API default is ON
                in ``"fast"`` mode. When on, each page gains ``layout`` and
                ``layout_text`` and the result gains ``layout_text``. Not for
                ``mode="advanced"`` (``True`` there is a ``400``). See
                :py:meth:`submit_parse`.
            parse_figures: Comma-separated region kinds to parse further —
                ``"image"``, ``"chart"``, ``"table"`` — or ``"none"``.
                Omitted, the API parses all three when the layout is on.
                Needs the layout on. See :py:meth:`submit_parse`.
            groups_profile: ``"A"`` (API default) or ``"B"`` — how the
                document outline in ``result["result"]["groups"]`` is built.
                See :py:meth:`submit_parse`.
            force_refresh: Re-run OCR instead of returning the cached result
                (results are cached for 24 hours). See :py:meth:`submit_parse`.
            use_presigned: Use the upload-URL flow (default True).
            poll_timeout: Override the constructor's poll_timeout for this call.
            poll_interval: Override the constructor's poll_interval for this call.

        Returns:
            Response envelope; OCR text at ``result["result"]["ocr"]`` and pages
            at ``result["result"]["pages"]``.

            EXCEPT for a large advanced document (past the ordinary advanced
            page cap, admitted on plans that allow it — see
            :py:meth:`submit_parse` and :py:meth:`get_limits`): those carry no
            inline ``pages``/``ocr``. The payload is behind a presigned
            ``result["result_url"]`` and failed page ranges are listed in
            ``result["metadata"]["gaps"]``. Branch on ``result_url`` being
            present rather than assuming the inline shape, and raise
            ``poll_timeout`` — such a job can outlast the 3600 s default.
        """
        job = await self.submit_parse(
            file_path=file_path,
            image_path=image_path,
            mode=mode,
            include_boxes=include_boxes,
            include_image=include_image,
            include_layout=include_layout,
            parse_figures=parse_figures,
            groups_profile=groups_profile,
            force_refresh=force_refresh,
            use_presigned=use_presigned,
        )
        return await self.wait_for_job(
            job, timeout=poll_timeout, interval=poll_interval
        )

    async def extract(
        self,
        file_path: str | Path,
        *,
        category: ExtractCategory | None = None,
        parse_mode: ParseMode | None = None,
        schema: dict | str | Path | None = None,
        force_refresh: bool = False,
        use_presigned: bool = True,
        poll_timeout: float | None = None,
        poll_interval: float | None = None,
    ) -> ExtractResponse:
        """Extract structured data from a document.

        Submits asynchronously and polls until done. Bypasses any edge-timeout
        ceiling because each individual HTTP request stays sub-second.

        This is the Basic extractor. ``category="financial"`` uses the
        built-in invoice and receipt fields. Omit ``category`` to use the
        organization default (platform default: ``"financial"``; a ``schema``
        with no ``category`` is sent as ``"non_financial"``). ``category="non_financial"``
        does no document-type detection; pass ``schema`` to
        describe the documents — a blank
        template with ``None``/``False``/``"unselected"`` as placeholders
        (e.g. ``{"patient_name": None, "insurance": {"Medicare":
        "unselected", "Self-Pay": "unselected"}}``, as a dict, a ``str`` of
        JSON text, or a ``pathlib.Path`` to a JSON file — a ``str`` is never
        read as a file name), and the response fills in that SAME
        structure from the document — nothing is stored server-side, pass a
        different ``schema`` next call for a different shape, no
        merge/versioning to reason about. Omit ``schema`` to use this org's
        stored default template instead (set up separately, offline — not
        through this SDK); with no schema and no stored default, this
        currently falls back to a generic extraction (a known gap, not yet
        unified with this flow). ``schema`` also works with
        ``category="financial"``: the invoice extractor runs and its output
        is remapped into your template. For auto-detecting Advanced
        extraction (no ``category`` needed), use :py:meth:`extract_advanced`.

        Returns:
            Response envelope. For ``category="financial"``: the structured
            payload is one level under ``result``:
            ``result["result"]["entities"]`` (header/party fields),
            ``result["result"]["line_items"]`` (per-line rows), and
            ``result["result"]["summary"]`` (document-level totals/tax/currency —
            e.g. the grand total lives here, ``summary["total_amount"]``, NOT in
            entities). For ``category="non_financial"``: the
            filled-in template is at ``result["result"]["data"]`` (same shape
            as ``schema``, or the org's stored default). Raw OCR is at the
            envelope top level, ``result["ocr_text"]``, in both cases.
        """
        job = await self.submit_extract(
            file_path,
            category=category,
            parse_mode=parse_mode,
            schema=schema,
            force_refresh=force_refresh,
            use_presigned=use_presigned,
        )
        return await self.wait_for_job(
            job, timeout=poll_timeout, interval=poll_interval
        )

    async def extract_advanced(
        self,
        file_path: str | Path,
        *,
        parse_mode: ParseMode | None = None,
        force_refresh: bool = False,
        use_presigned: bool = True,
        poll_timeout: float | None = None,
        poll_interval: float | None = None,
    ) -> ExtractResponse:
        """Advanced extraction — auto-detects the document type, no ``category``.

        Invoice-family documents use the built-in invoice and receipt fields;
        everything else schema-less grounded extraction. Submits asynchronously and
        polls until done. Returns the same envelope shape as :py:meth:`extract`.
        ``force_refresh=True`` reprocesses instead of returning the stored
        result (see :py:meth:`submit_extract_advanced`).
        """
        job = await self.submit_extract_advanced(
            file_path,
            parse_mode=parse_mode,
            force_refresh=force_refresh,
            use_presigned=use_presigned,
        )
        return await self.wait_for_job(
            job, timeout=poll_timeout, interval=poll_interval
        )

    async def classify(
        self,
        file_path: str | Path,
        *,
        mode: str = "default",
        options: dict | None = None,
        force_refresh: bool = False,
        use_presigned: bool = True,
        poll_timeout: float | None = None,
        poll_interval: float | None = None,
    ) -> ClassifyResponse:
        """Classify a document type (invoice, contract, receipt, etc.).

        ``options`` customizes the classifier (see :py:meth:`submit_classify`
        for the full key list): pipeline depth via ``options["mode"]``
        (``"fast"`` | ``"balanced"`` | ``"thorough"`` — distinct from the
        ``mode=`` task selector), ``active_classes``, ``active_classes_type``,
        ``custom_llm_classes``, ``system_instruction``, ``domain_options``,
        ``non_domain_label``, ``non_domain_exit_label``, ``confusion_neighbors``,
        and the token/page budgets (``start_token_budget``, ``end_token_budget``,
        ``max_start_pages``, ``max_end_pages``).

        Returns:
            Response envelope. The prediction is one level under ``result``:
            ``result["result"]["document_type"]`` (e.g. ``"invoice"``), with
            ``confidence`` (a categorical label such as ``"very_high"``, not a
            float), ``domain``, and ``needs_review`` alongside it. Raw OCR is at
            the envelope top level in ``result["ocr_text"]``.
        """
        job = await self.submit_classify(
            file_path,
            mode=mode,
            options=options,
            force_refresh=force_refresh,
            use_presigned=use_presigned,
        )
        return await self.wait_for_job(
            job, timeout=poll_timeout, interval=poll_interval
        )

    @overload
    async def split(
        self,
        file_path: str | Path,
        *,
        mode: Literal["default"] = ...,
        options: DefaultSplitOptions | dict | None = ...,
        force_refresh: bool = ...,
        use_presigned: bool = ...,
        poll_timeout: float | None = ...,
        poll_interval: float | None = ...,
        busy_retries: int = ...,
    ) -> SplitResponse: ...

    @overload
    async def split(
        self,
        file_path: str | Path,
        *,
        mode: Literal["nested"],
        options: NestedSplitOptions | dict | None = ...,
        force_refresh: bool = ...,
        use_presigned: bool = ...,
        poll_timeout: float | None = ...,
        poll_interval: float | None = ...,
        busy_retries: int = ...,
    ) -> NestedSplitResponse: ...

    @overload
    async def split(
        self,
        file_path: str | Path,
        *,
        mode: Literal["agentic"],
        options: AgenticSplitOptions | dict | None = ...,
        force_refresh: bool = ...,
        use_presigned: bool = ...,
        poll_timeout: float | None = ...,
        poll_interval: float | None = ...,
        busy_retries: int = ...,
    ) -> AgenticSplitResponse: ...

    @overload
    async def split(
        self,
        file_path: str | Path,
        *,
        mode: str,
        options: dict | None = ...,
        force_refresh: bool = ...,
        use_presigned: bool = ...,
        poll_timeout: float | None = ...,
        poll_interval: float | None = ...,
        busy_retries: int = ...,
    ) -> SplitResponse | NestedSplitResponse | AgenticSplitResponse | GenericResponse: ...

    async def split(
        self,
        file_path: str | Path,
        *,
        mode: SplitMode | str = "default",
        options: DefaultSplitOptions | NestedSplitOptions | AgenticSplitOptions | dict | None = None,
        force_refresh: bool = False,
        use_presigned: bool = True,
        poll_timeout: float | None = None,
        poll_interval: float | None = None,
        busy_retries: int = 2,
    ) -> SplitResponse | NestedSplitResponse | AgenticSplitResponse | GenericResponse:
        """Split a multi-document file into its documents.

        ``mode`` picks the splitter; each mode returns its own model:

        - ``"default"`` → :class:`~hyperapi.types.SplitResponse`. The parts
          are at ``result["result"]["segmentation"]["splits"]`` (one level
          deeper than the other operations' payloads); each has
          ``split_label``, ``start_page``, ``end_page``, ``confidence``
          (``None`` in this mode) and ``sub_documents``.
        - ``"nested"`` → :class:`~hyperapi.types.NestedSplitResponse`. A tree
          of documents at ``result["result"]["documents"]``. Each node has an
          ``id`` (``"D1"``; ``"D1.2"`` is the second child of ``"D1"``), a
          ``class`` (``class_`` as an attribute), ``class_listed`` (True when
          ``class`` is one of the ``classes`` you sent), its pages and its
          child ``documents``. ``cases`` groups top-level documents that
          belong to each other.
        - ``"agentic"`` → :class:`~hyperapi.types.AgenticSplitResponse`. A
          ``segmentation.splits`` list in the ``"default"`` shape, where
          ``split_label`` is usually ``"document"`` and ``confidence`` is 0 to
          1 (``None`` when there is no score), and ``page_count``. At most 120
          pages.

        An unknown ``mode`` runs ``"default"``. A one-page document needs no
        split: in every mode, ``result["result"].get("not_required")`` is then
        True.

        ``options`` depends on the mode (see :py:meth:`submit_split`):
        :class:`~hyperapi.types.DefaultSplitOptions`,
        :class:`~hyperapi.types.NestedSplitOptions` or
        :class:`~hyperapi.types.AgenticSplitOptions`. A plain ``dict`` works too.

        The agentic splitter runs a few jobs at a time and answers busy when
        it is full. ``split()`` then waits the ``retry_after`` the API sends
        and submits again, up to ``busy_retries`` times (default 2), when at
        least 15 s of ``poll_timeout`` is left after the wait. A refused job is
        not billed. Pass
        ``busy_retries=0`` to get the error at once.

        Raises:
            SplitInvalidOptionsError: The API refused ``options`` (422). Also
                an :class:`InvalidOptionsError`.
            SplitDocumentTooLargeError: The document is over the page or size
                limit (413). Also a :class:`DocumentTooLargeError`.
            SplitServiceBusyError: Still busy after ``busy_retries``. Also a
                :class:`ServiceBusyError`; see its ``retry_after``.
            SplitError: Any other failure. Each error above is also a
                ``SplitError``.
        """
        budget = poll_timeout if poll_timeout is not None else self._poll_timeout
        start = time.monotonic()
        attempt = 0
        while True:
            try:
                job = await self.submit_split(
                    file_path,
                    mode=mode,
                    options=options,
                    force_refresh=force_refresh,
                    use_presigned=use_presigned,
                )
                timeout = poll_timeout if attempt == 0 else max(
                    0.0, budget - (time.monotonic() - start)
                )
                return await self.wait_for_job(job, timeout=timeout, interval=poll_interval)
            except ServiceBusyError as e:
                wait = _busy_wait(
                    e,
                    attempt=attempt,
                    busy_retries=busy_retries,
                    remaining=budget - (time.monotonic() - start),
                )
                if wait is None:
                    raise
                logger.info(
                    "split_busy_retry",
                    extra={"attempt": attempt + 1, "wait_s": wait, "request_id": e.request_id},
                )
                await asyncio.sleep(wait)
                attempt += 1

    async def redact(
        self,
        file_path: str | Path,
        *,
        mode: str = "redact",
        pii_config: dict | None = None,
        include_logos: bool = False,
        output: str = "inline",
        force_refresh: bool = False,
        use_presigned: bool = True,
        poll_timeout: float | None = None,
        poll_interval: float | None = None,
    ) -> RedactResponse:
        """Redact or deidentify PII in a document. Submits async + polls until done.


        A page cap applies to inline output; ``output="urls"`` raises it where
        your account offers that mode. Read the current values with
        :py:meth:`get_limits`: ``limits["redact"]["max_pages"]`` for inline
        and ``limits["redact"]["urls_max_pages"]`` for URL output (absent
        means URL output is not offered — feature-detect on that key).
        ``output="urls"`` returns masked pages as short-lived presigned links
        in ``result["result"]["pages"]`` (``{page_number, image_url}``)
        instead of inline base64 ``result["result"]["images"]`` —
        ``download_pages()`` accepts that result directly. An over-cap
        document is refused with ``413`` up front, before any OCR is billed,
        and raises ``RedactError`` (``status_code == 413``);
        ``output="urls"`` cannot be combined with ``include_logos`` (``400``).

        ``mode="redact"`` masks PII with black boxes; ``mode="deidentify"``
        overlays synthetic replacements. ``include_logos=True`` also masks logos.
        ``pii_config`` customizes the detected PII type set. Returns the response
        envelope with ``result`` (``images``, ``updated_text_block``, ``summary``).
        """
        job = await self.submit_redact(
            file_path,
            mode=mode,
            pii_config=pii_config,
            include_logos=include_logos,
            output=output,
            force_refresh=force_refresh,
            use_presigned=use_presigned,
        )
        return await self.wait_for_job(
            job, timeout=poll_timeout, interval=poll_interval
        )

    async def download_pages(
        self,
        result: dict,
        dest_dir: str | Path,
        *,
        prefix: str = "page",
        max_page_bytes: int = _DEFAULT_MAX_PAGE_BYTES,
    ) -> list[Path]:
        """Download a result's page images to a folder.

        Works with the dict returned by :py:meth:`parse` with page images on
        (the API default; do not pass ``include_image=False``) or by
        :py:meth:`redact` with ``output="urls"``. Files are written as
        ``<dest_dir>/<prefix>-<page number><ext>``, where the extension is the
        one the server served (``.webp`` for parse, ``.png`` for redact); the
        directory is created if needed.
        Pages are downloaded concurrently, at most 8 at a time.

        Page images are served as **short-lived presigned URLs** (~15 min), so download
        promptly. If they have expired, re-poll with :py:meth:`get_job` — the server mints
        fresh URLs for the full 24 h the job lives — and call this again.

        Args:
            result: The dict returned by an op that produced page images.
            dest_dir: Folder to write into. Created if it does not exist.
            prefix: Filename stem; defaults to ``page`` → ``page-1.png``.
            max_page_bytes: Largest page image accepted, in bytes (after any
                content decoding). Default 200 MiB. A larger page stops the
                download and raises ``HyperAPIError``.

        Each page is streamed to a temporary file in ``dest_dir`` and renamed
        into place when complete, so a failure never leaves a partial page.
        Image URLs must be https (plain http only when ``base_url`` is http).

        Returns:
            The written paths, in page order.

        Raises:
            ValueError: If the result carries no pages, or a page has no ``image_url``.
            HyperAPIError: If a download fails — an expired URL reports as such — or a
                page exceeds ``max_page_bytes``, or an image URL is not https.
        """
        _check_page_cap(max_page_bytes)
        targets = _page_targets(result, dest_dir, prefix)
        for url, _ in targets:
            _check_server_url(url, base_url=self.base_url, what="page image URL")
        await asyncio.to_thread(Path(dest_dir).mkdir, parents=True, exist_ok=True)

        async def _one(target: tuple[str, Path]) -> Path:
            url, path = target
            await self._download_page(url, path, max_page_bytes)
            return path

        return await _bounded_map(_one, targets, _TRANSFER_CONCURRENCY)

    async def _download_page(self, url: str, path: Path, max_page_bytes: int) -> None:
        """Stream one presigned page image to ``path`` (atomically, size-capped).

        File writes run in a worker thread so the event loop is never blocked.
        """
        partial = _partial_path(path)
        try:
            # Presigned URLs carry their own SigV4 signature — send no API-key headers.
            # Redirects are followed (storage can answer with a redirect), each hop checked for https before it is requested.
            async with _stream_presigned_get(self._client, url, base_url=self.base_url) as resp:
                _check_download_reply(
                    resp, path, base_url=self.base_url, max_page_bytes=max_page_bytes
                )
                f = await asyncio.to_thread(open, partial, "wb")
                try:
                    received = 0
                    async for chunk in resp.aiter_bytes():
                        received += len(chunk)
                        if received > max_page_bytes:
                            raise _page_too_large(path, max_page_bytes)
                        await asyncio.to_thread(f.write, chunk)
                finally:
                    f.close()
            await asyncio.to_thread(os.replace, partial, path)
        except httpx.RequestError as e:
            raise _download_transport_error(path, e) from None
        finally:
            try:
                partial.unlink()
            except FileNotFoundError:
                pass

    async def process(
        self,
        file_path: str | Path | None = None,
        *,
        image_path: str | Path | None = None,
        poll_timeout: float | None = None,
        poll_interval: float | None = None,
    ) -> ProcessResult:
        """Parse and extract in one call.

        Uploads the document once, then submits the parse and extract legs
        back-to-back. The server runs the two legs concurrently; the SDK polls
        both jobs concurrently via ``asyncio.gather``.
        Total wall-clock ≈ max(parse, extract) + small polling overhead.

        Returns:
            ``{"ocr": <parse text>, "data": <extract job envelope>}``.
            ``data`` is the extract job's full inference envelope (the same
            dict :py:meth:`extract` returns), not the fields themselves: the
            structured fields are at ``result["data"]["result"]["entities"]``,
            ``result["data"]["result"]["line_items"]`` and
            ``result["data"]["result"]["summary"]``.
        """
        path = self._resolve_path(file_path, image_path)
        document_key = await self.upload_document(path)
        # The two submissions could in principle be gathered too, but keeping
        # them sequential matches the sync client's behavior and the server
        # serializes them anyway through the shared document_key.
        parse_job = await self._submit_via_doc_key(
            "/v1/parse",
            "parse",
            document_key,
            params={},
        )
        extract_job = await self._submit_via_doc_key(
            "/v1/extract",
            "extract",
            document_key,
            params={},
        )
        results = await self.wait_for_jobs(
            [parse_job, extract_job],
            timeout=poll_timeout,
            interval=poll_interval,
        )
        parse_result, extract_result = results
        return ProcessResult(
            ocr=_parse_ocr_text(parse_result),
            data=extract_result if isinstance(extract_result, HyperAPIModel) else GenericResponse(),
        )

    # ── Lifecycle ────────────────────────────────────────────────────────

    async def aclose(self) -> None:
        """Close the underlying HTTP client and release its connection pool."""
        await self._client.aclose()

    async def __aenter__(self) -> AsyncHyperAPIClient:
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self.aclose()
