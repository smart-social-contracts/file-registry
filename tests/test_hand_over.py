"""hand_over_package: a granter (or a controller) hands a package, every namespace under ``<kind>/<id>``, from one
publisher to another, all at once or not at all. The new owner publishes and owns the namespaces; the former one can
do nothing there any more; files stay credited to whoever wrote them, and approvals stay."""

import base64
import hashlib
import json
import unittest

from tests.test_approval_digest import RegistryCase
from tests.test_unit import _load_meta, _load_namespaces, _mock_ic, _mod, _save_acl

ALICE = "alice-principal"  # the publisher a package is handed over from (as a test names it)
NEW_OWNER = "2eqns-rmzes-7npxw-dxpw2-qdy2s-mw6ix-svdo2-oya7o-a6ldc-sqgwh-bqe"  # another, longer canonical text
BOB = "vqmfn-utxao-c3vg7-otgyx-e4n2l-qh7j2-qreph-tpaly-xfgfn-vxqnr-wae"  # the new owner, in canonical text
GRANTER = "marketplace-canister"
MANIFEST = b'{"id": "pkg", "version": "1.0.0"}'


def digest_of(files):
    lines = "".join(f"{p}\t{hashlib.sha256(files[p]).hexdigest()}\n" for p in sorted(files, key=lambda p: p.encode()))
    return "sha256:" + hashlib.sha256(("realms-gos/package-digest 1\n" + lines).encode()).hexdigest()


class HandOverCase(RegistryCase):

    def setUp(self):
        super().setUp()
        acl = _mod._load_acl()
        acl["_granters"] = [GRANTER]
        for ns in ("ext/pkg/1.0.0", "ext/pkg/1.1.0", "codex/pkg/0.1.0"):
            acl[ns] = [ALICE]
        _save_acl(acl)
        for ns in ("ext/pkg/1.0.0", "ext/pkg/1.1.0", "codex/pkg/0.1.0"):
            self.write(ALICE, ns, "manifest.json", MANIFEST)

    def write(self, who, namespace, path, data):
        _mock_ic.set_caller(who)
        return json.loads(_mod.store_file(json.dumps({"namespace": namespace, "path": path,
                                                       "content_b64": base64.b64encode(data).decode()})))

    def hand_over(self, root="ext/pkg", giver=ALICE, taker=BOB, caller=GRANTER):
        _mock_ic.set_caller(caller)
        return json.loads(_mod.hand_over_package(json.dumps({"root": root, "from": giver, "to": taker})))

    def state(self):
        return json.dumps([_mod._load_acl(), _load_namespaces()], sort_keys=True)


class TestAPackageChangesHands(HandOverCase):

    def test_the_new_owner_publishes_and_owns_every_namespace_of_the_package(self):
        reply = self.hand_over()
        self.assertEqual(reply, {"ok": True, "root": "ext/pkg", "from": ALICE, "to": BOB,
                                 "namespaces": ["codex/pkg/0.1.0", "ext/pkg/1.0.0", "ext/pkg/1.1.0"]})
        acl, namespaces = _mod._load_acl(), _load_namespaces()
        for ns in reply["namespaces"]:
            self.assertEqual((acl[ns], namespaces[ns]["owner"]), ([BOB], BOB))
        self.assertTrue(self.write(BOB, "ext/pkg/1.1.0", "frontend/app.js", b"bob's").get("ok"))
        _mock_ic.set_caller(GRANTER)  # and the granter can give the new owner the next version
        self.assertTrue(json.loads(_mod.grant_publish(json.dumps({"namespace": "ext/pkg/2.0.0",
                                                                    "principal": BOB}))).get("ok"))
        self.assertEqual(_load_meta("ext/pkg/1.0.0")["files"]["manifest.json"]["by"], ALICE)  # files stay credited

    def begin_an_upload_then_hand_over(self):
        _mock_ic.set_caller(ALICE)
        json.loads(_mod.store_file_chunk(json.dumps({  # an upload begun before the hand-over
            "namespace": "ext/pkg/1.1.0", "path": "frontend/big.js", "chunk_index": 0, "total_chunks": 2,
            "data_b64": base64.b64encode(b"half").decode()})))
        self.assertTrue(self.hand_over().get("ok"))
        _mock_ic.set_caller(ALICE)

    def test_the_former_owner_can_no_longer_store_under_the_root(self):
        self.begin_an_upload_then_hand_over()
        self.assertIn("Unauthorized", self.write(ALICE, "ext/pkg/1.0.0", "frontend/x.js", b"x")["error"])

    def test_the_former_owner_can_no_longer_delete_under_the_root(self):
        self.begin_an_upload_then_hand_over()
        self.assertIn("Unauthorized", json.loads(_mod.delete_file(json.dumps(
            {"namespace": "ext/pkg/1.0.0", "path": "manifest.json"})))["error"])

    def test_the_former_owner_can_no_longer_finish_an_earlier_upload(self):
        self.begin_an_upload_then_hand_over()
        self.assertEqual(_mod._load_json(_mod._uploads_file(), {}), {})  # its staging is gone
        self.assertIn("Unauthorized", json.loads(_mod.store_file_chunk(json.dumps({
            "namespace": "ext/pkg/1.1.0", "path": "frontend/big.js", "chunk_index": 1, "total_chunks": 2,
            "data_b64": base64.b64encode(b"half").decode()})))["error"])
        self.assertIn("Unauthorized", json.loads(_mod.finalize_chunked_file(json.dumps(
            {"namespace": "ext/pkg/1.1.0", "path": "frontend/big.js"})))["error"])

    def test_an_approved_version_stays_approved_and_installable(self):
        _mock_ic.set_caller("approver-principal")
        self.assertTrue(json.loads(_mod.set_namespace_approval(json.dumps({
            "namespace": "ext/pkg/1.0.0", "status": "approved",
            "digest": digest_of({"manifest.json": MANIFEST})}))).get("ok"))
        before = self.approval("ext/pkg/1.0.0")
        self.assertTrue(self.hand_over().get("ok"))
        after = self.approval("ext/pkg/1.0.0")
        self.assertEqual(after, before)
        self.assertTrue(after["approved"])
        self.assertEqual(after["digest"], digest_of({"manifest.json": MANIFEST}))

    def test_a_root_with_nothing_published_yet_hands_over_nothing(self):
        before = self.state()
        self.assertEqual(self.hand_over(root="ext/newcomer"), {"ok": True, "root": "ext/newcomer", "from": ALICE,
                                                                "to": BOB, "namespaces": []})
        self.assertEqual(self.state(), before)

    def test_a_controller_may_hand_over_too(self):
        _mock_ic.set_controller(True)
        try:
            self.assertTrue(self.hand_over(caller="controller-principal").get("ok"))
        finally:
            _mock_ic.set_controller(False)


