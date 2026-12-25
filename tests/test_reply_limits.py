"""A file larger than one reply carries is answered with a sentence before it is read: over HTTP, by get_file and by
get_file_at_version. It stays readable in pieces with get_file_chunk."""

import base64
import builtins
import json
import unittest
from unittest import mock

from tests.test_approval_digest import RegistryCase
from tests.test_unit import _mod

NS, PATH = "wasm/big/1.0.0", "big.wasm"


class TestALargeFileIsNotReadWhole(RegistryCase):

    def setUp(self):
        super().setUp()
        self.store(NS, PATH, b"w" * 3000)
        self.store(NS, PATH, b"v" * 3000)  # the first is kept as version 1
        self.opened = []
        real = builtins.open

        def recording_open(file, *args, **kwargs):
            self.opened.append(str(file))
            return real(file, *args, **kwargs)

        self.patches = [mock.patch.object(_mod, "HTTP_BODY_MAX", 2000), mock.patch.object(_mod, "GET_FILE_MAX", 2000),
                        mock.patch("builtins.open", recording_open)]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        super().tearDown()

    def read_of_the_file(self):
        return [f for f in self.opened if f.endswith(PATH) or "/__versions/" in f]

    def test_http_answers_413_without_reading_the_file(self):
        reply = _mod._handle_http({"method": "GET", "url": f"/{NS}/{PATH}"})
        self.assertEqual(reply["status_code"], 413)
        self.assertEqual(json.loads(reply["body"]), {"error": f"{NS}/{PATH} is 3,000 bytes, more than one HTTP reply "
                                                              "carries (2,000): read it in pieces with get_file_chunk"})
        self.assertEqual(self.read_of_the_file(), [])

    def test_get_file_and_get_file_at_version_answer_without_reading_the_file(self):
        self.assertEqual(json.loads(_mod.get_file(json.dumps({"namespace": NS, "path": PATH}))),
                         {"error": f"{NS}/{PATH} is 3,000 bytes, more than get_file carries (2,000): read it in pieces "
                                   "with get_file_chunk"})
        self.assertIn(f"version 1 of {NS}/{PATH} is 3,000 bytes, more than get_file_at_version carries", json.loads(
            _mod.get_file_at_version(json.dumps({"namespace": NS, "path": PATH, "version": 1})))["error"])
        self.assertEqual(self.read_of_the_file(), [])

    def test_the_file_stays_readable_in_pieces_and_a_small_one_whole(self):
        got, offset = b"", 0
        while True:
            chunk = json.loads(_mod.get_file_chunk(json.dumps({"namespace": NS, "path": PATH, "offset": offset})))
            got += base64.b64decode(chunk["content_b64"])
            offset += chunk["length"]
            if chunk["eof"]:
                break
        self.assertEqual(got, b"v" * 3000)
        self.store(NS, "small.txt", b"s" * 2000)
        self.assertEqual(_mod._handle_http({"method": "GET", "url": f"/{NS}/small.txt"})["body"], b"s" * 2000)


if __name__ == "__main__":
    unittest.main()
