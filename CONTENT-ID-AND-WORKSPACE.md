# Whisky Content Studio · 内容创作硬约束

本文档描述内容创作流程的 5 条**硬约束**。约束在服务端（`app.py`）强制实现，不依赖调用方自觉；
所有写入路径都会被校验，越界直接拒绝。

---

## C1 · 唯一内容ID

- 格式：`WC-<YYYYMMDD>-<NNN>`，例如 `WC-20260912-001`（当日流水号，3 位起）。
- 分配：`next_content_id()` 取当日最大值 +1；DB 层有**部分唯一索引**兜底，
  冲突时自动重新取号（最多 5 次）。
- 存储：`tasks.content_id`，唯一索引 `idx_tasks_content_id`。
- 展示：任务列表与详情页顶部都有 `WC-…` 徽标。

```
CREATE UNIQUE INDEX idx_tasks_content_id ON tasks(content_id)
  WHERE content_id IS NOT NULL AND content_id <> '';
```

## C2 · 内容ID ↔ 工作区目录

- 路径：`workspaces/<content_id>/`，**目录名即内容ID**。
- 目录结构（建任务时自动创建）：

```
workspaces/WC-20260907-001/
├── .workspace.json      # 元信息：content_id / task_id / name / slug
├── source.md            # 新建任务入口录入的品饮文案原文（C9）
├── brief.json           # 生图物料（C5），供 Studio 与 DSH 侧流程共用同一份输入
├── assets/              # 物料图：上传的酒主体图、图标参考图
│   └── legacy/          # 迁移进来的历史图片（原文件保留未删除）
├── analysis/            # 内容分析创作报告（C9），与 reviews/ 一个口径
└── renders/             # 生成的图片，唯一允许的生图输出目录
```

- 入口：`ensure_workspace(content_id, task_id, name, slug)`（幂等，可重复调用）。
- 新建任务（`POST /api/tasks`）在同一个事务流程里分配 ID 并建目录。

## C3 · 生图只在工作区内执行

三条强制点：

1. **输出路径由服务端拼装**，不接受客户端指定：
   `<workspace>/renders/<content_id>-cover-<HHMMSS>.png`
   随后调用 `fix_image_ext()` 按文件魔数校正扩展名（部分 provider 恒返回 JPEG）。
2. **落盘前双重包含校验**：`inside(workspace, out)` 且 `inside(renders, out)`，任一不满足即拒绝。
3. **图片登记接口同样校验**：`POST /api/tasks/<tid>/materials` 与
   `PUT /api/tasks/<tid>/brief`（`bottle_image`）只接受工作区内的路径，否则返回 400。

`inside()` 用 `os.path.realpath` 比较，符号链接逃逸也会被拦。

## C4 · 工作区内图片一律在 Studio 展示

- `scan_workspace(db, t)`：递归扫描工作区，把未登记的图片插入 `materials(kind='image')`，
  `note` 记为工作区相对路径（如 `renders/xxx.png`）。
- **自动触发**：每次 `GET /api/tasks/<tid>` 都会先扫描，因此外部流程（DSH skill、脚本、
  手工丢文件）产出的图刷新即出现，无需重启。
- **手动触发**：`POST /api/tasks/<tid>/scan`（UI 上的「🔄 同步工作区图片」）。
- UI 上带 `●` 标记的图片即工作区内图片，缩略图下方显示相对路径。

## C5 · 生图输入 = 物料

一个任务一份物料，存在 `briefs` 表，并镜像到 `<workspace>/brief.json`。

| 字段 | 含义 | 必需 |
| --- | --- | --- |
| `bottle_image` | 酒主体图绝对路径（上传接口写入，必须在工作区内） | ✅ |
| `main_title` | 主标题 | ✅ |
| `sub_title` | 副标题 | 选填 |
| `small_text` | 小字文案 | 选填 |
| `flavor_words` | 4 个风味词（顿号分隔），模板左下 4 枚风味印章 | 模板需要 |

- 文案侧已有内容可一键带入：`文案创作` tab 的「⬇ 带入封面物料」（只补空白字段），
  或 `封面创作` tab 的「⬇ 从文案带入」。字段留空时表单显示灰色建议值，
  **直接点「保存物料」即采用建议值**。
- `brief_to_json_file()` 落 `brief.json`（图片写为工作区**相对路径**），
  DSH 侧 skill 可直接读这份输入，与 Studio 保持同一数据源。
- 物料未齐（缺主体图 / 主标题）时 UI 显示「物料未齐」，生图接口会直接报错。

---

## C6 · 出图风格 = whisky-cover-image skill 的模板

Studio **不自己写配方**，而是读 skill 的提示词模板并填充占位符：

- 模板文件：`~/.agents/skills/whisky-cover-image/references/whisky-cover-zine-abstract.md`
  （默认签名风格 **Zine × 纸感留白**；注册表见 `app.py` 的 `STYLE_TEMPLATES` / `DEFAULT_STYLE`）。
- `load_style_template()` 取文件里第一个 ``` 围栏块作为提示词骨架。
- `build_cover_prompt(t, brief, style)` 做占位符替换：

  | 模板占位符 | 来源 |
  | --- | --- |
  | `{大标题}` | `brief.main_title`（缺省用酒款名） |
  | `{副标题}` | `brief.sub_title`（空则填「本款不出副标题，该层留空」） |
  | `{作品名 · 类型 · 年份 · 酒精度 · 瓶数 · 桶型}` | `brief.small_text`，逐行写死 |
  | `{4个风味词}` | `brief.flavor_words` |

  **左上文字三层级**：主标题（最大·深墨色）› 副标题（约主标题 1/2 字号·**酒标强调色**·字重较重）›
  信息小字（最小·最淡的灰褐）。三层字号比约 1 : 0.5 : 0.32，模板明文禁止两层同字号同颜色。
  模板里给示例用的两行（THOMPSON BROS …）会被剔除。
- 比例 `96:127`（小红书真实封面比例，`COVER_ASPECT`），草稿与终图都用它。
- 模板文件读不到时回退到内置精简配方，保证链路不断。
- UI 上会标注当前风格、比例与模板文件路径。

---

## C7 · 生图模型的瞬时错误重试

业务空间端点（`ws-yh33neea7rlp4ae8...maas.aliyuncs.com`）会偶发
`403 AccessDenied.Unpurchased` 与读超时：实测同一 key、同一端点、同一参数下
13 次里 11 次成功、1 次 403、1 次超时——**是服务端抖动，不是权限或额度问题**。

因此 `_run_generate` 对可重试错误做退避重试（`GEN_MAX_ATTEMPTS=4`，间隔 `n*5s`）：
命中 `TRANSIENT_HINTS`（`AccessDenied.Unpurchased` / `Throttling` / `timed out` 等）才重试，
其它错误立即失败。重试期间封面素材区的占位符会显示「第 N 次尝试」。


---

## C11 · 便签链接入口（录音 → 转写 → 建任务）

后台「＋ 新建任务」弹窗最上面多了一个**便签 / 录音链接**输入框。填了它就**不用再粘文案**：
服务端先去把那条语音便签转成文字，再走 C9 同一套「建任务 → 收原文 → 收图」。

**链路**（`POST /api/intake/note`，JSON）：

| 字段 | 说明 |
| --- | --- |
| `note_url` | 便签分享链接（必填，`http(s)://`） |
| `name` | 酒款名，选填；留空则用匹配到的酒款名，再退到便签标题 |
| `copy_text` | 选填，会**追加**在转写稿后面（补充说明用） |
| `auto_analyze` | `1` 时才接着跑内容分析创作；**默认 `0`（转写完成即停，等人工确认酒款后再手动点「内容分析创作」）** |

