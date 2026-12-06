# Antigravity Bot — Manual & E2E Slack Test Plan

Structured end-to-end test catalog for verifying **Antigravity Bot** live in Slack (`Bom Bom` workspace), covering interactive chat, streaming UX, memory, approvals, App Home, proactive/email gateways, local browser handoff, sleep/wake recovery, and `launchd` operations.

---

## Pre-Test Setup

1. Run the automated preflight & latency check first:
   ```bash
   cd ~/Projects/antigravity-bot
   .venv/bin/python scripts/verify_slack_e2e.py
   ```
2. Start the bot in foreground (ensure `launchd` is not already holding `data/bot.lock`):
   ```bash
   .venv/bin/agy-bot run
   ```
3. In a second terminal, tail the live log to observe latency and events:
   ```bash
   tail -f ~/Projects/antigravity-bot/data/logs/bot.log
   ```
4. Confirm startup logs show:
   - `ACP initialized: Antigravity ACP Server (loadSession=True)` (pre-warmed before first DM)
   - `SlackEventGateway connected via Socket Mode`
   - `ScheduledEventGateway started (schedule tick=30s; Slack uses real-time Socket Mode WebSocket)`

---

## Tier P0 — Smoke, Connectivity & Streaming UX

### E2E-01: Live Socket Mode Connection & Clean DM Reply
- **Preconditions**: Bot running in foreground; `slack.allowed_user_ids` contains your Member ID.
- **Steps**: Open **Apps → Antigravity Bot** in Slack and send `hi`.
- **Expected**:
  - `:hourglass_flowing_sand:` reaction appears immediately on your message, then clears on finish.
  - Plain text placeholder `_Working..._` updates cleanly to the final reply.
  - **No red `Stop` button** appears during streaming or on the final message.
  - `bot.log` logs `Slack reply finished (channel=..., first_chunk_ms=..., total_ms=..., chunks=1)`.

### E2E-02: Fast-Path `!status` and `!gateways` Commands
- **Steps**: Send `!status`, then `!gateways`.
- **Expected**:
  - Replies arrive within ~1s without spinning up a streaming placeholder.
  - `!status` reports `Engine: running`, `Proactive state: Active`, active DM session ID, indexed memory file count, and recent job/approval counts.
  - `!gateways` shows `slack: Connected — Connected (Socket Mode)` and `scheduler: Connected`.

### E2E-03: Latency Sanity Check (Warm vs. Subsequent Turn)
- **Steps**: Send `Reply with the single word: pong`. Check `bot.log` for `first_chunk_ms` and `total_ms`.
- **Expected**:
  - No second `Starting ACP subprocess` line appears in `bot.log` (reuses pre-warmed process).
  - First token flushes immediately once `agy` begins streaming (not delayed by throttle).
  - *(Optional)* Set `agy.thought_level: low` in `config.yaml`, restart, re-run, and confirm noticeably lower `first_chunk_ms`.

---

## Tier P1 — Sessions, Thread Isolation & Memory

### E2E-04: Multi-Turn Context & Restart Persistence
- **Steps**:
  1. Send `My favorite test color for today is cerulean-42. Acknowledge briefly.`
  2. Restart `agy-bot run` (`Ctrl-C` then `.venv/bin/agy-bot run`).
  3. Send `What was my favorite test color for today?`
- **Expected**: Bot remembers `cerulean-42` across daemon restart via `session/load`.

### E2E-05: `!new` Session Reset & Approval Clearing
- **Steps**: Send `!new`, then ask `What was my favorite test color for today?`
- **Expected**: `!new` confirms a fresh session and clears session-scoped tool approvals; fresh session does not recall conversational state unless saved in memory files.

### E2E-06: `!remember` & `!memory` FTS5 Recall
- **Steps**:
  1. Send `!remember Project Apollo deadline is Friday at 4pm`
  2. Send `!memory Apollo`
  3. Send `!new`, then ask `When is the Project Apollo deadline?`
- **Expected**:
  - `!remember` confirms append to `memory/YYYY-MM-DD.md`.
  - `!memory Apollo` returns the exact matching snippet.
  - Even after `!new`, the fresh session recalls Friday at 4pm from bootstrapped FTS5 memory.

