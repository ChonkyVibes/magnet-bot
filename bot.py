"""Discord bot: paste a magnet link, pick what it is, and it goes into qBittorrent or Deluge.

Games, software, books and unsorted downloads land straight in their folders (qBittorrent
categories, or a save path plus label in Deluge). TV is handed to Sonarr (if configured) once
seeding stops, so it gets renamed into your media library.
"""

import asyncio
import base64
import json
import logging
import os
import re
import ssl
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import aiohttp
import discord
from discord.ext import tasks

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("magnet-bot")


def _ids(name):
    return {int(x) for x in os.environ.get(name, "").split(",") if x.strip()}


DISCORD_TOKEN = os.environ["DISCORD_TOKEN"]
CHANNEL_IDS = _ids("CHANNEL_IDS")
ALLOWED_USER_IDS = _ids("ALLOWED_USER_IDS")
TORRENT_CLIENT = (os.environ.get("TORRENT_CLIENT", "").strip().lower() or "qbittorrent")


def _setting(name, legacy, default):
    """TORRENT_* wins; the older per-client name (QBIT_URL, DELUGE_PASS...) still works for existing installs."""
    for key in (name, legacy):
        value = os.environ.get(key, "")
        if value.strip():
            return value
    return default


# The WebUI address and login of whichever client TORRENT_CLIENT picks.
_LEGACY = {"qbittorrent": "QBIT", "deluge": "DELUGE"}.get(TORRENT_CLIENT, "")
_DEFAULTS = {  # client -> (URL, username, password); Deluge's WebUI has no username and defaults to "deluge"
    "qbittorrent": ("http://binhex-qbittorrentvpn:8080", "admin", ""),
    "deluge": ("http://binhex-delugevpn:8112", "", "deluge"),
}.get(TORRENT_CLIENT, ("", "", ""))
TORRENT_URL = _setting("TORRENT_URL", f"{_LEGACY}_URL", _DEFAULTS[0]).strip().rstrip("/")
TORRENT_USER = _setting("TORRENT_USER", f"{_LEGACY}_USER", _DEFAULTS[1])
TORRENT_PASS = _setting("TORRENT_PASS", f"{_LEGACY}_PASS", _DEFAULTS[2])
SONARR_KEY = os.environ.get("SONARR_KEY", "")
# TV only goes through Sonarr when an API key is set; otherwise it's a plain category like the rest.
ARRS = {
    "tv": {
        "name": "Sonarr",
        "url": os.environ.get("SONARR_URL", "http://binhex-sonarr:8989").rstrip("/"),
        "key": SONARR_KEY,
        "profile": os.environ.get("SONARR_PROFILE", "HD - 720p/1080p"),
    },
} if SONARR_KEY else {}
# Where the /data mount lives on the host, only used to show friendly paths in Discord.
HOST_DATA_PATH = os.environ.get("HOST_DATA_PATH", "/mnt/user/data").rstrip("/")
STATE_FILE = Path(os.environ.get("STATE_FILE", "/config/state.json"))
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "30"))
SETUP_RETRY_SECONDS = 30
TAG = "magnet-bot"

# kind -> (button label, emoji, qBittorrent category / Deluge label, save path as the torrent client/Sonarr see it)
# Each save path can be overridden with e.g. PATH_TV=/data/torrents/tv; set it to "off" to hide that button.
_DEFAULT_KINDS = {
    "tv": ("TV", "📺", "bot-tv", "/data/downloads/bot/tv"),
    "game": ("Game", "🎮", "bot-games", "/data/media/games"),
    "software": ("Software", "💾", "bot-software", "/data/media/software"),
    "book": ("Book", "📚", "bot-books", "/data/media/books"),
    "audiobook": ("Audiobook", "🎧", "bot-audiobooks", "/data/media/audiobook"),
    "unsorted": ("Unsorted", "📦", "bot-unsorted", "/data/media/unsorted"),
}
KINDS = {}
for _kind, (_label, _emoji, _category, _path) in _DEFAULT_KINDS.items():
    _path = os.environ.get(f"PATH_{_kind.upper()}", "").strip() or _path
    if _path.lower() != "off":
        KINDS[_kind] = (_label, _emoji, _category, _path.rstrip("/"))

