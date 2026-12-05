"""Talking to the torrent clients (qBittorrent, Deluge) and Sonarr."""

import asyncio
import json
import logging
import re
import ssl
from dataclasses import dataclass

import aiohttp

log = logging.getLogger("magnet-bot")
TAG = "magnet-bot"


class ConfigError(RuntimeError):
    """A problem with the settings (wrong URL, client or login) rather than a hiccup worth a traceback."""


def explain(e, url=""):
    """One line a person can act on, for errors talking to the torrent client or Sonarr."""
    if isinstance(e, ConfigError):
        return str(e)
    where = url or "that address"
    if isinstance(e, aiohttp.ClientConnectorError):
        # A plain-HTTP WebUI hangs up on an HTTPS handshake, which shows up as a reset or an SSL error.
        if url.startswith("https://") and (
            isinstance(e, aiohttp.ClientSSLError) or isinstance(e.os_error, (ConnectionResetError, ssl.SSLError))
        ):
            return f"couldn't do HTTPS with {where}. If the WebUI doesn't have HTTPS turned on, use http:// instead."
        return (
            f"can't reach {where} ({e.os_error or e}). Check the address and port, that it's running, "
            "and that both containers can see each other (same Docker network, or use the server's IP)."
        )
    if isinstance(e, aiohttp.ClientSSLError):
        return f"HTTPS problem with {where}: {e}. If the WebUI doesn't have HTTPS turned on, use http:// instead."
    if isinstance(e, (asyncio.TimeoutError, aiohttp.ServerTimeoutError)):
        return f"{where} didn't answer in time. Check the address and that it's running."
    if isinstance(e, aiohttp.InvalidURL):
        return f"'{where}' isn't a valid address. It should look like http://192.168.1.2:8080"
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
    progress: float  # 0..1


class QBit:
    name = "qBittorrent"
    FINISHED_STATES = {"stoppedUP", "pausedUP"}
    FAILED_STATES = {"error", "missingFiles"}

    def __init__(self, session, url, user, password, kinds):
        self.session, self.url, self.user, self.password, self.kinds = session, url, user, password, kinds
        self.cookie = None

    async def login(self):
        async with self.session.post(
            f"{self.url}/api/v2/auth/login",
            data={"username": self.user, "password": self.password},
            headers={"Referer": self.url},
        ) as r:
            body = (await r.text()).strip()
            if r.status == 404:
                raise ConfigError(
                    f"{self.url} doesn't look like a qBittorrent WebUI (no login page there). "
                    "Check the address, and that the client type matches what you run."
                )
            if r.status == 403:
                raise ConfigError(
                    "qBittorrent refused the login (403). Too many failed logins get this IP banned for a while; "
                    "check the username and password and try again later."
                )
            # Older versions answer 200 "Ok.", newer ones 204 with no body.
            if body == "Fails." or r.status == 401:
                raise ConfigError("qBittorrent rejected the username or password.")
            if r.status >= 300 or not r.cookies:
                raise ConfigError(f"qBittorrent login failed ({r.status}): {body[:200]}")
            sid = next(iter(r.cookies.values()))
            self.cookie = f"{sid.key}={sid.value}"

    async def request(self, method, endpoint, **kwargs):
        """Call the Web API, logging in again once if the session expired. Returns (status, body)."""
        for retry in (True, False):
            headers = {"Referer": self.url, "Cookie": self.cookie or ""}
            async with self.session.request(method, f"{self.url}/api/v2/{endpoint}", headers=headers, **kwargs) as r:
                body = await r.text()
                if r.status in (401, 403) and retry:
                    await self.login()
                    continue
                return r.status, body

    async def info(self):
        """Log in and return what the settings page shows after a successful test."""
        await self.login()
        _, version = await self.request("GET", "app/version")
        _, save_path = await self.request("GET", "app/defaultSavePath")
        return {"version": version.strip(), "default_save_path": save_path.strip()}

    async def setup(self):
        await self.login()
        for _, _, category, path in self.kinds.values():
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
                progress=float(t["progress"]),
            )
            for t in json.loads(body)
        }

    async def delete(self, torrent_id, delete_files):
        await self.request(
            "POST", "torrents/delete", data={"hashes": torrent_id, "deleteFiles": "true" if delete_files else "false"}
        )


