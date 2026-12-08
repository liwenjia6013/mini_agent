# mini_agent Skill 规范与 Web API 契约

> 状态：Stage 1 草稿（待米设确认 UI 侧，待 Chief 拍板「待定项」）
> 约束：只用标准库（`zipfile`、`json`、`os`、`base64` 等），零第三方依赖；跨平台（尤其 Windows）；不碰 `~/.mini_agent/settings.json`（0600 存密钥）。

---

## 1. 目标与范围

让 mini_agent 支持 Anthropic Agent Skills 标准的 skill：

1. Web UI 上传 zip，服务端校验后解压到 `~/.mini_agent/skills/<name>/`。
2. skill 的元数据（`name` + `description`）注入系统提示词，正文按需加载——不全量塞 prompt，省 token。
3. Web UI 提供列表 / 启停 / 预览管理。

本阶段只定契约，不改实现。

---

## 2. Skill 目录结构

解压后、以及磁盘上的布局：

```
~/.mini_agent/
├── settings.json        # 已有，存 API key —— 本阶段绝不读写
├── sessions/            # 已有，会话 jsonl
├── skills/              # 新增：skill 本体，每个子目录是一个 skill
│   ├── pdf-tools/
│   │   ├── SKILL.md     # 必填，位于 skill 根目录
│   │   └── scripts/     # 可选资源：脚本、模板、引用文件，任意嵌套
│   │       └── extract.py
│   └── code-review/
│       ├── SKILL.md
│       └── prompts/...
└── skills-state.json    # 新增：启停状态（0600），独立于 settings.json
```

要点：

- **skill 名 = 目录名**。zip 解压后，`skills/` 下只有一个顶层目录，目录名即 skill 名。
- 名字约束：`^[a-z0-9][a-z0-9-]*$`，长度 1–64（小写字母/数字/连字符，与 Anthropic 惯例一致）。
- `SKILL.md` 必须直接位于该目录下；其它文件自由组织，供正文引用（如脚本路径）。
- **启停状态单独存 `skills-state.json`**，不写进 `skills/` 目录内部（避免与解压内容撞名），更不碰 `settings.json`。

---

## 3. SKILL.md 格式

### 3.1 结构

```
---
name: pdf-tools
description: 从 PDF 提取文本、合并/拆分页面。当用户提到 PDF、提取文字、转文本时使用。
version: 1.0.0
license: MIT
---

这里是正文：写给 agent 看的操作步骤、命令、示例、注意事项。
```

第一行必须是 `---`，以独占一行的 `---` 收尾 frontmatter，之后全部是正文 Markdown。

### 3.2 frontmatter 字段

| 字段 | 必填 | 类型 | 说明 |
|---|---|---|---|
| `name` | ✅ | string | skill 名，**必须与目录名一致**（不一致按错误处理） |
| `description` | ✅ | string | 何时触发 + 做什么。**注入系统提示词的就是它**，≤ 1024 字符（超长在注入时截断，不拦上传） |
| `version` | 可选 | string | 版本号，仅展示 |
| `license` | 可选 | string | 许可证，仅展示 |
| `author` | 可选 | string | 作者，仅展示 |
| `metadata` | 可选 | 扁平 `key: value` | 额外元数据，原样保留、不注入 prompt |
| 其它未知键 | 可选 | — | 忽略，不报错 |

### 3.3 YAML 子集（标准库没有 yaml 解析器，这是硬约束）

frontmatter 只接受一个**受限的扁平子集**，逐行手写解析：

- 每行一条 `key: value`；`key` 为 `[a-z][a-z0-9-]*`。
- `value` 支持三种：
  1. **裸标量**：行尾剩余文本（`description: 做某事`）。
  2. **引号标量**：`"..."` 或 `'...'`（仅支持 `\"` / `\'` 转义，不支持多行）。
  3. **块标量** `|`（literal）：`description: |` 后跟缩进行，按 `\n` 拼接（多行 description 用这个）。
- **不支持**：嵌套 map、列表、锚点 `&`、tag、多文档 `---` 分隔、`>`（folded）。
- 解析失败 → 该 skill 视为非法，上传返回 422。

