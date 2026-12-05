"""magnet-bot: paste a magnet link in Discord, pick what it is, and it goes into qBittorrent or Deluge.

Games, software, books and unsorted downloads land straight in their folders (qBittorrent
categories, or a save path plus label in Deluge). TV is handed to Sonarr (if configured) once
seeding stops, so it gets renamed into your media library.

Everything is set up from the web UI (default port 8585); settings live in /config/settings.json.
"""

import asyncio
import logging
import os
import signal

from aiohttp import web

from engine import Engine, LogBuffer
from settings import Store
from web import WebUI

# Unraid convention (and what binhex containers do): files and folders the bot creates stay writable
# for everyone, so they can be changed over SMB. settings.json is still locked down to 600 on its own.
os.umask(int(os.environ.get("UMASK", "000"), 8))

CONFIG_DIR = os.environ.get("CONFIG_DIR", "/config")
PORT = int(os.environ.get("WEBUI_PORT", "8585"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logs = LogBuffer()
logs.setLevel(logging.INFO)
logging.getLogger().addHandler(logs)
logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
log = logging.getLogger("magnet-bot")


async def main():
    store = Store(CONFIG_DIR)
    engine = Engine(store)
    runner = web.AppRunner(WebUI(store, engine, logs).app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    log.info("web UI on port %s", PORT)
    if not store.data["auth"]["username"]:
        log.info("open the web UI to create a login and finish setup")
    await engine.start()

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    log.info("shutting down")
    await engine.close()
    await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
