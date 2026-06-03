"""Candidate implementation goes here.

Implement ``evaluate_offer`` so that it satisfies the rules in ASSIGNMENT.md and
the example expectations in tests/test_cases.py. The dataclasses below define the
required OUTPUT shape (see ASSIGNMENT.md "Output"). You may add helpers, modules,
or rewrite internals freely, but keep ``evaluate_offer``'s signature and the
serialized shape of ``Result`` (so the runner and tests work).
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
from itertools import combinations
from math import gcd
from typing import Callable, Iterable

from feasibility.models import (
    Client,
    CreditorRules,
    LedgerEntry,
    Offer,
    default_first_payment_date,
    monthly_payment_dates,
)

logger = logging.getLogger(__name__)


@dataclass
class ScheduleRow:
    date: date
    creditor_payment_cents: int
    program_fee_cents: int
    bank_fee_cents: int
    balance_cents: int


@dataclass
class FundsOption:
    amount_cents: int
    within_guardrail: bool
    reason: str
    # lump-sum only:
    date: date | None = None
    # monthly-increment only:
    num_drafts: int | None = None


@dataclass
class AdditionalFunds:
    lump_sum: FundsOption
    monthly_increment: FundsOption


@dataclass
class Result:
    feasible: bool
    # One of "even", "staircase", or "balloon" — the shape your solution produced
    # (driven by the creditor flags). None when infeasible.
    pay_shape_used: str | None = None
    schedule: list[ScheduleRow] | None = None
    additional_funds: AdditionalFunds | None = None

    def to_dict(self) -> dict:
        out: dict = {"feasible": self.feasible, "pay_shape_used": self.pay_shape_used}
        out["schedule"] = (
            [
                {
                    "date": r.date.isoformat(),
                    "creditor_payment_cents": r.creditor_payment_cents,
                    "program_fee_cents": r.program_fee_cents,
                    "bank_fee_cents": r.bank_fee_cents,
                    "balance_cents": r.balance_cents,
                }
                for r in self.schedule
            ]
            if self.schedule is not None
            else None
        )
        if self.additional_funds is None:
            out["additional_funds"] = None
        else:
            def opt(o: FundsOption) -> dict:
                d = {
                    "amount_cents": o.amount_cents,
                    "within_guardrail": o.within_guardrail,
                    "reason": o.reason,
                }
                if o.date is not None:
                    d["date"] = o.date.isoformat()
                if o.num_drafts is not None:
                    d["num_drafts"] = o.num_drafts
                return d

            out["additional_funds"] = {
                "lump_sum": opt(self.additional_funds.lump_sum),
                "monthly_increment": opt(self.additional_funds.monthly_increment),
            }
        return out


@dataclass(frozen=True)
class _PaymentPlan:
    shape: str
    dates: tuple[date, ...]
    payments: tuple[int, ...]

    def __post_init__(self) -> None:
        if self.shape not in {"even", "staircase", "balloon"}:
            raise ValueError(f"unknown payment shape: {self.shape}")
        if len(self.dates) != len(self.payments):
            raise ValueError("payment plan dates and payments must have the same length")


@dataclass(frozen=True)
class _SolvedSchedule:
    plan: _PaymentPlan
    rows: tuple[ScheduleRow, ...]
    fee_by_cadence: tuple[int, ...]
    creditor_by_cadence: tuple[int, ...]

    def score(self) -> tuple[tuple[int, ...], tuple[int, ...], int]:
        # Highest fee earliest wins. Ties prefer lower creditor payments earlier,
        # which preserves cash for fees and matches the stated economic objective.
        return (
            self.fee_by_cadence,
            tuple(-amount for amount in self.creditor_by_cadence),
            len(self.plan.payments),
        )


def evaluate_offer(client: Client, offer: Offer, rules: CreditorRules) -> Result:
    """Evaluate a single offer. See ASSIGNMENT.md for the full specification.

    Return a Result with feasible=True and a schedule when the offer fits, or
    feasible=False with additional_funds (minimum lump sum AND minimum monthly
    increment) when it does not.
    """
    solved = _solve(client, offer, rules)
    if solved is not None:
        return Result(
            feasible=True,
            pay_shape_used=solved.plan.shape,
            schedule=list(solved.rows),
            additional_funds=None,
        )

    additional_funds = _minimum_additional_funds(client, offer, rules)
    return Result(
        feasible=False,
        pay_shape_used=None,
        schedule=None,
        additional_funds=additional_funds,
    )


# ---------------------------------------------------------------------------
# Money and schedule primitives
# ---------------------------------------------------------------------------


def _round_half_up(value: Decimal | float | int) -> int:
    return int(Decimal(str(value)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _offer_total_cents(offer: Offer) -> int:
    return _round_half_up(Decimal(str(offer.settlement_pct)) * Decimal(offer.creditor_balance_cents))


def _program_fee_cents(offer: Offer, rules: CreditorRules) -> int:
    return _round_half_up(Decimal(str(rules.program_fee_pct)) * Decimal(offer.original_balance_cents))


def _first_payment_date(client: Client, offer: Offer) -> date:
    return offer.first_payment_date or default_first_payment_date(client)


def _cadence_until(start: date, horizon: date) -> tuple[date, ...]:
    if start > horizon:
        return ()
    month_count = (horizon.year - start.year) * 12 + (horizon.month - start.month) + 2
    return tuple(d for d in monthly_payment_dates(start, month_count) if d <= horizon)


def _floor_for_position(position_1based: int, rules: CreditorRules) -> int:
    base = rules.min_payment_cents
    token_floor = base if position_1based <= rules.max_token_pays else base + 1
    tier_floor = max(
        (tier_min for starts_at, tier_min in rules.min_payment_tiers if starts_at <= position_1based),
        default=base,
    )
    return max(token_floor, tier_floor)


def _future_draft_dates(client: Client) -> tuple[date, ...]:
    return tuple(
        sorted(
            entry.date
            for entry in client.ledger
            if entry.type == "credit"
            and client.as_of_date < entry.date <= client.last_draft_date
        )
    )


# ---------------------------------------------------------------------------
# Candidate payment-plan generation
# ---------------------------------------------------------------------------


def _candidate_plans(client: Client, offer: Offer, rules: CreditorRules) -> Iterable[_PaymentPlan]:
    total = _offer_total_cents(offer)
    max_payments = min(rules.max_terms, rules.max_payments)
    first_payment = _first_payment_date(client, offer)

    seen: set[tuple[str, tuple[int, ...]]] = set()
    for payment_count in range(1, max_payments + 1):
        if sum(_floor_for_position(i, rules) for i in range(1, payment_count + 1)) > total:
            continue

        payment_dates = tuple(monthly_payment_dates(first_payment, payment_count))
        if not payment_dates or payment_dates[-1] > client.last_draft_date:
            continue

        if rules.even_pays:
            plan_payments = [_even_payments(total, payment_count)]
            shape = "even"
        elif rules.is_ballooning_allowed:
            plan_payments = [_balloon_payments(total, payment_count, rules)]
            shape = "balloon"
        else:
            plan_payments = _staircase_payments(total, payment_count, rules)
            shape = "staircase"

        for payments in plan_payments:
            if payments is None:
                continue
            payment_tuple = tuple(payments)
            key = (shape, payment_tuple)
            if key in seen:
                continue
            if _valid_payments(payment_tuple, total, rules, shape):
                seen.add(key)
                yield _PaymentPlan(shape=shape, dates=payment_dates, payments=payment_tuple)


def _even_payments(total: int, payment_count: int) -> tuple[int, ...]:
    base, remainder = divmod(total, payment_count)
    return tuple([base] * (payment_count - remainder) + [base + 1] * remainder)


def _balloon_payments(
    total: int,
    payment_count: int,
    rules: CreditorRules,
) -> tuple[int, ...] | None:
    if payment_count == 1:
        return (total,)
    early = [_floor_for_position(i, rules) for i in range(1, payment_count)]
    final = total - sum(early)
    return tuple(early + [final])


def _staircase_payments(total: int, payment_count: int, rules: CreditorRules) -> list[tuple[int, ...]]:
    out: list[tuple[int, ...]] = []
    max_segments = max(1, min(rules.max_segments, payment_count))

    for segment_count in range(1, max_segments + 1):
        for lengths in _segment_lengths(payment_count, segment_count):
            lowers = _segment_lowers(lengths, rules)
            if sum(length * lower for length, lower in zip(lengths, lowers)) > total:
                continue
            levels = _solve_segment_levels(lengths, lowers, total)
            if levels is None:
                continue
            payments = tuple(
                amount
                for amount, length in zip(levels, lengths)
                for _ in range(length)
            )
            out.append(payments)

    return out


def _segment_lengths(payment_count: int, segment_count: int) -> Iterable[tuple[int, ...]]:
    if segment_count > payment_count:
        return
    if segment_count == 1:
        yield (payment_count,)
        return

    for cuts in combinations(range(1, payment_count), segment_count - 1):
        previous = 0
        lengths: list[int] = []
        for cut in cuts + (payment_count,):
            lengths.append(cut - previous)
            previous = cut
        yield tuple(lengths)


def _segment_lowers(lengths: tuple[int, ...], rules: CreditorRules) -> tuple[int, ...]:
    lowers: list[int] = []
    position = 1
    previous = 0
    for length in lengths:
        segment_floor = max(_floor_for_position(i, rules) for i in range(position, position + length))
        previous = max(previous, segment_floor)
        lowers.append(previous)
        position += length
    return tuple(lowers)


def _solve_segment_levels(
    lengths: tuple[int, ...],
    lowers: tuple[int, ...],
    total: int,
) -> tuple[int, ...] | None:
    """Find lexicographically-smallest non-decreasing segment levels.

    This is the take-home-sized version of an integer optimizer: segment lengths
    are tiny, so a recursive weighted-sum solve is more readable than a full LP
    dependency while still making the constraints explicit.
    """

    segment_count = len(lengths)

    @lru_cache(maxsize=None)
    def min_suffix_sum(start: int, previous: int) -> int:
        amount = previous
        total_min = 0
        for idx in range(start, segment_count):
            amount = max(amount, lowers[idx])
            total_min += lengths[idx] * amount
        return total_min

    @lru_cache(maxsize=None)
    def suffix_gcd(start: int) -> int:
        value = 0
        for length in lengths[start:]:
            value = gcd(value, length)
        return value

    @lru_cache(maxsize=None)
    def solve_from(index: int, previous: int, remaining: int) -> tuple[int, ...] | None:
        lower = max(previous, lowers[index])
        length = lengths[index]

        if index == segment_count - 1:
            if remaining % length != 0:
                return None
            amount = remaining // length
            return (amount,) if amount >= lower else None

        suffix_weight_gcd = suffix_gcd(index + 1)
        max_amount = remaining // length
        amount = _first_congruent_amount(lower, length, remaining, suffix_weight_gcd)
        if amount is None:
            return None
        step = _congruence_step(length, suffix_weight_gcd)

        while amount <= max_amount:
            suffix_remaining = remaining - (length * amount)
            if suffix_remaining < min_suffix_sum(index + 1, amount):
                break
            suffix = solve_from(index + 1, amount, suffix_remaining)
            if suffix is not None:
                return (amount,) + suffix
            amount += step

        return None

    return solve_from(0, 0, total)


def _first_congruent_amount(
    lower: int,
    length: int,
    remaining: int,
    suffix_weight_gcd: int,
) -> int | None:
    if suffix_weight_gcd <= 1:
        return lower

    common = gcd(length, suffix_weight_gcd)
    if remaining % common != 0:
        return None

    reduced_length = length // common
    reduced_remaining = remaining // common
    reduced_modulus = suffix_weight_gcd // common
    if reduced_modulus == 1:
        return lower

    residue = (reduced_remaining * pow(reduced_length, -1, reduced_modulus)) % reduced_modulus
    if lower <= residue:
        return residue

    steps = (lower - residue + reduced_modulus - 1) // reduced_modulus
    return residue + (steps * reduced_modulus)


def _congruence_step(length: int, suffix_weight_gcd: int) -> int:
    if suffix_weight_gcd == 0:
        return 1
    return max(1, suffix_weight_gcd // gcd(length, suffix_weight_gcd))


def _valid_payments(
    payments: tuple[int, ...],
    total: int,
    rules: CreditorRules,
    shape: str,
) -> bool:
    if not payments:
        return False
    if sum(payments) != total:
        return False
    if any(payment <= 0 for payment in payments):
        return False
    if any(right < left for left, right in zip(payments, payments[1:])):
        return False
    if sum(1 for payment in payments if payment == rules.min_payment_cents) > rules.max_token_pays:
        return False
    for index, payment in enumerate(payments, start=1):
        if payment < _floor_for_position(index, rules):
            return False
    if shape == "staircase" and len(set(payments)) > rules.max_segments:
        return False
    return True


# ---------------------------------------------------------------------------
# Cashflow simulation and objective scoring
# ---------------------------------------------------------------------------


def _solve(
    client: Client,
    offer: Offer,
    rules: CreditorRules,
    extra_credits: dict[date, int] | None = None,
) -> _SolvedSchedule | None:
    best: _SolvedSchedule | None = None
    evaluated = 0
    feasible = 0
    for plan in _candidate_plans(client, offer, rules):
        evaluated += 1
        solved = _simulate_plan(client, offer, rules, plan, extra_credits or {})
        if solved is None:
            continue
        feasible += 1
        if best is None or solved.score() > best.score():
            best = solved
    logger.debug("evaluated %s candidate plans; %s were feasible", evaluated, feasible)
    return best


def _simulate_plan(
    client: Client,
    offer: Offer,
    rules: CreditorRules,
    plan: _PaymentPlan,
    extra_credits: dict[date, int],
) -> _SolvedSchedule | None:
    horizon = client.last_draft_date
    first_payment = _first_payment_date(client, offer)
    cadence_dates = _cadence_until(first_payment, horizon)
    cadence_set = set(cadence_dates)
    payment_by_date = dict(zip(plan.dates, plan.payments))

    balance = client.current_balance_cents
    ledger = _future_ledger_by_date(client, extra_credits)
    for extra_date, amount in extra_credits.items():
        if extra_date <= client.as_of_date:
            balance += amount

    remaining_program_fee = _program_fee_cents(offer, rules)
    rows: list[ScheduleRow] = []
    fee_by_cadence: list[int] = []
    creditor_by_cadence: list[int] = []

    all_dates = sorted(set(ledger) | cadence_set)
    mandatory_by_date = {
        current_date: (
            ledger[current_date][1]
            + payment_by_date.get(current_date, 0)
            + (rules.bank_fee_cents if payment_by_date.get(current_date, 0) else 0)
        )
        for current_date in all_dates
    }
    reserve_after_date = _future_mandatory_reserve_after(all_dates, ledger, mandatory_by_date)

    for current_date in all_dates:
        credits, fixed_debits = ledger[current_date]
        balance += credits

        creditor_payment = payment_by_date.get(current_date, 0)
        bank_fee = rules.bank_fee_cents if creditor_payment else 0
        mandatory_debits = fixed_debits + creditor_payment + bank_fee
        if balance < mandatory_debits:
            return None

        balance -= mandatory_debits
        program_fee = 0
        if current_date in cadence_set and remaining_program_fee > 0:
            reserve = reserve_after_date[current_date]
            available_for_fee = max(0, balance - reserve)
            program_fee = min(remaining_program_fee, available_for_fee)
            remaining_program_fee -= program_fee
            balance -= program_fee

        if balance < 0:
            return None

        if current_date in cadence_set:
            fee_by_cadence.append(program_fee)
            creditor_by_cadence.append(creditor_payment)

        if creditor_payment or program_fee or bank_fee:
            rows.append(
                ScheduleRow(
                    date=current_date,
                    creditor_payment_cents=creditor_payment,
                    program_fee_cents=program_fee,
                    bank_fee_cents=bank_fee,
                    balance_cents=balance,
                )
            )

    if remaining_program_fee != 0:
        return None

    return _SolvedSchedule(
        plan=plan,
        rows=tuple(rows),
        fee_by_cadence=tuple(fee_by_cadence),
        creditor_by_cadence=tuple(creditor_by_cadence),
    )


def _future_mandatory_reserve_after(
    dates: list[date],
    ledger: dict[date, list[int]],
    mandatory_by_date: dict[date, int],
) -> dict[date, int]:
    """Return the minimum balance needed after each date for future hard debits."""
    reserve_before_next = 0
    reserve_after: dict[date, int] = {}

    for current_date in reversed(dates):
        reserve_after[current_date] = reserve_before_next
        credits = ledger[current_date][0]
        mandatory = mandatory_by_date[current_date]
        reserve_before_next = max(0, mandatory + reserve_before_next - credits)

    return reserve_after


def _future_ledger_by_date(
    client: Client,
    extra_credits: dict[date, int],
) -> dict[date, list[int]]:
    ledger: dict[date, list[int]] = defaultdict(lambda: [0, 0])

    for entry in client.ledger:
        if client.as_of_date < entry.date <= client.last_draft_date:
            _add_ledger_entry(ledger, entry)

    for extra_date, amount in extra_credits.items():
        if client.as_of_date < extra_date <= client.last_draft_date and amount:
            ledger[extra_date][0] += amount

    return ledger


def _add_ledger_entry(ledger: dict[date, list[int]], entry: LedgerEntry) -> None:
    if entry.type == "credit":
        ledger[entry.date][0] += entry.amount_cents
    else:
        ledger[entry.date][1] += entry.amount_cents


# ---------------------------------------------------------------------------
# Minimum additional funding
# ---------------------------------------------------------------------------


def _minimum_additional_funds(client: Client, offer: Offer, rules: CreditorRules) -> AdditionalFunds:
    lump_date = client.as_of_date
    lump_amount = _minimum_lump_sum(client, offer, rules, lump_date)
    monthly_amount = _minimum_monthly_increment(client, offer, rules)

    offer_total = _offer_total_cents(offer)
    lump_limit = _round_half_up(Decimal("0.65") * Decimal(offer_total))
    monthly_limit = max(
        10000,
        _round_half_up(Decimal("0.40") * Decimal(client.draft_amount_cents)),
    )

    lump_option = _funds_option(
        amount=lump_amount,
        limit=lump_limit,
        label="lump sum",
        date_value=lump_date,
    )
    monthly_option = _funds_option(
        amount=monthly_amount,
        limit=monthly_limit,
        label="monthly increment",
        num_drafts=len(_future_draft_dates(client)),
    )
    return AdditionalFunds(lump_sum=lump_option, monthly_increment=monthly_option)


def _minimum_lump_sum(
    client: Client,
    offer: Offer,
    rules: CreditorRules,
    lump_date: date,
) -> int | None:
    return _binary_search_minimum(
        lambda amount: _solve(client, offer, rules, {lump_date: amount}) is not None
    )


def _minimum_monthly_increment(
    client: Client,
    offer: Offer,
    rules: CreditorRules,
) -> int | None:
    draft_dates = _future_draft_dates(client)
    if not draft_dates:
        return None

    def feasible(amount: int) -> bool:
        extra_credits: dict[date, int] = defaultdict(int)
        for draft_date in draft_dates:
            extra_credits[draft_date] += amount
        return _solve(client, offer, rules, dict(extra_credits)) is not None

    return _binary_search_minimum(feasible)


def _binary_search_minimum(predicate: Callable[[int], bool]) -> int | None:
    """Find the smallest non-negative cent value accepted by ``predicate``.

    The search first expands exponentially to find an upper bound, then performs
    a normal binary search. ``None`` means no value up to the safety cap made the
    schedule feasible.
    """
    if predicate(0):
        return 0

    high = 1
    while not predicate(high):
        high *= 2
        if high > 10**12:
            return None

    low = 0
    while low + 1 < high:
        midpoint = (low + high) // 2
        if predicate(midpoint):
            high = midpoint
        else:
            low = midpoint
    return high


def _funds_option(
    amount: int | None,
    limit: int,
    label: str,
    date_value: date | None = None,
    num_drafts: int | None = None,
) -> FundsOption:
    if amount is None:
        return FundsOption(
            amount_cents=0,
            within_guardrail=False,
            reason=f"no finite {label} makes the creditor schedule valid",
            date=date_value,
            num_drafts=num_drafts,
        )

    within_guardrail = amount <= limit
    reason = "" if within_guardrail else f"{label} exceeds guardrail of {limit} cents"
    return FundsOption(
        amount_cents=amount,
        within_guardrail=within_guardrail,
        reason=reason,
        date=date_value,
        num_drafts=num_drafts,
    )
