---
title: "ADR 0020: Pre-releases between two ABI versions"
description: Why breaking changes to the ABI can ship as numbered alphas of the next major, how two alphas refuse each other at load, and why only one of them keeps its documentation online.
sidebar:
    label: "0020 · Pre-releases"
    order: 20
---

| Status   | Date       | Deciders |
|----------|------------|----------|
| Accepted | 2026-12-30 | Antoine  |

Extends [ADR 0005](../0005-version-encoding-and-compatibility/) with one rule and leaves its encoding alone.

:::note[The version numbers below have moved]
[ADR 0022](../0022-staying-on-0x-until-the-contract-is-stable/) keeps the ABI on 0.x. What this record calls 1.0.0, the ABI of v0.1, is 0.3.0, and the alphas it numbers 2.0.0-alpha.N are 0.4.0-alpha.N. The rules themselves are unchanged.
:::

## Context

A breaking change to `liara-interfaces` raises its major version on release. A milestone makes several of them, spread over weeks, so there have been two ways to live with that: release after each one and raise the major every time, or release nothing until the last one is in.

v0.1 took the second. Breaking changes accumulated on `main` after 0.2.5, waiting for 1.0.0, and the cost showed up downstream. Modules built against those headers had no ABI version to name, so their manifests say `dev`. The framework released 0.1.1 and 0.1.2 against an ABI that no tag contains. Nothing that consumes released modules, the composition tool first of all, could be tried before the milestone ended.

SemVer has a form for this: `2.0.0-alpha.1` comes before `2.0.0` and promises nothing. release-please can produce it. Its `prerelease` versioning strategy, simulated on version 17.13.1, takes 1.0.0 to 2.0.0-alpha.1 on the first breaking change, then raises only the last number, breaking change or not, until the configuration asks for the final 2.0.0.

The ABI cannot express it. A version is a 32-bit word with no bits left, which ADR 0005 names as a reason to reopen it. With the suffix dropped, 2.0.0-alpha.1, 2.0.0-alpha.2 and 2.0.0 are the same word, and `liara_version_provides` calls them `EXACT` whatever changed between them. That is the one answer negotiation must never give.

## Decision

**From v0.2, a repository may release numbered alphas of its next version.** There is one channel, `alpha`, and its number starts at 1. Alphas are tagged from `main`, like every other release.

**The alpha number crosses the ABI in `liara_module_info_t`.** The field called `reserved`, which every module sets to zero, becomes `abi_prerelease`: the number of the ABI alpha the module was built against, and zero for a final version. The version word, the size of the structure and its offsets do not change. `liara-interfaces` generates the constant beside the three version components, and `abi_version_str` carries the full text.

**An alpha is compatible with itself and nothing else.** If either side of a negotiation has a non-zero number, both the version word and the number must be equal. It is the lockstep rule 3 of ADR 0005 applies to 0.0.x, for the same reason.

**The field and the rule ship in ABI 1.0.0**, where the number is always zero. Renaming a field breaks source code, 1.0.0 is a breaking release already, and every host from 1.0.0 on then refuses an alpha it was not built for.

**What is built against an alpha is released as an alpha.** A module, a framework or a launcher whose ABI is a pre-release does not publish a final version, because a final version would promise a compatibility its contract does not have.

**An alpha has no row in `manifest.json`.** It is described by the `dev` row of the manifest it was tagged with, whose `abi` names the exact ABI version. The table keeps listing final versions, each of which still needs its row.

**`latest` never names an alpha.** It stays on the last final version, in `metadata.latest` and on the documentation site. A reader who follows `latest` wants something that will still be true next week.

**One alpha per module is documented at a time.** Publishing any version retires the documentation of every alpha that precedes it in SemVer order. An alpha is therefore retired by the next alpha or by the final version, including when 1.1.0-alpha.2 is followed by 2.0.0-alpha.1 and 1.1.0 never exists. The new version is published first and named as the successor, so a link to the old one gets the page that says where to go, with a `410`. The version selector shows the alpha that is online and never the retired ones.

## Entering and leaving

One commit moves a repository into the alpha phase. In `release-please-config.json` it sets `versioning` to `prerelease`, `prerelease` to `true` and `prerelease-type` to `alpha.1`, and removes the entry that writes `$.metadata.latest`. Without that removal, release-please would write the alpha there.

One commit moves it out, by setting `prerelease` to `false` and restoring the entry. If nothing releasable has landed since the last alpha, that commit carries a `Release-As:` footer naming the final version.

## What has to change first

- **`liara-interfaces`**: the field, the rule, the generated constant and the version string. `liara_abi_oracle` parses three numbers and rejects anything after them, so it has to learn the suffix.
- **The framework**: `ModulesAreCompatible` passes a version word alone and has to pass the number with it.
- **CMake, in every repository**: `project(VERSION)` rejects a suffix. The version read from `.release-please-manifest.json` is split into its numeric part and its alpha number.
- **The manifest schema**: `abi` accepts an alpha. The keys of `versions` still do not.
- **`.github`**: `resolve_module_refs.py` accepts an alpha as a ref. The manifest check requires no row for an alpha, and refuses one in `metadata.latest` or a final version whose ABI is an alpha.
- **The documentation site**: the release workflow retires the preceding alphas, the index lists the one that is online, and the version sorts and the banner understand the suffix.

## Alternatives considered

**Accumulating on `main` until the milestone ends**, as v0.1 did. It needs no tooling. It lost because it gives up intermediate releases altogether, and a milestone longer than v0.1 makes that worse.

**Raising the major on every breaking change.** Honest SemVer, and majors are free. It lost on the cascade: each one asks every module for a new row and a release, for a contract that will be replaced within days.

**Taking bits from the version word.** The number would travel with the version, and no signature would change. It lost because it redefines a word already compiled into released modules, and because a final version has to sort after its own alphas, so the plain layout gives the wrong order.

**Negotiating on the version string.** `abi_version_str` already exists and would hold the suffix. It lost for the reason ADR 0005 gave: the first check a host makes should not be parsing text.

**Publishing no documentation for alphas**, and sending their readers to `dev`. This is the closest contender, since it removes the retirement work entirely. It lost because `dev` moves with every merge, so whoever builds against an alpha would read about headers they do not have.

**Letting `latest` follow alphas.** It would put the newest pages in front of everyone. It lost because `latest` is the default landing page, and it would describe an interface that the final version may not keep.

## Consequences

An alpha of the ABI is only useful once the modules have been rebuilt against it, so publishing one means releasing the set. The number of majors goes down, and the number of releases does not have to go up: a release pull request can wait, and an alpha is worth cutting only when something needs a released set.

`EXACT` starts to mean what it says for unfinished versions. The price is that two alphas refuse each other even when nothing incompatible separates them.

The final version's changelog section lists what landed since the last alpha. The rest stays under the alphas' own sections, so the summary of a major is written by hand if one is wanted.

A pinned link to an alpha's documentation stops working within weeks, by design. Its headers and its release remain on GitHub.

`metadata.latest` is protected by a configuration entry that somebody has to remove and restore. The manifest check catches forgetting the first. Nothing catches forgetting the second except `latest` staying behind.

## Revisit if

- An alpha has to be consumed by someone who cannot rebuild against each new one.
- A second channel becomes necessary, a beta or a release candidate, since one number does not order two channels.
- A major needs a fix while the next one is in alpha, which `main` alone cannot release.
- A milestone ends without anything having consumed one of its alphas.
