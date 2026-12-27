# SeatWatch

UCSB class search, GE finder, and seat-availability alert service (unofficial student project; not affiliated with or endorsed by UCSB).

## Architecture

- **Frontend (`web/`):** Next.js (React + TypeScript) deployed on Vercel. Supports course-directory browsing, GE area filtering, in-person / online / hybrid delivery-mode filtering, schedule/instructor filters, and a seat-alert modal.
- **API (`seatwatch/api.py`):** FastAPI querying PostgreSQL (catalog + latest space snapshots) and writing watch signups.
- **Database (`migrations/`):** PostgreSQL schema storing cached quarter sections, time-series `space_snapshots`, verified `users`, `watches`, and `alerts`.
- **Alert Workers (`scripts/run_poller.py`, `scripts/run_notifier.py`):** Poll UCSB `classspaceavailability`, enqueue `0 -> >0` seat openings in Redis, and deliver email alerts (via Resend or local JSONL outbox).

## Cloud Deployment ($0 Free Tier Setup)

You can host the search and catalog demo for free with **Neon** (Postgres), **Render** (FastAPI API), and **Vercel** (Next.js frontend):

1. **Create a Neon Postgres project** at [neon.tech](https://neon.tech) and copy its connection string (`DATABASE_URL`).
2. **Seed Neon from your local checkout** (applies SQL migrations and syncs UCSB Winter `20271`):
   ```zsh
   DATABASE_URL="postgresql://..." .venv/bin/python scripts/sync_catalog.py --quarter 20271
   ```
3. **Deploy the FastAPI backend on Render** using the included [Dockerfile](Dockerfile) and [render.yaml](render.yaml) (Web Service, `/health` check):
   - Set `DATABASE_URL` (Neon URL) and `UCSB_API_KEY`.
   - Set `CORS_ORIGINS` and `WEB_BASE_URL` to your Vercel URL once Step 4 completes, and `APP_BASE_URL` to your Render URL.
   - *(Optional for live emails)* Set `RESEND_API_KEY` and a verified `EMAIL_FROM` domain; when omitted, watch requests run in demo mode and write to the local outbox instead of sending emails.
4. **Deploy the Next.js frontend on Vercel**:
   - Import this repository with **Root Directory** set to `web`.
   - Set `NEXT_PUBLIC_API_URL` to your Render service URL (no trailing slash).
5. **Update Render CORS**: set `CORS_ORIGINS` and `WEB_BASE_URL` on Render to your live `https://...vercel.app` domain and redeploy.

## Local Setup

1. Create a Python virtual environment and install dependencies:
   ```zsh
   uv venv
   source .venv/bin/activate
   uv pip install -e ".[dev]"
   ```
2. Copy `.env.example` to `.env` and set `UCSB_API_KEY`:
   ```zsh
   cp .env.example .env
   ```
3. Start local Postgres and Redis:
   ```zsh
   docker compose up -d
   ```
4. Sync a quarter's catalog into Postgres (applies migrations automatically):
   ```zsh
   python scripts/sync_catalog.py --quarter 20271
   ```
5. Start the FastAPI backend:
   ```zsh
   uvicorn seatwatch.api:app --reload
   ```
6. Start the two background alert workers in separate terminals (omit `RESEND_API_KEY` in dev to write emails to `data/outbox_emails.jsonl`):
   ```zsh
   python scripts/run_poller.py --quarter 20271 --interval 120
   python scripts/run_notifier.py
   ```
7. Start the Next.js UI in another terminal:
   ```zsh
   cd web
   npm install
   npm run dev
   ```
   Open `http://localhost:3000`.

## Checks & Probes

- Lint and run unit + Postgres/Redis integration tests:
  ```zsh
  ruff check .
  pytest -v
  ```
- Frontend typecheck and build:
  ```zsh
  cd web && npm run typecheck && npm run build
  ```
- Smoke-test all three UCSB Curriculums v3 endpoints:
  ```zsh
  python scripts/probe_ucsb.py --quarter 20271 --subject MATH --smoke
  ```
- Log timestamped quarter-wide space snapshots to `data/`:
  ```zsh
  python scripts/probe_ucsb.py --quarter 20271 --poll --page-size 500 --interval 120 --cycles 10
  ```
