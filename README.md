# magnet-bot

A Discord bot for qBittorrent or Deluge. Paste a magnet link in a channel, click a button to say what it is, and the bot adds it to your torrent client with a matching save path so it lands in the right folder. When the torrent finishes seeding, the bot pings you.

| Button | qBittorrent category / Deluge label | Default save path |
|---|---|---|
| 📺 TV | `bot-tv` | `/data/downloads/bot/tv` (then imported by Sonarr) |
| 🎮 Game | `bot-games` | `/data/media/games` |
| 💾 Software | `bot-software` | `/data/media/software` |
| 📚 Book | `bot-books` | `/data/media/books` |
| 🎧 Audiobook | `bot-audiobooks` | `/data/media/audiobook` |
| 📦 Unsorted | `bot-unsorted` | `/data/media/unsorted` |

With a Sonarr API key set, finished TV torrents are handed to Sonarr, which adds the series if needed (unmonitored, no searching) and imports the episodes into your library.

## Discord setup

1. Create an application at <https://discord.com/developers/applications>, open **Bot**, reset and copy the token.
2. On the same page, turn on **Message Content Intent**.
3. Under **OAuth2 > URL Generator**, tick `bot`, then the permissions *View Channels*, *Send Messages* and *Read Message History*. Open the URL and invite the bot to your server.
4. In Discord, turn on Developer Mode (Settings > Advanced), then right-click the channel and choose **Copy Channel ID**.

## Torrent client setup

The bot knows a torrent is done when your client stops seeding it, so set a seeding limit (ratio and/or time) that **pauses/stops** the torrent. If the client removes torrents at the limit instead, the bot never gets to ping you.

- **qBittorrent:** WebUI on. Options > BitTorrent > Seeding Limits, with the action set to *Stop* (or *Pause* on older versions). The bot creates its categories itself.
- **Deluge 2.x:** WebUI on, connected to its daemon. Preferences > Queue > Seeding Rotation, tick *Share Ratio Reached* and leave *Remove torrent* unticked so it pauses instead. The bot switches on the Label plugin and creates its labels itself; save paths are set on each torrent, so labels are just for show.

## Install on Unraid

Search **magnet-bot** in Community Apps, fill in the Discord token and channel ID, pick your torrent client, fill in its URL and login, and apply. All configuration lives in the template form; there's no `.env` file to deal with on Unraid.

Not showing up in search yet? Add it directly: Apps tab → gear icon (top right) → **Template Repositories** → paste `https://github.com/ChonkyVibes/magnet-bot` → save. It'll appear in your Apps search immediately, with the same install form.

- Set up the paths as below. This is the step people get wrong.
- If your torrent client/Sonarr are on a custom Docker network, set this container's network to the same one so `http://binhex-qbittorrentvpn:8080` style names resolve. Otherwise use `http://<server-ip>:<port>`.

## Paths

The bot hands each save path **straight to your torrent client**, so it has to be the path *as the torrent client sees it inside its container*, not the Unraid host path.

Open your torrent client's container settings and find its `/data` mapping, e.g. **host `/mnt/user/data` → container `/data`** (the binhex and TRaSH-guides default). Then set magnet-bot up like this:

| Setting | Value | Why |
|---|---|---|
| Data | host `/mnt/user/data` → container `/data` | Same files as the torrent client, at the same paths |
| Host data path | `/mnt/user/data` | Only for showing friendly paths in Discord |
| Save paths | `/data/media/games`, `/data/media/unsorted`, … | What the torrent client will save to |
| TV save path (with Sonarr) | `/data/downloads/bot/tv` | A downloads folder, not your TV library; Sonarr moves it into the library |

Common mistakes:

- **Save paths like `/mnt/user/data/media/games`.** That folder doesn't exist inside the torrent client's container, so the download never gets moved out of the client's incomplete folder. The bot warns about this in its log at startup.
- **Sonarr can't see the files.** Sonarr needs the same host folder mapped to `/data` too. If Sonarr runs on another machine, leave the Sonarr key empty and TV works like the other buttons.

The bot only creates and edits its own `bot-*` categories (qBittorrent) or labels (Deluge), so the categories Radarr/Sonarr/Seerr use are left alone.

## Run with Docker (without Unraid)

Put the settings below in an env file (`.env.example` is a starting point) and hand it to Docker:

```sh
cp .env.example .env   # fill it in
docker run -d --name magnet-bot --restart unless-stopped \
  --env-file .env \
  -v /path/to/data:/data \
  -v /path/to/config:/config \
  ghcr.io/chonkyvibes/magnet-bot:latest
```

## Settings

| Variable | Required | Default | |
|---|---|---|---|
| `DISCORD_TOKEN` | yes | | Bot token |
| `CHANNEL_IDS` | yes | | Channels to watch, comma separated |
| `ALLOWED_USER_IDS` | | anyone | Users allowed to add torrents |
| `TORRENT_CLIENT` | | `qbittorrent` | `qbittorrent` or `deluge` |
| `TORRENT_URL` | | `http://binhex-qbittorrentvpn:8080` (qBittorrent), `http://binhex-delugevpn:8112` (Deluge) | Torrent client WebUI address |
| `TORRENT_USER` | | `admin` | WebUI username (qBittorrent only) |
| `TORRENT_PASS` | | empty (qBittorrent), `deluge` (Deluge) | WebUI password |
| `SONARR_URL` | | `http://binhex-sonarr:8989` | |
| `SONARR_KEY` | | empty (Sonarr off) | |
| `SONARR_PROFILE` | | `HD - 720p/1080p` | Profile for newly added series |
| `PATH_TV`, `PATH_GAME`, `PATH_SOFTWARE`, `PATH_BOOK`, `PATH_AUDIOBOOK`, `PATH_UNSORTED` | | see table above | Save path as your torrent client sees it (see [Paths](#paths)), or `off` to hide the button |
| `HOST_DATA_PATH` | | `/mnt/user/data` | Host folder behind `/data`, only for display |
| `POLL_SECONDS` | | `30` | |

The older `QBIT_URL` / `QBIT_USER` / `QBIT_PASS` and `DELUGE_URL` / `DELUGE_PASS` names still work; `TORRENT_*` wins when both are set.
