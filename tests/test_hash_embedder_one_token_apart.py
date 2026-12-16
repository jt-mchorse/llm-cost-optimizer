"""Two prompts that differ in one token are not the same vector (#389).

`HashEmbedder` hashed each bigram to one of 128 slots. The last word of a
prompt is in exactly one bigram, so two prompts that differ only in their last
word differed in one slot each, and when those two bigrams shared a slot the
vectors were equal: `SemanticCache` served the first prompt's response for the
second at similarity 1.0.

Measured on origin/main 957e672: "What is the capital of Canada?" then
"What is the capital of India?" was a hit at 1.0; 3 of the 300 pairs over the
25 country names below were identical vectors; and the savings bench's 236
distinct prompts mapped to 220 distinct vectors, so 16 of its 280 hits were one
row served another row's entry.

Each n-gram now goes to four slots with a sign per slot, all from its hash.
"""

from __future__ import annotations

import itertools
import math
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from cost_optimizer.semantic_cache import (  # noqa: E402
    HASH_EMBEDDING_DIM,
    HashEmbedder,
    InMemoryStorage,
    SemanticCache,
    cosine,
)
from scripts.bench_savings import (  # noqa: E402
    _PARAPHRASE_PREFIXES,
    CHEAP_MODEL,
    REDUNDANT_TEMPLATES,
    _build_workload,
)

MODEL = "claude-haiku-4-5"
THRESHOLD = 0.95

COUNTRIES = (
    "Canada",
    "India",
    "Spain",
    "Mali",
    "France",
    "Peru",
    "Japan",
    "Brazil",
    "Kenya",
    "Norway",
    "Chile",
    "Egypt",
    "Italy",
    "Ghana",
    "Nepal",
    "Cuba",
    "Iran",
    "Iraq",
    "Laos",
    "Fiji",
    "Togo",
    "Chad",
    "Oman",
    "Qatar",
    "Malta",
)

#: One sentence per position of the changed token: last, first, middle.
TEMPLATES = (
    "What is the capital of {}?",
    "{} is a country in which region of the world?",
    "Is {} a member of the United Nations?",
)


def _cache() -> SemanticCache:
    return SemanticCache(
        embedder=HashEmbedder(), storage=InMemoryStorage(), similarity_threshold=THRESHOLD
    )


def _scoped(prompt: str, model: str = MODEL) -> list[float]:
    """The vector `SemanticCache` stores for `prompt`: the model id is prefixed."""
    return HashEmbedder().embed(f"[model={model}] {prompt}")


def _dot(a: list[float], b: list[float]) -> float:
    # Both sides are unit vectors, so this is their cosine; `cosine()` itself
    # re-normalizes and is several times slower over a few hundred pairs.
    return sum(x * y for x, y in zip(a, b, strict=True))


@pytest.mark.parametrize(
    ("stored", "asked"),
    [
        ("What is the capital of Canada?", "What is the capital of India?"),
        ("What is the capital of Spain?", "What is the capital of Mali?"),
        ("What is 12 + 7? (q#64)", "What is 12 + 7? (q#128)"),
    ],
)
def test_the_reported_pairs_are_misses(stored: str, asked: str) -> None:
    """The three pairs from the issue, each a hit at 1.0 before the fix."""
    cache = _cache()
    cache.put(stored, {"answer_for": stored}, model=MODEL)
    result = cache.lookup(asked, model=MODEL)
    assert result.hit is False
    assert result.payload is None
    assert result.similarity < THRESHOLD


def test_the_reported_control_pair_is_still_a_miss() -> None:
    """Control: the issue's France/Peru pair missed before the fix too."""
    cache = _cache()
    cache.put("What is the capital of France?", "paris", model=MODEL)
    assert cache.lookup("What is the capital of Peru?", model=MODEL).hit is False


@pytest.mark.parametrize("template", TEMPLATES)
def test_an_exact_repeat_still_hits_at_one(template: str) -> None:
    """The same prompt is the same vector, and it gets its own answer back.

    A control for the first-word and middle-word templates. The last-word one
    failed before the fix: with "Canada" and "India" stored as one vector, the
    lookup for India returned Canada's payload.
    """
    cache = _cache()
    for country in COUNTRIES:
        prompt = template.format(country)
        cache.put(prompt, country, model=MODEL)
    for country in COUNTRIES:
        result = cache.lookup(template.format(country), model=MODEL)
        assert result.hit is True
        assert result.similarity == 1.0
        assert result.payload == country