MAGNET_RE = re.compile(r"magnet:\?[^\s<>]+", re.IGNORECASE)
VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".mov", ".wmv"}


def magnet_info(magnet):
    """Return (info hash as lowercase hex, display name) for a magnet link."""
    query = parse_qs(urlparse(magnet).query)
    for xt in query.get("xt", []):
        if xt.lower().startswith("urn:btih:"):
            info_hash = xt[9:]
            if len(info_hash) == 32:
                info_hash = base64.b32decode(info_hash.upper()).hex()
            return info_hash.lower(), query.get("dn", [info_hash])[0]
    raise ValueError("that magnet link has no BitTorrent info hash")


def host_path(path):
    """Translate a container path under /data to where it lives on the Unraid host."""
    return HOST_DATA_PATH + path[len("/data"):] if path.startswith("/data") else path


def leftover_videos(path):
    p = Path(path)
    files = [p] if p.is_file() else (p.rglob("*") if p.exists() else [])
    return [f for f in files if f.is_file() and f.suffix.lower() in VIDEO_EXTS and "sample" not in f.name.lower()]


def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except FileNotFoundError:
        return {}


def save_state():
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(STATE_FILE)


class ConfigError(RuntimeError):
    """A problem with the settings (wrong URL, client or login) rather than a hiccup worth a traceback."""


def explain(e):
    """One line a person can act on, for errors talking to the torrent client."""
    if isinstance(e, ConfigError):
        return str(e)
    where = f"{TORRENT_URL} (TORRENT_URL)"
    if isinstance(e, aiohttp.ClientConnectorError):
        # A plain-HTTP WebUI hangs up on an HTTPS handshake, which shows up as a reset or an SSL error.
        if TORRENT_URL.startswith("https://") and (
            isinstance(e, aiohttp.ClientSSLError) or isinstance(e.os_error, (ConnectionResetError, ssl.SSLError))
        ):
            return f"couldn't do HTTPS with {where}. If the WebUI doesn't have HTTPS turned on, use http:// instead."
        return (
            f"can't reach {where}: {e.os_error or e}. Check the address and port, that the torrent client is running, "
            "and that both containers can see each other (same Docker network, or use the server's IP)."
        )
    if isinstance(e, aiohttp.ClientSSLError):
        return f"HTTPS problem with {where}: {e}. If the WebUI doesn't have HTTPS turned on, use http:// instead."
    if isinstance(e, (asyncio.TimeoutError, aiohttp.ServerTimeoutError)):
        return f"{where} didn't answer in time. Check the address and that the torrent client is running."
    if isinstance(e, aiohttp.ClientError):
        return f"problem talking to {where}: {e}"
    return str(e)


@dataclass
class Torrent:
    """What the bot needs to know about a torrent, whichever client it's in."""

    id: str  # the client's own ID, used to remove it
    name: str
    state: str  # the client's own state name, only shown to people
    done: bool  # finished downloading and stopped seeding
    failed: bool
    content_path: str  # the torrent's file or top folder, as the client sees it


