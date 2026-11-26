import json, os, secrets, sqlite3
from contextlib import closing
from urllib.parse import parse_qs
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse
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
MCP_QUERY_TOKEN = os.getenv("MCP_QUERY_TOKEN")
CLIENT = {"web": {"client_id": os.environ["GOOGLE_CLIENT_ID"], "client_secret": os.environ["GOOGLE_CLIENT_SECRET"], "auth_uri": "https://accounts.google.com/o/oauth2/auth", "token_uri": "https://oauth2.googleapis.com/token", "redirect_uris": [f"{BASE}/oauth/google/callback"]}}
class AppTokenVerifier(TokenVerifier):
    """Authenticate Hermes with the same private bearer token as the REST API."""

    async def verify_token(self, token: str) -> AccessToken | None:
        valid_admin_token = secrets.compare_digest(token, ADMIN)
        valid_mcp_token = MCP_QUERY_TOKEN is not None and secrets.compare_digest(token, MCP_QUERY_TOKEN)
        if not (valid_admin_token or valid_mcp_token):
            return None
        return AccessToken(
            token=token,
            client_id="hermes",
            scopes=["youtube.read"],
            subject="hermes-agent",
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
    "Hermes YouTube Agent",
    instructions=(
        "Read-only YouTube channel, analytics, and AdSense information. "
        "Never claim to publish, delete, reply, change monetization, or make payments."
    ),
    auth=AppTokenVerifier(required_scopes=["youtube.read"]),
    stateless_http=True,
    json_response=True,
)
mcp_http_app = mcp.http_app(path="/", transport="streamable-http")
app = FastAPI(
    title="Hermes YouTube Agent",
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

def require(request: Request):
    if request.headers.get("authorization") != f"Bearer {ADMIN}": raise HTTPException(401, "Unauthorized")

@app.on_event("startup")
def startup(): init_db()

@app.get("/healthz")
def health(): return {"ok": True, "mode": "read-only"}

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
