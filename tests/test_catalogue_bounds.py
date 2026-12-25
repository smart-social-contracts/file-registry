"""The package catalogue stays within one reply, and within what one message may compute, however many packages there
are: a package's manifest.json is bounded when it is written, a listing shows only fields of it bounded in bytes as
they are kept and sent, the catalogue keeps one record per package, so a page reads only the packages it shows and a
manifest write only its own record, and a listing comes a page at a time, its first page in the shape callers have
always read."""

import base64
import json
import os
import unittest
from unittest import mock

from tests.test_approval_digest import RegistryCase
from tests.test_unit import _load_namespaces, _mock_ic, _mod, _save_namespaces

EMOJI = "\U0001F600"  # 4 bytes in UTF-8; 12 as this Python's JSON ("\ud83d\ude00"), 4 as the canister's
_DUMPS = json.dumps


def canister_json():
    """json.dumps as the canister's Python writes it: non-ASCII as it is, not as \\u escapes."""

    def dumps(*args, **kwargs):
        kwargs["ensure_ascii"] = False
        return _DUMPS(*args, **kwargs)

    return mock.patch.object(json, "dumps", dumps)


def manifest_of(ext_id, **extra):
    return json.dumps({"id": ext_id, "name": ext_id, "version": "1.0.0", **extra}).encode()


def heaviest_manifest(ext_id):
    """A manifest of about 16 KB of UTF-8 whose listed texts and categories are all emoji: the most JSON per
    character a listing sends."""
    fields = {key: EMOJI * 250 for key, _ in _mod._LISTED_TEXT if key not in ("version", "kind")}
    manifest = {"id": ext_id, "version": "1.0.0", **fields, "categories": [EMOJI * 40] * 40}
    return json.dumps(manifest, ensure_ascii=False).encode("utf-8")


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

    def test_a_packages_manifest_is_a_json_object(self):
        refused = {"error": "a package's manifest.json is a JSON object, in UTF-8, that does not nest too deep"}
        for body in (b"[" * 32000 + b"]" * 32000, b"[1, 2]", b"{not json", b"\xff\xfe{}", b'"text"'):
            self.assertEqual(self.write("ext/odd/1.0.0", "manifest.json", body), refused, body[:20])
        _mock_ic.set_caller("publisher-principal")
        json.loads(_mod.store_file_chunk(json.dumps({
            "namespace": "ext/odd/1.0.0", "path": "manifest.json", "chunk_index": 0, "total_chunks": 1,
            "data_b64": base64.b64encode(b"[[[]]]").decode()})))
        self.assertEqual(json.loads(_mod.finalize_chunked_file(json.dumps(
            {"namespace": "ext/odd/1.0.0", "path": "manifest.json"}))), refused)
        self.assertEqual(json.loads(_mod.list_files(json.dumps({"namespace": "ext/odd/1.0.0"}))), [])

    def test_a_chunked_manifest_over_the_bound_is_refused_as_it_comes_in(self):
        _mock_ic.set_caller("publisher-principal")
        part = b" " * (40 * 1024)
        for i in range(2):
            reply = json.loads(_mod.store_file_chunk(json.dumps({
                "namespace": "ext/c/1.0.0", "path": "manifest.json", "chunk_index": i, "total_chunks": 2,
                "data_b64": base64.b64encode(part).decode()})))
        self.assertIn("a package's manifest.json is at most", reply["error"])


