# SPDX-License-Identifier: MIT
"""Read-only views for setting up classification: a full transaction export,
a per-payee summary, per-rule statistics, and the dry run of a rule change.

Nothing here writes. The dry run (``preview_rules``) runs the same engine
(``classify.plan_classification``) that applying the rules runs, so what it
reports is exactly what an apply will do.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from sqlite3 import Connection

from .classify import plan_classification
from .config import Config
from .money import format_pence
from .rules import Rule, RuleSet

_TXN_COLUMNS = (
    "id, account_id, owner, date, amount_signed, description_raw, description_norm, "
    "payee_norm, category, category_hint, counter_account_id, reviewed"
)


def _rows(conn: Connection, where: list[str] | None = None, params: list | None = None):
    clause = f" WHERE {' AND '.join(where)}" if where else ""
    return conn.execute(
        f"SELECT {_TXN_COLUMNS} FROM transactions{clause} ORDER BY date, seq",
        params or [],
    ).fetchall()


def _label(config: Config, account_id: str) -> str:
    account = config.accounts.get(account_id)
    return account.label if account else account_id


def _allowed(config: Config, amount_signed: int) -> set[str]:
    """The buckets a rule may assign to a row of this direction."""
    return config.income_buckets() if amount_signed > 0 else config.outflow_buckets()


def export_transactions(
    conn: Connection,
    config: Config,
    *,
    start: str | None = None,
    end: str | None = None,
    category: str | None = None,
    account_id: str | None = None,
) -> list[dict]:
    """Every stored transaction (optionally filtered), oldest first."""
    where, params = [], []
    for clause, value in (("date >= ?", start), ("date <= ?", end),
                          ("category = ?", category), ("account_id = ?", account_id)):
        if value is not None:
            where.append(clause)
            params.append(value)
    return [
        {
            "id": r["id"],
            "date": r["date"],
            "account_id": r["account_id"],
            "account": _label(config, r["account_id"]),
            "owner": r["owner"],
            "amount_pence": r["amount_signed"],
            "amount": format_pence(r["amount_signed"]),
            "description": r["description_raw"],
            "description_norm": r["description_norm"],
            "payee": r["payee_norm"],
            "category": r["category"],
            "category_hint": r["category_hint"],
            "counter_account_id": r["counter_account_id"],
            "reviewed": bool(r["reviewed"]),
        }
        for r in _rows(conn, where, params)
    ]


def payee_summary(
    conn: Connection, config: Config, ruleset: RuleSet,
    *, start: str | None = None, end: str | None = None,
) -> list[dict]:
    """Transactions grouped by payee token and direction, largest total first:
    what each payee is, how much has gone to/come from it, which buckets its
    rows are in now and which rule (if any) decides them."""
    where, params = [], []
    for clause, value in (("date >= ?", start), ("date <= ?", end)):
        if value is not None:
            where.append(clause)
            params.append(value)
    groups: dict[tuple[str, str], list] = defaultdict(list)
    for r in _rows(conn, where, params):
        kind = "income" if r["amount_signed"] > 0 else "outflow"
        groups[(r["payee_norm"], kind)].append(r)

    out = []
    for (payee, kind), rows in groups.items():
        total = sum(r["amount_signed"] for r in rows)
        rules: Counter = Counter()
        for r in rows:
            rule = ruleset.rule_for(r["description_norm"], _allowed(config, r["amount_signed"]))
            rules[rule.match if rule else None] += 1
        out.append({
            "payee": payee,
            "kind": kind,
            "count": len(rows),
            "total_pence": total,
            "total": format_pence(total),
            "first": rows[0]["date"],
            "last": rows[-1]["date"],
            "accounts": sorted({_label(config, r["account_id"]) for r in rows}),
            "categories": dict(Counter(r["category"] for r in rows)),
            "reviewed": sum(1 for r in rows if r["reviewed"]),
            "hints": sorted({r["category_hint"] for r in rows if r["category_hint"]}),
            # Which rule's text matches each row first; match null = no rule.
            "rules": [{"match": m, "count": n} for m, n in rules.most_common()],
            "examples": list(dict.fromkeys(r["description_raw"] for r in rows))[:3],
        })
    out.sort(key=lambda p: (-abs(p["total_pence"]), p["payee"]))
    return out


def _plan(conn: Connection, config: Config, ruleset: RuleSet):
    return plan_classification(
        conn, ruleset=ruleset, outflow_buckets=config.outflow_buckets(),
        income_buckets=config.income_buckets(),
    )


def rule_stats(
    conn: Connection, config: Config, ruleset: RuleSet,
    rules: list[Rule] | None = None, decisions=None,
) -> list[dict]:
    """For each rule (default: all of ``ruleset``): ``decides`` -- rows the
    engine assigns through it (first matching rule for a row of the right
    direction, not a paired transfer, not reviewed by a human); ``contains`` --
    every row whose description contains its text. ``contains`` > 0 with
    ``decides`` == 0 means it is shadowed by an earlier rule, its bucket is for
    the other direction, or it only matches transfers or reviewed rows."""
    rows = {r["id"]: r for r in _rows(conn)}
    decides: Counter = Counter()
    for d in decisions if decisions is not None else _plan(conn, config, ruleset):
        r = rows[d.txn_id]
        rule = ruleset.rule_for(r["description_norm"], _allowed(config, r["amount_signed"]))
        if rule is not None and rule.bucket == d.category:
            decides[(rule.match, rule.source)] += 1
    rows = list(rows.values())
    result = []
    for rule in rules if rules is not None else ruleset.rules:
        result.append({
            "match": rule.match,
            "bucket": rule.bucket,
            "source": rule.source,
            "decides": decides[(rule.match, rule.source)],
            "contains": sum(1 for r in rows if rule.match in r["description_norm"]),
        })
    return result


def preview_rules(
    conn: Connection, config: Config, base: RuleSet, learned: list[Rule]
) -> dict:
    """Dry run: what reclassifying with the hand rules of ``base`` plus the
    given ``learned`` list would change. Reviewed rows never change."""
    ruleset = RuleSet(
        rules=tuple([r for r in base.rules if r.source == "hand"] + learned),
        known_destinations=base.known_destinations,
    )
    decisions = _plan(conn, config, ruleset)
    current = {r["id"]: r for r in _rows(conn)}
    changes, summary = [], Counter()
    for d in decisions:
        r = current[d.txn_id]
        if d.category == r["category"]:
            continue
        rule = ruleset.rule_for(r["description_norm"], _allowed(config, r["amount_signed"]))
        changes.append({
            "id": r["id"],
            "date": r["date"],
            "account": _label(config, r["account_id"]),
            "amount": format_pence(r["amount_signed"]),
            "description": r["description_raw"],
            "payee": r["payee_norm"],
            "from": r["category"],
            "to": d.category,
            "rule": rule.match if rule and rule.bucket == d.category else None,
        })
        summary[f"{r['category']} -> {d.category}"] += 1
    queued = sum(1 for r in current.values() if r["category"] == "uncategorised")
    queued_after = queued + sum(
        (c["to"] == "uncategorised") - (c["from"] == "uncategorised") for c in changes
    )
    return {
        "changes": changes,
        "summary": dict(summary),
        "queue": {"before": queued, "after": queued_after},
        "rules": rule_stats(conn, config, ruleset, learned, decisions),
    }
