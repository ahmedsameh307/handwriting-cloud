# Group 26310 — Smart Handwriting Cloud Server & Live Dashboard

Zero-dependency Python 3.11+ cloud backend (`ThreadingHTTPServer` + `sqlite3` WAL) with a real-time offline-ready Teacher/Parent Web Dashboard (**CER-first metrics**, zero external CDNs).

---

## Features
- **Live attempt streaming:** Every captured attempt (image + prediction + CER + stars + selected variant `V1–V4`) uploads immediately in the background.
- **5-Attempt Improvement Tables:** Automatic comparison batches generated every 5 attempts with `Δ CER (pp)`, `Char Acc`, `P/C/R`, stars, response time, and trend badge.
- **Offline Retry Queue:** When Wi-Fi drops, attempts and batches persist in `cloud_sync/.upload_queue.json` and auto-retry in FIFO order on reconnect or app startup.
- **Idempotent Deduplication:** SQLite unique constraints prevent duplicate attempts or batches during retries.
- **Image Safety:** Uploaded images are resized on-device (if Pillow is installed) to `≤ 640px` JPEG (~40–80 KB), validated on the server (`≤ 2 MB`), and served safely via `/uploads/<filename>`.

---

## A. Deploy Free on Render.com (Internet Cloud)
1. Push this repository (or the `cloud_server/` folder) to GitHub.
2. Go to [render.com](https://render.com) → **New +** → **Blueprint** (auto-reads `cloud_server/render.yaml`) **OR** **Web Service**:
   - **Root Directory:** `cloud_server`
   - **Runtime:** Python 3
   - **Build Command:** `pip install -r requirements.txt`
   - **Start Command:** `python server.py`
   - **Health Check Path:** `/api/health`
   - **Env Vars:**
     - `CLOUD_API_KEY` = `group26310` (or your custom secret)
     - `CLOUD_DATA_DIR` = `/tmp/handwriting_cloud_data` *(Note: Render free tier disk resets on sleep/redeploy — attach a persistent disk or re-seed before the exhibition if needed.)*
3. Copy your live URL (e.g. `https://group26310-handwriting-cloud.onrender.com`).

> Railway.app works the same way using the included `Procfile` (`web: python server.py`).

---

## B. Local Laptop Hotspot Fallback (Zero-Internet Exhibition Mode)
1. Enable **Windows Mobile Hotspot** on the laptop (or connect laptop + Raspberry Pi to the same Wi-Fi/router).
2. Double-click `cloud_server/start_local_cloud.bat`.
   - It prints your laptop's LAN IPv4 address (e.g. `http://192.168.137.1:8000`).
   - It automatically opens the Live Dashboard at `http://127.0.0.1:8000`.

---

## C. Configure the Raspberry Pi & Sync Existing Attempts
Edit `config/app_config.json` (and `deployment/dbnet_rpi/config/app_config.json` on the Pi):

```json
"cloud_sync": {
  "enabled": true,
  "server_url": "http://192.168.137.1:8000",
  "api_key": "group26310",
  "timeout_sec": 6,
  "upload_images": true,
  "auto_sync_on_start": true
}
```

You can also override via environment variables without editing JSON:
- `HANDWRITING_CLOUD_URL`
- `HANDWRITING_CLOUD_API_KEY`

To upload an existing `cloud_sync/` folder (including real captured images + 5-attempt batch JSONs):

```powershell
python -m src.app.cloud_uploader --url http://127.0.0.1:8000 --api-key group26310 --dir received_tests/rpi_sync/cloud_sync --all
```

To flush only pending offline-queued uploads:

```powershell
python -m src.app.cloud_uploader --url http://127.0.0.1:8000 --api-key group26310 --dir cloud_sync
```

---

## API Endpoints
| Method | Path | Auth | Description |
|--------|------|------|-------------|
| `GET` | `/api/health` | No | Server status & stored row counts |
| `GET` | `/api/dashboard?device=&child=` | No | Full CER-first KPIs, batches, word mastery, attempts |
| `GET` | `/uploads/<file>` | No | Safe read-only captured handwriting images |
| `POST` | `/api/attempts` | `X-API-Key` | Ingest one live attempt (optional `image_b64`) |
| `POST` | `/api/batches` | `X-API-Key` | Ingest one 5-attempt improvement batch JSON |
| `POST` | `/api/reset` | `X-API-Key` | Clear all attempts, batches, and uploaded images |
