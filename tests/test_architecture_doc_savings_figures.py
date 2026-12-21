"""`docs/architecture.md` quotes the savings the bench publishes (#393).

The doc said "Worked savings: 56%" for the semantic cache and "(-155%)" for
the router while `docs/savings.json`, `docs/savings.md` and the README table
said 53.2% and -51.6%. The 56% was the value before #391 regenerated the
bench; the -155% predated a pricing correction. ``test_architecture_doc.py``
locks paths, symbols and decision ids, so neither figure was compared with
anything.

Each sentence below is rebuilt from `docs/savings.json`, the file the
documented `scripts/bench_savings.py --dry --out docs/savings` command
writes, so a regeneration that moves a row fails here until the sentence
moves too.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from cost_optimizer import HashEmbedder, InMemoryStorage, SemanticCache

REPO = Path(__file__).resolve().parent.parent
ARCH = (REPO / "docs" / "architecture.md").read_text(encoding="utf-8")
README = (REPO / "README.md").read_text(encoding="utf-8")
SAVINGS = json.loads((REPO / "docs" / "savings.json").read_text(encoding="utf-8"))


def _flat(text: str) -> str:
    """The doc is hard-wrapped; compare sentences with whitespace collapsed."""
    return re.sub(r"\s+", " ", text)


def _section(number: int) -> str:
    """The text of the doc's numbered layer section ``## <number>. ...``."""
    match = re.search(rf"^## {number}\. .*?(?=^## )", ARCH, flags=re.M | re.S)
    assert match, f"docs/architecture.md has no '## {number}.' section"
    return _flat(match.group(0))


def _row(prefix: str) -> dict:
    rows = [s for s in SAVINGS["strategies"] if s["strategy"].startswith(prefix)]
    assert len(rows) == 1, f"expected one savings row starting {prefix!r}, got {len(rows)}"
    return rows[0]


def _pct(row: dict) -> str:
    """The row's saving as the README table and `docs/savings.md` print it."""
    return f"{row['saved_pct'] * 100:.1f}%"


def test_the_four_strategy_rows_are_the_ones_this_file_reads() -> None:
    names = [s["strategy"] for s in SAVINGS["strategies"]]
    assert len(names) == 5
    for prefix in (
        "baseline",
        "prompt caching",
        "semantic cache",
        "uncertainty router",
        "batch API",
    ):
        _row(prefix)


def test_semantic_cache_section_quotes_the_published_saving() -> None:
    pct = _pct(_row("semantic cache"))
    assert f"Worked savings: {pct} on the same 500-row workload" in _section(2)


def test_router_section_quotes_the_published_saving() -> None:
    row = _row("uncertainty router")
    assert row["saved_pct"] < 0, "the sentence says the router costs more than baseline"
    assert f"*higher* than baseline ({_pct(row)}) by design" in _section(3)


def test_router_section_quotes_the_published_escalation_and_quality() -> None:
    row = _row("uncertainty router")
    stats = row["router_stats"]
    section = _section(3)
    rate = f"{stats['escalation_rate'] * 100:.0f}%"
    assert f"escalation rate was {rate} ({stats['escalations']}/{stats['total_routes']})" in section
    baseline = _row("baseline")
    assert f"from {baseline['mean_quality']:.3f} → {row['mean_quality']:.3f}" in section


def test_batch_section_quotes_the_published_saving() -> None:
    pct = f"{_row('batch API')['saved_pct'] * 100:.0f}%"
    assert f"Worked savings: {pct} on the same workload" in _section(4)


def test_prompt_cache_section_quotes_the_published_saving() -> None:
    pct = f"{_row('prompt caching')['saved_pct'] * 100:.0f}%"
    assert f"its caching row in `docs/savings.md` saves {pct}" in _section(1)


@pytest.mark.parametrize("stale", ["56%", "155%"])
def test_the_two_stale_figures_are_gone(stale: str) -> None:
    for number in (2, 3):
        assert stale not in _section(number)


def test_no_layer_section_quotes_a_savings_percentage_this_file_does_not_check() -> None:
    """A new "Worked savings: N%" sentence has to be added to this file."""
    found = re.findall(r"Worked savings: [-\d.]+%", _flat(ARCH))
    assert len(found) == 2, found


def test_the_paraphrase_pair_the_docs_name_misses_with_the_shipped_embedder() -> None:
    cache = SemanticCache(
        embedder=HashEmbedder(), storage=InMemoryStorage(), similarity_threshold=0.95
    )
    cache.put("how do I refund a charge?", {"r": "stub"}, model="claude-haiku-4-5")
    result = cache.lookup("I need a refund — how?", model="claude-haiku-4-5")
    assert result.hit is False
    quoted = f"{result.similarity:.2f}"
    assert quoted == "0.05"
    assert f"scores that pair {quoted}, and misses at the default 0.95" in _section(2)
    assert f'"I need a refund — how?" scores {quoted})' in _flat(README)


def test_neither_doc_says_paraphrases_hit_unconditionally() -> None:
    for text in (_flat(ARCH), _flat(README)):
        assert "hit the same entry;" not in text
        assert "hit the same entry when the embedder scores them at or above the threshold" in text
