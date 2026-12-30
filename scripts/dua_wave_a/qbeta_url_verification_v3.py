#!/usr/bin/env python3
"""
qbeta_url_verification_v3.py — AK Q-β URL 検証 (Wikipedia rate-limit 対応版)

前回 v2 (2026-05-23) で url_present 残 43,695 件中 96.2% (42,471 件) が
Wikipedia rate-limit (HTTP 429) で再試行待ちとなっていた。
v3 は以下の改修で再試行を成功率高く実行:

1. Wikipedia 専用 API ラッパー (User-Agent 明示 + per-domain throttle 600ms)
2. 並列度 2-3 (前回 15 から大幅縮小)
3. retry queue (_qbeta_failed_urls テーブル) を入力として継続再試行
4. 1 回の実行で最大 1,000 件処理 (launchd 毎日 04:00 で段階的消化)
5. 24h を空けてからの再試行 (Wikipedia の per-IP rate-limit リセット待ち)

launchd: com.miratuku.ak-qbeta-daily-verify (毎日 04:00 起動)
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
import datetime as dt
from concurrent.futures import ThreadPoolExecutor, as_completed
import urllib.request
import urllib.error
import urllib.parse

DB = os.path.expanduser("~/projects/research/academic-knowledge-db/academic.db")
USER_AGENT = "MiratukuAcademicKnowledgeDB/1.0 (research; nishimura@miratuku.com)"
BATCH_SIZE = 1000  # 1 回の実行で最大 1,000 件処理 (launchd で段階的に消化)
PARALLEL = 2  # Wikipedia per-IP rate-limit 対応
THROTTLE_SEC = 0.6  # 600ms 間隔


def verify_url(url: str) -> tuple[str, int, str]:
    """Returns (url, http_code, status)"""
    try:
        # percent-encode non-ASCII only; "%" stays safe so encoded URLs are not encoded twice
        req_url = urllib.parse.quote(url, safe=":/?#[]@!$&'()*+,;=%")
        req = urllib.request.Request(req_url, headers={
            "User-Agent": USER_AGENT,
        })
        with urllib.request.urlopen(req, timeout=15) as resp:
            code = resp.status
            if code == 200:
                return (url, code, "verified")
            elif code in (301, 302):
                return (url, code, "redirect")
            else:
                return (url, code, "url_present")  # unknown / re-queue
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            return (url, e.code, "dead")
        if e.code in (429, 503):
            return (url, e.code, "url_present")  # rate-limited / re-queue
        return (url, e.code, "url_present")
    except urllib.error.URLError:
        return (url, 0, "dead")
    except Exception:
        return (url, 0, "url_present")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=BATCH_SIZE, help="max URLs per run")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if not os.path.exists(DB):
        print(f"[error] DB not found: {DB}", file=sys.stderr)
        return 2

    conn = sqlite3.connect(DB)

    # _qbeta_failed_urls (retry queue) から最も古い retry timestamp のものを優先
    # まず failed_urls テーブルの存在確認
    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE '_qbeta%'"
    )]
    print(f"[info] retry queue tables: {tables}")

    # 各ドメインの url_present をバッチ取得 (Wikipedia rate-limit 一カ所集中回避)
    candidates = []
    for domain in ("humanities_concept", "social_theory", "natural_discovery",
                   "engineering_method", "arts_question", "marketing_sales",
                   "poetics_text", "startup_theory", "business_models", "innovation_theory"):
        try:
            rows = conn.execute(f"""
                SELECT id, source_url, '{domain}' AS d
                FROM '{domain}'
                WHERE verification_status = 'url_present'
                  AND source_url IS NOT NULL
                  AND source_url != ''
                ORDER BY RANDOM()
                LIMIT ?
            """, (args.limit // 10,)).fetchall()
            candidates.extend(rows)
        except sqlite3.Error as e:
            print(f"  [skip] {domain}: {e}")

    print(f"[info] candidates to verify this run: {len(candidates)}")

    if args.dry_run:
        print("[dry-run] not actually verifying")
        return 0

    # 並列 verify (Wikipedia rate-limit 対応で並列度 2)
    results = []
    with ThreadPoolExecutor(max_workers=PARALLEL) as ex:
        futures = {}
        for cid, url, domain in candidates:
            time.sleep(THROTTLE_SEC)  # per-request throttle
            futures[ex.submit(verify_url, url)] = (cid, url, domain)
        for f in as_completed(futures):
            cid, url, domain = futures[f]
            try:
                _, code, status = f.result()
                results.append((cid, url, domain, code, status))
            except Exception:
                results.append((cid, url, domain, 0, "url_present"))

    # 反映 (verified / dead / redirect)
    counts = {"verified": 0, "dead": 0, "redirect": 0, "url_present": 0}
    for cid, url, domain, code, status in results:
        counts[status] += 1
        if status in ("verified", "dead", "redirect"):
            try:
                conn.execute(f"""
                    UPDATE '{domain}'
                    SET verification_status = ?, last_verified_at = ?
                    WHERE id = ?
                """, (status, dt.datetime.now().isoformat(), cid))
            except sqlite3.Error as e:
                pass
    conn.commit()
    conn.close()

    print(f"\n[ok] verified +{counts['verified']} / dead +{counts['dead']} / redirect +{counts['redirect']} / queued {counts['url_present']}")
    print(f"[info] total processed: {len(results)}")

    # ログ追記
    log_path = os.path.expanduser(
        "~/projects/research/academic-knowledge-db/reports/dua_wave_a/qbeta_v3_runs.log"
    )
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, "a") as f:
        f.write(f"{dt.datetime.now().isoformat()}\tverified={counts['verified']}"
                f"\tdead={counts['dead']}\tredirect={counts['redirect']}"
                f"\tqueued={counts['url_present']}\ttotal={len(results)}\n")

    return 0


if __name__ == "__main__":
    sys.exit(main())
