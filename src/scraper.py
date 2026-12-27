"""BOSS直聘 job collection via its JSON API (no DOM scraping).

Why API instead of DOM: BOSS's anti-bot JS kicks automated browsers to
about:blank and gates the search/detail pages behind slider captchas. The
underlying JSON endpoints only need the logged-in cookies from the
persistent browser profile, so we:

1. Launch a persistent real-browser context (system Edge/Chrome by
   default — the bundled Chromium binary is flagged immediately) to
   load `user_data` cookies.
2. Call the search JSON API through `context.request` (browser network
   stack + profile cookies, no page JS involved):
     GET /wapi/zpgeek/search/joblist.json?scene=1&query=...&city=...&page=N&pageSize=30
3. If the API answers with a risk code (e.g. 37 "环境存在异常"), save
   partial progress and stop cleanly — no retry loops.

Safety mode: read-only. We never click 立即沟通 or send messages.
"""

from __future__ import annotations

import html as html_lib
import os
import random
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

CITY_CODE = "101010100"  # 北京
PAGE_SIZE = 30
SEARCH_API = "https://www.zhipin.com/wapi/zpgeek/search/joblist.json"
DETAIL_URL = "https://www.zhipin.com/job_detail/{encrypt_job_id}.html"

# API status codes that mean "risk control / not logged in".
RISK_CODES = {37, 35, 36, 33, 34}


@dataclass
class RawJob:
    """A collected job listing, before scoring."""

    job_id: str = ""
    title: str = ""
    company: str = ""
    city: str = ""
    salary: str = ""
    education: str = ""
    experience: str = ""
    url: str = ""
    jd: str = ""
    tags: List[str] = field(default_factory=list)
    security_id: str = ""
    lid: str = ""


class RiskControlDetected(Exception):
    """Raised when BOSS直聘 answers with a risk-control code."""

    def __init__(self, message: str, seed: str = "", name: str = ""):
        super().__init__(message)
        self.seed = seed
        self.name = name


def _clean(s: str) -> str:
    """Strip search-highlight tags (<em class="highlight">) and entities."""
    if not s:
        return ""
    s = re.sub(r"<[^>]+>", "", str(s))
    return html_lib.unescape(s).strip()


def _rand_delay(delay_range: List[float]) -> None:
    lo, hi = delay_range[0], delay_range[1]
    time.sleep(random.uniform(lo, hi))


def _launch_context(p, user_data_dir: str):
    """Launch persistent context with a real browser (system Edge by default)."""
    channel = os.environ.get("BOSS_BROWSER_CHANNEL", "msedge")
    kwargs = dict(
        user_data_dir=user_data_dir,
        headless=False,
        viewport=None,
        args=["--start-maximized", "--disable-blink-features=AutomationControlled"],
        ignore_default_args=["--enable-automation"],
    )
    try:
        ctx = p.chromium.launch_persistent_context(channel=channel, **kwargs)
    except Exception as e:
        print(f"[!] 无法用系统浏览器 channel='{channel}' 启动（{e}），回退到自带 Chromium。",
              flush=True)
        ctx = p.chromium.launch_persistent_context(**kwargs)
    # Detail pages in background tabs render as "hidden" and BOSS won't
    # populate them — force visibility flags so every tab looks focused.
    ctx.add_init_script(
        "Object.defineProperty(document,'hidden',{get:()=>false});"
        "Object.defineProperty(document,'visibilityState',{get:()=>'visible'});"
        "Object.defineProperty(document,'webkitHidden',{get:()=>false});"
        "Object.defineProperty(document,'webkitVisibilityState',{get:()=>'visible'});"
    )
    return ctx


def _open_security_page(page, seed: str, name: str) -> None:
    """Open the official security-verification page for a given seed/name.
    Loading it resets the API risk state; the slider is there for a human if
    it does appear."""
    url = (
        "https://www.zhipin.com/web/passport/zp/security.html?seed="
        + urllib.parse.quote(seed, safe="")
        + "&name="
        + urllib.parse.quote(name, safe="")
        + "&callbackUrl="
        + urllib.parse.quote("https://www.zhipin.com/", safe="")
    )
    try:
        page.goto(url, wait_until="commit", timeout=30000)
    except Exception:
        pass


def api_search_jobs(
    context,
    query: str,
    page_no: int = 1,
    page_size: int = PAGE_SIZE,
    timeout_ms: int = 25000,
) -> Dict:
    """One search API call. Returns the parsed JSON dict (code==0) or raises."""
    url = (
        f"{SEARCH_API}?scene=1&query={urllib.parse.quote(query)}"
        f"&city={CITY_CODE}&page={page_no}&pageSize={page_size}"
    )
    resp = context.request.get(
        url,
        headers={
            "x-requested-with": "XMLHttpRequest",
            "referer": "https://www.zhipin.com/",
            "accept": "application/json, text/plain, */*",
        },
        timeout=timeout_ms,
    )
    if resp.status != 200:
        raise RiskControlDetected(f"search API HTTP {resp.status}")
    data = resp.json()
    code = data.get("code")
    if code != 0:
        zp = data.get("zpData") or {}
        raise RiskControlDetected(
            f"search API code={code} message={data.get('message')!r}",
            seed=str(zp.get("seed") or ""),
            name=str(zp.get("name") or ""),
        )
    return data.get("zpData") or {}


