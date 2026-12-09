"""Claude Fable 5.2 is priced, at its published rates (#386).

`_PRICING` had no row for claude-fable-5-2: `get_pricing` raised
`UnknownModelError`, so `PromptCacheWrapper` could not be built for it. The
rates are from Anthropic's pricing page
(https://platform.claude.com/docs/en/about-claude/pricing) and the minimum
cacheable prefix from the prompt-caching page
(https://platform.claude.com/docs/en/build-with-claude/prompt-caching), both
fetched 2026-12-09: $8 per input MTok, cache hits $0.20/MTok (0.025x), 5-minute
writes $10/MTok (1.25x), 1-hour writes $16/MTok (2x), 512-token minimum.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from cost_optimizer.cache_wrapper import PromptCacheWrapper
from cost_optimizer.pricing import UnknownModelError, get_pricing

MODEL = "claude-fable-5-2"


def _client(response: object = None) -> SimpleNamespace:
    return SimpleNamespace(messages=SimpleNamespace(create=lambda **_: response))


def test_published_rates() -> None:
    p = get_pricing(MODEL)
    assert p.model == MODEL
    assert p.input_per_mtok == 8.00
    assert p.cache_read_multiplier == 0.025
    assert p.input_per_mtok * p.cache_read_multiplier == pytest.approx(0.20)
    assert p.input_per_mtok * p.cache_write_multiplier == pytest.approx(10.00)
    assert p.input_per_mtok * p.cache_write_1h_multiplier == pytest.approx(16.00)
    assert p.min_cacheable_tokens == 512


def test_the_cache_wrapper_can_be_built_for_it() -> None:
    PromptCacheWrapper(_client(), MODEL)


def test_read_savings_use_its_published_read_rate() -> None:
    # 1M tokens read from cache cost $0.20 instead of $8.00. At the 0.10x
    # default the same read would report $7.20 saved.
    usage = SimpleNamespace(
        input_tokens=10,
        output_tokens=5,
        cache_creation_input_tokens=0,
        cache_read_input_tokens=1_000_000,
    )
    wrapped = PromptCacheWrapper(_client(SimpleNamespace(usage=usage)), MODEL)
    result = wrapped.create(system="s", messages=[{"role": "user", "content": "q"}], max_tokens=5)
    assert result.telemetry.dollars_saved == pytest.approx(7.80)


def test_it_is_named_in_the_unknown_model_message() -> None:
    with pytest.raises(UnknownModelError) as excinfo:
        get_pricing("claude-not-a-model")
    assert MODEL in str(excinfo.value)


def test_the_mythos_ids_are_still_refused() -> None:
    # Control, green before and after: the pricing page lists the Mythos
    # models as limited availability, so they stay out of the table (D-003).
    for model in ("claude-mythos-5-2", "claude-mythos-5-1", "claude-mythos-5"):
        with pytest.raises(UnknownModelError):
            get_pricing(model)


def test_fable_5_1_keeps_its_own_price() -> None:
    # Control, green before and after: the new row sits beside 5.1 and shares
    # its read multiplier, not its input price.
    p = get_pricing("claude-fable-5-1")
    assert p.input_per_mtok == 10.00
    assert p.input_per_mtok * p.cache_read_multiplier == pytest.approx(0.25)
