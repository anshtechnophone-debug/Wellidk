# Self-hosted QuotLy renderer

XYRON uses the upstream LyoSU/quote-api renderer locally. The API is pinned to
a reviewed commit, bound only to loopback, and receives the same Telegram bot
token through the private environment file so it can resolve Telegram file IDs.

## Requirements

- Debian 12 or Ubuntu
- Docker Engine with the Docker Compose v2 plugin
- At least 2 GB RAM; 4 GB is safer for the native-module build
- Several GB of free disk space for the Node build stage, fonts, FFmpeg and Docker layers
- `/etc/xyron/xyron.env` must contain the existing private `BOT_TOKEN`

## Install and start

Run from the XYRON checkout:

```bash
docker compose --env-file /etc/xyron/xyron.env -f deploy/quote-api.compose.yaml build
docker compose --env-file /etc/xyron/xyron.env -f deploy/quote-api.compose.yaml up -d
docker compose --env-file /etc/xyron/xyron.env -f deploy/quote-api.compose.yaml ps
curl -fsS http://127.0.0.1:3000/health
```

Only BOT_TOKEN is passed into the renderer container; other XYRON secrets remain outside it. The pinned upstream Dockerfile compiles native canvas/sharp modules and installs
Noto font packs plus FFmpeg. After a successful build, reclaim intermediate build
cache if disk space is tight:

```bash
docker builder prune -af
```

The image is built from the pinned upstream revision. The service is not exposed
on a public interface: only `127.0.0.1:3000` is published. The container has a
768 MiB memory limit and a 384 MiB Node.js heap ceiling to leave room for XYRON
and the operating system. Do not raise these limits on a 2 GB VPS without
measuring memory pressure.

## Verify

```bash
docker compose --env-file /etc/xyron/xyron.env -f deploy/quote-api.compose.yaml logs --tail=100 quote-api
```

A healthy response from `/health` is JSON with status `ok`. Keep the service
running when XYRON is running. If the API is unavailable, quote generation
will report a temporary failure rather than silently reverting to the old,
visually different Pillow renderer.

## Upgrade / rollback

The upstream renderer revision is pinned in `deploy/quote-api.compose.yaml`.
Review upstream changes and update that commit deliberately. To stop it:

```bash
docker compose --env-file /etc/xyron/xyron.env -f deploy/quote-api.compose.yaml down
```

The bot continues to run, but QuotLy quote generation is unavailable until the
renderer is brought back.
