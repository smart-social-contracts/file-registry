"""An approval names the package digest of the files the registry holds (src/main.py, "The package digest an approval
names"). The digests of tests/fixtures/package-digest-vectors.json, the same file as in realms-gos, are the ones a
realm's install computes; the registry computes them too, over the bytes it holds."""

import base64
import hashlib
import json
import os
import unittest

from tests.test_unit import TempRegistry, _mock_ic, _mod

VECTORS = os.path.join(os.path.dirname(__file__), "fixtures", "package-digest-vectors.json")
with open(VECTORS, encoding="utf-8") as _f:
    PACKAGES = json.load(_f)["packages"]
CHUNK = 64 * 1024  # what the uploaders send per chunk


def body(spec):
    if "text" in spec:
        return spec["text"].encode()
    pattern = spec["pattern"].encode()
    return (pattern * (spec["length"] // len(pattern) + 1))[: spec["length"]]


def digest_of(files):
    """The package digest a realm computes of ``files``, every one of which it takes."""
    lines = "".join(f"{p}\t{hashlib.sha256(files[p]).hexdigest()}\n" for p in sorted(files, key=lambda p: p.encode()))
    return "sha256:" + hashlib.sha256(("realms-gos/package-digest 1\n" + lines).encode()).hexdigest()


class RegistryCase(TempRegistry):

    def setUp(self):
        super().setUp()
        _mod._save_acl({_mod.APPROVERS_NAMESPACE: ["approver-principal"], "*": ["publisher-principal"]})

    def store(self, namespace, path, data, controller=False):
        """As the uploaders do: one call for a small file, chunks and a finalize for one larger than a chunk. Only a
        controller writes past what a package namespace may hold."""
        _mock_ic.set_caller("controller-principal" if controller else "publisher-principal")
        _mock_ic.set_controller(controller)
        try:
            if len(data) <= CHUNK:
                reply = json.loads(_mod.store_file(json.dumps({
                    "namespace": namespace, "path": path, "content_b64": base64.b64encode(data).decode()})))
            else:
                total = (len(data) + CHUNK - 1) // CHUNK
                for i in range(total):
                    _mod.store_file_chunk(json.dumps({
                        "namespace": namespace, "path": path, "chunk_index": i, "total_chunks": total,
                        "data_b64": base64.b64encode(data[i * CHUNK:(i + 1) * CHUNK]).decode()}))
                reply = json.loads(_mod.finalize_chunked_file(json.dumps({"namespace": namespace, "path": path})))
        finally:
            _mock_ic.set_controller(False)
        self.assertTrue(reply.get("ok"), reply)

    def store_package(self, package):
        for path, spec in package["files"].items():
            self.store(package["namespace"], path, body(spec))

    def decide(self, namespace, status="approved", digest=None, controller=False):
        _mock_ic.set_caller("controller-principal" if controller else "approver-principal")
        _mock_ic.set_controller(controller)
        args = {"namespace": namespace, "status": status, "notes": ""}
        if digest is not None:
            args["digest"] = digest
        try:
            return json.loads(_mod.set_namespace_approval(json.dumps(args)))
        finally:
            _mock_ic.set_controller(False)

    def approval(self, namespace):
        return json.loads(_mod.get_namespace_approval_icc(namespace))


class TestTheVectors(RegistryCase):

    def test_the_registry_computes_the_digest_a_realm_computes_of_each_package(self):
        for package in PACKAGES:
            with self.subTest(package["name"]):
                self.store_package(package)
                self.assertEqual(_mod._package_digest(package["namespace"]), (package["digest"], None))
                reply = self.decide(package["namespace"], digest=package["digest"])
                self.assertTrue(reply.get("ok"), reply)
                self.assertEqual(reply["digest"], package["digest"])
                approval = self.approval(package["namespace"])
                self.assertTrue(approval["approved"])
                self.assertEqual(approval["digest"], package["digest"])

    def test_the_vectors_include_a_file_larger_than_an_upload_chunk(self):
        self.assertTrue(any(len(body(s)) > 2 * CHUNK for p in PACKAGES for s in p["files"].values()))


class TestWhoNamesTheDigest(RegistryCase):

    PACKAGE = PACKAGES[0]

    def setUp(self):
        super().setUp()
        self.ns = self.PACKAGE["namespace"]
        self.store_package(self.PACKAGE)

    def test_an_approver_that_is_not_a_controller_must_name_it(self):
        reply = self.decide(self.ns)
        self.assertIn("an approval names the package digest the reviewer saw", reply["error"])
        self.assertFalse(self.approval(self.ns)["approved"])

    def test_a_digest_that_is_not_the_files_is_refused_with_both(self):
        other = "sha256:" + "0" * 64
        reply = self.decide(self.ns, digest=other)
        self.assertEqual(reply["error"],
                         f"the files changed since the review: reviewed {other}, now {self.PACKAGE['digest']}")
        self.assertFalse(self.approval(self.ns)["approved"])

    def test_a_digest_that_is_not_one_is_refused(self):
        for digest in ("sha256:abc", "md5:" + "0" * 32, "sha256:" + "AB" * 32):
            with self.subTest(digest):
                self.assertIn("must be sha256:", self.decide(self.ns, digest=digest)["error"])

    def test_a_controller_may_leave_it_out_and_the_record_keeps_the_files_digest(self):
        reply = self.decide(self.ns, controller=True)
        self.assertTrue(reply.get("ok"), reply)
        self.assertEqual(self.approval(self.ns)["digest"], self.PACKAGE["digest"])

    def test_a_digest_a_controller_names_is_checked_too(self):
        self.assertIn("the files changed since the review", self.decide(self.ns, digest="sha256:" + "1" * 64,
                                                                        controller=True)["error"])

    def test_a_rejection_names_no_digest(self):
        reply = self.decide(self.ns, status="rejected")
        self.assertTrue(reply.get("ok"), reply)
        self.assertEqual(self.approval(self.ns)["status"], "rejected")

    def test_a_write_after_the_approval_ends_it_whatever_digest_it_names(self):
        self.assertTrue(self.decide(self.ns, digest=self.PACKAGE["digest"]).get("ok"))
        self.store(self.ns, "frontend/dist/index.js", b"export default () => {}\n")
        self.assertFalse(self.approval(self.ns)["approved"])


class TestWhatIsNoPackage(RegistryCase):

    def test_a_namespace_without_a_manifest_has_no_digest_to_check(self):
        self.store("wasm/thing/1.0.0", "thing.wasm", b"\0asm")
        reply = self.decide("wasm/thing/1.0.0", digest="sha256:" + "0" * 64)
        self.assertEqual(reply["error"], "no package digest to check: wasm/thing/1.0.0 holds no manifest.json, so no package")
        self.assertTrue(self.decide("wasm/thing/1.0.0", controller=True).get("ok"))
        self.assertEqual(self.approval("wasm/thing/1.0.0")["digest"], "")

    def test_more_files_than_a_realm_installs_are_refused_before_they_are_read(self):
        ns = "ext/many/1.0.0"
        self.store(ns, "manifest.json", b'{"id": "many", "version": "1.0.0"}')
        for i in range(_mod.PACKAGE_FILES_MAX):
            self.store(ns, f"frontend/f{i}.js", b"x", controller=i == _mod.PACKAGE_FILES_MAX - 1)
        reply = self.decide(ns, digest="sha256:" + "0" * 64)
        self.assertEqual(reply["error"], f"no package digest to check: {ns} holds 101 files a realm would install, "
                                         "more than the 100 it takes in one install")

    def test_more_bytes_than_a_realm_installs_are_refused_before_they_are_read(self):
        ns = "ext/big/1.0.0"
        self.store(ns, "manifest.json", b'{"id": "big", "version": "1.0.0"}')
        self.store(ns, "frontend/big.js", b"x" * (_mod.PACKAGE_BYTES_MAX - 20), controller=True)
        reply = self.decide(ns, digest="sha256:" + "0" * 64)
        self.assertIn(f"more than the {_mod.PACKAGE_BYTES_MAX} it takes in one install", reply["error"])

    def test_up_to_the_limits_the_package_is_hashed(self):
        ns = "ext/edge/1.0.0"
        manifest = b'{"id": "edge", "version": "1.0.0"}'
        self.store(ns, "manifest.json", manifest)
        self.store(ns, "frontend/big.js", b"y" * (_mod.PACKAGE_BYTES_MAX - len(manifest)))
        digest, why = _mod._package_digest(ns)
        self.assertIsNone(why)
        self.assertTrue(self.decide(ns, digest=digest).get("ok"))


if __name__ == "__main__":
    unittest.main()
