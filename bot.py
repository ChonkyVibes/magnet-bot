"""Discord bot: paste a magnet link, pick what it is, and it goes into qBittorrent.

Games, software, books and unsorted downloads land straight in their folders via
qBittorrent categories. TV is handed to Sonarr (if configured) once seeding stops, so it gets
renamed into your media library.
"""

import asyncio
import base64
import json
import logging
import os
import re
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
QBIT_URL = os.environ.get("QBIT_URL", "http://binhex-qbittorrentvpn:8080").rstrip("/")
QBIT_USER = os.environ.get("QBIT_USER", "admin")
QBIT_PASS = os.environ.get("QBIT_PASS", "")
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
TAG = "magnet-bot"

# kind -> (button label, emoji, qBittorrent category, save path as qBittorrent/Sonarr see it)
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
FINISHED_STATES = {"stoppedUP", "pausedUP"}
FAILED_STATES = {"error", "missingFiles"}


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


class QBit:
    def __init__(self, session):
        self.session = session
        self.cookie = None

    async def login(self):
        async with self.session.post(
            f"{QBIT_URL}/api/v2/auth/login",
            data={"username": QBIT_USER, "password": QBIT_PASS},
            headers={"Referer": QBIT_URL},
        ) as r:
            body = (await r.text()).strip()
            # Older versions answer 200 "Ok.", newer ones 204 with no body.
            if r.status >= 300 or body == "Fails." or not r.cookies:
                raise RuntimeError(f"qBittorrent login failed ({r.status}): {body}")
            sid = next(iter(r.cookies.values()))
            self.cookie = f"{sid.key}={sid.value}"

    async def request(self, method, endpoint, **kwargs):
        """Call the Web API, logging in again once if the session expired. Returns (status, body)."""
        for retry in (True, False):
            headers = {"Referer": QBIT_URL, "Cookie": self.cookie or ""}
            async with self.session.request(method, f"{QBIT_URL}/api/v2/{endpoint}", headers=headers, **kwargs) as r:
                body = await r.text()
                if r.status in (401, 403) and retry:
                    await self.login()
                    continue
                return r.status, body

    async def ensure_categories(self):
        for _, _, category, path in KINDS.values():
            data = {"category": category, "savePath": path}
            status, _ = await self.request("POST", "torrents/createCategory", data=data)
            if status == 409:
                await self.request("POST", "torrents/editCategory", data=data)

    async def add(self, magnet, category):
        data = {"urls": magnet, "category": category, "tags": TAG, "autoTMM": "true"}
        status, body = await self.request("POST", "torrents/add", data=data)
        if body.strip() == "Fails.":
            raise RuntimeError("qBittorrent refused it (is it already added?)")
        if status >= 300:
            raise RuntimeError(f"qBittorrent error {status}: {body.strip()}")

    async def torrents(self):
        status, body = await self.request("GET", "torrents/info", params={"tag": TAG})
        if status != 200:
            raise RuntimeError(f"qBittorrent error {status}: {body.strip()}")
        return {t["hash"]: t for t in json.loads(body)}

    async def delete(self, info_hash, delete_files):
        await self.request(
            "POST", "torrents/delete", data={"hashes": info_hash, "deleteFiles": "true" if delete_files else "false"}
        )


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
            label, emoji, category, _ = KINDS[kind]
            self.stop()
            try:
                info_hash, _ = magnet_info(self.magnet)
                await qbit.add(self.magnet, category)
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
        global qbit, arrs
        session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60))
        qbit = QBit(session)
        await qbit.login()
        await qbit.ensure_categories()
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
    name = discord.utils.escape_markdown(torrent["name"])
    path = torrent["content_path"]

    if kind not in arrs:
        await qbit.delete(info_hash, delete_files=False)
        return f"{emoji} **{name}** is done → `{host_path(path)}`"

    arr = arrs[kind]
    try:
        item = await arr.find_or_add(torrent["name"])
        await arr.import_path(path)
        left = leftover_videos(path)
        if left:
            raise RuntimeError(f"{len(left)} video file(s) weren't imported")
    except Exception as e:
        log.exception("%s import failed for %s", arr.name, torrent["name"])
        await qbit.delete(info_hash, delete_files=False)
        return (
            f"⚠️ **{name}** downloaded, but {arr.name} couldn't import it ({e}). "
            f"It's in `{host_path(path)}`; use Manual Import in {arr.name}."
        )
    # The videos were moved into the library; only extras like .nfo and samples remain.
    await qbit.delete(info_hash, delete_files=True)
    return f"{emoji} **{discord.utils.escape_markdown(item['title'])}** is in the library now."


@tasks.loop(seconds=POLL_SECONDS)
async def poll():
    try:
        torrents = await qbit.torrents()
    except Exception:
        log.exception("couldn't list torrents")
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
        if torrent["state"] in FAILED_STATES:
            await notify(entry, f"❌ **{entry['name']}** failed in qBittorrent ({torrent['state']}).")
        elif torrent["progress"] >= 1 and torrent["state"] in FINISHED_STATES:
            try:
                await notify(entry, await finish(info_hash, entry, torrent))
            except Exception:
                log.exception("couldn't finish %s", entry["name"])
                continue
        else:
            continue
        del state[info_hash]
        save_state()


if not CHANNEL_IDS:
    raise SystemExit("Set CHANNEL_IDS to the Discord channel(s) the bot should watch.")
if not KINDS:
    raise SystemExit("Every PATH_* is set to off, so there's nothing to pick from.")

state = load_state()
qbit = None
arrs = {}
intents = discord.Intents.default()
intents.message_content = True
client = Bot(intents=intents)
client.run(DISCORD_TOKEN, log_handler=None)
