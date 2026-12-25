"""The package catalogue stays within one reply however many packages there are: a package's manifest.json is bounded
when it is written, a listing shows only bounded fields of it, and a listing comes a page at a time, its first page in
the shape callers have always read."""

import base64
import json
import unittest
from unittest import mock

from tests.test_approval_digest import RegistryCase
from tests.test_unit import _load_namespaces, _mock_ic, _mod, _save_namespaces


def manifest_of(ext_id, **extra):
    return json.dumps({"id": ext_id, "name": ext_id, "version": "1.0.0", **extra}).encode()


class CatalogueCase(RegistryCase):

    def write(self, namespace, path, content, controller=False):
        _mock_ic.set_caller("controller-principal" if controller else "publisher-principal")
        _mock_ic.set_controller(controller)
        try:
            return json.loads(_mod.store_file(json.dumps({
                "namespace": namespace, "path": path, "content_b64": base64.b64encode(content).decode()})))
        finally:
            _mock_ic.set_controller(False)


class TestAManifestIsBoundedWhenWritten(CatalogueCase):

    def test_a_packages_manifest_is_at_most_64_kib(self):
        cap = _mod.MANIFEST_BYTES_MAX
        self.assertEqual(cap, 64 * 1024)
        exact = manifest_of("a", description="d" * (cap - len(manifest_of("a", description=""))))
        self.assertEqual(len(exact), cap)
        self.assertTrue(self.write("ext/a/1.0.0", "manifest.json", exact).get("ok"))
        over = exact[:-1] + b' }'
        refused = {"error": f"a package's manifest.json is at most {cap:,} bytes; this one would be {cap + 1:,}: keep "
                            "long texts in files of the package"}
        for controller in (False, True):
            self.assertEqual(self.write("ext/b/1.0.0", "manifest.json", over, controller), refused)
        self.assertTrue(self.write("frontend/site/1.0.0", "manifest.json", over).get("ok"))  # not a package

    def test_a_chunked_manifest_over_the_bound_is_refused_as_it_comes_in(self):
        _mock_ic.set_caller("publisher-principal")
        part = b" " * (40 * 1024)
        for i in range(2):
            reply = json.loads(_mod.store_file_chunk(json.dumps({
                "namespace": "ext/c/1.0.0", "path": "manifest.json", "chunk_index": i, "total_chunks": 2,
                "data_b64": base64.b64encode(part).decode()})))
        self.assertIn("a package's manifest.json is at most", reply["error"])
        self.assertIn("No active upload", json.loads(_mod.finalize_chunked_file(json.dumps(
            {"namespace": "ext/c/1.0.0", "path": "manifest.json"})))["error"])


class TestAListingShowsBoundedFields(CatalogueCase):

    def test_a_listing_shows_the_fields_callers_read_and_cuts_long_text(self):
        self.write("ext/rich/1.0.0", "manifest.json", manifest_of(
            "rich", description="d" * 5000, short_description="s", sidebar_label="Rich", author="me", icon="vote",
            categories=["governance"] * 40, price_e8s=5, repository="https://example.org/r", doc_url="https://d",
            license="MIT", url_path=None, show_in_sidebar=False, permissions=["x"] * 1000, backend={"a": 1}))
        (entry,) = json.loads(_mod.list_extensions())
        self.assertEqual((entry["ext_id"], entry["versions"], entry["latest"]), ("rich", ["1.0.0"], "1.0.0"))
        manifest = entry["manifest"]
        self.assertEqual(sorted(manifest), sorted(["name", "version", "author", "icon", "sidebar_label",
                                                   "short_description", "description", "repository", "doc_url",
                                                   "license", "url_path", "show_in_sidebar", "price_e8s",
                                                   "categories"]))
        self.assertEqual((len(manifest["description"]), len(manifest["categories"])), (1000, 16))
        self.assertEqual((manifest["url_path"], manifest["show_in_sidebar"], manifest["price_e8s"]), (None, False, 5))
        full = json.loads(_mod.get_extension_manifest(json.dumps({"ext_id": "rich", "version": "1.0.0"})))
        self.assertEqual(len(full["permissions"]), 1000)  # the whole manifest is still there

    def test_a_codex_is_still_told_by_its_kind(self):
        self.write("ext/law/1.0.0", "manifest.json", manifest_of("law", kind="codex"))
        self.assertEqual([c["codex_id"] for c in json.loads(_mod.list_codices())], ["law"])

    def test_whole_manifests_kept_by_the_catalogue_before_are_shown_bounded(self):
        self.write("ext/old/1.0.0", "manifest.json", manifest_of("old"))
        catalog = _mod._load_json(_mod._registry_file("_catalog.json"), {})
        catalog["manifests"]["ext/old/1.0.0"] = {"name": "old", "description": "d" * 9000, "permissions": ["x"] * 9}
        _mod._save_json(_mod._registry_file("_catalog.json"), catalog)
        (entry,) = json.loads(_mod.list_extensions())
        self.assertEqual(entry["manifest"], {"name": "old", "description": "d" * 1000})

    def test_a_manifest_stored_before_over_the_bound_does_not_break_the_listing(self):
        ns = "ext/huge/1.0.0"
        self.write(ns, "manifest.json", manifest_of("huge"), controller=True)
        with mock.patch.object(_mod, "MANIFEST_BYTES_MAX", 40):  # the manifest above is now over the bound
            namespaces = _load_namespaces()  # and was never indexed, as one stored before the catalogue
            namespaces[ns].pop("file_count", None)
            _save_namespaces(namespaces)
            (entry,) = json.loads(_mod.list_extensions())
            self.assertEqual((entry["ext_id"], entry["manifest"]), ("huge", {}))
            self.assertIn(f"manifest.json in {ns} is", json.loads(_mod.get_extension_manifest(json.dumps(
                {"ext_id": "huge", "version": "1.0.0"})))["error"])
            self.assertIn("more than the 40 a manifest may have", _mod._package_digest(ns)[1])
        chunk = json.loads(_mod.get_file_chunk(json.dumps({"namespace": ns, "path": "manifest.json"})))
        self.assertEqual(base64.b64decode(chunk["content_b64"]), manifest_of("huge"))


