"""Regenerate openapi.json from the FastAPI app: python export_openapi.py"""
import json
import os
from pathlib import Path

os.environ.setdefault("BANK_API_PASSWORD", "unused-for-export")

from main import app  # noqa: E402

out = Path(__file__).parent / "openapi.json"
out.write_text(json.dumps(app.openapi(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
print(f"Wrote {out}")