class TestAListingShowsFieldsBoundedInBytes(CatalogueCase):

    def test_a_listed_manifest_is_at_most_1536_bytes_as_json_and_an_entry_about_2_kb(self):
        self.write("ext/heavy/1.0.0", "manifest.json", heaviest_manifest("heavy"))
        (entry,) = json.loads(_mod.list_extensions())
        self.assertLessEqual(len(json.dumps(entry["manifest"])), _mod.SUMMARY_BYTES_MAX)
        self.assertLessEqual(len(json.dumps({k: v for k, v in entry.items() if k != "versions"})), 2048)
        self.assertTrue(entry["manifest"])  # something is shown, cut to fit
        stored = _mod._catalog_path("extensions", "heavy", "v", "1.0.0.json")
        self.assertLessEqual(os.path.getsize(stored), _mod.SUMMARY_BYTES_MAX)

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
        self.assertEqual((len(json.dumps(manifest["description"])), len(manifest["categories"])), (480, 8))
        self.assertEqual((manifest["url_path"], manifest["show_in_sidebar"], manifest["price_e8s"]), (None, False, 5))
        full = json.loads(_mod.get_extension_manifest(json.dumps({"ext_id": "rich", "version": "1.0.0"})))
        self.assertEqual(len(full["permissions"]), 1000)  # the whole manifest is still there

    def test_one_publishers_heaviest_packages_leave_the_others_on_the_first_page(self):
        for n in range(1, 12):
            self.write(f"ext/a{n:03}/1.0.0", "manifest.json", heaviest_manifest(f"a{n:03}"))
        self.write("ext/market_place/1.0.0", "manifest.json", manifest_of("market_place"))
        first = json.loads(_mod.list_extensions())
        self.assertIn("market_place", [e["ext_id"] for e in first])
        self.assertLess(len(json.dumps(first)), 12 * 2200)

    def test_a_codex_is_told_by_its_kind_and_leaves_the_codices_when_it_changes(self):
        self.write("ext/law/1.0.0", "manifest.json", manifest_of("law", kind="codex"))
        self.write("codex/old/1.0.0", "manifest.json", manifest_of("old"))
        self.assertEqual([c["codex_id"] for c in json.loads(_mod.list_codices())], ["law", "old"])
        self.write("ext/law/1.0.0", "manifest.json", manifest_of("law"))  # no longer a codex
        self.assertEqual([c["codex_id"] for c in json.loads(_mod.list_codices())], ["old"])
        self.assertEqual([e["ext_id"] for e in json.loads(_mod.list_extensions())], ["law"])


class TestTheBoundsAreInUtf8BytesAsTheCanisterWritesJson(CatalogueCase):
    """The canister's JSON keeps non-ASCII as it is: a bound on the length of its JSON text would count characters."""

    def setUp(self):
        super().setUp()
        patch = canister_json()
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_listed_manifest_is_at_most_1536_bytes_of_utf8_and_an_entry_about_2_kb(self):
        self.write("ext/heavy/1.0.0", "manifest.json", heaviest_manifest("heavy"))
        stored = _mod._catalog_path("extensions", "heavy", "v", "1.0.0.json")
        self.assertIn(EMOJI, open(stored, encoding="utf-8").read())  # kept as it is, as on the canister
        self.assertLessEqual(os.path.getsize(stored), _mod.SUMMARY_BYTES_MAX)
        (entry,) = json.loads(_mod.list_extensions())
        self.assertTrue(entry["manifest"])
        without_versions = {k: v for k, v in entry.items() if k != "versions"}
        self.assertLessEqual(len(json.dumps(without_versions).encode("utf-8")), 2048)

    def test_a_page_is_at_most_its_bound_in_utf8_bytes(self):
        ids = [f"h{n:02}" for n in range(12)]
        for ext_id in ids:
            self.write(f"ext/{ext_id}/1.0.0", "manifest.json", heaviest_manifest(ext_id))
        seen, after, pages = [], "", 0
        with mock.patch.object(_mod, "LISTING_BYTES_MAX", 6000):
            while True:
                text = _mod.list_extensions_page(json.dumps({"after": after}))
                page = json.loads(text)
                items_text = json.dumps(page["items"])
                if len(page["items"]) > 1:
                    self.assertLessEqual(len(items_text.encode("utf-8")), 6000)
                seen += [e["ext_id"] for e in page["items"]]
                pages += 1
                if not page["next"]:
                    break
                after = page["next"]
        self.assertEqual(seen, ids)
        self.assertGreaterEqual(pages, 3)


