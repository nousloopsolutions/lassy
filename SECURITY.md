# Security Policy

## Reporting a vulnerability

Report security issues privately to the repository owner. **Do not open a
public GitHub issue for a vulnerability.** Until a dedicated security contact
address is published, use GitHub's private vulnerability reporting
(`Security` → `Report a vulnerability`) or contact the owner directly.

Include a description of the issue, affected versions, reproduction steps, and
any redacted evidence. Do not include live secrets, access tokens, or private
machine reports in your report.

## Trust boundaries

### Ollama loopback binding

Ollama binds to `127.0.0.1` (loopback) on every supported profile. Raw Ollama
port `11434` is **never** exposed to the LAN or the public internet.

Remote clients reach the primary GPU host only through the OAuth-protected
Wonderland Gateway and its authenticated Cloudflare Tunnel path. Clients
never receive the local proxy credential or connect to a raw LAN-exposed
Ollama port.

### Workspace isolation

Every agent receives explicit workspace roots. Home-directory-wide write
access is prohibited by default. Browser automation uses a dedicated profile,
not the everyday Chrome profile, and supports allowed-domain restrictions.
Cline interactive mode requires approvals; headless mode uses a separate
configuration directory and an explicit command allow/deny policy.

### Subprocess safety

All subprocesses use argument arrays with `shell=False` and fixed executable
paths. Shell-string concatenation is prohibited. Executable identity is
verified before a recorded PID is terminated.

### Audit records

Local runner executions append compact sorted JSON lines to `audit.jsonl` with
file mode `0o600` and `os.fsync`. For each claimed or rejected job, the local
record is a serialized `JobResult` containing 9 fields: `job_id`, `runner_id`,
`status` (`"succeeded"`, `"failed"`, or `"rejected"`), `started_at`,
`finished_at`, `exit_code`, `output`, `output_truncated`, and `signature`; it
does not record `workspace`, `kind` (requested action), `agent`, `model_alias`,
or `verification_status`. When `run_forever` hits a transient HTTP, JSON, or
OS error, it also appends a `runner_poll_error` audit record with `event`,
`timestamp`, `error_type`, `error`, and `retry_in_seconds`.

On the Cloudflare control plane, the `LassyJobQueue` Durable Object SQLite
`jobs` table stores `id`, `kind`, `workspace`, `prompt`, `runner_id`, `status`,
`created_at`, `claimed_at`, `finished_at`, `exit_code`, `output`,
`output_truncated`, `idempotency_key`, `attempts`, `evidence_sha256`, and
`verification_status` (`"pending"` as the column default until a result is
recorded or the job fails, `"failed"`, `"result_captured"` for succeeded
`opencode_review` jobs, or `"mechanically_verified"` for other succeeded jobs);
neither `agent` nor `model_alias` is stored.

### No generic desktop control

Destructive file operations, credential access, application control, and
arbitrary commands are not exposed through a generic desktop endpoint. No
unrestricted desktop-control API or FastAPI router exists in Release 1.

### Remote runner

The runner initiates outbound HTTPS requests (or loopback `http://127.0.0.1`
for local testing) and does not listen on a network port.

- **Secrets and authentication**: The control Worker allows `runner_id` values
  matching `/^[a-zA-Z0-9_-]{3,64}$/`, but `runnerSecretName()` only assigns a
  per-runner binding (`LASSY_RUNNER_SECRET__<ID>`) for lowercase
  `[a-z0-9-]{3,64}` IDs and returns `null` if uppercase letters or underscores
  are present. When a per-runner binding is set with length `>= 32`, only that
  secret is accepted; if a per-runner binding is set with fewer than 32
  characters, authentication is refused; otherwise, authentication falls back
  to the shared `LASSY_RUNNER_SECRET`. Both the Python runner and the Worker
  enforce `>= 32` string characters (UTF-16 code units in JS, Python `len()` in
  Python) rather than UTF-8 byte length. `/control/*` endpoints authenticate
  `X-Lassy-Control-Secret` against `LASSY_CONTROL_SECRET` with
  `timingSafeEqual` without enforcing a minimum length of 32 characters. On the
  host, the CLI reads `LASSY_RUNNER_SECRET` from the environment before falling
  back to Windows DPAPI storage (`RunnerSecretStore`).
