#!/usr/bin/env python3
import sys
import os
import platform
import subprocess
import shutil
import json
import argparse
import tempfile
import re
import hashlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import compose

# --- Configuration -----------------------------------------------------------
MODULES = ["liara-interfaces", "liara-core", "liara-platform", "liara-renderer"]
# Where `compose` puts the sets it assembles, and its cache.
COMPOSED_DIR = Path(__file__).resolve().parent.parent / "workspace" / "composed"
# The line in CMakePresets.json.template that the per-module cache variables are generated over.
PRESET_MODULE_FLAGS_PLACEHOLDER = '"__LIARA_MODULE_FLAGS__": "GENERATED",'
PRESET_LINUX_TRIPLET = '        "VCPKG_TARGET_TRIPLET": "x64-linux"'

DEFAULT_CONFIGURE_PRESETS = {
    "Linux": "linux-debug-clang",
    "Windows": "windows"
}

DEFAULT_PRESETS = {
    "Linux": "linux-debug-clang",
    "Windows": "windows-release"
}

# --- Terminal Colors ---------------------------------------------------------
class Term:
    GREEN = '\033[92m' if os.name == 'posix' or os.getenv('ANSICON') else ''
    YELLOW = '\033[93m' if os.name == 'posix' or os.getenv('ANSICON') else ''
    RED = '\033[91m' if os.name == 'posix' or os.getenv('ANSICON') else ''
    BOLD = '\033[1m' if os.name == 'posix' or os.getenv('ANSICON') else ''
    RESET = '\033[0m' if os.name == 'posix' or os.getenv('ANSICON') else ''

def info(msg):  print(f"\n{Term.BOLD}==> {msg}{Term.RESET}")
def ok(msg):    print(f"  [{Term.GREEN}OK{Term.RESET}] {msg}")
def warn(msg):  print(f"  [{Term.YELLOW}WARN{Term.RESET}] {msg}")
def fatal(msg):
    print(f"  [{Term.RED}FAIL{Term.RESET}] {msg}", file=sys.stderr)
    sys.exit(1)

# --- Command Execution Utilities ---------------------------------------------
def run_cmd(args, cwd=None, capture=False, env=None):
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    try:
        res = subprocess.run(args, cwd=cwd, capture_output=capture, text=True, check=True, env=merged_env)
        return res.returncode, res.stdout
    except subprocess.CalledProcessError as e:
        return e.returncode, e.stdout if capture else ""
    except FileNotFoundError:
        return -1, ""

def has_tool(name):
    return shutil.which(name) is not None

def get_tool_version(args):
    code, out = run_cmd(args, capture=True)
    if code != 0 or not out:
        return None
    import re
    match = re.search(r'(\d+(\.\d+)+)', out)
    return match.group(1) if match else None

# The major of clang-format and clang-tidy CI runs: reusable-lint.yml in liara-engine/.github installs both as 20.
# Another major can judge the same source differently: clang-format 23 lays out a struct with one member on a single
# line, and clang-tidy 23 misses a redundant expression 20 reports. A local check run with it would pass code CI
# rejects, or the reverse.
CI_CLANG_TOOLS_MAJOR = 20

def tool_major(cmd):
    version = get_tool_version(cmd + ["--version"])
    return int(version.split(".")[0]) if version else None

def resolve_clang_tool(name):
    """The command running CI's major of clang-format or clang-tidy, else the local one with a warning, else None.

    Tried in order: <name>-<major> (the Debian and Ubuntu name), a <name> whose major matches, then the PyPI build
    of that major through uvx, which needs no system package.
    """
    for candidate in (f"{name}-{CI_CLANG_TOOLS_MAJOR}", name):
        if has_tool(candidate) and tool_major([candidate]) == CI_CLANG_TOOLS_MAJOR:
            return [candidate]
    if has_tool("uvx"):
        cmd = ["uvx", "--quiet", "--from", f"{name}=={CI_CLANG_TOOLS_MAJOR}.*", name]
        if tool_major(cmd) == CI_CLANG_TOOLS_MAJOR:
            return cmd
    if has_tool(name):
        warn(f"{name} {CI_CLANG_TOOLS_MAJOR}, the version CI uses, was found neither as "
             f"{name}-{CI_CLANG_TOOLS_MAJOR} nor through uvx; using {name} {tool_major([name])}, "
             f"whose verdict may differ from CI's.")
        return [name]
    return None

def version_ge(actual, minimum):
    from sys import version_info
    actual_parts = [int(x) for x in actual.split('.')]
    min_parts = [int(x) for x in minimum.split('.')]
    return actual_parts >= min_parts

# --- Source Discovery -----------------------------------------

def collect_sources(workspace_path):
    repos = [Path(__file__).resolve().parent.parent]
    if workspace_path.exists():
        repos += [item for item in sorted(workspace_path.iterdir())
                  if item.is_dir() and (item / ".git").exists()]

    sources = []
    seen = set()
    for repo in repos:
        code, out = run_cmd(
            ["git", "-C", str(repo), "ls-files", "--cached", "--others", "--exclude-standard",
             "--", "*.h", "*.hpp", "*.c", "*.cc", "*.cpp", "*.cxx"],
            capture=True
        )
        if code != 0 or not out:
            continue
        for line in out.splitlines():
            line = line.strip()
            if not line:
                continue
            path = str(repo / line)
            if path not in seen:
                seen.add(path)
                sources.append(path)
    return sources

