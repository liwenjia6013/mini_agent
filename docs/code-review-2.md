# mini_agent 代码走查报告（第二轮 · 按建议加的功能）

> 范围：上一轮走查（`docs/code-review.md` 的 30 条已修）之后新增的功能与改动：group_state、work_tools（含 ask_back/answer_work）、memory、schedule、jobs、webtools、mcp、secrets、ask、appwindow，及 web.py / groups.py / tools.py / llm.py / web_server.py / run_tray.py / run_web.py / manage_tools.py 的改动、对应前端与测试。
> 方式：只读走查（未改任何业务代码）。每条附 file:line。
> 来源：米开（后端）、米设（前端）、米测（测试与跨切面安全/并发）。

## 概览

- **总计 22 条**：P0 **0** · P1 **0** · P2 **18**（含 4 条测试盲点）· 整洁度 **4**。
- **已证实**：CR2-04（resume 已完成 once → 死任务）、CR2-05（无 stages goal 无法 complete）、CR2-06（`_read_limited` 恰好等于上限误标截断）——均用只读脚本复现。
- **已证伪**：米测原报「空 stages 的 pass 会 IndexError」不成立（`pass` 有 `if not goal["stages"]` 守卫，返回 isError「目标没有 stages，无法 pass」，不越界）；该条已并入 CR2-05 修正描述。
- **待验证**：CR2-10（`fmtNextRun` 字符串分支未 esc，当前后端 `next_run` 恒为数字/None，字符串分支实为死代码）。

---

## P2（应修 / 健壮性 / 并发）

### CR2-01 · MCP 客户端死亡后不重启，桥接工具永久报错
- **位置**：`mini_agent/mcp.py:66-69`（`_send` 的 `poll() is not None → McpError`）、`mcp.py:184-199`（`_get_entry` 缓存不复检）
- **问题**：`_get_entry` 把 handshake 后的 client 缓存进 `_clients`，之后 `build_mcp_tools` 只复用、从不重校验。server 进程中途死掉后，缓存的 client 仍在，每次 `call_tool` 走 `_send` → `poll() is not None` → 抛「MCP…未在运行」，桥接工具永久 isError，直到重启 mini_agent。
- **触发**：接 stdio MCP server → 调一次成功 → 外部 kill 该 server → 再调同工具 → 永远报错，无自愈。
- **建议**：`call_tool`/`list_tools` 前检 `poll() is not None`，命中则 `close()` + `_clients.pop(key)`，让下一次 `_get_entry` 重建。
- **来源**：米开（米测 test_mcp 的 `test_dead_server_call_iserror` 已复现「死了→isError」这一现象）

### CR2-02 · `mcp._request` 假唤醒延长超时 + `_send` 竞态抛裸异常
- **位置**：`mini_agent/mcp.py:106-126`（`cond.wait(timeout)`）、`mcp.py:67-69`（`_send` 的 `stdin.write/flush`）
- **问题 a**：`cond.wait(timeout)` 每次传**完整** timeout，假唤醒后 `while not done` 再等满 60s，实际超时被放大。
- **问题 b**：`_send` 里 `poll()` 判活到 `stdin.write` 之间进程刚死，`write` 抛 `BrokenPipeError`，未转成 `McpError`，工具返回「MCP 调用失败：[Errno 32] Broken pipe」。
- **建议**：a 用 `deadline = monotonic()+timeout`，每次 `cond.wait(min(剩余, 0.5))`；b 把 `stdin.write/flush` 包 `try/except OSError → raise McpError("server died")`。
- **来源**：米开

### CR2-03 · MCP 客户端缓存对配置修改不失效
- **位置**：`mini_agent/mcp.py:172-174`（`_key` 含 command/args/env）、`_get_entry`
- **问题**：改 `mcp.json`（换 args/env/server）后，进程级 `_clients` 仍返回旧 handshake 过的 client+tools，直到重启才生效。
- **建议**：文档注明「改 mcp.json 需重启」，或提供失效接口。
- **来源**：米测（与 CR2-01 相关但不同：这条是「配置变了不重建」，CR2-01 是「进程死了不重建」）

