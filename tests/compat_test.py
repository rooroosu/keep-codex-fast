#!/usr/bin/env python3
"""Compatibility tests for the current Codex thread schema."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import io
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
    spec = importlib.util.spec_from_file_location("keep_codex_fast_compat", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["keep_codex_fast_compat"] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    module._codex_processes_running_impl = module.codex_processes_running
    module.codex_processes_running = lambda: []
    module.top_node_processes = lambda details=False: module.report("top_node_processes skipped")
    return module


def digest_tree(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*"), key=lambda item: item.as_posix().lower()):
        relative = path.relative_to(root).as_posix()
        digest.update(relative.encode("utf-8"))
        digest.update(b"d" if path.is_dir() else b"f")
        if path.is_file():
            digest.update(path.read_bytes())
    return digest.hexdigest()


def create_current_home(root: Path) -> tuple[Path, dict[str, str]]:
    home = root / ".codex"
    sessions = home / "sessions" / "2026" / "01" / "01"
    sessions.mkdir(parents=True)
    (home / ".codex-global-state.json").write_text(
        json.dumps({"pinned-thread-ids": ["legacy-pinned"]}),
        encoding="utf-8",
    )
    (home / "config.toml").write_text("", encoding="utf-8")
    now_ms = int(time.time() * 1000)
    old_ms = now_ms - 60 * 86400 * 1000
    recent_ms = now_ms - 86400 * 1000
    identifiers = {
        "old": "00000000-0000-0000-0000-000000000001",
        "db_pinned": "00000000-0000-0000-0000-000000000002",
        "recency_recent": "00000000-0000-0000-0000-000000000003",
        "legacy_pinned": "legacy-pinned",
        "explicit_title": "00000000-0000-0000-0000-000000000005",
        "archived": "00000000-0000-0000-0000-000000000006",
    }
    paths: dict[str, Path] = {}
    for key, thread_id in identifiers.items():
        path = sessions / f"rollout-{thread_id}.jsonl"
        path.write_text(json.dumps({"thread": key}) + "\n", encoding="utf-8")
        paths[key] = path

    conn = sqlite3.connect(home / "state_5.sqlite")
    conn.execute(
        """
        create table threads (
          id text primary key,
          rollout_path text not null,
          created_at integer not null,
          updated_at integer not null,
          updated_at_ms integer,
          recency_at integer not null,
          recency_at_ms integer not null,
          title text not null,
          name text,
          first_user_message text not null,
          preview text not null,
          archived integer not null default 0,
          archived_at integer,
          is_pinned integer not null default 0,
          cwd text not null
        )
        """
    )

    def insert(
        key: str,
        *,
        recency_ms: int = old_ms,
        updated_ms: int = old_ms,
        pinned: int = 0,
        archived: int = 0,
        explicit_title: bool = False,
    ) -> None:
        first = f"한국어 first {key} " + ("x" * 600)
        preview = f"한국어 preview {key} " + ("y" * 500)
        title = ("Explicit title " + ("z" * 300)) if explicit_title else first
        conn.execute(
            "insert into threads values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                identifiers[key],
                str(paths[key]),
                old_ms // 1000,
                updated_ms // 1000,
                updated_ms,
                recency_ms // 1000,
                recency_ms,
                title,
                f"Preserved name {key}",
                first,
                preview,
                archived,
                old_ms // 1000 if archived else None,
                pinned,
                r"\\?\C:\Workspace\테스트",
            ),
        )

    insert("old")
    insert("db_pinned", pinned=1)
    insert("recency_recent", recency_ms=recent_ms, updated_ms=old_ms)
    insert("legacy_pinned")
    insert("explicit_title", explicit_title=True)
    insert("archived", archived=1)
    conn.commit()
    conn.close()
    return home, identifiers


def args_for(home: Path, backup: Path, **overrides):
    values = {
        "apply": False,
        "dry_run_apply": False,
        "backup_only": False,
        "details": False,
        "wait_for_codex_exit": False,
        "wait_timeout_seconds": 1,
        "codex_home": str(home),
        "backup_root": str(backup),
        "archive_older_than_days": 30,
        "worktree_older_than_days": 30,
        "rotate_logs_above_mb": 64,
        "thread_title_limit": 120,
        "thread_preview_limit": 240,
        "repair_thread_metadata_bloat": False,
        "archive_sessions": False,
        "normalize_extended_paths": False,
        "prune_config": False,
        "move_stale_worktrees": False,
        "rotate_logs": False,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def test_report_is_read_only(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        home, _ = create_current_home(Path(td))
        before = digest_tree(home)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            assert module.run(args_for(home, Path(td) / "backup")) == 0
        assert digest_tree(home) == before
        assert not (Path(td) / "backup").exists()
        assert "thread_preview_column preview" in output.getvalue()


def test_apply_restore_and_idempotency(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        home, identifiers = create_current_home(root)
        backup = root / "backup"
        run_args = args_for(
            home,
            backup,
            apply=True,
            archive_sessions=True,
            repair_thread_metadata_bloat=True,
        )
        assert module.run(run_args) == 0
        conn = sqlite3.connect(home / "state_5.sqlite")
        rows = {
            row[0]: row[1:]
            for row in conn.execute(
                "select id, archived, title, name, first_user_message, preview, is_pinned from threads"
            )
        }
        conn.close()
        assert rows[identifiers["old"]][0] == 1
        assert rows[identifiers["explicit_title"]][0] == 1
        assert rows[identifiers["db_pinned"]][0] == 0
        assert rows[identifiers["recency_recent"]][0] == 0
        assert rows[identifiers["legacy_pinned"]][0] == 0
        assert rows[identifiers["archived"]][0] == 1
        for values in rows.values():
            _, _, name, first, preview, _ = values
            assert name is None or name.startswith("Preserved name")
            assert len(first) > 500
        for key in ("old", "recency_recent", "explicit_title"):
            assert len(rows[identifiers[key]][4]) <= 240
        assert len(rows[identifiers["db_pinned"]][4]) > 400
        assert len(rows[identifiers["legacy_pinned"]][4]) > 400
        explicit = rows[identifiers["explicit_title"]]
        assert len(explicit[1]) > 120

        second_backup = root / "backup-second"
        second_output = io.StringIO()
        with contextlib.redirect_stdout(second_output):
            assert module.run(
                args_for(
                    home,
                    second_backup,
                    apply=True,
                    archive_sessions=True,
                    repair_thread_metadata_bloat=True,
                )
            ) == 0
        assert "old_session_candidates 0" in second_output.getvalue()
        assert "thread_metadata_repair_candidates 0" in second_output.getvalue()

        os.spawnv(os.P_WAIT, sys.executable, [sys.executable, str(backup / "restore-sessions.py")])
        os.spawnv(
            os.P_WAIT,
            sys.executable,
            [sys.executable, str(backup / "restore-thread-metadata.py")],
        )
        conn = sqlite3.connect(home / "state_5.sqlite")
        old_row = conn.execute(
            "select archived, length(title), length(first_user_message), length(preview), name "
            "from threads where id=?",
            (identifiers["old"],),
        ).fetchone()
        conn.close()
        assert old_row[0] == 0
        assert old_row[1] > 500
        assert old_row[2] > 500
        assert old_row[3] > 400
        assert old_row[4] == "Preserved name old"


def test_process_probe_failure_blocks_apply(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        home, _ = create_current_home(root)
        before = digest_tree(home)
        module.codex_processes_running = lambda: ["process_probe_failed"]
        result = module.run(
            args_for(home, root / "backup", apply=True, archive_sessions=True)
        )
        assert result == 3
        assert digest_tree(home) == before
        assert not (root / "backup").exists()
        module.codex_processes_running = lambda: []


def test_dry_run_apply_blocks_without_writes(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        home, _ = create_current_home(root)
        before = digest_tree(home)
        module.codex_processes_running = lambda: ["active-codex"]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = module.run(
                args_for(
                    home,
                    root / "backup",
                    dry_run_apply=True,
                    archive_sessions=True,
                    repair_thread_metadata_bloat=True,
                    rotate_logs=True,
                )
            )
        assert result == 3
        assert digest_tree(home) == before
        assert not (root / "backup").exists()
        assert "requested_mode apply-dry-run" in output.getvalue()
        assert "apply_skipped_codex_running" in output.getvalue()
        module.codex_processes_running = lambda: []


def test_macos_process_guard_detects_wrappers_without_matching_maintenance(module) -> None:
    samples = """\
  101 codex            /opt/homebrew/bin/codex exec --full-auto
  102 node             /opt/homebrew/bin/node /opt/homebrew/bin/codex --cd /Users/minwoopark/Workspace/TM-Krosiny-OS
  103 codex-aarch64-ap /Users/minwoopark/.local/share/codex/vendor/aarch64-apple-darwin/codex exec
  104 Python           /usr/bin/python3 /private/tmp/keep-codex-fast-review/scripts/keep_codex_fast.py --apply
  105 zsh              /bin/zsh -lc python3 scripts/keep_codex_fast.py
