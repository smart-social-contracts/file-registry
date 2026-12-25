"""What a write may keep with a file is bounded: its path, its namespace, its content type, an approval's notes, and the
namespace's index as a whole. Files stored before stay readable and deletable."""

import base64
import json
import os
import unittest
from unittest import mock

from tests.test_approval_digest import RegistryCase
from tests.test_unit import _load_meta, _load_namespaces, _mock_ic, _mod, _save_meta


class LimitCase(RegistryCase):

    def write(self, namespace, path, content=b"x", content_type=None):
        _mock_ic.set_caller("publisher-principal")
        args = {"namespace": namespace, "path": path, "content_b64": base64.b64encode(content).decode()}
        if content_type is not None:
            args["content_type"] = content_type
        return json.loads(_mod.store_file(json.dumps(args)))

    def chunk(self, namespace, path, content_type=None):
        _mock_ic.set_caller("publisher-principal")
        args = {"namespace": namespace, "path": path, "chunk_index": 0, "total_chunks": 1,
                "data_b64": base64.b64encode(b"x").decode()}
        if content_type is not None:
            args["content_type"] = content_type
        return json.loads(_mod.store_file_chunk(json.dumps(args)))


class TestNames(LimitCase):

    def test_a_path_is_at_most_512_bytes_in_32_parts_of_at_most_255(self):
        ns = "frontend/site/1.0.0"
        longest = "a" * 255 + "/" + "b" * 254 + "/c"
        self.assertEqual(len(longest.encode()), 512)
        self.assertTrue(self.write(ns, longest).get("ok"))
        self.assertTrue(self.write(ns, "/".join(["p"] * 32)).get("ok"))
        self.assertTrue(self.write(ns, "é" * 127 + "/" + "é" * 127).get("ok"))  # parts of 254 bytes
        for path in (longest + "c", "/".join(["p"] * 33), "c" * 256, "é" * 128):
            for reply in (self.write(ns, path), self.chunk(ns, path)):
                self.assertIn("is longer than 512 bytes, has more than 32 parts or a part longer than 255 bytes",
                              reply["error"])

    def test_a_namespace_is_at_most_128_bytes_in_8_parts(self):
        self.assertTrue(self.write("x/" + "n" * 126, "f").get("ok"))
        self.assertTrue(self.write("/".join(["n"] * 8), "f").get("ok"))
        for ns in ("x/" + "n" * 127, "/".join(["n"] * 9)):
            for reply in (self.write(ns, "f"), self.chunk(ns, "f")):
                self.assertIn("is longer than 128 bytes or has more than 8 parts", reply["error"])
        self.assertEqual(sorted(_load_namespaces()), ["n/n/n/n/n/n/n/n", "x/" + "n" * 126])


class TestContentType(LimitCase):

    def test_a_content_type_is_a_short_printable_mime_type(self):
        ns = "frontend/site/1.0.0"
        for good in ("text/plain; charset=utf-8", "a" * 255):
            self.assertTrue(self.write(ns, "good.txt", content_type=good).get("ok"), good)
        refused = "content_type must be a MIME type of at most 255 printable ASCII characters"
        for bad in ("a" * 256, "text/plain\r\nX-Other: 1", "text/\x00plain", "texte/été", 5, ["text/plain"],
                    {"type": "text"}):
            self.assertEqual(self.write(ns, "bad.txt", content_type=bad), {"error": refused}, repr(bad))
            self.assertEqual(self.chunk(ns, "bad.bin", content_type=bad), {"error": refused}, repr(bad))
        self.assertEqual([p for p in _load_meta(ns)["files"]], ["good.txt"])

    def test_none_stated_is_guessed_from_the_path(self):
        self.assertTrue(self.write("frontend/site/1.0.0", "index.html").get("ok"))
        self.assertEqual(_load_meta("frontend/site/1.0.0")["files"]["index.html"]["content_type"],
                         "text/html")


class TestNotes(LimitCase):

    def test_notes_are_text_of_at_most_4096_characters(self):
        self.store("ext/n/1.0.0", "manifest.json", b'{"id": "n", "version": "1.0.0"}')
        refused = {"error": "notes must be text of at most 4096 characters"}
        for notes in ("n" * 4097, ["a"], {"a": 1}, 5):
            _mock_ic.set_caller("approver-principal")
            reply = json.loads(_mod.set_namespace_approval(json.dumps(
                {"namespace": "ext/n/1.0.0", "status": "rejected", "notes": notes})))
            self.assertEqual(reply, refused, repr(notes)[:40])
        _mock_ic.set_caller("approver-principal")
        self.assertTrue(json.loads(_mod.set_namespace_approval(json.dumps(
            {"namespace": "ext/n/1.0.0", "status": "rejected", "notes": "n" * 4096}))).get("ok"))


