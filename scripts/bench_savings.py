"""Run every shipped cost-reduction strategy on a hermetic synthetic workload.

What this produces:

- ``docs/savings.json`` — machine-readable record per strategy (rows
  processed, dollars spent, dollars saved vs. baseline, hit-rate or
  escalation-rate as applicable, plus the workload mix).
- ``docs/savings.md`` — human-readable table sourced from the JSON;
  the README links it.
- ``docs/savings_workload.json`` — the deterministic workload itself,
  committed so the numbers can be re-derived. All three names derive
  from ``--out``'s stem (``<stem>_workload.json``), so two runs in one
  directory keep their own provenance record instead of overwriting a
  shared one (#176).

The workload is **hermetic synthetic** with documented composition:

- 60% "redundant" — 12 template prompts, each in three phrasings (the
  template itself and two prefixed variants), so 36 distinct strings
  that repeat. At the bench's 0.95 threshold `SemanticCache` wins on
  the *repeats* only: a hit on a redundant row is always a byte-identical
  string seen before. The first sight of each of the 36 strings is a
  miss, because `HashEmbedder` scores two phrasings of one template
  between 0.41 and 0.84, below the threshold. The row measures exact
  repetition, not paraphrase matching (#390).
- 30% "easy" — short factual prompts the cheap model handles with
  high first-token confidence. The router should *not* escalate.
- 10% "hard" — open-ended prompts with high first-token entropy.
  The router *should* escalate to the strong model.

All token counts and logprobs are canned in the workload JSON so the
run is reproducible bit-for-bit. The pricing math is the real one
from `cost_optimizer.pricing`; the batch discount is the real
`BATCH_DISCOUNT_FACTOR`. No fabricated numbers — the README cites
what this script actually computed.

Two modes:

- ``--dry`` (default, CI-safe): uses the in-process stub client. No
  Anthropic SDK, no API key, no network. The whole run finishes in a
  couple of seconds.
- Without ``--dry``: not implemented in this PR. Same posture as
  ``scripts/tune_threshold.py`` (D-007): the operator wires real
  adapters and commits the measured `docs/savings_real.md` when
  they're ready.

Usage:
    python scripts/bench_savings.py --dry --out docs/savings
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypedDict

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from cost_optimizer.batch import (  # noqa: E402
    BATCH_DISCOUNT_FACTOR,
    BatchCostQuote,
    BatchRequest,
    BatchResultRow,
    InMemoryBatchBackend,
    compare_realtime_vs_batch,
)
from cost_optimizer.pricing import ModelPricing, get_pricing  # noqa: E402
from cost_optimizer.router import EntropySignal, UncertaintyRouter  # noqa: E402
from cost_optimizer.semantic_cache import (  # noqa: E402
    HashEmbedder,
    InMemoryStorage,
    SemanticCache,
)
from scripts._io import (  # noqa: E402
    artifact_path,
    atomic_write_text,
    check_writable,
    resolve_out_stem,
    standing_in_for_a_missing_stderr,
)

# ----------------------------------------------------------------------
# Workload generation (deterministic)
# ----------------------------------------------------------------------

CHEAP_MODEL = "claude-haiku-4-5"
STRONG_MODEL = "claude-opus-4-7"

# Output token counts are kept small because the focus of this bench is
# *input* economics (caching, routing, batching) — the savings story is
# dominated by prompt-side spend in production. Twelve templates feed
# the "redundant" partition; the easy/hard partitions have their own
# disjoint pools so semantic similarity doesn't bleed across classes.
REDUNDANT_TEMPLATES: tuple[str, ...] = (
    "Summarize our refund policy in two sentences.",
    "What are the steps to reset a customer password?",
    "List the supported payment methods.",
    "Explain how to cancel a subscription.",
    "When does a free trial expire?",
    "Describe the data-retention policy.",
    "What counts as a chargeback dispute?",
    "How do we handle GDPR data export requests?",
    "What is the SLA for billing inquiries?",
    "Describe the workflow for fraud review.",
    "What's the policy on partial refunds?",
    "How are recurring invoices generated?",
)

# Three phrasings per template; index modulo 3 selects the slot. They are
# NOT cache hits for one another: at the bench's threshold the HashEmbedder
# scores two phrasings of one template well below it (the measured range is
# in the module docstring, pinned by tests/test_bench_semantic_hit_classes.py),
# so each of the 36 strings misses once and then hits only its own exact
# repeats (#390). This comment used to say the embedder "sees these as highly
# similar", and nothing checked it.
_PARAPHRASE_PREFIXES: tuple[str, ...] = (
    "",  # canonical
    "Briefly: ",
    "Hey — quick one: ",
)

EASY_PROMPTS: tuple[str, ...] = (
    "What is 12 + 7?",
    "Capital of Japan?",
    "Day after Friday?",
    "Largest planet?",
    "Color of the sky on a clear day?",
    "Square root of 81?",
    "Year of the moon landing?",
    "Author of '1984'?",
)

HARD_PROMPTS: tuple[str, ...] = (
    "Argue both sides: should companies adopt a four-day work week?",
    "Outline a research plan for studying LLM hallucinations.",
    "Compare three competing theories of consciousness with citations.",
    "Draft a strategy for entering the Southeast Asian e-commerce market.",
)

# Logprob shapes for first-token uncertainty. Pinned = confident
# (cheap stays); uniform-over-five = uncertain (router escalates at any
# entropy threshold below ~1.6 nats). Same convention as
# scripts/tune_threshold.py so the two scripts read consistent.
_LOGP_PINNED: tuple[float, ...] = tuple(math.log(p) for p in (0.95, 0.025, 0.025))
_LOGP_UNIFORM5: tuple[float, ...] = tuple(math.log(0.2) for _ in range(5))


@dataclass(frozen=True)
class WorkloadRow:
    """One synthetic prompt with deterministic per-row metadata."""

    row_id: str
    class_: str  # "redundant" | "easy" | "hard"
    prompt: str
    system: str
    prompt_tokens: int
    completion_tokens: int
    first_token_logprobs: tuple[float, ...]
    cheap_quality: float
    strong_quality: float


def _ws_count(text: str) -> int:
    """Tokens approximated as whitespace-split words.

    Realistic Claude tokenization would split punctuation and produce a
    slightly higher count, but the savings *ratios* this script
    reports are unchanged by a constant scaling factor. The constant
    is documented here rather than buried in a magic multiplier.
    """
    return max(1, len(text.split()))


#: D-012's documented mix, in percent: redundant, easy, hard.
_MIX_PERCENT = (60, 30, 10)


def _mix_counts(n: int) -> tuple[int, int, int]:
    """Split `n` rows 60/30/10 as closely as integers allow (#262).

    Largest remainder: floor each share, then hand the rows left over to the
    classes with the largest fractional parts (ties in the order redundant,
    easy, hard). This flooring the first two and giving every remainder to
    `hard` made `--n 3` 67% hard and `--n 1` 100% hard -- and hard rows are
    the ones the router escalates, so the mix, not the strategy, moved the
    headline. Exact at the default `--n 500`.
    """
    exact = [n * p / 100 for p in _MIX_PERCENT]
    counts = [int(x) for x in exact]
    order = sorted(range(3), key=lambda i: (-(exact[i] - counts[i]), i))
    for i in order[: n - sum(counts)]:
        counts[i] += 1
    return counts[0], counts[1], counts[2]


def _build_workload(n: int = 500, seed: int = 0xC057) -> list[WorkloadRow]:
    """Deterministically build a workload of `n` rows.

    Split: 60% redundant, 30% easy, 10% hard, by largest-remainder rounding
    so the counts sum to `n` and none is more than a row from its share.
    """
    n_redundant, n_easy, n_hard = _mix_counts(n)

    # A stable system prompt shared by every row: the prefix prompt caching
    # would cache. It is 108 whitespace words (the bench's documented token
    # approximation), which is far below Haiku 4.5's 4096-token minimum
    # cacheable prefix, so `_run_prompt_cache` credits no caching on it (#266).
    # This comment used to say "200 words", and nothing checked it.
    system_prompt = (
        "You are a support assistant. Be concise, accurate, and refuse "
        "to answer when the question is outside the policy documents. "
        "When citing a policy, name the section. When the user asks for "
        "an explanation, use plain English and avoid jargon. When the "
        "user asks for a list, use a markdown bulleted list. When the "
        "user asks a factual question, answer with a single sentence. "
        "When the user requests a refund, confirm the order id, the "
        "reason, and the amount before promising anything. When the "
        "user asks about a third-party tool, point them at the official "
        "documentation rather than inventing an answer. Always end with "
        "'Is there anything else?'."
    )
    system_prompt_tokens = _ws_count(system_prompt)

    rows: list[WorkloadRow] = []

    # Redundant — 12 templates x 3 phrasings, cycled, so each of the 36
    # strings repeats. The semantic cache hits on those exact repeats.
    for i in range(n_redundant):
        template_idx = i % len(REDUNDANT_TEMPLATES)
        paraphrase_idx = (i // len(REDUNDANT_TEMPLATES)) % len(_PARAPHRASE_PREFIXES)
        prompt = _PARAPHRASE_PREFIXES[paraphrase_idx] + REDUNDANT_TEMPLATES[template_idx]
        # Easy class but redundant — confident first token, cheap handles.
        rows.append(
            WorkloadRow(
                row_id=f"red-{i:04d}",
                class_="redundant",
                prompt=prompt,
                system=system_prompt,
                prompt_tokens=system_prompt_tokens + _ws_count(prompt),
                completion_tokens=18,
                first_token_logprobs=_LOGP_PINNED,
                cheap_quality=0.92,
                strong_quality=0.95,
            )
        )

    # Easy — short factual; the `(q#N)` suffix makes every string unique, so
    # no exact repeats. Two of them can still score at or above the threshold
    # (none does in the default 500 rows).
    for i in range(n_easy):
        prompt = EASY_PROMPTS[i % len(EASY_PROMPTS)] + f" (q#{i})"
        rows.append(
            WorkloadRow(
                row_id=f"easy-{i:04d}",
                class_="easy",
                prompt=prompt,
                system=system_prompt,
                prompt_tokens=system_prompt_tokens + _ws_count(prompt),
                completion_tokens=8,
                first_token_logprobs=_LOGP_PINNED,
                cheap_quality=0.93,
                strong_quality=0.94,
            )
        )

    # Hard — open-ended, router escalates. Unique by the `(variant N)` suffix,
    # but long enough that two of them can reach the threshold: in the default
    # 500 rows one does (see `_replay_semantic_cache`).
    for i in range(n_hard):
        prompt = HARD_PROMPTS[i % len(HARD_PROMPTS)] + f" (variant {i})"
        rows.append(
            WorkloadRow(
                row_id=f"hard-{i:04d}",
                class_="hard",
                prompt=prompt,
                system=system_prompt,
                prompt_tokens=system_prompt_tokens + _ws_count(prompt),
                completion_tokens=160,
                first_token_logprobs=_LOGP_UNIFORM5,
                cheap_quality=0.55,
                strong_quality=0.90,
            )
        )

    # Stable deterministic order: hash row_id+seed and sort by it. This
    # interleaves the classes so cumulative savings curves look real
    # rather than three flat shelves.
    def _sort_key(r: WorkloadRow) -> str:
        return hashlib.sha256(f"{seed}:{r.row_id}".encode()).hexdigest()

    rows.sort(key=_sort_key)
    return rows


# ----------------------------------------------------------------------
# Strategy runners
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class StrategyResult:
    """One row in the savings table; one strategy applied to the workload."""

    strategy: str
    n_rows: int
    total_usd: float
    baseline_usd: float
    saved_usd: float
    # `None` means "there was no population to measure", not "the measurement
    # came out at the bottom of its range". Both of these are ratios, and both
    # published a literal `0.0` on an empty workload -- the floor of the range
    # in each case. D-018 ruled on exactly this for the sibling script's
    # per-class quality means; D-019 applies it here. `n_rows`, `total_usd`,
    # `baseline_usd` and `saved_usd` are sums, not ratios, and keep their real
    # zero. (#223)
    saved_pct: float | None
    mean_quality: float | None
    extra: dict[str, Any] = field(default_factory=dict)
    # Optional canonical RouterStats snapshot (#64). Only populated on
    # the uncertainty-router strategy row; `None` everywhere else so the
    # four non-router rows stay unchanged in shape. Carries the same
    # data `UncertaintyRouter.dump_stats_json` (#62) writes: total_routes,
    # escalations, cheap_only, per_signal_trips, per_signal_measured,
    # escalation_rate. Exposed in docs/savings.json for dashboard
    # consumers; the markdown sink ignores it.
    router_stats: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        # Nine-field contract (#54 + #64) — replaces `asdict(s)` in the
        # _build_payload list-comp so a future internal-only field on
        # StrategyResult can't silently leak into docs/savings.json or
        # the dashboard at cost_optimizer/dashboard/app.py.
        # `extra` is shallow-copied so caller mutation of the returned
        # dict doesn't bleed back into the frozen dataclass; `router_stats`
        # is shallow-copied for the same reason when present.
        return {
            "strategy": self.strategy,
            "n_rows": self.n_rows,
            "total_usd": self.total_usd,
            "baseline_usd": self.baseline_usd,
            "saved_usd": self.saved_usd,
            "saved_pct": self.saved_pct,
            "mean_quality": self.mean_quality,
            "extra": dict(self.extra),
            "router_stats": (
                {k: (dict(v) if isinstance(v, dict) else v) for k, v in self.router_stats.items()}
                if self.router_stats is not None
                else None
            ),
        }


def _dollars_input_only(prompt_tokens: int, *, model: str) -> float:
    """Cost of `prompt_tokens` at `model`'s standard input rate.

    Output cost is intentionally excluded from the per-strategy
    baseline because none of the four strategies move output cost.
    Output is a constant pass-through and would dominate the table
    while contributing zero to the comparison.
    """
    pricing = get_pricing(model)
    return prompt_tokens * pricing.input_per_mtok / 1_000_000


def _ratio_or_none(numerator: float, denominator: int, *, places: int = 4) -> float | None:
    """A ratio over an empty population is `None`, not the floor of its range.

    Every quantity this guards -- `mean_quality`, `hit_rate`, `escalation_rate`,
    `saved_pct` -- lives on a range whose *bottom* is `0.0`, and each previously
    published exactly that when the denominator was zero. A judge mean of `0.0`
    is the worst measurable outcome, not an abstention; a `hit_rate` of `0.0`
    says every lookup missed, not that nothing was looked up. That is D-018's
    argument, applied to the second script (D-019, #223).

    The abstention keys off **the denominator being zero**, never off the
    computed value being zero. A real all-worst-case workload genuinely scoring
    `0.0` must stay `0.0`: `round(0.0, 4)` is falsy, so a `... or None` at the
    call site or at egress would launder a real measurement into `null`. That
    neighbour is exactly the one D-018 rejected.

    Sums over the population are *not* ratios and keep their real zero --
    `n_rows`, `total_usd` and `saved_usd` over an empty workload really are 0.
    """
    if denominator == 0:
        return None
    return round(numerator / denominator, places)


def _published_saved_usd(baseline: StrategyResult, total_usd: float) -> float:
    """Dollars saved, computed from the two numbers published beside it.

    Every row publishes `baseline_usd`, `total_usd` and `saved_usd`, and a
    reader checks the table by subtracting. The saving used to be the *rounded*
    baseline minus the *unrounded* total, so the three came from two different
    roundings and did not add up: n=5 batch published spent 0.000289 + saved
    0.000289 against a baseline of 0.000579. At equal spend the residue was a
    tiny negative that rounded to `-0.0` -- a zero-hit semantic cache read as
    `$-0.0000 | -0.0%`, a loss for a strategy that neither saved nor lost
    (#255). Subtracting the published values makes equal spend an exact `+0.0`
    (`x - x` is positive zero) and leaves a real loss negative, so no sign
    needs laundering afterwards.
    """
    return round(baseline.total_usd - total_usd, 6)


def _saved_pct_or_none(saved: float, baseline: StrategyResult) -> float | None:
    """Savings as a fraction of the baseline spend, or `None` when there was none.

    Same rule as `_ratio_or_none` with a different denominator: `saved_pct` was
    `0.0` whenever `baseline.total_usd` was not positive, and `0.0` there reads
    as "this strategy saved nothing" -- a real and unflattering result -- rather
    than "there was no spend to save against". (D-019, #223)

    Reachable only on an empty workload today: every row `_build_workload`
    produces carries at least 111 prompt tokens, so a baseline over one or more
    rows always costs something. The guard is kept general because it is the
    denominator that matters, not how the denominator got to zero.
    """
    if baseline.total_usd > 0:
        return round(saved / baseline.total_usd, 4)
    return None


def _run_baseline(workload: list[WorkloadRow]) -> StrategyResult:
    """No optimization — every request goes to the cheap model, full input price.

    Every other strategy is graded against this baseline. Quality is
    the cheap-model quality across all rows since this baseline never
    escalates.
    """
    total = 0.0
    qualities = 0.0
    for r in workload:
        total += _dollars_input_only(r.prompt_tokens, model=CHEAP_MODEL)
        qualities += r.cheap_quality
    n = len(workload)
    return StrategyResult(
        strategy="baseline (no optimization, cheap model)",
        n_rows=n,
        total_usd=round(total, 6),
        baseline_usd=round(total, 6),
        saved_usd=0.0,
        # The baseline is graded against itself, so "saved 0.0%" is a real
        # measurement whenever there is a population to measure -- this is not
        # a `_saved_pct_or_none` case, it is a definitional zero. On an empty
        # workload there is no population, and a row reading `0.0%` beside a
        # `None` mean_quality would be incoherent about whether anything ran
        # (D-019, #223).
        saved_pct=None if n == 0 else 0.0,
        mean_quality=_ratio_or_none(qualities, n),
    )


def _prompt_cache_row_cost(
    r: WorkloadRow, pricing: ModelPricing, seen_prefix: dict[str, bool]
) -> tuple[float, str]:
    """One row's input dollars under prompt caching, and what the API did.

    Returns ``(cost, kind)`` with ``kind`` one of ``"write"``, ``"read"`` or
    ``"uncached"``. The API does not cache a prefix shorter than the model's
    minimum (#266): such a row is billed as ordinary input, with no write
    surcharge and no read discount. The strategy row and the cumulative series
    both price rows through here, so the two cannot drift apart. They did
    once: the series kept its own copy of this arithmetic.
    """
    rate = pricing.input_per_mtok / 1_000_000
    user_tokens = max(1, r.prompt_tokens - _ws_count(r.system))
    prefix_tokens = r.prompt_tokens - user_tokens
    if prefix_tokens < (pricing.min_cacheable_tokens or 0):
        return r.prompt_tokens * rate, "uncached"
    if not seen_prefix.get(r.system, False):
        seen_prefix[r.system] = True
        return prefix_tokens * rate * pricing.cache_write_multiplier + user_tokens * rate, "write"
    return prefix_tokens * rate * pricing.cache_read_multiplier + user_tokens * rate, "read"


def _run_prompt_cache(workload: list[WorkloadRow], baseline: StrategyResult) -> StrategyResult:
    """Anthropic prompt caching: pay 1.25× on first cache write per system
    prefix, 0.10× on every subsequent hit of that prefix.

    The system prompt is the same string for the whole workload (the
    canonical "long stable prefix" case), so the first row writes and
    every later row reads. The user-message portion of the prompt is
    *not* cached (we'd need a stable message-prefix per template;
    that's the messages_prefix=True path which adds bookkeeping). This
    is the conservative number — real apps will cache more.
    """
    pricing = get_pricing(CHEAP_MODEL)

    total = 0.0
    counts = {"write": 0, "read": 0, "uncached": 0}
    qualities = 0.0
    seen_prefix: dict[str, bool] = {}
    # A prefix below the model's minimum cacheable length is not cached (#266).
    # This row used to charge 1 write + 499 reads on a 108-token prefix that
    # Haiku 4.5 (minimum 4096) would never cache, and published 84% saved; it
    # now carries the prefix length and the minimum so the zero explains itself.
    max_prefix = 0
    for r in workload:
        cost, kind = _prompt_cache_row_cost(r, pricing, seen_prefix)
        total += cost
        counts[kind] += 1
        max_prefix = max(
            max_prefix, r.prompt_tokens - max(1, r.prompt_tokens - _ws_count(r.system))
        )
        qualities += r.cheap_quality

    n = len(workload)
    total_usd = round(total, 6)
    saved = _published_saved_usd(baseline, total_usd)
    pct = _saved_pct_or_none(saved, baseline)
    return StrategyResult(
        strategy="prompt caching (system prefix)",
        n_rows=n,
        total_usd=total_usd,
        baseline_usd=baseline.total_usd,
        saved_usd=saved,
        saved_pct=pct,
        mean_quality=_ratio_or_none(qualities, n),
        extra={
            "cache_writes": counts["write"],
            "cache_reads": counts["read"],
            "prefix_tokens": max_prefix,
            "min_cacheable_tokens": pricing.min_cacheable_tokens,
        },
    )


#: The semantic-cache row's similarity threshold (D-006 default).
SEMANTIC_CACHE_THRESHOLD = 0.95


@dataclass(frozen=True)
class SemanticCacheOutcome:
    """What the bench's semantic cache did with one workload row."""

    row: WorkloadRow
    hit: bool
    #: Similarity of the nearest stored entry (0.0 against an empty cache).
    similarity: float
    #: On a hit, the prompt whose stored entry was served; `None` on a miss.
    served_prompt: str | None


def _replay_semantic_cache(workload: list[WorkloadRow]) -> Iterator[SemanticCacheOutcome]:
    """Run `workload` through the bench's semantic cache, one outcome per row.

    The published row is built from this replay, and so is the test that
    classifies its hits (#390), so the two cannot describe different runs.
    On the default 500 rows the 265 hits are 264 exact repeats of a string
    already stored, 0 hits between two phrasings of one template, and 1 hit
    between two different prompts: row `hard-0018`, "... (variant 18)", is
    served the entry stored for "... (variant 34)" at a similarity of 0.95,
    which only just meets the threshold.
    """
    cache = SemanticCache(
        embedder=HashEmbedder(),
        storage=InMemoryStorage(),
        similarity_threshold=SEMANTIC_CACHE_THRESHOLD,
    )
    prompt_by_key: dict[str, str] = {}
    for r in workload:
        result = cache.lookup(r.prompt, model=CHEAP_MODEL)
        if result.hit:
            served = prompt_by_key[str(result.matched_record_key)]
            yield SemanticCacheOutcome(r, True, result.similarity, served)
            continue
        # Miss → the caller pays for the model call, then the response is cached.
        key = cache.put(
            r.prompt,
            payload={"response": "stub", "tokens": r.completion_tokens},
            model=CHEAP_MODEL,
            tags=(r.class_,),
        )
        prompt_by_key[key] = r.prompt
        yield SemanticCacheOutcome(r, False, result.similarity, None)


def _run_semantic_cache(workload: list[WorkloadRow], baseline: StrategyResult) -> StrategyResult:
    """Embedding-keyed response cache. Hit = skip the model call entirely.

    Threshold 0.95 (D-006 default). Tag the workload with row class so
    invalidation can hit one slice; we don't exercise invalidation in
    this run but the bookkeeping is real.

    What the hits are is in `_replay_semantic_cache`: on this workload they
    are exact repeats, not paraphrases.
    """
    total = 0.0
    n_hits = 0
    n_misses = 0
    qualities = 0.0
    for outcome in _replay_semantic_cache(workload):
        r = outcome.row
        qualities += r.cheap_quality
        if outcome.hit:
            # No model call; zero token spend on the cache hit.
            n_hits += 1
            continue
        # Miss → call the model (charge baseline cost).
        total += _dollars_input_only(r.prompt_tokens, model=CHEAP_MODEL)
        n_misses += 1

    n = len(workload)
    total_usd = round(total, 6)
    saved = _published_saved_usd(baseline, total_usd)
    pct = _saved_pct_or_none(saved, baseline)
    return StrategyResult(
        strategy=f"semantic cache (HashEmbedder, threshold {SEMANTIC_CACHE_THRESHOLD})",
        n_rows=n,
        total_usd=total_usd,
        baseline_usd=baseline.total_usd,
        saved_usd=saved,
        saved_pct=pct,
        mean_quality=_ratio_or_none(qualities, n),
        extra={
            "hits": n_hits,
            "misses": n_misses,
            "hit_rate": _ratio_or_none(n_hits, n),
        },
    )


class _StubResponse:
    """Duck-typed response object the EntropySignal can read."""

    def __init__(self, *, prompt: str, logprobs: tuple[float, ...]) -> None:
        self.prompt = prompt
        self.first_token_logprobs = list(logprobs)
        self.text = ""


class _StubCheapAdapter:
    """Adapter the router calls. Maps workload rows to canned responses."""

    def __init__(self, by_row_id: dict[str, WorkloadRow]) -> None:
        self._by_row_id = by_row_id

    def call_cheap(self, request: Any) -> Any:
        row_id = request["row_id"]
        row = self._by_row_id[row_id]
        return _StubResponse(prompt=row.prompt, logprobs=row.first_token_logprobs)


def _run_router(workload: list[WorkloadRow], baseline: StrategyResult) -> StrategyResult:
    """Uncertainty-routed cheap → strong fallback.

    Pays cheap on every row; pays *additional* strong cost on the
    escalated rows (the cheap call already happened). Quality on
    escalated rows is the strong-quality score; quality on cheap-only
    rows is cheap-quality.
    """
    by_row_id = {r.row_id: r for r in workload}
    router = UncertaintyRouter(
        cheap_model=CHEAP_MODEL,
        strong_model=STRONG_MODEL,
        cheap_adapter=_StubCheapAdapter(by_row_id),
        signals=[EntropySignal(threshold=1.5)],
    )

    total = 0.0
    n_escalated = 0
    qualities = 0.0
    for r in workload:
        # Cheap cost is always paid.
        total += _dollars_input_only(r.prompt_tokens, model=CHEAP_MODEL)
        decision = router.route({"row_id": r.row_id})
        if decision.triggered_signal is not None:
            n_escalated += 1
            total += _dollars_input_only(r.prompt_tokens, model=STRONG_MODEL)
            qualities += r.strong_quality
        else:
            qualities += r.cheap_quality

    n = len(workload)
    total_usd = round(total, 6)
    saved = _published_saved_usd(baseline, total_usd)
    pct = _saved_pct_or_none(saved, baseline)
    return StrategyResult(
        strategy="uncertainty router (entropy threshold 1.5)",
        n_rows=n,
        total_usd=total_usd,
        baseline_usd=baseline.total_usd,
        saved_usd=saved,
        saved_pct=pct,
        mean_quality=_ratio_or_none(qualities, n),
        extra={
            "escalated": n_escalated,
            "escalation_rate": _ratio_or_none(n_escalated, n),
        },
        # #64: canonical RouterStats snapshot from the router itself —
        # surfaces per-signal accounting (per_signal_trips,
        # per_signal_measured) that the manual `extra` counters can't
        # represent, so the dashboard can render per-signal escalation
        # cost alongside cache savings.
        router_stats=router.stats.to_dict(),
    )


def _run_batch(workload: list[WorkloadRow], baseline: StrategyResult) -> StrategyResult:
    """Batch API: every request goes through the batch endpoint at 0.5×.

    Uses the in-memory backend so the lifecycle runs hermetically;
    the cost math goes through the real ``compare_realtime_vs_batch``
    against caller-supplied quotes (D-003 posture). Quality is the
    cheap-model quality — batch doesn't change which model answers.
    """
    backend = InMemoryBatchBackend()
    requests = [
        BatchRequest(
            custom_id=r.row_id,
            user=r.prompt,
            model=CHEAP_MODEL,
            system=r.system,
        )
        for r in workload
    ]
    if not requests:
        # Empty workload: the batch backend rejects an empty submit, and there
        # is nothing to price. Return early so the whole bench still completes
        # on a degenerate workload, matching the other strategies.
        #
        # Reached through `run_bench(n=0)`, not from the CLI: #80 added this
        # branch when `--n 0` was accepted, and #157 later gave `main` a
        # `--n < 1` → exit 2 guard. The comment used to name `--n 0` as the
        # repro, which now exits 2 before the bench runs.
        #
        # The sums are real -- nothing was spent, and the whole baseline is
        # "saved" by not running. The *ratios* are not: they have no population
        # to be a ratio over, so they abstain rather than reporting the floor of
        # their range (D-019, #223).
        return StrategyResult(
            strategy=f"batch API (discount {BATCH_DISCOUNT_FACTOR:.2f}×)",
            n_rows=0,
            total_usd=0.0,
            baseline_usd=baseline.total_usd,
            saved_usd=round(baseline.total_usd, 6),
            saved_pct=_saved_pct_or_none(baseline.total_usd, baseline),
            mean_quality=None,
            extra={
                "discount_factor": BATCH_DISCOUNT_FACTOR,
                "compare_savings_pct_with_outputs": None,
            },
        )
    job = backend.submit(requests, idempotency_key="bench-savings-2026-05-17")
    rows_in: list[BatchResultRow] = [
        BatchResultRow(
            custom_id=r.row_id,
            response_text="stub",
            prompt_tokens=r.prompt_tokens,
            completion_tokens=r.completion_tokens,
        )
        for r in workload
    ]
    backend.complete(job.job_id, results=rows_in)
    out = backend.results(job.job_id)
    pricing = get_pricing(CHEAP_MODEL)
    quote = BatchCostQuote(
        model=CHEAP_MODEL,
        input_per_mtok=pricing.input_per_mtok,
        output_per_mtok=pricing.input_per_mtok,  # input-only bench; quote both at input rate
    )
    cmp_ = compare_realtime_vs_batch(out, prices={CHEAP_MODEL: quote})

    # The bench grades only the input-token axis (output is held constant
    # across strategies); recompute total_usd input-only at the batch
    # rate so the table compares like-for-like.
    #
    # A `+=` loop, not `sum()` (#281). Since Python 3.12 `sum()` over floats is
    # compensated (Neumaier), so it no longer matches the plain left-to-right
    # accumulation `_run_baseline` and `_cumulative_savings` do. The difference
    # is a last bit, and on an odd baseline-token count the batch total sits on
    # a half-micro-dollar, where that bit decides which way `round(., 6)` goes:
    # on 3.12 the row published 0.000402 beside its own series' 0.000403 (n=7,
    # seed=99), and 3.11 published the other one. Same for `qualities`, which
    # must equal the baseline's -- the same model answers every row.
    rate = pricing.input_per_mtok / 1_000_000
    total = 0.0
    qualities = 0.0
    for r in workload:
        total += r.prompt_tokens * rate * BATCH_DISCOUNT_FACTOR
        qualities += r.cheap_quality
    n = len(workload)
    total_usd = round(total, 6)
    saved = _published_saved_usd(baseline, total_usd)
    pct = _saved_pct_or_none(saved, baseline)
    return StrategyResult(
        strategy=f"batch API (discount {BATCH_DISCOUNT_FACTOR:.2f}×)",
        n_rows=n,
        total_usd=total_usd,
        baseline_usd=baseline.total_usd,
        saved_usd=saved,
        saved_pct=pct,
        mean_quality=_ratio_or_none(qualities, n),
        extra={
            "discount_factor": BATCH_DISCOUNT_FACTOR,
            # compare_realtime_vs_batch sees both axes at the input rate
            # for the bench; its own savings_pct is the same shape as
            # ours but counts output tokens, so we surface it side by
            # side rather than overwriting the strategy figure.
            "compare_savings_pct_with_outputs": cmp_.savings_pct,
        },
    )


# ----------------------------------------------------------------------
# Cumulative savings (for the dashboard's line chart)
# ----------------------------------------------------------------------


#: One entry of the per-row cumulative series, as it appears in the JSON
#: artifact under ``cumulative_savings_by_strategy[<strategy>]``.
#:
#: This was declared ``dict[str, float]`` while two of its six keys carry
#: strings; nothing caught it because ``scripts/`` was outside the mypy gate
#: (#201). Nothing was *breaking* — the dashboard reads only ``row_index`` and
#: ``cumulative_saved_usd``, both numeric — but the annotation told a reader
#: (and any future consumer) that ``row_id`` and ``class`` were numbers.
#:
#: Functional form rather than the class statement because ``class`` is a
#: Python keyword and is the artifact's key name; renaming the key would move a
#: published JSON field.
CumulativeRow = TypedDict(
    "CumulativeRow",
    {
        "row_index": int,
        "row_id": str,
        "class": str,
        "baseline_total_usd": float,
        "strategy_total_usd": float,
        "cumulative_saved_usd": float,
    },
)


def _cumulative_savings(workload: list[WorkloadRow], strategy: str) -> list[CumulativeRow]:
    """Per-row cumulative $ saved vs baseline for `strategy`.

    Done as an independent pass instead of accumulating during the
    strategy runner so the runners stay easy to read and the
    cumulative series is a derived artifact (recomputable from the
    other outputs if anyone ever questions a number).
    """
    pricing = get_pricing(CHEAP_MODEL)
    rate = pricing.input_per_mtok / 1_000_000
    cumulative: list[CumulativeRow] = []

    seen_prefix: dict[str, bool] = {}
    cache = SemanticCache(
        embedder=HashEmbedder(),
        storage=InMemoryStorage(),
        similarity_threshold=SEMANTIC_CACHE_THRESHOLD,
    )
    by_row_id = {r.row_id: r for r in workload}
    router = UncertaintyRouter(
        cheap_model=CHEAP_MODEL,
        strong_model=STRONG_MODEL,
        cheap_adapter=_StubCheapAdapter(by_row_id),
        signals=[EntropySignal(threshold=1.5)],
    )

    running_baseline = 0.0
    running_strategy = 0.0
    for i, r in enumerate(workload, start=1):
        row_baseline = r.prompt_tokens * rate
        running_baseline += row_baseline

        if strategy == "prompt_cache":
            cost, _ = _prompt_cache_row_cost(r, pricing, seen_prefix)
        elif strategy == "semantic_cache":
            result = cache.lookup(r.prompt, model=CHEAP_MODEL)
            if result.hit:
                cost = 0.0
            else:
                cost = row_baseline
                cache.put(
                    r.prompt,
                    payload={"response": "stub"},
                    model=CHEAP_MODEL,
                    tags=(r.class_,),
                )
        elif strategy == "router":
            cost = row_baseline
            decision = router.route({"row_id": r.row_id})
            if decision.triggered_signal is not None:
                strong_pricing = get_pricing(STRONG_MODEL)
                cost += r.prompt_tokens * strong_pricing.input_per_mtok / 1_000_000
        elif strategy == "batch":
            cost = row_baseline * BATCH_DISCOUNT_FACTOR
        else:
            raise ValueError(f"unknown strategy: {strategy}")

        running_strategy += cost
        baseline_total_usd = round(running_baseline, 6)
        strategy_total_usd = round(running_strategy, 6)
        cumulative.append(
            {
                "row_index": i,
                "row_id": r.row_id,
                "class": r.class_,
                "baseline_total_usd": baseline_total_usd,
                "strategy_total_usd": strategy_total_usd,
                # From the two published totals, as `_published_saved_usd`
                # does per strategy: 302 of 2720 rows (n in 10/50/120/500)
                # used to disagree with their own neighbours by $0.000001.
                "cumulative_saved_usd": round(baseline_total_usd - strategy_total_usd, 6),
            }
        )
    return cumulative


# ----------------------------------------------------------------------
# Output formatting
# ----------------------------------------------------------------------


def _fmt_ratio(value: float | None, spec: str, *, absent: str) -> str:
    """Render a possibly-absent ratio for a human sink.

    `saved_pct` and `mean_quality` are `float | None` since D-019 (#223), and
    both sinks below formatted them with `:.1%` / `:.3f` -- which raise
    `TypeError: unsupported format string passed to NoneType.__format__`. Making
    the computation honest without this would have turned a fabricated number
    into a crash: a guard on the computation says nothing about the presentation.

    One helper for both sinks so the markdown table and the stdout summary
    cannot disagree about what an absent measurement looks like.
    """
    if value is None:
        return absent
    return format(value, spec)


def _format_markdown(payload: dict[str, Any], *, json_name: str = "savings.json") -> str:
    """Render the bench results as a markdown table for the README + docs.

    `json_name` is the JSON artifact this run wrote beside the table. The
    prose used to say "500-row" and "`savings.json`" whatever `--n` and
    `--out` were -- the canonical invocation is the one input where both are
    true, so the committed artifact could not show it (#255). The default
    keeps direct callers on the canonical name.
    """
    lines = [
        "# Savings benchmark",
        "",
        f"Synthetic {payload['n_rows']}-row workload, deterministic, hermetic. Numbers are "
        "what `scripts/bench_savings.py` produced on the host that wrote "
        "this file — re-run the script to refresh.",
        "",
        f"- Cheap model: `{CHEAP_MODEL}` "
        f"(${get_pricing(CHEAP_MODEL).input_per_mtok:.2f}/MTok input)",
        f"- Strong model: `{STRONG_MODEL}` "
        f"(${get_pricing(STRONG_MODEL).input_per_mtok:.2f}/MTok input)",
        f"- Workload mix: {payload['workload_mix']}",
        f"- Total prompt tokens (sum across rows): {payload['total_prompt_tokens']:,}",
        "",
        "| Strategy | Rows | $ spent | $ saved | % saved | Mean quality | Extra |",
        "| --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for row in payload["strategies"]:
        # `None` in `extra` is an absent ratio (`hit_rate` on zero lookups,
        # `escalation_rate` on zero routes), not the string "None" — render it
        # the same way the two ratio columns render theirs (D-019, #223).
        extra_fmt = (
            ", ".join(f"{k}={'—' if v is None else v}" for k, v in row["extra"].items()) or "—"
        )
        lines.append(
            f"| {row['strategy']} | {row['n_rows']} | "
            f"${row['total_usd']:.4f} | ${row['saved_usd']:.4f} | "
            f"{_fmt_ratio(row['saved_pct'], '.1%', absent='—')} | "
            f"{_fmt_ratio(row['mean_quality'], '.3f', absent='—')} | {extra_fmt} |"
        )
    lines.append("")
    lines.append(f"Cumulative savings per row (per strategy) live in `{json_name}`.")
    lines.append("The Streamlit dashboard renders those series; see the repo README.")
    return "\n".join(lines) + "\n"


# ----------------------------------------------------------------------
# Public entry point (also called from tests)
# ----------------------------------------------------------------------


def run_bench(*, n: int = 500, seed: int = 0xC057) -> dict[str, Any]:
    """Run every strategy and return the full result payload.

    Pure-function shape so tests can call without touching disk.
    """
    workload = _build_workload(n=n, seed=seed)

    baseline = _run_baseline(workload)
    prompt_cache = _run_prompt_cache(workload, baseline)
    semantic_cache = _run_semantic_cache(workload, baseline)
    router = _run_router(workload, baseline)
    batch = _run_batch(workload, baseline)

    strategies = [baseline, prompt_cache, semantic_cache, router, batch]

    mix = {
        "redundant": sum(1 for r in workload if r.class_ == "redundant"),
        "easy": sum(1 for r in workload if r.class_ == "easy"),
        "hard": sum(1 for r in workload if r.class_ == "hard"),
    }
    cumulative = {
        "prompt_cache": _cumulative_savings(workload, "prompt_cache"),
        "semantic_cache": _cumulative_savings(workload, "semantic_cache"),
        "router": _cumulative_savings(workload, "router"),
        "batch": _cumulative_savings(workload, "batch"),
    }

    return {
        "schema_version": 1,
        "mode": "dry",
        "n_rows": len(workload),
        "seed": seed,
        "cheap_model": CHEAP_MODEL,
        "strong_model": STRONG_MODEL,
        "workload_mix": mix,
        "total_prompt_tokens": sum(r.prompt_tokens for r in workload),
        "strategies": [s.to_dict() for s in strategies],
        "cumulative_savings_by_strategy": cumulative,
    }


def _write_workload(workload: list[WorkloadRow], out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 1,
        "rows": [
            {
                "row_id": r.row_id,
                "class": r.class_,
                "prompt": r.prompt,
                "prompt_tokens": r.prompt_tokens,
                "completion_tokens": r.completion_tokens,
                "first_token_logprobs": list(r.first_token_logprobs),
                "cheap_quality": r.cheap_quality,
                "strong_quality": r.strong_quality,
            }
            for r in workload
        ],
    }
    atomic_write_text(out, json.dumps(payload, indent=2, sort_keys=True))


#: The suffixes this script writes, so `--out docs/savings.json` still means the
#: stem `docs/savings` (#174) while `--out docs/savings.small` keeps its dot (#231).
ARTIFACT_SUFFIXES = (".json", ".md")
#: #176's provenance sidecar, appended to the same stem as the two artifacts.
WORKLOAD_SUFFIX = "_workload.json"


def main(argv: list[str] | None = None) -> int:
    # With stderr closed (`2>&-`) `sys.stderr` is `None`, and every `::error::`
    # line in `_main`, and argparse's usage text, went to stdout instead (#398).
    #
    # A `with` in a plain function rather than a decorator: a decorated `main`
    # is contextlib's wrapper, whose globals are not this module's (#384).
    with standing_in_for_a_missing_stderr():
        return _main(argv)


def _main(argv: list[str] | None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--dry",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "Run against the in-process stub (default). "
            "`--no-dry` opts into real-API mode, which currently errors out "
            "until the operator wires real adapters per D-007."
        ),
    )
    p.add_argument(
        "--out",
        default="docs/savings",
        help=(
            "Output stem; `<stem>.json`, `<stem>.md` and `<stem>_workload.json` "
            "are written next to it. A trailing `.json`/`.md` is stripped; any "
            "other dot is part of the stem."
        ),
    )
    p.add_argument("--n", type=int, default=500, help="Workload row count.")
    p.add_argument("--seed", type=int, default=0xC057, help="Deterministic order seed.")
    args = p.parse_args(argv)

    if not args.dry:
        print(
            "::error::real-API bench mode is not implemented in this PR. "
            "Run --dry to exercise the math + plumbing; the operator wires "
            "real adapters when they're ready to commit "
            "`docs/savings_real.md`. Same posture as scripts/tune_threshold.py.",
            file=sys.stderr,
        )
        return 2

    # `--n` is operator input: `--n 0` (or negative) runs to completion and emits
    # an all-$0.0000 "benchmark" over an empty workload — a vacuous, misleading
    # savings report, not a benchmark. Translate it to a clean stderr line + exit
    # 2 (the same operator-misconfig contract the `--no-dry` guard above honors),
    # matching the `--n >= 1` validation in the sibling bench scripts
    # (python-async-llm-pipelines, vector-search-at-scale). No fabricated numbers
    # ship from a degenerate run.
    if args.n < 1:
        print(f"::error::--n must be a positive integer; got {args.n}", file=sys.stderr)
        return 2

    # Resolve `--out` *before* the bench runs. `Path.with_suffix` raises
    # ValueError on a stem with no filename component (`''`, `.`, `/`), and it
    # does so outside the write-seam try below — so a stemless `--out` escaped
    # as a raw traceback at exit 1, the same "success"-range escape that guard
    # exists to close, for an adjacent kind of unusable `--out` (#174).
    # Checking here also means the operator isn't made to wait for a full bench
    # before being told the flag is wrong.
    try:
        # Every tail this script writes, the sidecar included (#239): with
        # only the two it can strip, `resolve_out_stem` could not see that a
        # stem ending in `_workload` names another stem's workload record.
        out_stem = resolve_out_stem(
            args.out, artifact_suffixes=(*ARTIFACT_SUFFIXES, WORKLOAD_SUFFIX)
        )
    except ValueError as e:
        print(f"::error::{e}", file=sys.stderr)
        return 2

    # All three names from one stem through one helper (#231, D-023): the
    # two siblings used `with_suffix`, which eats a dot that belongs to the
    # stem, and so overwrote the canonical `docs/savings.{json,md}` for
    # `--out docs/savings.small` while the sidecar below kept the dot.
    out_json = artifact_path(out_stem, ".json")
    out_md = artifact_path(out_stem, ".md")
    # Derived from the stem, like its two siblings above — not a constant
    # basename in the same directory. With the canonical `--out docs/savings`
    # the stem *is* `savings`, so all three names coincided and the divergence
    # was invisible; with any other stem the workload landed under a name that
    # didn't belong to it, and because the name was fixed, a second run in the
    # same directory silently overwrote the first run's record (#176). `--n`
    # and `--seed` are operator flags, so it is not even the same workload:
    # `--out d/savings --n 500` followed by `--out d/savings_small --n 25`
    # left the 500-row `savings.json` — the run whose table the README quotes
    # — sitting next to a 25-row workload. That file is the provenance record
    # D-012 rests on ("canned ... so the numbers are bit-for-bit
    # reproducible"); losing it silently is the failure D-012 exists to
    # prevent. This yields `docs/savings_workload.json` byte-identically for
    # the documented invocation, so the committed artifact is untouched.
    out_workload = artifact_path(out_stem, WORKLOAD_SUFFIX)
    # Every output is checked before the bench runs and before any is written
    # (#381). They are written one after another, so a refused `.md` (read-only
    # since #377, or a directory at that path) used to exit 2 with `.json`
    # already rewritten: the pair on disk came from two different runs.
    try:
        for out in (out_json, out_md, out_workload):
            check_writable(out)
    except OSError as e:
        print(f"::error::could not write bench artifacts: {e}", file=sys.stderr)
        return 2

    payload = run_bench(n=args.n, seed=args.seed)
    # The output stem is operator input too: an unwritable `--out` (a read-only
    # dir, a permission-denied path, or a path component that is a file) makes
    # `atomic_write_text` raise OSError, which without this guard escaped `main`
    # as a raw traceback at exit 1 — the "success" range — *after* the bench
    # already ran. Translate it to a clean stderr line + exit 2, matching the
    # `--no-dry` guard above and the portfolio write-seam contract
    # (llm-eval-harness#158/#159, python-async-llm-pipelines#84).
    try:
        atomic_write_text(out_json, json.dumps(payload, indent=2, sort_keys=True))
        # The name goes INTO the report's text, so it must be encodable. A
        # filesystem byte that is not UTF-8 arrives as a lone surrogate
        # (`surrogateescape`) and made writing the .md raise
        # UnicodeEncodeError -- a traceback -- on any filesystem that accepted
        # the name (ext4: CI), while APFS refused the name first and hid it.
        # Show such a byte as `\xff` instead.
        json_name = out_json.name.encode("utf-8", "surrogateescape").decode(
            "utf-8", "backslashreplace"
        )
        atomic_write_text(out_md, _format_markdown(payload, json_name=json_name))
        _write_workload(_build_workload(n=args.n, seed=args.seed), out_workload)
    except OSError as e:
        print(f"::error::could not write bench artifacts: {e}", file=sys.stderr)
        return 2

    print(f"bench wrote {out_json}")
    print(f"bench wrote {out_md}")
    print(f"workload   {out_workload}")
    for row in payload["strategies"]:
        print(
            f"  {row['strategy']:50s}  "
            f"${row['total_usd']:.4f}  saved ${row['saved_usd']:.4f}  "
            f"({_fmt_ratio(row['saved_pct'], '.1%', absent='n/a')})  "
            f"q={_fmt_ratio(row['mean_quality'], '.3f', absent='n/a')}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
