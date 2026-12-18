# SPDX-License-Identifier: MIT
"""FastAPI application entry point.

Security model (brief Â§6, Â§10): there are no passwords. The app binds
``127.0.0.1`` only, and ``tailscale serve`` terminates TLS and injects the
caller's identity as the ``Tailscale-User-Login`` header. That header is trusted
**only** because ``tailscale serve`` is the sole ingress -- nothing else can
reach the localhost port to spoof it. Never bind a non-loopback interface, or
the trust assumption breaks.

The uploader's identity is recorded for audit only; transaction ownership is
derived from the account's configured owners, never the uploader (brief Â§2.4).

Run it (bind loopback only):

    uv run --locked python -m uvicorn app.main:app --host 127.0.0.1 --port 8770

Routes so far: upload a statement, run classification, and the review queue
(list + assign). The Sankey / flows endpoint arrives in Phase 3.
"""

from __future__ import annotations

import datetime as dt
import os
import re
from dataclasses import dataclass
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, Response, UploadFile
from pydantic import BaseModel

from . import __version__
from . import accounts as accounts_mod
from .analysis import export_transactions, payee_summary, preview_rules, rule_stats
from .categories import CategoryError
from .categories import add as add_category
from .categories import listing as category_listing
from .categories import relabel as relabel_category
from .categories import remove as remove_category
from .classify import classify_stored
from .config import Config, config_dir, load_config
from .db import (
    connect, count_matching, init_db, review_queue, set_reviewed_category,
    unreview_matching,
)
from .flows import data_date_range, flows_for_range, transactions_for
from .ingest import ingest_statement
from .money import format_pence
from .profiles import load_profile
from .static_files import FreshStaticFiles, fresh_file_response
from .text import normalise_match
from .rules import (
    RuleSet, forget_learned, learned_rules, load_ruleset, merge_learned, remember_payee,
    update_learned, validated, write_learned_rules,
)

_STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

app = FastAPI(title="StatementFlow", version=__version__)
app.mount("/static", FreshStaticFiles(directory=_STATIC_DIR), name="static")


# --- settings & dependencies --------------------------------------------

#: Reject uploads larger than this. Bank CSVs are tiny; this only stops an
#: accidental or malicious huge body from being read wholesale into memory.
MAX_UPLOAD_BYTES = 10 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class Settings:
    db_path: Path
    config_dir: Path
    # Defence in depth: when True, data endpoints require the Tailscale identity
    # header, which only `tailscale serve` can inject (a browser on localhost or
    # a direct curl cannot). Off for local dev / tests; on in production.
    require_identity: bool = False
    # Where uploaded statements are retained so an import can be re-run after a
    # profile fix (brief Â§10). Defaults alongside the DB.
    raw_dir: Path | None = None


def get_settings() -> Settings:
    """Resolve runtime settings from the environment. Overridden in tests."""
    db_path = Path(os.environ.get("STATEMENTFLOW_DB", "./data/statementflow.db"))
    require = os.environ.get("STATEMENTFLOW_REQUIRE_IDENTITY", "1") not in ("0", "", "false")
    raw_dir = Path(os.environ.get("STATEMENTFLOW_RAW_DIR", db_path.parent / "raw"))
    return Settings(
        db_path=db_path, config_dir=config_dir(), require_identity=require,
        raw_dir=raw_dir,
    )


def get_conn(settings: Settings = Depends(get_settings)):
    conn = connect(settings.db_path)
    init_db(conn)  # idempotent; makes first run self-provisioning
    try:
        yield conn
    finally:
        conn.close()


def get_config(settings: Settings = Depends(get_settings)) -> Config:
    return load_config(settings.config_dir)


def get_ruleset(
    settings: Settings = Depends(get_settings),
    config: Config = Depends(get_config),
) -> RuleSet:
    # Validate rule buckets against the configured categories (+ OTHER).
    return load_ruleset(settings.config_dir, valid_buckets=config.assignable_buckets())


