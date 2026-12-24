"""Storage: JSONL dedup persistence and CSV/Markdown report export.

`seen_jobs.jsonl` records both the platform `job_id` and a normalized
fingerprint `company|title|salary` so re-posted jobs (new id, same content)
are still treated as duplicates.
"""

from __future__ import annotations

import csv
import json
import os
import re
import time
from typing import Dict, List, Optional, Set


def normalize_text(s: str) -> str:
    s = (s or "").strip().lower()
    s = re.sub(r"\s+", "", s)
    s = re.sub(r"[（(].*?[)）]", "", s)  # strip parenthetical qualifiers
    return s


def fingerprint(company: str, title: str, salary: str) -> str:
    return f"{normalize_text(company)}|{normalize_text(title)}|{normalize_text(salary)}"


class JobStore:
    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        os.makedirs(data_dir, exist_ok=True)
        self.seen_path = os.path.join(data_dir, "seen_jobs.jsonl")
        self.raw_path = os.path.join(data_dir, "raw_jobs.jsonl")
        self._seen_ids: Set[str] = set()
        self._seen_fps: Set[str] = set()
        self._load_seen()

    # ------------------------------------------------------------------
    # Seen jobs (dedup persistence)
    # ------------------------------------------------------------------
    def _load_seen(self) -> None:
        if not os.path.exists(self.seen_path):
            return
        with open(self.seen_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("job_id"):
                    self._seen_ids.add(rec["job_id"])
                if rec.get("fingerprint"):
                    self._seen_fps.add(rec["fingerprint"])

    def is_seen(self, job_id: str, fp: str) -> bool:
        return (job_id in self._seen_ids) or (fp in self._seen_fps)

    def mark_seen(self, job_id: str, fp: str) -> None:
        if job_id:
            self._seen_ids.add(job_id)
        self._seen_fps.add(fp)
        with open(self.seen_path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"job_id": job_id, "fingerprint": fp, "ts": int(time.time())}, ensure_ascii=False) + "\n")

    # ------------------------------------------------------------------
    # Raw jobs cache (for --score-only)
    # ------------------------------------------------------------------
    def save_raw_jobs(self, jobs: List[Dict]) -> None:
        """Overwrite the raw cache with the current run's raw jobs."""
        with open(self.raw_path, "w", encoding="utf-8") as f:
            for job in jobs:
                f.write(json.dumps(job, ensure_ascii=False) + "\n")

    def load_raw_jobs(self) -> List[Dict]:
        if not os.path.exists(self.raw_path):
            return []
        jobs = []
        with open(self.raw_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        jobs.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        return jobs

    # ------------------------------------------------------------------
    # Scored results
    # ------------------------------------------------------------------
    def append_scored(self, records: List[Dict]) -> None:
        path = os.path.join(self.data_dir, "scored_jobs.jsonl")
        with open(path, "a", encoding="utf-8") as f:
            for rec in records:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    # ------------------------------------------------------------------
    # Reports
    # ------------------------------------------------------------------
    def export_reports(self, records: List[Dict]) -> Optional[str]:
        """Write sorted CSV + MD reports. Returns the report timestamp tag."""
        if not records:
            return None
        tag = time.strftime("%Y-%m-%d_%H%M")
        records = sorted(records, key=lambda r: -int(r.get("match_score") or 0))

        csv_path = os.path.join(self.data_dir, f"report_{tag}.csv")
        fields = [
            "match_score", "resume_pass_rate", "track", "title", "company", "city", "salary",
            "education", "experience", "is_internship", "is_outsource_suspect",
            "matched_points", "risk_flags", "greeting", "url", "job_id",
        ]
        with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fields)
            writer.writeheader()
            for rec in records:
                row = {k: rec.get(k, "") for k in fields}
                for k in ("matched_points", "risk_flags"):
                    if isinstance(row[k], list):
                        row[k] = "; ".join(str(x) for x in row[k])
                writer.writerow(row)

        md_path = os.path.join(self.data_dir, f"report_{tag}.md")
        lines = [
            f"# BOSS直聘 筛选报告 ({tag})",
            "",
            f"共 {len(records)} 个岗位（按匹配分排序）",
            "",
            "| 分数 | 初筛通过率 | 方向 | 岗位 | 公司 | 薪资 | 链接 | 匹配点 | 风险 |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
        for rec in records:
            title = rec.get("title", "")
            url = rec.get("url", "")
            title_cell = f"[{title}]({url})" if url else title
            flags = "; ".join(rec.get("risk_flags", []) or []) or "—"
            points = "; ".join(rec.get("matched_points", []) or []) or "—"
            pass_rate = rec.get("resume_pass_rate", "")
            lines.append(
                f"| {rec.get('match_score', '')} | {pass_rate} | {rec.get('track', '')} "
                f"| {title_cell} | {rec.get('company', '')} | {rec.get('salary', '')} "
                f"| [打开]({url}) | {points} | {flags} |"
            )
        greets = [r for r in records if r.get("greeting")]
        if greets:
            lines += ["", "## 打招呼草稿", ""]
            for rec in greets:
                lines += [
                    f"### {rec.get('title', '')} @ {rec.get('company', '')} "
                    f"(分数 {rec.get('match_score', '')})",
                    "",
                    rec.get("greeting", ""),
                    "",
                ]
        with open(md_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        return tag
