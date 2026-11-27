import json, os, secrets, sqlite3
from contextlib import closing
from html import escape
from urllib.parse import parse_qs
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from cryptography.fernet import Fernet
from fastmcp import FastMCP
from fastmcp.server.auth import AccessToken, TokenVerifier
from google_auth_oauthlib.flow import Flow
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

SCOPES = [
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
    "https://www.googleapis.com/auth/adsense.readonly",
]
DB = os.getenv("TOKEN_DB_PATH", "/data/tokens.db")
BASE = os.environ["PUBLIC_BASE_URL"].rstrip("/")
FERNET = Fernet(os.environ["TOKEN_ENCRYPTION_KEY"].encode())
ADMIN = os.environ["APP_ADMIN_TOKEN"]
MCP_TOKEN = os.getenv("MCP_TOKEN")
# Kept temporarily so existing deployments using the first Hermes workaround
# remain online while they migrate to MCP_TOKEN.
LEGACY_MCP_QUERY_TOKEN = os.getenv("MCP_QUERY_TOKEN")
CLIENT = {"web": {"client_id": os.environ["GOOGLE_CLIENT_ID"], "client_secret": os.environ["GOOGLE_CLIENT_SECRET"], "auth_uri": "https://accounts.google.com/o/oauth2/auth", "token_uri": "https://oauth2.googleapis.com/token", "redirect_uris": [f"{BASE}/oauth/google/callback"]}}


def valid_mcp_token(token: str) -> bool:
    """Return whether a token is allowed to use the read-only MCP service."""
    configured_tokens = (MCP_TOKEN, LEGACY_MCP_QUERY_TOKEN)
    return any(
        configured is not None and secrets.compare_digest(token, configured)
        for configured in configured_tokens
    )


class AppTokenVerifier(TokenVerifier):
    """Authenticate MCP clients with a private read-only access token."""

    async def verify_token(self, token: str) -> AccessToken | None:
        if not valid_mcp_token(token):
            return None
        return AccessToken(
            token=token,
            client_id="studio-finch",
            scopes=["youtube.read"],
            subject="mcp-client",
        )


