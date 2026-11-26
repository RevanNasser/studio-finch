# Hermes YouTube Agent

Small, self-hosted, read-only bridge for YouTube Analytics and AdSense. It is designed to run on Coolify and later be connected to Hermes as an MCP/HTTP tool service.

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

