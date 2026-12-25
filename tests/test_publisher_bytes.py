"""A publisher's limit holds what it has published and what it is uploading together, whichever way the bytes come:
store_file, a chunk, or the finalize of a chunked upload."""

import base64
import json
import unittest

from tests.test_approval_digest import RegistryCase
from tests.test_unit import _mock_ic, _mod, _save_acl

ME = "limited-publisher"


class TestUploadsInProgressCount(RegistryCase):

    def setUp(self):
        super().setUp()
        acl = _mod._load_acl()
        acl.update({ns: [ME] for ns in ("ext/a/1.0.0", "ext/b/1.0.0", "ext/c/1.0.0")})
        _save_acl(acl)
        _mock_ic.set_caller("controller-principal")
        _mock_ic.set_controller(True)
        self.assertTrue(json.loads(_mod.set_publisher_limit(json.dumps(
            {"principal": ME, "namespaces": 10, "bytes": 3000})))["ok"])
        _mock_ic.set_controller(False)
        _mock_ic.set_caller(ME)

    def store(self, namespace, path, size):
        return json.loads(_mod.store_file(json.dumps({"namespace": namespace, "path": path,
                                                       "content_b64": base64.b64encode(b"s" * size).decode()})))

    def chunk(self, namespace, path, index, total, size):
        return json.loads(_mod.store_file_chunk(json.dumps({
            "namespace": namespace, "path": path, "chunk_index": index, "total_chunks": total,
            "data_b64": base64.b64encode(b"c" * size).decode()})))

    def finalize(self, namespace, path):
        return json.loads(_mod.finalize_chunked_file(json.dumps({"namespace": namespace, "path": path})))

    def test_store_file_counts_the_uploads_in_progress(self):
        self.assertTrue(self.chunk("ext/a/1.0.0", "big.wasm", 0, 2, 2000)["ok"])
        refused = self.store("ext/b/1.0.0", "f.js", 1500)["error"]
        self.assertEqual(refused, "the bytes you have published and are uploading would be 3,500 bytes; the limit is "
                                  "3,000: finish or abandon uploads in progress, delete files you no longer need, or "
                                  "ask the registry's operator for a higher limit")
        self.assertTrue(self.store("ext/b/1.0.0", "f.js", 1000)["ok"])

    def test_finalize_counts_the_other_uploads_in_progress_but_not_its_own(self):
        self.assertTrue(self.chunk("ext/a/1.0.0", "one.wasm", 0, 1, 1000)["ok"])
        self.assertTrue(self.chunk("ext/b/1.0.0", "two.wasm", 0, 1, 1000)["ok"])
        self.assertTrue(self.store("ext/c/1.0.0", "f.js", 500)["ok"])  # 500 published, 2,000 in progress
        self.assertTrue(self.finalize("ext/a/1.0.0", "one.wasm")["ok"])  # 1,500 published, 1,000 in progress
        self.assertIn("would be 3,100 bytes", self.store("ext/c/1.0.0", "g.js", 600)["error"])
        self.assertTrue(self.finalize("ext/b/1.0.0", "two.wasm")["ok"])  # its own 1,000 count once: 2,500
        self.assertTrue(self.store("ext/c/1.0.0", "g.js", 500)["ok"])


if __name__ == "__main__":
    unittest.main()
