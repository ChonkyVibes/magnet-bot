"""The bot itself: Discord, the torrent client, Sonarr, the poll loop, history and the log buffer.

Everything is (re)built from the settings by Engine.apply(), which the web UI calls after a save,
so changes take effect without restarting the container.
"""

import asyncio
import base64
import collections
import itertools
import json
import logging
import re
import time
import traceback
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import aiohttp
import discord

from clients import ARRS, CLIENTS, ConfigError, explain

log = logging.getLogger("magnet-bot")

MAGNET_RE = re.compile(r"magnet:\?[^\s<>]+", re.IGNORECASE)
VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".mov", ".wmv"}
HISTORY_LIMIT = 500
SETUP_RETRY_SECONDS = 30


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


def leftover_videos(path):
    p = Path(path)
    files = [p] if p.is_file() else (p.rglob("*") if p.exists() else [])
    return [f for f in files if f.is_file() and f.suffix.lower() in VIDEO_EXTS and "sample" not in f.name.lower()]


def path_problem(path):
    """Why a save path probably won't work, or None. A path the torrent client can use should sit under a
    folder the containers share (normally /data), so it exists or can be created under one the bot sees."""
    if not path.startswith("/"):
        return "Save paths must start with / (e.g. /data/media/games)."
    folder = Path(path)
    while not folder.exists():
        folder = folder.parent
    if str(folder) in ("/", "/mnt"):
        return (
            f"{path} doesn't exist inside the containers. Save paths are folders as your torrent client sees them, "
            "normally under /data (e.g. /data/media/games), not host paths like /mnt/user/..."
        )
    return None


class LogBuffer(logging.Handler):
    """Keeps the last lines of the log for the web UI."""

    def __init__(self, size=2000):
        super().__init__()
        self.lines = collections.deque(maxlen=size)
        self.counter = itertools.count(1)

    def emit(self, record):
        try:
            message = record.getMessage()
            if record.exc_info:
                message += "\n" + "".join(traceback.format_exception(*record.exc_info)).rstrip()
            self.lines.append(
                {"id": next(self.counter), "time": record.created, "level": record.levelname, "name": record.name, "message": message}
            )
        except Exception:
            self.handleError(record)

    def since(self, after):
        return [line for line in self.lines if line["id"] > after]


class JsonFile:
    def __init__(self, path, default):
        self.path = Path(path)
        try:
            self.data = json.loads(self.path.read_text())
        except (FileNotFoundError, ValueError):
            self.data = default

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2))
        tmp.replace(self.path)


class History(JsonFile):
    """Every magnet the bot has handled, newest first."""

    def __init__(self, path):
        super().__init__(path, [])

    def add(self, **entry):
        entry.setdefault("added_at", time.time())
        entry["updated_at"] = entry["added_at"]
        self.data = [e for e in self.data if e.get("hash") != entry["hash"]]
        self.data.insert(0, entry)
        del self.data[HISTORY_LIMIT:]
        self.save()

    def update(self, info_hash, **fields):
        for e in self.data:
            if e.get("hash") == info_hash:
                e.update(fields, updated_at=time.time())
                self.save()
                return


class KindPicker(discord.ui.View):
    def __init__(self, engine, source, magnet, name):
        super().__init__(timeout=900)
        self.engine, self.source, self.magnet, self.name = engine, source, magnet, name
        self.message = None
        for kind, (label, emoji, _, _) in engine.kinds.items():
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
            self.stop()
            if kind not in self.engine.kinds:
                await interaction.response.edit_message(content="That button has been switched off.", view=None)
                return
            label, emoji, _, _ = self.engine.kinds[kind]
            try:
                await self.engine.add(
                    self.magnet,
                    kind,
                    name=self.name,
                    user=self.source.author.display_name,
                    user_id=self.source.author.id,
                    channel_id=self.source.channel.id,
                    channel=getattr(self.source.channel, "name", ""),
                    message_id=self.source.id,
                )
            except Exception as e:
                await interaction.response.edit_message(content=f"❌ Couldn't add **{self.name}**: {e}", view=None)
                return
            await interaction.response.edit_message(
                content=f"{emoji} Added **{self.name}** as {label}. I'll ping you when it's done.", view=None
            )

        return callback

    async def cancel(self, interaction):
        self.stop()
        await interaction.response.edit_message(content=f"Cancelled **{self.name}**.", view=None)

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.edit(content=f"Timed out waiting for a choice for **{self.name}**.", view=None)
            except discord.HTTPException:
                pass


