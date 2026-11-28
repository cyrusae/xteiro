"""Cross-process locks for operations spanning filesystem and Zotero updates."""
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path


@contextmanager
def exclusive(path: Path):
    # Separate SQLite files keep long operations (PDF builds, Zotero requests)
    # outside the sync database's write transaction. Process exit releases the lock.
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=120)) as con:
        con.execute("begin immediate")
        yield
