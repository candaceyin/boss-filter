# boss-filter

本地 BOSS直聘 岗位筛选器：Playwright 抓取 → 规则预筛 → LLM 评分 → 去重 → 报告导出。

**安全模式**：只做筛选、打分、去重、生成打招呼草稿和导出报告。**不会**自动点击
"立即沟通"，**不会**自动发送任何消息。

## 安装

```powershell
cd boss-filter
pip install -r requirements.txt
playwright install chromium
```

## 配置

1. 编辑 `resume_summary.md` 填入你的技术栈 / 项目 / 可到岗时间（LLM 打分和打招呼草稿都依赖它）。
2. `config.yaml` 已内置默认条件：北京、纯后端或纯前端、允许实习。
3. 环境变量（可选，不配则用关键词启发式评分）：

```powershell
$env:LLM_BASE_URL = "https://api.deepseek.com/v1"   # OpenAI 兼容网关，不带 /chat/completions
$env:LLM_API_KEY  = "sk-..."
```

当前 `config.yaml` 的 `filter_model` 设为 `deepseek-chat`，换网关时记得改模型名。

## 实现说明（重要）

- **抓取走 JSON API**（`/wapi/zpgeek/search/joblist.json`），不解析页面 DOM：BOSS 页面的
  反爬 JS 会把自动化浏览器踢到 `about:blank` 并给搜索/详情页上滑块验证，但列表 API 只需
  登录 cookie 即可正常返回（`salaryDesc` 是明文，绕过字体反爬）。
- **完整 JD 从详情页抓取**：用浏览器上下文 HTTP 请求（带 cookie）访问
  `job_detail/{encryptJobId}.html?lid=…&securityId=…`（参数来自列表 API），从
  `<h3>职位描述</h3>` 后的 `job-sec-text` div 取正文；HTTP 失败时回退到前台标签页方式。
  可在 `config.yaml` 设 `fetch_detail: false` 关闭。
- **全量复评**：`python -m src.rescore_all` 会用当前简历和规则重评 data 里所有历史岗位
  （先用配置的搜索词重搜补齐旧岗位的 securityId/lid 并补抓 JD）。
- **筛选规则**：北京必须是岗位城市（严格 `city == 北京`）；要求硕士/研究生/博士学历的
  岗位硬拒；外包/驻场/派遣/培训/销售/运维/算法 等仍硬拒；全栈交 LLM 标 mixed。
  岗位池包含：后端开发（主）、**游戏开发**（服务端/客户端/引擎）、**测试开发**（测开/自动化），
  LLM track 会标 `backend`/`game`/`qa`；纯前端岗位（无"游戏"字样）硬拒，游戏标题里的"前端"放行。
- **浏览器用系统 Edge**（`channel="msedge"`）：Playwright 自带的 Chrome for Testing 会被
  立即识别。可用环境变量 `BOSS_BROWSER_CHANNEL=chrome` 切换成系统 Chrome。
- 遇到 API 风控码（如 37 环境异常，带 seed/name）会自动打开官方安全验证页重置风控状态
  再重试；已评过的岗位（seen_jobs.jsonl）直接跳过，不占 `--max-jobs` 名额。

## 一键运行（推荐）

key 已写入本地 `.env`（已 gitignore），不用在终端里粘贴：

```powershell
cd boss-filter
.\run.ps1 --max-jobs 30
```

**注意**：从聊天/终端截图或界面复制 key 时，显示打码用的 `•` 圆点会被一起复制进去（非 ASCII），
`run.ps1` 会直接报错拦截。换 key 请编辑 `.env` 里的 `LLM_API_KEY=` 行，填 DeepSeek 控制台里的真实 key。

## 使用

