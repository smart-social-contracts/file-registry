"""A path or namespace written now is plain text: no control character (C0, DEL, C1) and no lone surrogate, the rule
realms-gos applies to the paths it installs (api/extensions.py, package_path). A package digest's lines,
``path<TAB>hash<LF>``, then name one set of files only, and a namespace that holds such a path from before has no
digest."""

import base64
import hashlib
import json
import unittest

from tests.test_approval_digest import RegistryCase
from tests.test_unit import _load_meta, _load_namespaces, _mock_ic, _mod, _save_meta, stored_before

NOT_PLAIN = ["\t", "\n", "\r", "\0", "\x1f", "\x7f", "\x85", "\x9f", "\ud800", "\udfff"]


class TestNewNamesArePlainText(RegistryCase):

    def write(self, namespace, path):
        _mock_ic.set_caller("publisher-principal")
        stored = json.loads(_mod.store_file(json.dumps({"namespace": namespace, "path": path,
                                                         "content_b64": base64.b64encode(b"x").decode()})))
        chunk = json.loads(_mod.store_file_chunk(json.dumps({
            "namespace": namespace, "path": path, "chunk_index": 0, "total_chunks": 1,
            "data_b64": base64.b64encode(b"x").decode()})))
        return stored, chunk

    def test_a_path_or_a_namespace_with_a_control_character_or_a_lone_surrogate_is_refused(self):
        for ch in NOT_PLAIN:
            for namespace, path, what in (("ext/a/1.0.0", f"frontend/a{ch}b.js", "path"),
                                          (f"ext/a{ch}/1.0.0", "manifest.json", "namespace")):
                for reply in self.write(namespace, path):
                    self.assertIn(f"{what} ", reply["error"], repr(ch))
                    self.assertIn("holds a control character or a lone surrogate", reply["error"], repr(ch))
        self.assertEqual(_load_namespaces(), {})

    def test_text_in_any_script_and_spaces_stay_allowed(self):
        for path in ("frontend/café/naïve.js", "frontend/日本語.txt", "frontend/😀.png", "frontend/a b.js"):
            stored, _chunk = self.write("ext/a/1.0.0", path)
            self.assertTrue(stored.get("ok"), (path, stored))


class TestFilesFromBefore(RegistryCase):

    def test_a_file_stored_before_under_such_a_name_stays_readable_and_deletable(self):
        ns, path = "ext/old/1.0.0", "frontend/a\tb.js"
        self.store(ns, "manifest.json", b'{"id": "old", "version": "1.0.0"}')
        stored_before(self.tmpdir, ns, path, b"old bytes")
        got = json.loads(_mod.get_file(json.dumps({"namespace": ns, "path": path})))
        self.assertEqual(base64.b64decode(got["content_b64"]), b"old bytes")
        _mock_ic.set_caller("publisher-principal")
        self.assertTrue(json.loads(_mod.delete_file(json.dumps({"namespace": ns, "path": path})))["ok"])
        self.assertNotIn(path, _load_meta(ns)["files"])


class TestADigestNamesOneSetOfFiles(RegistryCase):

    def test_a_namespace_holding_such_a_path_from_before_has_no_digest(self):
        """The two packages below would give the same digest text; the one with the tab in a path gets none."""
        ns = "ext/two/1.0.0"
        manifest = b'{"id": "two", "version": "1.0.0"}'
        benign, other = b"/* benign */", b"/* not reviewed */"
        self.store(ns, "manifest.json", manifest)
        crafted = f"frontend/app.js\t{hashlib.sha256(other).hexdigest()}\nfrontend/index.js"
        meta = _load_meta(ns)  # the path as a registry without the rule stored it
        meta["files"][crafted] = {"size": len(benign), "sha256": hashlib.sha256(benign).hexdigest(),
                                  "sha256_source": "registry", "current_version": 1, "history": []}
        _save_meta(ns, meta)
        digest, why = _mod._package_digest(ns)
        self.assertIsNone(digest)
        self.assertEqual(why, f"{ns} holds a file path the realm does not take: {crafted!r} (no control characters "
                              "or lone surrogates): delete it, or publish the package again")
        self.assertIn("no package digest to check", self.decide(ns, digest="sha256:" + "0" * 64)["error"])

    def test_a_lone_surrogate_from_before_is_refused_too(self):
        ns = "ext/three/1.0.0"
        self.store(ns, "manifest.json", b'{"id": "three", "version": "1.0.0"}')
        meta = _load_meta(ns)
        meta["files"]["frontend/\ud800.js"] = dict(meta["files"]["manifest.json"])
        _save_meta(ns, meta)
        self.assertIn("holds a file path the realm does not take: 'frontend/\\ud800.js'", _mod._package_digest(ns)[1])


if __name__ == "__main__":
    unittest.main()
