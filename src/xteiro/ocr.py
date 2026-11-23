"""Run Mistral OCR on a PDF and cache the raw response.

Usage: uv run python -m xteiro.ocr <attachment_key> <pdf_path> [--model M]

The raw JSON response goes to cache/<attachment_key>/ocr.json. Nothing is
re-requested if that file already exists (pass --force to override).
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from pathlib import Path

import httpx

API_URL = "https://api.mistral.ai/v1/ocr"
CACHE = Path(__file__).resolve().parents[2] / "cache"


def load_dotenv() -> None:
    env = CACHE.parent / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            k, sep, v = line.strip().partition("=")
            if sep and not k.startswith("#"):
                os.environ.setdefault(k.strip().removeprefix("export "), v.strip().strip("\"'"))


def api_key() -> str:
    load_dotenv()
    for var in ("MISTRAL_KEY", "MISTRAL_API_KEY"):
        if os.environ.get(var):
            return os.environ[var]
    sys.exit("No Mistral key: set MISTRAL_KEY (or MISTRAL_API_KEY).")


def run_ocr(pdf: Path, model: str) -> dict:
    b64 = base64.b64encode(pdf.read_bytes()).decode()
    body = {
        "model": model,
        "document": {
            "type": "document_url",
            "document_url": f"data:application/pdf;base64,{b64}",
        },
        "include_image_base64": True,
    }
    r = httpx.post(
        API_URL,
        json=body,
        headers={"Authorization": f"Bearer {api_key()}"},
        timeout=300,
    )
    if r.status_code >= 400:
        sys.exit(f"Mistral OCR error {r.status_code}: {r.text[:2000]}")
    return r.json()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("attachment_key")
    ap.add_argument("pdf", type=Path)
    ap.add_argument("--model", default="mistral-ocr-latest")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()

    out = CACHE / a.attachment_key / "ocr.json"
    if out.exists() and not a.force:
        print(f"cached: {out}")
        return
    out.parent.mkdir(parents=True, exist_ok=True)
    resp = run_ocr(a.pdf, a.model)
    out.write_text(json.dumps(resp, ensure_ascii=False, indent=1))
    pages = resp.get("pages", [])
    print(f"wrote {out}: {len(pages)} pages, model={resp.get('model')}, usage={resp.get('usage_info')}")


if __name__ == "__main__":
    main()
