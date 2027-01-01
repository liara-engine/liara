"""Composes a runnable set of released binaries: a launcher, and the modules it loads at run time.

This is the logic of `liara.py compose`. It neither prints nor exits, so that another front end can drive it: failures
raise ComposeError, and everything else is in the values returned.
"""
import re
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

ORACLE_TIMEOUT_SECONDS = 10

VERSION_PATTERN = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:-alpha\.([1-9]\d*))?", re.ASCII)


class ComposeError(Exception):
    """A failure that prevents a verdict. `code` is stable, `message` is for a person."""

    def __init__(self, code: str, message: str, **details):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


# --- Versions and manifests --------------------------------------------------
def version_key(text: str) -> tuple[int, int, int, int, int]:
    """Sort key of a version. It orders versions and says nothing of their compatibility, which the oracle decides."""
    match = VERSION_PATTERN.fullmatch(text)
    if match is None:
        raise ComposeError("bad-version", f"'{text}' is not a version. Expected X.Y.Z.", version=text)
    major, minor, patch, alpha = match.groups()
    return int(major), int(minor), int(patch), int(alpha is None), int(alpha or 0)


@dataclass(frozen=True)
class Component:
    """A piece of a composed set, and how its releases are named."""

    key: str
    repo: str

    @property
    def _artifact(self) -> str:
        return "launcher" if self == LAUNCHER else self.repo

    def tag(self, version: str) -> str:
        return f"launcher-v{version}" if self == LAUNCHER else f"v{version}"

    def archive(self, version: str, toolchain: str) -> str:
        if self == LAUNCHER:
            return f"liara-launcher-{version}-linux-{toolchain}-runtime.tar.zst"
        return f"{self.repo}-{version}-linux-{toolchain}-shared.tar.zst"

    def checksums(self, version: str) -> str:
        # The release workflow prefixes the artifact's name, which doubles `liara-` for a module.
        return f"liara-{self._artifact}-{version}-SHA256SUMS.txt"


LAUNCHER = Component("launcher", "liara")


def module_component(repo: str) -> Component:
    return Component(repo.removeprefix("liara-"), repo)


def check_manifest(manifest: dict, repo: str) -> None:
    if not isinstance(manifest, dict) or manifest.get("manifest_version") != 2:
        raise ComposeError("bad-manifest", f"The manifest of {repo} does not follow schema v2.", repo=repo)


def read_versions(manifest: dict, component: Component) -> dict[str, tuple[str, ...]]:
    """The versions of a component, each with the ABI versions it declares. `dev` is dropped on both sides."""
    check_manifest(manifest, component.repo)
    section = manifest
    if component == LAUNCHER:
        section = manifest.get("artifacts", {}).get("launcher", {})

    versions = {}
    for version, entry in section.get("versions", {}).items():
        target = entry.get("abi", ()) if isinstance(entry, dict) else entry
        abis = tuple(abi for abi in ([target] if isinstance(target, str) else target) if abi != "dev")
        if version != "dev" and abis:
            versions[version] = abis
    return versions


# --- The compatibility rule --------------------------------------------------
class Oracle:
    """`liara_abi_oracle`, the program of liara-interfaces that applies the compatibility rule of the C headers."""

    def __init__(self, path: Path):
        self._path = path
        self._known: dict[tuple[str, str], str] = {}

    def _run(self, *arguments: str, text: str = "") -> subprocess.CompletedProcess:
        try:
            return subprocess.run([str(self._path), *arguments], input=text, capture_output=True, text=True,
                                  timeout=ORACLE_TIMEOUT_SECONDS)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ComposeError("oracle-failed", f"The ABI oracle could not run: {error}") from error

    def self_test(self) -> None:
        result = self._run("--self-test")
        if result.returncode != 0:
            raise ComposeError("oracle-failed", "The ABI oracle fails its own self-test.", output=result.stderr)

    def verdicts(self, pairs: Iterable[tuple[str, str]]) -> dict[tuple[str, str], str]:
        """EXACT, COMPATIBLE or INCOMPATIBLE for each (provided, required) pair."""
        pairs = list(pairs)
        result = self._run(text="".join(f"{provided} {required}\n" for provided, required in pairs))
        answers = {}
        for line in result.stdout.splitlines():
            provided, required, verdict = (line.split() + ["", "", ""])[:3]
            answers[provided, required] = verdict
        if result.returncode != 0 or any(pair not in answers for pair in pairs):
            raise ComposeError("oracle-failed", "The ABI oracle did not answer every question.", output=result.stdout)
        return {pair: answers[pair] for pair in pairs}

    def provides(self, provided: str, required: str) -> bool:
        """Whether something built for the ABI `provided` can be used by a host that requires `required`."""
        pair = provided, required
        if pair not in self._known:
            self._known.update(self.verdicts([pair]))
        return self._known[pair] in ("EXACT", "COMPATIBLE")