### CR2-04 · resume 已完成的 `once` 任务变成死任务（已证实）
- **位置**：`mini_agent/schedule.py:130`（resume 分支 `t["when"].get("type") != "once"` 守卫）
- **问题**：`once` 跑完后 `enabled=false, next_run=None`。`schedule_edit resume` 把 `enabled` 置 true，但 `next_run is None and type != "once"` 为假 → 不重算 next_run。结果 `enabled=true` 且 `next_run=None`，`tick` 的 due 判断永远不命中 → 静默死任务。
- **复现**：`create at=未来` → 到期停用 → `edit resume` → 列表显示启用但永不触发（实测 `enabled=True, next_run=None`）。
- **建议**：resume 时若 `next_run is None` 且 once、原始 `at` 仍未来，重算 `next_run=next_run(when, now)`；过去时间则拒绝 resume 或直接停用提示。
- **来源**：米开（已验证）

### CR2-05 · 无 stages 的 goal 永远无法 complete（已证实，文案误导）
- **位置**：`mini_agent/group_state.py:50-51`（`stages` 可选）、`group_state.py` 的 `complete` 门槛
- **问题**：`start` 允许不传 `stages`（建出 `stages=[]` 的 active goal），但 `complete` 被 `not goal["stages"]` 拦住，永远报「所有 stage 通过后才能 complete」。这种 goal 只能 show/revise/stop，走不到 completed。
- **复现**：`group_goal start` 只给 title/objective/acceptance 不给 stages → `complete` 恒 isError（实测；`pass` 则正确报「目标没有 stages，无法 pass」，无 IndexError）。
- **建议**：`start` 里 stages 缺省时要么拒绝（要求至少一个 stage），要么 `complete` 对空 stages 直接放行（无阶段即无门槛）。
- **来源**：米开（已验证）、米测（原报「空 stages 的 pass 会 IndexError」**已证伪**，并入本条修正）

### CR2-06 · `_read_limited` 把「恰好等于上限」误标 truncated（已证实）
- **位置**：`mini_agent/webtools.py:102-111`（`over_limit = total >= limit`）
- **问题**：循环 `while total < limit`，total 恰好到达 `limit`（body 正好 2MB）就退出，`over_limit = total >= limit` 判 True → `details.truncated=True` + 文本尾加 `[…truncated]`。无法区分「正好 2MB」与「超过 2MB」。
- **复现**：`_read_limited(Resp(100), 100)` → `over_limit=True`（内容完整却标截断）。
- **建议**：到 limit 后再试读 1 字节判是否还有剩余；或接受保守标记并在文档写明。
- **来源**：米开（已验证）

### CR2-07 · `webtools.fetch` 读满 2MB body 才判断 `status >= 400`
- **位置**：`mini_agent/webtools.py:139`（`_read_limited(...)`）在 `webtools.py:141`（`if status >= 400`）之前
- **问题**：对 404/500 且 body 很大的响应，白读满 2MB 再判错。
- **建议**：先 `if status >= 400: return _err(...)`，再读 body。
- **来源**：米测

### CR2-08 · `job_output` 无锁读共享 `job` 字段（合并）
- **位置**：`mini_agent/jobs.py:114`（`bytes(job["output"])`）、`jobs.py:110`（`job["status"]`）vs `jobs.py:62-88`（`_reader` 后台线程改 `job["output"]`/`status`/`exit_code`）
- **问题**：`job["output"]` 是 bytearray，reader 线程 `extend`/`del` 无锁，`job_output` 无锁 `bytes(...)` 拷贝。CPython GIL 下不会撕裂，但依赖实现细节；换 PyPy / free-threading 会数据竞争。
- **触发**：background 大输出命令运行中调 `job_output(wait=0)` → 读到中间快照（可能少几行）。
- **建议**：读侧 `with _jobs_lock` 快照（`bytes(job["output"])` + `status` + `truncated`），或 output 换只读快照 + 状态独立锁字段。
- **来源**：米开 CR2-03 + 米测 CR2-01（同一条，合并）

### CR2-09 · `web_fetch` 可抓 loopback（含 mini_agent 自身端点）（低危）
- **位置**：`mini_agent/webtools.py:119-120`（只校验 scheme 是 http/https，不限 host）
- **问题**：模型可调 `web_fetch("http://127.0.0.1:8765/api/settings")` 读到 `keyHint`（掩码尾 4 位）、`/api/secrets` 的 name/description/hasValue（无 value）、会话 transcript（可能含已读文件内容）。因是用户本地 agent、本身有文件/网络工具，低危。
- **建议**：工具描述提示不要抓 loopback/内网，或对 `127.0.0.1/localhost/169.254.x` 做可选拦截。
- **来源**：米测

