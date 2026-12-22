---
title: Provider lifecycle evidence and session access
date: 2026-11-10
status: draft
scope: Generic local provider inventory, activity, release planning and command-first exact-session access.
---

# Provider lifecycle evidence and session access

Automation callers need to identify the provider and native namespace owning a session, inspect present activity and versions, and plan maintenance without mistaking installed software or saved history for live evidence. The operator approved these capabilities and provider-independent interactive attachment, preserving native identity, history and permissions. Harness supplies provider evidence and mechanics; callers own registration, scope selection, dispatch pause/drain and maintenance policy.

## Outcomes

Inventory reports the host, native namespace and owning endpoint where observed, installed CLI and desktop versions, and the running process/daemon version where independently established. Each observation carries its source and time. A newly installed executable's version is not evidence of an already running process's version. Missing, unsupported, unreadable and incomplete coverage remain explicit. Historical qualification is not current-version proof.

Activity distinguishes executing, awaiting input, awaiting approval, queued, idle and unknown only when actual native evidence supports the distinction. Loaded/process existence, saved active disposition, transcript mtime and low CPU do not prove work is finished. Last native activity time is separate from query time. Quiescence reports scoped observations, unknowns, coverage gaps and races with other native clients; it cannot promise an unconditional barrier.

## Claude input attention

The operator authorized additive read-only prompt attention reporting on 2026-11-19. Optional `data.activity.attention="needs_input"` describes a stable exact live background tuple with process status waiting, job state blocked and one recognized waiting reason, identical across both roster observations. It grants no input, approval or quiescence authority; existing state/status semantics remain intact. Raw native waiting reason is bounded to 100 characters and null when absent, malformed or different between observations. Missing attention proves nothing about whether input is needed.

Retrieved 2026-11-19: the official agent-view JSON contract's [live waiting field/literal excerpt](../docs/claude-agent-json-state.txt) documents process-field presence and five waiting reasons. Synthetic fixtures test that documented shape. As of 2026-11-19, two installed Claude Code 2.1.328 environments yielded no waiting rows in read-only samples; no contemporaneous rendered Needs Input/JSON pair was observed. Positive native attention remains unqualified for installed versions. Historical observations and documentation do not establish this candidate's native qualification or adoption. Do not stimulate active work to manufacture a fixture.

Release checks compare authoritative available component/channel versions with installed and independently observed running versions. Upgrade plans name affected sessions/components, shared-daemon scope, required restarts, preservation claims and their qualification. Execution mechanics may be built and tested offline. This work does not authorize actual installed CLI, desktop, daemon or worker upgrades/restarts. Any necessary live upgrade qualification requires a concrete separately reviewed bounded plan. Desktop updater and per-session preservation claims remain unqualified until evidenced.

The CLI grammar becomes `harness <subcommand> [<claude|codex>] <other params...>`. `new` requires a provider. Existing-session commands infer actual ownership, with an explicit provider as a real filter/disambiguator. No-session commands default to both providers with explicit filtering. No vendor-first compatibility shim remains. The bounded one-shot `harness rpc` transport preserves explicit safe machine targets and appears in help.

`harness attach SESSION_UUID` and `harness attach codex SESSION_UUID` select actual provider, local account/namespace and exact daemon endpoint. UUID syntax never implies ownership. No match, multiple matches, unknown endpoint or incomplete/unreadable discovery refuse safely. Interactive attachment preserves native terminal, signal and exit semantics and never silently creates a session or selects another daemon. Actual vendor argv must be verified; examples are desired ergonomics rather than syntax evidence.

## Delivery and qualification

Use coherent reviewed phases: independently useful read-only lifecycle evidence first; provider resolution and interactive access next; release checks and maintenance planning after that foundation. Preserve completed naming history and its partial vendor qualification. Build real offline falsifying checks, document unqualified paths, and prepare exact-source private artifacts. Qualified scope-owned commits and nonforced fast-forward pushes to the existing private origin follow the repository delivery rules. After all requested improvements are complete, local consumer integration and a coordinated combined cutover are authorized subject to actual qualification and custody. This is separate from public/client release. No public publication, credentials, grants, global settings, trust changes, hooks, business-session test or denial bypass is authorized. Previously denied daemon-version and process-list probes must not be retried through another route.

After completing the improvements, verify the requested Fable 5.2 identity against authoritative actual provider/model metadata and newly started owned worker evidence before claiming it is available or selected. A display alias, request flag or configured default alone is insufficient. Preserve ambiguity rather than substituting an assumed model.
