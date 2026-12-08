# Architecture Decision Records — Antigravity Bot

> **Status**: Living document (mirrored in Linear Project Documents and `docs/architecture-decisions.md` once scaffolded). Every consequential architectural choice is recorded here with options considered, decision, consequences, and verification status. Update whenever live probes, gate findings, or requirement changes alter a decision.

---

## Index

| ID | Title | Status | Verified By |
| :--- | :--- | :--- | :--- |
| **ADR-001** | Python 3.12+ Runtime, Dependencies, Logging & Single-Instance Lock | Accepted (Verified) | T01, T03 |
| **ADR-002** | Antigravity Engine via `agy acp --sandbox` (JSON-RPC 2.0) | Accepted (Verified — Live Gate 1) | T02, T05, T06, T10 |
| **ADR-003** | Slack Socket Mode (`slack-bolt`), Streaming & Sleep/Wake Watchdog | Accepted (Unit-Verified; Awaiting Gate 2–3) | T11, T12, T16, T20 |
| **ADR-004** | Session Mapping, Thread Isolation & Context Overflow Policy | Accepted (Unit-Verified; Awaiting Gate 2–3) | T08, T11, T16, T19, T20 |
| **ADR-005** | OpenClaw-Style Markdown Memory + SQLite FTS5 Index | Accepted (Amended & Verified by ADR-013) | T03, T04, T10, `IAN-270`, `IAN-272`, `IAN-276` |
| **ADR-006** | Security Boundary, Secret Hygiene & Interactive Permission Gate | Accepted (Amended & Verified by ADR-013) | T01, T05, T07, T10, T13, T16, T20, `IAN-271`, `IAN-272`, `IAN-276` |
| **ADR-007** | Proactive Heartbeat & Cron Scheduler with Sleep/Wake Misfire Guard | Accepted (Unit-Verified; Awaiting Gate 3) | T03, T08, T17, T19, T20 |
| **ADR-008** | Local macOS Process Lifecycle (`launchd` & TCC `~/Documents`) | Accepted (Unit-Verified; Awaiting Gate 4) | T21, T23 |
| **ADR-009** | Attachment Sandbox Boundary, Download Security & TTL Lifecycle | Accepted (Sandbox Verified T02; Unit-Verified T14, T19) | T02, T14, T16, T19 |
| **ADR-010** | Slack App Home Dashboard & Safe Modal Editing | Accepted (Unit-Verified; Awaiting Gate 2–3) | T11, T15, T16, T19, T20 |
| **ADR-011** | Unified Event Gateway, Priority EventBus & Gmail IMAP IDLE Watcher | Accepted (Unit-Verified; Awaiting Gate 3) | T03, T08, T11, T17, T18, T19, T20 |
| **ADR-012** | Local Playwright Persistent Profile, Keychain Auth Broker & Slack Handoff | Accepted (Verified — Unit + Live Chromium) | `tests/test_browser_broker.py` |
| **ADR-013** | Adaptive Assistant Memory, Priorities, 3-Tier Hybrid Autonomy, Taint Firewall & Four Learning Signals | Accepted (Verified — Gate 1 & Gate 2 E2E) | `IAN-268`..`IAN-279`, `tests/test_assistant_integration.py`, `tests/test_assistant_e2e.py` |

---

## ADR-001: Python 3.12+ Runtime, Dependencies, Logging & Single-Instance Lock

- **Context**: The host Mac currently has macOS system Python 3.9.6 (EOL, LibreSSL) and Homebrew (`/opt/homebrew/bin/brew`). We need modern async I/O for Socket Mode WebSockets, stdio JSON-RPC, IMAP IDLE push connections, SQLite FTS5, secret-safe rotating logs from day 1, and single-instance protection.
- **Decision**:
  - Standardize on **Python 3.12+** (`brew install python@3.12`) in `.venv`.
  - Runtime dependencies: `slack-bolt`, `aiohttp`, `aioimaplib`, `keyring`, `pydantic`, `pyyaml`, `croniter`. Dev dependencies: `pytest`, `pytest-asyncio`, `ruff`.
  - **Async SQLite strategy**: Use stdlib `sqlite3` with `WAL` mode, `PRAGMA busy_timeout = 5000`, `PRAGMA foreign_keys = ON`, wrapped via `asyncio.to_thread()` behind an async lock.
  - **Logging from T01**: Structured rotating file logs (`RotatingFileHandler` under `data/logs/bot.log`) with a mandatory **secret-redaction filter** scrubbing `xoxb-*`, `xapp-*`, Bearer tokens, and all secret values loaded from `SecretStore` before writing.
  - **Single-instance lock**: Acquire a non-blocking `fcntl.flock` lock on `data/bot.lock` at `agy-bot run` startup so manual runs and `launchd` never open dual Socket Mode or IMAP connections or double-fire schedules.
