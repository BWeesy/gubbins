# SPDX-License-Identifier: MIT
"""App-managed accounts.

The app never writes hand-authored ``accounts.yaml``. Accounts added in the app
go to ``accounts.learned.yaml``, which ``config.load_config`` reads after it:

    accounts:
      - {id: saver-alice, label: Regular Saver, bank: natwest, owners: [alice]}

Every write is checked with the loader's own ``parse_account`` first (and the
bank against the shipped profiles), so the app cannot leave config that fails
to load. Only app-added accounts can be changed or removed here.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from sqlite3 import Connection

import yaml

from .config import LEARNED_ACCOUNTS_FILE, Account, Config, parse_account
from .profiles import PROFILES_DIR, load_profile

_HEADER = (
    "# StatementFlow accounts -- WRITTEN BY THE APP.\n"
    "# Read after accounts.yaml; hand-authored accounts belong there.\n"
)

#: Fields an app-added account may set or change (``id`` is fixed once made:
#: transactions store it).
FIELDS = ("label", "bank", "owners", "opening_balance", "as_of")


class AccountError(ValueError):
    """A refused change. ``status`` is the HTTP status to answer with."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


def banks(directory: Path | None = None) -> list[str]:
    """Names of the bank profiles that load, i.e. the banks an account can use."""
    names = []
    for path in sorted((directory or PROFILES_DIR).glob("*.yaml")):
        try:
            load_profile(path.stem, path.parent)
        except (ValueError, OSError):
            continue
        names.append(path.stem)
    return names


def _read(directory: Path) -> list[dict]:
    path = directory / LEARNED_ACCOUNTS_FILE
    data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else None
    return list((data or {}).get("accounts") or [])


def _write(directory: Path, accounts: list[dict]) -> None:
    (directory / LEARNED_ACCOUNTS_FILE).write_text(
        _HEADER + yaml.safe_dump({"accounts": accounts}, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )


def _entry(account: Account) -> dict:
    out = {"id": account.id, "label": account.label, "bank": account.bank,
           "owners": list(account.owners)}
    if account.opening_balance is not None:
        out["opening_balance"] = account.opening_balance
    if account.as_of is not None:
        out["as_of"] = account.as_of
    return out


def _clean(fields: dict) -> dict:
    """Coerce API values to what the YAML loader would produce (as_of to a date)."""
    out = dict(fields)
    if isinstance(out.get("as_of"), str):
        try:
            out["as_of"] = dt.date.fromisoformat(out["as_of"]) if out["as_of"] else None
        except ValueError:
            raise AccountError("as_of must be YYYY-MM-DD") from None
    if "label" in out and out["label"] is not None:
        out["label"] = str(out["label"]).strip()
        if not out["label"]:
            raise AccountError("label is required")
    return out


def _check(entry: dict, config: Config, others: dict[str, Account]) -> Account:
    if entry.get("bank") not in banks():
        raise AccountError(f"unknown bank {entry.get('bank')!r}; choose one of: {', '.join(banks())}")
    try:
        return parse_account(entry, config.users, others, source="app")
    except ValueError as exc:
        raise AccountError(str(exc)) from None


def usage(conn: Connection) -> dict[str, dict]:
    """Per account id: its own transactions (count, first and last date), and
    how many other rows name it as their transfer counterpart."""
    out: dict[str, dict] = {}
    for row in conn.execute(
        "SELECT account_id, COUNT(*) AS n, MIN(date) AS first, MAX(date) AS last "
        "FROM transactions GROUP BY account_id"
    ):
        out[row["account_id"]] = {"transactions": row["n"], "first": row["first"],
                                  "last": row["last"], "counterpart_of": 0}
    for row in conn.execute(
        "SELECT counter_account_id AS aid, COUNT(*) AS n FROM transactions "
        "WHERE counter_account_id IS NOT NULL GROUP BY counter_account_id"
    ):
        out.setdefault(row["aid"], {"transactions": 0, "first": None, "last": None})
        out[row["aid"]]["counterpart_of"] = row["n"]
    return out


def listing(conn: Connection, config: Config) -> list[dict]:
    used = usage(conn)
    return [
        {**_entry(a), "as_of": a.as_of.isoformat() if a.as_of else None,
         "owner": a.owner, "source": a.source,
         **{"transactions": 0, "first": None, "last": None, "counterpart_of": 0, **used.get(a.id, {})}}
        for a in config.accounts.values()
    ]


def add(directory: Path, config: Config, fields: dict) -> Account:
    entry = _clean(fields)
    account = _check(entry, config, config.accounts)
    data = _read(directory)
    data.append(_entry(account))
    _write(directory, data)
    return account


def update(directory: Path, config: Config, aid: str, changes: dict) -> Account:
    """Change an app-added account's fields; ``changes`` holds only those sent."""
    current = config.accounts.get(aid)
    if current is None:
        raise AccountError(f"unknown account {aid!r}", status=404)
    if current.source != "app":
        raise AccountError(f"account {aid!r} is defined in accounts.yaml; edit it there", status=409)
    entry = {**_entry(current), **_clean(changes), "id": aid}
    entry = {k: v for k, v in entry.items() if v is not None}
    others = {k: v for k, v in config.accounts.items() if k != aid}
    account = _check(entry, config, others)
    data = [_entry(account) if str(e.get("id")) == aid else e for e in _read(directory)]
    _write(directory, data)
    return account


def remove(conn: Connection, directory: Path, config: Config, aid: str,
           destination_matches: list[str]) -> None:
    """Remove an app-added account that nothing refers to yet. ``destination_matches``
    are the known-destination rules that point at it (they would dangle)."""
    current = config.accounts.get(aid)
    if current is None:
        raise AccountError(f"unknown account {aid!r}", status=404)
    if current.source != "app":
        raise AccountError(f"account {aid!r} is defined in accounts.yaml; remove it there", status=409)
    used = usage(conn).get(aid, {})
    if used.get("transactions") or used.get("counterpart_of"):
        raise AccountError(
            f"account {aid!r} has {used.get('transactions', 0)} transaction(s) and is the "
            f"transfer counterpart of {used.get('counterpart_of', 0)}; it cannot be removed",
            status=409)
    if destination_matches:
        raise AccountError(
            f"known destination(s) point at {aid!r}: {', '.join(destination_matches)}", status=409)
    _write(directory, [e for e in _read(directory) if str(e.get("id")) != aid])
