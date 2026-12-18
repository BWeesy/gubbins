# SPDX-License-Identifier: MIT
"""Config loading: users and accounts from ``APP_CONFIG_DIR``.

These are config, not DB rows (brief §6). Real config is private and gitignored;
only ``*.example.yaml`` templates are committed. The loader reads from
``APP_CONFIG_DIR`` (dev default ``./config``; under systemd
``/var/lib/statementflow/config``). Config is user intent -- the app never
writes it back. The exceptions go to separate app-written files: learned rules
(``rules.py``) and app-managed categories (``categories.py``, merged over
categories.yaml here).

Classification rules load separately (``rules.py``) so the app-written learned
rules never sit next to hand-authored config.
"""

from __future__ import annotations

import datetime as dt
import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .models import JOINT, Category

CONFIG_DIR_ENV = "APP_CONFIG_DIR"
DEFAULT_CONFIG_DIR = Path("./config")

#: Reserved ids a configured category may not use -- they are structural.
_RESERVED_CATEGORY_IDS = frozenset(c.value for c in Category)

#: Used when no categories.yaml is present, to preserve the original buckets.
_DEFAULT_CATEGORIES = (("savings", "Savings"), ("bills", "Bills"),
                       ("investment", "Investment"))


def config_dir() -> Path:
    """Resolve the active config directory from ``APP_CONFIG_DIR``."""
    return Path(os.environ.get(CONFIG_DIR_ENV, DEFAULT_CONFIG_DIR))


@dataclass(frozen=True, slots=True)
class User:
    id: str
    name: str
    # The identity `tailscale serve` reports for this person (the login of their
    # tailnet account, e.g. the Google address they signed in with). When any
    # user sets one, the app only serves callers whose identity matches -- see
    # ``Config.user_for_login``.
    email: str | None = None


@dataclass(frozen=True, slots=True)
class Account:
    """An in-ecosystem current/joint account node (brief §2.1)."""

    id: str
    label: str
    bank: str  # which profile parses this account's exports
    owners: tuple[str, ...]
    opening_balance: int | None = None  # minor units (pence), balance anchor
    as_of: dt.date | None = None
    # 'hand' (accounts.yaml) or 'app' (accounts.learned.yaml, added in the app).
    source: str = field(default="hand", compare=False)

    @property
    def owner(self) -> str:
        """Ownership derived from ``owners`` (brief §2.4): one owner -> that
        user; two or more -> the literal ``joint``. Never the uploader."""
        return self.owners[0] if len(self.owners) == 1 else JOINT


@dataclass(frozen=True, slots=True)
class CategoryDef:
    """A user-configured bucket. ``kind`` is 'outflow' (spending: mortgage,
    energy, ...) or 'income' (salary, refund, ...). ``source`` is where it is
    defined: 'hand' (categories.yaml), 'default' (no categories.yaml) or 'app'
    (categories.learned.yaml)."""

    id: str
    label: str
    kind: str = "outflow"
    source: str = field(default="hand", compare=False)


def _default_categories() -> dict[str, CategoryDef]:
    return {cid: CategoryDef(cid, label, source="default") for cid, label in _DEFAULT_CATEGORIES}


#: App-written categories: additions, and label overrides for hand-authored
#: ones. Merged over categories.yaml, which the app never writes.
LEARNED_CATEGORIES_FILE = "categories.learned.yaml"

#: App-written accounts, loaded after accounts.yaml (which the app never
#: writes) and validated by the same checks.
LEARNED_ACCOUNTS_FILE = "accounts.learned.yaml"


