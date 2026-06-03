"""Example expectations for the four provided cases.

These FAIL until you implement feasibility/engine.py::evaluate_offer. Treat them
as the minimum bar — your own test suite should go well beyond these. They do not
pin an exact schedule (several valid schedules may exist); they assert the
verdict, the pay shape, and the Part 2 minima.
"""

from __future__ import annotations

from datetime import date

from feasibility.engine import evaluate_offer
from feasibility.models import Client, CreditorRules, LedgerEntry, Offer, load_case


def _run(case: str):
    client, offer, rules = load_case(f"cases/{case}")
    return evaluate_offer(client, offer, rules)


def test_case1_feasible_even():
    r = _run("case1_feasible_even")
    assert r.feasible is True
    assert r.pay_shape_used == "even"
    assert r.schedule is not None
    # balance must never go negative
    assert all(row.balance_cents >= 0 for row in r.schedule)


def test_case2_infeasible_minima():
    r = _run("case2_infeasible_minima")
    assert r.feasible is False
    af = r.additional_funds
    assert af is not None
    assert af.lump_sum.amount_cents == 10000
    assert af.lump_sum.within_guardrail is True
    assert af.monthly_increment.amount_cents == 2500
    assert af.monthly_increment.num_drafts == 5
    assert af.monthly_increment.within_guardrail is True


def test_case3_requires_balloon():
    r = _run("case3_balloon")
    assert r.feasible is True
    # this creditor allows ballooning; the solver defers payment into a final balloon
    assert r.pay_shape_used == "balloon"


def test_case4_tiered_minimums():
    r = _run("case4_tiers")
    assert r.feasible is True
    assert r.pay_shape_used == "staircase"
    # payments 7+ must respect the $50 tier floor
    payments = [row.creditor_payment_cents for row in r.schedule if row.creditor_payment_cents > 0]
    assert all(p >= 5000 for p in payments[6:])


def test_feasible_schedules_obey_core_cashflow_invariants():
    for case in ["case1_feasible_even", "case3_balloon", "case4_tiers"]:
        client, offer, rules = load_case(f"cases/{case}")
        r = evaluate_offer(client, offer, rules)

        assert r.feasible is True
        assert r.schedule is not None
        assert sum(row.creditor_payment_cents for row in r.schedule) == round(
            offer.creditor_balance_cents * offer.settlement_pct
        )
        assert sum(row.program_fee_cents for row in r.schedule) == round(
            offer.original_balance_cents * rules.program_fee_pct
        )
        assert all(row.date <= client.last_draft_date for row in r.schedule)
        assert all(row.balance_cents >= 0 for row in r.schedule)
        assert all(
            row.bank_fee_cents == (rules.bank_fee_cents if row.creditor_payment_cents else 0)
            for row in r.schedule
        )
        assert all(
            row.date >= offer.first_payment_date
            for row in r.schedule
            if row.program_fee_cents > 0
        )


def test_same_day_credit_is_available_before_debits_and_can_hit_zero():
    payment_day = date(2026, 1, 31)
    client = Client(
        draft_amount_cents=10000,
        draft_day=31,
        first_draft_date=payment_day,
        last_draft_date=payment_day,
        as_of_date=date(2026, 1, 1),
        current_balance_cents=0,
        ledger=[LedgerEntry(payment_day, 10000, "credit")],
    )
    offer = Offer(
        creditor="ZeroCo",
        creditor_balance_cents=8000,
        original_balance_cents=10000,
        settlement_pct=1.0,
        first_payment_date=payment_day,
    )
    rules = CreditorRules(
        max_terms=1,
        max_payments=1,
        min_payment_cents=1000,
        max_token_pays=1,
        min_payment_tiers=[],
        even_pays=True,
        is_ballooning_allowed=False,
        max_segments=1,
        bank_fee_cents=0,
        program_fee_pct=0.2,
    )

    r = evaluate_offer(client, offer, rules)

    assert r.feasible is True
    assert r.schedule is not None
    row = r.schedule[0]
    assert row.creditor_payment_cents == 8000
    assert row.program_fee_cents == 2000
    assert row.balance_cents == 0


