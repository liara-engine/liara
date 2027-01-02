"""Tests of the composition tool. CTest runs them as `test_compose`, and gives them the oracle of the workspace."""
import contextlib
import http.client
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import compose  # noqa: E402
import liara  # noqa: E402
from fake_releases import LAUNCHER_SCRIPT, FakeReleases, pack  # noqa: E402

if "LIARA_ABI_ORACLE" not in os.environ:
    sys.exit("LIARA_ABI_ORACLE is not set. Run these tests through CTest: ./scripts/liara.sh test --label unit")

ORACLE = Path(os.environ["LIARA_ABI_ORACLE"])


class TemporaryDirectoryTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def script(self, text: str, name: str = "script") -> Path:
        path = self.directory / name
        path.write_text(text)
        path.chmod(0o755)
        return path

    def assertFails(self, code: str):
        return _Fails(self, code)


class _Fails:
    """Expects a ComposeError carrying the given code, and keeps it as `exception`."""

    def __init__(self, test: unittest.TestCase, code: str):
        self._test = test
        self._code = code
        self._raises = test.assertRaises(compose.ComposeError)

    def __enter__(self):
        self._raises.__enter__()
        return self._raises

    def __exit__(self, *exception):
        handled = self._raises.__exit__(*exception)
        if handled:
            self._test.assertEqual(self._raises.exception.code, self._code)
        return handled


class Versions(TemporaryDirectoryTest):
    def test_orders_numerically_and_alphas_before_final(self):
        self.assertEqual(sorted(["0.10.0", "0.4.0", "0.4.0-alpha.2", "0.9.1"], key=compose.version_key),
                         ["0.4.0-alpha.2", "0.4.0", "0.9.1", "0.10.0"])

    def test_rejects_what_is_not_a_version(self):
        for text in ("dev", "0.3", "v0.3.0", "0.3.0x", "0.3.0\n", "0.3.0-alpha.0", ""):
            with self.subTest(text), self.assertFails("bad-version"):
                compose.version_key(text)


class Names(unittest.TestCase):
    def test_module(self):
        core = compose.module_component("liara-core")
        self.assertEqual((core.key, core.tag("0.3.0")), ("core", "v0.3.0"))
        self.assertEqual(core.archive("0.3.0", "clang"), "liara-core-0.3.0-linux-clang-shared.tar.zst")
        self.assertEqual(core.checksums("0.3.0"), "liara-liara-core-0.3.0-SHA256SUMS.txt")

    def test_launcher(self):
        self.assertEqual(compose.LAUNCHER.repo, "liara")
        self.assertEqual(compose.LAUNCHER.tag("0.2.1"), "launcher-v0.2.1")
        self.assertEqual(compose.LAUNCHER.archive("0.2.1", "gcc"), "liara-launcher-0.2.1-linux-gcc-runtime.tar.zst")
        self.assertEqual(compose.LAUNCHER.checksums("0.2.1"), "liara-launcher-0.2.1-SHA256SUMS.txt")


class Manifests(TemporaryDirectoryTest):
    def test_reads_the_three_forms_and_drops_dev(self):
        manifest = {"manifest_version": 2, "versions": {
            "dev": "dev",
            "0.1.0": "0.2.0",
            "0.2.0": {"abi": "0.3.0", "note": "x"},
            "0.3.0": ["0.3.0", "1.0.0", "dev"]}}
        self.assertEqual(compose.read_versions(manifest, compose.module_component("liara-core")),
                         {"0.1.0": ("0.2.0",), "0.2.0": ("0.3.0",), "0.3.0": ("0.3.0", "1.0.0")})

    def test_launcher_versions_come_from_artifacts(self):
        manifest = {"manifest_version": 2, "versions": {"9.9.9": {}},
                    "artifacts": {"launcher": {"versions": {"0.2.1": "0.3.0"}}}}
        self.assertEqual(compose.read_versions(manifest, compose.LAUNCHER), {"0.2.1": ("0.3.0",)})

    def test_refuses_schema_v1(self):
        with self.assertFails("bad-manifest"):
            compose.read_versions({"versions": {}}, compose.LAUNCHER)


class OracleTest(TemporaryDirectoryTest):
    def test_answers_several_pairs(self):
        oracle = compose.Oracle(ORACLE)
        oracle.self_test()
        self.assertEqual(oracle.verdicts([("0.3.0", "0.3.0"), ("0.3.1", "0.3.0"), ("0.3.0", "0.3.1")]),
                         {("0.3.0", "0.3.0"): "EXACT",
                          ("0.3.1", "0.3.0"): "COMPATIBLE",
                          ("0.3.0", "0.3.1"): "INCOMPATIBLE"})
        self.assertTrue(oracle.provides("0.3.1", "0.3.0"))
        self.assertFalse(oracle.provides("0.4.0", "0.3.0"))

    def test_an_error_line_is_an_error(self):
        with self.assertFails("oracle-failed"):
            compose.Oracle(ORACLE).verdicts([("dev", "0.3.0")])

    def test_a_missing_answer_is_an_error(self):
        with self.assertFails("oracle-failed"):
            compose.Oracle(self.script("#!/bin/sh\ncat > /dev/null\n")).verdicts([("0.3.0", "0.3.0")])

    def test_a_failing_self_test_or_unstartable_binary_is_an_error(self):
        for path in (self.script("#!/bin/sh\nexit 1\n"), Path("/nonexistent/oracle")):
            with self.subTest(path), self.assertFails("oracle-failed"):
                compose.Oracle(path).self_test()


PROVIDES = compose.Oracle(ORACLE).provides

BASE = {
    "launcher": {"0.2.1": "0.3.0"},
    "core": {"0.2.4": "0.2.1", "0.3.0": "0.3.0"},
    "platform": {"0.1.0": "0.3.0"},
    "renderer": {"0.1.2": "0.2.1", "0.2.0": "0.3.0"},
}


