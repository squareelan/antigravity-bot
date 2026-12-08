# Antigravity Bot

Local, single-user, always-on macOS personal Slack assistant powered by your existing Antigravity CLI (`agy acp --sandbox`) and connected Google Workspace plugins. Runs while your Mac is awake with zero cloud infrastructure, zero public URLs or tunnels, and zero separate `GEMINI_API_KEY`.

## Architecture

```
Slack Socket Mode ──┐
Gmail IMAP IDLE   ──┼──▶ EventBus (SQLite dedup + PriorityQueue) ──▶ BotCore ──▶ agy acp --sandbox
Scheduled Jobs    ──┘        │                                         │
                             ▼                                         ├──▶ MemoryStore (Markdown + SQLite FTS5)
                      Slack App Home UI                                └──▶ PermissionGate (Interactive / Unattended)
                      & Approval Cards
```

Key design choices (see [`docs/architecture-decisions.md`](docs/architecture-decisions.md)):

- **Engine**: Single persistent `agy acp --sandbox` subprocess (JSON-RPC 2.0 NDJSON over stdio) multiplexing concurrent sessions with scrubbed environment variables and automatic crash respawn.
- **Adaptive Assistant Memory, Priorities & Learning**:
  - **Short-term working memory** (active focus, `waiting_on`, context; cap 15 with auto-expiry and zero-overhead active-DM live refresh without `!new`).
  - **Ranked priorities (`P0`/`P1`/`P2`)** integrated into active-hours email triage, morning briefings, and heartbeats.
  - **Curated long-term memory** (facts, contacts, projects, non-policy preferences, lessons) stored in SQLite Migration v2 and mirrored into a lossless managed section of `workspace/MEMORY.md` + FTS5 search.
  - **3-Tier Hybrid autonomy with audit & state-matched Undo**: Tier 1 auto-applies clean trusted DM updates (with inline 1-line footer + `!undo`), Tier 2 applies explicit admin commands/buttons immediately, and Tier 3 stages `SOUL.md`/`USER.md`/`HEARTBEAT.md` edits, Signal 4 read-only allowlists, agent-proposed email filters, and any untrusted-input candidate as Slack Approve/Dismiss cards.
  - **Four learning signals**: (1) conversational learning via stripped trailing `<ollie_actions>` directives, (2) proactive alert feedback cards (`Useful` / `Too noisy` / `Mute sender` + 1-click Undo), (3) daily two-pass provenance-isolated consolidation (`18:00` local, `180m` grace, plus manual `!consolidate`), and (4) narrow read-only approval-pattern allowlist suggestions (`sandboxed_confirm` clean admin turns only).
- **Slack + App Home UI**: Outbound-only Slack Socket Mode with live streaming (`chat.update`), Block Kit tool approval cards, proactive alert feedback cards, Tier 3 suggestion cards, file attachments staged in `workspace/.attachments/`, and a Slack **App Home** dashboard showing Active Focus, Top Priorities, Pending Suggestions, Recent Learned Changes (with 1-click Undo), and safe Markdown edit modals.
- **Multi-Gateway Events**: Unified `EventGateway` protocol feeding a durable SQLite-deduplicated priority `EventBus` (`INTERACTIVE > REALTIME > SCHEDULED > MAINTENANCE`):
  - `SlackEventGateway` — DMs, thread replies, channel `@mentions`, interactive buttons/modals, strict shared-channel privacy isolation, fail-closed proactive DM resolver, and macOS sleep/wake watchdog.
  - `ScheduledEventGateway` — Heartbeats (`HEARTBEAT.md`), named cron briefings (`schedules.yaml`), daily two-pass consolidation (`18:00` local), quiet hours, at-most-once misfire guard, and attachment TTL cleanup.
  - `EmailEventGateway` — Gmail IMAP IDLE (`BODY.PEEK[]` so unread flags never change), `UIDVALIDITY` watermark, zero-token pre-LLM filtering (`events.yaml` + live learned mute/VIP overrides), prompt-injection containment, and wake catch-up.