class TestOneRecordPerPackage(CatalogueCase):

    def setUp(self):
        super().setUp()
        self.ids = [f"pkg{n:03}" for n in range(30)]
        for ext_id in self.ids:
            self.write(f"ext/{ext_id}/1.0.0", "manifest.json", manifest_of(ext_id, description="x" * 200))

    def test_a_page_reads_only_the_records_it_shows(self):
        built = []
        real = _mod._extension_entry

        def counting(package):
            built.append(package)
            return real(package)

        with mock.patch.object(_mod, "LISTING_BYTES_MAX", 2000), mock.patch.object(_mod, "_extension_entry", counting):
            page = json.loads(_mod.list_extensions_page(json.dumps({"after": "pkg010"})))
        shown = [e["ext_id"] for e in page["items"]]
        self.assertEqual(shown[0], "pkg011")
        self.assertEqual(built, shown + [self.ids[self.ids.index(shown[-1]) + 1]])  # and the one that did not fit

    def test_a_page_puts_in_the_listed_fields_as_they_are_kept(self):
        stored = _mod._catalog_path("extensions", "pkg003", "v", "1.0.0.json")
        with open(stored, "w") as f:
            f.write('{"name": "as kept",   "spacing":"too"}')
        with mock.patch.object(_mod, "_manifest_summary", side_effect=AssertionError("summarised again")):
            text = _mod.list_extensions()
        self.assertIn('"manifest": {"name": "as kept",   "spacing":"too"}', text)
        self.assertEqual([e["ext_id"] for e in json.loads(text)], self.ids)

    def test_a_manifest_write_touches_only_its_own_packages_record(self):
        root = os.path.join(_mod.REGISTRY_DIR, "_catalog")
        before = {os.path.join(d, f): os.path.getmtime(os.path.join(d, f))
                  for d, _, names in os.walk(root) for f in names}
        os.utime(root, (1, 1))
        for path in before:
            os.utime(path, (1, 1))
        self.write("ext/pkg005/1.0.1", "manifest.json", manifest_of("pkg005"))
        changed = sorted(os.path.relpath(os.path.join(d, f), root) for d, _, names in os.walk(root) for f in names
                         if os.path.getmtime(os.path.join(d, f)) != 1)
        self.assertEqual(changed, ["extensions/pkg005/v/1.0.1.json", "extensions/pkg005/versions.json"])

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

    def test_latest_version_and_the_manifest_read_one_package(self):
        self.write("ext/pkg007/1.10.0", "manifest.json", manifest_of("pkg007"))
        self.write("ext/pkg007/1.2.0", "manifest.json", manifest_of("pkg007"))
        with mock.patch.object(_mod, "_catalog_ids", side_effect=AssertionError("listed every package")):
            self.assertEqual(json.loads(_mod.latest_version(json.dumps({"category": "ext", "item_id": "pkg007"}))),
                             {"latest": "1.10.0", "namespace": "ext/pkg007/1.10.0"})
            got = json.loads(_mod.get_extension_manifest(json.dumps({"ext_id": "pkg007", "version": "latest"})))
            self.assertEqual(got["_namespace"], "ext/pkg007/1.10.0")

    def test_deleting_a_version_or_its_namespace_takes_it_out(self):
        _mock_ic.set_caller("publisher-principal")
        self.assertTrue(json.loads(_mod.delete_file(json.dumps({"namespace": "ext/pkg001/1.0.0",
                                                                 "path": "manifest.json"})))["ok"])
        _mock_ic.set_caller("controller-principal")
        _mock_ic.set_controller(True)
        try:
            self.assertTrue(json.loads(_mod.delete_namespace(json.dumps({"namespace": "ext/pkg002/1.0.0"})))["ok"])
        finally:
            _mock_ic.set_controller(False)
        ids = [e["ext_id"] for e in json.loads(_mod.list_extensions())]
        self.assertNotIn("pkg001", ids)
        self.assertNotIn("pkg002", ids)
        self.assertFalse(os.path.exists(_mod._catalog_path("extensions", "pkg001")))


