"""Rule pre-filter + LLM scoring for BOSS直聘 job listings.

Two stages:
1. Rule pre-filter: hard-reject obvious non-targets (outsourcing, dispatch,
   training agencies, sales, QA, ops, algorithm roles, non-Beijing cities).
   全栈 / 前后端不限 are NOT hard-rejected — the LLM flags those as
   `mixed` / `ambiguous` instead.
2. LLM scoring: strict-JSON request to an OpenAI-compatible
   /chat/completions endpoint (config via LLM_BASE_URL / LLM_API_KEY env),
   with timeout + retry. If no LLM is configured, falls back to a
   keyword-based heuristic score so --dry-run and fixture tests still work.
"""

from __future__ import annotations

import json
import re
import sys
import time
import os
from typing import Dict, List, Optional
from urllib import request as urllib_request, error as urllib_error

# ---------------------------------------------------------------------------
# Rule pre-filter
# ---------------------------------------------------------------------------

# Keywords that mean an instant reject, per spec. Note "算法" only applies
# when the title itself is an algorithm role; "测试" likewise for QA titles.
HARD_REJECT_TITLE_KEYWORDS = [
    "外包", "驻场", "劳务派遣", "培训机构", "校企合作",
    "销售", "BD", "商务拓展", "运维", "SRE", "算法工程师", "算法",
]
HARD_REJECT_ANY_FIELD_KEYWORDS = ["外包", "驻场", "劳务派遣", "培训机构", "校企合作"]

# Words that must NOT trigger hard rejection (LLM handles them as mixed/ambiguous).
SOFT_TRACK_KEYWORDS = ["全栈", "前后端不限", "web开发", "软件开发", "研发工程师"]

BACKEND_HINTS = ["后端", "服务端", "Golang", "Go ", "Java", "Python", "微服务", "MySQL", "Redis", "PHP", ".NET", "C++"]
FRONTEND_HINTS = ["前端", "Web前端", "TypeScript", "React", "Vue", "Next.js", "工程化", "JavaScript"]
INTERNSHIP_HINTS = ["实习", "intern", "校招", "应届"]

BEIJING_ONLY = ["北京"]

# Degrees that mean "not for us": candidate is an undergraduate; jobs that
# strictly require a master's/PhD are dropped outright.
MASTER_PLUS_KEYWORDS = ["硕士", "研究生", "博士", "MBA"]

# Backend-only preference: pure frontend titles are dropped outright.
# "前后端不限"/全栈 stay in play (substring "前后端" contains "前端", so guarded).
FRONTEND_TITLE_KEYWORDS = ["前端", "Web前端", "H5开发", "小程序开发"]


def rule_prefilter(job) -> Optional[Dict]:
    """Return a rejection dict if the job is an obvious non-target, else None.

    `job` is a dict with at least title/company/salary/jd/tags/city.
    """
    title = job.get("title", "")
    company = job.get("company", "")
    city = job.get("city", "")
    education = job.get("education", "") or ""
    blob = " ".join(
        [title, company, education, job.get("salary", ""), " ".join(job.get("tags", []) or []), (job.get("jd") or "")[:400]]
    )

    # Strict Beijing-only: the job must explicitly be based in Beijing.
    if not any(allow in city for allow in BEIJING_ONLY):
        return {"rejected": True, "reason": f"city_not_beijing:{city or 'unknown'}"}

    # Hard reject master's/PhD-required roles (degree field or tags).
    degree_blob = education + " " + " ".join(job.get("tags", []) or [])
    for kw in MASTER_PLUS_KEYWORDS:
        if kw in degree_blob:
            return {"rejected": True, "reason": f"degree_master_plus:{kw}"}

    # Backend-only: drop pure frontend titles (keep 前后端不限/全栈 for the LLM).
    if "前后端" not in title and "游戏" not in title:
        for kw in FRONTEND_TITLE_KEYWORDS:
            if kw in title:
                return {"rejected": True, "reason": f"frontend_not_target:{kw}"}

    # Hard keyword rejects — but only the structural/agency ones on the whole
    # blob; role-type ones (销售/测试/运维/算法) on title + tags to avoid
    # nuking a backend job that merely mentions "配合测试团队".
    for kw in HARD_REJECT_ANY_FIELD_KEYWORDS:
        if kw in blob:
            return {"rejected": True, "reason": f"hard_reject:{kw}"}
    title_blob = title + " " + " ".join(job.get("tags", []) or [])
    for kw in HARD_REJECT_TITLE_KEYWORDS:
        if kw in title_blob:
            # Don't let generic "软件开发/研发" titles get killed by 算法 mention in tags.
            if kw == "算法" and any(h in title for h in ("开发", "研发", "后端", "前端")) and "算法" not in title:
                continue
            return {"rejected": True, "reason": f"hard_reject:{kw}"}

    return None


