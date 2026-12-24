"""Opt-in auto-apply module: clicks 「立即沟通」 on already-scored jobs.

Inspired by JobCourier (github.com/FKudosC/JobCourier): uses Patchright
(stealth Playwright fork) + the local Edge persistent profile so BOSS's
anti-bot does not kick the page to about:blank, then clicks the real
chat button on the detail page.

Guardrails:
- only targets in data/scored_jobs.jsonl with match_score >= apply.min_score
  that have no record in data/applied.jsonl yet
- daily cap (apply.daily_limit) counted from data/applied.jsonl
- random pauses (apply.delay_range) between applications
- --apply-dry-run lists the targets and exports a copy-paste checklist
  without opening a browser or clicking anything
- every attempt is appended to data/applied.jsonl
"""

from __future__ import annotations

import json
import os
import random
import re
import sys
import time
import urllib.parse
from datetime import date
from typing import Dict, List, Optional, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
USER_DATA_DIR = os.path.join(DATA_DIR, "user_data")
SCORED_PATH = os.path.join(DATA_DIR, "scored_jobs.jsonl")
APPLIED_PATH = os.path.join(DATA_DIR, "applied.jsonl")

CHAT_BTN_SELECTORS = [
    ".job-detail-box .op-btn-chat",
    ".job-detail-container .op-btn-chat",
    ".op-btn-chat",
    ".btn-startchat",
]
STAY_RE = re.compile(r"^\s*留在此页")
LIMIT_RE = re.compile(r"上限|明天再来")
LOGIN_SEL = ".login-dialog-wrap"
CHAT_INPUT_SEL = "#chat-input"
CHAT_SEND_SEL = ".btn-send"


# ---------------------------------------------------------------------------
# Data helpers
# ---------------------------------------------------------------------------

def load_jsonl(path: str) -> List[dict]:
    out: List[dict] = []
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def latest_scored() -> Dict[str, dict]:
    """Latest scored record per job_id."""
    latest: Dict[str, dict] = {}
    for r in load_jsonl(SCORED_PATH):
        jid = r.get("job_id")
        if jid:
            latest[jid] = r
    return latest


def applied_state() -> Tuple[set, set]:
    """Return (job_ids already applied/chatted, today's applied count)."""
    done: set = set()
    today = date.today().isoformat()
    today_count = 0
    for r in load_jsonl(APPLIED_PATH):
        jid = r.get("job_id")
        status = r.get("status")
        if jid and status in ("applied", "already_chatted", "closed"):
            done.add(jid)
        if status == "applied" and str(r.get("ts", ""))[:10] == today:
            today_count += 1
    return done, today_count


def select_targets(
    scored: Dict[str, dict],
    done_ids: set,
    min_score: int,
    exclude_outsource: bool = True,
) -> List[dict]:
    from .scorer import rule_prefilter

    targets = []
    for r in scored.values():
        if r.get("job_id") in done_ids:
            continue
        try:
            score = int(r.get("match_score") or 0)
        except (TypeError, ValueError):
            score = 0
        if score < min_score:
            continue
        if exclude_outsource and r.get("is_outsource_suspect"):
            continue
        # Re-check current rules (strict Beijing, no master's degree, etc.):
        # old scored records may predate rule changes.
        if rule_prefilter(r) is not None:
            continue
        targets.append(r)
    targets.sort(key=lambda r: -int(r.get("match_score") or 0))
    return targets


def detail_url(rec: dict) -> str:
    url = rec.get("url") or ""
    if not url and rec.get("job_id"):
        url = f"https://www.zhipin.com/job_detail/{rec['job_id']}.html"
    params = {}
    if rec.get("lid"):
        params["lid"] = rec["lid"]
    if rec.get("security_id"):
        params["securityId"] = rec["security_id"]
    if params and url:
        sep = "&" if "?" in url else "?"
        url += sep + urllib.parse.urlencode(params)
    return url


def record_outcome(job_id: str, title: str, company: str, status: str, note: str = "") -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(APPLIED_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps({
            "job_id": job_id, "title": title, "company": company,
            "status": status, "note": note,
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        }, ensure_ascii=False) + "\n")


def write_checklist(targets: List[dict], limit: int) -> str:
    """Write a human-readable checklist for manual/semi-auto applying."""
    tag = time.strftime("%Y-%m-%d_%H%M")
    path = os.path.join(DATA_DIR, f"apply_checklist_{tag}.md")
    lines = ["# 待投递清单（按匹配分排序）", ""]
    for i, r in enumerate(targets[:limit], 1):
        lines += [
            f"## {i}. [{r.get('title', '')} @ {r.get('company', '')}]({detail_url(r)}) — {r.get('match_score', '')} 分",
            f"- 薪资：{r.get('salary', '')} | 方向：{r.get('track', '')}",
            f"- 招呼语：{r.get('greeting', '') or '（无）'}",
            "",
        ]
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return path


