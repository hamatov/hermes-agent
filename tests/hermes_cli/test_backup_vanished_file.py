"""Regression tests for the full-backup scan→write race.

``hermes backup -o`` scans every file under HERMES_HOME first, then spends ~minutes
writing the archive. A cron job pruning ``cron/output/*.md`` in that window deleted a
file between the scan and the write, and the old code treated the resulting
``FileNotFoundError`` as a fatal, incomplete archive (exit 1) — so ``set -e`` in
``/opt/hermes/backup.sh`` aborted before age/upload. A vanished file is a transient
race, not a broken archive: it must be skipped with a warning while the archive still
completes over the files that remain, and ``run_backup`` must return True (exit 0) so
the age/upload pipeline continues.
"""

import logging
import zipfile
from argparse import Namespace
from pathlib import Path


def _make_tree(root: Path) -> None:
    """A minimal HERMES_HOME with a cron/output dir whose files can race with the scan."""
    (root / "config.yaml").write_text("model:\n  provider: openrouter\n")
    (root / ".env").write_text("OPENROUTER_API_KEY=sk-test-123\n")
    (root / "cron").mkdir()
    (root / "cron" / "jobs.json").write_text("[]")
    (root / "cron" / "output").mkdir()
    (root / "cron" / "output" / "job-123.md").write_text("# cron output\n")
    (root / "cron" / "output" / "job-456.md").write_text("# another cron output\n")
    (root / "logs").mkdir()
    (root / "logs" / "agent.log").write_text("log line\n")


def _point_home(tmp_path, monkeypatch, hermes_home: Path) -> None:
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)


def test_vanished_file_between_scan_and_write_is_skipped_and_logged(
    tmp_path, monkeypatch, caplog
):
    """A file pruned after the scan but before the write must not abort the backup.

    The archive completes over the remaining files, the vanished file is reported as a
    warning (logged), and ``run_backup`` returns True — the caller's exit code stays 0,
    so the age/upload step of the backup script still runs.
    """
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    _make_tree(hermes_home)
    vanishing = hermes_home / "cron" / "output" / "job-456.md"

    _point_home(tmp_path, monkeypatch, hermes_home)

    import hermes_cli.backup as backup_mod
    from hermes_cli.backup import run_backup

    real_write = backup_mod._write_zip_file

    def delete_then_write(zf, path, arcname):
        # Simulate the cron/output prune landing between the scan and this write.
        if arcname == "cron/output/job-456.md":
            vanishing.unlink()
        return real_write(zf, path, arcname)

    monkeypatch.setattr(backup_mod, "_write_zip_file", delete_then_write)

    out_zip = tmp_path / "backup.zip"
    with caplog.at_level(logging.WARNING, logger="hermes_cli.backup"):
        result = run_backup(Namespace(output=str(out_zip)))

    assert result is True
    assert out_zip.exists()
    with zipfile.ZipFile(out_zip, "r") as zf:
        names = zf.namelist()
    # The vanished file is absent, but every other file still landed.
    assert "cron/output/job-456.md" not in names
    assert "cron/output/job-123.md" in names
    assert "config.yaml" in names
    assert "logs/agent.log" in names
    # The skip was logged as a warning naming the vanished file.
    assert any(
        "cron/output/job-456.md" in r.getMessage() for r in caplog.records
    ), [r.getMessage() for r in caplog.records]


def test_real_read_error_on_existing_file_stays_fatal(tmp_path, monkeypatch):
    """An existing-but-unreadable file (permission denied) is a real error, not a race.

    ``run_backup`` must still return False so the caller exits non-zero and does not
    publish a partial archive as success.
    """
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    _make_tree(hermes_home)

    _point_home(tmp_path, monkeypatch, hermes_home)

    import hermes_cli.backup as backup_mod
    from hermes_cli.backup import run_backup

    real_write = backup_mod._write_zip_file

    def deny_then_write(zf, path, arcname):
        if arcname == "cron/output/job-123.md":
            raise PermissionError(13, "Permission denied")
        return real_write(zf, path, arcname)

    monkeypatch.setattr(backup_mod, "_write_zip_file", deny_then_write)

    out_zip = tmp_path / "backup.zip"
    assert run_backup(Namespace(output=str(out_zip))) is False
