FROM python:3.12-slim

LABEL org.opencontainers.image.title="magnet-bot" \
      org.opencontainers.image.description="Discord bot: paste a magnet link, pick what it is, and it goes into qBittorrent or Deluge (TV via Sonarr)." \
      org.opencontainers.image.source="https://github.com/ChonkyVibes/magnet-bot" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONUNBUFFERED=1 \
    CONFIG_DIR=/config \
    WEBUI_PORT=8585

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py ./
COPY web ./web

# Unraid's nobody:users, so files the bot touches stay owned like the rest of appdata.
USER 99:100
VOLUME /config
EXPOSE 8585
CMD ["python", "-u", "bot.py"]
