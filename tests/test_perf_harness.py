"""A short run of the load harness, so it keeps working between the weekly runs."""

import argparse
import csv
import json

import pytest

from tests.perf.harness import markdown, run


@pytest.mark.timeout(180)
async def test_harness_short_run(tmp_path):
    out = tmp_path / "perf"
    args = argparse.Namespace(
        monitors=12,
        minutes=0.25,
        interval=20,
        sample_seconds=3,
        idle_seconds=2,
        flap_minutes=0.1,
        radio_drop_minutes=0.1,
        out=str(out),
    )
    summary = await run(args)
    assert summary["server_alive_at_end"]
    assert summary["idle_rss_mb"] > 0
    rows = list(csv.DictReader((out / "samples.csv").open()))
    assert len(rows) >= 2 and all(float(r["rss_mb"]) > 0 for r in rows)
    assert json.loads((out / "summary.json").read_text()) == summary
    assert "| idle_rss_mb |" in markdown(summary)
