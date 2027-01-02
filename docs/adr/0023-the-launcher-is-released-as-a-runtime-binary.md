---
title: "ADR 0023: The launcher is released as a runtime binary"
description: Why each launcher release carries a Linux binary built with a -runtime preset, what composing released modules would cost without it, and what the binary does not guarantee.
sidebar:
    label: "0023 · A released launcher"
    order: 23
---

| Status   | Date       | Deciders |
|----------|------------|----------|
| Accepted | 2027-01-01 | Antoine  |

## Context

Each module release carries its compiled libraries, and the [composition tool](../../tooling/composition/) assembles them without compiling anything. A set of modules does not run on its own. It takes a host, and the only one is the launcher, whose releases carried no file at all up to 0.2.0.

The launcher is also what sets the requirement. At load, it refuses a module whose ABI does not provide the one it was compiled against, so the version of the launcher decides which modules can be in a set. "Does this set work?" is a question about four versions, and the launcher's is one of them.

## Decision

**Each launcher release publishes a binary per Linux toolchain**, as `liara-launcher-X.Y.Z-linux-clang-runtime.tar.zst` and its GCC counterpart, with a checksum file. The archive holds `bin/liara_launcher` and the `manifest.json` of the meta repository.

**It is built with a `-runtime` preset**, the only linkage under which the launcher opens its modules by name when it starts. `runtime` is therefore a third value in the archive names, beside `static` and `shared`, which describe how a library is built.

**It goes through the workflow that publishes the modules**, `reusable-release-artifacts.yml`, which gained an `artifact` input for a repository that releases something under another name than its own.

## Alternatives considered

**A launcher built locally each time.** It costs nothing to publish, and the tool still accepts one through `--launcher`. It lost as the only way, because it brings back the compilation the tool exists to avoid, and because a local launcher targets the ABI of the current checkout. Trying a set from an older ABI would first mean checking out and building the launcher of that time.

**A launcher built by the tool**, from the tag asked for. The result would be the same as a released binary, for 10 to 30 minutes of vcpkg on a machine that has never built the project.

**The static launcher**, which already has its modules inside. It is the right thing to hand to a user, and v0.6 may publish it for that. It cannot answer the question, since it ignores the libraries placed beside it.

## Consequences

An old set can be assembled again from its four versions, as long as its launcher is 0.2.1 or later.

The release workflow builds against the `main` branch of every module repository, as it does for the modules. A launcher released after a new ABI has landed there targets that ABI, whatever `manifest.json` says. The composition tool runs the launcher on each set for this reason among others.

The launcher's release now takes two builds of the workspace, and can fail after the tag exists. The release then has no archive, and the composition tool skips that version with a note.

Windows has no launcher binary. The `liara-platform` archive for Windows does not contain the `SDL3.dll` its library needs, so a composed set could not start there yet.

## Revisit if

- v0.6 packages the engine, which needs a launcher on Windows and decides what a user downloads.
- A second host exists, such as the editor, and a set has to name the one it is for.
