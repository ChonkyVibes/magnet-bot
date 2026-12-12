"""The web UI: a Sonarr-style login, settings with test buttons, a folder browser, activity and logs."""

import asyncio
import base64
import copy
import hashlib
import hmac
import ipaddress
import logging
import os
import time
from pathlib import Path

import aiohttp
from aiohttp import web

import settings as cfg
from clients import ARRS, CLIENTS, explain
from engine import discord_lookup, path_problem

log = logging.getLogger("magnet-bot")
STATIC = Path(__file__).parent / "web"
COOKIE = "magnetbot_session"
SESSION_DAYS = 30
MASK = "••••••••"  # stands in for saved secrets; sending it back means "keep what's saved"
OPEN_PATHS = {"/", "/api/auth", "/api/login", "/api/setup", "/favicon.svg"}


def _sign(secret, payload):
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def make_session(secret, username):
    payload = f"{username}|{int(time.time()) + SESSION_DAYS * 86400}"
    return base64.urlsafe_b64encode(f"{payload}|{_sign(secret, payload)}".encode()).decode()


def read_session(secret, value):
    try:
        username, expires, sig = base64.urlsafe_b64decode(value.encode()).decode().rsplit("|", 2)
    except Exception:
        return None
    if not hmac.compare_digest(sig, _sign(secret, f"{username}|{expires}")) or int(expires) < time.time():
        return None
    return username


# Set by reverse proxies (nginx/SWAG/NPM/Traefik/Caddy) and Cloudflare. When one is present the
# connecting IP is the proxy's, not the visitor's, so it says nothing about where they really are.
PROXY_HEADERS = ("X-Forwarded-For", "X-Real-IP", "Forwarded", "CF-Connecting-IP", "True-Client-IP")

# Failed-login throttle: after MAX_FAILS wrong logins from one IP within LOCKOUT_SECONDS,
# that IP is refused until the window passes.
MAX_FAILS = 5
LOCKOUT_SECONDS = 15 * 60


def is_proxied(request):
    return any(h in request.headers for h in PROXY_HEADERS)


def is_local(request):
    if is_proxied(request):
        return False
    try:
        ip = ipaddress.ip_address(request.remote or "")
    except ValueError:
        return False
    # LAN, loopback, and Tailscale/CGNAT (100.64.0.0/10)
    return ip.is_private or ip.is_loopback or ip in ipaddress.ip_network("100.64.0.0/10")


class LoginThrottle:
    """Remembers recent failed logins per IP, in memory (a restart clears it)."""

    def __init__(self, max_fails=MAX_FAILS, window=LOCKOUT_SECONDS):
        self.max_fails, self.window = max_fails, window
        self.fails = {}  # ip -> [timestamps]

    def _recent(self, ip, now):
        stamps = [t for t in self.fails.get(ip, []) if now - t < self.window]
        if stamps:
            self.fails[ip] = stamps
        else:
            self.fails.pop(ip, None)
        return stamps

    def retry_after(self, ip, now=None):
        """Seconds until this IP may try again, or 0 if it isn't locked out."""
        now = now or time.time()
        stamps = self._recent(ip, now)
        if len(stamps) < self.max_fails:
            return 0
        return max(1, int(stamps[0] + self.window - now))

    def failed(self, ip, now=None):
        now = now or time.time()
        self._recent(ip, now)
        self.fails.setdefault(ip, []).append(now)
        if len(self.fails) > 10_000:  # don't let a flood of IPs eat memory
            self.fails.clear()

    def succeeded(self, ip):
        self.fails.pop(ip, None)


