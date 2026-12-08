# mini_agent 多级上下文压缩 · 算法与契约

> 状态：Stage 1 定稿（待米设确认 UI 侧、待 Chief 拍板「待定项」）
> 约束：只用标准库（运行时零依赖）；LLM 摘要复用现有 `llm.py`（urllib）；**不引入 tokenizer**（用字符估算）；无 key 也能跑（确定性折叠路径）；跨平台（token 估算、截断、事件序列化都用纯 Python，无平台差异）；不碰 `settings.json` 的密钥字段（`context_window`/`summarize` 是普通字段）。

---

## 1. 目标

把 `core.py` 现有的**单级截断**（`MAX_CONTEXT_CHARS = 200_000` 写死，超了丢最旧）升级为**可配置窗口 + 三级保真压缩**：

- 设置页可设窗口大小、摘要开关；
- 对话中展示当前窗口占用、压缩触发情况；
- 压缩分三级：L0 原文 / L1 工具结果截断 / L2 摘要或确定性折叠。

`_trim_context()` 与 `context_trimmed` 事件被本方案**取代**（不再是「按字符预算丢最旧」，而是按 tokens 分级压缩）。

---

## 2. Token 估算（stdlib 无 tokenizer）

### 2.1 CJK 判定

单个字符 `ch` 属于 CJK 当且仅当 `ord(ch)` 落在：

| 范围 | 内容 |
|---|---|
| `0x4E00–0x9FFF` | CJK 统一表意文字（基本汉字） |
| `0x3400–0x4DBF` | CJK 扩展 A |
| `0xF900–0xFAFF` | CJK 兼容表意文字 |
| `0x3040–0x30FF` | 平假名 + 片假名 |
| `0xAC00–0xD7AF` | 谚文音节 |
| `0x3000–0x303F` | CJK 标点 |
| `0xFF00–0xFFEF` | 全角形式/标点 |

### 2.2 估算公式

- **CJK 字符 ≈ 1.5 字 / token**，即每个 CJK 字符 ≈ `1 / 1.5` token。
- **非 CJK 字符 ≈ 4 字符 / token**，即每个非 CJK 字符 ≈ `1 / 4` token。
- **混合文本**：逐字符分类，各自累加后求和。
- **换行/空白**：按非 CJK 计（每 4 个 ≈ 1 token）。不做空白折叠（保持确定性、可测）。

```python
def estimate_tokens(text: str) -> int:
    cjk = sum(1 for ch in text if _is_cjk(ch))
    other = len(text) - cjk
    return math.ceil(cjk / 1.5 + other / 4.0)
```

- 空串 → 0；结果向上取整，最小 0。

### 2.3 消息列表占用

```python
def estimate_messages_tokens(messages: list[dict]) -> int:
    return sum(estimate_tokens(json.dumps(m, ensure_ascii=False)) for m in messages)
```

**必须 `ensure_ascii=False`**：否则 CJK 被 `json.dumps` 转成 `\uXXXX`（6 字符），会被误判为非 CJK 而高估。占用是对**序列化后的消息**估算（含少量 JSON 结构开销，作为保守上界）。

---

## 3. 三级压缩算法

消息列表 = `[0] system`（基础提示词 + skills 段，**永远保留、不动**）+ 会话消息。压缩时把会话消息按「新 → 旧」分成三区：

```
[system] | ... L2（摘要/折叠）... | ... L1（截断）... | ... L0（原文）...
                                    ← 旧                     新 →
```

默认常量（均为模块级，可调）：

| 常量 | 默认值 | 含义 |
|---|---|---|
| `L0_RATIO` | 0.50 | 最近 50% 窗口完整保留（L0 原文区） |
| `L1_RATIO` | 0.30 | 接下来 30% 窗口为 L1 截断区（L2 区 = 最旧 20%） |
| `L1_TRIGGER_TOKENS` | 2048 | 单条 tool 消息超过此值才截断 |
| `L1_HEAD_TOKENS` | 1024 | 截断后保留头部 |
| `L1_TAIL_TOKENS` | 1024 | 截断后保留尾部 |
| `WINDOW_DEFAULT` | 65536 | 默认窗口（tokens） |
| `WINDOW_MIN` / `WINDOW_MAX` | 8192 / 262144 | 窗口范围 |
| `TRIGGER_RATIO` / `TARGET_RATIO` | 0.80 / 0.50 | 触发/回退阈值 |

### 3.1 L0 —— 原文

从最新一条**往前**累加 `estimate_tokens`，直到累计 ≥ `window × L0_RATIO`（或到 system 为止），该区间**原样保留**，不截断、不摘要。

