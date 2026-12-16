# mini_agent Bot 模式（多 agent 群聊）设计方案

> 状态：方案草案（只讨论，未开工）
> 前置：在现有「单 agent ↔ 用户」的 Web 会话之上加一种「群聊」会话。

## 1. 目标

- 用户建一个群，群里放几个 bot；每个 bot 有名字、角色、系统提示词（可选自己的 model）
- 用户在群里发消息并 @ 某个 bot，被 @ 的 bot 依次回答
- 群里的对话是**共享的一份记录**，所有成员都看得到
- 群 / 成员 / 记录持久化，刷新、重启还在
- 单聊（现有）完全保留，群聊与它并存

**非目标（v1 不做）**：DS Bot 那种 admin 调度 / 派活 / 任务板 / 群目标；跨群记忆；多 bot 同时并行打字。

## 2. 现有基础（哪些能直接复用）

| 现有 | 群聊里的角色 |
|---|---|
| `core.Agent` | 每个 bot 一个 Agent 实例，model / system_prompt / tools / context_window / summarize 原样可用 |
| `Agent.run()` 事件流 | 每个 bot 的回答仍产出同样事件（text_delta / tool_start / tool_end / context_compressed …） |
| `web.Session` 的 jsonl + SSE + seq 重放 | 群聊沿用同一套机制，事件多一个 `actor` |
| `settings.json` 的 model / tools / context_window | 作为群聊的默认值；bot 可覆盖 model / system_prompt |
| 上下文压缩 | 每个 bot 自己的 Agent 上下文压缩照旧生效 |
| 前端聊天流渲染 | 消息加个「发言者」名字/颜色即可复用；工具卡片、压缩 note 不动 |

## 3. 数据模型

### 3.1 Bot 档案

`~/.mini_agent/bots.json`（新文件，不碰 settings.json 的 key）

```json
{"bots": [
  {"id": "b_ab12", "name": "米设", "role": "设计师",
   "system_prompt": "你是…", "model": "", "color": "blue"}
]}
```

- `model` 空 = 用全局设置；非空 = 该 bot 用这个模型（下拉复用 `/api/models`）
- `system_prompt` 空 = 用默认提示词
- `name` 同时是 @mention 的键（`@米设`），需要唯一；`id` 是内部主键

### 3.2 群

`~/.mini_agent/groups/<gid>.jsonl`（与现有 sessions 的 jsonl 同构，append-only）

- `_group` 记录：`name` / `cwd` / `members` / `created`（最后一条赢）
- 其余就是事件流，每条多一个 `actor` 字段：`"user"` 或 bot id
- 群列表通过扫文件头 `_group` 得到（复用 `_scan_sessions` 的做法）

### 3.3 群会话对象

`GroupSession`（新类）：`members: list[BotProfile]`、`events: list[dict]`、`running` + `_run_slot`（同一时刻只有一个群回合在跑）、`cwd`（沿用当前 workspace）。

## 4. 发言路由（核心）

**v1 推荐：@mention 定向**

- 用户发群消息时可 @ 一个或多个成员
- 被 @ 的成员按 mention 顺序**串行**各回答一次
- 没有 @：不启动任何 bot，前端提示「@ 一个成员来回答」（也可配一个默认值班 bot）
- 提供一个「所有人」入口（前端展开成给全体成员排队）

**后续可选（不在 v1）**

- 全员轮流：每个成员都回一轮
- lead 调度：一个 lead bot 决定由谁回答 / 是否派活（额外一次模型调用，即 DS Bot 的 admin 模式）
- 先做 @mention：行为确定、花费可控、实现最小；调度模式等用起来再谈

## 5. 上下文怎么给每个 bot 看

**共享同一份群记录**（source of truth = group events），每次某 bot 要发言前为它构造 messages：

```
system: 该 bot 的 persona + 群聊规则（「你在群聊里，成员有 A/B/你；别人的话以 [名字] 开头」）
之后把群记录逐条翻译：
   user 的消息        → role: user
   这个 bot 自己说的   → role: assistant
   别的 bot 说的       → role: user，前面加 "[名字] "
然后照常 Agent.run()（同一套工具 / 同一套链路）
```

