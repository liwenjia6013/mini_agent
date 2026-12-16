# Bot 模式 v1 · 实现契约

> 配合 `docs/bot-mode-design.md`（方案）。已拍板：**@mention 定向**、**共享群记录**、**共享全局 model**、**成员上限 4**、**侧栏「群聊」入口**。
> 原则：**代码结构清晰、适当抽象**——群聊领域逻辑放新文件 `mini_agent/groups.py`；`web.py` 只做薄路由；不复刻 Session 的代码；前端复用现有渲染组件。

## 1. 存储路径

全部相对 `os.path.dirname(web.SETTINGS_PATH)`（生产即 `~/.mini_agent`），**调用时拼**（测试会改 `web.SETTINGS_PATH`）：

- `bots.json` — bot 档案
- `groups/<gid>.jsonl` — 群 + 事件流

路径安全：gid 必须是 `g_` + 8 位 hex（`re.fullmatch(r"g_[0-9a-f]{8}", gid)`），bot id `b_` + 8 位 hex；不合法直接当作不存在（防目录穿越）。

## 2. Bot 档案

```json
{"bots":[{"id":"b_ab12cd34","name":"米设","role":"设计师",
  "system_prompt":"你是…","color":"blue","created":1710000000.0}]}
```

- `id` 服务端生成（`b_` + 8 hex）；`name` 1–24 字符、**不允许空白**、唯一
- `color` 取调色板名：blue / violet / green / orange / cyan / magenta / red / yellow；缺省按序号轮
- `role`、`system_prompt` 可空
- v1 不带 per-bot model（用全局）

| 接口 | 说明 |
|---|---|
| `GET /api/bots` | `{"bots":[...]}` |
| `POST /api/bots` | body `{id?, name, role?, system_prompt?, color?}` → `200 {"ok":true,"bot":{...},"bots":[...]}`。无 id=新建；有 id=更新（找不到 404）。校验失败 400 `{"error":"...","code":"..."}`（如 `duplicate_name` / `bad_name`） |
| `POST /api/bots/delete` | `{id}` → `{"ok":true,"bots":[...]}` |

## 3. 群

### 3.1 jsonl 记录

- 首条：`{"type":"_group","name":"设计评审","cwd":"/path","members":["b_...","b_..."],"created":1710000000.0}`
- 其后为事件记录（**无 seq 字段**；seq = 事件在 events 数组里的下标，与 Session 的 SSE 一致）

### 3.2 Group info

```json
{"id":"g_ab12cd34","name":"设计评审","cwd":"/path","members":["b_..."],
 "created":1710000000.0,"running":false,"messages":2}
```

`messages` = 用户消息（type=="user"）条数。

### 3.3 接口

| 接口 | 说明 |
|---|---|
| `GET /api/groups` | `{"groups":[info...]}`：当前 workspace 的群（`_same_dir`），created 倒序 |
| `POST /api/groups` | `{name, members}` → 201 `{"ok":true,"group":info}`。校验：name 非空；members 1–4 个、去重、都存在（`empty_name` / `bad_members` / `too_many_members`） |
| `POST /api/groups/update` | `{id, name?, members?}` → `{"ok":true,"group":info}` |
| `POST /api/groups/delete` | `{id}` → `{"ok":true}` |
| `POST /api/groups/chat` | `{group, prompt, mentions:[bot ids]}` → 202 `{"ok":true,"group":info}`。409 running；400 `empty_prompt` / `no_mentions`（「请用 @ 选择要回答的成员」）/ `bad_mention`；mentions 去重保序 |
| `GET /api/groups/get?id=` | `{"group":info,"events":[...],"total":N}`（全量事件） |
| `GET /api/groups/events?group=&since=` | SSE：帧含 `seq`；`heartbeat`、`stream_end` 同 `/api/events` |
| `GET /api/groups/approval?group=` | `{"approval":{"rid","command"}|null}` |
| `POST /api/groups/approve` | `{group, rid, allow}` → `{"ok":true}`；不匹配 409 stale |
| `POST /api/groups/abort` | `{group}` → `{"ok":true}`（停当前 bot + 队列里剩下的） |

