---
title: 'Existing-worker controls: qualification and recommendations'
date: '2026-11-07'
status: draft
scope: Qualify between-turn model and effort controls, context reset and compaction,
  capacity observation and hook-free completion for existing Claude and Codex workers.
---

# Existing-worker controls: qualification and recommendations

This brief records qualification of controls for **already-existing workers**, combines the model/effort and context/completion spikes, and recommends the smallest useful Harness additions. The priority is **between tasks, hence between turns**. Mid-turn inference changes are not a goal. These are findings and proposed interfaces, not implemented Harness operations or a production acceptance claim.

## Decision

Add native, scoped controls rather than a single cross-vendor command that hides persistence or ownership. Start with observable state and completion watching, then between-turn model/effort defaults and compaction. Treat context clearing as an explicit conversation-identity handoff. No hooks are necessary for the qualified paths; complete knowledge of arbitrary descendants is not available on every transport.

| Capability | Codex managed worker | Claude original headless stream | Claude interactive/background worker |
|---|---|---|---|
| Model/effort between turns | Experimental `thread/settings/update`, readback and next-turn evidence qualified | Native model and in-memory flag controls qualified when the original stream is owned | Observed picker with explicit session-only action qualified; ordinary commands can change defaults |
| Context occupancy/capacity | Native usage event with recent versus cumulative counters and nullable window | `get_context_usage`, summary/full, qualified | `/context` estimated, rounded UI qualified |
| Compact current context | `thread/compact/start` plus correlated compaction item and terminal turn qualified | `/compact` plus native boundary and successful result qualified | `/compact` plus native boundary and terminal UI qualified |
| Clear conversation context | New `thread/start` UUID; no qualified in-place clear | `/clear` rotates UUID in the same process | `/clear` rotates live conversation UUID; stopped roster has an important caveat |
| Observe turn end/child work | Correlated turn events plus background-terminal inventory qualified | Result, task events and owned-stream background snapshots qualified | Native transcript/roster observations are weaker than an owned event stream; full watch contract not qualified |

A terminal turn does not mean that child work or a business task has finished. Both vendors actually ended a synthetic parent turn while its eight-second subprocess remained alive. Claude subsequently woke for a second turn. An empty background inventory is evidence about that inventory at that moment, not proof that every agent, remote task or future wake-up has ceased.

## Qualification boundary and evidence

Research ran on 2026-11-07 against an owned pre-release Harness baseline. Claude Code was **2.1.319**. The official Codex CLI/proxy was **0.166.0**, connecting to an already-running managed app-server **0.167.0**. This version distinction matters: generated client schemas alone do not establish server capability. Native requests went through the supported CLI proxy, not a private socket implementation. Python 3.11.14 was spike instrumentation, not a change to the project toolchain. No SDK wrapper was installed or qualified.

Pre-release qualification manifests and raw spike outputs are deliberately excluded from this public source repository because raw native output can include local configuration context. Re-run bounded disposable fixtures on your target host to collect fresh local evidence.

A quiet-window constraint was respected during research: tiny sequential disposable probes, source/schema reads and reporting only. No builds, broad suites, stress tests, production input or daemon restarts were run. Existing permissions and trust were retained. A previously trusted fixture cwd was used for the background probes without editing that project or controlling its workers. Default-file hashes were compared before and after. No hooks were installed; existing native hooks, when present, were left unchanged and were not treated as completion proof. This research does not borrow earlier release test counts as qualification of these controls.

## Model and effort: findings for between-turn control

### Codex

`thread/settings/update` with `experimentalApi` negotiated changed the existing thread's future defaults. Exact thread readback and the subsequent saved native `turn_context` showed the intended canonical model and effort. An idle change survived archive/unarchive/resume **without requiring another user input**. In a normally completed busy-turn trial, the captured turn kept Sol/low while the next turn captured Luna/medium. The operation is therefore a future-defaults path, not a reason to pursue active-inference mutation.

There is a persistence race to preserve: a busy update followed immediately by archive/interruption, before a subsequent turn captured the new defaults, resumed with the old settings. Do not generalize that result to the separately demonstrated idle durability. Prefer an idle precondition for the intended between-task use, record the observed turn, and confirm again after resume.

`turn/start` model/effort overrides were **sticky**, affecting current and future turns and surviving resume. They are not a native one-turn override facility. Harness should initially expose session defaults; it should not promise `next_turn_only` by setting and automatically restoring defaults across races. A restore could overwrite another client's choice.