- **Consequences**: Requires one `brew install python@3.12` in T01; eliminates EOL Python workarounds, dual-instance bugs, and late logging retrofits.

---

## ADR-002: Antigravity Engine via `agy acp --sandbox` (JSON-RPC 2.0)

- **Context**: The bot must reuse the user's existing Antigravity login, skills, MCP servers, and connected Google Workspace plugins (`gmail`, `gcalendar`, `gdrive`, `gdocs`, `gsheets`, `gslides`) without a separate `GEMINI_API_KEY`, while supporting streaming, cancellation, persistent sessions, and interactive tool approvals.
- **Decision**:
  - Use `agy acp --sandbox` behind `AgyAcpEngine` with strict transport/session separation.
  - **Subprocess safety & robustness**:
    - Spawn in its own process group (`start_new_session=True`) with `cwd=workspace/` and scrubbed environment removing `SLACK_*` and `GMAIL_IMAP_*` secrets.
    - Configure `asyncio.create_subprocess_exec` stream `limit >= 16 MiB` to prevent `LimitOverrunError` on large diffs/tool outputs.
    - Dispatch reverse `session/request_permission` callbacks in detached `asyncio.Task`s (never blocking the stdout reader loop) so other sessions and `session/cancel` remain responsive.
    - Clean teardown (`SIGTERM` -> grace -> `SIGKILL` via `os.killpg`), turn idle timeouts, automatic crash respawn with backoff, and side-effect-safe 1-time mid-turn retry in `BotCore` (only when `had_tool_calls == False`; fails closed if a tool already executed).
- **Verified Wire Contract (`T02`, Antigravity ACP Server v1.5.24)**:
  - Framing: **NDJSON** (one JSON-RPC 2.0 object per newline).
  - `initialize`: `protocolVersion: 1`, `agentCapabilities.loadSession: true`, `promptCapabilities: {image: true, audio: false, embeddedContext: true}`, `sessionCapabilities: {resume, close, load, list, additionalDirectories, fork}`, `_meta.antigravity.systemPrompt.append: true`.
  - Concurrent sessions: Single `agy acp --sandbox` process natively multiplexes simultaneous `session/prompt` calls across distinct `sessionId`s (2 concurrent sessions finished in 3.17s, both `end_turn`).
  - Streaming `session/update`: `agent_message_chunk` (`update.content.text`), `agent_thought_chunk`, `tool_call` / `tool_call_update` (`name`, `kind`, `args`, `title`, `status`, `locations`), `usage_update` (`used`, `size`).
  - Reverse `session/request_permission`: JSON-RPC `id` may be a **string** (`"1"`) — preserve exact `id` type in response; `params.toolCall` carries `name` (`run_command`, `read_file`, etc.), `kind`, `args`, `rawInput`, `title`; `params.options` provides `[{optionId: "allow", kind: "allow_once"}, {optionId: "deny", kind: "reject_once"}]`.
  - Cancellation: `session/cancel` notification cleanly interrupts an in-flight turn with `stopReason: "cancelled"`.
  - Fixtures saved in `tests/fixtures/acp_traces.json`.

---

## ADR-003: Slack Socket Mode (`slack-bolt`), Streaming & Sleep/Wake Watchdog

