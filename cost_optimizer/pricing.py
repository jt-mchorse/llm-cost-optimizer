"""Model pricing table for cache savings math.

Anthropic prompt caching has two cost multipliers vs. baseline input price:

- Cache **write** (a.k.a. cache creation): 1.25× the input rate for the
  default 5-minute TTL, 2× for a ``ttl: "1h"`` write (#271). This is the
  surcharge paid the first time a prefix is cached.
- Cache **read** (a.k.a. cache hit): 0.10× the input rate on most models.
  This is the 90%-discounted rate on subsequent reads of the cached prefix.
  The newest models read for less: 0.05× on Opus 5.5 and Sonnet 5.5, 0.025×
  on Fable 5.1 and Fable 5.2.

The pricing is the model's standard *input* per-MTok price. The write
multipliers are the same on every model in the table; the read multiplier is
per model, so each row that differs from 0.10× states its own. Output tokens
are unrelated to caching and intentionally not modeled here.

Sources: https://docs.anthropic.com/en/docs/prompt-caching (verify at use
time — these numbers move). The table below is a small, hand-curated set;
unknown models raise so callers don't accidentally compute savings against
an invented price.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from cost_optimizer.shapes import is_finite


def _coerce_token_count(value: Any) -> int:
    """Best-effort non-negative ``int`` token count from a usage field.

    Token usage is best-effort observability accounting, gathered *after* a
    request (``messages.create`` in the cache wrapper, a completed batch row in
    ``batch.py``) has already produced a valid response. A malformed usage
    field must therefore **abstain** (→ ``0``) rather than crash and destroy
    that successful response — the same "abstain, don't crash on malformed SDK
    shapes" contract #94/#106/#112 set for ``_extract_text`` and the logprob
    extractor, and #114 set for the cache-wrapper usage tokens.

    The bare ``int(value or 0)`` this replaces crashed on a present-but-
    malformed value: ``int(NaN)`` → ``ValueError``, ``int(inf)`` →
    ``OverflowError``, ``int("abc")`` → ``ValueError``. A finite, non-negative
    numeric (including a numeric string like ``"5"``) still coerces to ``int``
    unchanged; ``None``/falsy → ``0``; anything non-coercible or negative
    abstains to ``0`` (a negative token count is malformed and would otherwise
    poison ``tokens_cached`` / ``dollars_saved`` and the batch token totals).

    Lives here in the shared token-domain module so the cache wrapper (#114)
    and the batch-result parser (#136) share one implementation rather than
    diverging.

    An int too large for a float abstains too (#350). ``int()`` takes one
    without complaint (``json.loads`` of ``1`` and 400 zeros, its string form,
    ``10**309``), and the caller's float math then raised ``OverflowError`` —
    after the paid call, so the response was lost. Only ``inf`` was caught,
    because only ``int(inf)`` raises here.
    """
    try:
        n = int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0
    return n if n >= 0 and is_finite(n) else 0


@dataclass(frozen=True)
class ModelPricing:
    """Per-million-token pricing for a single model.

    `input_per_mtok` is in USD. The cache multipliers default to Anthropic's
    documented values and can be overridden if a future model deviates.
    """

    model: str
    input_per_mtok: float
    cache_write_multiplier: float = 1.25
    cache_read_multiplier: float = 0.10
    # The shortest prefix the API will cache for this model, in tokens (#266).
    # A shorter prefix carrying `cache_control` is silently NOT cached: no
    # error, `cache_creation_input_tokens: 0`. The minimum is per model and not
    # monotonic across generations (4096 on Haiku 4.5, 512 on the newest
    # models), so it lives in this table beside the price rather than as one
    # constant. `None` means "not specified" and applies no minimum; every
    # entry in `_PRICING` sets it.
    min_cacheable_tokens: int | None = None
    # A write with `cache_control: {"type": "ephemeral", "ttl": "1h"}` bills at
    # 2x the input rate, not 1.25x (#271). The response reports those tokens
    # under `usage.cache_creation.ephemeral_1h_input_tokens`.
    cache_write_1h_multiplier: float = 2.0

    def __post_init__(self) -> None:
        # D-003 extends from "no invented model" to "no invented numbers within
        # a known model": a negative rate or multiplier silently inverts the
        # sign of dollars_saved at cache_wrapper.py:177-179.
        #
        # The sign-only check is also widened to finiteness (#71), matching the
        # portfolio-wide sweep already applied to SemanticCache.default_ttl_s
        # and the router signal thresholds (#36): `NaN < 0.0` and
        # `float("inf") < 0.0` are both False, so a non-finite rate or
        # multiplier slipped past the negative guard and poisoned
        # `_dollars_saved` — a NaN rate makes dollars_saved NaN, +Inf makes it
        # Inf — propagating silently through the aggregate into the savings
        # dashboard with no diagnostic.
        if not isinstance(self.model, str) or not self.model:
            raise ValueError(f"model must be a non-empty string; got {self.model!r}")
        for name, value in (
            ("input_per_mtok", self.input_per_mtok),
            ("cache_write_multiplier", self.cache_write_multiplier),
            ("cache_read_multiplier", self.cache_read_multiplier),
            ("cache_write_1h_multiplier", self.cache_write_1h_multiplier),
        ):
            # `isinstance` first (short-circuits before `math.isfinite`): a
            # present-but-non-numeric rate (a str/None from a JSON-decoded or
            # config-supplied pricing table) hit the bare `math.isfinite(value)`
            # and raised a raw TypeError instead of this field-named ValueError —
            # the pricing-layer sibling of the #142 `_validate_embedding` gap.
            # `bool` is excluded explicitly: it subclasses `int`, so a JSON
            # `true`/`false` passes `isinstance((int, float))` + `isfinite` +
            # `>= 0.0` and fabricates a rate (`True`→$1/MTok or a 1.0× multiplier,
            # `False`→a 0.0× free-cache multiplier) — the bool-is-int-subclass
            # class the portfolio-wide sweep already applied to the int fields in
            # `batch.py` and the config seams in the router (#158).
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                # `is_finite`, not `math.isfinite`: an int above ~1.8e308 (a JSON
                # `1` + 400 zeros) made the bare call raise a raw OverflowError (#344).
                or not is_finite(value)
                or value < 0.0
            ):
                raise ValueError(f"{name} must be a finite number >= 0.0; got {value!r}")
        # A count, so an int: a float would read as a fractional token, a bool
        # is an int subclass that would fabricate a minimum of 1 or 0 (#158).
        m = self.min_cacheable_tokens
        if m is not None and (isinstance(m, bool) or not isinstance(m, int) or m < 1):
            raise ValueError(f"min_cacheable_tokens must be a positive int or None; got {m!r}")


# Input $/MTok. Update when Anthropic publishes new pricing; the rule is
# "cite the docs in the commit" rather than guess. The cache-write multipliers
# (1.25x for the 5-minute TTL, 2x for 1 hour) are the same on every row and
# ride on ModelPricing's field defaults. The cache-read multiplier defaults to
# 0.10x, which most rows use; the four rows whose published read rate is lower
# (Fable 5.2, Fable 5.1, Opus 5.5, Sonnet 5.5) override it.
#
# All Anthropic entries are taken from the published-pricing reference
# (current-models table, cached 2026-06-04): the whole Opus 4.6/4.7/4.8 family
# is $5.00 in / $25.00 out, Fable 5 $10.00 in / $50.00 out. Output rates are
# intentionally not modeled here (the caching math is input-only).
# claude-opus-4-8 and claude-fable-5 were added 2026-06 (#89); the opus-4-7 /
# opus-4-6 input price was refreshed from the stale $15.00 to the current
# $5.00 in 2026-06 (#90). opus-4-7 is the escalation target in
# scripts/bench_savings.py, so that refresh regenerated the savings benchmark
# and its README snapshot, not just this table.
#
# The Claude 5 rows were added 2026-10-09 (#289) from the same references
# (current-models table and prompt-caching economics, cached 2026-09-25):
# Fable 5.1 $10.00, Opus 5.5 $4.00, Opus 5 $5.00, Sonnet 5.5 and Sonnet 5
# $2.00 per input MTok. Cache reads are NOT the 0.10x default on two of them:
# Opus 5.5 reads at $0.20/MTok (0.05x) and Fable 5.1 at $0.25/MTok (0.025x),
# so those two override `cache_read_multiplier`; writes are 1.25x / 2x on all.
# Sonnet 5.5 joined them 2026-10-15 (#316): the published pricing page
# (platform.claude.com/docs/en/about-claude/pricing, fetched 2026-10-15) prices
# its cache hits at 0.05x, $0.10/MTok, under the same footnote as Opus 5.5. The
# 2026-09-25 reference this row was first written from named only those two.
#
# Fable 5.2 was added 2026-12-09 (#386) from the same pricing page, fetched
# that day: $8.00 per input MTok, cache hits $0.20/MTok, which the page's
# footnote gives as 0.025x, the same multiplier as Fable 5.1. Its 512-token
# minimum is from platform.claude.com/docs/en/build-with-claude/prompt-caching,
# fetched the same day. Every other row was compared with both pages then and
# matched. The Claude Mythos ids are left out: the page marks them limited
# availability.
#
# `min_cacheable_tokens` is the minimum cacheable prefix from Anthropic's
# prompt-caching reference (per-model table; checked 2026-10-07, #266):
# 512 Fable 5 / Opus 5 family, 1024 Opus 4.8 / Sonnet 4.6, 2048 Opus 4.7,
# 4096 Opus 4.6 / Haiku 4.5; 512 Fable 5.1 / Opus 5.5 / Opus 5 / Sonnet 5.5,
# 1024 Sonnet 5 (#289).
_PRICING: dict[str, ModelPricing] = {
    "claude-fable-5-2": ModelPricing(
        "claude-fable-5-2", 8.00, cache_read_multiplier=0.025, min_cacheable_tokens=512
    ),
    "claude-fable-5-1": ModelPricing(
        "claude-fable-5-1", 10.00, cache_read_multiplier=0.025, min_cacheable_tokens=512
    ),
    "claude-opus-5-5": ModelPricing(
        "claude-opus-5-5", 4.00, cache_read_multiplier=0.05, min_cacheable_tokens=512
    ),
    "claude-opus-5": ModelPricing("claude-opus-5", 5.00, min_cacheable_tokens=512),
    "claude-sonnet-5-5": ModelPricing(
        "claude-sonnet-5-5", 2.00, cache_read_multiplier=0.05, min_cacheable_tokens=512
    ),
    "claude-sonnet-5": ModelPricing("claude-sonnet-5", 2.00, min_cacheable_tokens=1024),
    "claude-fable-5": ModelPricing("claude-fable-5", 10.00, min_cacheable_tokens=512),
    "claude-opus-4-8": ModelPricing("claude-opus-4-8", 5.00, min_cacheable_tokens=1024),
    "claude-opus-4-7": ModelPricing("claude-opus-4-7", 5.00, min_cacheable_tokens=2048),
    "claude-opus-4-6": ModelPricing("claude-opus-4-6", 5.00, min_cacheable_tokens=4096),
    "claude-sonnet-4-6": ModelPricing("claude-sonnet-4-6", 3.00, min_cacheable_tokens=1024),
    "claude-haiku-4-5": ModelPricing("claude-haiku-4-5", 1.00, min_cacheable_tokens=4096),
}


class UnknownModelError(KeyError):
    """Raised when pricing is requested for a model not in the table."""


def get_pricing(model: str) -> ModelPricing:
    """Return the pricing entry for `model`, or raise `UnknownModelError`.

    We refuse to invent a price for an unknown model so cost numbers
    surfaced to users are always backed by a recorded rate.
    """
    try:
        return _PRICING[model]
    except KeyError as exc:
        known = ", ".join(sorted(_PRICING))
        raise UnknownModelError(
            f"No pricing recorded for model {model!r}. Known: {known}. "
            f"Pass an explicit ModelPricing to PromptCacheWrapper to override."
        ) from exc


def register_pricing(pricing: ModelPricing) -> None:
    """Register a custom pricing entry (e.g., for a not-yet-listed model).

    Intentionally process-local: callers wire their own price rather than
    monkey-patching production state across imports.
    """
    _PRICING[pricing.model] = pricing