class ApiKeyCompatibilityMiddleware:
    """Accept API-key headers from MCP clients that do not send Bearer auth."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = dict(scope["headers"])
            authorization = headers.get(b"authorization")
            api_key = headers.get(b"x-api-key") or headers.get(b"api-key")
            query_token = parse_qs(scope.get("query_string", b"").decode()).get("access_token", [None])[0]
            credential = api_key or (query_token.encode() if query_token else None)
            if credential and not authorization:
                scope = {
                    **scope,
                    "headers": [*scope["headers"], (b"authorization", b"Bearer " + credential)],
                }
        await self.app(scope, receive, send)


mcp = FastMCP(
    "Studio Finch",
    instructions=(
        "Studio Finch provides read-only YouTube channel, analytics, and AdSense information. "
        "Never claim to publish, delete, reply, change monetization, or make payments."
    ),
    auth=AppTokenVerifier(required_scopes=["youtube.read"]),
    stateless_http=True,
    json_response=True,
)
mcp_http_app = mcp.http_app(path="/", transport="streamable-http")
app = FastAPI(
    title="Studio Finch",
    docs_url=None,
    redoc_url=None,
    lifespan=mcp_http_app.lifespan,
)

def init_db():
    with closing(sqlite3.connect(DB)) as c:
        c.execute("CREATE TABLE IF NOT EXISTS token (id INTEGER PRIMARY KEY CHECK(id=1), value BLOB NOT NULL)")
        c.execute("CREATE TABLE IF NOT EXISTS oauth_state (id INTEGER PRIMARY KEY CHECK(id=1), value TEXT NOT NULL)")
        c.commit()

def flow():
    return Flow.from_client_config(CLIENT, scopes=SCOPES, redirect_uri=f"{BASE}/oauth/google/callback")

def save(creds):
    payload = creds.to_json().encode()
    with closing(sqlite3.connect(DB)) as c:
        c.execute("INSERT OR REPLACE INTO token(id,value) VALUES(1,?)", (FERNET.encrypt(payload),)); c.commit()


def save_oauth_state(state: str):
    with closing(sqlite3.connect(DB)) as c:
        c.execute("INSERT OR REPLACE INTO oauth_state(id,value) VALUES(1,?)", (state,)); c.commit()


def consume_oauth_state(state: str | None):
    with closing(sqlite3.connect(DB)) as c:
        row = c.execute("SELECT value FROM oauth_state WHERE id=1").fetchone()
        c.execute("DELETE FROM oauth_state WHERE id=1")
        c.commit()
    if not state or not row or not secrets.compare_digest(state, row[0]):
        raise HTTPException(400, "Invalid OAuth state")

def creds():
    with closing(sqlite3.connect(DB)) as c:
        row = c.execute("SELECT value FROM token WHERE id=1").fetchone()
    if not row: raise HTTPException(401, "Connect Google first at /auth/google")
    return Credentials.from_authorized_user_info(json.loads(FERNET.decrypt(row[0])))


def google_is_connected() -> bool:
    with closing(sqlite3.connect(DB)) as c:
        return c.execute("SELECT 1 FROM token WHERE id=1").fetchone() is not None

def require(request: Request):
    if request.headers.get("authorization") != f"Bearer {ADMIN}": raise HTTPException(401, "Unauthorized")

@app.on_event("startup")
def startup(): init_db()

@app.get("/healthz")
def health(): return {"ok": True, "mode": "read-only"}


@app.get("/setup", response_class=HTMLResponse)
def setup() -> HTMLResponse:
    """Show a public, secret-free checklist for a first-time installation."""
    init_db()
    checks = [
        ("Public URL", bool(BASE), "Set PUBLIC_BASE_URL to this deployment's HTTPS address."),
        ("Google OAuth credentials", bool(os.environ.get("GOOGLE_CLIENT_ID") and os.environ.get("GOOGLE_CLIENT_SECRET")), "Create a Google OAuth web client and add the callback URL below."),
        ("Google account", google_is_connected(), "Connect the channel owner account after deployment."),
        ("Dedicated MCP token", bool(MCP_TOKEN or LEGACY_MCP_QUERY_TOKEN), "Set MCP_TOKEN before connecting Hermes, Codex, or another MCP client."),
    ]
    items = "".join(
        f'<li class="{"ready" if ready else "todo"}"><strong>{escape(label)}</strong><span>{"Ready" if ready else escape(next_step)}</span></li>'
        for label, ready, next_step in checks
    )
    callback_url = escape(f"{BASE}/oauth/google/callback")
    connect_link = escape(f"{BASE}/auth/google")
    return HTMLResponse(f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Studio Finch setup</title><style>
body{{margin:0;background:#07162f;color:#eef6ff;font:16px system-ui,sans-serif}}main{{max-width:760px;margin:48px auto;padding:0 24px}}h1{{font-size:42px;margin-bottom:8px}}p{{color:#cbd5e1;line-height:1.6}}ul{{padding:0;list-style:none}}li{{background:#101e45;border:1px solid #294276;border-radius:14px;margin:12px 0;padding:18px;display:flex;justify-content:space-between;gap:24px}}li span{{color:#cbd5e1;text-align:right}}.ready strong{{color:#86efac}}.todo strong{{color:#fbbf24}}code{{display:block;background:#111c3e;padding:13px;border-radius:9px;color:#bfdbfe;overflow-wrap:anywhere}}a{{display:inline-block;background:#2563eb;color:white;text-decoration:none;border-radius:9px;padding:12px 16px;font-weight:700}}</style></head>
<body><main><p>STUDIO FINCH · FIRST-RUN CHECKLIST</p><h1>Get your creator assistant ready</h1>
<p>This page never displays secrets. It only shows whether the service is configured and whether a Google account is connected.</p>
<ul>{items}</ul><h2>Your Google OAuth callback URL</h2><code>{callback_url}</code>
<p>After your OAuth client is configured, connect the Google account that owns the channel.</p><a href="{connect_link}">Connect Google account</a>
<h2>Connect your MCP client</h2><p>Add <code>{escape(f"{BASE}/mcp")}</code> to your client and authenticate with <code>MCP_TOKEN</code>.</p></main></body></html>""")

@app.get("/auth/google")
def auth_google():
    f = flow(); url, state = f.authorization_url(access_type="offline", include_granted_scopes="true", prompt="consent")
    save_oauth_state(state)
    return RedirectResponse(url)

@app.get("/oauth/google/callback")
def callback(code: str, state: str | None = None):
    consume_oauth_state(state)
    f = flow(); f.fetch_token(code=code); save(f.credentials)
    return {"connected": True, "message": "Google connected with read-only scopes."}

@app.get("/api/youtube/summary")
def youtube_summary(request: Request):
    require(request); service = build("youtube", "v3", credentials=creds(), cache_discovery=False)
    return service.channels().list(part="snippet,statistics", mine=True).execute()

@app.get("/api/adsense/accounts")
def adsense_accounts(request: Request):
    require(request); service = build("adsense", "v2", credentials=creds(), cache_discovery=False)
    return service.accounts().list().execute()


@mcp.tool()
def get_channel_summary() -> dict:
    """Get the authenticated YouTube channel's name and lifetime statistics."""
    service = build("youtube", "v3", credentials=creds(), cache_discovery=False)
    return service.channels().list(part="snippet,statistics", mine=True).execute()


@mcp.tool()
def get_channel_analytics(start_date: str, end_date: str) -> dict:
    """Get views, watch time, average view duration, and new subscribers for a date range (YYYY-MM-DD)."""
    service = build("youtubeAnalytics", "v2", credentials=creds(), cache_discovery=False)
    return service.reports().query(
        ids="channel==MINE",
        startDate=start_date,
        endDate=end_date,
        metrics="views,estimatedMinutesWatched,averageViewDuration,subscribersGained",
    ).execute()


@mcp.tool()
def get_adsense_accounts() -> dict:
    """List the Google AdSense accounts accessible to the connected Google account."""
    service = build("adsense", "v2", credentials=creds(), cache_discovery=False)
    return service.accounts().list().execute()


app.mount("/mcp", ApiKeyCompatibilityMiddleware(mcp_http_app))
