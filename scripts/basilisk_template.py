#!/usr/bin/env python3
"""The CPython canister template the file registry is built on, pinned by sha256.

basilisk takes its template from a GitHub release asset and checks it only against a ``.sha256`` file beside it,
which that release does not carry. The builds here hand it a copy checked against TEMPLATE_SHA256 instead, as
``BASILISK_TEMPLATE_WASM``: basilisk builds on that path as it is when the file exists, and otherwise falls back to
its own download without saying so, so a build checks that the file is there first.

    export BASILISK_TEMPLATE_WASM="$(python3 scripts/basilisk_template.py)"

prints the path of the checked copy, fetching it into the cache first when it is not there. A copy that does not
match, fetched or cached, is refused.
"""

from __future__ import annotations

import hashlib
import os
import sys
import urllib.request
from pathlib import Path

# The ic-basilisk the registry is built with: the `ic-basilisk==` pin of requirements.txt (a test keeps them
# in step).
BASILISK_VERSION = "0.14.2"
TEMPLATE_NAME = "cpython_canister_template.wasm"
TEMPLATE_URL = (
    f"https://github.com/smart-social-contracts/basilisk/releases/download/v{BASILISK_VERSION}/"
    f"{TEMPLATE_NAME}"
)
# sha256 of that release's template, 5,029,124 bytes; GitHub reports the same digest for the asset. Change it only
# together with BASILISK_VERSION, from the new release's checksums.
TEMPLATE_SHA256 = "97f085cc38dc1ba2d848b65663929802f589ed50ee1e18bc476b7523e7a71e9b"


def cache_path() -> Path:
    """Where the checked copy is kept, by basilisk version, so that another pin never finds this one."""
    root = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return root / "file-registry" / "templates" / f"v{BASILISK_VERSION}" / TEMPLATE_NAME


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def check(path: Path) -> None:
    got = sha256(path)
    if got != TEMPLATE_SHA256:
        raise SystemExit(
            f"{path} has sha256 {got}, not the pinned {TEMPLATE_SHA256} of ic-basilisk "
            f"{BASILISK_VERSION}'s template: refusing to build on it. Delete it to fetch it again; if a "
            "fresh download does not match either, the published file has changed: stop and report it."
        )


def ensure(fetch=urllib.request.urlretrieve) -> Path:
    """The path of a copy that matches TEMPLATE_SHA256. A download lands under a temporary name and reaches the cache
    only once it matches."""
    dest = cache_path()
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        print(f"fetching {TEMPLATE_URL}", file=sys.stderr)
        fetch(TEMPLATE_URL, part)
        try:
            check(part)
        except SystemExit:
            part.unlink()
            raise
        part.replace(dest)
    check(dest)
    return dest


if __name__ == "__main__":
    print(ensure())
