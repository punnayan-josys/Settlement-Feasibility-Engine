"""Sanity tests for the provided scaffolding. These pass out of the box."""

from __future__ import annotations

import json
from datetime import date

import pytest

from feasibility.models import (
    CreditorRules,
    Offer,
    default_first_payment_date,
    end_of_month,
    is_end_of_month,
    load_case,
    load_client,
    load_offer,
    monthly_payment_dates,
    offer_total_cents,
    program_fee_cents,
)
from feasibility.engine import FundsOption, Result


def test_loaders_parse_case1():
    client, offer, rules = load_case("cases/case1_feasible_even")
    assert client.draft_amount_cents == 20000
    assert client.last_draft_date == date(2026, 7, 1)
    assert len(client.ledger) == 7
    assert offer.first_payment_date == date(2026, 1, 31)
    assert rules.even_pays is True
    assert rules.is_ballooning_allowed is False
    assert offer_total_cents(offer) == 50000
    assert program_fee_cents(offer, rules) == 30000


def test_eom_helpers():
    assert end_of_month(date(2026, 2, 10)) == date(2026, 2, 28)
    assert is_end_of_month(date(2026, 1, 31))
    assert not is_end_of_month(date(2026, 1, 30))


def test_default_first_payment_is_eom():
    client, _, _ = load_case("cases/case1_feasible_even")
    assert default_first_payment_date(client) == date(2026, 1, 31)


def test_monthly_cadence_follows_eom():
    dates = monthly_payment_dates(date(2026, 1, 31), 4)
    assert dates == [date(2026, 1, 31), date(2026, 2, 28), date(2026, 3, 31), date(2026, 4, 30)]


def test_monthly_cadence_preserves_day():
    dates = monthly_payment_dates(date(2026, 1, 15), 3)
    assert dates == [date(2026, 1, 15), date(2026, 2, 15), date(2026, 3, 15)]


def test_result_serialization_roundtrip():
    r = Result(
        feasible=False,
        pay_shape_used=None,
        schedule=None,
        additional_funds=None,
    )
    d = r.to_dict()
    assert d["feasible"] is False
    assert d["schedule"] is None
    assert d["additional_funds"] is None


def test_money_helpers_round_half_up():
    offer = Offer(
        creditor="RoundCo",
        creditor_balance_cents=101,
        original_balance_cents=101,
        settlement_pct=0.5,
        first_payment_date=None,
    )
    rules = CreditorRules(
        max_terms=1,
        max_payments=1,
        min_payment_cents=1,
        max_token_pays=1,
        min_payment_tiers=[],
        even_pays=True,
        is_ballooning_allowed=False,
        max_segments=1,
        bank_fee_cents=0,
        program_fee_pct=0.5,
    )

    assert offer_total_cents(offer) == 51
    assert program_fee_cents(offer, rules) == 51


def test_offer_accepts_spec_balance_name_and_legacy_alias(tmp_path):
    path = tmp_path / "offer.json"
    path.write_text(
        json.dumps(
            {
                "creditor": "SpecCo",
                "creditor_balance_cents": 12345,
                "original_balance_cents": 20000,
                "settlement_pct": 0.5,
            }
        )
    )

    offer = load_offer(path)

    assert offer.creditor_balance_cents == 12345
    assert offer.current_balance_cents == 12345


def test_loader_validation_rejects_bad_draft_day(tmp_path):
    path = tmp_path / "client.json"
    path.write_text(
        json.dumps(
            {
                "draft_amount_cents": 10000,
                "draft_day": 32,
                "first_draft_date": "2026-01-01",
                "last_draft_date": "2026-02-01",
                "as_of_date": "2025-12-31",
                "current_balance_cents": 0,
                "ledger": [],
            }
        )
    )

    with pytest.raises(ValueError, match="draft_day"):
        load_client(path)