# --- Build Layout Resolution ----------------------------------
def resolve_build_layout(workspace: Path, build_preset: str) -> tuple[Path, str | None]:
    """Return (build directory, configuration subdirectory or None).

    The configuration is read from the build preset rather than inferred from its name
    """
    presets_path = workspace / "CMakePresets.json"
    configure_preset, configuration = build_preset, None
    try:
        presets = json.loads(presets_path.read_text(encoding="utf-8"))
        for entry in presets.get("buildPresets", []):
            if entry.get("name") == build_preset:
                configure_preset = entry.get("configurePreset", build_preset)
                configuration = entry.get("configuration")
                break
    except (OSError, json.JSONDecodeError) as exc:
        warn(f"Could not read {presets_path}: {exc}. Falling back to preset name.")

    return workspace / "build" / configure_preset, configuration

# --- Preset Generation ----------------------------------------
def module_flag_name(module: str) -> str:
    """Return the cache-variable infix a module declares its options under.

    `liara-renderer` names its options LIARA_RENDERER_BUILD_TESTS and LIARA_RENDERER_INSTALL, so the
    infix is the repository name without its `liara-` prefix. That spelling is the same one the ABI
    namespace uses, which is what keeps this derivable rather than a table to maintain.
    """
    return module.removeprefix("liara-").upper().replace("-", "_")

def render_module_flags(modules, indent: int = 8) -> str:
    """Render the BUILD_TESTS and INSTALL cache variables for `modules`, as preset JSON lines.

    The first line carries no indentation: it inherits the placeholder's own.
    """
    names = [module_flag_name(m) for m in modules]
    lines = ([f'"LIARA_{n}_BUILD_TESTS": "ON",' for n in names]
             + [f'"LIARA_{n}_INSTALL": "ON",' for n in names])
    return ("\n" + " " * indent).join(lines)

# --- Verification Logic ------------------------------------------------------

