# 多级上下文压缩 · Web UI 需求与接口契约（米设）

> 状态：Stage 1 UI 需求（供米开定 web 接口契约）。只写需求，不改代码。
> 约束：原生 HTML/CSS/JS、无框架零构建零依赖；跨平台（尤其 Windows）；不改后端逻辑。
> 背景：替代 `core.py` 现有单级 `_trim_context`，升级为三级压缩（L0 原文 / L1 工具结果截断 / L2 摘要·折叠）。

---

## 1. 设置页新增项

放在现有 Settings 抽屉的 **「Agent」段**（与 Max turns / Tools / Ask shell / System prompt 同段），不动 Model / Appearance 段。

### 1.1 上下文窗口（数字输入）

- 形态：数字输入 `<input id="setContextWindow" type="number" min="8192" max="262144" step="1024" placeholder="65536">`。
- 位置：紧跟「Max turns」之后（两者都是「限制类」数值，相邻更顺）。
- 标签：`Context window`，副文案 `<em>tokens · 8192–262144，默认 65536</em>`。
- 语义：**留空 = 默认 65536**（与现有 temperature / max_tokens 的「留空=默认」一致）。
- 校验：
  - 客户端：`min`/`max` 只作用于数字输入框的微调步进，**不做硬拦截**（save 是按钮不是表单提交，原生 min/max 不挡）。
  - 服务端为权威：越界/非法 → 400 → 复用现有 `setNote` 显示 `not saved: {中文错误}`（与现有 max_turns 越界一致）。米开返回的 error 文案建议：`context_window 需在 8192 到 262144 之间`。

### 1.2 摘要压缩（开关）

- 形态：复选框，复用现有 `.check` 风格（同「Ask before running a shell command」）。
- 位置：紧跟「Ask before running a shell command」之后。
- 标签：`摘要压缩`，副文案 `<em>开启且已配 API key 时，压缩更早对话用模型生成滚动摘要；关闭或未配 key 时走确定性折叠（无需 key）</em>`。
- 语义：开关只是「允许用 LLM 摘要」的偏好；**没配 key 时即使开着也自动落到确定性折叠**（后端保证，UI 无需为此做二次判断，但副文案要写清以免用户误解）。

### 1.3 字段映射（供 Stage 2 实现）

| settings 字段 | 类型 | 默认 | 范围 | UI 元素 id |
|---|---|---|---|---|
| `context_window` | int | 65536 | 8192–262144 | `setContextWindow` |
| `summarize` | bool | false | — | `setSummarize` |

写入沿用现有 `/api/settings`（`_clean_changes` 里加校验），不碰密钥字段。

---

## 2. 对话中的占用展示

### 2.1 位置

放在 **composer 下方 statusbar**（现在是 `status · cwd` 那一行），追加一个右对齐的占用指示器：

```
[status] · [cwd]                          [████████░░░░] 19% · 12.3k/65.5k
```

- 复用现有 `.statusbar`（`display:flex`），新增元素 `margin-left:auto` 推到最右。
- 形态：一条细进度条（宽 ~72px，高 4px，圆角）+ 文本 `{percent}% · {current}/{window}`。

### 2.2 文案与颜色阈值

- 文本：`{percent}% · {current_tokens_fmt}/{window_tokens_fmt}`，例 `19% · 12.3k/65.5k`。
- 颜色（进度条 + 百分比文字一起变）：
  - `< 60%` → 绿（`--verb`）
  - `60–80%` → 黄/琥珀（新增 `--warn` 变量或直接用现有 `--danger` 的中间态，建议新增 `--warn: #b54708` / dark `#fbbf24`）
  - `≥ 80%` → 红（`--danger`）
- `title`（hover 全文）：`上下文占用 {current_tokens} / {window_tokens} tokens`。
- 无会话/无数据时：`hidden`（不显示，别显示假 0%）。

### 2.3 更新机制（关键决策，推荐 SSE 推送 + 打开时初始化，不加轮询）

- **占用只在「回合运行 / 压缩」时变化**，而这些都发生在 `Agent.run` 里、本就走 SSE 流——所以沿用 SSE，不新增轮询（现有代码唯一轮询是审批，属于已知 ponytail，不要再开第二个轮询口）。
- 两条数据来源：
  1. **初始化**：`session.info()` 加嵌套 `context: {current_tokens, window_tokens}`（即 `/api/session` 返回的 `session` 对象内，非顶层扁平字段），打开会话/断线重连时一次性拿到，meter 立即正确。
  2. **运行中**：SSE 每回合结束下发 `context_usage` 事件 `{type:"context_usage", current_tokens, window_tokens}`，meter 随流实时刷新；压缩发生时 `context_compressed` 事件自带 `after_tokens`，同样驱动 meter。
- 切换会话：走 `openSession` 重新拿 `/api/session` 的 `context`，meter 切到新会话。
- 改窗口设置后：`window_tokens` 即新的 `context_window`；保存设置成功后前端可直接用 settings 返回的 `context_window` 更新分母（不必等下一回合）。

---

## 3. 压缩触发展示

### 3.1 呈现方式

沿用现有「note」范式（`[dropped ...]` / `[aborted]` 那种淡色单行标记），在聊天流里插一条 note；不复用纯 `error` 样式（压缩不是错误）。

- 现有 `context_trimmed`（旧单级截断）note 保留不删；新的 `context_compressed` 是新事件、新 note。是否让 `context_trimmed` 退役由米开决定，UI 侧两者都处理、互不冲突。

### 3.2 文案（精确到字符串）

按 `levels` + `summarized` 拼：