Support and input validation are separate. Without experimental negotiation the server returned native `-32600`; active `turn/settings/update` returned `-32600`, requiring the disabled `step_model_switching` feature. No feature was enabled. Active-turn control is excluded from the current goal. A bounded feature-list page did not locate the flag, which is not proof of absence from the whole catalog. The actual request error establishes the current runtime limitation.

The native thread-default setter acknowledged invalid model and effort strings and read them back. Valid values were restored before inference. Validate against the actual model list and advertised effort set; `{}` means acknowledgment, not semantic validation or proof of applied inference settings. Sol's advertised `ultra` mode described delegation, not merely more reasoning; it was not selected. Do not silently introduce delegation as an effort setting.

### Claude original headless stream

On an owned native stream-json process, `set_model` with `sonnet` resolved to the canonical model, and assistant records showed that model. `apply_flag_settings` with `effortLevel` changed in-memory effort; native effort/status observations matched the idle high/medium changes. Model selection survived a discriminating Sonnet resume without a model flag. Transient low effort reverted to high on resume. Record persistence separately for each setting and transport.

These controls require the **original writable control stream**. A UUID or a readable transcript is not ownership of another process's stdin. Harness cannot obtain this route for an arbitrary existing interactive worker by launching a second writer against it. Public SDK model controls are preferable when a managed controller already exists; the tested raw wire is version-qualified, not a promise of compatibility with every SDK release. The TypeScript public reference includes flag settings; Python's public reference did not provide an equivalent effort setter when checked.

A request-start race acknowledged a new model before an already pending response completed using the old model; the following response used the new model. This was not a test after the first generated token, and no further active-inference spikes are recommended. An invalid effort value also received acknowledgment; no inference was attempted under that value. Validate advertised values and distinguish intended, acknowledged and observed settings.

### Claude interactive/background

The qualified path is an observed picker interaction. Bare `/model` opened the model picker; its advertised **`s` action selected for this session only**. A native cache-warning confirmation was observed and handled only for the requested settings change. Bare `/effort` opened a slider; arrows and the advertised session-only action changed high and then medium. Sonnet/medium survived an exact stop/revive, with default-file hashes unchanged.

Do not blindly inject `/model <name>` or `/effort <level>`: their default-saving behavior is unsuitable for this task. Model choices, labels, keybindings and dialogs are version-dependent. An unfamiliar prompt is a typed operation error, not authority to change trust, permissions or defaults. A settings-picker interaction is a specific vendor control; it must not become a composer-verification gate for ordinary mechanical message delivery.

## Context capacity and occupancy

A common result should retain **vendor-reported fields and their meaning**, not invent a universal precise percentage. Include model, native capacity/window, units, source, observation time, associated turn, freshness and estimation mode; return unknown/unavailable explicitly. Keep context occupancy distinct from cumulative billed usage, output limits and compaction reserves.

### Codex usage

The qualified source is `thread/tokenUsage/updated` with `last`, `total` and nullable `modelContextWindow`, supplemented by saved native token-count records for the owned fixture. `thread/read` does not expose an equivalent current-usage field in the installed schema. Before a first response, a new thread did not provide a useful usage observation. Fresh identity is not evidence of zero occupancy.

The seed response reported recent total **37,352 tokens** and a **258,400-token window**. After compaction, cumulative total stayed 37,352 while recent total became **43,470**, with recent input/output counters zero. After a further response, cumulative total became 74,796 and recent total 37,444. The compaction observation is a context estimate, not a normal billable response counter. A tiny conversation can compact successfully without reducing that reported estimate.

Pinned native protocol source distinguishes accumulating response totals from recent context usage. Codex's UI remaining-percent calculation also applies a baseline adjustment; it is not simply the complement of raw usage/window. Preserve native quantities and provenance instead of labeling a derived ratio as the native UI value.

### Claude owned stream and interactive view

`get_context_usage` summary and full were both qualified on the owned headless stream. Before any model response, summary already reported **28,560 tokens** from loaded static context. After a tiny response, full and summary agreed on **29,619 / 1,000,000**, rounded 3%, while category breakdowns differed slightly. These modes are not interchangeable precision claims. The public reference distinguishes local/last-usage summary from a full token-count request, which may incur an additional provider request. Keep that cost/freshness choice explicit.