- **Context**: The bot runs locally on macOS behind NAT with no public URL/tunnel, and must survive Mac lid-close sleep/wake cycles, Slack rate limits, and large Markdown responses.
- **Decision**:
  - Implement `SlackEventGateway` (conforming to `EventGateway`, see **ADR-011**) on `slack-bolt` (`AsyncApp` + `AsyncSocketModeHandler`) with version-controlled `slack-app-manifest.yaml` and `docs/slack-setup.md` delivered in `T11` (before Gate 2).
  - **Event hygiene & disconnect catch-up**: `ack()` immediately before slow turns; emit canonical `slack:msg:<channel>:<ts>` `event_id`s deduplicated atomically by `EventBus` SQLite `events`; ignore `bot_id`; explicitly accept `subtype in (None, "file_share")`; track persistent DM watermark `slack:dm_cursor:<channel>` in `gateway_cursors` (first boot sets watermark to latest message with zero history flood) and run bounded `conversations.history` + active DM `conversations.replies` catch-up on reconnect/restart.
  - **Streaming & formatting**: Plain Slack `mrkdwn` (no `Stop` button), immediate first-chunk flush, throttled `chat.update` (default 0.6s), HTTP `429`/`5xx` + transient network retry with jittered backoff (fail fast on permanent `4xx`), and live overflow split >3,500 chars.
  - **Offline startup & Sleep/Wake Watchdog**: Offline-safe `start()` degrades cleanly into watchdog reconnect instead of crash-looping; monotonic-vs-wall-clock sleep/wake detector + active `auth.test` liveness probe for silent half-open TCP drops forcing clean reconnect + catch-up with jittered backoff.
  - **Controls**: Primary human controls live in the **Slack App Home tab** and popup edit modals (see **ADR-010**); `!` commands (`!help`, `!new`, `!cancel`, `!status`, `!memory`, `!remember`, `!heartbeat`, `!jobs`, `!gateways`, `!pause`, `!resume`) remain available as fast shortcuts.

---

## ADR-004: Session Mapping, Thread Isolation & Context Overflow Policy

- **Decision**:
  - **Top-level DM**: Maps to `dm:<channel_id>` (continuous until `!new`).
  - **Threaded reply in DM**: Maps to `thread:<channel_id>:<thread_ts>` if `thread_ts` is a registered proactive/email alert or branched thread; otherwise routes to `dm:<channel_id>`.
  - **Channel `@mention`**: Always maps to `thread:<channel_id>:<thread_ts>` (follow-up replies in a channel require `@mention` in v1 to avoid broad channel-history scopes).
  - **Proactive / Email alert target**: Resolves DM channel via `conversations.open(users=SLACK_ALLOWED_USER_ID)` if `SLACK_PROACTIVE_CHANNEL_ID` is unset; binds each posted alert's Slack `ts` to its isolated `agy` session so replying in-thread continues seamlessly with full email/briefing context.
  - **Context overflow guard**: On DM context-limit error (or configured turn cap), append a concise summary to `workspace/memory/YYYY-MM-DD.md`, roll over to a fresh memory-bootstrapped session, and notify the user.

---

## ADR-005: OpenClaw-Style Markdown Memory + SQLite FTS5 Index

- **Decision**:
  - Human-editable files under `workspace/`: `SOUL.md`, `USER.md`, `MEMORY.md`, `HEARTBEAT.md`, and atomic append-only `memory/YYYY-MM-DD.md` (`temp file + os.replace`).
  - **Write ownership**: Agent auto-writes allowed only inside `workspace/memory/`; edits to `SOUL.md`, `USER.md`, `MEMORY.md`, `HEARTBEAT.md` require explicit user approval. Users can also update via `!remember <note>` or Slack App Home modals.
  - **Bootstrap budgets**: 4,000 chars per file, 12,000 chars total with `[truncated]` markers.
  - **FTS5 index**: Track `(path, mtime_ns, size)` in `memory_files`; prune deleted/renamed files from `memory_fts`; sanitize/quote queries before `FTS5 MATCH`.

---

## ADR-006: Security Boundary, Secret Hygiene & Interactive Permission Gate