def do_verify(args):
    print(f"{Term.BOLD}Liara Engine - Environment Verification{Term.RESET}")
    is_windows = (platform.system() == "Windows")

    def check_req(name, min_ver=None, ver_args=None):
        if not has_tool(name):
            fatal(f"{name}: not found")
        if min_ver and ver_args:
            ver = get_tool_version(ver_args)
            if not ver:
                warn(f"{name}: found, but version could not be parsed")
            elif version_ge(ver, min_ver):
                ok(f"{name}: {ver} (>= {min_ver})")
            else:
                fatal(f"{name}: {ver} is older than required {min_ver}")
        else:
            ok(f"{name}: found")

    def check_optional(name, min_ver=None, ver_args=None):
        if not has_tool(name):
            warn(f"{name}: not found (optional, but recommended)")
            return
        if min_ver and ver_args:
            ver = get_tool_version(ver_args)
            if not ver:
                warn(f"{name}: found, but version could not be parsed")
            elif version_ge(ver, min_ver):
                ok(f"{name} (optional): {ver} (>= {min_ver})")
            else:
                warn(f"{name} (optional): {ver} is older than recommended {min_ver}")
        else:
            ok(f"{name} (optional): found")

    # 1. Core Tools
    info("Core Tools:")
    check_req("git")
    check_req("cmake", "3.29", ["cmake", "--version"])
    if not is_windows:
        check_req("ninja")

    # 2. Compilers
    info("Compilers:")
    has_compiler = False
    if is_windows:
        vswhere = Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)")) / "Microsoft Visual Studio/Installer/vswhere.exe"
        if vswhere.exists():
            code, out = run_cmd([str(vswhere), "-latest", "-version", "[17.6,19.0)", "-requires", "Microsoft.VisualStudio.Component.VC.Tools.x86.x64", "-property", "installationPath"], capture=True)
            if code == 0 and out.strip():
                ok(f"Visual Studio 2022 (17.6+) C++ Tools found at: {out.strip()}")
                has_compiler = True
            else:
                warn("Visual Studio 2022 (17.6+) with C++ workload not found.")
        else:
            warn("vswhere.exe not found.")
    else:
        if has_tool("g++"):
            ver = get_tool_version(["g++", "--version"])
            if ver and version_ge(ver, "14.0"):
                ok(f"g++: {ver} (>= 14)")
                has_compiler = True
            else:
                warn(f"g++: {ver} is older than 14")
        if has_tool("clang++"):
            ver = get_tool_version(["clang++", "--version"])
            if ver and version_ge(ver, "20.0"):
                ok(f"clang++: {ver} (>= 20)")
                has_compiler = True
            else:
                warn(f"clang++: {ver} is older than 20")

    if not has_compiler:
        fatal("No supported C++ compiler found!")

    # 3. vcpkg
    info("vcpkg:")
    vcpkg_root = os.environ.get("VCPKG_ROOT")
    if not vcpkg_root:
        fatal("VCPKG_ROOT env var is not set.")
    vcpkg_path = Path(vcpkg_root)
    if not (vcpkg_path / "scripts/buildsystems/vcpkg.cmake").exists():
        fatal(f"VCPKG_ROOT does not point to a valid vcpkg checkout: {vcpkg_root}")
    ok(f"VCPKG_ROOT: {vcpkg_root}")

    # 4. Vulkan
    info("Vulkan SDK:")
    # The SDK is for the validation layer. glslc is not checked: the build takes it from vcpkg (ADR 0017).
    if is_windows and not os.environ.get("VULKAN_SDK"):
        fatal("VULKAN_SDK environment variable is not set.")
    if has_tool("vulkaninfo"):
        code, out = run_cmd(["vulkaninfo", "--summary"], capture=True)
        if code != 0:
            warn("vulkaninfo failed to query the drivers. The toolchain is usable, but running the engine will not work until the GPU drivers are fixed.")
        elif "apiVersion" in out or "Vulkan Instance Version" in out:
            ok("Vulkan 1.3+ support confirmed by vulkaninfo")
        else:
            warn("vulkaninfo summary output format unexpected.")
    else:
        warn("vulkaninfo not found. Skipping the runtime Vulkan check: the toolchain can still build the project, but nothing verifies that this machine can run it. Install vulkan-tools to enable the check.")

    # 5. Optional tools
    if args.optional:
        info("Optional Development Tools:")

        check_optional("clang-format", "20.0", ["clang-format", "--version"])
        check_optional("clang-tidy", "20.0", ["clang-tidy", "--version"])

        if not is_windows:
            check_optional("mold", None, ["mold", "--version"])
            check_optional("cargo", None, ["cargo", "--version"])
            check_optional("zig", None, ["zig", "version"])
            check_optional("ccache", None, ["ccache", "--version"])
        else:
            check_optional("cargo", None, ["cargo", "--version"])
            check_optional("zig", None, ["zig", "version"])
            check_optional("ccache", None, ["ccache", "--version"])
            check_optional("sccache", None, ["sccache", "--version"])

    # 6. Smoke Test
    info("CMake Smoke Test:")
    with tempfile.TemporaryDirectory(prefix="liara-smoke-") as tmpdir:
        tmp_path = Path(tmpdir)
        (tmp_path / "CMakeLists.txt").write_text(
            "cmake_minimum_required(VERSION 3.29)\n"
            "project(liara_smoke LANGUAGES CXX)\n"
            "set(CMAKE_CXX_STANDARD 20)\n"
            "add_executable(smoke main.cpp)\n"
        )
        (tmp_path / "main.cpp").write_text("int main() { return 0; }\n")

        gen = "Visual Studio 17 2022" if is_windows else "Ninja"
        code, _ = run_cmd(["cmake", "-S", str(tmp_path), "-B", str(tmp_path / "build"), "-G", gen], capture=True)
        if code == 0:
            code_b, _ = run_cmd(["cmake", "--build", str(tmp_path / "build"), "--config", "Release"], capture=True)
            if code_b == 0:
                ok("Trivial C++20 project configured and compiled successfully.")
            else:
                fatal("Smoke test compile failed.")
        else:
            fatal("Smoke test configuration failed.")

    print(f"\n{Term.BOLD}Verification Complete: {Term.GREEN}Environment is ready!{Term.RESET}")


def checkout_ref(module_dir, module, wanted):
    """Check out `wanted` (a branch, a tag or a commit) detached, in a clone that already exists."""
    info(f"Checking out {module} at {wanted}...")
    run_cmd(["git", "-C", str(module_dir), "fetch", "--tags", "origin", wanted])
    code, _ = run_cmd(["git", "-C", str(module_dir), "checkout", "--detach", "FETCH_HEAD"])
    if code != 0:
        fatal(f"Cannot check out {module} at {wanted}.")


def remote_has_branch(url, branch):
    """True when the repository at `url` has a branch named exactly `branch`."""
    code, _ = run_cmd(["git", "ls-remote", "--exit-code", "--heads", url, f"refs/heads/{branch}"], capture=True)
    return code == 0


