"""BleBoo server: a small self-hosted relay between your BleBoo apps and a bridge in your home that talks to your devices.
REST + WebSocket, SQLite, per-user bearer tokens, per-user encrypted sync document. Generic: lamps, strips, lights, anything."""
import asyncio, base64, hashlib, hmac, json, os, re, secrets, sqlite3, sys, time, uuid
import aiohttp
from aiohttp import web, WSMsgType
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

DATA = os.environ.get("BLEBOO_DATA", "/data")
DB = os.path.join(DATA, "bleboo.db")
USERS_FILE = os.path.join(DATA, "users.json")          # {"name": "<sha256 of token>"}; tokens themselves are never stored
KEY_FILE = os.path.join(DATA, "sync.key")
PORT = int(os.environ.get("PORT", "8103"))
ACK_WAIT = 6.0
SYNC_MAX = 512 * 1024
KIND = r"{kind:[a-z0-9_-]{1,20}}"
ID = r"{id:[A-Za-z0-9_.:-]{1,64}}"
USER_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")

os.makedirs(DATA, exist_ok=True)


def write_private(path: str, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)


def load_users() -> dict:
    try:
        return json.load(open(USERS_FILE))
    except (OSError, ValueError):
        return {}


def hash_token(t: str) -> str:
    return hashlib.sha256(t.encode()).hexdigest()


def add_user(name: str) -> str:
    """Creates (or replaces the token of) a user and returns the new token. Shown once: only its hash is kept."""
    if not USER_RE.match(name):
        raise SystemExit("user names: lowercase letters, digits, . _ - (max 32)")
    users = load_users()
    token = "bb_" + secrets.token_urlsafe(32)
    users[name] = hash_token(token)
    write_private(USERS_FILE, json.dumps(users, indent=1))
    return token


def sync_key() -> bytes:
    k = os.environ.get("BLEBOO_SYNC_KEY")
    if k:
        return base64.b64decode(k)
    if not os.path.exists(KEY_FILE):
        write_private(KEY_FILE, base64.b64encode(os.urandom(32)).decode())
    return base64.b64decode(open(KEY_FILE).read().strip())


if len(sys.argv) >= 2 and sys.argv[1] == "adduser":                # python app.py adduser <name>
    if len(sys.argv) != 3:
        raise SystemExit("usage: app.py adduser <name>")
    print(add_user(sys.argv[2]))
    raise SystemExit(0)

SYNC_KEY = sync_key()
if len(SYNC_KEY) != 32:
    raise SystemExit("sync key must be 32 bytes")
AES = AESGCM(SYNC_KEY)
if not load_users():                                              # first start: make an admin so it works out of the box
    print("\n==== BleBoo first start ====\nCreated user 'admin'. Your token (shown once, save it):\n  %s\nAdd more people with:  docker compose exec bleboo python /app/app.py adduser <name>\n" % add_user("admin"), flush=True)

db = sqlite3.connect(DB, check_same_thread=False, isolation_level=None)
db.execute("PRAGMA journal_mode=WAL")
db.executescript("""
CREATE TABLE IF NOT EXISTS devices(user TEXT NOT NULL, id TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL DEFAULT '', created REAL NOT NULL, PRIMARY KEY(user,id));
CREATE TABLE IF NOT EXISTS state(user TEXT NOT NULL, id TEXT NOT NULL, json TEXT NOT NULL, updated REAL NOT NULL, desired TEXT, PRIMARY KEY(user,id));
CREATE TABLE IF NOT EXISTS sync(user TEXT PRIMARY KEY, rev INTEGER NOT NULL, updated REAL NOT NULL, blob BLOB NOT NULL);
""")

agents: dict[web.WebSocketResponse, str] = {}      # ws -> user the bridge serves
apps: dict[web.WebSocketResponse, str] = {}        # ws -> user
pending: dict[str, asyncio.Future] = {}
hits: dict[str, list[float]] = {}
fails: dict[str, list[float]] = {}