@dataclass(frozen=True, slots=True)
class Config:
    users: dict[str, User]
    accounts: dict[str, Account]
    # Configurable buckets, both kinds. Defaults preserve the original savings/
    # bills/investment (outflow) when no categories.yaml is present.
    categories: dict[str, CategoryDef] = field(default_factory=_default_categories)

    def has_login_allowlist(self) -> bool:
        """Whether any user declares an email, i.e. whether the allowlist is in
        force. With none configured the tailnet itself remains the only boundary
        (the documented baseline), so this stays opt-in rather than locking out a
        config that predates the field."""
        return any(u.email for u in self.users.values())

    def user_for_login(self, login: str | None) -> User | None:
        """The configured user for an identity reported by ``tailscale serve``,
        or None if it matches nobody. Compared case-insensitively: email
        capitalisation is not meaningful and providers vary."""
        if not login:
            return None
        wanted = login.strip().lower()
        for user in self.users.values():
            if user.email and user.email.strip().lower() == wanted:
                return user
        return None

    def _ids_of_kind(self, kind: str) -> set[str]:
        return {c.id for c in self.categories.values() if c.kind == kind}

    def outflow_buckets(self) -> set[str]:
        """Buckets an outflow (debit) may be assigned: configured outflow
        categories plus the static OTHER catch-all."""
        return self._ids_of_kind("outflow") | {Category.OTHER.value}

    def income_buckets(self) -> set[str]:
        """Buckets an income (credit) may be assigned: configured income
        categories plus the static generic INCOME."""
        return self._ids_of_kind("income") | {Category.INCOME.value}

    def rule_buckets(self, amount_signed: int, is_card: bool = False) -> set[str]:
        """Buckets a rule may give a row. A debit: outflow buckets. A credit:
        income buckets, plus outflow buckets when it is a card transaction --
        money back from a card merchant is a refund, which goes against that
        spending category rather than counting as income."""
        if amount_signed > 0:
            return self.income_buckets() | (self.outflow_buckets() if is_card else set())
        return self.outflow_buckets()

    def review_buckets(self, amount_signed: int) -> set[str]:
        """Buckets a person may give a row on the review page. Any credit may be
        filed as a refund against a spending category."""
        if amount_signed > 0:
            return self.income_buckets() | self.outflow_buckets()
        return self.outflow_buckets()

    def assignable_buckets(self) -> set[str]:
        """Every assignable bucket (both kinds). The direction-specific sets
        (income_buckets / outflow_buckets) enforce that a credit only gets an
        income bucket and a debit only an outflow bucket."""
        return self.outflow_buckets() | self.income_buckets()


def _load_yaml(path: Path) -> dict:
    """Read a config file, treating an absent one as empty.

    A fresh install is exactly this case: the service unit creates the config
    directory and the admin populates it afterwards, so the app must come up and
    answer rather than 500 on every request until then. Note the consequence:
    with no ``users.yaml`` there is no email allowlist, so the tailnet is the
    only boundary (see ``Config.has_login_allowlist``).
    """
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} must be a YAML mapping")
    return data


def check_category(
    cid: str, kind: str, existing: dict[str, CategoryDef]
) -> tuple[str, str]:
    """Normalise and validate a new category's id and kind against the ones
    already defined. Raises ValueError with a readable message. Shared by the
    loader and the app's POST /categories, so the app can never write a file
    the loader would reject."""
    cid = str(cid).strip().lower()
    if not cid:
        raise ValueError("category id is empty")
    if cid in _RESERVED_CATEGORY_IDS:
        raise ValueError(f"category id {cid!r} is reserved (structural)")
    if cid in existing:
        raise ValueError(f"duplicate category id: {cid!r}")
    kind = str(kind).strip().lower()
    if kind not in ("income", "outflow"):
        raise ValueError(f"category {cid!r}: kind must be income or outflow")
    return cid, kind


