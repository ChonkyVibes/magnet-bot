FROM python:3.12-slim

LABEL org.opencontainers.image.title="magnet-bot" \
      org.opencontainers.image.description="Discord bot: paste a magnet link, pick what it is, and it goes into qBittorrent or Deluge (TV via Sonarr)." \
      org.opencontainers.image.source="https://github.com/ChonkyVibes/magnet-bot" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONUNBUFFERED=1 \
    STATE_FILE=/config/state.json

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py .

# Unraid's nobody:users, so files the bot touches stay owned like the rest of appdata.
USER 99:100
VOLUME /config
CMD ["python", "-u", "bot.py"]