1. **转写**：后台起一个 job 调 `whisky-note-voice-intake` skill 的 `run_intake.py --no-studio`：
   无头 Chrome 渲染分享页 → 取录音与酒标图 → 百炼 `qwen3-asr-flash` 两遍交叉识别
   （不一致的段落自动复核，错听术语自动修复）→ 匹配本地 `whiskies` 库。
   进度按阶段回传（`GET /api/intake/note/<job_id>` 的 `stage`），前端边跑边显示。
2. **建任务**：转写完成后用 `alloc_task()` 建任务（与 C9 同一函数，同样分配内容ID + 建工作区），
   原文写 `materials(note='原始品饮文案')` 与 `source.md`（来源里记下便签链接），
   酒标图进 `assets/` 并设为主体图，**原始录音归档到 `<workspace>/audio/`**。
3. **自动填元信息（有门槛）**：只有当匹配分数 ≥ `INTAKE_NAME_MIN_SCORE`（10）时，
   才把候选酒款的 `name` / `distillery` / `wb_id` 写进任务；否则只填便签标题，其余留空等人确认。
4. **自动分析（有门槛）**：`auto_analyze=1` 且匹配可信 → 直接接着跑内容分析创作；
   匹配不可信 → **跳过分析**并回一句 `analyze_skipped`，避免按错的酒款生成六段候选。

失败也留痕：job 的 `status=error` 带最后几行日志；转写工作目录留在
`workspaces/_intake/<job_id>/`（含 `transcript.md`、`dom.html`、`match.json`）便于排查。

**实测**：一条 148s 的便签录音，从点「创建任务」到任务可编辑约 2 分钟
（渲染+下载 ~20s，两遍 ASR ~90s，其余为建任务收图）。

### C11.1 · 批量便签：先只建任务、绑好酒款再开转（2026-11-04）

一次贴多条链接时，**不再边建边转**：先建任务壳并**把酒标图取回来**，人工看图标逐条绑酒款，
再按自己的节奏开转。理由很实在——只给链接谁也认不出是哪支酒，自动匹配又容易把几条不同录音
都认成同一支酒，转写白跑，列表里还看着像重复数据。

| 步骤 | 入口 / 接口 | 结果 |
| --- | --- | --- |
| ① 建壳 | 「＋ 新建任务」弹窗贴多条链接 → `POST /api/intake/note/prepare`（`urls: [...]`） | 每条链接一个任务，名字 `（待转写）WC-…`，链接写进 `materials(note='转写来源')`；**同一条链接已经有任务就跳过**（返回 `existing: true`），不会再刷出第二条一模一样的 |
| ② 取料（只取图，不转写） | ①自动为每条链接起一个 `POST /api/intake/prefetch`（`--note-only`），也可在卡片上点「🖼 取图」补取 | 渲染分享页 → 下载录音与酒标图 → **第一张图当主体图挂进任务**；列表卡片直接显示 84px 酒标缩略图 + 便签短码 + 录音时长。渲染最多 2 条并发，单条约 20–40s |
| ③ 绑酒款 | 任务列表卡片「🎯 绑定酒款」→ 搜商品库 → `POST /api/tasks/<tid>/product` | 参数以商品库为准；绑完任务名变成酒款名，但 `intake_state` 仍是 `pending`（**判定看有没有 `原始品饮文案`，不看名字**） |
| ④ 开转 | 卡片「▶ 开始转写」/ 详情页顶部「▶ 开始转写」→ `POST /api/tasks/<tid>/resume-intake`（可带 `product_id`） | 复用这条任务跑转写（不再新建），并且**复用②取好的料**（`--reuse-note`，跳过渲染下载、不会重复堆图）；列表页「▶ 开始转写（待转写 N 条）」批量开，最多 3 条并发 |

转写脚本这两个开关在 `whisky-note-voice-intake` 里：`--note-only`（只取料）、`--reuse-note DIR`（复用已取的料）。

- `GET /api/tasks` 新增 `note_url` / `intake_state`（`pending · running · interrupted · failed · done`）/ `name_dup`
  / `bottle_thumb` / `prefetch`；列表卡片因此会显示酒标缩略图、「🎙 便签 `<短码>`」、录音时长和「同名 N 条」——
  几条录音都匹配成同一支酒时，也一眼能区分，不当成重复数据。
- 取料进度：`GET /api/intake/prefetch/<job_id>`；补取：`POST /api/intake/prefetch`（`{task_id}`）。取料失败不影响任务，
  卡片上留一个「🖼 取图」按钮可重试。
- 弹窗勾选框「先只建任务、不开始转写」：**多条链接默认勾上**；单条链接不勾时仍是老行为（边建边转，跑完自动跳进那条任务）。
- 解绑商品时，如果这条还没转写，名字退回 `（待转写）WC-…`，避免空壳任务冒充已认定的酒款。


### C11.2 · 任务列表的点击与悬停（2026-11-04）

- **悬停**：卡片整块浮起（浅底 + 描边 + 阴影），酒款名后面出现「打开详情 →」提示；离开即复原。
- **点击**进详情：点卡片任意空白处 → `#/task/<tid>`。
- **列表行只留四样**（2026-11-06）：酒标图、酒款名 + 状态 chip（待转写 / 转写中 / 同名 N 条 / 已发布）、成品标题、右侧操作按钮。
  原来那行小字（`WC-…` 内容ID / `🎙 便签` 短码 / 酒厂·WB / 工作区 N 张图 / `🔗 商品 #id`）**全部从列表移除**，要看去详情页。
- **防冲突**：事件里用 `closest("button, a, input, select, textarea, label, img, .task-actions")` 先拦一遍——
  删除 / 标记已发布 / 绑定酒款 / 开始转写 / 酒标图（灯箱）/ 「打开这条任务 →」链接都不会被卡片跳页顶掉；
  另外正在拖选文字（`window.getSelection()` 非空）时也不跳，方便复制。