def catalog(latest: str = "0.3.0", **versions) -> compose.Catalog:
    """BASE, with the components named replaced. An ABI is a version or a tuple of them."""
    table = {key: {version: abi if isinstance(abi, tuple) else (abi,) for version, abi in entries.items()}
             for key, entries in {**BASE, **versions}.items()}
    abis = {"0.2.5", "0.3.0", latest} | {abi for entries in table.values() for declared in entries.values()
                                         for abi in declared}
    modules = [compose.module_component(f"liara-{key}") for key in table if key != "launcher"]
    return compose.Catalog(latest, tuple(abis), (compose.LAUNCHER, *modules), table)


def solve(known: compose.Catalog, unpublished=(), local=None, current=None, **request) -> compose.Resolution:
    return compose.resolve(compose.Request(**request), known, PROVIDES,
                           lambda component, version: (component.key, version) not in unpublished, local, current)


def existing(abi: str = "0.3.0", status: str = "composed", **versions) -> compose.Composition:
    """A set made earlier: BASE's newest versions, with the ones named replaced, or removed by None."""
    newest = {"launcher": "0.2.1", "core": "0.3.0", "platform": "0.1.0", "renderer": "0.2.0"}
    kept = {key: version for key, version in {**newest, **versions}.items() if version is not None}
    return compose.Composition("mine", Path("/composed/mine"), status, "clang", abi, kept, {})


def picked(resolution: compose.Resolution) -> dict:
    return {entry.key: entry.version for entry in resolution.entries}


def statuses(resolution: compose.Resolution) -> dict:
    return {entry.key: entry.status for entry in resolution.entries}


class Resolver(TemporaryDirectoryTest):
    def test_latest_abi_by_default(self):
        found = solve(catalog())
        self.assertTrue(found.ok)
        self.assertEqual((found.target_abi, found.target_origin), ("0.3.0", "latest"))
        self.assertEqual(picked(found), {"launcher": "0.2.1", "core": "0.3.0", "platform": "0.1.0",
                                         "renderer": "0.2.0"})

    def test_newest_compatible_version_wins(self):
        found = solve(catalog(core={"0.3.0": "0.3.0", "0.3.1": "0.3.0", "0.4.0": "0.4.0"}))
        self.assertEqual(picked(found)["core"], "0.3.1")

    def test_given_version_is_kept_and_refused(self):
        found = solve(catalog(), modules={"renderer": "0.1.2"}, launcher_version="0.2.1")
        self.assertFalse(found.ok)
        self.assertEqual(picked(found)["renderer"], "0.1.2")
        self.assertEqual(statuses(found), {"launcher": "ok", "core": "ok", "platform": "ok",
                                           "renderer": "incompatible"})

    def test_given_launcher_sets_the_target(self):
        found = solve(catalog("0.4.0"), launcher_version="0.2.1")
        self.assertTrue(found.ok)
        self.assertEqual((found.target_abi, found.target_origin), ("0.3.0", "launcher"))

    def test_given_modules_set_the_target(self):
        found = solve(catalog("0.4.0"), modules={"core": "0.3.0"})
        self.assertTrue(found.ok)
        self.assertEqual((found.target_abi, found.target_origin), ("0.3.0", "modules"))

    def test_given_abi(self):
        found = solve(catalog("0.4.0"), abi="0.3.0")
        self.assertTrue(found.ok)
        self.assertEqual(found.target_origin, "given")

    def test_older_launcher_when_a_module_is_late(self):
        found = solve(catalog("0.3.1", launcher={"0.2.0": "0.3.0", "0.2.1": "0.3.1"}))
        self.assertTrue(found.ok)
        self.assertEqual(picked(found)["launcher"], "0.2.0")

    def test_late_module_fails_and_suggests(self):
        found = solve(catalog("0.4.0", core={"0.3.0": "0.3.0", "0.4.0": "0.4.0"}))
        self.assertFalse(found.ok)
        self.assertEqual(statuses(found), {"launcher": "missing", "core": "ok", "platform": "incompatible",
                                           "renderer": "incompatible"})
        self.assertEqual((picked(found)["core"], picked(found)["platform"]), ("0.4.0", "0.1.0"))
        self.assertEqual(found.suggested_abi, "0.3.0")

    def test_no_suggestion_when_versions_were_given(self):
        found = solve(catalog("0.4.0", core={"0.3.0": "0.3.0", "0.4.0": "0.4.0"}), abi="0.4.0")
        self.assertFalse(found.ok)
        self.assertIsNone(found.suggested_abi)

    def test_younger_module_is_left_out(self):
        found = solve(catalog("0.4.0", assets={"0.1.0": "0.4.0"}), abi="0.3.0")
        self.assertTrue(found.ok)
        self.assertEqual(statuses(found)["assets"], "left-out")
        self.assertTrue(found.entries[-1].note)

    def test_unreleased_module_is_left_out(self):
        found = solve(catalog(assets={}))
        self.assertTrue(found.ok)
        self.assertEqual((statuses(found)["assets"], picked(found)["assets"]), ("left-out", None))
        self.assertTrue(found.entries[-1].note)

    def test_module_declared_but_never_released_is_left_out(self):
        # A manifest names a version before its release exists, so a new module starts in one of these states.
        for abi in ("0.2.1", "0.3.0"):
            with self.subTest(abi):
                found = solve(catalog(assets={"0.0.0": abi}), unpublished={("assets", "0.0.0")})
                self.assertTrue(found.ok)
                self.assertEqual(statuses(found)["assets"], "left-out")
                self.assertTrue(found.entries[-1].note)

    def test_module_whose_compatible_version_is_unpublished_is_incompatible(self):
        found = solve(catalog(), unpublished={("core", "0.3.0")})
        self.assertEqual((statuses(found)["core"], picked(found)["core"]), ("incompatible", "0.2.4"))
        self.assertIn("0.3.0", found.notes[0])

    def test_unpublished_version_is_skipped_with_a_note(self):
        found = solve(catalog(core={"0.3.0": "0.3.0", "0.3.1": "0.3.0"}), unpublished={("core", "0.3.1")})
        self.assertEqual(picked(found)["core"], "0.3.0")
        self.assertEqual(len(found.notes), 1)
        self.assertIn("0.3.1", found.notes[0])

    def test_local_launcher(self):
        local = compose.LocalLauncher(Path("/x"), "0.2.0", "0.3.0")
        found = solve(catalog("0.4.0", launcher={}), local=local)
        self.assertTrue(found.ok)
        self.assertEqual((picked(found)["launcher"], found.target_abi), ("0.2.0", "0.3.0"))

    def test_any_declared_abi_is_enough(self):
        found = solve(catalog(core={"0.3.0": "0.3.0", "0.5.0": ("0.3.0", "1.0.0")}))
        self.assertEqual(picked(found)["core"], "0.5.0")

    def test_errors(self):
        for code, unpublished, request in (
                ("unknown-version", (), {"modules": {"core": "0.9.9"}}),
                ("unknown-version", (), {"launcher_version": "0.9.9"}),
                ("unknown-version", (), {"abi": "0.9.9"}),
                ("not-published", {("core", "0.3.0")}, {"modules": {"core": "0.3.0"}}),
                ("not-published", {("launcher", "0.2.1")}, {"launcher_version": "0.2.1"}),
                ("conflicting-request", (), {"abi": "0.2.5", "launcher_version": "0.2.1"})):
            with self.subTest(code, **request), self.assertFails(code):
                solve(catalog(), unpublished, **request)

    def test_ignoring_compatibility_keeps_what_was_given(self):
        found = solve(catalog(), modules={"renderer": "0.1.2"}, ignore_compatibility=True)
        self.assertTrue(found.ok)
        # The module does not set the target, or the launcher would be chosen to suit it.
        self.assertEqual((found.target_abi, found.target_origin), ("0.3.0", "latest"))
        self.assertEqual(picked(found), {"launcher": "0.2.1", "core": "0.3.0", "platform": "0.1.0",
                                         "renderer": "0.1.2"})
        self.assertEqual(statuses(found), {"launcher": "ok", "core": "ok", "platform": "ok",
                                           "renderer": "overridden"})
        self.assertIn("0.3.0", found.entries[-1].note)

    def test_ignoring_compatibility_takes_the_newest_when_none_is_compatible(self):
        found = solve(catalog("0.4.0", launcher={"0.2.1": "0.3.0", "0.3.0": "0.4.0"}), ignore_compatibility=True)
        self.assertTrue(found.ok)
        self.assertEqual(picked(found), {"launcher": "0.3.0", "core": "0.3.0", "platform": "0.1.0",
                                         "renderer": "0.2.0"})
        self.assertEqual(statuses(found)["core"], "overridden")

    def test_ignoring_compatibility_changes_nothing_when_all_is_compatible(self):
        self.assertEqual(solve(catalog(), ignore_compatibility=True), solve(catalog()))

    def test_ignoring_compatibility_does_not_invent_a_release(self):
        with self.assertFails("not-published"):
            solve(catalog(), {("core", "0.2.4")}, modules={"core": "0.2.4"}, ignore_compatibility=True)
        self.assertFalse(solve(catalog("0.4.0"), ignore_compatibility=True).ok)  # No launcher for that ABI.