def parse_api_job(item: Dict) -> RawJob:
    """Map one jobList entry from the JSON API to a RawJob."""
    encrypt_job_id = item.get("encryptJobId") or ""
    labels = [_clean(x) for x in (item.get("jobLabels") or []) if _clean(x)]
    skills = [_clean(x) for x in (item.get("skills") or []) if _clean(x)]
    degree = _clean(item.get("jobDegree") or "")
    if not degree:
        for lab in labels:
            if lab in ("本科", "硕士", "大专", "学历不限", "博士", "中专/中技"):
                degree = lab
                break
    experience = _clean(item.get("jobExperience") or "") or _clean(item.get("jobExp") or "")
    # Compose a short "jd" text from the structured fields so the scorer's
    # prompt has substantive content without a detail-page call.
    jd_parts = []
    if item.get("brandIndustry"):
        jd_parts.append(f"行业:{_clean(item.get('brandIndustry'))}")
    if skills:
        jd_parts.append("技能要求:" + "、".join(skills))
    if labels:
        jd_parts.append("标签:" + "、".join(labels))
    if item.get("welfareList"):
        jd_parts.append("福利:" + "、".join(_clean(w) for w in item["welfareList"][:6]))
    tags = labels + skills
    return RawJob(
        job_id=encrypt_job_id,
        title=_clean(item.get("jobName") or ""),
        company=_clean(item.get("brandName") or ""),
        city=_clean(item.get("cityName") or ""),
        salary=_clean(item.get("salaryDesc") or ""),
        education=degree,
        experience=experience,
        url=DETAIL_URL.format(encrypt_job_id=encrypt_job_id) if encrypt_job_id else "",
        jd=" ".join(jd_parts),
        tags=tags,
        security_id=str(item.get("securityId") or ""),
        lid=str(item.get("lid") or ""),
    )


def _normalize_ws(text: str) -> str:
    # Drop the "微信扫码分享 / 举报 /" chrome before the 职位描述 heading.
    idx = text.find("职位描述")
    if 0 < idx < 60:
        text = text[idx:]
    lines = [ln.rstrip() for ln in text.replace("\r\n", "\n").splitlines()]
    out = "\n".join(lines).strip()
    return re.sub(r"\n{3,}", "\n\n", out)


def _extract_jd_from_html(html: str) -> str:
    """Pull the JD text from a detail-page HTML: the .job-sec-text div that
    follows the <h3>职位描述</h3> header."""
    idx = html.find("职位描述")
    if idx == -1:
        return ""
    m = re.search(r'class="job-sec-text"[^>]*>(.*?)</div>', html[idx:], re.S)
    if not m:
        return ""
    raw = m.group(1)
    raw = re.sub(r"<br\s*/?>", "\n", raw)
    raw = re.sub(r"<[^>]+>", "", raw)
    text = html_lib.unescape(raw)
    return _normalize_ws(text)


def fetch_detail_jd(context, job: RawJob, max_attempts: int = 3) -> str:
    """Fetch the full JD for a job.

    Primary path: HTTP GET the detail page through the browser context
    (profile cookies) with the list API's lid/securityId context — fast and
    reliable. Fallback: open a foreground tab (anti-bot intermittently
    kicks tabs to about:blank; each attempt uses a fresh tab).
    Returns normalized JD text or "".
    """
    if not job.job_id:
        return ""
    params = {}
    if job.lid:
        params["lid"] = job.lid
    if job.security_id:
        params["securityId"] = job.security_id
    url = DETAIL_URL.format(encrypt_job_id=job.job_id)
    if params:
        url += "?" + urllib.parse.urlencode(params)

    # 1) HTTP path via context.request.
    for attempt in range(max_attempts):
        try:
            resp = context.request.get(
                url,
                headers={
                    "referer": "https://www.zhipin.com/",
                    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                },
                timeout=25000,
            )
            if resp.status == 200 and "security.html" not in (resp.url or ""):
                jd = _extract_jd_from_html(resp.text())
                if jd and len(jd) >= 60:
                    return jd
        except Exception:
            pass
        time.sleep(random.uniform(2.5, 4.5))

    # 2) Fallback: foreground tab.
    for attempt in range(2):
        dp = None
        try:
            dp = context.new_page()
            dp.bring_to_front()
            dp.goto(url, wait_until="domcontentloaded", timeout=30000)
            for _ in range(6):
                time.sleep(2)
                try:
                    if dp.url.startswith("about:"):
                        break  # kicked by anti-bot → retry with a fresh tab
                    secs = dp.eval_on_selector_all(
                        ".job-detail-section, .job-sec",
                        "els => els.map(e => e.innerText.trim())",
                    )
                    jd_secs = [s for s in secs if "职位描述" in s]
                    if jd_secs:
                        return _normalize_ws(max(jd_secs, key=len))
                except Exception:
                    continue
        except Exception:
            pass
        finally:
            try:
                if dp:
                    dp.close()
            except Exception:
                pass
        time.sleep(random.uniform(6, 10))
    return ""


