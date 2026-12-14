"""The nightly backups, made at the start of a night's first run and kept
[runtime] backup_keep_days nights (config/celine.toml): older ones are deleted then: its whole
notebook as one unit, `.versions`, `.trash` and its index `.index.db` included, as
var/backups/notebook/<night>.tar.xz, the database as var/backups/db/<night>.db.xz and the
logs as var/backups/log/<night>.db.xz. Every SQLite file goes through SQLite's online
backup, the notebook's index too: it is whole while the app writes, and the live files
are never opened as plain files, since closing any handle on a database file drops
every POSIX lock this process holds on it, SQLite's with them. A night that has them is
not backed up again. Restore is by hand, with the app stopped: unpack the notebook over
its own, or unxz a database in place of var/celine.db or var/log.db."""
from __future__ import annotations

import logging
import lzma
import shutil
import sqlite3
import tarfile
from datetime import date
from pathlib import Path

from ..db.migrate import log_path, notebook_db

log = logging.getLogger("celine.backups")


FOLDERS = ("notebook", "db", "log")


def paths(data_dir: Path, night: date) -> tuple[Path, Path, Path]:
    root = data_dir / "backups"
    return (root / "notebook" / f"{night.isoformat()}.tar.xz",
            root / "db" / f"{night.isoformat()}.db.xz",
            root / "log" / f"{night.isoformat()}.db.xz")


def nightly(data_dir: Path, db_path: Path, notebook: Path | None, night: date,
            keep_days: int = 7) -> list[Path]:
    """The night's backups that are not there yet. -> the files written."""
    nb, db, lg = paths(data_dir, night)
    made = []
    if notebook is not None and notebook.is_dir() and not nb.exists():
        nb.parent.mkdir(parents=True, exist_ok=True)
        part = nb.with_suffix(".part")
        index = notebook_db(db_path)
        live = {f"notebook/{index.name}{end}" for end in ("", "-wal", "-shm", "-journal")}
        with tarfile.open(part, "w:xz") as tar:
            # the filter sees each file's stat before anything opens it
            tar.add(notebook, arcname="notebook",
                    filter=lambda m: None if m.name in live else m)
            if index.exists():
                copy = part.with_name(part.name + index.name)
                _backup(index, copy)
                tar.add(copy, arcname=f"notebook/{index.name}")
                copy.unlink()
        part.rename(nb)
        made.append(nb)
    for src, out in ((db_path, db), (log_path(db_path), lg)):
        if src.exists() and not out.exists():
            _sqlite(src, out)
            made.append(out)
    for p in made:
        log.info("backup kept", extra={"event": "backup.kept", "path": str(p)})
    prune(data_dir, night, keep_days)
    return made


def _backup(src: Path, to: Path) -> None:
    """SQLite's online backup of database `src` into the file `to`."""
    a, b = sqlite3.connect(src), sqlite3.connect(to)
    try:
        a.backup(b)
    finally:
        b.close()
        a.close()


def _sqlite(src: Path, out: Path) -> None:
    """SQLite's online backup of `src`, xz-packed, at `out`."""
    out.parent.mkdir(parents=True, exist_ok=True)
    copy = out.with_suffix(".part")
    _backup(src, copy)
    packed = out.with_suffix(".xz.part")
    with copy.open("rb") as f, lzma.open(packed, "wb") as z:
        shutil.copyfileobj(f, z)
    copy.unlink()
    packed.rename(out)


def prune(data_dir: Path, night: date, keep_days: int) -> list[Path]:
    """The backups of nights keep_days or more before `night` deleted. -> the files
    deleted. A name that is not a night is left alone."""
    gone = []
    for folder in FOLDERS:
        for p in (data_dir / "backups" / folder).glob("*.xz"):
            try:
                d = date.fromisoformat(p.name.split(".", 1)[0])
            except ValueError:
                continue
            if (night - d).days >= keep_days:
                p.unlink(missing_ok=True)
                gone.append(p)
                log.info("backup deleted", extra={"event": "backup.deleted",
                                                  "path": str(p)})
    return gone
