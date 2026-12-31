---
title: "ADR 0021: Software Vulkan on the Windows runners"
description: Why the Windows legs of CI run the GPU and display tests on lavapipe, Mesa's CPU driver, why Linux does not, and what still takes a Windows machine to check.
sidebar:
    label: "0021 · Software Vulkan on Windows CI"
    order: 21
---

| Status   | Date       | Deciders |
|----------|------------|----------|
| Accepted | 2026-12-31 | Antoine  |

## Context

[ADR 0016](../0016-vulkan-loaded-at-run-time/) left one question open, deferred on 2026-09-20: whether CI should have a Vulkan. Until now it had none, and both tiers excluded the tests labelled `gpu` or `display`, nine of them as of v0.1.

Linux and Windows do not lose the same thing to that exclusion. The engine is developed on Arch Linux, so those nine tests run there daily, validation layer included, and a regression is seen the same day. Windows is compiled by three legs and executed by nobody: the Win32 surface, the swapchain on it and the window itself had never run when this record was written. Checking them means rebooting the development machine into another system, which is long enough a detour that it does not happen.

## Decision

**The three Windows legs run the `gpu` and `display` tests on lavapipe**, the Vulkan driver of Mesa that computes everything on the CPU. A GitHub-hosted Windows runner has a desktop session, so a window can be opened on it. The step runs exactly the labels that the ordinary test step excludes, `launcher_present` included: a window, a surface, a swapchain and 120 frames, failing on any validation message.

**It runs after the ordinary tests, in the same job.** Two tests check what the renderer does without a Vulkan driver, by pointing `VK_DRIVER_FILES` at a file that does not exist. The jobs run elevated, and the Vulkan loader ignores that variable in an elevated process, so once a driver is registered nothing hides it. Before the installation those tests find no loader at all, which is the case they cover. Sharing the job also avoids a second build.

**Three archives are pinned by version and SHA-256**, in `scripts/install-software-vulkan-windows.sh` of the `.github` repository: the loader and the validation layer from LunarG, lavapipe from mesa-dist-win, which builds Mesa for Windows. The driver and the layer are declared in the registry, the one place an elevated loader reads.

**The `windows-release` leg also uploads the launcher and its DLLs**, kept for seven days. It can then be started without building it, on a Windows machine or under Wine.

**A failure blocks the merge**, like any other test of the leg.

## Alternatives considered

Five:

**Wine on the development machine.** It costs no reboot, and a launcher that runs under it is a good sign. Rejected as the check, because it replaces the parts in question: the window manager and the Vulkan surface are Wine's, translated to the Linux ones. It stays useful by hand, which is what the uploaded launcher is for.

**A Windows virtual machine**, on the development machine. It runs the real system, and it is one more machine to keep up to date, started by hand, so checked when somebody thinks of it. Without passing a GPU through to it, it would also draw on lavapipe.

**A runner with a GPU.** It would test a real driver. GitHub bills its GPU runners by the minute, and a self-hosted one is a machine to operate, which [ADR 0008](../0008-two-tier-ci/) already declined for Arch.

**SwiftShader**, Google's CPU implementation of Vulkan. It would do the same job. Lavapipe won on what it shares with the rest of the project: it comes from Mesa, like the drivers of the development machine, and it is published prebuilt for Windows with a hash for each archive.

**The same thing on Linux.** Lavapipe is one package there, and a virtual X server would provide the display. Left out for now, since those tests already run on Linux every day.

## Consequences

"The launcher runs on Windows" becomes something every pull request checks, in each repository that calls the workflow.

It does not become "the launcher works on a Windows machine". Lavapipe is not the driver a player has, and it is more forgiving about timing and memory than a GPU. Nobody looks at the window, and nothing in CI resizes it, minimizes it or closes it with its button. `test_renderer_resize_cxx` is skipped, since lavapipe does not offer `VK_EXT_headless_surface` on Windows. One run on a real Windows machine therefore stays due before a milestone closes.

Each Windows leg downloads about 360 MB more, most of it the SDK installer that the validation layer is extracted from, and depends on two more sites being up. The versions are raised by hand, with their hashes.

The renderer keeps loading Vulkan at run time. The Linux runners still have no loader, and neither have the Windows ones during the ordinary tests, so the reasoning of ADR 0016 holds.

## Revisit if

- The step fails for reasons that come from the driver or the runner rather than from the engine. Making it informative rather than blocking would be the first thing to try.
- A contributor works on Windows daily, which gives Windows what Linux has.
- The `gpu` tests stop being run daily on Linux, or a Linux regression reaches `main` that they would have caught.
- The renderer needs a feature lavapipe does not have.