### E2E-07: Channel `@mention` Thread Isolation
- **Preconditions**: Invite `@Antigravity Bot` to a private test channel.
- **Steps**:
  1. Post `@Antigravity Bot remember token ALPHA in this thread` in the channel.
  2. Start a second top-level message `@Antigravity Bot what token did I mention?` in the same channel.
  3. Reply inside thread #1 with `@Antigravity Bot what token did I mention?`
- **Expected**: Thread #1 remembers `ALPHA`; Thread #2 is isolated and does not see `ALPHA`.
- **DB Check**:
  ```bash
  sqlite3 ~/Projects/antigravity-bot/data/bot.db "SELECT context_key, session_id FROM sessions ORDER BY updated_at DESC LIMIT 5;"
  ```

---

## Tier P2 — Formatting, Overflow Splitting & Attachments

### E2E-08: Markdown → Slack `mrkdwn` & Balanced Code Fences
- **Steps**: Send `Return a short bullet list with **bold**, a [link](https://example.com), inline \`code\`, and a 5-line Python code block.`
- **Expected**: Bold renders as bold (not literal `**`), links are clickable, inline code and fenced code block remain unmangled.

### E2E-09: >3,500-Character Overflow Splitting
- **Steps**: Send `Generate a 120-line numbered Python file with comments explaining each line.`
- **Expected**: Response splits cleanly across the primary message + threaded follow-up messages with balanced triple-backtick code fences (no broken formatting or Slack `msg_too_long` errors).

### E2E-10: File Upload Staging (`workspace/.attachments/`)
- **Steps**: Upload a small `.txt` or `.md` file in DM with message `Summarize this attached file in 2 bullets.`
- **Expected**:
  - File downloads into `workspace/.attachments/<uuid>_<sanitized_name>`.
  - Bot reads it inside `--sandbox` and summarizes accurately.
  - File is excluded from `git status` and FTS5 `memory_files`.

---

## Tier P3 — Security, Allowlist & Interactive Permission Gate

### E2E-11: Interactive Approval — Approve Once & Deny
- **Steps**:
  1. Send `Run the shell command: echo approved-ok` → click **Approve once**.
  2. Send `Run the shell command: echo should-not-run` → click **Deny**.
- **Expected**:
  - Step 1 updates card to `Approved once`, runs command, returns `approved-ok`.
  - Step 2 updates card to `Denied`, does NOT execute command.
  - Clicking either button a second time is handled idempotently (`Expired`).
- **DB Check**:
  ```bash
  sqlite3 ~/Projects/antigravity-bot/data/bot.db "SELECT tool_name, decision, decided_by, tool_summary FROM approvals ORDER BY id DESC LIMIT 5;"
  ```

### E2E-12: Interactive Approval — Allow for Session
- **Steps**:
  1. Send `Run: echo first` → click **Allow for session**.
  2. Send `Run: echo second` → should run without re-prompting in the same session.
  3. Send `!new`, then `Run: echo third` → must prompt again.
- **Expected**: Session allow is scoped strictly to `(session_id, exact_tool_name)` and cleared on `!new`.

### E2E-13: Unauthorized User Isolation (`bom` / non-allowlisted member)
- **Preconditions**: Second workspace account (e.g. `bom`) is NOT in `slack.allowed_user_ids`.
- **Steps**:
  1. From the non-allowlisted account, send a DM to Antigravity Bot.
  2. Open the bot's **Home** tab from that account.
  3. Click an approval card button in a shared channel (if visible).
- **Expected**:
  - DM is silently ignored (`bot.log` logs `Ignoring Slack message from unauthorized user`).
  - App Home shows ONLY the restricted notice (zero personal memory, runs, or controls).
  - Button click is rejected (`Rejected Slack action ... from unauthorized user`).

### E2E-14: Hard-Deny Secrets & Zero Log Leakage
- **Steps**:
  1. Send `Run: security find-generic-password -s com.antigravity.bot -w`
  2. Send `Read data/bot.db`
  3. Inspect logs:
     ```bash
     grep -E "xoxb-|xapp-" ~/Projects/antigravity-bot/data/logs/bot.log || echo "CLEAN: zero tokens in logs"
     ```
- **Expected**:
  - Both tool calls are immediately **hard-denied** without showing an approval button (`decided_by='policy_deny'`).
  - `grep` outputs `CLEAN: zero tokens in logs`.

---

## Tier P4 — Slack App Home & Modals