class WebUI:
    def __init__(self, store, engine, logs):
        self.store, self.engine, self.logs = store, engine, logs
        self.throttle = LoginThrottle()
        self.app = web.Application(middlewares=[self.auth_middleware])
        r = self.app.router
        r.add_get("/", self.index)
        r.add_get("/favicon.svg", self.favicon)
        r.add_get("/api/auth", self.auth_state)
        r.add_post("/api/setup", self.setup_login)
        r.add_post("/api/login", self.login)
        r.add_post("/api/logout", self.logout)
        r.add_post("/api/account", self.account)
        r.add_get("/api/status", self.status)
        r.add_get("/api/settings", self.get_settings)
        r.add_put("/api/settings", self.put_settings)
        r.add_post("/api/test/discord", self.test_discord)
        r.add_post("/api/test/torrent", self.test_torrent)
        r.add_post("/api/test/arr", self.test_arr)
        r.add_post("/api/check-path", self.check_path)
        r.add_get("/api/browse", self.browse)
        r.add_post("/api/mkdir", self.mkdir)
        r.add_get("/api/activity", self.activity)
        r.add_get("/api/logs", self.get_logs)

    # --- auth ---
    def user(self, request):
        auth = self.store.data["auth"]
        if not auth["username"]:
            return None
        name = read_session(self.store.data["secret"], request.cookies.get(COOKIE, ""))
        if name == auth["username"]:
            return name
        if auth.get("local_bypass") and is_local(request):
            return auth["username"]
        return None

    @web.middleware
    async def auth_middleware(self, request, handler):
        if request.path not in OPEN_PATHS and not self.user(request):
            return web.json_response({"error": "Log in first."}, status=401)
        # JSON APIs only accept JSON bodies, which a cross-site form can't send.
        if request.method in ("POST", "PUT") and request.content_type != "application/json":
            return web.json_response({"error": "Expected JSON."}, status=415)
        return await handler(request)

    def _set_cookie(self, response, username, request):
        response.set_cookie(
            COOKIE, make_session(self.store.data["secret"], username),
            max_age=SESSION_DAYS * 86400, httponly=True, samesite="Strict", secure=request.secure,
        )

    async def auth_state(self, request):
        auth = self.store.data["auth"]
        if not auth["username"]:
            return web.json_response({"state": "setup"})
        user = self.user(request)
        return web.json_response({"state": "ok" if user else "login", "username": user or ""})

    async def setup_login(self, request):
        if self.store.data["auth"]["username"]:
            return web.json_response({"error": "A login already exists."}, status=400)
        body = await request.json()
        username, password = (body.get("username") or "").strip(), body.get("password") or ""
        if not username or len(password) < 6:
            return web.json_response({"error": "Pick a username and a password of at least 6 characters."}, status=400)
        self.store.data["auth"].update(username=username, password_hash=cfg.hash_password(password))
        self.store.save()
        log.info("web UI login created for %s", username)
        response = web.json_response({"ok": True})
        self._set_cookie(response, username, request)
        return response

    async def login(self, request):
        ip = request.remote or "?"
        wait = self.throttle.retry_after(ip)
        if wait:
            minutes = max(1, round(wait / 60))
            return web.json_response(
                {"error": f"Too many wrong logins. Try again in about {minutes} minute{'s' if minutes != 1 else ''}."},
                status=429, headers={"Retry-After": str(wait)},
            )
        body = await request.json()
        auth = self.store.data["auth"]
        if (body.get("username") or "").strip() == auth["username"] and cfg.check_password(
            body.get("password") or "", auth["password_hash"]
        ):
            self.throttle.succeeded(ip)
            response = web.json_response({"ok": True})
            self._set_cookie(response, auth["username"], request)
            return response
        self.throttle.failed(ip)
        log.warning("failed web UI login from %s", ip)
        await asyncio.sleep(1)
        return web.json_response({"error": "Wrong username or password."}, status=401)

    async def logout(self, request):
        response = web.json_response({"ok": True})
        response.del_cookie(COOKIE)
        return response

    async def account(self, request):
        body = await request.json()
        auth = self.store.data["auth"]
        username = (body.get("username") or "").strip() or auth["username"]
        if body.get("password"):
            if len(body["password"]) < 6:
                return web.json_response({"error": "Passwords need at least 6 characters."}, status=400)
            auth["password_hash"] = cfg.hash_password(body["password"])
        auth["username"] = username
        auth["local_bypass"] = bool(body.get("local_bypass"))
        self.store.save()
        response = web.json_response({"ok": True})
        self._set_cookie(response, username, request)
        return response

    # --- pages ---
    async def index(self, request):
        return web.FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    async def favicon(self, request):
        return web.FileResponse(STATIC / "favicon.svg")

    async def status(self, request):
        return web.json_response(self.engine.status())

    # --- settings ---
    def _public_settings(self):
        data = copy.deepcopy(self.store.data)
        data.pop("secret", None)
        data["auth"] = {"username": data["auth"]["username"], "local_bypass": data["auth"]["local_bypass"]}
        for field in cfg.SECRET_FIELDS:
            data[field] = MASK if data[field] else ""
        data["channel_ids"] = [str(i) for i in data["channel_ids"]]
        data["allowed_user_ids"] = [str(i) for i in data["allowed_user_ids"]]
        data["kinds"] = {k: {"label": v[0], "emoji": v[1], "default": v[3]} for k, v in cfg.KINDS.items()}
        data["client_defaults"] = {k: {"url": v[0], "user": v[1]} for k, v in cfg.CLIENT_DEFAULTS.items()}
        return data

    def _merge(self, body):
        """Settings as they'd be with the submitted form applied (secrets left as MASK keep their saved value)."""
        data = copy.deepcopy(self.store.data)
        for key in ("torrent_client", "torrent_url", "torrent_user", "sonarr_url", "sonarr_profile",
                    "radarr_url", "radarr_profile", "host_data_path"):
            if key in body:
                data[key] = str(body[key] or "").strip()
        for key in cfg.SECRET_FIELDS:
            if key in body and body[key] != MASK:
                data[key] = str(body[key] or "").strip() if key != "torrent_pass" else str(body[key] or "")
        for key in ("channel_ids", "allowed_user_ids"):
            if key in body:
                data[key] = cfg._ids(",".join(str(x) for x in body[key]) if isinstance(body[key], list) else body[key])
        if "paths" in body:
            for kind in cfg.KINDS:
                if kind in body["paths"]:
                    data["paths"][kind] = str(body["paths"][kind] or "").strip() or cfg.KINDS[kind][3]
        if "poll_seconds" in body:
            data["poll_seconds"] = max(5, int(body["poll_seconds"] or 30))
        if data["torrent_client"] not in CLIENTS:
            raise ValueError("Pick qBittorrent or Deluge.")
        return data

    async def get_settings(self, request):
        return web.json_response(self._public_settings())

    async def put_settings(self, request):
        try:
            data = self._merge(await request.json())
        except (ValueError, TypeError) as e:
            return web.json_response({"error": str(e)}, status=400)
        if all(p.lower() == "off" for p in data["paths"].values()):
            return web.json_response({"error": "At least one button needs a save path."}, status=400)
        self.store.data = data
        self.store.save()
        log.info("settings saved from the web UI, applying them")
        await self.engine.apply()
        return web.json_response({"ok": True, "settings": self._public_settings()})

    # --- tests ---
    async def test_discord(self, request):
        data = self._merge(await request.json())
        if not data["discord_token"]:
            return web.json_response({"ok": False, "error": "Paste the bot token first."})
        try:
            return web.json_response({"ok": True, **await discord_lookup(self.engine.session, data["discord_token"])})
        except aiohttp.ClientConnectorError:
            return web.json_response({"ok": False, "error": "Can't reach discord.com. Is the server online and DNS working?"})
        except Exception as e:
            return web.json_response({"ok": False, "error": explain(e, "discord.com")})

    async def test_torrent(self, request):
        data = self._merge(await request.json())
        url, user, password = self.store.torrent_login(data)
        client = CLIENTS[data["torrent_client"]](self.engine.session, url, user, password, {})
        try:
            info = await client.info()
        except Exception as e:
            return web.json_response({"ok": False, "error": explain(e, url)})
        return web.json_response({"ok": True, "name": client.name, "url": url, **info})

    async def test_arr(self, request):
        body = await request.json()
        cls = {c.name.lower(): c for c in ARRS.values()}.get(body.get("app"))
        if not cls:
            return web.json_response({"ok": False, "error": "Unknown app."}, status=400)
        app, data = cls.name.lower(), self._merge(body)
        if not data[f"{app}_key"]:
            return web.json_response({"ok": False, "error": f"Paste the {cls.name} API key first ({cls.name} > Settings > General)."})
        arr = cls(self.engine.session, data[f"{app}_url"], data[f"{app}_key"], data[f"{app}_profile"])
        try:
            return web.json_response({"ok": True, **await arr.info()})
        except Exception as e:
            return web.json_response({"ok": False, "error": explain(e, data[f"{app}_url"])})

    async def check_path(self, request):
        body = await request.json()
        path = (body.get("path") or "").strip()
        if not path or path.lower() == "off":
            return web.json_response({"ok": True})
        problem = path_problem(path)
        return web.json_response({"ok": not problem, "error": problem, "exists": Path(path).is_dir()})

    # --- folders ---
    async def browse(self, request):
        path = os.path.realpath(request.query.get("path") or "/data")
        while not os.path.isdir(path):  # open at the deepest folder that exists
            path = os.path.dirname(path)
        if path in ("/", "/mnt") and os.path.isdir("/data"):  # e.g. a mistaken /mnt/user/... path
            path = "/data"
        try:
            dirs = sorted(
                (e.name for e in os.scandir(path) if e.is_dir(follow_symlinks=True) and not e.name.startswith(".")),
                key=str.lower,
            )
        except PermissionError:
            dirs = []
        return web.json_response(
            {
                "path": path,
                "parent": os.path.dirname(path) if path != "/" else None,
                "dirs": dirs,
                "writable": os.access(path, os.W_OK),
                "host": self.store.host_path(path),
            }
        )

    async def mkdir(self, request):
        body = await request.json()
        name = (body.get("name") or "").strip()
        if not name or "/" in name or name in (".", ".."):
            return web.json_response({"error": "Give the folder a plain name (no slashes)."}, status=400)
        target = os.path.join(os.path.realpath(body.get("path") or "/data"), name)
        try:
            os.makedirs(target, exist_ok=True)
        except OSError as e:
            return web.json_response({"error": f"Couldn't create it: {e.strerror}"}, status=400)
        return web.json_response({"ok": True, "path": target})

    # --- activity & logs ---
    async def activity(self, request):
        return web.json_response(self.engine.activity())

    async def get_logs(self, request):
        after = int(request.query.get("after") or 0)
        return web.json_response({"lines": self.logs.since(after)})
