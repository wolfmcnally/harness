---
title: Compressed history dependency resolution
date: 2026-11-16
status: in-progress
scope: Existing compressed native history readers and dependency diagnostics.
---

# Compressed history dependency resolution

As of 2026-11-16, a deployed service's restricted PATH cannot resolve its already installed macOS zstd executable, while an interactive environment can. Session discovery counts these dependency launch failures as unreadable files, obscuring the cause of incomplete coverage. This is a source/runtime dependency mismatch; the file count alone does not prove corruption or establish complete discovery.

Keep PATH-first executable selection. When it has no zstd match on macOS, inspect only the conventional existing Homebrew executable locations `/opt/homebrew/bin/zstd` and `/usr/local/bin/zstd`. Do not modify PATH, install a helper, migrate channels or substitute another decoder after a selected executable fails. Use the same selection for existing streaming, bounded exact-inode header and human CLI reads. A missing or inaccessible executable must be an explicit dependency failure; a launched decompressor reporting failure is distinct from an ordinary unreadable file. Enumeration and inventory preserve partial coverage and name its cause.

Existing storage identity, bounded scans, deadlines, subprocess ownership and cleanup remain in force. No stored history is rewritten or unpacked as a migration. Offline qualification uses synthetic records and controlled executables, including a restricted-PATH fixture. Actual host/service-context verification is a separate deployment observation; offline success does not establish that existing compressed histories were all discovered.