def ip(req: web.Request) -> str:
    return req.headers.get("CF-Connecting-IP") or req.headers.get("X-Forwarded-For", req.remote or "").split(",")[0].strip()


def limited(table: dict, key: str, n: int, per: float = 60.0) -> bool:
    now = time.time()
    v = [t for t in table.get(key, []) if now - t < per]
    v.append(now)
    table[key] = v
    if len(table) > 5000:
        for k in [k for k, x in table.items() if not x or now - x[-1] > per]:
            del table[k]
    return len(v) > n


def too_many_fails(who: str) -> bool:
    return len([t for t in fails.get(who, []) if time.time() - t < 60]) >= 10


def reject(status: int, msg: str, headers=None) -> web.Response:
    return web.json_response({"error": msg}, status=status, headers=headers)


def token_user(token: str) -> str | None:
    h = hash_token(token)
    for name, hh in load_users().items():
        if hmac.compare_digest(h, hh):
            return name
    return None


async def who_is(auth: str) -> str | None:
    """'Bearer <token>' -> the user it belongs to, or None."""
    scheme, _, val = auth.strip().partition(" ")
    if scheme.lower() != "bearer" or not val.strip() or len(val) > 256:
        return None
    return token_user(val.strip())


async def authed_user(req: web.Request) -> tuple[str | None, web.Response | None]:
    who = ip(req)
    if too_many_fails(who):
        return None, reject(429, "too_many_failures", {"Retry-After": "60"})
    u = await who_is(req.headers.get("Authorization", ""))
    if not u:
        fails.setdefault(who, []).append(time.time())
        return None, reject(401, "unauthorized", {"WWW-Authenticate": "Bearer"})
    return u, None


def log(m: str) -> None:
    print(time.strftime("%H:%M:%S"), m, flush=True)             # never the body, token or cookie value


@web.middleware
async def guard(req: web.Request, handler):
    if req.headers.get("X-Forwarded-Proto") == "http":          # behind the tunnel/proxy: HTTPS only
        return reject(403, "https_only")
    if req.path == "/health":
        return await handler(req)
    if limited(hits, ip(req), 120):
        return reject(429, "rate_limited", {"Retry-After": "30"})
    if req.path in ("/ws/agent", "/ws/app"):
        return await handler(req)                               # authenticated inside (header, or first message for apps)
    u, err = await authed_user(req)
    if err is not None:
        if req.path.startswith("/api/sync"):
            log(f"{req.method} {req.path} -> {err.status} auth refused ({err.text[:40]}) ip={ip(req)} ua={req.headers.get('User-Agent', '')[:40]}")
        return err
    req["user"] = u
    resp = await handler(req)
    if req.path.startswith("/api/sync"):
        log(f"{req.method} {req.path} -> {resp.status} user={u} ip={ip(req)} ua={req.headers.get('User-Agent', '')[:40]}")
    return resp


def row_state(user: str, did: str) -> dict:
    r = db.execute("SELECT json, updated, desired FROM state WHERE user=? AND id=?", (user, did)).fetchone()
    return {"state": json.loads(r[0]), "updated": r[1], "pending": json.loads(r[2]) if r[2] else None} if r else {"state": {}, "updated": None, "pending": None}


def device(user: str, did: str):
    r = db.execute("SELECT id, kind, name FROM devices WHERE user=? AND id=?", (user, did)).fetchone()
    return {"id": r[0], "kind": r[1], "name": r[2]} if r else None


def device_ids(user: str) -> list[str]:
    return [x[0] for x in db.execute("SELECT id FROM devices WHERE user=?", (user,))]


def upsert_device(user: str, did: str, kind: str, name: str = "") -> None:
    db.execute("INSERT INTO devices(user,id,kind,name,created) VALUES(?,?,?,?,?) ON CONFLICT(user,id) DO UPDATE SET kind=excluded.kind, name=CASE WHEN excluded.name!='' THEN excluded.name ELSE name END",
               (user, did, kind, name, time.time()))