### CR2-10 · `fmtNextRun` 返回值未 `esc` 就进 `innerHTML`（待验证）
- **位置**：`mini_agent/web/app.js:1354`（`` `…${fmtNextRun(s.next_run)}` `` 未转义）、`app.js:1325`（`if (typeof ts === "string") return ts;` 原样返回）
- **问题**：字符串分支原样进 innerHTML。当前后端 `next_run` 恒为数字/None，字符串分支是死代码，故标待验证；若某天 `next_run` 存成格式化字符串，即成注入面。
- **建议**：字符串分支也 `esc()`，或渲染处对结果 `esc()`。
- **来源**：米设

### CR2-11 · `fmtNextRun(0)` 显示成 1970
- **位置**：`mini_agent/web/app.js:1323-1327`（只判 `null`/`""`，没判 `0`）
- **问题**：`new Date(0*1000).toLocaleString()` = 1970/1/1。当前 `next_run` 完成后是 None（走「—」），0 不产生，属潜在边界。
- **建议**：`if (!ts) return "—"`（与 `ts == null` 合并）。
- **来源**：米设

### CR2-12 · `answerAsk` 失败移除卡片、无重试
- **位置**：`mini_agent/web/app.js:823-833`（catch 里 `el.remove()` + `note(err)` 后 return）
- **问题**：网络抖动或 rid 不符（409）导致 `POST /api/ask/answer` 失败 → 卡片消失，但服务端 agent 仍阻塞等答案（最长 300s 超时），用户无法再答，回合拖到超时。
- **建议**：失败时保留卡片并恢复按钮/输入可重试，或明确提示「回答失败，回合将超时」。
- **来源**：米设

### CR2-13 · 轮询无 in-flight 去重
- **位置**：`mini_agent/web/app.js:728-730`（`setInterval(() => { checkApproval(); checkAsk(); }, 600)`，各自 fetch 无「上一请求未回」保护）
- **问题**：loopback 偶发慢（>600ms）时并发请求堆积（`checkApproval` 是老模式，`checkAsk` 新增同款）。
- **建议**：加 `inFlight` 标志位，上笔未回则跳过本 tick。
- **来源**：米设

### CR2-14 · 无障碍：提问卡 / 工单卡 / 协作面板状态不播报
- **位置**：`mini_agent/web/app.js:790-821`（提问卡无 `role`/`aria-live`）；工单卡 `.work-card`/`.work-qa`/`.work-note`、协作面板 `renderCollab` 同样无 `role="status"`/`aria-live`
- **问题**：屏幕阅读器感知不到「agent 正在提问」「工单完成」等异步更新。
- **建议**：提问卡加 `role="dialog"`/`aria-label`，工单/状态容器加 `aria-live="polite"`。
- **来源**：米设

---

## 测试盲点（P2）

### CR2-15 · `mcp._request` 超时路径（60s/120s）无测试
- **位置**：`mini_agent/mcp.py:20-21`（`_REQUEST_TIMEOUT/_CALL_TIMEOUT`）、`mcp.py:106-126`（`cond.wait(timeout)` 超时分支）
- **问题**：现有 test_mcp.py 只测握手成功/调用成功/error/死进程，没测「server 存活但永不回包」的超时。此分支若坏不会被发现。
- **建议**：monkeypatch 超时常量为小值 + 「只读 stdin 不回包」的 fake server，断言超时后 `McpError` 且 pending 被 pop。
- **来源**：米测

### CR2-16 · `webtools.fetch` 的 2MB `over_limit` 分支无测试
- **位置**：`mini_agent/webtools.py:102-111`、`139`、`150`
- **问题**：只测了 `max_chars` 截断，没测 `MAX_FETCH_BYTES` monkeypatch 小值后 `over_limit=True → details.truncated=True`。
- **建议**：monkeypatch `MAX_FETCH_BYTES` 小值 + 大 body，断言 `truncated` 且 content 含 `[…truncated]`。
- **来源**：米测

