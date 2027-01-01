"""Tests of the composition tool. CTest runs them as `test_compose`, and gives them the oracle of the workspace."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import compose  # noqa: E402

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


def solve(known: compose.Catalog, unpublished=(), local=None, **request) -> compose.Resolution:
    return compose.resolve(compose.Request(**request), known, PROVIDES,
                           lambda component, version: (component.key, version) not in unpublished, local)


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

    def test_module_without_any_archive_is_missing(self):
        found = solve(catalog(), unpublished={("platform", "0.1.0")})
        self.assertFalse(found.ok)
        self.assertEqual(statuses(found)["platform"], "missing")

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


if __name__ == "__main__":
    unittest.main()
