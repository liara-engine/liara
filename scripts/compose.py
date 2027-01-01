"""Composes a runnable set of released binaries: a launcher, and the modules it loads at run time.

This is the logic of `liara.py compose`. It neither prints nor exits, so that another front end can drive it: failures
raise ComposeError, and everything else is in the values returned.
"""
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

RAW = "https://raw.githubusercontent.com/liara-engine"
RELEASES = "https://github.com/liara-engine"
INTERFACES_REPO = "liara-interfaces"
ORACLE_NAME = "liara_abi_oracle"

DOWNLOAD_TIMEOUT_SECONDS = 30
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


# --- Choosing the versions ---------------------------------------------------
@dataclass(frozen=True)
class Request:
    """What the caller asks for. Anything left out is chosen by `resolve`."""

    abi: str | None = None
    modules: Mapping[str, str] = field(default_factory=dict)
    launcher_version: str | None = None
    launcher_path: Path | None = None
    toolchain: str = "clang"
    name: str | None = None
    dry_run: bool = False
    smoke: bool = True


@dataclass(frozen=True)
class LocalLauncher:
    path: Path
    version: str
    abi: str


@dataclass(frozen=True)
class Catalog:
    """What the manifests declare. `components` starts with the launcher, and `versions` is indexed by key."""

    latest_abi: str
    abis: tuple[str, ...]
    components: tuple[Component, ...]
    versions: Mapping[str, Mapping[str, tuple[str, ...]]]


@dataclass(frozen=True)
class Entry:
    """One line of the verdict. `status` is ok, incompatible, missing or left-out."""

    key: str
    version: str | None
    abis: tuple[str, ...]
    status: str
    note: str = ""


@dataclass(frozen=True)
class Resolution:
    """A set of versions and its verdict. `target_origin` is given, launcher, modules or latest."""

    target_abi: str
    target_origin: str
    entries: tuple[Entry, ...]
    notes: tuple[str, ...]
    suggested_abi: str | None

    @property
    def ok(self) -> bool:
        return all(entry.status in ("ok", "left-out") for entry in self.entries)