边界规则（防孤儿 tool）：L0 的最旧一条**不得是 `tool` 消息**（其 assistant `tool_calls` 父消息已被压走，OpenAI 兼容 API 会 400）。分区边界一律**对齐到 `user` 消息**（turn 原子，不把 tool 与其 assistant 父消息拆到两个区）。

### 3.2 L1 —— 工具结果截断

对 **L1 区**内的 `role == "tool"` 消息：

- 若 `estimate_tokens(content) > L1_TRIGGER_TOKENS`，把 content 替换为：
  `头(L1_HEAD_TOKENS) + 省略标记 + 尾(L1_TAIL_TOKENS)`。
- 省略标记文案（跨平台，纯文本）：
  ```
  …[工具输出已截断：省略约 {N} tokens]…
  ```
  `{N}` = 原始 tokens − 头 − 尾（四舍五入）。

截断需要两个纯 Python 辅助（按 §2 的字符→token 规则精确截到预算，**不引入 tokenizer**）：

```python
def truncate_head(text: str, budget: int) -> str   # 最长前缀，token 估算 ≤ budget
def truncate_tail(text: str, budget: int) -> str   # 最长后缀，token 估算 ≤ budget
```

- L1 只动 `tool` 消息的 content，不动 `user`/`assistant` 正文。

### 3.3 L2 —— 摘要 / 确定性折叠

对 **L2 区**（比 L1 更旧的所有消息）：

- **条件 A（LLM 摘要）**：`config["api_key"]` 非空 **且** `settings.summarize == true` 时，用 LLM 生成一段滚动摘要。
- **条件 B（确定性折叠）**：否则（无 key 或关闭 summarize），丢弃 L2 区并留一句标记——**无 key 也能跑**。

两者都用**单条 `role == "user"` 消息**替换整个 L2 区，放在 `messages[0]`（system）之后、L1 之前：

```python
# 条件 A
{"role": "user", "content": f"[更早对话摘要]\n{summary}"}
# 条件 B
{"role": "user", "content": "[更早的对话已压缩]"}
```

**LLM 摘要复用 `llm.py`（非流式）**，新增一个非流式接口（复用 `normalize_base_url` + urllib + auth 头）：

```python
# llm.py
def chat_once(config: dict, messages: list[dict], max_tokens: int = 1024) -> str:
    """非流式 /chat/completions；返回 choices[0].message.content。stream=False。"""
```

`core.py` 侧封装：

```python
def _summarize(self, l2_messages: list[dict]) -> str:
    """拼一条固定摘要指令 + l2_messages，调 chat_once；任何异常都回退到确定性折叠。"""
```

固定摘要指令（放成最后一条 user 消息）：

```
把以下对话压缩成一段简洁的滚动摘要，保留：关键事实、已做出的决定、未完成的任务、
工具输出的关键结果。用原文的语言输出，不超过 500 字。
```

- 摘要输出 `max_tokens=1024`；摘要本身在下一次压缩时又作为「更旧内容」被再次摘要（滚动）。
- **摘要结果不进 system prompt、不污染 skills 段**（§3.0 明确 system 永远不动）。

### 3.4 压缩顺序

一次压缩触发时，按 **L2 → L1 → L0** 顺序执行（先折最旧、再截中间、最近不动）。`context_compressed` 的 `levels` 记录本次**实际执行**了哪些级别：纯摘要/折叠只有 L2；L2 区已空时只有 L1；两者都做则为 `[1, 2]`。

---

## 4. 触发与回退

- **触发**：每轮 `turn_start` 后、发模型前估算占用；`占用 > window × 0.80` 时执行一次压缩。
- **回退目标**：压到 `≈ window × 0.50`。
- **回退兜底**（极端单条超大消息，压不回 50% 时）：
  1. 若 L2+L1 之后仍 > 50%，对**当前最大的一条消息**（system 除外，任意角色）做 L1 式头尾截断；
  2. 仍 > 50%（病态，如一条消息本身超过半窗且无法再截）——照常继续，发 `context_compressed` 上报实际 `freed_tokens`（可为 0），**绝不丢 system、绝不丢最新一条、绝不产生孤儿 tool 消息**。

---

## 5. 事件 schema

### 5.1 `context_compressed`（压缩触发，进现有 events 流）

```json
{
  "type": "context_compressed",
  "levels": [1, 2],
  "before_tokens": 53000,
  "after_tokens": 30000,
  "freed_tokens": 23000,
  "summarized": true,
  "at": 1710000000.0
}
```

