# SPDX-License-Identifier: MIT
"""Classification rules and the learned-rules store.

Rules map a payee/description pattern to one of the four outflow buckets
(brief §3, §4). Two sources, kept deliberately separate (brief §8):

  * ``rules.yaml``          -- hand-authored, never written by the app.
  * ``rules.learned.yaml``  -- written by the review UI's "remember this payee".

Loading merges them with hand rules first, so a hand rule always wins over a
later learned one, and the app only ever *appends* to the learned file -- it can
never clobber hand-authored config. Matching is a case-insensitive substring
test against the normalised description; first match wins.

``known_destinations`` mark your own accounts that appear only as an unpaired
debit leg, so such debits classify as transfers rather than outflows
(brief §2, §4 step 2).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .models import NON_ASSIGNABLE
from .text import normalise_match

RULES_FILE = "rules.yaml"
LEARNED_RULES_FILE = "rules.learned.yaml"


@dataclass(frozen=True, slots=True)
class Rule:
    match: str  # stored normalised (upper-case); substring-tested
    bucket: str  # a configured category id, or "other"
    source: str = field(default="hand", compare=False)  # 'hand' or 'learned'


@dataclass(frozen=True, slots=True)
class KnownDestination:
    match: str  # normalised
    account_id: str


@dataclass(frozen=True, slots=True)
class RuleSet:
    rules: tuple[Rule, ...]
    known_destinations: tuple[KnownDestination, ...]

    def bucket_for(
        self, description_norm: str, allowed: set[str] | None = None
    ) -> str | None:
        """First matching rule's bucket, or None (-> needs review). ``allowed``
        restricts to buckets valid for the transaction's direction (income
        buckets for a credit, outflow buckets for a debit), so an outflow rule
        never fires on a credit and vice versa."""
        rule = self.rule_for(description_norm, allowed)
        return rule.bucket if rule else None

    def rule_for(
        self, description_norm: str, allowed: set[str] | None = None
    ) -> Rule | None:
        """The rule that decides a description (first match wins), or None."""
        for rule in self.rules:
            if rule.match in description_norm and (
                allowed is None or rule.bucket in allowed
            ):
                return rule
        return None

    def known_destination_for(self, description_norm: str) -> str | None:
        """The own-account id a debit is a transfer to, or None."""
        for dest in self.known_destinations:
            if dest.match in description_norm:
                return dest.account_id
        return None


def _parse_bucket(value: str, valid_buckets: set[str] | None) -> str:
    """Normalise and validate a rule's target bucket. Income/transfer/
    uncategorised are never valid targets; when ``valid_buckets`` is given (the
    configured categories + 'other'), the bucket must be one of them."""
    bucket = str(value).strip().lower()
    if bucket in NON_ASSIGNABLE:
        raise ValueError(f"bucket {value!r} is not an assignable category")
    if valid_buckets is not None and bucket not in valid_buckets:
        raise ValueError(
            f"bucket {value!r} is not a configured category "
            f"({', '.join(sorted(valid_buckets))})"
        )
    return bucket


def _load_rules_file(
    path: Path, valid_buckets: set[str] | None, source: str
) -> tuple[list[Rule], list[KnownDestination]]:
    if not path.exists():
        return [], []
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    rules = [
        Rule(
            match=_norm(r["match"]),
            bucket=_parse_bucket(r["bucket"], valid_buckets),
            source=source,
        )
        for r in data.get("rules", [])
    ]
    dests = [
        KnownDestination(
            match=_norm(d["match"]), account_id=str(d["account_id"])
        )
        for d in data.get("known_destinations", [])
    ]
    return rules, dests


def load_ruleset(directory: Path, valid_buckets: set[str] | None = None) -> RuleSet:
    """Load ``rules.yaml`` then append ``rules.learned.yaml``. Hand rules are
    placed first so they take precedence over learned ones. When
    ``valid_buckets`` is given, every rule's bucket is validated against it."""
    hand_rules, hand_dests = _load_rules_file(directory / RULES_FILE, valid_buckets, "hand")
    learned, learned_dests = _load_rules_file(
        directory / LEARNED_RULES_FILE, valid_buckets, "learned"
    )
    return RuleSet(
        rules=tuple(hand_rules + learned),
        known_destinations=tuple(hand_dests + learned_dests),
    )


def all_rules(directory: Path) -> list[Rule]:
    """Every rule, hand first then learned, WITHOUT bucket validation -- for
    reporting what uses a category, including a rule that no longer loads."""
    return (_load_rules_file(directory / RULES_FILE, None, "hand")[0]
            + _load_rules_file(directory / LEARNED_RULES_FILE, None, "learned")[0])