class _Resolver:
    def __init__(self, request: Request, catalog: Catalog, provides: Callable[[str, str], bool],
                 is_published: Callable[[Component, str], bool], local: LocalLauncher | None):
        self._request = request
        self._catalog = catalog
        self._provides = provides
        self._is_published = is_published
        self._local = local

    def run(self) -> Resolution:
        self._check_request()
        target, origin = self._target()
        found = self._solve(target, origin)
        if found.ok or origin != "latest":
            return found

        older = [abi for abi in self._catalog.abis if version_key(abi) < version_key(target)]
        for abi in sorted(older, key=version_key, reverse=True):
            if self._solve(abi, "given").ok:
                return Resolution(found.target_abi, origin, found.entries, found.notes, abi)
        return found

    def _check_request(self) -> None:
        given = dict(self._request.modules)
        if self._request.launcher_version is not None:
            given[LAUNCHER.key] = self._request.launcher_version
        components = {component.key: component for component in self._catalog.components}
        for key, version in given.items():
            if version not in self._catalog.versions[key]:
                raise ComposeError("unknown-version", f"{key} {version} is not in the manifest of "
                                   f"{components[key].repo}.", component=key, version=version)
            if not self._is_published(components[key], version):
                raise ComposeError("not-published", f"{key} {version} has no {self._request.toolchain} archive in its "
                                   "release.", component=key, version=version)
        if self._request.abi is not None and self._request.abi not in self._catalog.abis:
            raise ComposeError("unknown-version", f"ABI {self._request.abi} is not in the manifest of "
                               "liara-interfaces.", component="abi", version=self._request.abi)

    def _given_launcher(self) -> Entry | None:
        if self._local is not None:
            return Entry(LAUNCHER.key, self._local.version, (self._local.abi,), "ok", f"local: {self._local.path}")
        version = self._request.launcher_version
        if version is not None:
            return Entry(LAUNCHER.key, version, self._catalog.versions[LAUNCHER.key][version], "ok")
        return None

    def _target(self) -> tuple[str, str]:
        launcher = self._given_launcher()
        if self._request.abi is not None:
            if launcher is not None and self._provided_by(self._request.abi, launcher.abis) is None:
                raise ComposeError("conflicting-request", f"Launcher {launcher.version} was built for ABI "
                                   f"{', '.join(launcher.abis)}, which ABI {self._request.abi} does not provide.")
            return self._request.abi, "given"
        if launcher is not None:
            return max(launcher.abis, key=version_key), "launcher"
        if self._request.modules:
            declared = [abi for key, version in self._request.modules.items()
                        for abi in self._catalog.versions[key][version]]
            return max(declared, key=version_key), "modules"
        return self._catalog.latest_abi, "latest"

    def _provided_by(self, abi: str, required: Iterable[str]) -> str | None:
        """The newest of `required` that `abi` provides."""
        return next((candidate for candidate in sorted(required, key=version_key, reverse=True)
                     if self._provides(abi, candidate)), None)

    def _newest_first(self, key: str) -> list[tuple[str, tuple[str, ...]]]:
        return sorted(self._catalog.versions[key].items(), key=lambda item: version_key(item[0]), reverse=True)

    def _solve(self, target: str, origin: str) -> Resolution:
        """Tries the launchers from the newest to the oldest, and reports on the newest when none gives a full set."""
        notes: dict[str, None] = {}
        first = None
        for launcher, required in self._launchers(target, notes):
            modules = [self._module(component, target, required, notes) for component in self._catalog.components
                       if component != LAUNCHER]
            found = Resolution(target, origin, (launcher, *modules), tuple(notes), None)
            if found.ok:
                return found
            first = first or found
        return first

    def _launchers(self, target: str, notes: dict[str, None]):
        """Yields each possible launcher, with the ABI it requires of the modules."""
        given = self._given_launcher()
        if given is not None:
            yield given, self._provided_by(target, given.abis)
            return

        found = False
        for version, abis in self._newest_first(LAUNCHER.key):
            required = self._provided_by(target, abis)
            if required is not None and self._has_archive(LAUNCHER, version, notes):
                found = True
                yield Entry(LAUNCHER.key, version, abis, "ok"), required
        if not found:
            yield Entry(LAUNCHER.key, None, (), "missing", f"no published launcher for ABI {target}"), target

    def _module(self, component: Component, target: str, required: str, notes: dict[str, None]) -> Entry:
        key = component.key
        refusal = f"does not provide ABI {required}"
        given = self._request.modules.get(key)
        if given is not None:
            abis = self._catalog.versions[key][given]
            if any(self._provides(abi, required) for abi in abis):
                return Entry(key, given, abis, "ok")
            return Entry(key, given, abis, "incompatible", refusal)

        candidates = self._newest_first(key)
        compatible = [(version, abis) for version, abis in candidates
                      if any(self._provides(abi, required) for abi in abis)]
        for version, abis in compatible:
            if self._has_archive(component, version, notes):
                return Entry(key, version, abis, "ok")

        if not candidates:
            return Entry(key, None, (), "left-out", "never released")
        if not compatible and all(version_key(abi) > version_key(target) for _, abis in candidates for abi in abis):
            return Entry(key, None, (), "left-out", f"did not exist yet at ABI {target}")
        for version, abis in candidates:
            if (version, abis) not in compatible and self._is_published(component, version):
                return Entry(key, version, abis, "incompatible", refusal)
        return Entry(key, None, (), "missing", "no published version")

    def _has_archive(self, component: Component, version: str, notes: dict[str, None]) -> bool:
        if self._is_published(component, version):
            return True
        notes[f"{component.key} {version} was skipped: its release has no {self._request.toolchain} archive."] = None
        return False


def resolve(request: Request, catalog: Catalog, provides: Callable[[str, str], bool],
            is_published: Callable[[Component, str], bool], local: LocalLauncher | None = None) -> Resolution:
    """Chooses a version for everything `request` leaves open, and checks the ones it gives.

    The launcher sets the requirement, as it does when it runs: each module's ABI has to provide the launcher's.
    """
    return _Resolver(request, catalog, provides, is_published, local).run()


# --- Downloads and archives --------------------------------------------------
Fetch = Callable[[str], bytes | None]


def http_fetch(url: str) -> bytes | None:
    """The content of a URL, or None if it does not exist."""
    request = urllib.request.Request(url, headers={"User-Agent": "liara-compose"})
    try:
        with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
            return response.read()
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise ComposeError("network", f"Could not download {url}: HTTP {error.code}.", url=url) from error
    except (OSError, http.client.HTTPException) as error:
        reason = getattr(error, "reason", None) or error or type(error).__name__
        raise ComposeError("network", f"Could not download {url}: {reason}.", url=url) from error