def do_setup(args):
    script_dir = Path(__file__).resolve().parent
    meta_root = script_dir.parent
    workspace = meta_root / "workspace"
    workspace.mkdir(exist_ok=True)

    git_base = os.environ.get("LIARA_GIT_BASE")
    if not git_base:
        git_base = "git@github.com:liara-engine" if args.ssh else "https://github.com/liara-engine"

    # 1. Clone / Pull Modules
    refs = dict(item.split("=", 1) for item in args.ref)

    # A change crossing repositories uses one branch name in each of them. Checking every module out at that branch
    # when it exists is what lets CI build the pull requests of one change against each other.
    if args.sibling_branch:
        info(f"Resolving sibling branch {args.sibling_branch}...")
        for module in MODULES:
            if module in refs:
                ok(f"{module}: {refs[module]} (explicit --ref)")
            elif remote_has_branch(f"{git_base}/{module}.git", args.sibling_branch):
                refs[module] = args.sibling_branch
                ok(f"{module}: {args.sibling_branch} (sibling branch)")
            else:
                ok(f"{module}: no {args.sibling_branch} branch")

    for module in MODULES:
        module_dir = workspace / module
        wanted = refs.get(module)
        if (module_dir / ".git").exists():
            if args.no_pull:
                info(f"Skipping update for {module}")
            elif wanted:
                checkout_ref(module_dir, module, wanted)
            else:
                info(f"Pulling latest for {module}...")
                code, _ = run_cmd(["git", "-C", str(module_dir), "pull", "--ff-only"])
                if code != 0:
                    warn(f"Fast-forward pull failed for {module}. Left as-is.")
        else:
            # Clone first: a ref can only be fetched into a repository that exists.
            info(f"Cloning {module}...")
            code, _ = run_cmd(["git", "clone", f"{git_base}/{module}.git", str(module_dir)])
            if code != 0:
                fatal(f"Failed to clone {module}")
            if wanted:
                checkout_ref(module_dir, module, wanted)

    # 2. CMake Superbuild Generation
    info("Generating workspace CMakeLists.txt...")
    buildable = [m for m in MODULES if (workspace / m / "CMakeLists.txt").exists()]
    if not buildable:
        fatal("No buildable modules found.")

    # Everything below derives from `buildable`: the superbuild's add_subdirectory lines, the merged
    # vcpkg manifest, and the per-module preset flags. A module missing here is absent from the build
    # entirely and its tests are never built, which looks exactly like a run where they all passed.
    missing = [m for m in MODULES if m not in buildable]
    if missing:
        warn(f"No CMakeLists.txt found for: {', '.join(missing)}")
        warn("Those modules are left out of the superbuild, the merged vcpkg manifest and the preset "
             "flags, so their tests will not run. Re-run setup once they are cloned.")

    # Load the template and replace the placeholder with the actual module list
    cmake_template_path = script_dir / "CMakeLists.txt.template"
    if not cmake_template_path.exists():
        fatal(f"Missing CMakeLists.txt.template in {script_dir}")
    cmake_content = cmake_template_path.read_text(encoding="utf-8")
    module_lines = "\n".join(f"add_subdirectory({m})" for m in buildable)
    cmake_content = cmake_content.replace("# MODULES_PLACEHOLDER", module_lines)

    (workspace / "CMakeLists.txt").write_text(cmake_content, encoding="utf-8")

    # 3. Merge Manifest vcpkg
    info("Generating merged vcpkg.json...")
    merged_manifest = {
        "$comment": "GENERATED - Do not edit.",
        "name": "liara-workspace",
        "version-string": "0.0.0",
        "dependencies": [],
        "features": {}
    }

    seen_deps = {}
    for m in buildable:
        vcpkg_path = workspace / m / "vcpkg.json"
        if not vcpkg_path.exists():
            continue
        try:
            data = json.loads(vcpkg_path.read_text(encoding="utf-8"))
            for dep in data.get("dependencies", []):
                key = dep if isinstance(dep, str) else dep.get("name")
                seen_deps[key] = dep

            for f_name, f_body in data.get("features", {}).items():
                feat = merged_manifest["features"].setdefault(f_name, {"description": f_body.get("description", f_name), "dependencies": []})
                existing = {d if isinstance(d, str) else d.get("name") for d in feat["dependencies"]}
                for dep in f_body.get("dependencies", []):
                    key = dep if isinstance(dep, str) else dep.get("name")
                    if key not in existing:
                        feat["dependencies"].append(dep)
        except Exception as e:
            warn(f"Failed to parse vcpkg.json for {m}: {e}")

    merged_manifest["dependencies"] = [seen_deps[k] for k in sorted(seen_deps.keys())]
    if not merged_manifest["features"]:
        del merged_manifest["features"]

    (workspace / "vcpkg.json").write_text(json.dumps(merged_manifest, indent=2) + "\n", encoding="utf-8")

    configs = sorted(p for p in (workspace / m / "vcpkg-configuration.json" for m in MODULES) if p.is_file())
    if not configs:
        fatal("No vcpkg-configuration.json found in any module.")

    digests = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in configs}
    if len(set(digests.values())) > 1:
        # Picking one silently would mean some module builds against a baseline it never pinned,
        # and the resulting version skew would surface as a link error three steps later.
        detail = "\n".join(f"  {p.relative_to(workspace)}: {d[:12]}" for p, d in digests.items())
        fatal("Module repositories pin different vcpkg baselines:\n" + detail +
              "\nReconcile them before setting up the workspace.")

    shutil.copy2(configs[0], workspace / "vcpkg-configuration.json")

    # 4. Generate CMakePresets.json
    info("Generating CMakePresets.json...")
    presets_template = (script_dir / "CMakePresets.json.template")
    if not presets_template.exists():
        fatal(f"Missing CMakePresets.json.template in {script_dir}")
    presets_content = presets_template.read_text(encoding="utf-8")
    if PRESET_MODULE_FLAGS_PLACEHOLDER not in presets_content:
        # Without the placeholder the presets carry no per-module flags at all, and CMake then falls
        # back to each module's own default, which is OFF for a module built as a subproject. Nothing
        # fails: the modules build and their tests are silently not built. Refuse instead.
        fatal(f"{presets_template.name} no longer contains {PRESET_MODULE_FLAGS_PLACEHOLDER!r}.\n"
              "That line is where the per-module BUILD_TESTS and INSTALL flags are generated; without "
              "it the workspace would configure with none of them and skip every module's tests.")
    presets_content = presets_content.replace(PRESET_MODULE_FLAGS_PLACEHOLDER,
                                              render_module_flags(buildable))
    if PRESET_LINUX_TRIPLET not in presets_content:
        fatal(f"{presets_template.name} no longer contains the standalone Linux triplet setting.")
    presets_content = presets_content.replace(
        PRESET_LINUX_TRIPLET,
        '        "VCPKG_OVERLAY_TRIPLETS": "${sourceDir}/../scripts/vcpkg-triplets",\n'
        '        "VCPKG_TARGET_TRIPLET": "liara-x64-linux"',
        1,
    )
    (workspace / "CMakePresets.json").write_text(presets_content, encoding="utf-8")

    # 5. Configure CMake
    preset_to_use = args.preset or DEFAULT_CONFIGURE_PRESETS[platform.system()]
    if not args.no_configure:
        info(f"Configuring CMake with preset '{preset_to_use}'...")
        build_dir, _ = resolve_build_layout(workspace, preset_to_use)
        build_dir.mkdir(parents=True, exist_ok=True)
        code, _ = run_cmd(["cmake", "-S", str(workspace), "-B", str(build_dir), "--preset", preset_to_use])
        if code != 0:
            fatal("CMake configuration failed.")

        if platform.system() != "Windows":
            comp_db = build_dir / "compile_commands.json"
            if comp_db.exists():
                symlink_path = workspace / "compile_commands.json"
                if symlink_path.exists() or symlink_path.is_symlink():
                    symlink_path.unlink()
                symlink_path.symlink_to(f"build/{build_dir.name}/compile_commands.json")
                ok("Created compile_commands.json symlink.")
    else:
        info("Skipping CMake configure step.")


