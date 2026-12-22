"""Batch-API wrapper for non-realtime LLM workloads.

Follows the same seam pattern as the rest of the toolkit (D-002): a
single-method Protocol, a dep-free in-memory default that drives the
hermetic tests, and a lazy-imported Anthropic-backed production
binding behind the existing ``[anthropic]`` extra.

Lifecycle:

    backend = InMemoryBatchBackend()           # or AnthropicBatchBackend()
    job = backend.submit(requests, idempotency_key="2026-05-16-batch-1")
    while job.status not in {"ended_succeeded", "ended_failed", "ended_canceled"}:
        job = backend.poll(job.job_id)
    rows = backend.results(job.job_id)

Idempotency (D-010): the caller supplies an ``idempotency_key`` —
typically a deterministic id derived from the workload (e.g.,
``f"{shard_id}-{date}"``). Resubmitting *the same payload* with *the
same key* returns the same ``job_id``; resubmitting *a different
payload* with *the same key* raises ``IdempotencyConflict``. The
payload hash is content-only (request count, custom_ids, model,
prompts, max_tokens) so a duplicate retry from a flaky caller
doesn't double-charge.

Cost reporting: ``compare_realtime_vs_batch(rows, prices)`` applies
``BATCH_DISCOUNT_FACTOR = 0.5`` to both prompt and completion tokens
on the batch side, sourced from Anthropic's public Batch API discount
(cite docs on use; rates move). Prices are caller-supplied — no
defaults shipped, same posture as D-003 for prompt caching.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from cost_optimizer.pricing import _coerce_token_count
from cost_optimizer.shapes import is_block_sequence, is_decoded_json_value, is_finite

# Anthropic's public batch API charges 50% of standard input/output
# rates on both axes; the same factor applies across the current Claude
# family at time of writing. Source the up-to-date figure from
# https://docs.anthropic.com/en/api/messages-batches at use time —
# this constant is the documented value as of 2026-05.
BATCH_DISCOUNT_FACTOR = 0.5


# ----------------------------------------------------------------------
# Public types
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class BatchRequest:
    """One row in a batch submission.

    ``custom_id`` is a stable identifier the caller chooses so they can
    correlate the response row back to their own work item; it does not
    need to be globally unique across batches, but *within* one batch it
    must be unique, and it must be 1-64 characters of ``[a-zA-Z0-9_-]``,
    the Message Batches API's pattern. ``submit`` rejects either violation
    on both backends (#198, #329).
    """

    custom_id: str
    user: str  # the user-content for this request
    model: str
    max_tokens: int = 1024
    system: str | None = None  # optional system prompt

    def __post_init__(self) -> None:
        # max_tokens=0 silently submits a 400-bound payload; negative or
        # non-int (incl. bool, which is an int subclass in Python) makes
        # the in-memory backend store garbage. Mirrors the contract-tightening
        # sweep (pricing.py, router.py).
        if isinstance(self.max_tokens, bool) or not isinstance(self.max_tokens, int):
            raise ValueError(
                f"BatchRequest.max_tokens must be an int >= 1; got {self.max_tokens!r}"
            )
        if self.max_tokens < 1:
            raise ValueError(f"BatchRequest.max_tokens must be an int >= 1; got {self.max_tokens}")


@dataclass(frozen=True)
class BatchResultRow:
    """One result row coming back from a completed batch.

    ``error`` is populated only when the per-row request failed; on
    success it's ``None`` and the response/usage fields are populated.
    """

    custom_id: str
    response_text: str | None
    prompt_tokens: int
    completion_tokens: int
    error: str | None = None

    def __post_init__(self) -> None:
        # Zero is valid (failed rows surface as 0/0 — see tests/test_batch.py
        # line 88), but negative or non-int would silently invert cost math
        # when aggregated upstream. Bool is rejected explicitly because
        # `bool` is an `int` subclass in Python.
        for name, value in (
            ("prompt_tokens", self.prompt_tokens),
            ("completion_tokens", self.completion_tokens),
        ):
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"BatchResultRow.{name} must be an int >= 0; got {value!r}")
            if value < 0:
                raise ValueError(f"BatchResultRow.{name} must be an int >= 0; got {value}")


# Backend-neutral job statuses. The Anthropic API has only three processing
# statuses (`in_progress`, `canceling`, `ended`) and says HOW a batch ended in
# `cancel_initiated_at` and `request_counts`; `_from_sdk_batch` derives the
# three terminal statuses below from those (#285), so the production backend
# reports what the in-memory one does for the same outcome.
PENDING = "pending"
IN_PROGRESS = "in_progress"
ENDED_SUCCEEDED = "ended_succeeded"
ENDED_FAILED = "ended_failed"
ENDED_CANCELED = "ended_canceled"
TERMINAL_STATUSES = frozenset({ENDED_SUCCEEDED, ENDED_FAILED, ENDED_CANCELED})


@dataclass(frozen=True)
class BatchJobMeta:
    """Metadata-only view of a submitted batch job.

    Doesn't carry the request payload or the results; callers retrieve
    those via ``backend.results(job_id)`` once the status is terminal.
    """

    job_id: str
    idempotency_key: str
    status: str
    n_requests: int
    created_at_iso: str

    def __post_init__(self) -> None:
        # A zero-request batch is meaningless. The cast in `_extract_meta`
        # (`int(n or 0)`) bottoms out at 0 if the response omits the count
        # field — that's a backend-shape bug, not a valid batch, so reject
        # it here at the construction boundary.
        if isinstance(self.n_requests, bool) or not isinstance(self.n_requests, int):
            raise ValueError(
                f"BatchJobMeta.n_requests must be an int >= 1; got {self.n_requests!r}"
            )
        if self.n_requests < 1:
            raise ValueError(f"BatchJobMeta.n_requests must be an int >= 1; got {self.n_requests}")


class IdempotencyConflict(Exception):
    """Raised when the same idempotency key is reused with a different payload."""


class JobNotFound(KeyError):
    """Raised when ``poll`` or ``results`` is called with an unknown ``job_id``."""


class JobNotComplete(Exception):
    """Raised when ``results`` is called before the job has reached a terminal status."""


# ----------------------------------------------------------------------
# Protocol
# ----------------------------------------------------------------------


class BatchBackend(Protocol):
    """Single-method-per-step backend so callers can swap real vs in-memory."""

    def submit(self, requests: Sequence[BatchRequest], *, idempotency_key: str) -> BatchJobMeta:
        """Submit a batch. Returns the assigned job metadata."""

    def poll(self, job_id: str) -> BatchJobMeta:
        """Return current metadata for the job; status reflects progress."""

    def results(self, job_id: str) -> list[BatchResultRow]:
        """Return the per-request results. Raises ``JobNotComplete`` if not terminal."""


# ----------------------------------------------------------------------
# Payload canonicalization for idempotency
# ----------------------------------------------------------------------


#: The Message Batches API's ``custom_id`` pattern, ``^[a-zA-Z0-9_-]{1,64}$``
#: (platform.claude.com/docs/en/api/creating-message-batches). An id outside it
#: fails the *whole* batch with a 400, so it is a submit input error like a
#: duplicate one (#329). Applied with ``fullmatch``: Python's ``$`` also matches
#: before a trailing newline, so ``"row-1\n"`` would pass a ``match`` on the
#: documented regex verbatim.
_CUSTOM_ID_RE = re.compile(r"[a-zA-Z0-9_-]{1,64}")

#: The Message Batches API's whole-batch limits: "A Message Batch is limited to
#: either 100,000 Message requests or 256 MB in size, whichever is reached
#: first" (platform.claude.com/docs/en/build-with-claude/batch-processing,
#: checked 2026-10-22; over the size limit is a 413 ``request_too_large``).
#: Either one fails the *whole* batch, so both are submit input errors (#351).
#: "MB" is read as MiB, the larger reading, so the guard never refuses a batch
#: the API would take; the band between the readings is left to the API.
_MAX_BATCH_REQUESTS = 100_000
_MAX_BATCH_BYTES = 256 * 1024 * 1024

#: What ``idempotency_key`` may hold: visible ASCII (``VCHAR``, ``\x21-\x7e``)
#: with spaces allowed only *between* visible characters — RFC 9110's
#: ``field-content`` minus ``HTAB`` and ``obs-text`` (#363). The key travels as
#: the ``Idempotency-Key`` header on ``AnthropicBatchBackend``, and the Batches
#: API documents no format for it, so the bound is the header grammar. The
#: transport (h11) refuses NUL, CR, LF, VT, FF and leading or trailing
#: whitespace with a ``LocalProtocolError`` the SDK reports as a *retryable*
#: ``APIConnectionError``; it sends other C0 controls and DEL verbatim, and
#: non-ASCII as raw UTF-8, which RFC 9110 calls opaque ``obs-text`` with no
#: defined charset — so the server may store a different key than the caller
#: wrote. Neither is a key worth accepting on one backend and not the other.
_IDEMPOTENCY_KEY_RE = re.compile(r"[\x21-\x7e]+(?: +[\x21-\x7e]+)*")


def _validate_submit_args(requests: Sequence[BatchRequest], idempotency_key: str) -> None:
    """The argument contract `BatchBackend.submit` owns, for *every* backend.

    The first three rules used to be hand-copied into each backend's ``submit``.
    Both copies carried the first two verbatim; the third — duplicate
    ``custom_id`` rejection — was only ever added to ``InMemoryBatchBackend``,
    so the guard was enforced in CI and absent in production (#198). Results
    correlate to the caller by ``custom_id`` (``BatchResultRow.custom_id``), so
    a repeated one yields rows the caller cannot attribute, and #97's proposed
    fix explicitly rests on ``custom_id``s being "already enforced at
    ``submit``". One definition, called by both, so the next rule cannot land
    in one place only — and the fourth, the API's ``custom_id`` pattern, landed
    here for that reason (#329), as did the API's request-count and body-size
    limits (#351), the header grammar of ``idempotency_key`` (#363), and the
    UTF-8-encodability of the request text (#365).
    """
    if not requests:
        raise ValueError("submit requires at least one request")
    # Checked before anything walks the requests, so an oversized batch is
    # refused in O(1) rather than after a per-row pass (#351).
    if len(requests) > _MAX_BATCH_REQUESTS:
        raise ValueError(
            f"requests must hold at most {_MAX_BATCH_REQUESTS:,} entries "
            f"(the Message Batches API rejects the whole batch otherwise); got {len(requests):,}"
        )
    # Type first: a non-str used to reach `.strip()` and raise a raw
    # `AttributeError` (int) or pass in-memory and fail in the SDK (bytes) (#363).
    if not isinstance(idempotency_key, str):
        raise ValueError(
            f"idempotency_key must be a non-empty string; got {type(idempotency_key).__name__}"
        )
    if not idempotency_key or not idempotency_key.strip():
        raise ValueError("idempotency_key must be a non-empty string")
    # It is sent as an HTTP header value, so the header grammar is the contract
    # on *every* backend; see `_IDEMPOTENCY_KEY_RE` (#363).
    if _IDEMPOTENCY_KEY_RE.fullmatch(idempotency_key) is None:
        raise ValueError(
            "idempotency_key must be visible ASCII (\\x21-\\x7e) with spaces only "
            "between visible characters (it is sent as the Idempotency-Key HTTP header); "
            f"got {idempotency_key!r}"
        )
    custom_ids = [r.custom_id for r in requests]
    for i, cid in enumerate(custom_ids):
        if not isinstance(cid, str) or _CUSTOM_ID_RE.fullmatch(cid) is None:
            raise ValueError(
                f"requests[{i}].custom_id must be 1-64 characters of [a-zA-Z0-9_-] "
                f"(the Message Batches API rejects the whole batch otherwise); got {cid!r}"
            )
    if len(set(custom_ids)) != len(custom_ids):
        dups = sorted(c for c in set(custom_ids) if custom_ids.count(c) > 1)
        raise ValueError(f"duplicate custom_ids within one batch: {dups}")
    # The request body is JSON sent as UTF-8, and a lone surrogate (from
    # `json.loads('"\\ud800"')` or surrogateescape-decoded bytes) has no UTF-8
    # encoding: the SDK raised a raw `UnicodeEncodeError` with nothing sent,
    # while the in-memory backend accepted it (#365). The SDK also takes
    # content-block lists (`[{"type": "text", "text": ...}]`), and #365's
    # str-only check skipped them, so a surrogate one level down still raised
    # the raw error — on both backends, via the body-size bound below (#370).
    # So every string the JSON body would carry is checked, keys included.
    for i, r in enumerate(requests):
        for name in ("user", "system", "model"):
            found = _first_unencodable_leaf(getattr(r, name), f"requests[{i}].{name}")
            if found is None:
                continue
            path, text, bad, is_key = found
            what = f"a dict key in {path}" if is_key else path
            raise ValueError(
                f"{what} must be UTF-8-encodable text (the request body is "
                f"sent as UTF-8); got lone surrogate {text[bad]!r} at index {bad}"
            )
    body_bytes = _request_body_lower_bound(requests)
    if body_bytes > _MAX_BATCH_BYTES:
        raise ValueError(
            f"requests must serialize to at most {_MAX_BATCH_BYTES:,} bytes (256 MiB; the "
            f"Message Batches API rejects the whole batch with a 413 otherwise); got at least "
            f"{body_bytes:,}"
        )


def _first_unencodable(text: str) -> int | None:
    """Index of the first character UTF-8 cannot encode (a lone surrogate), else None.

    The index rather than the text goes in the error: ``user`` can be a whole
    document (#365).
    """
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as e:
        return e.start
    return None


def _first_unencodable_leaf(value: Any, path: str) -> tuple[str, str, int, bool] | None:
    """The first string ``json.dumps(value)`` would emit with no UTF-8 encoding (#370).

    Walks what the JSON encoder walks — ``dict`` keys and values, ``list`` and
    ``tuple`` items, subclasses included — in the order it emits them, and
    returns ``(path, text, index, is_key)``, else None. Iterative and linear in
    the size of ``value``, so deep nesting is neither a ``RecursionError`` nor
    quadratic here. Each container is walked once: a container seen again held
    no bad string the first time, so skipping it cannot change the answer, and
    a cycle terminates (``json.dumps`` then refuses it with its own
    ``ValueError``). Anything else is not text and is left to the backends, as
    #365 left non-``str`` fields.
    """
    # Paths are built only for the hit: each entry keeps (parent link, segment).
    Link = tuple[Any, str] | None
    seen: set[int] = set()
    stack: list[tuple[bool, Any, Link]] = [(False, value, None)]  # (is_key, node, link)
    while stack:
        is_key, node, link = stack.pop()
        if isinstance(node, str):
            bad = _first_unencodable(node)
            if bad is not None:
                segments: list[str] = []
                while link is not None:
                    link, segment = link
                    segments.append(segment)
                return path + "".join(reversed(segments)), node, bad, is_key
            continue
        if is_key or not isinstance(node, (dict, list, tuple)) or id(node) in seen:
            continue
        seen.add(id(node))
        children: list[tuple[bool, Any, Link]] = []
        if isinstance(node, dict):
            for k, v in node.items():
                # The encoder emits each key before its value.
                children.append((True, k, link))
                children.append((False, v, (link, f"[{k!r}]")))
        else:
            children = [(False, v, (link, f"[{j}]")) for j, v in enumerate(node)]
        # Reversed onto a LIFO stack, so items are visited in emission order.
        stack.extend(reversed(children))
    return None


def _request_body_lower_bound(requests: Sequence[BatchRequest]) -> int:
    """A lower bound on the bytes ``AnthropicBatchBackend.submit`` sends (#351).

    The exact count depends on the SDK's JSON settings (separators, whether
    non-ASCII is escaped, extra envelope fields), which this package does not
    own. Compact separators with raw UTF-8 is the smallest encoding of the same
    payload, so a batch over the limit on this count is over it on the wire:
    the guard can only ever refuse a batch the API would also refuse. Text with
    no UTF-8 encoding is refused by `_validate_submit_args` before this runs
    (#365). Stops summing once over the limit; the caller only needs to know
    that much.
    """
    # `{"requests":[` + `]}`, plus one comma between each pair of entries.
    total = len('{"requests":[]}') + len(requests) - 1
    for r in requests:
        entry = json.dumps(_to_sdk_request(r), separators=(",", ":"), ensure_ascii=False)
        total += len(entry.encode("utf-8"))
        if total > _MAX_BATCH_BYTES:
            break
    return total


def _is_not_found_error(exc: BaseException) -> bool:
    """True when ``exc`` is an SDK "no such batch" failure.

    Duck-typed by ``status_code`` and by class name, both of which avoid
    importing ``anthropic`` — required by D-002, and the same import-free shape
    the portfolio uses to classify transient and auth failures. Deliberately
    narrow: anything that is not a 404 propagates unchanged, because turning an
    arbitrary SDK error into ``JobNotFound`` would claim the job is absent when
    the real answer is that we could not find out.

    No ``bool`` guard here, unlike ``_is_malformed_count_part`` a few functions
    down, and the asymmetry is the point. There, ``bool`` subclassing ``int``
    was a live bug: ``succeeded=True`` *summed* to ``1`` and fabricated
    ``n_requests=1`` (#166). Here the value is only ever compared for equality
    against ``404``, and no ``bool`` equals ``404``, so a guard would be
    unfalsifiable — it was written, then deleted when reverting it turned no
    test red (#198). Read as: bools are hazardous where they are *arithmetic*,
    not where they are *compared*.
    """
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return status == 404
    return type(exc).__name__ == "NotFoundError"


def _validate_job_id(job_id: str) -> None:
    """The ``job_id`` contract `BatchBackend.poll` and ``results`` own, for every backend.

    An id that names no job is ``JobNotFound`` on both backends (#198). These
    are the ids that cannot name a job at all: the SDK refuses an empty one and
    a ``.``/``..`` path segment with its own ``ValueError`` before any request,
    and cannot encode a lone surrogate (``UnicodeEncodeError``), while the
    in-memory backend called all of them ``JobNotFound`` — so an
    ``except JobNotFound`` passed in CI and let the SDK's error through in
    production. A non-``str`` was a raw ``TypeError`` in-memory when unhashable
    and was sent as its ``str()`` by the SDK (#366). Each is an input error,
    refused the same way ``submit``'s are.

    The SDK also reads a path segment the way a server that drops ``;`` and
    the rest of the segment would: ``..;x`` and ``.;v=1`` count as ``..`` and
    ``.``, and an id starting with ``;`` (``;x``, ``;``) would end up empty, so
    it refuses those too (measured on anthropic 2.24.0, #396). The rule here is
    therefore on the part before the first ``;``. A ``;`` later in the id
    (``a;b``) is sent, and so is a percent-encoded dot (``%2e%2e``): the SDK
    encodes the ``%`` itself, so the server sees the literal text, not ``..``.
    """
    if not isinstance(job_id, str):
        raise ValueError(f"job_id must be a non-empty string; got {type(job_id).__name__}")
    if not job_id:
        raise ValueError("job_id must be a non-empty string")
    # The id is a URL path segment on `AnthropicBatchBackend`; the SDK refuses
    # these outright rather than letting the path resolve upward, and judges
    # the segment by what is left once ';' and everything after it is dropped.
    head = job_id.partition(";")[0]
    if not head:
        raise ValueError(f"job_id must not start with ';'; got {job_id!r}")
    if head in (".", ".."):
        raise ValueError(
            f"job_id must not be a '.' or '..' path segment, alone or before a ';'; got {job_id!r}"
        )
    try:
        job_id.encode("utf-8")
    except UnicodeEncodeError as e:
        raise ValueError(
            f"job_id must be UTF-8-encodable text; got lone surrogate "
            f"{job_id[e.start]!r} at index {e.start}"
        ) from None


def _canonical_payload_hash(requests: Sequence[BatchRequest]) -> str:
    """Stable SHA-256 hash of the canonical batch payload.

    Used by the in-memory backend to detect "same key, different
    payload" so a caller who reuses an idempotency key by accident
    gets a loud failure rather than silent overwrite.
    """
    canonical = [
        {
            "custom_id": r.custom_id,
            "user": r.user,
            "system": r.system,
            "model": r.model,
            "max_tokens": r.max_tokens,
        }
        for r in requests
    ]
    blob = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


# ----------------------------------------------------------------------
# In-memory backend (hermetic CI; test-driven workflow)
# ----------------------------------------------------------------------


@dataclass
class _StoredJob:
    meta: BatchJobMeta
    payload_hash: str
    requests: tuple[BatchRequest, ...]
    results: list[BatchResultRow] = field(default_factory=list)


class InMemoryBatchBackend:
    """Dep-free in-memory ``BatchBackend`` for hermetic tests and offline demos.

    The backend keeps every submitted job in process memory; calling
    ``submit`` with the same ``idempotency_key`` and the same payload
    returns the existing job's metadata. Different payload + same key
    raises ``IdempotencyConflict``.

    Jobs start in ``pending`` status. To exercise the lifecycle in
    tests, ``advance(job_id)`` walks the status forward by one step,
    and ``complete(job_id, results)`` jumps it directly to
    ``ended_succeeded`` with the supplied per-row results (or
    ``ended_failed`` if a global error is supplied).

    Production callers should not depend on the test helpers — those
    are exposed only so the lifecycle can be driven deterministically
    in unit tests.
    """

    def __init__(self) -> None:
        self._jobs: dict[str, _StoredJob] = {}
        self._by_idempotency: dict[str, str] = {}
        self._counter = 0

    # ---- Backend protocol ---------------------------------------------------

    def submit(self, requests: Sequence[BatchRequest], *, idempotency_key: str) -> BatchJobMeta:
        _validate_submit_args(requests, idempotency_key)

        payload_hash = _canonical_payload_hash(requests)
        if idempotency_key in self._by_idempotency:
            existing_id = self._by_idempotency[idempotency_key]
            existing = self._jobs[existing_id]
            if existing.payload_hash != payload_hash:
                raise IdempotencyConflict(
                    f"idempotency_key={idempotency_key!r} already used for a different payload "
                    f"(existing job_id={existing_id!r})"
                )
            return existing.meta

        self._counter += 1
        job_id = f"batch_{self._counter:08d}"
        created_at = datetime.datetime.now(tz=datetime.UTC).strftime(_ISO_UTC)
        meta = BatchJobMeta(
            job_id=job_id,
            idempotency_key=idempotency_key,
            status=PENDING,
            n_requests=len(requests),
            created_at_iso=created_at,
        )
        self._jobs[job_id] = _StoredJob(
            meta=meta, payload_hash=payload_hash, requests=tuple(requests)
        )
        self._by_idempotency[idempotency_key] = job_id
        return meta

    def poll(self, job_id: str) -> BatchJobMeta:
        _validate_job_id(job_id)
        try:
            return self._jobs[job_id].meta
        except KeyError as e:
            raise JobNotFound(f"unknown job_id={job_id!r}") from e

    def results(self, job_id: str) -> list[BatchResultRow]:
        _validate_job_id(job_id)
        try:
            stored = self._jobs[job_id]
        except KeyError as e:
            raise JobNotFound(f"unknown job_id={job_id!r}") from e
        if stored.meta.status not in TERMINAL_STATUSES:
            raise JobNotComplete(
                f"job_id={job_id!r} status={stored.meta.status!r}; results not available"
            )
        return list(stored.results)

    # ---- Test helpers -------------------------------------------------------

    def advance(self, job_id: str) -> BatchJobMeta:
        """Walk the job's status forward one step (test-driven lifecycle)."""
        stored = self._jobs[job_id]
        next_status = {
            PENDING: IN_PROGRESS,
            IN_PROGRESS: ENDED_SUCCEEDED,
        }.get(stored.meta.status)
        if next_status is None:
            raise ValueError(f"job_id={job_id!r} is already in a terminal status")
        new_meta = BatchJobMeta(
            job_id=stored.meta.job_id,
            idempotency_key=stored.meta.idempotency_key,
            status=next_status,
            n_requests=stored.meta.n_requests,
            created_at_iso=stored.meta.created_at_iso,
        )
        stored.meta = new_meta
        return new_meta

    def complete(
        self, job_id: str, *, results: Iterable[BatchResultRow] | None = None, failed: bool = False
    ) -> BatchJobMeta:
        """Jump the job to a terminal status with the supplied per-row results.

        ``results`` defaults to one zero-token success row per request when
        omitted, so most tests can drive the lifecycle in a single line.
        """
        stored = self._jobs[job_id]
        if results is None:
            rows = [
                BatchResultRow(
                    custom_id=r.custom_id,
                    response_text="",
                    prompt_tokens=0,
                    completion_tokens=0,
                )
                for r in stored.requests
            ]
        else:
            rows = list(results)
        stored.results = rows
        new_meta = BatchJobMeta(
            job_id=stored.meta.job_id,
            idempotency_key=stored.meta.idempotency_key,
            status=ENDED_FAILED if failed else ENDED_SUCCEEDED,
            n_requests=stored.meta.n_requests,
            created_at_iso=stored.meta.created_at_iso,
        )
        stored.meta = new_meta
        return new_meta


# ----------------------------------------------------------------------
# Anthropic-backed production backend (duck-typed; D-002)
# ----------------------------------------------------------------------


class AnthropicBatchBackend:
    """Production binding over the Anthropic Messages-Batch API.

    The Anthropic SDK is duck-typed per D-002: the backend takes a
    pre-constructed client (any object with the ``messages.batches``
    surface), so the package imports without ``anthropic`` installed.
    Operator code constructs the SDK client themselves and hands it in.

    Real-API smoke is operator-triggered with ``ANTHROPIC_API_KEY`` and
    a budget; CI uses ``InMemoryBatchBackend``.
    """

    def __init__(self, client: Any) -> None:
        if client is None:
            raise ValueError(
                "AnthropicBatchBackend requires a client (duck-typed; pass your SDK client)"
            )
        # Stash the surface we need rather than the whole client so test fakes can
        # implement just `messages.batches.create / retrieve / results`.
        try:
            self._batches = client.messages.batches
        except AttributeError as e:
            raise TypeError(
                "client must expose `.messages.batches` (Anthropic SDK shape); got "
                f"{type(client).__name__}"
            ) from e

    def submit(self, requests: Sequence[BatchRequest], *, idempotency_key: str) -> BatchJobMeta:
        _validate_submit_args(requests, idempotency_key)
        sdk_requests = [_to_sdk_request(r) for r in requests]
        resp = self._batches.create(
            requests=sdk_requests,
            extra_headers={"Idempotency-Key": idempotency_key},
        )
        return _from_sdk_batch(resp, idempotency_key=idempotency_key)

    def poll(self, job_id: str) -> BatchJobMeta:
        # `JobNotFound` is exported in `cost_optimizer.__all__` and is the
        # documented unknown-job signal, but only the in-memory backend could
        # ever raise it — so `except JobNotFound` passed its tests and let the
        # raw SDK error through in production (#198). `results` inherits this
        # translation because it polls first, and the `job_id` rule (#366)
        # the same way.
        _validate_job_id(job_id)
        try:
            resp = self._batches.retrieve(job_id)
        except Exception as e:
            if _is_not_found_error(e):
                raise JobNotFound(f"unknown job_id={job_id!r}") from e
            raise
        # NOTE: nothing sets `_idempotency_key`, so this is always `''` on this
        # backend — a stateless backend cannot recover the caller's key. Left
        # as-is rather than half-fixed; that is #199.
        return _from_sdk_batch(resp, idempotency_key=getattr(resp, "_idempotency_key", "") or "")

    def results(self, job_id: str) -> list[BatchResultRow]:
        meta = self.poll(job_id)
        if meta.status not in TERMINAL_STATUSES:
            raise JobNotComplete(f"job_id={job_id!r} status={meta.status!r}; results not available")
        rows: list[BatchResultRow] = []
        for entry in self._batches.results(job_id):
            rows.append(_from_sdk_result_row(entry))
        return rows


def _to_sdk_request(r: BatchRequest) -> dict[str, Any]:
    """Convert a BatchRequest to the SDK's expected dict shape."""
    params: dict[str, Any] = {
        "model": r.model,
        "max_tokens": r.max_tokens,
        "messages": [{"role": "user", "content": r.user}],
    }
    if r.system is not None:
        params["system"] = r.system
    return {"custom_id": r.custom_id, "params": params}


def _sdk_request_total(resp: Any) -> Any:
    """Total request count from a duck-typed SDK Batch object.

    Sums the SDK's ``request_counts`` fields (processing/succeeded/errored/
    canceled/expired) or falls back to a scalar ``n_requests``. Returns an ``int`` for
    a well-formed count.

    A *present-but-non-numeric* count — a ``str``/``list``/``dict``/``None`` off
    the duck-typed ``resp`` (a test fake, SDK version drift, a hand-built poll
    response) — is returned **unchanged** so ``BatchJobMeta.__post_init__``
    rejects it with its clean, field-named ``ValueError``. The bare
    ``sum(...)`` / ``int(n or 0)`` this replaces raised a raw ``TypeError``/
    ``ValueError`` deep inside ``submit()``/``poll()`` instead — before the
    value could reach that construction-boundary guard.

    This is the malformed-SDK sibling of #136, which routed the token-count
    ``int()`` sites in ``_from_sdk_result_row`` through ``_coerce_token_count``.
    The contracts differ: token usage is best-effort observability and
    *abstains* (→ 0); a request count of "no valid requests" is meaningless and
    must *raise* (see ``BatchJobMeta.__post_init__``).

    "Well-formed" is narrower than ``isinstance(part, (int, float))`` (#166).
    That gate let three malformed shapes through, and the trailing ``int(total)``
    then *laundered* them past the very ``__post_init__`` guard this docstring
    points at:

    - ``bool`` subclasses ``int``, so ``succeeded=True`` summed to ``1`` and
      fabricated ``n_requests=1`` — while ``__post_init__`` explicitly rejects a
      bool ``n_requests``, making that guard dead on this path. Same
      bool-is-int-subclass vein as the float rate validators in this file (#164).
    - a non-integral ``float`` (``2.7``) truncated silently to ``2``;
      ``__post_init__``'s ``isinstance(..., int)`` would have caught the raw value.
    - ``NaN``/``±inf`` reached ``int()``, which raises a raw non-field-named
      ``ValueError`` (NaN) or an ``OverflowError`` (inf) — and ``OverflowError``
      is not a ``ValueError`` subclass, so it slips past every downstream
      ``except ValueError`` and escapes as a traceback.

    All three are returned unchanged now, joining ``str``/``None``/containers on
    the clean field-named path. Integral floats (``3.0``) still sum — the SDK
    legitimately hands back JSON numbers.
    """
    counts = getattr(resp, "request_counts", None)
    if counts is not None:
        # The SDK's `MessageBatchRequestCounts` has FIVE outcomes; the total is
        # their sum. `expired` was left out (#269): a request that sat past the
        # 24h window counted nowhere, so a partly expired batch under-reported
        # `n_requests`, and a wholly expired one summed to 0 and `poll()` --
        # and therefore `results()`, which polls first -- raised
        # `BatchJobMeta.n_requests must be an int >= 1`: the batch could never be
        # retrieved. `getattr(..., 0)` keeps an SDK or fake without the field
        # summing as before.
        parts = [
            getattr(counts, k, 0)
            for k in ("processing", "succeeded", "errored", "canceled", "expired")
        ]
    else:
        parts = [getattr(resp, "n_requests", 0)]
    total: float = 0
    for part in parts:
        if _is_malformed_count_part(part):
            return part  # surfaced to __post_init__'s clean field-named ValueError
        total += part
    return int(total)


def _is_malformed_count_part(part: Any) -> bool:
    """True when a request-count component must bypass summing (see #166).

    Returning the offending part unchanged is what routes it to
    ``BatchJobMeta.__post_init__``'s field-named ``ValueError`` instead of a raw
    exception (or, worse, a silently fabricated count) out of ``submit()``/
    ``poll()``.
    """
    if isinstance(part, bool) or not isinstance(part, (int, float)):
        return True
    if isinstance(part, int):
        # An int is exact and sums exactly. Asking `math.isfinite` of one raised
        # a raw OverflowError above ~1.8e308, out of `submit()`/`poll()` (#344),
        # and treating it as malformed would drop the other four parts.
        return False
    if not math.isfinite(part):
        return True  # int(NaN) -> raw ValueError; int(inf) -> OverflowError
    return part != int(part)  # non-integral float would truncate silently


def _from_sdk_batch(resp: Any, *, idempotency_key: str) -> BatchJobMeta:
    """Project an SDK Batch object to ``BatchJobMeta``."""
    status_raw = (
        getattr(resp, "processing_status", None) or getattr(resp, "status", None) or "pending"
    )
    n_requests = _sdk_request_total(resp)
    status = {
        "pending": PENDING,
        "in_progress": IN_PROGRESS,
        "canceling": IN_PROGRESS,
        # Not SDK values (see `_ended_status`); kept for a duck-typed client
        # (D-002) that reports them.
        "canceled": ENDED_CANCELED,
        "failed": ENDED_FAILED,
    }.get(str(status_raw), str(status_raw))
    if status == "ended":
        status = _ended_status(resp, n_requests)
    return BatchJobMeta(
        job_id=getattr(resp, "id", ""),
        idempotency_key=idempotency_key,
        status=status,
        n_requests=n_requests,
        created_at_iso=_iso_utc(getattr(resp, "created_at", "")),
    )


#: The `created_at_iso` format both backends publish.
_ISO_UTC = "%Y-%m-%dT%H:%M:%SZ"


def _iso_utc(value: Any) -> str:
    """`created_at` in the form `InMemoryBatchBackend` publishes (#296).

    The SDK's `MessageBatch.created_at` is a `datetime`, and `str()` of it is
    `2026-01-01 00:00:00.123000+00:00`. Every test fake passed a string, so
    that never showed. A naive value is taken as UTC, which is what the API
    sends. Anything else keeps the old `str()` so a duck-typed client still
    reports what it gave.
    """
    if isinstance(value, datetime.datetime):
        if value.tzinfo is not None:
            value = value.astimezone(datetime.UTC)
        return value.strftime(_ISO_UTC)
    return str(value or "")


def _row_error_text(result: Any) -> str:
    """A failed row's error as `"<type>: <message>"` when the SDK gives one (#296).

    For an errored row the SDK's `result.error` is an `ErrorResponse` whose
    `.error` carries `type` and `message`, and `str()` of it was the whole
    pydantic repr. A string, or any other shape, keeps the previous text.
    """
    error = getattr(result, "error", None)
    inner = getattr(error, "error", None)
    kind = getattr(inner, "type", None)
    message = getattr(inner, "message", None)
    if isinstance(kind, str) and isinstance(message, str):
        return f"{kind}: {message}"
    return str(error or getattr(result, "type", "unknown"))


def _ended_status(resp: Any, n_requests: int) -> str:
    """Which terminal status an `ended` SDK batch is (#285).

    The SDK's `processing_status` is `in_progress | canceling | ended`, so the
    `"canceled"`/`"failed"` arms above never fire for it and every finished batch
    polled as `ended_succeeded` -- one the caller canceled, and one where every
    request expired or errored, included. A cancel is recorded in
    `cancel_initiated_at`; a batch with requests and not one success failed.
    A partial success is still `ended_succeeded`: its rows are worth reading,
    and each failed row carries its own `error`.
    """
    if getattr(resp, "cancel_initiated_at", None) is not None:
        return ENDED_CANCELED
    counts = getattr(resp, "request_counts", None)
    # No counts (a duck-typed client) says nothing about failure, and a
    # malformed total is `BatchJobMeta`'s to refuse by name (#166), not ours to
    # compare first.
    if counts is None or isinstance(n_requests, bool) or not isinstance(n_requests, int):
        return ENDED_SUCCEEDED
    if n_requests > 0 and getattr(counts, "succeeded", 0) == 0:
        return ENDED_FAILED
    return ENDED_SUCCEEDED


def _from_sdk_result_row(entry: Any) -> BatchResultRow:
    """Project an SDK batch result entry to ``BatchResultRow``."""
    # `custom_id` is the only thing that matches a row back to its request, and
    # `submit` refuses an empty or non-pattern one on both backends (#329). An
    # entry with no readable id therefore belongs to nothing we submitted, and
    # the old `getattr(entry, "custom_id", "")` returned it as a successful,
    # unmatchable answer: two of them collided on `''`, and a non-`str` id broke
    # `custom_id: str` (a dict one made `compare_realtime_vs_batch` raise
    # "unhashable"). It is D-017's unreadable-row case on the entry's own
    # identity, so it gets D-017's answer, an error row, not a raise that would
    # destroy retrieval of the rest of the batch (#333).
    if (id_error := _custom_id_shape_error(entry)) is not None:
        return BatchResultRow(
            custom_id="",
            response_text=None,
            prompt_tokens=0,
            completion_tokens=0,
            error=id_error,
        )
    custom_id = entry.custom_id
    result = getattr(entry, "result", None)
    if result is None:
        return BatchResultRow(
            custom_id=custom_id,
            response_text=None,
            prompt_tokens=0,
            completion_tokens=0,
            error="missing result",
        )
    if getattr(result, "type", None) != "succeeded":
        return BatchResultRow(
            custom_id=custom_id,
            response_text=None,
            prompt_tokens=0,
            completion_tokens=0,
            error=_row_error_text(result),
        )
    message = getattr(result, "message", None)
    # A succeeded row whose *nested* values are not the attribute shape this
    # function reads used to report empty text and/or zero tokens with
    # `error=None` — a row claiming success while carrying no answer, or
    # pricing as if it did no work (#211, D-017). Surface it as an error
    # instead, the same call `_sdk_request_total`/`_is_malformed_count_part`
    # make for request counts one screen up.
    if (shape_error := _succeeded_row_shape_error(message)) is not None:
        return BatchResultRow(
            custom_id=custom_id,
            response_text=None,
            prompt_tokens=0,
            completion_tokens=0,
            error=shape_error,
        )
    content = getattr(message, "content", []) or []
    text_parts: list[str] = []
    for block in content:
        text = getattr(block, "text", None)
        if isinstance(text, str):
            text_parts.append(text)
    usage = getattr(message, "usage", None)
    # A malformed usage token on one succeeded row must abstain (→ 0), not raise
    # out of _from_sdk_result_row and destroy retrieval of the whole batch:
    # results() maps every row through here. Same "abstain, don't crash on
    # malformed SDK shapes" contract #114 set for the cache-wrapper usage
    # tokens (the bare int(... or 0) below crashed on NaN/inf/"abc"). #136.
    #
    # The guard above does not touch that contract, and the line between them
    # is the whole of D-017: it fires when the field could not be *read* (a
    # Mapping where an object is expected, an absent `usage`), while this
    # abstention is for a field that was read and held garbage. "Unreadable"
    # and "unreasonable" are different failures and only the first one is
    # silent about work that actually happened.
    prompt_tokens = _coerce_token_count(getattr(usage, "input_tokens", 0))
    completion_tokens = _coerce_token_count(getattr(usage, "output_tokens", 0))
    return BatchResultRow(
        custom_id=custom_id,
        response_text="".join(text_parts),
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
    )


def _custom_id_shape_error(entry: Any) -> str | None:
    """Reason a result entry's ``custom_id`` cannot identify a row, or ``None`` (#333)."""
    if not hasattr(entry, "custom_id"):
        return "result entry carried no custom_id"
    custom_id = entry.custom_id
    if not isinstance(custom_id, str):
        return f"custom_id is {type(custom_id).__name__}-shaped, expected a non-empty str"
    if not custom_id:
        return "result entry carried an empty custom_id"
    return None


#: Token attributes every succeeded row's ``usage`` must expose. Absence is a
#: shape failure, not a zero: a request that succeeded consumed input tokens.
_USAGE_TOKEN_ATTRS = ("input_tokens", "output_tokens")


# The JSON-shape vocabulary moved to `cost_optimizer/shapes.py` (#215). It was
# argued out here in #213 — "`Mapping`/`Sequence` rather than `dict`/`list` so
# the JSON alphabet's near relatives … land on the same side" — and
# `cache_wrapper.py` was still saying `dict`/`list` at four sites, with the
# silent-`$0.00` consequence #209's docstring describes. A rule stated in prose
# in one module is not a rule the sibling module has.


def _succeeded_row_shape_error(message: Any) -> str | None:
    """Reason a succeeded row's ``message`` cannot be read, or ``None`` (#211).

    ``_from_sdk_result_row`` reads a succeeded row entirely through ``getattr``.
    That is a *consistent* contract — unlike ``cache_wrapper._get_usage`` there
    is no dict road to be asymmetric with — and a dict *entry* already fails
    loudly at the first hop. What had no guard at all was a dict-shaped value
    **nested inside** an object-shaped entry, which is what a gateway/proxy
    client, a ``model_dump()``-style payload, or a downstream consumer's
    hand-built fake produces. Measured on the unfixed code:

    ======================  ================  ====  =====  =======
    content                 ``response_text``  in    out    error
    ======================  ================  ====  =====  =======
    object block            ``'hello'``        10     5     None
    **dict** block          ``''``             10     5     None
    object + **dict** usage ``'hello'``         0     0     None
    object + **no** usage   ``'hello'``         0     0     None
    ======================  ================  ====  =====  =======

    **This discriminates on shape, never on outcome, and that is the load-bearing
    choice.** The tempting guard — "a succeeded row with empty
    ``response_text`` is malformed" — passes every row in that table and then
    flags two correct ones: a ``tool_use``-only response has object blocks that
    carry no ``.text`` at all, and an empty ``content`` list is a legitimate
    empty completion. Both must keep ``error=None``.

    And it deliberately does **not** claim a value that was read and found
    unreasonable. ``_MalformedUsage(NaN, "abc")`` still abstains to ``0`` with
    no error, per #136: token accounting is best-effort observability gathered
    after the row already succeeded. Unreadable is a shape problem; unreasonable
    is a value problem, and only the first one hides work that actually
    happened.

    Returns a field-named reason so the ``error`` string says which nested
    value broke, matching how the two branches above it name theirs.
    """
    if message is None:
        return "succeeded result carried no message"

    content = getattr(message, "content", None)
    # The sibling of "carried no usage", and it is the same argument: absence
    # is a shape failure, not an empty answer. A succeeded request produced
    # content the way it consumed tokens, so a message with no `content` at all
    # is a row we could not read — not a row that legitimately said nothing
    # (#213). `getattr(..., None)` returns `None` for the absent attribute and
    # `[]` for the empty list, so this cannot reach the legitimate empty
    # completion, which keeps `error=None` and has its own row in the matrix.
    if content is None:
        return "succeeded result carried no content"
    # A `str` iterates into characters and a `Mapping` into its keys; both then
    # take the `getattr(block, "text", None)` road, contribute nothing, and
    # join to `''`. Neither is a sequence of content blocks, and both were
    # silent.
    if isinstance(content, (str, bytes, Mapping)):
        return f"content is {type(content).__name__}-shaped, expected a sequence of blocks"
    # `is_block_sequence` excludes `str`/`bytes`/`Mapping` too, which the branch
    # directly above has already diagnosed with its own (different) message — so
    # this stays exactly the test it was, spelled from the shared vocabulary.
    if not is_block_sequence(content):
        return f"content is not a sequence of blocks; got {type(content).__name__}"
    for index, block in enumerate(content):
        if is_decoded_json_value(block):
            shape = "None" if block is None else f"{type(block).__name__}-shaped"
            return f"content block {index} is {shape}, expected an object with .text"

    usage = getattr(message, "usage", None)
    if usage is None:
        return "succeeded result carried no usage"
    if isinstance(usage, Mapping):
        return "usage is dict-shaped, expected an object with .input_tokens/.output_tokens"
    missing = [name for name in _USAGE_TOKEN_ATTRS if not hasattr(usage, name)]
    if missing:
        # Absent, not garbage: `getattr(usage, name, 0)` would have returned a
        # fabricated 0 for a request that demonstrably consumed tokens.
        return f"usage is missing {', '.join(missing)}"
    return None


# ----------------------------------------------------------------------
# Cost comparison
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class BatchCostQuote:
    """Per-model rate quoted by the caller for the cost comparison.

    Prices are caller-supplied — no defaults shipped (D-003 posture
    extended to the batch axis): a downstream operator's actual
    contract may differ from public list, and we refuse to fabricate.
    """

    model: str
    input_per_mtok: float
    output_per_mtok: float

    def __post_init__(self) -> None:
        # Mirror `ModelPricing.__post_init__` (#71) on the batch axis: a
        # negative rate inverts the sign of the savings math in
        # `compare_realtime_vs_batch`, and a non-finite rate (NaN/+/-Inf)
        # poisons `realtime_total`/`batch_total` → the rounded NaN/Inf
        # propagates into `CostComparison` and onto the savings dashboard.
        # The `savings_pct … if realtime_total > 0 else 0.0` guard makes it
        # worse by masking the percentage to a clean 0.0 while the dollar
        # fields carry garbage. Sign-only checks miss non-finite values
        # (`NaN < 0.0` and `inf < 0.0` are both False), so widen to finiteness
        # like the portfolio-wide sweep already applied to `ModelPricing`.
        if not isinstance(self.model, str) or not self.model:
            raise ValueError(f"model must be a non-empty string; got {self.model!r}")
        for name, value in (
            ("input_per_mtok", self.input_per_mtok),
            ("output_per_mtok", self.output_per_mtok),
        ):
            # `isinstance` first (short-circuits before `math.isfinite`): a
            # present-but-non-numeric price (a str/None from a JSON-decoded / config
            # quote) hit the bare `math.isfinite(value)` and raised a raw TypeError
            # instead of this field-named ValueError — sibling of the #142 gap.
            # `bool` is excluded explicitly (it subclasses `int`): a JSON
            # `true`/`false` otherwise passed every check and fabricated a $1/$0
            # per-MTok rate — the same bool-is-int-subclass hole `ModelPricing`
            # carried, mirrored here.
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                # `is_finite`, not `math.isfinite`: an int above ~1.8e308 (a JSON
                # `1` + 400 zeros) made the bare call raise a raw OverflowError (#344).
                or not is_finite(value)
                or value < 0.0
            ):
                raise ValueError(f"{name} must be a finite number >= 0.0; got {value!r}")


@dataclass(frozen=True)
class CostComparison:
    realtime_usd: float
    batch_usd: float
    savings_usd: float
    savings_pct: float
    n_rows: int


def compare_realtime_vs_batch(
    rows: Sequence[BatchResultRow],
    prices: dict[str, BatchCostQuote],
    *,
    discount: float = BATCH_DISCOUNT_FACTOR,
    model_of: dict[str, str] | None = None,
) -> CostComparison:
    """Compare realtime vs batch USD totals for the per-row token counts.

    ``prices`` is a dict mapping model id → ``BatchCostQuote``.
    ``model_of`` maps ``custom_id → model`` so the function can pick
    the right rate per row when a batch spans multiple models; if
    omitted, the function assumes a single-model batch and reads the
    model from the first matching ``BatchCostQuote`` (raises if there
    are ≠1 quote entries).
    """
    # `isinstance` first: `discount` is a documented per-call override operators
    # pull from a JSON contract/config/env, so a present-but-non-numeric value
    # (a str like "0.5", or None) reached the bare chained comparison
    # `0.0 <= discount <= 1.0` and raised a raw TypeError ("'<=' not supported
    # between ...") instead of this field-named ValueError. NaN/Inf already fall
    # through the comparison to the clean ValueError; only the non-numeric branch
    # leaked — sibling of the #142 present-but-non-numeric class. `bool` is
    # excluded explicitly (it subclasses `int`): `discount=True` otherwise passed
    # (`0.0 <= 1 <= 1.0`) and applied *no* discount (savings 0%), and
    # `discount=False` applied a *full* discount (batch free, savings 100%) —
    # both mis-price the dashboard, the bool-is-int-subclass class one axis over.
    if (
        isinstance(discount, bool)
        or not isinstance(discount, (int, float))
        or not 0.0 <= discount <= 1.0
    ):
        raise ValueError(f"discount must be a number in [0.0, 1.0]; got {discount!r}")
    # Each key is the model id its quote prices (#325). The single-model path
    # below reads the model from the quote and the row loop looks it up by key,
    # and nothing compared the two: quotes filed under each other's keys priced
    # every row at the other model's rate, silently, and one quote under an
    # alias key raised a KeyError naming a model that *was* in the table.
    for key, entry in prices.items():
        if not isinstance(entry, BatchCostQuote):
            raise ValueError(
                f"prices[{key!r}] must be a BatchCostQuote; got {type(entry).__name__}"
            )
        if entry.model != key:
            raise ValueError(
                f"prices[{key!r}] holds the quote for {entry.model!r}; "
                "each key must be its quote's model id"
            )
    if not rows:
        return CostComparison(0.0, 0.0, 0.0, 0.0, 0)
    if model_of is None:
        if len(prices) != 1:
            raise ValueError(
                "model_of=None requires exactly one entry in prices "
                f"(got {len(prices)}); pass model_of for multi-model batches"
            )
        only_model = next(iter(prices.values())).model
        model_of = {r.custom_id: only_model for r in rows}

    realtime_total = 0.0
    batch_total = 0.0
    counted_rows = 0
    for row in rows:
        if row.error is not None:
            continue  # failed rows aren't billed for either path
        model = model_of.get(row.custom_id)
        if model is None:
            raise KeyError(f"model_of missing entry for custom_id={row.custom_id!r}")
        quote = prices.get(model)
        if quote is None:
            raise KeyError(f"prices missing entry for model={model!r}")
        # A count too large for a float made the multiply below raise a raw
        # OverflowError (#350). `_from_sdk_result_row` no longer produces one,
        # but a hand-built row still can, and `BatchResultRow` admits any int.
        for name in ("prompt_tokens", "completion_tokens"):
            if not is_finite(getattr(row, name)):
                raise ValueError(
                    f"rows[custom_id={row.custom_id!r}].{name} is too large to price as a float"
                )
        prompt_usd = row.prompt_tokens * quote.input_per_mtok / 1_000_000
        completion_usd = row.completion_tokens * quote.output_per_mtok / 1_000_000
        realtime_total += prompt_usd + completion_usd
        batch_total += (prompt_usd + completion_usd) * discount
        counted_rows += 1
    # A count a float CAN hold still overflows the multiply (`10**308 * 3.0` is
    # inf), and so can the sum. That published `realtime_usd=inf` beside
    # `savings_usd=nan, savings_pct=nan`, silently (#350): the garbage-on-the-
    # dashboard outcome `BatchCostQuote.__post_init__` refuses for a rate.
    if not (math.isfinite(realtime_total) and math.isfinite(batch_total)):
        raise ValueError(
            "realtime/batch totals overflow a float; a row's token count is "
            f"too large to price (realtime_total={realtime_total!r})"
        )

    # Round the two published totals first, then derive savings_usd and
    # savings_pct from those rounded values. Rounding savings independently
    # from the unrounded difference let round(a) - round(b) != round(a - b)
    # (true ~half the time at odd half-cents), so the report's columns could
    # fail to reconcile — realtime_usd - batch_usd != savings_usd — which
    # reads as a math error in a savings report. Deriving from the published
    # figures keeps the report internally consistent.
    realtime_usd = round(realtime_total, 6)
    batch_usd = round(batch_total, 6)
    savings_usd = round(realtime_usd - batch_usd, 6)
    savings_pct = round(savings_usd / realtime_usd, 4) if realtime_usd > 0 else 0.0
    return CostComparison(
        realtime_usd=realtime_usd,
        batch_usd=batch_usd,
        savings_usd=savings_usd,
        savings_pct=savings_pct,
        n_rows=counted_rows,
    )


__all__ = [
    "AnthropicBatchBackend",
    "BATCH_DISCOUNT_FACTOR",
    "BatchBackend",
    "BatchCostQuote",
    "BatchJobMeta",
    "BatchRequest",
    "BatchResultRow",
    "CostComparison",
    "ENDED_CANCELED",
    "ENDED_FAILED",
    "ENDED_SUCCEEDED",
    "IN_PROGRESS",
    "IdempotencyConflict",
    "InMemoryBatchBackend",
    "JobNotComplete",
    "JobNotFound",
    "PENDING",
    "TERMINAL_STATUSES",
    "compare_realtime_vs_batch",
]
