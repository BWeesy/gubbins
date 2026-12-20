# SPDX-License-Identifier: MIT
"""PDF statements: the NatWest credit card layout. SYNTHETIC statements only,
built by tests/pdf_synth.py -- never a real one."""

from __future__ import annotations

import datetime as dt

import pytest

from app.classify import classify_stored
from app.db import connect, init_db
from app.ingest import ingest_statement
from app.pdf import LAYOUTS, parse_pdf_statement
from app.profiles import PDF_LAYOUTS, PROFILES_DIR, load_profile
from app.rules import RuleSet

from pdf_synth import card_statement  # tests/ is on sys.path (rootdir-relative imports)

PROFILE = load_profile("natwest-credit-card", PROFILES_DIR)


def test_layout_registry_matches_profiles():
    assert set(LAYOUTS) == set(PDF_LAYOUTS)


def test_reads_rows_with_the_cards_signs():
    """A plain amount is spending (money out of the card account); a trailing
    '-' is a payment or refund (money in)."""
    rows = parse_pdf_statement(card_statement(), PROFILE)
    got = [(r.date, r.amount_signed, r.tx_type, r.description_norm) for r in rows]
    assert got == [
        (dt.date(2026, 10, 30), -450, "Card", "COFFEE HUT LEEDS GBR"),
        (dt.date(2026, 10, 31), -14100, "Card", "BIG SHOP LONDON"),
        (dt.date(2026, 11, 2), 2000, "Card", "BIG SHOP LONDON"),
        (dt.date(2026, 11, 13), 50000, "Payment", "FASTER PAYMENT RECEIVED - THANK YOU"),
    ]
    assert len({r.source_id for r in rows}) == len(rows)


def test_a_statement_over_new_year_dates_december_in_the_previous_year():
    pdf = card_statement(
        period="23 December - 22 January 2027",
        payments=["10 JAN 10 JAN 00000001 FASTER PAYMENT RECEIVED - THANK YOU 500.00 -"],
        spending=["28 DEC 29 DEC 00000002 BIG SHOP LONDON 125.50"])
    assert [r.date for r in parse_pdf_statement(pdf, PROFILE)] == [
        dt.date(2026, 12, 28), dt.date(2027, 1, 10)]


def test_rows_without_a_reference_get_a_stable_id():
    payments = ["16 NOV 16 NOV DIRECT DEBIT PAYMENT 250.00 -"] * 2
    pdf = card_statement(payments=payments, spending=["01 NOV 02 NOV 00000009 BIG SHOP 125.50"],
                         previous="£500.00", new_balance="£125.50")
    first = parse_pdf_statement(pdf, PROFILE)
    again = parse_pdf_statement(pdf, PROFILE)
    ids = [r.source_id for r in first]
    assert len(set(ids)) == 3 and ids == [r.source_id for r in again]


def test_a_credit_balance_is_positive_and_must_add_up():
    """Overpaying leaves the card in credit: NEW BALANCE £x - . The rows must take
    the balance from -£500 (owed) to +£374.50 (in credit)."""
    pdf = card_statement(
        payments=["13 NOV 13 NOV 00000001 FASTER PAYMENT RECEIVED - THANK YOU 500.00 -",
                  "16 NOV 16 NOV DIRECT DEBIT PAYMENT 500.00 -"],
        new_balance="£374.50 -")
    assert sum(r.amount_signed for r in parse_pdf_statement(pdf, PROFILE)) == 87450


def test_rows_that_do_not_add_up_are_refused():
    with pytest.raises(ValueError, match="don't take the balance"):
        parse_pdf_statement(card_statement(new_balance="£999.99"), PROFILE)


@pytest.mark.parametrize("raw, needle", [
    (b"not a pdf at all", "not a readable PDF"),
    (card_statement(period="no period here"), "no statement period"),
    (card_statement(payments=[], spending=[]), "no transactions"),
])
def test_other_files_are_refused_with_a_reason(raw, needle):
    with pytest.raises(ValueError, match=needle):
        parse_pdf_statement(raw, PROFILE)


def test_upload_is_idempotent_and_payments_pair_with_the_current_account(tmp_path):
    conn = connect(tmp_path / "sf.db")
    init_db(conn)
    pdf = card_statement()
    first = ingest_statement(conn, profile=PROFILE, account_id="card", owner="alice",
                             uploaded_by="alice", raw=pdf, source_suffix=".pdf")
    again = ingest_statement(conn, profile=PROFILE, account_id="card", owner="alice",
                             uploaded_by="alice", raw=pdf, source_suffix=".pdf")
    assert (first.inserted, again.inserted) == (4, 0)
    assert conn.execute("SELECT SUM(is_card) FROM transactions").fetchone()[0] == 3
    # The current account's repayment, and an unrelated £20 credit there the same
    # day as the card refund: only the repayment pairs.
    conn.execute("INSERT INTO transactions(import_id, account_id, owner, date, seq, amount_signed, "
                 "description_raw, description_norm, payee_norm, dedup_hash, category) VALUES "
                 "(1,'current','alice','2026-11-13',0,-50000,'d','TO CARD','d','x1','uncategorised'),"
                 "(1,'current','alice','2026-11-02',0,-2000,'d','TO FRIEND','d','x2','uncategorised')")
    classify_stored(conn, ruleset=RuleSet(rules=(), known_destinations=()))
    pairs = dict(conn.execute(
        "SELECT description_norm, counter_account_id FROM transactions WHERE category = 'transfer'"
    ).fetchall())
    assert pairs == {"TO CARD": "card", "FASTER PAYMENT RECEIVED - THANK YOU": "current"}


def test_a_card_refund_is_filed_by_the_purchases_rule(tmp_path):
    from app.rules import Rule

    conn = connect(tmp_path / "sf.db")
    init_db(conn)
    ingest_statement(conn, profile=PROFILE, account_id="card", owner="alice",
                     uploaded_by="alice", raw=card_statement(), source_suffix=".pdf")
    classify_stored(conn, ruleset=RuleSet(rules=(Rule("BIG SHOP", "shopping"),),
                                          known_destinations=()),
                    outflow_buckets={"shopping", "other"}, income_buckets={"income"})
    got = sorted(conn.execute(
        "SELECT amount_signed, category FROM transactions WHERE description_norm = 'BIG SHOP LONDON'"
    ).fetchall(), key=lambda r: r[0])
    assert [tuple(r) for r in got] == [(-14100, "shopping"), (2000, "shopping")]