CURRENT_1_0 = {"abi": "1.0.0", "launcher": "1.0.0", "core": "1.0.0", "platform": "1.0.0", "renderer": "1.0.0"}


def stable(latest: str, *others: str) -> compose.Catalog:
    """Every component released once per ABI, under the ABI's own number."""
    releases = {abi: abi for abi in ("1.0.0", *others, latest)}
    return catalog(latest, launcher=releases, core=releases, platform=releases, renderer=releases)


class Update(TemporaryDirectoryTest):
    def test_takes_the_newest_abi_that_breaks_nothing(self):
        found = solve(stable("2.0.0", "1.1.0", "1.2.0"), current=existing(**CURRENT_1_0))
        self.assertTrue(found.ok)
        self.assertEqual((found.target_abi, found.target_origin), ("1.2.0", "update"))
        self.assertEqual(set(picked(found).values()), {"1.2.0"})

    def test_before_1_0_a_minor_is_a_break(self):
        releases = {"0.3.0": "0.3.0", "0.3.1": "0.3.1", "0.4.0": "0.4.0"}
        known = catalog("0.4.0", launcher=releases, core=releases, platform=releases, renderer=releases)
        found = solve(known, current=existing(launcher="0.3.0", core="0.3.0", platform="0.3.0", renderer="0.3.0"))
        self.assertEqual((found.target_abi, set(picked(found).values())), ("0.3.1", {"0.3.1"}))

    def test_says_when_a_newer_abi_was_left_aside(self):
        found = solve(stable("2.0.0"), current=existing(**CURRENT_1_0))
        self.assertEqual(len(found.notes), 1)
        self.assertIn("2.0.0", found.notes[0])
        self.assertEqual(solve(stable("1.1.0"), current=existing(**CURRENT_1_0)).notes, ())

    def test_takes_new_versions_on_the_same_abi(self):
        found = solve(catalog(core={"0.3.0": "0.3.0", "0.3.1": "0.3.0"}), current=existing())
        self.assertEqual(picked(found), {"launcher": "0.2.1", "core": "0.3.1", "platform": "0.1.0",
                                         "renderer": "0.2.0"})

    def test_falls_back_when_the_newest_abi_has_no_complete_set(self):
        releases = {"1.0.0": "1.0.0", "1.1.0": "1.1.0"}
        known = catalog("1.1.0", launcher=releases, core=releases, platform={"1.0.0": "1.0.0", "1.0.1": "1.0.0"},
                        renderer=releases)
        found = solve(known, current=existing(**CURRENT_1_0))
        self.assertTrue(found.ok)
        self.assertEqual((picked(found)["launcher"], picked(found)["core"], picked(found)["platform"]),
                         ("1.0.0", "1.1.0", "1.0.1"))

    def test_never_goes_back_to_an_older_version(self):
        # The launcher of this set is newer than the newest one compatible with its modules.
        known = catalog("0.3.1", launcher={"0.2.1": "0.3.0", "0.2.2": "0.3.1"})
        found = solve(known, current=existing("0.3.1", launcher="0.2.2"))
        self.assertFalse(found.ok)
        self.assertEqual(picked(found)["launcher"], "0.2.2")

    def test_a_module_of_the_set_is_never_dropped(self):
        found = solve(catalog(core={"0.1.0": "0.3.0"}), current=existing())
        self.assertFalse(found.ok)
        self.assertEqual((picked(found)["core"], statuses(found)["core"]), ("0.3.0", "incompatible"))

    def test_an_overridden_module_is_kept_until_a_compatible_one_exists(self):
        known = catalog(renderer={"0.1.2": "0.2.1", "0.1.3": "0.2.1"})
        found = solve(known, current=existing(renderer="0.1.2"), ignore_compatibility=True)
        self.assertEqual((picked(found)["renderer"], statuses(found)["renderer"]), ("0.1.2", "overridden"))
        self.assertFalse(solve(known, current=existing(renderer="0.1.2")).ok)
        self.assertEqual(picked(solve(catalog(), current=existing(renderer="0.1.2")))["renderer"], "0.2.0")

    def test_a_local_launcher_stays(self):
        local = compose.LocalLauncher(Path("/x"), "0.2.0", "1.0.0")
        found = solve(stable("1.1.0"), local=local, current=existing(**{**CURRENT_1_0, "launcher": "0.2.0"}))
        self.assertTrue(found.ok)
        self.assertEqual((picked(found)["launcher"], picked(found)["core"], found.target_abi),
                         ("0.2.0", "1.1.0", "1.0.0"))

    def test_an_abi_declared_before_its_release_is_not_a_target(self):
        known = stable("1.0.0")
        known = compose.Catalog("1.0.0", (*known.abis, "1.1.0"), known.components, known.versions)
        self.assertEqual(solve(known, current=existing(**CURRENT_1_0)).target_abi, "1.0.0")


