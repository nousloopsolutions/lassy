# LASSY Local Agent Stack — Design Contract

**Status:** Pre-release / restricted remote runner implemented ahead of local lifecycle commands; architectural direction for full Release 1 implementation  
**Date:** 2026-08-26  
**Target repository:** public GitHub repository `https://github.com/nousloopsolutions/lassy`

## 1. Objective

Build LASSY: a portable, free-first agent workstation that gives the owner one primary interface for local coding, browser automation, files, terminals, and task execution. The system targets the existing Windows 11 RTX 4090 desktop host first, then additional Windows PCs and an Intel i9 MacBook Pro.

In the current pre-release stage, `src/lassy/cli.py` implements five remote-runner CLI commands (`version`, `runner-once`, `runner`, `runner-secret-set`, and `runner-secret-status`), all requiring `--data-dir` explicitly where stateful. The full non-expert host lifecycle CLI remains **planned and not yet implemented**:

- `lassy doctor` (planned; not yet implemented) for read-only dependency, compatibility, hardware, port, and service checks.
- `lassy plan` (planned; not yet implemented) for an explainable machine-specific installation plan.
- `lassy install` (planned; not yet implemented) for idempotent user-space installation.
- `lassy configure`, `health` (as a CLI command; `health` currently exists only as a remote `JobKind`), `benchmark`, `verify`, `report` (planned; not yet implemented).
- `lassy repair` (planned; not yet implemented) for classified, reversible repairs.
- `lassy update` (planned; not yet implemented) for staged, verified updates.
- `lassy rollback` (planned; not yet implemented) for returning to the last healthy version.
- `lassy start`, `status`, and `stop` (planned; not yet implemented) for normal operation.

Ahead of those local workstation lifecycle commands, the repository currently implements the configuration foundation (`src/lassy/config.py`) plus the pre-release outbound-only remote runner (`src/lassy/runner.py`) and Cloudflare control plane (`cloudflare/lassy-control/`); see [`docs/remote-runner.md`](remote-runner.md) and [`cloudflare/lassy-control/README.md`](../cloudflare/lassy-control/README.md). Release 1 continues to favor supported product interfaces—OpenCode, MCP, Cloudflare service bindings, and OpenAI-compatible model endpoints—over bespoke glue.

## 2. Verified Starting Point

- Primary host: Windows 11, NVIDIA GeForce RTX 4090, 24,564 MiB VRAM.
- Ollama is installed and running at `http://127.0.0.1:11434`.
- Installed Ollama models include `qwen3:30b`, `deepseek-coder:6.7b`, and `nomic-embed-text`.
- Browser automation availability is planned to be discovered by `lassy doctor` (not yet implemented in `src/lassy/cli.py`); it is not assumed.
- OpenCode 1.2.27 is installed. Agent Canvas is not installed.
- Kilo Code is installed in VS Code.
- Atomic Chat 2.0.19 is installed; its own local model store is empty.
- Cline and Aider are not installed.
- Wonderland Gateway already provides the authenticated Cloudflare control plane, and `llm.nousloop.com` reaches a loopback-only local model proxy through a named Cloudflare Tunnel.

## 3. Architectural Decision

### 3.1 Control surface

Wonderland Gateway is the planned authenticated remote control plane (holding `LASSY_CONTROL_SECRET` to call `/control/*` on `cloudflare/lassy-control/`). Today, `cloudflare/lassy-control/` and `src/lassy/runner.py` implement the narrow job queue and outbound-only runner for five explicit `JobKind`s (`health`, `repo_status`, `repo_test`, `repo_lint`, `opencode_review`), without exposing a terminal or general command API (see [`docs/remote-runner.md`](remote-runner.md) and [`cloudflare/lassy-control/README.md`](../cloudflare/lassy-control/README.md)). OpenCode is invoked non-interactively today only for `opencode_review` (`src/lassy/executor.py`), and `load_config()` (`src/lassy/config.py`) is not yet wired into `src/lassy/cli.py` or `src/lassy/runner.py`.

Atomic Chat remains a local chat and model-management interface. It is not the service supervisor for an Ollama-based deployment. Cline and Kilo remain IDE-native specialist interfaces.

