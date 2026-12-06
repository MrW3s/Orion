# Running Orion on the home lab

The target: an always-on Linux laptop at home that serves Orion to the team, reachable
from phones and other laptops over Tailscale, the same way FishySchedule is shared.

What changed in 5.0 so this works:

| | v4 | v5 |
|---|---|---|
| Server | `runserver` (development only) | `daphne` (HTTP + WebSockets) |
| Database | inside the code folder | `ORION_DATA_DIR` (a Docker volume, or `/var/lib/orion`) |
| Secret key | `dev-only-change-me` fallback | `ORION_SECRET_KEY`, or one made once and kept in the data folder |
| HTTPS / proxies | not handled | `ORION_PUBLIC_URL`, `ORION_HTTPS`, `ORION_BEHIND_PROXY`, CSRF trusted origins |
| Health check | none | `GET /healthz` (Docker `HEALTHCHECK` uses it) |
| Runs as | root in the container | user `orion` |
| Backups | none | `deploy/homelab/backup.sh` (safe while running) |
| AI model | none | optional Ollama container, used as everyone's default |

## Option A: Docker (recommended)

```bash
# on the home lab
sudo apt install -y docker.io docker-compose-v2 git
sudo usermod -aG docker $USER && newgrp docker
git clone https://github.com/MrW3s/Orion.git && cd Orion
cp .env.example .env && nano .env                            # see "Settings" below
docker compose up -d --build
docker compose exec orion python manage.py createsuperuser   # your first admin
```

Open `http://<homelab-ip>:8000`. Check it's healthy with `docker ps` (STATUS shows `healthy`).

Upgrading later: `git pull && docker compose up -d --build`. The database lives in the
`orion-data` volume, so it survives. Migrations run on every start.

Demo data for showing it off: `docker compose exec orion python manage.py seed_standup_demo`.

### With a free local AI model

```bash
docker compose --profile ollama up -d --build
docker compose exec ollama ollama pull llama3.1      # ~5 GB; a smaller one: qwen2.5:3b
```
and in `.env`:
```
ORION_AI_PROVIDER=ollama
ORION_AI_MODEL=llama3.1
ORION_AI_BASE_URL=http://ollama:11434
```
Everyone who hasn't connected their own model in Settings then gets this one. On a laptop
CPU expect 10-60 seconds per suggestion. A key for Claude, GPT or Gemini in Settings is faster.

## Option B: no Docker (systemd)

```bash
sudo apt install -y python3-venv git
sudo useradd --system --home /opt/orion orion
sudo git clone https://github.com/MrW3s/Orion.git /opt/orion
sudo python3 -m venv /opt/orion/venv
sudo /opt/orion/venv/bin/pip install -r /opt/orion/scheduler/requirements.txt
sudo cp /opt/orion/.env.example /opt/orion/.env && sudo nano /opt/orion/.env
sudo mkdir -p /var/lib/orion /opt/orion/scheduler/staticfiles
sudo chown -R orion:orion /var/lib/orion /opt/orion/scheduler/staticfiles
sudo cp /opt/orion/deploy/homelab/orion.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now orion
sudo -u orion ORION_DATA_DIR=/var/lib/orion /opt/orion/venv/bin/python /opt/orion/scheduler/manage.py createsuperuser
journalctl -u orion -f      # logs
```

## Reaching it from anywhere: Tailscale

Same setup as FishySchedule (`swelap.tail48d5a0.ts.net`), on the home lab instead:

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
sudo tailscale serve --bg 8000     # HTTPS for devices on your tailnet only
# or, to let people without Tailscale in (e.g. a client):
sudo tailscale funnel --bg 8000
tailscale serve status             # shows the https://<name>.<tailnet>.ts.net address
```

Then in `.env`:
```
ORION_PUBLIC_URL=https://<name>.<tailnet>.ts.net
ORION_HTTPS=1
ORION_BEHIND_PROXY=1
```
and `docker compose up -d` (or `sudo systemctl restart orion`). Use the https address from
then on; with `ORION_HTTPS=1` login cookies aren't sent over plain http.

`serve` is safer than `funnel`: only your tailnet can reach it. Use `funnel` only when someone
outside the tailnet needs in, and keep every account on a strong password.

## Connecting AI clients over MCP

Each person makes a token in **Settings → MCP access**, which also shows the exact commands.
The server address is `ORION_PUBLIC_URL` + `/mcp`, e.g. `https://homelab.tail48d5a0.ts.net/mcp`.

* **Claude Code** (works from the home lab itself, too):
  `claude mcp add --transport http orion https://…/mcp --header "Authorization: Bearer orion_…"`
* **Claude Desktop**: Settings → Developer → Edit config, add the `mcp-remote` block the
  Settings page shows (needs Node.js).
* The client must be able to reach the address: on your tailnet, or through `funnel`.

Claude.ai's web "custom connector" needs OAuth sign-in, which Orion doesn't do yet; the
desktop app and Claude Code work with tokens.

## Backups

```bash
crontab -e
15 3 * * * /home/<you>/Orion/deploy/homelab/backup.sh docker      # Docker
15 3 * * * /opt/orion/deploy/homelab/backup.sh /var/lib/orion     # systemd
```
Keeps 14 nights in `~/orion-backups`. Restore: stop Orion, copy a backup over `db.sqlite3` in
the data folder (and `secret.key` with it), start Orion.

## Settings (`.env`)

| Variable | What it does |
|---|---|
| `ORION_SECRET_KEY` | Signs logins and encrypts saved AI keys. Empty = generated once in the data folder. |
| `ORION_PUBLIC_URL` | The address people use. Trusted for forms, shown in Settings → MCP access. |
| `ORION_ALLOWED_HOSTS` | Extra host names / IPs, comma-separated (LAN IP, `homelab.local`). |
| `ORION_HTTPS=1` | Cookies only over HTTPS. Turn on with Tailscale serve/funnel or a proxy. |
| `ORION_BEHIND_PROXY=1` | Trust `X-Forwarded-Proto` from the proxy in front. |
| `ORION_DATA_DIR` | Where `db.sqlite3` and `secret.key` live (`/data` in Docker). |
| `ORION_DB_PATH` | Put the database somewhere else than the data folder. |
| `ORION_AI_PROVIDER` / `_MODEL` / `_BASE_URL` / `_API_KEY` | Default AI model for people who haven't set their own. |
| `ORION_DEBUG=1` | Development only. Never on the home lab. |
| `ORION_LOG_LEVEL` | `WARNING` by default; `INFO` for more. |

## If the two laptops get combined

Orion is one process with SQLite, which is right for a small agency on one machine. If you
later run more than one Orion process (two machines, or several workers), switch the
database to PostgreSQL and the channel layer to Redis (`channels_redis`) first: the
in-memory channel layer only reaches browsers connected to the same process.