def heuristic_track_and_score(job) -> Dict:
    """Keyword-only fallback scoring when no LLM is configured."""
    title = job.get("title", "")
    blob = title + " " + (job.get("jd") or "")[:800] + " " + " ".join(job.get("tags", []) or [])
    backend = sum(1 for k in BACKEND_HINTS if k.lower() in blob.lower())
    frontend = sum(1 for k in FRONTEND_HINTS if k.lower() in blob.lower())
    both = backend > 0 and frontend > 0
    if backend >= 3 and frontend >= 3:
        track = "ambiguous"
        score = 60
    elif both:
        track = "mixed"
        score = 65
    elif backend:
        track = "backend"
        score = 78
    elif frontend:
        track = "frontend"
        score = 78
    else:
        track = "ambiguous"
        score = 50
    is_internship = any(k.lower() in blob.lower() for k in INTERNSHIP_HINTS)
    if is_internship and track in ("backend", "frontend"):
        score = min(100, score + 10)
    return {
        "track": track,
        "is_internship": bool(is_internship),
        "match_score": score,
        "resume_pass_rate": max(0, min(100, int(round(score * 0.8)))),
        "is_outsource_suspect": any(k in blob for k in HARD_REJECT_ANY_FIELD_KEYWORDS),
        "matched_points": [k for k in (BACKEND_HINTS + FRONTEND_HINTS) if k.lower() in blob.lower()][:6],
        "risk_flags": [],
        "greeting": "",
    }