- 用现成的 context_window / summarize，对**每个 bot 独立**的上下文做三级压缩
- 每个 bot 的 messages 不单独持久化：从事件流重建（避免多份状态不一致）
- **代价**：每个 bot 都看一份完整群记录 ⇒ token 成本 ×N。缓解：v1 成员数上限（≤4）、只有被 @ 的才跑、每个 bot 的上下文压缩照旧
- 工具调用事件也带 actor；重建上下文时只取该 bot 的最终文本回答即可

## 6. 事件流

- seq 与现有 seq 一致（群内全局递增），SSE 断线重连 `since=seq` 照旧
- 每条事件加 `actor`：`"user"` | bot id → 前端画发言者名字/颜色
- 新增边界事件：`speaker_start` / `speaker_end`（前端显示「米设正在回答…」）
- 用户消息：`{"type":"user","actor":"user","text":"...","mentions":["b_ab12"]}`

## 7. Web API（新增）

| 方法 / 路径 | 作用 |
|---|---|
| `GET /api/bots` | bot 档案列表 |
| `POST /api/bots` | 新建 / 更新 bot（name / role / system_prompt / model） |
| `POST /api/bots/delete` | 删 bot |
| `GET /api/groups` | 当前 workspace 的群列表（id/name/members/created/running） |
| `POST /api/groups` | 新建群（name + member ids） |
| `POST /api/groups/update` | 改群名 / 成员；`/api/groups/delete` 删群 |
| `POST /api/groups/chat` | 发群消息（group, prompt, mentions）→ 202，起后台回合 |
| `GET /api/groups/events?group=&since=` | SSE，同 `/api/events` 格式，事件带 actor |
| `GET /api/groups/get?id=` | 打开群：群信息 + 历史事件 |
| 复用 `GET /api/models` | bot 的 model 下拉照用 |

所有 POST 带 `X-Mini-Agent: 1` 头（同现有 CSRF 机制）。

## 8. UI

- 侧栏：现有会话列表旁加「群聊」小节（或 tab），群列表 + 「新建群」
- 新建群：勾选成员（来自 bots）
- 群聊界面：
  - 顶部成员条（名字 / 颜色，点一下可 @）
  - 消息流每条带发言者：颜色条 + 名字（bot 用颜色，用户用现有样式）
  - 工具卡片 / 压缩 note 复用现有组件
  - composer：@ 弹出成员补全（先做「点成员条插入 @」也可以）
  - 「正在回答…」指示（speaker_start / end）
  - 运行中可停止（复用现有 abort 语义）
- 设置抽屉：新增「Bots」段（名字 / 角色 / 人设 system prompt / model 下拉），与 Skills 段并列

## 9. 并发 / 中止 / 错误

- 一个群同一时刻只跑一个回合（`_run_slot` 同 Session 语义）；@ 了两个成员 → 同一个后台线程里**串行**跑两个 Agent
- 某个 bot 报错 → 事件流里一条带 actor 的 error，队列里后续 bot 建议继续
- abort：停当前 bot，并停队列里剩下的
- 重启：群记录在 jsonl 里 → 事件回放，群仍在列表

## 10. 持久化与兼容

- 新文件：`~/.mini_agent/bots.json`（0600）、`~/.mini_agent/groups/<gid>.jsonl`
- 现有 sessions 完全不动 —— 单聊与群聊并存，数据互不影响
- 设置里不动 api_key

## 11. 分期与粗估

| 阶段 | 内容 |
|---|---|
| S1 后端 | bots.json 档案 + GroupSession + 群 jsonl + @mention 路由 + 事件 actor + 新接口 + SSE（新增 `group.py`，改 `web.py`） |
| S2 前端 | 群列表 / 建群 / 成员条 / 发言者样式 / 发送与流式渲染 / Bots 设置段 |
| S3 测试 | 路由、发言顺序、上下文构造、持久化/重启、abort、错误、与上下文压缩共存、CSRF、Windows 兼容 |

粗估：新增 `group.py` 约 300–500 行，`web.py` +200 行左右，前端 +400 行，测试 40–60 项。总量约等于「上下文压缩」那一轮，可能略大。
可选以后：全员 / lead 模式、群公告 / 群记忆、任务板。

## 12. 待拍板

1. **v1 路由**：@mention 定向（推荐）还是全员轮流？
2. **bot 是否独立 model**：v1 先共享全局 model（推荐），还是每个 bot 可选？
3. **上下文**：所有成员看同一份群记录（推荐）？还是各自私有？
4. **成员上限**：v1 限 4 个？
5. **入口**：侧栏加「群聊」区（推荐），还是独立页面？
