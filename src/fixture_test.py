"""Fixture test: 3 mock jobs (pure backend intern / outsourced 驻场 / full-stack ambiguous).

Verifies rule pre-filter behaviour, heuristic scoring fallback, and JSON
schema parsing (including tolerant parsing of a fenced/padded LLM reply).
Run with:  python -m src.fixture_test
"""

import json

from .scraper import RawJob
from .scorer import rule_prefilter, heuristic_track_and_score, _parse_llm_json, score_job
from .storage import JobStore, fingerprint
import tempfile, os, shutil

PASS = 0
FAIL = 0

def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {detail}")

# --- 1. Pure backend intern, Beijing: should pass prefilter, score backend ---
j1 = {
    "job_id": "1001", "title": "Golang 后端开发实习生", "company": "北京某某科技",
    "city": "北京", "salary": "200-300/天", "education": "本科", "experience": "在校",
    "url": "https://www.zhipin.com/job_detail/1001.html",
    "jd": "负责服务端微服务开发，使用 Go、MySQL、Redis，熟悉 Docker 加分。",
    "tags": ["实习", "北京", "本科", "在校"],
}
pre = rule_prefilter(j1)
check("backend intern passes rule prefilter", pre is None, f"got {pre}")
r1 = heuristic_track_and_score(j1)
check("backend intern track=backend", r1["track"] == "backend", r1["track"])
check("backend intern score>=70", r1["match_score"] >= 70, r1["match_score"])
check("backend intern is_internship", r1["is_internship"] is True)

# --- 2. Outsourced / 驻场: must be hard-rejected ---
j2 = {
    "job_id": "1002", "title": "Java 开发工程师（外包驻场）", "company": "中软国际",
    "city": "北京", "salary": "15-20K", "education": "本科", "experience": "1-3年",
    "url": "", "jd": "客户现场驻场开发。", "tags": ["外包", "驻场"],
}
pre = rule_prefilter(j2)
check("outsourced/驻场 hard-rejected", pre is not None and "hard_reject" in pre.get("reason", ""), f"got {pre}")

# --- 3. Full-stack / ambiguous: NOT hard-rejected; LLM(heuristic) flags mixed ---
j3 = {
    "job_id": "1003", "title": "全栈工程师", "company": "北京创业公司",
    "city": "北京", "salary": "10-15K", "education": "学历不限", "experience": "经验不限",
    "url": "", "jd": "前后端不限，React + Node.js，兼顾部署运维和日常测试。",
    "tags": ["全栈", "React", "Node"],
}
pre = rule_prefilter(j3)
check("full-stack NOT hard-rejected", pre is None, f"got {pre}")
r3 = heuristic_track_and_score(j3)
check("full-stack flagged non-pure track", r3["track"] in ("mixed", "ambiguous"), r3["track"])
check("full-stack penalized score", r3["match_score"] < 78, r3["match_score"])

# --- Non-Beijing city reject ---
j4 = dict(j1, job_id="1004", city="上海")
check("non-Beijing rejected", rule_prefilter(j4) is not None)

# --- Strict Beijing: missing city rejected ---
j4b = dict(j1, job_id="1004b", city="")
check("missing city rejected (strict Beijing)", rule_prefilter(j4b) is not None)

# --- Master/PhD degree requirements rejected ---
j5 = dict(j1, job_id="1005", education="硕士")
check("master-required rejected", rule_prefilter(j5) is not None)
j5b = dict(j1, job_id="1005b", education="本科", tags=["实习", "硕士"])
check("master in tags rejected", rule_prefilter(j5b) is not None)
j5c = dict(j1, job_id="1005c", education="博士")
check("PhD-required rejected", rule_prefilter(j5c) is not None)
j5d = dict(j1, job_id="1005d", education="本科", tags=["实习", "本科"])
check("bachelor-required still passes", rule_prefilter(j5d) is None)

# --- Backend-only: pure frontend titles rejected, 前后端不限 kept ---
j6 = dict(j1, job_id="1006", title="前端开发实习生")
check("frontend title rejected", rule_prefilter(j6) is not None)
j6b = dict(j1, job_id="1006b", title="Web前端工程师")
check("web frontend title rejected", rule_prefilter(j6b) is not None)
j6c = dict(j1, job_id="1006c", title="后端开发工程师（前后端不限）")
check("前后端不限 title still passes prefilter", rule_prefilter(j6c) is None)