class TestTheUpgradeCarriesTheCatalogueOver(CatalogueCase):

    def setUp(self):
        super().setUp()
        for n in range(60):
            self.write(f"ext/old{n:02}/1.0.0", "manifest.json", manifest_of(f"old{n:02}"))
        # As a registry that kept one _catalog.json left things: that file, and no records
        _mod._save_json(_mod._registry_file("_catalog.json"), {"manifests": {"ext/old00/1.0.0": {"name": "x" * 9000}}})
        for listing in ("extensions", "codices"):
            folder_of_listing = os.path.join(_mod.REGISTRY_DIR, "_catalog", listing)
            for name in (os.listdir(folder_of_listing) if os.path.isdir(folder_of_listing) else []):
                for folder, _dirs, files in os.walk(os.path.join(_mod.REGISTRY_DIR, "_catalog", listing, name),
                                                    topdown=False):
                    for f in files:
                        os.remove(os.path.join(folder, f))
                    os.rmdir(folder)

    def test_the_records_are_written_a_batch_a_tick_and_the_old_file_is_never_read(self):
        old = _mod._registry_file("_catalog.json")
        real = _mod._load_json

        def never_the_old_file(path, default):
            assert path != old, "read the old catalogue"
            return real(path, default)

        with mock.patch.object(_mod, "_load_json", never_the_old_file):
            _mod._start_catalog_migration()
            self.assertFalse(os.path.exists(old))
            left = []
            while True:
                n = _mod._catalog_migrate()
                left.append(n)
                if n == 0:
                    break
        self.assertEqual(left, [35, 10, 0])
        self.assertEqual(len(json.loads(_mod.list_extensions())), 60)
        self.assertFalse(os.path.exists(_mod._catalog_pending_file()))

    def test_latest_version_answers_for_a_package_not_carried_over_yet(self):
        _mod._start_catalog_migration()
        self.assertEqual(json.loads(_mod.latest_version(json.dumps({"category": "ext", "item_id": "old59"}))),
                         {"latest": "1.0.0", "namespace": "ext/old59/1.0.0"})

    def test_post_upgrade_reads_no_file_and_the_first_step_starts_the_carry_over(self):
        """On the canister post_upgrade runs before the file system is restored: it finds no file there."""
        timers = []

        def no_files_yet(*args, **kwargs):
            raise AssertionError("post_upgrade touched the file system")

        with mock.patch.object(_mod.ic, "set_timer", lambda delay, fn: timers.append(fn), create=True):
            with mock.patch("builtins.open", no_files_yet), mock.patch.object(_mod.os, "listdir", no_files_yet), \
                    mock.patch.object(_mod.os.path, "exists", no_files_yet), \
                    mock.patch.object(_mod.os.path, "isfile", no_files_yet):
                _mod.post_upgrade_()
            self.assertEqual(len(timers), 1)
            self.assertTrue(os.path.exists(_mod._registry_file("_catalog.json")))  # nothing started yet
            for package in ("old00", "old37", "old59"):  # answered before the first step
                self.assertEqual(json.loads(_mod.latest_version(json.dumps({"category": "ext", "item_id": package}))),
                                 {"latest": "1.0.0", "namespace": f"ext/{package}/1.0.0"})
                manifest = json.loads(_mod.get_extension_manifest(json.dumps({"ext_id": package, "version": None})))
                self.assertEqual(manifest["id"], package)
            timers.pop(0)()
            self.assertFalse(os.path.exists(_mod._registry_file("_catalog.json")))
            self.assertTrue(os.path.exists(_mod._catalog_pending_file()))
            while timers:
                timers.pop(0)()
        self.assertEqual(len(json.loads(_mod.list_extensions())), 60)
        self.assertFalse(os.path.exists(_mod._catalog_pending_file()))

    def run_steps(self, most=100):
        """post_upgrade, then every timer step it arms (at most ``most``); how many steps ran."""
        timers, steps = [], 0
        with mock.patch.object(_mod.ic, "set_timer", lambda delay, fn: timers.append(fn), create=True):
            _mod.post_upgrade_()
            while timers and steps < most:
                timers.pop(0)()
                steps += 1
        return steps

    def test_one_package_that_cannot_be_catalogued_costs_only_itself(self):
        real, bad = _mod._catalog_update, "ext/old07/1.0.0"

        def failing(namespace):
            if namespace == bad:
                raise ValueError("cannot be written")
            return real(namespace)

        del _mock_ic.printed[:]
        with mock.patch.object(_mod, "_catalog_update", failing):
            self.run_steps()
        listed = [e["ext_id"] for e in json.loads(_mod.list_extensions())]
        self.assertEqual(len(listed), 59)
        self.assertNotIn("old07", listed)
        self.assertFalse(os.path.exists(_mod._catalog_pending_file()))
        self.assertTrue(any(bad in line and "left out" in line for line in _mock_ic.printed), _mock_ic.printed)
        self.write("ext/old07/1.0.0", "manifest.json", manifest_of("old07"))  # published again: listed again
        self.assertEqual(len(json.loads(_mod.list_extensions())), 60)

    def test_a_step_that_fails_still_arms_the_next(self):
        real, calls = _mod._index_step, []

        def failing_once():
            calls.append(1)
            if len(calls) == 1:
                raise OSError("unforeseen")
            return real()

        with mock.patch.object(_mod, "_index_step", failing_once):
            self.run_steps()
        self.assertEqual(len(json.loads(_mod.list_extensions())), 60)

    def test_a_step_that_keeps_failing_stops_after_a_few_tries(self):
        with mock.patch.object(_mod, "_index_step", mock.Mock(side_effect=OSError("unforeseen"))):
            steps = self.run_steps()
        self.assertEqual(steps, _mod.INDEX_STEP_TRIES)

    def test_one_namespace_that_cannot_be_indexed_costs_only_itself(self):
        namespaces = _load_namespaces()
        for ns in ("ext/old01/1.0.0", "ext/old02/1.0.0", "ext/old03/1.0.0"):
            for key in ("file_count", "total_bytes", "kept_bytes"):
                namespaces[ns].pop(key, None)  # as stored before the quotas
        _save_namespaces(namespaces)
        real, bad = _mod._index_namespace, "ext/old02/1.0.0"

        def failing(namespace):
            if namespace == bad:
                raise ValueError("cannot be indexed")
            return real(namespace)

        del _mock_ic.printed[:]
        with mock.patch.object(_mod, "_index_namespace", failing):
            self.run_steps()
            self.assertEqual(_mod._index_pending(), 0)  # not tried again in this canister version
        indexed = _load_namespaces()
        self.assertIn("file_count", indexed["ext/old01/1.0.0"])
        self.assertIn("file_count", indexed["ext/old03/1.0.0"])
        self.assertNotIn("file_count", indexed[bad])
        self.assertTrue(any(bad in line for line in _mock_ic.printed), _mock_ic.printed)
        _mod._index_failed.clear()

    def test_post_upgrade_starts_it_and_the_timer_finishes_it(self):
        timers = []
        with mock.patch.object(_mod.ic, "set_timer", lambda delay, fn: timers.append(fn), create=True):
            _mod.post_upgrade_()
            while timers:
                timers.pop(0)()
        self.assertEqual(len(json.loads(_mod.list_extensions())), 60)


