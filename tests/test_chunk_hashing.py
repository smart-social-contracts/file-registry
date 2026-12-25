"""The registry hashes a chunked file as its chunks arrive (src/main.py, the note above ``_active_uploads``), and an
approval's digest takes only hashes the registry computed."""

import base64
import hashlib
import json
import os
import unittest
from unittest import mock

from tests.test_approval_digest import RegistryCase
from tests.test_unit import _load_meta, _mock_ic, _mod, _save_meta

NS = "ext/big/1.0.0"


def digest_of(files):
    """The package digest a realm computes of ``files``, every one of which it takes."""
    lines = "".join(f"{p}\t{hashlib.sha256(files[p]).hexdigest()}\n" for p in sorted(files, key=lambda p: p.encode()))
    return "sha256:" + hashlib.sha256(("realms-gos/package-digest 1\n" + lines).encode()).hexdigest()


class ChunkCase(RegistryCase):

    def chunk(self, index, total, data, namespace=NS, path="frontend/big.js"):
        _mock_ic.set_caller("publisher-principal")
        return json.loads(_mod.store_file_chunk(json.dumps({
            "namespace": namespace, "path": path, "chunk_index": index, "total_chunks": total,
            "data_b64": base64.b64encode(data).decode()})))

    def finalize(self, sha256=None, namespace=NS, path="frontend/big.js"):
        _mock_ic.set_caller("publisher-principal")
        args = {"namespace": namespace, "path": path}
        if sha256 is not None:
            args["sha256"] = sha256
        return json.loads(_mod.finalize_chunked_file(json.dumps(args)))

    def staging(self):
        return sorted(n for n in os.listdir(_mod.CHUNKS_DIR) if n != "_uploads.json")

    def held(self, namespace=NS, path="frontend/big.js"):
        reply = json.loads(_mod.get_file(json.dumps({"namespace": namespace, "path": path})))
        return base64.b64decode(reply["content_b64"]) if "content_b64" in reply else None


PARTS = [bytes([65 + i]) * 40 for i in range(6)]
WHOLE = b"".join(PARTS)


class TestTheHashOfAChunkedFile(ChunkCase):

    def test_a_chunked_file_has_the_registry_sha256_of_its_bytes(self):
        for i, part in enumerate(PARTS):
            self.assertTrue(self.chunk(i, len(PARTS), part)["ok"])
        reply = self.finalize()
        self.assertEqual((reply["sha256"], reply["sha256_source"]), (hashlib.sha256(WHOLE).hexdigest(), "registry"))
        listed = json.loads(_mod.list_files(json.dumps({"namespace": NS})))
        self.assertEqual([(f["sha256"], f["sha256_source"]) for f in listed],
                         [(hashlib.sha256(WHOLE).hexdigest(), "registry")])

    def test_chunks_out_of_order_and_sent_again_give_the_same_file_and_hash(self):
        other = b"other bytes"
        # A chunk sent again, staged (2) or appended (1, 4), changes nothing, whatever it holds.
        for i, data in ((0, PARTS[0]), (2, PARTS[2]), (2, other), (4, PARTS[4]), (1, PARTS[1]), (1, other),
                        (5, PARTS[5]), (3, PARTS[3]), (4, other)):
            self.assertTrue(self.chunk(i, len(PARTS), data)["ok"])
        reply = self.finalize()
        self.assertEqual(reply["sha256"], hashlib.sha256(WHOLE).hexdigest())
        self.assertEqual(self.held(), WHOLE)

    def test_chunk_0_starts_the_upload_and_its_hash_again(self):
        self.assertTrue(self.chunk(0, 2, b"first try, ")["ok"])
        self.assertTrue(self.chunk(0, 2, b"second ")["ok"])
        self.assertTrue(self.chunk(1, 2, b"try")["ok"])
        self.assertEqual(self.finalize()["sha256"], hashlib.sha256(b"second try").hexdigest())

    def test_a_stated_hash_that_differs_is_refused_with_both_and_nothing_is_stored(self):
        for i, part in enumerate(PARTS):
            self.chunk(i, len(PARTS), part)
        wrong = hashlib.sha256(b"what the uploader meant").hexdigest()
        refused = self.finalize(sha256=wrong)["error"]
        self.assertEqual(refused, f"{NS}/frontend/big.js: the sha256 of the 240 bytes the registry received is "
                                  f"{hashlib.sha256(WHOLE).hexdigest()}, not the {wrong} stated; nothing was "
                                  "stored: upload the file again")
        self.assertIsNone(self.held())
        self.assertEqual(self.staging(), [])
        self.assertIn("No active upload", self.finalize()["error"])

    def test_a_stated_hash_that_is_the_same_is_taken_in_any_case(self):
        for i, part in enumerate(PARTS):
            self.chunk(i, len(PARTS), part)
        self.assertTrue(self.finalize(sha256=hashlib.sha256(WHOLE).hexdigest().upper())["ok"])

    def test_an_upgrade_in_the_middle_means_starting_again_from_chunk_0(self):
        self.chunk(0, 2, b"half ")
        _mod._active_uploads.clear()  # as an upgrade leaves it
        self.assertIn("re-upload from chunk 0", self.finalize()["error"])
        self.chunk(0, 2, b"half ")
        self.chunk(1, 2, b"and half")
        self.assertEqual(self.finalize()["sha256"], hashlib.sha256(b"half and half").hexdigest())