class TestAHandOverIsAllOrNothing(HandOverCase):

    def refused(self, reply_text, **kwargs):
        before = self.state()
        reply = self.hand_over(**kwargs)
        self.assertIn(reply_text, reply.get("error", ""), kwargs)
        self.assertEqual(self.state(), before, kwargs)

    def test_a_malformed_root_is_refused(self):
        for root in ("ext", "ext/pkg/1.0.0", "wasm/pkg", "ext/", "/pkg", "ext/a b"):
            self.refused("root must be exactly <kind>/<id>", root=root)

    def test_a_new_owner_not_in_canonical_text_or_a_name_of_the_registrys_is_refused(self):
        for taker in (BOB.upper(), BOB.replace("-", "", 1), BOB[:-1] + ("a" if BOB[-1] != "a" else "b"), "*",
                      "_granters", "2vxsx-fae", "bob", ""):
            self.refused("to must be a principal in its canonical text form", taker=taker)
        self.refused("from and to are the same principal", giver=BOB, taker=BOB)

    def test_a_namespace_under_the_root_of_another_publisher_refuses_the_whole(self):
        acl = _mod._load_acl()
        acl["codex/pkg/0.2.0"] = ["carol"]
        _save_acl(acl)
        self.refused("'codex/pkg/0.2.0' under ext/pkg is not published by alice-principal")

    def test_the_new_owner_past_its_namespace_limit_refuses_the_whole(self):
        _mock_ic.set_caller("controller-principal")
        _mock_ic.set_controller(True)
        try:
            json.loads(_mod.set_publisher_limit(json.dumps({"principal": BOB, "namespaces": 2, "bytes": 10 ** 9})))
        finally:
            _mock_ic.set_controller(False)
        self.refused("the namespaces " + BOB + " owns, with this package's, would be 3 namespaces; the limit is 2")

    def test_a_fleet_grant_is_not_a_namespaces_own_and_moves_nothing(self):
        acl = _mod._load_acl()
        acl["*"] = acl.get("*", []) + [ALICE]
        _save_acl(acl)
        self.write(ALICE, "ext/pkg/1.2.0", "manifest.json", MANIFEST)  # through "*" only: no list of its own
        self.refused("'ext/pkg/1.2.0' under ext/pkg is not published by alice-principal")
        acl = _mod._load_acl()
        acl["ext/pkg/1.2.0"] = [ALICE]
        _save_acl(acl)
        self.assertTrue(self.hand_over().get("ok"))
        self.assertIn(ALICE, _mod._load_acl()["*"])

    def test_only_a_granter_or_a_controller_hands_over(self):
        for caller in (ALICE, BOB, "stranger"):
            self.refused("Unauthorized", caller=caller)


class TestCanonicalPrincipalText(unittest.TestCase):
    """The check needs neither base32 nor binascii, which the canister's Python lacks."""

    def test_canonical_text_is_recognised_without_base32_or_binascii(self):
        import binascii
        from unittest import mock

        def missing(*args, **kwargs):
            raise AttributeError("not in the canister's Python")

        with mock.patch.object(base64, "b32decode", missing), mock.patch.object(base64, "b32encode", missing), \
                mock.patch.object(binascii, "crc32", missing):
            for text in ("aaaaa-aa", "2vxsx-fae", "rrkah-fqaaa-aaaaa-aaaaq-cai", BOB, NEW_OWNER):
                self.assertTrue(_mod._canonical_principal(text), text)
            for text in (BOB.upper(), BOB.replace("-", ""), BOB.replace("-", "--", 1), "-" + BOB, BOB + "-",
                         BOB[:-1] + ("a" if BOB[-1] != "a" else "b"), "aaaaa-ab", "aaaaa-a", "aaaaa-aa1", "a", "", "*",
                         None, 7, "aaaaa-aa-aaaaa-aaaaa-aaaaa-aaaaa-aaaaa-aaaaa-aaaaa-aaaaa-aaaaa-aaaaa-aa"):
                self.assertFalse(_mod._canonical_principal(text), text)

    def test_the_checksum_is_the_ieee_crc32(self):
        import binascii

        for data in (b"", b"a", b"123456789", bytes(range(256))):
            self.assertEqual(_mod._crc32(data), binascii.crc32(data) & 0xFFFFFFFF)
        self.assertEqual(_mod._crc32(b"123456789"), 0xCBF43926)


if __name__ == "__main__":
    unittest.main()
