"""Strip seals and overlay boilerplate from an FTS index on a COPY database.

Refuses /data/skv. Does not compute embeddings and does not call a model.
Usage: python ops/gb36_ctx_strip.py /path/to/copy.db
"""
import os
import sqlite3
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from app.ctx_v2 import live_path, strip_fts


def main(argv):
    if len(argv) != 2:
        print("usage: gb36_ctx_strip.py COPY.db", file=sys.stderr)
        return 2
    path = argv[1]
    if live_path(path):
        print("refusing a live /data/skv path", file=sys.stderr)
        return 2
    conn = sqlite3.connect(path)
    try:
        n = strip_fts(conn)
        conn.commit()
    finally:
        conn.close()
    print("stripped_rows", n)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
