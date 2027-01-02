"""Composes a runnable set of released binaries: a launcher, and the modules it loads at run time.

This is the logic of `liara.py compose`. It neither prints nor exits, so that another front end can drive it: failures
raise ComposeError, and everything else is in the values returned.
"""
import hashlib
import http.client
import io
import json
import os
import platform
import re
import shutil
import subprocess
import tarfile
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

RAW = "https://raw.githubusercontent.com/liara-engine"
RELEASES = "https://github.com/liara-engine"
INTERFACES_REPO = "liara-interfaces"
ORACLE_NAME = "liara_abi_oracle"

DOWNLOAD_TIMEOUT_SECONDS = 30
ORACLE_TIMEOUT_SECONDS = 10
LAUNCHER_TIMEOUT_SECONDS = 30

FORMAT_VERSION = 1
DEFAULT_TOOLCHAIN = "clang"
LAUNCHER_FILE = "liara_launcher"
RECORD_FILE = "composition.json"

VERSION_PATTERN = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:-alpha\.([1-9]\d*))?", re.ASCII)
# The length stays clear of the 255 bytes a file system allows.
NAME_PATTERN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]{0,199}")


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
    """What the caller asks for. Anything left out is chosen by `resolve`.

    `update` names an existing composition to bring forward. It excludes the fields that choose versions, the launcher
    and the toolchain, all of which come from that composition.
    """

    abi: str | None = None
    modules: Mapping[str, str] = field(default_factory=dict)
    launcher_version: str | None = None
    launcher_path: Path | None = None
    toolchain: str | None = None
    name: str | None = None
    update: str | None = None
    ignore_compatibility: bool = False
    dry_run: bool = False
    smoke: bool = True


@dataclass(frozen=True)
class LocalLauncher:
    path: Path
    version: str
    abi: str


@dataclass(frozen=True)
class Composition:
    """A set made earlier, read back from its record. `local` is its launcher, when that came from no release."""

    name: str
    path: Path
    status: str
    toolchain: str
    target_abi: str
    versions: Mapping[str, str]
    abis: Mapping[str, tuple[str, ...]]
    local: LocalLauncher | None = None


@dataclass(frozen=True)
class Catalog:
    """What the manifests declare. `components` starts with the launcher, and `versions` is indexed by key."""

    latest_abi: str
    abis: tuple[str, ...]
    components: tuple[Component, ...]
    versions: Mapping[str, Mapping[str, tuple[str, ...]]]


@dataclass(frozen=True)
class Entry:
    """One line of the verdict. `status` is ok, overridden, incompatible, missing or left-out.

    An overridden module is incompatible according to its manifest, and in the set because the caller ignores that.
    """

    key: str
    version: str | None
    abis: tuple[str, ...]
    status: str
    note: str = ""

    @property
    def included(self) -> bool:
        return self.status in ("ok", "overridden")


@dataclass(frozen=True)
class Resolution:
    """A set of versions and its verdict. `target_origin` is given, launcher, modules, latest or update."""

    target_abi: str
    target_origin: str
    entries: tuple[Entry, ...]
    notes: tuple[str, ...]
    suggested_abi: str | None

    @property
    def ok(self) -> bool:
        return all(entry.included or entry.status == "left-out" for entry in self.entries)

    @property
    def overridden(self) -> bool:
        return any(entry.status == "overridden" for entry in self.entries)

    def versions(self) -> dict[str, str]:
        """The version of each component in the set."""
        return {entry.key: entry.version for entry in self.entries if entry.included}


