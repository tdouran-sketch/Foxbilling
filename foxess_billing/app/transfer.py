"""Moves this app's settings and history to a new copy of the app, once.

export: the old copy writes a consistent copy of its storage to a shared folder.
import: a new copy with empty storage checks that copy, takes it, and deletes the shared files (they include the FoxESS key).
"""
import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path

DATA = Path(os.environ.get("DATA_DIR", "/data"))
BOX = Path(os.environ.get("TRANSFER_DIR", "/share/foxess_billing_transfer"))


def copy_db(src, dst):
    """Copy a database that may be in use, including anything still in its write-ahead log, and check the copy."""
    a, b = sqlite3.connect(src), sqlite3.connect(dst)
    try:
        a.backup(b)
        if b.execute("pragma integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("the copied history did not pass its check")
        b.execute("pragma journal_mode=delete")
        return b.execute("select count(*), count(distinct day), min(day), max(day) from hourly").fetchone()
    finally:
        a.close()
        b.close()


def settings(folder):
    """The saved settings with the key and serial filled in from the Configuration tab when they are kept there."""
    c = json.JSONDecoder().raw_decode((folder / "config.json").read_text().lstrip())[0]
    try:
        o = json.loads((folder / "options.json").read_text())
    except (OSError, ValueError):
        o = {}
    for k in ("api_key", "sn"):
        if o.get(k):
            c[k] = str(o[k]).strip()
    return c


def write_private(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)


def export():
    shutil.rmtree(BOX, ignore_errors=True)
    BOX.mkdir(parents=True, mode=0o700)
    c = settings(DATA)
    n = copy_db(DATA / "data.db", BOX / "data.db")
    write_private(BOX / "config.json", json.dumps(c, indent=2))
    (BOX / "ready").write_text("1")  # last, so a half-written export is never taken
    print(f"transfer: exported {n[0]} hours over {n[1]} days ({n[2]} to {n[3]}), "
          f"key {'yes' if c.get('api_key') else 'no'}, serial {'yes' if c.get('sn') else 'no'}", flush=True)


def take():
    if (DATA / "config.json").exists() or (DATA / "data.db").exists() or not (BOX / "ready").exists():
        return
    tmp = DATA / "incoming.db"
    tmp.unlink(missing_ok=True)
    try:
        c = settings(BOX)
        n = copy_db(BOX / "data.db", tmp)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, DATA / "data.db")
    write_private(DATA / "config.json", json.dumps(c, indent=2))
    shutil.rmtree(BOX)
    print(f"transfer: imported {n[0]} hours over {n[1]} days ({n[2]} to {n[3]}), "
          f"key {'yes' if c.get('api_key') else 'no'}, serial {'yes' if c.get('sn') else 'no'}. "
          "The shared copy has been deleted.", flush=True)


if __name__ == "__main__":
    {"export": export, "import": take}[sys.argv[1]]()