CORE = compose.module_component("liara-core")


class Downloads(TemporaryDirectoryTest):
    def setUp(self):
        super().setUp()
        self.releases = FakeReleases()
        self.releases.add_module("core", "0.3.0", "0.3.0")
        self.releases.add_oracle("0.3.0", ORACLE.read_bytes())
        self.cache = self.directory / "cache"
        self.store = self.new_store()

    def new_store(self, toolchain: str = "clang") -> compose.Store:
        return compose.Store(self.cache, toolchain, self.releases)

    def cached_files(self) -> list[Path]:
        return [path for path in self.cache.rglob("*") if path.is_file()]

    def test_archive_is_downloaded_once(self):
        path, digest = self.store.archive(CORE, "0.3.0")
        self.assertEqual(self.new_store().archive(CORE, "0.3.0"), (path, digest))
        self.assertEqual(len(self.releases.archives_requested()), 1)
        self.assertEqual(path.name, "liara-core-0.3.0-linux-clang-shared.tar.zst")

    def test_damaged_cache_is_downloaded_again(self):
        path, _ = self.store.archive(CORE, "0.3.0")
        content = path.read_bytes()
        path.write_bytes(content[:10])
        again, _ = self.store.archive(CORE, "0.3.0")
        self.assertEqual(again.read_bytes(), content)
        self.assertEqual(len(self.releases.archives_requested()), 2)

    def test_wrong_hash(self):
        name = CORE.archive("0.3.0", "clang")
        self.releases.files[self.releases.url(CORE, "0.3.0", name)] = b"something else"
        with self.assertFails("bad-checksum"):
            self.store.archive(CORE, "0.3.0")
        self.assertEqual(self.cached_files(), [])

    def test_archive_listed_but_absent(self):
        del self.releases.files[self.releases.url(CORE, "0.3.0", CORE.archive("0.3.0", "clang"))]
        with self.assertFails("not-published"):
            self.store.archive(CORE, "0.3.0")

    def test_no_checksums_means_not_published(self):
        self.assertTrue(self.store.is_published(CORE, "0.3.0"))
        self.assertFalse(self.store.is_published(CORE, "0.2.1"))

    def test_archive_absent_from_checksums(self):
        self.assertFalse(self.new_store("gcc").is_published(CORE, "0.3.0"))

    def test_oracle_is_cached_and_executable(self):
        self.assertTrue(self.store.oracle("0.3.0").provides("0.3.1", "0.3.0"))
        self.assertTrue(self.new_store().oracle("0.3.0").provides("0.3.1", "0.3.0"))
        self.assertEqual(len(self.releases.requests), 1)

    def test_broken_oracle_is_not_kept(self):
        self.releases.add_oracle("0.3.0", b"#!/bin/sh\nexit 1\n")
        with self.assertFails("oracle-failed"):
            self.store.oracle("0.3.0")
        self.assertEqual(self.cached_files(), [])

    def test_damaged_cached_oracle_is_downloaded_again(self):
        self.store.oracle("0.3.0")
        cached, = self.cached_files()
        for content in (b"", ORACLE.read_bytes()[:5000]):
            with self.subTest(len(content)):
                cached.write_bytes(content)
                self.assertTrue(self.store.oracle("0.3.0").provides("0.3.1", "0.3.0"))

    def test_missing_oracle(self):
        with self.assertFails("not-published"):
            self.store.oracle("0.2.0")

    def test_missing_or_unreadable_manifest(self):
        self.releases.files[f"{compose.RAW}/liara-broken/main/manifest.json"] = b"<html>"
        for repo, code in (("liara-nothing", "no-manifest"), ("liara-broken", "bad-manifest")):
            with self.subTest(repo), self.assertFails(code):
                self.store.manifest(repo)