def test_even_payments_put_remainder_on_latest_payment():
    client = Client(
        draft_amount_cents=6000,
        draft_day=1,
        first_draft_date=date(2026, 1, 1),
        last_draft_date=date(2026, 2, 28),
        as_of_date=date(2025, 12, 31),
        current_balance_cents=0,
        ledger=[
            LedgerEntry(date(2026, 1, 1), 6000, "credit"),
            LedgerEntry(date(2026, 2, 1), 6000, "credit"),
        ],
    )
    offer = Offer(
        creditor="RemainderCo",
        creditor_balance_cents=10001,
        original_balance_cents=0,
        settlement_pct=1.0,
        first_payment_date=date(2026, 1, 31),
    )
    rules = _rules(max_terms=2, max_payments=2, even_pays=True)

    r = evaluate_offer(client, offer, rules)

    assert r.feasible is True
    assert [row.creditor_payment_cents for row in r.schedule] == [5000, 5001]


def test_token_pay_exhaustion_requires_later_payment_to_exceed_base_minimum():
    client = Client(
        draft_amount_cents=2500,
        draft_day=1,
        first_draft_date=date(2026, 1, 1),
        last_draft_date=date(2026, 2, 28),
        as_of_date=date(2025, 12, 31),
        current_balance_cents=0,
        ledger=[
            LedgerEntry(date(2026, 1, 1), 2500, "credit"),
            LedgerEntry(date(2026, 2, 1), 3000, "credit"),
        ],
    )
    offer = Offer(
        creditor="TokenCo",
        creditor_balance_cents=5001,
        original_balance_cents=0,
        settlement_pct=1.0,
        first_payment_date=date(2026, 1, 31),
    )
    rules = _rules(max_terms=2, max_payments=2, min_payment_cents=2500, max_token_pays=1, max_segments=2)

    r = evaluate_offer(client, offer, rules)

    assert r.feasible is True
    assert [row.creditor_payment_cents for row in r.schedule] == [2500, 2501]


def test_overlapping_tiers_use_highest_applicable_floor_at_boundary():
    client = Client(
        draft_amount_cents=2500,
        draft_day=1,
        first_draft_date=date(2026, 1, 1),
        last_draft_date=date(2026, 3, 31),
        as_of_date=date(2025, 12, 31),
        current_balance_cents=0,
        ledger=[
            LedgerEntry(date(2026, 1, 1), 2500, "credit"),
            LedgerEntry(date(2026, 2, 1), 2500, "credit"),
            LedgerEntry(date(2026, 3, 1), 5000, "credit"),
        ],
    )
    offer = Offer(
        creditor="TierBoundaryCo",
        creditor_balance_cents=10000,
        original_balance_cents=0,
        settlement_pct=1.0,
        first_payment_date=date(2026, 1, 31),
    )
    rules = _rules(
        max_terms=3,
        max_payments=3,
        min_payment_cents=2500,
        max_token_pays=3,
        min_payment_tiers=[(3, 3000), (5, 4000), (3, 5000)],
        max_segments=2,
    )

    r = evaluate_offer(client, offer, rules)

    assert r.feasible is True
    assert [row.creditor_payment_cents for row in r.schedule] == [2500, 2500, 5000]


def test_max_segments_cap_can_make_otherwise_valid_staircase_infeasible():
    client = Client(
        draft_amount_cents=2500,
        draft_day=1,
        first_draft_date=date(2026, 1, 1),
        last_draft_date=date(2026, 2, 28),
        as_of_date=date(2025, 12, 31),
        current_balance_cents=0,
        ledger=[
            LedgerEntry(date(2026, 1, 1), 2500, "credit"),
            LedgerEntry(date(2026, 2, 1), 7500, "credit"),
        ],
    )
    offer = Offer(
        creditor="SegmentCo",
        creditor_balance_cents=10000,
        original_balance_cents=0,
        settlement_pct=1.0,
        first_payment_date=date(2026, 1, 31),
    )

    capped = evaluate_offer(
        client,
        offer,
        _rules(
            max_terms=2,
            max_payments=2,
            min_payment_cents=2500,
            max_token_pays=2,
            min_payment_tiers=[(2, 7500)],
            max_segments=1,
        ),
    )
    allowed = evaluate_offer(
        client,
        offer,
        _rules(
            max_terms=2,
            max_payments=2,
            min_payment_cents=2500,
            max_token_pays=2,
            min_payment_tiers=[(2, 7500)],
            max_segments=2,
        ),
    )

    assert capped.feasible is False
    assert allowed.feasible is True
    assert [row.creditor_payment_cents for row in allowed.schedule] == [2500, 7500]