class QBit:
    name = "qBittorrent"
    FINISHED_STATES = {"stoppedUP", "pausedUP"}
    FAILED_STATES = {"error", "missingFiles"}

    def __init__(self, session):
        self.session = session
        self.cookie = None

    async def login(self):
        async with self.session.post(
            f"{TORRENT_URL}/api/v2/auth/login",
            data={"username": TORRENT_USER, "password": TORRENT_PASS},
            headers={"Referer": TORRENT_URL},
        ) as r:
            body = (await r.text()).strip()
            if r.status == 404:
                raise ConfigError(
                    f"{TORRENT_URL} doesn't look like a qBittorrent WebUI (no login page there). "
                    "Check TORRENT_URL, and that TORRENT_CLIENT matches the client you run."
                )
            if r.status == 403:
                raise ConfigError(
                    "qBittorrent refused the login (403). Too many failed logins get this IP banned for a while; "
                    "check TORRENT_USER/TORRENT_PASS and try again later."
                )
            # Older versions answer 200 "Ok.", newer ones 204 with no body.
            if body == "Fails." or r.status == 401:
                raise ConfigError("qBittorrent rejected the username or password (TORRENT_USER / TORRENT_PASS).")
            if r.status >= 300 or not r.cookies:
                raise ConfigError(f"qBittorrent login failed ({r.status}): {body[:200]}")
            sid = next(iter(r.cookies.values()))
            self.cookie = f"{sid.key}={sid.value}"

    async def request(self, method, endpoint, **kwargs):
        """Call the Web API, logging in again once if the session expired. Returns (status, body)."""
        for retry in (True, False):
            headers = {"Referer": TORRENT_URL, "Cookie": self.cookie or ""}
            async with self.session.request(method, f"{TORRENT_URL}/api/v2/{endpoint}", headers=headers, **kwargs) as r:
                body = await r.text()
                if r.status in (401, 403) and retry:
                    await self.login()
                    continue
                return r.status, body

    async def setup(self):
        await self.login()
        for _, _, category, path in KINDS.values():
            data = {"category": category, "savePath": path}
            status, _ = await self.request("POST", "torrents/createCategory", data=data)
            if status == 409:
                await self.request("POST", "torrents/editCategory", data=data)

    async def add(self, magnet, category, path):
        data = {"urls": magnet, "category": category, "tags": TAG, "autoTMM": "true"}
        status, body = await self.request("POST", "torrents/add", data=data)
        if body.strip() == "Fails.":
            raise RuntimeError("qBittorrent refused it (is it already added?)")
        if status >= 300:
            raise RuntimeError(f"qBittorrent error {status}: {body.strip()}")

    async def torrents(self, hashes):
        status, body = await self.request("GET", "torrents/info", params={"tag": TAG})
        if status != 200:
            raise RuntimeError(f"qBittorrent error {status}: {body.strip()}")
        # Keyed by the v1 info hash from the magnet link. For hybrid v1+v2 torrents qBittorrent's own
        # ID is the truncated v2 hash instead, so that's kept separately for removing it.
        return {
            (t.get("infohash_v1") or t["hash"]).lower(): Torrent(
                id=t["hash"],
                name=t["name"],
                state=t["state"],
                done=t["progress"] >= 1 and t["state"] in self.FINISHED_STATES,
                failed=t["state"] in self.FAILED_STATES,
                content_path=t["content_path"],
            )
            for t in json.loads(body)
        }

    async def delete(self, info_hash, delete_files):
        await self.request(
            "POST", "torrents/delete", data={"hashes": info_hash, "deleteFiles": "true" if delete_files else "false"}
        )


