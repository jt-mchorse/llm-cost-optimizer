"""What the savings bench's semantic-cache hits are (#390).

`scripts/bench_savings.py` and the README described the redundant rows as
paraphrases the semantic cache matches. At the bench's 0.95 threshold it
matches none of them: every hit on a redundant row is a byte-identical repeat
of a string already stored, and each of the 36 distinct strings misses the
first time it is seen. The prose now says so, and these tests hold it to that.

Every hit of the published row is put in one of three classes:

* exact repeat: the served entry was stored for the same string;
* same-template paraphrase: a different string built from the same template;
* different prompt: anything else, which is a wrong answer served as a saving.

One different-prompt hit exists on the default 500 rows. It is pinned by
identity instead of being asserted away, so the row cannot drift silently in
either direction: a new one, or the loss of this one, changes the published
hit count and fails here with the rows that moved.

The classification reads `_replay_semantic_cache`, the generator the published
row is built from, so it describes that row and not a second replay.
"""

from __future__ import annotations

import itertools
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import scripts.bench_savings as bench  # noqa: E402
from cost_optimizer.semantic_cache import (  # noqa: E402
    HashEmbedder,
    InMemoryStorage,
    SemanticCache,
)

THRESHOLD = 0.95

EXACT = "exact repeat"
PARAPHRASE = "same-template paraphrase"
DIFFERENT = "different prompt"

#: The pinned classification of the default 500-row bench's 265 hits.
EXPECTED_HIT_CLASSES = {EXACT: 264, PARAPHRASE: 0, DIFFERENT: 1}

_CONSCIOUSNESS = "Compare three competing theories of consciousness with citations."

#: Every different-prompt hit: (row id, prompt looked up, prompt whose entry was served).
EXPECTED_DIFFERENT_PROMPT_HITS = [
    ("hard-0018", f"{_CONSCIOUSNESS} (variant 18)", f"{_CONSCIOUSNESS} (variant 34)"),
]

EXPECTED_MISSES = 235
EXPECTED_DISTINCT_REDUNDANT_STRINGS = 36


def _template_of(prompt: str) -> str | None:
    """The redundant template `prompt` is a phrasing of, or None."""
    for template in bench.REDUNDANT_TEMPLATES:
        if any(prompt == prefix + template for prefix in bench._PARAPHRASE_PREFIXES):
            return template
    return None


def _classify(prompt: str, served_prompt: str) -> str:
    if served_prompt == prompt:
        return EXACT
    template = _template_of(prompt)
    if template is not None and template == _template_of(served_prompt):
        return PARAPHRASE
    return DIFFERENT


@pytest.fixture(scope="module")
def outcomes() -> list[Any]:
    return list(bench._replay_semantic_cache(bench._build_workload(500)))


@pytest.fixture(scope="module")
def hits(outcomes: list[Any]) -> list[tuple[str, Any]]:
    return [(_classify(o.row.prompt, o.served_prompt), o) for o in outcomes if o.hit]


def _describe(classified: list[tuple[str, Any]], kind: str) -> str:
    rows = [
        f"  {o.row.row_id}: {o.row.prompt!r} was served the entry for "
        f"{o.served_prompt!r} at similarity {o.similarity!r}"
        for k, o in classified
        if k == kind
    ]
    return "\n".join(rows) if rows else "  (none)"


def _phrasing_similarities() -> list[float]:
    """Similarity of every pair of phrasings of one template, as the cache scores it.

    Measured through `SemanticCache` itself because the cache embeds a
    model-scoped string, not the bare prompt: the bare-prompt cosine of the
    same pairs is higher and is not what a lookup compares to the threshold.
    """
    values = []
    for template in bench.REDUNDANT_TEMPLATES:
        phrasings = [prefix + template for prefix in bench._PARAPHRASE_PREFIXES]
        for stored, asked in itertools.combinations(phrasings, 2):
            cache = SemanticCache(
                embedder=HashEmbedder(),
                storage=InMemoryStorage(),
                similarity_threshold=THRESHOLD,
            )
            cache.put(stored, payload={"response": "stub"}, model=bench.CHEAP_MODEL)
            values.append(cache.lookup(asked, model=bench.CHEAP_MODEL).similarity)
    return values


def _one_line(text: str) -> str:
    return " ".join(text.split())


# ----------------------------------------------------------------------
# The classification
# ----------------------------------------------------------------------


