"""tests/access_table.md: every public method, called as every kind of caller, answers as the table says.

The table is the expected answer. Each cell runs on a fresh registry in a temporary directory: the method is called with
arguments that work for an allowed caller. "refused" means the reply is a permission error and nothing stored changed;
any other error fails the cell, because it would not show what the guard does.

Run with: pytest tests/test_access_table.py
"""

import ast
import base64
import hashlib
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TABLE = Path(__file__).with_name("access_table.md")
DID = ROOT / "ic_file_registry.did"
MAIN = ROOT / "src" / "main.py"
# Methods basilisk adds to every canister: they have a row, but main.py does not define them.
BUILT_INS = {"__get_candid_interface_tmp_hack"}

ANONYMOUS = "2vxsx-fae"
PRINCIPALS = {
    "anonymous": ANONYMOUS,
    "stranger": "stranger-principal",
    "publisher": "publisher-principal",
    "other publisher": "other-publisher-principal",
    "operator `*`": "operator-principal",
    "granter": "granter-principal",
    "approver": "approver-principal",
    "realm": "realm-backend-principal",
    "controller": "controller-principal",
}
TARGET = "ext/pkg/1.0.0"
OTHER = "ext/other/1.0.0"
NEW_OWNER = "2eqns-rmzes-7npxw-dxpw2-qdy2s-mw6ix-svdo2-oya7o-a6ldc-sqgwh-bqe"  # a principal in canonical text


# -- the canister, loaded as a plain module ----------------------------------------------------------------------------

class _Principal:
    def __init__(self, value):
        self._value = value

    def to_str(self):
        return self._value

    @staticmethod
    def from_str(value):
        return _Principal(value)


class _Ic:
    """The ``ic`` main.py sees: one caller at a time, a controller or not."""

    def __init__(self):
        self.caller_id, self.controller = ANONYMOUS, False

    def act_as(self, column):
        self.caller_id, self.controller = PRINCIPALS[column], column == "controller"

    def caller(self):
        return _Principal(self.caller_id)

    def is_controller(self, _principal):
        return self.controller

    def time(self):
        return 1_700_000_000_000_000_000

    def id(self):
        return _Principal("file-registry")


class _Generic:
    def __class_getitem__(cls, item):
        return cls


def _load_main():
    fake = type(sys)("basilisk")
    for name, value in {"blob": bytes, "nat16": int, "text": str, "Opt": _Generic, "Vec": _Generic,
                        "Principal": _Principal, "Record": object, "query": lambda f: f,
                        "update": lambda f: f, "post_upgrade": lambda f: f, "Duration": int}.items():
        setattr(fake, name, value)
    fake.ic = _Ic()
    saved = sys.modules.get("basilisk")
    sys.modules["basilisk"] = fake
    try:
        spec = importlib.util.spec_from_file_location("file_registry_access_main", MAIN)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        if saved is None:
            sys.modules.pop("basilisk", None)
        else:
            sys.modules["basilisk"] = saved
    return module


main = _load_main()
ic = main.ic


# -- the table ---------------------------------------------------------------------------------------------------------

def _table():
    """``(columns, {row: {column: cell}})`` from the Markdown table."""
    lines = [line.strip() for line in TABLE.read_text().splitlines() if line.strip().startswith("|")]
    header = [c.strip() for c in lines[0].strip("|").split("|")]
    columns = header[1:-1]  # between "method" and "notes"
    rows = {}
    for line in lines[2:]:
        cells = [c.strip() for c in line.strip("|").split("|")]
        rows[cells[0]] = dict(zip(columns, cells[1:-1]))
    return columns, rows


def _method_of(row):
    return row.split(" [", 1)[0]


def _did_methods():
    service = DID.read_text().split("service", 1)[1]
    return set(re.findall(r'^\s*"?([A-Za-z_][A-Za-z0-9_]*)"?\s*:\s*\(', service, re.M))


def _decorated_methods():
    tree = ast.parse(MAIN.read_text())
    return {
        node.name for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and any(getattr(d, "id", None) in ("query", "update") for d in node.decorator_list)
    }