class Extraction(TemporaryDirectoryTest):
    def extract(self, members: dict) -> Path:
        archive = self.directory / "archive.tar.zst"
        archive.write_bytes(pack(members))
        destination = self.directory / "out"
        destination.mkdir(exist_ok=True)
        compose.extract(archive, destination)
        return destination

    def test_extract_keeps_symlinks(self):
        out = self.extract({"./lib/libliara_core.so": "libliara_core.so.0", "./lib/libliara_core.so.0": b"core"})
        self.assertEqual(os.readlink(out / "lib/libliara_core.so"), "libliara_core.so.0")
        self.assertEqual((out / "lib/libliara_core.so").read_bytes(), b"core")

    def test_extract_refuses_to_leave_the_directory(self):
        for members in ({"../evil": b"x"}, {"./lib/libevil.so": "/etc/passwd"}, {"./lib/libevil.so": "../../evil"}):
            with self.subTest(members), self.assertFails("bad-archive"):
                self.extract(members)
        self.assertFalse((self.directory / "evil").exists())

    def test_extract_refuses_what_is_not_an_archive(self):
        archive = self.directory / "archive.tar.zst"
        archive.write_bytes(b"not an archive")
        with self.assertFails("bad-archive"):
            compose.extract(archive, self.directory)


class HttpFetch(TemporaryDirectoryTest):
    URL = "https://example.invalid/file"

    def fetch(self, error):
        with mock.patch("urllib.request.urlopen", side_effect=error):
            return compose.http_fetch(self.URL)

    def test_a_404_is_an_absence(self):
        self.assertIsNone(self.fetch(urllib.error.HTTPError(self.URL, 404, "Not Found", None, None)))

    def test_other_failures_name_the_url(self):
        for error in (urllib.error.HTTPError(self.URL, 500, "Oops", None, None), urllib.error.URLError("no route"),
                      TimeoutError(), ConnectionResetError()):
            with self.subTest(repr(error)):
                with self.assertFails("network") as caught:
                    self.fetch(error)
                self.assertIn(self.URL, caught.exception.message)

    def test_an_interrupted_body_is_a_network_failure(self):
        response = mock.MagicMock()
        response.__enter__.return_value.read.side_effect = http.client.IncompleteRead(b"x", 10)
        with mock.patch("urllib.request.urlopen", return_value=response), self.assertFails("network"):
            compose.http_fetch(self.URL)


REPOS = ("liara-core", "liara-platform", "liara-renderer")
LATEST_NAME = "launcher-0.2.1_core-0.3.0_platform-0.1.0_renderer-0.2.0_clang"


def latest_releases() -> FakeReleases:
    """A complete set on ABI 0.3.0, the latest, and a renderer left on the previous one."""
    releases = FakeReleases()
    releases.add_oracle("0.2.5", b"")
    releases.add_oracle("0.3.0", ORACLE.read_bytes())
    releases.add_launcher("0.2.1", "0.3.0")
    releases.add_module("core", "0.3.0", "0.3.0")
    releases.add_module("platform", "0.1.0", "0.3.0")
    releases.add_module("renderer", "0.1.2", "0.2.1")
    releases.add_module("renderer", "0.2.0", "0.3.0")
    return releases


