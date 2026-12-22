# Third-Party Notices and MIT-Licensed Starter Components

This repository contains first-party Harness product code and documentation (`project/`, `README.md`, `manual/src/`, `manual/book.toml`, `documentation.toml`, Harness product briefs, `policies/native-session-safety.md`, and the `PROJECT_CONTEXT` section of `AGENTS.md`) alongside MIT-licensed methodology/tooling derived from Agentic Coding Starter and preserved third-party upstream materials.

## Agentic Coding Starter (MIT License)

Source: [https://github.com/wolfmcnally/agentic-coding-starter](https://github.com/wolfmcnally/agentic-coding-starter) (verified against `v1.13.1`, commit `5a1ae3eb93a501032f98fd490b421dd6a5a5cdc7`).

Copyright (c) 2026 Wolf McNally. Licensed under the MIT License; full verbatim license text is carried in [lib/agentic_starter/LICENSE](lib/agentic_starter/LICENSE). All retained Starter-derived files below—both verbatim and locally adapted—remain under the MIT License and are explicitly **outside** the first-party source-available product terms in [LICENSE](LICENSE):

- **Skills, agents, and hooks (verbatim and adapted):** `.agents/skills/` (16 symlinks), `.claude/` (28 files, including `.claude/skills/docs/SKILL.md`), `.codex/` (4 files), `.githooks/` (`pre-commit`, `pre-push`).
- **Repository CLI/build/check/docs scripts (verbatim and adapted):** `bin/` (`_python-toolchain`, `setup`, `python`, `test`, `check`, `docs`, `check-shell-syntax`, `check-catalogs`, `check-candidate-partition`, `check-execution-dashboards`, `check-harness-parity`, `check-hooks-installed`, `check-plan-concreteness`, `check-plan-delivery`, `check-receipt`, `check-toolchain-callers`, `execution-telemetry`, `install-hooks`, `kickoff-command-zero`, `kickoff-config`, `kickoff-evidence`, `kickoff-tree-id`, `lessons`, `multioperator`, `mutate`, `new-name`, `normalize-final-newline`, `review-verdicts`, `serve-execution-dashboard`, `test-governance`, `treatise`, `README.md`).
- **Starter Python support library (verbatim and adapted):** `lib/agentic_starter/` (`__init__.py`, `advisory.py`, `candidate_boundaries.py`, `documentation.py`, `execution_dashboard.py`, `execution_telemetry.py`, `finding_schema.py`, `input_io.py`, `kickoff_runbook.py`, `log_blocks.py`, `multioperator.py`, `multioperator_transition.py`, `mutation.py`, `native_suite.py`, `plan_artifact.py`, `test_governance.py`, `test_runner.py`, `workflow.py`).
- **Methodology policies and briefs (verbatim and adapted):** all files in `policies/` except first-party `policies/native-session-safety.md`; all methodology briefs in `briefs/` (`agentic-bootstrap.md`, `cross-agent-invocation.md`, `deterministic-orchestration-control-plane.md`, `deterministic-orchestration.md`, `harness-self-improvement.md`, `incremental-orchestration.md`, `methodology.md`, `mini-method.md`, `multi-operator-collaboration.md`, `open-source-releases.md`, `refactoring-methodology.md`, `rule-one-diagnostic-learning.md`, `session-context-compaction.md`, `software-documentation.md`, `test-suite-value-governance.md`).
- **Governance tests and scaffolds (verbatim and adapted):** `tests/` (40 methodology/governance test files, fixtures, `proof-estate.yaml`, `proof-plants.json`), `reports/execution/index.html`, `reports/execution/index-data.js`, `reports/execution/assets/dashboard-v5.css`, `reports/execution/assets/dashboard-v5.js`, `reports/test-governance/`, `collaboration/`, `kickoff.yaml`, `candidate-partition.yaml`, `.gitattributes`, `.gitignore`, empty queue/log `.gitkeep` placeholders, and the `METHODOLOGY_CONTRACT` section of `AGENTS.md`.

Unused Starter files omitted from this candidate: `manual/github-pages.yml` (inert GitHub Pages workflow template; no Pages deploy configured).

## Preserved Third-Party Licenses and Reference Pins

Upstream third-party licenses and attribution notices are preserved verbatim and remain unmodified:

- **mdBook (`0.4.50`):** Mozilla Public License 2.0 — [manual/MDBOOK-LICENSE](manual/MDBOOK-LICENSE), [docs/mdbook-0.4.50/LICENSE](docs/mdbook-0.4.50/LICENSE).
- **mdbook-admonish (`1.19.0`):** MIT / Apache-2.0 — [manual/ADMONISH-LICENSE](manual/ADMONISH-LICENSE), [docs/mdbook-admonish-1.19.0/LICENSE](docs/mdbook-admonish-1.19.0/LICENSE), `manual/mdbook-admonish.css`.
- **Apache ECharts (`6.1.0`):** Apache License 2.0 — [reports/execution/assets/LICENSE-echarts.txt](reports/execution/assets/LICENSE-echarts.txt), `reports/execution/assets/echarts-6.1.0.min.js`.
- **Font Awesome Free (`6.7.2`):** CC BY 4.0 / MIT — [reports/execution/assets/LICENSE-fontawesome.txt](reports/execution/assets/LICENSE-fontawesome.txt), `reports/execution/assets/fontawesome-*.svg`.
- **Pinned third-party reference excerpts (`docs/`):** cataloged with source URLs, dates, and license bases in [docs/README.md](docs/README.md).
