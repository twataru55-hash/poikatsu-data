"""保留の Issue 化と、承認（approve）・却下（reject）の取り込み（仕様書 §10）。

使い方（GitHub Actions から）:
  python scripts/holds.py process   … approve / reject ラベルを取り込み、7日放置に stale を付ける
GITHUB_TOKEN と GITHUB_REPOSITORY が無いときは、Issue の代わりに reports/holds_local.md に書く（試験用）。
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from datetime import timedelta
from email.utils import parsedate_to_datetime

import requests

from campaign_shape import publication_errors
from common import DATA_DIR, REPORTS_DIR, load_config, load_json, now_jst, parse_dt, save_json, today_str

API = "https://api.github.com"
LABELS = {
    "hold": ("fbca04", "自動公開しなかった候補"),
    "approve": ("0e8a16", "公開してよい"),
    "reject": ("b60205", "公開しない"),
    "stale": ("c5def5", "7日以上放置"),
    "anomaly": ("d93f0b", "異常検知で本番更新を止めた"),
    "fetch-fail": ("5319e7", "取得元の連続失敗"),
}
JSON_BLOCK = re.compile(r"```json\s*(\{.*?\})\s*```", re.S)
WRITE_INTERVAL_SECONDS = 8.0
MAX_RATE_RETRIES = 3
MAX_RATE_WAIT_SECONDS = 600.0


def rate_limit_delay(response, attempt: int) -> float | None:
    """Only retry an explicit rate-limit rejection, never an ambiguous write."""
    message = response.text.lower()
    headers = response.headers
    limited = response.status_code == 429 or (
        response.status_code == 403 and (
            "secondary rate limit" in message or "api rate limit exceeded" in message
            or headers.get("x-ratelimit-remaining") == "0"
        )
    )
    if not limited:
        return None
    delay = 60.0 * (2 ** attempt)
    retry_after = headers.get("retry-after")
    if retry_after:
        try:
            seconds = float(retry_after)
        except ValueError:
            try:
                seconds = parsedate_to_datetime(retry_after).timestamp() - time.time()
            except (ValueError, TypeError, OverflowError):
                return math.inf  # Cannot honor the server's instruction: stop.
        if not math.isfinite(seconds):
            return math.inf
        delay = max(delay, seconds)
    if headers.get("x-ratelimit-remaining") == "0":
        try:
            reset = float(headers["x-ratelimit-reset"]) - time.time() + 1
        except (KeyError, ValueError, OverflowError):
            return math.inf
        if not math.isfinite(reset):
            return math.inf
        delay = max(delay, reset)
    return delay


class ServerError(RuntimeError):
    """A 5xx response may follow a successful write."""


class GitHub:
    def __init__(self):
        self.token = os.environ.get("GITHUB_TOKEN")
        self.repo = os.environ.get("GITHUB_REPOSITORY")
        self.enabled = bool(self.token and self.repo)
        self._last_write_attempt = None
        self._hold_index = None

    def _req(self, method: str, path: str, **kw):
        waited = 0.0
        for attempt in range(MAX_RATE_RETRIES + 1):
            if method.upper() in {"POST", "PATCH", "PUT", "DELETE"}:
                if self._last_write_attempt is not None:
                    remaining = WRITE_INTERVAL_SECONDS - (time.monotonic() - self._last_write_attempt)
                    if remaining > 0:
                        time.sleep(remaining)
                self._last_write_attempt = time.monotonic()
            # Do not retry timeouts/connection errors: a write may already exist.
            r = requests.request(
                method,
                f"{API}/repos/{self.repo}{path}",
                headers={"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json"},
                timeout=30,
                **kw,
            )
            if r.status_code < 300:
                return r.json() if r.text else {}
            delay = rate_limit_delay(r, attempt)
            if delay is None or attempt == MAX_RATE_RETRIES or waited + delay > MAX_RATE_WAIT_SECONDS:
                error = ServerError if 500 <= r.status_code < 600 else RuntimeError
                raise error(f"GitHub API {method} {path}: {r.status_code} {r.text[:200]}")
            print(f"GitHub rate limit: waiting {delay:.0f}s before retry {attempt + 1}/{MAX_RATE_RETRIES}",
                  file=sys.stderr, flush=True)
            time.sleep(delay)
            waited += delay

    def ensure_labels(self) -> None:
        if not self.enabled:
            return
        existing = {l["name"] for l in self._req("GET", "/labels?per_page=100")}
        for name, (color, desc) in LABELS.items():
            if name not in existing:
                self._req("POST", "/labels", json={"name": name, "color": color, "description": desc})

    def create_issue(self, title: str, body: str, labels: list[str]) -> int:
        if not self.enabled:
            REPORTS_DIR.mkdir(parents=True, exist_ok=True)
            with (REPORTS_DIR / "holds_local.md").open("a", encoding="utf-8") as f:
                f.write(f"\n\n## {title}\nlabels: {labels}\n\n{body}\n")
            return 0
        return self._req("POST", "/issues", json={"title": title, "body": body, "labels": labels})["number"]

    def list_issues(self, label: str, state: str = "open") -> list[dict]:
        if not self.enabled:
            return []
        issues = []
        page = 1
        while True:
            query = f"labels={label}&" if label else ""
            batch = self._req("GET", f"/issues?{query}state={state}&per_page=100&page={page}")
            issues.extend(batch)
            if len(batch) < 100:
                return issues
            page += 1

    def find_hold(self, cid: str, *, refresh=False) -> dict | None:
        # Include closed issues and writes where GitHub omitted the label.
        # Cache only complete scans, and discard stale results after a failed POST.
        if refresh:
            self._hold_index = None
        if self._hold_index is None:
            index = {}
            for issue in self.list_issues("", state="all"):
                if "pull_request" in issue:
                    continue
                labels = {label["name"] for label in issue["labels"]}
                if "hold" not in labels and not issue["title"].startswith("[保留]"):
                    continue
                block = JSON_BLOCK.search((issue.get("body") or "").partition("<!-- candidate -->")[2])
                key = json.loads(block[1]).get("id") if block else None
                if not key:
                    raise ValueError(f"Missing candidate ID in #{issue['number']}")
                index.setdefault(key, []).append(issue)
            self._hold_index = index
        matches = self._hold_index.get(cid, [])
        if len(matches) > 1:
            raise ValueError(f"Multiple hold issues for {cid}")
        if not matches:
            if refresh:
                self._hold_index = None
            return None
        issue = matches[0]
        if issue["state"] != "closed" and "hold" not in {l["name"] for l in issue["labels"]}:
            raise ValueError(f"Missing hold label on #{issue['number']}")
        return issue

    def comment(self, number: int, body: str) -> None:
        if self.enabled:
            self._req("POST", f"/issues/{number}/comments", json={"body": body})

    def close(self, number: int, body: str | None = None) -> None:
        if self.enabled:
            if body:
                self.comment(number, body)
            self._req("PATCH", f"/issues/{number}", json={"state": "closed"})

    def add_labels(self, number: int, labels: list[str]) -> None:
        if self.enabled:
            self._req("POST", f"/issues/{number}/labels", json={"labels": labels})

    def remove_label(self, number: int, label: str) -> None:
        if self.enabled:
            try:
                self._req("DELETE", f"/issues/{number}/labels/{label}")
            except RuntimeError:
                pass


def _field_table(c: dict) -> str:
    b, s, p, e = c.get("benefit", {}), c.get("scope", {}), c.get("period", {}), c.get("entry", {})
    required = e.get("required")
    entry_label = "必要" if required is True else "不要" if required is False else "不明"
    rows = [
        ("種類", c.get("type")), ("ブランド", ", ".join(c.get("brand_ids", []))), ("タイトル", c.get("title")),
        ("還元", f"{b.get('rate_text')}（最大 {b.get('rate_max')}%／1回上限 {b.get('cap_per_use')}／期間上限 {b.get('cap_total')} {b.get('cap_unit') or ''}）"),
        ("対象", f"{s.get('kind')} {', '.join(s.get('store_ids', []) + s.get('prefecture_codes', []))} {s.get('municipality') or ''}"),
        ("期間", f"{p.get('start') or '不明'} 〜 {p.get('end') or '不明'}"),
        ("エントリー", f"{entry_label} {e.get('url') or ''}"),
        ("エントリー不要の根拠", c.get("entry_evidence_quote")),
        ("条件", c.get("conditions")), ("公式URL", c.get("official_url")), ("確度", c.get("confidence")),
    ]
    return "\n".join(["| 項目 | 内容 |", "|---|---|"] + [f"| {k} | {str(v or '').replace('|', '／')} |" for k, v in rows])


def hold_body(c: dict, reasons: list[str], source: dict | None) -> str:
    return "\n".join([
        "## 保留の理由", *[f"- {r}" for r in reasons], "",
        "## 内容", _field_table(c), "",
        "## 公式ページの根拠文", f"> {c.get('evidence_quote', '')}", "",
        f"取得元：{(source or {}).get('name', c.get('source_id'))}（{(source or {}).get('url', '')}）", "",
        "## 操作",
        "- 公開してよい → ラベル **approve** を付ける",
        "- 公開しない → ラベル **reject** を付ける",
        "- 直してから公開 → 下の JSON を編集して保存し、ラベル **approve** を付ける", "",
        "<!-- candidate -->",
        "```json",
        json.dumps(c, ensure_ascii=False, indent=2),
        "```",
    ])


def file_hold(gh: GitHub, c: dict, reasons: list[str], source: dict | None) -> bool:
    """保留を1件登録する。既に同じIDが保留中・却下済みなら何もしない。"""
    holds = load_json(DATA_DIR / "holds.json", {})
    rejected = set(load_json(DATA_DIR / "rejected.json", []))
    if c["id"] in holds or c["id"] in rejected:
        return False
    issue = gh.find_hold(c["id"]) if gh.enabled else None
    if issue is None:
        try:
            number = gh.create_issue(f"[保留] {c.get('title', '')}", hold_body(c, reasons, source), ["hold"])
        except (ServerError, requests.RequestException):
            # Never repeat an ambiguous POST. Resume only with a verified match.
            issue = gh.find_hold(c["id"], refresh=True)
            if issue is None:
                raise
    if issue is not None:
        if issue["state"] == "closed":
            return False
        number = issue["number"]
    holds[c["id"]] = {"issue": number, "created": today_str(), "reasons": reasons}
    save_json(DATA_DIR / "holds.json", holds)
    return True


def _same_published_content(candidate: dict, adopted: dict) -> bool:
    """ID だけでは内容は一致しない。配信項目が全て同じときだけ解決済みにする。"""
    if publication_errors(candidate) or publication_errors(adopted):
        return False
    fields = ("type", "brand_ids", "title", "benefit", "scope", "period", "entry",
              "conditions", "official_url")
    return candidate.get("id") == adopted.get("id") and all(
        candidate[key] == adopted[key] for key in fields
    )


def process() -> dict:
    """approve / reject を取り込み、放置に stale を付ける。"""
    from candidates import apply_update, match_existing
    from common import load_master, load_sources
    from validate import Context, http_url_checker, validate_candidate

    config = load_config()
    gh = GitHub()
    gh.ensure_labels()
    master = load_master()
    brands = {b["id"]: b for b in master["brands"]}
    stores = {s["id"]: s for s in master["stores"]}
    sources = {s["id"]: s for s in load_sources()}
    campaigns = load_json(DATA_DIR / "campaigns.json", [])
    holds = load_json(DATA_DIR / "holds.json", {})
    rejected = load_json(DATA_DIR / "rejected.json", [])
    result = {"approved": 0, "rejected": 0, "failed": 0, "stale": 0, "expired": 0, "resolved": 0}

    for issue in gh.list_issues("hold"):
        labels = {l["name"] for l in issue.get("labels", [])}
        number = issue["number"]
        m = JSON_BLOCK.search(issue.get("body") or "")
        cand = json.loads(m.group(1)) if m else None
        cid = (cand or {}).get("id")

        if "reject" in labels:
            if cid and cid not in rejected:
                rejected.append(cid)
            holds.pop(cid, None)
            gh.close(number, "却下として記録しました。同じ候補は今後保留にしません。")
            result["rejected"] += 1
            continue

        if "approve" in labels:
            if not cand:
                gh.comment(number, "JSON が読み取れませんでした。```json ブロックを確認してください。")
                gh.remove_label(number, "approve")
                result["failed"] += 1
                continue
            ctx = Context(
                brands=brands, stores=stores, source=sources.get(cand.get("source_id")), page_text=None,
                config=config, url_checker=http_url_checker(config),
                only={"V01", "V02", "V03", "V04", "V05", "V08", "V09"},
            )
            decision, reasons = validate_candidate(cand, ctx)
            if decision != "accept":
                gh.comment(number, "再チェックで問題がありました：\n" + "\n".join(f"- {r}" for r in reasons))
                gh.remove_label(number, "approve")
                result["failed"] += 1
                continue
            cand["last_verified"] = today_str()
            kind, ex = match_existing(cand, campaigns)
            if kind == "new":
                campaigns.append(cand)
            else:
                campaigns = [apply_update(ex, cand) if x is ex else x for x in campaigns]
            holds.pop(cid, None)
            gh.close(number, "承認を反映しました。次の配信ファイル更新から表示されます。")
            result["approved"] += 1
            continue

        # 取り直しなどで同じ内容が既に採用済みなら、保留は役目を終えたので閉じる
        if cid and any(_same_published_content(cand, x) for x in campaigns):
            holds.pop(cid, None)
            gh.close(number, "同じ内容が機械チェックを通って採用済みのため、自動で閉じました。")
            result["resolved"] += 1
            continue

        # 終了日を過ぎた保留は、もう公開できないので自動で閉じる（採用も却下もしない。rejected には入れない）
        end = ((cand or {}).get("period") or {}).get("end")
        try:
            ended = bool(end) and parse_dt(end) < now_jst()
        except ValueError:
            ended = False
        if ended:
            holds.pop(cid, None)
            gh.close(number, "終了日を過ぎたため自動で閉じました（採用も却下もしていません）。")
            result["expired"] += 1
            continue

        created = parse_dt(issue["created_at"].replace("Z", "+00:00"))
        if now_jst() - created > timedelta(days=7) and "stale" not in labels:
            gh.add_labels(number, ["stale"])
            result["stale"] += 1

    save_json(DATA_DIR / "campaigns.json", campaigns)
    save_json(DATA_DIR / "holds.json", holds)
    save_json(DATA_DIR / "rejected.json", rejected)
    return result


if __name__ == "__main__":
    from common import setup_utf8_stdout

    setup_utf8_stdout()
    if len(sys.argv) > 1 and sys.argv[1] == "process":
        res = process()
        print(json.dumps(res, ensure_ascii=False))
        from build import build
        print(json.dumps(build(), ensure_ascii=False))
    else:
        print("usage: python scripts/holds.py process")
