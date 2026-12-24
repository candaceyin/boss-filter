"""Re-score ALL previously scraped jobs with the current resume & rules.

- Merges data/scored_jobs.jsonl (history) + data/raw_jobs.jsonl (latest run).
- Re-runs the configured search queries to recover fresh securityId/lid for
  old job ids, then fills missing full JD via the detail HTTP API.
- Applies the current rule_prefilter (strict Beijing + no master's degree),
  re-scores survivors with the LLM client, and exports a sorted report.

Run:  python -m src.rescore_all
      python -m src.rescore_all --no-llm     (heuristic scoring only)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

import yaml

from .scraper import (
    RawJob,
    RiskControlDetected,
    _launch_context,
    _open_security_page,
    api_search_jobs,
    fetch_detail_jd,
)
from .scorer import LLMScoreClient, rule_prefilter, score_job
from .storage import JobStore, fingerprint

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
USER_DATA_DIR = os.path.join(DATA_DIR, "user_data")
SCORED_PATH = os.path.join(DATA_DIR, "scored_jobs.jsonl")
RAW_PATH = os.path.join(DATA_DIR, "raw_jobs.jsonl")


def load_jsonl(path):
    out = []
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return out


def has_full_jd(job: dict) -> bool:
    jd = job.get("jd") or ""
    return len(jd) >= 120 and ("职位描述" in jd or ("\n" in jd and len(jd) >= 150))


def search_with_unblock(context, page, query: str, page_no: int) -> dict | None:
    for attempt in range(4):
        try:
            return api_search_jobs(context, query, page_no)
        except RiskControlDetected as e:
            if e.seed and attempt < 2:
                print(f"    [risk] 打开安全验证页重置…", flush=True)
                _open_security_page(page, e.seed, e.name)
                time.sleep(10)
            elif attempt < 3:
                time.sleep(8 + attempt * 6)
            else:
                print(f"    [risk] 放弃: {e}", flush=True)
                return None
        except Exception as e:
            print(f"    [err] {type(e).__name__}: {e}", flush=True)
            time.sleep(3)
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-llm", action="store_true", help="只做规则预筛+启发式评分")
    ap.add_argument("--skip-detail", action="store_true", help="不补抓详情 JD")
    ap.add_argument("--only-unapplied", action="store_true",
                    help="只重筛还没投递过的岗位（排除 applied/already_chatted/closed）")
    args = ap.parse_args()

    cfg = yaml.safe_load(open(os.path.join(ROOT, "config.yaml"), encoding="utf-8"))
    search = cfg.get("search", {})
    queries = search.get("queries", [])
    page_limit = search.get("page_limit", 2)
    resume = open(os.path.join(ROOT, "resume_summary.md"), encoding="utf-8").read()

    # ---- 1. Merge historical records (latest per job_id) + raw cache ----
    jobs: dict[str, dict] = {}
    for r in load_jsonl(SCORED_PATH):
        jid = r.get("job_id")
        if jid:
            jobs[jid] = dict(r)
    for r in load_jsonl(RAW_PATH):
        jid = r.get("job_id")
        if jid and jid in jobs:
            # raw has authoritative list fields (incl. security_id/lid) and
            # possibly a fuller JD than the scored snapshot.
            merged = dict(jobs[jid])
            merged.update({k: v for k, v in r.items() if v not in (None, "", [])})
            jobs[jid] = merged
        elif jid:
            jobs[jid] = dict(r)
    print(f"[i] 历史岗位合计 {len(jobs)} 条（已有完整 JD: {sum(1 for j in jobs.values() if has_full_jd(j))}）", flush=True)
    all_jobs = jobs  # keep the full set for the raw cache rewrite
    if args.only_unapplied:
        applied_rows = load_jsonl(os.path.join(DATA_DIR, "applied.jsonl"))
        done = {r.get("job_id") for r in applied_rows
                if r.get("status") in ("applied", "already_chatted", "closed")}
        jobs = {jid: j for jid, j in jobs.items() if jid not in done}
        print(f"[i] --only-unapplied: 排除已投/关闭 {len(all_jobs) - len(jobs)} 条，"
              f"剩余 {len(jobs)} 条待重筛", flush=True)

    # ---- 2. Fill missing JD / securityId via a browser session ----
    from playwright.sync_api import sync_playwright

    llm = None
    if not args.no_llm:
        llm = LLMScoreClient.from_env(cfg.get("llm", {}))
        if llm is None:
            print("[i] 未配置 LLM，使用启发式评分。", flush=True)

    with sync_playwright() as p:
        context = _launch_context(p, USER_DATA_DIR)
        page = context.pages[0] if context.pages else context.new_page()
        try:
            page.goto("https://www.zhipin.com/", wait_until="commit", timeout=30000)
            time.sleep(3)
        except Exception:
            pass

        missing = [jid for jid, j in jobs.items() if not has_full_jd(j)]
        if missing and not args.skip_detail:
            # Recover fresh securityId/lid for old jobs by re-running the
            # configured searches and matching job ids.
            need_ctx = {jid for jid in missing
                        if not (jobs[jid].get("security_id") and jobs[jid].get("lid"))}
            if need_ctx:
                print(f"[i] {len(need_ctx)} 个旧岗位缺少 securityId/lid，重新搜索匹配…", flush=True)
                found = 0
                for q in queries:
                    for pno in range(1, page_limit + 1):
                        zp = search_with_unblock(context, page, q, pno)
                        if not zp:
                            break
                        for item in zp.get("jobList") or []:
                            jid = item.get("encryptJobId")
                            if jid in need_ctx:
                                jobs[jid]["security_id"] = str(item.get("securityId") or "")
                                jobs[jid]["lid"] = str(item.get("lid") or "")
                                need_ctx.discard(jid)
                                found += 1
                        time.sleep(2.5)
                    if not need_ctx:
                        break
                print(f"    匹配到 {found} 个，仍有 {len(need_ctx)} 个缺上下文", flush=True)

            # Fetch details for every job lacking full JD.
            to_fetch = [jid for jid, j in jobs.items() if not has_full_jd(j)]
            print(f"[i] 补抓详情 JD: {len(to_fetch)} 个", flush=True)
            ok = 0
            for n, jid in enumerate(to_fetch, 1):
                j = jobs[jid]
                rj = RawJob(
                    job_id=jid, title=j.get("title", ""), company=j.get("company", ""),
                    security_id=j.get("security_id", ""), lid=j.get("lid", ""),
                )
                jd = fetch_detail_jd(context, rj)
                if jd:
                    j["jd"] = jd
                    ok += 1
                if n % 10 == 0 or n == len(to_fetch):
                    print(f"    {n}/{len(to_fetch)}  成功 {ok}", flush=True)
                time.sleep(3.0)
        context.close()

    with open(RAW_PATH, "w", encoding="utf-8") as f:
        for j in all_jobs.values():
            f.write(json.dumps(j, ensure_ascii=False) + "\n")

    # ---- 3. Rule pre-filter + LLM re-score with current resume ----
    llm_cfg = cfg.get("llm", {})
    threshold = llm_cfg.get("score_threshold_for_greeting", 80)
    results, rejected = [], []
    for n, j in enumerate(jobs.values(), 1):
        pre = rule_prefilter(j)
        if pre:
            rejected.append((j.get("title", ""), j.get("company", ""), pre["reason"]))
            continue
        try:
            scored = score_job(j, resume, "", llm, threshold)
        except Exception as e:
            print(f"[!] LLM 评分失败（{j.get('title')}）: {e} — 启发式评分", flush=True)
            scored = score_job(j, resume, "", None, threshold)
            scored.setdefault("risk_flags", []).append(f"LLM评分失败: {type(e).__name__}")
        rec = dict(j)
        rec.update(scored)
        rec["fingerprint"] = fingerprint(j.get("company", ""), j.get("title", ""), j.get("salary", ""))
        results.append(rec)
        if n % 10 == 0:
            print(f"    已评 {n}/{len(jobs)}", flush=True)

    print(f"[i] 复评完成: 通过 {len(results)} / 规则拒绝 {len(rejected)}", flush=True)
    for t, c, reason in rejected:
        print(f"    [拒] {t} | {c} | {reason}", flush=True)

    store = JobStore(DATA_DIR)
    store.append_scored(results)
    tag = store.export_reports(results)
    if tag:
        print(f"[✓] 新报告: data/report_{tag}.md / .csv", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
