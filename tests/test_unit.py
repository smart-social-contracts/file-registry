"""
Unit tests for ic-file-registry pure helper functions.

These tests mock basilisk imports so no canister or local network is needed.
Run with: pytest tests/test_unit.py -v
"""

import base64
import hashlib
import json
import os
import sys
import tempfile
import unittest


# ---------------------------------------------------------------------------
# Mock basilisk before importing src/main.py
# ---------------------------------------------------------------------------

class _FakeRecord:
    pass

class _Subscriptable:
    """Fake generic type that supports [] syntax in class bodies."""
    def __class_getitem__(cls, item):
        return cls

class _FakePrincipal:
    def __init__(self, value: str):
        self._value = value

    def to_str(self):
        return self._value

    @staticmethod
    def from_str(s):
        return _FakePrincipal(s)


class _MockIc:
    def __init__(self):
        self._caller = "aaaaa-aa"
        self._is_controller = False

    def set_caller(self, principal: str):
        self._caller = principal

    def set_controller(self, is_controller: bool):
        self._is_controller = is_controller

    def caller(self):
        return _FakePrincipal(self._caller)

    def is_controller(self, p):
        return self._is_controller

    def time(self):
        return 1_700_000_000_000_000_000

    printed = []  # what the canister would log, in order

    def print(self, text):
        self.printed.append(str(text))

    def id(self):
        return _FakePrincipal(self._caller)


_mock_ic = _MockIc()

_mock_basilisk = type(sys)("basilisk")
_mock_basilisk.blob = bytes
_mock_basilisk.ic = _mock_ic
_mock_basilisk.nat16 = int
_mock_basilisk.Opt = _Subscriptable
_mock_basilisk.Principal = _FakePrincipal
_mock_basilisk.query = lambda f: f
_mock_basilisk.Record = _FakeRecord
_mock_basilisk.text = str
_mock_basilisk.update = lambda f: f
_mock_basilisk.post_upgrade = lambda f: f
_mock_basilisk.Duration = int
_mock_basilisk.Vec = _Subscriptable

sys.modules["basilisk"] = _mock_basilisk


# ---------------------------------------------------------------------------
# Load the module under test
# ---------------------------------------------------------------------------

import importlib.util

_SRC = os.path.join(os.path.dirname(__file__), "..", "src", "main.py")
_spec = importlib.util.spec_from_file_location("registry_main", _SRC)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

# Re-export for convenience
_guess_content_type = _mod._guess_content_type
_file_path = _mod._file_path
_meta_path = _mod._meta_path
_chunk_file_path = _mod._chunk_file_path
_http_response = _mod._http_response
_load_approvals = _mod._load_approvals
_save_approvals = _mod._save_approvals
_current_file_hashes = _mod._current_file_hashes
_content_matches = _mod._content_matches
_approval_get_payload = _mod._approval_get_payload
APPROVALS_FILE = _mod.APPROVALS_FILE
_load_namespaces = _mod._load_namespaces
_save_namespaces = _mod._save_namespaces
_load_meta = _mod._load_meta
_save_meta = _mod._save_meta
_load_acl = _mod._load_acl
_save_acl = _mod._save_acl
_require_publisher = _mod._require_publisher
store_file = _mod.store_file
ANONYMOUS_PRINCIPAL = _mod.ANONYMOUS_PRINCIPAL
REGISTRY_DIR = _mod.REGISTRY_DIR
CHUNKS_DIR = _mod.CHUNKS_DIR
NAMESPACES_FILE = _mod.NAMESPACES_FILE
ACL_FILE = _mod.ACL_FILE


# ---------------------------------------------------------------------------
# Test: _guess_content_type
# ---------------------------------------------------------------------------

class TestGuessContentType(unittest.TestCase):

    def test_python(self):
        self.assertEqual(_guess_content_type("entry.py"), "text/plain")

    def test_javascript(self):
        self.assertEqual(_guess_content_type("main.js"), "application/javascript")
        self.assertEqual(_guess_content_type("module.mjs"), "application/javascript")

    def test_json(self):
        self.assertEqual(_guess_content_type("manifest.json"), "application/json")

    def test_wasm(self):
        self.assertEqual(_guess_content_type("canister.wasm"), "application/wasm")

    def test_html(self):
        self.assertEqual(_guess_content_type("index.html"), "text/html")

    def test_css(self):
        self.assertEqual(_guess_content_type("styles.css"), "text/css")

    def test_markdown(self):
        self.assertEqual(_guess_content_type("README.md"), "text/markdown")

    def test_svg(self):
        self.assertEqual(_guess_content_type("icon.svg"), "image/svg+xml")

    def test_png(self):
        self.assertEqual(_guess_content_type("logo.png"), "image/png")

    def test_jpeg(self):
        self.assertEqual(_guess_content_type("photo.jpg"), "image/jpeg")
        self.assertEqual(_guess_content_type("photo.jpeg"), "image/jpeg")

    def test_yaml(self):
        self.assertEqual(_guess_content_type("config.yaml"), "text/plain")
        self.assertEqual(_guess_content_type("config.yml"), "text/plain")

    def test_toml(self):
        self.assertEqual(_guess_content_type("Cargo.toml"), "text/plain")

    def test_unknown_extension(self):
        self.assertEqual(_guess_content_type("binary.xyz"), "application/octet-stream")

    def test_no_extension(self):
        self.assertEqual(_guess_content_type("Makefile"), "application/octet-stream")

    def test_nested_path(self):
        self.assertEqual(_guess_content_type("deep/nested/entry.py"), "text/plain")


# ---------------------------------------------------------------------------
# Test: path construction helpers
# ---------------------------------------------------------------------------

class TestPathHelpers(unittest.TestCase):

    def test_file_path_simple(self):
        result = _file_path("extensions", "entry.py")
        self.assertEqual(result, f"{REGISTRY_DIR}/extensions/entry.py")

    def test_file_path_strips_leading_slash(self):
        result = _file_path("extensions", "/entry.py")
        self.assertEqual(result, f"{REGISTRY_DIR}/extensions/entry.py")

    def test_file_path_nested(self):
        result = _file_path("extensions", "hello_world/v0.1/entry.py")
        self.assertEqual(result, f"{REGISTRY_DIR}/extensions/hello_world/v0.1/entry.py")

    def test_meta_path(self):
        result = _meta_path("extensions")
        self.assertEqual(result, f"{REGISTRY_DIR}/extensions/_meta.json")

    def test_chunk_file_path(self):
        result = _chunk_file_path("ext/hello_world/1.0.0", "backend/entry.py", 0)
        self.assertEqual(os.path.dirname(result), CHUNKS_DIR)  # directly in _chunks, whatever the namespace
        self.assertTrue(result.endswith("_0000"))

    def test_different_uploads_never_share_a_staging_file(self):
        # "a" + "b/c" and "a__b" + "c" both made "a__b__c" when the name was built from the parts.
        pairs = [("a", "b/c"), ("a__b", "c"), ("a/b", "c"), ("ext/x/1.0.0", "y")]
        self.assertEqual(len({_chunk_file_path(ns, p, 0) for ns, p in pairs}), len(pairs))
        self.assertEqual(len({_mod._assembly_path(ns, p) for ns, p in pairs}), len(pairs))

    def test_chunk_file_path_index_padding(self):
        p0 = _chunk_file_path("ns", "file.bin", 0)
        p9 = _chunk_file_path("ns", "file.bin", 9)
        p99 = _chunk_file_path("ns", "file.bin", 99)
        self.assertIn("0000", p0)
        self.assertIn("0009", p9)
        self.assertIn("0099", p99)