The manual-compaction boundary reported 29,623 pre-tokens and 1,247 post-tokens, but the subsequent whole-context summary was **30,369**, including the static prefix. The boundary's post-token count is not the entire next request's context occupancy. After clear, summary was **28,692**, including memory/system content and 132 message tokens. Clearing conversation history does not remove instructions, memories, skills or tools.

On the background interactive fixture, `/context` displayed **81.3k / 1m (8%)**, explicitly estimated categories and a 33k compaction buffer. After clear, it displayed **60.8k / 1m (6%)**, including 130 message tokens and retained static categories. These are rounded screen observations, not an exact token-count API response. No expanded memory-file or private context listing was requested. Return aggregate counts by default; full source content should not be included in a context meter.

Preserve `maxTokens`, `rawMaxTokens`, auto-compaction threshold/window and buffer separately. Do not assume an effective auto-compaction window equals a model's theoretical maximum, or sum free/buffer/deferred categories into used tokens. Capacity and estimates can change with model, runtime configuration, tool loading and resume.

## Clearing versus compaction

### Clear means a fresh conversation identity

No generic in-place Codex clear was established by the installed native contract. `thread/goal/clear` clears a goal, not context; rollback/revert operations alter history and were not used. The supported qualified alternative is a new `thread/start`, preserving the old thread and explicitly returning the new UUID. A fresh empty thread's immediate `thread/turns/list` returned native `-32600` because it was not materialized before a first user message. No hidden seed input was sent just to manufacture history. Report that lifecycle state honestly.

Claude `/clear` rotated the conversation UUID to a new UUID in the same headless process. The old transcript prefix remained intact. A subsequent synthetic recall check lacked the old code. In the background fixture, clear rotated the conversation UUID while native job/PID remained the same, and the screen reset. Both history files survived.

The stopped background job later advertised the **original** UUID, not the observed cleared conversation UUID. No resume was performed to explain or work around this discrepancy. A proposed clear API must journal old/new conversation IDs plus stable native job identity, preserve the observed handoff and report lifecycle uncertainty. It must not silently relabel a stopped roster entry or claim the rotation is durably resumable. That background persistence detail needs a separate bounded follow-up before a production clear operation can promise it.

### Compaction keeps identity and needs terminal evidence

Codex `thread/compact/start` returned `{}` before compaction finished. The owned stream then emitted a matching turn start, context-compaction item start/completion and a correlated **`turn/completed` with status `completed`**. A subsequent tiny response completed on the same UUID. This is demonstrated terminal completion, not an inference from request acceptance or a lower token count.

Claude headless `/compact` produced compacting status, a manual `compact_boundary` and a successful result on the same UUID. The boundary recorded a duration of 8,785ms and pre/post counts; the next synthetic recall response retained the code. Background `/compact` produced a manual native boundary at **18:26:14.243Z**, duration 8,936ms, pre/post 81,763/14,413, plus the terminal `Compacted` UI. Old history prefixes survived both paths.

No deliberately induced post-acceptance compaction failure or disconnect was exercised. A timeout, lost transport, interrupted turn or missing terminal boundary must remain unknown/failed according to observed evidence; do not automatically repeat compaction. Preserve native errors and correlate operation, thread, turn and compaction item/boundary IDs. An ordinary completed user turn without a compaction item/boundary is not compaction proof.

## Hook-free completion and child work

### The demonstrated distinction

The Codex subprocess fixture completed its parent turn at **18:21:52.702 UTC** while `thread/backgroundTerminals/list` still contained the running `/bin/sleep 8` child process and its command-execution item. Its command-execution item completed at **18:21:59.321**, after which the inventory was empty. No new parent turn was observed in that bounded interval. The two terminal facts are different events.

The Claude subprocess fixture emitted a successful parent result at **18:19:34.809431**, followed by native idle state, while its background task remained in the background set. The task completed at **18:19:42.047**, notification and empty set followed, then the session became running again and produced a second result at **18:19:43.830387**. This directly demonstrates a finished turn, outstanding child work, and a subsequent wake-up turn without installing hooks.

Claude's optional native session-state events were enabled only in the disposable process environment. Existing processes without that setting cannot be assumed to emit the same events. The result and task streams still have their own meaning. The repeated owned `initialize` read exposed live background tasks; public SDK `backgroundTasks()` and task events provide a supported snapshot/event model. The Python SDK's result-deferral bookkeeping is selective rather than a proof that all child types are done. No live multi-agent fanout was run during the light-work window; local agents, teammates, remote agents and full descendant graphs remain schema/source findings rather than live qualification.