所有 POST 前缀校验 `X-Mini-Agent: 1`（缺 → 403，同现有）。

### 3.4 事件

- 用户：`{"type":"user","actor":"user","text":"...","mentions":["b_..."]}`
- `{"type":"speaker_start","actor":"b_...","name":"米设"}`
- bot 的 agent 事件**沿用现有 type 并加 `actor`**：`text_delta` / `thinking_delta` / `tool_start` / `tool_end` / `turn_end` / `context_compressed` / `context_usage` / `error` / `agent_end` …
- `{"type":"speaker_end","actor":"b_..."}`
- 顺序：`user` → `speaker_start` → （agent 事件）→ `speaker_end` → 下一个 mention … → `speaker_end`

### 3.5 运行语义

- 一个群同一时刻只跑一个回合（`_run_slot` 非阻塞锁，同 Session）
- mentions 按顺序**串行**：每个 bot 是独立的一次 `Agent.run(prompt)`
- 某 bot 出错 → `{"type":"error","actor":botid,"message":...}`，继续下一个
- abort → 停当前 bot，并停掉队列里剩下的
- 后台线程跑，SSE 可断线重连（同 Session）

### 3.6 每个 bot 的上下文（共享群记录 → 每个 bot 自己的视角）

每次 bot 发言前，从 **本次 user 事件之前** 的群事件重建它的 messages：

```
system = bot.system_prompt（空 → DEFAULT_SYSTEM_PROMPT）
        + 群聊前言：你是 {name}（role），在一个群聊里；成员有 …；
          别人的话以 [名字] 开头；只说你自己该说的。
之后逐条翻译群记录：
    user 的          → {"role":"user","content": text}
    该 bot 自己说的   → {"role":"assistant","content": text}
    别的 bot 说的     → {"role":"user","content": f"[{name}] {text}"}
然后正常 Agent.run(prompt)（prompt = 用户原文）
```

- 工具、`context_window`、`summarize` 都沿用现有 settings；上下文压缩对每个 bot 各自生效
- 从 text_delta 事件累积每个 speaker 的最终文本作为 transcript 的一轮
- **bash 审批**：群有自己的 approval 状态与端点（§3.3），复用现有的 `_Approval` 机制；`ask_shell` 语义同单聊

## 4. 前端（米设）

- **侧栏**：会话列表旁加「群聊」区：标题 + 「新建群」按钮 + 群条目（名字 / 成员数 / running 点）。点开进入群聊视图
- **建群**：群名 + 从 bots 勾选成员（≤4）
- **群聊视图**：
  - 顶部成员条（名字 + 颜色；点一下可在输入框插入 `@名字`）
  - 消息流：每条带发言者名字 / 颜色（bot 用其 color，用户用现有样式）；`speaker_start` 时显示「XX 正在回答…」
  - 复用现有 text/thinking/tool 卡片 / context note 渲染
  - composer 发送 → `POST /api/groups/chat`，mentions 由点成员条/输入 @ 选择得出
  - 运行中 abort；审批卡复用现有轮询链路（`/api/groups/approval` → `/api/groups/approve`）
  - 占用条可按当前发言者更新（`context_usage.actor`）
- **设置抽屉**：新增「Bots」段：bot 列表 + 新建 / 编辑（名字、角色、人设 system_prompt、颜色）+ 删除
- 新建/编辑 bot：system_prompt 多行文本

## 5. 测试口径（米测）

- bots CRUD + 校验（重名 / 空名 / 空白名字 / 上限）
- groups CRUD + 校验（成员 ≤4、成员存在性、路径安全）
- `@mention` 路由：顺序、串行、无 mention 400、非成员 400、重复去重
- 每个 bot 的上下文：别人的话 `[名字] ` 前缀、自己的话 assistant、system 前言含成员
- 事件流：actor 齐全、speaker_start/end 顺序、seq 连续、SSE 重连 since
- 持久化：重启后群 / 事件 / bot 还在；删除
- 并发：running 时 409；abort
- 审批：组内 bash 走 group approval（rid 匹配 / stale 409）
- CSRF 403
- Windows 兼容；回归 149 项全绿
