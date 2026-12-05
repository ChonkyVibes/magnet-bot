"""Settings, kept in /config/settings.json and edited from the web UI.

On first start the file is seeded from environment variables (the old Unraid template fields),
so existing installs carry their setup over. After that the file is the source of truth.
"""

import copy
import hashlib
import hmac
import json
import os
import secrets
from pathlib import Path

# kind -> (button label, emoji, qBittorrent category / Deluge label, default save path as the torrent client sees it)
KINDS = {
    "tv": ("TV", "📺", "bot-tv", "/data/downloads/bot/tv"),
    "movie": ("Movie", "🎬", "bot-movies", "/data/downloads/bot/movies"),
    "game": ("Game", "🎮", "bot-games", "/data/media/games"),
    "software": ("Software", "💾", "bot-software", "/data/media/software"),
    "book": ("Book", "📚", "bot-books", "/data/media/books"),
    "audiobook": ("Audiobook", "🎧", "bot-audiobooks", "/data/media/audiobook"),
    "unsorted": ("Unsorted", "📦", "bot-unsorted", "/data/media/unsorted"),
}

# client -> (WebUI URL, username, password) used when a field is left empty
CLIENT_DEFAULTS = {
    "qbittorrent": ("http://binhex-qbittorrentvpn:8080", "admin", ""),
    "deluge": ("http://binhex-delugevpn:8112", "", "deluge"),
}

SECRET_FIELDS = ("discord_token", "torrent_pass", "sonarr_key", "radarr_key")

DEFAULTS = {
    "discord_token": "",
    "channel_ids": [],
    "allowed_user_ids": [],
    "torrent_client": "qbittorrent",
    "torrent_url": "",
    "torrent_user": "",
    "torrent_pass": "",
    "sonarr_url": "http://binhex-sonarr:8989",
    "sonarr_key": "",
    "sonarr_profile": "HD - 720p/1080p",
    "radarr_url": "http://binhex-radarr:7878",
    "radarr_key": "",
    "radarr_profile": "HD - 720p/1080p",
    "host_data_path": "/mnt/user/data",
    "paths": {kind: default for kind, (_, _, _, default) in KINDS.items()},
    "poll_seconds": 30,
    "auth": {"username": "", "password_hash": "", "local_bypass": False},
}


def _ids(text):
    return [int(x) for x in str(text).replace(" ", ",").split(",") if x.strip().isdigit()]


def from_env(env=os.environ):
    """Build settings from the environment variables older versions were configured with."""
    s = copy.deepcopy(DEFAULTS)

    def get(*names):
        for name in names:
            value = env.get(name, "")
            if value.strip():
                return value
        return ""

    client = get("TORRENT_CLIENT").strip().lower() or "qbittorrent"
    legacy = {"qbittorrent": "QBIT", "deluge": "DELUGE"}.get(client, "")
    s.update(
        discord_token=get("DISCORD_TOKEN").strip(),
        channel_ids=_ids(get("CHANNEL_IDS")),
        allowed_user_ids=_ids(get("ALLOWED_USER_IDS")),
        torrent_client=client if client in CLIENT_DEFAULTS else "qbittorrent",
        torrent_url=get("TORRENT_URL", f"{legacy}_URL").strip(),
        torrent_user=get("TORRENT_USER", f"{legacy}_USER"),
        torrent_pass=get("TORRENT_PASS", f"{legacy}_PASS"),
        sonarr_url=get("SONARR_URL").strip() or s["sonarr_url"],
        sonarr_key=get("SONARR_KEY").strip(),
        sonarr_profile=get("SONARR_PROFILE") or s["sonarr_profile"],
        radarr_url=get("RADARR_URL").strip() or s["radarr_url"],
        radarr_key=get("RADARR_KEY").strip(),
        radarr_profile=get("RADARR_PROFILE") or s["radarr_profile"],
        host_data_path=get("HOST_DATA_PATH").strip() or s["host_data_path"],
    )
    for kind in KINDS:
        value = get(f"PATH_{kind.upper()}").strip()
        if value:
            s["paths"][kind] = value
    if get("POLL_SECONDS").strip().isdigit():
        s["poll_seconds"] = int(get("POLL_SECONDS"))
    return s


def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200_000).hex()
    return f"pbkdf2_sha256${salt}${digest}"


def check_password(password, stored):
    try:
        _, salt, digest = stored.split("$")
    except ValueError:
        return False
    return hmac.compare_digest(hash_password(password, salt).split("$")[2], digest)


class Store:
    def __init__(self, config_dir):
        self.dir = Path(config_dir)
        self.file = self.dir / "settings.json"
        self.data = self._load()

    def _load(self):
        if self.file.exists():
            saved = json.loads(self.file.read_text())
            data = copy.deepcopy(DEFAULTS)
            data.update({k: v for k, v in saved.items() if k not in ("paths", "auth")})
            data["paths"].update(saved.get("paths", {}))
            data["auth"].update(saved.get("auth", {}))
            data["secret"] = saved.get("secret") or secrets.token_hex(32)
        else:
            data = from_env()
            data["secret"] = secrets.token_hex(32)
        # Forgot the web UI login? Create an empty file called reset-login in /config and restart.
        reset = self.dir / "reset-login"
        if reset.exists():
            data["auth"] = copy.deepcopy(DEFAULTS["auth"])
            reset.unlink(missing_ok=True)
        self.data = data
        self.save()
        return data

    def save(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2))
        os.chmod(tmp, 0o600)
        tmp.replace(self.file)

    # Resolved values, with the per-client defaults filled in.
    @property
    def client(self):
        return self.data["torrent_client"]

    def torrent_login(self, data=None):
        data = data or self.data
        url, user, password = CLIENT_DEFAULTS.get(data["torrent_client"], ("", "", ""))
        return (
            (data.get("torrent_url") or "").strip().rstrip("/") or url,
            data.get("torrent_user") or user,
            data.get("torrent_pass") or password,
        )

    def kinds(self):
        """kind -> (label, emoji, category, save path) for the buttons that are switched on."""
        result = {}
        for kind, (label, emoji, category, default) in KINDS.items():
            path = (self.data["paths"].get(kind) or default).strip()
            if path.lower() != "off":
                result[kind] = (label, emoji, category, path.rstrip("/") or "/")
        return result

    def host_path(self, path):
        """Translate a path under /data to where it lives on the Unraid host, for display."""
        host = self.data["host_data_path"].rstrip("/")
        inside = path == "/data" or path.startswith("/data/")
        return host + path[len("/data"):] if host and inside else path