def do_build(args):
    script_dir = Path(__file__).resolve().parent
    workspace = script_dir.parent / "workspace"
    preset_to_use = args.preset or DEFAULT_PRESETS[platform.system()]

    info(f"Building workspace with preset '{preset_to_use}'...")
    code, _ = run_cmd(["cmake", "--build", "--preset", preset_to_use], cwd=workspace)
    if code != 0:
        fatal("Build failed.")
    ok("Build succeeded!")


def split_labels(values):
    """Flatten repeated and comma-separated label options into a flat list of label names."""
    return [label.strip() for value in values for label in value.split(",") if label.strip()]

def labels_regex(labels):
    """Anchored alternation, so that a label matches exactly and never as a substring."""
    return "^(" + "|".join(re.escape(label) for label in labels) + ")$"

def do_test(args):
    script_dir = Path(__file__).resolve().parent
    workspace = script_dir.parent / "workspace"
    preset_to_use = args.preset or DEFAULT_PRESETS[platform.system()]

    included = split_labels(args.label)
    excluded = split_labels(args.exclude_label)

    cmd = ["ctest", "--preset", preset_to_use]
    if included:
        cmd += ["-L", labels_regex(included)]
    if excluded:
        cmd += ["-LE", labels_regex(excluded)]

    selection = []
    if included:
        selection.append(f"only {', '.join(included)}")
    if excluded:
        selection.append(f"excluding {', '.join(excluded)}")
    suffix = f" ({'; '.join(selection)})" if selection else ""

    info(f"Running tests with preset '{preset_to_use}'{suffix}...")
    code, _ = run_cmd(cmd, cwd=workspace)
    if code != 0:
        if selection:
            fatal("Some tests failed, or no test carries the selected labels.")
        fatal("Some tests failed.")
    ok("All tests passed!")


def do_launch(args):
    script_dir = Path(__file__).resolve().parent
    workspace = script_dir.parent / "workspace"
    preset_to_use = args.preset or DEFAULT_PRESETS[platform.system()]

    info(f"Launching Liara Engine with preset '{preset_to_use}'...")
    build_dir, configuration = resolve_build_layout(workspace, preset_to_use)

    exe_name = "liara_launcher.exe" if platform.system() == "Windows" else "liara_launcher"
    exe_dir = build_dir / "bin"
    if configuration:
        exe_dir = exe_dir / configuration
    exe_path = exe_dir / exe_name

    if not exe_path.exists():
        fatal(f"Executable not found: {exe_path}. Please build the project first.")

    launcher_args = list(args.launcher_args or [])
    if launcher_args and launcher_args[0] == "--":
        launcher_args = launcher_args[1:]

    code, _ = run_cmd([str(exe_path), *launcher_args], cwd=exe_dir)
    if code != 0:
        fatal("Liara Engine exited with an error.")
    ok("Liara Engine exited successfully.")