# ---------------------------------------------------------------------------
# LLM scoring (OpenAI-compatible /chat/completions)
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = (
    "你是一个求职筛选助手。输入是一个BOSS直聘职位的结构化信息和候选人简历。"
    "请严格输出 JSON，不要输出任何其他文字。JSON schema:\n"
    "{\n"
    '  "track": "backend" | "game" | "qa" | "frontend" | "mixed" | "ambiguous" | "non_dev",\n'
    '  "is_internship": true | false,\n'
    '  "match_score": 0-100 的整数,\n'
    '  "resume_pass_rate": 0-100 的整数,\n'
    '  "is_outsource_suspect": true | false,\n'
    '  "matched_points": ["与候选人匹配的简历证据（技能/项目）", ...],\n'
    '  "risk_flags": ["风险点，如大量驻场/外包痕迹/招聘要求含糊/淘汰点"],\n'
    '  "greeting": "string or empty"\n'
    "}\n"
    "match_score（匹配度）必须逐项对照候选人的项目经历与技能栈来打：\n"
    "  项目一 票务预约与超时关单系统：Go、Gin、MySQL、Redis(Lua 预扣/版本号乐观锁)、唯一请求 ID 防重、"
    "延迟队列超时关单、k6 压测 1000 并发 4650 QPS/P99 58ms、Redis 宕机与进程强杀下 context.Context+WaitGroup 优雅停机、"
    "380 条积压订单 12s 内状态对齐、锁等待超时率 11.4%→0.2%；\n"
    "  项目二 Agent 异步任务执行器：Go、Redis、MySQL、OpenAI 兼容网关、状态机、最大执行步数、"
    "熔断降级(429/5xx)、预算超支 0%、非关联任务可用性 99.6%、日志指标排查；\n"
    "  技能栈：Go/Gin、Goroutine/Channel/Context/WaitGroup、MySQL 事务/索引/连接池、Redis String/ZSet/Lua、"
    "订单状态流转、接口防重、超时重试、延迟队列、熔断降级、Docker、Linux、Git、k6、pprof；2027 届本科，北京工业大学物联网工程。\n"
    "评分标准：纯后端开发岗位（允许实习）与候选人项目/技术栈高度相关 90-100，相关 75-89，"
    "部分相关 55-74（在 matched_points / risk_flags 写明缺什么）；"
    "游戏开发岗位（track=game：游戏服务端/客户端/引擎/Unity/Unreal 等）也接受：游戏服务端(Go/C++) 与候选人匹配 85-95；"
    "游戏客户端/引擎偏 C++/C#/Unity 需写清技术栈差异，匹配 65-85；"
    "测试开发岗位（track=qa：测开/自动化测试/测试平台开发）也接受：需要写代码做测试工具/平台/自动化的 80-92，"
    "纯手工功能测试/点点点且无代码要求 40-60 并在 risk_flags 说明；"
    "纯前端岗位 30-50 并在 risk_flags 说明「前端岗位，非后端方向」；"
    "全栈/前后端不限/职责混杂(开发+测试+运维) 50-75 并在 risk_flags 说明；"
    "非研发岗位 0-20；要求硕士及以上学历的岗位 0-30 并说明。"
    "is_outsource_suspect 判断是否有外包/驻场/人力派遣痕迹。\n"
    "resume_pass_rate（BOSS直聘简历初筛通过率，0-100 的整数）：预估 HR 在 BOSS直聘收到这份简历后"
    "通过初筛（愿意回复/要简历/约面）的概率。综合考虑：硬性门槛（2027 届本科、北京工业大学、"
    "实习天数/时长/到岗时间）、技能与岗位要求匹配度、项目经历含金量（有真实压测数据与故障恢复验证）、"
    "院校背景与岗位竞争激烈程度（大厂热门岗竞争大适当降低）、对实习经历/城市/语言的限制。"
    "resume_pass_rate 与 match_score 不必相等：岗位很匹配但门槛极高/竞争极大时通过率应更低。\n"
    "只有当 match_score >= 给定的阈值时才填写 greeting（不超过120字，中文，"
    "礼貌、简短、突出候选人匹配点），否则 greeting 为空字符串。"
)

USER_TEMPLATE = """候选人画像:
{resume}

职位信息:
标题: {title}
公司: {company}
城市: {city}
薪资: {salary}
标签: {tags}
JD(截断):
{jd}

规则预筛结论: {prefilter}
greeting 阈值: {threshold}
请输出严格 JSON。"""


class LLMError(Exception):
    pass