### CR2-17 · `ask` 超时/中止后迟到的 answer（stale）无测试
- **位置**：`mini_agent/ask.py:54-60` vs `mini_agent/web.py:915-917`（`_post_ask_answer` 的 `done.is_set()` → 409 stale）
- **问题**：只测了「rid 错 → 409」，没测「已超时/已答 → 409 stale」。
- **建议**：补「answer 后再次 answer → 409」「timeout 后 answer → 409」。
- **来源**：米测

### CR2-18 · `jobs.kill_job` 与 `_reader` 的 killed 时序无测试
- **位置**：`mini_agent/jobs.py:116-127` vs `jobs.py:78-85`
- **问题**：kill 后 reader 的 `proc.wait()` 与 `kill_job` 的 `status="killed"` 先后是隐含契约，无测试锁死。
- **建议**：补「kill 一个正在产出的 job → 最终 status 稳定 killed、exit_code 一致」。
- **来源**：米测

---

## 整洁度 / 可读性 / 效率

### CR2-19 · 编码探测逻辑重复
- **位置**：`mini_agent/jobs.py:31-36`（`_decode`）vs `mini_agent/tools.py` 的 `_decode_output`（含 OEM 码页，更完整）
- **问题**：jobs.py 又写一份 `utf-8 → locale → cp936`，与 tools 语义重叠，后台任务在中文 Windows 下走不到 OEM 码页分支，行为与前台 bash 略不一致。
- **建议**：抽 `mini_agent/encoding.py` 或作为参数从 tools 传入，两处共用。
- **来源**：米开

### CR2-20 · 死变量 `schedulesList`
- **位置**：`mini_agent/web/app.js:1321`（声明）、`app.js:1338`（赋值，全程无读取）
- **建议**：删除。
- **来源**：米设

### CR2-21 · `setNote` 家族四份重复
- **位置**：`app.js:1129`（setSkillNote）、`1330`（setSchedNote）、`1404`（setSecretNote）、`2132`（setBotNote）
- **问题**：四份逻辑几乎一字不差（textContent + className + hidden）。
- **建议**：抽 `setListNote(el, prefix, text, kind)` 通用 helper。
- **来源**：米设

### CR2-22 · 列表 + 删除按钮样板重复
- **位置**：`app.js:1157`（renderSkills）、`1337`（renderSchedules）、`1411`（renderSecrets）、`2014`（renderBots）、`2040`（renderSideBots）
- **问题**：都在手写「item 容器 + main + × 删除按钮 + hover 显隐」。
- **建议**：抽 `renderListRow()` 小 helper。
- **来源**：米设

---

## 核实说明

- **不重复旧 30 条**：`docs/code-review.md` 的 30 条（含 readread、两工单只回报一次、missing-session recurring 僵尸、_body Content-Length、非回环 RCE、markdown XSS 等）均已修并复验，本轮不重复列。
- **本轮核实修正**：
  - 米测原报「空 stages 的 `pass` 会 IndexError」**证伪**——`pass` 有 `if not goal["stages"]` 守卫，返回 isError；真实问题是 `complete` 对空 stages 死局（CR2-05）。
  - 米开 CR2-04（resume 死任务）、CR2-06（`_read_limited` 恰好上限）**已用只读脚本复现证实**。
  - `mcp.py close()` 已补关 stdin/stdout（`mcp.py:163-169`），米测上一轮观察到的 ResourceWarning 已不成立，未列。
- **本轮只读**：未改任何业务代码；仅新增本文档。

---

## 修复状态（修复轮）

> 修复轮分工：米开（后端 CR2-01~09、19）、米设（前端 CR2-10~14、20~22）、米测（补 CR2-15~18 测试盲点 + 回归 + 更新本文档）。

