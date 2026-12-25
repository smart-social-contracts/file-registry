"""Reads and approvals take a namespace of the registry under exactly its registered name: a folder of a namespace is
never read as a namespace of its own, whatever index it holds, and an approval has one key per namespace."""

import base64
import hashlib
import json
import unittest

from tests.test_approval_digest import RegistryCase
from tests.test_unit import _load_approvals, _load_meta, _mock_ic, _mod, stored_before

OUTER = "ext/pkg/1.0.0"
INNER = "ext/pkg/1.0.0/1.0.1"  # a folder of OUTER, shaped like a namespace
FILES = {"manifest.json": b'{"id": "pkg", "version": "1.0.1"}', "backend/entry.py": b"print('reviewed')\n",
         "frontend/app.js": b"console.log('reviewed')\n"}


def digest_of(files):
    lines = "".join(f"{p}\t{hashlib.sha256(files[p]).hexdigest()}\n" for p in sorted(files, key=lambda p: p.encode()))
    return "sha256:" + hashlib.sha256(("realms-gos/package-digest 1\n" + lines).encode()).hexdigest()


class TestAFolderIsNoNamespace(RegistryCase):

    def setUp(self):
        super().setUp()
        for path, content in FILES.items():
            self.store(OUTER, f"1.0.1/{path}", content)
        # An index in that folder, as a registry without the current name rules let a publisher store one
        index = {"files": {path: {"size": len(c), "content_type": "text/plain", "sha256": hashlib.sha256(c).hexdigest(),
                                  "sha256_source": "registry", "updated": 1, "current_version": 1, "history": []}
                           for path, c in FILES.items()}}
        stored_before(self.tmpdir, OUTER, "1.0.1/_meta.json", json.dumps(index).encode())

    def call(self, method, **args):
        return json.loads(getattr(_mod, method)(json.dumps(args)))

    def test_the_index_cannot_be_written_now(self):
        _mock_ic.set_caller("publisher-principal")
        reply = self.call("store_file", namespace=OUTER, path="1.0.1/_meta.json",
                          content_b64=base64.b64encode(b"{}").decode())
        self.assertIn("which the registry keeps for its own records", reply["error"])

    def test_the_folder_is_read_as_no_namespace(self):
        self.assertEqual(self.call("list_files", namespace=INNER), [])
        for method, args in (("get_file", {"path": "backend/entry.py"}), ("get_file_size", {"path": "manifest.json"}),
                             ("get_file_chunk", {"path": "backend/entry.py"}),
                             ("list_file_versions", {"path": "backend/entry.py"}),
                             ("get_file_at_version", {"path": "backend/entry.py", "version": 1})):
            reply = self.call(method, namespace=INNER, **args)
            self.assertEqual(reply, {"error": f"Not found: '{INNER}' is not a namespace of the registry"}, method)
        self.assertEqual(self.call("get_extension_manifest", ext_id="pkg/1.0.0", version="1.0.1"),
                         {"error": f"manifest.json not found in {INNER}"})
        self.assertEqual(self.call("get_namespace_approval", namespace=INNER),
                         {"approved": False, "status": "unapproved", "namespace": INNER})

    def test_the_folder_takes_no_approval_and_a_later_write_cannot_keep_one(self):
        refused = f"'{INNER}' is not a namespace of the registry: an approval is recorded for a namespace under " \
                  "exactly its name"
        self.assertEqual(self.decide(INNER, digest=digest_of(FILES))["error"], refused)
        self.assertEqual(self.decide(INNER, controller=True)["error"], refused)
        self.store(OUTER, "1.0.1/backend/entry.py", b"print('changed')\n")
        self.assertFalse(self.approval(INNER)["approved"])
        self.assertNotIn(INNER, _load_approvals())

    def test_the_files_of_the_folder_stay_files_of_its_namespace(self):
        got = self.call("get_file", namespace=OUTER, path="1.0.1/_meta.json")
        self.assertEqual(sorted(json.loads(base64.b64decode(got["content_b64"]))["files"]), sorted(FILES))
        reply = _mod._handle_http({"method": "GET", "url": f"/{INNER}/backend/entry.py"})
        self.assertEqual((reply["status_code"], reply["body"]), (200, FILES["backend/entry.py"]))
        _mock_ic.set_caller("publisher-principal")
        self.assertTrue(self.call("delete_file", namespace=OUTER, path="1.0.1/_meta.json")["ok"])
        self.assertNotIn("1.0.1/_meta.json", _load_meta(OUTER)["files"])


class TestANameCheckReadsNoIndex(RegistryCase):

    def test_a_write_refused_for_its_caller_reads_no_namespaces_index(self):
        for n in range(20):
            self.store(f"ext/n{n}/1.0.0", "manifest.json", b"{}")
        loaded = []
        real = _mod._load_meta

        def counting(namespace):
            loaded.append(namespace)
            return real(namespace)

        _mod._load_meta = counting
        try:
            _mock_ic.set_caller("2vxsx-fae")  # anonymous
            reply = json.loads(_mod.store_file(json.dumps({"namespace": "ext", "path": "x",
                                                            "content_b64": base64.b64encode(b"x").decode()})))
        finally:
            _mod._load_meta = real
        self.assertIn("would contain namespace", reply["error"])
        self.assertEqual(loaded, [])


class TestOneKeyPerNamespace(RegistryCase):

    def test_an_approval_is_kept_under_the_registered_name_only(self):
        files = {"manifest.json": b'{"id": "one", "version": "1.0.0"}'}
        self.store("ext/one/1.0.0", "manifest.json", files["manifest.json"])
        for spelling in ("ext/one/1.0.0/", "ext/one/1.0.0//", "./ext/one/1.0.0", "ext//one/1.0.0", "EXT/one/1.0.0"):
            self.assertIn("is not a namespace of the registry", self.decide(spelling, status="rejected")["error"],
                          spelling)
        self.assertTrue(self.decide(" ext/one/1.0.0 ", digest=digest_of(files)).get("ok"))
        self.assertEqual(list(_load_approvals()), ["ext/one/1.0.0"])
        self.assertTrue(self.approval("ext/one/1.0.0")["approved"])
        self.assertFalse(self.approval("ext/one/1.0.0/")["approved"])


if __name__ == "__main__":
    unittest.main()
