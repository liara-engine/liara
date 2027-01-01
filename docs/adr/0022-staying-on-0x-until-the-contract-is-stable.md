---
title: "ADR 0022: Staying on 0.x until the contract is stable"
description: Why the ABI that draws the first triangle is 0.3.0 and not 1.0.0, and how version negotiation reads a 0.x number so that a breaking minor is refused.
sidebar:
    label: "0022 · Staying on 0.x"
    order: 22
---

| Status   | Date       | Deciders |
|----------|------------|----------|
| Accepted | 2027-01-01 | Antoine  |

Adds one rule to [ADR 0005](../0005-version-encoding-and-compatibility/), and reverses the version policy the roadmap had carried since Phase 0 closed.

## Context

When Phase 0 closed, I decided that a repository's first breaking change would take it to 1.0.0, and that each one after would raise the major. Under 0.x only two components move, the minor and the patch, and a contract that breaks on purpose seemed to need all three.

The first release under that policy was about to be ABI 1.0.0, with v0.1. That ABI draws one triangle. Its render packet is an experiment v0.2 replaces wholesale, and the math types, the entities and the assets are not in it yet. A reader takes 1.0.0 as a promise of stability, and this one would have been followed by 2.0.0 one milestone later.

Going back to 0.x exposed a defect in the negotiation. Before 1.0.0, a breaking change raises the minor. `liara_version_provides` compared 0.x versions as it compares 1.x ones, so a provided 0.4.0 satisfied a required 0.3.0, and a host built for v0.1 would have accepted a module built against the packet of v0.2. That was never the intent. The rule had been written with additive minors in mind, and the self-test of `liara_abi_oracle` even asserted that 0.2.0 satisfies 0.1.0.

## Decision

**Every repository that follows the milestones stays on 0.x.** That covers `liara-interfaces`, the modules, and the packages of the meta repository. A breaking change raises the minor, a feature or a fix raises the patch. The ABI of v0.1 is 0.3.0.

**1.0.0 is released on purpose.** A `feat!` cannot produce it, and a `Release-As: 1.0.0` footer can. For the contract it means that breaking it has become something to avoid, which [v1.0](../../roadmap/v1-0/) describes as the API freeze.

**While the major is 0, negotiation requires equal minors, and a provided patch at or above the required one.** The rule sits between rules 3 and 4 of ADR 0005. The 0.0.x lockstep is tested before it, and from 1.0.0 the comparison of minors is unchanged.

| Provided | Required | Before         | Now            |
|----------|----------|----------------|----------------|
| 0.4.0    | 0.3.0    | `COMPATIBLE`   | `INCOMPATIBLE` |
| 0.3.0    | 0.3.1    | `COMPATIBLE`   | `INCOMPATIBLE` |
| 0.3.1    | 0.3.0    | `COMPATIBLE`   | `COMPATIBLE`   |
| 0.3.0    | 0.4.0    | `INCOMPATIBLE` | `INCOMPATIBLE` |

The rule ships in ABI 0.3.0.

## Alternatives considered

**Releasing 1.0.0 as planned.** Majors are free, the negotiation already handled them, and `feat` and `fix` would stay distinguishable in the number. It lost on what the number says to somebody who has not read the roadmap, since 1.0.0 means "stable" everywhere else.

**Staying on 0.x and keeping the negotiation as it was.** It would have cost nothing to write. It lost because the failure is a module reading a structure with another layout, which is undefined behavior at the first frame where a refusal at load was possible.

**Ignoring the patch under 0.x**, and comparing minors alone. A host would then accept a module built one documentation fix earlier. It lost because the patch also carries the additions: a module built against 0.3.0 may lack a function that a 0.3.1 host calls.

**Raising the minor for features too**, by turning on `bump-minor-pre-major` alone. The patch would go back to meaning a fix. It lost because a minor would then say "breaking or not", and the negotiation would have to refuse every addition.

## Consequences

A `feat` and a `fix` produce the same bump until 1.0.0, so the changelog is the only place that tells them apart.

A host refuses a module built against an older patch of the same minor, including when that patch only changed a comment. Modules are therefore rebuilt and released after any ABI release whose host is meant to load them.

The correspondence between a milestone and a major is gone. v0.1 ships ABI 0.3.0, and v0.2 is expected to ship 0.4.0. The manifests say which versions go together, as they did before.

Records [0003](../0003-the-host-composes-modules/), [0018](../0018-a-fixed-time-step/), [0019](../0019-the-renderer-recreates-its-swapchain/) and [0020](../0020-pre-releases-between-two-abi-versions/) were written under the previous policy. Where they name ABI 1.0.0 as the release of v0.1, read 0.3.0. Where they name 2.0.0 as the one of v0.2, read 0.4.0.

Launcher 0.1.2 was written with the old comparison and would accept a module built against ABI 0.3.0. A tag does not change after the fact, so that launcher is only to be used with modules built against the ABI its manifest row names.

## Revisit if

- Somebody outside the project ships a module, and needs the contract to hold for longer than one milestone.
- Rebuilding every module for an ABI patch costs more than an evening.
- The ABI goes through a whole milestone without a breaking change.