### 3.2 Integration contracts

Target integration order (with the Cloudflare Durable Object job queue and non-interactive OpenCode review implemented first in the current pre-release stage):

1. OpenAI-compatible model API.
2. MCP for narrowly scoped tools such as browser automation.
3. ACP for compatible agent processes.
4. Cloudflare Durable Objects (`LassyJobQueue` SQLite-backed Durable Object in `cloudflare/lassy-control/`) for durable job state; Cloudflare Workflows and `pending_approval` approval-wait states are not implemented (`JobStatus` supports `queued`, `running`, `succeeded`, `failed`, `rejected`, and `cancelled`).
5. OpenCode or another approved agent's documented non-interactive interface (`opencode run --format json --agent plan` in `src/lassy/executor.py`).
6. A narrow custom job queue service (`cloudflare/lassy-control/` Worker + `src/lassy/` outbound runner) implemented for remote allowlisted repository checks and reviews ahead of local workstation lifecycle tooling.

Current package dependencies (`pyproject.toml`, Python `>=3.12,<3.14`) are `httpx`, `cryptography`, `pydantic`, `pyyaml`, `typer`, and `truststore`; the Cloudflare Worker (`cloudflare/lassy-control/package.json`) uses devDependencies `@cloudflare/vitest-plugin`, `@types/node`, `typescript`, `vitest`, and `wrangler`. Do not implement keyword-based routing in the first release.

### 3.3 Execution topology

The system has three deployment profiles:

#### `windows-gpu-host`

- Runs Ollama natively with NVIDIA acceleration.
- Runs OpenCode natively for the first release.
- Runs Browser Use with a dedicated automation browser profile.
- Runs Cline CLI/extension and Kilo Code.
- Uses the existing loopback-only model proxy and named Cloudflare Tunnel.
- Accepts remote model and job requests only through Wonderland Gateway authentication and the authenticated runner protocol.

#### `windows-client`

- Runs OpenCode, Kilo, and optionally Cline and Browser Use locally.
- Uses a local Ollama instance when hardware passes the model benchmark.
- Otherwise uses the authenticated gateway on the primary GPU host.
- Never connects to a raw LAN-exposed Ollama port.

#### `macos-intel-client`

- Target host is an Intel i9 MacBook Pro; **no** macOS Sonoma 14+ OS version check or preflight check is currently implemented in `src/lassy/` or `scripts/`.
- `config/profiles/macos-intel-client.yaml` sets `inference.mode: "gateway"`, `gateway.url: "https://llm.nousloop.com/v1"`, `local_models.auto_pull: false`, `components.opencode: true`, `components.gateway: true`, and `components.ollama: false` (with `browser_use`, `cline`, and `kilo` set to `false`).
- `load_config()` (`src/lassy/config.py`) is not yet wired into `src/lassy/cli.py` or `src/lassy/runner.py`.
- Because `config/profiles/macos-intel-client.yaml` does not define a `models:` block, `load_config()` currently inherits `models.local_code: "qwen3:30b"` and `models.local_browser: "qwen3:30b"` from `config/defaults.yaml` without a small-model guard (though `local_models.auto_pull` and `components.ollama` are `false`).

## 4. Component Roles

| Component | Release role |
|---|---|
| Wonderland Gateway | OAuth-protected remote MCP control plane |
| OpenCode | Initial local coding worker and interactive surface |
| Ollama | Primary local inference runtime on capable hosts |
| Atomic Chat | Human-facing local chat/model UI; optional separate inference source |
| Browser Use | Dedicated browser automation tool exposed through MCP or a narrow adapter |
| Cline | Controlled coding worker; interactive approval mode and separately configured headless mode |
| Kilo Code | Optional interactive IDE worker and free-model access |
| Existing local proxy + Cloudflare Tunnel | Authenticated model transport; never exposed directly to clients |
| Codex | Explicit high-capability escalation and review tier |
| Devin | Long-running implementation/escalation tier; also builds this repository |
| OpenRouter/Kilo free models | Optional free cloud fallback with explicit disclosure |
| Aider | Deferred until a benchmark shows unique value over the installed coding workers |
| Custom router | Deferred pending a written decision record supported by test evidence |