Codex's background-terminal inventory is experimental and paginated. Exhaust the supported bounded pagination or report partial coverage. Thread idle/status flags are not a complete child graph: installed active flags include waiting on approval/user input, while agent/tool items have their own status and identifiers. A closed proxy or a not-loaded thread is not success.

### Early reads, late attach and event races

The first context probe's immediate `thread/turns/list` reported **interrupted with no completion timestamp**, but the following `thread/read` reported **active**. This early-read inconsistency is retained unchanged. It was not accepted as trustworthy terminal completion. The owned fixture was archived and its input was never replayed. The later successful probe waited for the correlated authoritative final event.

For a late observer, subscribe before snapshotting when possible, buffer events during the read, then reconcile IDs and native state. Mark gaps, partial pages and conflicting observations. A late transcript tail can find a recorded boundary or result, but it cannot prove that no new turn began after the read, nor reconstruct every transient task event. An original Claude stream cannot be attached merely by knowing a session ID; an interactive terminal observer has weaker coverage. No new competing writer, private supervisor endpoint or hook installation is an acceptable substitute.

A proposed watch result should separate `turn_terminal`, its native status, `known_children`, `children_coverage`, `wake_observed`, `quiescent_as_of`, and `business_complete` (unknown/caller-owned). Quiescence means a bounded observation of no active turn and no known live children, not a permanent guarantee. Do not trigger retry or follow-on work from a single inconsistent early read. Require a correlated final event or stable native evidence after reconciliation, and expose residual uncertainty. Business acknowledgment and durable retry policy remain consumer concerns.

## Recommended Harness operations and priorities

These names describe proposals, not additions to the current `harness.v1` contract.

1. **Capabilities and observation first.** Report actual runtime/client versions, vendor methods available, ownership of a controllable stream, experimental capability and coverage. Add aggregate `context_usage` and bounded `watch`/`wait` operations. Observation should not start/revive/unarchive a session implicitly; return explicit unavailable/unknown. Reuse official transports and exact native identity/endpoint locks.
2. **Between-turn settings.** Start with `settings_read` and `settings_update(scope=session_defaults, require_idle=true)`. Codex uses thread defaults; Claude uses the owned stream or qualified session-only picker. Read before changing, validate supported model/effort pairs, preserve model-specific behavior, return canonical readback and distinguish native metadata from actual next-response evidence. A busy conflict is a typed error; callers can wait and deliberately retry only after reconciling state. No native compare-and-set was established, so concurrent external clients can still race despite Harness locks.
3. **Compaction uses the same watch machinery.** `compact_start` returns a request receipt and an operation identifier; `compact_wait`/generic watch follows the correlated item/boundary and terminal outcome. Include same/new identity, acknowledgment, observation source and unresolved lifecycle effects. Do not claim completion from acknowledgment, idle, transport closure or estimated savings.
4. **Clear is explicit and comes last.** Prefer a name such as `conversation_reset` with old/new identity and history-preservation semantics, not an opaque `clear_context`. Require idle and reconcile pending work first. Codex allocates a new thread; Claude uses its native command and records identity rotation. Do not automatically alter any consumer's routing identity. Qualify the background stop/resume discrepancy before promising durable clear semantics there.
5. **Keep fallback honest.** An absent owned Claude stream falls back only to the qualified interactive operation when explicitly requested; unsupported observation remains unavailable with coverage metadata. Do not silently launch a second writer, change global defaults or install hooks. Do not implement one-turn temporary settings through automatic restore, or active-turn controls outside the user's goal.

Recommended common evidence fields are operation ID, native thread/job/turn/item IDs, requested and observed values, effect scope, native error, request/terminal timestamps, version/capability, freshness, coverage, lifecycle effect and uncertainty. Distinguish pre-input/not-started errors from possible input and observed outcomes. This remains generic vendor mechanics; there is no dependency on any external orchestrator's framing, signatures, replies, message admission or task-completion policy.

## Cleanup, anomalies and reproducibility

