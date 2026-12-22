---
title: Provider update command research and design
date: '2026-11-15'
status: draft
scope: Mac CLI updates and independently managed daemon update boundaries.
---

# Provider update command research and design

The operator narrowed the release on 2026-11-15: “OK, ship Harness with nothing in it about updating the desktop apps. Known limitation.” Desktop-app updates are unsupported. Earlier investigation and qualification attempts remain in immutable activity records and Git history; they are not current implementation guidance.

## Supported update contract

Use `harness update claude|codex`, defaulting to CLI. Repeat `--component cli|daemon`, or use `--all` (Claude CLI only; Codex CLI plus managed daemon). Dry run performs bounded local metadata/help/version observations without an updater, release-feed request, update lock or native input. Unknown and unchanged observations remain distinct. Existing read-only inventory remains separate.

Claude native CLI delegates once to `claude update` under its configured channel and restrictions. Other installation layouts report their actual required package-manager route as unavailable rather than claiming replacement. The supervisor is coupled to Claude Code, with no independently exposed package update. Official automatic migration excludes working, waiting and attached sessions; manual restart/respawn is not part of this command.

Codex CLI delegates once to its installed native `update` command. Its updater child removes only inherited CODEX_MANAGED_BY_VITE_PLUS/PNPM/NPM/BUN hints from a private environment copy. The actual selected launcher may establish fresh provenance; other environment, home/auth/config, PATH and native permissions remain inherited. The tagged native detector checks hint presence before executable detection, so a borrowed hosting hint can select a different installation. Unknown direct-binary layouts retain the vendor’s unsupported result.

Codex daemon uses only `codex app-server daemon update`, whose managed package is independent of the invoking CLI. It is source/offline-qualified, not live-qualified. The separate native version report must establish installed package, running/stopped disposition and running version when running before mutation; missing/unknown evidence refuses the entire selection. After execution, installed/running version agreement and preserved disposition are required for service restoration. Active or queued shared-daemon work may be interrupted. Session/client continuity remains unqualified even when native service restoration is verified. This source release performs no denied probe or daemon restart.

The caller owns current complete affected scope and dispatch custody. The host/provider cooperative lock only excludes other cooperating Harness updates sharing HARNESS_STATE_DIR; native clients and automatic updaters can race. Execute CLI before daemon, one attempt each. Possible mutation followed by error, output limit, timeout or lost after-observation stops subsequent components and remains uncertain, with no automatic retry, rollback or session replay. Cleanup signals only the known owned updater leader while alive; surviving descendants are not inferred disposable from process-group membership and remain unsignalled with explicit unknown cleanup.

## Actual CLI qualification

As of 2026-11-15, installed help was researched for Claude Code 2.1.325 and Codex CLI 0.166.0. The corrected public updater advanced the selected standalone Codex 0.166.0 to 0.169.0 on a primary macOS host. Independent version/path observations confirmed the new release directory while unrelated npm installations remained byte-identical. An earlier borrowed package-manager hint had selected npm instead; actual native output and official precedence established that mismatch rather than inferring busy-worker deferral from an unchanged version.

A second macOS host’s earlier native update advanced its standalone 0.167.0 to 0.169.0; the corrected exact-source copy later completed a native check with 0.169.0 unchanged and independent after-version confirmation. Both hosts’ Claude native CLI updaters completed with 2.1.325 unchanged, within coordinated scope. Native exits were zero and no surviving updater group or descendant signals were reported. No manual supervisor restart or input replay occurred. These facts qualify selected installed targets, not every running worker or a daemon version. Busy work can defer native migration; it does not explain the proven standalone/npm mismatch.

One remote command lost SSH transport and remains failed. Successful read-only reconciliation found no mandatory retained qualification directory that had to precede an updater; a separate stdin-based exact-source preparation/dry-run succeeded before the deliberate native check. No failed transport was counted as an update. Exact outputs/source hashes and failed attempts remain host-local evidence.

## Installation standardization remains separate

The operator also requested removing the least-supported installation. As of/retrieved 2026-11-15, the official CLI quickstart presents standalone first, while official documentation explicitly also supports npm and Homebrew; neither establishes a lower vendor support tier or npm deprecation. Standalone is an operational recommendation, not a vendor support ranking. When multiple package-manager installations coexist (such as standalone, Homebrew-prefix npm, and NVM npm), interactive and noninteractive shells can resolve different binaries; removing one secondary installation alone does not standardize interactive use. An empty bounded textual dependency scan does not prove live-process independence.

No package removal, PATH/startup-file change, Node installation or global configuration change has occurred. A later explicitly settled removal scope must preserve package versions, launcher targets and startup bytes; establish affected-owner custody; retain native sessions/data/credentials; remove only the selected package through its existing manager; and verify interactive/noninteractive resolution. Recovery through the original channel needs actual package availability, not a promised old download. This separate unresolved cleanup does not block the narrowed CLI source release.

## Sources and remaining limits

Living documents observed/retrieved 2026-11-15, publication date unspecified unless stated: [Claude setup](https://code.claude.com/docs/en/setup#update-manually), [channel excerpt](../docs/claude-release-channel.txt), [supervisor migration](https://code.claude.com/docs/en/agent-view#the-supervisor-process), [Codex CLI quickstart](https://learn.chatgpt.com/docs/codex/cli), [official repository](https://github.com/openai/codex). Tagged Codex 0.166.0 source, retrieved 2026-11-15: [update route](../docs/codex-update-route-0.166.0.rs), [install-context precedence/fallback](../docs/codex-install-context-0.166.0.rs), [native daemon output](../docs/codex-update-output-0.166.0.rs). These establish available routes, not a completed managed-daemon update.

The original daemon-version/process-list denial remains unresolved; no retry or alternate route is authorized. Managed daemon installed/running versions and complete hosted-session continuity are unobserved. No public publication, release tag, history transition, credential/permission change or all-installed-components-current claim follows from the private verified CLI release.
