#!/usr/bin/env python3
"""Validate apply/restore on a sanitized clone of the current local state DB."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "keep_codex_fast.py"


def load_module():
    spec = importlib.util.spec_from_file_location("keep_codex_fast_real_clone", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["keep_codex_fast_real_clone"] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    module.codex_processes_running = lambda: []
    module.top_node_processes = lambda details=False: module.report("top_node_processes skipped")
    return module


def sanitize_text(value: str | None, marker: str) -> str | None:
    if value is None:
        return None
    length = len(value)
    if length == 0:
        return ""
    seed = f"{marker}-"
    return (seed * ((length // len(seed)) + 1))[:length]


def make_args(home: Path, backup: Path, **overrides):
    values = {
        "apply": True,
        "backup_only": False,
        "details": False,
        "wait_for_codex_exit": False,
        "wait_timeout_seconds": 1,
        "codex_home": str(home),
        "backup_root": str(backup),
        "archive_older_than_days": 30,
        "worktree_older_than_days": 30,
        "rotate_logs_above_mb": 0,
        "thread_title_limit": 120,
        "thread_preview_limit": 240,
        "repair_thread_metadata_bloat": True,
        "archive_sessions": True,
        "normalize_extended_paths": False,
        "prune_config": False,
        "move_stale_worktrees": False,
        "rotate_logs": True,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def snapshot(conn: sqlite3.Connection) -> dict[str, tuple]:
    columns = {row[1] for row in conn.execute("pragma table_info(threads)")}
    wanted = [
        "id",
        "rollout_path",
        "archived",
        "archived_at",
        "title",
        "name",
        "first_user_message",
        "preview",
        "is_pinned",
        "updated_at",
        "updated_at_ms",
        "recency_at",
        "recency_at_ms",
    ]
    selected = [column for column in wanted if column in columns]
    query = "select " + ",".join(f'"{column}"' for column in selected) + " from threads order by id"
    return {str(row[0]): tuple(row[1:]) for row in conn.execute(query)}


def create_sanitized_clone(source_db: Path, root: Path) -> tuple[Path, int]:
    home = root / ".codex"
    home.mkdir()
    staging = root / "state-staging.sqlite"
    source = sqlite3.connect(f"{source_db.resolve().as_uri()}?mode=ro", uri=True)
    target = sqlite3.connect(staging)
    source.backup(target)
    source.close()
    target.close()

    conn = sqlite3.connect(staging)
    columns = {row[1] for row in conn.execute("pragma table_info(threads)")}
    text_columns = [
        column
        for column in (
            "title",
            "name",
            "first_user_message",
            "preview",
            "cwd",
            "git_sha",
            "git_branch",
            "git_origin_url",
        )
        if column in columns
    ]
    rows = conn.execute(
        "select id," + ",".join(f'"{column}"' for column in text_columns) + " from threads"
    ).fetchall()
    for row in rows:
        thread_id = str(row[0])
        values = [
            sanitize_text(value, f"{column}-{thread_id[-6:]}")
            for column, value in zip(text_columns, row[1:])
        ]
        assignments = ",".join(f'"{column}"=?' for column in text_columns)
        conn.execute(
            f"update threads set {assignments} where id=?",
            (*values, thread_id),
        )

    sessions = home / "sessions" / "synthetic"
    sessions.mkdir(parents=True)
    active_expr = "coalesce(archived,0)=0" if "archived" in columns else "archived_at is null"
    pinned_expr = "coalesce(is_pinned,0)=0" if "is_pinned" in columns else "1"
    recency_expr = (
        "recency_at_ms"
        if "recency_at_ms" in columns
        else "recency_at*1000"
        if "recency_at" in columns
        else "updated_at_ms"
        if "updated_at_ms" in columns
        else "updated_at*1000"
    )
    cutoff_ms = int((time.time() - 30 * 86400) * 1000)
    candidate_ids = [
        str(row[0])
        for row in conn.execute(
            f"""
            select id from threads
            where {active_expr} and {pinned_expr} and {recency_expr} < ?
            order by {recency_expr}, id
            limit 50
            """,
            (cutoff_ms,),
        )
    ]
    conn.execute('update threads set rollout_path=""')
    for index, thread_id in enumerate(candidate_ids):
        rollout = sessions / f"rollout-{index:03d}.jsonl"
        rollout.write_text(
            json.dumps({"synthetic": index, "padding": "x" * (index * 10)}) + "\n",
            encoding="utf-8",
        )
        conn.execute(
            "update threads set rollout_path=? where id=?",
            (str(rollout), thread_id),
        )
    conn.commit()
    sanitized = home / "state_5.sqlite"
    sanitized_sql = str(sanitized).replace("'", "''")
    conn.execute(f"vacuum into '{sanitized_sql}'")
    conn.close()
    staging.unlink()
    (home / ".codex-global-state.json").write_text(
        json.dumps({"pinned-thread-ids": []}),
        encoding="utf-8",
    )
    (home / "config.toml").write_text("", encoding="utf-8")
    (home / "logs_2.sqlite").write_bytes(b"synthetic-log" * 1024)
    return home, len(candidate_ids)


def main() -> int:
    source_db = Path.home() / ".codex" / "state_5.sqlite"
    if not source_db.exists():
        raise SystemExit("local state DB missing")
    module = load_module()
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        home, candidate_count = create_sanitized_clone(source_db, root)
        conn = sqlite3.connect(home / "state_5.sqlite")
        before = snapshot(conn)
        before_integrity = conn.execute("pragma integrity_check").fetchone()[0]
        before_archived = conn.execute(
            "select count(*) from threads where coalesce(archived,0)=1"
        ).fetchone()[0]
        before_pinned_archived = conn.execute(
            "select count(*) from threads where coalesce(is_pinned,0)=1 "
            "and coalesce(archived,0)=1"
        ).fetchone()[0]
        conn.close()
        assert before_integrity == "ok"
        backup = root / "backup"
        assert module.run(make_args(home, backup)) == 0

        conn = sqlite3.connect(home / "state_5.sqlite")
        assert conn.execute("pragma integrity_check").fetchone()[0] == "ok"
        archived_now = conn.execute(
            "select count(*) from threads where coalesce(archived,0)=1"
        ).fetchone()[0]
        pinned_archived = conn.execute(
            "select count(*) from threads where coalesce(is_pinned,0)=1 "
            "and coalesce(archived,0)=1"
        ).fetchone()[0]
        conn.close()
        assert archived_now - before_archived == candidate_count
        assert pinned_archived == before_pinned_archived
        assert not (home / "logs_2.sqlite").exists()
        assert (backup / "restore-sessions.py").exists()
        assert (backup / "restore-thread-metadata.py").exists()
        assert (backup / "restore-logs.py").exists()

        for script in (
            "restore-sessions.py",
            "restore-thread-metadata.py",
            "restore-logs.py",
        ):
            exit_code = os.spawnv(
                os.P_WAIT,
                sys.executable,
                [sys.executable, str(backup / script)],
            )
            assert exit_code == 0

        conn = sqlite3.connect(home / "state_5.sqlite")
        after = snapshot(conn)
        assert conn.execute("pragma integrity_check").fetchone()[0] == "ok"
        conn.close()
        assert after == before
        assert (home / "logs_2.sqlite").exists()
        print(
            "real clone validation passed "
            f"rows={len(before)} archived_and_restored={candidate_count}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