def test_no_two_capital_questions_reach_the_threshold() -> None:
    """300 pairs that differ in the last word: 3 were identical before the fix."""
    vectors = [_scoped(TEMPLATES[0].format(c)) for c in COUNTRIES]
    over = [
        (a, b, round(_dot(va, vb), 4))
        for (a, va), (b, vb) in itertools.combinations(zip(COUNTRIES, vectors, strict=True), 2)
        if _dot(va, vb) >= THRESHOLD
    ]
    assert over == []


@pytest.mark.parametrize("template", TEMPLATES)
def test_one_changed_token_moves_more_than_two_slots(template: str) -> None:
    """The structural property, wherever in the sentence the token is.

    With one slot per bigram a changed last word moved at most two slots (its
    one bigram's old slot and new slot) and moved none when they coincided. A
    changed first or middle word is in two bigrams, which is at most four
    slots, and the closest pair of each of those templates was down to two.
    Measured minimum before the fix: 0, 2 and 2 for the three templates.
    """
    vectors = [_scoped(template.format(c)) for c in COUNTRIES]
    fewest = min(
        sum(1 for x, y in zip(va, vb, strict=True) if x != y)
        for va, vb in itertools.combinations(vectors, 2)
    )
    assert fewest > 2


def test_the_bench_workload_has_one_vector_per_distinct_prompt() -> None:
    """The published bench: 236 distinct prompts were 220 distinct vectors."""
    prompts = sorted({row.prompt for row in _build_workload(500)})
    vectors = {tuple(_scoped(p, CHEAP_MODEL)) for p in prompts}
    assert len(prompts) == 236
    assert len(vectors) == len(prompts)


def test_bench_paraphrases_stay_below_the_threshold_and_repeats_at_one() -> None:
    """Control: what the bench's redundant rows do at 0.95 is unchanged in kind.

    An exact repeat of a template is 1.0 and a prefixed paraphrase is below the
    threshold, before and after the fix. The paraphrase values themselves moved
    (the highest is still about 0.84).
    """
    for template in REDUNDANT_TEMPLATES:
        canonical = _scoped(template, CHEAP_MODEL)
        assert cosine(canonical, _scoped(template, CHEAP_MODEL)) == 1.0
        for prefix in _PARAPHRASE_PREFIXES[1:]:
            assert cosine(canonical, _scoped(prefix + template, CHEAP_MODEL)) < THRESHOLD


def test_a_long_prompt_with_one_changed_word_is_still_a_hit() -> None:
    """Control: near-identical prompts keep a high similarity.

    Forty shared words and one changed: 40 of 41 bigrams are shared, which is
    above 0.95 by the embedder's own measure. The fix must not push it below.
    """
    base = " ".join(f"w{i}" for i in range(40))
    cache = _cache()
    cache.put(f"{base} alpha", "ALPHA", model=MODEL)
    result = cache.lookup(f"{base} beta", model=MODEL)
    assert result.hit is True
    assert THRESHOLD <= result.similarity < 1.0


def test_vectors_are_unit_length_and_deterministic() -> None:
    """Control: signed components do not change the embedder's contract."""
    embedder = HashEmbedder()
    for text in ("the quick brown fox", "What is the capital of Canada?", "a b"):
        vector = embedder.embed(text)
        assert len(vector) == HASH_EMBEDDING_DIM
        assert math.sqrt(sum(x * x for x in vector)) == pytest.approx(1.0)
        assert vector == HashEmbedder().embed(text)


@pytest.mark.parametrize(
    "text",
    [
        # Found by search: the four signed increments of this one bigram cancel
        # in pairs, leaving every slot at zero.
        "[model=m] z11989",
        # Two cancel and two land together, leaving a single slot at -2. Adding
        # the unsigned text slots to it, as the single-slot guard used to, would
        # cancel that slot and leave a different single slot.
        "[model=m] z26773",
    ],
)
def test_a_lone_bigram_whose_signs_cancel_is_still_a_usable_vector(text: str) -> None:
    """Signed increments can cancel; the result must still have a direction.

    Green against the one-slot layout (nothing there can cancel), so against
    the unfixed code this is a control. It is red against the four-signed-slot
    loop on its own, without the guard change that came with it: the first
    input is then the zero vector and an exact repeat of it misses.
    """
    vector = HashEmbedder().embed(text)
    assert sum(1 for x in vector if x) > 1
    assert math.sqrt(sum(x * x for x in vector)) == pytest.approx(1.0)
    assert cosine(vector, HashEmbedder().embed(text)) == 1.0