class TestWhatOneMessageHashes(ChunkCase):
    """With HASH_BYTES_PER_MESSAGE at 100, a message appends two 40-byte chunks at most. Chunk 0 starts an upload, so
    the chunks that come early are the ones after it."""

    def setUp(self):
        super().setUp()
        self.limit = mock.patch.object(_mod, "HASH_BYTES_PER_MESSAGE", 100)
        self.limit.start()
        self.appended = []
        real = _mod._append_chunk

        def counted(assembly, st, data):
            if self.appended:
                self.appended[-1] += len(data)
            real(assembly, st, data)

        self.count = mock.patch.object(_mod, "_append_chunk", counted)
        self.count.start()

    def tearDown(self):
        self.count.stop()
        self.limit.stop()
        super().tearDown()

    def send(self, call):
        self.appended.append(0)
        return call()

    def early(self):
        """Chunk 0, then 2 to 5 early: staged, nothing appended."""
        self.assertEqual(self.send(lambda: self.chunk(0, 6, PARTS[0]))["uploaded"], 1)
        for i in range(2, 6):
            self.assertEqual(self.send(lambda: self.chunk(i, 6, PARTS[i]))["uploaded"], 1)

    def test_chunks_that_came_early_are_appended_a_few_a_message_and_any_later_call_carries_on(self):
        self.early()
        self.assertEqual(self.send(lambda: self.chunk(1, 6, PARTS[1]))["uploaded"], 3)  # its own chunk and one staged
        self.assertEqual(self.send(lambda: self.chunk(1, 6, PARTS[1]))["uploaded"], 5)  # chunk 1 again carries on
        done = self.send(lambda: self.finalize())
        self.assertTrue(done["ok"], done)
        self.assertEqual(done["sha256"], hashlib.sha256(WHOLE).hexdigest())
        self.assertEqual(self.appended, [40, 0, 0, 0, 0, 80, 80, 40])

    def test_finalize_asks_to_be_called_again_while_staged_chunks_remain(self):
        self.early()
        self.send(lambda: self.chunk(1, 6, PARTS[1]))  # appends chunks 1 and 2
        first = self.send(lambda: self.finalize())  # appends 3 and 4
        self.assertEqual((first.get("again"), first["uploaded"], first["total_chunks"]), (True, 5, 6))
        self.assertIn("assembled 5 of 6 chunks; the others are here", first["error"])
        done = self.send(lambda: self.finalize())  # appends 5, and stores the file
        self.assertTrue(done["ok"], done)
        self.assertEqual(self.held(), WHOLE)
        self.assertEqual(self.appended, [40, 0, 0, 0, 0, 80, 80, 40])

    def test_a_chunk_too_large_to_hash_in_one_message_is_refused_with_the_size_that_fits(self):
        refused = self.chunk(0, 1, b"x" * 101)["error"]
        self.assertEqual(refused, "chunk 0 of 101 bytes is more than the 100 bytes the registry hashes in one "
                                  "message: send the file in chunks of at most that many bytes")
        self.assertTrue(self.chunk(0, 1, b"x" * 100)["ok"])
        _mock_ic.set_caller("publisher-principal")
        refused = json.loads(_mod.store_file(json.dumps({"namespace": NS, "path": "frontend/one.js",
                                                         "content_b64": base64.b64encode(b"y" * 101).decode()})))
        self.assertIn("a file of 101 bytes is more than the 100 bytes the registry hashes in one message: send it in "
                      "chunks", refused["error"])

    def test_the_limits_are_what_one_message_hashes(self):
        self.limit.stop()
        try:
            self.assertEqual(_mod.HASH_BYTES_PER_MESSAGE, 256 * 1024)
            self.assertIn("chunk 0 of 262,145 bytes is more than the 262,144 bytes",
                          self.chunk(0, 1, b"x" * (256 * 1024 + 1))["error"])
        finally:
            self.limit.start()