- **Replay, nonces, and seen-ID retention**: `/runner/claim` attaches a
  32-hex-character `nonce`, and `JobEnvelope` checks `nonce` length (`16..128`)
  under the HMAC-SHA256 signature, but neither `protocol.py` nor `runner.py`
  tracks or verifies `nonce` uniqueness. `Runner.run_once()` checks and records
  `job.id` in `seen-jobs.json` *before* calling `executor.execute(job)`, and
  `_remember()` slices an unordered Python `set` (`list(self._seen())[-999:]`),
  which evicts an arbitrary prior ID once `>= 1,000` IDs are retained. When
  the Durable Object resets a stale `'running'` job (`attempts < 3`) back to
  `'queued'`, it keeps the same `job.id`, so the same runner rejects a re-claim
  of that ID as a replay (`status="rejected"`).
- **Expiry, execution timeouts, stale-job reclaim, and pending results**:
  `/runner/claim` sets `expires_at` to 5 minutes after claim, `JobExecutor`
  enforces a 600-second subprocess timeout by default (900 seconds for
  `opencode_review`), and `LassyJobQueue.claim()` uses a 15-minute stale-claim
  threshold evaluated only inside `claim()`. The runner verifies `expires_at`
  only once before execution, and `/runner/result` does not check `expires_at`.
  Because a single sequential runner flushes `pending-result.json` before
  calling `/runner/claim` and `claim()` immediately re-claims a single stale
  `<3`-attempt job back to `'running'`, a single runner executing a 900-second
  `opencode_review` does not automatically hit `409 job_not_running`.
  `409 job_not_running` occurs if 2 or more concurrent stale jobs exist for the
  same `runner_id` (because `claim()` resets all stale `<3`-attempt jobs to
  `'queued'` but re-claims only `LIMIT 1`) or if a job is cancelled while
  `'queued'`. In addition, `_flush_pending_result()` calls `raise_for_status()`
  before unlinking `pending-result.json`, so any permanent `4xx` response (such
  as `409 job_not_running`, or `404 job_not_found` for `"invalid-job"`) wedges
  `run_forever()` in a retry loop without advancing to new claims.

Remote payloads choose a registered workspace name, never a filesystem path or
command string. Only fixed job types are supported. OpenCode review runs with
edits, shell, external directories, network tools, plugins, and subagents
denied. Dependency changes, code edits, deployment, restarts, Git pushes,
secret access, and destructive operations are not runner capabilities in this
release.

## Secrets

- Secrets never enter Git. Repository files contain only environment-variable
  names and `.example` templates.
- Host secrets are stored in the operating system's secure credential facility
  or entered at runtime.
- The public repository must never contain secrets, private machine reports,
  model weights, browser profiles, conversation databases, or screenshots
  containing private data.

## Update and repair safety

- **Current implementation (`codex/05-windows-runner-service`)**: `lassy
  repair --safe`, signed compatibility manifests, staged updates, and
  automatic versioned rollback are **not yet implemented** (`src/lassy/cli.py`
  currently exposes only `version`, `runner-once`, `runner`,
  `runner-secret-set`, and `runner-secret-status`). Today,
  `scripts/install-runner-task.ps1` creates an unversioned virtual environment
  at `$DataDir\venv`, when the scheduled task already exists stops the task and
  running `lassy.exe` processes matching that venv executable path, runs
  `uv pip install` without manifest signature/checksum validation, and
  registers a hidden, limited, interactive logon scheduled task; `scripts/uninstall-runner-task.ps1` stops and unregisters the task while
  preserving credential and audit data.
- **Planned target policy**: When implemented, `lassy repair --safe` will touch
  only LASSY-owned reversible state (installing or upgrading external
  applications, downloading models, changing PATH/startup behavior, terminating
  unowned processes, modifying network/firewall settings, accessing credentials,
  or deleting caches will require explicit approval), LASSY will never repair
  GPU drivers, the operating system, or a personal browser profile, and update
  application will be opt-in and stable-channel only with signature/checksum
  validation and post-update rollback on failure.