class TestApprovalHelpers(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self._orig_reg_dir = _mod.REGISTRY_DIR
        self._orig_approvals_file = _mod.APPROVALS_FILE
        self._orig_chunks_dir = _mod.CHUNKS_DIR
        _mod.REGISTRY_DIR = self.tmpdir
        _mod.APPROVALS_FILE = os.path.join(self.tmpdir, "_approvals.json")
        _mod.CHUNKS_DIR = os.path.join(self.tmpdir, "_chunks")

    def tearDown(self):
        _mod.REGISTRY_DIR = self._orig_reg_dir
        _mod.APPROVALS_FILE = self._orig_approvals_file
        _mod.CHUNKS_DIR = self._orig_chunks_dir

    def test_unapproved_namespace_payload(self):
        payload = _approval_get_payload("extensions", None)
        self.assertEqual(payload["approved"], False)
        self.assertEqual(payload["status"], "unapproved")

    def test_approved_payload_requires_matching_hashes_and_versions(self):
        _save_meta("extensions", {
            "files": {
                "entry.py": {"sha256": "abc123", "size": 1, "current_version": 2},
            },
        })
        record = {
            "status": "approved",
            "approver": "marketplace-principal",
            "approved_at": 123,
            "file_hashes": {"entry.py": "abc123"},
            "file_versions": {"entry.py": 2},
        }
        payload = _approval_get_payload("extensions", record)
        self.assertTrue(payload["approved"])
        self.assertTrue(payload["content_matches"])
        self.assertEqual(payload["approver"], "marketplace-principal")

    def test_stale_approval_not_effective(self):
        _save_meta("extensions", {
            "files": {
                "entry.py": {"sha256": "changed", "size": 1, "current_version": 1},
            },
        })
        record = {
            "status": "approved",
            "approver": "marketplace-principal",
            "approved_at": 123,
            "file_hashes": {"entry.py": "abc123"},
            "file_versions": {"entry.py": 1},
        }
        payload = _approval_get_payload("extensions", record)
        self.assertFalse(payload["approved"])
        self.assertFalse(payload["content_matches"])
        self.assertEqual(payload["status"], "approved")

    def test_an_approval_recorded_without_versions_is_not_approved(self):
        _save_meta("extensions", {"files": {"entry.py": {"sha256": "abc123", "size": 1, "current_version": 1}}})
        record = {"status": "approved", "approver": "m", "approved_at": 1, "file_hashes": {"entry.py": "abc123"}}
        self.assertFalse(_approval_get_payload("extensions", record)["approved"])

    def test_save_and_load_approvals(self):
        data = {"extensions": {"status": "approved", "file_hashes": {"entry.py": "abc"}}}
        _save_approvals(data)
        self.assertEqual(_load_approvals(), data)


# ---------------------------------------------------------------------------
# Test: _http_response helper
# ---------------------------------------------------------------------------

class TestNamespacesIO(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self._orig_ns_file = _mod.NAMESPACES_FILE
        self._orig_reg_dir = _mod.REGISTRY_DIR
        self._orig_chunks_dir = _mod.CHUNKS_DIR
        _mod.NAMESPACES_FILE = os.path.join(self.tmpdir, "_namespaces.json")
        _mod.REGISTRY_DIR = self.tmpdir
        _mod.CHUNKS_DIR = os.path.join(self.tmpdir, "_chunks")

    def tearDown(self):
        _mod.NAMESPACES_FILE = self._orig_ns_file
        _mod.REGISTRY_DIR = self._orig_reg_dir
        _mod.CHUNKS_DIR = self._orig_chunks_dir

    def test_load_missing_file_returns_empty(self):
        result = _load_namespaces()
        self.assertEqual(result, {})

    def test_save_and_load(self):
        data = {"extensions": {"namespace": "extensions", "created": 0, "owner": "x", "description": ""}}
        _save_namespaces(data)
        result = _load_namespaces()
        self.assertEqual(result, data)

    def test_corrupted_file_returns_empty(self):
        path = os.path.join(self.tmpdir, "_namespaces.json")
        with open(path, "w") as f:
            f.write("not valid json {{{")
        result = _load_namespaces()
        self.assertEqual(result, {})


class TestMetaIO(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self._orig_reg_dir = _mod.REGISTRY_DIR
        _mod.REGISTRY_DIR = self.tmpdir

    def tearDown(self):
        _mod.REGISTRY_DIR = self._orig_reg_dir

    def test_load_missing_meta_returns_empty(self):
        result = _load_meta("nonexistent_namespace")
        self.assertEqual(result, {"files": {}})

    def test_save_and_load_meta(self):
        meta = {
            "files": {
                "entry.py": {"size": 100, "content_type": "text/plain", "sha256": "abc", "updated": 0}
            }
        }
        _save_meta("extensions", meta)
        result = _load_meta("extensions")
        self.assertEqual(result, meta)

    def test_meta_creates_namespace_dir(self):
        _save_meta("new_ns", {"files": {}})
        ns_dir = os.path.join(self.tmpdir, "new_ns")
        self.assertTrue(os.path.isdir(ns_dir))


class TestAclIO(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self._orig_acl_file = _mod.ACL_FILE
        self._orig_reg_dir = _mod.REGISTRY_DIR
        self._orig_chunks_dir = _mod.CHUNKS_DIR
        _mod.ACL_FILE = os.path.join(self.tmpdir, "_acl.json")
        _mod.REGISTRY_DIR = self.tmpdir
        _mod.CHUNKS_DIR = os.path.join(self.tmpdir, "_chunks")

    def tearDown(self):
        _mod.ACL_FILE = self._orig_acl_file
        _mod.REGISTRY_DIR = self._orig_reg_dir
        _mod.CHUNKS_DIR = self._orig_chunks_dir

    def test_load_missing_acl_returns_empty(self):
        result = _load_acl()
        self.assertEqual(result, {})

    def test_save_and_load_acl(self):
        acl = {"extensions": ["principal-abc", "principal-xyz"]}
        _save_acl(acl)
        result = _load_acl()
        self.assertEqual(result, acl)


class TestPublisherAcl(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self._orig_ns_file = _mod.NAMESPACES_FILE
        self._orig_acl_file = _mod.ACL_FILE
        self._orig_reg_dir = _mod.REGISTRY_DIR
        self._orig_chunks_dir = _mod.CHUNKS_DIR
        _mod.NAMESPACES_FILE = os.path.join(self.tmpdir, "_namespaces.json")
        _mod.ACL_FILE = os.path.join(self.tmpdir, "_acl.json")
        _mod.REGISTRY_DIR = self.tmpdir
        _mod.CHUNKS_DIR = os.path.join(self.tmpdir, "_chunks")
        _mock_ic.set_controller(False)
        _mock_ic.set_caller("user-principal-1")

    def tearDown(self):
        _mod.NAMESPACES_FILE = self._orig_ns_file
        _mod.ACL_FILE = self._orig_acl_file
        _mod.REGISTRY_DIR = self._orig_reg_dir
        _mod.CHUNKS_DIR = self._orig_chunks_dir
        _mock_ic.set_controller(False)
        _mock_ic.set_caller("aaaaa-aa")

    def _denied(self, namespace: str):
        err = _require_publisher(namespace)
        self.assertIsNotNone(err)
        self.assertIn("Unauthorized", json.loads(err)["error"])

    def test_controller_bypass(self):
        _mock_ic.set_controller(True)
        self.assertIsNone(_require_publisher("any_ns"))

    def test_anonymous_denied(self):
        _mock_ic.set_caller(ANONYMOUS_PRINCIPAL)
        self._denied("brand_new_ns")

    def test_unknown_principal_denied_on_existing_namespace(self):
        _save_namespaces({
            "existing_ns": {
                "namespace": "existing_ns",
                "created": 0,
                "owner": "controller",
                "description": "",
            }
        })
        self._denied("existing_ns")
        self.assertEqual(_load_acl(), {})

    def test_explicitly_granted_principal_allowed(self):
        _save_acl({"existing_ns": ["user-principal-1"]})
        self.assertIsNone(_require_publisher("existing_ns"))

    def test_wildcard_grant_covers_every_namespace(self):
        _save_acl({"*": ["user-principal-1"]})
        self.assertIsNone(_require_publisher("ext/x/1.0.0"))
        self.assertIsNone(_require_publisher("codex/y/main"))
        self.assertEqual(_load_acl(), {"*": ["user-principal-1"]})

    def test_wildcard_grant_is_per_principal(self):
        _save_acl({"*": ["someone-else"]})
        self._denied("ext/x/1.0.0")

    def _store(self, namespace: str) -> dict:
        return json.loads(store_file(json.dumps({
            "namespace": namespace,
            "path": "manifest.json",
            "content_b64": base64.b64encode(b"{}").decode(),
        })))

    def test_first_upload_does_not_make_the_caller_a_publisher(self):
        self.assertIn("Unauthorized", self._store("ext/voting/99.0.0")["error"])
        self.assertEqual(_load_acl(), {})
        self.assertEqual(_load_namespaces(), {})

    def test_granted_publisher_can_store(self):
        _save_acl({"ext/voting/1.0.0": ["user-principal-1"]})
        self.assertTrue(self._store("ext/voting/1.0.0")["ok"])


# ---------------------------------------------------------------------------
# Test: an approval ends with any write; replies say who computed a hash
# ---------------------------------------------------------------------------

class TestApprovalEndsWithAWrite(unittest.TestCase):

    NS = "extensions"
    APPROVED = b"print('approved')\n"

    def setUp(self):
        TestPublisherAcl.setUp(self)
        self._orig_approvals_file = _mod.APPROVALS_FILE
        _mod.APPROVALS_FILE = os.path.join(self.tmpdir, "_approvals.json")
        _mod._active_uploads.clear()
        _save_acl({self.NS: ["user-principal-1"], _mod.APPROVERS_NAMESPACE: ["approver-principal"]})
        self._store(self.APPROVED)
        self._approve()
        self.assertTrue(self._approved())
        _mock_ic.set_caller("user-principal-1")

    def _approve(self):
        """Approved by a controller: a namespace that is no package has no digest for an approver to name."""
        _mock_ic.set_caller("approver-principal")
        _mock_ic.set_controller(True)
        reply = json.loads(_mod.set_namespace_approval(json.dumps({"namespace": self.NS, "status": "approved"})))
        _mock_ic.set_controller(False)
        self.assertTrue(reply["ok"], reply)

    def tearDown(self):
        _mod.APPROVALS_FILE = self._orig_approvals_file
        _mod._active_uploads.clear()
        TestPublisherAcl.tearDown(self)

    def _store(self, content):
        return json.loads(store_file(json.dumps({
            "namespace": self.NS, "path": "entry.py", "content_b64": base64.b64encode(content).decode(),
        })))

    def _approved(self):
        return json.loads(_mod.get_namespace_approval(json.dumps({"namespace": self.NS})))["approved"]

    def _chunked(self, content, stated_sha256):
        _mod.store_file_chunk(json.dumps({
            "namespace": self.NS, "path": "entry.py", "chunk_index": 0, "total_chunks": 1,
            "data_b64": base64.b64encode(content).decode(),
        }))
        return json.loads(_mod.finalize_chunked_file(json.dumps({
            "namespace": self.NS, "path": "entry.py", "sha256": stated_sha256,
        })))

    def test_a_chunked_upload_stating_a_hash_its_bytes_do_not_have_stores_nothing(self):
        replaced, stated = b"print('replaced')\n", hashlib.sha256(self.APPROVED).hexdigest()
        reply = self._chunked(replaced, stated)
        self.assertIn(f"is {hashlib.sha256(replaced).hexdigest()}, not the {stated} stated; nothing was stored",
                      reply["error"])
        got = json.loads(_mod.get_file(json.dumps({"namespace": self.NS, "path": "entry.py"})))
        self.assertEqual(base64.b64decode(got["content_b64"]), self.APPROVED)
        self.assertTrue(self._approved())

    def test_a_chunked_upload_of_the_approved_bytes_ends_the_approval(self):
        reply = self._chunked(self.APPROVED, hashlib.sha256(self.APPROVED).hexdigest().upper())
        self.assertTrue(reply["ok"], reply)
        self.assertFalse(self._approved())

    def test_a_write_of_the_same_bytes_ends_the_approval(self):
        self.assertTrue(self._store(self.APPROVED)["ok"])
        self.assertFalse(self._approved())

    def test_delete_then_upload_again_ends_the_approval(self):
        self.assertTrue(json.loads(_mod.delete_file(json.dumps({"namespace": self.NS, "path": "entry.py"})))["ok"])
        self.assertFalse(self._approved())
        self.assertTrue(self._chunked(self.APPROVED, "")["ok"])
        self.assertFalse(self._approved())

    def test_deleting_the_namespace_ends_the_approval_for_a_namespace_of_the_same_name(self):
        _mock_ic.set_controller(True)
        self.assertTrue(json.loads(_mod.delete_namespace(json.dumps({"namespace": self.NS})))["ok"])
        self.assertTrue(self._store(self.APPROVED)["ok"])
        payload = json.loads(_mod.get_namespace_approval(json.dumps({"namespace": self.NS})))
        self.assertFalse(payload["approved"])
        self.assertEqual(payload["status"], "ended")

    def test_a_chunk_alone_changes_no_file_and_keeps_the_approval(self):
        _mod.store_file_chunk(json.dumps({
            "namespace": self.NS, "path": "entry.py", "chunk_index": 0, "total_chunks": 2,
            "data_b64": base64.b64encode(b"half").decode(),
        }))
        self.assertTrue(self._approved())

    def test_only_a_new_approval_brings_an_ended_one_back(self):
        self.assertTrue(self._store(b"print('new')\n")["ok"])
        self.assertFalse(self._approved())
        self.assertTrue(self._store(self.APPROVED)["ok"])  # the approved bytes again: still ended
        self.assertFalse(self._approved())
        self._approve()
        self.assertTrue(self._approved())

    def test_two_uploads_never_share_their_progress(self):
        _mock_ic.set_controller(True)

        def chunk(namespace, path, index, total):
            return json.loads(_mod.store_file_chunk(json.dumps({
                "namespace": namespace, "path": path, "chunk_index": index, "total_chunks": total,
                "data_b64": base64.b64encode(b"part").decode(),
            })))

        chunk("a", "b/c", 0, 2)
        chunk("a/b", "c", 0, 1)
        reply = json.loads(_mod.finalize_chunked_file(json.dumps({"namespace": "a", "path": "b/c"})))
        self.assertIn("Incomplete upload", reply.get("error", ""))

    def test_a_chunked_upload_works_into_a_package_namespace(self):
        _mock_ic.set_controller(True)
        _mod.store_file_chunk(json.dumps({
            "namespace": "ext/hello/1.0.0", "path": "backend/big.bin", "chunk_index": 0, "total_chunks": 1,
            "data_b64": base64.b64encode(b"\0asm").decode(),
        }))
        reply = json.loads(_mod.finalize_chunked_file(json.dumps({"namespace": "ext/hello/1.0.0",
                                                                   "path": "backend/big.bin"})))
        self.assertTrue(reply["ok"], reply)
        got = json.loads(_mod.get_file(json.dumps({"namespace": "ext/hello/1.0.0", "path": "backend/big.bin"})))
        self.assertEqual(base64.b64decode(got["content_b64"]), b"\0asm")

    def test_replies_say_who_computed_the_hash(self):
        self.assertEqual(self._store(b"one")["sha256_source"], "registry")
        two = self._chunked(b"two", "")
        self.assertEqual((two["sha256"], two["sha256_source"]), (hashlib.sha256(b"two").hexdigest(), "registry"))
        meta = _load_meta(self.NS)  # as a chunked upload from before the registry hashed chunks left its record
        meta["files"]["entry.py"].update(sha256="stated", sha256_source="uploader")
        _save_meta(self.NS, meta)
        listed = json.loads(_mod.list_files(json.dumps({"namespace": self.NS})))
        self.assertEqual([(f["sha256"], f["sha256_source"]) for f in listed], [("stated", "uploader")])
        size = json.loads(_mod.get_file_size(json.dumps({"namespace": self.NS, "path": "entry.py"})))
        self.assertEqual(size["sha256_source"], "uploader")
        versions = json.loads(_mod.list_file_versions(json.dumps({"namespace": self.NS, "path": "entry.py"})))
        self.assertEqual([v["sha256_source"] for v in versions], ["registry", "registry", "uploader"])

    def test_a_record_written_before_the_source_was_kept_says_unknown(self):
        meta = _load_meta(self.NS)
        del meta["files"]["entry.py"]["sha256_source"]
        _save_meta(self.NS, meta)
        listed = json.loads(_mod.list_files(json.dumps({"namespace": self.NS})))
        self.assertEqual(listed[0]["sha256_source"], "unknown")


# ---------------------------------------------------------------------------
# Test: where a file may be written
# ---------------------------------------------------------------------------

class TestWriteTargets(unittest.TestCase):
    """Writes stay inside one namespace's own folder, away from the registry's records."""

    def setUp(self):
        TestPublisherAcl.setUp(self)
        _mock_ic.set_controller(True)  # a controller passes every permission check: only the name can refuse

    def tearDown(self):
        TestPublisherAcl.tearDown(self)

    def _store(self, namespace, path, content=b"x"):
        return json.loads(store_file(json.dumps({
            "namespace": namespace, "path": path, "content_b64": base64.b64encode(content).decode(),
        })))

    def _refused(self, reply):
        self.assertIn("error", reply)
        self.assertNotIn("Unauthorized", reply["error"])

    def _registry_files(self):
        found = {}
        for folder, _dirs, names in os.walk(self.tmpdir):
            for name in names:
                with open(os.path.join(folder, name), "rb") as f:
                    found[os.path.relpath(os.path.join(folder, name), self.tmpdir)] = f.read()
        return found

    def test_the_registry_records_cannot_be_written_as_files(self):
        _save_acl({"ext/a/1.0.0": ["someone"]})
        before = self._registry_files()
        for namespace, path in (("", "_acl.json"), ("_chunks", "x"), ("_approvers", "x"), ("_x", "y")):
            self._refused(self._store(namespace, path, b'{"*": ["anyone"]}'))
        self.assertEqual(self._registry_files(), before)

    def test_a_namespace_needs_plain_segments(self):
        for namespace in ("/ext/a/1.0.0", "ext/a/1.0.0/", "ext//a", "ext/./a", "ext/../_chunks", ".."):
            self._refused(self._store(namespace, "manifest.json"))
        self.assertEqual(_load_namespaces(), {})

    def test_a_path_needs_plain_segments_and_no_registry_name(self):
        for path in ("../_acl.json", "a/../b", "./a", "a//b", "a/", "_meta.json", "__versions/manifest.json/v1"):
            self._refused(self._store("ext/a/1.0.0", path))
        self.assertEqual(_load_namespaces(), {})

    def test_names_of_built_websites_and_python_packages_stay_allowed(self):
        for path in ("_app/immutable/start.js", "pkg/__init__.py", "a/_meta.json.txt", "x/__versions_y/z"):
            self.assertTrue(self._store("frontend/site/1.0.0", path)["ok"], path)

    def test_a_new_file_takes_no_name_of_the_registrys_records_at_any_depth(self):
        for path in ("a/_meta.json", "1.0.1/_meta.json", "x/__versions/y", "a/b/__versions"):
            self._refused(self._store("frontend/site/1.0.0", path))
            self._refused(json.loads(_mod.store_file_chunk(json.dumps({
                "namespace": "frontend/site/1.0.0", "path": path, "chunk_index": 0, "total_chunks": 1,
                "data_b64": base64.b64encode(b"x").decode()}))))
        self.assertEqual(_load_namespaces(), {})

    def test_a_write_into_another_namespaces_folder_is_refused(self):
        self.assertTrue(self._store("ext/pkg/1.0.0", "backend/entry.py", b"one")["ok"])
        self._refused(self._store("ext/pkg", "1.0.0/backend/entry.py", b"two"))
        self._refused(self._store("ext/pkg", "other.txt"))  # a new namespace around one that holds files
        self._refused(self._store("ext/pkg/1.0.0/2.0.0", "entry.py"))  # a new namespace inside one
        content = json.loads(_mod.get_file(json.dumps({"namespace": "ext/pkg/1.0.0", "path": "backend/entry.py"})))
        self.assertEqual(base64.b64decode(content["content_b64"]), b"one")
        self.assertEqual(sorted(_load_namespaces()), ["ext/pkg/1.0.0"])

    def test_a_namespace_beside_another_is_not_an_overlap(self):
        self.assertTrue(self._store("ext/pkg/1.0.0", "entry.py")["ok"])
        self.assertTrue(self._store("ext/pkg/1.0.1", "entry.py")["ok"])
        self.assertTrue(self._store("ext/pkg-two/1.0.0", "entry.py")["ok"])

    def test_delete_and_chunked_upload_check_the_name_too(self):
        _save_acl({})
        before = self._registry_files()
        self._refused(json.loads(_mod.delete_file(json.dumps({"namespace": "", "path": "_acl.json"}))))
        self._refused(json.loads(_mod.store_file_chunk(json.dumps({
            "namespace": "", "path": "_acl.json", "chunk_index": 0, "total_chunks": 1,
            "data_b64": base64.b64encode(b"{}").decode(),
        }))))
        self._refused(json.loads(_mod.finalize_chunked_file(json.dumps({"namespace": "", "path": "_acl.json"}))))
        self.assertEqual(self._registry_files(), before)


# ---------------------------------------------------------------------------
# Test: grant_publish by controllers and by _granters
# ---------------------------------------------------------------------------

class TestDelegatedGrants(unittest.TestCase):

    GRANTER = "marketplace-canister"
    DEV = "dev-principal"

    def setUp(self):
        TestPublisherAcl.setUp(self)
        _mock_ic.set_caller(self.GRANTER)

    def tearDown(self):
        TestPublisherAcl.tearDown(self)

    def _grant(self, namespace, principal=None):
        return json.loads(_mod.grant_publish(json.dumps({
            "namespace": namespace, "principal": principal or self.DEV,
        })))

    def _as_granter(self, acl=None):
        _save_acl({_mod.GRANTERS_NAMESPACE: [self.GRANTER], **(acl or {})})

    def test_plain_caller_cannot_grant(self):
        result = self._grant("ext/voting/1.0.0")
        self.assertIn("controller", result["error"])
        self.assertEqual(_load_acl(), {})

    def test_controller_grants_anything(self):
        _mock_ic.set_controller(True)
        self.assertTrue(self._grant("*")["ok"])
        self.assertEqual(_load_acl(), {"*": [self.DEV]})

    def test_granter_grants_a_new_package_version(self):
        self._as_granter()
        self.assertTrue(self._grant("ext/voting/1.0.0")["ok"])
        self.assertIn(self.DEV, _load_acl()["ext/voting/1.0.0"])
        _mock_ic.set_caller(self.DEV)
        self.assertIsNone(_require_publisher("ext/voting/1.0.0"))

    def test_granter_grants_two_segment_ids(self):
        self._as_granter()
        self.assertTrue(self._grant("codex/syntropia/membership/0.1.0")["ok"])
        self.assertTrue(self._grant("assistant/acme/helper/2.0.0-beta.1")["ok"])

    def test_granter_cannot_grant_wildcard_reserved_or_malformed(self):
        self._as_granter()
        for ns in ("*", "_approvers", "_granters", "ext/voting", "ext/voting/main",
                   "other/voting/1.0.0", "ext/../x/1.0.0", "ext/a/b/c/1.0.0", "ext//1.0.0"):
            with self.subTest(ns=ns):
                self.assertIn("Unauthorized", self._grant(ns)["error"])
        self.assertEqual(set(_load_acl()), {_mod.GRANTERS_NAMESPACE})

    def test_granter_cannot_grant_anonymous(self):
        self._as_granter()
        self.assertIn("error", self._grant("ext/voting/1.0.0", ANONYMOUS_PRINCIPAL))

    def test_granter_cannot_hand_someone_elses_package_to_a_newcomer(self):
        self._as_granter()
        _save_namespaces({"ext/voting/1.0.0": {"namespace": "ext/voting/1.0.0", "created": 0,
                                               "owner": "operator", "description": ""}})
        result = self._grant("ext/voting/9.9.9")
        self.assertIn("someone else", result["error"])
        self.assertNotIn("ext/voting/9.9.9", _load_acl())

    def test_pending_grant_reserves_the_package(self):
        self._as_granter()
        self.assertTrue(self._grant("ext/voting/1.0.0")["ok"])
        self.assertIn("someone else", self._grant("ext/voting/1.1.0", "intruder")["error"])

    def test_nested_ids_count_toward_the_package_root(self):
        self._as_granter({"codex/syntropia/membership/0.1.0": ["operator"]})
        self.assertIn("someone else", self._grant("codex/syntropia/2.0.0")["error"])

    def test_a_codex_under_codex_and_the_same_id_under_ext_are_one_package(self):
        self._as_granter({"codex/x/1.0.0": ["operator"]})
        self.assertIn("'codex/x' is already published by someone else", self._grant("ext/x/9.0.0")["error"])
        self.assertNotIn("ext/x/9.0.0", _load_acl())
        self._as_granter({"ext/y/1.0.0": ["operator"]})
        self.assertIn("'ext/y' is already published by someone else", self._grant("codex/y/9.0.0")["error"])

    def test_the_publisher_of_a_codex_gets_its_next_version_under_either_kind(self):
        self._as_granter({"codex/x/1.0.0": [self.DEV]})
        self.assertTrue(self._grant("ext/x/2.0.0")["ok"])

    def test_an_assistant_is_a_package_of_its_own_kind(self):
        self._as_granter({"ext/helper/1.0.0": ["operator"]})
        self.assertTrue(self._grant("assistant/helper/1.0.0")["ok"])

    def test_granter_grants_new_versions_to_the_existing_publisher(self):
        self._as_granter({"ext/voting/1.0.0": [self.DEV]})
        _save_namespaces({"ext/voting/1.0.0": {"namespace": "ext/voting/1.0.0", "created": 0,
                                               "owner": self.DEV, "description": ""}})
        self.assertTrue(self._grant("ext/voting/1.1.0")["ok"])

    def test_version_and_id_rules(self):
        for v in ("0.1.0", "10.20.30", "1.0.0-rc.1", "1.0.0+build.5", "2.0.0-beta-2"):
            self.assertTrue(_mod._is_semver(v), v)
        for v in ("", "1.0", "1.0.0.0", "v1.0.0", "1.0.0-", "1.0.0+", "1.a.0", "1.0.0-rc_1", "main"):
            self.assertFalse(_mod._is_semver(v), v)
        for s in ("voting", "a", "x_y-z.1", "9lives"):
            self.assertTrue(_mod._is_id_segment(s), s)
        for s in ("", ".hidden", "-x", "_x", "a b", "a/b", "é"):
            self.assertFalse(_mod._is_id_segment(s), s)

    def test_revoke_stays_controller_only(self):
        self._as_granter({"ext/voting/1.0.0": [self.DEV]})
        result = json.loads(_mod.revoke_publish(json.dumps({
            "namespace": "ext/voting/1.0.0", "principal": self.DEV})))
        self.assertIn("controller", result["error"])


# ---------------------------------------------------------------------------
# Test: _http_response helper
# ---------------------------------------------------------------------------

class TestHttpResponse(unittest.TestCase):

    def test_basic_structure(self):
        body = b'{"test": true}'
        resp = _http_response(200, body, "application/json")
        self.assertEqual(resp["status_code"], 200)
        self.assertEqual(resp["body"], body)
        self.assertIsNone(resp["streaming_strategy"])
        self.assertIsNone(resp["upgrade"])

    def test_cors_header_present(self):
        resp = _http_response(200, b"ok", "text/plain")
        header_names = [h[0] for h in resp["headers"]]
        self.assertIn("Access-Control-Allow-Origin", header_names)

    def test_content_type_header(self):
        resp = _http_response(200, b"ok", "application/wasm")
        headers = dict(resp["headers"])
        self.assertEqual(headers["Content-Type"], "application/wasm")

    def test_content_length(self):
        body = b"hello world"
        resp = _http_response(200, body, "text/plain")
        headers = dict(resp["headers"])
        self.assertEqual(headers["Content-Length"], str(len(body)))

    def test_extra_headers_appended(self):
        resp = _http_response(200, b"", "text/plain", [("Cache-Control", "max-age=3600")])
        headers = dict(resp["headers"])
        self.assertEqual(headers["Cache-Control"], "max-age=3600")

    def test_404_status(self):
        body = b'{"error": "not found"}'
        resp = _http_response(404, body, "application/json")
        self.assertEqual(resp["status_code"], 404)

    def test_empty_body(self):
        resp = _http_response(204, b"", "text/plain")
        headers = dict(resp["headers"])
        self.assertEqual(headers["Content-Length"], "0")


# ---------------------------------------------------------------------------
# Test: package catalog (list_extensions / list_codices / latest_version /
# get_extension_manifest) — issue #3
# ---------------------------------------------------------------------------

class TestPackageCatalog(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self._orig = (_mod.REGISTRY_DIR, _mod.NAMESPACES_FILE, _mod.CHUNKS_DIR)
        _mod.REGISTRY_DIR = self.tmpdir
        _mod.NAMESPACES_FILE = os.path.join(self.tmpdir, "_namespaces.json")
        _mod.CHUNKS_DIR = os.path.join(self.tmpdir, "_chunks")

    def tearDown(self):
        _mod.REGISTRY_DIR, _mod.NAMESPACES_FILE, _mod.CHUNKS_DIR = self._orig

    def _namespace(self, ns, files):
        """Create a namespace with the given {path: text} files, like store_file would."""
        namespaces = _load_namespaces()
        namespaces[ns] = {"namespace": ns, "created": 1, "owner": "x", "description": ""}
        _save_namespaces(namespaces)
        meta = {"files": {}}
        for path, content in files.items():
            fp = _file_path(ns, path)
            os.makedirs(os.path.dirname(fp), exist_ok=True)
            with open(fp, "w") as f:
                f.write(content)
            meta["files"][path] = {"size": len(content), "sha256": "", "current_version": 1}
        _save_meta(ns, meta)
        _mod._record_namespace(ns, meta, manifest_changed=True)  # its catalogue record, as a write keeps it

    def _package(self, ns, manifest, extra=None):
        files = {"manifest.json": json.dumps(manifest), "backend/entry.py": "# code"}
        files.update(extra or {})
        self._namespace(ns, files)

    def test_list_extensions_sorts_semver_and_returns_latest_manifest(self):
        self._package("ext/voting/1.10.0", {"name": "Voting", "version": "1.10.0"})
        self._package("ext/voting/1.2.0", {"name": "Voting", "version": "1.2.0"})
        self._package("ext/voting/0.9.1", {"name": "Voting", "version": "0.9.1"})
        self._package("ext/hello_world/0.1.0", {"name": "Hello"})
        self._namespace("branding/some-realm", {"logo.png": "x"})   # not a package
        self._namespace("ext/broken/1.0.0", {"backend/entry.py": "x"})  # no manifest yet

        result = json.loads(_mod.list_extensions())
        self.assertEqual([e["ext_id"] for e in result], ["hello_world", "voting"])
        voting = result[1]
        self.assertEqual(voting["versions"], ["0.9.1", "1.2.0", "1.10.0"])
        self.assertEqual(voting["latest"], "1.10.0")
        self.assertEqual(voting["manifest"]["version"], "1.10.0")

    def test_list_extensions_empty_registry(self):
        self.assertEqual(json.loads(_mod.list_extensions()), [])

    def test_list_codices_unified_and_legacy(self):
        self._package("ext/dominion/0.3.0", {"name": "Dominion", "kind": "codex"})
        self._package("ext/dominion/0.2.0", {"name": "Dominion", "kind": "codex"})
        self._package("ext/hello_world/0.1.0", {"name": "Hello"})  # plain extension
        self._package("codex/membership/1.0.0", {"name": "Membership"})  # legacy
        self._package("codex/dominion/0.1.0", {"name": "Dominion"})  # older legacy copy

        result = {c["codex_id"]: c for c in json.loads(_mod.list_codices())}
        self.assertEqual(set(result), {"dominion", "membership"})
        dominion = result["dominion"]
        self.assertEqual(dominion["versions"], ["0.1.0", "0.2.0", "0.3.0"])
        self.assertEqual(dominion["latest"], "0.3.0")
        self.assertEqual(dominion["namespace_prefix"], "ext")
        self.assertEqual(result["membership"]["namespace_prefix"], "codex")

    def test_latest_version(self):
        self._package("ext/voting/1.0.0", {})
        self._package("ext/voting/1.1.0", {})
        self._package("codex/membership/2.0.0", {})

        ext = json.loads(_mod.latest_version(json.dumps({"category": "ext", "item_id": "voting"})))
        self.assertEqual(ext, {"latest": "1.1.0", "namespace": "ext/voting/1.1.0"})
        codex = json.loads(_mod.latest_version(json.dumps({"category": "codex", "item_id": "membership"})))
        self.assertEqual(codex["namespace"], "codex/membership/2.0.0")

        self.assertIn("error", json.loads(_mod.latest_version(json.dumps({"category": "ext", "item_id": "nope"}))))
        self.assertIn("error", json.loads(_mod.latest_version(json.dumps({"category": "wasm", "item_id": "x"}))))

    def test_latest_version_skips_namespace_without_manifest(self):
        self._package("ext/voting/1.0.0", {})
        self._namespace("ext/voting/2.0.0", {"backend/entry.py": "mid-upload"})
        res = json.loads(_mod.latest_version(json.dumps({"category": "ext", "item_id": "voting"})))
        self.assertEqual(res["latest"], "1.0.0")

    def test_get_extension_manifest_explicit_latest_and_missing(self):
        self._package("ext/voting/1.0.0", {"name": "Voting", "version": "1.0.0"})
        self._package("ext/voting/1.1.0", {"name": "Voting", "version": "1.1.0"})

        explicit = json.loads(_mod.get_extension_manifest(json.dumps({"ext_id": "voting", "version": "1.0.0"})))
        self.assertEqual(explicit["version"], "1.0.0")
        self.assertEqual(explicit["_version"], "1.0.0")
        self.assertEqual(explicit["_namespace"], "ext/voting/1.0.0")

        for v in (None, "", "latest", "LATEST"):
            latest = json.loads(_mod.get_extension_manifest(json.dumps({"ext_id": "voting", "version": v})))
            self.assertEqual(latest["_version"], "1.1.0", msg=f"version={v!r}")

        missing_version = json.loads(_mod.get_extension_manifest(json.dumps({"ext_id": "voting", "version": "9.9.9"})))
        self.assertIn("manifest.json not found in ext/voting/9.9.9", missing_version["error"])
        missing_ext = json.loads(_mod.get_extension_manifest(json.dumps({"ext_id": "nope"})))
        self.assertIn("No versions found", missing_ext["error"])

    def test_get_extension_manifest_invalid_json(self):
        self._namespace("ext/bad/1.0.0", {"manifest.json": "{not json"})
        res = json.loads(_mod.get_extension_manifest(json.dumps({"ext_id": "bad", "version": "1.0.0"})))
        self.assertIn("Invalid JSON", res["error"])


def stored_before(root, namespace, path, content):
    """A file as a registry from before the current name rules stored it: on disk and in its namespace's index."""
    fp = os.path.join(root, namespace, path)
    os.makedirs(os.path.dirname(fp), exist_ok=True)
    with open(fp, "wb") as f:
        f.write(content)
    meta = _load_meta(namespace)
    meta.setdefault("files", {})[path] = {"size": len(content), "content_type": "text/plain",
                                          "sha256": hashlib.sha256(content).hexdigest(), "sha256_source": "registry",
                                          "updated": 1, "current_version": 1, "history": []}
    _save_meta(namespace, meta)


class TestReadTargets(unittest.TestCase):
    """A read names a file as a write does: the registry's own records and '..' segments are never read as files."""

    def setUp(self):
        TestWriteTargets.setUp(self)
        self._store = lambda namespace, path, content=b"x": TestWriteTargets._store(self, namespace, path, content)
        self.assertTrue(self._store("ext/a/1.0.0", "manifest.json", b'{"name": "a"}')["ok"])
        self.assertTrue(self._store("ext/a/1.0.0", "frontend/_app/start.js", b"js")["ok"])
        stored_before(self.tmpdir, "ext/a/1.0.0", "docs/_meta.json", b"theirs")
        _save_acl({"ext/a/1.0.0": ["someone"]})
        os.makedirs(_mod.CHUNKS_DIR, exist_ok=True)
        with open(os.path.join(_mod.CHUNKS_DIR, "upload_0000"), "wb") as f:
            f.write(b"unfinished")
        _mock_ic.set_controller(False)

    def tearDown(self):
        TestWriteTargets.tearDown(self)

    def _read(self, method, namespace, path):
        args = {"namespace": namespace, "path": path}
        return json.loads(getattr(_mod, method)(json.dumps(args)))

    def _http(self, location):
        return _mod._handle_http({"method": "GET", "url": location})

    def test_the_registrys_records_and_dot_dot_are_not_read_as_files(self):
        for namespace, path in (("_chunks", "upload_0000"), ("ext/a/1.0.0", "../../../_acl.json"),
                                ("ext/../_chunks", "upload_0000"), ("ext/a/1.0.0", "_meta.json"),
                                ("ext/a/1.0.0", "__versions/manifest.json/v1"), ("", "_acl.json")):
            for method in ("get_file", "get_file_size", "get_file_chunk"):
                reply = self._read(method, namespace, path)
                self.assertIn("error", reply, (method, namespace, path))
                self.assertNotIn("content_b64", reply)
        self.assertIn("error", json.loads(_mod.list_files(json.dumps({"namespace": "_chunks"}))))

    def test_a_namespaces_own_files_are_read_as_before(self):
        self.assertEqual(base64.b64decode(self._read("get_file", "ext/a/1.0.0", "manifest.json")["content_b64"]),
                         b'{"name": "a"}')
        self.assertEqual(self._read("get_file_size", "ext/a/1.0.0", "frontend/_app/start.js")["size"], 2)
        self.assertEqual(base64.b64decode(self._read("get_file_chunk", "ext/a/1.0.0", "docs/_meta.json")[
            "content_b64"]), b"theirs")

    def test_http_serves_a_file_of_its_namespace_and_nothing_of_the_registrys(self):
        for location in ("/_acl.json", "/_chunks/upload_0000", "/ext/a/1.0.0/../../../_acl.json",
                         "/ext/a/1.0.0/_meta.json", "/ext/a/1.0.0/__versions/manifest.json/v1", "/nowhere/x"):
            reply = self._http(location)
            self.assertEqual(reply["status_code"], 404, location)
            self.assertNotIn(b"unfinished", reply["body"])
            self.assertNotIn(b"someone", reply["body"])
        reply = self._http("/ext/a/1.0.0/manifest.json")
        self.assertEqual((reply["status_code"], reply["body"]), (200, b'{"name": "a"}'))
        self.assertEqual(self._http("/ext/a/1.0.0/frontend/_app/start.js")["body"], b"js")
        self.assertEqual(self._http("/ext/a/1.0.0/docs/_meta.json")["body"], b"theirs")
        listed = json.loads(self._http("/ext/a/1.0.0/")["body"])
        self.assertEqual(sorted(f["path"] for f in listed), ["docs/_meta.json", "frontend/_app/start.js",
                                                            "manifest.json"])


class TestQuotas(unittest.TestCase):
    """A namespace and a publisher hold at most so much; what is stored already stays, and nothing an upgrade does
    removes or refuses it."""

    ME, OTHER = "user-principal-1", "user-principal-2"

    def setUp(self):
        TestPublisherAcl.setUp(self)
        self._saved = {name: getattr(_mod, name) for name in (
            "PACKAGE_FILES_MAX", "PACKAGE_BYTES_MAX", "OTHER_FILES_MAX", "OTHER_BYTES_MAX",
            "PUBLISHER_NAMESPACES_MAX", "PUBLISHER_BYTES_MAX", "INDEX_BATCH")}
        _mod.PACKAGE_FILES_MAX, _mod.PACKAGE_BYTES_MAX = 5, 1000
        _mod.PUBLISHER_NAMESPACES_MAX, _mod.PUBLISHER_BYTES_MAX = 3, 3000
        _save_acl({"ext/a/1.0.0": [self.ME, self.OTHER], "ext/b/1.0.0": [self.ME], "ext/c/1.0.0": [self.ME],
                   "ext/d/1.0.0": [self.ME]})
        _mod._active_uploads.clear()

    def tearDown(self):
        for name, value in self._saved.items():
            setattr(_mod, name, value)
        _mod._active_uploads.clear()
        TestPublisherAcl.tearDown(self)

    def _as(self, who):
        _mock_ic.set_caller(who)

    def _store(self, namespace, path, size, who=None):
        self._as(who or self.ME)
        return json.loads(store_file(json.dumps({
            "namespace": namespace, "path": path, "content_b64": base64.b64encode(b"x" * size).decode()})))

    def _chunk(self, namespace, path, index, total, size):
        return json.loads(_mod.store_file_chunk(json.dumps({
            "namespace": namespace, "path": path, "chunk_index": index, "total_chunks": total,
            "data_b64": base64.b64encode(b"y" * size).decode()})))

    def _written(self):
        return _mod._publisher_bytes()

    # -- a namespace ---------------------------------------------------------------------------------------------

    def test_a_package_holds_at_most_its_files_and_bytes_and_says_so(self):
        for n in range(5):
            self.assertTrue(self._store("ext/a/1.0.0", f"f{n}", 10)["ok"])
        refused = self._store("ext/a/1.0.0", "f5", 10)["error"]
        self.assertIn("namespace ext/a/1.0.0, a package, would hold 6 files: it would be 6 files; the limit is 5", refused)
        self.assertIn("delete files it no longer needs", refused)
        refused = self._store("ext/b/1.0.0", "big", 1001)["error"]
        self.assertIn("would be 1,001 bytes; the limit is 1,000: make them smaller", refused)
        self.assertNotIn("big", _load_meta("ext/b/1.0.0").get("files", {}))

    def test_old_copies_go_before_a_write_is_refused(self):
        self.assertTrue(self._store("ext/a/1.0.0", "f", 600)["ok"])
        self.assertTrue(self._store("ext/a/1.0.0", "f", 600)["ok"])  # its first version would put it at 1,200
        record = _load_meta("ext/a/1.0.0")["files"]["f"]
        self.assertEqual((record["current_version"], record["history"]), (2, []))
        self.assertFalse(os.path.exists(_mod._version_file("ext/a/1.0.0", "f", 1)))
        for _ in range(10):  # fixing one file again and again never locks its publisher out
            self.assertTrue(self._store("ext/a/1.0.0", "f", 600)["ok"])
        self.assertIn("error", self._store("ext/a/1.0.0", "g", 500))  # the current files alone would be over

    def test_a_controller_is_not_limited(self):
        _mock_ic.set_controller(True)
        self.assertTrue(self._store("ext/a/1.0.0", "huge", 5000)["ok"])

    # -- a publisher ---------------------------------------------------------------------------------------------

    def test_bytes_count_for_whoever_wrote_them(self):
        self.assertTrue(self._store("ext/a/1.0.0", "mine", 300)["ok"])
        self.assertTrue(self._store("ext/a/1.0.0", "theirs", 200, who=self.OTHER)["ok"])
        self.assertTrue(self._store("ext/a/1.0.0", "mine", 100, who=self.OTHER)["ok"])  # my version stays as a copy
        self.assertEqual(self._written(), {self.ME: 300, self.OTHER: 300})
        self._as(self.OTHER)
        self.assertTrue(json.loads(_mod.delete_file(json.dumps({"namespace": "ext/a/1.0.0", "path": "mine"})))["ok"])
        self.assertEqual(self._written(), {self.OTHER: 200})

    def test_a_publisher_has_its_limit_of_bytes_and_of_namespaces(self):
        _mod.PACKAGE_BYTES_MAX = 2000  # here a package holds more than the publisher may write in all
        for ns in ("ext/a/1.0.0", "ext/b/1.0.0", "ext/c/1.0.0"):
            self.assertTrue(self._store(ns, "f", 900)["ok"])
        refused = self._store("ext/d/1.0.0", "f", 10)["error"]
        self.assertIn("the namespaces you have created would be 4 namespaces; the limit is 3", refused)
        self.assertIn("ask the registry's operator for a higher limit", refused)
        refused = self._store("ext/a/1.0.0", "g", 400)["error"]
        self.assertIn("the bytes you have published would be 3,100 bytes; the limit is 3,000", refused)
        self.assertNotIn("ext/d/1.0.0", _load_namespaces())

    def test_an_operator_raises_one_publishers_limit(self):
        self._as(self.ME)
        self.assertIn("controller", json.loads(_mod.set_publisher_limit(json.dumps(
            {"principal": self.ME, "namespaces": 10, "bytes": 10_000})))["error"])
        _mock_ic.set_controller(True)
        self.assertIn("error", json.loads(_mod.set_publisher_limit(json.dumps(
            {"principal": self.ME, "namespaces": -1, "bytes": 1}))))
        self.assertTrue(json.loads(_mod.set_publisher_limit(json.dumps(
            {"principal": self.ME, "namespaces": 10, "bytes": 10_000})))["ok"])
        _mock_ic.set_controller(False)
        for ns in ("ext/a/1.0.0", "ext/b/1.0.0", "ext/c/1.0.0", "ext/d/1.0.0"):
            self.assertTrue(self._store(ns, "f", 900)["ok"], ns)

    def test_an_operator_reads_what_a_publisher_has_and_may_have(self):
        self.assertTrue(self._store("ext/a/1.0.0", "f", 300)["ok"])
        self.assertTrue(self._store("ext/a/1.0.0", "f", 200)["ok"])  # the first version is kept as a copy
        usage = json.loads(_mod.get_publisher_usage(json.dumps({"principal": self.ME})))
        self.assertEqual((usage["namespaces"], usage["bytes"], usage["limit"]),
                         (1, 500, {"namespaces": 3, "bytes": 3000}))
        self.assertEqual(usage["namespaces_not_counted_yet"], 0)
        _save_acl({"*": [self.ME]})
        self.assertIsNone(json.loads(_mod.get_publisher_usage(json.dumps({"principal": self.ME})))["limit"])

    def test_a_principal_that_publishes_everywhere_has_no_publisher_limit_but_the_namespace_caps(self):
        _save_acl({"*": [self.ME]})
        for n in range(4):
            self.assertTrue(self._store(f"ext/n{n}/1.0.0", "f", 900)["ok"])
        self.assertIn("error", self._store("ext/n0/1.0.0", "g", 200))  # its package is still 1,000 bytes at most

    # -- chunked uploads -----------------------------------------------------------------------------------------

    def test_chunks_are_numbered_below_their_total_and_come_within_the_window(self):
        self._as(self.ME)
        self.assertIn("is not one of the 3 chunks", self._chunk("ext/a/1.0.0", "w", 3, 3, 10)["error"])
        self.assertIn("is not one of the 0 chunks", self._chunk("ext/a/1.0.0", "w", 0, 0, 10)["error"])
        self.assertTrue(self._chunk("ext/a/1.0.0", "w", 0, 20, 10)["ok"])
        self.assertIn("more than 8 ahead of chunk 1", self._chunk("ext/a/1.0.0", "w", 10, 20, 10)["error"])
        self.assertTrue(self._chunk("ext/a/1.0.0", "w", 9, 20, 10)["ok"])  # out of order within the window

    def test_an_upload_over_the_cap_is_refused_as_it_comes_in_and_its_staging_removed(self):
        self._as(self.ME)
        self.assertTrue(self._chunk("ext/a/1.0.0", "w", 0, 3, 400)["ok"])
        self.assertTrue(self._chunk("ext/a/1.0.0", "w", 2, 3, 400)["ok"])  # staged
        self.assertIn("with this upload, would be 1,200 bytes", self._chunk("ext/a/1.0.0", "w", 1, 3, 400)["error"])
        self.assertEqual([n for n in os.listdir(_mod.CHUNKS_DIR) if n != "_uploads.json"], [])

    def test_an_upload_not_finished_in_a_day_and_staging_left_by_an_upgrade_are_removed(self):
        self._as(self.ME)
        self.assertTrue(self._chunk("ext/a/1.0.0", "old", 0, 2, 10)["ok"])
        uploads = _mod._load_json(_mod._uploads_file(), {})
        for record in uploads.values():
            record["started"] -= _mod.STAGING_MAX_AGE + 1
        _mod._save_json(_mod._uploads_file(), uploads)
        with open(os.path.join(_mod.CHUNKS_DIR, "f" * 64 + "_0003"), "wb") as f:  # an upload before the upgrade
            f.write(b"left")
        _mod._active_uploads.clear()  # as an upgrade leaves it
        self.assertTrue(self._chunk("ext/b/1.0.0", "new", 0, 2, 10)["ok"])
        left = sorted(n for n in os.listdir(_mod.CHUNKS_DIR) if n != "_uploads.json")
        self.assertEqual(left, [_mod._staging_key("ext/b/1.0.0", "new") + "__assembly"])

    def test_unfinished_uploads_count_against_their_publisher(self):
        self._as(self.ME)
        for n in range(3):
            self.assertTrue(self._chunk("ext/a/1.0.0", f"f{n}", 0, 2, 900)["ok"])
        refused = self._chunk("ext/b/1.0.0", "g", 0, 2, 900)["error"]
        self.assertIn("the bytes you have published and are uploading, with this upload, would be 3,600 bytes", refused)
        self.assertIn("finish or abandon uploads in progress", refused)
        staged = sum(os.path.getsize(os.path.join(_mod.CHUNKS_DIR, n)) for n in os.listdir(_mod.CHUNKS_DIR)
                     if n != "_uploads.json")
        self.assertLessEqual(staged, _mod.PUBLISHER_BYTES_MAX)

    def test_an_uploader_has_a_few_uploads_in_progress_at_once_even_on_every_namespace(self):
        _save_acl({"*": [self.ME]})  # no byte limit, but the uploads in progress are counted
        saved = _mod.UPLOADS_IN_PROGRESS_MAX
        _mod.UPLOADS_IN_PROGRESS_MAX = 3
        try:
            self._as(self.ME)
            for n in range(3):
                self.assertTrue(self._chunk(f"ext/u{n}/1.0.0", "w", 0, 2, 10)["ok"])
            refused = self._chunk("ext/u3/1.0.0", "w", 0, 2, 10)["error"]
            self.assertIn("the uploads you have in progress would be 4 uploads; the limit is 3", refused)
            self.assertTrue(self._chunk("ext/u0/1.0.0", "w", 1, 2, 10)["ok"])  # one in progress goes on
            _mock_ic.set_controller(True)
            self.assertTrue(self._chunk("ext/u3/1.0.0", "w", 0, 2, 10)["ok"])
        finally:
            _mod.UPLOADS_IN_PROGRESS_MAX = saved

    def test_an_upload_an_upgrade_cut_short_no_longer_counts(self):
        self._as(self.ME)
        self.assertTrue(self._chunk("ext/a/1.0.0", "cut", 0, 2, 10)["ok"])
        _mod._active_uploads.clear()  # as an upgrade leaves it
        self.assertTrue(self._chunk("ext/b/1.0.0", "next", 0, 2, 10)["ok"])
        self.assertEqual(list(_mod._load_json(_mod._uploads_file(), {}).values())[0]["path"], "next")

    def test_a_chunked_file_is_counted_and_capped_when_it_is_finished(self):
        self._as(self.ME)
        self.assertTrue(self._chunk("ext/a/1.0.0", "w", 0, 2, 300)["ok"])
        self.assertTrue(self._chunk("ext/a/1.0.0", "w", 1, 2, 300)["ok"])
        self.assertTrue(json.loads(_mod.finalize_chunked_file(json.dumps({"namespace": "ext/a/1.0.0", "path": "w"})))[
            "ok"])
        self.assertEqual(self._written(), {self.ME: 600})
        self.assertEqual(_load_namespaces()["ext/a/1.0.0"]["total_bytes"], 600)

    # -- the listings --------------------------------------------------------------------------------------------

    def test_the_listings_read_what_writes_keep_and_walk_no_namespace(self):
        _mock_ic.set_controller(True)
        self._store("ext/a/1.0.0", "manifest.json", 0)
        self._as(self.ME)
        store_file(json.dumps({"namespace": "ext/a/1.0.0", "path": "manifest.json",
                               "content_b64": base64.b64encode(b'{"name": "a"}').decode()}))
        self._store("ext/a/1.0.0", "backend/entry.py", 30)
        before = (_mod._load_meta, _mod._read_manifest)
        _mod._load_meta = _mod._read_manifest = lambda *a: (_ for _ in ()).throw(AssertionError("walked"))
        try:
            listed = {n["namespace"]: n for n in json.loads(_mod.list_namespaces())}
            self.assertEqual((listed["ext/a/1.0.0"]["file_count"], listed["ext/a/1.0.0"]["total_bytes"]), (2, 43))
            (ext,) = json.loads(_mod.list_extensions())
            self.assertEqual((ext["ext_id"], ext["manifest"]), ("a", {"name": "a"}))
            self.assertEqual(json.loads(_mod.get_stats())["total_files"], 2)
        finally:
            _mod._load_meta, _mod._read_manifest = before

    def test_a_write_that_is_not_the_manifest_leaves_the_catalog_as_it_is(self):
        self._as(self.ME)
        store_file(json.dumps({"namespace": "ext/a/1.0.0", "path": "manifest.json",
                               "content_b64": base64.b64encode(b'{"name": "a"}').decode()}))
        record = _mod._catalog_path("extensions", "a", "v", "1.0.0.json")
        with open(record) as f:
            kept = f.read()
        os.remove(record)
        self._store("ext/a/1.0.0", "frontend/x.js", 10)
        self.assertFalse(os.path.exists(record))  # not written again
        with open(record, "w") as f:
            f.write(kept)

    # -- an upgrade ----------------------------------------------------------------------------------------------

    def _stored_before(self, namespace, owner, files):
        """A namespace as a registry from before the quotas left it: no counts, no writers recorded."""
        namespaces = _load_namespaces()
        namespaces[namespace] = {"namespace": namespace, "created": 1, "owner": owner, "description": ""}
        _save_namespaces(namespaces)
        meta = {"files": {}}
        for path, size in files.items():
            fp = _file_path(namespace, path)
            os.makedirs(os.path.dirname(fp), exist_ok=True)
            with open(fp, "wb") as f:
                f.write(b"z" * size)
            meta["files"][path] = {"size": size, "content_type": "text/plain", "sha256": "", "updated": 1,
                                   "current_version": 1, "history": []}
        _save_meta(namespace, meta)

    def test_an_upgrade_counts_what_is_stored_removes_nothing_and_refuses_nothing(self):
        for n in range(25):
            self._stored_before(f"ext/old{n}/1.0.0", self.OTHER, {"manifest.json": 2})
        self._stored_before("ext/a/1.0.0", self.ME, {f"f{n}": 300 for n in range(8)})  # over both of its caps
        timers = []
        _mock_ic.set_timer = lambda delay, fn: timers.append(fn)
        try:
            _mod.post_upgrade_()
            ticks = 0
            while timers:
                timers.pop(0)()
                ticks += 1
        finally:
            del _mock_ic.set_timer
        self.assertEqual(ticks, 3)  # 26 namespaces, 10 at a time
        self.assertTrue(all("file_count" in i for i in _load_namespaces().values()))
        self.assertEqual(self._written(), {self.OTHER: 50, self.ME: 2400})
        self.assertEqual(len(_load_meta("ext/a/1.0.0")["files"]), 8)  # nothing was removed
        self.assertEqual(base64.b64decode(json.loads(_mod.get_file(json.dumps(
            {"namespace": "ext/a/1.0.0", "path": "f0"})))["content_b64"]), b"z" * 300)
        self.assertIn("error", self._store("ext/a/1.0.0", "f0", 300))  # a write that keeps it over is refused
        self._as(self.ME)
        self.assertTrue(json.loads(_mod.delete_file(json.dumps({"namespace": "ext/a/1.0.0", "path": "f7"})))["ok"])

    def test_a_write_counts_a_namespace_stored_before_the_upgrade_first(self):
        self._stored_before("ext/a/1.0.0", self.ME, {"f": 100})
        self.assertTrue(self._store("ext/a/1.0.0", "g", 50)["ok"])  # no timer has run
        self.assertEqual(self._written(), {self.ME: 150})


class TestCatalogHttpRoutes(unittest.TestCase):
    def test_api_routes_are_not_file_lookups(self):
        original = _mod._listing_page
        _mod._listing_page = lambda listing, after: ('[{"ext_id": "agora"}]' if listing == "extensions"
                                                     else '[{"codex_id": "common"}]', None)
        try:
            ext = _mod._handle_http({"method": "GET", "url": "/api/extensions"})
            codex = _mod._handle_http({"method": "GET", "url": "/api/codices?x=1"})
        finally:
            _mod._listing_page = original
        self.assertEqual(ext["status_code"], 200)
        self.assertEqual(json.loads(ext["body"]), [{"ext_id": "agora"}])
        self.assertEqual(codex["status_code"], 200)
        self.assertEqual(json.loads(codex["body"]), [{"codex_id": "common"}])


if __name__ == "__main__":
    unittest.main(verbosity=2)