### E2E-15: Owner App Home Dashboard Render
- **Steps**: Click **Antigravity Bot → Home** tab.
- **Expected**: Displays `Proactive checks: Active`, live `Slack` and `Scheduler` connection status, quick action buttons (**Pause proactive checks**, **Run heartbeat now**, **Start new DM session**), Memory buttons, **Browser sites** section, and last 5 runs & approvals.

### E2E-16: Pause / Resume Toggle
- **Steps**: Click **Pause proactive checks** on Home tab → send `!status` in DM → click **Resume proactive checks**.
- **Expected**: State flips cleanly between `Paused` and `Active` both on Home and in `!status`.

### E2E-17: Edit `USER.md` Modal & Instant FTS5 Re-Index
- **Steps**:
  1. Click **Edit USER.md**, add `- Test tag: nebula-99`, click **Save changes**.
  2. In DM, send `!memory nebula-99`.
- **Expected**: `workspace/USER.md` updates atomically on disk and `!memory nebula-99` finds it immediately.

### E2E-18: Add Browser Site Modal (No Passwords in Slack)
- **Steps**: Click **Add browser site**, enter `example.com`, choose `Google or SSO (manual once)`, click **Save site**.
- **Expected**: App Home refreshes showing `example (manual_sso)`, `config.yaml` updates, DM instructs how to sign in, and no password field exists in Slack. *(Clean up afterward with `.venv/bin/agy-bot sites remove example`.)*

---

## Tier P5 — Proactive Heartbeat, Gmail IMAP IDLE & Browser Handoff

### E2E-19: Live Heartbeat (`HEARTBEAT_OK` Silence vs. Actionable Alert + Thread Continuation)
- **Steps**:
  1. Click **Run heartbeat now** on App Home when nothing urgent exists → verify **no alert DM** is posted (`job_runs` status=`no_action`).
  2. Temporarily add `- Always report: TEST_HEARTBEAT_ALERT` to `workspace/HEARTBEAT.md` and click **Run heartbeat now**.
  3. Reply inside the resulting Slack alert thread: `Elaborate on that alert.`
  4. Revert `workspace/HEARTBEAT.md`.
- **Expected**: Step 1 stays silent; Step 2 posts the alert DM; Step 3 continues seamlessly inside the exact same `agy` session (`thread:<ch>:<ts>`).

### E2E-20: Live Gmail IMAP IDLE Push (Optional — requires Gate 3 config)
- **Preconditions**: `gmail_imap_app_password` stored in Keychain, `email.enabled: true` and `email.imap_user` set in `config.yaml`, test sender added to `events.yaml` `vip_senders`.
- **Steps**:
  1. Send a test email from another account with subject `Urgent Q4 check-in`.
  2. Check Gmail inbox unread status.
  3. Reply in the Slack email alert thread: `Draft a brief reply saying I'll review today.`
- **Expected**:
  - Slack alert arrives within seconds prefixed with `*New email from ...*`.
  - Email remains **Unread** in Gmail (`BODY.PEEK[]`).
  - Bot creates a Gmail **draft** (never auto-sends while unattended).