### C11.3 · 「🧠 内容分析创作」的三个入口（2026-11-04）

同一件事（拿原文 → 六段候选 + 封面物料），三处都能起，共用前端 `startContentAnalyze()`，
所以「先做风味调研」的默认值、已有候选要先确认、跑完原地刷新，行为完全一致：

| 入口 | 位置 | 说明 |
| --- | --- | --- |
| 详情页 | 「📝 文案创作」底部 | 原有入口；已有候选时按钮写「（重做）」 |
| **任务列表卡片** | 卡片右侧按钮区（`data-analyze`） | 不用进详情就能跑；`/api/tasks` 的 `has_candidates` 决定是新建还是「（重做）」；跑的时候按钮显示「分析中 Ns」 |
| **语音转写 tab 末尾** | 「待确认项」答复区 →「🧠 保存答复并内容分析创作」 | 先 `PUT /api/tasks/<tid>/answers` 存答复（出稿以此为准），紧接着跑分析——答完问题顺手出稿，不用再切 tab |

跑完用 `bgSettle()` 原地刷新；列表那边只有在还停在列表页（`onListRoute()`）时才 `renderHome()`，
不会把你正在看的详情页顶掉。

### C11.4 · 详情页默认聚焦哪个 tab（按阶段锁定，2026-11-04）

进详情页不再一律停在「文案创作」，而是按这条任务走到哪一步来定（`landTabFor()`，与 tabbar 同口径）：

| 任务状态 | 默认聚焦 |
| --- | --- |
| 已经有成品（`task_saved` 有定稿正文 + 封面） | **📦 成品** |
| 已经有六段候选（`section=*` 材料） | **📝 文案创作** |
| 只有转写、还没出候选（有 `转写来源`） | **🎙 语音转写** |
| 什么都没有（比如刚建的壳） | 文案创作 |

两条补充规则：

1. **同一阶段里手动切 tab 不会被顶回去**：后台轮询 / 生图完成 / 定时刷新那种原地重渲染，只在
   「阶段变了」时才改焦点，否则保留你自己点的 tab（`viewState().stage` 记录上次阶段）。
2. **阶段推进会自己跳过去**：比如在语音转写里点「🧠 保存答复并内容分析创作」，候选一落地就自动切到
   「📝 文案创作」；保存成品后自动切到「📦 成品」。离开再回来（路由序号变了）同样按当时阶段重新聚焦。

### C11.5 · 参数行不再写容量与 OB / IB（2026-11-04）

用户口径：**一行式参数里不要再出现 `700ml` 与 `OB` 这两种「标签」**。分两个层次落实：

| 层次 | 做法 |
| --- | --- |
| 提示词 | `house_style` 的 params 字段顺序从 `…｜N 瓶｜NN.N%vol｜NNNml｜标记｜WB 123456` 改成 `…｜N 瓶｜NN.N%vol｜WB 123456`；输出模板示例、「正文整合」自检项、调研用法说明里的容量字样一并去掉。**提示词里现在一个字都不提这两项**（不是写「不要写」，而是根本不出现） |
| 代码兜底 | `_hs_rebuild_params()` 重建参数行时不再追加容量段，并把 `OB` / `IB` 从标记里剔掉（`NCF` / `无焦糖色` / `Cask Strength` / `Natural Colour` 照旧保留）——模型偶发写出来也会被抹掉 |

同步更新：`HOUSE-STYLE-RULES.md` 4.2 的示例行与字段表（容量 / 标记两行删除，写了变更说明）、
格式硬规则第 3 条、标点归一里的 `700 ml → 700ml`。

### C11.6 · 原文取哪份：录音转写稿 vs 便签正文（按完整度比，2026-11-04）

分享页的音频不可靠——实测 `WC-20261104-007`（`Q2Q5WVD1cTuH_1`）页面里只有 **1 段 4 秒音频**
（`<audio>` 只有 1 个、时长刻度 `00:04`），ASR 只出 16 字，而**同一条便签的正文有 198 字**完整口述。
所以落地前加了一步「比完整度」：

| 规则 | 结果 |
| --- | --- |
| 正文分数 ≥ 录音分数 × 1.15（正文明显更完整） | **用便签正文**；较短的录音稿存成材料「语音稿（较短，未采用）」备查 |
| 录音分数 ≥ 正文分数 × 1.15 | **用录音稿**；正文存成「便签正文」材料（可「➕ 并进原文」，逐句去重） |
| 两者相当（差距 < 15%） | **按规则优先录音**（我们自己的两遍交叉识别字面更准） |
| 没有正文 / 没有录音 | 有哪个用哪个 |

**完整度打分**（`_text_completeness()`）：`有效字数 + 6 × 参数信号数 + 2 × min(句数,30)`；
参数信号 = `52.6%vol / 2003 年 / 210 瓶 / #13 桶 / 700ml` 这类可核对的事实——一句参数顶十几句「嗯、然后」。

判定结果落工作区 `source-pick.json`（`{pick, note, asr_chars, body_chars}`），
`/api/tasks/<tid>` 带 `source_pick`，「🎙 语音转写」tab 顶部显示：
`📄 原文取自便签正文` 或 `🎙 原文取自录音稿`，后面跟一行分数对比——**取哪份、为什么，看得见**。

**多段录音**：便签里有多段录音时，`_load_transcripts()` 会把各段转写合并后再参与比较；
全库 17 条多录音便签实测两段都下载成功、`<audio>` 数与解析段数完全一致（无丢段）。

### C11.7 · 封面：只留「实拍场景」+ 锁定来源 + 成品里换封面（2026-11-05）

**tab 收口**：详情页 4 个 tab ——「🎙 语音转写 / 📝 文案创作 / 🎬 封面创作（实拍场景）/ 📦 成品」。
原来的「🎨 封面创作」整块下线，能力都在实拍场景 tab：封面文字（主标题/副标题/小字参数/风味词）、
出底图 / 文字层 / 微调拼接、「📌 设为正式封面」。

**酒主体图默认用商品库主图**（2026-11-05）：任务的 `brief.bottle_image` 为空、且任务已关联商品库商品时，
**打开实拍场景面板 / 点生成时自动把商品库主图复制进工作区当参考图**（`_ensure_default_bottle()`，只补空、不覆盖；
任务没关联商品或商品没主图时照旧提示上传）。补完顺手把来源锁上（没锁过才锁）。

