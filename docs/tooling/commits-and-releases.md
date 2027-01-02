---
title: Commits and releases
description: The conventional-commit format, the scope vocabulary per repository, how release-please turns commits into tags, and what a release publishes.
sidebar:
  order: 6
---

## Conventional commits

Commit messages follow Conventional Commits 1.0:

```text
<type>(<scope>): <subject>

<body>

<footer>
```

The header is mandatory, the body and footer are optional, and lines wrap at 72 characters. The format is not decoration: release-please reads it to decide the next version number and to write the changelog, so a badly typed commit produces a wrong release rather than an untidy log.

### Types

| Type       | For                                                                       |
|------------|---------------------------------------------------------------------------|
| `feat`     | A new capability visible to a consumer                                    |
| `fix`      | A bug fix                                                                 |
| `perf`     | A performance improvement                                                 |
| `refactor` | A code change that is neither a feature nor a fix                         |
| `test`     | Adding or changing tests                                                  |
| `docs`     | Documentation only                                                        |
| `build`    | CMake, vcpkg, anything in the build                                       |
| `ci`       | CI configuration                                                          |
| `chore`    | Routine maintenance                                                       |
| `revert`   | Reverts an earlier commit                                                 |
| `style`    | Formatting. Rare, since clang-format removes most of the occasions for it |

### Scopes

A scope names a concern inside one repository, and it never names another module. A commit in `liara-core` scoped `assets` would be describing work that belongs in `liara-assets`, and the scope is the first place that mistake becomes visible.

| Repository         | Scopes                                                                           |
|--------------------|----------------------------------------------------------------------------------|
| `liara-interfaces` | `core`, `platform`, `renderer`, `assets`, `audio`, `physics`, `version`, `types` |
| `liara-core`       | `ecs`, `math`, `logger`, `settings`, `events`, `loop`                            |
| `liara-platform`   | `window`, `input`, `timing`, `signals`                                           |
| `liara-renderer`   | `device`, `swapchain`, `pipeline`, `passes`, `targets`, `imgui`, `debug`         |
| `liara-assets`     | `loading`, `decoding`, `lifetime`, `mesh`, `texture`                             |
| `liara-audio`      | `playback`, `mixing`, `sources`                                                  |
| `liara` (meta)     | `launcher`, `framework`, `docs`, `packaging`, `scripts`                          |

`build`, `ci` and `deps` work everywhere. The lists are open, and the rows for repositories that do not exist yet are there because the vocabulary is claimed with the namespace.

### Breaking changes

Both signals are required: a `!` after the type, and a `BREAKING CHANGE:` footer describing the impact.

```text
feat(renderer)!: change the packet structure

BREAKING CHANGE: liara_render_packet gains a field between
`meshes` and `camera`, so any consumer holding a compiled
copy of the old layout has to be rebuilt.
```

For a module that exposes an interface, which is most of them, that combination is what makes release-please bump the minor version, or the major one from 1.0.0. It is also the only thing that will: a behavioral change behind an unchanged signature produces no ABI diff, so nothing detects it automatically and the footer is the whole mechanism.

### Validation

commitlint runs on every pull request, in its own workflow rather than as part of linting, and a non-conforming commit fails the checks. There is no Husky hook, because Husky needs Node in every developer's environment for a check CI already performs.

The same workflow validates schemas. It walks the repository for `manifest.json`, `modules-registry.json` and `version.json`, resolves the `$schema` each one declares, and runs ajv against it, with a distinct error for a file that declares no schema, one for a schema it cannot fetch, and one for a retired schema. The v1 manifest schema is the only retired one. It stays served because old tags declare it, and rebuilding their documentation does not go through this check. The workflow then reads the version release-please is about to tag out of `.release-please-manifest.json` and fails if that version is absent from `manifest.json`, which is what keeps a release from shipping with a manifest that does not know about it. Where a repository releases several packages, the same check covers every entry of `artifacts` that names its package in `release_please_package`, so a launcher or framework version is held to the same rule as the root one. A package no entry names, as `schemas` is today, is listed in the report and does not fail it.

## release-please

Each repository configures release-please in `release-please-config.json`, with `.release-please-manifest.json` tracking the current version. It maintains a release pull request that accumulates the conventional commits since the last tag; merging that pull request creates the tag, the changelog entry and the GitHub release.

Release cycles are independent. Nothing synchronizes versions between modules, and nothing is meant to.

Every repository that follows the milestones runs with `bump-minor-pre-major` and `bump-patch-for-minor-pre-major` on, which shifts both levels down while the major is 0: a breaking change bumps the minor, a feature bumps the patch, and so does a fix. From 0.2.5, a `feat!` gives 0.3.0 and a `feat` gives 0.2.6. In a repository that releases several packages, each package's entry carries both options.

