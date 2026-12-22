# Install and test

## Prerequisites and release channel

Harness `0.1.0` runs from a pinned Git source checkout of [https://github.com/wolfmcnally/harness](https://github.com/wolfmcnally/harness) (check out the `v0.1.0` release tag once published or pin an exact Git commit) on macOS (primary qualified host for `update` and `F_GETPATH` path checks). There is no PyPI package or binary release channel yet; `project/pyproject.toml` declares `0.1.0` with `Private :: Do Not Upload` and `package = false`. Python 3.11 or later is required (default pinned to `3.14.6`), along with `uv` (`>= 0.9.26`), optional `zstd` for compressed native histories, and unmodified installed vendor CLIs (`claude`, `codex`, and/or `agy`) already configured and signed in natively. Source support, native qualification, and installed deployment remain separate facts.

Callers may either invoke the standalone `project/harness` CLI (including `harness rpc`) or import the closed public `harness_library` module (`execute`, `create_worker`, `act_on_session`, `resolve_scope`, `HarnessError`) from a pinned `<checkout>/project` artifact directory using `<checkout>/project/.venv/bin/python` invoked with `-I` (or `-E -s`) and qualified against `project/requirements.txt`.

## Quick start

Clone the repository (optionally checking out the `v0.1.0` release tag once published) and provision the locked isolated environment (`project/.venv`):

```sh
git clone https://github.com/wolfmcnally/harness.git && cd harness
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

## Troubleshooting

- **Stale checkout or ambient Python:** Run `harness capabilities` and compare `executable` and `artifacts_sha256` with your intended Git commit. Re-run `./bin/setup` and `install_cli.py` instead of symlinking `project/harness`.
- **Incomplete or missing ownership (`ownership-incomplete`, `unknown-session`):** Pass an explicit provider (`claude`, `codex`, or `agy`; omitted lookup checks Claude Code and Codex only and refuses on coverage gaps) and `--endpoint unix:///ABSOLUTE/SOCKET` for a non-default Codex daemon.
- **Compressed transcripts (`zstd-unavailable`, `compressed-storage-unavailable`):** Ensure `zstd` is installed on `PATH` or in a standard macOS Homebrew bin directory.
- **Lock contention (`session-busy`):** Another Harness command holds the cooperative UUID lock under `HARNESS_STATE_DIR/locks` (default `~/.local/state/harness/locks`); wait rather than deleting locks.
- **Uncertain outcomes (`status: "uncertain"`, `dispatch: "possible"`):** Do not retry blindly. Inspect retained creation receipts under `HARNESS_STATE_DIR/receipts` or run read-only `log`, `reconcile`, or `compact-status`.
- **AGY resume refusals (`agy-runtime-changed`, `agy-directory-changed`):** Verify the `agy` binary and Harness adapter hashes (only pinned predecessor `220be27e0860` qualifies for clean single-hop revival) and confirm the exact approved workspace path is owned and non-world-writable. See [Transport safety](safety.md) and the [canonical API](https://github.com/wolfmcnally/harness/blob/master/project/API.md).