def save_state(user: str, did: str, patch: dict) -> dict:
    cur = row_state(user, did)["state"]
    cur.update(patch)
    db.execute("INSERT INTO state(user,id,json,updated) VALUES(?,?,?,?) ON CONFLICT(user,id) DO UPDATE SET json=excluded.json, updated=excluded.updated", (user, did, json.dumps(cur), time.time()))
    return cur


def online(user: str) -> bool:
    return user in agents.values()


async def to_apps(user: str, msg: dict) -> None:
    text = json.dumps(msg)
    for w, u in list(apps.items()):
        if u == user:
            try:
                await w.send_str(text)
            except Exception:
                apps.pop(w, None)


async def broadcast(user: str, did: str) -> None:
    await to_apps(user, {"type": "state", "id": did, "online": online(user), **row_state(user, did)})


async def send_agent(user: str, payload: dict) -> bool:
    ok = False
    for a, u in list(agents.items()):
        if u == user:
            try:
                await a.send_str(json.dumps(payload))
                ok = True
            except Exception:
                agents.pop(a, None)
    return ok


FIELD_KEY = __import__("re").compile(r"^[A-Za-z0-9_.-]{1,24}$")


def bad_fields(cmd: dict) -> str | None:
    """Optional raw form fields for the bridge: {"fields": {str: str}}, at most 16 keys, values at most 32 chars."""
    f = cmd.get("fields")
    if f is None:
        return None
    if not isinstance(f, dict) or len(f) > 16:
        return "fields must be an object with at most 16 keys"
    for k, v in f.items():
        if not FIELD_KEY.match(k) or not isinstance(v, str) or len(v) > 32:
            return "fields keys must be 1-24 chars [A-Za-z0-9_.-] and values strings of at most 32 chars"
    return None


def bad_strip(state: dict) -> bool:
    st = state.get("strip")
    return st is not None and (not isinstance(st, dict) or len(json.dumps(st)) > 1000)


# ---------- REST: devices ----------
async def health(_r):
    return web.json_response({"ok": True, "agents": len(agents), "apps": len(apps), "devices": db.execute("SELECT COUNT(*) FROM devices").fetchone()[0], "time": time.time()})


async def whoami(r):
    return web.json_response({"user": r["user"], "online": online(r["user"])})


async def devices(r):
    u = r["user"]
    out = [{"id": i, "kind": k, "name": n, "online": online(u), **row_state(u, i)} for i, k, n in db.execute("SELECT id,kind,name FROM devices WHERE user=? ORDER BY created", (u,))]
    return web.json_response({"devices": out})


async def put_device(r):
    u, did = r["user"], r.match_info["id"]
    try:
        b = await r.json()
    except ValueError:
        return reject(400, "bad_json")
    kind = str(b.get("kind", "lamp"))[:20]
    if not kind.replace("-", "").replace("_", "").isalnum():
        return reject(400, "bad_kind")
    upsert_device(u, did, kind, str(b.get("name", ""))[:60])
    return web.json_response(device(u, did))


async def get_state(r):
    u, did = r["user"], r.match_info["id"]
    d = device(u, did)
    if not d:
        return reject(404, "unknown_device")
    return web.json_response({**d, "online": online(u), **row_state(u, did)})


