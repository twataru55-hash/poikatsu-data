"""Tests for entry.end support and GitHub Actions Playwright/manual workflow guards."""
from __future__ import annotations

import re
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from build import make_bundle
from candidates import match_existing, normalize
from common import ROOT
from daily import run as run_daily
from test_unknown_fields import raw_candidate
from test_validate import BASE, SOURCE, ctx
from validate import validate_candidate


def test_entry_end_normalizes_and_triggers_material_update():
    raw = raw_candidate(BASE)
    before = normalize(raw, SOURCE)
    assert "end" not in before["entry"]

    raw["entry"]["end"] = "2026-10-15"
    after = normalize(raw, SOURCE)
    assert after["entry"]["end"] == "2026-10-15T23:59:59+09:00"
    assert match_existing(after, [before]) == ("changed", before)

    decision, reasons = validate_candidate(after, ctx(only={"V01", "V08"}))
    assert decision == "accept", reasons


def test_entry_end_past_with_future_payment_end_is_allowed():
    raw = raw_candidate(BASE)
    raw["period"]["start"] = "2026-10-01T00:00:00+09:00"
    raw["period"]["end"] = "2026-10-31T23:59:59+09:00"
    raw["entry"]["end"] = "2026-10-02T23:59:59+09:00"  # before POIKATSU_NOW=2026-10-05
    cand = normalize(raw, SOURCE)
    decision, reasons = validate_candidate(cand, ctx(only={"V01", "V08"}))
    assert decision == "accept", reasons


def test_entry_end_after_period_end_is_held():
    raw = raw_candidate(BASE)
    raw["entry"]["end"] = "2026-11-05T23:59:59+09:00"
    cand = normalize(raw, SOURCE)
    decision, reasons = validate_candidate(cand, ctx(only={"V01", "V08"}))
    assert decision == "hold"
    assert any("応募締切" in r for r in reasons)


@pytest.mark.parametrize("bad", ["not-a-date", 123, {}])
def test_bad_entry_end_is_discarded(bad):
    raw = raw_candidate(BASE)
    raw["entry"]["end"] = bad
    assert validate_candidate(normalize(raw, SOURCE), ctx())[0] == "discard"


def test_entry_end_preserved_in_bundle():
    c = deepcopy(BASE)
    c["entry"] = {"required": True, "url": None, "end": "2026-10-15T23:59:59+09:00"}
    master = {"brands": [], "stores": [], "recurring": [], "pr_links": [], "phrases": {}}
    cfg = {"bundle": {"upcoming_within_days": 30}}
    b = make_bundle([c], master, cfg, "live")
    assert b["campaigns"][0]["entry"]["end"] == "2026-10-15T23:59:59+09:00"


def _parse_pw_version(text: str) -> tuple[int, ...]:
    m = re.search(r"playwright==(\d+\.\d+\.\d+)", text)
    assert m, "playwright version pin not found"
    return tuple(int(x) for x in m.group(1).split("."))


def test_workflows_playwright_ubuntu2604_and_manual_guard():
    daily_text = (ROOT / ".github" / "workflows" / "daily.yml").read_text(encoding="utf-8")
    ingest_text = (ROOT / ".github" / "workflows" / "ingest.yml").read_text(encoding="utf-8")
    daily_yml = yaml.safe_load(daily_text)
    ingest_yml = yaml.safe_load(ingest_text)

    # Ubuntu 26.04 support requires Playwright >= 1.61.0
    assert _parse_pw_version(daily_text) >= (1, 61, 0)
    assert _parse_pw_version(ingest_text) >= (1, 61, 0)
    assert "playwright==1.55.0" not in daily_text
    assert "playwright==1.55.0" not in ingest_text

    # Concurrency queue policy must remain intact
    for wf in (daily_yml, ingest_yml):
        assert wf["concurrency"] == {
            "group": "poikatsu-data",
            "queue": "max",
            "cancel-in-progress": False,
        }

    # daily.yml must skip Playwright install when provider is manual
    steps = daily_yml["jobs"]["run"]["steps"]
    pw_step = next(s for s in steps if "Playwright" in s.get("name", ""))
    assert pw_step.get("if") == "steps.mode.outputs.run_api == 'true'"
    mode_idx = next(i for i, s in enumerate(steps) if s.get("id") == "mode")
    pw_idx = steps.index(pw_step)
    assert mode_idx < pw_idx


def test_daily_run_manual_mode_succeeds_without_api(monkeypatch):
    monkeypatch.setattr("daily.load_config", lambda: {"enabled": True, "llm": {"provider": "manual"}})
    res = run_daily()
    assert res["ok"] is True
    assert any("manual" in e for e in res["errors"])
