# SeatWatch

UCSB class search and seat-availability alert service (unofficial student project; not affiliated with or endorsed by UCSB).

## Local Setup (Week 1 + Week 2)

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
6. Start the Next.js search UI in another terminal:
   ```zsh
   cd web
   npm install
   npm run dev
   ```
   Open `http://localhost:3000`.

## Checks & Probes

- Lint and run unit + Postgres integration tests:
  ```zsh
  ruff check .
  pytest -v
  ```
- Smoke-test all three UCSB Curriculums v3 endpoints:
  ```zsh
  python scripts/probe_ucsb.py --quarter 20271 --subject MATH --smoke
  ```
- Log timestamped quarter-wide space snapshots to `data/`:
  ```zsh
  python scripts/probe_ucsb.py --quarter 20271 --poll --page-size 500 --interval 120 --cycles 10
  ```