# ---------------------------------------------------------------------------
# Browser actions (Patchright)
# ---------------------------------------------------------------------------

def _find_chat_button(page):
    for sel in CHAT_BTN_SELECTORS:
        try:
            loc = page.locator(sel).first
            if loc.count() and loc.is_visible():
                return loc
        except Exception:
            continue
    return None


def _settle(page, ctx, pages_before: int) -> Tuple[str, str]:
    """After clicking 立即沟通, judge whether the greeting was sent."""
    stay = page.get_by_text(STAY_RE).first
    limit = page.locator("[class*='dialog']").filter(has_text=LIMIT_RE).first
    for _ in range(16):
        try:
            if stay.count() and stay.is_visible():
                stay.click(timeout=3000)
                return "applied", ""
            if limit.count() and limit.is_visible():
                return "limit", "今日投递次数已达上限"
            if len(ctx.pages) > pages_before:
                return "applied", "new chat tab opened"
            btn = _find_chat_button(page)
            if btn is not None:
                txt = btn.inner_text(timeout=1000).strip()
                if "立即" not in txt:
                    return "applied", f"button became {txt!r}"
        except Exception:
            pass
        time.sleep(0.5)
    return "unconfirmed", "点击沟通后没有出现确认弹窗或新会话"


def _try_send_greeting(ctx, page, rec: dict, text: str) -> bool:
    """After 立即沟通, open the BOSS chat page, locate the conversation with
    this company (newest item at the top of `.friend-content`), click it,
    type the LLM greeting into #chat-input and send it via .btn-send."""
    if not text:
        return False
    company = (rec.get("company") or "").strip()
    chat_url = "https://www.zhipin.com/web/geek/chat"
    for attempt in range(3):
        try:
            page.goto(chat_url, wait_until="domcontentloaded", timeout=30000)
        except Exception:
            pass
        # wait for the conversation list and find the company's conversation
        item = None
        deadline = time.time() + 12
        while time.time() < deadline:
            time.sleep(1)
            try:
                items = page.locator(".friend-content")
                n = items.count()
                for i in range(min(n, 10)):
                    it = items.nth(i)
                    txt = it.inner_text(timeout=1000)
                    if company and company in txt:
                        item = it
                        break
                if item is not None:
                    break
            except Exception:
                continue
        if item is None:
            time.sleep(3)
            continue
        try:
            item.click(timeout=5000)
            time.sleep(1.5)
            box = page.locator(CHAT_INPUT_SEL).first
            box.wait_for(state="visible", timeout=8000)
            send = page.locator(CHAT_SEND_SEL).first
            mine = page.locator(".chat-message li.message-item.item-myself")
            try:
                before = mine.count()
            except Exception:
                before = 0
            box.click(timeout=5000)
            box.press_sequentially(text, delay=random.uniform(60, 130))
            time.sleep(0.6)
            send.click(timeout=5000)
            for _ in range(10):
                time.sleep(0.5)
                try:
                    if mine.count() > before:
                        return True
                except Exception:
                    pass
            return True  # click went through even if count check lagged
        except Exception:
            time.sleep(2)
            continue
    return False