class TestTheDigestTakesOnlyTheRegistrysHashes(ChunkCase):

    def package(self, frontend_parts):
        manifest = b'{"id": "big", "version": "1.0.0"}'
        self.store(NS, "manifest.json", manifest)
        for i, part in enumerate(frontend_parts):
            self.chunk(i, len(frontend_parts), part)
        self.assertTrue(self.finalize()["ok"])
        return {"manifest.json": manifest, "frontend/big.js": b"".join(frontend_parts)}

    def test_an_approval_hashes_no_file_the_registry_hashed_as_it_arrived(self):
        files = self.package(PARTS)
        with mock.patch.object(_mod, "_hash_feed", side_effect=AssertionError("hashed a file again")):
            reply = self.decide(NS, digest=digest_of(files))
        self.assertTrue(reply.get("ok"), reply)
        self.assertEqual(self.approval(NS)["digest"], digest_of(files))

    def stored_before(self, files, sha256="0" * 64, source="uploader"):
        """As a chunked upload before the registry hashed chunks left the record: the uploader's stated hash."""
        meta = _load_meta(NS)
        for path in files:
            meta["files"][path].update(sha256=sha256, sha256_source=source)
        _save_meta(NS, meta)

    def test_one_file_to_upload_again_is_named_as_one(self):
        files = self.package([b"z" * 120, b"z" * 120])
        self.stored_before(["frontend/big.js"])
        with mock.patch.object(_mod, "HASH_BYTES_PER_MESSAGE", 200):
            self.assertIn("no hash of its own for 1 file of", self.decide(NS, digest=digest_of(files))["error"])

    def test_a_file_stored_before_is_hashed_on_the_spot_and_its_stated_hash_never_used(self):
        files = self.package(PARTS)
        for source in ("uploader", None):
            with self.subTest(source=source):
                self.stored_before(["frontend/big.js"], source=source)
                self.assertEqual(_mod._package_digest(NS), (digest_of(files), None))
                self.assertTrue(self.decide(NS, digest=digest_of(files)).get("ok"))

    def test_a_package_with_more_unhashed_bytes_than_one_message_hashes_names_the_files_to_upload_again(self):
        files = self.package(PARTS)
        self.stored_before(["manifest.json", "frontend/big.js"])
        with mock.patch.object(_mod, "HASH_BYTES_PER_MESSAGE", 200):
            refused = self.decide(NS, digest=digest_of(files))["error"]
            size = len(files["manifest.json"]) + len(files["frontend/big.js"])
            self.assertEqual(refused, f"the registry has no hash of its own for 2 files of {NS}, {size} bytes, more "
                                      "than the 200 it hashes in one message: upload them again, and it hashes them "
                                      "as they arrive: frontend/big.js, manifest.json")
            self.assertEqual(self.decide(NS, controller=True)["error"], refused)
            self.assertTrue(self.decide(NS, status="rejected").get("ok"))
            big = files["frontend/big.js"]
            self.chunk(0, 2, big[:120])  # uploaded again: hashed as it arrives
            self.chunk(1, 2, big[120:])
            self.assertTrue(self.finalize()["ok"])
            self.assertTrue(self.decide(NS, digest=digest_of(files)).get("ok"))


class TestReadsGiveTheKeptHash(ChunkCase):
    """get_file and get_file_at_version are queries, which cannot hash more than a few KB: they give the hash kept."""

    def read_at(self, version):
        return json.loads(_mod.get_file_at_version(json.dumps({"namespace": NS, "path": "frontend/one.js",
                                                                "version": version})))

    def test_every_version_is_read_with_the_hash_and_source_kept_for_it(self):
        self.store(NS, "frontend/one.js", b"first")
        self.store(NS, "frontend/one.js", b"second")
        meta = _load_meta(NS)  # the first as a chunked upload from before the registry hashed chunks left it
        meta["files"]["frontend/one.js"]["history"][0].update(sha256="stated", sha256_source="uploader")
        _save_meta(NS, meta)
        with mock.patch.object(_mod.hashlib, "sha256", side_effect=AssertionError("hashed in a query")):
            first, second = self.read_at(1), self.read_at(2)
            current = json.loads(_mod.get_file(json.dumps({"namespace": NS, "path": "frontend/one.js"})))
        self.assertEqual((first["sha256"], first["sha256_source"]), ("stated", "uploader"))
        self.assertEqual(base64.b64decode(first["content_b64"]), b"first")
        kept = (hashlib.sha256(b"second").hexdigest(), "registry")
        self.assertEqual((second["sha256"], second["sha256_source"]), kept)
        self.assertEqual((current["sha256"], current["sha256_source"]), kept)

    def test_a_file_kept_with_no_hash_is_read_with_none(self):
        self.store(NS, "frontend/one.js", b"old")
        meta = _load_meta(NS)
        meta["files"]["frontend/one.js"].update(sha256="")
        del meta["files"]["frontend/one.js"]["sha256_source"]
        _save_meta(NS, meta)
        current = json.loads(_mod.get_file(json.dumps({"namespace": NS, "path": "frontend/one.js"})))
        self.assertEqual((current["sha256"], current["sha256_source"]), ("", "unknown"))


if __name__ == "__main__":
    unittest.main()
