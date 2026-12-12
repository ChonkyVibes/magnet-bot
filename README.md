# magnet-bot

A Discord bot for qBittorrent or Deluge. Paste a magnet link in a channel, click a button to say what it is, and the bot adds it to your torrent client with a matching save path so it lands in the right folder. When the torrent finishes seeding, the bot pings you. Everything is set up from a web UI, which also shows every download and the live log.

| Button | qBittorrent category / Deluge label | Default save path |
|---|---|---|
| 📺 TV | `bot-tv` | `/data/downloads/bot/tv` (then imported by Sonarr) |
| 🎬 Movie | `bot-movies` | `/data/downloads/bot/movies` (then imported by Radarr) |
| 🎮 Game | `bot-games` | `/data/media/games` |
| 💾 Software | `bot-software` | `/data/media/software` |
| 📚 Book | `bot-books` | `/data/media/books` |
| 🎧 Audiobook | `bot-audiobooks` | `/data/media/audiobook` |
| 📦 Unsorted | `bot-unsorted` | `/data/media/unsorted` |

With a Sonarr API key set, finished TV torrents are handed to Sonarr, which adds the series if needed (no episodes monitored, no searching) and imports the episodes into your library. With a Radarr API key, the Movie button does the same through Radarr (adds the movie without searching, then imports it). Without a key, TV and Movie work like the other buttons.

## Install on Unraid

1. Search **magnet-bot** in Community Apps.
2. Set **Data** to the same host folder your torrent client has mapped to `/data` (usually `/mnt/user/data`). Apply.
3. Open the **WebUI** (right-click the container → WebUI, or `http://<server-ip>:8585`). Create a login, then set everything up in **Settings**: each section has a test button, and folders have a browser.

Not showing up in search yet? Add it directly: Apps tab → gear icon (top right) → **Template Repositories** → paste `https://github.com/ChonkyVibes/magnet-bot` → save.

If your torrent client/Sonarr are on a custom Docker network, put magnet-bot on the same one so `http://binhex-qbittorrentvpn:8080` style names resolve. Otherwise use `http://<server-ip>:<port>`.

**Upgrading from an older version?** Your old template settings (token, channels, client, paths…) are copied into the web UI on first start, so the bot keeps working. If the container's Edit page doesn't show the **WebUI port**, add a port `8585` → `8585` yourself. After that the old variables can be removed from the template; the web UI is the source of truth.

## The web UI

- **Activity:** every magnet the bot has handled: who posted it, what they picked, progress, where it landed, and whether Sonarr imported it.
- **Settings:**
  - **Discord:** paste the bot token and press *Check*. It shows the bot's name, warns if Message Content Intent is off, gives you an invite link, and lists your servers' channels as checkboxes.
  - **Torrent client:** qBittorrent or Deluge, with a *Test connection* button that also tells you where the client saves by default (which is how it sees its folders).
  - **Folders:** a save path per button with a folder browser, an on/off switch per button, and a warning when a path won't work.
  - **Sonarr / Radarr:** optional, each with a *Test* button that fills in the quality profiles and shows the library folders.
  - **Web UI login:** change the login, or skip it on your LAN/Tailscale.
- **Logs:** the bot's live log.

Saving applies straight away; no container restart.

**Forgot the login?** Create an empty file called `reset-login` in magnet-bot's appdata folder (`/mnt/user/appdata/magnet-bot`) and restart the container. You'll be asked to create a new one.

Keep the web UI on your LAN or Tailscale; don't port-forward it. If you do put it behind a reverse proxy or Cloudflare, the "skip login on my local network" option is ignored for proxied requests (they always need the login), and after 5 wrong logins an IP is locked out for 15 minutes.

## Discord setup

1. Create an application at <https://discord.com/developers/applications>, open **Bot**, reset and copy the token.
2. On the same page, turn on **Message Content Intent**.
3. Paste the token into magnet-bot's Settings and press *Check*. Use *Add the bot to a server*, then tick the channels it should watch.

## Torrent client setup

The bot knows a torrent is done when your client stops seeding it, so set a seeding limit (ratio and/or time) that **pauses/stops** the torrent. If the client removes torrents at the limit instead, the bot never gets to ping you.

- **qBittorrent:** WebUI on. Options > BitTorrent > Seeding Limits, with the action set to *Stop* (or *Pause* on older versions). The bot creates its categories itself.
- **Deluge 2.x:** WebUI on, connected to its daemon. Preferences > Queue > Seeding Rotation, tick *Share Ratio Reached* and leave *Remove torrent* unticked so it pauses instead. The bot switches on the Label plugin and creates its labels itself; save paths are set on each torrent, so labels are just for show.

## Paths

The bot hands each save path **straight to your torrent client**, so it has to be the path *as the torrent client sees it inside its container*, not the Unraid host path.

Open your torrent client's container settings and find its `/data` mapping, e.g. **host `/mnt/user/data` → container `/data`** (the binhex and TRaSH-guides default). Then:

| Setting | Value | Why |
|---|---|---|
| Data (container setting) | host `/mnt/user/data` → container `/data` | Same files as the torrent client, at the same paths |
| Host folder behind /data (web UI) | `/mnt/user/data` | Only for showing friendly paths |
| Save paths (web UI) | `/data/media/games`, `/data/media/unsorted`, … | What the torrent client will save to |
| TV / Movie save paths, with Sonarr / Radarr (web UI) | `/data/downloads/bot/tv`, `/data/downloads/bot/movies` | Downloads folders, not your libraries; Sonarr/Radarr move them into the library |

Common mistakes:

- **Save paths like `/mnt/user/data/media/games`.** That folder doesn't exist inside the torrent client's container, so the download never gets moved out of the client's incomplete folder. The web UI warns about this next to the path.
- **Sonarr/Radarr can't see the files.** They need the same host folder mapped to `/data` too. If one runs on another machine, leave its key empty and that button works like the others.

The bot only creates and edits its own `bot-*` categories (qBittorrent) or labels (Deluge), so the categories Radarr/Sonarr/Seerr use are left alone.

## Run with Docker (without Unraid)

```sh
docker run -d --name magnet-bot --restart unless-stopped \
  -p 8585:8585 \
  -v /path/to/data:/data \
  -v /path/to/config:/config \
  ghcr.io/chonkyvibes/magnet-bot:latest
```

Then open `http://<host>:8585` and set it up there.

### Environment variables (optional)

Only read on the **first start**, to fill in the web UI's settings (handy for scripted installs and for upgrades from older versions). After that, `/config/settings.json` is the source of truth. `.env.example` lists them: `DISCORD_TOKEN`, `CHANNEL_IDS`, `ALLOWED_USER_IDS`, `TORRENT_CLIENT`, `TORRENT_URL`, `TORRENT_USER`, `TORRENT_PASS` (or the older `QBIT_*` / `DELUGE_*` names), `SONARR_URL`, `SONARR_KEY`, `SONARR_PROFILE`, `RADARR_URL`, `RADARR_KEY`, `RADARR_PROFILE`, `PATH_TV`, `PATH_MOVIE` … `PATH_UNSORTED`, `HOST_DATA_PATH`, `POLL_SECONDS`.

`WEBUI_PORT` (default `8585`) is read on every start.