class _Resolver:
    def __init__(self, request: Request, catalog: Catalog, provides: Callable[[str, str], bool],
                 is_published: Callable[[Component, str], bool], local: LocalLauncher | None,
                 current: Composition | None):
        self._request = request
        self._catalog = catalog
        self._provides = provides
        self._is_published = is_published
        self._local = local
        self._current = current

    def run(self) -> Resolution:
        if self._current is not None:
            return self._update(self._current.target_abi)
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

    def _update(self, abi: str) -> Resolution:
        """The newest set on an ABI that provides `abi`, which is what makes an ABI free of breaking changes for it."""
        latest = self._catalog.latest_abi
        targets = [abi]
        if self._local is None:
            targets += [newer for newer in self._catalog.abis if version_key(abi) < version_key(newer) <=
                        version_key(latest) and self._provides(newer, abi)]
        attempts = []
        for target in sorted(targets, key=version_key, reverse=True):
            attempts.append(self._solve(target, "update"))
            if attempts[-1].ok:
                break
        found = attempts[-1] if attempts[-1].ok else attempts[0]
        if version_key(latest) > version_key(abi) and not self._provides(latest, abi):
            note = f"ABI {latest} breaks ABI {abi}, so the update stays below it. Compose a new set to use it."
            return replace(found, notes=(*found.notes, note))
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
            note = f"local: {self._local.path}" if self._current is None else "local, kept from the set"
            return Entry(LAUNCHER.key, self._local.version, (self._local.abi,), "ok", note)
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
        if self._request.modules and not self._request.ignore_compatibility:
            declared = [abi for key, version in self._request.modules.items()
                        for abi in self._catalog.versions[key][version]]
            return max(declared, key=version_key), "modules"
        return self._catalog.latest_abi, "latest"

    def _provided_by(self, abi: str, required: Iterable[str]) -> str | None:
        """The newest of `required` that `abi` provides."""
        return next((candidate for candidate in sorted(required, key=version_key, reverse=True)
                     if self._provides(abi, candidate)), None)

    def _newest_first(self, key: str) -> list[tuple[str, tuple[str, ...]]]:
        """The versions that can be chosen. An update never goes back to an older one."""
        versions = self._catalog.versions[key].items()
        if self._current is not None and key in self._current.versions:
            oldest = version_key(self._current.versions[key])
            versions = [item for item in versions if version_key(item[0]) >= oldest]
        return sorted(versions, key=lambda item: version_key(item[0]), reverse=True)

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
        refused = "overridden" if self._request.ignore_compatibility else "incompatible"
        refusal = f"does not provide ABI {required}"
        given = self._request.modules.get(key)
        if given is not None:
            abis = self._catalog.versions[key][given]
            if any(self._provides(abi, required) for abi in abis):
                return Entry(key, given, abis, "ok")
            return Entry(key, given, abis, refused, refusal)

        candidates = self._newest_first(key)
        compatible = [(version, abis) for version, abis in candidates
                      if any(self._provides(abi, required) for abi in abis)]
        for version, abis in compatible:
            if self._has_archive(component, version, notes):
                return Entry(key, version, abis, "ok")

        if self._current is not None and key in self._current.versions:
            return Entry(key, self._current.versions[key], self._current.abis.get(key, ()), refused, refusal)
        if not any(self._is_published(component, version) for version, _ in candidates):
            # A manifest names a version before its release exists, so this is what a new module looks like. If the
            # launcher does need it, the smoke run says so.
            return Entry(key, None, (), "left-out", f"no {self._request.toolchain} archive was ever released")
        if not compatible and all(version_key(abi) > version_key(target) for _, abis in candidates for abi in abis):
            return Entry(key, None, (), "left-out", f"did not exist yet at ABI {target}")
        version, abis = next(item for item in candidates if self._is_published(component, item[0]))
        return Entry(key, version, abis, refused, refusal)

    def _has_archive(self, component: Component, version: str, notes: dict[str, None]) -> bool:
        if self._is_published(component, version):
            return True
        notes[f"{component.key} {version} was skipped: its release has no {self._request.toolchain} archive."] = None
        return False


def resolve(request: Request, catalog: Catalog, provides: Callable[[str, str], bool],
            is_published: Callable[[Component, str], bool], local: LocalLauncher | None = None,
            current: Composition | None = None) -> Resolution:
    """Chooses a version for everything `request` leaves open, and checks the ones it gives.

    The launcher sets the requirement, as it does when it runs: each module's ABI has to provide the launcher's.
    `current` is the composition to update, if that is what the request is for.
    """
    return _Resolver(request, catalog, provides, is_published, local, current).run()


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
            raise ComposeError("no-manifest", f"{repo} has no manifest.json on its main branch.", repo=repo)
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
        if path.is_file():
            try:
                Oracle(path).self_test()
                return Oracle(path)
            except ComposeError:
                pass  # Damaged since it was cached: download it again.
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


