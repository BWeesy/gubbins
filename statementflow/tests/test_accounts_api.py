# SPDX-License-Identifier: MIT
"""Adding and managing accounts in the app (accounts.learned.yaml). SYNTHETIC
data only."""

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
    (config_dir / "users.yaml").write_text(yaml.safe_dump({"users": [
        {"id": "alice", "name": "Alice"}, {"id": "bob", "name": "Bob"}]}))
    (config_dir / "accounts.yaml").write_text(yaml.safe_dump({"accounts": [
        {"id": "monzo-alice", "label": "Monzo", "bank": "monzo", "owners": ["alice"]},
    ]}))
    settings = Settings(db_path=tmp_path / "sf.db", config_dir=config_dir)
    app.dependency_overrides[get_settings] = lambda: settings
    tc = TestClient(app)
    tc.post("/upload", data={"account_id": "monzo-alice"},
            files={"file": ("m.csv", _FIXTURE.read_bytes(), "text/csv")})
    yield tc, settings
    app.dependency_overrides.clear()


def _accounts(tc):
    return {a["id"]: a for a in tc.get("/accounts").json()["accounts"]}


def _add(tc, **fields):
    body = {"label": "Regular Saver", "bank": "natwest", "owners": ["alice"], **fields}
    return tc.post("/accounts", json=body)


def test_list_shows_hand_accounts_with_owner_and_usage(client):
    tc, _ = client
    a = _accounts(tc)["monzo-alice"]
    assert a["source"] == "hand" and a["owner"] == "alice" and a["owners"] == ["alice"]
    assert a["transactions"] > 0 and a["first"] <= a["last"]


def test_options_list_loadable_banks_and_users(client):
    tc, _ = client
    opts = tc.get("/accounts/options").json()
    assert {"monzo", "natwest"} <= set(opts["banks"])
    assert "README" not in opts["banks"]
    assert opts["users"] == [{"id": "alice", "name": "Alice"}, {"id": "bob", "name": "Bob"}]


def test_add_account_writes_learned_file_and_is_usable_at_once(client):
    tc, settings = client
    hand_before = (settings.config_dir / "accounts.yaml").read_bytes()
    r = _add(tc, bank="monzo")
    assert r.status_code == 201
    assert r.json()["id"] == "regular-saver" and r.json()["source"] == "app"
    assert (settings.config_dir / "accounts.yaml").read_bytes() == hand_before
    assert "regular-saver" in load_config(settings.config_dir).accounts
    # Uploading to the new account works straight away.
    up = tc.post("/upload", data={"account_id": "regular-saver"},
                 files={"file": ("m.csv", _FIXTURE.read_bytes(), "text/csv")})
    assert up.status_code == 200, up.text
    assert _accounts(tc)["regular-saver"]["transactions"] > 0


def test_two_owners_make_a_joint_account(client):
    tc, _ = client
    r = _add(tc, label="Joint Saver", owners=["alice", "bob"], id="joint-saver")
    assert r.status_code == 201 and r.json()["owner"] == "joint"


def test_opening_balance_is_stored_and_can_be_cleared(client):
    tc, _ = client
    r = _add(tc, opening_balance=12345, as_of="2026-01-01")
    assert (r.json()["opening_balance"], r.json()["as_of"]) == (12345, "2026-01-01")
    r = tc.patch("/accounts/regular-saver", json={"opening_balance": None, "as_of": None})
    assert r.status_code == 200
    assert r.json().get("opening_balance") is None and r.json()["as_of"] is None
    assert r.json()["label"] == "Regular Saver"  # fields not sent are kept


@pytest.mark.parametrize("fields, needle", [
    ({"bank": "nosuchbank"}, "unknown bank"),
    ({"owners": ["carol"]}, "not a known user"),
    ({"owners": []}, "no owners"),
    ({"owners": ["alice", "alice"]}, "owner twice"),
    ({"id": "monzo-alice"}, "duplicate account id"),
    ({"label": "   "}, "label is required"),
    ({"as_of": "1st Jan"}, "YYYY-MM-DD"),
])
def test_add_rejects_what_the_loader_would(client, fields, needle):
    tc, settings = client
    r = _add(tc, **fields)
    assert r.status_code == 422 and needle in r.json()["detail"]
    assert not (settings.config_dir / "accounts.learned.yaml").exists()


def test_edit_app_account(client):
    tc, _ = client
    _add(tc)
    r = tc.patch("/accounts/regular-saver", json={"label": "Saver", "owners": ["alice", "bob"]})
    assert r.status_code == 200
    assert (r.json()["label"], r.json()["owner"], r.json()["bank"]) == ("Saver", "joint", "natwest")
    assert tc.patch("/accounts/regular-saver", json={"bank": "nosuchbank"}).status_code == 422


def test_hand_accounts_are_read_only_here(client):
    tc, _ = client
    assert tc.patch("/accounts/monzo-alice", json={"label": "X"}).status_code == 409
    assert tc.delete("/accounts/monzo-alice").status_code == 409
    assert tc.patch("/accounts/nope", json={"label": "X"}).status_code == 404
    assert tc.delete("/accounts/nope").status_code == 404


def test_remove_unused_app_account(client):
    tc, _ = client
    _add(tc)
    r = tc.delete("/accounts/regular-saver")
    assert r.status_code == 200 and "regular-saver" not in _accounts(tc)


def test_remove_refuses_an_account_with_transactions(client):
    tc, _ = client
    _add(tc, bank="monzo")
    tc.post("/upload", data={"account_id": "regular-saver"},
            files={"file": ("m.csv", _FIXTURE.read_bytes(), "text/csv")})
    r = tc.delete("/accounts/regular-saver")
    assert r.status_code == 409 and "transaction" in r.json()["detail"]


def test_remove_refuses_an_account_a_known_destination_points_at(client):
    tc, settings = client
    _add(tc)
    (settings.config_dir / "rules.yaml").write_text(yaml.safe_dump({"known_destinations": [
        {"match": "TO SAVER", "account_id": "regular-saver"}]}))
    r = tc.delete("/accounts/regular-saver")
    assert r.status_code == 409 and "TO SAVER" in r.json()["detail"]


def test_loader_rejects_a_learned_account_that_clashes_with_a_hand_one(tmp_path):
    (tmp_path / "users.yaml").write_text(yaml.safe_dump({"users": [{"id": "alice", "name": "A"}]}))
    entry = {"id": "x", "label": "X", "bank": "monzo", "owners": ["alice"]}
    (tmp_path / "accounts.yaml").write_text(yaml.safe_dump({"accounts": [entry]}))
    (tmp_path / "accounts.learned.yaml").write_text(yaml.safe_dump({"accounts": [entry]}))
    with pytest.raises(ValueError, match="duplicate account id"):
        load_config(tmp_path)