**锁定来源图**：实拍场景 tab 顶部一条「📌 已锁定来源 `<文件名>` · 📋 复制文件名 · 解锁」；
点「📌 锁定商品库主图」或点物料图里任意一张就锁上。落工作区 `scene-source.json`（不动 `briefs` 表结构），
`/api/tasks/<tid>` 与 `/scene/options` 都带 `locked_source`。**展示和复制都只给文件名**（完整路径放在 title/`data-lock-path` 里）。

**成品 tab 里的封面候选**：封面预览下方多一块「🎬 封面候选」——实拍场景的成品记录（`-scenecover-` 的图，最新在前，最多 12 张）
排成缩略图，**点一张就换成它**（`POST /api/tasks/<tid>/scene/use/<mid>`），当前那张标「当前封面」。
不用再回实拍场景 tab 去选；换完标题/正文内容不变，只换封面。

### C11.8 · 生图「参考图上传失败」的真因（2026-11-05）

症状：实拍场景点「生成」→ 提示 **「参考图上传失败，已停止，未提交生图」**（job 状态 `error`，
提示词已经正常写出来了，失败发生在**把酒瓶图上传到 ImgAPI 换 URL** 这一步 —— 所以一次积分都没花）。

真因：ImgAPI 的 presign 响应里多了一个字段 `x-oss-forbid-overwrite: "true"`，它的 policy 条件里也有
`["eq","$x-oss-forbid-overwrite","true"]`，但 `imgapi-client.mjs` 上传时只提交了
`key / policy / OSSAccessKeyId / Signature / Content-Type`，**漏掉了这个 x-oss-\* 字段** →
阿里云 OSS 直接 403：

```
AccessDenied: Invalid according to Policy: Policy Condition failed: ["eq", "$x-oss-forbid-overwrite", "true"]
```

修法：`~/.agents/skills/imgapi-image/scripts/imgapi-client.mjs` 的 `uploadReference()` 现在会把 presign
响应里**所有 `x-oss-*` 字段**原样带进 POST 表单（备份 `imgapi-client.mjs.bak-oss-forbid`）；
解包副本 `deepseek harness workspace/imgapi/extracted/...` 同步改了。
实测：同一张 `bottle-231128.jpg` 修前 OSS 403、修后 204 + 拿到 URL（2.02MB / image/jpeg，没有大小或格式问题）。

排查手法（留档）：拿任务工作区里的酒瓶图直接跑
`new ImgApiClient().uploadReference(path)`，打印 `error.status` 和 OSS 返回的 XML，就能看到真实的 policy 冲突。

### C16 · 成品真实性校验（2026-11-06）

成品 tab 新增「🔍 校验文章真实性」：把文案里**需要数据支撑的说法**抽出来逐条核对，
对不上的、没有依据的进「疑问点」；成品标题旁挂状态标签。

| 状态 | 什么时候出现 |
| --- | --- |
| ⚪ **未校验** | 没校验过，或**校验后正文/标题又改过**（签名不符，面板会提示「文案改过了，这份校验已失效」） |
| ✅ **已校验** | 校验通过、没有疑问点（面板里「已核对 N 项数据」，可展开看每条的依据） |
| ⚠️ **待确认（N 个疑问点）** | 校验跑完但有疑问点；面板里逐条列出「文中怎么说 / 为什么存疑 / 去哪核」 |

两道检查：

1. **本地硬校验**（`_local_claim_checks()`，不调模型、必然执行）：从正文里抽 酒龄 / 酒精度 / 瓶数 / 年份 / 桶型，
   跟**权威来源**比 —— 商品库参数（有值时）优先，其次是**酒款名**（`Craigellachie 20yo/2026 …` 里的 `20yo` / `2026`）。
   对不上 → 直接记成疑问点（这正是「20 年写成 22 年」那类错的一票否决）；本地压根没有这项数据但正文写了 → 也记疑问点，
   并写明「去哪核」。
2. **模型核查**（复用 `dsh --profile headless`）：把商品库参数 + 风味调研资料一起喂进去，让它逐条判
   `ok / conflict / unknown`，`conflict` 与 `unknown` 全部进疑问点（带 evidence 与核实路径）。同一处说法不与本地结论重复记。

产物：`<workspace>/final-check.json`（`verdict` / `checks` / `doubts` / `truth` / `signature`），
`/api/tasks/<tid>` 返回 `final_check`（含 `stale` 判定）；接口 `POST /api/tasks/<tid>/verify-final` + `GET /api/verify-final/<job_id>`。
校验走 SERIAL 串行槽位（和转写/分析/审稿共用），跑一次约 1–3 分钟。

实测（`WC-20261104-009` Craigellachie，正文把 20 年写成 22 年）：通过 9 项，疑问点 7 条，其中第 1 条就是
「酒龄：文中写『22 年』· 权威值『20』」，还顺带点出「封面图上印的也是 22 年」「产区斯佩塞无出处」「价格不到 1000 与采购价口径不符」等。

### C17 · 录音来源之二：飞书妙记（2026-11-07）

「＋ 新建任务」弹窗最上面多了**录音来源**二选一：`🔗 便签 / 录音链接`（原样）｜`🎙 飞书录音（妙记）`。
选飞书就给一个下拉，列出**我自己账号下最近的 20 条妙记录音**（标题 · 开始时间 · 时长），选中一条 → 建任务。

| 环节 | 做法 |
| --- | --- |
| 列录音 | `GET /api/feishu/minutes?limit=20[&q=关键词]` → 内部跑本机 `lark-cli minutes +search --as user --owner-ids me`（**用已登录的用户身份**，不需要另配 Key）。**进页面时拉一次**（`window.load` → `ensureFeishuMinutes()`，失败静默）：之后开弹窗、切来源、反复开关都直接用这份缓存，不再打接口；点「🔄 刷新」强制重读，或直接**刷新页面**重新拉（面板会写「进页面时拉的这份，hh:mm」） |
| 取转写 | `lark-cli minutes +detail --minute-tokens <token> --as user --transcript --output-dir <staging>` → `transcript.txt` |
| 清正文 | `_feishu_transcript_text()`：剥掉首行时间/时长、`Keywords:`、`Speaker 1 00:00:00.360` 这类行，只留说的话 |
| 建任务 | `POST /api/intake/feishu`（`{minute_token, title}`）→ 建任务 + 写 `原始品饮文案` + `转写来源` 记成 `https://www.feishu.cn/minutes/<token>` + 归档妙记音频到 `<workspace>/audio/` + `source.md` 记来源 |
| 下游 | **不跑本地 ASR**（妙记自带转写），直接 `start_tidy()` 走校对 + 初步整理 + 待确认 —— 和便签入口同一套 |

进度：`GET /api/intake/feishu/<job_id>`（`stage` 变化：取妙记转写 → 归档音频 → 校对整理）。