class TestAListingComesAPageAtATime(CatalogueCase):

    def setUp(self):
        super().setUp()
        self.ids = [f"pkg{n:03}" for n in range(30)]
        for ext_id in self.ids:
            self.write(f"ext/{ext_id}/1.0.0", "manifest.json", manifest_of(ext_id, description="x" * 200))

    def test_the_first_page_has_the_old_shape_and_the_pages_give_every_package_once(self):
        with mock.patch.object(_mod, "LISTING_BYTES_MAX", 2000):
            first = json.loads(_mod.list_extensions())
            self.assertTrue(0 < len(first) < 30)
            self.assertLessEqual(len(json.dumps(first)), 2000)
            self.assertEqual(sorted(first[0]), ["ext_id", "latest", "manifest", "versions"])
            seen, after = [], ""
            while True:
                page = json.loads(_mod.list_extensions_page(json.dumps({"after": after})))
                self.assertLessEqual(len(json.dumps(page["items"])), 2000)
                seen += [e["ext_id"] for e in page["items"]]
                if page["next"] is None:
                    break
                after = page["next"]
            self.assertEqual(seen, self.ids)
            self.assertEqual([e["ext_id"] for e in first], seen[:len(first)])

    def test_http_gives_the_same_pages_with_the_next_one_in_a_header(self):
        with mock.patch.object(_mod, "LISTING_BYTES_MAX", 2000):
            seen, url = [], "/api/extensions"
            while True:
                reply = _mod._handle_http({"method": "GET", "url": url})
                self.assertEqual(reply["status_code"], 200)
                seen += [e["ext_id"] for e in json.loads(reply["body"])]
                headers = dict(reply["headers"])
                self.assertEqual(headers["Access-Control-Expose-Headers"], "X-Next-After")
                if "X-Next-After" not in headers:
                    break
                url = f"/api/extensions?after={headers['X-Next-After']}"
            self.assertEqual(seen, self.ids)

    def test_codices_come_in_pages_too(self):
        for n in range(10):
            self.write(f"codex/law{n}/1.0.0", "manifest.json", manifest_of(f"law{n}"))
        with mock.patch.object(_mod, "LISTING_BYTES_MAX", 300):
            seen, after = [], ""
            while after is not None:
                page = json.loads(_mod.list_codices_page(json.dumps({"after": after})))
                seen += [c["codex_id"] for c in page["items"]]
                after = page["next"]
            self.assertEqual(seen, [f"law{n}" for n in range(10)])

    def test_one_package_larger_than_a_page_still_comes_on_a_page_of_its_own(self):
        with mock.patch.object(_mod, "LISTING_BYTES_MAX", 10):
            page = json.loads(_mod.list_extensions_page(json.dumps({"after": ""})))
            self.assertEqual(([e["ext_id"] for e in page["items"]], page["next"]), (["pkg000"], "pkg000"))


if __name__ == "__main__":
    unittest.main()