COLUMNS, ROWS = _table()
OPEN = re.compile(r"^open (Q\d+): code (allows|refuses)$")


def _expected(cell):
    """What the code answers today: the cell itself, or for an open cell what the code does."""
    if cell in ("allowed", "refused", "invalid"):
        return cell
    found = OPEN.match(cell)
    assert found, f"unknown cell {cell!r}"
    return "allowed" if found.group(2) == "allows" else "refused"


# -- one registry per cell ---------------------------------------------------------------------------------------------

@pytest.fixture
def registry():
    root = tempfile.mkdtemp()
    saved = {name: getattr(main, name) for name in
             ("REGISTRY_DIR", "CHUNKS_DIR", "NAMESPACES_FILE", "ACL_FILE", "APPROVALS_FILE")}
    main.REGISTRY_DIR = root
    main.CHUNKS_DIR = os.path.join(root, "_chunks")
    main.NAMESPACES_FILE = os.path.join(root, "_namespaces.json")
    main.ACL_FILE = os.path.join(root, "_acl.json")
    main.APPROVALS_FILE = os.path.join(root, "_approvals.json")
    main._active_uploads.clear()
    _populate()
    yield root
    for name, value in saved.items():
        setattr(main, name, value)
    main._active_uploads.clear()
    shutil.rmtree(root, ignore_errors=True)


def _as(column, call):
    ic.act_as(column)
    return call()


def _ok(reply):
    assert "error" not in json.loads(reply), reply


def _store(namespace, path, content: bytes):
    return main.store_file(json.dumps({"namespace": namespace, "path": path,
                                       "content_b64": base64.b64encode(content).decode()}))


def _populate():
    """Two packages, the special ACL entries and an approval, each made by whoever does it for real."""
    # The publisher holds "ext/pkg" too, so the case that writes through it is refused for its name alone.
    for namespace, column in ((TARGET, "publisher"), ("ext/pkg", "publisher"),
                              (OTHER, "other publisher"),
                              ("*", "operator `*`"),
                              ("_granters", "granter"), ("_approvers", "approver")):
        _ok(_as("controller", lambda: main.grant_publish(json.dumps(
            {"namespace": namespace, "principal": PRINCIPALS[column]}))))
    manifest = json.dumps({"name": "pkg", "version": "1.0.0"}).encode()
    _ok(_as("publisher", lambda: _store(TARGET, "manifest.json", manifest)))
    _ok(_as("publisher", lambda: _store(TARGET, "backend/entry.py", b"print('one')\n")))
    _ok(_as("publisher", lambda: _store(TARGET, "backend/entry.py", b"print('two')\n")))
    _ok(_as("other publisher", lambda: _store(OTHER, "manifest.json", b'{"name": "other"}')))
    # The approver names the package digest it reviewed: the manifest alone, since the manifest sets no backend
    reviewed = "sha256:" + hashlib.sha256(
        ("realms-gos/package-digest 1\n" + f"manifest.json\t{hashlib.sha256(manifest).hexdigest()}\n").encode()
    ).hexdigest()
    _ok(_as("approver", lambda: main.set_namespace_approval(json.dumps(
        {"namespace": TARGET, "status": "approved", "digest": reviewed}))))


def _snapshot(root):
    """Everything the registry keeps: its files and the uploads in progress, with the hash of each so far."""
    files = {}
    for folder, _dirs, names in os.walk(root):
        for name in names:
            path = os.path.join(folder, name)
            with open(path, "rb") as f:
                files[os.path.relpath(path, root)] = hashlib.sha256(f.read()).hexdigest()
    uploads = {k: {**v, "staged": sorted(v["staged"]), "hash": v["hash"].hexdigest()}
               for k, v in main._active_uploads.items()}
    return files, json.dumps(uploads, sort_keys=True)


def _j(**kwargs):
    return json.dumps(kwargs)


def _b64(data: bytes):
    return base64.b64encode(data).decode()


def _http(method="GET"):
    return {"method": method, "url": f"/{TARGET}/manifest.json", "headers": [], "body": b""}