def test_the_classifier_tells_the_three_classes_apart() -> None:
    """Control: the classes are distinguishable on hand-built pairs.

    Without this, a classifier that called everything an exact repeat would
    make the count pin below meaningless.
    """
    template = bench.REDUNDANT_TEMPLATES[0]
    other = bench.REDUNDANT_TEMPLATES[1]
    assert _classify(template, template) == EXACT
    assert _classify("Briefly: " + template, template) == PARAPHRASE
    assert _classify("Briefly: " + template, "Hey — quick one: " + template) == PARAPHRASE
    assert _classify(template, other) == DIFFERENT
    assert _classify("Briefly: " + template, "Briefly: " + other) == DIFFERENT
    assert _classify(f"{_CONSCIOUSNESS} (variant 18)", f"{_CONSCIOUSNESS} (variant 34)") == (
        DIFFERENT
    )


def test_every_hit_is_classified_and_the_counts_are_pinned(
    hits: list[tuple[str, Any]],
) -> None:
    counts = {kind: 0 for kind in EXPECTED_HIT_CLASSES}
    counts.update(Counter(kind for kind, _ in hits))
    moved = {
        kind: f"{EXPECTED_HIT_CLASSES[kind]} -> {counts[kind]}"
        for kind in EXPECTED_HIT_CLASSES
        if counts[kind] != EXPECTED_HIT_CLASSES[kind]
    }
    assert not moved, (
        f"The bench's semantic-cache hits changed class counts: {moved}.\n"
        f"Same-template paraphrase hits now:\n{_describe(hits, PARAPHRASE)}\n"
        f"Different-prompt hits now:\n{_describe(hits, DIFFERENT)}\n"
        "A different-prompt hit is a wrong answer counted as a saving. If the "
        "change is intended, update the pins here and the prose in the README "
        "savings section and scripts/bench_savings.py, which state these counts."
    )


def test_the_different_prompt_hits_are_exactly_the_pinned_ones(
    hits: list[tuple[str, Any]],
) -> None:
    actual = sorted(
        (o.row.row_id, o.row.prompt, o.served_prompt) for kind, o in hits if kind == DIFFERENT
    )
    expected = sorted(EXPECTED_DIFFERENT_PROMPT_HITS)
    appeared = [hit for hit in actual if hit not in expected]
    disappeared = [hit for hit in expected if hit not in actual]
    assert actual == expected, (
        "The set of different-prompt hits in the savings bench moved.\n"
        f"  new (row id, asked, served): {appeared}\n"
        f"  no longer hitting: {disappeared}\n"
        f"All different-prompt hits now:\n{_describe(hits, DIFFERENT)}"
    )


def test_the_pinned_different_prompt_hit_only_just_meets_the_threshold(
    hits: list[tuple[str, Any]],
) -> None:
    """The prose says "a similarity of 0.95, which only just meets the threshold"."""
    different = [o for kind, o in hits if kind == DIFFERENT]
    assert different, "no different-prompt hit left; the prose that describes one is stale"
    for o in different:
        assert o.similarity >= THRESHOLD
        assert o.similarity == pytest.approx(THRESHOLD, abs=1e-9), (
            f"{o.row.row_id} now hits at {o.similarity!r}, not at the threshold"
        )


def test_no_hit_crosses_a_workload_class(hits: list[tuple[str, Any]]) -> None:
    """Every hit on a redundant row is an exact repeat; no other class has one."""
    by_class = Counter((o.row.class_, kind) for kind, o in hits)
    assert by_class == {("redundant", EXACT): 264, ("hard", DIFFERENT): 1}, (
        f"hits per (workload class, hit class) moved: {dict(by_class)}"
    )


def test_each_redundant_string_misses_once_and_only_on_first_sight(
    outcomes: list[Any],
) -> None:
    misses = [o for o in outcomes if not o.hit]
    assert len(misses) == EXPECTED_MISSES
    redundant_misses = Counter(o.row.prompt for o in misses if o.row.class_ == "redundant")
    distinct = {o.row.prompt for o in outcomes if o.row.class_ == "redundant"}
    assert len(distinct) == EXPECTED_DISTINCT_REDUNDANT_STRINGS
    assert set(redundant_misses) == distinct
    assert set(redundant_misses.values()) == {1}, (
        "a redundant string missed more than once, so a repeat was not a hit"
    )
    assert all(o.served_prompt is None for o in misses)


# ----------------------------------------------------------------------
# The classified replay is the published row
# ----------------------------------------------------------------------