def run_scrape(
    queries: List[str],
    page_limit: int,
    max_jobs: int,
    delay_range: List[float],
    user_data_dir: str,
    data_dir: str,
    save_partial: Callable[[List[RawJob]], None],
    skip_if_seen: Optional[Callable[[RawJob], bool]] = None,
    fetch_detail: bool = True,
    detail_delay_range: Optional[List[float]] = None,
) -> List[RawJob]:
    """Collect jobs via the JSON API + detail pages. Checkpoints via save_partial()."""
    from playwright.sync_api import sync_playwright

    jobs: List[RawJob] = []
    seen_ids: set = set()
    if detail_delay_range is None:
        detail_delay_range = [8.0, 14.0]

    with sync_playwright() as p:
        context = _launch_context(p, user_data_dir)
        page = context.pages[0] if context.pages else context.new_page()

        # Load the homepage once so the profile's cookies/session are live
        # in this browser context (the page itself may be kicked by the
        # site's anti-bot JS — irrelevant, we don't use its DOM).
        try:
            page.goto("https://www.zhipin.com/", wait_until="commit", timeout=30000)
            time.sleep(3)
        except Exception:
            pass

        if len(context.cookies()) == 0:
            save_partial(jobs)
            context.close()
            raise RiskControlDetected("no cookies in profile — please log in once in BOSS")

        try:
            no_more: set = set()
            # Page-major (round-robin across queries) so every pool — backend,
            # game, QA — gets a share of the max_jobs quota.
            for page_no in range(1, page_limit + 1):
                if len(jobs) >= max_jobs:
                    break
                for query in queries:
                    if len(jobs) >= max_jobs:
                        break
                    if query in no_more:
                        continue
                    print(f"[i] 搜索: {query}（第{page_no}页）", flush=True)
                    try:
                        last_err = None
                        zp = None
                        for attempt in range(4):
                            try:
                                zp = api_search_jobs(context, query, page_no)
                                break
                            except RiskControlDetected as e:
                                last_err = e
                                if e.seed and attempt < 2:
                                    # The API hands out a seed for the official
                                    # security page. Opening that page resets
                                    # the risk state (user can also solve the
                                    # slider if it appears).
                                    print(f"    触发风控（{e}），打开安全验证页并等待恢复…", flush=True)
                                    _open_security_page(page, e.seed, e.name)
                                    time.sleep(10)
                                elif attempt < 3:
                                    wait_s = 8 + attempt * 6
                                    print(f"    风控/限流（{e}），{wait_s}s 后重试…", flush=True)
                                    time.sleep(wait_s)
                        if zp is None:
                            save_partial(jobs)
                            raise last_err
                    except RiskControlDetected:
                        raise
                    except Exception as e:
                        # Network/timeout hiccup (e.g. right after resume):
                        # retry once after a short wait before giving up.
                        print(f"[!] 请求失败（{query} 第{page_no}页）: {e}，8s 后重试一次…", flush=True)
                        time.sleep(8)
                        try:
                            zp = api_search_jobs(context, query, page_no)
                        except Exception as e2:
                            print(f"[!] 重试仍失败（{query}）: {e2}", flush=True)
                            no_more.add(query)
                            continue
                    job_list = zp.get("jobList") or []
                    if not job_list:
                        no_more.add(query)
                        continue
                    added = 0
                    for item in job_list:
                        if len(jobs) >= max_jobs:
                            break
                        job = parse_api_job(item)
                        if not job.job_id or job.job_id in seen_ids:
                            continue
                        seen_ids.add(job.job_id)
                        # Already scored in a previous run → skip entirely so it
                        # doesn't consume the max_jobs quota or detail-fetch time.
                        if skip_if_seen is not None and skip_if_seen(job):
                            continue
                        if fetch_detail:
                            jd = fetch_detail_jd(context, job)
                            if jd:
                                job.jd = jd
                            else:
                                print(f"    [!] 详情抓取失败，保留结构化摘要: {job.title}", flush=True)
                            jobs.append(job)
                            added += 1
                            save_partial(jobs)
                            _rand_delay(detail_delay_range)
                        else:
                            jobs.append(job)
                            added += 1
                    print(f"    第{page_no}页 新增 {added} 条（累计 {len(jobs)}）", flush=True)
                    if not zp.get("hasMore", True):
                        no_more.add(query)
                    _rand_delay(delay_range)
        except RiskControlDetected:
            save_partial(jobs)
            context.close()
            raise
        except Exception:
            save_partial(jobs)
            context.close()
            raise

        save_partial(jobs)
        context.close()

    return jobs