- **Decision**:
  1. **Mandatory single-user allowlist**: Fail fast on Slack startup if `SLACK_ALLOWED_USER_ID` is empty. Reject all Slack events, App Home views, modal submissions, and button clicks from non-allowlisted users.
  2. **Secret isolation (macOS Keychain `SecretStore`)**: Never store gateway secrets in plaintext `.env` files (especially under iCloud-synced `~/Documents`). Store the 3 gateway secrets (`slack_bot_token`, `slack_app_token`, `gmail_imap_app_password`) encrypted at rest in macOS Keychain via `keyring` (`service="com.antigravity.bot"`), managed via `agy-bot secrets set|status|delete` with masked `getpass` input. Provide an `InMemorySecretStore` for unit tests. Load secrets into Python daemon memory only for `SlackEventGateway` and `EmailEventGateway`; scrub `SLACK_*` and `GMAIL_IMAP_*` from `agy acp` subprocess env; dynamically redact all loaded secret values in logs; explicitly deny agent reads of `data/bot.db`, `data/bot.lock`, `~/.ssh`, Keychain DBs, and shell invocations of macOS `security` Keychain-read commands.
  3. **Allowlist-only auto-approval (`sandboxed_confirm`)**: Auto-approve only explicitly allowlisted read/search/fetch tools (outside denied paths) and writes strictly inside `workspace/memory/` (canonicalized via `Path.resolve().is_relative_to(...)` blocking symlink traversal). All other tools default to **Ask**.
  4. **Unattended event safety (`is_unattended=True`)**: Applies to both scheduled events (`schedule.*`) and external reactive events (`email.received`). `PermissionGate` fails closed on destructive actions and outbound sends (e.g., `gmail mutate send/reply/forward`, calendar invites) while permitting read-only inspection (including safe `<plugin> --version` pre-checks discovered during live Gate 1 `gcalendar` verification, with shell chaining blocked) and safe draft creation (`gmail mutate create-draft` if allowed) — preserving interactive Slack approval for user-initiated DM turns on the shared `agy acp` process.
  5. **Session allow scope**: `Allow for Session` scoped strictly to `(session_id, exact_tool_name)`, cleared on `!new` and process restart.
  6. **Fail-closed & idempotent approvals**: Timeout (300s default) fails closed (`reject_once`); duplicate/stale clicks handled idempotently; every decision logged to SQLite `approvals`.

---

## ADR-007: Proactive Heartbeat & Cron Scheduler with Sleep/Wake Misfire Guard

- **Decision**:
  - Implemented as **`ScheduledEventGateway`** (conforming to `EventGateway`, see **ADR-011**), polling every 30s using timezone-aware local time (`datetime.now().astimezone()`).
  - **Append-only `job_runs` schema**: `job_runs(id, job_id, scheduled_for, started_at, finished_at, status, summary)` with `UNIQUE(job_id, scheduled_for)` guaranteeing at-most-once cron runs across restarts.
  - **Overlap lock**: Never emit a new event for `job_id` while a prior run of `job_id` is still in-flight.
  - **Quiet hours & misfire precedence**: Evaluate `quiet_hours` (with midnight wraparound) first; heartbeats use short `misfire_grace_minutes` (10 min), briefings use wider grace (120 min).
  - **Strict silence parser (`is_no_action`)**: Suppress Slack delivery ONLY when full normalized response equals `HEARTBEAT_OK` or `NO_ACTION` (optional trailing punctuation), never via substring match.
  - Drives periodic local maintenance events (attachment TTL cleanup).

---

## ADR-008: Local macOS Process Lifecycle (`launchd` & TCC `~/Documents`)

- **Decision**:
  - `agy-bot service install|uninstall|status|logs` manages `~/Library/LaunchAgents/com.antigravity.bot.plist` (`RunAtLoad=true`, `KeepAlive=true`, `ThrottleInterval=10`, explicit `PATH`, `LANG=en_US.UTF-8`, `StandardOutPath`/`StandardErrorPath`).
  - The repository is placed outside `~/Documents` (`~/Projects/antigravity-bot`) to avoid macOS TCC `EPERM` friction under `launchd`; `agy_bot/launchd.py` still emits a TCC warning if installed from inside `~/Documents`. Gate 4 (`T23`) runs the live `launchd` smoke test.

---

## ADR-009: Attachment Sandbox Boundary, Download Security & TTL Lifecycle

- **Decision**:
  - Stage Slack uploads inside `workspace/.attachments/` (verified readable inside `--sandbox` in `T02`, excluded from FTS5 & git).
  - Stream `url_private_download` via `aiohttp` without forwarding `Authorization: Bearer` across redirects; enforce 25 MiB byte cap and sanitized `uuid4`-prefixed filenames.
  - Clean up attachments older than 7 days via the scheduled maintenance hook.

---

## ADR-010: Slack App Home Dashboard & Safe Modal Editing

