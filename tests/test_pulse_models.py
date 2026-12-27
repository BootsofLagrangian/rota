"""Pulse's table of models by tokens."""

import time

import pytest

from rota.domain.pulse import Pulse
from rota.records.history import History
from rota.records.ledger import Ledger, Totals
from rota.ui import PulsePanel
from rota.ui.text import tokens


def pulse(models=12):
    names = [
        "gpt-6.3-astra",
        "claude-opus-5-6",
        "gemini-4-carbon",
        *(f"gpt-6-m{i}" for i in range(models - 3)),
    ]
    used = {m: Totals(input=1e6, cache_read=9e9 / (i + 1), output=2e6) for i, m in enumerate(names)}
    return Pulse(
        month_label="Dec 1–27",
        api_cost={"claude": 90.0, "codex": 10.0},
        by_model={m: 100.0 / (i + 1) for i, m in enumerate(names)},
        model_tokens=used,
    )


def test_token_counts_have_three_digits():
    shown = {0: "0", 999: "999", 1000: "1.00K", 18_700_000: "18.7M", 6_250_000_000: "6.25B", 115e6: "115M"}
    shown |= {999.4e6: "999M", 999.7e6: "1.00B", 25.2e9: "25.2B", 1.234e12: "1.23T"}
    assert {n: tokens(n) for n in shown} == shown


def test_the_largest_models_come_first_and_the_rest_in_one_row():
    data = pulse()
    text = [line.plain for line in PulsePanel.section_models(data, 62, 20)]
    assert len(text) == 10 and {len(line) for line in text} == {62}
    everything = sum(t.total for t in data.model_tokens.values())
    assert text[0].split() == [tokens(everything), "tokens", "by", "model", "all", "written", "API", "$"]
    assert text[1].split()[:2] == ["●", "gpt-6.3-astra"] and text[1].split()[-3:] == [
        "9.00B",
        "2.00M",
        "$100",
    ]
    assert "opus-5-6" in text[2] and "gem-4-carbon" in text[3]
    assert text[-1].split()[:2] == ["4", "more"]
    few = [line.plain for line in PulsePanel.section_models(pulse(3), 62, 20)]
    assert len(few) == 4 and "more" not in few[-1]


@pytest.mark.parametrize("width", [44, 50, 56, 62, 90])
def test_the_table_fits_its_rows_or_is_left_out(width):
    for rows in range(14):
        lines = PulsePanel.section_models(pulse(), width, rows)
        assert len(lines) <= max(0, rows) and all(line.cell_len <= width for line in lines)
        assert bool(lines) == (rows >= 5)  # title, three models, the rest
    assert PulsePanel.section_models(pulse(), 43, 20) == PulsePanel.section_models(Pulse(), width, 20) == []


@pytest.mark.parametrize("width", [60, 114])
def test_the_table_takes_only_rows_that_are_left(width):
    data = pulse()
    for height in range(3, 45):
        lines = [line.plain for line in PulsePanel.body_lines(data, width, height)]
        assert len(lines) <= height
        table = any("by model" in line for line in lines)
        assert not (table and any("Top models" in line for line in lines))  # one or the other
        if height >= 40:
            assert table and any("Busiest hours" in line for line in lines) == (width == 60 or height >= 14)


def test_the_ledger_adds_up_the_tokens_of_each_model(tmp_path):
    ledger = Ledger(History(tmp_path), roots={})
    hour = int(time.time() // 3600)
    with ledger.history.connect() as db:
        for provider, source in (("agy", "a"), ("claude", "b")):  # Antigravity runs Claude models too
            row = (provider, "claude-opus-5-6", hour, source, 1, 10, 100, 1000, 10000)
            db.execute("INSERT INTO token_usage VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", row)
    summary = ledger.summary(time.time())
    assert summary.model_tokens["claude-opus-5-6"].total == 22222