class Deluge:
    """Deluge through its WebUI's JSON-RPC API (Deluge 2.x)."""

    name = "Deluge"
    FIELDS = ["name", "state", "progress", "save_path", "files"]

    def __init__(self, session, url, user, password, kinds):
        self.session, self.url, self.password, self.kinds = session, url, password, kinds
        self.cookie = None
        self.labels = False
        self._id = 0

    async def _post(self, method, params):
        self._id += 1
        payload = {"method": method, "params": params, "id": self._id}
        async with self.session.post(f"{self.url}/json", json=payload, headers={"Cookie": self.cookie or ""}) as r:
            if 400 <= r.status < 500:  # a real Deluge WebUI answers /json with 200, even for errors
                raise ConfigError(
                    f"{self.url} doesn't look like a Deluge WebUI ({r.status} from /json). "
                    "Check the address, and that the client type matches what you run."
                )
            if r.status >= 300:
                raise RuntimeError(f"Deluge WebUI error {r.status}: {(await r.text())[:200]}")
            try:
                return r, await r.json(content_type=None)
            except ValueError:
                raise ConfigError(f"{self.url} answered, but not like a Deluge WebUI. Check the address.") from None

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
        r, body = await self._post("auth.login", [self.password])
        if body.get("result") is not True:
            raise ConfigError("Deluge rejected the WebUI password.")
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
            raise ConfigError("Deluge WebUI has no daemon set up in its Connection Manager")
        await self.call("web.connect", hosts[0][0])
        for _ in range(10):
            if await self.call("web.connected"):
                await self.wait_for("core.get_enabled_plugins")
                return
            await asyncio.sleep(1)
        raise ConfigError("Deluge WebUI couldn't connect to its daemon (check its Connection Manager)")

    async def wait_for(self, method, *params):
        """Call a daemon method, giving a freshly connected WebUI a moment to learn the daemon's methods."""
        for _ in range(20):
            try:
                return await self.call(method, *params)
            except RuntimeError as e:
                if "Unknown method" not in str(e):
                    raise
            await asyncio.sleep(0.5)
        raise ConfigError(f"Deluge WebUI isn't getting answers from its daemon ({method} unavailable). Is deluged running?")

    async def info(self):
        await self.login()
        version = await self.wait_for("daemon.get_version")
        save_path = await self.call("core.get_config_value", "download_location")
        return {"version": version, "default_save_path": save_path}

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
            for _, _, label, _ in self.kinds.values():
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
                progress=float(t["progress"]) / 100,
            )
        return result

    async def delete(self, torrent_id, delete_files):
        await self.call("core.remove_torrent", torrent_id, delete_files)


CLIENTS = {"qbittorrent": QBit, "deluge": Deluge}


class Arr:
    """What Sonarr and Radarr share: the v3 API, a connection test and importing a finished download."""

    name = ""
    scan_command = ""

    def __init__(self, session, url, key, profile):
        self.session, self.url, self.key, self.profile = session, url.rstrip("/"), key, profile

    async def api(self, method, endpoint, **kwargs):
        async with self.session.request(
            method, f"{self.url}/api/v3/{endpoint}", headers={"X-Api-Key": self.key}, **kwargs
        ) as r:
            if r.status == 401:
                raise ConfigError(f"{self.name} rejected the API key.")
            if r.status >= 400:
                raise RuntimeError(f"{self.name} {endpoint} returned {r.status}: {(await r.text())[:200]}")
            return await r.json(content_type=None)

    async def info(self):
        status = await self.api("GET", "system/status")
        if not isinstance(status, dict) or "version" not in status:
            raise ConfigError(f"{self.url} doesn't look like {self.name}.")
        if status.get("appName") and status["appName"] != self.name:
            raise ConfigError(f"{self.url} is {status['appName']}, not {self.name}.")
        profiles = await self.api("GET", "qualityprofile")
        roots = await self.api("GET", "rootfolder")
        return {
            "version": status["version"],
            "profiles": [p["name"] for p in profiles],
            "root_folders": [r["path"] for r in roots],
        }

    async def _profile_and_root(self):
        profiles = await self.api("GET", "qualityprofile")
        roots = await self.api("GET", "rootfolder")
        if not roots:
            raise RuntimeError(f"{self.name} has no root folder set up")
        profile = next((p["id"] for p in profiles if p["name"] == self.profile), profiles[0]["id"])
        return profile, roots[0]["path"]

    async def import_path(self, path):
        cmd = await self.api("POST", "command", json={"name": self.scan_command, "path": path, "importMode": "Move"})
        for _ in range(120):
            await asyncio.sleep(5)
            cmd = await self.api("GET", f"command/{cmd['id']}")
            if cmd["status"] in ("completed", "failed", "aborted", "cancelled"):
                return
        raise RuntimeError(f"{self.name} import timed out")


class Sonarr(Arr):
    name = "Sonarr"
    scan_command = "DownloadedEpisodesScan"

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

        item["qualityProfileId"], item["rootFolderPath"] = await self._profile_and_root()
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


class Radarr(Arr):
    name = "Radarr"
    scan_command = "DownloadedMoviesScan"

    async def find_or_add(self, release_name):
        """Return the library movie a release belongs to, adding it (without searching) if needed."""
        parsed = await self.api("GET", "parse", params={"title": release_name})
        if parsed.get("movie"):
            return parsed["movie"]
        info = parsed.get("parsedMovieInfo") or {}
        title = (info.get("movieTitles") or [info.get("movieTitle") or ""])[0]
        if not title:
            raise RuntimeError(f"{self.name} couldn't work out the title from the name")
        year = info.get("year") or 0
        results = await self.api("GET", "movie/lookup", params={"term": f"{title} {year}" if year else title})
        if not results:
            raise RuntimeError(f"{self.name} found nothing matching '{title}'")
        item = next((m for m in results if year and m.get("year") == year), results[0])
        if item.get("id"):
            return item

        item["qualityProfileId"], item["rootFolderPath"] = await self._profile_and_root()
        item["monitored"] = True
        item["minimumAvailability"] = "released"
        # Don't go searching: the bot already has the file.
        item["addOptions"] = {"searchForMovie": False}
        added = await self.api("POST", "movie", json=item)
        log.info("%s: added %s (%s)", self.name, added["title"], added.get("year"))
        return added


ARRS = {"tv": Sonarr, "movie": Radarr}