实测（`新录音 2`，5 秒）：任务建出 `WC-20261107-001`，原文 25 字（妙记转写），
音频 `7705432867250670574_record_audio.m4a` 落到 `workspace/audio/`，校对改动 / 待确认 / 初步整理三份材料自动生成（测试任务已删）。

限制：只列**当前 lark-cli 登录账号**（陈俊霖）能看到的妙记；要别人的录音得换账号或加 `--participant-ids`。

### C18 · 后台任务报 MISSING_CREDENTIAL 怎么修（2026-11-10）

症状：内容分析 / 校对 / 初步整理 / 审稿 / 成品校验这些**后台任务全挂**，报

```
dsh: MISSING_CREDENTIAL: llm-deepseek: no API key for provider route "deepseek-official";
store DEEPSEEK_API_KEY through the credentials service (the web Models page writes it),
or export DEEPSEEK_API_KEY in the launching environment
```

真因：这些任务都是 `dsh --profile headless` 跑出来的（见 C13 串行槽位），而 **headless profile 的出厂
bundle 把 credentials 服务禁掉了**：

```text
dsh --profile headless --dump-config | grep -A3 "id: credentials"
- id: credentials
  name: '@deepseek-ai/dsh-credentials-local'
  disabled: true          ← web profile 这里是启用的
```

服务的插件（`dsh-llm-deepseek-api-key`）只要发现 `ctx.get("credentials")` 不存在，就只从
**进程环境变量 / .env** 里找 `DEEPSEEK_API_KEY`，完全不去读 `~/.dsh/.credentials.yaml`。
Web GUI 用的是 web profile（服务在），所以网页里对话正常，后台任务却全废 —— 这就是「网页能用、后台挂」的原因。

修法：在 headless 的用户补丁层把它打开（和 web 一致），一次性解决：

```yaml
# ~/.dsh/profiles/headless/cordis.patch.yml
- id: credentials
  disabled: false
```

验证：`dsh --profile headless "只回复 OK"` → `OK`（修前是 MISSING_CREDENTIAL）；
再跑一条真实后台任务（`POST /api/tasks/<tid>/section/title/regen`）→ `status: done`、出 3 条候选取代旧标题。

排查手法（留档）：
1. `ps eww -p <dsh web pid>` 看 web 进程是否靠环境变量拿 key（本次没有，说明它走的是 credentials 服务）；
2. `dsh --profile headless --dump-config | grep -A3 "id: credentials"` 看服务是否被禁用；
3. `DEEPSEEK_API_KEY=<store 里的值> dsh --profile headless "只回复 OK"` 若成功，说明 key 本身有效、只是没被读到；
4. `--patch` 临时覆盖 `- id: credentials / disabled: false` 验证，再落到 profile 补丁层。

## C12 · 风味调研（默认开）

内容分析创作**默认先跑一遍外部调研**再把材料喂给模型。入口是两处的勾选框（**默认勾上**，不想跑就取消勾选）：
任务详情页「文案创作」tab 的 `先做风味调研`、以及「＋ 新建任务」弹窗里的同名勾选项。
接口是 `POST /api/tasks/<tid>/analyze` 与 `/api/intake`、`/api/intake/note` 的 `research`（不传时默认 1，传 0 关掉）。

调研由 `~/.agents/skills/whisky-tasting-note/scripts/flavor_research.py` 执行，两块来源：

| 来源 | 做法 | 注意 |
| --- | --- | --- |
| Whiskybase | 三级取数：① 本地抓取产物（`wb-capture/shots/`、`whiskybase-screenshots/`、`pending-products/` 的 `WB<id>.html`）；② **没有产物就自动抓**——调 `wb-capture/capture_cdp.mjs` 通过 CDP 接管**用户真实 Chrome** 抓一次并缓存；③ 都不行才如实报告「本次没有 WB 事实与评论」。解析评分/票数/评论数/装瓶年/瓶数/容量/条码/价格 + 前几条评论 | 前提：Chrome 开着 `--remote-debugging-port=9222`（Cloudflare 只在真实 Chrome 里会过；headless 与 r.jina.ai 都不行）。抓取约 20–40s，抓完落盘复用 |
| 小红书 | `opencli --profile research`（调研小号）：whoami 身份哨兵 → 按「酒厂（含中文别名）+ 款号」搜 4–5 组 → 去重 → **只取款号/桶号对得上的，最多 5 条**读正文 | 哨兵拿到的不是小号就中止；命令间隔 2–3 秒；同系列但款号不符的进「已排除」清单 |

产出：`<workspace>/research/<时间>-flavor-research.{md,json}`，同时写一条
`materials(note='支撑资料 · 风味调研', sort=90)`（重跑覆盖，不堆重复）。
调研稿以 `{research}` 注入 `_ANALYZE_PROMPT`，并在提示里写明「参数行以调研事实为准（装瓶年/瓶数不要自己推算）、
summary 可用 WB 分对照、正文不得出现来源标注」。

任务 job 会多出 `stage`（前端显示「正在做风味调研…」→「正在写六段候选…」）与
`research` / `research_note` 两个字段，调研失败**不阻断**分析（正文照写，只是没有外部对照）。

**实测**（WC-20260918-005，走 C11 note 链接入口、弹窗里同时勾了「自动内容分析创作」+「先做风味调研」）：
转写 85s → 调研 20s → 六段候选 90s，总约 3 分钟；产出 15 条候选 + `支撑资料 · 风味调研`，
params 行自动写成「装瓶 2018｜Oloroso Sherry Butt ×2｜1620 瓶｜500ml｜WB 116842」，4 条 summary 全部以「Whiskybase 88.06 分 / 216 人评分」开头。
> 注意：note 入口的调研挂在「自动内容分析创作」之下——**没勾自动分析就不会调研**；
> 另外匹配分不到 10 时会跳过分析（连带跳过调研），等确认酒款后在详情页勾选重跑。

**实测**（WC-20260918-003，Bn7）：调研 ~30s + 分析 ~55s；WB 抓到 88.06/216 人评分、
装瓶 2018、1620 瓶、500ml；summary 候选开始引用 88.06 分，params 从错的「装瓶 2017」变成 2018。
小红书那边**没有 Bn7 的笔记**（只有 Bn9 / Lg7 与 ElD 核心款调和，均按款号排除）。

## C13 · 重活串行（转写 / 调研 / 分析 / 审稿一个槽位）

**同一时刻只有一个重活在跑，其余按提交顺序排队。** 这些活都在抢同一个外部资源，
并发的代价实测很直接：5 条便签同开时，渲染分享页从 ~20s 拖到 ~80s，
还出现过 ASR 连续 3 次 `EOF occurred in violation of protocol` 直接判失败。

