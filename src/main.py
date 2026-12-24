"""boss-filter CLI entrypoint.

Usage:
  python -m src.main                     # full run: scrape -> filter -> score -> export
  python -m src.main --dry-run           # scrape & rule-filter only, no LLM calls, no reports
  python -m src.main --max-jobs 30       # cap jobs scraped this run
  python -m src.main --queries "Go 实习" --queries "前端 实习"
  python -m src.main --score-only        # re-score cached raw jobs (no BOSS直聘 access)

Safety mode: this tool NEVER clicks 立即沟通 and NEVER sends messages.
It only screens, scores, dedupes, drafts greetings and exports reports.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

import yaml

from .scraper import RiskControlDetected, RawJob, run_scrape
from .scorer import LLMScoreClient, rule_prefilter, score_job
from .storage import JobStore, fingerprint

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
USER_DATA_DIR = os.path.join(DATA_DIR, "user_data")


def load_config(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_resume(path: str) -> str:
    if not os.path.exists(path):
        return "（候选人画像未填写）"
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def job_to_dict(job: RawJob) -> dict:
    return {
        "job_id": job.job_id,
        "title": job.title,
        "company": job.company,
        "city": job.city,
        "salary": job.salary,
        "education": job.education,
        "experience": job.experience,
        "url": job.url,
        "jd": job.jd,
        "tags": job.tags,
        "security_id": job.security_id,
        "lid": job.lid,
    }


def do_scrape(args, cfg) -> list:
    """Run the scraper; returns raw job dicts. Exits cleanly on risk walls."""
    search = cfg.get("search", {})
    queries = args.queries or search.get("queries", [])
    max_jobs = args.max_jobs or search.get("max_jobs_per_run", 30)
    page_limit = search.get("page_limit", 2)
    delay_range = search.get("delay_range", [2.5, 5.0])
    fetch_detail = search.get("fetch_detail", True)
    detail_delay_range = search.get("detail_delay_range", [8.0, 14.0])

    store = JobStore(DATA_DIR)

    def save_partial(raw_jobs):
        store.save_raw_jobs([job_to_dict(j) for j in raw_jobs])

    def skip_if_seen(job: RawJob) -> bool:
        return store.is_seen(job.job_id, fingerprint(job.company, job.title, job.salary))

    try:
        raw_jobs = run_scrape(
            queries=queries,
            page_limit=page_limit,
            max_jobs=max_jobs,
            delay_range=delay_range,
            user_data_dir=USER_DATA_DIR,
            data_dir=DATA_DIR,
            save_partial=save_partial,
            skip_if_seen=skip_if_seen,
            fetch_detail=fetch_detail,
            detail_delay_range=detail_delay_range,
        )
    except RiskControlDetected as e:
        print(f"\n[!] 触发风控/登录墙，已保存当前进度后安全退出: {e}", file=sys.stderr)
        print("    请在打开的浏览器里手动登录/过验证后重新运行。", file=sys.stderr)
        store = JobStore(DATA_DIR)
        return store.load_raw_jobs()

    return [job_to_dict(j) for j in raw_jobs]


def do_filter_and_score(raw_jobs: list, cfg, dry_run: bool) -> list:
    filters = cfg.get("filters", {})
    llm_cfg = cfg.get("llm", {})
    threshold = llm_cfg.get("score_threshold_for_greeting", 80)

    llm = None
    if not dry_run:
        llm = LLMScoreClient.from_env(llm_cfg)
        if llm is None:
            print("[i] 未配置 LLM_BASE_URL / LLM_API_KEY，使用关键词启发式评分。", file=sys.stderr)

    resume = load_resume(os.path.join(ROOT, "resume_summary.md"))
    store = JobStore(DATA_DIR)
    allow_internship = filters.get("allow_internship", True)

    results = []
    rejected = 0
    dupes = 0
    for job in raw_jobs:
        fp = fingerprint(job.get("company", ""), job.get("title", ""), job.get("salary", ""))
        if store.is_seen(job.get("job_id", ""), fp):
            dupes += 1
            continue

        pre = rule_prefilter(job)
        if pre:
            rejected += 1
            store.mark_seen(job.get("job_id", ""), fp)
            continue

        try:
            scored = score_job(job, resume, "", llm, threshold)
        except Exception as e:
            # One failed LLM call must not kill the whole run: fall back to
            # keyword scoring for this job and flag it.
            print(f"[!] LLM 评分失败（{job.get('title', '?')}）: {e} — 改用启发式评分", file=sys.stderr)
            scored = score_job(job, resume, "", None, threshold)
            scored.setdefault("risk_flags", []).append(f"LLM评分失败: {type(e).__name__}")
        if scored.get("is_internship") and not allow_internship:
            rejected += 1
            store.mark_seen(job.get("job_id", ""), fp)
            continue

        rec = dict(job)
        rec.update(scored)
        rec["fingerprint"] = fp
        results.append(rec)
        store.mark_seen(job.get("job_id", ""), fp)

    store.append_scored(results)
    print(f"[i] 通过: {len(results)}  规则拒绝: {rejected}  重复跳过: {dupes}", file=sys.stderr)
    return results


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="boss-filter")
    parser.add_argument("--dry-run", action="store_true",
                        help="只抓取并跑规则预筛，不调用 LLM、不导出报告")
    parser.add_argument("--max-jobs", type=int, default=None,
                        help="本次最多抓取的岗位数（覆盖 config.yaml）")
    parser.add_argument("--queries", action="append", default=None,
                        help="覆盖 config.yaml 的搜索词，可多次传入")
    parser.add_argument("--score-only", action="store_true",
                        help="对缓存的 raw_jobs.jsonl 重新评分，不访问 BOSS直聘")
    parser.add_argument("--apply", action="store_true",
                        help="自动投递模式：对已评分且达标的岗位点击「立即沟通」（可选发送招呼语）")
    parser.add_argument("--apply-dry-run", action="store_true",
                        help="列出 --apply 将投递的岗位并导出清单，不打开浏览器")
    parser.add_argument("--min-score", type=int, default=None,
                        help="--apply 的最低匹配分（覆盖 config.yaml 的 apply.min_score）")
    parser.add_argument("--apply-limit", type=int, default=None,
                        help="本次 --apply 最多投递数量")
    args = parser.parse_args(argv)

    cfg = load_config(os.path.join(ROOT, "config.yaml"))
    store = JobStore(DATA_DIR)

    if args.apply or args.apply_dry_run:
        from .applier import run_apply
        return run_apply(cfg, dry_run=args.apply_dry_run,
                         min_score=args.min_score, limit=args.apply_limit)

    if args.score_only:
        raw_jobs = store.load_raw_jobs()
        if not raw_jobs:
            print("[!] 没有缓存的 raw_jobs.jsonl，先运行一次完整抓取。", file=sys.stderr)
            return 1
        print(f"[i] --score-only: 使用 {len(raw_jobs)} 条缓存职位（不再访问 BOSS直聘）", file=sys.stderr)
        results = do_filter_and_score(raw_jobs, cfg, dry_run=False)
        tag = store.export_reports(results)
        if tag:
            print(f"[✓] 报告已导出: data/report_{tag}.csv / data/report_{tag}.md", file=sys.stderr)
        return 0

    raw_jobs = do_scrape(args, cfg)
    print(f"[i] 抓取到 {len(raw_jobs)} 个岗位", file=sys.stderr)
    if args.dry_run:
        rejected = sum(1 for j in raw_jobs if rule_prefilter(j))
        print(f"[i] --dry-run: 规则预筛将拒绝 {rejected}/{len(raw_jobs)} 个岗位；"
              f"已缓存 raw_jobs.jsonl（可稍后 --score-only）", file=sys.stderr)
        return 0

    results = do_filter_and_score(raw_jobs, cfg, dry_run=False)
    tag = store.export_reports(results)
    if tag:
        print(f"[✓] 报告已导出: data/report_{tag}.csv / data/report_{tag}.md", file=sys.stderr)
    else:
        print("[i] 没有通过筛选的岗位，未生成报告。", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
