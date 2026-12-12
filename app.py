import json, os, secrets, sqlite3
from contextlib import closing
from html import escape
from urllib.parse import parse_qs
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from cryptography.fernet import Fernet
from fastmcp import FastMCP
from fastmcp.server.auth import AccessToken, TokenVerifier
from google_auth_oauthlib.flow import Flow
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request as GoogleRequest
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
app.mount("/assets", StaticFiles(directory="assets"), name="assets")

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


def google_connection_status() -> tuple[str, str]:
    """Return a secret-free health state for the stored Google connection."""
    if not google_is_connected():
        return "missing", "Connect the Google account that owns the channel."
    try:
        connection = creds()
    except Exception:
        return "error", "The saved Google connection cannot be read. Reconnect the account."
    if connection.expired:
        try:
            connection.refresh(GoogleRequest())
            save(connection)
        except RefreshError:
            return "error", "Google access has expired or was revoked. Reconnect the account."
        except Exception:
            return "error", "Google access could not be verified. Reconnect the account."
    return "ready", "Ready"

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
    account_state, account_hint = google_connection_status()
    oauth_ready = bool(os.environ.get("GOOGLE_CLIENT_ID") and os.environ.get("GOOGLE_CLIENT_SECRET"))
    checks = [
        ("Public URL", "ready" if BASE.startswith("https://") else "missing", "Ready" if BASE.startswith("https://") else "Set PUBLIC_BASE_URL to this deployment's HTTPS address."),
        ("Google OAuth", "ready" if oauth_ready else "missing", "Ready" if oauth_ready else "Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET."),
        ("Google account", account_state, account_hint),
        ("MCP token", "ready" if MCP_TOKEN else "missing", "Ready" if MCP_TOKEN else "Set MCP_TOKEN to a new random value."),
    ]
    icon = {"ready": "✓", "missing": "○", "error": "!"}
    items = "".join(
        f'<li class="card {state}"><b><i aria-hidden="true">{icon[state]}</i>{escape(label)}</b><small>{escape(hint)}</small></li>'
        for label, state, hint in checks
    )
    callback_url = escape(f"{BASE}/oauth/google/callback")
    connect_link = escape(f"{BASE}/auth/google")
    endpoint = escape(f"{BASE}/mcp")
    complete = all(state == "ready" for _, state, _ in checks)
    steps = "" if complete else f'''<ol class="steps">
      <li class="{'done' if oauth_ready else 'current'}"><h3><span>1</span>Google OAuth callback</h3><p>Add this exact redirect URI to your Google OAuth web client.</p><div class="code"><code>{callback_url}</code><button data-copy="{callback_url}">Copy</button></div></li>
      <li class="{'done' if account_state == 'ready' else 'current' if oauth_ready else 'upcoming'}"><h3><span>2</span>Connect the channel owner</h3><p>{'Reconnect the account to restore access.' if account_state == 'error' else 'Sign in with the Google account that owns the channel. Studio Finch only requests read-only access.'}</p><a class="connect" href="{connect_link}">{'Reconnect Google account' if account_state == 'error' else 'Connect Google account'} →</a></li>
      <li class="{'done' if MCP_TOKEN else 'current' if account_state == 'ready' else 'upcoming'}"><h3><span>3</span>Add your MCP client</h3><p>Set a long random value in the <b>MCP_TOKEN</b> environment variable, then restart the service. Never expose its value.</p><div class="code"><code>{endpoint}</code><button data-copy="{endpoint}">Copy</button></div></li>
    </ol><section class="config"><h3>Client configuration</h3><p>This safe example deliberately contains no real token.</p><div class="code"><code>{escape(json.dumps({'mcpServers': {'studio-finch': {'url': f'{BASE}/mcp', 'headers': {'Authorization': 'Bearer YOUR_MCP_TOKEN'}}}}, indent=2))}</code><button data-copy="{endpoint}">Copy endpoint</button></div></section>'''
    success = '''<section class="success"><div><h2>You’re all set.</h2><p>Studio Finch is ready in your MCP client. Try one of these:</p><ul><li>Give me a channel health report for the last 28 days.</li><li>Compare this month with last month and explain the biggest changes.</li><li>Which metric should I investigate before my next video?</li></ul></div><img src="/assets/studio-finch-pixel-mascot.png" width="125" height="114" alt="Studio Finch mascot"></section>'''
    return HTMLResponse(f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Set up Studio Finch</title><style>
:root{{--ink:#20283a;--muted:#5d687a;--line:#e8e4df;--blue:#3976d6;--mint:#daf3e3;--amber:#fff0cb;--rose:#ffe3e6}}*{{box-sizing:border-box}}body{{margin:0;background:#f6f3ee;color:var(--ink);font-family:Inter,ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif;line-height:1.5}}button,a{{font:inherit}}button:focus-visible,a:focus-visible{{outline:3px solid #9dbeff;outline-offset:3px}}main{{max-width:1120px;margin:auto;padding:48px 24px}}.shell{{overflow:hidden;border:1px solid var(--line);border-radius:28px;background:#fffdfa;box-shadow:0 24px 65px #302a1d16}}.hero{{display:grid;grid-template-columns:1.2fr .8fr;align-items:center;padding:50px 56px;background:linear-gradient(118deg,#fffdf9,#f2eeff);border-bottom:1px solid var(--line)}}.eyebrow{{color:#245eb8;font-size:12px;font-weight:800;letter-spacing:.13em;text-transform:uppercase}}h1{{margin:14px 0;font-size:clamp(37px,5vw,58px);line-height:1.03;letter-spacing:-.055em}}.hero p,.muted{{margin:0;color:var(--muted);font-size:17px}}.badge{{display:inline-block;margin-top:17px;padding:7px 10px;border:1px solid #ded9eb;border-radius:99px;background:#fff;color:#526079;font-size:13px;font-weight:700}}.finch{{justify-self:end;width:220px;height:201px;object-fit:contain;image-rendering:pixelated}}.content{{padding:42px 56px}}h2{{margin:0;font-size:23px}}.cards,.steps{{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin:22px 0 34px;padding:0;list-style:none}}.card,.steps>li,.config{{min-width:0;padding:16px;border:1px solid var(--line);border-radius:16px;background:#fff}}.card i{{display:inline-grid;place-items:center;width:28px;height:28px;margin-right:8px;border-radius:9px;font-style:normal}}.ready i{{background:var(--mint);color:#176a45}}.missing i{{background:var(--amber);color:#734900}}.error i{{background:var(--rose);color:#9c2d44}}small{{display:block;color:var(--muted);font-size:12px}}.steps{{grid-template-columns:repeat(3,minmax(0,1fr))}}.steps h3,.config h3{{margin:0;font-size:14px}}.steps h3 span{{display:inline-grid;place-items:center;width:24px;height:24px;margin-right:8px;border-radius:50%;background:#eee9ff;color:#245eb8;font-size:12px}}.steps p,.config p{{color:var(--muted);font-size:13px}}.current{{border-color:#edcf81!important;background:#fffbf1!important}}.done{{border-color:#cde9d7!important;background:#f7fcf8!important}}.upcoming{{opacity:.75}}.code{{position:relative;margin-top:12px}}code{{display:block;padding:11px 75px 11px 11px;overflow-x:auto;white-space:pre;border:1px solid #e3e0e7;border-radius:10px;background:#fff;color:#3d4d6c;font:11px ui-monospace,SFMono-Regular,Menlo,monospace}}.code button{{position:absolute;right:6px;top:6px;border:0;border-radius:7px;padding:6px;background:#f3f4f8;color:#536077;font-size:11px;font-weight:800}}.connect{{display:block;margin-top:14px;padding:11px;text-align:center;border-radius:11px;background:var(--blue);color:#fff;text-decoration:none;font-size:13px;font-weight:800}}.config{{margin-top:-18px;background:#f8f7fb}}.success{{display:grid;grid-template-columns:1fr auto;gap:28px;align-items:center;padding:22px;border:1px solid #c9e8d5;border-radius:20px;background:#f4fcf6}}.success ul{{padding-left:18px;color:#44516a;font-size:13px}}.success img{{object-fit:contain;image-rendering:pixelated}}footer{{padding:17px 56px;border-top:1px solid var(--line);color:#596579;font-size:13px}}@media(max-width:700px){{main{{padding:16px 12px}}.hero,.content{{padding:32px 25px;grid-template-columns:1fr}}.finch{{display:none}}.cards,.steps{{grid-template-columns:1fr}}.connect{{width:100%}}.success{{grid-template-columns:1fr}}.success img{{display:none}}footer{{padding:16px 25px}}}}
</style></head><body><main><section class="shell"><header class="hero"><div><div class="eyebrow">Studio Finch · setup</div><h1>Your channel data, ready for better questions.</h1><p>Connect Google once, then let the assistant you choose read your YouTube and AdSense context—without changing anything.</p><span class="badge">✓ Read-only by design</span></div><img class="finch" src="/assets/studio-finch-pixel-mascot.png" width="220" height="201" alt="Studio Finch mascot"></header><div class="content"><h2>Connection status</h2><p class="muted">A quick, secret-free check of what is ready.</p>{'<div class="success"><div><b>✓ 4 of 4 connections are ready</b></div></div>' if complete else f'<ul class="cards">{items}</ul>'}{success if complete else steps}</div><footer>OAuth tokens are encrypted at rest; this page never reveals secrets.</footer></section></main><script>document.addEventListener('click',async e=>{{let b=e.target.closest('[data-copy]');if(!b)return;try{{await navigator.clipboard.writeText(b.dataset.copy);b.textContent='Copied ✓'}}catch{{b.textContent='Copy failed'}}setTimeout(()=>b.textContent='Copy',2000)}});</script></body></html>""")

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
