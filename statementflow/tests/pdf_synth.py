# SPDX-License-Identifier: MIT
"""Build tiny text-only PDFs for tests, so no real statement is ever committed.

``make_pdf(pages)`` takes a list of pages, each a list of text lines, and
returns PDF bytes with one line per row (Helvetica, top to bottom). pypdf reads
the lines back in order, as it does a real bank statement's text layer.
"""

from __future__ import annotations


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def make_pdf(pages: list[list[str]]) -> bytes:
    objects: list[bytes] = []

    def add(body: str | bytes) -> int:
        objects.append(body.encode("latin-1") if isinstance(body, str) else body)
        return len(objects)

    font = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    pages_id = len(objects) + 1 + 2 * len(pages)  # reserved: after every page + stream
    kids = []
    for lines in pages:
        ops = ["BT", "/F1 9 Tf", "11 TL", "40 800 Td"]
        for line in lines:
            ops.append(f"({_escape(line)}) Tj T*")
        ops.append("ET")
        stream = "\n".join(ops).encode("cp1252")
        content = add(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        kids.append(add(
            f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 595 842] "
            f"/Resources << /Font << /F1 {font} 0 R >> >> /Contents {content} 0 R >>"))
    add(f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}] /Count {len(kids)} >>")
    catalog = add(f"<< /Type /Catalog /Pages {pages_id} 0 R >>")

    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1, catalog, xref)
    return bytes(out)


def card_statement(*, period: str = "23 October - 22 November 2026",
                   previous: str = "£500.00", payments: list[str] | None = None,
                   spending: list[str] | None = None, new_balance: str = "£125.50") -> bytes:
    """A made-up NatWest credit card statement in that layout. Defaults: £500
    owed, a £500 payment, and £125.50 of spending (one refund) -> £125.50 owed."""
    payments = payments if payments is not None else [
        "13 NOV 13 NOV 00000001 FASTER PAYMENT RECEIVED - THANK YOU 500.00 -",
    ]
    spending = spending if spending is not None else [
        "30 OCT 31 OCT 00000002 COFFEE HUT LEEDS GBR 4.50",
        "31 OCT 02 NOV 00000003 BIG SHOP LONDON 141.00",
        "02 NOV 03 NOV 00000004 BIG SHOP LONDON 20.00 -",
    ]
    page1 = ["Cardholder ALICE EXAMPLE", "Summary 22 November 2026",
             f"Balance brought forward from previous statement {previous}"]
    page2 = [period, "Trans", "Date", "Post", "Date Description Amount",
             f"BALANCE FROM PREVIOUS STATEMENT {previous}", *payments, "Sub-Total 500.00 -",
             "Trans", "Date", "Post", "Date Description Amount",
             "ALICE EXAMPLE Card ending in 0000", *spending, "Sub-Total 125.50",
             f"NEW BALANCE {new_balance}"]
    return make_pdf([page1, page2])