> 理由：`json` 是标准库自带，但 SKILL.md 是 Anthropic 生态既有格式（YAML frontmatter），必须兼容；因此只实现一个能覆盖实际 skill 的最小 YAML 子集，超出的拒绝并给出明确报错。

### 3.4 正文约定

- 正文是写给 agent 的操作说明：什么时候用、步骤、要跑的命令、输出什么、注意什么。
- 渐进式加载：**正文不进系统提示词**，由 agent 通过 `skill` 工具按需读取（见 §4.3）。
- 正文内引用的脚本/资源用**相对 skill 根目录的路径**（如 `scripts/extract.py`），agent 用 `skill` 工具的 `path` 参数读取。

---

## 4. 加载 / 注入机制

### 4.1 发现

启动时（`serve()` 内）扫描 `~/.mini_agent/skills/`，对每个含 `SKILL.md` 且 frontmatter 合法的子目录登记为一个 skill；非法目录跳过并记日志，不影响启动。

### 4.2 元数据注入系统提示词

- 只注入 **enabled** 的 skill；把 `name` + `description` 拼成一段，**追加**到用户系统提示词之后：

```
# Available skills
Use the `skill` tool to load a skill's full instructions before acting on a matching task.

## pdf-tools
从 PDF 提取文本……（description 原文）

## code-review
……
```

- **关键**：这段是运行期合成，绝不写回 `settings.json` 的 `system_prompt`。内存里维护「基础提示词 = 用户保存的 system_prompt」+「skills 段」，二者分开保存；任何一侧变化时重新合成 `Agent.messages[0]`。
- skill 增删/启停后，对所有**存活会话**即时重合成（复用现有 `_apply_settings` 的「改 live session」思路）。
- 没有任何 enabled skill 时：不追加 skills 段，也不挂 `skill` 工具。

### 4.3 按需读正文 —— 决策：新增 `skill` 工具，不复用 `read`

**选择**：新增一个内置工具 `skill`，负责按 name 读正文 / 按 path 读附带资源。

**理由**：

1. skill 在 `~/.mini_agent/skills/`，**不在 workspace cwd 下**；现有 `read` 只做 `os.path.abspath`（不展开 `~`），模型得自己猜绝对路径，既难用又容易越界读到任意文件。
2. `skill` 工具把读取**限制在 skills 目录内**（按 name 解析、拒绝 `..`/绝对路径），安全边界清晰，天然防目录穿越。
3. 符合 Anthropic 标准：渐进式 = 元数据进 prompt + 工具按需读正文。返回时顺带列出该 skill 附带的文件清单，模型才知道有哪些脚本可用。

工具定义（契约，供后续实现）：

- `name`: `skill`
- `description`: "Load a skill's full instructions by name, or a bundled file by relative path. Returns the SKILL.md body and the list of files under the skill."
- 参数：
  - `name`（string，必填）：skill 名
  - `path`（string，可选）：相对 skill 根目录的文件路径；省略时返回 `SKILL.md` 正文
- 返回：`SKILL.md` 正文（frontmatter 剥掉）+ `files` 清单（相对路径数组）。
- 安全：`path` 必须解析后仍落在 `skills/<name>/` 内，否则 `isError`。

### 4.4 启停 —— 决策：持久化到独立状态文件，不是内存态

**选择**：持久化到 `~/.mini_agent/skills-state.json`（0600），形状：

```json
{ "disabled": ["code-review"] }
```

- 默认**新装即 enabled**（不在 `disabled` 列表里 = enabled）。
- `disable` → 名字加入列表；`enable` → 移除。
- 跨重启生效。**不碰 settings.json**（存密钥，约定不读写）。

**理由**：启停是用户明确的持久偏好，重启就丢不可接受；而 settings.json 是红线，所以单开一个状态文件，读写用原子写（写 tmp → `os.replace`），与 `_save_settings` 同款。

---

## 5. Web API 契约

### 5.1 通用约定

- 所有写操作（POST）沿用现有 CSRF：请求必须带 `X-Mini-Agent: 1`，否则 `403 {"error":"missing X-Mini-Agent header"}`。
- 错误统一信封 `{"error": "中文文案", "code": "稳定标识"}`。`code` 取值（前端可据此映射，也可直接展示中文 `error`）：
  `too_large` / `not_zip` / `missing_skill_md` / `missing_name` / `bad_frontmatter` / `zip_slip` / `duplicate` / `not_found` / `invalid_path`（读接口的非法 `path`，见 §5.6）。