# --- expanded pool: QA dev and game roles accepted ---
j7 = dict(j1, job_id="1007", title="测试开发工程师（实习）")
check("QA dev title passes prefilter", rule_prefilter(j7) is None)
j7b = dict(j1, job_id="1007b", title="测试工程师-自动化")
check("QA engineer title passes prefilter", rule_prefilter(j7b) is None)
j8 = dict(j1, job_id="1008", title="游戏客户端开发实习生")
check("game client title passes prefilter", rule_prefilter(j8) is None)
j8b = dict(j1, job_id="1008b", title="游戏前端开发实习生")
check("game title with 前端 passes prefilter", rule_prefilter(j8b) is None)
j8c = dict(j1, job_id="1008c", title="游戏服务端开发实习生（Golang）")
check("game server title passes prefilter", rule_prefilter(j8c) is None)

# --- JSON schema parsing: strict, fenced, and padded replies ---
strict = json.dumps({"track": "backend", "is_internship": True, "match_score": 92,
                     "is_outsource_suspect": False, "matched_points": ["Go"],
                     "risk_flags": [], "greeting": "您好"})
p = _parse_llm_json(strict)
check("strict JSON parsed", p["track"] == "backend" and p["match_score"] == 92)

fenced = "```json\n" + strict + "\n```"
p = _parse_llm_json(fenced)
check("fenced JSON parsed", p["track"] == "backend")

padded = "好的，以下是结果：\n" + strict + "\n希望有帮助"
p = _parse_llm_json(padded)
check("padded JSON parsed", p["track"] == "backend")

p = _parse_llm_json(json.dumps({"track": "backend", "match_score": "150"}))
check("score clamped to 0-100", p["match_score"] == 100, p["match_score"])
p = _parse_llm_json("{}")
check("missing fields defaulted", "track" in p and "greeting" in p)

# --- score_job fallback (no LLM client) produces greeting above threshold ---
r = score_job(j1, "候选人：熟悉 Go/Java 后端", "", None, 80)
check("no-LLM scoring returns dict with all schema keys",
      all(k in r for k in ("track", "is_internship", "match_score", "resume_pass_rate",
                           "is_outsource_suspect", "matched_points", "risk_flags", "greeting")))
check("resume_pass_rate within 0-100", 0 <= r["resume_pass_rate"] <= 100)
# LLM JSON: pass rate default/clamp
p = _parse_llm_json(json.dumps({"track": "backend", "match_score": 90, "resume_pass_rate": "120"}))
check("resume_pass_rate clamped to 100", p["resume_pass_rate"] == 100, p["resume_pass_rate"])
p = _parse_llm_json("{}")
check("resume_pass_rate defaulted", p["resume_pass_rate"] == 0)
check("no-LLM greeting populated when >= threshold", bool(r["greeting"]))

# --- storage: dedup by id and fingerprint ---
tmp = tempfile.mkdtemp()
try:
    store = JobStore(tmp)
    fp1 = fingerprint(j1["company"], j1["title"], j1["salary"])
    store.mark_seen("1001", fp1)
    check("seen by job_id", store.is_seen("1001", "other-fp"))
    check("seen by fingerprint", store.is_seen("9999", fp1))
    # Re-posted job: new id, same content -> fingerprint dedup
    j1b = dict(j1, job_id="8888")
    fp1b = fingerprint(j1b["company"], j1b["title"], j1b["salary"])
    check("re-posted job caught by fingerprint", store.is_seen("8888", fp1b) and fp1b == fp1)
    # Raw cache round-trip
    store.save_raw_jobs([j1, j2, j3])
    loaded = store.load_raw_jobs()
    check("raw cache round-trip", len(loaded) == 3 and loaded[0]["job_id"] == "1001")
    # Reports
    recs = [dict(j1, **r1), dict(j3, **r3)]
    tag = store.export_reports(recs)
    check("reports exported", tag is not None
          and os.path.exists(os.path.join(tmp, f"report_{tag}.csv"))
          and os.path.exists(os.path.join(tmp, f"report_{tag}.md")))
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print(f"\n{'='*40}\nFixture test: {PASS} passed, {FAIL} failed")
raise SystemExit(1 if FAIL else 0)