def composable_modules():
    """The modules a composed set can hold: all of them, except the headers."""
    return [module for module in MODULES if module != compose.INTERFACES_REPO]


def do_compose(args):
    keys = [compose.module_component(module).key for module in composable_modules()]
    given = {key: getattr(args, f"module_{key}") for key in keys}
    request = compose.Request(
        abi=args.abi,
        modules={key: version for key, version in given.items() if version is not None},
        launcher_version=args.launcher_version,
        launcher_path=Path(args.launcher).expanduser().absolute() if args.launcher is not None else None,
        toolchain=args.toolchain,
        name=args.name,
        update=args.update,
        ignore_compatibility=args.ignore_compatibility,
        dry_run=args.dry_run,
        smoke=not args.no_smoke)

    # With --json, stdout holds the document and nothing else.
    progress_stream = sys.stderr if args.json else sys.stdout
    try:
        outcome = compose.compose(request, composable_modules(), COMPOSED_DIR, fetch=compose.http_fetch,
                                  progress=lambda message: print(f"  {message}...", file=progress_stream))
    except compose.ComposeError as error:
        if not args.json:
            fatal(error.message)
        print(json.dumps({"format_version": compose.FORMAT_VERSION, "status": "error",
                          "error": {"code": error.code, "message": error.message, "details": error.details}}, indent=2))
        sys.exit(1)

    if args.json:
        print(json.dumps(outcome.to_json(), indent=2))
    else:
        print_composition(outcome, args.update)
    if outcome.status not in ("composed", "up-to-date", "dry-run"):
        sys.exit(1)


def print_composition(outcome, updated=None):
    """The verdict on each component, the notes, then what was assembled. The last line of a success is a path.

    `updated` is the name of the set that was to be updated, if any.
    """
    resolution = outcome.resolution
    origins = {"given": "given", "launcher": "from the launcher", "modules": "from the modules given",
               "latest": "latest", "update": "from the update"}
    info(f"ABI {resolution.target_abi} ({origins[resolution.target_origin]})")
    for entry in resolution.entries:
        color = {"ok": Term.GREEN, "left-out": Term.YELLOW, "overridden": Term.YELLOW}.get(entry.status, Term.RED)
        abis = f"ABI {', '.join(entry.abis)}" if entry.abis else ""
        status = entry.status.upper().replace("-", " ")
        before = (outcome.updated_from or {}).get(entry.key, entry.version)
        remarks = [f"was {before}"] if before != entry.version else []
        remarks += [entry.note] if entry.note else []
        note = f" ({', '.join(remarks)})" if remarks else ""
        print(f"  {entry.key:<10}{entry.version or '-':<10}{abis:<14}{color}{status}{Term.RESET}{note}")
    for note in resolution.notes:
        warn(note)

    print()
    if outcome.status == "incompatible":
        hint = ""
        if resolution.suggested_abi is not None:
            hint = f" ABI {resolution.suggested_abi} has a complete set: compose --abi {resolution.suggested_abi}"
        print(f"Nothing was assembled.{hint}")
    elif outcome.status == "up-to-date":
        ok("Already up to date. Nothing was changed.")
    elif outcome.status == "dry-run":
        verdict = "Incompatible according to the manifests." if resolution.overridden else "Compatible."
        print(f"{verdict} Nothing was assembled, as asked by --dry-run.")
    elif outcome.status == "smoke-failed":
        print(outcome.smoke.output)
        if outcome.path is None:
            print(f"The launcher refused the updated set. {updated} was not changed.")
        else:
            print(f"The launcher refused this set. It was kept in {outcome.path}")
    else:
        if outcome.smoke and resolution.overridden:
            print(outcome.smoke.output)
        ok("The launcher loaded and accepted every module." if outcome.smoke else "Assembled without a smoke run.")
        print(f"  {outcome.path / compose.LAUNCHER_FILE}")


def do_clean(args):
    script_dir = Path(__file__).resolve().parent
    workspace = script_dir.parent / "workspace"
    preset_to_use = args.preset or DEFAULT_PRESETS[platform.system()]

    info(f"Cleaning build artifacts with preset '{preset_to_use}'...")
    code, _ = run_cmd(["cmake", "--build", "--preset", preset_to_use, "--target", "clean"], cwd=workspace)
    if code != 0:
        fatal("Clean failed.")
    ok("Clean succeeded!")