UPLOADERS = ("publisher", "operator `*`", "controller")  # the callers who may upload into TARGET


def _start_own_upload(column):
    """The caller's own upload of one chunk (a publisher's, for a caller who may not upload), which it finalizes."""
    starter = column if column in UPLOADERS else "publisher"
    _ok(_as(starter, lambda: main.store_file_chunk(
        _j(namespace=TARGET, path="big.wasm", chunk_index=0, total_chunks=1, data_b64=_b64(b"\0asm")))))


def _start_publishers_upload(total):
    """A publisher's upload, which the caller under test then goes on with: its chunk 1, or its finalize."""
    def start(_column):
        _ok(_as("publisher", lambda: main.store_file_chunk(
            _j(namespace=TARGET, path="big.wasm", chunk_index=0, total_chunks=total, data_b64=_b64(b"\0asm")))))
    return start


# Row -> (setup run before the caller acts, or None; the call that works for an allowed caller).
CALLS = {
    "list_namespaces": (None, lambda: main.list_namespaces()),
    "list_files": (None, lambda: main.list_files(_j(namespace=TARGET))),
    "get_file": (None, lambda: main.get_file(_j(namespace=TARGET, path="manifest.json"))),
    "get_file_size": (None, lambda: main.get_file_size(_j(namespace=TARGET, path="manifest.json"))),
    "get_file_chunk": (None, lambda: main.get_file_chunk(
        _j(namespace=TARGET, path="backend/entry.py", offset=0, length=8))),
    "get_file_size_icc": (None, lambda: main.get_file_size_icc(TARGET, "manifest.json")),
    "list_files_icc": (None, lambda: main.list_files_icc(TARGET)),
    "get_file_chunk_icc": (None, lambda: main.get_file_chunk_icc(TARGET, "backend/entry.py", "0", "8")),
    "list_extensions": (None, lambda: main.list_extensions()),
    "list_extensions_page": (None, lambda: main.list_extensions_page(_j(after=""))),
    "list_codices": (None, lambda: main.list_codices()),
    "list_codices_page": (None, lambda: main.list_codices_page(_j(after=""))),
    "latest_version": (None, lambda: main.latest_version(_j(category="ext", item_id="pkg"))),
    "get_extension_manifest": (None, lambda: main.get_extension_manifest(_j(ext_id="pkg", version="1.0.0"))),
    "get_stats": (None, lambda: main.get_stats()),
    "list_file_versions": (None, lambda: main.list_file_versions(_j(namespace=TARGET, path="backend/entry.py"))),
    "get_file_at_version": (None, lambda: main.get_file_at_version(
        _j(namespace=TARGET, path="backend/entry.py", version=1))),
    "get_acl": (None, lambda: main.get_acl()),
    "get_namespace_approval": (None, lambda: main.get_namespace_approval(_j(namespace=TARGET))),
    "get_namespace_approval_icc": (None, lambda: main.get_namespace_approval_icc(TARGET)),
    "store_file": (None, lambda: _store(TARGET, "new.txt", b"hello")),
    "store_file [registry records]": (None, lambda: _store(
        "", "_acl.json", json.dumps({"*": ["anyone"]}).encode())),
    "store_file [inside another namespace]": (None, lambda: _store("ext/pkg", "1.0.0/new.txt", b"hello")),
    "delete_file [registry records]": (None, lambda: main.delete_file(_j(namespace="", path="_acl.json"))),
    "store_file_chunk [registry records]": (None, lambda: main.store_file_chunk(
        _j(namespace="", path="_acl.json", chunk_index=0, total_chunks=1, data_b64=_b64(b"{}")))),
    "finalize_chunked_file [registry records]": (None, lambda: main.finalize_chunked_file(
        _j(namespace="", path="_acl.json"))),
    "delete_file": (None, lambda: main.delete_file(_j(namespace=TARGET, path="backend/entry.py"))),
    "update_namespace": (None, lambda: main.update_namespace(_j(namespace=TARGET, description="d"))),
    "delete_namespace": (None, lambda: main.delete_namespace(_j(namespace=TARGET))),
    "grant_publish": (None, lambda: main.grant_publish(
        _j(namespace="ext/pkg/2.0.0", principal=PRINCIPALS["publisher"]))),
    "set_namespace_approval": (None, lambda: main.set_namespace_approval(_j(namespace=TARGET, status="rejected"))),
    "revoke_publish": (None, lambda: main.revoke_publish(_j(namespace=TARGET, principal=PRINCIPALS["publisher"]))),
    "hand_over_package": (None, lambda: main.hand_over_package(
        _j(root="ext/pkg", **{"from": PRINCIPALS["publisher"], "to": NEW_OWNER}))),
    "get_publisher_usage": (None, lambda: main.get_publisher_usage(_j(principal=PRINCIPALS["publisher"]))),
    "set_publisher_limit": (None, lambda: main.set_publisher_limit(
        _j(principal=PRINCIPALS["publisher"], namespaces=300, bytes=200_000_000))),
    "store_file_chunk": (None, lambda: main.store_file_chunk(
        _j(namespace=TARGET, path="big.wasm", chunk_index=0, total_chunks=2, data_b64=_b64(b"\0asm")))),
    "store_file_chunk [another's upload]": (_start_publishers_upload(2), lambda: main.store_file_chunk(
        _j(namespace=TARGET, path="big.wasm", chunk_index=1, total_chunks=2, data_b64=_b64(b"more")))),
    "finalize_chunked_file": (_start_own_upload, lambda: main.finalize_chunked_file(
        _j(namespace=TARGET, path="big.wasm"))),
    "finalize_chunked_file [another's upload]": (_start_publishers_upload(1), lambda: main.finalize_chunked_file(
        _j(namespace=TARGET, path="big.wasm"))),
    "http_request": (None, lambda: main.http_request(_http())),
    "http_request_update": (None, lambda: main.http_request_update(_http())),
}