- 上传走 **base64 JSON body**（前端 `FileReader.readAsDataURL` → 去掉前缀 → POST），**不用 multipart**：标准库 `cgi` 在 3.12 已废弃、3.13 移除，base64 零依赖、跨平台最稳。skill 都是 markdown + 脚本，体积小，base64 开销可接受。

### 5.2 `GET /api/skills` —— 列表

- 方法：GET（只读，无需 CSRF 头）
- 参数：无
- 返回 `200`：

```json
{
  "skills": [
    {
      "name": "pdf-tools",
      "description": "从 PDF 提取文本……",
      "enabled": true,
      "files": 4,
      "size": 12345,
      "version": "1.0.0"
    }
  ]
}
```

列表项字段：`name` / `description` / `enabled` / `files`（文件数）/ `size`（字节数）/ `version`（缺省为空串）。

### 5.3 `POST /api/skills/upload` —— 上传并安装

- 方法：POST（需 CSRF 头）
- 请求体：

```json
{ "zip": "<base64 编码的 zip 字节>", "overwrite": false }
```

- `overwrite`：`false`（默认）且同名已存在 → `409 duplicate`；`true` → 原子替换（先删旧再解压，失败回滚）。
- 返回：
  - `201 {"ok": true, "skill": { ...同列表项结构... }}`
  - `400 {"error": ..., "code": "not_zip"}`：缺 `zip`、base64 解码失败、非 zip
  - `409 {"code": "duplicate"}`：同名已存在且 `overwrite=false`
  - `413 {"code": "too_large"}`：zip / 解压总 / 单文件超限、文件数超限
  - `422 {"code": "zip_slip" | "missing_skill_md" | "missing_name" | "bad_frontmatter"}`：路径穿越、缺 `SKILL.md`、frontmatter 非法、`name` 不一致
  - `500`：磁盘 IO 失败

### 5.4 `POST /api/skills/enable` —— 启用 / 停用（合并）

- 方法：POST（需 CSRF 头）
- 请求体：`{ "name": "pdf-tools", "enabled": true }`
- 返回：`200 {"ok": true, "skills": [ ...全量列表... ]}`（前端用全量刷新）
- 错误：`404 {"code": "not_found"}` 无此 skill

### 5.5 `POST /api/skills/delete` —— 删除

- 方法：POST（需 CSRF 头）
- 请求体：`{ "name": "pdf-tools" }`
- 返回：`200 {"ok": true}`
- 错误：`404 {"code": "not_found"}` 无此 skill

### 5.6 `GET /api/skills/read` —— 预览正文 / 读附带文件（UI 预览 + 供 skill 工具复用同一解析逻辑）

- 方法：GET（只读）
- 参数：`?name=<skill 名>&path=<相对路径，可选，默认 SKILL.md>`
- 返回 `200`：

```json
{ "ok": true, "name": "pdf-tools", "path": "SKILL.md", "content": "<正文文本>" }
```

- 错误：`404 {"code": "not_found"}` 无此 skill / 文件不存在；`400 {"code": "invalid_path"}` 非法 `path`（绝对路径、`..` 穿越、盘符 `:`、`\x00` 等）。

> 说明：agent 的「按需读正文」走 `skill` 工具（§4.3），不是这个 HTTP 接口；本接口是给管理 UI 预览用，但二者共用同一套「name/path 解析 + 目录内校验」逻辑，保证行为一致。

---

## 6. zip 校验规则

解压前逐条校验，任何一条不过即整包拒绝（`422` 或 `413`），**不落半套文件**。