## 5. Model Policy

Consumers request logical capabilities instead of hard-coding provider model names:

- `local-fast`: classification, summaries, light transformations.
- `local-code`: repository work and tool-heavy coding.
- `local-browser`: structured browser actions.
- `local-vision`: screenshot understanding.
- `cloud-free`: explicitly permitted free cloud fallback.
- `escalation-code`: Codex or another approved high-capability coding agent.
- `escalation-autonomous`: Devin for long-running work.

The configuration resolver maps aliases to local Ollama model IDs on the host and to stable Wonderland Gateway capabilities for remote clients. Clients do not receive the local proxy credential.

Context length is a per-capability setting. The implementation must not set a global 16K context and call the problem solved. The preflight/benchmark process records requested context, allocated context, CPU/GPU split from `ollama ps`, cold-start time, warm latency, and task success. Coding agents generally require a larger prompt budget than lightweight tool smoke tests, so model and context must be chosen together.

## 6. Security and Trust Boundaries

- Ollama binds to loopback by default.
- Remote clients connect through the existing OAuth-protected Wonderland Gateway; they never access Ollama directly.
- The local runner uses outbound authenticated HTTPS requests (or loopback `http://127.0.0.1` for local testing). No inbound shell, runner port, or raw model port is exposed to the LAN or public internet. Signed job envelopes expire 5 minutes after claim (`expires_at`, checked once pre-execution by `runner.py` and not checked by `/runner/result`), subprocess timeouts in `executor.py` are 600s by default (900s for `opencode_review`), and `LassyJobQueue.claim()` resets stale `'running'` jobs after 15 minutes only during `claim()`. A single sequential runner flushes `pending-result.json` before calling `/runner/claim` (and `claim()` re-claims a single stale `<3`-attempt job back to `'running'`), so a single 900s job does not hit `409 job_not_running`; `409 job_not_running` happens with 2+ concurrent stale jobs for the same `runner_id` or cancellation while `'queued'`, and permanent `4xx` responses leave `pending-result.json` retrying in `run_forever()` (see `SECURITY.md` for details).
- Every agent receives explicit workspace roots. Home-directory-wide write access is prohibited by default.
- Browser automation uses a dedicated profile, not the everyday Chrome profile.
- Browser tasks support allowed-domain restrictions.
- Cline interactive mode requires approvals. Headless mode uses a separate configuration directory and explicit command allow/deny policy.
- Secrets never enter Git. Repository files contain only environment-variable names and `.example` templates.
- Host secrets are stored in the operating system’s secure credential facility or entered at runtime.
- Subprocesses use argument arrays and fixed executable paths. Shell-string concatenation is prohibited.
- Local runner executions append compact sorted JSON lines to `audit.jsonl`: `JobResult` records (`job_id`, `runner_id`, `status`, `started_at`, `finished_at`, `exit_code`, `output`, `output_truncated`, `signature`) plus `runner_poll_error` entries on transient poll/submit failures (`event`, `timestamp`, `error_type`, `error`, `retry_in_seconds`). Local `audit.jsonl` does not contain `workspace`, `kind` (requested action), `agent`, `model_alias`, or `verification_status`. On the control plane, the Durable Object `jobs` table stores `id`, `kind`, `workspace`, `prompt`, `runner_id`, `status`, `created_at`, `claimed_at`, `finished_at`, `exit_code`, `output`, `output_truncated`, `idempotency_key`, `attempts`, `evidence_sha256`, and `verification_status` (`"failed"`, `"result_captured"`, or `"mechanically_verified"`), and likewise omits `agent` and `model_alias`.
- Destructive file operations, credential access, application control, and arbitrary commands are not exposed through a generic desktop endpoint.

## 7. Repository Boundary

The repository contains portable configuration, launchers, diagnostics, tests, and documentation. It does not contain model weights, browser profiles, secrets, conversation databases, screenshots containing private data, or machine-specific absolute paths.

Current repository layout on `codex/05-windows-runner-service`:

