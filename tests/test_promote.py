"""scripts/promote.py の厳格な検証・1回限り昇格テスト。"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import build as build_mod  # noqa: E402
import promote as promote_mod  # noqa: E402


def _make_campaign(cid: str, title: str, *, end: str = "2027-01-31T23:59:59+09:00", confidence: str = "confirmed"):
    return {
        "id": cid,
        "type": "bonus",
        "brand_ids": ["dpoint"],
        "title": title,
        "benefit": {
            "rate_max": None,
            "rate_text": "10Pボーナス",
            "cap_per_use": None,
            "cap_total": None,
            "cap_unit": None,
        },
        "scope": {
            "kind": "stores",
            "store_ids": ["familymart"],
            "prefecture_codes": [],
            "municipality": None,
        },
        "period": {
            "start": "2026-12-01T00:00:00+09:00",
            "end": end,
        },
        "entry": {
            "required": False,
            "url": None,
        },
        "conditions": "テスト条件",
        "official_url": "https://www.family.co.jp/campaign/pointplus.html",
        "evidence_quote": "10P",
        "confidence": confidence,
        "source_id": "familymart-offers",
        "first_seen": "2026-12-27",
        "last_verified": "2026-12-27",
        "status_override": None,
    }


def _setup_env(tmp_path: Path, monkeypatch, *, old_count: int = 12, add_count: int = 6):
    monkeypatch.setenv("POIKATSU_NOW", "2026-12-27T14:00:00+09:00")
    data_dir = tmp_path / "data"
    dist_dir = tmp_path / "dist"
    reports_dir = tmp_path / "reports"
    data_dir.mkdir()
    (dist_dir / "live").mkdir(parents=True)
    (dist_dir / "staging").mkdir(parents=True)
    reports_dir.mkdir()

    master = build_mod.load_master()
    config = build_mod.load_config()

    old_campaigns = [_make_campaign(f"cp-000000000{i:x}", f"既存企画{i}") for i in range(old_count)]
    old_live = build_mod.make_bundle(old_campaigns, master, config, "live")
    old_live["meta"]["data_version"] = "2026-12-27-0651"
    live_path = dist_dir / "live" / "poikatsu.json"
    live_bytes = (json.dumps(old_live, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    live_path.write_bytes(live_bytes)

    new_only = [_make_campaign(f"cp-100000000{i:x}", f"新規企画{i}") for i in range(add_count)]
    all_campaigns = old_campaigns + new_only
    (data_dir / "campaigns.json").write_text(
        json.dumps(all_campaigns, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    staging = build_mod.make_bundle(all_campaigns, master, config, "staging")
    staging_path = dist_dir / "staging" / "poikatsu.json"
    staging_bytes = (json.dumps(staging, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    staging_path.write_bytes(staging_bytes)

    params = {
        "approved_staging_sha256": promote_mod.sha256_bytes(staging_bytes),
        "approved_candidate_ids_sha256": promote_mod.sha256_ids([c["id"] for c in all_campaigns]),
        "approved_new_ids_sha256": promote_mod.sha256_ids([c["id"] for c in new_only]),
        "expected_live_version": "2026-12-27-0651",
        "expected_live_sha256": promote_mod.sha256_bytes(live_bytes),
        "reason": "全件照合済みのため1回限り昇格",
        "approved_by": "repo-admin",
        "data_dir": data_dir,
        "dist_dir": dist_dir,
        "reports_dir": reports_dir,
    }
    return params, old_live, all_campaigns, data_dir, dist_dir, reports_dir


def test_promote_valid_and_replay_rejected(tmp_path, monkeypatch):
    params, _, _, data_dir, dist_dir, reports_dir = _setup_env(tmp_path, monkeypatch)
    res = promote_mod.promote(**params)
    assert res["ok"] is True
    assert res["mode"] == "promote"
    assert res["old_count"] == 12
    assert res["new_count"] == 18
    assert res["new_ids_count"] == 6
    assert (dist_dir / "live" / "history" / "2026-12-27-0651.json").exists()
    assert (data_dir / "promotion_approvals.jsonl").exists()
    assert (reports_dir / "runs.jsonl").exists()
    new_live = json.loads((dist_dir / "live" / "poikatsu.json").read_text(encoding="utf-8"))
    assert len(new_live["campaigns"]) == 18

    # 再実行拒否（live SHAも一致させ直しても承認済みハッシュで拒否）
    with pytest.raises(ValueError, match="既に昇格適用済み"):
        promote_mod.promote(**params)


def test_promote_rejects_bad_hashes(tmp_path, monkeypatch):
    params, *_ = _setup_env(tmp_path, monkeypatch)
    for key in ("approved_staging_sha256", "approved_candidate_ids_sha256", "approved_new_ids_sha256"):
        bad = {**params, key: "0" * 64}
        with pytest.raises(ValueError, match="不一致"):
            promote_mod.promote(**bad)


def test_promote_rejects_live_conflict(tmp_path, monkeypatch):
    params, *_ = _setup_env(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="現行 live バージョン不一致"):
        promote_mod.promote(**{**params, "expected_live_version": "2026-12-26-0000"})
    with pytest.raises(ValueError, match="現行 live SHA-256 不一致"):
        promote_mod.promote(**{**params, "expected_live_sha256": "f" * 64})


def test_promote_rejects_staging_mismatch_with_source(tmp_path, monkeypatch):
    params, _, all_campaigns, data_dir, *_ = _setup_env(tmp_path, monkeypatch)
    tampered = list(all_campaigns)
    tampered[0] = {**tampered[0], "title": "改ざん済み"}
    (data_dir / "campaigns.json").write_text(
        json.dumps(tampered, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="再生成した内容が承認済み staging"):
        promote_mod.promote(**params)


def test_promote_rejects_expired(tmp_path, monkeypatch):
    params, *_ = _setup_env(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="有効期限"):
        promote_mod.promote(**{**params, "expires_at": "2026-12-27T13:00:00+09:00"})


def test_promote_rejects_active_deletion(tmp_path, monkeypatch):
    params, _, all_campaigns, data_dir, dist_dir, _ = _setup_env(tmp_path, monkeypatch)
    # 既存1件を消した staging を作り直してハッシュを合わせても削除検査で拒否
    subset = all_campaigns[1:]
    master = build_mod.load_master()
    config = build_mod.load_config()
    (data_dir / "campaigns.json").write_text(
        json.dumps(subset, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    stg = build_mod.make_bundle(subset, master, config, "staging")
    stg_bytes = (json.dumps(stg, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    (dist_dir / "staging" / "poikatsu.json").write_bytes(stg_bytes)
    with pytest.raises(ValueError, match="既存の有効な live キャンペーンが削除"):
        promote_mod.promote(
            **{
                **params,
                "approved_staging_sha256": promote_mod.sha256_bytes(stg_bytes),
                "approved_candidate_ids_sha256": promote_mod.sha256_ids([c["id"] for c in subset]),
            }
        )


def test_verify_github_admin():
    def _ok(*_args, **_kwargs):
        return SimpleNamespace(status_code=200, json=lambda: {"permission": "admin"})

    def _non_admin(*_args, **_kwargs):
        return SimpleNamespace(status_code=200, json=lambda: {"permission": "write"})

    promote_mod.verify_github_admin("owner/repo", "admin-user", "tok", getter=_ok)
    with pytest.raises(PermissionError, match="管理者のみ"):
        promote_mod.verify_github_admin("owner/repo", "writer-user", "tok", getter=_non_admin)


def test_normal_anomaly_brake_still_active(monkeypatch):
    """通常の detect_anomaly（30%上限）が維持されていることを確認する。"""
    monkeypatch.setenv("POIKATSU_NOW", "2026-12-27T14:00:00+09:00")
    config = build_mod.load_config()
    assert config["anomaly"]["max_change_ratio"] == 0.3
    old_bundle = {"campaigns": [_make_campaign(f"cp-a{i:09d}", f"旧{i}") for i in range(14)]}
    new_bundle = {"campaigns": [_make_campaign(f"cp-a{i:09d}", f"旧{i}") for i in range(14)] +
                  [_make_campaign(f"cp-b{i:09d}", f"新{i}") for i in range(57)]}
    problems = build_mod.detect_anomaly(new_bundle, old_bundle, config)
    assert any("急変" in p for p in problems)
