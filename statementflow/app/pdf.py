# SPDX-License-Identifier: MIT
"""PDF statements: for products a bank offers no CSV export for (often credit cards).

``parse_pdf_statement`` extracts the text with pypdf and hands the lines to the
profile's layout parser, which returns the same ``StatementRow`` values the CSV
path does. A layout parser is strict: it checks its rows against the
statement's own totals and refuses the file if they disagree, so a layout
change shows up as an error rather than as wrong numbers.
"""

from __future__ import annotations

import datetime as dt
import io
import re
from collections import Counter

from .money import to_pence
from .parse import StatementRow
from .profiles import PdfProfile
from .strategies import payee_for
from .text import normalise

_MONTHS = {m: i for i, m in enumerate(
    ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"), 1)}


_SPACES = re.compile(r"\s+")


def pdf_lines(raw: bytes) -> list[str]:
    """The text of every page, line by line, with runs of spaces collapsed.

    Uses pypdf's layout mode, which groups text into lines by position on the
    page. The default mode does not do this reliably: depending on the pypdf
    version and how the PDF places its text, it can put every word on its own
    line."""
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(raw))
        pages = [page.extract_text(extraction_mode="layout") or "" for page in reader.pages]
    except Exception as exc:  # pypdf raises several unrelated types on bad input
        raise ValueError(f"not a readable PDF ({exc})") from None
    lines = (_SPACES.sub(" ", line).strip() for page in pages for line in page.splitlines())
    return [line for line in lines if line]


def parse_pdf_statement(raw: bytes, profile: PdfProfile) -> list[StatementRow]:
    return LAYOUTS[profile.pdf_layout](pdf_lines(raw), profile)


# --- NatWest credit card -----------------------------------------------------
#
#   1 March - 31 March 2027                            <- the statement period
#   BALANCE FROM PREVIOUS STATEMENT £400.00            <- owed (no "-")
#   10 MAR 10 MAR 00000001 FASTER PAYMENT RECEIVED - THANK YOU 400.00 -
#   20 MAR 20 MAR DIRECT DEBIT PAYMENT 50.00 -         <- no reference
#   Sub-Total 450.00 -
#   ... Card ending in 0000                            <- card spending follows
#   02 MAR 03 MAR 00000002 SHOP NAME TOWN GBR 10.00 -  <- a refund
#   04 MAR 05 MAR 00000003 CAFE NAME TOWN 3.50         <- a purchase
#   NEW BALANCE £56.50 -                               <- "-" = in credit
#
# Amounts are from the card's side: a trailing "-" is money paid in (a payment
# or refund), none is spending. Rows are dated by their transaction date; the
# year comes from the statement period.

_PERIOD = re.compile(r"(\d{1,2})\s+([A-Za-z]+)\s*-\s*(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})")
_ROW = re.compile(
    r"^(\d{2})\s?([A-Z]{3})\s+(\d{2})\s?([A-Z]{3})\s+(?:(\d{8})\s+)?(.*?)\s*([\d,]+\.\d{2})(\s*-)?$")
_BALANCE = re.compile(r"^(BALANCE FROM PREVIOUS STATEMENT|NEW BALANCE)\s+\D?([\d,]+\.\d{2})(\s*-)?$")

#: Row types the NatWest card layout assigns.
PAYMENT, CARD = "Payment", "Card"


def _natwest_credit_card(lines: list[str], profile: PdfProfile) -> list[StatementRow]:
    period = next((m for line in lines if (m := _PERIOD.search(line))), None)
    if period is None:
        raise ValueError("no statement period found -- is this a NatWest credit card statement?")
    end_month = dt.datetime.strptime(period.group(4)[:3].title(), "%b").month
    end_year = int(period.group(5))

    balances: dict[str, int] = {}
    rows: list[StatementRow] = []
    seen: Counter[str] = Counter()
    section = PAYMENT
    for line in lines:
        if "Card ending in" in line:
            section = CARD
            continue
        if (b := _BALANCE.match(line)) is not None:
            owed = to_pence(b.group(2))
            balances.setdefault(b.group(1), owed if b.group(3) else -owed)
            continue
        m = _ROW.match(line)
        if m is None:
            continue
        day, mon, _post_day, _post_mon, ref, desc, amount, credit = m.groups()
        month = _MONTHS.get(mon)
        if month is None:
            continue
        year = end_year - 1 if month > end_month else end_year
        date = dt.date(year, month, int(day))
        pence = to_pence(amount)
        signed = pence if credit else -pence
        norm = normalise(desc)
        if ref:
            source_id = f"{date.isoformat()}:{ref}"
        else:  # e.g. a direct debit payment: key it by what it is, numbered within the statement
            key = f"{date.isoformat()}:{norm}:{signed}"
            seen[key] += 1
            source_id = f"{key}:{seen[key]}"
        rows.append(StatementRow(
            date=date, amount_signed=signed, description_raw=desc, description_norm=norm,
            payee_norm=payee_for(profile, "", desc), time="", source_id=source_id,
            category_hint=None, balance_after=None, tx_type=section,
        ))

    if not rows:
        raise ValueError("no transactions found -- is this a NatWest credit card statement?")
    opening = balances.get("BALANCE FROM PREVIOUS STATEMENT")
    closing = balances.get("NEW BALANCE")
    if opening is None or closing is None:
        raise ValueError("statement balances not found -- is this a NatWest credit card statement?")
    total = sum(r.amount_signed for r in rows)
    if opening + total != closing:
        raise ValueError(
            f"the transactions read ({total / 100:+.2f}) don't take the balance from "
            f"{opening / 100:.2f} to {closing / 100:.2f}; the statement layout may have changed")
    return sorted(rows, key=lambda r: r.date)


LAYOUTS = {"natwest_credit_card": _natwest_credit_card}
