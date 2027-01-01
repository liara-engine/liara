---
title: Composing released modules
description: The compose command, which assembles a launcher and released modules into a directory that runs, without compiling anything, and refuses an incompatible set before downloading it.
sidebar:
  order: 9
---

Modules version independently, so "does core 0.3.0 still work against renderer 0.2.0?" has to be run to be answered. `./scripts/liara.sh compose` downloads the released binaries of the modules, puts them beside a launcher, and runs it once. Nothing is compiled. It works on Linux x86-64 only, and refuses any other host.

:::note
Launcher releases carry a binary from 0.2.1 on ([ADR 0023](../../adr/0023-the-launcher-is-released-as-a-runtime-binary/)). To use an older launcher, build it and pass it with `--launcher`.
:::

## Three ways to call it

With no version, the command composes the newest set for the latest ABI:

```bash
./scripts/liara.sh compose
```

With `--abi`, it does the same for an older ABI:

```bash
./scripts/liara.sh compose --abi 0.3.0
```

With versions, it keeps the ones you give and chooses the others. There is one option per module, and `--launcher-version` for the launcher:

```bash
./scripts/liara.sh compose --core 0.3.0 --renderer 0.2.0
```

`--dry-run` stops after the verdict, which takes a few small downloads and assembles nothing. `--toolchain gcc` uses the archives built with GCC instead of Clang.

## How the versions are chosen

The launcher sets the requirement, as it does when it runs: the ABI of each module has to provide the ABI of the launcher. The rule itself is the one of [ADR 0022](../../adr/0022-staying-on-0x-until-the-contract-is-stable/), and the command does not reimplement it. It runs `liara_abi_oracle`, a program attached to each release of `liara-interfaces`, which calls the C function of the headers. The versions and the ABI of each one come from the `manifest.json` of each repository, on `main` ([ADR 0006](../../adr/0006-manifest-as-compatibility-source-of-truth/)).

The ABI to compose for is the one of `--abi`, otherwise the one of the launcher you give, otherwise the highest one among the modules you give, otherwise the latest. The command then takes the newest launcher for it, and for each module the newest version that launcher accepts. If a module has none, it tries the next older launcher.

A version whose release has no archive for the chosen toolchain is skipped, and the command says so. Two kinds of module are left out of the set, with a note: one whose first version came after the chosen ABI, and one that has never released an archive, such as a module that has just been started. If the launcher does need it, the run described below fails and says so.

When the latest ABI has no complete set, which happens between its release and the releases of the modules, the command fails. It names what is missing, and the newest older ABI that has a complete set.

## Using a local launcher

```bash
./scripts/liara.sh compose --launcher workspace/build/linux-release-clang-runtime/bin/liara_launcher
```

The launcher has to come from a [`-runtime` preset](../build/), since those are the ones that open their modules when they start. One built with another preset has its modules linked in, or expects them at link time, and is refused. The command copies the file, so a later build does not change the set.

## Updating a set

`--update` takes the name of an existing set and brings it to the newest versions that do not break its ABI:

```bash
./scripts/liara.sh compose --renderer 0.2.0 --name demo
./scripts/liara.sh compose --update demo
```

The oracle decides what a break is, as it does everywhere else: the new ABI has to provide the one the set was composed for. From ABI 1.0.0 a set can go to 1.1.0 and not to 2.0.0. Before 1.0.0 a minor is a break, so it can go from 0.3.0 to 0.3.1 and not to 0.4.0. When the latest ABI is out of reach for that reason, the command says so. Only the ABI is considered: a module can change its own major version, as long as its ABI fits.

An update never takes an older version than the one in the set, and it keeps the toolchain. It also keeps a launcher that was given with `--launcher`, and then updates the modules alone. Options that choose versions are refused with `--update`.

A set that was given a name is replaced. One named after its versions would end up with a false name, so the update goes to a new directory and the old one stays. `--name` sends the update elsewhere in both cases. If the launcher refuses the new set, that set is discarded and the existing one is not touched.

## Ignoring the manifests

A manifest may be too strict: the version it refuses could work. `--ignore-compatibility` assembles the set anyway, and the launcher decides:

```bash
./scripts/liara.sh compose --core 0.2.4 --ignore-compatibility
```

The modules concerned are marked `OVERRIDDEN`, and the command shows what the launcher printed. That is the first function missing from a module, or else the ABI each binary was really built for. If the launcher accepts a set that the manifests refuse, the manifest row is probably wrong. The modules you give no longer choose the ABI, since a launcher of their own age would be picked and nothing would be tested. For a module you do not give, a compatible version is still preferred, and the newest one is taken when there is none.

This option ignores what the manifests declare, and not the negotiation of the launcher, which is compiled in and reads the ABI from the binaries. It therefore cannot tell whether the rule of ADR 0022 is itself too strict. A successful run also proves only that the modules load and are accepted, so run the launcher for real before you correct a manifest.

## The result

A set goes to `workspace/composed/<name>/`, which holds `liara_launcher`, the libraries, and `composition.json`. The default name lists the versions and the toolchain, and `--name demo` calls it `demo` instead. Composing the same name again replaces the directory. A directory without a `composition.json` is never replaced.

The command runs `liara_launcher --smoke` in the new directory before it reports success. The launcher then loads every module and negotiates with the rule it was compiled with. It can refuse a set the manifests call compatible: a release is built against the `main` branch of `liara-interfaces`, so a binary can target a newer ABI than its manifest says. The directory is kept in that case, and the command exits with 1. `--no-smoke` skips the run.

`LD_LIBRARY_PATH` is ignored for that run, because the system searches it before the launcher's own directory. If you have it set, unset it when you start the launcher yourself.

Archives are kept in `workspace/composed/.cache/` and checked against the SHA-256 of their release each time they are used. Deleting `workspace/composed/` is always safe.

## Driving it from another program

`--json` prints one document on stdout and the progress on stderr. `format_version` is 1, and `status` says how it ended:

| `status`       | Meaning                                                            | Exit code |
|----------------|--------------------------------------------------------------------|-----------|
| `composed`     | The set is in `path`                                               | 0         |
| `up-to-date`   | `--update` found nothing newer, and changed nothing                | 0         |
| `dry-run`      | The set can be assembled, and `--dry-run` stopped there            | 0         |
| `incompatible` | `components` says which ones, `suggested_abi` may name another ABI | 1         |
| `smoke-failed` | The launcher refused the set, and `smoke.output` says why          | 1         |
| `error`        | No verdict was reached, and `error.code` says why                  | 1         |

After an update, `updated_from` gives the previous versions, and a `smoke-failed` has no `path` since the new set was discarded. `composition.json` holds the same document, and `--update` reads it. The logic is in `scripts/compose.py`, which neither prints nor exits, and `scripts/liara.py` only parses the arguments and displays the result.

## What it does not do

It composes final versions only, so no [alpha](../../adr/0020-pre-releases-between-two-abi-versions/). It does not build a module from source, which is what `setup --ref` is for. The result is for running on your machine: it depends on the C and C++ libraries of the system, and distributable packages belong to [v0.6](../../roadmap/v0-6/).