async def command(r):
    u, did, kind = r["user"], r.match_info["id"], r.match_info.get("kind", "lamp")
    try:
        cmd = await r.json()
    except ValueError:
        return reject(400, "bad_json")
    if not isinstance(cmd, dict) or not cmd or len(json.dumps(cmd)) > 4000:
        return reject(400, "bad_command")
    why = bad_fields(cmd)
    if why:
        return reject(400, why)
    if not device(u, did):
        upsert_device(u, did, kind)                             # first command registers the device
    wait = r.query.get("wait", "1") != "0"
    req = uuid.uuid4().hex[:12]
    if not online(u):
        # no bridge connected: keep the newest wish, apply it when a bridge appears
        old = row_state(u, did)["pending"] or {}
        old.update(cmd)
        db.execute("INSERT INTO state(user,id,json,updated,desired) VALUES(?,?,?,?,?) ON CONFLICT(user,id) DO UPDATE SET desired=excluded.desired",
                   (u, did, "{}", time.time(), json.dumps(old)))
        await broadcast(u, did)
        return web.json_response({"ok": False, "queued": True, "error": "agent_offline", "req": req}, status=202)
    fut = asyncio.get_running_loop().create_future()
    pending[req] = fut
    await send_agent(u, {"type": "command", "req": req, "id": did, "kind": device(u, did)["kind"], "command": cmd})
    if not wait:
        pending.pop(req, None)
        return web.json_response({"ok": True, "queued": False, "req": req}, status=202)
    try:
        ack = await asyncio.wait_for(fut, ACK_WAIT)
    except asyncio.TimeoutError:
        return web.json_response({"ok": False, "error": "agent_timeout", "req": req}, status=504)
    finally:
        pending.pop(req, None)
    if ack.get("ok"):
        st = save_state(u, did, ack.get("state") or {k: v for k, v in cmd.items() if k not in ("fields", "lines")})
        db.execute("UPDATE state SET desired=NULL WHERE user=? AND id=?", (u, did))
        await broadcast(u, did)
        return web.json_response({"ok": True, "state": st, "req": req})
    return web.json_response({"ok": False, "error": str(ack.get("error", "device_error"))[:200], "req": req}, status=502)


# ---------- REST: sync (one opaque JSON document per user, encrypted at rest with AES-256-GCM) ----------
def sync_read(user: str):
    r = db.execute("SELECT rev, updated, blob FROM sync WHERE user=?", (user,)).fetchone()
    if not r:
        return 0, None, {}
    blob = bytes(r[2])
    return r[0], r[1], json.loads(AES.decrypt(blob[:12], blob[12:], user.encode()))       # the user id is bound in as AAD


def sync_write(user: str, rev: int, data: dict) -> float:
    nonce = os.urandom(12)
    ct = AES.encrypt(nonce, json.dumps(data, separators=(",", ":")).encode(), user.encode())
    now = time.time()
    db.execute("INSERT INTO sync(user,rev,updated,blob) VALUES(?,?,?,?) ON CONFLICT(user) DO UPDATE SET rev=excluded.rev, updated=excluded.updated, blob=excluded.blob", (user, rev, now, nonce + ct))
    return now


async def get_sync(r):
    rev, updated, data = sync_read(r["user"])
    return web.json_response({"rev": rev, "updated": updated, "data": data}, headers={"Cache-Control": "no-store"})


async def put_sync(r):
    u = r["user"]
    raw = await r.read()
    if len(raw) > SYNC_MAX + 1024:
        return reject(413, "too_large")
    try:
        b = json.loads(raw)
        base, data = b["base_rev"], b["data"]
        if type(base) is not int or not isinstance(data, dict):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        return reject(400, "bad_request")
    if len(json.dumps(data, separators=(",", ":"))) > SYNC_MAX:
        return reject(413, "too_large")
    rev, updated, cur = sync_read(u)
    if base != rev and not b.get("force"):
        # conflict: somebody else wrote since base_rev. Merge client-side with this document and retry with base_rev = rev (or send "force":true for last-writer-wins)
        return web.json_response({"error": "conflict", "rev": rev, "updated": updated, "data": cur}, status=409, headers={"Cache-Control": "no-store"})
    now = sync_write(u, rev + 1, data)
    await to_apps(u, {"type": "sync", "rev": rev + 1, "updated": now, "client": str(b.get("client", ""))[:64]})
    return web.json_response({"rev": rev + 1, "updated": now})