def _load_categories(directory: Path) -> dict[str, CategoryDef]:
    """Load the configurable buckets from ``categories.yaml`` (absent -> the
    default savings/bills/investment), then merge ``categories.learned.yaml``
    over it: app-added categories, and label overrides for hand-authored ones.
    A configured id may not shadow a structural category
    (income/transfer/other/uncategorised)."""
    path = directory / "categories.yaml"
    if not path.exists():
        categories = _default_categories()
    else:
        categories = {}
        for entry in _load_yaml(path).get("categories", []):
            cid, kind = check_category(entry["id"], entry.get("kind", "outflow"), categories)
            categories[cid] = CategoryDef(cid, str(entry.get("label", cid)), kind)
        if not categories:
            raise ValueError("categories.yaml defines no categories")

    learned = _load_yaml(directory / LEARNED_CATEGORIES_FILE)
    for cid, label in (learned.get("labels") or {}).items():
        cid = str(cid).strip().lower()
        if cid in categories:  # an override for a since-removed id is ignored
            c = categories[cid]
            categories[cid] = CategoryDef(cid, str(label), c.kind, c.source)
    for entry in learned.get("categories") or []:
        cid, kind = check_category(entry["id"], entry.get("kind", "outflow"), categories)
        categories[cid] = CategoryDef(cid, str(entry.get("label", cid)), kind, "app")
    return categories


def parse_account(
    entry: dict, users: dict[str, User], existing: dict[str, Account], source: str = "hand"
) -> Account:
    """Validate one account entry against the known users and the accounts
    already defined. Raises ValueError with a readable message. Shared by the
    loader and the app's POST /accounts, so the app can never write a file the
    loader would reject."""
    aid = str(entry.get("id") or "").strip()
    if not aid:
        raise ValueError("account id is empty")
    owners = tuple(str(o) for o in entry.get("owners") or ())
    if not owners:
        raise ValueError(f"account {aid!r} has no owners")
    for owner_id in owners:
        if owner_id not in users:
            raise ValueError(f"account {aid!r} owner {owner_id!r} is not a known user")
    if len(set(owners)) != len(owners):
        raise ValueError(f"account {aid!r} lists an owner twice")
    as_of = entry.get("as_of")
    if as_of is not None and not isinstance(as_of, dt.date):
        raise ValueError(f"account {aid!r}: as_of must be a date")
    opening = entry.get("opening_balance")
    if opening is not None and (isinstance(opening, bool) or not isinstance(opening, int)):
        raise ValueError(f"account {aid!r}: opening_balance must be whole pence")
    bank = str(entry.get("bank") or "").strip()
    if not bank:
        raise ValueError(f"account {aid!r} has no bank")
    if aid in existing:
        raise ValueError(f"duplicate account id: {aid!r}")
    return Account(
        id=aid,
        label=str(entry.get("label") or aid),
        bank=bank,
        owners=owners,
        opening_balance=opening,
        as_of=as_of,
        source=source,
    )


def load_config(directory: Path | None = None) -> Config:
    """Load and validate users and accounts.

    Cross-checks that every account owner is a known user and that a joint
    account's owners are distinct -- a dangling owner id is a config error we
    surface loudly rather than silently attributing to nobody.
    """
    directory = directory or config_dir()

    users_raw = _load_yaml(directory / "users.yaml").get("users", [])
    users: dict[str, User] = {}
    seen_emails: set[str] = set()
    for entry in users_raw:
        email = entry.get("email")
        email = str(email).strip() if email else None
        if email:
            key = email.lower()
            # Two users sharing a login would make ownership ambiguous, and is
            # far more likely a copy-paste slip than an intent.
            if key in seen_emails:
                raise ValueError(f"duplicate user email: {email!r}")
            seen_emails.add(key)
        user = User(id=str(entry["id"]), name=str(entry["name"]), email=email)
        if user.id in users:
            raise ValueError(f"duplicate user id: {user.id!r}")
        users[user.id] = user

    accounts: dict[str, Account] = {}
    for name, source in (("accounts.yaml", "hand"), (LEARNED_ACCOUNTS_FILE, "app")):
        for entry in _load_yaml(directory / name).get("accounts") or []:
            account = parse_account(entry, users, accounts, source)
            accounts[account.id] = account

    return Config(
        users=users, accounts=accounts, categories=_load_categories(directory)
    )
