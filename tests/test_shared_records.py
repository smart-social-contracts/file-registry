"""_namespaces.json and _acl.json, which every call reads several times, are parsed once a canister version and kept
as they are written: what a caller is given is a copy, a change counts once it is saved, and an upgrade reads them
again from the files."""

import base64
import builtins
import json
import unittest
from unittest import mock

from tests.test_approval_digest import RegistryCase
from tests.test_unit import _load_acl, _load_namespaces, _mock_ic, _mod, _save_namespaces


class TestTheSharedRecordsAreReadOnce(RegistryCase):

    def write(self, namespace, path):
        _mock_ic.set_caller("publisher-principal")
        return json.loads(_mod.store_file(json.dumps({"namespace": namespace, "path": path,
                                                       "content_b64": base64.b64encode(b"x").decode()})))

    def test_writes_read_the_files_from_disk_once_a_canister_version(self):
        self.assertTrue(self.write("ext/a/1.0.0", "frontend/a.js").get("ok"))
        reads = []
        real = builtins.open

        def recording(file, mode="r", *args, **kwargs):
            if str(file) in (_mod.NAMESPACES_FILE, _mod.ACL_FILE) and "r" in mode:
                reads.append(str(file))
            return real(file, mode, *args, **kwargs)

        with mock.patch("builtins.open", recording):
            for n in range(5):
                self.assertTrue(self.write(f"ext/b{n}/1.0.0", "frontend/a.js").get("ok"))
        self.assertEqual(reads, [])
        with open(_mod.NAMESPACES_FILE) as f:
            self.assertEqual(json.loads(f.read()), _load_namespaces())

    def test_a_change_counts_once_it_is_saved(self):
        self.write("ext/a/1.0.0", "frontend/a.js")
        changed = _load_namespaces()
        changed["ext/a/1.0.0"]["owner"] = "someone else"
        changed["ext/x/1.0.0"] = {"namespace": "ext/x/1.0.0"}
        acl = _load_acl()
        acl.setdefault("*", []).append("someone else")
        self.assertEqual(_load_namespaces()["ext/a/1.0.0"]["owner"], "publisher-principal")
        self.assertNotIn("ext/x/1.0.0", _load_namespaces())
        self.assertNotIn("someone else", _load_acl()["*"])
        _save_namespaces(changed)
        changed["ext/a/1.0.0"]["owner"] = "changed after the save"
        self.assertEqual(_load_namespaces()["ext/a/1.0.0"]["owner"], "someone else")

    def test_a_read_copies_neither_record(self):
        self.write("ext/a/1.0.0", "frontend/a.js")
        with mock.patch.object(_mod, "_copy_record", side_effect=AssertionError("copied a record to read it")):
            got = json.loads(_mod.get_file(json.dumps({"namespace": "ext/a/1.0.0", "path": "frontend/a.js"})))
            self.assertEqual(base64.b64decode(got["content_b64"]), b"x")
            self.assertEqual(len(json.loads(_mod.list_files(json.dumps({"namespace": "ext/a/1.0.0"})))), 1)
            json.loads(_mod.latest_version(json.dumps({"category": "ext", "item_id": "a"})))

    def test_an_upgrade_reads_the_files_again(self):
        self.write("ext/a/1.0.0", "frontend/a.js")
        kept = _load_namespaces()
        _mod._shared_records.clear()  # as an upgrade leaves the heap
        self.assertEqual(_load_namespaces(), kept)


if __name__ == "__main__":
    unittest.main()
