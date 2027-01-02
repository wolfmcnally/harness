# Install and test

## Prerequisites and release channel

Harness `0.3.2` runs from a pinned Git source checkout of [https://github.com/wolfmcnally/harness](https://github.com/wolfmcnally/harness) (check out the `v0.3.2` release tag) on macOS (primary qualified host for `update` and `F_GETPATH` path checks). There is no PyPI package or binary release channel yet; `project/pyproject.toml` declares `0.3.2` with `Private :: Do Not Upload` and `package = false`. Python 3.11 or later is required (default pinned to `3.14.6`), along with `uv` (`>= 0.9.26`), optional `zstd` for compressed native histories, and unmodified installed vendor CLIs (`claude`, `codex`, `agy`, and/or `grok`) already configured and signed in natively. Source support, native qualification, and installed deployment remain separate facts.

Callers may either invoke the standalone `project/harness` CLI (including `harness rpc`) or import the closed public `harness_library` module (`execute`, `create_worker`, `act_on_session`, `resolve_scope`, `HarnessError`) from a pinned `<checkout>/project` artifact directory using `<checkout>/project/.venv/bin/python` invoked with `-I` (or `-E -s`) and qualified against `project/requirements.txt`.

## Quick start

Clone the `v0.3.2` release and provision the locked isolated environment (`project/.venv`):

```sh
git clone --branch v0.3.2 https://github.com/wolfmcnally/harness.git
cd harness
```

```sh
./bin/setup
```

Run offline-safe smoke checks against the checkout's isolated interpreter (no vendor CLI, network, or model calls):

```sh
"$PWD/project/.venv/bin/python" -E -s "$PWD/project/harness" --help
```

```sh
"$PWD/project/.venv/bin/python" -E -s "$PWD/project/harness" capabilities
```

Confirm that `capabilities` returns `"status": "ok"` and check `python`, `dependencies`, `lock_directory`, and `artifacts_sha256` against your intended commit.

To install an interactive CLI launcher into an existing, owned `~/bin` directory without relying on ambient `python3` or bare symlinks:

```sh
./bin/python project/install_cli.py --python "$PWD/project/.venv/bin/python" --entrypoint "$PWD/project/harness" --destination "$HOME/bin/harness"
```

Re-run `install_cli.py` and re-verify `capabilities` hashes whenever adopting a newer checkout; do not assume remote or unintegrated commits are already active in an existing launcher.

## Offline tests and checks

Offline tests use fake vendors and isolated storage:

```sh
./bin/test
```

The delivery gate includes offline tests, formatting and policy validation:

```sh
./bin/check all
```

Real native qualification is separately authorized and is not run by these commands.

## Host-qualified provider runtimes

Harness never auto-trusts changed vendor binaries and never bootstraps or writes a runtime manifest automatically. Independent host-local binary qualification lives in a private owner-only file at `<HARNESS_STATE_DIR>/qualified-runtimes.json` (default `~/.local/state/harness/locks/qualified-runtimes.json`), mode `0600`, single link, inside a `0700` owner-only directory, max 65,536 bytes, with closed schema `harness.qualified-runtimes.v1`:

```json
{
  "schema": "harness.qualified-runtimes.v1",
  "providers": {
    "agy": {
      "qualified_executables": [
        {
          "path": "/absolute/path/to/agy",
          "sha256": "<64-lowercase-hex>",
          "version": "1.6.1",
          "server_name": "Antigravity ACP Server",
          "provenance": {
            "scheme": "macos-codesign-v1",
            "identifier": "cli",
            "team_id": "EQHXZ8M8AV",
            "authorities": [
              "Developer ID Application: Google LLC (EQHXZ8M8AV)",
              "Developer ID Certification Authority",
              "Apple Root CA"
            ],
            "cdhash": "<lowercase-cdhash>",
            "hardened_runtime": true
          },
          "qualified_at": "2026-12-22T00:00:00+00:00"
        }
      ]
    }
  }
}
```

Supported providers are `agy` (`EQHXZ8M8AV` / `cli` / `server_name: "Antigravity ACP Server"`), `claude` (`Q6L2SF6YDW` / `com.anthropic.claude-code`), `codex` (`2DC432GLL2` / `codex`), and `grok` (`5Y6N3AJ54S` / `xai-grok-pager`). To independently inspect a candidate binary without running it, resolve its canonical path and read its digest and macOS signature metadata (or call `harness_core.verify_executable_provenance(vendor, path)` from the checkout's isolated Python):

```sh
shasum -a 256 /absolute/path/to/binary
```

```sh
/usr/bin/codesign --verify --strict --verbose=2 /absolute/path/to/binary
```

```sh
/usr/bin/codesign -dv --verbose=4 /absolute/path/to/binary
```

Configure runtime pins only to enforce a host integrity policy. The policy verifies the executable used today and accepts supported authentic forward updates at its anchored location. Continuing AGY sessions need no historical executable entry. Unsafe or malformed manifests, wrong signers, foreign paths, unsigned files and violations of configured runtime pins refuse before execution.

## Ordinary public source releases

Operator direction, 2026-12-23. Harness bug fixes are delivered as versioned, signed GitHub source releases in the existing public repository. A qualified release designated as standard procedure carries the operator's standing authorization for its version bump, ordinary signed tag, non-force publication and release entry. The release owner keeps the exact-candidate gates, verifies the signed tag and the published source, and honors any applicable platform or signing confirmation. Changes to publication scope, access, or deployment require their own authority.

Build and qualify the exact release candidate, then dogfood that artifact in ordinary use before publishing its tag or release. Use the approved rollout procedure and existing permissions. For a native transport change, verify an actual delivery, same-session wake or resume, and a reply with synthetic data in a designated test session. Keep the installed version, artifact identity, and observed results with the release evidence. Publish the same qualified source and verify it against the dogfooded candidate.

Publish the dogfooded Harness release before a downstream release pins the new Harness tag and commit. Historical delivery recovery follows its own controls.

## Troubleshooting

- **Stale checkout or ambient Python:** Run `harness capabilities` and compare `executable` and `artifacts_sha256` with your intended Git commit. Re-run `./bin/setup` and `install_cli.py` instead of symlinking `project/harness`.
- **Incomplete or missing ownership (`ownership-incomplete`, `unknown-session`):** Pass an explicit provider (`claude`, `codex`, or `agy`; omitted lookup checks Claude Code and Codex only and refuses on coverage gaps) and `--endpoint unix:///ABSOLUTE/SOCKET` for a non-default Codex daemon.
- **Compressed transcripts (`zstd-unavailable`, `compressed-storage-unavailable`):** Ensure `zstd` is installed on `PATH` or in a standard macOS Homebrew bin directory.
- **Lock contention (`session-busy`):** Another Harness command holds the cooperative UUID lock under `HARNESS_STATE_DIR/locks` (default `~/.local/state/harness/locks`); wait rather than deleting locks.
- **Uncertain outcomes (`status: "uncertain"`, `dispatch: "possible"`):** Do not retry blindly. Inspect retained creation receipts under `HARNESS_STATE_DIR/receipts` or run read-only `log`, `reconcile`, or `compact-status`.
- **AGY resume refusals (`agy-runtime-changed`, `agy-directory-changed`):** Verify the current official binary, the configured host runtime policy and the exact workspace binding. The historical version of a saved session does not determine eligibility.
