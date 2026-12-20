# SPDX-License-Identifier: MIT
"""The classification engine: transfer pairing + rule-based bucketing.

Implements the ordered pipeline (brief §4). Pairing is inherently cross-
transaction, so it runs as a first pass over all in-ecosystem transactions;
the remaining per-transaction steps then run in order:

  1. Paired with an own-account opposite leg (equal-and-opposite amount, dates
     within the window, different in-ecosystem accounts, neither a card
     payment) -> TRANSFER. Both legs
     collapse to one edge and each records the other's account as
     ``counter_account_id``.
  2. Else a debit to a known own destination -> TRANSFER (the opposite leg was
     never uploaded; ``counter_account_id`` is the configured account).
  3. Else a credit from external -> income rules -> an income bucket. A card
     credit (a refund from a merchant) may also take an outflow bucket: it is
     then netted against that spending category.
  4. Else a debit -> rules -> a bucket, or UNCATEGORISED when no rule matches
     (surfaced by the review UI; treated as OTHER for display in Phase 3).

Order matters: pairing must precede rules, or an internal transfer would be
misread as income/outflow and double-count. Dedup is a *separate* step upstream
(brief §6): two accounts with equal-and-opposite amounts are a transfer pair,
not duplicates.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from .models import Category
from .rules import RuleSet

DEFAULT_PAIRING_WINDOW_DAYS = 3


@dataclass(frozen=True, slots=True)
class EngineTxn:
    """The fields the engine needs about one stored transaction.

    ``posted_at`` is the full timestamp when the bank supplies a time; it
    disambiguates pairing when several same-day, same-amount candidates exist
    (real transfer legs share an exact timestamp). None when no time is known.
    """

    id: int
    account_id: str
    date: dt.date
    amount_signed: int
    description_norm: str
    posted_at: dt.datetime | None = None
    # The bank marks it a card payment: a purchase, never one leg of a transfer
    # between your own accounts, so it is never paired.
    is_card: bool = False


@dataclass(frozen=True, slots=True)
class Decision:
    """How one transaction was classified. ``category`` is a category *value*
    string: a structural one (income/transfer/other/uncategorised) or a
    configured outflow bucket id."""

    txn_id: int
    category: str
    counter_account_id: str | None = None


def _pair_transfers(
    txns: list[EngineTxn], window_days: int
) -> dict[int, str]:
    """Match equal-and-opposite legs across different accounts.

    Returns a map of txn id -> counter account id for the legs that paired.
    Card payments never pair: an equal-and-opposite amount a day or two away is
    a coincidence, not the other side of a transfer.

    Deterministic, best match first across ALL candidates: every eligible
    (debit, credit) pair is ranked by nearest timestamp, then nearest date, then
    oldest debit and lowest ids, and accepted unless either leg is already
    taken. Ranking globally (rather than letting each debit pick in date order)
    means a pair posted the same second always wins: a debit with no time can't
    take a credit that another account's same-second debit is the true leg of.
    """
    window_days = abs(window_days)
    credits_by_amount: dict[int, list[EngineTxn]] = {}
    for t in txns:
        if t.amount_signed > 0 and not t.is_card:
            credits_by_amount.setdefault(t.amount_signed, []).append(t)

    candidates = [
        (_pair_sort_key(debit, credit), debit, credit)
        for debit in txns
        if debit.amount_signed < 0 and not debit.is_card
        for credit in credits_by_amount.get(-debit.amount_signed, [])
        if credit.account_id != debit.account_id
        and abs((credit.date - debit.date).days) <= window_days
    ]
    candidates.sort(key=lambda c: c[0])

    paired: dict[int, str] = {}
    for _, debit, credit in candidates:
        if debit.id in paired or credit.id in paired:
            continue
        paired[debit.id] = credit.account_id
        paired[credit.id] = debit.account_id
    return paired


def _pair_sort_key(debit: EngineTxn, credit: EngineTxn) -> tuple:
    """Rank a candidate pair: nearest timestamp, then nearest date, then the
    oldest debit, then lowest ids. Timestamp delta is a large sentinel when either leg lacks a
    time, so timed matches are preferred but untimed ones still pair by date."""
    if debit.posted_at is not None and credit.posted_at is not None:
        time_delta = abs(int((credit.posted_at - debit.posted_at).total_seconds()))
    else:
        time_delta = 10**12  # unknown time -> defer to date/id ordering
    return (time_delta, abs((credit.date - debit.date).days), debit.date, debit.id, credit.id)


def classify(
    txns: list[EngineTxn],
    *,
    ruleset: RuleSet,
    outflow_buckets: set[str] | None = None,
    income_buckets: set[str] | None = None,
    pairing_window_days: int = DEFAULT_PAIRING_WINDOW_DAYS,
) -> list[Decision]:
    """Classify every transaction, returning one Decision each (input order).

    ``outflow_buckets`` / ``income_buckets`` are the direction-specific
    assignable sets (from config); a rule only fires when its bucket is valid for
    the transaction's direction. When omitted, any rule may fire (used by pure
    unit tests that don't wire config)."""
    paired = _pair_transfers(txns, pairing_window_days)

    decisions: list[Decision] = []
    for t in txns:
        # 1. Paired own-account transfer.
        if t.id in paired:
            decisions.append(
                Decision(t.id, Category.TRANSFER.value, counter_account_id=paired[t.id])
            )
            continue

        if t.amount_signed < 0:
            # 2. Debit to a known own destination -> transfer (unpaired leg).
            dest = ruleset.known_destination_for(t.description_norm)
            if dest is not None:
                decisions.append(
                    Decision(t.id, Category.TRANSFER.value, counter_account_id=dest)
                )
                continue
            # 4. Debit -> outflow rules -> bucket, or UNCATEGORISED (needs review).
            bucket = ruleset.bucket_for(t.description_norm, outflow_buckets)
            decisions.append(Decision(t.id, bucket or Category.UNCATEGORISED.value))
        elif t.amount_signed > 0:
            # 3. Credit -> income rules -> income bucket, or UNCATEGORISED
            # (needs review, shown as generic income in the Sankey). A card
            # credit is a refund, so outflow rules may file it too.
            allowed = income_buckets
            if t.is_card and income_buckets is not None and outflow_buckets is not None:
                allowed = income_buckets | outflow_buckets
            bucket = ruleset.bucket_for(t.description_norm, allowed)
            decisions.append(Decision(t.id, bucket or Category.UNCATEGORISED.value))
        else:
            # Zero-value rows: needs review rather than fabricating a category.
            decisions.append(Decision(t.id, Category.UNCATEGORISED.value))

    return decisions