| Fixture | Fixture class | Final evidence |
|---|---|---|
| Model/effort Codex | Disposable Codex thread | Archived, saved identity/history verified in model/effort audit |
| Model/effort Claude stream | Disposable Claude stream | All owned processes exited 0; history retained |
| Model/effort Claude background | Disposable Claude background job | Stopped after exact same-session revival; history retained |
| Codex early-read race | Disposable Codex thread | Archived with retained history; uncertain completion not replayed |
| Codex compaction | Disposable Codex thread | Archived with retained history |
| Codex fresh identity | Disposable Codex thread | Archived with retained history; no hidden user input |
| Claude context stream | Disposable Claude stream (UUID rotated on `/clear`) | Same process exited 0; old history prefix retained |
| Claude child/wake stream | Disposable Claude stream | Child naturally finished; process exited 0 |
| Codex subprocess | Disposable Codex thread | Child naturally finished; thread archived |
| Claude background context | Disposable Claude background job (UUID rotated on `/clear`) | Exact job stopped; process absent, both histories preserved, default hashes unchanged |

The final context audit at **18:32:24 UTC** independently found all four context/completion Codex fixtures archived, both headless PIDs absent, the background fixture stopped, and the default/source hashes unchanged. Only this brief, its sanitized supporting evidence and the required catalog registration were subsequently written. No production worker was used; an old absent fixture was not adopted or revived.

Two instrumentation limitations are preserved rather than erased. The fresh-thread probe exited on native unmaterialized-history error after archiving the old fixture; its finalizer's read of that already archived fixture failed, but a separate saved-state audit proved every fixture archived. The background context script completed the native stop, then indexed an empty lookup by the rotated UUID and raised `IndexError`. No stop was repeated. Exact original job metadata and absent PID independently established cleanup, while exposing the stopped-roster identity caveat above.

Reproduction requires **new disposable identities and markers**, fresh custody/default/version baselines and the same bounded request sequences. Do not rerun preserved single-run scripts against these completed or uncertain fixtures. For model/effort, compare native defaults, subsequent assistant/turn context and resume separately. For compaction, capture initiation and the correlated terminal boundary/event before measuring usage. For child completion, use a tiny self-finishing sleep and record parent terminal, child terminal, snapshots and any subsequent turn in chronological order. Preserve unknown outcomes; never replay input merely to repair missing evidence. Picker actions must follow the current observed labels and explicit session-only help.

Remaining qualification gaps are bounded: no live agent fanout or complete descendant graph; no induced post-acceptance compaction failure; no generic late-observer guarantee; no background-clear resume/persistence proof; no provider-wire effort/occupancy capture; no universal SDK-wrapper compatibility; and no active-inference control qualification or proposed feature enabling. These do not invalidate the demonstrated between-turn/native observation paths, but must remain explicit capability limits.

## Sources

Official sources were retrieved 2026-11-07. Local results above are version-bound observations; the public references explain contracts but do not upgrade those observations to universal compatibility. Vendor page text is not reproduced in this brief.

- [Claude model and effort configuration](https://code.claude.com/docs/en/model-config) — interactive persistence and session-only settings.
- [Claude TypeScript Agent SDK reference](https://code.claude.com/docs/en/agent-sdk/typescript) — control operations, context usage, result/task messages and background snapshots.
- [Claude Python Agent SDK reference](https://code.claude.com/docs/en/agent-sdk/python) and [official result/background bookkeeping](https://github.com/anthropics/claude-agent-sdk-python/blob/main/src/claude_agent_sdk/_internal/query.py) — Python control exposure and selective waiting behavior. The `main` source link is mutable; recheck before implementation.
- [Claude commands](https://code.claude.com/docs/en/commands), [context window](https://code.claude.com/docs/en/context-window) and [runtime behavior](https://code.claude.com/docs/en/how-claude-code-works) — clear, compaction and retained instructions.
- [Codex app-server reference](https://learn.chatgpt.com/docs/app-server) — initialization, lifecycle and asynchronous observation. Installed generated schemas and actual native responses remain decisive for experimental settings and background-terminal support.
- [Codex 0.167.0 protocol source](https://github.com/openai/codex/blob/rust-v0.167.0/codex-rs/protocol/src/protocol.rs) — recent/cumulative usage and context-window arithmetic.
- [Harness API specification](../project/API.md) — existing product boundary; this brief does not modify it. Exact native identity, existing permissions, single-writer custody and no replay remain constraints throughout this research.

For retained sessions, qualify the same native ID through the installed legitimate runtime and the existing workspace and authorization controls. A routine vendor or adapter update does not itself invalidate the session. Exercise the native resume operation, keeping explicit host runtime policy and executable integrity separate from historical version metadata.