# ---------- WebSockets ----------
async def ws_agent(r):
    u, err = await authed_user(r)
    if err is not None:
        return err
    ws = web.WebSocketResponse(heartbeat=25, max_msg_size=64 * 1024)
    await ws.prepare(r)
    agents[ws] = u
    for i in device_ids(u):
        await broadcast(u, i)
    try:
        # replay wishes made while no bridge was connected
        for i, d in db.execute("SELECT id, desired FROM state WHERE user=? AND desired IS NOT NULL", (u,)).fetchall():
            await ws.send_str(json.dumps({"type": "command", "req": uuid.uuid4().hex[:12], "id": i, "kind": (device(u, i) or {}).get("kind", "lamp"), "command": json.loads(d)}))
        async for m in ws:
            if m.type != WSMsgType.TEXT:
                continue
            try:
                d = json.loads(m.data)
            except ValueError:
                continue
            t = d.get("type")
            if t == "hello":
                for x in (d.get("devices") or [])[:50]:
                    if isinstance(x, dict) and str(x.get("id", "")):
                        upsert_device(u, str(x["id"])[:64], str(x.get("kind", "lamp"))[:20], str(x.get("name", ""))[:60])
                await ws.send_str(json.dumps({"type": "hello_ok", "user": u}))
            elif t == "state" and isinstance(d.get("state"), dict) and not bad_strip(d["state"]):
                did = str(d.get("id", ""))[:64]
                if did:
                    if not device(u, did):
                        upsert_device(u, did, str(d.get("kind", "lamp"))[:20])
                    save_state(u, did, d["state"])
                    await broadcast(u, did)
            elif t == "ack":
                f = pending.get(str(d.get("req")))
                if f and not f.done():
                    f.set_result(d)
                elif d.get("ok") and isinstance(d.get("state"), dict) and d.get("id"):   # ack of a replayed wish
                    did = str(d["id"])[:64]
                    save_state(u, did, d["state"])
                    db.execute("UPDATE state SET desired=NULL WHERE user=? AND id=?", (u, did))
                    await broadcast(u, did)
    finally:
        agents.pop(ws, None)
        for i in device_ids(u):
            await broadcast(u, i)
    return ws


async def ws_app(r):
    who = ip(r)
    if too_many_fails(who):
        return reject(429, "too_many_failures")
    ws = web.WebSocketResponse(heartbeat=25, max_msg_size=16 * 1024)
    await ws.prepare(r)
    user = None
    try:
        auth = r.headers.get("Authorization", "")
        if not auth:                                           # or a first text frame within 8 s: {"auth":"Bearer <token>"} (or a bare token)
            try:
                m = await asyncio.wait_for(ws.receive(), 8)
                a = json.loads(m.data).get("auth", "") if m.type == WSMsgType.TEXT else ""
                auth = a if " " in str(a) else "Bearer " + str(a)
            except (asyncio.TimeoutError, ValueError, AttributeError):
                auth = ""
        user = await who_is(str(auth))
        if not user:
            fails.setdefault(who, []).append(time.time())
            await ws.send_str(json.dumps({"type": "error", "error": "unauthorized"}))
            await ws.close()
            return ws
        apps[ws] = user
        log(f"ws/app connected user={user} ip={ip(r)} apps={len(apps)}")
        await ws.send_str(json.dumps({"type": "hello", "user": user, "online": online(user), "sync_rev": sync_read(user)[0]}))
        for i in device_ids(user):
            await ws.send_str(json.dumps({"type": "state", "id": i, "online": online(user), **row_state(user, i)}))
        async for m in ws:
            if m.type == WSMsgType.TEXT and m.data == "ping":
                await ws.send_str("pong")
    finally:
        apps.pop(ws, None)
    return ws


app = web.Application(middlewares=[guard], client_max_size=SYNC_MAX + 4096)
app.add_routes([
    web.get("/health", health), web.get("/api/whoami", whoami), web.get("/api/devices", devices), web.put("/api/devices/" + ID, put_device),
    web.get("/api/sync", get_sync), web.put("/api/sync", put_sync),
    web.get("/api/" + KIND + "/" + ID + "/state", get_state),
    web.post("/api/" + KIND + "/" + ID + "/command", command),
    web.get("/ws/app", ws_app), web.get("/ws/agent", ws_agent),
])
if __name__ == "__main__":
    web.run_app(app, host="0.0.0.0", port=PORT, access_log=None)