class Deluge:
    """Deluge through its WebUI's JSON-RPC API (Deluge 2.x)."""

    name = "Deluge"
    FIELDS = ["name", "state", "progress", "save_path", "files"]

    def __init__(self, session):
        self.session = session
        self.cookie = None
        self.labels = False
        self._id = 0

    async def _post(self, method, params):
        self._id += 1
        payload = {"method": method, "params": params, "id": self._id}
        async with self.session.post(f"{TORRENT_URL}/json", json=payload, headers={"Cookie": self.cookie or ""}) as r:
            if 400 <= r.status < 500:  # a real Deluge WebUI answers /json with 200, even for errors
                raise ConfigError(
                    f"{TORRENT_URL} doesn't look like a Deluge WebUI ({r.status} from /json). "
                    "Check TORRENT_URL, and that TORRENT_CLIENT matches the client you run."
                )
            if r.status >= 300:
                raise RuntimeError(f"Deluge WebUI error {r.status}: {(await r.text())[:200]}")
            try:
                return r, await r.json(content_type=None)
            except ValueError:
                raise ConfigError(f"{TORRENT_URL} answered, but not like a Deluge WebUI. Check TORRENT_URL.") from None

    async def call(self, method, *params):
        """Call a Web API method, logging in again once if the session expired."""
        for retry in (True, False):
            _, body = await self._post(method, list(params))
            error = body.get("error")
            if not error:
                return body.get("result")
            if error.get("code") == 1 and retry:  # 1 = not authenticated
                await self.login()
                continue
            message = str(error.get("message", error))
            # Daemon errors arrive wrapped in a Twisted Failure dump; keep just the readable part.
            found = re.search(r"<class '[\w.]+'>: (.+)", message)
            raise RuntimeError(f"Deluge: {(found.group(1) if found else message).strip()}")

    async def login(self):
        r, body = await self._post("auth.login", [TORRENT_PASS])
        if body.get("result") is not True:
            raise ConfigError("Deluge rejected the WebUI password (TORRENT_PASS).")
        sid = r.cookies.get("_session_id")
        if sid:
            self.cookie = f"_session_id={sid.value}"
        await self.connect()

    async def connect(self):
        """The WebUI is only a front end; make sure it's talking to a Deluge daemon."""
        if await self.call("web.connected"):
            return
        hosts = await self.call("web.get_hosts")
        if not hosts:
            raise RuntimeError("Deluge WebUI has no daemon set up in its Connection Manager")
        await self.call("web.connect", hosts[0][0])
        for _ in range(10):
            if await self.call("web.connected"):
                await self.wait_for("core.get_enabled_plugins")
                return
            await asyncio.sleep(1)
        raise RuntimeError("Deluge WebUI couldn't connect to its daemon (check the Connection Manager)")

    async def wait_for(self, method, *params):
        """Call a daemon method, giving a freshly connected WebUI a moment to learn the daemon's methods."""
        for _ in range(20):
            try:
                return await self.call(method, *params)
            except RuntimeError as e:
                if "Unknown method" not in str(e):
                    raise
            await asyncio.sleep(0.5)
        raise RuntimeError(f"Deluge WebUI isn't getting answers from its daemon ({method} unavailable). Is deluged running?")

    async def setup(self):
        await self.login()
        # Labels are just for show in Deluge (save paths are set per torrent), so don't fail without them.
        try:
            if "Label" not in await self.call("core.get_enabled_plugins"):
                await self.call("core.enable_plugin", "Label")
                # The WebUI only learns the plugin's methods when it (re)connects to the daemon.
                await self.call("web.disconnect")
                await self.connect()
            existing = set(await self.wait_for("label.get_labels"))
            for _, _, label, _ in KINDS.values():
                if label not in existing:
                    await self.call("label.add", label)
            self.labels = True
        except Exception as e:
            log.warning("couldn't set up Deluge labels, carrying on without them: %s", e)

    async def add(self, magnet, label, path):
        torrent_id = await self.call("core.add_torrent_magnet", magnet, {"download_location": path})
        if not torrent_id:
            raise RuntimeError("Deluge refused it (is it already added?)")
        if self.labels:
            try:
                await self.call("label.set_torrent", torrent_id, label)
            except Exception as e:
                log.warning("couldn't label %s: %s", torrent_id, e)

    async def torrents(self, hashes):
        if not hashes:
            return {}
        found = await self.call("core.get_torrents_status", {"id": list(hashes)}, self.FIELDS)
        result = {}
        for info_hash, t in found.items():
            files = t.get("files") or []
            # A torrent's files all sit under one top-level name: the single file, or the torrent's folder.
            top = files[0]["path"].split("/")[0] if files else t["name"]
            result[info_hash] = Torrent(
                id=info_hash,
                name=t["name"],
                state=t["state"],
                # Deluge pauses a torrent when it hits its seeding ratio/time limit.
                done=t["progress"] >= 100 and t["state"] == "Paused",
                failed=t["state"] == "Error",
                content_path=f"{t['save_path'].rstrip('/')}/{top}",
            )
        return result

    async def delete(self, info_hash, delete_files):
        await self.call("core.remove_torrent", info_hash, delete_files)


CLIENTS = {"qbittorrent": QBit, "deluge": Deluge}