class Composition(TemporaryDirectoryTest):
    def setUp(self):
        super().setUp()
        self.releases = latest_releases()
        self.root = self.directory / "composed"

    def compose(self, **request) -> compose.Outcome:
        return compose.compose(compose.Request(**request), REPOS, self.root, self.releases)

    def visible(self) -> list[str]:
        """What the root holds, without the cache."""
        return sorted(path.name for path in self.root.iterdir() if path.name != ".cache") if self.root.exists() else []

    def launcher(self, script: str = LAUNCHER_SCRIPT, version: str = "0.2.0", abi: str = "0.3.0") -> Path:
        return self.script(script.replace("{version}", version).replace("{abi}", abi), "my_launcher")

    def test_composes_the_latest_set(self):
        outcome = self.compose()
        self.assertEqual(outcome.status, "composed")
        self.assertEqual(outcome.path, self.root / LATEST_NAME)
        self.assertEqual(self.visible(), [LATEST_NAME])
        self.assertEqual(sorted(path.name for path in outcome.path.iterdir()), sorted(
            ["composition.json", "liara_launcher"]
            + [f"libliara_{key}.so{end}" for key, version in (("core", "0.3.0"), ("platform", "0.1.0"),
                                                             ("renderer", "0.2.0"))
               for end in ("", ".0", f".{version}")]))
        self.assertTrue(os.access(outcome.path / "liara_launcher", os.X_OK))
        self.assertEqual(os.readlink(outcome.path / "libliara_core.so"), "libliara_core.so.0")
        self.assertEqual((outcome.path / "libliara_renderer.so").read_bytes(), b"renderer 0.2.0")
        self.assertTrue(outcome.smoke.passed)

    def test_the_record_is_the_json_document(self):
        outcome = self.compose()
        document = outcome.to_json()
        self.assertEqual(json.loads((outcome.path / "composition.json").read_text()), document)
        self.assertEqual({key: document[key] for key in ("format_version", "status", "target_abi", "target_origin",
                                                         "toolchain", "notes", "suggested_abi", "path")},
                         {"format_version": 1, "status": "composed", "target_abi": "0.3.0", "target_origin": "latest",
                          "toolchain": "clang", "notes": [], "suggested_abi": None, "path": str(outcome.path)})
        core = next(line for line in document["components"] if line["key"] == "core")
        self.assertEqual((core["version"], core["abi"], core["status"], core["archive"]),
                         ("0.3.0", ["0.3.0"], "ok", "liara-core-0.3.0-linux-clang-shared.tar.zst"))
        self.assertRegex(core["sha256"], "^[0-9a-f]{64}$")

    def test_incompatible_set_writes_nothing(self):
        outcome = self.compose(modules={"renderer": "0.1.2"}, launcher_version="0.2.1")
        self.assertEqual((outcome.status, outcome.path), ("incompatible", None))
        self.assertEqual(self.visible(), [])
        self.assertEqual(self.releases.archives_requested(), [])

    def test_dry_run_writes_nothing(self):
        outcome = self.compose(dry_run=True)
        self.assertEqual((outcome.status, outcome.path), ("dry-run", None))
        self.assertEqual(self.visible(), [])
        self.assertEqual(self.releases.archives_requested(), [])

    def test_failed_smoke_keeps_the_directory(self):
        self.releases.add_launcher("0.2.1", "0.3.0", "#!/bin/sh\necho refused\nexit 1\n")
        outcome = self.compose()
        self.assertEqual((outcome.status, outcome.smoke.passed), ("smoke-failed", False))
        self.assertIn("refused", outcome.smoke.output)
        self.assertEqual(json.loads((outcome.path / "composition.json").read_text())["status"], "smoke-failed")

    def test_no_smoke(self):
        outcome = self.compose(smoke=False)
        self.assertEqual((outcome.status, outcome.smoke), ("composed", None))

    def test_recomposing_replaces(self):
        stale = self.compose().path / "stale"
        stale.touch()
        self.assertEqual(self.compose().status, "composed")
        self.assertFalse(stale.exists())
        self.assertEqual(self.visible(), [LATEST_NAME])

    def test_given_name(self):
        self.assertEqual(self.compose(name="mine").path, self.root / "mine")

    def test_refuses_a_directory_it_did_not_make(self):
        kept = self.root / "mine" / "file"
        kept.parent.mkdir(parents=True)
        kept.write_text("kept")
        with self.assertFails("not-a-composition"):
            self.compose(name="mine")
        self.assertEqual(kept.read_text(), "kept")

    def test_refuses_bad_names(self):
        for name in ("../x", "a/b", ".cache", "", "..", "/tmp/x"):
            with self.subTest(name), self.assertFails("bad-name"):
                self.compose(name=name)
        self.assertFalse(self.root.exists())

    def test_refuses_a_name_too_long_for_a_directory(self):
        with self.assertFails("bad-name"):
            self.compose(name="x" * 300)
        self.assertFalse(self.root.exists())

    def test_refuses_a_dangling_symlink(self):
        self.root.mkdir()
        (self.root / "mine").symlink_to("nowhere")
        with self.assertFails("not-a-composition"):
            self.compose(name="mine")

    def test_module_without_a_manifest_is_left_out(self):
        outcome = compose.compose(compose.Request(), (*REPOS, "liara-assets"), self.root, self.releases)
        self.assertEqual(outcome.status, "composed")
        self.assertEqual(outcome.resolution.entries[-1].status, "left-out")

    def test_the_manifests_that_cannot_be_missing(self):
        for repo in ("liara", "liara-interfaces"):
            releases = latest_releases()
            del releases.files[f"{compose.RAW}/{repo}/main/manifest.json"]
            with self.subTest(repo), self.assertFails("no-manifest"):
                compose.compose(compose.Request(), REPOS, self.root, releases)

    def test_archive_without_its_library(self):
        self.releases.add_module("core", "0.3.0", "0.3.0", {"./manifest.json": b"{}"})
        with self.assertFails("bad-archive"):
            self.compose()
        self.assertEqual(self.visible(), [])

    def test_runs_ignore_ld_library_path(self):
        with mock.patch.dict(os.environ, {"LD_LIBRARY_PATH": "/somewhere"}):
            outcome = self.compose(launcher_path=self.launcher())
        self.assertIn("search path: []", outcome.smoke.output)

    def test_local_launcher_is_copied(self):
        outcome = self.compose(launcher_path=self.launcher())
        self.assertEqual(outcome.path.name, "launcher-local_core-0.3.0_platform-0.1.0_renderer-0.2.0_clang")
        self.assertEqual(outcome.status, "composed")
        self.assertTrue((outcome.path / "liara_launcher").is_file())
        self.assertFalse([url for url in self.releases.archives_requested() if "launcher" in url])

    def test_ignoring_compatibility_lets_the_launcher_decide(self):
        request = {"modules": {"renderer": "0.1.2"}, "launcher_version": "0.2.1", "ignore_compatibility": True}
        outcome = self.compose(**request)
        self.assertEqual(outcome.status, "composed")
        self.assertEqual(outcome.path.name, "launcher-0.2.1_core-0.3.0_platform-0.1.0_renderer-0.1.2_clang")
        self.assertEqual((outcome.path / "libliara_renderer.so").read_bytes(), b"renderer 0.1.2")
        self.releases.add_launcher("0.2.1", "0.3.0", "#!/bin/sh\necho refused\nexit 1\n")
        self.assertEqual(self.compose(**request).status, "smoke-failed")

    def snapshot(self, name: str) -> dict:
        return {path.name: path.read_bytes() for path in (self.root / name).iterdir()}

    def test_update_replaces_a_named_set(self):
        self.compose(name="mine")
        self.releases.add_module("core", "0.3.1", "0.3.0")
        outcome = self.compose(update="mine")
        self.assertEqual((outcome.status, outcome.path), ("composed", self.root / "mine"))
        self.assertEqual(self.visible(), ["mine"])
        self.assertEqual((outcome.path / "libliara_core.so").read_bytes(), b"core 0.3.1")
        self.assertFalse((outcome.path / "libliara_core.so.0.3.0").exists())
        self.assertEqual(outcome.to_json()["updated_from"], {"launcher": "0.2.1", "core": "0.3.0",
                                                             "platform": "0.1.0", "renderer": "0.2.0"})

    def test_update_of_a_set_named_after_its_versions_makes_another(self):
        self.compose()
        self.releases.add_module("core", "0.3.1", "0.3.0")
        outcome = self.compose(update=LATEST_NAME)
        self.assertEqual(outcome.path.name, LATEST_NAME.replace("core-0.3.0", "core-0.3.1"))
        self.assertEqual(self.visible(), sorted([LATEST_NAME, outcome.path.name]))

    def test_update_under_another_name_keeps_the_first(self):
        self.compose(name="mine")
        before = self.snapshot("mine")
        self.releases.add_module("core", "0.3.1", "0.3.0")
        self.assertEqual(self.compose(update="mine", name="next").path, self.root / "next")
        self.assertEqual(self.snapshot("mine"), before)

    def test_update_with_nothing_new(self):
        self.compose(name="mine")
        before, downloads = self.snapshot("mine"), len(self.releases.archives_requested())
        outcome = self.compose(update="mine")
        self.assertEqual((outcome.status, outcome.path), ("up-to-date", self.root / "mine"))
        self.assertEqual(self.snapshot("mine"), before)
        self.assertEqual(len(self.releases.archives_requested()), downloads)

    def test_update_makes_a_set_that_failed_again(self):
        self.releases.add_launcher("0.2.1", "0.3.0", "#!/bin/sh\nexit 1\n")
        self.assertEqual(self.compose(name="mine").status, "smoke-failed")
        self.releases.add_launcher("0.2.1", "0.3.0")
        self.assertEqual(self.compose(update="mine").status, "composed")

    def test_update_refused_by_the_launcher_changes_nothing(self):
        self.compose(name="mine")
        before = self.snapshot("mine")
        self.releases.add_launcher("0.2.2", "0.3.0", "#!/bin/sh\necho refused\nexit 1\n")
        outcome = self.compose(update="mine")
        self.assertEqual((outcome.status, outcome.path), ("smoke-failed", None))
        self.assertIn("refused", outcome.smoke.output)
        self.assertEqual(self.snapshot("mine"), before)
        self.assertEqual(self.visible(), ["mine"])

    def test_update_dry_run(self):
        self.compose(name="mine")
        before = self.snapshot("mine")
        self.releases.add_module("core", "0.3.1", "0.3.0")
        outcome = self.compose(update="mine", dry_run=True)
        self.assertEqual((outcome.status, picked(outcome.resolution)["core"]), ("dry-run", "0.3.1"))
        self.assertEqual(self.snapshot("mine"), before)

    def test_update_keeps_a_local_launcher(self):
        name = self.compose(launcher_path=self.launcher()).path.name
        self.launcher().unlink()
        self.releases.add_module("core", "0.3.1", "0.3.0")
        outcome = self.compose(update=name)
        self.assertEqual((outcome.status, outcome.path.name),
                         ("composed", name.replace("core-0.3.0", "core-0.3.1")))
        self.assertEqual(picked(outcome.resolution)["launcher"], "0.2.0")
        self.releases.add_module("core", "0.3.2", "0.3.0")
        self.assertEqual(self.compose(update=outcome.path.name, name="mine").status, "composed")
        self.releases.add_module("core", "0.3.3", "0.3.0")
        self.assertEqual(self.compose(update="mine").path.name, "mine")

    def test_update_chooses_everything_itself(self):
        self.compose(name="mine")
        for request in ({"abi": "0.3.0"}, {"modules": {"core": "0.3.0"}}, {"launcher_version": "0.2.1"},
                        {"launcher_path": self.launcher()}, {"toolchain": "gcc"}):
            with self.subTest(request), self.assertFails("conflicting-request"):
                self.compose(update="mine", **request)

    def test_update_of_what_is_not_a_composition(self):
        self.compose(name="mine")
        (self.root / "empty").mkdir()
        for name in ("absent", "empty", "../mine", ".cache", ""):
            with self.subTest(name), self.assertFails("unknown-composition"):
                self.compose(update=name)

    def test_update_of_a_damaged_record(self):
        record = self.compose(name="mine").path / "composition.json"
        document = json.loads(record.read_text())
        for content in ("", "[]", "{}", json.dumps({**document, "format_version": 2}),
                        json.dumps({**document, "components": [None]}), json.dumps({**document, "target_abi": "x"}),
                        json.dumps({**document, "components": []}), json.dumps({**document, "toolchain": None})):
            record.write_text(content)
            with self.subTest(content[:40]), self.assertFails("bad-composition"):
                self.compose(update="mine")

    def test_unsupported_host(self):
        for system, machine in (("Windows", "AMD64"), ("Linux", "aarch64")):
            with self.subTest(system), mock.patch("platform.system", return_value=system), \
                    mock.patch("platform.machine", return_value=machine), self.assertFails("unsupported-host"):
                self.compose()

    def test_inspect_reads_version_and_abi(self):
        path = self.launcher()
        self.assertEqual(compose.inspect_launcher(path), compose.LocalLauncher(path, "0.2.0", "0.3.0"))

    def test_inspect_looks_at_the_launcher_alone(self):
        (self.directory / "libliara_core.so").touch()
        beside = '#!/bin/sh\n[ -e "$(dirname "$0")/libliara_core.so" ] && echo "ABI version: 9.9.9 (0x0)"\n'
        self.assertEqual(compose.inspect_launcher(self.launcher(beside + LAUNCHER_SCRIPT)).abi, "0.3.0")

    def test_inspect_refuses_linked_launcher(self):
        linked = LAUNCHER_SCRIPT + 'echo "Modules linked at build time."\n'
        linked = linked.replace("exit 1", "true")
        with self.assertFails("not-a-runtime-launcher"):
            compose.inspect_launcher(self.launcher(linked))

    def test_inspect_refuses_what_cannot_start(self):
        silent = self.launcher("#!/bin/sh\nexit 127\n")
        text = self.directory / "notes.txt"
        text.write_text("not a program")
        for path in (silent, text):
            with self.subTest(path.name), self.assertFails("not-a-runtime-launcher"):
                compose.inspect_launcher(path)

    def test_inspect_says_why_a_launcher_did_not_start(self):
        unstartable = self.launcher()
        unstartable.chmod(0o644)
        with self.assertFails("not-a-runtime-launcher") as caught:
            compose.inspect_launcher(unstartable)
        self.assertIn("Permission denied", caught.exception.message)

        with self.assertFails("not-a-runtime-launcher") as caught:
            compose.inspect_launcher(self.launcher("#!/bin/sh\necho version GLIBC_9.9 not found >&2\nexit 1\n"))
        self.assertIn("GLIBC_9.9 not found", caught.exception.message)

    def test_inspect_missing_file(self):
        for path in (self.directory / "nothing", self.directory):
            with self.subTest(path), self.assertFails("launcher-not-found"):
                compose.inspect_launcher(path)


