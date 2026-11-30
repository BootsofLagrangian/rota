"""Codex account-specific Pro tier settings and cached-state cleanup regression coverage."""

import pytest

from rota.domain import credits as codex_credits
from rota.domain.models import Account, Benefit, ProviderState
from rota.domain.plans import apply_pro_tier_to_account
from rota.domain.pulse import PRICES
from rota.providers.codex.tiers import PlanLabels
from rota.records.history import History
from rota.records.prices import PriceBook

ROW = {"email": "one@example.test", "accountId": "account-one", "authMode": "chatgpt"}


class Backend:
    def _read_account_auth(self, number):
        raise AssertionError("PlanLabels must not read auth or perform network probes")


def test_pro_defaults_to_plain_pro_without_network_probe(monkeypatch):
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda *a, **kw: pytest.fail("PlanLabels must never probe /codex/models"),
    )
    labels = PlanLabels()
    assert labels.label(Backend(), "1", ROW, "Pro") == ("Pro", ())
    for plan in ("Enterprise", "Edu", "Plus"):
        assert labels.label(Backend(), "1", ROW, plan) == (plan, ())
    assert labels.label(Backend(), "1", {**ROW, "authMode": "api_key", "rotaProTierUsd": 500}, "Pro") == (
        "Pro",
        (),
    )


def test_user_tier_labels_and_costs_are_per_account():
    labels = PlanLabels()
    book = PriceBook.load(None)
    for usd in (100, 200, 500):
        label, benefits = labels.label(Backend(), "1", {**ROW, "rotaProTierUsd": usd}, "Pro")
        assert label == f"Pro ${usd}"
        assert "saved by you" in benefits[0].value
        assert book.plan_price("codex", label) == usd
        assert PRICES["codex", label] == usd
    assert book.plan_price("codex", "Pro") == 200


def test_enrich_codex_state_heals_stale_inferred_pro_500_and_education_snapshot(tmp_path):
    history = History(tmp_path / "state")
    stale_pro = Account(
        provider="codex",
        slot="1",
        label="pro@example.test",
        identity="pro@example.test|org-1|False",
        plan="Pro $500",
        benefits=(
            Benefit(
                "Plan source",
                "Pro $500 inferred from advertised Ultrafast access; not a billing lookup",
                "meta",
            ),
            Benefit("Speed", "Ultrafast available", "meta"),
        ),
    )
    saved_pro = Account(
        provider="codex",
        slot="2",
        label="pro2@example.test",
        identity="pro2@example.test|org-2|False",
        plan="Pro $500",
        benefits=(Benefit("Plan source", "$500/month · saved by you", "meta"),),
    )
    legacy_edu = Account(
        provider="codex",
        slot="3",
        label="student@uni.ac.kr",
        identity="student@uni.ac.kr|org-3|False",
        plan="Education",
    )
    state = ProviderState("codex", "OpenAI Codex", [stale_pro, saved_pro, legacy_edu])
    healed = codex_credits.enrich_codex_state(state, history, None, 1_790_000_000.0)
    assert healed.accounts[0].plan == "Pro"
    assert healed.accounts[0].benefits == ()
    # User-saved Pro $500 stays untouched!
    assert healed.accounts[1].plan == "Pro $500"
    assert len(healed.accounts[1].benefits) == 1
    assert healed.accounts[2].plan == "Edu"

    toggled = apply_pro_tier_to_account(healed.accounts[0], 500)
    assert toggled.plan == "Pro $500"
    assert apply_pro_tier_to_account(toggled, None).plan == "Pro"

    # Explicit upstream `Pro $500` claim (without `Plan source` override) is preserved when `tier=None`.
    upstream_pro500 = Account(
        provider="codex",
        slot="4",
        label="pro500@example.test",
        identity="pro500@example.test|org-4|False",
        plan="Pro $500",
        benefits=(),
    )
    assert apply_pro_tier_to_account(upstream_pro500, None).plan == "Pro $500"
    # Clearing a saved override on a `promax` (`default_plan="Pro $500"`) account restores `"Pro $500"`, not `"Pro"`.
    saved_on_promax = apply_pro_tier_to_account(upstream_pro500, 200)
    assert saved_on_promax.plan == "Pro $200"
    assert apply_pro_tier_to_account(saved_on_promax, None, default_plan="Pro $500").plan == "Pro $500"

    # Compact badge plan overrides (`agy:Ultra-`, `codex:Pro+`) propagate to canonical plan lookups.
    from rota.records import prices as price_book

    price_book.set_override(tmp_path, "", None, "agy:Ultra-", 79.99)
    price_book.set_override(tmp_path, "", None, "codex:Pro+", 450.0)
    loaded = PriceBook.load(tmp_path)
    assert loaded.plan_price("agy", "Ultra Lite") == 79.99
    assert loaded.plan_price("codex", "Pro $500") == 450.0