That is what keeps them on 0.x, as [Version numbers](../../roadmap/#version-numbers) asks. The two options stop having any effect at 1.0.0, which is reached through a commit carrying a `Release-As: 1.0.0` footer.

The 0.0.x lockstep rule of [ADR 0005](../../adr/0005-version-encoding-and-compatibility/) stays load-bearing for as long as any repository sits at 0.0.x, which today is `liara-platform` alone.

Each module's configuration also carries `extra-files`, so the release commit rewrites `$.metadata.latest` in `manifest.json` and `$.version` in `vcpkg.json` alongside the tag. Those two fields are therefore never edited by hand. During an [alpha phase](#pre-releases) the first is left alone.

### Pre-releases

From v0.2, a repository can release alphas of its next version, `0.4.0-alpha.1` then `0.4.0-alpha.2`, and make breaking changes between them without raising the minor each time. [ADR 0020](../../adr/0020-pre-releases-between-two-abi-versions/) gives the rules they follow; this is how release-please is told.

One commit enters the phase, by changing the package's entry in `release-please-config.json`:

```json title="release-please-config.json"
"versioning": "prerelease",
"prerelease": true,
"prerelease-type": "alpha.1",
```

The same commit removes the `extra-files` entry that writes `$.metadata.latest`, since `latest` stays on the last final version. The manifest check fails if an alpha ends up there.

One commit leaves it, by setting `prerelease` to `false` and restoring that entry. The release pull request then proposes the final version. If nothing releasable has landed since the last alpha, that commit carries a `Release-As: 0.4.0` footer, without which no release pull request opens.

An alpha is published by merging the release pull request, like any version, so leaving that pull request open costs nothing. Cutting one is worth it when something needs a released set, and an alpha of the ABI is only usable once the modules have been released against it. Before a module's alpha is released, the `dev` row of its `manifest.json` names the exact ABI alpha it is built against.

### Several packages in one repository

The meta repository is the only one releasing more than one thing. It declares four packages with `separate-pull-requests` enabled, so each accumulates its own release pull request and its own line in `.release-please-manifest.json`:

| Package                     | Tag form           |
|-----------------------------|--------------------|
| `.` (the repository itself) | `vX.Y.Z`           |
| `schemas`                   | `schemas-vX.Y.Z`   |
| `launcher`                  | `launcher-vX.Y.Z`  |
| `framework`                 | `framework-vX.Y.Z` |

The root package lists the others in `exclude-paths`, so a change to the schemas does not bump the engine's version. Two consequences reach CMake: each `CMakeLists.txt` that reports a version reads it out of `.release-please-manifest.json` instead of hard-coding it, and the launcher reads the `launcher` key rather than the root one.

### Changelogs

`CHANGELOG.md` is generated from the commits, in Keep a Changelog form, grouped by scope. It is reviewed inside the release pull request before merging. Editing it by hand is possible and almost never necessary, which is the return on writing the commit messages properly in the first place.

### Release artifacts

Merging a release pull request triggers a workflow that builds the module and attaches binaries to the GitHub release, so a released version and a set of downloadable binaries are the same thing. It assembles the workspace exactly as the build matrix does, with `install` in place of `ctest`: an artifact produced by a different build from the one CI validated is an artifact nobody validated.

Each module release publishes the compiled library for Linux under GCC, Linux under Clang and Windows under MSVC, in both static and shared form, along with the public headers, the `manifest.json` for that version, and a SHA-256 checksum file covering everything. A shared archive for Windows also holds the DLLs its module depends on, such as `SDL3.dll` for `liara-platform`, whose 0.1.0 archive is the exception.

Names follow `liara-<module>-<version>-<platform>-<toolchain>-<linkage>.<ext>`, as in `liara-core-0.3.1-linux-clang-shared.tar.zst` or `liara-renderer-0.3.0-windows-msvc-static.zip`. A launcher release publishes an executable instead, for Linux only, and its linkage is `runtime`: `liara-launcher-0.2.1-linux-clang-runtime.tar.zst`. [ADR 0023](../../adr/0023-the-launcher-is-released-as-a-runtime-binary/) explains why.

The convention is stable because the composition tooling parses it, which makes any change to it a breaking change for that tooling.

These are per-module artifacts and not a bundled engine. Assembling a specific set of module versions into something runnable is the job of [`compose`](../composition/), and it consumes these artifacts rather than producing them.

A release of `liara-interfaces` publishes one binary, `liara_abi_oracle`, which applies the compatibility rule of the headers to pairs of versions read on stdin. `compose` runs it, so its name and its input format are as stable as the archive names.