class DiscordBot(discord.Client):
    def __init__(self, engine):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents)
        self.engine = engine

    async def on_ready(self):
        self.engine.discord = {"ok": True, "message": f"Connected as {self.user}"}
        log.info("Discord: logged in as %s, watching channels %s", self.user, self.engine.store.data["channel_ids"])

    async def on_message(self, message):
        s = self.engine.store.data
        if message.author.bot or message.channel.id not in s["channel_ids"]:
            return
        if s["allowed_user_ids"] and message.author.id not in s["allowed_user_ids"]:
            return
        for magnet in dict.fromkeys(MAGNET_RE.findall(message.content)):
            try:
                _, name = magnet_info(magnet)
            except ValueError as e:
                await message.reply(f"❌ {e}")
                continue
            name = discord.utils.escape_markdown(name)
            view = KindPicker(self.engine, message, magnet, name)
            view.message = await message.reply(f"What is **{name}**?", view=view)


class Engine:
    def __init__(self, store):
        self.store = store
        self.state = JsonFile(store.dir / "state.json", {})
        self.history = History(store.dir / "history.json")
        self.session = None
        self.kinds = {}
        self.downloader = None
        self.arrs = {}
        self.client = None
        self.tasks = []
        self.lock = asyncio.Lock()
        self.discord = {"ok": False, "message": "Not started"}
        self.torrent = {"ok": False, "message": "Not started"}
        self.last_torrents = {}

    async def start(self):
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60))
        await self.apply()

    async def close(self):
        await self._stop()
        if self.session:
            await self.session.close()

    async def _stop(self):
        for task in self.tasks:
            task.cancel()
        if self.client and not self.client.is_closed():
            await self.client.close()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks, self.client = [], None

    async def apply(self):
        """(Re)start everything from the current settings."""
        async with self.lock:
            await self._stop()
            s = self.store.data
            self.kinds = self.store.kinds()
            for kind, (label, _, _, path) in self.kinds.items():
                problem = path_problem(path)
                if problem:
                    log.warning("%s save path: %s", label, problem)

            url, user, password = self.store.torrent_login()
            self.downloader = CLIENTS[s["torrent_client"]](self.session, url, user, password, self.kinds)
            self.torrent = {"ok": False, "message": f"Connecting to {self.downloader.name} at {url}..."}
            # TV goes through Sonarr and movies through Radarr, when they have an API key.
            self.arrs = {}
            for kind, cls in ARRS.items():
                app = cls.name.lower()
                if s[f"{app}_key"] and kind in self.kinds:
                    self.arrs[kind] = cls(self.session, s[f"{app}_url"], s[f"{app}_key"], s[f"{app}_profile"])
            self.tasks.append(asyncio.create_task(self._connect_torrent(url)))
            self.tasks.append(asyncio.create_task(self._poll_loop()))

            if not s["discord_token"]:
                self.discord = {"ok": False, "message": "No bot token yet. Add it in Settings."}
            elif not s["channel_ids"]:
                self.discord = {"ok": False, "message": "No channels picked yet. Pick some in Settings."}
            else:
                self.client = DiscordBot(self)
                self.discord = {"ok": False, "message": "Connecting to Discord..."}
                self.tasks.append(asyncio.create_task(self._run_discord(s["discord_token"])))

    async def _connect_torrent(self, url):
        # Keep trying rather than give up: after a reboot the torrent client is often still starting.
        while True:
            try:
                await self.downloader.setup()
                self.torrent = {"ok": True, "message": f"Connected to {self.downloader.name} at {url}"}
                log.info("connected to %s at %s", self.downloader.name, url)
                return
            except asyncio.CancelledError:
                raise
            except Exception as e:
                reason = explain(e, url)
                self.torrent = {"ok": False, "message": reason}
                log.error("%s: %s Retrying in %ss.", self.downloader.name, reason, SETUP_RETRY_SECONDS)
                await asyncio.sleep(SETUP_RETRY_SECONDS)

    async def _run_discord(self, token):
        while True:
            try:
                await self.client.start(token)
                return
            except asyncio.CancelledError:
                raise
            except discord.LoginFailure:
                self.discord = {"ok": False, "message": "Discord rejected the bot token. Reset it in the Developer Portal and paste the new one."}
                log.error("Discord: %s", self.discord["message"])
                return
            except discord.PrivilegedIntentsRequired:
                self.discord = {
                    "ok": False,
                    "message": "Turn on Message Content Intent: Discord Developer Portal > your app > Bot > Privileged Gateway Intents.",
                }
                log.error("Discord: %s", self.discord["message"])
                return
            except Exception as e:
                # Usually the network isn't up yet (e.g. right after a reboot); keep trying.
                if isinstance(e, aiohttp.ClientConnectorError):
                    reason = "can't reach discord.com (is the server online and DNS working?)."
                else:
                    reason = f"{str(e) or type(e).__name__}."
                self.discord = {"ok": False, "message": f"Can't connect to Discord: {reason} Retrying in {SETUP_RETRY_SECONDS}s."}
                log.error("Discord: %s", self.discord["message"])
                await self.client.close()
                await asyncio.sleep(SETUP_RETRY_SECONDS)
                self.client = DiscordBot(self)

    async def add(self, magnet, kind, *, name, user="", user_id=0, channel_id=0, channel="", message_id=0):
        """Add a magnet to the torrent client and start tracking it."""
        label, _, category, path = self.kinds[kind]
        info_hash, _ = magnet_info(magnet)
        if not self.torrent["ok"]:
            raise RuntimeError(f"the torrent client isn't connected ({self.torrent['message']})")
        await self.downloader.add(magnet, category, path)
        self.state.data[info_hash] = {
            "kind": kind,
            "name": name,
            "user_id": user_id,
            "channel_id": channel_id,
            "message_id": message_id,
        }
        self.state.save()
        self.history.add(
            hash=info_hash, name=name, kind=kind, label=label, user=user, user_id=str(user_id),
            channel=channel, status="downloading", path=self.store.host_path(path), note="",
        )
        log.info("added %s as %s for %s", name, kind, user or user_id)

    async def notify(self, entry, text):
        if not self.client or not self.client.is_ready():
            raise RuntimeError("Discord isn't connected, will try again")
        channel = self.client.get_channel(entry["channel_id"]) or await self.client.fetch_channel(entry["channel_id"])
        content = f"<@{entry['user_id']}> {text}"
        try:
            original = await channel.fetch_message(entry["message_id"])
            await original.reply(content)
        except discord.NotFound:
            await channel.send(content)

    async def finish(self, info_hash, entry, torrent):
        """Sort a torrent that has finished seeding. Returns (message for Discord, history fields)."""
        kind = entry["kind"]
        _, emoji, _, _ = self.store.kinds().get(kind) or ("", "✅", "", "")
        name = discord.utils.escape_markdown(torrent.name)
        path = torrent.content_path
        shown = self.store.host_path(path)

        arr = self.arrs.get(kind)
        if not arr:
            await self.downloader.delete(torrent.id, delete_files=False)
            return f"{emoji} **{name}** is done → `{shown}`", {"status": "done", "path": shown}

        try:
            item = await arr.find_or_add(torrent.name)
            await arr.import_path(path)
            left = leftover_videos(path)
            if left:
                raise RuntimeError(f"{len(left)} video file(s) weren't imported")
        except Exception as e:
            log.exception("%s import failed for %s", arr.name, torrent.name)
            await self.downloader.delete(torrent.id, delete_files=False)
            return (
                f"⚠️ **{name}** downloaded, but {arr.name} couldn't import it ({e}). "
                f"It's in `{shown}`; use Manual Import in {arr.name}."
            ), {"status": "import_failed", "path": shown, "note": str(e)}
        # The videos were moved into the library; only extras like .nfo and samples remain.
        await self.downloader.delete(torrent.id, delete_files=True)
        title = item["title"] + (f" ({item['year']})" if kind == "movie" and item.get("year") else "")
        return f"{emoji} **{discord.utils.escape_markdown(title)}** is in the library now.", {
            "status": "imported", "note": f"Imported into {arr.name} as {title}",
        }

    async def _poll_loop(self):
        while True:
            if not self.torrent["ok"]:  # poll as soon as the client connects
                await asyncio.sleep(2)
                continue
            try:
                await self.poll()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("poll failed")
            await asyncio.sleep(max(5, int(self.store.data["poll_seconds"])))

    async def poll(self):
        state = self.state.data
        try:
            torrents = await self.downloader.torrents(list(state))
        except Exception as e:
            log.warning("couldn't list torrents in %s: %s", self.downloader.name, explain(e, self.downloader.url))
            return
        self.last_torrents = torrents
        for info_hash, entry in list(state.items()):
            torrent = torrents.get(info_hash)
            if torrent is None:
                if entry.get("seen"):
                    log.info("%s was removed outside the bot, forgetting it", entry["name"])
                    self.history.update(info_hash, status="removed", note=f"Removed from {self.downloader.name} outside the bot")
                    del state[info_hash]
                    self.state.save()
                continue
            if not entry.get("seen"):
                entry["seen"] = True
                self.state.save()
            if torrent.failed:
                text = f"❌ **{entry['name']}** failed in {self.downloader.name} ({torrent.state})."
                fields = {"status": "failed", "note": f"{self.downloader.name} state: {torrent.state}"}
            elif torrent.done:
                try:
                    text, fields = await self.finish(info_hash, entry, torrent)
                except Exception:
                    log.exception("couldn't finish %s", entry["name"])
                    continue
            else:
                continue
            self.history.update(info_hash, **fields)
            try:
                await self.notify(entry, text)
            except Exception as e:
                log.warning("couldn't ping about %s: %s", entry["name"], e)
            log.info("%s: %s", entry["name"], fields["status"])
            del state[info_hash]
            self.state.save()

    def status(self):
        s = self.store.data
        return {
            "discord": self.discord,
            "torrent": self.torrent,
            "arrs": [arr.name for arr in self.arrs.values()],
            "client": s["torrent_client"],
            "tracking": len(self.state.data),
        }

    def activity(self):
        live = {
            h: {"progress": t.progress, "state": t.state}
            for h, t in self.last_torrents.items()
            if h in self.state.data
        }
        return {"history": self.history.data, "live": live}


