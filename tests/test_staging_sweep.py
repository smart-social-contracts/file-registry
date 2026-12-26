"""The sweep of unfinished chunked uploads, which every chunk call runs, does a bounded part of the work per message:
at most SWEEP_UPLOADS_MAX uploads forgotten and SWEEP_FILES_MAX staged files removed, the uploads' record written once;
the next calls go on until none is left."""

import base64
import json
import os
import unittest
from unittest import mock

from tests.test_approval_digest import RegistryCase
from tests.test_unit import _mock_ic, _mod


class TestTheSweepIsBounded(RegistryCase):

    def start(self, n, staged=0):
        _mock_ic.set_caller("publisher-principal")
        for i in range(n):
            for index in [0] + list(range(2, 2 + staged)):
                reply = json.loads(_mod.store_file_chunk(json.dumps({
                    "namespace": "wasm/w/1.0.0", "path": f"f{i}.wasm", "chunk_index": index,
                    "total_chunks": 2 + staged, "data_b64": base64.b64encode(b"x").decode()})))
                self.assertTrue(reply.get("ok"), reply)

    def staging_files(self):
        return [n for n in os.listdir(_mod.CHUNKS_DIR) if n != "_uploads.json"]

    def sweep_counting_writes(self):
        writes = []
        real = _mod._save_json

        def counted(path, value):
            if path == _mod._uploads_file():
                writes.append(len(value))
            real(path, value)

        with mock.patch.object(_mod, "_save_json", counted):
            _mod._sweep_staging()
        return writes

    def test_uploads_an_upgrade_cut_short_are_forgotten_a_few_a_message(self):
        self.start(30)
        _mod._active_uploads.clear()  # as an upgrade leaves it
        left = []
        while _mod._load_json(_mod._uploads_file(), {}):
            writes = self.sweep_counting_writes()
            self.assertEqual(len(writes), 1)
            left.append(writes[0])
        self.assertEqual(left, [22, 14, 6, 0])
        self.assertEqual(self.staging_files(), [])
        self.assertEqual(self.sweep_counting_writes(), [])  # nothing to do, nothing written

    def test_staged_files_are_removed_at_most_so_many_a_message(self):
        self.start(12, staged=8)  # each upload: its assembly and 8 staged chunks
        self.assertEqual(len(self.staging_files()), 12 * 9)
        _mod._active_uploads.clear()
        counts = []
        while self.staging_files() or _mod._load_json(_mod._uploads_file(), {}):
            before = len(self.staging_files())
            _mod._sweep_staging()
            counts.append(before - len(self.staging_files()))
        self.assertTrue(all(c <= _mod.SWEEP_FILES_MAX for c in counts), counts)
        self.assertEqual(sum(counts), 12 * 9)

    def test_a_sweep_stops_at_its_number_of_files_and_leaves_a_folder(self):
        os.makedirs(os.path.join(_mod.CHUNKS_DIR, "folder"))
        for n in range(5):
            with open(os.path.join(_mod.CHUNKS_DIR, f"left{n}_0000"), "wb"):
                pass
        with mock.patch.object(_mod, "SWEEP_FILES_MAX", 2):
            for left in (4, 2, 1, 1):
                _mod._sweep_staging()
                self.assertEqual(len(self.staging_files()), left)
        self.assertEqual(self.staging_files(), ["folder"])

    def test_an_upload_in_progress_is_never_swept(self):
        self.start(3)
        for _ in range(3):
            _mod._sweep_staging()
        self.assertEqual(len(_mod._load_json(_mod._uploads_file(), {})), 3)
        self.assertEqual(len(self.staging_files()), 3)


if __name__ == "__main__":
    unittest.main()
