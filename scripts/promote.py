"""承認済みの staging 候補セットを1回限りで本番 live へ昇格する。

- config/pipeline.yaml の anomaly 閾値や通常 build.py の安全ブレーキは変更しない。
- workflow_dispatch（リポ管理者のみ）から呼ばれることを前提とし、
  staging ファイル実ハッシュ、全候補 ID ハッシュ、新規 ID ハッシュ、現行 live バージョン/ハッシュ、
  正本 data/campaigns.json からの再生成内容一致、有効期限、二重実行防止、既存 active 削除ゼロ、
  未確認/終了混入ゼロ、require_publishable、容量上限（2MB）をすべて検証する。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
from copy import deepcopy
from pathlib import Path
from typing import Callable

import requests

from build import MAX_BYTES, make_bundle, require_publishable
from common import (
    DATA_DIR,
    DIST_DIR,
    REPORTS_DIR,
    append_run_log,
    campaign_status,
    is_live,
    load_config,
    load_json,
    load_master,
    now_jst,
    parse_dt,
    save_json,
)

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
APPROVALS_FILE = DATA_DIR / "promotion_approvals.jsonl"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_ids(ids: list[str]) -> str:
    return hashlib.sha256(json.dumps(sorted(ids), ensure_ascii=False).encode("utf-8")).hexdigest()


def strip_volatile_meta(bundle: dict) -> dict:
    out = deepcopy(bundle)
    meta = out.get("meta")
    if isinstance(meta, dict):
        meta.pop("data_version", None)
        meta.pop("generated_at", None)
        meta.pop("channel", None)
    return out


def verify_github_admin(
    repo: str,
    actor: str,
    token: str,
    getter: Callable = requests.get,
) -> None:
    if not repo or not actor or not token:
        raise ValueError("管理者確認に必要な情報（GITHUB_REPOSITORY / GITHUB_ACTOR / GITHUB_TOKEN）が不足しています")
    url = f"https://api.github.com/repos/{repo}/collaborators/{actor}/permission"
    resp = getter(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout=20,
    )
    if resp.status_code != 200:
        raise PermissionError(f"管理者権限の確認に失敗しました（HTTP {resp.status_code}）")
    perm = (resp.json() or {}).get("permission")
    if perm != "admin":
        raise PermissionError(f"リポジトリ管理者のみ実行可能です（actor={actor}, permission={perm}）")


def load_approvals(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def append_approval(path: Path, entry: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def promote(
    *,
    approved_staging_sha256: str,
    approved_candidate_ids_sha256: str,
    approved_new_ids_sha256: str,
    expected_live_version: str,
    expected_live_sha256: str,
    reason: str,
    approved_by: str,
    issue_number: str | None = None,
    expires_at: str | None = None,
    data_dir: Path | None = None,
    dist_dir: Path | None = None,
    reports_dir: Path | None = None,
) -> dict:
    data_dir = data_dir or DATA_DIR
    dist_dir = dist_dir or DIST_DIR
    reports_dir = reports_dir or REPORTS_DIR
    approvals_path = data_dir / "promotion_approvals.jsonl"
    staging_path = dist_dir / "staging" / "poikatsu.json"
    live_path = dist_dir / "live" / "poikatsu.json"

    for label, val in (
        ("approved_staging_sha256", approved_staging_sha256),
        ("approved_candidate_ids_sha256", approved_candidate_ids_sha256),
        ("approved_new_ids_sha256", approved_new_ids_sha256),
        ("expected_live_sha256", expected_live_sha256),
    ):
        if not SHA256_RE.match(val or ""):
            raise ValueError(f"{label} の形式が不正です（64桁小文字16進 SHA-256 が必要）")

    reason = (reason or "").strip()
    if not reason:
        raise ValueError("承認理由（reason）が空です")
    if not (approved_by or "").strip():
        raise ValueError("承認者（approved_by）が空です")
    if not (expected_live_version or "").strip():
        raise ValueError("expected_live_version が空です")

    now = now_jst()
    if expires_at and expires_at.strip():
        exp = parse_dt(expires_at.strip())
        if now > exp:
            raise ValueError(f"承認の有効期限が切れています（expires_at={expires_at.strip()}）")

    config = load_config()
    if not config.get("publish_to_live"):
        raise ValueError("config/pipeline.yaml の publish_to_live が true ではありません")

    if not staging_path.exists():
        raise FileNotFoundError(f"staging ファイルが見つかりません: {staging_path}")
    if not live_path.exists():
        raise FileNotFoundError(f"現行 live ファイルが見つかりません: {live_path}")

    # 二重実行防止（1回限り）
    existing_approvals = load_approvals(approvals_path)
    for rec in existing_approvals:
        if rec.get("approved_staging_sha256") == approved_staging_sha256:
            raise ValueError("この staging SHA-256 は既に昇格適用済みです（1回限り）")
        if (
            rec.get("approved_candidate_ids_sha256") == approved_candidate_ids_sha256
            and rec.get("expected_live_sha256") == expected_live_sha256
        ):
            raise ValueError("同一の候補セット・現行 live に対する昇格は既に適用済みです（1回限り）")

    # 現行 live 照合
    old_live_bytes = live_path.read_bytes()
    actual_live_sha = sha256_bytes(old_live_bytes)
    if actual_live_sha != expected_live_sha256:
        raise ValueError(f"現行 live SHA-256 不一致（expected={expected_live_sha256}, actual={actual_live_sha}）")
    old_live = json.loads(old_live_bytes.decode("utf-8"))
    actual_live_version = (old_live.get("meta") or {}).get("data_version")
    if actual_live_version != expected_live_version:
        raise ValueError(
            f"現行 live バージョン不一致（expected={expected_live_version}, actual={actual_live_version}）"
        )

    # staging 実ファイル SHA-256 照合
    staging_bytes = staging_path.read_bytes()
    actual_staging_sha = sha256_bytes(staging_bytes)
    if actual_staging_sha != approved_staging_sha256:
        raise ValueError(
            f"staging SHA-256 不一致（expected={approved_staging_sha256}, actual={actual_staging_sha}）"
        )
    staging = json.loads(staging_bytes.decode("utf-8"))
    if (staging.get("meta") or {}).get("channel") != "staging":
        raise ValueError("staging ファイルの meta.channel が 'staging' ではありません")

    # 正本からの再生成・整合検証（require_publishable を含む）
    master = load_master()
    campaigns = load_json(data_dir / "campaigns.json", [])
    require_publishable(campaigns)
    regen_staging = make_bundle(campaigns, master, config, "staging")
    if strip_volatile_meta(regen_staging) != strip_volatile_meta(staging):
        raise ValueError("正本から再生成した内容が承認済み staging スナップショットと一致しません")

    # live バンドル生成・容量チェック
    new_live = make_bundle(campaigns, master, config, "live")
    encoded_live = json.dumps(new_live, ensure_ascii=False, indent=2) + "\n"
    if len(encoded_live.encode("utf-8")) > MAX_BYTES:
        raise ValueError("配信ファイルが2MBを超えました")

    # 候補内容チェック（未確認・終了混入ゼロ、既存 active 削除ゼロ）
    new_campaigns = new_live.get("campaigns", [])
    for c in new_campaigns:
        if c.get("confidence") != "confirmed":
            raise ValueError(f"未確認の候補が含まれています: {c.get('id')}")
        if campaign_status(c, now) == "ended":
            raise ValueError(f"終了済みの候補が含まれています: {c.get('id')}")

    old_by_id = {c["id"]: c for c in old_live.get("campaigns", [])}
    old_live_ids = {cid for cid, c in old_by_id.items() if is_live(campaign_status(c, now))}
    new_all_ids = [c["id"] for c in new_campaigns]
    new_live_ids = {c["id"] for c in new_campaigns if is_live(campaign_status(c, now))}
    removed = sorted(
        cid for cid in (old_live_ids - new_live_ids)
        if campaign_status(old_by_id[cid], now) != "ended"
    )
    if removed:
        raise ValueError(f"既存の有効な live キャンペーンが削除されています: {removed}")

    # ID ハッシュ照合
    actual_all_ids_sha = sha256_ids(new_all_ids)
    if actual_all_ids_sha != approved_candidate_ids_sha256:
        raise ValueError(
            f"全候補 ID SHA-256 不一致（expected={approved_candidate_ids_sha256}, actual={actual_all_ids_sha}）"
        )
    new_only_ids = [cid for cid in new_all_ids if cid not in old_by_id]
    actual_new_ids_sha = sha256_ids(new_only_ids)
    if actual_new_ids_sha != approved_new_ids_sha256:
        raise ValueError(
            f"新規候補 ID SHA-256 不一致（expected={approved_new_ids_sha256}, actual={actual_new_ids_sha}）"
        )

    # 旧 live 履歴退避
    hist_dir = dist_dir / "live" / "history"
    hist_dir.mkdir(parents=True, exist_ok=True)
    hist_file = hist_dir / f"{expected_live_version}.json"
    shutil.copyfile(live_path, hist_file)
    keep = int(config.get("bundle", {}).get("keep_history", 7))
    files = sorted(p for p in hist_dir.glob("*.json"))
    for p in files[:-keep] if len(files) > keep else []:
        p.unlink()

    # 本番 live 書き込み（一時ファイル→原子置換）
    tmp_live = live_path.with_suffix(live_path.suffix + ".tmp")
    tmp_live.write_text(encoded_live, encoding="utf-8")
    tmp_live.replace(live_path)
    new_live_sha = sha256_bytes(live_path.read_bytes())

    audit_entry = {
        "date": now.isoformat(timespec="seconds"),
        "mode": "promote",
        "ok": True,
        "approved_by": approved_by,
        "reason": reason,
        "issue_number": (issue_number or "").strip() or None,
        "expires_at": (expires_at or "").strip() or None,
        "approved_staging_sha256": approved_staging_sha256,
        "approved_candidate_ids_sha256": approved_candidate_ids_sha256,
        "approved_new_ids_sha256": approved_new_ids_sha256,
        "expected_live_version": expected_live_version,
        "expected_live_sha256": expected_live_sha256,
        "new_live_version": new_live["meta"]["data_version"],
        "new_live_sha256": new_live_sha,
        "old_count": len(old_live.get("campaigns", [])),
        "new_count": len(new_campaigns),
        "new_ids_count": len(new_only_ids),
        "history_file": f"dist/live/history/{expected_live_version}.json",
    }
    append_approval(approvals_path, audit_entry)

    # runs.jsonl に追記（テスト時の分離に対応）
    if reports_dir == REPORTS_DIR:
        append_run_log(audit_entry)
    else:
        reports_dir.mkdir(parents=True, exist_ok=True)
        with (reports_dir / "runs.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(audit_entry, ensure_ascii=False) + "\n")
    return audit_entry


def main() -> int:
    from common import setup_utf8_stdout

    setup_utf8_stdout()
    if os.environ.get("REQUIRE_ADMIN", "1") == "1":
        verify_github_admin(
            os.environ.get("GITHUB_REPOSITORY", ""),
            os.environ.get("GITHUB_ACTOR", ""),
            os.environ.get("GITHUB_TOKEN", ""),
        )
    res = promote(
        approved_staging_sha256=os.environ.get("APPROVED_STAGING_SHA256", ""),
        approved_candidate_ids_sha256=os.environ.get("APPROVED_CANDIDATE_IDS_SHA256", ""),
        approved_new_ids_sha256=os.environ.get("APPROVED_NEW_IDS_SHA256", ""),
        expected_live_version=os.environ.get("EXPECTED_LIVE_VERSION", ""),
        expected_live_sha256=os.environ.get("EXPECTED_LIVE_SHA256", ""),
        reason=os.environ.get("APPROVAL_REASON", ""),
        approved_by=os.environ.get("GITHUB_ACTOR", ""),
        issue_number=os.environ.get("ANOMALY_ISSUE_NUMBER", ""),
        expires_at=os.environ.get("APPROVAL_EXPIRES_AT", ""),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
