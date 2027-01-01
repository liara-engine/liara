---
title: Local workflow
description: The single entry point every local operation goes through, how the workspace is assembled, and what `liara check` runs before you push.
sidebar:
  order: 8
---

## One entry point

Every local operation goes through `./scripts/liara.sh` on Linux and `.\scripts\liara.ps1` on Windows. Both are thin wrappers around `scripts/liara.py`, where the logic actually lives, so there is no platform-specific duplicate drifting out of step with the other.

The subcommands are `verify`, `setup`, `build`, `test`, `launch`, `compose`, `clean` and `check`. All of them work on the workspace except `compose`, which assembles released binaries and has [a page of its own](../composition/).

`launch` passes everything after `--` to the launcher, as in `./scripts/liara.sh launch -- --gpu 6800`. The launcher takes three options:

- `--smoke` loads and negotiates every module and creates the core and platform instances, then stops, with no window and no GPU. It is what the `launcher_smoke` test runs in CI. `launcher_refuses_abi_mismatch` runs it too, on a launcher built against stub modules, one of which targets the next major of the ABI, and requires a refusal before any of them is called.
- `--gpu <name>` passes `<name>` to the renderer as its preferred GPU, which [liara-renderer](../../modules/renderer/) describes. The renderer logs every GPU it could use, so the names to pass are on screen after one run.
- `--frames <count>` stops after that many frames, through the same shutdown as closing the window.

## Setting up a workspace

1. Clone the meta repository.
2. Run `./scripts/liara.sh verify` to check the environment. `--optional` also checks the tools that are recommended rather than required.
3. Run `./scripts/liara.sh setup`.
4. Open `workspace/` in whatever editor you use.

`setup` does the assembly: it clones every module repository into `workspace/`, generates the superbuild `CMakeLists.txt`, a merged `vcpkg.json` that is the union of every module's dependencies and features, and the workspace `CMakePresets.json`, then configures CMake and, on Linux, symlinks `compile_commands.json` at the workspace root. vcpkg resolves dependencies during that configure step, which can be a 10-to-30-minute wait on a machine that has never built the project.

`--preset` overrides the preset, `--no-configure` stops before CMake, `--no-pull` leaves existing clones alone (which is what you want while working on a branch), and `--ssh` clones over SSH. `--ref MODULE=REF` checks one module out at a branch, a tag or a commit, and `--sibling-branch BRANCH` checks out every module whose repository has `BRANCH` at that branch, which is what CI does for a pull request; an explicit `--ref` wins for its module. Either flag leaves the module detached at what it checked out, and a later `setup` leaves it there (warning that it cannot fast-forward it, unless `--no-pull` is given), so `git -C workspace/<module> switch main` is what puts it back. Re-running `setup` is safe and is the normal way to refresh a workspace.

The Visual Studio generator produces no `compile_commands.json`, so the symlink step is skipped on Windows and clangd-based tooling there needs a Ninja configuration of its own.

## Before pushing

There are no pre-commit hooks, and `./scripts/liara.sh check` is what replaces them: it runs the same checks CI does, in the order clang-format, build, clang-tidy, CTest. The build comes third from last on purpose, because clang-tidy reads the `compile_commands.json` the build produces.

`--fix` applies the formatting instead of only reporting it. `--no-format`, `--no-build`, `--no-tidy` and `--no-tests` each skip a step, and `--preset` overrides the preset. The exit code is 0 only when every step that ran succeeded.

Running it is recommended and not enforced. CI stays the authority, and the point of `check` is to find out in two minutes rather than after a push.

## Editors

Anything that consumes `compile_commands.json` works: CLion opens the workspace `CMakeLists.txt` directly, VSCode through the C/C++ or clangd extension, Neovim through clangd and nvim-lspconfig, Vim through vim-lsp or coc.nvim.

The `.clang-format` and `.clang-tidy` at each repository root drive the editor's formatting and linting, so an editor is configured by the repository rather than by a committed settings file. Nothing editor-specific is committed.