class TestTheIndexOfANamespace(LimitCase):

    def test_a_write_that_would_grow_the_index_past_its_cap_is_refused(self):
        ns = "ext/idx/1.0.0"
        with mock.patch.object(_mod, "PACKAGE_INDEX_BYTES_MAX", 4000):
            n = 0
            while True:
                reply = self.write(ns, f"frontend/{'f' * 100}{n}.js", b"")
                if "error" in reply:
                    break
                n += 1
            self.assertIn(f"the index of namespace {ns}, its files and their kept copies,", reply["error"])
            self.assertIn("the limit is 4,000: delete files it no longer needs", reply["error"])
            self.assertLessEqual(os.path.getsize(_mod._meta_path(ns)), 4000)
            # a delete is never refused, and makes room again
            self.assertTrue(json.loads(_mod.delete_file(json.dumps(
                {"namespace": ns, "path": f"frontend/{'f' * 100}0.js"}))).get("ok"))
            self.assertTrue(self.write(ns, "frontend/again.js", b"").get("ok"))

    def test_the_index_cap_is_in_utf8_bytes_as_the_canister_writes_json(self):
        from tests.test_catalogue_bounds import EMOJI, canister_json

        ns = "ext/wide/1.0.0"
        with mock.patch.object(_mod, "PACKAGE_INDEX_BYTES_MAX", 4000), canister_json():
            n = 0
            while True:
                reply = self.write(ns, f"frontend/{EMOJI * 25}{n}.js", b"")
                if "error" in reply:
                    break
                n += 1
            self.assertIn(f"the index of namespace {ns}, its files and their kept copies,", reply["error"])
            self.assertIn(EMOJI, open(_mod._meta_path(ns), encoding="utf-8").read())
            self.assertLessEqual(os.path.getsize(_mod._meta_path(ns)), 4000)

    def test_a_replacement_in_a_full_index_drops_the_oldest_copies_instead_of_refusing(self):
        ns = "ext/rewritten/1.0.0"
        with mock.patch.object(_mod, "PACKAGE_INDEX_BYTES_MAX", 6000):
            for n in range(40):  # one file written again and again: its old versions fill the index
                self.assertTrue(self.write(ns, "frontend/app.js", b"v%d" % n).get("ok"), n)
            self.assertTrue(self.write(ns, "frontend/other.js", b"x").get("ok"))
            self.assertTrue(self.write(ns, "frontend/other.js", b"y").get("ok"))  # a replacement, the index full
            self.assertLessEqual(os.path.getsize(_mod._meta_path(ns)), 6000)
            history = [h["version"] for h in _load_meta(ns)["files"]["frontend/app.js"]["history"]]
            self.assertEqual(history, sorted(history))
            self.assertGreater(history[0], 1)  # the oldest copies went first

    def test_an_index_already_past_its_cap_drops_old_copies_and_stays_readable_and_deletable(self):
        ns = "ext/big/1.0.0"
        self.assertTrue(self.write(ns, "manifest.json", b'{"id": "big", "version": "1.0.0"}').get("ok"))
        meta = _load_meta(ns)  # as a registry without the cap let it grow
        meta["files"]["manifest.json"]["history"] = [{"version": v, "size": 0, "content_type": "t" * 1000,
                                                      "updated": v} for v in range(300)]
        _save_meta(ns, meta)
        self.assertGreater(os.path.getsize(_mod._meta_path(ns)), _mod.PACKAGE_INDEX_BYTES_MAX)
        self.assertEqual([f["path"] for f in json.loads(_mod.list_files(json.dumps({"namespace": ns})))],
                         ["manifest.json"])
        self.assertTrue(self.write(ns, "frontend/new.js").get("ok"))
        self.assertLessEqual(os.path.getsize(_mod._meta_path(ns)), _mod.PACKAGE_INDEX_BYTES_MAX)
        self.assertTrue(json.loads(_mod.delete_file(json.dumps({"namespace": ns, "path": "manifest.json"}))).get("ok"))

    def test_a_controller_is_not_limited(self):
        with mock.patch.object(_mod, "PACKAGE_INDEX_BYTES_MAX", 100):
            _mock_ic.set_caller("controller-principal")
            _mock_ic.set_controller(True)
            try:
                reply = json.loads(_mod.store_file(json.dumps({
                    "namespace": "ext/c/1.0.0", "path": "manifest.json",
                    "content_b64": base64.b64encode(b"{}").decode()})))
            finally:
                _mock_ic.set_controller(False)
            self.assertTrue(reply.get("ok"), reply)


if __name__ == "__main__":
    unittest.main()
