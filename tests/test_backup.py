"""WAL backup/restore tests (GK step1 sections 1-4).

Run: python -m pytest tests/test_backup.py -q  (from repo root)
Scratch DBs only, via tmp_path.
"""
import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

import kranial as k
from kranial import db as db_module
from kranial.db import _backup_db, _integrity, _restore_backup, _sha256_file, connect


def _markers(path):
    conn = sqlite3.connect(str(path))
    try:
        return [r[0] for r in conn.execute("SELECT marker FROM probe ORDER BY rowid")]
    finally:
        conn.close()


def _make_probe(path, markers=()):
    with k.db_conn(path) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS probe (marker TEXT)")
        for marker in markers:
            conn.execute("INSERT INTO probe (marker) VALUES (?)", (marker,))
        conn.commit()
    return path


def test_backup_open_connection_wal(tmp_path):
    marker = "wal-open-backup-test1"
    db = tmp_path / "source.sqlite"
    conn = connect(db)  # sets journal_mode=WAL; keep open for the whole test
    try:
        conn.execute("CREATE TABLE probe (marker TEXT)")
        conn.execute("INSERT INTO probe (marker) VALUES ('baseline')")
        conn.commit()
        # Checkpoint only the baseline into the main file; the marker
        # inserted next must stay in the WAL.
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("INSERT INTO probe (marker) VALUES (?)", (marker,))
        conn.commit()
        # No close, no wal_checkpoint: the marker must live in the WAL.
        wal = Path(str(db) + "-wal")
        assert wal.exists() and wal.stat().st_size > 0
        # Raw-copy control (old behaviour): main file alone misses the marker.
        raw = tmp_path / "raw.sqlite"
        shutil.copyfile(db, raw)
        assert _markers(raw) == ["baseline"]
        # Backup while the source connection is still open.
        dest = _backup_db(db, tmp_path / "backups")
        backup_file = dest / db.name
        assert (dest / "manifest.json").exists()
        assert not list(dest.glob("*-wal")), "backup dir must have no -wal sibling"
        assert not list(dest.glob("*-shm")), "backup dir must have no -shm sibling"
        manifest = json.loads((dest / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["bytes"] == backup_file.stat().st_size
        assert manifest["sha256"] == _sha256_file(backup_file)
        backup_conn = sqlite3.connect(str(backup_file))
        try:
            assert manifest["user_version"] == backup_conn.execute(
                "PRAGMA user_version").fetchone()[0]
            # Kept as a backup-derived alias, not a source pre-copy read.
            assert manifest["user_version_before"] == manifest["user_version"]
        finally:
            backup_conn.close()
        ok, _version = _integrity(backup_file)
        assert ok
        assert _markers(backup_file) == ["baseline", marker]
    finally:
        conn.close()


def test_backup_closed_connection_still_contains_row(tmp_path):
    marker = "closed-backup-test1"
    db = _make_probe(tmp_path / "source.sqlite", ["baseline", marker])
    dest = _backup_db(db, tmp_path / "backups")
    assert _markers(dest / db.name) == ["baseline", marker]


def test_restore_backup_replaces_stale_wal_shm(tmp_path):
    # _restore_backup locates backup / db.name, so source/target share a name.
    db = _make_probe(tmp_path / "src" / "kranial.sqlite", ["baseline", "restore-me"])
    backup = _backup_db(db, tmp_path / "backups")
    target = _make_probe(tmp_path / "tgt" / "kranial.sqlite", ["old"])
    for suffix in ("-wal", "-shm"):
        Path(str(target) + suffix).write_bytes(b"garbage-stale")
    _restore_backup(backup, target)
    assert not Path(str(target) + "-wal").exists()
    assert not Path(str(target) + "-shm").exists()
    ok, _version = _integrity(target)
    assert ok
    assert _markers(target) == ["baseline", "restore-me"]


def test_restore_backup_manifest_mismatch_fails_before_touching_target(tmp_path):
    db = _make_probe(tmp_path / "src" / "kranial.sqlite", ["baseline"])
    backup = _backup_db(db, tmp_path / "backups")
    target = _make_probe(tmp_path / "tgt" / "kranial.sqlite", ["old"])
    with open(backup / db.name, "ab") as fh:
        fh.write(b"x")
    with pytest.raises(SystemExit):
        _restore_backup(backup, target)
    assert _markers(target) == ["old"]


def test_backup_db_integrity_failure_writes_no_manifest(tmp_path, monkeypatch):
    db = _make_probe(tmp_path / "source.sqlite", ["baseline"])
    monkeypatch.setattr(db_module, "_integrity", lambda _path: (False, 0))
    with pytest.raises(SystemExit):
        _backup_db(db, tmp_path / "backups")
    dirs = [d for d in (tmp_path / "backups").iterdir() if d.is_dir()]
    assert dirs and not any((d / "manifest.json").exists() for d in dirs)


def test_archive_manifest_matches_backup_file(tmp_path):
    db = tmp_path / "scratch.sqlite"
    k.migrate(db)
    with k.db_conn(db) as conn:
        conn.execute("INSERT INTO ticket (id, created_date, assignee)"
                     " VALUES ('T-ARC-BACKUP', '2027-01-01', 'alice')")
        conn.commit()
    out = tmp_path / "archives"
    res = subprocess.run(
        [sys.executable, "-m", "kranial", "--db", str(db),
         "archive", "--out", str(out), "--ticket", "T-ARC-BACKUP"],
        capture_output=True, text=True,
        cwd=str(Path(__file__).resolve().parent.parent))
    assert res.returncode == 0, res.stderr
    assert res.stdout.startswith("archived ")
    dest = next(out.iterdir())
    manifest = json.loads((dest / "manifest.json").read_text(encoding="utf-8"))
    archived = dest / db.name
    assert manifest["bytes"] == archived.stat().st_size
    assert manifest["sha256"] == _sha256_file(archived)
    assert manifest["user_version"] == 11
    assert manifest["tables"]["ticket"] == 1
    ok, _version = _integrity(archived)
    assert ok
    rows = json.loads((dest / "ticket.json").read_text(encoding="utf-8"))["rows"]
    assert rows["ticket"][0]["id"] == "T-ARC-BACKUP"