```text
lassy/
├── .gitignore
├── .python-version
├── CONTRIBUTING.md
├── README.md
├── SECURITY.md
├── pyproject.toml
├── uv.lock
├── cloudflare/
│   └── lassy-control/
│       ├── .dev.vars.example
│       ├── .gitignore
│       ├── README.md
│       ├── package-lock.json
│       ├── package.json
│       ├── tsconfig.json
│       ├── vitest.config.ts
│       ├── wrangler.jsonc
│       ├── src/
│       │   └── index.ts
│       └── test/
│           ├── control.test.ts
│           ├── env.d.ts
│           ├── index.test.ts
│           └── per-runner.test.ts
├── config/
│   ├── defaults.yaml
│   ├── stack.schema.json
│   ├── workspaces.example.yaml
│   └── profiles/
│       ├── macos-intel-client.yaml
│       ├── windows-client.yaml
│       └── windows-gpu-host.yaml
├── docs/
│   ├── design-contract.md
│   ├── devin-environment.md
│   └── remote-runner.md
├── scripts/
│   ├── install-runner-task.ps1
│   └── uninstall-runner-task.ps1
├── src/lassy/
│   ├── __init__.py
│   ├── audit.py
│   ├── cli.py
│   ├── config.py
│   ├── executor.py
│   ├── protocol.py
│   ├── runner.py
│   ├── secret_store.py
│   └── workspaces.py
├── tests/
│   ├── fixtures/
│   │   └── config/
│   │       └── invalid-public-ollama.yaml
│   └── unit/
│       ├── conftest.py
│       ├── test_config.py
│       ├── test_package.py
│       ├── test_protocol.py
│       ├── test_runner.py
│       ├── test_secret_store.py
│       └── test_workspaces.py
└── .github/workflows/
    └── ci.yml
```

Planned Release 1 paths **not yet present** in the repository include `compatibility/`, `installer/`, `integrations/`, the remaining planned `src/lassy/` modules (`capabilities.py`, `diagnostics.py`, `evidence.py`, `health.py`, `installer.py`, `maintenance.py`, `paths.py`, `planner.py`, `repair.py`, `release.py`, `reports.py`, `state.py`, `subprocesses.py`, `update.py`, `verify.py`), platform lifecycle scripts (`bootstrap-*`, `launch-*`, `stop-*`), `tests/integration/`, `tests/smoke/`, `docs/{architecture,security-model,model-benchmark,operations}.md`, `docs/adr/`, `.github/workflows/{intel-mac,release}.yml`, and `config/profiles/macos-apple-client.yaml`.

Runtime data paths are not yet auto-resolved to platform-native user-data directories; the runner CLI requires `--data-dir` explicitly (`config/defaults.yaml` sets `data_dir: null`), and `.gitignore` ignores `runtime/`, `reports/private/`, `artifacts/private/`, `*.pid`, and `*.log` (while runner state files `audit.jsonl`, `seen-jobs.json`, `pending-result.json`, and `runner-secret.dpapi` live under the caller-supplied `--data-dir`).

The public repository must never contain secrets or private machine reports. Public visibility does not decide licensing: Devin must not add or change a license until the repository owner explicitly approves one.

## 8. Operational Contract

The repository exposes one host CLI (`lassy = "lassy.cli:app"` in `pyproject.toml`), which currently implements five commands in `src/lassy/cli.py`:

```text
lassy version
lassy runner-once --control-url <url> --runner-id <id> --workspace-config <path> --data-dir <path>
lassy runner --control-url <url> --runner-id <id> --workspace-config <path> --data-dir <path> [--poll-seconds 5.0]
lassy runner-secret-set --data-dir <path> [--stdin]
lassy runner-secret-status --data-dir <path>
```

The 14 planned host lifecycle commands remain **not yet implemented** in `src/lassy/cli.py` (`health` currently exists only as a remote `JobKind` in `src/lassy/protocol.py`, not as a CLI subcommand): `doctor`, `plan`, `install`, `configure`, `health` (CLI), `benchmark`, `verify`, `repair`, `update`, `rollback`, `report`, `start`, `status`, and `stop`.

Currently implemented lifecycle scripts (`scripts/install-runner-task.ps1` and `scripts/uninstall-runner-task.ps1`):