- **Secret Hygiene**: Gateway tokens and Gmail App Password live only in **macOS Keychain** (`service="com.antigravity.bot"`), never in `.env` files, scrubbed from `agy acp` child processes, and dynamically redacted from rotating logs.

## Requirements

- macOS with Homebrew Python 3.12+ (`.venv` already set up in this repo)
- Antigravity CLI installed at `~/.local/bin/agy` and signed in (`agy` plugins like `gmail` and `gcalendar` already connected)
- A Slack workspace where you can install an app (1-click manifest provided)
- Optional: Gmail account with 2-Step Verification + a dedicated **App Password** for real-time IMAP IDLE alerts

## Quick Start

### 1. Initialize workspace files

```bash
cd ~/Projects/antigravity-bot
.venv/bin/agy-bot init
```

This creates `workspace/SOUL.md`, `workspace/USER.md`, `workspace/MEMORY.md`, `workspace/HEARTBEAT.md`, and `data/bot.db` without overwriting existing files.

### 2. Test locally in terminal chat (no Slack required)

```bash
.venv/bin/agy-bot chat
```

Try `!help`, `!status`, `!remember Test note`, `!memory Test`, or normal questions. Exit with `Ctrl-D` or `/quit`.

### 3. Connect Slack (Socket Mode + App Home)

Follow [`docs/slack-setup.md`](docs/slack-setup.md) using [`slack-app-manifest.yaml`](slack-app-manifest.yaml). Then:

1. Add your Slack member ID (e.g. `U0123456789`) to `config.yaml` under `slack.allowed_user_ids`.
2. Store your Slack tokens securely in macOS Keychain (input is masked and never echoed):

```bash
.venv/bin/agy-bot secrets set slack_bot_token
.venv/bin/agy-bot secrets set slack_app_token
.venv/bin/agy-bot secrets status
```

3. Start the bot in foreground to verify Slack DM, App Home, and tool approvals:

```bash
.venv/bin/agy-bot run
```

### 4. Optional: Enable real-time Gmail IMAP IDLE alerts

Gmail IMAP IDLE provides sub-second new-email detection with zero idle LLM tokens while leaving your unread state untouched (`BODY.PEEK[]`).

1. In your Google Account, ensure **2-Step Verification** is enabled, then create a 16-character **App Password** (Google Account → Security → App passwords).
2. Store the App Password in macOS Keychain:

```bash
.venv/bin/agy-bot secrets set gmail_imap_app_password
```

3. Edit `config.yaml`:

```yaml
email:
  enabled: true
  imap_host: imap.gmail.com
  imap_port: 993
  imap_user: "you@gmail.com"
  mailbox: INBOX
  idle_renew_minutes: 15
  max_preview_chars: 2000
```

4. Customize filters and VIP senders in `events.yaml`:
   - `email_filters.skip_bulk_and_lists`: skips newsletters, automated notices, and mailing lists before invoking the LLM.
   - `email_filters.ignore_senders`: sender addresses or substrings to always ignore.
   - `email_filters.vip_senders`: senders allowed through quiet hours (`allow_vip_during_quiet_hours: true`).

On first boot, `EmailEventGateway` records `UIDNEXT - 1` as its watermark so existing inbox mail is never replayed as alerts. When an actionable email arrives, the bot posts a concise Slack summary; replying in that Slack thread continues directly in the same `agy` session so you can ask it to draft a reply or check related files.

## Daily Use: Slack App Home & Commands

Open the **Home** tab of Antigravity Bot in Slack to:
- View live gateway status (`Slack`, `Scheduler`, `Gmail`), Active Focus, Top Priorities, Pending Suggestions (Approve/Dismiss synced with DM cards), Recent Learned Changes (1-click Undo), recent scheduled runs, and recent tool approvals.
- Pause or resume proactive alerts, trigger an immediate heartbeat, or reset your DM session.
- Edit `SOUL.md`, `USER.md`, `MEMORY.md`, and `HEARTBEAT.md` directly in Slack modals (files over 3,000 characters automatically switch to safe append mode to prevent truncation; saving immediately refreshes open DM sessions on the next turn).

