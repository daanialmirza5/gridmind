"""Vercel serverless entry point for the GridMind API.

The Vercel build seeds the synthetic database once and gzips it (see vercel.json). The
function's code directory is read-only, so each cold start unpacks that database to /tmp,
where the API can write to it. Writes (audit log, notifications) are lost on the next cold
start.
"""
from __future__ import annotations

import gzip
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SEED_DB = ROOT / "data" / "gridmind-seed.db.gz"
RUNTIME_DB = Path("/tmp/gridmind.db")

os.environ.setdefault("DATABASE_URL", f"sqlite:///{RUNTIME_DB}")

if not RUNTIME_DB.exists():
    if SEED_DB.exists():
        partial = RUNTIME_DB.with_suffix(".part")
        with gzip.open(SEED_DB, "rb") as src, open(partial, "wb") as dst:
            shutil.copyfileobj(src, dst)
        partial.replace(RUNTIME_DB)
    else:  # build-time seed missing: seed now (about 30 s on a cold start)
        from seed.run_seed import main as _seed

        _seed()

from app.main import app  # noqa: E402

__all__ = ["app"]