def tailscale_user(
    tailscale_user_login: str | None = Header(default=None),
) -> str | None:
    """The caller's Tailscale identity, injected by ``tailscale serve``.

    Returns None when the header is absent (local dev hitting the port
    directly). Used for the *audit* trail on uploads -- not for ownership.
    """
    return tailscale_user_login


def require_identity(
    settings: Settings = Depends(get_settings),
    config: Config = Depends(get_config),
    user: str | None = Depends(tailscale_user),
) -> str | None:
    """Guard for data endpoints, in two steps.

    1. When ``require_identity`` is on, a missing identity header is a 403.
       Only ``tailscale serve`` injects it, so a direct hit on the loopback port
       is rejected. (Note this is *not* a CSRF defence: serve stamps the header
       on every request it proxies, including one a malicious site triggered
       cross-origin.)
    2. When any user configures an ``email``, the identity must match one of
       them -- so a tailnet that has other people or shared nodes on it still
       only serves the household. With no emails configured the tailnet remains
       the only boundary, as documented.

    Returns the configured user id when the caller is recognised (so the audit
    trail records a stable id rather than a raw login), else the raw identity.
    """
    if settings.require_identity and not user:
        raise HTTPException(
            status_code=403,
            detail="access is via tailscale serve only (missing identity header)",
        )
    if config.has_login_allowlist():
        known = config.user_for_login(user)
        if known is None:
            # Deliberately does not echo the identity or the allowlist back.
            raise HTTPException(
                status_code=403, detail="this account is not permitted to use this app"
            )
        return known.id
    return user


# --- routes -------------------------------------------------------------

@app.get("/healthz")
def healthz() -> dict[str, str]:
    """Liveness check: no auth, no side effects."""
    return {"status": "ok", "version": __version__}


@app.get("/")
def index(request: Request) -> Response:
    return fresh_file_response(_STATIC_DIR / "index.html", request.headers)


@app.post("/upload")
async def upload(
    account_id: str = Form(...),
    file: UploadFile | None = File(default=None),
    conn=Depends(get_conn),
    config: Config = Depends(get_config),
    ruleset: RuleSet = Depends(get_ruleset),
    settings: Settings = Depends(get_settings),
    uploader: str | None = Depends(require_identity),
) -> dict:
    """Ingest a statement for an account, then re-run classification.

    The account determines both the bank profile (how to parse) and the owner
    (never the uploader). Re-uploading an overlapping export is idempotent.
    """
    if file is None:
        raise HTTPException(status_code=422, detail="no file uploaded")
    account = config.accounts.get(account_id)
    if account is None:
        raise HTTPException(status_code=404, detail=f"unknown account {account_id!r}")
    try:
        profile = load_profile(account.bank)
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"no usable profile for {account.bank!r}: {exc}")
    # Read at most the cap + 1 byte, so an oversized body is rejected without
    # ever being fully loaded into memory.
    raw = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="statement file too large")
    try:
        result = ingest_statement(
            conn,
            profile=profile,
            account_id=account.id,
            owner=account.owner,
            uploaded_by=uploader or "local",
            raw=raw,
            raw_dir=settings.raw_dir,
            source_suffix=".pdf" if profile.format == "pdf" else ".csv",
        )
    except (ValueError, KeyError) as exc:
        # A wrong-bank file, a bad column, or a non-CSV upload -- surface it
        # rather than 500ing. Nothing was committed (ingest commits at the end).
        raise HTTPException(
            status_code=422,
            detail=f"could not read this as a {account.bank} statement: {exc}",
        )
    updated = classify_stored(
        conn, ruleset=ruleset, outflow_buckets=config.outflow_buckets(),
        income_buckets=config.income_buckets(),
    )
    return {
        "import_id": result.import_id,
        "parsed": result.parsed,
        "inserted": result.inserted,
        "duplicates": result.duplicates,
        "classified": updated,
        # Whether the upload was kept for re-import. The path itself is a server
        # detail and is deliberately not returned.
        "retained": result.retained_as is not None,
    }


