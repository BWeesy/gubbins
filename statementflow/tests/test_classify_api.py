# SPDX-License-Identifier: MIT
"""Endpoints for setting up classification: categories (issue #44), the
transaction export, payee summary, rule stats, and learned-rule batches with a
dry-run preview. SYNTHETIC data only."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from app.config import load_config
from app.main import Settings, app, get_settings

_FIXTURE = Path(__file__).parent / "fixtures" / "monzo_synthetic.csv"


@pytest.fixture
def client(tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "users.yaml").write_text(
        yaml.safe_dump({"users": [{"id": "alice", "name": "Alice"}]}))
    (config_dir / "accounts.yaml").write_text(yaml.safe_dump({"accounts": [
        {"id": "monzo-alice", "label": "Monzo", "bank": "monzo", "owners": ["alice"]},
    ]}))
    (config_dir / "categories.yaml").write_text(yaml.safe_dump({"categories": [
        {"id": "groceries", "label": "Groceries"},
        {"id": "bills", "label": "Bills"},
        {"id": "salary", "label": "Salary", "kind": "income"},
    ]}))
    (config_dir / "rules.yaml").write_text(yaml.safe_dump({"rules": [
        {"match": "FOREIGN CAFE", "bucket": "groceries"},
    ]}))
    settings = Settings(db_path=tmp_path / "sf.db", config_dir=config_dir)
    app.dependency_overrides[get_settings] = lambda: settings
    tc = TestClient(app)
    tc.post("/upload", data={"account_id": "monzo-alice"},
            files={"file": ("m.csv", _FIXTURE.read_bytes(), "text/csv")})
    yield tc, settings
    app.dependency_overrides.clear()


def _cats(tc):
    return {c["id"]: c for c in tc.get("/categories").json()["categories"]}


# --- categories -----------------------------------------------------------

def test_categories_list_sources_usage_and_structural(client):
    tc, _ = client
    cats = _cats(tc)
    assert cats["groceries"]["source"] == "hand"
    assert cats["groceries"]["hand_rules"] == 1
    assert cats["groceries"]["transactions"] == 1  # the foreign cafe
    assert cats["transfer"]["source"] == "structural"
    assert cats["uncategorised"]["transactions"] > 0


def test_add_category_derives_id_and_is_usable_at_once(client):
    tc, settings = client
    resp = tc.post("/categories", json={"label": "Eating Out"})
    assert resp.status_code == 201 and resp.json()["id"] == "eating_out"
    assert "eating_out" in tc.get("/review").json()["outflow_buckets"]
    assert "Eating Out" in (settings.config_dir / "categories.learned.yaml").read_text()
    assert "eating_out" not in (settings.config_dir / "categories.yaml").read_text()


@pytest.mark.parametrize("body", [
    {"label": "Transfers", "id": "transfer"},      # reserved
    {"label": "Groceries again", "id": "groceries"},  # duplicate of a hand one
    {"label": "Odd", "kind": "sideways"},          # bad kind
    {"label": "  "},                               # empty label
])
def test_add_category_rejects_bad_input_and_config_still_loads(client, body):
    tc, settings = client
    assert tc.post("/categories", json=body).status_code == 422
    load_config(settings.config_dir)  # never left broken


def test_relabel_hand_category_is_an_override_not_a_rewrite(client):
    tc, settings = client
    hand_before = (settings.config_dir / "categories.yaml").read_text()
    tc.patch("/categories/bills", json={"label": "Household bills"})
    assert _cats(tc)["bills"]["label"] == "Household bills"
    assert (settings.config_dir / "categories.yaml").read_text() == hand_before


def test_relabel_app_category(client):
    tc, _ = client
    tc.post("/categories", json={"label": "Water", "id": "water"})
    tc.patch("/categories/water", json={"label": "Water & sewerage"})
    assert _cats(tc)["water"]["label"] == "Water & sewerage"


def test_remove_unused_app_category(client):
    tc, _ = client
    tc.post("/categories", json={"label": "Water", "id": "water"})
    assert tc.delete("/categories/water").status_code == 200
    assert "water" not in _cats(tc)


def test_remove_refuses_hand_category(client):
    tc, _ = client
    assert tc.delete("/categories/bills").status_code == 409


def test_remove_in_use_category_needs_reassign_then_moves_rows_and_rules(client):
    tc, settings = client
    tc.post("/categories", json={"label": "Coffee", "id": "coffee"})
    tc.post("/rules/learned", json={"upserts": [{"match": "COFFEE BAR", "bucket": "coffee"}]})
    assert _cats(tc)["coffee"]["transactions"] == 2

    refused = tc.delete("/categories/coffee")
    assert refused.status_code == 409
    assert refused.json()["detail"]["usage"]["learned_rules"] == 1

    assert tc.delete("/categories/coffee?reassign_to=salary").status_code == 422  # wrong kind
    done = tc.delete("/categories/coffee?reassign_to=groceries").json()
    assert done["moved"] == {"transactions": 2, "learned_rules": 1}
    cats = {c["id"]: c for c in done["categories"]}
    assert "coffee" not in cats and cats["groceries"]["transactions"] == 3
    assert "coffee" not in (settings.config_dir / "rules.learned.yaml").read_text()
    load_config(settings.config_dir)


def test_remove_refused_while_a_hand_rule_targets_it(client):
    tc, settings = client
    tc.post("/categories", json={"label": "Coffee", "id": "coffee"})
    rules = settings.config_dir / "rules.yaml"
    data = yaml.safe_load(rules.read_text())
    data["rules"].append({"match": "COFFEE BAR", "bucket": "coffee"})
    rules.write_text(yaml.safe_dump(data))
    resp = tc.delete("/categories/coffee?reassign_to=groceries")
    assert resp.status_code == 409 and "rules.yaml" in resp.json()["detail"]["message"]


# --- reading data ---------------------------------------------------------

def test_export_lists_every_transaction_with_filters(client):
    tc, _ = client
    body = tc.get("/transactions/export").json()
    assert body["count"] == 6
    first = body["items"][0]
    assert {"id", "date", "account", "amount_pence", "description", "payee",
            "category", "reviewed"} <= set(first)
    assert tc.get("/transactions/export?category=groceries").json()["count"] == 1
    assert tc.get("/transactions/export?start=2026-05-02&end=2026-05-02").json()["count"] == 1


def test_payees_group_by_payee_and_direction(client):
    tc, _ = client
    items = tc.get("/payees").json()["items"]
    coffee = next(p for p in items if p["payee"] == "COFFEE BAR")
    assert (coffee["count"], coffee["kind"], coffee["total_pence"]) == (2, "outflow", -700)
    assert coffee["categories"] == {"uncategorised": 2}
    assert coffee["rules"] == [{"match": None, "count": 2}]
    cafe = next(p for p in items if p["payee"] == "FOREIGN CAFE")
    assert cafe["rules"] == [{"match": "FOREIGN CAFE", "count": 1}]
    # Largest absolute total first.
    assert abs(items[0]["total_pence"]) >= abs(items[-1]["total_pence"])


def test_rules_lists_hand_and_learned_with_stats(client):
    tc, _ = client
    tc.post("/rules/learned", json={"upserts": [{"match": "coffee bar", "bucket": "groceries"}]})
    rules = tc.get("/rules").json()["rules"]
    assert [(r["match"], r["source"], r["decides"]) for r in rules] == [
        ("FOREIGN CAFE", "hand", 1), ("COFFEE BAR", "learned", 2)]


# --- learned-rule batches ---------------------------------------------------

def test_preview_reports_changes_and_writes_nothing(client):
    tc, settings = client
    before = tc.get("/transactions/export").json()["items"]
    body = {"upserts": [{"match": "COFFEE BAR", "bucket": "groceries"},
                        {"match": "ACME", "bucket": "salary"}]}
    preview = tc.post("/rules/learned/preview", json=body).json()
    assert preview["summary"] == {"uncategorised -> groceries": 2, "uncategorised -> salary": 1}
    assert preview["queue"]["after"] == preview["queue"]["before"] - 3
    assert {c["rule"] for c in preview["changes"]} == {"COFFEE BAR", "ACME"}
    assert [r["decides"] for r in preview["rules"]] == [2, 1]
    assert tc.get("/transactions/export").json()["items"] == before
    assert not (settings.config_dir / "rules.learned.yaml").exists()


def test_apply_does_exactly_what_preview_said(client):
    tc, _ = client
    body = {"upserts": [{"match": "COFFEE BAR", "bucket": "groceries"}]}
    preview = tc.post("/rules/learned/preview", json=body).json()
    applied = tc.post("/rules/learned", json=body).json()
    assert applied == preview
    now = {t["id"]: t["category"] for t in tc.get("/transactions/export").json()["items"]}
    assert all(now[c["id"]] == c["to"] for c in preview["changes"])
    # Re-applying is a no-op.
    assert tc.post("/rules/learned", json=body).json()["changes"] == []


def test_batch_remove_returns_rows_to_queue(client):
    tc, _ = client
    tc.post("/rules/learned", json={"upserts": [{"match": "COFFEE BAR", "bucket": "groceries"}]})
    out = tc.post("/rules/learned", json={"remove": ["coffee bar"]}).json()
    assert out["summary"] == {"groceries -> uncategorised": 2}


def test_preview_shows_a_shadowed_rule(client):
    """A learned rule behind a hand rule for the same text decides nothing."""
    tc, _ = client
    preview = tc.post("/rules/learned/preview", json={
        "upserts": [{"match": "FOREIGN CAFE", "bucket": "bills"}]}).json()
    assert preview["changes"] == []
    assert preview["rules"][0]["decides"] == 0 and preview["rules"][0]["contains"] == 1


def test_batch_rejects_unknown_bucket_and_unknown_removal(client):
    tc, _ = client
    assert tc.post("/rules/learned/preview", json={
        "upserts": [{"match": "X", "bucket": "nope"}]}).status_code == 422
    assert tc.post("/rules/learned/preview", json={
        "upserts": [{"match": " ", "bucket": "bills"}]}).status_code == 422
    assert tc.post("/rules/learned", json={"remove": ["NOT THERE"]}).status_code == 404


def test_batch_never_touches_reviewed_rows(client):
    tc, _ = client
    coffee = next(i for i in tc.get("/review").json()["items"] if i["payee"] == "COFFEE BAR")
    tc.post(f"/review/{coffee['id']}", json={"bucket": "bills"})
    out = tc.post("/rules/learned", json={
        "upserts": [{"match": "COFFEE BAR", "bucket": "groceries"}]}).json()
    assert coffee["id"] not in {c["id"] for c in out["changes"]}
    assert out["summary"] == {"uncategorised -> groceries": 1}


def test_batch_rule_trailing_space_is_kept_and_respected(client):
    """A trailing space survives the API and limits the match: "GBR " cannot
    match "... LONDON GBR" (nothing follows GBR), while "GBR" does."""
    tc, settings = client
    spaced = tc.post("/rules/learned/preview", json={
        "upserts": [{"match": "GBR ", "bucket": "bills"}]}).json()
    assert spaced["rules"][0]["match"] == "GBR "
    assert spaced["rules"][0]["contains"] == 0 and spaced["changes"] == []
    bare = tc.post("/rules/learned/preview", json={
        "upserts": [{"match": "GBR", "bucket": "bills"}]}).json()
    assert bare["rules"][0]["decides"] > 0
    tc.post("/rules/learned", json={"upserts": [{"match": "COFFEE BAR ", "bucket": "groceries"}]})
    assert [r["match"] for r in tc.get("/rules").json()["rules"]
            if r["source"] == "learned"] == ["COFFEE BAR "]
    assert "'COFFEE BAR '" in (settings.config_dir / "rules.learned.yaml").read_text()


def test_batch_rejects_whitespace_only_match(client):
    tc, _ = client
    assert tc.post("/rules/learned/preview", json={
        "upserts": [{"match": "   ", "bucket": "bills"}]}).status_code == 422