class TestAManifestWrittenWithEscapes(CatalogueCase):
    """CPython's json.dump writes a character outside the Basic Multilingual Plane as an escaped surrogate pair, which
    the canister's json decodes into two surrogate code points: a manifest is read with the pair joined into its
    character, and a lone escaped half as U+FFFD. The bytes stored, and so the digest, stay as uploaded."""

    ESCAPED = b'{"id": "esc", "version": "1.0.0", "name": "Party \\ud83c\\udf89", "backend": "entry"}'
    LONE = b'{"id": "lone", "version": "1.0.0", "name": "half \\ud83c"}'
    # Digests of manifest.json, frontend/app.js and backend/entry.py, computed apart with CPython from the bytes.
    APP, ENTRY = b"export const app = 1;\n", b"def run():\n    return 'ok'\n"
    DIGESTS = {
        "plain": (b'{"id": "plain", "version": "1.0.0", "name": "Party", "backend": "entry"}',
                  "sha256:10681021bb862ca2a29e80ef53e728116404c76c9420bd04f0a951006b65dad6"),
        "raw": ('{"id": "raw", "version": "1.0.0", "name": "Party \U0001F389", "backend": "entry"}'.encode(),
                "sha256:27d9cd2045bd618622de359b6b21166f2d053a9fd27472b7997f6e1f6caf09b6"),
        "escaped": (b'{"id": "escaped", "version": "1.0.0", "name": "Party \\ud83c\\udf89", "backend": "entry"}',
                    "sha256:fc994040de33030122eb9b5d75c41f69fb3b811251b5c9245ea574b3fdd813f6"),
    }

    def setUp(self):
        super().setUp()
        patch = canister_json()  # what the registry keeps it writes as the canister does, a character as it is
        patch.start()
        self.addCleanup(patch.stop)

    def test_json_never_reads_an_escaped_pair_of_a_manifest(self):
        seen, real = [], json.loads

        def recording(text, *args, **kwargs):
            seen.append(text if isinstance(text, str) else bytes(text).decode("utf-8", "replace"))
            return real(text, *args, **kwargs)

        with mock.patch.object(json, "loads", recording):
            self.assertTrue(self.write("ext/esc/1.0.0", "manifest.json", self.ESCAPED).get("ok"))
            _mod.list_extensions()
            _mod.get_extension_manifest('{"ext_id": "esc", "version": null}')
            _mod._package_digest("ext/esc/1.0.0")
        self.assertTrue(seen)
        self.assertFalse([text for text in seen if "\\ud83c" in text.lower()])

    def test_it_is_listed_and_served_with_its_character_and_kept_as_uploaded(self):
        self.assertTrue(self.write("ext/esc/1.0.0", "manifest.json", self.ESCAPED).get("ok"))
        (entry,) = json.loads(_mod.list_extensions())
        self.assertEqual(entry["manifest"]["name"], "Party \U0001F389")
        served = json.loads(_mod.get_extension_manifest(json.dumps({"ext_id": "esc", "version": None})))
        self.assertEqual(served["name"], "Party \U0001F389")
        kept = json.loads(_mod.get_file(json.dumps({"namespace": "ext/esc/1.0.0", "path": "manifest.json"})))
        self.assertEqual(base64.b64decode(kept["content_b64"]), self.ESCAPED)

    def test_a_lone_half_is_read_as_the_replacement_character_and_given_no_digest(self):
        self.assertTrue(self.write("ext/lone/1.0.0", "manifest.json", self.LONE).get("ok"))
        (entry,) = json.loads(_mod.list_extensions())
        self.assertEqual(entry["manifest"]["name"], "half \ufffd")
        digest, why = _mod._package_digest("ext/lone/1.0.0")
        self.assertIsNone(digest)
        self.assertIn("escapes half of a character", why)

    def test_the_digest_is_the_one_tools_outside_compute(self):
        for name, (manifest, digest) in self.DIGESTS.items():
            ns = f"ext/{name}/1.0.0"
            for path, content in (("manifest.json", manifest), ("frontend/app.js", self.APP),
                                  ("backend/entry.py", self.ENTRY)):
                self.assertTrue(self.write(ns, path, content).get("ok"), (name, path))
            self.assertEqual(_mod._package_digest(ns), (digest, None), name)

