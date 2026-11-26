# Hermes YouTube Agent

Small, self-hosted, read-only bridge for YouTube Analytics and AdSense. It runs on Coolify and exposes a protected MCP/HTTP service for Hermes.

## Safety defaults

- Only read-only Google scopes are requested.
- OAuth tokens are encrypted at rest with `TOKEN_ENCRYPTION_KEY`.
- No publishing, comment replies, deletion, monetization, or payment actions are implemented.

## Required environment variables

`GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `PUBLIC_BASE_URL`, `TOKEN_ENCRYPTION_KEY`, `APP_ADMIN_TOKEN`

Set `PUBLIC_BASE_URL` to `https://youtube-agent.apps.rifan.xyz` after Coolify assigns the domain. Generate the encryption key with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.

## Routes

- `GET /healthz`
- `GET /auth/google` — starts the Google consent flow
- `GET /oauth/google/callback` — OAuth callback (register this exact URL in Google Cloud)
- `GET /api/youtube/summary` — protected by `Authorization: Bearer <APP_ADMIN_TOKEN>`
- `GET /api/adsense/accounts` — protected by the same token
- `POST /mcp` — Streamable HTTP MCP endpoint; authenticate using the same bearer token and the `youtube.read` scope.

## Hermes setup

Add a server with transport **HTTP/SSE**, URL `https://<your-domain>/mcp`, and bearer-token authentication using the value of `APP_ADMIN_TOKEN`. The MCP tools are read-only:

- `get_channel_summary`
- `get_channel_analytics`
- `get_adsense_accounts`

