# Harness

Running AI coding workers across different command-line tools normally means juggling incompatible commands, storage layouts, terminal behaviors, and automation protocols. Harness gives you one way to start, resume, steer, and inspect AI coding workers on a machine, even when they run in different coding tools. Each tool still owns its sessions and enforces its own permissions.

**Preview (0.3.4):** Harness 0.3.4 is an early public preview release. Features, commands, and automation schemas may change, and no guarantees are made. Feedback is welcome via [GitHub Issues](https://github.com/wolfmcnally/harness/issues).

## Supported harnesses

| Harness (`provider`) | Transport & session ownership | Supported workflows | Key differences & current limits |
|---|---|---|---|
| **Claude Code** (`claude`) | Background-managed PTY (`claude --bg`/`attach`/`respawn`/`stop`) and native JSONL transcripts | `new` (exact-directory `.claude.json` trust preparation), `attach`, `steer`, `rename`, `stop`, `log`, `snapshot` (read-only `native-terminal-log`), `context`, `settings` read, `compact`/`compact-status`, `inventory`/`sessions`, `release-check`/`quiescence`/`maintenance-plan`, `update` (CLI only), optional `attention="needs_input"` | `settings` mutation (`settings_update`) unavailable; `attach` and active input refuse live interactive terminal rows; `rename` native qualification pending; no `cancel`, `create` RPC, or `daemon_ensure` |
| **OpenAI Codex** (`codex`) | Official CLI proxy to the shared `app-server` daemon | `new` (typed RPC, `sol`/`astra` family selection), `attach`, `steer` (typed literal UTF-8 RPC), `rename` (`thread/name/set`), `stop` (reversible archive), `log`, `snapshot` (temporary viewer on loaded threads), `context`, `settings` read/update, `compact`/`compact-status`, `inventory`/`sessions`, `release-check`/`quiescence`/`maintenance-plan`, `update` (CLI + daemon), `daemon_ensure` | Recovers the existing default managed daemon on `new`/`deliver`/`daemon_ensure` only; refuses resume/unarchive when another `codex` process holds the rollout open; no `cancel`, `create` RPC, or `worker_trust` |
| **Antigravity (AGY)** (`agy`) | Owned finite `agy acp` stdio frontend and native transcripts | `new` and `create` RPC (exact-directory `trustedWorkspaces` preparation, verified session-local `auto` default + clean-resume restoration), `steer`/`deliver`, `cancel`, `stop`, `log`, `context`, `settings` read (with observed `inference_model`) and update (`--execution-mode auto`), `compact`/`compact-status` (with clean same-ID revival), pending permissions (`harness.agy-permissions.v1`, opt-in Fenric Tailscale direct-to-operator resolution + graceful no-Fenric fallback + local-TTY `permission` CLI fallback), idle/closed-only `attach`, `sessions`/`inventory` (native `session/list`, owned records, macOS `Antigravity.app` desktop bundle), `release-check` (`antigravity.google/api/releases.json`), `quiescence`/`maintenance-plan`, `update` (CLI only) | Explicit `agy` provider required (omitted defaults cover Claude Code and Codex only); only Harness-created records can be mutated; live ACP `attach`, terminal `snapshot`, `rename`, and daemon/desktop updates remain unavailable |
| **Grok Build** (`grok`) | Owned finite `grok agent --no-leader stdio` ACP frontend and native session logs | `new` and `create` RPC (exact-directory `trusted_folders.toml` preparation + native `_x.ai/session/rename`), `steer`/`deliver`, native `rename` (`_x.ai/session/rename`), `cancel`, `stop` (`session/close`), `log`, `context` (live `_x.ai/session/info` + offline `signals.json`), `settings` read (with observed `inference_model`/`inference_effort`) and update (`model`, `reasoning_effort`), `compact`/`compact-status` (with clean same-ID revival), pending permissions (`harness.grok-permissions.v1`, opt-in Fenric Tailscale direct-to-operator resolution with `<vendor>-fenric.json` → shared `fenric.json` fallback + local-TTY `permission` CLI fallback), idle/closed-only `attach`, `sessions`/`inventory` (native `session/list`, owned records, macOS `Grok Build.app` desktop bundle), `release-check` (`https://x.ai/cli/stable`), `quiescence`/`maintenance-plan`, `update` (CLI only) | Explicit `grok` provider required (omitted defaults cover Claude Code and Codex only); only Harness-created records can be mutated; live ACP `attach`, terminal `snapshot`, and daemon/desktop updates remain unavailable |

## Install and quick start

**Prerequisites:** macOS (primary qualified host for `update` and kernel `F_GETPATH` path checks), Python 3.11+ (default pinned `3.14.6`), `uv` (`>= 0.9.26`), optional `zstd` for compressed transcripts/rollouts, and unmodified installed vendor CLIs (`claude`, `codex`, `agy`, and/or `grok`) already signed in and configured natively. Harness never bootstraps provider logins or global credentials.

**Source, version, and channel:** Harness `0.3.4` is distributed from a Git source checkout at [https://github.com/wolfmcnally/harness](https://github.com/wolfmcnally/harness) (check out the `v0.3.4` release tag); there is no PyPI package or binary release channel yet (`project/pyproject.toml` declares `0.3.4` with `Private :: Do Not Upload` and `package = false`). Verify your checkout's file hashes with `capabilities` (`artifacts_sha256`) rather than assuming remote or unintegrated commits are already installed on a host. Source capability, native qualification, and installed deployment are separate facts.

1. Clone the `v0.3.4` release and provision the locked isolated environment (`project/.venv`) from the repository root using the hash-pinned dependencies in `project/requirements.txt`:

```sh
git clone --branch v0.3.4 https://github.com/wolfmcnally/harness.git
cd harness
```

```sh
./bin/setup
```

2. Run offline-safe smoke checks directly against the checkout's isolated interpreter (no provider CLI, network, or model calls):

```sh
"$PWD/project/.venv/bin/python" -E -s "$PWD/project/harness" --help
```

```sh
"$PWD/project/.venv/bin/python" -E -s "$PWD/project/harness" capabilities
```

Confirm that `capabilities` returns `"status": "ok"` and reports the expected `python`, `dependencies`, `lock_directory`, and `artifacts_sha256` for your pinned checkout. To run the offline product test suite (fake vendors and isolated storage only):

```sh
./bin/test project/tests
```

3. Optional interactive launcher: install a launcher that binds the exact isolated interpreter and artifact. A symlink directly to `project/harness` uses ambient `python3` and can silently depend on unrelated global packages; it is not a qualified installation. After `./bin/setup`, this command installs the checkout's launcher into an existing, owned `~/bin` directory:

```sh
./bin/python project/install_cli.py --python "$PWD/project/.venv/bin/python" --entrypoint "$PWD/project/harness" --destination "$HOME/bin/harness"
```

The installer probes the existing virtual environment's exact dependency versions and module locations, then atomically writes only the selected launcher. It installs no packages and invokes no provider. The launcher preserves arguments, stdin, cwd and provider environment, but always executes the selected interpreter with `-E -s`, ignoring Python environment overrides and user site-packages. Existing paths refuse unless they are already the identical launcher or the caller supplies the observed exact `--expected-link` or `--expected-sha256`; no installation-channel fallback occurs. Record the old link/file before replacement for an owner-controlled restore. Each later artifact adoption must regenerate and verify this launcher with that artifact's qualified runtime, rather than repointing a bare source symlink. Automated callers should likewise use the explicit isolated interpreter and qualified artifact path shown in step 2.

### Troubleshooting

- **Wrong runtime, checkout, or hashes:** Run `type -a harness` to see which launcher your shell selects, and use `$HOME/bin/harness` (if you installed there) or the checkout-bound smoke command from step 2 when a different CLI is first on `PATH`. Run `capabilities` with your invoked launcher (`harness capabilities`) and compare `executable` and `artifacts_sha256` against your intended Git checkout, and re-run `./bin/setup` and `install_cli.py` rather than symlinking `project/harness`.
- **Session not found or incomplete coverage (`ownership-incomplete`, `unknown-session`):** Pass an explicit provider (`claude`, `codex`, or `agy`); omitted-provider lookup searches Claude Code and Codex only and refuses on any coverage gap. For a non-default Codex daemon socket, pass `--endpoint unix:///ABSOLUTE/SOCKET`.
- **Compressed history errors (`zstd-unavailable`, `compressed-storage-unavailable`):** Ensure `zstd` is available on `PATH` or in a standard macOS Homebrew bin directory.
- **Busy lock (`session-busy`):** Another Harness operation holds the cooperative UUID lock under `HARNESS_STATE_DIR/locks` (default `~/.local/state/harness/locks`); wait for it to finish rather than removing lock files.
- **Uncertain outcomes (`status: "uncertain"`, `dispatch: "possible"`):** Never blindly retry. Inspect the retained creation receipt under `HARNESS_STATE_DIR/receipts` or run read-only `log`, `reconcile`, or `compact-status` first.
- **AGY resume refusals (`agy-runtime-changed`, `agy-directory-changed`):** Verify the current `agy` executable at the approved canonical path, any configured host runtime policy, and the approved workspace. A legitimate update alone does not disqualify a saved session.
- **Detailed wire errors and limits:** See [project/API.md](project/API.md) and [manual/src/safety.md](manual/src/safety.md).

## Command overview

Use `harness <subcommand> [claude|codex|agy] <other parameters...>`. `new` requires a provider. Existing-session commands can infer the actual owning provider; an explicit provider filters that discovery. Old vendor-first forms are rejected.

| Commands | Behavior |
|---|---|
| `new` | Name and launch one background session, retaining a receipt and printing its full UUID |
| `attach` | Replace Harness with the exact native interactive client |
| `steer`, `rename`, `stop`, `cancel` | Act once on the resolved existing session (`cancel` is Antigravity-only) |
| `log`, `snapshot` | Read a saved trace or capture a running screen |
| `context`, `settings`, `compact`, `compact-status` | Read context/settings, change between-turn settings or track compaction |
| `inventory`, `sessions`, `capabilities` | Bounded provider evidence (omitted provider covers Claude and Codex for `inventory`/`sessions`; pass `agy` explicitly; `capabilities` lists all three) |
| `release-check`, `quiescence`, `maintenance-plan` | Published release evidence, scoped native activity and read-only maintenance planning |
| `update claude|codex` | Explicit Mac component updates and nonmutating dry-run plans; caller owns maintenance custody |
| `rpc` | One bounded harness.v1 JSON request on stdin/stdout |

Antigravity uses typed ACP for owned worker creation, steering, cancellation, retained native logs, settings and compaction. Existing-session delivery allows up to five minutes for native resume within a bounded call and proceeds as soon as the session is ready. Its MVP does not provide genuine terminal attach or snapshots of ACP workers. Exact-directory trust provisioning is implemented and tested; native trust enforcement remains unproved. See the [Antigravity workflow and qualification matrix](project/API.md#mvp-qualification-and-remaining-native-gaps) for actual supported outcomes and limitations.

### Plan and perform component updates

Start with a dry run:

```sh
harness update codex --component cli --dry-run
```

Select a provider and repeat `--component cli|daemon`, or use `--all`: Claude selects CLI only; Codex selects CLI and its independently managed daemon. Default selection is CLI. Unsupported selections refuse before the first update; dry run invokes no updater. Desktop-app updates are unsupported.

Real execution requires caller-owned maintenance custody over the complete affected scope. Native daemon updates can disrupt active or queued hosted work. Before/after installed and independently observed running versions, native completion and restoration are separate results; unknowns remain explicit and possible mutations are never automatically replayed. The daemon route refuses missing native disposition/version evidence and requires matching restored state/version, but remains source/offline-qualified with live service/session continuity unqualified.

As of 2026-11-15, prior-source native CLI updates qualified the selected installed targets on two macOS hosts: Codex 0.169.0, Claude Code 2.1.325. This release removes desktop automation and carries those CLI observations by source-equivalence; it does not claim a fresh native run of this candidate, loaded-client versions or consumer deployment. See the [update contract and limits](project/API.md#provider-updates-on-macos).

### Attach by session ID

```sh
harness attach SESSION_UUID
```

Use `harness attach codex SESSION_UUID --endpoint unix:///ABSOLUTE/SOCKET` to select a provider and exact endpoint. Ownership comes from native metadata and verified saved identity, never UUID appearance or a displayed name. Missing executables, failed rosters, unreadable storage, incomplete loaded lists and absent/unusable required endpoints are coverage gaps; inference refuses rather than guessing. An explicit provider excludes only the other provider's gaps. An explicit endpoint restricts ownership to Codex. Discovery covers the current host/account and configured native namespaces only; use Harness on the owning host for another machine.

Attach requires terminal stdin/stdout and directly execs the native client, preserving terminal, signal and exit behavior. It never creates a session or starts a daemon, and refuses live interactive Claude rows and Antigravity sessions (`agy` has no terminal attach). Through the shared per-provider revival path, `attach` wakes a stopped or saved-only Claude session and unarchives an archived Codex thread (refusing Codex threads open in another `codex` process). Claude's native client can resize the session to the user's terminal. Codex can resume identified saved history through its exact endpoint. Its default endpoint candidate comes from `CODEX_HOME/app-server-control/app-server-control.sock`, then must be verified with native metadata. The cooperative lock covers setup/recheck and releases at exec; external clients can race and there is no exclusion during the interactive session. As of 2026-11-10, owned native fixtures qualified explicit-provider running-background Claude attach/detach and loaded-idle Codex attach/detach with an explicit endpoint. Saved/unloaded Codex attachment and automatic cross-provider attachment remain unqualified. Pre-release qualification records are not bundled in this source checkout; re-qualify against your own installed vendor CLIs. Source capability and native qualification remain separate from installed-consumer adoption.

Ownership discovery streams the complete fixed-depth native layout under one setup deadline, normally 25 seconds, retaining at most one matching identity. It does not inherit inventory's entry-count limit. Deadline exhaustion, a concurrent file change, duplicate Claude roster identities or an incomplete native identity produces an explicit refusal, including for file log where the same association cannot be established. Slow or actively changing namespaces can therefore require a later attempt by the caller; Harness never retries automatically or treats a partial scan as absence. Unrelated transcript contents are never read.

### Create a new worker

`harness new claude --model opus --effort high --cwd /path/to/project PROMPT` and the equivalent `codex` or `agy` command create a worker in an explicit directory. Relative paths resolve from the caller directory; `~` expands to the local home. Invalid or inaccessible directories fail before creation. Omitting `--cwd` resolves the caller directory canonically and passes it explicitly. This option is creation-only and does not relocate an existing session.

For Codex, `--model sol` or `--model astra` selects the newest numeric family version in the target endpoint's current model catalog. The same rule applies to `harness settings codex`. Numeric ordering handles versions such as 6.10 and future major versions; full model IDs stay exact. Missing or ambiguous family versions fail before worker creation or settings mutation, and requested effort/posture checks remain intact. Selection reflects the returned target catalog, not a global release list or proof of entitlement. See the [model-selection contract](project/API.md#codex-family-model-selection) for limits, diagnostics and source-only qualification.

New workers default to the canonical directory's normalized project prefix plus a two-word coolname, supplied by the pinned runtime library. `--project PREFIX` replaces the prefix; the existing `--name NAME` replaces the whole name. Explicit values are never silently altered. Standalone display-name duplicates are permitted; a registration service owns any stronger name reservation. No existing workers are renamed. Codex now attempts its normal post-create naming route even when the caller omitted a name; an uncertain naming result retains the created UUID rather than implying no worker exists.

Every creation retains a private receipt before launch under `HARNESS_STATE_DIR/receipts` (default below the Harness lock directory). `--receipt` selects an absolute path with an existing safe parent; an existing file refuses replay before generating another name. `--json` returns the structured receipt, including separate creation and naming outcomes. Receipts are caller-owned retained evidence: Harness never deletes them automatically. Unsafe/unwritable receipt storage refuses before launch. Do not repeat an uncertain creation; inspect the retained receipt and native identity first.

Eligible authorized Claude creation automatically provisions only the exact resolved workspace's `hasTrustDialogAccepted` bit before native startup. An already-true bit does not rewrite the configuration file, but still reserves a receipt and requires the native configuration lock to be free; a busy or stale lock refuses without retry. Native directory trust covers eligible descendants and activates their project configuration according to vendor rules; it is not a session-local grant. Harness derives and retains its own versioned plan and digest; no manual trust command or additional CLI flags are required. Codex creation does not change Claude trust. Ordinary directories, repository subdirectories, linked worktrees, submodules and nested repositories follow the same exact-directory preparation. Git metadata does not determine eligibility. Harness neither changes the parent key nor infers inherited trust. Unsafe or unsupported configuration selection, identity changes and uncertain writes prevent launch; native trust and permission checks remain in force.

Harness does not authenticate callers. An allowed creation invocation carries the intent to trust its exact resolved workspace; the host or platform must enforce permission to invoke that action, including its security effect. The CLI supplies the same canonical workspace internally to the trust core. Automation services use that [core through its preparation RPC](project/API.md#new-worker-preparation) within their own authorized fenced creation flow, retaining their reservation, launch journal and native attestation. A directory, message, digest or flag alone is not a credential. No ancestor/home trust, native permission rules, MCP approvals, standing enrollment or existing sessions are changed. Source/offline evidence is separate from installed-host security/native qualification and deployment.

### Python library API and structured automation

`project/harness_library.py` is the closed public Python import surface for local callers, exporting exactly `execute`, `create_worker`, `act_on_session`, `resolve_scope` and `HarnessError`. The standalone `project/harness` CLI uses only this public surface for every command, including its compatible one-request `harness rpc` stdin/stdout entrypoint. Importing `harness_library` performs no discovery, process launch, settings access or input. Local Python callers that need per-call environment isolation, exact artifact/interpreter pinning or a hard process-group deadline invoke `execute(request)` inside a short-lived isolated child running `<checkout>/project/.venv/bin/python` with `-I` (or `-E -s`) and the verified `<checkout>/project` artifact directory on `sys.path`.

The versioned `harness.v1` contract is documented in [project/API.md](project/API.md). It adds best-effort delivery receipts, evidence-only reconciliation, bounded trace and snapshot retrieval, and session metadata enumeration/search/sort with time filters and cursor paging (header reads only for the returned page, so large Codex histories list in well under a second per small page). The existing CLI commands remain available. Routine delivery may revive the exact existing session; strict read-only diagnostics never start a daemon or revive a session. Codex snapshots offer an explicit temporary-viewer option with the same-session reload race disclosed. Unsupported observation returns an explicit unavailable result.

Compressed native histories require an existing `zstd` executable. Harness uses the current `PATH` first and, on macOS when there is no match, checks the conventional Homebrew bin directories (Apple Silicon before Intel). It never changes the service environment or installs a decoder. Missing or inaccessible decoding is reported separately from unreadable storage; discovery and inventory retain explicit coverage gaps. Verify compressed records in the actual service environment before treating discovery as complete.

For deployment, install the hash-pinned dependencies into an isolated runtime and pin the exact virtual environment's absolute Python path together with the qualified artifact directory containing `project/harness`, `project/harness_library.py`, `project/harness_runtime.py`, `project/harness_api.py` and all sibling `project/harness_*.py` modules plus `project/requirements.txt`. Record the Git commit and artifact hashes; a mutable symlink alone is not a deployment pin. Runtime and live qualification status must be verified against your own host and installed vendor CLIs before deployment.

## Inventory and activity for agents

The read-only `harness.v1` API adds `inventory` for a bounded local snapshot of both providers, or an explicit provider filter, and `activity` for an exact session/endpoint. Invoke the pinned interpreter and artifact with `rpc`, sending one JSON request on stdin. Inventory distinguishes installed versions from unknown running versions, and activity distinguishes native work evidence from saved-file disposition. Coverage gaps, unsupported states and byte/deadline limits remain explicit. These source capabilities have offline proofs and limited native observations recorded by vendor/state; packaging or capability listing does not establish installed-consumer qualification. See [the calling contract and limitations](project/API.md#read-only-lifecycle-evidence).

Claude activity can also include optional `attention="needs_input"` for a stable live waiting prompt with a documented native reason. This reporting field preserves the unavailable/partial activity envelope and grants no input or maintenance authority. Missing attention proves nothing; positive native attention remains unqualified on installed versions as of 2026-11-19. See the same API contract for the exact predicate, raw reason and qualification limits.

For maintenance automation, `release_check` compares known installed CLI versions with fixed published upstream release metadata. Native updater channel suitability and running versions remain unknown. `quiescence` samples an explicit list of exact targets; unknown, failed cleanup or lost scope evidence cannot certify all-idle. It observes native activity sequentially without locking out other clients. `maintenance_plan` reports shared-daemon impact and unqualified restart/preservation steps with execution explicitly unavailable. Human CLI examples are `harness release-check codex --component cli`, `harness quiescence SESSION_UUID` and `harness maintenance-plan --session SESSION_UUID`. Default release/plan requests include daemon and desktop components, whose unqualified sources keep the result unavailable/partial; select the CLI component for CLI-only evidence. Those read-only evidence commands do not apply upgrades or restart workers; explicit `update` is separate. See the [request contract, deadlines and qualification limits](project/API.md#maintenance-evidence-and-plans).

## Existing-session controls

Inspect aggregate context, change future session model/effort settings between tasks, or compact without replacing the worker. These commands print the structured `harness.v1` result and share the API's identity, lock and no-replay boundary. Codex controls revive an archived or unloaded thread through the shared Codex path without starting a daemon; an omitted endpoint is derived from the configured native namespace and verified through the official proxy. Claude `context` and `settings` reads use the durable native transcript directly (no terminal or `allow_interactive` needed); Claude `settings` mutation (`settings_update`) is unavailable (`claude-structured-settings-control-unavailable`); Claude `compact` revives through the shared path and uses an explicitly requested temporary frontend for a running, natively idle background worker (enabled automatically by the human CLI; API callers must pass `allow_interactive=true`). Antigravity controls read last-observed native usage/options without starting a frontend, allow idle `settings` updates (`--model`, `--effort`, `--execution-mode auto`), and run `compact` only on a running, positively idle owned frontend (`compact-status --boundary-id`).

```sh
harness context codex SESSION_UUID --endpoint unix:///ABSOLUTE/SOCKET
```

```sh
harness settings codex SESSION_UUID --model gpt-6-luna --effort low
```

```sh
harness settings claude SESSION_UUID
```

```sh
harness settings agy SESSION_UUID --effort medium --execution-mode auto
```

```sh
harness compact claude SESSION_UUID --timeout 60
```

```sh
harness compact-status codex SESSION_UUID --turn-id NATIVE_TURN_ID --item-id NATIVE_ITEM_ID
```

Context results retain their native source, timestamp, model/window and precision. Recent context usage, cumulative usage and compaction boundaries stay separate. Settings acknowledgment and native defaults readback do not prove a later response's inference settings. Compaction requires `data.compaction.terminal=completed`; acknowledgment alone is insufficient. Late Claude completion after losing the original terminal observation stays unknown until reconciled with `compact-status --boundary-id`. Never automatically retry a possibly applied setting or compaction. See the [API contract](project/API.md#existing-session-controls) for the supported routes and limits. No hooks or global/default-file settings are installed or changed.

### Antigravity ACP sessions

`harness new agy --model MODEL --effort EFFORT [--execution-mode auto] --cwd /path/to/project PROMPT` uses the installed `agy acp` protocol. It prepares only the exact canonical workspace's `trustedWorkspaces` entry, preserves unrelated settings and uses the same preparation core exposed by `worker_trust`. An existing exact entry is a no-op. Pre-launch `worker_trust` plans bind exact canonical `cwd` plus workspace and config `directory_identity` (device/inode); continuing-session record loading verifies the exact approved canonical workspace path (with `F_GETPATH` on macOS, `O_NOFOLLOW`, ownership and protected-scope checks) without transient device/inode pinning so ordinary macOS reboots do not invalidate approved records. New `agy` workers default to verified session-local `auto` (also selectable explicitly with `--execution-mode auto` on `new agy` or idle `settings agy`); clean revival of a confirmed `auto` session restores session-local `auto` and verifies readback before input, while non-`auto` sessions and uncertain-settings recoveries never send a mode setter. No global defaults or sandbox overrides are changed. Remaining native permission requests are exposed read-only through `observe` and `activity` (`harness.agy-permissions.v1`, resolution unavailable); Harness never grants a tool request. The selected native configuration directories must already exist and be owned and non-writable by others; no login or configuration bootstrap is performed.

Harness retains an owned ACP connection while work or a permission request is outstanding, and closes after 60 seconds of observed idle. `steer agy` sends one new prompt on that connection; `cancel agy` is distinct from `stop agy`, which closes the owned connection and preserves saved native history. Explicit new input after verified frontend cleanup resumes the exact owned ID through the authenticated current executable and the existing workspace trust and native authorization checks. Harness tries the native operation without requiring the old executable or adapter to match. Previous prompts are never replayed. Session-scoped native events and terminal replies do not independently prove that a particular input was consumed.

`sessions agy` and `inventory agy` negotiate metadata-only native `session/list` merged with Harness-owned records (external native sessions remain read-only and cannot be adopted implicitly). Mutation, `activity agy`, `log agy` and controls cover Harness-created records only. Missing native association yields unknown activity, and saved metadata never proves idle. `context agy`, `settings agy` (read and idle update of model, effort and session-local `--execution-mode auto`), `compact agy` and `compact-status agy --boundary-id` are implemented through ACP and independent native transcript observation. Native terminal attachment, terminal snapshots, `rename`, fixed-source `release-check` comparison (`release-source-unqualified`) and `update` remain unavailable for `agy`. `HARNESS_AGY_BIN` selects the executable; `HARNESS_AGY_HOME` selects the canonical native home containing `antigravity-cli/settings.json`. Native state and qualification limits are specified in the [API](project/API.md#antigravity-provider); source support is separate from live qualification and deployment.

### Structured native naming

The API's `rename` operation accepts an exact existing session and a literal name, with bounded observation and cleanup, and shares its implementation with human CLI `rename`. Neither structured nor CLI `rename` starts a daemon. A verified same-name request is a read-only no-op that never revives or unarchives. A differing-name request revives a stopped or saved-only Claude session (requiring `allow_interactive=true` on the API, supplied automatically by CLI) or unarchives an archived Codex thread through the shared per-provider revival path. Synchronization requires an observed name match, the same native association and successful cleanup; acknowledgment alone is uncertain. Codex naming is natively qualified while loaded and active, loaded and idle, and saved but unloaded; it preserves loaded disposition. Claude differing-name mutation uses the shared mechanical-pty core with native qualification pending (`qualified_states=[]`). Inspect `session_naming` capabilities and verify native qualification on your target host before adopting a vendor/state. See the [naming contract](project/API.md#native-session-naming) for fields, sources and no-replay behavior.

### Example

```
id=$(harness new claude \
  --model opus \
  $'Investigate the parser.\nThen run the tests.' \
  --effort high \
  --name parser-worker)

harness steer claude "$id" \
  $'New priority:\n1. Fix the parser.\n2. Preserve compatibility.'

harness rename claude "$id" "parser-fix"
harness log claude "$id" --n 25
harness snapshot claude "$id"
harness stop claude "$id"

# Restart by steering
harness steer claude "$id" "Continue working."
```

For Codex, use `codex` in place of `claude`: `stop` archives the thread reversibly, and subsequent active commands (`steer`, `rename`, `attach`, active controls) unarchive and resume it through the shared Codex revival path on the default endpoint (refusing if another `codex` process holds the rollout open).

Multiline prompts: The wrapper uses bracketed terminal paste and one submission keystroke, preserving embedded newlines as one prompt. Options can appear before, between, or after positional arguments.

### Snapshots

`snapshot` prints diagnostic terminal text for a running session without sending it input, using the same route as the `harness.v1` `snapshot` operation (up to `--timeout`, 1..25 seconds, default 10). It never restarts a stopped Claude session or unarchives an archived Codex one; use `log` for those.

Claude snapshots read the native terminal logs command (`native-terminal-log`, marked `partial`) for a positively identified live background job, with no viewer attachment or terminal resize. Codex sessions have no terminal of their own, so CLI `snapshot` attaches a temporary viewer (`allow_attach=true` on the API) to a positively loaded thread using `--cols` and `--rows` (default 132 by 40), waiting for the screen to go quiet or printing a partial frame at the deadline. Antigravity terminal snapshots remain unavailable.

The text comes from the pyte terminal emulator and carries no color; full-color PNG rendering is not built into Harness.

### Implementation details

The wrapper calls the vendor CLIs, without connecting directly to their supervisor sockets. Claude uses its native background manager (`claude --bg`, `attach`, `stop`, `respawn`); a stopped job wakes with `claude respawn`, and a saved-only session revives with `claude --bg --resume <id>` in its verified prompt-history project, keeping the same ID. Existing-session Codex viewers use a temporary terminal bound to the resolved exact shared app-server endpoint, so a turn keeps running after the terminal leaves. Steering does not wait for the current turn to finish: a busy Claude session gets the prompt via "send now", and Codex injects it into the running turn.

`steer` and `rename` perform one native operation on the identified existing session. Claude uses mechanical attach/input/detach (at the session's own terminal size); Codex steering uses the same typed native RPC transport as the structured API, and Codex rename uses the native `thread/name/set` method. They do not inspect or qualify a composer. PTY input waits for the vendor to establish raw input transport; Harness never changes terminal flags or answers startup menus. Native record/name observation is optional and reported separately; missing observations produce a warning, not an admission policy. Mechanical completion does not prove an isolated resulting message, native input consumption or completed model work. The structured API distinguishes mechanical stages, possible input, queue evidence and exact observed native input. Native command/draft/normalization semantics remain with the vendor, and errors after possible input never cause an automatic resend.

Codex `stop` uses reversible remote archiving and may also archive descendant sessions; an already-archived `stop` is a verified no-op. Active operations (`attach`, `steer`, `rename`, `compact` and active Codex controls) revive stopped/saved-only Claude sessions and unarchive/resume Codex threads through the shared per-provider revival path, refusing live interactive Claude rows and Codex rollouts held open by another `codex` process. `log` never revives and `snapshot` requires a running/loaded session without revival. Codex `new`, structured `deliver` and explicit `daemon_ensure` RPC can start the existing default managed Codex app-server daemon when it is down; read-only diagnostics, custom endpoints and `attach` never start a daemon. Missing usable endpoints refuse native actions; explicit-provider saved-file `log` can work without one.

### Testing

Offline unit tests (no vendor CLI, network or model usage):

```
./bin/test project/tests
```

Live qualification against the installed CLIs, one harness at a time or both. Each run starts a real session with a cheap model at low effort and checks every step against the vendor's records, not the wrapper's output:

```
./bin/python project/tests/live.py claude
./bin/python project/tests/live.py codex
./bin/python project/tests/live.py both
```

Sessions run in the folder that contains `project/` (override with `--cwd DIR`). Live Claude creation can set that exact directory's trust bit in the selected real configuration; an already-true bit does not rewrite it, and the ordinary repository-subdirectory case leaves native trust verification in force. Separate live-run approval must name the exact disposable directory, configuration namespace and intended trust effect. These live checks never run in routine gates. Sessions are left stopped (Claude) or archived (Codex); pass `--cleanup` to remove them instead. A full run takes about one minute for Claude and two to three for Codex.

The original pre-API artifact reported both lifecycle suites passing on 2026-11-05 with Claude Code 2.1.318 and Codex CLI 0.166.0 on macOS. Current automation API evidence and remaining live checks are recorded in the activity log. PTY interaction is version-sensitive, so rerun the live suite after upgrading either CLI.

### Development methodology

[AGENTS.md](AGENTS.md) defines the adopted workflow and [native safety](policies/native-session-safety.md) retains the product constraints. Use `./bin/test` for all offline product and governance tests and `./bin/check all` for delivery. Live qualification is explicit and never part of routine gates. The [manual](manual/src/SUMMARY.md) and [API](project/API.md) explain usage.

## Licensing

First-party product code and documentation in this repository are licensed under the source-available license in [LICENSE](LICENSE) (`Copyright (c) 2026 Wolf McNally`):

- **1–9 authorized users:** free for internal commercial and non-commercial use and modification.
- **10–100 authorized users:** USD $500/year commercial license; Folded includes Harness with no second fee.
- **101+ authorized users:** contact [wolf@lockedlab.com](mailto:wolf@lockedlab.com) for terms.
- **How users are counted:** the greatest number of distinct people authorized at one time to operate the software for your organization's rollout (not concurrent logins), counted once across both Folded and Harness, including contractors with operating access. Bots/agents are not counted separately, and people who merely receive outputs are not counted (for example, a 6-person authorized rollout inside a 200-person company qualifies for free use).
- **Billing and privacy:** honor system via self-reporting and manual invoicing through [wolf@lockedlab.com](mailto:wolf@lockedlab.com); no license server, usage telemetry or license data collection.
- **Internal use vs. redistribution:** internal use and modification within your tier are permitted; redistributing the software or offering it as a hosted/managed service to third parties requires a separate written agreement. GitHub platform permissions (viewing, cloning, forking) are unaffected.

[Agentic Coding Starter](https://github.com/wolfmcnally/agentic-coding-starter) is a separate MIT-licensed project. Starter-derived tooling and support files listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) (MIT License), along with third-party dependencies, bundled assets and pinned reference excerpts, remain under their own upstream licenses and notices outside these product-only terms.