| 走这个槽位的活 | 抢的是什么资源 |
| --- | --- |
| 便签转写（C11） | 同一个 ASR 端点；一条 148s 录音就是 4 段 × 2 遍 = 8 次调用 |
| 风味调研（C12） | **同一个调研小号的浏览器会话**（skill 要求命令间隔 2–3 秒，并发必被验证码拦） |
| 内容分析创作（C9） | 各起一个 `dsh --profile headless` 智能体进程 |
| 文案检测 / 审稿 | 同上（也是 headless 智能体） |

实现：`app.py` 里的 `SerialGate`（`SERIAL`，单槽 + FIFO + 持有者校验）。
- `acquire(job_id, on_wait)`：拿到槽位才返回；排队期间每 2 秒回调 `on_wait(前面还有几条)`，
  job 上写 `status='queued'` + `queue_ahead=N`，于是**任务卡片的徽标会显示「排队中 · 前面还有 N 条」**；
- `release(job_id)`：**非持有者调用会被忽略**（防止误放别人的槽）；成功失败都会释放；
- 排队时间**不计入**转写超时（超时从拿到槽位才开始算）；
- 任务仍然**一贴链接就先建出来**（C11），所以排队中的任务在列表里看得见，不是黑盒等待。

> **生图不走这个槽位**：它打的是 qwen 图像端点（另一套资源），且自身已有并发上界
> `GEN_CONCURRENCY=4` 与瞬时错误退避重试（C7）。所以转写排队时，封面照常生成。

自查接口：`GET /api/serial` → `{busy, owner, queue[]}`，看谁在跑、后面排了几个。

默认策略（2026-09-19 起）：**便签转写完成后不自动出稿**。转写只负责把语音变成原文 + 配好图/录音/来源链接，
出稿由人在详情页点「🧠 内容分析创作」触发（那里默认带风味调研）——这样生成后的文案一定经过人工审核。
`auto_analyze=1` 仍然可用（弹窗里手动勾选），但不再是默认。

**实测**：4 个 job 同时提交 → 运行区间严格不交叠（`j0 run→end` 之后才有 `j1 run`），
排队位置回报 0/1/2；非持有者 release 不生效。

## C14 · 语音转写 tab（便签来源任务专有）

便签转写出来的任务，详情页第一个 tab 是 **🎙 语音转写**（只有带「转写来源」材料、也就是从便签链接来的任务才有这个 tab）。
它是**出稿前的人工审核关口**：

| 区块 | 内容 | 交互 |
| --- | --- | --- |
| 完整录音转写 | 两遍 ASR + 术语修复后的全文 | 可直接编辑 → `PUT /api/tasks/<tid>/transcript` 保存。**首次修订会把原始 ASR 存成「语音转写 · 原始识别」留档**，可一键「↩ 恢复原始识别」 |
| 初步评鉴笔记整理 | 转写落地后**自动**跑一次整理（结构化：参数/闻香/口感/尾韵/亮点短板/待确认 + 一节省「**我的创作方向**」） | 可编辑 → `PUT /api/materials/<mid>` 保存；「🔄 重新整理」→ `POST /api/tasks/<tid>/tidy`（走串行槽位，存成材料 `语音转写 · 初步整理`，报告落 `<workspace>/transcript/*-tidy.md`） |

**它怎么进出稿流程**：`内容分析创作` 的输入 = ① 审核后的「原始品饮文案」（就是你在这个 tab 里改过并保存的）
＋ ② 「语音转写 · 初步整理」全文（prompt 里以 `{tidy}` 注入，并明确写「若里面『我的创作方向』写了角度/调性/要强调或要避免的东西必须遵守」）
＋ ③ 风味调研材料。所以**口述里说的创作方向（比如「这次想强调雪莉的甜、别提价格」）会真的约束出稿**。

**实测**（WC-20260919-002）：整理稿 1729 字含「创作方向」；把转写改成 478 字后，原文更新、原始识别 450 字留档；
随后出稿的 15 条候选里**「价格/性价比」出现 0 次**，标题与风味段集中写「雪莉的甜」，并在 story/distillery 段主动写「原话没留桶号瓶数，我不替它补」——整理稿的「待确认」信息确实进了出稿。

## C15 · 关联商品库商品（参数真源）

「🎙 语音转写」tab 顶部有 **关联商品库商品**：搜 `whisky-share-manager` 的商品库
（`~/Documents/whisky-share-manager/data/whisky-share.sqlite`，**只读连接**，读不到也不影响主流程），
点「关联」把这条任务接到某个商品上。

- 关联后：`tasks.product_id` 记下商品 id，并用商品库的 `name / distillery / whiskybase_id` 覆盖任务信息；
  商品参数另存一份快照材料 `商品库参数`（酒款名/酒厂/装瓶商/年份/度数/桶型/WB 号/商品编码/容量）。
- **出稿时作为权威参数**：`内容分析创作` 的 prompt 里以 `{product}` 注入，并写明
  「参数行、酒厂、装瓶商、桶型、酒精度、年份一律以它为准，不要自己推算」。
- 任务列表**不再显示** `🔗 商品 #id`（2026-11-06 起列表只留：酒标图 + 酒款名 + 状态 chip + 成品标题 + 操作按钮）；商品关联情况到详情页或商品库看。
- 接口：`GET /api/products?q=` 搜索；`POST /api/tasks/<tid>/product {product_id}` 关联；
  `DELETE /api/tasks/<tid>/product` 解除（只断链，不清任务上已有的酒厂/WB）。
- 老库自动迁移：启动时 `ensure_task_columns()` 给 `tasks` 补 `product_id` 列（幂等）。