1. **zip-slip 路径穿越**（最高优先）：
   - 拒绝绝对路径条目、以 `/` 或 `\` 开头的条目。
   - 拒绝含 `..` 的条目（`../` 与 Windows 的 `..\` 都要挡）。
   - 拒绝含 `:`（Windows 盘符/ADS）、`\x00`、盘符形式的条目名。
   - **双保险**：每个条目计算 `target = os.path.realpath(skills_root / entry_name)`，要求 `target` 仍以 `skills_root` 为前缀（`os.path.commonpath`），否则拒绝——防单纯字符串过滤漏判。
2. **结构**：zip 内必须**恰好一个顶层目录**，目录名 = skill 名（须通过 §2 名字正则）；`SKILL.md` 必须在该目录根下。散装/多顶层目录 → `422`。
3. **大小上限**（默认值，可调）：
   - 单个 zip 压缩体积 ≤ **10 MB**（base64 后约 13.4 MB）。
   - 解压后总大小 ≤ **20 MB**，单文件 ≤ **5 MB**（逐条累加 `ZipInfo.file_size`，先验后解压）。
4. **文件数上限**：≤ **100** 个条目。
5. **非法条目**：拒绝加密 zip（`ZipInfo.flag_bits & 0x1`）、符号链接条目（`external_attr` 高位判断为 symlink）、目录内嵌 zip 递归（只解一层，内层 zip 当普通文件）。
6. **文件名编码**：`zipfile` 默认 cp437；当条目设置了 UTF-8 标志（`flag_bits & 0x800`）按 UTF-8 解码；无法安全解码 → 拒绝。
7. **解压失败处理**：任一条目写盘失败（IO/权限）→ 已写文件**回滚删除**，整个 skill 目录清理，返回 `500`，不留残目录。
8. **同名冲突**：目标 `skills/<name>/` 已存在 → `409`（不覆盖，见待定项 2）。

---

## 7. 跨平台 / 安全要点

- **路径**：全部用 `os.path` / `os.sep` 拼接；`skills_root` 用 `os.path.expanduser("~/.mini_agent/skills")`。zip 条目名一律把 `\` 归一为 `/` 后再做穿越判定（`..\` 在 Windows 上等价 `../`）。
- **行尾**：`SKILL.md` 可能 CRLF；读取时先折行（复用现有 read 工具的 `.replace("\r\n","\n").replace("\r","\n")`），frontmatter 解析与正文返回都用 `\n`。
- **编码**：`SKILL.md` 按 UTF-8（`errors="replace"`）读取；状态文件 UTF-8；zip 文件名见 §6.6。
- **权限**：解压出的文件用 `0600`/`0700` 保守位创建（Windows 上 mode 位是 no-op，仅文档说明）；状态文件 `0600`。
- **安全边界**：`skill` 工具与 `/api/skills/read` 都只允许读 `skills/<name>/` 内部，拒绝绝对路径与 `..`，不暴露 skills 目录之外的任何文件。
- **CSRF**：所有写接口沿用 `X-Mini-Agent` 头校验（与现有 `do_POST` 一致）。

---

## 8. 已定稿（Chief 拍板，实现以此为准）

1. **大小/数量上限**：zip ≤ 10 MB、解压总 ≤ 20 MB、单文件 ≤ 5 MB、文件数 ≤ 100（超出 → `too_large`）。
2. **同名冲突 & delete**：`overwrite=false` 且同名 → `409 duplicate`；`overwrite=true` 原子替换。**v1 纳入 `POST /api/skills/delete`**（装错能删掉）。
3. **skill 工具可见性**：有 enabled skill 才注入 skills 段 + 挂载 `skill` 工具；`skill` 工具**不进入** settings 的 7 工具勾选列表（系统按需自动挂载）；无 enabled skill 时二者都不出现。
4. **skill 名大小写**：强制小写，`^[a-z0-9][a-z0-9-]*$`（1–64）；目录名 = frontmatter `name` = zip 顶层目录，三者严格一致。
5. **启停**：合并为 `POST /api/skills/enable {name, enabled}`；状态持久化到独立 `~/.mini_agent/skills-state.json`（0600，`{"disabled":[...]}`），**不碰 settings.json**；默认新装 enabled。
6. **生效时机**：下一回合生效，不打断正在跑的回合——实现上更新内存合成提示词/工具列表，下一回合用新值。
7. **错误信封**：`{error: 中文文案, code: 稳定标识}`；`code` 集合 `too_large / not_zip / missing_skill_md / missing_name / bad_frontmatter / zip_slip / duplicate / not_found`。
8. **`GET /api/skills/read`** 保留（UI 预览 + 与 skill 工具共用路径校验），v1 UI 可暂不用。