- `scripts/install-runner-task.ps1` creates an unversioned Python 3.12 virtual environment at `$DataDir\venv`, when the scheduled task already exists stops the task and any `lassy.exe` process whose `Win32_Process.ExecutablePath` matches `$DataDir\venv\Scripts\lassy.exe`, runs `uv pip install` against the repository without manifest signature/checksum verification, and registers a hidden, limited, interactive logon scheduled task (`LASSY Remote Runner`) running `lassy.exe runner ...`.
- `scripts/uninstall-runner-task.ps1` stops and unregisters the scheduled task while preserving credential and audit data under `$DataDir`.

Planned Release 1 operational mechanisms **not yet implemented**: cross-platform bootstrap/launch/stop scripts, versioned user-space release directories with an active-version shim, signed compatibility manifests, `lassy repair --safe`, opt-in GitHub update checks/staged updates, and automatic rollback on failed post-update health checks.

## 9. Release Sequence

1. Repository foundation and configuration contracts.
2. Cross-platform preflight and machine report.
3. Windows GPU-host bootstrap and local-only OpenCode/Ollama path.
4. Browser Use MCP integration and end-to-end local task.
5. Cline interactive and headless profiles.
6. Verification suite and Windows CI.
7. Intel Mac client bootstrap and manual/GitHub Intel validation.
8. Wonderland Gateway job tools and authenticated Windows client profile.
9. Signed release bundle and installation guide.
10. Capability resolver, versioned installer, classified repair engine, and signed staged updater.
11. Narrow remote-runner and Cloudflare Durable Object job queue (`cloudflare/lassy-control/` + `src/lassy/runner.py`, already implemented ahead of steps 2–10 in the pre-release restricted-runner stage); any broader custom policy/routing service remains deferred pending evidence.

## 10. Definition of Done

Release 1 is complete when:

- A clean Windows 11 machine can run the bootstrap, configure a profile, launch enabled services, and produce a passing machine-readable verification report.
- OpenCode can use an approved Ollama model and complete a file task in an isolated workspace.
- OpenCode or Cline can invoke Browser Use against an allowed test domain and save a result artifact.
- Cline works interactively with approval and separately in a restricted headless test workspace.
- A second Windows client can use the authenticated primary-host model gateway without raw Ollama exposure.
- The Intel i9 Mac can install the client profile, run OpenCode and optional coding/browser checks, and use the primary gateway.
- Local-only mode makes no cloud model calls.
- Cloud fallback requires an explicit profile setting and is visible in the audit report.
- CI passes on Ubuntu and Windows; the Intel macOS workflow passes manually or on its scheduled release gate.
- Installation, upgrade, rollback, troubleshooting, and uninstall instructions are verified on physical machines.
- *(Planned — not yet implemented)* A clean supported machine can run the bootstrap installer, receive an explainable profile recommendation, and preview every planned mutation before approval.
- *(Planned — not yet implemented)* `lassy doctor` distinguishes required, optional, incompatible, and degraded dependencies and returns stable machine-readable exit codes.
- *(Planned — not yet implemented)* `lassy repair --safe` repairs only LASSY-owned reversible state; approval-required actions are listed but not executed.
- *(Planned — not yet implemented)* A staged update either passes health checks and becomes active or rolls back to the prior healthy version.
- No custom keyword router or unrestricted desktop-control API has been added.

## 11. References Used for This Contract

- Devin environment configuration: https://docs.devin.ai/onboard-devin/environment
- Devin declarative blueprints: https://docs.devin.ai/onboard-devin/environment/blueprints
- OpenCode Cloudflare setup: https://developers.cloudflare.com/agent-setup/opencode/
- OpenHands local-model guidance: https://github.com/OpenHands/docs/blob/main/openhands/usage/llms/local-llms.mdx
- Cline CLI: https://github.com/cline/cline/blob/main/apps/cli/README.md
- Cline configuration: https://docs.cline.bot/getting-started/config
- Browser Use CLI: https://github.com/browser-use/browser-use/blob/main/browser_use/skill_cli/README.md
- Ollama macOS requirements: https://docs.ollama.com/macos
- Ollama context guidance: https://docs.ollama.com/context-length
- GitHub runner images: https://github.com/actions/runner-images

