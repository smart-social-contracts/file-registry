"""A chunked upload in progress is its starter's: chunk 0 starts one for whoever sends it, and the other chunks, with
the number of chunks chunk 0 gave, and the finalize are the starter's own. scripts/upload_file.py states the sha256 of
the file it sends and checks the one the registry answers."""

import base64
import hashlib
import importlib.util
import json
import pathlib
import unittest

from tests.test_approval_digest import RegistryCase
from tests.test_unit import _load_meta, _mock_ic, _mod, _save_acl

NS, PATH = "ext/shared/1.0.0", "frontend/app.js"
ROOT = pathlib.Path(__file__).resolve().parents[1]


class TestAnUploadIsItsStarters(RegistryCase):

    def setUp(self):
        super().setUp()
        acl = _mod._load_acl()
        acl[NS] = ["alice", "bob"]
        _save_acl(acl)

    def chunk(self, who, index, total, data):
        _mock_ic.set_caller(who)
        return json.loads(_mod.store_file_chunk(json.dumps({
            "namespace": NS, "path": PATH, "chunk_index": index, "total_chunks": total,
            "data_b64": base64.b64encode(data).decode()})))

    def finalize(self, who, sha256=None):
        _mock_ic.set_caller(who)
        args = {"namespace": NS, "path": PATH}
        if sha256:
            args["sha256"] = sha256
        return json.loads(_mod.finalize_chunked_file(json.dumps(args)))

    def test_another_publishers_chunk_is_refused_and_changes_nothing(self):
        self.assertTrue(self.chunk("alice", 0, 2, b"alice-0 ")["ok"])
        refused = self.chunk("bob", 1, 2, b"bob-1")
        self.assertEqual(refused["error"], f"Unauthorized: the upload of {NS}/{PATH} in progress was started by "
                                           "another principal: start your own with chunk 0")
        self.assertTrue(self.chunk("alice", 1, 2, b"alice-1")["ok"])
        stored = self.finalize("alice", hashlib.sha256(b"alice-0 alice-1").hexdigest())
        self.assertTrue(stored["ok"], stored)
        self.assertEqual(_load_meta(NS)["files"][PATH]["by"], "alice")

    def test_another_publishers_finalize_is_refused_and_stores_nothing(self):
        self.assertTrue(self.chunk("alice", 0, 1, b"alice")["ok"])
        self.assertIn("was started by another principal", self.finalize("bob")["error"])
        self.assertNotIn(PATH, _load_meta(NS)["files"])
        self.assertTrue(self.finalize("alice")["ok"])

    def test_chunk_0_starts_an_upload_again_for_whoever_sends_it(self):
        self.assertTrue(self.chunk("alice", 0, 2, b"alice-0 ")["ok"])
        self.assertTrue(self.chunk("bob", 0, 1, b"bob's")["ok"])  # bob may write the file anyway: it is now his upload
        self.assertIn("was started by another principal", self.chunk("alice", 1, 2, b"alice-1")["error"])
        self.assertEqual(self.finalize("bob")["sha256"], hashlib.sha256(b"bob's").hexdigest())

    def test_the_number_of_chunks_is_the_one_chunk_0_gave(self):
        self.assertTrue(self.chunk("alice", 0, 3, b"a")["ok"])
        self.assertEqual(self.chunk("alice", 1, 2, b"b")["error"],
                         "total_chunks 2 is not the 3 chunk 0 gave this upload: start it again with chunk 0")
        self.assertIn("Incomplete upload: assembled 1 of 3", self.finalize("alice")["error"])


spec = importlib.util.spec_from_file_location("upload_file", ROOT / "scripts" / "upload_file.py")
upload_file = importlib.util.module_from_spec(spec)
spec.loader.exec_module(upload_file)


class TestTheUploaderChecksWhatTheRegistryHolds(unittest.TestCase):

    def run_upload(self, data, answer):
        """upload_single against a registry that answers ``answer(method, payload)``; returns (result, calls)."""
        calls = []

        def icp_call(canister, method, arg, network="local"):
            calls.append((method, json.loads(arg)))
            return json.dumps(answer(method, json.loads(arg)))

        saved = upload_file.icp_call
        upload_file.icp_call = icp_call
        try:
            return upload_file.upload_single("cid", NS, PATH, data, "text/javascript", "local"), calls
        finally:
            upload_file.icp_call = saved

    def test_a_chunked_upload_states_its_sha256_and_fails_on_another(self):
        data = b"x" * (upload_file.CHUNK_SIZE + 10)
        good = hashlib.sha256(data).hexdigest()

        def registry(sha256):
            return lambda method, payload: ({"ok": True} if method == "store_file_chunk"
                                            else {"ok": True, "sha256": sha256, "size": len(data)})

        ok, calls = self.run_upload(data, registry(good))
        self.assertTrue(ok)
        self.assertEqual(calls[-1], ("finalize_chunked_file", {"namespace": NS, "path": PATH, "sha256": good}))
        ok, _calls = self.run_upload(data, registry("0" * 64))
        self.assertFalse(ok)

    def test_a_finalize_that_keeps_answering_again_is_called_at_most_once_per_chunk(self):
        data = b"x" * (upload_file.CHUNK_SIZE * 2 + 1)  # 3 chunks
        ok, calls = self.run_upload(data, lambda m, p: {"ok": True} if m == "store_file_chunk" else {
            "error": "Not finished yet", "again": True})
        self.assertFalse(ok)
        self.assertEqual(sum(1 for method, _ in calls if method == "finalize_chunked_file"), 4)

    def test_a_single_call_upload_fails_on_another_sha256(self):
        data = b"small"
        ok, _ = self.run_upload(data, lambda m, p: {"ok": True, "sha256": hashlib.sha256(data).hexdigest()})
        self.assertTrue(ok)
        ok, _ = self.run_upload(data, lambda m, p: {"ok": True, "sha256": "0" * 64})
        self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()