| CR | 修复人 | 状态 | 回归测试 |
|---|---|---|---|
| CR2-01 MCP 死 client 重建 | 米开 | 已修（`_evict` 改为 `entry.get("client") is client` 比较，死 client 真被弹出） | `test_cr2_fixes.test_death_evicts` |
| CR2-02 假唤醒超时 + `_send` 裸异常 | 米开 | 已修（`deadline` + `min(remaining,0.5)` + `except OSError→McpError`） | `test_cr2_fixes.test_timeout` |
| CR2-03 缓存不失效 | 米开 | 已修（`_invalidate_if_changed` 按 mtime 清缓存） | 无专门用例（mtime 失效难确定性测） |
| CR2-04 resume 死任务 | 米开 | 已修（重算 next_run / 过去则拒） | `test_cr2_fixes.test_resume_completed_once_rejected` / `test_resume_once_recomputes_when_at_future` |
| CR2-05 空 stages complete | 米开 | 已修（`goal["stages"] and not all(...)`） | `test_cr2_fixes.test_complete_empty_stages_succeeds` |
| CR2-06 恰好 2MB 误标 | 米开 | 已修（`resp.read(1)` 探测） | `test_cr2_fixes.test_read_limited_exactly_limit_not_over` |
| CR2-07 先读体再判 400 | 米开 | 已修（status 判错挪到读体前） | `test_cr2_fixes.test_fetch_status_400_does_not_read_body` |
| CR2-08 job_output 无锁读 | 米开 | 已修（读侧/写侧都加 `_jobs_lock`） | `test_cr2_fixes.test_kill_status_stable`（时序）+ 既有 jobs 用例 |
| CR2-09 web_fetch loopback | 米开 | 已修（工具描述加「不要抓 loopback/内网」提示，不硬拦截） | 无（文档性） |
| CR2-10 fmtNextRun 未 esc | 米设 | 已修（字符串分支 `esc(ts)`） | `test_cr2_fixes.test_frontend_fixes` |
| CR2-11 fmtNextRun(0)=1970 | 米设 | 已修（`if (!ts) return "—"`） | 同上 |
| CR2-12 answerAsk 失败删卡 | 米设 | 已修（catch 恢复按钮 + note，不删卡） | 同上（`回答失败`） |
| CR2-13 轮询无去重 | 米设 | 已修（`approvalInFlight`/`askInFlight`） | 同上 |
| CR2-14 a11y 不播报 | 米设 | 已修（ask-card `role="region"` + `aria-label`；工单卡 `role="status"`；collabBody `aria-live="polite"`） | `test_cr2_fixes.test_frontend_fixes` + `test_frontend_a11y_index_html` |
| CR2-15 MCP 超时盲点 | 米测 | 已补测 | `test_cr2_fixes.test_timeout` |
| CR2-16 2MB over_limit 盲点 | 米测 | 已补测 | `test_cr2_fixes.test_fetch_over_max_bytes_truncated` |
| CR2-17 ask stale 盲点 | 米测 | 已补测 | `test_cr2_fixes.test_answer_then_answer_stale` / `test_answer_after_timeout_stale` |
| CR2-18 jobs kill 时序盲点 | 米测 | 已补测 | `test_cr2_fixes.test_kill_status_stable` |
| CR2-19 编码探测重复 | 米开 | 已修（新建 `encoding.py`，tools/jobs 复用） | `test_cr2_fixes.test_decode_output` / `test_tools_reuses_encoding` |
| CR2-20 死变量 schedulesList | 米设 | 已修（删） | `test_cr2_fixes.test_frontend_fixes`（`assertNotIn`） |
| CR2-21 setNote 重复 | 米设 | 已修（抽 `setListNote`） | 同上 |
| CR2-22 列表样板重复 | 米设 | 已修（抽 `listDelBtn`，未强行抽 renderListRow——保持行为） | 同上 |

### 发现的新问题（已解决）

~~`mcp.py:36` `_evict` 是 no-op~~——已由米开修复（`entry.get("client") is client`），`test_death_evicts` 已去掉 `@expectedFailure` 转绿，CR2-01 现已真正生效。

### 修复后全量结果（23 套）
`test_mini_agent` 31 · `test_web` 28 · `test_skills` 52 · `test_context_compression` 24 · `test_models` 14 · `test_groups` 32 · `test_fixes` 16 · `test_manage_tools` 13 · `test_per_bot_skills` 19 · `test_tray` 19 · `test_group_state` 21 · `test_work_tools` 18 · `test_work_qa` 11 · `test_memory` 17 · `test_bot_config` 16 · `test_schedule` 26 · `test_jobs` 13 · `test_webtools` 20 · `test_mcp` 13 · `test_secrets` 18 · `test_ask` 16 · `test_appwindow` 12 · `test_cr2_fixes` 15 = **464 项全绿**。