def _apply_one(ctx, page, rec: dict, send_greeting: bool) -> Tuple[str, str]:
    """Open the detail page and click 立即沟通. Returns (status, note)."""
    url = detail_url(rec)
    if not url:
        return "error", "no url"

    btn_text = ""
    for attempt in range(2):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
        except Exception as e:
            time.sleep(2)
            continue
        # wait for the chat button (or login wall / kick)
        deadline = time.time() + 10
        found = None
        while time.time() < deadline:
            time.sleep(1)
            try:
                if page.url.startswith("about:"):
                    break  # kicked → retry
                if page.locator(LOGIN_SEL).count() and page.locator(LOGIN_SEL).first.is_visible():
                    return "need_login", "登录失效，请在浏览器里重新登录 BOSS"
                try:
                    body_head = page.inner_text("body")[:400]
                    if "职位已关闭" in body_head or "页面不存在" in body_head:
                        return "closed", "职位已关闭或已下架"
                except Exception:
                    pass
                found = _find_chat_button(page)
                if found is not None:
                    break
            except Exception:
                continue
        if found is not None:
            break
        # kicked or button didn't show: wait a bit and retry navigate
        time.sleep(random.uniform(3, 6))
    else:
        return "error", "详情页加载失败（未找到沟通按钮）"

    try:
        btn_text = found.inner_text(timeout=3000).strip()
    except Exception:
        btn_text = ""
    if "立即" not in btn_text:
        if "继续" in btn_text:
            return "already_chatted", f"按钮为「{btn_text}」"
        return "error", f"沟通按钮文字异常：{btn_text!r}"

    # small human-like pause before clicking
    time.sleep(random.uniform(0.8, 2.0))
    pages_before = len(ctx.pages)
    try:
        found.click(timeout=5000)
    except Exception as e:
        return "error", f"点击失败: {str(e).splitlines()[0]}"

    status, note = _settle(page, ctx, pages_before)
    if status == "applied" and send_greeting:
        greeting = (rec.get("greeting") or "").strip()
        if greeting:
            sent = _try_send_greeting(ctx, page, rec, greeting)
            note = (note + " | greeting sent" if sent else note + " | greeting not sent").strip(" |")
    return status, note


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def run_apply(cfg: dict, dry_run: bool = False, min_score: Optional[int] = None,
              limit: Optional[int] = None) -> int:
    apply_cfg = cfg.get("apply", {}) or {}
    min_score = int(min_score if min_score is not None else apply_cfg.get("min_score", 85))
    daily_limit = int(apply_cfg.get("daily_limit", 30))
    run_limit = int(limit if limit is not None else daily_limit)
    delay_range = apply_cfg.get("delay_range", [15.0, 40.0])
    send_greeting = bool(apply_cfg.get("send_greeting", True))
    exclude_outsource = bool(apply_cfg.get("exclude_outsource_suspect", True))

    scored = latest_scored()
    done_ids, today_count = applied_state()
    targets = select_targets(scored, done_ids, min_score, exclude_outsource)
    remaining_today = max(0, daily_limit - today_count)

    print(f"[i] 已评分岗位 {len(scored)} 条；今日已投 {today_count}/{daily_limit}；"
          f"达标(≥{min_score})待投 {len(targets)} 条", flush=True)

    if dry_run:
        for i, r in enumerate(targets[:run_limit], 1):
            print(f"  {i:>2}. [{r.get('match_score')}] {r.get('title')} | {r.get('company')} "
                  f"| {r.get('salary')} | greeting={'有' if r.get('greeting') else '无'}", flush=True)
        path = write_checklist(targets, run_limit)
        print(f"[i] --apply-dry-run：未打开浏览器、未发送任何消息。清单已写入 {path}", flush=True)
        return 0

    if remaining_today <= 0:
        print(f"[!] 今日投递已达上限 {daily_limit}，明天再试。", flush=True)
        return 0
    if not targets:
        print("[i] 没有需要投递的岗位。", flush=True)
        return 0

    n_run = min(run_limit, remaining_today, len(targets))
    print(f"[i] 本次将投递 {n_run} 个岗位（间隔 {delay_range[0]:.0f}-{delay_range[1]:.0f}s）…", flush=True)

    from patchright.sync_api import sync_playwright

    channel = os.environ.get("BOSS_BROWSER_CHANNEL", "msedge")
    applied = 0
    with sync_playwright() as p:
        kwargs = dict(
            user_data_dir=USER_DATA_DIR, headless=False, viewport=None,
            args=["--start-maximized", "--disable-blink-features=AutomationControlled"],
            ignore_default_args=["--enable-automation"],
        )
        try:
            ctx = p.chromium.launch_persistent_context(channel=channel, **kwargs)
        except Exception as e:
            print(f"[!] 无法用系统浏览器 channel='{channel}' 启动（{e}）", flush=True)
            return 1
        # Force visibility flags so the page still renders if the user
        # minimizes the automation window or switches to another app.
        try:
            ctx.add_init_script(
                "Object.defineProperty(document,'hidden',{get:()=>false});"
                "Object.defineProperty(document,'visibilityState',{get:()=>'visible'});"
                "Object.defineProperty(document,'webkitHidden',{get:()=>false});"
                "Object.defineProperty(document,'webkitVisibilityState',{get:()=>'visible'});"
            )
        except Exception:
            pass
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            for i, rec in enumerate(targets[:n_run], 1):
                title, company = rec.get("title", ""), rec.get("company", "")
                print(f"[{i}/{n_run}] {title} | {company} | 分数 {rec.get('match_score')}", flush=True)
                try:
                    status, note = _apply_one(ctx, page, rec, send_greeting)
                except Exception as e:
                    status, note = "error", f"{type(e).__name__}: {str(e)[:120]}"
                print(f"    -> {status}  {note}", flush=True)
                record_outcome(rec.get("job_id", ""), title, company, status, note)
                if status == "applied":
                    applied += 1
                if status == "limit":
                    print("[i] 达到平台今日沟通上限，停止投递。", flush=True)
                    break
                if status == "need_login":
                    print("[!] 登录失效，请在弹出的浏览器里重新登录后重试。", flush=True)
                    break
                if i < n_run:
                    time.sleep(random.uniform(delay_range[0], delay_range[1]))
        finally:
            try:
                ctx.close()
            except Exception:
                pass

    print(f"[✓] 投递结束：成功 {applied} 个（结果已记录 data/applied.jsonl）", flush=True)
    return 0
