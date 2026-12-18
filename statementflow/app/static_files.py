# SPDX-License-Identifier: MIT
"""Static files that browsers re-check before every use.

On NixOS the app is served from the Nix store, where every file's
modification time is 1 January 1970. Starlette sends that as Last-Modified
with no Cache-Control, so browsers judge the pages decades old, assume they
won't change, and keep using a cached copy after an upgrade. Starlette's
ETag is also built from mtime and size, so an edit that keeps a file's size
would look unchanged.

So every static response says ``Cache-Control: no-cache`` (re-check before
use), with an ETag hashed from the file's contents: an unchanged file is
still a cheap 304, and a changed one is always fetched.
"""

from __future__ import annotations

import hashlib
import os
from functools import lru_cache
from pathlib import Path

from starlette.datastructures import Headers
from starlette.responses import FileResponse, Response
from starlette.staticfiles import NotModifiedResponse, StaticFiles
from starlette.types import Scope

CACHE_CONTROL = "no-cache"


@lru_cache(maxsize=256)
def _content_etag(path: str, mtime_ns: int, size: int) -> str:
    """A quoted ETag from the file's bytes, cached per (path, mtime, size)."""
    digest = hashlib.blake2b(Path(path).read_bytes(), digest_size=16).hexdigest()
    return f'"{digest}"'


def fresh_file_response(path: str | os.PathLike, request_headers: Headers | None = None,
                        stat_result: os.stat_result | None = None,
                        status_code: int = 200) -> Response:
    stat_result = stat_result or os.stat(path)
    etag = _content_etag(str(path), stat_result.st_mtime_ns, stat_result.st_size)
    headers = {"etag": etag, "cache-control": CACHE_CONTROL}
    if request_headers is not None and etag in request_headers.get("if-none-match", ""):
        return NotModifiedResponse(Headers(headers))
    response = FileResponse(path, status_code=status_code, stat_result=stat_result)
    response.headers.update(headers)
    del response.headers["last-modified"]
    return response


class FreshStaticFiles(StaticFiles):
    def file_response(self, full_path, stat_result, scope: Scope, status_code: int = 200) -> Response:
        return fresh_file_response(full_path, Headers(scope=scope), stat_result, status_code)
