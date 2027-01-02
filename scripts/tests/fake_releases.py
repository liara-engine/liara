"""Releases held in memory: what GitHub would serve, as a table from URL to bytes."""
import hashlib
import io
import json
import subprocess
import tarfile

import compose

# Behaves as `liara_launcher --smoke` does, as far as the composition tool can see.
LAUNCHER_SCRIPT = """#!/bin/sh
echo "Hello from the Liara launcher!"
echo "Launcher version: {version} (0x0)"
echo "ABI version:      {abi} (0x0)"
echo "search path: [$LD_LIBRARY_PATH]"
if [ ! -e "$(dirname "$0")/libliara_core.so" ]; then
    echo "Error: could not open libliara_core.so"
    exit 1
fi
echo "Modules resolved at run time."
"""


def compress(data: bytes) -> bytes:
    try:
        from compression import zstd
        return zstd.compress(data)
    except ImportError:
        return subprocess.run(["zstd", "-qc"], input=data, capture_output=True, check=True).stdout


def pack(members: dict[str, bytes | str]) -> bytes:
    """A .tar.zst of `members`. Bytes make a file, a string makes a symlink to it."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, content in members.items():
            member = tarfile.TarInfo(name)
            if isinstance(content, str):
                member.type = tarfile.SYMTYPE
                member.linkname = content
                archive.addfile(member)
            else:
                member.size = len(content)
                member.mode = 0o755
                archive.addfile(member, io.BytesIO(content))
    return compress(buffer.getvalue())


def library(key: str, version: str) -> dict[str, bytes | str]:
    """The files a module's archive holds: the library, its two symlinks, and things that are not for running."""
    name = f"libliara_{key}.so"
    return {
        f"./lib/{name}": f"{name}.0",
        f"./lib/{name}.0": f"{name}.{version}",
        f"./lib/{name}.{version}": f"{key} {version}".encode(),
        f"./lib/cmake/{key}Config.cmake": b"",
        f"./include/liara/{key}/config.h": b"",
        "./manifest.json": b"{}",
    }


class FakeReleases:
    """Callable as the `fetch` of compose: returns the bytes of a URL, or None as for a 404."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.requests: list[str] = []
        self._manifests: dict[str, dict] = {}

    def __call__(self, url: str) -> bytes | None:
        self.requests.append(url)
        return self.files.get(url)

    def archives_requested(self) -> list[str]:
        return [url for url in self.requests if url.endswith(".tar.zst")]

    def add_module(self, key: str, version: str, abi: str, members=None) -> None:
        component = compose.module_component(f"liara-{key}")
        self._manifest(component.repo)["versions"][version] = abi
        self._publish(component, version, pack(library(key, version) if members is None else members))

    def add_launcher(self, version: str, abi: str, script: str = LAUNCHER_SCRIPT) -> None:
        launchers = self._manifest("liara").setdefault("artifacts", {}).setdefault("launcher", {"versions": {}})
        launchers["versions"][version] = abi
        content = script.replace("{version}", version).replace("{abi}", abi).encode()
        self._publish(compose.LAUNCHER, version, pack({"./bin/liara_launcher": content, "./manifest.json": b"{}"}))

    def add_oracle(self, version: str, content: bytes) -> None:
        manifest = self._manifest("liara-interfaces")
        manifest["versions"][version] = {}
        manifest["metadata"] = {"latest": version}
        self._write("liara-interfaces")
        self.files[f"{compose.RELEASES}/liara-interfaces/releases/download/v{version}/liara_abi_oracle"] = content

    def url(self, component: compose.Component, version: str, name: str) -> str:
        return f"{compose.RELEASES}/{component.repo}/releases/download/{component.tag(version)}/{name}"

    def _publish(self, component: compose.Component, version: str, content: bytes) -> None:
        self._write(component.repo)
        name = component.archive(version, "clang")
        self.files[self.url(component, version, name)] = content
        self.files[self.url(component, version, component.checksums(version))] = (
            f"{hashlib.sha256(content).hexdigest()}  {name}\n".encode())

    def _manifest(self, repo: str) -> dict:
        return self._manifests.setdefault(repo, {"manifest_version": 2, "versions": {"dev": "dev"}})

    def _write(self, repo: str) -> None:
        self.files[f"{compose.RAW}/{repo}/main/manifest.json"] = json.dumps(self._manifests[repo]).encode()