@app.get("/range")
def get_range(
    conn=Depends(get_conn), _user: str | None = Depends(require_identity)
) -> dict:
    """The earliest/latest transaction dates present, for the date pickers."""
    return data_date_range(conn)


@app.get("/accounts")
def get_accounts(
    conn=Depends(get_conn),
    config: Config = Depends(get_config),
    _user: str | None = Depends(require_identity),
) -> dict:
    """Configured accounts (hand and app-added), with owners and usage: the
    upload page's picker and the Accounts page."""
    return {"accounts": accounts_mod.listing(conn, config)}


@app.get("/accounts/options")
def get_account_options(
    config: Config = Depends(get_config), _user: str | None = Depends(require_identity)
) -> dict:
    """What a new account can choose from: the bank profiles, and the users
    (from users.yaml) who can own it."""
    return {
        "banks": accounts_mod.banks(),
        "users": [{"id": u.id, "name": u.name} for u in config.users.values()],
    }


class NewAccount(BaseModel):
    label: str
    bank: str
    owners: list[str]
    id: str | None = None  # default: derived from the label
    opening_balance: int | None = None  # pence
    as_of: str | None = None  # YYYY-MM-DD


class AccountChange(BaseModel):
    label: str | None = None
    bank: str | None = None
    owners: list[str] | None = None
    opening_balance: int | None = None
    as_of: str | None = None


def _account_error(exc: accounts_mod.AccountError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=str(exc))


def _account_out(conn, settings: Settings, aid: str) -> dict:
    fresh = load_config(settings.config_dir)
    return next(a for a in accounts_mod.listing(conn, fresh) if a["id"] == aid)


@app.post("/accounts", status_code=201)
def post_account(
    new: NewAccount,
    conn=Depends(get_conn),
    config: Config = Depends(get_config),
    settings: Settings = Depends(get_settings),
    _user: str | None = Depends(require_identity),
) -> dict:
    """Add an account (to accounts.learned.yaml). Statements can be uploaded to
    it at once."""
    fields = new.model_dump()
    if not fields["id"]:
        fields["id"] = re.sub(r"[^a-z0-9]+", "-", new.label.lower()).strip("-")
    try:
        added = accounts_mod.add(settings.config_dir, config, fields)
    except accounts_mod.AccountError as exc:
        raise _account_error(exc)
    return _account_out(conn, settings, added.id)


@app.patch("/accounts/{aid}")
def patch_account(
    aid: str,
    change: AccountChange,
    conn=Depends(get_conn),
    config: Config = Depends(get_config),
    settings: Settings = Depends(get_settings),
    _user: str | None = Depends(require_identity),
) -> dict:
    """Change an app-added account. Only the fields sent change; send null to
    clear the opening balance or its date. The id never changes."""
    try:
        accounts_mod.update(settings.config_dir, config, aid,
                            change.model_dump(exclude_unset=True))
    except accounts_mod.AccountError as exc:
        raise _account_error(exc)
    return _account_out(conn, settings, aid)


@app.delete("/accounts/{aid}")
def delete_account(
    aid: str,
    conn=Depends(get_conn),
    config: Config = Depends(get_config),
    settings: Settings = Depends(get_settings),
    ruleset: RuleSet = Depends(get_ruleset),
    _user: str | None = Depends(require_identity),
) -> dict:
    """Remove an app-added account with no transactions and nothing pointing at it."""
    dests = [d.match for d in ruleset.known_destinations if d.account_id == aid]
    try:
        accounts_mod.remove(conn, settings.config_dir, config, aid, dests)
    except accounts_mod.AccountError as exc:
        raise _account_error(exc)
    return {"removed": aid}


def _parse_range(start: str, end: str) -> tuple[dt.date, dt.date]:
    try:
        start_date, end_date = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
    except ValueError:
        raise HTTPException(status_code=422, detail="start/end must be YYYY-MM-DD")
    if start_date > end_date:
        raise HTTPException(status_code=422, detail="start must be on or before end")
    return start_date, end_date


