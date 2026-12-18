# SPDX-License-Identifier: MIT
"""Pages must not be served stale after an upgrade (Nix store mtimes are 1970)."""

from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from app import main
from app.static_files import fresh_file_response


@pytest.fixture
def client():
    return TestClient(main.app)


@pytest.mark.parametrize("path", ["/", "/static/upload.html", "/static/theme.css"])
def test_pages_must_be_rechecked_and_have_a_content_etag(client, path):
    r = client.get(path)
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-cache"
    assert "last-modified" not in r.headers
    again = client.get(path, headers={"If-None-Match": r.headers["etag"]})
    assert again.status_code == 304 and again.headers["cache-control"] == "no-cache"


def test_same_size_and_1970_mtime_still_gives_different_etags(tmp_path):
    """Starlette's own ETag is mtime+size, which can't tell these apart. (On
    Nix an upgrade serves files from a new store path, as here.)"""
    old, new = tmp_path / "v1" / "page.html", tmp_path / "v2" / "page.html"
    for f, text in ((old, "<p>old</p>"), (new, "<p>new</p>")):
        f.parent.mkdir()
        f.write_text(text)
        os.utime(f, (1, 1))
    assert fresh_file_response(old).headers["etag"] != fresh_file_response(new).headers["etag"]