"""
    original_system = module.platform.system
    original_check_output = module.subprocess.check_output
    try:
        module.platform.system = lambda: "Darwin"
        module.subprocess.check_output = lambda *args, **kwargs: samples
        hits = module._codex_processes_running_impl()
    finally:
        module.platform.system = original_system
        module.subprocess.check_output = original_check_output
    assert len(hits) == 3
    assert any("/opt/homebrew/bin/codex" in hit for hit in hits)
    assert any("vendor/aarch64-apple-darwin/codex" in hit for hit in hits)
    assert all("keep_codex_fast.py" not in hit for hit in hits)


def test_move_failure_preserves_home(module) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        home, _ = create_current_home(root)
        before = digest_tree(home)
        original_move = module.move_with_retry

        def fail_move(source, destination, attempts=5):
            raise PermissionError("injected move failure")

        module.move_with_retry = fail_move
        try:
            try:
                module.run(
                    args_for(
                        home,
                        root / "backup",
                        apply=True,
                        archive_sessions=True,
                    )
                )
            except PermissionError:
                pass
            else:
                raise AssertionError("injected move failure must propagate")
        finally:
            module.move_with_retry = original_move
        assert digest_tree(home) == before
        assert (root / "backup" / "state_5.sqlite").exists()


def test_cp949_console_is_safe(module) -> None:
    original_stdout = sys.stdout
    buffer = io.BytesIO()
    wrapped = io.TextIOWrapper(buffer, encoding="cp949", errors="strict")
    try:
        sys.stdout = wrapped
        module.report("한국어 detail ✅")
        wrapped.flush()
        rendered = buffer.getvalue()
    finally:
        sys.stdout = original_stdout
        wrapped.close()
    assert rendered


def main() -> int:
    module = load_module()
    test_report_is_read_only(module)
    test_apply_restore_and_idempotency(module)
    test_process_probe_failure_blocks_apply(module)
    test_dry_run_apply_blocks_without_writes(module)
    test_macos_process_guard_detects_wrappers_without_matching_maintenance(module)
    test_move_failure_preserves_home(module)
    test_cp949_console_is_safe(module)
    print("compat tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