- **Decision**:
  - Enable `app_home.home_tab_enabled: true` and `app_home_opened` in `slack-app-manifest.yaml` (`T11`), rendered via `views.publish` over Socket Mode (`T15`).
  - **Dashboard layout**: Live status & **Gateways Health** (`Slack Socket Mode`, `Gmail IMAP IDLE`, `Scheduler`), one-click **Pause/Resume**, **Run Heartbeat Now**, **New DM Session**, modal editors (`views.open` + `view_submission`) for `USER.md`, `MEMORY.md`, and `HEARTBEAT.md`, plus last 5 `job_runs` and `approvals`.
  - **Strict access control**: Non-allowlisted users see only a minimal restricted notice; all callbacks enforce `allowed_user_ids`.
  - **No-corruption editing**: Respect Slack's 3,000-char `plain_text_input` cap (full editor `<= 3,000` chars; safe **Append Note** modal + local path when `> 3,000` chars); optimistic concurrency via `expected_mtime_ns` in `private_metadata`; atomic write + immediate FTS5 re-index + App Home refresh.

---

## ADR-011: Unified Event Gateway, Priority EventBus & Gmail IMAP IDLE Watcher

- **Context**: The bot must react cleanly to two classes of triggers — (1) **scheduled events** (heartbeats, cron briefings) and (2) **real-time external events** (Slack messages/interactions, incoming Gmail emails, and future sources) — without coupling `BotCore` to individual transports, without burning LLM tokens when idle, and without letting background events starve interactive chat or trigger prompt-injected outbound actions.
- **Options Considered for New-Email Detection**:
  1. **Gmail IMAP IDLE with App Password (`aioimaplib`)** (Chosen) — sub-second push notification (RFC 2177), zero LLM tokens when idle, no Google Cloud project required; `agy`'s already-signed-in Gmail plugin handles deep thread reading and drafting when an email warrants action.
  2. Direct Gmail API (`users.history.list` via Desktop OAuth) — official REST polling every 60s, zero idle tokens, but requires creating a Google Cloud OAuth app.
  3. Periodic `agy` poll via Antigravity `gmail` plugin — zero extra credentials, but burns model tokens on empty polls and adds 5–10 min latency.