def do_check(args):
    script_dir = Path(__file__).resolve().parent
    workspace = script_dir.parent / "workspace"
    if not workspace.exists():
        fatal("No workspace found. Run './liara.py setup' first.")

    preset_to_use = args.preset or DEFAULT_PRESETS[platform.system()]
    failed_steps = []

    def run_step(name, fn):
        info(name)
        if fn():
            ok(f"{name}: OK")
        else:
            warn(f"{name}: FAILED")
            failed_steps.append(name)

    # Only fetch sources if we are running steps that require them
    sources = []
    if not args.no_format or not args.no_tidy:
        sources = collect_sources(workspace)

    def group_by_config(file_list, config_name):
        groups = {} # path_config -> list[files]
        for src in file_list:
            src_path = Path(src)
            config_file = None
            for parent in [src_path.parent] + list(src_path.parents):
                if parent == workspace:
                    break
                candidate = parent / config_name
                if candidate.is_file():
                    config_file = candidate
                    break

            groups.setdefault(config_file, []).append(src)
        return groups

    # 1. clang-format
    if not args.no_format:
        def step_format():
            clang_format = resolve_clang_tool("clang-format")
            if clang_format is None:
                print("  clang-format not found.", file=sys.stderr)
                return False
            if not sources:
                print("  No C/C++ sources found; nothing to format.")
                return True
            print(f"  Using {' '.join(clang_format)} (clang-format {tool_major(clang_format)})")

            success = True
            grouped_sources = group_by_config(sources, ".clang-format")

            for local_config, files in grouped_sources.items():
                cmd = list(clang_format)
                if local_config:
                    cmd.append(f"--style=file:{local_config}")
                    print(f"  Using local .clang-format at {local_config}")

                if args.fix:
                    cmd.append("-i")
                else:
                    cmd.extend(["--dry-run", "--Werror"])

                files = [f for f in files if "generated" not in f]

                cmd.extend(files)
                code, _ = run_cmd(cmd)
                if code != 0:
                    success = False

            if success:
                action = "Formatted" if args.fix else "Checked"
                print(f"  {action} {len(sources)} file(s).")
            return success

        run_step("clang-format", step_format)

    # 2. CMake Build
    if not args.no_build:
        def step_build():
            build_dir, _ = resolve_build_layout(workspace, preset_to_use)
            if not build_dir.exists():
                info(f"Build directory missing; configuring preset '{preset_to_use}' first")
                code, _ = run_cmd(["cmake", "-S", str(workspace), "--preset", preset_to_use])
                if code != 0:
                    return False
            code, _ = run_cmd(["cmake", "--build", "--preset", preset_to_use], cwd=workspace)
            return code == 0

        run_step("build", step_build)

    # 3. clang-tidy
    if not args.no_tidy:
        def step_tidy():
            clang_tidy = resolve_clang_tool("clang-tidy")
            if clang_tidy is None:
                print("  clang-tidy not found.", file=sys.stderr)
                return False

            build_dir, _ = resolve_build_layout(workspace, preset_to_use)
            compile_commands = build_dir / "compile_commands.json"
            if not compile_commands.exists():
                print(f"  No compile_commands.json in {build_dir}; configure first.", file=sys.stderr)
                return False

            # A source the preset does not build has no compile command, and clang-tidy would guess one.
            compiled = {os.path.realpath(os.path.join(entry["directory"], entry["file"]))
                        for entry in json.loads(compile_commands.read_text(encoding="utf-8"))}
            tu_sources = [s for s in sources if os.path.realpath(s) in compiled]
            if not tu_sources:
                print("  No translation units found; nothing for clang-tidy.")
                return True
            print(f"  Using {' '.join(clang_tidy)} (clang-tidy {tool_major(clang_tidy)})")

            def tidy(local_config, source):
                cmd = clang_tidy + ["-quiet", "-p", str(build_dir)]
                if local_config:
                    cmd.append(f"--config-file={local_config}")
                return subprocess.run(cmd + [source], capture_output=True, text=True)

            # In parallel here rather than through run-clang-tidy, which the PyPI build does not ship.
            success = True
            with ThreadPoolExecutor(max_workers=os.cpu_count()) as pool:
                runs = {pool.submit(tidy, local_config, source): source
                        for local_config, files in group_by_config(tu_sources, ".clang-tidy").items()
                        for source in files}
                for done, run in enumerate(as_completed(runs), start=1):
                    result = run.result()
                    failed = result.returncode != 0
                    print(f"  [{done}/{len(runs)}] {runs[run]}{': FAILED' if failed else ''}", flush=True)
                    # A finding that is not an error is on stdout too. stderr only counts suppressed warnings, unless
                    # clang-tidy itself could not run.
                    if result.stdout:
                        print(result.stdout, flush=True)
                    if failed:
                        print(result.stderr, file=sys.stderr, flush=True)
                        success = False

            return success

        run_step("clang-tidy", step_tidy)

    # 4. Doctest / CTest
    if not args.no_tests:
        def step_tests():
            code, _ = run_cmd(["ctest", "--preset", preset_to_use], cwd=workspace)
            return code == 0

        run_step("tests", step_tests)

    print()
    if not failed_steps:
        print(f"{Term.BOLD}All checks passed.{Term.RESET}")
    else:
        fatal(f"Failed step(s): {', '.join(failed_steps)}")


