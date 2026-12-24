# Task: Build a Local BOSS直聘 Job Scraper & LLM Matcher (`boss-filter`)

Build a clean, modular, runnable Python CLI project in the current directory for screening BOSS直聘 job listings using Playwright (persistent browser profile, non-headless) + an OpenAI-compatible LLM API gateway.

## Target Criteria (Hardcoded Defaults in `config.yaml`)
- City: Beijing (`101010100`, filter `北京`)
- Tracks: Pure backend development OR pure frontend development (`backend` / `frontend`)
- Internships: Allowed (`allow_internship: true`)
- Safety mode: **Screen, score, deduplicate, generate greeting drafts, and export reports ONLY.** Do NOT auto-click "立即沟通" or auto-send messages.

## Required Project Structure
```text
boss-filter/
├── README.md
├── requirements.txt
├── config.yaml
├── resume_summary.md
├── .gitignore
├── src/
│   ├── __init__.py
│   ├── scraper.py      # Playwright persistent context, multi-selector fallback, anti-risk stop
│   ├── scorer.py       # Rule pre-filter + LLM JSON scoring + optional greeting draft
│   ├── storage.py      # JSONL deduplication (job_id + normalized company+title+salary) & CSV/MD export
│   └── main.py         # CLI entrypoint with --dry-run, --max-jobs, --queries support
└── data/               # Created at runtime (gitignored)
```

## Engineering Requirements
1. **Browser & Auth (`src/scraper.py`)**:
   - Use `playwright.sync_api` with `launch_persistent_context(user_data_dir="./data/user_data", headless=False, viewport={"width": 1440, "height": 900})`.
   - If redirected to login or captcha/slider is detected, save partial progress and exit cleanly with a clear message (no infinite retry loops).
   - Add randomized delays (`delay_range`) between pagination and card clicks.
   - Use fallback CSS selectors so minor DOM changes do not crash the run.
   - Extract: `job_id`, `title`, `company`, `city`, `salary`, `education`, `experience`, `url`, `jd`.
2. **Rule Pre-filter & LLM Scorer (`src/scorer.py`)**:
   - Hard-reject obvious non-targets (`外包`, `驻场`, `劳务派遣`, `培训机构`, `校企合作`, `销售`, `BD`, `测试开发`, `运维`, `SRE`, `算法`) and non-Beijing cities.
   - Keep `全栈` / `前后端不限` out of hard regex rejection; let the LLM flag `mixed` / `ambiguous` tracks and penalize score if heavy full-stack/non-dev duties are required.
   - Call `${LLM_BASE_URL}/chat/completions` using `urllib.request` or `httpx`/`requests` (include clear timeout & retry handling).
   - Enforce strict JSON output schema: `track`, `is_internship`, `match_score` (0-100), `is_outsource_suspect`, `matched_points`, `risk_flags`, `greeting` (only populated when `match_score >= score_threshold_for_greeting`).
3. **Deduplication & Export (`src/storage.py`)**:
   - Persist `seen_jobs.jsonl` storing both `job_id` and a normalized fingerprint (`company|title|salary`).
   - Export sorted `report_YYYY-MM-DD_HHMM.csv` and `report_YYYY-MM-DD_HHMM.md` (with clickable links and greeting drafts).
4. **CLI (`src/main.py`)**:
   - Support `python -m src.main --max-jobs 30` and `python -m src.main --score-only` (re-score cached raw jobs without hitting BOSS直聘 again).

## Verification Steps After Coding
1. Run `python -m py_compile src/*.py`.
2. Run a fixture test on 3 mock jobs (1 pure backend intern, 1 outsourced/驻场, 1 full-stack/ambiguous) to verify rule pre-filter and JSON schema parsing.
3. Print a concise summary of files created and exact commands to run.
