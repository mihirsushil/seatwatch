# SeatWatch

UCSB class search and seat-availability alert service (unofficial student project; not affiliated with or endorsed by UCSB).

## Week 1 Setup

1. Create a virtual environment and install dependencies:
   ```zsh
   uv venv
   source .venv/bin/activate
   uv pip install -e ".[dev]"
   ```
2. Copy `.env.example` to `.env` and set `UCSB_API_KEY`:
   ```zsh
   cp .env.example .env
   ```
3. Run tests and linter:
   ```zsh
   ruff check .
   pytest -v
   ```
4. Smoke-test all three UCSB Curriculums v3 endpoints:
   ```zsh
   python scripts/probe_ucsb.py --quarter 20271 --subject MATH --smoke
   ```
5. Log timestamped space availability snapshots to `data/` to measure API freshness and rate-limit behavior:
   ```zsh
   python scripts/probe_ucsb.py --quarter 20271 --poll --page-size 100 --interval 120 --cycles 10
   ```