def _outcome(reply):
    """"allowed", "refused" (for lack of permission) or "invalid" (any other error, such as a name no file may have)."""
    if isinstance(reply, dict):  # an HTTP response
        return "allowed" if reply["status_code"] in (200, 204) else f"HTTP {reply['status_code']}"
    data = json.loads(reply)
    error = data.get("error") if isinstance(data, dict) else None
    if not error:
        return "allowed"
    return "refused" if str(error).startswith("Unauthorized") else "invalid"


CELLS = [(row, column) for row in ROWS if _method_of(row) not in BUILT_INS for column in COLUMNS]


@pytest.mark.parametrize("row,column", CELLS, ids=[f"{r}-{c}" for r, c in CELLS])
def test_the_method_answers_the_caller_as_the_table_says(registry, row, column):
    setup, call = CALLS[row]
    if setup:
        setup(column)
    before = _snapshot(registry)

    got = _as(column, call)

    outcome = _outcome(got)
    assert outcome == _expected(ROWS[row][column]), f"{row} as {column}: {got}"
    if outcome != "allowed":
        assert _snapshot(registry) == before, f"{row} as {column} was refused but changed what is stored"


def test_every_public_method_has_a_row_and_every_row_a_method():
    did = _did_methods()
    rows = {_method_of(row) for row in ROWS}
    assert did - rows == set(), "methods without a row"
    assert rows - did == set(), "rows without a method"
    assert _decorated_methods() | BUILT_INS == did, "main.py and the .did name different methods"
    assert set(CALLS) == {row for row in ROWS if _method_of(row) not in BUILT_INS}


def test_every_row_has_a_cell_for_every_caller_and_every_open_cell_a_question():
    assert COLUMNS == list(PRINCIPALS)
    questions = set(re.findall(r"^- \*\*(Q\d+)\.\*\*", TABLE.read_text(), re.M))
    for row, cells in ROWS.items():
        assert list(cells) == COLUMNS, row
        for cell in cells.values():
            found = OPEN.match(cell)
            assert cell in ("allowed", "refused", "invalid") or (found and found.group(1) in questions), (row, cell)