- **Decision**:
  1. **Unified `EventGateway` Protocol**: Every trigger source (`SlackEventGateway`, `ScheduledEventGateway`, `EmailEventGateway`, and any future gateway) implements `start(sink)`, `stop()`, and `health()`, emitting typed `BotEvent(event_id, kind, source, occurred_at, priority, context_key, payload, reply_target, is_unattended)`.
  2. **Durable `EventBus` & Priority Queue (`agy_bot/events.py`)**:
     - Persists every ingested event in SQLite `events(event_id PRIMARY KEY, ...)` using `INSERT OR IGNORE` for atomic deduplication across reconnects and Mac sleep/wake.
     - Dispatches via `asyncio.PriorityQueue` ordered `INTERACTIVE (0) > REALTIME (1) > SCHEDULED (2) > MAINTENANCE (3)` so interactive Slack DMs are never blocked behind email triage or heartbeats.
  3. **Declarative `EventRouter` (`agy_bot/router.py`, `events.yaml`)**:
     - Applies deterministic pre-LLM filters (ignore `Auto-Submitted`, `List-Unsubscribe`, `Precedence: bulk|list`, configured `ignore_senders`, and self-sent mail — zero LLM cost).
     - Enforces `quiet_hours` with optional `vip_senders` bypass.
     - Wraps untrusted external payloads in explicit `<untrusted_email>...</untrusted_email>` data-only delimiters before passing to `BotCore`.
     - Suppresses outbound notifications when the agent responds with strict `NO_ACTION` / `HEARTBEAT_OK`.
  4. **`EmailEventGateway` (`agy_bot/email_gateway.py`)**:
     - Connects to `imap.gmail.com:993` over TLS using `gmail_imap_user` from `config.yaml` and `gmail_imap_app_password` from macOS Keychain `SecretStore` (strictly isolated from `agy acp` env and redacted in logs).
     - Tracks `{"uidvalidity": int, "last_uid": int}` in SQLite `gateway_cursors`. On first boot or `UIDVALIDITY` change, initializes watermark to `UIDNEXT - 1` so existing inbox mail never causes an alert flood.
     - Fetches headers + bounded plain-text preview (<=2,000 chars) strictly with **`BODY.PEEK[...]`** so unread status in Gmail is never altered.
     - Renews RFC 2177 `IDLE` every 15 minutes (well below Gmail's ~29-minute drop), hooks into the macOS monotonic-vs-wall-clock sleep/wake detector to reconnect immediately and catch up any UIDs missed during sleep, uses jittered backoff on transient drops, and classifies permanent `ImapAuthError` separately (15m recheck + single deduped owner alert).
- **Consequences**: Clean, extensible multi-gateway architecture with sub-second email reactivity, zero idle LLM cost, strict prompt-injection containment, and unified deduplication across every trigger source.

---

## ADR-012: Local Playwright Persistent Profile, Keychain Auth Broker & Slack Handoff

- **Context**: Some personal workflows require visiting login-gated websites that lack an official API, while preserving strict secret isolation (never giving the LLM/agent Keychain access) and never attempting to bypass CAPTCHAs, anti-bot challenges, MFA, or Google SSO flows.
- **Decision**:
  1. **Persistent per-site Chromium profiles (`data/browser-profiles/<site_id>`)**: Managed by `BrowserAuthBroker` (`agy_bot/browser_broker.py`) behind a mockable `BrowserDriver` protocol + production `PlaywrightBrowserDriver`. Sessions persist `HttpOnly` cookies across runs and stay gitignored under `data/`.
  2. **Origin-locked Keychain password broker**: Per-site credentials (`site:<site_id>:username`, `site:<site_id>:password`) live in macOS Keychain (`SecretStore`, `service="com.antigravity.bot"`) via `agy-bot sites set-creds <site_id>`. Passwords are read ONLY inside Python immediately before filling an input on an explicitly allowlisted `allowed_origins` host, redacted in `SiteCredentials.__repr__`, and never passed to `agy acp` or logs.
  3. **Strict human-gate stop & Slack Handoff (`agy_bot/slack_handoff.py`)**: `detect_human_gate` stops immediately on Cloudflare Turnstile, reCAPTCHA, hCaptcha, Google/Microsoft/Apple SSO redirects, or MFA prompts (and whenever `auth_mode: manual_sso` expires). `SlackHandoffBridge` posts an owner-only Block Kit card with **Open browser to sign in** (launches visible headed Chromium on the same persistent profile), **I've signed in — continue** (closes headed window, flushes cookies, re-verifies session), and **Cancel** (fail-closed timeout).
  4. **Operator & agent surface**: `!sites` and `!browse <site_id> [path] [-- <question>]` (wrapping page content in `<untrusted_webpage>` data delimiters), `agy-bot sites list|set-creds|delete-creds|status|login|visit`, and optional stdio MCP server `agy-bot browser-mcp` (verified live that `agy acp` v1.5.24 ignores `session/new` `mcpServers`, so direct `BotRuntime` commands handle live Slack handoff seamlessly while `browser-mcp` can optionally be added to `~/.gemini/antigravity/mcp_config.json`).
- **Consequences**: Password-only sites without anti-bot checks stay logged in unattended with zero LLM password exposure; Google SSO and anti-bot sites reuse persistent cookies cleanly with one-click Slack handoff whenever human sign-in is required.

---

## ADR-013: Adaptive Assistant Memory, Priorities, 3-Tier Hybrid Autonomy, Taint Firewall & Four Learning Signals

- **Status**: Accepted & Verified (M6 Gate 1 `tests/test_assistant_integration.py` + Gate 2 `tests/test_assistant_e2e.py` + full suite `135 passed, 3 deselected`, `ruff check` clean, 2026-12-07; amends **ADR-005** and **ADR-006**)
- **Context**: Ollie Bot needs shared short-term working memory, curated long-term memory, ranked priorities (`P0`/`P1`/`P2`), and continuous learning across Slack chat, proactive alert feedback, periodic consolidation, and approval-pattern analysis — purely locally on macOS with `agy acp` v1.5.24 (which ignores `session/new` `mcpServers`), zero cloud/embedding dependencies, and strict prompt-injection and shared-channel privacy boundaries.
- **Amendments to Prior ADRs**:
  - **ADR-005 Amendment**: Preserves `SOUL.md`, `USER.md`, and `HEARTBEAT.md` as strictly Tier 3 (human or explicit approval-gated deterministic patch), while permitting `AssistantService` to mirror Tier-1 structured `long_term_memories` into a sanitized delimited managed block (`<!-- OLLIE_MANAGED_START -->` .. `<!-- OLLIE_MANAGED_END -->`) inside `workspace/MEMORY.md` with SHA-256 manual-edit preservation, `threading.Lock` + `asyncio.Lock` serialization, immutable audit logging, and row+block state-matched Undo.
  - **ADR-006 Amendment**:
    1. Closes `unattended_memory_note_write` (`permissions.py`): unattended turns (`email.received`, heartbeats, briefings, consolidation) may no longer auto-write `workspace/memory/`.
    2. Replaces loose `_UNATTENDED_SAFE_READONLY_CMD_RE` with `validate_pure_readonly_plugin_cmd` — an explicit non-file-writing `(plugin, readonly, subcommand)` allowlist explicitly excluding `download`, `download-attachment`, and `export`, rejecting `$`/`~`/file-output flags/extra env prefixes and restricting `<skill>` paths to `[a-zA-Z0-9_-]+`.
    3. Blocks `read_url_content` and `search_web` while `is_unattended=True` to prevent URL exfiltration of bootstrapped memory.
    4. Propagates runtime `is_tainted` (sticky in SQLite `sessions` + turn-scoped `turn_read_untrusted`), `is_private_admin_surface`, `deny_all_tools`, and `allow_drafts` to `PermissionGate`: blocks all workspace writes on tainted turns (even in `autonomous` mode or `Allow for Session`), blocks workspace reads on shared channels, and permits Signal 4 approved narrow read-only allowlist rules strictly under `sandboxed_confirm` for clean interactive admin turns (re-validated at evaluation time).
- **Decision**:
  1. **SQLite Migration v2 + Lossless Managed `MEMORY.md` Mirror**: Store structured working memory (cap 15 + overflow/expiry), priorities, long-term memories (preserving row `id` on `mem_key` reactivation), immutable `audit_log`, live `email_filter_overrides`, `alert_cards` + `alert_feedback` (`UNIQUE(alert_id, rating)`), `suggestions` (partial unique pending index + atomic `UPDATE`), `suggestion_suppressions` (30d cooldown), and `learned_allowlist` in additive Migration v2 (`data/bot.db`).
  2. **Zero-Latency `<ollie_actions>` Directive + Live Stream Filter**: Capture conversational learning via bounded optional trailing `<ollie_actions>` JSON directives (max 16 KiB, max 10 actions/turn, max 5 DM cards/turn) stripped live by a per-attempt `ActionDirectiveStreamFilter` (with `flush()`), tier- and taint-enforced strictly in Python (`AssistantService`), with a concise 1-line inline footer on clean interactive private DM/CLI turns.
  3. **Two-Pass Provenance-Isolated Consolidation**: Separate trusted local-note consolidation (Pass 1: `is_unattended=True, is_tainted=False, deny_all_tools=True`) from bounded read-only external Calendar/Gmail digest extraction (Pass 2, gated by `consolidation.include_external_digest`: `is_unattended=True, is_tainted=True, allow_drafts=False` or injected `ExternalDigestProvider` → 100% Tier 3 staged suggestions only), paired with deterministic Signal 2 noise (`>=3` noisy/30d, `0` newer useful) and Signal 4 approval (`>=3` clean interactive admin approvals/14d, `0` denials/timeouts) scans.
  4. **Row-Level State-Matched Chained Undo & Priority-Clamped Context Budgets**: Hash each target row's post-state (plus managed-block hash for `long_term_memory`, full-file hash for `policy_file`) to prevent silent overwrites without false conflicts across independent memories; allocate priority-clamped bootstrap budgets with zero-overhead `state_rev` + `curated_memory_rev` active-DM refresh advanced only after turn success.
  5. **Defense-in-Depth Surface & Taint Isolation**: Isolate `!browse -- <question>` in ephemeral tainted sessions, persist sticky `sessions.is_tainted` across restarts/rollovers/retries, separate `is_private_admin_surface` from `is_mention`, refuse all 16 personal/operator `!` commands on shared surfaces, fail-closed `proactive_channel_id` via `D...` + `conversations.info` (`im:read`) → `conversations.open`, and route unique Block Kit `action_id`s via admin-gated anchored regex handlers with bidirectional App Home ↔ DM sync.
- **Alternatives Considered**:
  - *Dynamic MCP server for memory tools*: Rejected (`agy acp` v1.5.24 ignores `session/new` `mcpServers`).
  - *Second LLM extraction call after every DM turn*: Rejected (doubles interactive latency and token cost).
  - *Single-pass consolidation mixing local notes and external mail/calendar*: Rejected (indirect prompt-injection cross-contamination into Tier 1 writes).
- **Tradeoffs & Risks**: Implicit conversational capture depends on `<ollie_actions>` emission; mitigated by defensive parsing, deterministic `!` commands, and daily Pass 1 consolidation. Two-pass consolidation runs up to 2 short ACP turns once daily and eliminates cross-contamination.
