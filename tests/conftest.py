from __future__ import annotations

import os
import tomllib
from pathlib import Path

import pytest

HERE = Path(__file__).parent
FIXTURES = HERE / "fixtures"


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    """Isolated XTEIRO_DATA_DIR; never touches the real cache or Zotero."""
    from xteiro import config

    monkeypatch.setenv("XTEIRO_DATA_DIR", str(tmp_path))
    for var in ("ZOTERO_API_KEY", "ZOTERO_USER_ID", "XTEIRO_SYNC_USER", "XTEIRO_SYNC_PASSWORD",
                "XTEIRO_COLLECTION", "XTEIRO_PUBLIC_URL"):
        monkeypatch.setenv(var, "")
    monkeypatch.setenv("XTEIRO_PUSH_HIGHLIGHTS", "0")  # tests that want it turn it on with a fake Zotero
    monkeypatch.setattr(config, "load_dotenv", lambda *a, **k: None)
    config.get.cache_clear()
    yield tmp_path
    config.get.cache_clear()


def corpus() -> dict:
    return tomllib.loads((HERE / "corpus.toml").read_text())["papers"]


def corpus_pdf(key: str) -> Path | None:
    if d := os.environ.get("XTEIRO_TEST_CORPUS"):
        p = Path(d) / f"{key}.pdf"
        if p.exists():
            return p
    storage = Path(os.environ.get("ZOTERO_STORAGE") or Path.home() / "Zotero" / "storage").expanduser()
    hits = sorted((storage / key).glob("*.pdf")) if (storage / key).is_dir() else []
    return hits[0] if hits else None


def pytest_addoption(parser):
    parser.addoption("--corpus", action="store_true", help="run the real-PDF regression corpus (slow)")
    parser.addoption("--sim", action="store_true", help="run CrossNext simulator end-to-end tests")


def pytest_collection_modifyitems(config, items):
    for item in items:
        if "corpus" in item.keywords and not config.getoption("--corpus"):
            item.add_marker(pytest.mark.skip(reason="needs --corpus"))
        if "sim" in item.keywords and not config.getoption("--sim"):
            item.add_marker(pytest.mark.skip(reason="needs --sim"))