**实测**：任务 WC-20260919-002（便签「哈本2023」）关联商品 **#181 Bunnahabhain Feis Ile 2023** 后，
任务的 `distillery=Bunnahabhain / wb_id=230952` 被商品库参数覆盖，`商品库参数` 快照材料生成，
出稿 prompt 拿到「装瓶商 Distillery Bottling / 桶型 Canasta Sherry / 51.2% / 容量 700ml」这些口述里根本没有的参数
（口述只说了「Canasta Sherry、51.2 度」）。

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/tasks` | 任务列表（含 content_id、工作区图片数、物料状态） |
| POST | `/api/tasks` | 新建任务 → 自动分配内容ID + 建工作区 |
| POST | `/api/intake/note` | **便签链接入口（C11）**：贴分享链接 → 自动取录音转写 → 建任务；返回 `job_id` |
| GET | `/api/intake/note/<job_id>` | 转写任务状态（`stage` 阶段提示 / `matched` 匹配结果 / `task_id`） |
| POST | `/api/intake/note/prepare` | **批量便签第 1 步（C11.1）**：只建任务壳 + 自动起取料 job，不转写；同链接已有任务则跳过 |
| POST | `/api/intake/prefetch` | **取料（只取图不转写）**：`{task_id}` → 渲染分享页、下载录音与酒标图挂进任务；返回 `job_id` |
| GET | `/api/intake/prefetch/<job_id>` | 取料任务状态（`stage` / `images` / `duration_sec` / `title`） |
| POST | `/api/intake` | **新建任务入口（C9）**：multipart 一次完成「建任务 → 存原文 → 收图 → 启动内容分析创作」 |
| POST | `/api/tasks/<tid>/analyze` | 内容分析创作（六段候选 + 封面物料）→ 后台任务；`force=1` 才覆盖已有候选 |
| GET | `/api/analyze/<job_id>` | 分析任务状态（`done` 时带 `candidates` / `sections` / `brief_filled` / `rel_path`） |
| GET | `/api/tasks/<tid>` | 任务详情（**自动扫描工作区**，返回物料与提示词预览） |
| GET/PUT | `/api/tasks/<tid>/brief` | 读取 / 保存物料（写入 `brief.json`） |
| POST | `/api/tasks/<tid>/upload` | 上传物料图（`file` + `slot=bottle\|icon\|…`）→ 落 `assets/` |
| POST | `/api/tasks/<tid>/scan` | 手动同步工作区图片 |
| POST | `/api/tasks/<tid>/reveal` | 在 Finder 打开工作区 |
| POST | `/api/tasks/<tid>/finalize/save` | 保存/更新定稿（**先归档旧定稿到「历史」**，再写新的） |
| POST | `/api/tasks/<tid>/review` | 文案检测（调 `yuwen-publish-precheck` skill）→ 后台任务 |
| GET | `/api/review/<job_id>` | 检测任务状态（`done` 时带 `report` / `rel_path`） |
| POST | `/api/normalize` | **统一风格卡（C10）· 纯格式归一**：给定 `title`/`body` 或 `sections`，返回归一结果 + 体检项；不落库、秒回 |
| POST | `/api/tasks/<tid>/normalize` | 把该任务定稿归一；`{"dry":true}` 只预览；否则存成新定稿（旧版进「历史」） |
| GET | `/api/tasks/<tid>/style-check` | **风格体检**：定稿问题清单 + 各段候选小标签（看同段文体是否一致） |
| POST | `/api/tasks/<tid>/generate` | 生图（`mode=draft\|final`，`count=1..8`）→ 后台任务 |
| GET | `/api/generate/<job_id>` | 生图任务状态（`done` 时带 `rel_path` / `images[]` / `image_url`） |

**生图模型固定为 qwen**（`qwen-image-3.0-pro`，见 `app.py` 的 `GEN_PROVIDER`），不做 provider 回退。
qwen 调用失败时任务直接报错并把原始报错回传到界面，不会自动换模型出图。

**一次抽多张**：`count` 默认 1、上限 8（`GEN_MAX_COUNT`）。**并行分发**——
一张一个 worker，同时最多 `GEN_CONCURRENCY`（4）个；`ThreadPoolExecutor` 汇总，
出好一张就把 `done_count` +1（`GEN_LOCK` 保护计数），UI 上的占位符实时显示进度条。
文件名 `<content_id>-cover-<HHMMSS>-<n>.png`（单张时无 `-n` 后缀）；
传了 `seed` 时逐张 `seed+n` 递增，避免多张出一样的图。

部分失败：**已成功的那几张照常登记**，任务 `status=done` 且 `partial=true`，
`message` 写「成功 k 张，失败 m 张（第 … 张）」，界面上以黄色提示而不是报错。

> 实测（draft 512×678，4 张）：串行 63s → 并行 47s，约 **1.34×**。
> 提速不是线性的——qwen 端点对并发请求有限制，并发时单张耗时会变长；并发上限设 4 也是为此。

---

## C9 · 新建任务入口（品饮文案 + 图片 → 自动内容分析创作）

后台「任务列表」右上角（以及顶栏）的 **＋ 新建任务**：上传酒款的**品饮文案 + 图片**，
一次提交就自动建好任务并跑完内容分析创作，不用再手工录候选、填物料。

**一条链路**（`POST /api/intake`，multipart）：

| 字段 | 说明 |
| --- | --- |
| `name` | 酒款名，选填；留空则由模型从文案里识别并回填 `tasks.name` |
| `copy_text` | 品饮文案原文（必填，除非只收图） |
| `files[]` | 酒款图片，可多张；`bottle_index` 指定的那张按 `slot=bottle` 落盘并设为生图主体图（C5），其余按 `slot=asset` |
| `auto_analyze` | `1`（默认）= 提交后立刻跑内容分析创作；`0` = 只建任务收料 |

1. **建任务**：`alloc_task()` 分配唯一内容ID + 建工作区（C1/C2），与 `POST /api/tasks` 同一函数。
2. **收原文**：写 `materials(kind='copy', note='原始品饮文案')`，同时留档到 `<workspace>/source.md`。
   它在 UI 里显示在「历史文案 / 归档版本」区，不参与定稿拼接。
3. **收图**：`store_image()` 逐张落 `<workspace>/assets/`（C3 自检同上），并登记为 image material。
4. **内容分析创作**（`_run_analyze`，headless，见下）。

**内容分析创作**做什么：headless 会话拿原文做一次「分析 + 创作」，产出并落库——

- **六段候选**：`title / story / distillery / params / flavor / summary`，每段 2~4 条，
  写成 `materials(kind='copy', note='section=<key>:<n>', sort=n)`，与 UI 的勾选拼接口径完全一致（详情页直接进入分段模式）。
- **封面物料**：主标题 / 副标题 / 小字文案 / 4 个风味词 → `briefs` + `brief.json`（C5）。
- **任务元信息**：酒款名 / 酒厂 / WB 号 → `tasks`。
- **分析报告**：模型原始输出存档 `<workspace>/analysis/<YYYYMMDD-HHMMSS>-analysis.md`。

三条硬约束（服务端强制，不靠调用方自觉）：

1. **不覆盖已填内容**：`briefs` 与 `tasks` 的字段**只补空白**；用户手填的永远优先。
2. **不覆盖已有候选**：任务里已有 `section=%` 候选时，分析任务直接报错退出；
   要重做必须在详情页点「🧠 内容分析创作（重做）」并在确认框里确认（前端传 `force=1`），
   后端才先 `DELETE ... note LIKE 'section=%'` 再写新的。
3. **不编造原文没有的信息**：prompt 明令不得编造年份 / 桶号 / 瓶数 / 评分 / 价格与酒厂史实，
   缺的留空；实测里「瓶数没查到」就照实写成「未查到」并在分析里说明缺口。

**失败也不丢料**：模型超时或解析不出段落时，任务、图片、原文都已经落库落盘，
界面提示「任务已建好，可在详情页重跑」；重跑入口就是详情页 `文案创作` tab 的
「🧠 内容分析创作」按钮（`POST /api/tasks/<tid>/analyze`，`job` 轮询 `GET /api/analyze/<job_id>`）。

> 实测（2026-09-14，一段 200 字口述稿 + 1 张图）：建任务 + 收图 + 收原文 < 1s，
> 内容分析创作 **19s**，产出 18 条候选（六段各 3 条）+ 封面物料 5 项全自动填好。

**入口在界面上的位置**：顶栏「＋ 新建任务」（任何页面可用）、任务列表标题行按钮（同款弹窗）。
提交后弹窗内显示进度（建任务 → 收图 → 分析中 Ns → 完成），完成后自动跳到任务详情页。

---

### C9.1 · 新建任务：建完就关弹窗（2026-11-04）

点「创建任务」之后不再让弹窗留在那儿等：**建好立刻关掉并回到任务列表**（`afterCreateGoList()`），
后续长活儿都在后台跑，结果用 toast + 列表卡片状态汇报：

| 入口 | 建完之后 |
| --- | --- |
| 品饮文案 + 图片（`POST /api/intake`） | 关弹窗回列表；勾了「自动内容分析创作」的话分析在后台跑，跑完 `bgSettle` 刷新并 toast「已生成 N 条候选…」；失败只在你还停在原页面时 alert 一次 |
| 便签链接（单条 / 多条，边建边转） | 关弹窗回列表；每条任务的进度看卡片上的「转写中」徽标，全部结束 toast 汇总（成功几条 / 失败几条，失败的要重试就重新贴链接） |
| 便签批量（先只建任务） | 关弹窗回列表；取酒标图在后台继续，取完 toast「🖼 取图完成：N 张」，卡片上直接出现缩略图 |

顺带修掉一个 bug：批量「先只建任务」那条分支原先少了 `return`，会继续往下走「边建边转」，
等于把刚建好的空壳又各自起一次转写（会刷出重复任务）。现在分支独立、`return` 收尾。

## C10 · 正文统一风格卡（六段）

**完整规则见 [HOUSE-STYLE-RULES.md](HOUSE-STYLE-RULES.md)。** 这里只记硬约束。

过去六段候选是「每段并行生成 4 种文体」，用户挑哪几种，成品就是几种文风的缝合体。
C10 把自由度从**文体层**搬到**角度层**：**文体锁定、角度放开**。

1. **段级分工**（`app.py: HOUSE_STYLE_BRIEF` → 注入 `_ANALYZE_PROMPT` / `_PROMPT`）：
   title 3 条（选择/反差/悬念）· story 3~4 条 · distillery 3~4 条（小标签以`独立`/`合并`起头）·
   params **1 条**（一行式）· flavor **2 条**（详版/简版，同一口径）· summary 3~4 条。
   同一段多条候选**不可换文体**，只能换角度。
2. **合并版规则**：`distillery` 选中小标签以「合并」起头的候选时，拼接自动**跳过 `story` 段**。
   服务端在 `_build_fragments()`、前端在 `spliceCopy()` 两侧各实现一次，规则一致。
3. **确定性格式归一**（`normalize_house_style()`，纯代码、不改句子内容、幂等）：
   段标归一 → 参数行重建（复用 `_small_fields()`）→ 标点归一 → 去出处标注 → tags 排序 → 空行收敛。
   三件套写在一行（`闻香：…口感：…`）会被拆成三行；`尾韵 & 整体：` 这类变体也认。
4. **三条写入路径都会自动归一**：`_run_finalize()`（语义拼接出稿）、`api_save_finalize()`（手存定稿）、
   `api_task_normalize()`（手动归一）。传 `{"normalize": false}` 可跳过。
5. **风格体检**（`house_style_check()`，只报不改）：参数行 / 段标 / 问句数 / tags 数 / 字数 /
   禁写项 / **同段候选文体是否一致**，共 7 类；UI 上是「🔎 风格体检」按钮。
6. **正文风格 ≠ 封面风格**：C6 的封面出图风格（Zine × 纸感留白）是另一套，互不影响。

---

## 存量数据迁移

`python3 migrate_workspaces.py`（幂等，可反复运行；`--dry` 只预览）：

1. 给没有内容ID的任务分配 ID（按 `created_at` 的日期取号）；
2. 为每个内容ID创建/复用工作区；
3. 把仍指向工作区外的图片**复制**进 `assets/legacy/` 并改写 `image_path`
   （**原文件保留不删除**）；源文件缺失时按文件名后缀在源目录回捞；
4. 扫描工作区登记图片。

导入 `app.py` 时会自动调用同一函数，因此服务重启即自愈。

---

## 给外部流程（DSH skill / 脚本）的约定

要生成某内容ID的图片时：

1. 读 `<workspace>/brief.json` 拿物料（主体图 / 标题文案 / 小字文案 / 风味词）。
2. 产物**只写到 `<workspace>/renders/`**，文件名建议带 `content_id` 前缀。
3. 写完无需手动登记 —— 刷新 Studio 详情页即自动同步展示；
   也可 `POST /api/tasks/<tid>/scan` 主动触发。
4. 不要往工作区外写图；即使写了，Studio 也不会收录（C3/C4 会把它挡在外面）。


---

## C8 · 文案检测（调 yuwen-publish-precheck skill）

`文案创作` tab 的「🔍 文案检测（小红书发布前审）」按钮：

- 送审的是**当前预览卡上显示的那份文案**（「已存定稿」或「按勾选拼接」，所见即所审）。
- 后端 headless 跑 `dsh --profile headless`，prompt 指定使用 `yuwen-publish-precheck` skill，
  要求输出：结论 / 问题清单（引用原文 + 规则编号 + 可替换改法）/ 发布前检查单。
- 报告存到 `<workspace>/reviews/<YYYYMMDD-HHMMSS>-review.md`——和图片一样留在内容ID工作区内。
- UI 用弹窗展示报告，状态行显示存档路径。约 1–2 分钟。

> 已知限制：该 skill 自己想把记录写进 `~/.agents/skills/yuwen-publish-precheck/data/history/`，
> 但 headless 会话的沙箱不允许写工作区之外的路径，所以 skill 侧的「越用越准」沉淀不生效。
> Studio 改为把报告存在任务工作区 `reviews/` 里代替。

## 定稿与历史的约定

- **任何一次保存定稿都会先归档旧定稿**（`archive_and_save_finalize`）：
  旧的那条 `note` 改为「历史」，再插入新的定稿行。手动保存与语义拼接两条路走同一函数。
- 内容完全相同则原样返回，不产生空历史。
- 历史定稿在 `文案创作` tab 下方的「历史文案 / 归档版本」区可查。
