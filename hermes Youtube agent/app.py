import json, os, secrets, sqlite3
from contextlib import closing
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse
from cryptography.fernet import Fernet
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
CLIENT = {"web": {"client_id": os.environ["GOOGLE_CLIENT_ID"], "client_secret": os.environ["GOOGLE_CLIENT_SECRET"], "auth_uri": "https://accounts.google.com/o/oauth2/auth", "token_uri": "https://oauth2.googleapis.com/token", "redirect_uris": [f"{BASE}/oauth/google/callback"]}}
app = FastAPI(title="Hermes YouTube Agent", docs_url=None, redoc_url=None)

def init_db():
    with closing(sqlite3.connect(DB)) as c:
        c.execute("CREATE TABLE IF NOT EXISTS token (id INTEGER PRIMARY KEY CHECK(id=1), value BLOB NOT NULL)")
        c.commit()

def flow():
    return Flow.from_client_config(CLIENT, scopes=SCOPES, redirect_uri=f"{BASE}/oauth/google/callback")

def save(creds):
    payload = creds.to_json().encode()
    with closing(sqlite3.connect(DB)) as c:
        c.execute("INSERT OR REPLACE INTO token(id,value) VALUES(1,?)", (FERNET.encrypt(payload),)); c.commit()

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
    return RedirectResponse(url)

@app.get("/oauth/google/callback")
def callback(code: str, state: str | None = None):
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