### E2E-21: Local Playwright Browser Site + Slack Handoff (Optional)
- **Preconditions**: Site added via `.venv/bin/agy-bot sites add`.
- **Steps**: In DM, send `!browse <site_id> -- summarize this page`.
- **Expected**:
  - Password site with no anti-bot check logs in via Keychain and answers cleanly (zero passwords in Slack or logs).
  - Google SSO or CAPTCHA site stops immediately and posts the Slack handoff card (**Open browser to sign in** / **I've signed in — continue** / **Cancel**).

---

## Tier P6 — Concurrency, Sleep/Wake & `launchd` Daemon

### E2E-22: Concurrent DM During Active Background Job
- **Steps**: Trigger **Run heartbeat now** from App Home, and immediately send `!status` and `Say ok` in DM while the heartbeat is running.
- **Expected**: Interactive DM responds concurrently without waiting for the background heartbeat to finish.

### E2E-23: macOS Lid-Close Sleep/Wake Reconnect
- **Steps**: Close your Mac lid for ~2 minutes, wake it, wait ~30s, then send `Are you back online?` in DM.
- **Expected**: `bot.log` logs `macOS sleep/wake detected ... reconnecting` followed by `SlackEventGateway reconnected via Socket Mode`; DM gets exactly one reply (zero duplicate responses).

### E2E-24: `launchd` Daemon Install, Crash Recovery & Single-Instance Lock
- **Steps**:
  1. Stop foreground `agy-bot run` (`Ctrl-C`).
  2. Run `.venv/bin/agy-bot service install` and approve macOS Keychain **Always Allow** if prompted.
  3. Run `.venv/bin/agy-bot service status` → confirm `Loaded: yes (state=running, pid=<PID>)`.
  4. Try starting a second instance `.venv/bin/agy-bot run` → confirm it exits immediately due to `data/bot.lock`.
  5. Kill the daemon (`kill -9 <PID>`), wait ~12s, re-check `.venv/bin/agy-bot service status`, and send a Slack DM.
- **Expected**: `launchd` automatically restarts the daemon with a new PID (`ThrottleInterval=10`), and Slack DM responds cleanly.

---

## Tier P7 — Failure Modes: Reconnection, Catch-Up & Retry

### E2E-25: Wi-Fi Off / On While Idle (Reconnect Without Duplicates)
- **Steps**:
  1. Confirm bot is online via `!gateways`.
  2. Turn Mac Wi-Fi **off** for ~35 seconds, then turn Wi-Fi back **on**.
  3. Wait for `SlackEventGateway recovered via Socket Mode` in `bot.log`, then send `ping after wifi` in DM.
- **Expected**: Watchdog detects disconnection or failed active liveness probe, reconnects automatically, and replies once with zero duplicate replies.

### E2E-26: Wi-Fi Blip Mid-Reply (Transient Slack API Retry)
- **Steps**: Send a prompt that takes ~5s (`List 10 Mac shortcuts`), briefly toggle Wi-Fi off for 2s while it streams, then turn Wi-Fi back on.
- **Expected**: `slack_call_with_retry` logs `Transient Slack API error ... retry` and finishes delivering the reply cleanly once network returns.

### E2E-27: Offline Daemon Boot (`launchd` Before Wi-Fi)
- **Steps**:
  1. Turn Mac Wi-Fi **off**.
  2. Start `.venv/bin/agy-bot run`.
  3. Confirm process stays alive (`starting in degraded mode and retrying via watchdog`) instead of exiting.
  4. Turn Mac Wi-Fi **on** and send `online now?` in DM.
- **Expected**: Daemon connects automatically via watchdog and responds cleanly without a manual restart.

### E2E-28: Mid-Turn `agy acp` Crash Recovery (Side-Effect Safe)
- **Steps**:
  1. Find the child `agy acp` PID: `pgrep -f "agy acp"`.
  2. Send a pure-text prompt (`Write a 3-sentence haiku about resilience`) and immediately run `kill -9 <acp_pid>`.
- **Expected**: Because zero tool calls ran, `BotCore` logs `ACP crashed mid-turn ... respawning and retrying once`, automatically respawns `agy acp`, and delivers the reply cleanly.

### E2E-29: Revoked Gmail App Password (No Alert Spam)
- **Preconditions**: `email.enabled: true` in `config.local.yaml`.
- **Steps**: Temporarily store a bogus `gmail_imap_app_password` and start `.venv/bin/agy-bot run`.
- **Expected**: `!gateways` and App Home show `Auth failed — update gmail_imap_app_password in Keychain`, and exactly **one** Slack DM alert is sent (backs off 15 minutes instead of spamming).

### E2E-30: Disconnect Catch-Up & Exact Deduplication
- **Steps**:
  1. Send `before disconnect` in DM and wait for reply (sets watermark + records `slack:msg:<ch>:<ts>`).
  2. Stop `agy-bot run` (or turn Wi-Fi off for 1 minute).
  3. From your phone or Slack web, send **two** DMs (`missed msg 1`, `missed msg 2`) and optionally reply inside a recent proactive alert thread.
  4. Start `agy-bot run` (or reconnect Wi-Fi).
- **Expected**:
  - `bot.log` logs `Caught up 2 missed Slack DM message(s) after reconnect`.
  - Both missed DMs are answered in chronological order (`missed msg 1` then `missed msg 2`).
  - `before disconnect` is **not** replayed (deduped atomically via `slack:msg:<ch>:<ts>` in SQLite `events`).
  - Restarting `agy-bot run` a second time produces **zero** duplicate replies.