| summarized | levels | 文案 |
|---|---|---|
| true | [2] | `[上下文已压缩：LLM 摘要，释放 {freed} tokens（{before} → {after}）]` |
| false | [2] | `[上下文已压缩：确定性折叠，释放 {freed} tokens（{before} → {after}）]` |
| — | [1, 2] | `[上下文已压缩：工具截断 + {摘要\|折叠}，释放 {freed} tokens（{before} → {after}）]` |
| — | [1] | `[工具输出已截断，释放 {freed} tokens（{before} → {after}）]` |

- `{摘要|折叠}`：`summarized ? "摘要" : "折叠"`。
- `{before}` / `{after}` / `{freed}` 用 §4 的 `fmtTokens` 格式化（`65536 → 65.5k`）。
- note 用 `var(--mono)`、淡色，与现有 note 一致；可选给压缩 note 一个更醒目的左缘标记（如 `⟶` 或「压缩」角标），v1 先与 note 一致、不加额外视觉。

---

## 4. 字段清单（供米开定契约）

### 4.1 settings（走现有 /api/settings 读写）

- `context_window`：int，默认 65536，范围 8192–262144，越界 400。
- `summarize`：bool，默认 false。

### 4.2 占用（两条来源，字段一致）

对象 `context`：

| 字段 | 类型 | 说明 |
|---|---|---|
| `current_tokens` | int | 当前会话已占用（估算）tokens |
| `window_tokens` | int | 窗口上限 = `context_window` 设置值 |

- 初始化：`session.info()` 加嵌套 `"context": {"current_tokens": int, "window_tokens": int}`（在 `/api/session` 返回的 `session` 对象内）。
- 运行中：SSE 事件 `{type:"context_usage", current_tokens, window_tokens}`，每回合结束（`turn_end` 之后）发一次。

> `percent` 前端自己算（`current/window`），后端可不给；若后端想顺带给 `percent`（float 0–100）也可，前端优先用后端值、缺省自算。

### 4.3 压缩事件 `context_compressed`

SSE 事件（进现有 events 流，同其它事件一样带 `seq`）：

```json
{
  "type": "context_compressed",
  "levels": [1, 2],
  "before_tokens": 65536,
  "after_tokens": 32768,
  "freed_tokens": 32768,
  "summarized": false,
  "at": 1710000000.0
}
```

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `levels` | int[] | 是 | 本次实际应用的层级，取值 1 / 2（如 `[1,2]` 表 L1+L2 都跑了） |
| `before_tokens` | int | 是 | 压缩前占用 |
| `after_tokens` | int | 是 | 压缩后占用 |
| `freed_tokens` | int | 是 | 释放量（= before − after，后端算好给我，前端不重算） |
| `summarized` | bool | 是 | 是否用了 LLM 摘要（true）还是确定性折叠（false） |
| `at` | float | 否 | 触发时间戳；note 在流里的位置已隐含时间，前端可不用，但保留无害 |

前端对 `context_compressed` 的处理：① 插 §3.2 的 note；② 用 `after_tokens` 刷新 meter（可选再补发一条 `context_usage`，或直接用本事件的 after 字段，二选一，米开定）。

---

## 5. token 展示格式化（前端约定）

```
fmtTokens(n): n < 1000 → "820"
              n < 1_000_000 → "8.2k" / "65.5k"（1 位小数，去尾 0）
              n ≥ 1_000_000 → "1.2M"
```

与现有 `fmtMs` 同风格，纯展示用，不做 token 估算（估算在 core.py）。

---

## 6. 验收标准（可逐条判定）

1. 设置抽屉「Agent」段存在「Context window」数字输入（min 8192 / max 262144 / 默认占位 65536）与「摘要压缩」开关（默认关）。
2. 留空 Context window 保存 = 用默认 65536（后端返回的 settings 里 `context_window` 为 65536）。
3. 越界/非法的 context_window 保存 → 400 → setNote 显示 `not saved: {中文错误}`。
4. 摘要压缩开关有副文案说明「需 API key；无 key 自动折叠」。
5. statusbar 出现占用指示器：进度条 + `{percent}% · {current}/{window}`，右对齐。
6. 占用颜色按阈值：<60% 绿、60–80% 黄、≥80% 红。
7. 无会话/无数据时占用指示器隐藏（不显示假 0%）。
8. 打开会话后占用指示器立即显示正确值（来自 /api/session 的 `context`）。
9. 每回合结束后占用指示器随 `context_usage` 事件刷新（不靠轮询）。
10. 压缩时聊天流插入 §3.2 对应文案的 note，字段（级别/释放量/前后占用/是否摘要）与文案一致。
11. `context_compressed` 事件后占用指示器刷新为 `after_tokens`。
12. 改窗口设置并保存后，占用指示器的分母立即更新。
13. 不引入框架/构建/依赖；只改 `mini_agent/web/` 下 HTML/CSS/JS。
14. 无 API key 时功能照常可用（确定性折叠路径，占用/压缩展示不依赖 key）。

---

## 7. 已定稿（原待拍板项）

1. 占用下发：`session.info()` 加嵌套 `context` 初始化 + SSE `context_usage` 每回合下发，不新增轮询。
2. 压缩后 meter 用 `context_compressed.after_tokens` 直接刷，不额外补发 `context_usage`。
3. 旧 `context_trimmed` 后端不再发；前端 handler 保留（防御性）。
4. 占用 60–80% 琥珀色新增 `--warn` 变量（明暗两套值：light `#b54708` / dark `#fbbf24`）。
5. `percent` 前端自算，后端不给。
6. L0/L1/L2 按窗口比例：L0 原文 50%、L1 工具截断区 30%、L2 摘要区 20%；单条 tool 截断阈值 2048、头尾各 1024 固定。
7. 摘要消息 role 用 `user` 单条，插在 system 之后。
8. 字段命名统一 `current_tokens` / `window_tokens`；`context_usage` 事件 `{type, current_tokens, window_tokens}`。
