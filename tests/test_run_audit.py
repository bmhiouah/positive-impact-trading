"""Verify the offline launcher against private SQLite fixtures only."""

import shutil
import sqlite3

import pytest

from scripts.run_audit import copy_journal


def test_copied_wal_can_be_edited_independently(tmp_path):
    source, target = tmp_path / "original.db", tmp_path / "review.db"
    writer = sqlite3.connect(source)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE marker(value TEXT)")
        writer.execute("INSERT INTO marker VALUES ('unchanged')")
        writer.commit()
        copy_journal(source, target)
        review = sqlite3.connect(target)
        try:
            assert review.execute("SELECT * FROM marker").fetchone() == ("unchanged",)
            review.execute("UPDATE marker SET value='edited'")
            review.commit()
        finally:
            review.close()
        assert writer.execute("SELECT * FROM marker").fetchone() == ("unchanged",)
        with pytest.raises(FileExistsError):
            copy_journal(source, target)
    finally:
        writer.close()


def test_changing_database_aborts_preview(tmp_path, monkeypatch):
    source = tmp_path / "source.db"
    source.write_bytes(b"before")
    copy = shutil.copyfile

    def concurrent_write(src, dst):
        copy(src, dst)
        src.write_bytes(b"changed")

    monkeypatch.setattr(shutil, "copyfile", concurrent_write)
    with pytest.raises(RuntimeError, match="changed during copy"):
        copy_journal(source, tmp_path / "review.db")
