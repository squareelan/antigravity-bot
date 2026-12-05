# Slack App Setup (Socket Mode + App Home)

Follow these steps once (~60 seconds) to connect Antigravity Bot to your Slack workspace. No public server, webhook URL, or tunnel is required.

## 1. Create the Slack App from the Manifest
1. Open [api.slack.com/apps](https://api.slack.com/apps) and click **Create New App**.
2. Choose **From a manifest**, select your workspace, and click **Next**.
3. Switch to the **YAML** tab, paste the contents of `slack-app-manifest.yaml`, and click **Next** -> **Create**.

## 2. Generate the App-Level Token (`xapp-...`)
1. In the app sidebar, open **Basic Information** -> **App-Level Tokens**.
2. Click **Generate Token and Scopes**, name it `socket-mode`, add the `connections:write` scope, and click **Generate**.
3. Copy the token starting with `xapp-`.

## 3. Install to Your Workspace (`xoxb-...`)
1. Open **Install App** in the sidebar and click **Install to [Your Workspace]**.
2. Approve the permissions and copy the **Bot User OAuth Token** starting with `xoxb-`.

## 4. Store Both Tokens in macOS Keychain
From the repository root (e.g. `~/Development/antigravity-bot`), store both tokens encrypted in macOS Keychain (never in a plaintext `.env` file):

```bash
.venv/bin/agy-bot secrets set slack_bot_token
.venv/bin/agy-bot secrets set slack_app_token
.venv/bin/agy-bot secrets status
```

## 5. Add Your Slack Member ID to `config.yaml`
Antigravity Bot enforces a strict single-user allowlist and ignores every other workspace member.

1. In Slack, click your profile photo -> **Profile** -> **More (`...`)** -> **Copy member ID** (starts with `U`, e.g. `U0123456789`).
2. Add it to `config.yaml`:

```yaml
slack:
  enabled: true
  allowed_user_ids:
    - "U0123456789"
```

## 6. Start the Bot
```bash
.venv/bin/agy-bot run
```

Open **Antigravity Bot** in Slack:
- Use the **Messages** tab to DM the bot directly.
- Open the **Home** tab to view status, control proactive checks, and edit `USER.md`, `MEMORY.md`, and `HEARTBEAT.md` in popup modals.
- Invite `@Antigravity Bot` to any channel and mention it to start an isolated thread session.
