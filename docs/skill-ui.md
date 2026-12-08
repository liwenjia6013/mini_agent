# skill 能力 · Web UI 需求与接口契约（米设）

> 状态：已按 Chief 定稿契约对齐（Stage 2）。字段名/错误码以后端 `skill-spec.md` 为准，本文档描述 UI 侧行为。
> 约束：原生 HTML/CSS/JS，无框架、零构建、零依赖；不改后端逻辑；跨平台（尤其 Windows）。

---

## 1. 入口与信息架构

设置抽屉（⚙）新增「Skills」段，与 Model / Agent / Appearance 并列。段内自上而下：上传区 → skill 列表 → 状态 note。不新开路由。

## 2. 上传交互

- 上传区为 dropzone + 隐藏 `<input type="file" accept=".zip,application/zip">`；点击或拖拽触发同一上传（拖拽为增强，移动端只有点击路径）。
- base64：`FileReader.readAsDataURL` → 取 `data:` 后段 → 塞 `zip` 字段（契约：`{zip, overwrite}`）。

状态与文案：

| 状态 | 界面 | 文案 |
|---|---|---|
| idle | 可交互 | `拖入 .zip，或点击选择` |
| uploading | 禁用 + 变淡 | `上传中…` |
| success | 刷新列表 | `已安装「{name}」` |
| duplicate | 原生 confirm 覆盖确认 | `同名 skill「{name}」已存在，是否覆盖？`（确定→`overwrite:true` 重发；取消→保持原状） |
| 其它失败 | note 变红 | 见 §6 错误映射 |

## 3. 列表项

后端字段（仅这些）：`name / description / enabled / size / files / version`。**无 `status`/`error`**（上传严格校验，磁盘不会有非法 skill）。

展示：name 加粗 mono；description 灰字单行省略、hover 全文；右侧 toggle 开关；元信息 `{size} · {files} files[ · v{version}]`；hover 显示 `×` 删除。

空态：`还没有 skill。上传一个 .zip 开始。`

加载失败：note `加载 skill 列表失败：{reason}` + 重试按钮。

## 4. 启停语义

- 接口：`POST /api/skills/enable` body `{name, enabled}`，返回 `{ok, skills:[全量]}`，前端用全量刷新。
- 交互：切换立即视觉生效（开关 + 整条变暗），note `已启用「{name}」，下一回合起生效` / `已停用「{name}」，下一回合起生效`；失败回滚开关 + 报错。
- 状态持久化到 `~/.mini_agent/skills-state.json`（0600，`{"disabled":[...]}`，默认启用），**不碰 settings.json**。
- 生效时机：下一回合生效，不打断正在跑的回合（后端实现重合成系统提示词）。

## 5. 删除

hover `×` → `confirm` → `POST /api/skills/delete` body `{name}` → 刷新列表，note `已删除「{name}」`。

## 6. 接口与错误

- `GET /api/skills` → `{skills:[{name,description,enabled,size,files,version}]}`
- `POST /api/skills/upload` body `{zip: base64, overwrite: bool}` → 201 `{ok, skill}`；重名且 overwrite=false → 409
- `POST /api/skills/enable` body `{name, enabled}` → `{ok, skills:[...]}`
- `POST /api/skills/delete` body `{name}` → `{ok}`
- `GET /api/skills/read?name=&path=` → `{ok,name,path,content}`（预览，v1 UI 可不用）
- 所有 POST 带 `X-Mini-Agent: 1` 头；GET 不带。错误信封 `{error: 中文, code}`，前端优先显示 `error`，无则按 `code` 兜底：

| code | 兜底文案 |
|---|---|
| too_large | 压缩包超过大小上限 |
| not_zip | 不是有效的 zip 文件 |
| missing_skill_md | zip 内缺少 SKILL.md |
| missing_name | SKILL.md 缺少 name 字段 |
| bad_frontmatter | SKILL.md 的 frontmatter 无法解析 |
| zip_slip | 压缩包内包含非法路径，已拒绝解压 |
| duplicate | 同名 skill 已存在（触发覆盖确认，不直接显示） |
| not_found | 没有这个 skill |

## 7. 验收标准（可逐条判定）

1. 设置抽屉存在「Skills」段（上传区 + 列表 + note）。
2. 点击上传区触发文件选择器，`accept` 限定 `.zip,application/zip`。
3. 拖拽 .zip 触发上传（移动端可无此条）。
4. 上传中 dropzone 禁用 + 变淡，文案「上传中…」。
5. 成功刷新列表 + note「已安装「{name}」」。
6. 失败（各 code）显示对应文案，dropzone 恢复可重试。
7. `duplicate` → confirm「同名 skill「{name}」已存在，是否覆盖？」，确定后 `overwrite:true` 重发，取消保持原状。
8. 列表每项显示 name、description、toggle、元信息 `{size} · {files} files[ · v{version}]`。
9. 切换开关立即视觉生效，note「已启用/已停用「{name}」，下一回合起生效」，失败回滚开关。
10. 删除需 confirm，成功后刷新列表 + note「已删除「{name}」」。
11. 空态「还没有 skill。上传一个 .zip 开始。」。
12. 列表加载失败显示「加载 skill 列表失败：{reason}」+ 重试。
13. 全部 POST 带 `X-Mini-Agent: 1`，GET 不带。
14. 不引入框架/构建/依赖；只改 `mini_agent/web/` 下 HTML/CSS/JS。
15. 启停状态重启后保持（后端持久化到 skills-state.json）。

## 8. 已定稿（原待拍板项）

1. 上传 base64 JSON（`zip` + `overwrite`）。
2. v1 纳入 `POST /api/skills/delete`。
3. 启停合并为 `POST /api/skills/enable {name, enabled}`，返回全量列表。
4. 状态文件 `~/.mini_agent/skills-state.json`（0600）。
5. 列表字段 `name/description/enabled/size/files/version`，无 status/error。
6. 上限：zip ≤10MB / 解压 ≤20MB / 单文件 ≤5MB / ≤100 文件。
7. skill 名 `^[a-z0-9][a-z0-9-]*$`（1–64）小写，目录名=frontmatter name=zip 顶层目录一致。
8. `skill` 工具：有 enabled skill 才注入 + 挂载，不进 7 工具勾选。
9. 下一回合生效，不打断运行中回合。
10. 错误信封 `{error, code}`，code 集合同 §6。