def test_the_classified_hits_are_the_published_rows_hits(
    outcomes: list[Any], canonical_bench_payload: dict[str, Any]
) -> None:
    n_hits = sum(1 for o in outcomes if o.hit)
    assert n_hits == sum(EXPECTED_HIT_CLASSES.values())

    def extra(payload: dict[str, Any]) -> dict[str, Any]:
        (row,) = [s for s in payload["strategies"] if "semantic cache" in s["strategy"]]
        assert row["strategy"] == "semantic cache (HashEmbedder, threshold 0.95)"
        result: dict[str, Any] = row["extra"]
        return result

    computed = extra(canonical_bench_payload)
    assert (computed["hits"], computed["misses"]) == (n_hits, len(outcomes) - n_hits)

    committed = extra(json.loads((_REPO_ROOT / "docs" / "savings.json").read_text("utf-8")))
    assert (committed["hits"], committed["misses"]) == (n_hits, len(outcomes) - n_hits), (
        "docs/savings.json was not regenerated after the semantic-cache row moved"
    )


def test_the_bench_threshold_is_the_one_these_tests_assume() -> None:
    assert bench.SEMANTIC_CACHE_THRESHOLD == THRESHOLD


# ----------------------------------------------------------------------
# The prose states what was measured
# ----------------------------------------------------------------------


def test_two_phrasings_of_one_template_never_reach_the_threshold() -> None:
    """Control: true before and after #390, which changed prose and not scores."""
    values = _phrasing_similarities()
    assert len(values) == 36
    assert max(values) < THRESHOLD
    assert (round(min(values), 4), round(max(values), 4)) == (0.4108, 0.8433)


def test_the_readme_states_the_measured_classes(hits: list[tuple[str, Any]]) -> None:
    counts = Counter(kind for kind, _ in hits)
    values = _phrasing_similarities()
    readme = _one_line((_REPO_ROOT / "README.md").read_text(encoding="utf-8"))
    ((row_id, asked, served),) = EXPECTED_DIFFERENT_PROMPT_HITS
    claims = [
        f"Of its {len(hits)} hits, {counts[EXACT]} are exact repeats",
        f"{counts[PARAPHRASE]} are hits between two phrasings of the same template",
        f"{counts[DIFFERENT]} is a hit between two different prompts",
        f"{EXPECTED_DISTINCT_REDUNDANT_STRINGS} distinct strings",
        f"between {min(values):.2f} and {max(values):.2f}, below the {THRESHOLD} threshold",
        f"row `{row_id}`",
        f'"{asked}"',
        f'"{served.removeprefix(_CONSCIOUSNESS).strip()}"',
    ]
    missing = [claim for claim in claims if claim not in readme]
    assert not missing, f"the README savings section does not state: {missing}"


def test_the_bench_docstrings_state_the_measured_classes(
    hits: list[tuple[str, Any]],
) -> None:
    counts = Counter(kind for kind, _ in hits)
    values = _phrasing_similarities()
    ((row_id, asked, served),) = EXPECTED_DIFFERENT_PROMPT_HITS

    module_doc = _one_line(bench.__doc__ or "")
    module_claims = [
        f"{EXPECTED_DISTINCT_REDUNDANT_STRINGS} distinct strings",
        f"between {min(values):.2f} and {max(values):.2f}, below the threshold",
        "exact repetition, not paraphrase matching",
    ]
    missing = [claim for claim in module_claims if claim not in module_doc]
    assert not missing, f"scripts/bench_savings.py's docstring does not state: {missing}"

    replay_doc = _one_line(bench._replay_semantic_cache.__doc__ or "")
    replay_claims = [
        f"the {len(hits)} hits are {counts[EXACT]} exact repeats",
        f"{counts[PARAPHRASE]} hits between two phrasings of one template",
        f"{counts[DIFFERENT]} hit between two different prompts",
        f"row `{row_id}`",
        asked.removeprefix(_CONSCIOUSNESS).strip(),
        served.removeprefix(_CONSCIOUSNESS).strip(),
    ]
    missing = [claim for claim in replay_claims if claim not in replay_doc]
    assert not missing, f"_replay_semantic_cache's docstring does not state: {missing}"


@pytest.mark.parametrize(
    ("path", "stale"),
    [
        ("README.md", "60% redundant template paraphrases"),
        ("scripts/bench_savings.py", "paraphrases or repeats of 12 template prompts"),
        ("scripts/bench_savings.py", "paraphrases of 12 templates so semantic+prompt cache hit"),
        ("scripts/bench_savings.py", "never repeated, no cache wins"),
        ("scripts/bench_savings.py", "template because they share most n-grams"),
    ],
)
def test_the_claims_the_measurement_contradicts_are_gone(path: str, stale: str) -> None:
    text = _one_line((_REPO_ROOT / path).read_text(encoding="utf-8"))
    assert stale not in text, f"{path} still says {stale!r}, which the bench does not do"