Quick `!` commands available in your private 1:1 admin DM or local `chat` (personal/operator commands are refused on shared Slack channels and restricted to admin users):

| Command | Action |
| :--- | :--- |
| `!help` | List available commands |
| `!status` | Engine, proactive state, active session, priorities/focus/suggestions counts, and last run |
| `!new` | Start a fresh session and clear session-scoped tool approvals |
| `!cancel` | Cancel an in-flight turn in the current DM or thread |
| `!priorities [add <P0\|P1\|P2> <title> \| done <id\|text> \| rm <id> \| set <id> <rank>]` | View or manage ranked priorities |
| `!focus [add <focus\|waiting_on\|context> <text> \| done <id\|text> \| clear]` | View or manage short-term working memory |
| `!memory <query>` | Search indexed workspace Markdown (including managed long-term memories) via SQLite FTS5 |
| `!remember <note>` | Append a timestamped note to `workspace/memory/YYYY-MM-DD.md` |
| `!changes [limit]` / `!undo [change_id]` | View recent learned changes or safely revert by state-matched Undo |
| `!suggestions [approve <id> \| dismiss <id>]` | Review, approve, or dismiss staged Tier 3 suggestions |
| `!mute <email\|@domain>` / `!unmute <email\|@domain>` | Manage live learned email mute filters (blocks bare consumer domains like `@gmail.com`) |
| `!vip [add <email\|@domain> \| rm <email\|@domain>]` | View or manage live learned email VIP senders |
| `!allowlist [revoke <id>]` | View or revoke approved Signal 4 read-only tool allowlist rules |
| `!consolidate` | Run an immediate two-pass adaptive memory consolidation |
| `!jobs` | Show configured heartbeat, consolidation, and cron jobs plus recent runs |
| `!heartbeat` | Trigger an immediate heartbeat check |
| `!gateways` | Show live connection state of registered gateways |
| `!sites` | Show configured local browser sites and Keychain credential status |
| `!browse <site_id> [path] [-- <question>]` | Visit a site using its persistent local browser profile (questions run in isolated tainted sessions) |
| `!pause` / `!resume` | Pause or resume proactive scheduled checks |

## CLI Reference

```bash
.venv/bin/agy-bot init                                   # Scaffold configs, workspace Markdown & DB
.venv/bin/agy-bot secrets status                         # Show SET / MISSING status (never prints values)
.venv/bin/agy-bot secrets set <key>                      # Store token in macOS Keychain (masked)
.venv/bin/agy-bot secrets delete <key>                   # Delete token from macOS Keychain
.venv/bin/agy-bot chat                                   # Local dev terminal REPL
.venv/bin/agy-bot heartbeat --now                        # Run one unattended heartbeat check immediately
.venv/bin/agy-bot run                                    # Run the bot daemon in the foreground
.venv/bin/agy-bot service install                        # Write & bootstrap macOS LaunchAgent
.venv/bin/agy-bot service status                         # Check LaunchAgent install & PID
.venv/bin/agy-bot service logs [-n 50] [-f] [--stderr]   # Inspect rotating bot.log or launchd stderr
.venv/bin/agy-bot service uninstall                      # Boot out & remove LaunchAgent plist
.venv/bin/agy-bot sites add [site_id]                    # Interactive wizard: add site + Keychain password in 1 step
.venv/bin/agy-bot sites list                             # List configured browser sites & Keychain status
.venv/bin/agy-bot sites set-creds <site_id>              # Update site username/password in macOS Keychain
.venv/bin/agy-bot sites remove <site_id> [--purge-profile] # Remove site from config.yaml + Keychain
.venv/bin/agy-bot sites login <site_id> [--headed]       # Sign in (Keychain or visible Chromium for SSO)
.venv/bin/agy-bot sites status <site_id>                 # Check whether persistent profile is signed in
.venv/bin/agy-bot sites visit <site_id> [--path /...]    # Fetch readable text from a signed-in site
.venv/bin/agy-bot browser-mcp                            # Optional stdio MCP server for agy
```