class Arr:
    """Just enough of the Sonarr v3 API to add a series and import a finished download."""

    def __init__(self, session, kind):
        self.session = session
        cfg = ARRS[kind]
        self.name, self.url, self.key, self.profile = cfg["name"], cfg["url"], cfg["key"], cfg["profile"]

    async def api(self, method, endpoint, **kwargs):
        async with self.session.request(
            method, f"{self.url}/api/v3/{endpoint}", headers={"X-Api-Key": self.key}, **kwargs
        ) as r:
            if r.status >= 400:
                raise RuntimeError(f"{self.name} {endpoint} returned {r.status}: {(await r.text())[:200]}")
            return await r.json(content_type=None)

    async def find_or_add(self, release_name):
        """Return the library series a release belongs to, adding it (without searching) if needed."""
        parsed = await self.api("GET", "parse", params={"title": release_name})
        if parsed.get("series"):
            return parsed["series"]
        term = (parsed.get("parsedEpisodeInfo") or {}).get("seriesTitle") or ""
        if not term:
            raise RuntimeError(f"{self.name} couldn't work out the title from the name")

        results = await self.api("GET", "series/lookup", params={"term": term})
        if not results:
            raise RuntimeError(f"{self.name} found nothing matching '{term}'")
        item = results[0]
        if item.get("id"):
            return item

        profiles = await self.api("GET", "qualityprofile")
        item["qualityProfileId"] = next((p["id"] for p in profiles if p["name"] == self.profile), profiles[0]["id"])
        item["rootFolderPath"] = (await self.api("GET", "rootfolder"))[0]["path"]
        item["monitored"] = True
        # Monitor nothing, so Sonarr doesn't go and grab the rest of the show on its own.
        item["seasonFolder"] = True
        item["addOptions"] = {
            "monitor": "none",
            "searchForMissingEpisodes": False,
            "searchForCutoffUnmetEpisodes": False,
        }
        added = await self.api("POST", "series", json=item)
        for _ in range(24):
            if await self.api("GET", "episode", params={"seriesId": added["id"]}):
                break
            await asyncio.sleep(5)
        log.info("%s: added %s", self.name, added["title"])
        return added

    async def import_path(self, path):
        cmd = await self.api("POST", "command", json={"name": "DownloadedEpisodesScan", "path": path, "importMode": "Move"})
        for _ in range(120):
            await asyncio.sleep(5)
            cmd = await self.api("GET", f"command/{cmd['id']}")
            if cmd["status"] in ("completed", "failed", "aborted", "cancelled"):
                return
        raise RuntimeError(f"{self.name} import timed out")


class KindPicker(discord.ui.View):
    def __init__(self, source, magnet, name):
        super().__init__(timeout=900)
        self.source, self.magnet, self.name = source, magnet, name
        self.message = None
        for kind, (label, emoji, _, _) in KINDS.items():
            button = discord.ui.Button(label=label, emoji=emoji, style=discord.ButtonStyle.primary)
            button.callback = self.picked(kind)
            self.add_item(button)
        cancel = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary)
        cancel.callback = self.cancel
        self.add_item(cancel)

    async def interaction_check(self, interaction):
        if interaction.user.id == self.source.author.id:
            return True
        await interaction.response.send_message("Only the person who posted the link can pick.", ephemeral=True)
        return False

    def picked(self, kind):
        async def callback(interaction):
            label, emoji, category, path = KINDS[kind]
            self.stop()
            try:
                info_hash, _ = magnet_info(self.magnet)
                await downloader.add(self.magnet, category, path)
            except Exception as e:
                await interaction.response.edit_message(content=f"❌ Couldn't add **{self.name}**: {e}", view=None)
                return
            state[info_hash] = {
                "kind": kind,
                "name": self.name,
                "user_id": self.source.author.id,
                "channel_id": self.source.channel.id,
                "message_id": self.source.id,
            }
            save_state()
            log.info("added %s as %s for %s", self.name, kind, self.source.author)
            await interaction.response.edit_message(
                content=f"{emoji} Added **{self.name}** as {label}. I'll ping you when it's done.", view=None
            )

        return callback

    async def cancel(self, interaction):
        self.stop()
        await interaction.response.edit_message(content=f"Cancelled **{self.name}**.", view=None)

    async def on_timeout(self):
        if self.message:
            await self.message.edit(content=f"Timed out waiting for a choice for **{self.name}**.", view=None)