class TestAManifestFromBefore(CatalogueCase):

    def test_a_manifest_stored_before_over_the_bound_does_not_break_the_listing(self):
        ns = "ext/huge/1.0.0"
        self.write(ns, "manifest.json", manifest_of("huge"), controller=True)
        with mock.patch.object(_mod, "MANIFEST_BYTES_MAX", 40):  # the manifest above is now over the bound
            namespaces = _load_namespaces()  # and never indexed, as one stored before the catalogue
            namespaces[ns].pop("file_count", None)
            _save_namespaces(namespaces)
            _mod._index_pending()
            (entry,) = json.loads(_mod.list_extensions())
            self.assertEqual((entry["ext_id"], entry["manifest"]), ("huge", {}))
            self.assertIn(f"manifest.json in {ns} is", json.loads(_mod.get_extension_manifest(json.dumps(
                {"ext_id": "huge", "version": "1.0.0"})))["error"])
            self.assertIn("more than the 40 a manifest may have", _mod._package_digest(ns)[1])
        chunk = json.loads(_mod.get_file_chunk(json.dumps({"namespace": ns, "path": "manifest.json"})))
        self.assertEqual(base64.b64decode(chunk["content_b64"]), manifest_of("huge"))


if __name__ == "__main__":
    unittest.main()