### Local Persistent Browser + Keychain Broker (`sites`)

Run one command to add a site and save its password into macOS Keychain (no manual YAML editing):

```bash
.venv/bin/agy-bot sites add
```

You can also click **Add browser site** in Slack App Home (passwords are never typed into Slack; for password sites it gives you the one-line `sites set-creds` command for Terminal).

- **Plain password sites (`auth_mode: password`)**: The broker keeps a persistent Chromium profile under `data/browser-profiles/<site_id>`, reuses cookies across restarts, and performs origin-locked auto-login inside Python so passwords never enter `agy acp`, LLM prompts, or logs.
- **Google SSO / CAPTCHA / MFA sites (`auth_mode: manual_sso` or runtime gate detection)**: The bot never attempts to bypass CAPTCHAs, Turnstile, MFA, or Google sign-in checks. Run `.venv/bin/agy-bot sites login <site_id> --headed` once (or click **Open browser to sign in** on the Slack handoff card when a session expires), finish signing in in the visible Chromium window, and click **I've signed in — continue** to resume with saved session cookies.

Valid `<key>` names for `secrets`: `slack_bot_token`, `slack_app_token`, `gmail_imap_app_password`.

## Background Daemon (`launchd`) & macOS Permissions

Once foreground `agy-bot run` works cleanly:

```bash
.venv/bin/agy-bot service install
.venv/bin/agy-bot service status
.venv/bin/agy-bot service logs -f
```

This writes `~/Library/LaunchAgents/com.antigravity.bot.plist` (`RunAtLoad=true`, `KeepAlive=true`, `ThrottleInterval=10`, explicit `PATH` including `~/.local/bin` and `/opt/homebrew/bin`, zero secrets in plist env) and loads it via `launchctl bootstrap gui/<uid>`.

### macOS First-Run Troubleshooting

- **Keychain access prompt**: The first time the `launchd` daemon reads tokens from macOS Keychain, macOS may prompt for access. Click **Always Allow** so restarts stay unattended.
- **macOS TCC (`~/Documents` folder protection)**: Keep the repository outside `~/Documents` (such as `~/Projects/antigravity-bot`) to avoid macOS TCC `Operation not permitted` (`EPERM`) prompts under `launchd`. If you ever run it under `~/Documents`, approve macOS Privacy & Security → Files and Folders access or relocate the directory and re-run `agy-bot service install`.
- **Single-instance lock**: `data/bot.lock` (`fcntl.flock`) prevents running both a manual foreground `agy-bot run` and the `launchd` daemon at the same time. Run `agy-bot service uninstall` (or `launchctl bootout`) before starting a manual foreground session.
- **Sleep/wake behavior**: When your Mac sleeps, `SlackEventGateway` and `EmailEventGateway` detect wall-clock vs monotonic drift on wake, reconnect cleanly, and catch up missed emails without alert floods; `ScheduledEventGateway` skips stale heartbeats past `misfire_grace_minutes` and guarantees at-most-once cron runs via SQLite `UNIQUE(job_id, scheduled_for)`.

## Configuration Files

- `config.yaml` — `agy` binary & sandbox settings, permission allowlists/denylists, Slack allowlist & streaming settings, Gmail IMAP settings, memory budgets.
- `schedules.yaml` — `quiet_hours`, `heartbeat` interval & grace window, `maintenance` interval, `consolidation` daily two-pass schedule (`18:00`, `180m` grace), and named `jobs` (cron expressions evaluated in local timezone).
- `events.yaml` — Pre-LLM `email_filters` (`skip_bulk_and_lists`, `skip_self_sent`, `ignore_senders`, `vip_senders`) and `routes` prompt templates.

## Running Tests & Lint

```bash
.venv/bin/ruff check agy_bot tests scripts
.venv/bin/pytest -v -m "not integration"                  # Fast offline unit + mocked pipeline suite
.venv/bin/pytest -v -m integration tests/integration/test_acp_live.py  # Live agy acp Gate 1 suite
```