class Bot(discord.Client):
    async def setup_hook(self):
        global downloader, arrs
        session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60))
        downloader = CLIENTS[TORRENT_CLIENT](session)
        # Keep trying rather than crash: after a reboot the torrent client is often still starting.
        while True:
            try:
                await downloader.setup()
                break
            except Exception as e:
                log.error("%s: %s Retrying in %ss.", downloader.name, explain(e), SETUP_RETRY_SECONDS)
                await asyncio.sleep(SETUP_RETRY_SECONDS)
        log.info("connected to %s at %s", downloader.name, TORRENT_URL)
        arrs = {kind: Arr(session, kind) for kind in ARRS}
        poll.start()

    async def on_ready(self):
        log.info("logged in as %s, watching channels %s", self.user, sorted(CHANNEL_IDS))

    async def on_message(self, message):
        if message.author.bot or message.channel.id not in CHANNEL_IDS:
            return
        if ALLOWED_USER_IDS and message.author.id not in ALLOWED_USER_IDS:
            return
        for magnet in dict.fromkeys(MAGNET_RE.findall(message.content)):
            try:
                _, name = magnet_info(magnet)
            except ValueError as e:
                await message.reply(f"❌ {e}")
                continue
            name = discord.utils.escape_markdown(name)
            view = KindPicker(message, magnet, name)
            view.message = await message.reply(f"What is **{name}**?", view=view)


async def notify(entry, text):
    channel = client.get_channel(entry["channel_id"]) or await client.fetch_channel(entry["channel_id"])
    content = f"<@{entry['user_id']}> {text}"
    try:
        original = await channel.fetch_message(entry["message_id"])
        await original.reply(content)
    except discord.NotFound:
        await channel.send(content)


async def finish(info_hash, entry, torrent):
    """Sort a torrent that has finished seeding and return the message to send."""
    kind = entry["kind"]
    label, emoji, _, _ = KINDS.get(kind, _DEFAULT_KINDS[kind])
    name = discord.utils.escape_markdown(torrent.name)
    path = torrent.content_path

    if kind not in arrs:
        await downloader.delete(torrent.id, delete_files=False)
        return f"{emoji} **{name}** is done → `{host_path(path)}`"

    arr = arrs[kind]
    try:
        item = await arr.find_or_add(torrent.name)
        await arr.import_path(path)
        left = leftover_videos(path)
        if left:
            raise RuntimeError(f"{len(left)} video file(s) weren't imported")
    except Exception as e:
        log.exception("%s import failed for %s", arr.name, torrent.name)
        await downloader.delete(torrent.id, delete_files=False)
        return (
            f"⚠️ **{name}** downloaded, but {arr.name} couldn't import it ({e}). "
            f"It's in `{host_path(path)}`; use Manual Import in {arr.name}."
        )
    # The videos were moved into the library; only extras like .nfo and samples remain.
    await downloader.delete(torrent.id, delete_files=True)
    return f"{emoji} **{discord.utils.escape_markdown(item['title'])}** is in the library now."


@tasks.loop(seconds=POLL_SECONDS)
async def poll():
    try:
        torrents = await downloader.torrents(list(state))
    except Exception as e:
        log.warning("couldn't list torrents in %s: %s", downloader.name, explain(e))
        return
    for info_hash, entry in list(state.items()):
        torrent = torrents.get(info_hash)
        if torrent is None:
            if entry.get("seen"):
                log.info("%s was removed outside the bot, forgetting it", entry["name"])
                del state[info_hash]
                save_state()
            continue
        if not entry.get("seen"):
            entry["seen"] = True
            save_state()
        if torrent.failed:
            await notify(entry, f"❌ **{entry['name']}** failed in {downloader.name} ({torrent.state}).")
        elif torrent.done:
            try:
                await notify(entry, await finish(info_hash, entry, torrent))
            except Exception:
                log.exception("couldn't finish %s", entry["name"])
                continue
        else:
            continue
        del state[info_hash]
        save_state()


if TORRENT_CLIENT not in CLIENTS:
    raise SystemExit(f"TORRENT_CLIENT must be one of: {', '.join(CLIENTS)} (got {TORRENT_CLIENT!r}).")
if not CHANNEL_IDS:
    raise SystemExit("Set CHANNEL_IDS to the Discord channel(s) the bot should watch.")
if not KINDS:
    raise SystemExit("Every PATH_* is set to off, so there's nothing to pick from.")

state = load_state()
downloader = None
arrs = {}
intents = discord.Intents.default()
intents.message_content = True
client = Bot(intents=intents)
client.run(DISCORD_TOKEN, log_handler=None)