def _accounts_of_owner(config: Config, owner: str | None) -> set[str] | None:
    """Account ids belonging to ``owner`` (its derived owner value), or None for
    all accounts. Unknown owner -> empty set (an empty, valid result)."""
    if owner is None:
        return None
    return {aid for aid, acc in config.accounts.items() if acc.owner == owner}


@app.get("/flows")
def get_flows(
    start: str,
    end: str,
    transfers: str = "include",
    owner: str | None = None,
    split_unreviewed: bool = False,
    conn=Depends(get_conn),
    config: Config = Depends(get_config),
    _user: str | None = Depends(require_identity),
) -> dict:
    """Sankey nodes + weighted edges + summary for an inclusive ``start``..``end``
    range. ``transfers`` = include|exclude|only; ``owner`` restricts to that
    owner's accounts (for per-owner lanes); ``split_unreviewed`` keeps
    uncategorised rows as their own node."""
    start_date, end_date = _parse_range(start, end)
    if transfers not in ("include", "exclude", "only"):
        raise HTTPException(status_code=422, detail="transfers must be include|exclude|only")
    return flows_for_range(
        conn, config, start_date, end_date, transfers=transfers,
        account_ids=_accounts_of_owner(config, owner), split_unreviewed=split_unreviewed,
    )


@app.get("/transactions")
def get_transactions(
    start: str,
    end: str,
    category: str,
    owner: str | None = None,
    conn=Depends(get_conn),
    config: Config = Depends(get_config),
    _user: str | None = Depends(require_identity),
) -> dict:
    """The transactions behind a Sankey node (drill-down), for an inclusive
    ``start``..``end`` range, optionally restricted to an owner's accounts."""
    start_date, end_date = _parse_range(start, end)
    items = transactions_for(
        conn, config, start_date, end_date, category=category,
        account_ids=_accounts_of_owner(config, owner),
    )
    return {"category": category, "items": items}


@app.post("/classify")
def run_classify(
    conn=Depends(get_conn),
    ruleset: RuleSet = Depends(get_ruleset),
    config: Config = Depends(get_config),
    _user: str | None = Depends(require_identity),
) -> dict:
    return {
        "classified": classify_stored(
            conn, ruleset=ruleset, outflow_buckets=config.outflow_buckets(),
            income_buckets=config.income_buckets(),
        )
    }


@app.get("/review")
def get_review(
    conn=Depends(get_conn),
    config: Config = Depends(get_config),
    _user: str | None = Depends(require_identity),
) -> dict:
    """The queue of transactions still needing a human bucket (brief Â§8)."""
    items = []
    for row in review_queue(conn):
        account = config.accounts.get(row["account_id"])
        items.append(
            {
                "id": row["id"],
                "date": row["date"],
                "account": account.label if account else row["account_id"],
                "amount": format_pence(row["amount_signed"]),
                # Direction decides which bucket set applies: a credit gets income
                # buckets, a debit outflow buckets.
                "kind": "income" if row["amount_signed"] > 0 else "outflow",
                "description": row["description_raw"],
                # The token "remember" learns on by default; the UI shows it as an
                # editable suggestion so the user controls exactly what is learned.
                "payee": row["payee_norm"],
                "category_hint": row["category_hint"],
            }
        )
    labels = {cid: c.label for cid, c in config.categories.items()}
    return {
        "outflow_buckets": sorted(config.outflow_buckets()),
        "income_buckets": sorted(config.income_buckets()),
        # Display names for the bucket ids; structural ones get a title-case name.
        "bucket_labels": {
            b: labels.get(b, b.title())
            for b in config.outflow_buckets() | config.income_buckets()
        },
        "items": items,
    }


def _reclassify(conn, settings: Settings, config: Config) -> int:
    """Re-run classification with the rules as they are on disk now (reloaded,
    because the caller has usually just rewritten the learned file)."""
    return classify_stored(
        conn,
        ruleset=load_ruleset(settings.config_dir, valid_buckets=config.assignable_buckets()),
        outflow_buckets=config.outflow_buckets(),
        income_buckets=config.income_buckets(),
    )