def main():
    parser = argparse.ArgumentParser(description="Liara Engine unified CLI orchestrator")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # Sub-command: verify
    verify_parser = subparsers.add_parser("verify", help="Verify toolchain environment")
    verify_parser.add_argument("--optional", action="store_true", help="Check also optional development tools (clang-tidy, mold, ccache...)")

    # Sub-command: setup
    setup_parser = subparsers.add_parser("setup", help="Bootstrap and configure the workspace")
    setup_parser.add_color = True
    setup_parser.add_argument("--ssh", action="store_true", help="Clone over SSH instead of HTTPS")
    setup_parser.add_argument("--preset", help="Override the default CMake preset to configure")
    setup_parser.add_argument("--no-configure", action="store_true", help="Skip running cmake configure")
    setup_parser.add_argument("--no-pull", action="store_true", help="Skip pulling existing clones")
    setup_parser.add_argument("--ref", action="append", default=[], metavar="MODULE=REF",
        help="Check out MODULE at REF instead of its default branch. Repeatable. Example: --ref liara-interfaces=v0.1.1")
    setup_parser.add_argument("--sibling-branch", metavar="BRANCH",
        help="Check out every module whose repository has BRANCH at that branch. The others are cloned at their "
             "default branch, or updated as usual when already cloned. An explicit --ref wins for its module. A module "
             "checked out this way stays detached there until you switch it back. CI passes a pull request's branch "
             "here.")

    # Sub-command: build
    build_parser = subparsers.add_parser("build", help="Build the workspace using CMake presets")
    build_parser.add_argument("--preset", help="Override CMake build preset")

    # Sub-command: test
    test_parser = subparsers.add_parser("test", help="Run CTest suite")
    test_parser.add_argument("--preset", help="Override CMake test preset")
    test_parser.add_argument("--label", action="append", default=[], metavar="LABEL",
        help="Run only the tests carrying LABEL. Repeatable, and accepts a comma-separated list. "
             "Known labels: unit, integration, gpu, display, benchmark, slow, cross-lang. Example: --label unit,integration")
    test_parser.add_argument("--exclude-label", action="append", default=[], metavar="LABEL",
        help="Skip the tests carrying LABEL, even when --label selected them. "
             "Repeatable, and accepts a comma-separated list. Example: --exclude-label slow,gpu")

    # Sub-command: launch
    launch_parser = subparsers.add_parser("launch", help="Launch the Liara Engine application")
    launch_parser.add_argument("--preset", help="Override CMake build preset for launching")
    launch_parser.add_argument("launcher_args", nargs=argparse.REMAINDER,
                               help="Arguments for the launcher, after --. Example: launch -- --gpu 6800")

    # Sub-command: compose
    compose_parser = subparsers.add_parser("compose",
        help="Assemble a runnable set of released modules, without compiling anything",
        description="Assemble a launcher and released modules into workspace/composed/. With no version given, the set "
                    "is the newest one for the latest ABI.")
    compose_parser.add_argument("--abi", metavar="X.Y.Z", help="Compose for this ABI version instead of the latest")
    for module in composable_modules():
        key = compose.module_component(module).key
        compose_parser.add_argument(f"--{key}", dest=f"module_{key}", metavar="X.Y.Z", help=f"Version of {module}")
    launcher_group = compose_parser.add_mutually_exclusive_group()
    launcher_group.add_argument("--launcher-version", metavar="X.Y.Z", help="Version of the released launcher")
    launcher_group.add_argument("--launcher", metavar="PATH",
                                help="Use this launcher, built with a -runtime preset, instead of a released one")
    compose_parser.add_argument("--toolchain", choices=["clang", "gcc"],
                                help="Compiler the archives were built with. Default: clang")
    compose_parser.add_argument("--name", help="Name of the directory. Default: the versions in the set")
    compose_parser.add_argument("--update", metavar="NAME",
                                help="Bring an existing set to the newest versions that do not break its ABI")
    compose_parser.add_argument("--ignore-compatibility", action="store_true",
                                help="Assemble the set even if the manifests call it incompatible, and let the "
                                     "launcher decide")
    compose_parser.add_argument("--dry-run", action="store_true", help="Stop after the verdict")
    compose_parser.add_argument("--no-smoke", action="store_true", help="Do not run the launcher on the result")
    compose_parser.add_argument("--json", action="store_true", help="Print one JSON document, and progress on stderr")

    # Sub-command: clean
    clean_parser = subparsers.add_parser("clean", help="Clean build artifacts")
    clean_parser.add_argument("--preset", help="Override CMake build preset for cleaning")

    # Sub-command: check
    check_parser = subparsers.add_parser("check", help="Run local quality and build checks (CI-like)")
    check_parser.add_argument("--preset", help="Override CMake preset to use")
    check_parser.add_argument("--fix", action="store_true", help="Apply clang-format fixes instead of just checking")
    check_parser.add_argument("--no-format", action="store_true", help="Skip the clang-format step")
    check_parser.add_argument("--no-build", action="store_true", help="Skip the build step")
    check_parser.add_argument("--no-tidy", action="store_true", help="Skip the clang-tidy step")
    check_parser.add_argument("--no-tests", action="store_true", help="Skip the test step")

    args = parser.parse_args()

    if args.command == "verify":
        do_verify(args)
    elif args.command == "setup":
        do_setup(args)
    elif args.command == "build":
        do_build(args)
    elif args.command == "test":
        do_test(args)
    elif args.command == "launch":
        do_launch(args)
    elif args.command == "compose":
        do_compose(args)
    elif args.command == "clean":
        do_clean(args)
    elif args.command == "check":
        do_check(args)

if __name__ == "__main__":
    main()