| 字段 | 类型 | 说明 |
|---|---|---|
| `type` | string | 固定 `"context_compressed"` |
| `levels` | int[] | 本次实际执行的级别，`{1, 2}` 的子集（`[2]`=仅摘要/折叠，`[1]`=仅截断，`[1,2]`=都做） |
| `before_tokens` | int | 压缩前占用 |
| `after_tokens` | int | 压缩后占用 |
| `freed_tokens` | int | 释放量 = before − after |
| `summarized` | bool | L2 是否走了 LLM 摘要（false = 确定性折叠） |
| `at` | float | 触发时间戳（epoch 秒） |

### 5.2 `context_usage`（每轮占用，进现有 events 流）

每轮 `turn_end` 兜底下发，压缩后补一条，供前端占用指示条实时更新：

```json
{ "type": "context_usage", "current_tokens": 31000, "window_tokens": 65536 }
```

| 字段 | 类型 | 说明 |
|---|---|---|
| `current_tokens` | int | 当前占用（估算） |
| `window_tokens` | int | 当前窗口大小 |

> 前端初始占用（刷新/重连）不靠历史事件回放，靠 §7.3 的 `session.info()` 补全；压缩后 meter 直接用 `context_compressed.after_tokens` 刷，不必等下一条 `context_usage`。

---

## 6. settings 字段

存 `~/.mini_agent/settings.json`（普通字段，**不动 api_key 等密钥字段**）：

| 字段 | 类型 | 默认 | 范围/校验 |
|---|---|---|---|
| `context_window` | int | 65536 | 8192–262144，非法 → 400 中文报错 |
| `summarize` | bool | false | 布尔 |

`_defaults()` 增加这两项；`_clean_changes()` 增加校验；`_settings_payload()` 增加返回（页面可见）。

---

## 7. Web 接口契约

### 7.1 设置读写（复用现有 `/api/settings`）

- `GET /api/settings` → 返回体新增 `context_window`（int）、`summarize`（bool）。
- `POST /api/settings` body 可含 `context_window` / `summarize`，`_clean_changes` 校验后落盘并 `_apply_settings()` 推到 live 会话（下一回合用新值，不打断在跑回合）。

### 7.2 占用 + 压缩事件下发（复用现有 `/api/events` SSE）

- `context_compressed`、`context_usage` 作为普通 agent 事件进入现有 `/api/events` 流（按 seq 去重、断线重连同现有机制）。
- **不新增轮询接口**；前端在 SSE 里收到这两个事件即可更新占用条与压缩记录。

### 7.3 初始占用（`session.info()` 扩展）

`Session.info()` 新增**嵌套 `context` 字段**，随 `/api/state`（会话列表）与 `/api/session?id=`（单会话）返回：

```json
{ "id": "...", "title": "...", "context": { "current_tokens": 31000, "window_tokens": 65536 }, ... }
```

| 字段 | 类型 | 说明 |
|---|---|---|
| `context.current_tokens` | int | 当前占用（估算） |
| `context.window_tokens` | int | 当前窗口（来自 settings） |

> 占用是 `estimate_messages_tokens(agent.messages)` 的即时值；live 会话数量少、估算廉价，故按需计算，无需额外缓存。

---

## 8. 已定稿（Chief 拍板，实现以此为准）

1. **摘要 role**：接受 `role: "user"` 单条方案，插在 system 之后、不碰 system/skills；`summarize=true` 且有 key 才走 LLM 摘要，否则确定性折叠（`[更早的对话已压缩]`）。
2. **L0/L1/L2 分区按窗口比例**：L0 原文 = 最近 50%、L1 工具截断区 = 接下来 30%、L2 摘要区 = 最旧 20%；单条 tool 截断阈值 2048、头尾各 1024 保持固定。
3. **`context_trimmed`**：后端**删除发送**、改发 `context_compressed`；前端 handler 保留不删（防御性）；米测同步改用例。
4. **字段命名统一**：占用字段用 `current_tokens` / `window_tokens`；`session.info()` 加嵌套 `context:{current_tokens, window_tokens}`；SSE `context_usage` 用 `{type, current_tokens, window_tokens}`。
5. **压缩后 meter 刷新**：用 `context_compressed.after_tokens` 直接刷；`context_usage` 每回合 `turn_end` 兜底下发。
6. **触发回退**：占用 > `window × 0.80` 触发、压回 ≈ `window × 0.50`；顺序 L2→L1→L0；压不回时对最大单条（system 除外）头尾截断兜底；绝不丢 system/最新一条/不造孤儿 tool。