class ReviewDecision(BaseModel):
    bucket: str
    remember: bool = False
    # Optional override of the string to learn. Defaults to the row's payee token
    # (never the full description, which would only re-match the identical row).
    match: str | None = None


@app.post("/review/{txn_id}")
def post_review(
    txn_id: int,
    decision: ReviewDecision,
    conn=Depends(get_conn),
    config: Config = Depends(get_config),
    settings: Settings = Depends(get_settings),
    _user: str | None = Depends(require_identity),
) -> dict:
    """Assign a bucket to one transaction; optionally learn the payee.

    "Remember" appends a rule to ``rules.learned.yaml`` (never hand-authored
    ``rules.yaml``), keyed on the payee token (or an explicit ``match``), so
    future imports of the *same payee* -- not just the identical row --
    auto-classify. The rule is applied at once too: ``cleared`` lists the other
    queued rows it classified.
    """
    bucket = decision.bucket.strip().lower()

    row = conn.execute(
        "SELECT payee_norm, description_norm, amount_signed FROM transactions "
        "WHERE id = ?",
        (txn_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="unknown transaction")

    # A credit may only get an income bucket; a debit only an outflow bucket.
    allowed = (
        config.income_buckets() if row["amount_signed"] > 0
        else config.outflow_buckets()
    )
    if bucket not in allowed:
        raise HTTPException(
            status_code=422,
            detail=f"bucket {decision.bucket!r} is not valid for this transaction",
        )

    queued_before = {r["id"] for r in review_queue(conn)}
    set_reviewed_category(conn, txn_id=txn_id, category=bucket)
    conn.commit()

    learned = None
    if decision.remember:
        match = (decision.match if (decision.match or "").strip()
                 else row["payee_norm"] or row["description_norm"])
        if match:
            remember_payee(settings.config_dir, match=match, bucket=bucket)
            learned = normalise_match(match)
            # Apply the new rule now, so every other queued row it matches leaves
            # the queue straight away instead of waiting for the next upload.
            _reclassify(conn, settings, config)
    # Rows that left the queue besides this one, so the page can drop them too.
    cleared = sorted(queued_before - {r["id"] for r in review_queue(conn)} - {txn_id})
    return {"id": txn_id, "bucket": bucket, "remembered": learned, "cleared": cleared}


# --- remembered (learned) rules -----------------------------------------

def _bucket_options(config: Config) -> list[dict]:
    """Every assignable bucket with its label and kind, outflow first."""
    labels = {cid: c.label for cid, c in config.categories.items()}
    return [
        {"id": b, "label": labels.get(b, b.title()), "kind": kind}
        for kind, ids in (("outflow", config.outflow_buckets()),
                          ("income", config.income_buckets()))
        for b in sorted(ids)
    ]


@app.get("/rules/learned")
def get_learned_rules(
    conn=Depends(get_conn),
    config: Config = Depends(get_config),
    settings: Settings = Depends(get_settings),
    _user: str | None = Depends(require_identity),
) -> dict:
    """What "remember" has learned, with how many transactions each rule's
    text and bucket currently cover, so a mistaken rule can be spotted."""
    return {
        "buckets": _bucket_options(config),
        "rules": [
            {
                "match": rule.match,
                "bucket": rule.bucket,
                "transactions": count_matching(conn, match=rule.match, category=rule.bucket),
            }
            for rule in learned_rules(settings.config_dir)
        ],
    }


class LearnedRuleEdit(BaseModel):
    match: str  # the rule to change, as listed
    new_match: str
    bucket: str


@app.put("/rules/learned")
def put_learned_rule(
    edit: LearnedRuleEdit,
    conn=Depends(get_conn),
    config: Config = Depends(get_config),
    settings: Settings = Depends(get_settings),
    _user: str | None = Depends(require_identity),
) -> dict:
    """Change a learned rule's text and/or bucket, then reclassify. Rows the old
    rule covered -- including the reviewed row it was remembered from -- are
    released to the engine, so they follow the corrected rule."""
    bucket = edit.bucket.strip().lower()
    if bucket not in config.assignable_buckets():
        raise HTTPException(status_code=422, detail=f"unknown bucket {edit.bucket!r}")
    if not edit.new_match.strip():
        raise HTTPException(status_code=422, detail="match text is empty")
    before = update_learned(
        settings.config_dir, match=edit.match, new_match=edit.new_match, bucket=bucket
    )
    if before is None:
        raise HTTPException(status_code=404, detail="no such learned rule")
    unreview_matching(conn, match=before.match, category=before.bucket)
    _reclassify(conn, settings, config)
    return get_learned_rules(conn, config, settings, _user)


@app.delete("/rules/learned")
def delete_learned_rule(
    match: str,
    conn=Depends(get_conn),
    config: Config = Depends(get_config),
    settings: Settings = Depends(get_settings),
    _user: str | None = Depends(require_identity),
) -> dict:
    """Forget a learned rule, then reclassify: the rows it covered (including
    the one it was remembered from) go back to the review queue."""
    removed = forget_learned(settings.config_dir, match=match)
    if removed is None:
        raise HTTPException(status_code=404, detail="no such learned rule")
    unreview_matching(conn, match=removed.match, category=removed.bucket)
    _reclassify(conn, settings, config)
    return get_learned_rules(conn, config, settings, _user)

# --- setting up classification --------------------------------------------
#
# Deterministic building blocks for categorising a household's data: read
# everything, summarise by payee, manage categories, and preview-then-apply a
# batch of rules. The preview and the apply share one engine run, so an apply
# does exactly what its preview reported.

def _category_error(exc: CategoryError) -> HTTPException:
    detail = {"message": str(exc), "usage": exc.usage} if exc.usage else str(exc)
    return HTTPException(status_code=exc.status, detail=detail)


@app.get("/categories")
def get_categories(
    conn=Depends(get_conn),
    config: Config = Depends(get_config),
    settings: Settings = Depends(get_settings),
    _user: str | None = Depends(require_identity),
) -> dict:
    """Every bucket with its kind, where it is defined, and what uses it."""
    return {"categories": category_listing(conn, config, settings.config_dir)}


class NewCategory(BaseModel):
    label: str
    id: str | None = None  # default: derived from the label
    kind: str = "outflow"


@app.post("/categories", status_code=201)
def post_category(
    new: NewCategory,
    conn=Depends(get_conn),
    config: Config = Depends(get_config),
    settings: Settings = Depends(get_settings),
    _user: str | None = Depends(require_identity),
) -> dict:
    """Add a category (to categories.learned.yaml). Usable at once."""
    cid = new.id if new.id is not None else re.sub(r"[^a-z0-9]+", "_", new.label.lower()).strip("_")
    try:
        added = add_category(settings.config_dir, config, cid=cid, label=new.label, kind=new.kind)
    except CategoryError as exc:
        raise _category_error(exc)
    return {"id": added.id, "label": added.label, "kind": added.kind, "source": added.source}


class CategoryLabel(BaseModel):
    label: str


@app.patch("/categories/{cid}")
def patch_category(
    cid: str,
    change: CategoryLabel,
    conn=Depends(get_conn),
    config: Config = Depends(get_config),
    settings: Settings = Depends(get_settings),
    _user: str | None = Depends(require_identity),
) -> dict:
    """Rename a category's label. The id stays (rows and rules store it)."""
    try:
        relabel_category(settings.config_dir, config, cid.strip().lower(), change.label)
    except CategoryError as exc:
        raise _category_error(exc)
    return get_categories(conn, load_config(settings.config_dir), settings, _user)


@app.delete("/categories/{cid}")
def delete_category(
    cid: str,
    reassign_to: str | None = None,
    conn=Depends(get_conn),
    config: Config = Depends(get_config),
    settings: Settings = Depends(get_settings),
    _user: str | None = Depends(require_identity),
) -> dict:
    """Remove an app-added category. 409 (with what uses it) while in use,
    unless ``reassign_to`` moves its transactions and learned rules first."""
    try:
        moved = remove_category(conn, settings.config_dir, config, cid.strip().lower(), reassign_to)
    except CategoryError as exc:
        raise _category_error(exc)
    config = load_config(settings.config_dir)
    _reclassify(conn, settings, config)
    return {"moved": moved, **get_categories(conn, config, settings, _user)}


@app.get("/transactions/export")
def get_transactions_export(
    start: str | None = None,
    end: str | None = None,
    category: str | None = None,
    account_id: str | None = None,
    conn=Depends(get_conn),
    config: Config = Depends(get_config),
    _user: str | None = Depends(require_identity),
) -> dict:
    """Every stored transaction, oldest first, optionally filtered by an
    inclusive date range, a category or an account."""
    if start and end:
        _parse_range(start, end)
    items = export_transactions(conn, config, start=start, end=end,
                                category=category, account_id=account_id)
    return {"count": len(items), "items": items}


@app.get("/payees")
def get_payees(
    start: str | None = None,
    end: str | None = None,
    conn=Depends(get_conn),
    config: Config = Depends(get_config),
    ruleset: RuleSet = Depends(get_ruleset),
    _user: str | None = Depends(require_identity),
) -> dict:
    """Transactions grouped by payee and direction, largest total first."""
    if start and end:
        _parse_range(start, end)
    items = payee_summary(conn, config, ruleset, start=start, end=end)
    return {"count": len(items), "items": items}


@app.get("/rules")
def get_rules(
    conn=Depends(get_conn),
    config: Config = Depends(get_config),
    ruleset: RuleSet = Depends(get_ruleset),
    _user: str | None = Depends(require_identity),
) -> dict:
    """All rules in the order they are tried (hand, then learned), each with how
    many rows it decides and how many contain its text; plus known destinations."""
    return {
        "rules": rule_stats(conn, config, ruleset),
        "known_destinations": [
            {"match": d.match, "account_id": d.account_id} for d in ruleset.known_destinations
        ],
    }


class RuleBucket(BaseModel):
    match: str
    bucket: str


class LearnedRuleBatch(BaseModel):
    upserts: list[RuleBucket] = []  # add, or change the bucket of an existing match
    remove: list[str] = []  # learned matches to forget


def _plan_batch(batch: LearnedRuleBatch, conn, config: Config, settings: Settings):
    base = load_ruleset(settings.config_dir, valid_buckets=config.assignable_buckets())
    current = [r for r in base.rules if r.source == "learned"]
    known = {r.match for r in current}
    missing = sorted({normalise_match(m) for m in batch.remove} - known)
    if missing:
        raise HTTPException(status_code=404, detail=f"no learned rule for: {', '.join(missing)}")
    try:
        learned = validated(
            merge_learned(current, upserts=[(u.match, u.bucket) for u in batch.upserts],
                          removals=batch.remove),
            config.assignable_buckets(),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return learned, preview_rules(conn, config, base, learned)


@app.post("/rules/learned/preview")
def preview_learned_rules(
    batch: LearnedRuleBatch,
    conn=Depends(get_conn),
    config: Config = Depends(get_config),
    settings: Settings = Depends(get_settings),
    _user: str | None = Depends(require_identity),
) -> dict:
    """Dry run of a batch of learned-rule changes: every row whose category
    would change (from -> to, and which rule), a from->to summary, the review
    queue size before/after, and per-rule decides/contains. Writes nothing."""
    return _plan_batch(batch, conn, config, settings)[1]


@app.post("/rules/learned")
def apply_learned_rules(
    batch: LearnedRuleBatch,
    conn=Depends(get_conn),
    config: Config = Depends(get_config),
    settings: Settings = Depends(get_settings),
    _user: str | None = Depends(require_identity),
) -> dict:
    """Apply a batch of learned-rule changes and reclassify. Returns what the
    preview of the same batch reports. Reviewed rows are never changed."""
    learned, preview = _plan_batch(batch, conn, config, settings)
    write_learned_rules(settings.config_dir, learned)
    _reclassify(conn, settings, config)
    return preview