class Command(TemporaryDirectoryTest):
    """`liara.py compose`, from its arguments to its output and exit code."""

    def setUp(self):
        super().setUp()
        self.releases = latest_releases()
        self.root = self.directory / "composed"

    def run_command(self, *arguments: str, fetch=None) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("compose.http_fetch", fetch or self.releases), \
                mock.patch("liara.COMPOSED_DIR", self.root), \
                mock.patch("sys.argv", ["liara.py", "compose", *arguments]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                liara.main()
                code = 0
            except SystemExit as stop:
                code = stop.code
        return code, out.getvalue(), err.getvalue()

    def late_abi(self) -> None:
        self.releases.add_oracle("0.4.0", ORACLE.read_bytes())

    @staticmethod
    def no_network(url: str):
        raise compose.ComposeError("network", f"Could not download {url}: no route.", url=url)

    def test_json_success(self):
        code, out, err = self.run_command("--json")
        document = json.loads(out)
        self.assertEqual((code, document["format_version"], document["status"]), (0, 1, "composed"))
        self.assertIn("Fetching core 0.3.0", err)

    def test_json_incompatible(self):
        self.late_abi()
        code, out, _ = self.run_command("--json")
        document = json.loads(out)
        self.assertEqual((code, document["status"], document["suggested_abi"]), (1, "incompatible", "0.3.0"))

    def test_json_network_error(self):
        code, out, _ = self.run_command("--json", fetch=self.no_network)
        document = json.loads(out)
        self.assertEqual((code, document["format_version"], document["status"]), (1, 1, "error"))
        self.assertEqual(document["error"]["code"], "network")
        self.assertIn(document["error"]["details"]["url"], document["error"]["message"])

    def test_json_file_system_error(self):
        self.root.write_text("a file where the directory goes")
        code, out, _ = self.run_command("--json")
        document = json.loads(out)
        self.assertEqual((code, document["error"]["code"]), (1, "file-system"))
        self.assertIn(str(self.root), document["error"]["message"])

    @unittest.skipIf(os.geteuid() == 0, "root writes anywhere")
    def test_json_unwritable_directory_or_unreadable_launcher(self):
        launcher = self.script(LAUNCHER_SCRIPT, "unreadable")
        launcher.chmod(0)
        self.root.mkdir()
        self.addCleanup(self.root.chmod, 0o755)
        for mode, arguments in ((0o755, ("--launcher", str(launcher))), (0o555, ("--name", "other"))):
            self.root.chmod(mode)
            with self.subTest(arguments):
                code, out, _ = self.run_command("--json", *arguments)
                self.assertEqual((code, json.loads(out)["error"]["code"]), (1, "file-system"))

    def test_text_success(self):
        code, out, _ = self.run_command()
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines()[-1].strip(), str(self.root / LATEST_NAME / "liara_launcher"))

    def test_text_dry_run(self):
        code, out, _ = self.run_command("--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("Nothing was assembled", out)
        self.assertFalse((self.root / LATEST_NAME).exists())

    def test_text_incompatible(self):
        self.late_abi()
        code, out, _ = self.run_command()
        self.assertEqual(code, 1)
        for text in ("INCOMPATIBLE", "Nothing was assembled.", "compose --abi 0.3.0"):
            self.assertIn(text, out)

    def test_text_failed_smoke_shows_its_output(self):
        self.releases.add_launcher("0.2.1", "0.3.0", "#!/bin/sh\necho refused by the launcher\nexit 1\n")
        code, out, err = self.run_command()
        self.assertEqual(code, 1)
        self.assertIn("refused by the launcher", out)
        self.assertIn(str(self.root / LATEST_NAME), out + err)

    def test_text_error_has_no_traceback(self):
        code, out, err = self.run_command(fetch=self.no_network)
        self.assertEqual(code, 1)
        self.assertIn("Could not download", err)
        self.assertNotIn("Traceback", out + err)

    def test_options_reach_the_request(self):
        code, out, _ = self.run_command("--json", "--renderer", "0.1.2", "--launcher-version", "0.2.1")
        renderer = json.loads(out)["components"][-1]
        self.assertEqual((code, renderer["version"], renderer["status"]), (1, "0.1.2", "incompatible"))

    def test_text_ignored_compatibility_shows_what_the_launcher_says(self):
        code, out, _ = self.run_command("--renderer", "0.1.2", "--ignore-compatibility")
        self.assertEqual(code, 0)
        for text in ("OVERRIDDEN", "Modules resolved at run time."):
            self.assertIn(text, out)
        code, out, _ = self.run_command("--renderer", "0.1.2", "--ignore-compatibility", "--dry-run")
        self.assertEqual(code, 0)
        self.assertNotIn("Compatible.", out)

    def test_text_update(self):
        self.run_command("--name", "mine")
        code, out, _ = self.run_command("--update", "mine")
        self.assertEqual(code, 0)
        self.assertIn("up to date", out)
        self.releases.add_module("core", "0.3.1", "0.3.0")
        code, out, _ = self.run_command("--update", "mine")
        self.assertEqual((code, out.splitlines()[-1].strip()), (0, str(self.root / "mine" / "liara_launcher")))
        self.assertIn("was 0.3.0", out)

    def test_text_failed_update_says_the_set_is_intact(self):
        self.run_command("--name", "mine")
        self.releases.add_launcher("0.2.2", "0.3.0", "#!/bin/sh\necho refused by the launcher\nexit 1\n")
        code, out, _ = self.run_command("--update", "mine")
        self.assertEqual(code, 1)
        for text in ("refused by the launcher", "mine was not changed"):
            self.assertIn(text, out)

    def test_json_update_with_another_choice(self):
        self.run_command("--name", "mine")
        code, out, _ = self.run_command("--json", "--update", "mine", "--toolchain", "clang")
        self.assertEqual((code, json.loads(out)["error"]["code"]), (1, "conflicting-request"))

    def test_the_two_launcher_options_exclude_each_other(self):
        code, _, err = self.run_command("--launcher", "x", "--launcher-version", "0.2.1")
        self.assertEqual(code, 2)
        self.assertIn("not allowed with", err)


if __name__ == "__main__":
    unittest.main()
