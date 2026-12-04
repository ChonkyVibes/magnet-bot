# magnet-bot

A Discord bot for qBittorrent. Paste a magnet link in a channel, click a button to say what it is, and the bot adds it to qBittorrent under a matching category so it lands in the right folder. When the torrent finishes seeding, the bot pings you.

| Button | qBittorrent category | Default save path |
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

## Install on Unraid

Search **magnet-bot** in Community Apps, fill in the token, channel ID and qBittorrent login, and apply.

Not showing up in search yet? Add it directly: Apps tab → gear icon (top right) → **Template Repositories** → paste `https://github.com/ChonkyVibes/magnet-bot` → save. It'll appear in your Apps search immediately, with the same install form.

- The **Data** path must be the same host folder that qBittorrent (and Sonarr) see as `/data`. The bot passes those paths straight to them.
- If qBittorrent/Sonarr are on a custom Docker network, set this container's network to the same one so `http://binhex-qbittorrentvpn:8080` style names resolve. Otherwise use `http://<server-ip>:<port>`.

## Run with Docker

```sh
cp .env.example .env   # fill it in
docker run -d --name magnet-bot --restart unless-stopped \
  --env-file .env \
  -v /path/to/data:/data \
  ghcr.io/chonkyvibes/magnet-bot:latest

Settings

┌───────────────────────────────────┬──────────┬───────────────────────────────────┬──────────────────────────┐
│             Variable              │ Required │              Default              │                          │
├───────────────────────────────────┼──────────┼───────────────────────────────────┼──────────────────────────┤
│ DISCORD_TOKEN                     │ yes      │                                   │ Bot token                │
├───────────────────────────────────┼──────────┼───────────────────────────────────┼──────────────────────────┤
│ CHANNEL_IDS                       │ yes      │                                   │ Channels to watch, comma │
│                                   │          │                                   │  separated               │
├───────────────────────────────────┼──────────┼───────────────────────────────────┼──────────────────────────┤
│ ALLOWED_USER_IDS                  │          │ anyone                            │ Users allowed to add     │
│                                   │          │                                   │ torrents                 │
├───────────────────────────────────┼──────────┼───────────────────────────────────┼──────────────────────────┤
│ QBIT_URL                          │          │ http://binhex-qbittorrentvpn:8080 │                          │
├───────────────────────────────────┼──────────┼───────────────────────────────────┼──────────────────────────┤
│ QBIT_USER / QBIT_PASS             │          │ admin / empty                     │ qBittorrent WebUI login  │
├───────────────────────────────────┼──────────┼───────────────────────────────────┼──────────────────────────┤
│ SONARR_URL                        │          │ http://binhex-sonarr:8989         │                          │
├───────────────────────────────────┼──────────┼───────────────────────────────────┼──────────────────────────┤
│ SONARR_KEY                        │          │ empty (Sonarr off)                │                          │
├───────────────────────────────────┼──────────┼───────────────────────────────────┼──────────────────────────┤
│ SONARR_PROFILE                    │          │ HD - 720p/1080p                   │ Profile for newly added  │
│                                   │          │                                   │ series                   │
├───────────────────────────────────┼──────────┼───────────────────────────────────┼──────────────────────────┤
│ PATH_TV, PATH_GAME,               │          │                                   │ Save path as qBittorrent │
│ PATH_SOFTWARE, PATH_BOOK,         │          │ see table above                   │  sees it, or off to hide │
│ PATH_AUDIOBOOK, PATH_UNSORTED     │          │                                   │  the button              │
├───────────────────────────────────┼──────────┼───────────────────────────────────┼──────────────────────────┤
│ HOST_DATA_PATH                    │          │ /mnt/user/data                    │ Host folder behind       │
│                                   │          │                                   │ /data, only for display  │
├───────────────────────────────────┼──────────┼───────────────────────────────────┼──────────────────────────┤
│ POLL_SECONDS                      │          │ 30                                │                          │
└───────────────────────────────────┴──────────┴───────────────────────────────────┴──────────────────────────┘