class Store:
    """The published releases, seen through a cache directory. Archives are checked against their release's hashes."""

    def __init__(self, cache: Path, toolchain: str, fetch: Fetch):
        self._cache = cache
        self._toolchain = toolchain
        self._fetch = fetch
        self._checksums: dict[tuple[Component, str], dict[str, str]] = {}

    def manifest(self, repo: str) -> dict:
        """The manifest on `main`, so that a correction made after a release is taken into account."""
        content = self._fetch(f"{RAW}/{repo}/main/manifest.json")
        if content is None:
            raise ComposeError("bad-manifest", f"{repo} has no manifest.json on its main branch.", repo=repo)
        try:
            manifest = json.loads(content)
        except ValueError as error:
            raise ComposeError("bad-manifest", f"The manifest of {repo} is not valid JSON.", repo=repo) from error
        check_manifest(manifest, repo)
        return manifest

    def is_published(self, component: Component, version: str) -> bool:
        return component.archive(version, self._toolchain) in self._release_checksums(component, version)

    def archive(self, component: Component, version: str) -> tuple[Path, str]:
        """The path of an archive in the cache, and its SHA-256. A damaged file is downloaded again."""
        name = component.archive(version, self._toolchain)
        expected = self._release_checksums(component, version).get(name)
        path = self._cache / name
        if expected is not None and path.is_file() and _sha256(path.read_bytes()) == expected:
            return path, expected

        content = self._fetch(self._asset_url(component.repo, component.tag(version), name)) if expected else None
        if content is None:
            raise ComposeError("not-published", f"{name} is not in the release of {component.key} {version}.",
                               component=component.key, version=version)
        if _sha256(content) != expected:
            raise ComposeError("bad-checksum", f"{name} does not match the hash its release gives.", archive=name)
        _write_atomically(path, content)
        return path, expected

    def oracle(self, abi: str) -> Oracle:
        """The oracle released with an ABI version. Its release gives no hash, so its self-test is the check."""
        path = self._cache / f"{ORACLE_NAME}-{abi}"
        if not path.is_file():
            content = self._fetch(self._asset_url(INTERFACES_REPO, f"v{abi}", ORACLE_NAME))
            if content is None:
                raise ComposeError("not-published", f"The release of ABI {abi} has no {ORACLE_NAME}.", version=abi)
            _write_atomically(path, content, lambda written: Oracle(written).self_test())
        return Oracle(path)

    def _release_checksums(self, component: Component, version: str) -> dict[str, str]:
        known = component, version
        if known not in self._checksums:
            content = self._fetch(self._asset_url(component.repo, component.tag(version),
                                                  component.checksums(version)))
            lines = (line.split() for line in (content or b"").decode(errors="replace").splitlines())
            self._checksums[known] = {fields[1].removeprefix("*"): fields[0] for fields in lines if len(fields) == 2}
        return self._checksums[known]

    @staticmethod
    def _asset_url(repo: str, tag: str, name: str) -> str:
        return f"{RELEASES}/{repo}/releases/download/{tag}/{name}"


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _write_atomically(path: Path, content: bytes, check: Callable[[Path], None] = lambda written: None) -> None:
    """Writes an executable file that appears under its final name only once it is complete and `check` accepts it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f"{path.name}.{os.getpid()}.partial")
    try:
        partial.write_bytes(content)
        partial.chmod(0o755)
        check(partial)
        os.replace(partial, path)
    finally:
        partial.unlink(missing_ok=True)


def _decompress(archive: Path) -> bytes:
    try:
        from compression import zstd
    except ImportError:  # Python older than 3.14
        if shutil.which("zstd") is None:
            raise ComposeError("missing-tool", "Reading a release archive takes Python 3.14 or the zstd command.",
                               tool="zstd") from None
        result = subprocess.run(["zstd", "-dcq", str(archive)], capture_output=True)
        if result.returncode != 0:
            raise ComposeError("bad-archive", f"{archive.name} is not a zstd archive.", archive=archive.name) from None
        return result.stdout
    try:
        return zstd.decompress(archive.read_bytes())
    except zstd.ZstdError as error:
        raise ComposeError("bad-archive", f"{archive.name} is not a zstd archive.", archive=archive.name) from error


def extract(archive: Path, destination: Path) -> None:
    """Unpacks a .tar.zst. Anything that would land or point outside `destination` is refused."""
    try:
        with tarfile.open(fileobj=io.BytesIO(_decompress(archive))) as content:
            content.extractall(destination, filter="data")
    except (tarfile.TarError, OSError) as error:
        raise ComposeError("bad-archive", f"{archive.name} could not be unpacked: {error}",
                           archive=archive.name) from error
