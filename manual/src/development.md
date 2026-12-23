# Install and test

## Prerequisites and release channel

Harness `0.1.1` runs from a pinned Git source checkout of [https://github.com/wolfmcnally/harness](https://github.com/wolfmcnally/harness) (check out the `v0.1.1` release tag) on macOS (primary qualified host for `update` and `F_GETPATH` path checks). There is no PyPI package or binary release channel yet; `project/pyproject.toml` declares `0.1.1` with `Private :: Do Not Upload` and `package = false`. Python 3.11 or later is required (default pinned to `3.14.6`), along with `uv` (`>= 0.9.26`), optional `zstd` for compressed native histories, and unmodified installed vendor CLIs (`claude`, `codex`, and/or `agy`) already configured and signed in natively. Source support, native qualification, and installed deployment remain separate facts.

Callers may either invoke the standalone `project/harness` CLI (including `harness rpc`) or import the closed public `harness_library` module (`execute`, `create_worker`, `act_on_session`, `resolve_scope`, `HarnessError`) from a pinned `<checkout>/project` artifact directory using `<checkout>/project/.venv/bin/python` invoked with `-I` (or `-E -s`) and qualified against `project/requirements.txt`.

## Quick start

Clone the `v0.1.1` release and provision the locked isolated environment (`project/.venv`):

```sh
git clone --branch v0.1.1 https://github.com/wolfmcnally/harness.git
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

Supported providers are `agy` (`EQHXZ8M8AV` / `cli` / `server_name: "Antigravity ACP Server"`), `claude` (`Q6L2SF6YDW` / `com.anthropic.claude-code`), and `codex` (`2DC432GLL2` / `codex`). To independently inspect a candidate binary without running it, resolve its canonical path and read its digest and macOS signature metadata (or call `harness_core.verify_executable_provenance(vendor, path)` from the checkout's isolated Python):

```sh
shasum -a 256 /absolute/path/to/binary
```

```sh
/usr/bin/codesign --verify --strict --verbose=2 /absolute/path/to/binary
```

```sh
/usr/bin/codesign -dv --verbose=4 /absolute/path/to/binary
```

Seed the host's trusted predecessor entry in `qualified_executables` (and preserve legacy predecessor entries such as `1.6.1` when upgrading old records that predate embedded provenance), then write the manifest atomically with mode `0600`. Once a trusted predecessor is anchored in `qualified-runtimes.json` (or recorded in a modern `agy` session's verified `executable.provenance`), routine authentic forward vendor updates at the anchored location pass live strict `codesign`, full-file Mach-O zero-trailing-bytes integrity, distinct `cdhash`, and anti-rollback (`new > old`) checks without requiring a manual digest edit or Harness release per patch, while normal requested native operations report any real interface failure directly. Explicitly empty `qualified_executables: []`, malformed entries, unsafe permissions, unsigned/tampered binaries, wrong signers, foreign paths, downgrades, and unattested legacy self-bootstrapping all refuse fail-closed before spawn.

## Ordinary public source releases

Operator direction, 2026-12-23. Bug fixes for Harness and Folded are delivered as versioned, signed GitHub source releases in their existing public repositories. A qualified release designated as standard procedure carries the operator's standing authorization for its version bump, ordinary signed tag, non-force publication and release entry. The release owner keeps the exact-candidate gates, verifies the signed tag and the published source, and honors any applicable platform or signing confirmation. This authorization covers the existing repositories and release channel. Changes to publication scope, access, or deployment require their own authority.

Build and qualify the exact release candidate, then dogfood that artifact in ordinary use before publishing its tag or release. Use the approved rollout procedure and existing permissions. For a native transport change, verify an actual delivery, same-session wake or resume, and a reply with synthetic data in a designated test session. Keep the installed version, artifact identity, and observed results with the release evidence. Publish the same qualified source and verify it against the dogfooded candidate.

When Harness changes, dogfood its candidate before publishing the signed Harness release. Folded then pins that exact published Harness tag and commit, receives its own version bump of at least a patch, and passes its gates and dogfoods its exact pinned candidate before publication. Historical delivery recovery follows its own controls.

## Troubleshooting

- **Stale checkout or ambient Python:** Run `harness capabilities` and compare `executable` and `artifacts_sha256` with your intended Git commit. Re-run `./bin/setup` and `install_cli.py` instead of symlinking `project/harness`.
- **Incomplete or missing ownership (`ownership-incomplete`, `unknown-session`):** Pass an explicit provider (`claude`, `codex`, or `agy`; omitted lookup checks Claude Code and Codex only and refuses on coverage gaps) and `--endpoint unix:///ABSOLUTE/SOCKET` for a non-default Codex daemon.
- **Compressed transcripts (`zstd-unavailable`, `compressed-storage-unavailable`):** Ensure `zstd` is installed on `PATH` or in a standard macOS Homebrew bin directory.
- **Lock contention (`session-busy`):** Another Harness command holds the cooperative UUID lock under `HARNESS_STATE_DIR/locks` (default `~/.local/state/harness/locks`); wait rather than deleting locks.
- **Uncertain outcomes (`status: "uncertain"`, `dispatch: "possible"`):** Do not retry blindly. Inspect retained creation receipts under `HARNESS_STATE_DIR/receipts` or run read-only `log`, `reconcile`, or `compact-status`.
- **AGY resume refusals (`agy-runtime-changed`, `agy-directory-changed`):** Verify the `agy` binary and Harness adapter hashes (clean revival permits pinned predecessor adapters `220be27e0860`, `6188ee4e6ff9`, `v0.1.0` `759b80a`, `v0.1.1` `ae77e57`, and `74ad7a5c0e0c`, and same-path verified vendor updates from a trusted predecessor — embedded verified provenance or host `0600` `HARNESS_STATE_DIR/qualified-runtimes.json` anchor — pass live strict vendor `codesign`, full-file Mach-O integrity, distinct `cdhash`, and anti-rollback checks without manual digest edits per patch) and confirm the exact approved workspace path is owned and non-world-writable. See [Transport safety](safety.md) and the [canonical API](https://github.com/wolfmcnally/harness/blob/master/project/API.md).