async def discord_lookup(session, token):
    """What the settings page needs about a bot token: the bot's name, whether Message Content Intent is on,
    an invite link, and the servers and text channels it can see."""
    headers = {"Authorization": f"Bot {token.strip()}"}
    api = "https://discord.com/api/v10"

    async def get(path):
        async with session.get(api + path, headers=headers) as r:
            if r.status == 401:
                raise ConfigError("Discord rejected that token. Reset it in the Developer Portal (Bot > Reset Token).")
            if r.status >= 400:
                raise RuntimeError(f"Discord {path} returned {r.status}")
            return await r.json()

    me = await get("/users/@me")
    app = await get("/applications/@me")
    flags = app.get("flags", 0)
    # GATEWAY_MESSAGE_CONTENT (1 << 18) or GATEWAY_MESSAGE_CONTENT_LIMITED (1 << 19)
    content_intent = bool(flags & (1 << 18) or flags & (1 << 19))
    guilds = []
    for g in await get("/users/@me/guilds"):
        try:
            channels = await get(f"/guilds/{g['id']}/channels")
        except RuntimeError:
            channels = []
        categories = {c["id"]: c["name"] for c in channels if c["type"] == 4}
        text = sorted((c for c in channels if c["type"] in (0, 5)), key=lambda c: (c.get("position", 0), c["name"]))
        guilds.append(
            {
                "id": g["id"],
                "name": g["name"],
                "channels": [{"id": c["id"], "name": c["name"], "category": categories.get(c.get("parent_id"), "")} for c in text],
            }
        )
    # View Channels + Send Messages + Read Message History
    invite = f"https://discord.com/oauth2/authorize?client_id={app['id']}&scope=bot&permissions=68608"
    return {
        "bot": f"{me['username']}" + (f"#{me['discriminator']}" if me.get("discriminator") not in (None, "0") else ""),
        "content_intent": content_intent,
        "invite": invite,
        "guilds": guilds,
    }
