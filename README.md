# llm-cost-optimizer
> Production cost-reduction toolkit for LLM workloads: prompt caching, semantic cache, uncertainty-routed model fallback, batch API, and a savings dashboard.

![CI](https://github.com/jt-mchorse/llm-cost-optimizer/actions/workflows/ci.yml/badge.svg)
![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)

## What this is

LLM bills compound. A serious production app spends most of its tokens re-sending the same context — system prompts, tool definitions, long policy documents — to a stateless API on every call. Anthropic's prompt caching feature lets you mark a prefix as cacheable and pay a 90%-discounted read rate for subsequent calls that share that prefix. The savings are real, but using the feature correctly means juggling `cache_control` placement, reading the `cache_creation_input_tokens` / `cache_read_input_tokens` fields off every response, and converting those into something you can put in a cost dashboard.

`llm-cost-optimizer` is a small toolkit that does that work for you. The runtime entry point is `PromptCacheWrapper` (#1): a duck-typed wrapper around the Anthropic SDK's `messages.create` that injects `cache_control: {"type": "ephemeral"}` on caller-chosen segments (system, tools, message prefix), reads the cache-usage fields off the response, and rolls them into a `CacheTelemetry` struct (`hits`, `misses`, `tokens_cached`, `tokens_written`, `dollars_saved`, `dollars_write_premium`, and the derived `net_dollars_saved`) — per call and aggregated across the wrapper's lifetime. Pricing is a small in-repo table per model so the savings numbers are always traceable to a documented rate rather than fabricated, and both sides of the caching trade are priced: the 0.10x read discount *and* the 1.25x write surcharge (2x for a `ttl: "1h"` write, read from `usage.cache_creation`, #271), which is the same arithmetic `scripts/bench_savings.py` uses, asserted equal over a table of streams (#196).

The wrapper is intentionally dependency-free: the Anthropic SDK is never imported, only duck-typed against `client.messages.create(...)`. That keeps the package importable without an API key, hermetically testable in CI, and embeddable inside other portfolio repos (notably `rag-production-kit` and `agent-orchestration-platform`) without forcing them to take an SDK dep.

Today the five runtime layers and one offline sibling have all shipped:

- **Prompt-cache wrapper** (#1) — the duck-typed Anthropic-SDK wrapper above; `CacheTelemetry` per call and aggregate. `CacheTelemetry.to_dict()` and `PromptCacheWrapper.dump_aggregate_json(path)` (#50) emit a JSON-stable observability shape — atomic-written so a log-tailer never reads a half-written file.
- **Semantic response cache** (#2) — `cost_optimizer.semantic_cache` keys on an embedding of the user prompt, caches the full response, and exposes TTL plus tag-based invalidation. Pluggable `Embedder` Protocol (default in-repo hash embedder; swap in a real one). `CacheStats.to_dict()` and `SemanticCache.dump_stats_json(path)` (#52) emit the same JSON-stable observability shape as the prompt-cache wrapper (raw counters + `total_lookups` + `hit_rate`) — atomic-written so a log-tailer never reads a half-written file.
- **Uncertainty-routed model fallback** (#3) — `cost_optimizer.router` first-passes the cheap model and escalates to the strong model only when a confidence signal (logprob entropy or judge score) clears a threshold. The threshold curve is swept by `scripts/tune_threshold.py`, which runs today against committed sample fixtures (`--dry`); the real-API mode that would take an operator-supplied dataset is an explicit not-implemented stub.
- **Anthropic Batch API integration** (#4) — `cost_optimizer.batch` wraps the non-realtime batch endpoint with an idempotency key derived from request content, exposes a polling-friendly `BatchJobMeta`, and reports both the realtime-equivalent cost and the actual batch cost so the savings number is directly comparable.
- **Savings dashboard** (#5) — `streamlit run dashboard/app.py` renders the five-strategy savings bench against a realistic mixed workload. Strategy summaries and cumulative series live in `docs/savings.json`; the dashboard reads them directly so the same data backs the README table, the markdown report, and the live UI.
- **Live-API integration test** (#7) — `tests/integration/` exercises `PromptCacheWrapper` against real Anthropic prompt caching (cold call writes tokens, warm call reads them), gated on `ANTHROPIC_API_KEY` and a `LIVE_CACHE_BUDGET_USD` guardrail (default $0.10). Runs in CI only on `workflow_dispatch`.

Each layer is adoptable on its own; the architecture diagram below shows the seams.

## Architecture

Five layers ship today plus a live-API integration posture. Each layer is adoptable on its own — semantic cache → uncertainty router → prompt-cache wrapper at runtime, batch-API as the offline sibling, and the savings dashboard reading bench artifacts that are produced from the same pricing table the runtime layers use. The full integrated diagram, per-layer flows, and the design decisions behind each one (D-002…D-025) live in **[docs/architecture.md](docs/architecture.md)**.

## Quickstart

Install for development:

```bash
git clone https://github.com/jt-mchorse/llm-cost-optimizer.git
cd llm-cost-optimizer
python3 -m venv .venv && source .venv/bin/activate
pip install -e '.[dev]'
pytest
```

The default `pytest` invocation runs the full hermetic unit suite (a few seconds to a few tens of seconds, no API key) and intentionally excludes the **live-API integration** suite under `tests/integration/`. That suite exercises `PromptCacheWrapper` against real Anthropic prompt caching — cold call writes tokens, warm call reads them — and is gated on `ANTHROPIC_API_KEY` plus a `LIVE_CACHE_BUDGET_USD` guardrail (default `$0.10`). It runs in CI only on a manual `workflow_dispatch` against the `integration` workflow, never on push or PR. To run locally:

```bash
pip install -e '.[dev,anthropic]'   # the integration suite imports the SDK (#235)
ANTHROPIC_API_KEY=sk-... pytest tests/integration -v
```

Or copy [`.env.example`](.env.example) to `.env` (gitignored), fill in the key, and `set -a; . ./.env; set +a` before running. It also lists `LIVE_CACHE_MODEL` (the model for the cold/warm calls, default `claude-haiku-4-5`).

Use the wrapper against a real Anthropic client (`pip install -e '.[anthropic]'`
adds the SDK; the package itself imports without it):

```python
from anthropic import Anthropic
from cost_optimizer import PromptCacheWrapper

client = Anthropic()
wrapped = PromptCacheWrapper(client, model="claude-haiku-4-5")

result = wrapped.create(
    system="<long stable system prompt here>",
    messages=[{"role": "user", "content": "what's the policy on refunds?"}],
    max_tokens=512,
)

print(result.response.content)              # the underlying SDK response
print(result.telemetry)                     # per-call cache stats
print(wrapped.aggregate.dollars_saved)      # gross read-side savings
print(wrapped.aggregate.net_dollars_saved)  # after the cache-write premium
```

Read `net_dollars_saved`, not `dollars_saved`, when you want to know whether
caching is paying for itself. A cache *read* bills at 0.10x the input rate (a
saving) and a cache *write* at 1.25x (a surcharge), so a workload that writes
more prefixes than it reuses costs **more** than not caching — and
`dollars_saved`, being reads times a positive discount, can never say so
(#196). The cases where the write side wins are ordinary: short-lived
processes, request gaps past the 5-minute ephemeral TTL, and per-tenant or
per-document prefixes that churn.

By default the system prompt is marked as cacheable. To cache other prefix segments:

```python
wrapped = PromptCacheWrapper(
    client,
    model="claude-sonnet-4-6",
    cache_segments=("system", "tools", "messages_prefix"),
)
```

The API accepts at most four `cache_control` breakpoints per request, and your
own markers (including top-level automatic caching) count toward them. The
wrapper adds its markers only while the total fits. When there isn't room for
all of them, it keeps the latest ones (messages, then system, then tools),
because a later breakpoint already caches everything before it (#293).

If you're testing locally without an API key, the wrapper works against any object exposing `client.messages.create(...)` — see `tests/test_cache_wrapper.py` for the fake client used by the test suite.

## Semantic cache (#2)

The second layer is a **semantic response cache** — keyed by embedding
similarity, not exact-match on the prompt string. Two paraphrased
prompts hit the same entry when the embedder scores them at or above the
threshold; a new model call only happens when the incoming request
really is novel. The dependency-free `HashEmbedder` is lexical: it
matches repeats and near-identical strings, not paraphrases ("how do I
refund a charge?" / "I need a refund — how?" scores 0.05), so paraphrase
matching needs your own embedding model (#393).

Two pluggable Protocols (D-004), parallel to the patterns in
`rag-production-kit` and `llm-eval-harness`:

- **`Embedder`** — `embed(text) -> list[float]`. Ships with `HashEmbedder`
  (dep-free, deterministic, hermetic for tests). Production callers BYO
  via the Protocol — Cohere, Voyage, OpenAI, sentence-transformers all
  conform with a one-line wrapper.
- **`Storage`** — `put`/`find_nearest`/`invalidate_by_tag`/`purge_expired`.
  Ships with `InMemoryStorage` (dep-free) and `RedisStorage` (lazy-imports
  the `redis` SDK behind the new `[redis]` extra). RedisStorage uses
  Redis SETs for tag-membership. Whether a record is live is decided the
  same way on both backends, `expires_at <= now` on the cache's clock, so a
  fractional `ttl_s` means the same thing on each; Redis's native TTL (set
  in milliseconds, rounded up) only garbage-collects the key (#264).

```python
from cost_optimizer import HashEmbedder, InMemoryStorage, SemanticCache

cache = SemanticCache(
    embedder=HashEmbedder(),
    storage=InMemoryStorage(),
    similarity_threshold=0.95,    # high on purpose (D-006)
    default_ttl_s=3600,           # 1h default; per-call override available
)

result = cache.lookup("how do I refund a charge", model="claude-haiku-4-5")
if result.hit:
    print("cache hit, sim =", result.similarity)
else:
    response = client.messages.create(...)  # call the model
    # A payload must survive a JSON round-trip (D-015), so store the SDK
    # Message as its JSON dict, not the object itself.
    cache.put("how do I refund a charge", response.model_dump(mode="json"),
              model="claude-haiku-4-5", tags=("policy",))
```

Tag-based invalidation: `cache.invalidate(tag="policy")` drops every
entry tagged `policy` (e.g., when the underlying policy doc changes).

**False-positive measurement** is offline by design (D-007):
`measure_false_positive_rate(cache, held_out, model=..., call_model=...)`
samples cache hits on a held-out set, calls the real model on each, and
reports the rate at which the cached response disagreed with the model's
actual response. Online sampling would slowly bleed the cost savings the
cache exists to deliver, so the helper is run by the operator, not on
every request.

The 1000-row hit-rate benchmark + measured false-positive rate are
**deferred to issue #5** (savings dashboard) since they need a real
embedder + a real workload to be honest measurements; running them with
the `HashEmbedder` would produce numbers that don't generalize to
production. The cache infrastructure is shipped here; the dashboard
plots the numbers when #5 lands.

## Model routing (#3)

The third layer is **uncertainty-routed model fallback**: the cheap
model handles every request; the router escalates to the strong model
when an `EscalationSignal` trips on the cheap response.

Two signals ship today. **`EntropySignal`** computes Shannon entropy
over the cheap model's first-token logprobs and escalates when entropy
crosses a threshold (high entropy ≈ "cheap model isn't confident
between several token continuations"). **`JudgeConfidenceSignal`**
runs an `eval_harness.Judge`-shaped object on the cheap output and
escalates when the score is below threshold — directly reusing the
judge layer from `llm-eval-harness` rather than re-implementing a
quality signal.

```python
from cost_optimizer import EntropySignal, JudgeConfidenceSignal, UncertaintyRouter
# Cross-repo: pip install git+https://github.com/jt-mchorse/llm-eval-harness
from eval_harness import FAITHFULNESS_RUBRIC, AnthropicBackend, Judge

router = UncertaintyRouter(
    cheap_model="claude-haiku-4-5-20251001",
    strong_model="claude-opus-4-7",
    cheap_adapter=YourCheapAdapter(),   # .call_cheap(request) → response
    signals=[
        EntropySignal(threshold=1.5),
        JudgeConfidenceSignal(
            judge=Judge(backend=AnthropicBackend()),
            # The rubric TEXT, passed verbatim to `judge.score` -- not a name.
            # `rubric="faithfulness"` would grade against that one word (#235).
            rubric=FAITHFULNESS_RUBRIC,
            threshold=0.7,
        ),
    ],
)
decision = router.route({"prompt": "..."})
print(decision.model_id, decision.triggered_signal, decision.signal_values)
```

`JudgeConfidenceSignal` grades the answer against the `prompt` it reads
off the cheap response. `route()` passes signals only that response, and
an SDK `Message` has no `prompt` field, so your adapter has to return a
response that carries one (a `dict` or object with `prompt` alongside
`content`). Without it the judge abstains (`signal_values["judge"]` is
`None`) instead of grading against an empty question (#356).

Signals are evaluated in the order configured; the first signal that
trips wins, but **every** signal is measured so the resulting
`RouterDecision.signal_values` is a complete telemetry record for the
savings-dashboard work in #5 (D-009).

Tune the entropy threshold against your workload:

```bash
# Dry run: against committed sample fixtures, no API needed.
python scripts/tune_threshold.py --out docs/threshold_demo
# → docs/threshold_demo.json with one row per threshold (escalation_rate,
#   mean_quality_overall, dollars_per_request, …)
# → docs/threshold_demo.png if matplotlib is installed
```

**Per the no-fabricated-benchmarks rule**, this README *does not*
claim that "quality at 80/20 ≥ quality at 100% strong" — the
*script* that proves that claim ships here, but the verified curve
lands in `docs/threshold_report.md` only when the operator runs the
script against a real API and a real dataset.

## Batch API integration (#4)

Anthropic's Messages Batch API charges 50% of standard input/output
rates and runs eligible non-realtime workloads asynchronously. The
`cost_optimizer.batch` layer wraps the submit / poll / results
lifecycle behind a `BatchBackend` Protocol — same seam shape as the
rest of the toolkit (D-002) — so callers can swap a deterministic
in-memory backend for hermetic CI in for the production
Anthropic-backed binding without touching call sites.

```python
from cost_optimizer import (
    AnthropicBatchBackend, BatchRequest,
    BatchCostQuote, compare_realtime_vs_batch,
)

backend = AnthropicBatchBackend(client)   # duck-typed; any `.messages.batches`
requests = [
    BatchRequest(custom_id=f"row-{i}", user=prompt, model="claude-opus-4-7")
    for i, prompt in enumerate(prompts)
]
job = backend.submit(requests, idempotency_key=f"shard-{shard_id}-{date}")

import time
while job.status not in {"ended_succeeded", "ended_failed", "ended_canceled"}:
    time.sleep(30)
    job = backend.poll(job.job_id)

rows = backend.results(job.job_id)
quote = BatchCostQuote("claude-opus-4-7", input_per_mtok=5.0, output_per_mtok=25.0)
cmp_ = compare_realtime_vs_batch(rows, prices={"claude-opus-4-7": quote})
print(f"realtime ${cmp_.realtime_usd:.2f} → batch ${cmp_.batch_usd:.2f} "
      f"({cmp_.savings_pct:.0%} savings on {cmp_.n_rows} rows)")
```

**Idempotency (D-010).** Same payload + same key → returns the existing
`job_id`. Different payload + same key → `IdempotencyConflict` — the
failure mode that would otherwise silently double-charge. The payload
hash is content-only (request count, custom_ids, prompts, model,
max_tokens, system).

Conflict detection is `InMemoryBatchBackend`-only, because it needs the
payload hash of a prior submission and `AnthropicBatchBackend` keeps no
state; `submit` forwards an `Idempotency-Key` header and whatever the
API decides comes back as an SDK error, not `IdempotencyConflict`. For
the same reason `poll` on the production backend returns a `BatchJobMeta`
whose `idempotency_key` is `''`. Both are tracked in #199.

**Cost comparison.** Prices are caller-supplied — no list-price defaults
ship, matching D-003. `BATCH_DISCOUNT_FACTOR = 0.5` is the documented
Anthropic batch discount; override per call if your contract differs.
The comparison skips failed rows (they aren't billed on either path)
and supports multi-model batches via `model_of={custom_id → model}`.

For local development and tests, use `InMemoryBatchBackend` — dedupes on
idempotency key, exposes `advance(job_id)` and `complete(job_id,
results=…)` test helpers, zero dependencies.

It used to be described here as simply the "same protocol", which is the
claim #198 ran as a differential grid — same input, both backends,
verdicts side by side. Five cells diverged. Where they stand now:

| case | `InMemoryBatchBackend` | `AnthropicBatchBackend` |
| --- | --- | --- |
| `submit`: no requests / blank key | `ValueError` | `ValueError` |
| `submit`: duplicate `custom_id`s | `ValueError` | `ValueError` (before the network call) |
| `submit`: `custom_id` outside the API's `[a-zA-Z0-9_-]{1,64}` | `ValueError` | `ValueError` (before the network call) |
| `submit`: `idempotency_key` not a `str`, or not visible ASCII with inner spaces | `ValueError` | `ValueError` (before the network call) |
| `submit`: `user` / `system` / `model` with no UTF-8 encoding (a lone surrogate), as a string or anywhere inside content blocks | `ValueError` | `ValueError` (before the network call) |
| `poll` / `results`: unknown `job_id` | `JobNotFound` | `JobNotFound` |
| `poll` / `results`: `job_id` not a `str`, empty, `.`/`..` (alone or before a `;`), starting with `;`, or with no UTF-8 encoding | `ValueError` | `ValueError` (before the network call) |
| `poll`: any non-404 SDK failure | n/a | propagates unchanged |
| `submit`: same key, different payload | `IdempotencyConflict` | not detected (#199) |
| `poll`: `.idempotency_key` | the caller's key | `''` (#199) |

All rows but the last two are enforced by one shared validator and one
duck-typed 404 classifier, so they cannot drift apart again; the last
two are pinned as current behaviour in
`tests/test_batch_backend_parity.py`. Duplicate `custom_id`s matter
because results correlate by `custom_id`, not by row position — a
repeated one yields rows the caller cannot attribute. An id outside the
API's pattern fails the whole batch with a 400 in production, so it is
refused locally on both backends (#329). The key travels as the `Idempotency-Key`
header, so a CR, LF, NUL or edge space used to fail in production as a
retryable `APIConnectionError`, and other controls or non-ASCII went on
the wire as raw bytes; both backends now refuse anything outside visible
ASCII with spaces between characters (#363). A lone surrogate in the
request text has no UTF-8 encoding, so the real SDK raised a raw
`UnicodeEncodeError` with nothing sent; both backends now refuse it (#365).
The same holds inside content blocks: every string the JSON body would
carry, dict keys included, is checked, and the error names its path, e.g.
`requests[0].user[0]['text']` (#370).
A `job_id` that cannot name any job (empty, a `.`/`..` path segment,
not a `str`, or with a lone surrogate) used to be `JobNotFound` in-memory
and the SDK's own client-side error in production; it is now a
`ValueError` on both, and an unknown id is still `JobNotFound` (#366).
The SDK judges the id by what is left once a `;` and everything after it
is dropped, so `..;x`, `.;v=1` and an id starting with `;` are refused the
same way; `a;b` and a percent-encoded `%2e%2e` are sent as written and are
`JobNotFound` when unknown (#396).

## Savings dashboard (#5)

The dashboard ties the four cost layers together: every shipped
strategy runs against the *same* synthetic workload, and the resulting
savings table + cumulative-savings series is what the operator opens
to compare options.

The workload is **hermetic synthetic** (D-012): 500 rows, deterministic,
60% redundant (12 templates in 3 phrasings each, repeated) / 30% easy
factual / 10% hard open-ended. All token counts and first-token logprobs
are canned in the committed `docs/savings_workload.json` so the run is bit-for-bit
reproducible; the pricing math is the real `cost_optimizer.pricing`
table (`claude-haiku-4-5` @ $1/MTok input, `claude-opus-4-7` @ $5/MTok
input) and the real `BATCH_DISCOUNT_FACTOR`. No fabricated numbers.

```bash
# Refresh the savings artifacts (writes docs/savings.{json,md} +
# docs/savings_workload.json). Hermetic; no API key needed.
python scripts/bench_savings.py --dry --out docs/savings

# Open the dashboard (Streamlit; install the optional extra first).
pip install -e '.[dashboard]'
streamlit run dashboard/app.py -- --json docs/savings.json
```

Measured on the host that produced this file (500-row workload,
input-token economics only — output is held constant across
strategies so each row of the table is like-for-like):

| Strategy | Rows | $ spent | $ saved | % saved | Mean quality | Extra |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| baseline (no optimization, cheap model) | 500 | $0.0577 | $0.0000 | 0.0% | 0.886 | — |
| prompt caching (system prefix) | 500 | $0.0577 | $0.0000 | 0.0% | 0.886 | 0 writes: 108-token prefix < 4096 minimum |
| semantic cache (threshold 0.95) | 500 | $0.0270 | $0.0307 | 53.2% | 0.886 | 265 hits / 235 misses |
| uncertainty router (entropy 1.5) | 500 | $0.0874 | $-0.0297 | -51.6% | 0.921 | 50 escalated (10%) |
| batch API (discount 0.50×) | 500 | $0.0288 | $0.0288 | 50.0% | 0.886 | — |

A few honest notes the README leads with rather than buries:

- **Prompt caching saves nothing on this workload, and that is the real
  answer.** Every row shares one stable system prompt, but it is 108 tokens,
  and Anthropic does not cache a prefix shorter than the model's minimum:
  4096 tokens on Claude Haiku 4.5, the cheap model here (512 to 4096
  depending on the model; the table is in `cost_optimizer/pricing.py`). A
  short prefix marked `cache_control` is not an error; it is silently
  billed as ordinary input. This row used to show 84% saved on 1 write and
  499 reads, a saving the API could not have produced (#266). Caching pays
  on a long shared prefix: the bench's math for that case is pinned by
  `tests/test_bench_savings.py`.
- **The semantic-cache row measures exact repeats, not paraphrase
  matching.** Of its 265 hits, 264 are exact repeats of a prompt string the
  cache had already stored, 0 are hits between two phrasings of the same
  template, and 1 is a hit between two different prompts. The redundant
  rows are 36 distinct strings; the first sight of each is a miss, because
  the in-repo `HashEmbedder` scores two phrasings of one template between
  0.41 and 0.84, below the 0.95 threshold. The one different-prompt hit is
  row `hard-0018`: "Compare three competing theories of consciousness with
  citations. (variant 18)" is served the response stored for "(variant 34)"
  at a similarity of 0.95, which only just meets the threshold. That is a
  wrong answer counted as a saving, and it is in the 53.2%. This section
  used to call the redundant rows "template paraphrases" beside a hit count
  that contained no paraphrase hit (#390);
  `tests/test_bench_semantic_hit_classes.py` now classifies every hit.
- **The uncertainty router shows a *negative* dollar saving** against the
  cheap-on-everything baseline — that's the design. The router *spends
  more* to buy higher quality on hard rows (mean quality 0.886 → 0.921).
  The right way to read the row is "+3.5pp quality at +51.6% spend on
  this workload's 10% hard slice"; the right pairing is router + a
  cache layer so the cache offsets the strong-model spend.
- The Streamlit dashboard renders the bar chart of per-strategy
  savings, the cumulative-savings line, a quality-maintained flag,
  a per-signal router-escalation panel, and an expandable JSON view of
  the raw artifact.
- The router panel breaks each escalation signal down into `trips` /
  `measured` / `errors` / `attempts` / `trip_rate` / `error_rate`.
  `errors` counts the rows where a signal's `measure()` *raised* and
  was converted to an abstention — without it a permanently broken
  signal is indistinguishable from one that legitimately had nothing
  to measure, and before #190 such a signal was not shown at all. Both
  rate columns render blank rather than `0.00` when their denominator
  is zero: a rate of zero is a measurement, and a signal nothing
  reached has not been measured.

Real-API savings against a real workload follows the same posture as
`scripts/tune_threshold.py` (D-007): the script supports a `--dry` mode
and an explicit "real-API mode is not implemented" branch; the operator
wires real adapters and commits `docs/savings_real.md` once vetted.

## Benchmarks / Results

See [docs/savings.md](docs/savings.md) for the table above, refreshed
by re-running `scripts/bench_savings.py`. Cumulative per-row savings
live in `docs/savings.json` and are rendered by the Streamlit
dashboard.

The pricing math is unit-tested against the published Anthropic
multipliers (`tests/test_cache_wrapper.py`); the router's tuning
curve is swept by `scripts/tune_threshold.py` against committed
sample fixtures, with the operator-supplied dataset and API key path
still an explicit not-implemented stub; the batch layer's cost math is
unit-tested against fixture prices in `tests/test_batch.py`; the
five-strategy savings bench is reconciled against both the strategy
summaries and the cumulative series in `tests/test_bench_savings.py`.

## Demo

Today's hermetic demo is two commands on a fresh clone, both runnable
without an API key:

```bash
# Reproduce the savings table + cumulative series under each strategy.
python scripts/bench_savings.py --dry --out /tmp/savings

# Render the dashboard (reads the committed docs/savings.json).
streamlit run dashboard/app.py
```

The first writes a fresh `savings.json` and `savings.md` to `/tmp/`
(passing `--out docs/savings` regenerates the committed copies); the
second is the live dashboard the README's savings table is derived
from. A captured 60-second GIF/video walking through both is tracked
in **#18**.

## Why these decisions
See [MEMORY/core_decisions_human.md](MEMORY/core_decisions_human.md).

## License
MIT