def test_payment_on_horizon_date_is_allowed():
    horizon = date(2026, 1, 31)
    client = Client(
        draft_amount_cents=10000,
        draft_day=31,
        first_draft_date=horizon,
        last_draft_date=horizon,
        as_of_date=date(2026, 1, 1),
        current_balance_cents=0,
        ledger=[LedgerEntry(horizon, 10000, "credit")],
    )
    offer = Offer(
        creditor="HorizonCo",
        creditor_balance_cents=10000,
        original_balance_cents=0,
        settlement_pct=1.0,
        first_payment_date=horizon,
    )

    r = evaluate_offer(client, offer, _rules(max_terms=1, max_payments=1, even_pays=True))

    assert r.feasible is True
    assert r.schedule[0].date == horizon


def test_guardrails_can_reject_minimum_lump_and_monthly_increment():
    client = Client(
        draft_amount_cents=1000,
        draft_day=1,
        first_draft_date=date(2026, 1, 1),
        last_draft_date=date(2026, 1, 31),
        as_of_date=date(2025, 12, 31),
        current_balance_cents=0,
        ledger=[LedgerEntry(date(2026, 1, 1), 1000, "credit")],
    )
    offer = Offer(
        creditor="GuardrailCo",
        creditor_balance_cents=20000,
        original_balance_cents=0,
        settlement_pct=1.0,
        first_payment_date=date(2026, 1, 31),
    )
    rules = _rules(max_terms=1, max_payments=1, even_pays=True)

    r = evaluate_offer(client, offer, rules)

    assert r.feasible is False
    assert r.additional_funds.lump_sum.amount_cents == 19000
    assert r.additional_funds.lump_sum.within_guardrail is False
    assert r.additional_funds.monthly_increment.amount_cents == 19000
    assert r.additional_funds.monthly_increment.within_guardrail is False


def test_fee_collection_reserves_cash_for_future_mandatory_payments():
    client = Client(
        draft_amount_cents=12000,
        draft_day=1,
        first_draft_date=date(2026, 1, 1),
        last_draft_date=date(2026, 3, 31),
        as_of_date=date(2025, 12, 31),
        current_balance_cents=0,
        ledger=[
            LedgerEntry(date(2026, 1, 1), 12000, "credit"),
            LedgerEntry(date(2026, 3, 1), 8000, "credit"),
        ],
    )
    offer = Offer(
        creditor="ReserveCo",
        creditor_balance_cents=10000,
        original_balance_cents=10000,
        settlement_pct=1.0,
        first_payment_date=date(2026, 1, 31),
    )
    rules = _rules(
        max_terms=2,
        max_payments=2,
        min_payment_cents=2000,
        max_token_pays=2,
        is_ballooning_allowed=True,
        program_fee_pct=1.0,
    )

    r = evaluate_offer(client, offer, rules)

    assert r.feasible is True
    rows_by_date = {row.date: row for row in r.schedule}
    assert rows_by_date[date(2026, 1, 31)].program_fee_cents == 2000
    assert rows_by_date[date(2026, 2, 28)].creditor_payment_cents == 8000
    assert rows_by_date[date(2026, 3, 31)].creditor_payment_cents == 0
    assert rows_by_date[date(2026, 3, 31)].program_fee_cents == 8000
    assert rows_by_date[date(2026, 3, 31)].bank_fee_cents == 0


def _rules(**overrides) -> CreditorRules:
    values = {
        "max_terms": 1,
        "max_payments": 1,
        "min_payment_cents": 1,
        "max_token_pays": 12,
        "min_payment_tiers": [],
        "even_pays": False,
        "is_ballooning_allowed": False,
        "max_segments": 4,
        "bank_fee_cents": 0,
        "program_fee_pct": 0.0,
    }
    values.update(overrides)
    return CreditorRules(**values)
