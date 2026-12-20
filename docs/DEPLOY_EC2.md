# ☁️ Deployment: Evently API on AWS EC2 (next to the other APIs)

> **Goal:** run this API on the same EC2 instance as SpendWise and Movie Explorer, at its own path:
> **`https://<domain>/evently/`** (SpendWise: `/spendwise/`, Movie Explorer: `/movieexplorer/`).
>
> **Stack:** git pull + Python venv + systemd + Nginx + HTTPS, the same scripts-over-SSH setup as the other APIs. The instance itself and every concept are explained in SpendWise-APi's [docs/DEPLOY_EC2.md](https://github.com/MuhammadFaheemAkram/SpendWise-APi/blob/main/docs/DEPLOY_EC2.md). This page covers what's different for Evently.

---

## 🏗 The picture

```
 phone ──HTTPS──► Nginx :443  (one site, one certificate: /etc/nginx/sites-available/apis)
                    ├─ /spendwise/...      ──► spendwise-api.service      127.0.0.1:8000
                    ├─ /movieexplorer/...  ──► movieexplorer-api.service  127.0.0.1:8001
                    └─ /evently/...        ──► evently-api.service        127.0.0.1:8002 ──► Neon (Evently DB)
```

| File | Role |
|---|---|
| `deploy/ec2/setup_server.sh` | **Once per server:** packages, swap and uv (skipped if another API already did them), the `evently` user, clone + venv in `/opt/evently/evently-api`, secrets file, systemd unit, this API's Nginx path, first deploy. Safe to run again |
| `deploy/ec2/deploy.sh` | **Every deploy:** `git pull --ff-only` → `uv pip install -r requirements.txt` → `alembic upgrade head` → restart → wait for `/health` |
| `deploy/ec2/run.sh` | **One-off commands** with the server's settings, as the `evently` user: create an admin, seed demo data, `alembic current` |
| `deploy/ec2/evently-api.service` | systemd unit: `uvicorn app.main:app` on `127.0.0.1:8002 --root-path /evently`, restart on crash, sandboxed |
| `deploy/ec2/nginx-apis.conf` | The shared Nginx site (same file as in the other repos; whichever API is set up first creates it) |
| `deploy/ec2/nginx-location-evently.conf` | This API's path: `/evently/` → `127.0.0.1:8002`, **without buffering** so live seats (Server-Sent Events) reach the app at once |
| `deploy/ec2/evently.env.example` | Template for `/etc/evently/evently.env` (`DATABASE_URL`, `PGSSLMODE`, `JWT_SECRET_KEY`, feature switches) |

**How the path works:** Nginx strips `/evently` before passing the request on, so the API's routes don't change (`/evently/api/v1/events` reaches the app as `/api/v1/events`). `--root-path /evently` makes the URLs the app builds itself include the prefix, so Swagger at `/evently/docs` loads `/evently/openapi.json`.

**What runs:** only the API process. Docker Compose's other services aren't needed on the server: Neon replaces Postgres, the notification worker is off while the push provider is the fake one (`NOTIFICATION_WORKER_ENABLED=false`, see the env file), and tracing (Jaeger) stays off.

---

## 🛠 Deploy it (once)

**0. Order matters on the existing server.** SpendWise must be on the shared site first (its `setup_server.sh` moves it from `/` to `/spendwise/`). This script checks and stops with that instruction if SpendWise still has its old site. On a fresh server it doesn't matter.

**1. A Neon database for Evently** (its own project or database, not SpendWise's or Movie Explorer's). Copy its **direct** connection string (the host **without** `-pooler`): live seats keep a `LISTEN` connection open, which the pooler doesn't allow.

**2. Log in and run the setup:**

```bash
ssh spendwise-ec2
curl -fsSLO https://raw.githubusercontent.com/MuhammadFaheemAkram/Evently-APi/main/deploy/ec2/setup_server.sh
sudo bash setup_server.sh
```

It reuses the shared site's domain and HTTPS certificate, so there's no certbot step when another API already has HTTPS.

**3. Fill in the secrets:**

```bash
sudo nano /etc/evently/evently.env
```

- `DATABASE_URL`: Neon's URL **changed in two places**, because Evently's async driver (asyncpg) refuses Neon's `?sslmode=require&channel_binding=require`:

  ```
  Neon gives:  postgresql://USER:PASSWORD@ep-xxxx.eu-central-1.aws.neon.tech/neondb?sslmode=require&channel_binding=require
  Use:         postgresql+asyncpg://USER:PASSWORD@ep-xxxx.eu-central-1.aws.neon.tech/neondb
  ```

  Keep `PGSSLMODE=require` (already in the file): asyncpg reads it, so every connection still uses TLS.
- `JWT_SECRET_KEY`: generate one with the command in the file (32+ characters). Changing it later logs everyone out.

**4. First deploy:**

```bash
sudo bash /opt/evently/evently-api/deploy/ec2/deploy.sh
```

→ `Healthy: {"status":"ok","database":"ok"}` and the public URL. From your Mac: `https://<domain>/evently/docs`.

**5. The first admin** (there is no endpoint for it on purpose). The password is asked for, not typed on the command line:

```bash
sudo bash /opt/evently/evently-api/deploy/ec2/run.sh scripts.create_admin --email you@example.com --name "Your Name"
```

Optional, the Android app's demo events: `sudo bash /opt/evently/evently-api/deploy/ec2/run.sh scripts.seed_demo_data` (demo logins only if you add `DEMO_USER_PASSWORD=...` to the env file first).

---

## 🔁 Every deploy after that

Push to GitHub, then:

```bash
ssh spendwise-ec2 'sudo bash /opt/evently/evently-api/deploy/ec2/deploy.sh'
```

It only restarts `evently-api`; the other APIs keep running. Open live-seat streams reconnect by themselves (`retry: 3000`).

| Task | Command |
|---|---|
| Status | `sudo systemctl status evently-api` |
| Live logs | `sudo journalctl -u evently-api -f` |
| Restart without deploying | `sudo systemctl restart evently-api` |
| Which migration the database is on | `sudo bash /opt/evently/evently-api/deploy/ec2/run.sh alembic current` |
| Watch live seats | `curl -N https://<domain>/evently/api/v1/events/<id>/live` |
| All APIs' paths | `ls /etc/nginx/apis.d/` |
| Memory with all APIs | `free -h` |

**Turning notifications on later:** once a real push provider exists, put its URL in `/etc/evently/evently.env` as `PUSH_PROVIDER_URL=...`, set `NOTIFICATION_WORKER_ENABLED=true` and deploy. The worker runs inside the API process, so there's no extra service to add.

**The app:** the base URL for the EC2 server is `https://<domain>/evently/`.