class LLMScoreClient:
    """Minimal OpenAI-compatible chat/completions client with retry."""

    def __init__(self, base_url: str, api_key: str, model: str, timeout_seconds: int = 30):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout_seconds

    @classmethod
    def from_env(cls, cfg: Dict) -> Optional["LLMScoreClient"]:
        base = os.environ.get(cfg.get("base_url_env", "LLM_BASE_URL"), "").strip()
        key = os.environ.get(cfg.get("api_key_env", "LLM_API_KEY"), "").strip()
        if not base or not key:
            return None
        # urllib encodes HTTP headers as latin-1; a key containing non-ASCII
        # chars (e.g. full-width characters or Chinese punctuation pasted by
        # accident) would crash with a cryptic codec error — catch it early.
        if not key.isascii():
            bad = [c for c in key if not c.isascii()]
            print(
                f"[!] LLM_API_KEY 含有非 ASCII 字符（{''.join(bad[:5])!r}…），"
                f"可能粘贴时混入了全角字符/中文标点。请重新设置环境变量。",
                file=sys.stderr,
            )
            return None
        if not base.isascii():
            print("[!] LLM_BASE_URL 含有非 ASCII 字符，请重新设置。", file=sys.stderr)
            return None
        model = os.environ.get("LLM_MODEL", "").strip() or cfg.get("filter_model", "gpt-4o-mini")
        return cls(base, key, model, cfg.get("timeout_seconds", 30))

    def _post_once(self, messages: List[Dict], use_response_format: bool = True) -> str:
        url = f"{self.base_url}/chat/completions"
        payload_obj = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.2,
        }
        if use_response_format:
            payload_obj["response_format"] = {"type": "json_object"}
        payload = json.dumps(payload_obj).encode("utf-8")
        req = urllib_request.Request(
            url,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
                # Cloudflare in front of some gateways rejects python-urllib's
                # default UA with 403/error 1010 — send an app identity instead.
                "User-Agent": "boss-filter/1.0",
            },
            method="POST",
        )
        try:
            with urllib_request.urlopen(req, timeout=self.timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib_error.HTTPError as e:
            # Some OpenAI-compatible gateways don't support response_format;
            # retry once without it (our parser tolerates plain/fenced JSON).
            if use_response_format and e.code in (400, 404, 422):
                return self._post_once(messages, use_response_format=False)
            raise
        try:
            return body["choices"][0]["message"]["content"]
        except (KeyError, IndexError):
            raise LLMError(f"unexpected LLM response shape: {body}")

    def chat_json(self, system: str, user: str, retries: int = 2) -> str:
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        last_err: Optional[Exception] = None
        for attempt in range(retries + 1):
            try:
                return self._post_once(messages)
            except (urllib_error.URLError, TimeoutError, LLMError, OSError) as e:
                last_err = e
                time.sleep(1.5 * (attempt + 1))
        raise LLMError(f"LLM call failed after {retries + 1} attempts: {last_err}")


def _parse_llm_json(raw: str) -> Dict:
    """Tolerant extraction of a JSON object from the LLM reply."""
    raw = raw.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end > start:
        raw = raw[start : end + 1]
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as e:
        raise LLMError(f"LLM returned invalid JSON: {e}: {raw[:200]}")
    # Normalize / validate schema fields.
    obj.setdefault("track", "ambiguous")
    obj.setdefault("is_internship", False)
    obj.setdefault("match_score", 0)
    obj.setdefault("resume_pass_rate", 0)
    obj.setdefault("is_outsource_suspect", False)
    obj.setdefault("matched_points", [])
    obj.setdefault("risk_flags", [])
    obj.setdefault("greeting", "")
    try:
        obj["match_score"] = max(0, min(100, int(obj["match_score"])))
    except (ValueError, TypeError):
        obj["match_score"] = 0
    try:
        obj["resume_pass_rate"] = max(0, min(100, int(obj["resume_pass_rate"])))
    except (ValueError, TypeError):
        obj["resume_pass_rate"] = 0
    for k in ("matched_points", "risk_flags"):
        if not isinstance(obj[k], list):
            obj[k] = [str(obj[k])]
    for k in ("track", "greeting", "is_internship", "is_outsource_suspect"):
        if not isinstance(obj[k], (str, int, float, bool)):
            obj[k] = ""
    return obj


def score_job(
    job_dict: Dict,
    resume_summary: str,
    prefilter_note: str,
    llm: Optional[LLMScoreClient],
    threshold_for_greeting: int,
) -> Dict:
    """Score one job. Uses the LLM when configured, else keyword heuristics."""
    if llm is None:
        result = heuristic_track_and_score(job_dict)
        result["greeting"] = ""
        if result["match_score"] >= threshold_for_greeting:
            result["greeting"] = build_heuristic_greeting(job_dict, result)
        return result

    user = USER_TEMPLATE.format(
        resume=resume_summary,
        title=job_dict.get("title", ""),
        company=job_dict.get("company", ""),
        city=job_dict.get("city", ""),
        salary=job_dict.get("salary", ""),
        tags=", ".join(job_dict.get("tags", []) or []),
        jd=(job_dict.get("jd") or "")[:1500],
        prefilter=prefilter_note or "通过",
        threshold=threshold_for_greeting,
    )
    raw = llm.chat_json(SYSTEM_PROMPT, user)
    return _parse_llm_json(raw)


def build_heuristic_greeting(job_dict: Dict, score_result: Dict) -> str:
    track = score_result.get("track", "")
    track_cn = "后端开发" if track == "backend" else "前端开发"
    points = "、".join(score_result.get("matched_points", [])[:3]) or "相关技术栈"
    return (
        f"您好，看到贵司的{job_dict.get('title', '')}岗位与我的{track_cn}方向非常匹配"
        f"（熟悉{points}），我有相关项目经验，可尽快到岗实习，期待与您沟通！"
    )
