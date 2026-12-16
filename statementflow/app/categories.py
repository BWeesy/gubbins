# SPDX-License-Identifier: MIT
"""App-managed categories (issue #44).

The app never writes hand-authored ``categories.yaml``. Its changes go to
``categories.learned.yaml``, which ``config._load_categories`` merges over it:

    categories:            # added in the app
      - {id: water, label: Water, kind: outflow}
    labels:                # label overrides for hand-authored categories
      bills: Household bills

Every write is validated with the loader's own checks first, so the app cannot
leave config that fails to load.
"""

from __future__ import annotations

from pathlib import Path
from sqlite3 import Connection

import yaml

from .config import LEARNED_CATEGORIES_FILE, CategoryDef, Config, check_category
from .models import Category
from .rules import Rule, all_rules, learned_rules, write_learned_rules

_HEADER = (
    "# StatementFlow categories -- WRITTEN BY THE APP.\n"
    "# Merged over categories.yaml; hand-authored categories belong there.\n"
)

STRUCTURAL = (
    (Category.OTHER.value, "Other", "outflow"),
    (Category.INCOME.value, "Income", "income"),
    (Category.TRANSFER.value, "Transfer", "structural"),
    (Category.UNCATEGORISED.value, "Uncategorised", "structural"),
)


class CategoryError(ValueError):
    """A refused change. ``status`` is the HTTP status to answer with."""

    def __init__(self, message: str, status: int = 422, usage: dict | None = None):
        super().__init__(message)
        self.status = status
        self.usage = usage


def _read(directory: Path) -> dict:
    path = directory / LEARNED_CATEGORIES_FILE
    data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else None
    data = data or {}
    data["categories"] = data.get("categories") or []
    data["labels"] = data.get("labels") or {}
    return data


def _write(directory: Path, data: dict) -> None:
    out = {k: v for k, v in (("categories", data["categories"]), ("labels", data["labels"])) if v}
    (directory / LEARNED_CATEGORIES_FILE).write_text(
        _HEADER + yaml.safe_dump(out, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )


def usage(conn: Connection, directory: Path) -> dict[str, dict]:
    """Per bucket id: transactions in it, and hand/learned rules targeting it."""
    counts: dict[str, dict] = {}

    def entry(cid: str) -> dict:
        return counts.setdefault(cid, {"transactions": 0, "hand_rules": 0, "learned_rules": 0})

    for row in conn.execute("SELECT category, COUNT(*) AS n FROM transactions GROUP BY category"):
        entry(row["category"])["transactions"] = row["n"]
    for rule in all_rules(directory):
        entry(rule.bucket)["hand_rules" if rule.source == "hand" else "learned_rules"] += 1
    return counts


def listing(conn: Connection, config: Config, directory: Path) -> list[dict]:
    """Every bucket: configured ones, then the structural ones (read-only)."""
    used = usage(conn, directory)
    zero = {"transactions": 0, "hand_rules": 0, "learned_rules": 0}
    out = [
        {"id": c.id, "label": c.label, "kind": c.kind, "source": c.source,
         **used.get(c.id, zero)}
        for c in config.categories.values()
    ]
    out += [
        {"id": cid, "label": label, "kind": kind, "source": "structural",
         **used.get(cid, zero)}
        for cid, label, kind in STRUCTURAL
    ]
    return out


def add(directory: Path, config: Config, *, cid: str, label: str, kind: str) -> CategoryDef:
    label = str(label).strip()
    if not label:
        raise CategoryError("label is required")
    try:
        cid, kind = check_category(cid, kind, config.categories)
    except ValueError as exc:
        raise CategoryError(str(exc)) from None
    data = _read(directory)
    data["categories"].append({"id": cid, "label": label, "kind": kind})
    _write(directory, data)
    return CategoryDef(cid, label, kind, "app")


def relabel(directory: Path, config: Config, cid: str, label: str) -> None:
    """Change a category's label. Its id never changes (rows and rules store it)."""
    label = str(label).strip()
    if not label:
        raise CategoryError("label is required")
    category = config.categories.get(cid)
    if category is None:
        raise CategoryError(f"unknown category {cid!r}", status=404)
    data = _read(directory)
    if category.source == "app":
        for entry in data["categories"]:
            if str(entry["id"]).strip().lower() == cid:
                entry["label"] = label
    else:  # hand-authored or default: store an override
        data["labels"][cid] = label
    _write(directory, data)


def remove(
    conn: Connection, directory: Path, config: Config, cid: str, reassign_to: str | None
) -> dict:
    """Remove an app-added category. Refused (409) while transactions or rules
    use it, unless ``reassign_to`` names a bucket of the same kind: then its
    transactions (reviewed ones too) and learned rules move there first. A
    hand rule pointing at it always blocks removal -- only a person edits
    rules.yaml. Returns how many transactions and learned rules moved."""
    category = config.categories.get(cid)
    if category is None:
        raise CategoryError(f"unknown category {cid!r}", status=404)
    if category.source != "app":
        raise CategoryError(
            f"{cid!r} is defined in categories.yaml"
            + (" (defaults)" if category.source == "default" else "")
            + "; remove it there", status=409)
    used = usage(conn, directory).get(cid, {"transactions": 0, "hand_rules": 0, "learned_rules": 0})
    if used["hand_rules"]:
        raise CategoryError(
            f"rules.yaml has {used['hand_rules']} rule(s) for {cid!r}; edit them first",
            status=409, usage=used)
    in_use = used["transactions"] or used["learned_rules"]
    if in_use and reassign_to is None:
        raise CategoryError(f"{cid!r} is in use; pass reassign_to to move it",
                            status=409, usage=used)
    moved = {"transactions": 0, "learned_rules": 0}
    if reassign_to is not None:
        target = str(reassign_to).strip().lower()
        same_kind = config.income_buckets() if category.kind == "income" else config.outflow_buckets()
        if target == cid or target not in same_kind:
            raise CategoryError(
                f"reassign_to must be another {category.kind} bucket, not {reassign_to!r}")
        moved["transactions"] = conn.execute(
            "UPDATE transactions SET category = ? WHERE category = ?", (target, cid)
        ).rowcount
        rules = learned_rules(directory)
        moved["learned_rules"] = sum(1 for r in rules if r.bucket == cid)
        if moved["learned_rules"]:
            write_learned_rules(directory, [
                Rule(r.match, target if r.bucket == cid else r.bucket, source="learned")
                for r in rules
            ])
    data = _read(directory)
    data["categories"] = [e for e in data["categories"] if str(e["id"]).strip().lower() != cid]
    _write(directory, data)
    conn.commit()
    return moved
