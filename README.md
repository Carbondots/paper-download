# Paper Download

面向 Codex 的可恢复、可审计、合法授权优先的学术论文 PDF 获取 Skill。  
A resumable, auditable, authorization-first Codex Skill for acquiring academic article PDFs.

[中文](#中文介绍) · [English](#english-overview) · [快速开始](#快速开始--quick-start) · [状态机](#状态与处理逻辑--state-machine) · [安全边界](#安全与合规--security-and-compliance)

---

## 中文介绍

`paper-download` 用于从 DOI、精确标题、主题查询、直接 PDF 地址以及
CSV/TSV/TXT/LIST/XLSX/XLSM 表格中批量获取论文主文 PDF。它先运行公开与
开放获取路线，再将未解决的 DOI 交给经过授权的浏览器会话。

这个 Skill 不只是“点击下载”。它维护一套持久化任务状态机，对每篇文章进行
身份绑定、页面分类、权限判断、失败恢复、PDF 验证、SHA-256 登记和最终一致性
审计。遇到登录、验证、出版商限额、权限不足、按钮歧义或注册表冲突时，它会
根据证据自动选择下一步；用户不需要了解内部命令，也不需要主动提示它刷新、
关闭页面或重新打开。

### 设计目标

- 公开/OA 优先，浏览器授权路线只处理仍未解决的 DOI。
- 每篇文章都有稳定的 `record_id`、状态、证据和审计轨迹。
- 最多五个滚动工作页面；单个页面受阻不阻塞其他可处理文章。
- 只获取与当前 DOI/PII 精确对应的主文 PDF，不把补充材料、参考文献、整期、
  图片、HTML 页面或打印结果误当成论文。
- 所有自动点击都必须通过新鲜页面状态、可见性、可用性、命中测试和唯一性验证。
- 只在不可替代的人类环节请求用户操作。
- 每个成功文件均通过格式、大小、EOF、身份、打印伪影和 SHA-256 检查。
- 任务可以安全续跑，并能从 manifest、registry 和文件系统三方完成最终审计。

## English overview

`paper-download` acquires main-article PDFs in batches from DOIs, exact titles,
bounded topic searches, direct PDF URLs, and CSV/TSV/TXT/LIST/XLSX/XLSM
tables. It exhausts public and open-access routes first, then sends only
unresolved DOI records through an authorized browser session.

This is not a blind “click download” automation. The Skill maintains a
persistent state machine for article identity, page classification,
authorization decisions, bounded recovery, PDF validation, SHA-256 registry
updates, and final consistency auditing. Login gates, human verification,
publisher limits, insufficient permission, ambiguous controls, and registry
conflicts all have deterministic next actions. The user does not need to know
the internal commands or tell the Skill when to refresh, close, or reopen a
page.

### Design goals

- Public/OA first; authorized browser work only for unresolved DOI records.
- Stable `record_id`, status, evidence, and audit trail for every article.
- Up to five rolling work pages; one blocked page does not stop unrelated work.
- Exact DOI/PII main-article binding—never confuse supplements, references,
  full issues, figures, HTML pages, or printed pages with the article PDF.
- Every automatic click requires fresh state, visibility, enabled state, hit
  testing, and a unique safe candidate.
- Ask the user only for actions that cannot be performed safely by automation.
- Validate format, size, EOF, identity, print-artifact markers, and SHA-256 for
  every accepted file.
- Resume safely and finish with manifest/registry/filesystem consistency checks.

---

## 核心流程 / Core workflow

```mermaid
flowchart TD
    A[输入 / Input] --> B[规范化与去重 / Normalize & deduplicate]
    B --> C[公开与 OA 获取 / Public & OA retrieval]
    C --> D{仍有未解决 DOI? / Unresolved DOI?}
    D -- 否 / No --> K[最终审计 / Final audit]
    D -- 是 / Yes --> E[Edge 授权预检 / Edge access preflight]
    E --> F[私有 Chromium 滚动队列 / Private Chromium rolling queue]
    F --> G{新鲜页面分类 / Fresh page classification}
    G -- article/pdf --> H[精确 PDF 获取与验证 / Exact PDF acquisition & validation]
    G -- challenge/login --> I[保留目标并继续其他记录 / Retain target, continue others]
    G -- daily limit --> J[暂停该出版商 / Pause publisher only]
    G -- Elsevier permission denied --> L[其他普通记录优先 / Finish other ordinary records]
    L --> M[关闭任务页并重开 / Close task pages & reopen]
    M --> N{三轮后仍拒绝? / Still denied after 3 rounds?}
    N -- 否 / No --> G
    N -- 是 / Yes --> O[精确人工 PDF 交接 / Exact manual PDF handoff]
    O --> H
    H --> P[Manifest + registry + SHA-256]
    P --> F
    I --> F
    J --> F
    F --> K
```

### 强制执行顺序 / Mandatory order

1. `doctor`：检查 Python、依赖和浏览器，不启动浏览器。
2. `init`：读取输入、规范化 DOI、去重并建立 manifest。
3. `fast`：完成公开、OA 和明确直接 PDF 路线。
4. `status`：读取下载摘要和需要处理的浏览器状态。
5. `login-open`：使用工作区专属 Edge 配置执行访问预检或登录。
6. 用户完成凭据/机构选择后运行 `login-confirm`。
7. `fused-batch`：将允许范围内的会话状态在本机内存中传递给工作区私有
   Chromium，运行滚动下载队列。
8. 每次动作前重新分类页面；成功后验证并登记 PDF。
9. 队列结束后执行 manifest、registry、PDF 文件三方一致性审计。

The same sequence in English:

1. Run `doctor` to probe Python, dependencies, and browser availability.
2. Run `init` to normalize input, deduplicate DOI records, and create a manifest.
3. Run `fast` to exhaust public, OA, and explicit direct-PDF routes.
4. Run `status` to inspect the summary and browser action queue.
5. Run `login-open` for workspace-scoped Edge access preflight or login.
6. After the user completes credentials or institution selection, run
   `login-confirm`.
7. Run `fused-batch` to transfer only allowed session material locally in
   memory and process the rolling private-Chromium queue.
8. Reclassify before every action; validate and register every successful PDF.
9. Finish with manifest, registry, and filesystem consistency checks.

---

## 功能一览 / Feature matrix

| 功能 | 中文说明 | English |
|---|---|---|
| 多种输入 | DOI、精确标题、主题、直接 PDF URL、常见文本和 Excel 表格 | DOI, exact title, topic, direct PDF URL, text and Excel tables |
| 稳定身份 | DOI 规范化后生成稳定 `record_key` 与 `record_id` | Stable normalized `record_key` and `record_id` |
| 去重 | 跨表格和命令行输入统一去重并保留来源关系 | Cross-source deduplication with provenance links |
| OA 优先 | Crossref、Europe PMC、OpenAlex、Unpaywall 等公开路线优先 | Public/OA routes run before browser work |
| 授权浏览器 | Edge 仅用于用户登录，私有 Chromium 负责常规批处理 | Edge for user login; private Chromium for routine batches |
| 出版商路线 | 使用 DOI/PII 与出版商特征定位主文 PDF | Publisher-aware main-PDF routes bound to DOI/PII |
| 滚动并发 | 默认最多五个 HTTP(S) 工作页，完成一个立即补位 | Up to five rolling HTTP(S) work pages |
| 阻塞隔离 | 登录、验证、限额或歧义只占用自己的槽位 | Login, challenge, limit, or ambiguity blocks only its slot |
| Elsevier 恢复 | 权限不足时其他记录优先，再执行三轮完整关页重开 | Other records first, then three full close/reopen rounds |
| PDF 验证 | Magic、大小、EOF、身份、打印伪影、SHA-256 | Magic, size, EOF, identity, print-artifact, SHA-256 checks |
| 可恢复状态 | manifest、事件日志、保留页面映射和注册表支持续跑 | Resumable manifest, event log, retained targets, and registry |
| 安全对账 | 冲突不覆盖；先生成 reconcile 计划，再经审阅处理 | No silent overwrite; review reconcile plan before mutation |

---

## 输入与输出 / Inputs and outputs

### 支持的输入 / Supported input

- 文件：`.csv`、`.tsv`、`.txt`、`.list`、`.xlsx`、`.xlsm`
- 内联：`--doi`、`--dois`、`--title`、`--topic`、`--pdf-url`
- 文本编码：UTF-8（有/无 BOM），失败后尝试 GB18030
- 单个输入上限：100 MiB、500,000 个数据行
- 标题查询要求唯一规范化 Crossref 结果
- 主题查询每次限制为 1–100 条
- 带查询参数、签名、凭据、非 HTTP(S) 或无主机的直接 URL 会被拒绝

Supported files are `.csv`, `.tsv`, `.txt`, `.list`, `.xlsx`, and `.xlsm`.
Inline DOI, DOI list, exact title, bounded topic, and public query-free PDF URL
inputs can be combined in one run.

### 主要工作区文件 / Main workspace files

| 文件 | 作用 / Purpose |
|---|---|
| `config.json` | 本次工作区配置 / Workspace configuration |
| `download_manifest.csv` | 权威记录状态 / Authoritative record state |
| `rejected_rows.csv` | 无效或重复输入 / Invalid or duplicate input |
| `input_provenance.json` | 输入文件哈希和行数 / Input hash and row count |
| `input_request_links.csv` | 内联请求到记录的脱敏映射 / Redacted request-to-record links |
| `download_summary.json` | 状态统计和剩余数量 / Status counts and remaining total |
| `browser_action_required.json` | 需要人工操作或出版商暂停的信息 / Human actions and publisher pauses |
| `download_events.jsonl` | 脱敏事件日志 / Redacted event log |
| `downloaded_pdf_registry.csv` | 路径、大小和 SHA-256 注册表 / Path, size, and SHA-256 registry |
| `pdfs/` | 已验证 PDF / Verified PDFs |
| `manual_inbox/<record_id>/` | 单篇人工文件的隔离导入区 / Isolated manual import inbox |
| `quarantine/` | 经计划处理的冲突文件 / Planned conflict quarantine |

---

## 状态与处理逻辑 / State machine

| 状态 / State | 自动处理 / Automatic action | 页面处理 / Page lifecycle | 是否需要用户 / User needed |
|---|---|---|---|
| `pending`, `browser_needed` | 加入普通浏览器队列 / Queue for browser work | 有空闲槽位才打开 / Open only with a free slot | 否 / No |
| `article` | 绑定 DOI/PII，选择唯一主 PDF 路线 / Bind identity and select one main-PDF route | 验证导入后关闭 / Close after validated import | 否 / No |
| `pdf` | 尝试安全字节路径、下载和验证 / Safe byte paths, download, validation | 成功关闭；不明确则保留 / Close on success, retain if ambiguous | 通常否 / Usually no |
| `challenge` | 保留准确目标，继续其他文章 / Retain exact target, continue others | 保持打开 / Keep open | 是 / Yes |
| `login`, `cookie_auth_missing` | 在工作区 Edge 重新认证并仅刷新受影响页 / Re-authenticate and refresh affected pages only | 保留目标 / Retain target | 是 / Yes |
| `daily_limit` | 仅暂停该出版商并保留一个哨兵 / Pause publisher and keep one sentinel | 释放重复限额页 / Release duplicate limit pages | 否 / No |
| `page_confirmation_needed` | 保存脱敏证据，不盲点按钮 / Save redacted evidence; never guess | 保留准确目标 / Retain exact target | 必要时 / If needed |
| `registry_ambiguous` | 比较路径、大小、SHA-256 并审阅 reconcile 计划 / Compare identity and review reconcile plan | 无需浏览器页 / No page needed | 冲突审阅 / Conflict review |
| Elsevier 权限不足 | 先完成其他普通记录，再执行最多三轮完整重开 / Finish others, then up to three full reopen rounds | 每轮关闭全部任务文章/PDF 页 / Close all task article/PDF pages each round | 三轮失败后 / After round 3 |
| `access_denied` | 保存终态证据 / Persist terminal evidence | 关闭 / Close | 可能需人工 PDF / Exact manual PDF may be needed |
| `failed` | 在预算内使用仍合格的路线重试 / Retry eligible routes within budget | 按所有权保留或重建 / Retain or recreate safely | 否 / No |
| `retry_exhausted`, `unknown` | 停止猜测并升级为确认 / Stop guessing and escalate | 保留或安全重建 / Retain or safely recreate | 是 / Yes |
| `downloaded` | 禁止重复下载 / Never download again | 关闭残留页 / Close stale page | 否 / No |
| `not_found`, `skipped` | 保存准确终态原因 / Persist exact terminal reason | 关闭 / Close | 否 / No |

### Elsevier 权限不足恢复 / Elsevier insufficient-permission recovery

该流程与登录失败、挑战验证和每日限额分开处理：

1. 页面必须有边界明确的权限/订阅证据，并且不存在唯一的当前文章 PDF。
2. 首次拒绝写入
   `elsevier_permission_retry_pending_1_of_3`，记录仍保持为
   `browser_needed`。
3. 控制器先完成所有其他普通、可访问文章。
4. 如果仍有 challenge、login 或人工确认目标需要保留，则继续等待，不破坏其
   CDP 所有权。
5. 开始重试轮次时，关闭私有浏览器上下文中全部任务文章/PDF 页面，只保留或
   创建一个 `about:blank` 锚点。
6. 从准确 DOI/PII 重新打开文章，并使用新鲜证据重新分类。
7. 第 1、2 轮仍被拒绝时，自动安排下一轮。
8. 第 3 轮仍被拒绝时，写入终态：
   `elsevier_manual_download_required_after_permission_retry_3_of_3`。
9. Skill 告知用户具体 `record_id` 和文章；用户合法取得准确 PDF 后，控制器运行
   `import-visible`，执行与自动下载相同的验证和注册。

This recovery path is intentionally separate from login failure, human
verification, and daily limits:

1. Require bounded entitlement evidence and no unique current-article PDF.
2. The first denial schedules
   `elsevier_permission_retry_pending_1_of_3` as `browser_needed`.
3. Finish every other ordinary accessible article first.
4. Do not destroy retained challenge, login, or manual-review target ownership.
5. Before each retry round, close every task-owned article/PDF page and preserve
   or create one `about:blank` anchor.
6. Reopen the exact DOI/PII and classify from fresh evidence.
7. Denial on rounds 1 or 2 schedules the next round automatically.
8. Denial on reopened round 3 becomes
   `elsevier_manual_download_required_after_permission_retry_3_of_3`.
9. Name the exact record for lawful manual acquisition, then run
   `import-visible` so the file passes the same validation and registry path.

---

## 精确 PDF 获取与验证 / Exact PDF acquisition and validation

安全获取顺序如下：

1. 创建该记录独占的暂存目录，并检查写入权限和文件大小预算。
2. 从 manifest 和当前页面确认唯一、无冲突的 DOI 或 PII。
3. 查询机器可读的出版商 PDF 路线。
4. 排除引用、参考文献、SI/ESI、源数据、图片、表格、整期和权限链接。
5. 在允许的出版商 PDF 点击前安装准确 DOI/PII 响应捕获。
6. 优先尝试当前已授权页面内的有界 fetch。
7. 再尝试准确响应体、`Page.getResourceContent`、资源缓存和已加载查看器字节。
8. 只有在页面仍是普通 article/PDF 且按钮唯一、可见、启用并通过命中测试时，
   才点击出版商 PDF 或允许的 Download 控件。
9. 任何歧义都转为 `page_confirmation_needed`，不进行猜测。
10. 在关闭页面前完成 PDF 验证、文件放置、manifest 更新、registry 更新和回读。

The acquisition path prefers exact authenticated bytes already available in
the current page before any click or reload. It never uses browser printing,
`Page.printToPDF`, `Ctrl+P`, an OS PDF printer, native Save As automation, or
`Ctrl+S` in the Edge PDF viewer.

Accepted PDFs must satisfy:

- `%PDF-` magic and configured size bounds;
- trailing `%%EOF`;
- no known browser/OS print producer such as `Skia/PDF` or
  `Microsoft Print To PDF`;
- exact DOI/title identity evidence;
- stable file metadata while hashing;
- recorded size and SHA-256 matching manifest and registry.

---

## 用户何时需要介入 / When the user is involved

用户只处理不可安全自动完成的动作：

- 输入账号凭据、OTP；
- 选择机构或完成 SSO；
- 完成 Elsevier 验证或无法自动处理的人机验证；
- 在 DOM 证据仍无法决定时指出可见页面地标；
- 明确批准是否使用工作区 Edge/local-CDP 回退；
- Elsevier 三轮完整权限重试全部失败后，合法取得指定文章的准确 PDF。

The Skill itself handles queue ordering, retries, refresh decisions, closing
and reopening owned pages, publisher pauses, PDF validation, import, registry
updates, and final auditing. Every handoff names the affected records, the
visible reason, the exact user action, and the command the operator will run
next.

---

## 快速开始 / Quick start

### 环境要求 / Requirements

- Python 3.8+
- 首次登录或凭据刷新需要 Microsoft Edge
- 浏览器工作区必须位于本地磁盘
- Playwright 固定版本及其 Chromium 可由 launcher 在隔离运行时中准备
- 只使用本人或所在机构合法授权的访问权限

### 初始化和公开下载 / Initialize and run public retrieval

```powershell
$PD = "C:\path\paper-download\scripts\paper_download_launcher.py"
$WORKSPACE = "C:\path\papers_download"

python -X utf8 $PD doctor --probe-browser

python -X utf8 $PD init `
  --workspace $WORKSPACE `
  --input "C:\path\papers.xlsx"

python -X utf8 $PD fast `
  --workspace $WORKSPACE

python -X utf8 $PD status `
  --workspace $WORKSPACE
```

### 需要浏览器授权时 / When authorized browser access is needed

```powershell
python -X utf8 $PD login-open `
  --workspace $WORKSPACE `
  --source-profile Default `
  --confirm-open-login-pages

# 仅在用户明确确认已完成登录后运行：
# Run only after the user explicitly confirms login is complete:
python -X utf8 $PD login-confirm `
  --workspace $WORKSPACE `
  --source-profile Default `
  --confirm-user-logged-in

python -X utf8 $PD fused-batch `
  --workspace $WORKSPACE `
  --source-profile Default `
  --batch-size 5 `
  --drain-batches 20 `
  --first-check-seconds 90 `
  --final-check-seconds 90 `
  --confirm-playwright-batch `
  --authorize-session-transfer `
  --reuse-live-edge-session
```

### 继续保留的私有会话 / Continue a retained private session

```powershell
python -X utf8 $PD playwright-batch `
  --workspace $WORKSPACE `
  --reuse-private-chromium-session `
  --confirm-playwright-batch
```

用户刚完成验证时，不等待定时器，立即重查同一目标：

```powershell
python -X utf8 $PD playwright-batch `
  --workspace $WORKSPACE `
  --resume-playwright-session `
  --confirm-user-verified
```

When the user has just completed verification, reclassify the same retained
target immediately instead of waiting for the next timed checkpoint.

### 导入用户取得的准确 PDF / Import an exact user-provided PDF

```powershell
python -X utf8 $PD import-visible `
  --workspace $WORKSPACE `
  --id pd_123456789abc `
  --pdf "C:\path\exact-article.pdf"
```

The import still performs PDF validation and exact record binding. Copying a
file into `pdfs/` manually does not mark a record as downloaded.

---

## 安装与仓库结构 / Installation and repository layout

仓库根目录本身就是 Skill 包：

```text
paper-download/
├── SKILL.md
├── agents/
├── assets/
├── references/
└── scripts/
```

Clone the repository into your personal Skill source location, then expose
that one folder through the discovery path used by your Codex installation.
Do not expose runtime workspaces, browser profiles, downloads, or the parent
directory containing multiple Skills.

本项目维护机的约定路径为：

```text
本体 / Canonical body:  E:\codex-skill\skills\paper-download
发现 / Discovery route: E:\codex\skills\paper-download
```

Windows Junction 示例（仅当发现路径不存在时）：

```powershell
New-Item -ItemType Junction `
  -Path "E:\codex\skills\paper-download" `
  -Target "E:\codex-skill\skills\paper-download"
```

如果发现路径已存在，先检查其 `LinkType` 和 `Target`；不要直接覆盖实体目录或指向
其他位置的链接。更新后应比较本体与发现入口的 `SKILL.md` SHA-256。

If the discovery path already exists, inspect its link type and target before
making changes. Never overwrite a real directory or an unrelated link.

迁移或发布只应包含：

- `SKILL.md`
- `agents/`
- `assets/`
- `references/`
- `scripts/`

Do not package workspaces, PDFs, downloads, runtimes, browser binaries,
drivers, profiles, cookies, login data, screenshots, HTML probes, logs, locks,
or caches.

> `README.md` is repository-facing documentation. It is intentionally kept
> outside the minimal Codex Skill payload described above.

---

## 安全与合规 / Security and compliance

This project is for lawful access only. It does not bypass subscriptions,
credentials, publisher authorization, or human-verification requirements.

- 仅接受公共 HTTP(S) 候选 URL；拒绝本机、私网、环回、链路本地、保留地址和
  非 HTTP(S) scheme。
- 每次请求和重定向重新执行 DNS/目标检查；候选 PDF 主机必须属于文章主机或明确
  允许的出版商 CDN。
- Cookie、Authorization、密码、token 和签名查询不会写入持久日志。
- Edge 只使用工作区拥有的配置目录；默认系统 Edge 数据目录不会被修改。
- 会话传递限于同一用户、同一设备、本机内存，不生成可迁移登录包。
- 不使用 Selenium、Computer Use、自动验证码破解服务或盲坐标点击。
- 已存在的冲突 PDF 不会被静默覆盖或删除。
- 外部注册表目录只做清单扫描；每次都需要显式授权。

Residual limitation: DNS validation is performed before the underlying client
connects and is not complete connection-level address pinning. Keep publisher
and CDN allowlists narrow and run in a trusted network environment.

---

## 测试 / Tests

```powershell
python -X utf8 -m pytest scripts/tests -q
python -X utf8 path\to\skill-creator\scripts\quick_validate.py .
```

当前发布版本验证结果 / Current publication validation:

- 257 tests passed
- Skill metadata and structure validation passed
- Canonical and discovery `SKILL.md` SHA-256 matched
- Transferable source files matched the clean publication copy by SHA-256

---

## 进一步阅读 / Further reading

- [`SKILL.md`](SKILL.md) — Codex 执行契约 / Codex operating contract
- [`references/operator-decision-flow.md`](references/operator-decision-flow.md) — 完整状态与命令路由 / Full state and command router
- [`references/input-output-contract.md`](references/input-output-contract.md) — 输入、状态和工作区文件 / Inputs, statuses, and workspace files
- [`references/auth-and-session.md`](references/auth-and-session.md) — Edge 与私有 Chromium 信任边界 / Edge and private-Chromium trust boundary
- [`references/page-state-and-visible-clicks.md`](references/page-state-and-visible-clicks.md) — 页面分类、点击和字节提取安全 / Page classification, click, and byte-extraction safety
- [`references/security-and-privacy.md`](references/security-and-privacy.md) — 网络、日志和文件安全 / Network, logging, and file safety

---

## 贡献 / Contributing

提交修改前请：

1. 保持状态转换有界、可恢复并有证据。
2. 为新增状态或分支添加测试。
3. 不加入一次性签名 URL、固定屏幕坐标、凭据或私有浏览器数据。
4. 运行完整测试和 Skill 校验。
5. 确保迁移包不包含运行时或用户数据。

Before submitting changes, keep every transition bounded and evidence-based,
add tests for new branches, exclude private/runtime artifacts, run the full
test suite, and validate the Skill structure.