_LEARNED_HEADER = (
    "# StatementFlow learned rules -- WRITTEN BY THE APP.\n"
    "# Do not hand-edit; hand-authored rules belong in rules.yaml.\n"
    "# Private/gitignored: entries mirror real payees.\n"
)


def _read_learned(directory: Path) -> dict:
    path = directory / LEARNED_RULES_FILE
    data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else None
    data = data or {}
    data.setdefault("rules", [])
    return data


def _write_learned(directory: Path, data: dict) -> None:
    (directory / LEARNED_RULES_FILE).write_text(
        _LEARNED_HEADER + yaml.safe_dump(data, sort_keys=False), encoding="utf-8"
    )


def _norm(match: str) -> str:
    """Rule text as stored and compared: see ``text.normalise_match`` (ends are
    kept, so a trailing space can mark the end of a word)."""
    return normalise_match(match)


def learned_rules(directory: Path) -> list[Rule]:
    """The learned rules, in file order (unvalidated: a rule whose bucket has
    since been removed from categories.yaml is still listed, so it can be
    fixed or deleted)."""
    return [
        Rule(match=_norm(r["match"]), bucket=str(r["bucket"]).strip().lower(),
             source="learned")
        for r in _read_learned(directory)["rules"]
    ]


def remember_payee(directory: Path, *, match: str, bucket: str) -> None:
    """Append a learned rule to ``rules.learned.yaml`` (created if absent).

    Only ever touches the learned file, never hand-authored ``rules.yaml``
    (brief §8). The stored ``match`` is normalised so it lines up with how
    descriptions are compared. The caller is responsible for validating
    ``bucket`` against the configured categories.
    """
    data = _read_learned(directory)
    rules = data["rules"]
    normalised = _norm(match)
    # Idempotent: don't append a learned rule that already maps this exact match.
    for existing in rules:
        if _norm(existing.get("match", "")) == normalised:
            existing["bucket"] = bucket
            break
    else:
        rules.append({"match": normalised, "bucket": bucket})
    _write_learned(directory, data)


def update_learned(
    directory: Path, *, match: str, new_match: str, bucket: str
) -> Rule | None:
    """Change a learned rule's text and/or bucket, in place. If ``new_match``
    is already another learned rule's text, the two merge into one. Returns the
    rule as it was, or None if no learned rule has ``match``."""
    data = _read_learned(directory)
    rules = data["rules"]
    old_norm, new_norm = _norm(match), _norm(new_match)
    index = next((i for i, r in enumerate(rules) if _norm(r["match"]) == old_norm), None)
    if index is None:
        return None
    before = Rule(match=old_norm, bucket=str(rules[index]["bucket"]).strip().lower())
    rules[index] = {"match": new_norm, "bucket": bucket}
    data["rules"] = [
        r for i, r in enumerate(rules) if i == index or _norm(r["match"]) != new_norm
    ]
    _write_learned(directory, data)
    return before


def merge_learned(
    current: list[Rule], *, upserts: list[tuple[str, str]], removals: list[str]
) -> list[Rule]:
    """The learned list after removing ``removals`` and upserting ``upserts``
    (match, bucket): an existing match keeps its position and takes the new
    bucket; a new one is appended. Pure -- the preview and the apply both use it,
    so they cannot disagree."""
    gone = {_norm(m) for m in removals}
    merged = {r.match: r.bucket for r in current if r.match not in gone}
    for match, bucket in upserts:
        merged[_norm(match)] = str(bucket).strip().lower()
    return [Rule(m, b, source="learned") for m, b in merged.items()]


def validated(rules: list[Rule], valid_buckets: set[str]) -> list[Rule]:
    """Check every rule's bucket as the loader would (ValueError if not), and
    that no match text is empty."""
    for r in rules:
        if not r.match.strip():
            raise ValueError("a rule's match text is empty")
        _parse_bucket(r.bucket, valid_buckets)
    return rules


def write_learned_rules(directory: Path, rules: list[Rule]) -> None:
    """Replace the learned rules (keeping any learned known_destinations)."""
    data = _read_learned(directory)
    data["rules"] = [{"match": r.match, "bucket": r.bucket} for r in rules]
    _write_learned(directory, data)


def forget_learned(directory: Path, *, match: str) -> Rule | None:
    """Remove a learned rule. Returns the removed rule, or None if absent."""
    data = _read_learned(directory)
    norm = _norm(match)
    removed = next((r for r in data["rules"] if _norm(r["match"]) == norm), None)
    if removed is None:
        return None
    data["rules"] = [r for r in data["rules"] if r is not removed]
    _write_learned(directory, data)
    return Rule(match=norm, bucket=str(removed["bucket"]).strip().lower())