# --- Running a launcher ------------------------------------------------------
@dataclass(frozen=True)
class Smoke:
    passed: bool
    output: str


def _run_launcher(launcher: Path) -> Smoke:
    """Runs `launcher --smoke` against the modules beside it, and no others.

    LD_LIBRARY_PATH is searched before the launcher's own $ORIGIN, so it would bring modules from elsewhere.
    """
    environment = {name: value for name, value in os.environ.items() if name != "LD_LIBRARY_PATH"}
    try:
        result = subprocess.run([str(launcher), "--smoke"], cwd=launcher.parent, env=environment,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                                timeout=LAUNCHER_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return Smoke(False, f"No answer after {LAUNCHER_TIMEOUT_SECONDS} seconds.")
    except OSError as error:
        return Smoke(False, str(error))
    return Smoke(result.returncode == 0, result.stdout)


def inspect_launcher(path: Path) -> LocalLauncher:
    """Reads the version and the ABI of a local launcher, by running a copy of it with no module beside it."""
    if not path.is_file():
        raise ComposeError("launcher-not-found", f"There is no launcher at {path}.", path=str(path))
    with tempfile.TemporaryDirectory(prefix="liara-compose-") as alone:
        output = _run_launcher(Path(shutil.copy(path, Path(alone) / LAUNCHER_FILE))).output

    version = re.search(r"^Launcher version:\s+(\S+)", output, re.MULTILINE)
    abi = re.search(r"^ABI version:\s+(\S+)", output, re.MULTILINE)
    if version is None or abi is None:
        reason = (output.strip().splitlines() or ["it printed nothing"])[-1]
        raise ComposeError("not-a-runtime-launcher", f"{path} did not start on its own, which a launcher built with a "
                           f"-runtime preset does: {reason}", path=str(path), output=output)
    if "Modules linked at build time." in output:
        raise ComposeError("not-a-runtime-launcher", f"{path} does not load its modules at run time. Build it with a "
                           "-runtime preset, such as linux-release-clang-runtime.", path=str(path), output=output)
    version_key(abi[1])
    return LocalLauncher(path, version[1], abi[1])


# --- Composing ---------------------------------------------------------------
@dataclass(frozen=True)
class Outcome:
    """What came out of a request. `status` is composed, up-to-date, dry-run, incompatible or smoke-failed.

    `archives` gives the file name and the SHA-256 of each archive used, by component key. `updated_from` gives the
    versions before an update, by component key too.
    """

    status: str
    toolchain: str
    resolution: Resolution
    path: Path | None = None
    smoke: Smoke | None = None
    archives: Mapping[str, tuple[str, str]] = field(default_factory=dict)
    updated_from: Mapping[str, str] | None = None

    def to_json(self) -> dict:
        components = []
        for entry in self.resolution.entries:
            archive, sha256 = self.archives.get(entry.key, (None, None))
            components.append({"key": entry.key, "version": entry.version, "abi": list(entry.abis),
                               "status": entry.status, "note": entry.note, "archive": archive, "sha256": sha256})
        return {
            "format_version": FORMAT_VERSION,
            "status": self.status,
            "target_abi": self.resolution.target_abi,
            "target_origin": self.resolution.target_origin,
            "toolchain": self.toolchain,
            "components": components,
            "notes": list(self.resolution.notes),
            "suggested_abi": self.resolution.suggested_abi,
            "updated_from": None if self.updated_from is None else dict(self.updated_from),
            "path": None if self.path is None else str(self.path),
            "smoke": None if self.smoke is None else {"passed": self.smoke.passed, "output": self.smoke.output},
        }


def compose(request: Request, module_repos: Sequence[str], root: Path, fetch: Fetch = http_fetch,
            progress: Callable[[str], None] = lambda message: None) -> Outcome:
    """Chooses versions, checks them, and assembles them in a directory of `root` from which the launcher runs."""
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        raise ComposeError("unsupported-host", "Composing released modules works on Linux x86-64 only for now.",
                           system=platform.system(), machine=platform.machine())
    if request.name is not None and NAME_PATTERN.fullmatch(request.name) is None:
        raise ComposeError("bad-name", f"'{request.name}' cannot name a composition: use letters, digits and _.+- "
                           "only, 200 at most, starting with a letter, a digit or _.", name=request.name)
    if request.update is not None and (request.abi, request.launcher_version, request.launcher_path, request.toolchain,
                                       *request.modules) != (None, None, None, None):
        raise ComposeError("conflicting-request", "An update chooses the versions itself, and keeps the launcher's "
                           "origin and the toolchain of the set. To choose them, compose a new set.")
    try:
        return _compose(request, module_repos, root, fetch, progress)
    except OSError as error:
        raise ComposeError("file-system", f"Could not compose into {root}: {error}", path=str(root)) from error


def _compose(request: Request, module_repos: Sequence[str], root: Path, fetch: Fetch,
             progress: Callable[[str], None]) -> Outcome:
    current = None if request.update is None else read_composition(root, request.update)
    request = replace(request, toolchain=current.toolchain if current else request.toolchain or DEFAULT_TOOLCHAIN)
    store = Store(root / ".cache", request.toolchain, fetch)
    progress("Reading the manifests")
    catalog = _read_catalog(store, module_repos)
    progress(f"Checking compatibility with the oracle of ABI {catalog.latest_abi}")
    oracle = store.oracle(catalog.latest_abi)
    local = current.local if current else None
    if request.launcher_path is not None:
        local = inspect_launcher(request.launcher_path)
    resolution = resolve(request, catalog, oracle.provides, store.is_published, local, current)
    before = current.versions if current else None
    if not resolution.ok:
        return Outcome("incompatible", request.toolchain, resolution, updated_from=before)
    if current and current.status == "composed" and resolution.versions() == before:
        return Outcome("up-to-date", request.toolchain, resolution, current.path, updated_from=before)
    if request.dry_run:
        return Outcome("dry-run", request.toolchain, resolution, updated_from=before)
    return _assemble(request, catalog, resolution, local, current, store, root, progress)


def read_composition(root: Path, name: str) -> Composition:
    """The composition of that name in `root`, from the record it was given when it was made."""
    record = root / name / RECORD_FILE
    if NAME_PATTERN.fullmatch(name) is None or not record.is_file():
        raise ComposeError("unknown-composition", f"There is no composition named '{name}' in {root}.", name=name)
    try:
        document = json.loads(record.read_bytes())
        if document["format_version"] != FORMAT_VERSION:
            raise ValueError(f"format {document['format_version']} is not supported")
        toolchain, target_abi, status = document["toolchain"], document["target_abi"], document["status"]
        kept = {line["key"]: line for line in document["components"] if line["version"] is not None}
        versions = {key: line["version"] for key, line in kept.items()}
        abis = {key: tuple(line["abi"]) for key, line in kept.items()}
        for version in (target_abi, *versions.values(), *(abi for declared in abis.values() for abi in declared)):
            version_key(version)
        if not isinstance(toolchain, str):
            raise ValueError("it names no toolchain")
        launcher = kept[LAUNCHER.key]
        local = None
        if launcher["archive"] is None:
            local = LocalLauncher(record.parent / LAUNCHER_FILE, launcher["version"], abis[LAUNCHER.key][0])
    except (ValueError, LookupError, TypeError, ComposeError) as error:
        raise ComposeError("bad-composition", f"{record} cannot be read ({error}). Compose the set again.",
                           path=str(record)) from error
    return Composition(name, record.parent, status, toolchain, target_abi, versions, abis, local)


def _read_catalog(store: Store, module_repos: Sequence[str]) -> Catalog:
    interfaces = store.manifest(INTERFACES_REPO)
    latest = interfaces.get("metadata", {}).get("latest")
    if latest is None:
        raise ComposeError("bad-manifest", f"The manifest of {INTERFACES_REPO} names no latest version.",
                           repo=INTERFACES_REPO)
    components = (LAUNCHER, *(module_component(repo) for repo in module_repos))
    versions = {}
    for component in components:
        try:
            versions[component.key] = read_versions(store.manifest(component.repo), component)
        except ComposeError as error:
            # A module listed before its repository has anything to release.
            if error.code != "no-manifest" or component == LAUNCHER:
                raise
            versions[component.key] = {}
    return Catalog(latest, tuple(version for version in interfaces.get("versions", {}) if version != "dev"),
                   components, versions)


def _default_name(versions: Mapping[str, str], local: LocalLauncher | None, toolchain: str) -> str:
    parts = [f"{key}-{'local' if key == LAUNCHER.key and local is not None else version}"
             for key, version in versions.items()]
    return "_".join([*parts, toolchain])


def _name(request: Request, versions: Mapping[str, str], local: LocalLauncher | None,
          current: Composition | None) -> str:
    """An update keeps a name somebody chose. A name made of the versions would become false, so it is made again."""
    if request.name is not None:
        return request.name
    if current is not None and current.name != _default_name(current.versions, current.local, current.toolchain):
        return current.name
    return _default_name(versions, local, request.toolchain)


def _assemble(request: Request, catalog: Catalog, resolution: Resolution, local: LocalLauncher | None,
              current: Composition | None, store: Store, root: Path, progress: Callable[[str], None]) -> Outcome:
    versions = resolution.versions()
    final = root / _name(request, versions, local, current)
    if os.path.lexists(final) and not (final / RECORD_FILE).is_file():
        raise ComposeError("not-a-composition", f"{final} exists and was not made by this tool. Remove it, or choose "
                           "another name.", path=str(final))

    archives = {}
    root.mkdir(parents=True, exist_ok=True)
    # Inside root, so that the last step is a rename on one filesystem.
    with tempfile.TemporaryDirectory(prefix=".composing-", dir=root) as temporary:
        assembled = Path(temporary) / "set"
        assembled.mkdir()
        for component in catalog.components:
            if component.key not in versions:
                continue
            if component == LAUNCHER and local is not None:
                shutil.copy(local.path, assembled / LAUNCHER_FILE)
                continue
            progress(f"Fetching {component.key} {versions[component.key]}")
            archive, sha256 = store.archive(component, versions[component.key])
            archives[component.key] = archive.name, sha256
            unpacked = Path(temporary) / component.key
            extract(archive, unpacked)
            _take_binaries(component, unpacked, assembled, archive.name)

        smoke = None
        if request.smoke:
            progress("Running the launcher with --smoke")
            smoke = _run_launcher(assembled / LAUNCHER_FILE)
        status = "composed" if smoke is None or smoke.passed else "smoke-failed"
        before = None if current is None else current.versions
        if current is not None and status == "smoke-failed":
            # The set that worked stays as it is, and this one goes away with the temporary directory.
            return Outcome(status, request.toolchain, resolution, None, smoke, archives, before)
        outcome = Outcome(status, request.toolchain, resolution, final, smoke, archives, before)
        (assembled / RECORD_FILE).write_text(json.dumps(outcome.to_json(), indent=2) + "\n", encoding="utf-8")

        if final.exists():
            final.rename(Path(temporary) / "previous")
        assembled.rename(final)
    return outcome


def _take_binaries(component: Component, unpacked: Path, assembled: Path, archive: str) -> None:
    """Copies what runs out of an unpacked archive: the launcher, or a module's library and its symlinks."""
    if component == LAUNCHER:
        wanted, files = LAUNCHER_FILE, [unpacked / "bin" / LAUNCHER_FILE]
    else:
        wanted, files = f"libliara_{component.key}.so", sorted(unpacked.glob("lib/*.so*"))
    if not (files and any(file.name == wanted and file.is_file() for file in files)):
        raise ComposeError("bad-archive", f"{archive} does not contain {wanted}.", archive=archive)
    for file in files:
        shutil.copy2(file, assembled / file.name, follow_symlinks=False)