```powershell
# 完整流程（抓取 + 预筛 + LLM 评分 + 去重 + 导出报告）
python -m src.main --max-jobs 30

# 试运行：只抓取并跑规则预筛，不调 LLM、不导出
python -m src.main --dry-run

# 覆盖搜索词
python -m src.main --queries "Golang 实习" --queries "前端 实习"

# 用缓存的 raw_jobs.jsonl 重新评分（不再访问 BOSS直聘）
python -m src.main --score-only

# 自动投递（可选，会真的点「立即沟通」发消息——请先 dry-run 看名单）
.\run.cmd --apply-dry-run                # 列出达标待投岗位 + 导出清单，不开浏览器
.\run.cmd --apply --apply-limit 1        # 先试投 1 个
.\run.cmd --apply                        # 按 config.yaml 的 apply.* 规则投递
```

### 自动投递（`--apply`，参考 JobCourier 实现）

- 用 **Patchright**（反检测版 Playwright）+ 系统 Edge 持久化 profile（`data/user_data`）打开
  职位详情页，找 `.op-btn-chat` 按钮，文字是「立即沟通」才点击；点击后处理「留在此页」弹窗 /
  「次数上限」提示，用按钮变「继续沟通」或新开聊天页判定成功。
- 成功后可把该岗位的 LLM 招呼语草稿通过 `#chat-input` + `.btn-send` 发到聊天框
  （`apply.send_greeting: true`）。
- 目标选择：`scored_jobs.jsonl` 里匹配分 ≥ `apply.min_score`（默认 80）、不在
  `data/applied.jsonl`、且通过当前规则预筛的岗位；每日上限 `apply.daily_limit`（默认 60，
  按 `applied.jsonl` 当日成功数计）；每次之间随机停顿 `apply.delay_range`。
- 结果（applied / already_chatted / limit / need_login / error）逐条追加到 `data/applied.jsonl`。
- 风险自负：自动打招呼属于平台灰产行为，高频可能被限制或封号，建议小额度使用。

报告输出到 `data/report_YYYY-MM-DD_HHMM.csv` 和 `.md`（含可点击链接与打招呼草稿）。

## 首次运行 / 登录

首次运行会打开一个真实的 Chromium 窗口。若 BOSS直聘 要求登录或验证，
程序会**保存当前进度并干净退出**——在浏览器里手动完成登录后重新运行即可
（登录态持久化在 `data/user_data/`）。

## 结构

```
src/scraper.py   Playwright 持久化上下文、多选择器兜底、风控安全退出
src/scorer.py    规则预筛（外包/驻场/培训/销售/运维/算法硬拒；后端/游戏/测开三赛道）+ LLM JSON 评分
src/storage.py   seen_jobs.jsonl 去重（job_id + 公司|职位|薪资 指纹）+ CSV/MD 导出
src/main.py      CLI：--dry-run / --max-jobs / --queries / --score-only
```

## 定时任务（夜间抓取 + 上午投递）

Windows 任务计划里有两个任务（包装脚本已放进仓库，日志写到 `data/cron.log`）：

| 任务名 | 时间 | 执行 | 作用 |
|---|---|---|---|
| `boss-filter-nightly-scrape` | 每天 23:30 | `cron_scrape.cmd` → `run.cmd --max-jobs 120` | 抓新岗位 + 评分 |
| `boss-filter-morning-apply` | 每天 09:00 | `cron_apply.cmd` → `run.cmd --apply` | 投递 ≥80 分未投岗位 |

注册命令（换机器时用，cmd 里执行一遍即可）：

```cmd
schtasks /Create /F /TN "boss-filter-nightly-scrape" /TR "\"%~dp0cron_scrape.cmd\"" /SC DAILY /ST 23:30
schtasks /Create /F /TN "boss-filter-morning-apply" /TR "\"%~dp0cron_apply.cmd\"" /SC DAILY /ST 09:00
```

常用管理命令：

```cmd
schtasks /Query  /TN "boss-filter-morning-apply" /FO LIST
schtasks /Run    /TN "boss-filter-morning-apply"        :: 立刻测试一次
schtasks /Change /TN "boss-filter-morning-apply" /ST 08:30
schtasks /Delete /TN "boss-filter-morning-apply" /F
```

注意：任务在**已登录的交互会话**里运行（投递时会弹出 Edge 窗口，别关）；电脑关机/睡眠时不会执行。
