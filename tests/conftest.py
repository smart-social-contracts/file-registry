"""
Shared pytest fixtures for ic-file-registry integration tests.

Starts the local network (icp-cli, PocketIC), builds and deploys the canister once
per test session, then tears everything down.

Usage:
    pytest tests/test_integration.py -v
"""

import json
import os
import re
import subprocess
import tempfile

import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
CANISTER_NAME = "ic_file_registry"
DID_PATH = os.path.join(REPO_ROOT, "ic_file_registry.did")
# The identity icp deploys and calls as: FILE_REGISTRY_TEST_IDENTITY (e.g. anonymous), else icp's default.
IDENTITY_ARGS = (["--identity", os.environ["FILE_REGISTRY_TEST_IDENTITY"]]
                 if os.environ.get("FILE_REGISTRY_TEST_IDENTITY") else [])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _icp(args, cwd=REPO_ROOT, check=True, timeout=120, input=None):
    result = subprocess.run(
        ["icp"] + args,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
        input=input,
    )
    if check and result.returncode != 0:
        raise RuntimeError(
            f"icp {' '.join(args)} failed:\n"
            f"stdout: {result.stdout[-500:]}\n"
            f"stderr: {result.stderr[-500:]}"
        )
    return result


def candid_text(value):
    """``value`` as a Candid text literal (the JSON payloads hold quotes)."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def call_raw(method, arg, update=False):
    """Call a method with a Candid argument and return icp's Candid text reply."""
    # The argument goes through a file: a chunk is larger than one
    # command-line argument may be. The wasm carries no Candid interface, so
    # icp is given the .did to name the fields of a reply.
    with tempfile.NamedTemporaryFile("w", suffix=".txt") as f:
        f.write(arg)
        f.flush()
        cmd = ["canister", "call", CANISTER_NAME, method, "-e", "local",
               "--args-file", f.name, "--candid", DID_PATH] + IDENTITY_ARGS
        if not update:
            cmd.append("--query")
        return _icp(cmd).stdout


def call_canister(method, args=None, update=False):
    """Call a method that takes and returns JSON text; return the parsed reply."""
    arg = "()" if args is None else f"({candid_text(args)})"
    return _parse(call_raw(method, arg, update))


_TEXT_REPLY = re.compile(r'\(\s*"(.*)",?\s*\)', re.S)
_ESCAPE = re.compile(r"\\(u\{[0-9a-fA-F]+\}|.)", re.S)
_ESCAPED = {"n": "\n", "t": "\t", "r": "\r"}


def _unescape(match):
    escape = match.group(1)
    if escape.startswith("u{"):
        return chr(int(escape[2:-1], 16))
    return _ESCAPED.get(escape, escape)


def _parse(output):
    """A reply of one text, ("<json>",), as the JSON value it holds."""
    match = _TEXT_REPLY.fullmatch(output.strip())
    if not match:
        return output.strip()
    text = _ESCAPE.sub(_unescape, match.group(1))
    try:
        return json.loads(text)
    except ValueError:
        return text


# ---------------------------------------------------------------------------
# Session fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
def replica():
    """Start the project's local network (PocketIC) for the test session."""
    started = _icp(["network", "start", "-d"], timeout=300, check=False)
    # A network left running by an earlier session is fine; any other failure is not.
    if started.returncode != 0 and "is already running" not in started.stdout + started.stderr:
        pytest.fail(f"icp network start failed:\n{(started.stdout + started.stderr)[-1000:]}")

    yield "local"

    _icp(["network", "stop"], check=False)


@pytest.fixture(scope="session")
def canister(replica):
    """Build and deploy ic_file_registry once for the whole test session."""
    # Build WASM as a release does: on the pinned CPython template, with one hash seed (Makefile, build-backend)
    result = subprocess.run(
        ["make", "build-backend"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=600,
    )
    if result.returncode != 0:
        pytest.fail(f"Build failed:\n{result.stderr[-1000:]}")

    # Deploy
    # -e local: icp also reads the environment from ICP_ENVIRONMENT, which could name mainnet.
    _icp(["deploy", CANISTER_NAME, "-e", "local", "--yes"] + IDENTITY_ARGS, timeout=300)

    yield CANISTER_NAME
