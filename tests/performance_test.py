#!/usr/bin/env python3
"""Small deterministic performance check on a sanitized real-schema clone."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import sqlite3
import statistics
import tempfile
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
REAL_CLONE = ROOT / "tests" / "real_clone_validation.py"


def load_real_clone_module():
    spec = importlib.util.spec_from_file_location("real_clone_validation_perf", REAL_CLONE)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def query_samples(db: Path, repetitions: int = 9) -> list[float]:
    samples: list[float] = []
    for _ in range(repetitions):
        conn = sqlite3.connect(db)
        start = time.perf_counter()
        conn.execute(
            "select id,title,preview from threads "
            "where coalesce(archived,0)=0 order by recency_at_ms desc,id desc"
        ).fetchall()
        samples.append(time.perf_counter() - start)
        conn.close()
    return samples[1:]


def preview_payload(db: Path) -> int:
    conn = sqlite3.connect(db)
    result = conn.execute(
        "select coalesce(sum(length(preview)),0) from threads where coalesce(archived,0)=0"
    ).fetchone()[0]
    conn.close()
    return int(result)


def main() -> int:
    real_clone = load_real_clone_module()
    module = real_clone.load_module()
    source_db = Path.home() / ".codex" / "state_5.sqlite"
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        home, _ = real_clone.create_sanitized_clone(source_db, root)
        db = home / "state_5.sqlite"
        before_payload = preview_payload(db)
        before = query_samples(db)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            assert module.run(
                real_clone.make_args(
                    home,
                    root / "backup",
                    archive_sessions=False,
                    rotate_logs=False,
                )
            ) == 0
        after_payload = preview_payload(db)
        after = query_samples(db)
        before_median = statistics.median(before)
        after_median = statistics.median(after)
        reduction = 1 - (after_payload / before_payload)
        ratio = after_median / before_median if before_median else 1.0
        assert reduction >= 0.85
        assert ratio <= 1.25
        print(
            "performance test passed "
            f"preview_reduction={reduction:.1%} "
            f"query_median_before_ms={before_median * 1000:.2f} "
            f"query_median_after_ms={after_median * 1000:.2f} "
            f"ratio={ratio:.2f}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
