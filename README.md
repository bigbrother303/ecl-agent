# ECL Agent · 应收账款预期信用损失三阶段计量台

本地桌面式应用：把散落的 **Excel/CSV 片段、TXT/MD 文字标注、年报 PDF 片段（含扫描页）与截图** 放进证据工作区，由 AI 阅读全部文档并起草带来源引用、定位与置信度的 ECL 候选底稿；人工确认后，再由三个确定性程序阶段（Agent A 校验、Agent B 盲算、Agent C 判卷）执行计量并生成 Excel / Word / PPT / Markdown 交付物与复核工单。已经整理好标准账龄表时，可用「单表映射」辅助入口；另有「回测实验室」用 35 家公司历史样本做当前口径的滚动回测。

> 设计原则：AI 负责读散乱文档、跨文件归并与起草证据底稿；数值换算、勾稽校验、盲算与判卷全部由本地代码完成。AI 只能提出候选记录，必须经用户确认后才进入计量。

![证据工作区](docs/screenshots/00-workspace.png)

![首页（单表辅助入口）](docs/screenshots/01-home.png)

## 它能做什么

- **任意表格读入**：`.xlsx / .xlsm / .xls / .csv`，支持多 sheet、前置标题行、多级表头、合并/说明行、`万元/千元/元/百万元/亿元` 单位、`2024` / `2024年` / `2024-12-31` / `2024H1` 等年份写法、百分比/小数计提率。
- **AI 接口（可选）**：兼容任意 OpenAI 兼容接口（Base URL + API Key + 模型名，内置 DeepSeek / OpenAI / Ollama 预设）。没配置 Key 时使用内置规则；AI 失败也自动回退规则。单表识表只发送工作表预览行；证据工作区模式会发送已上传文档的文本/表格预览（详见下文「数据外发范围」）。
- **可手动修正的字段映射**：左侧 14 个标准字段逐列下拉选择，实时显示列样例；修改后点击「按当前映射重新解析」，预览与有效性检查立即更新，也支持为表头不规范的表格从零建立映射。计提率写法可显式选择自动 / 小数（0.85=85%）/ 百分数（0.85=0.85%）；带 % 的值始终按百分数解析。
- **三阶段确定性流水线 + 实时画布**：Agent A 校验勾稽 → Agent B 盲算 M0/M1（不使用披露字段）→ Agent C 判卷对比 → 生成交付物。画布节点、连线标签、进度脉冲由真实 SSE 事件驱动；点击任意节点可查看输入、公式、逐家明细与口径。Agent A/B/C 是代码角色而非 LLM 智能体。
- **交付物**：`outputs/` 下生成 Excel 对比底稿（含复核工单 sheet）、Word 报告、PPT 汇报、Markdown 摘要；差异 > 3pp 自动列复核工单；结果支持网页下载、历史记录回看。
- **AI 复核意见层**：结果页提供「生成 AI 复核意见」，基于本次结果、校验错误与证据来源生成结构化复核发现/问题/建议/局限（配置 AI 时用模型生成，未配置或失败时回退确定性规则意见），并导出独立的 `AI复核意见_*.md`；只引用已有数字，不修改任何计量结果，前端和下载内容均带免责声明。
- **桌面启动**：`ECL计量Agent.exe`（onedir 绿色版）自动选空闲端口（8765–8785）、已启动则直接打开浏览器；服务只监听 `127.0.0.1`。

![回测实验室](docs/screenshots/05-backtest.png)

![字段映射（辅助入口）](docs/screenshots/02-prepare.png)

![流水线画布与结果](docs/screenshots/03-workbench.png)

![节点详情抽屉](docs/screenshots/04-drawer.png)

## 快速开始

### 方式一：Windows（推荐）

- **安装版（推荐）**：到 [Releases](https://github.com/bigbrother303/ecl-agent/releases) 下载并双击 **`ECL-Agent-Setup-3.5.0.exe`**，按向导安装（无需管理员权限）；完成后自动创建桌面与开始菜单快捷方式，并启动 `ECL计量Agent.exe`。
- **绿色版**：下载 **`ECL-Agent-windows-x64.zip`**，解压后双击 `ECL计量Agent.exe` 即可（免安装，便于放到 U 盘或共享目录）。
1. 启动后会打开本地页面 `http://127.0.0.1:8765`。
2. 默认进入「证据工作区」：可点击「载入示例工作区」体验表格片段 + 文字标注的 AI 抽取；或切到「单表映射」拖入已整理好的 Excel/CSV（也可点击「载入示例数据」）。

> 未签名 exe 首次运行时可能出现 SmartScreen 或安全软件提示，选择「仍要运行」即可。
>
> **PDF 依赖 Poppler**：Windows 安装版/绿色版已由 CI 自动拉取并内置 Poppler 24.08.0（`pdftotext.exe` / `pdftoppm.exe` 放在 `_internal/poppler/`，含 GPL 许可与第三方声明），开箱即可解析文本层 PDF 与渲染扫描 PDF 页面。Linux 绿色版不内置，请系统安装 `poppler-utils`；源码开发模式优先使用系统 `PATH` 或环境变量 `ECL_POPPLER_DIR` 指定的 Poppler 目录。

### 方式二：Linux 绿色版

1. 从 [Releases](https://github.com/bigbrother303/ecl-agent/releases) 下载 **`ECL-Agent-linux-x64.tar.gz`**。
2. 解压后进入 `ECL计量Agent/`，执行 `./ECL计量Agent` 或 `./启动.sh`（服务只监听 `127.0.0.1:8765`，需要系统有浏览器）。
3. 输出文件在解压目录的 `outputs/` 下；没有图形界面的服务器可用 `./ECL计量Agent --no-browser`，再用浏览器访问页面。

### 方式三：从源码运行

```bash
python -m pip install -r requirements.txt
python app/desktop.py                 # 自动打开浏览器；可加 --port 8765 --no-browser
# 或只起服务：
python app/server.py --port 8765
# 跑测试：
python -m pip install -r requirements-dev.txt
pytest -q
```

## AI 识表怎么配

点页面右上角「设置」：

| 服务 | Base URL | 模型示例 |
|---|---|---|
| DeepSeek | `https://api.deepseek.com/v1` | `deepseek-chat` |
| OpenAI | `https://api.openai.com/v1` | `gpt-4o-mini` |
| 本地 Ollama | `http://127.0.0.1:11434/v1` | `qwen2.5:14b` |
| 其他兼容服务 | 以 `/v1` 结尾的地址或完整 `/chat/completions` 地址 | 自填 |

- API Key 只写入本机工作目录的 `ecl_agent_config.json`（`.gitignore` 忽略；POSIX 下权限 0600），不会入库或随仓库分发；`/api/settings` 只返回 `ai_api_key_set` 布尔值，不回显明文 Key，页面留空即保持原 Key，可显式勾选清除。服务仅监听 `127.0.0.1`，并校验 Host/Origin 防 DNS rebinding 与跨站请求；AI 请求拒绝跨域名重定向。
- 点「测试连接」会请求一次模型接口确认可用；不填 Key 时页面显示「内置规则识表」，所有功能仍可用。

### 内置本地模型（Windows：llama.cpp + GGUF 导入）

Windows 安装版/绿色版由构建流程自动拉取 **llama.cpp 最新稳定版对应的 Windows x64 CPU 预编译包**（当前稳定版 v1.2.0 的 nightly-tag `b13368`，见 `llama/VERSION.json`；拉取脚本 `scripts/fetch_llama_cpp.py`），并打包到 `_internal/llama/`。在页面「设置 → 本地模型（内置 llama.cpp）」里：

1. 点击「导入 GGUF 模型」选择本地 `.gguf` 文件，文件以流式上传方式保存到工作区 `models/` 目录；
2. 选择模型后点击「启动本地模型」，应用会在 `127.0.0.1` 的空闲端口（默认 8082）启动 `llama-server.exe`，并临时把 AI 配置切到该本地服务（模型加载完成后左上角显示本地模型名）；
3. 点击「停止」会终止 `llama-server` 并恢复启动前的 AI 配置。

边界：模型只允许从工作区 `models/` 目录导入；子进程只监听 `127.0.0.1`，参数以列表传入、不经 shell；日志写入 `logs/llama-server.log`。启动本地模型不会把原 API Key 写入 `models/local_llm.json`（仅记录原 base/model、是否原本有 Key、PID 与端口，文件权限 0600）；停止、启动失败（含 10 分钟启动超时会终止子进程）、模型异常退出或应用重启检测到残留状态时会恢复原 AI 配置，并清理遗留的 llama-server 进程（按 PID 命令行核对端口/模型/二进制后终止，避免 PID 复用误杀）。Linux 绿色包不内置 Windows exe（界面会显示引擎不可用，仍可配置外部 OpenAI 兼容接口；开发环境可用 `ECL_LLAMA_SERVER` 指定二进制）。llama.cpp 为 MIT 许可，其许可证随内置目录一起分发。

## 数据外发范围

- **单表映射（辅助入口）**：配置 AI 时，只把每个工作表前 12 行左右的原始网格与列统计发送到所配置的 OpenAI 兼容接口，用于推断字段映射；不发送其他工作表全文、判分参考文件、本地路径或 API Key。
- **证据工作区**：配置 AI 时，发送已上传文档的文本/表格预览（每份最多约 14,000 字符，表格前 45×18 网格）；图片（`.png/.jpg/.jpeg/.webp`）与扫描/无文本层 PDF 页面以 `image_url` data URL 随文本一起发送，因此需要模型支持视觉输入。扫描 PDF 最多渲染前 4 页；每次最多发送 8 张图，单图上传上限 12MB，发送前最长边降采样到不超过 1600px（照片重编码为 JPEG），整次请求图像降采样后字节总上限 16MB，超出部分会写入「未解决片段」而不会发送。
- **不发送的内容**：判分参考文件（`data/判分参考_公司披露值.csv`）不会进入 AI 请求；工作区只发送用户上传的文件内容与固定提示词，不发送工作区外路径、环境变量、配置文件或 API Key。API Key 只出现在 `Authorization` 请求头，不回显、不跨主机复用，跨域名重定向会被拒绝。
- **本地/规则路径**：未配置 AI、或 AI 调用失败时，单表与工作区回退到本地规则；配置内置本地模型（llama.cpp，监听 `127.0.0.1`）时请求只发往本机。使用云端接口时，上述文本/表格/图片会发送给该服务商，敏感资料请改用本地模型或脱敏片段。

## 使用流程

### A. 证据工作区（默认主入口）

1. **放入证据**：拖入一个或多个片段文件：表格片段（CSV/XLSX）、文字标注（TXT/MD/JSON）、PDF 年报片段（文本层需 `pdftotext`；扫描 PDF 需 `pdftoppm` 渲染为图像）、图片（PNG/JPG/WebP，需配置支持视觉的模型）。也可以点击「载入示例工作区」（`data/workspace_samples/`：账龄片段 CSV + 披露/核销文字标注）。
2. **AI 抽取候选底稿**：点击「AI 抽取候选底稿」；页面通过 SSE 实时显示读取文档/AI 分析/校验阶段进度。AI 阅读工作区全部文档，跨文件归并公司-年份，起草候选记录并附来源文件名、定位和原文摘录；本地代码负责单位换算、计提率解析和账龄勾稽，校验不通过或来源缺失的记录标记「需复核」。
3. **人工确认**：在「证据底稿 · 候选记录」里核对记录、来源和证据摘录，勾选确认通过校验的记录（或「确认全部通过校验的记录」）；确认后的记录才进入下一步。
4. **开始计量**：点击「用已确认底稿开始计量」，后面仍是 Agent A→B→C 确定性流水线、实时画布、结果表与交付物下载；交付物中的 Excel/Word/Markdown 会附带「证据来源附录」（来源文件、定位、原文摘录、置信度）。证据底稿里提供的披露值/核销额会作为输入提供值参与 C 阶段对比（`disclosed_source='input'`），并优先于预置参考数据。

### B. 单表映射（辅助入口）

1. **拖入表格 / 示例数据**：后端自动读 sheet、猜表头行、识别单位和字段；页面显示「已识别 N 行、跳过 M 行」与逐字段来源。
2. **检查映射**：左侧可改 sheet、表头行、金额单位、计提率写法、默认年份、14 个字段对应列（含 `3年以上合并` 档）；右侧预览标准化后的数据与缺失项提示。必需项 = 应收账款合计 + 六档齐全（或 1年以内/1-2年/2-3年/3年以上合并四档）。
3. **开始计量**：画布实时展示 A→B→C→交付物 的状态与数据流；完成后出现结果表、统计卡片、提示与下载按钮。
4. **查看/下载**：点节点看明细；或点「打开输出文件夹」直接拿到 `outputs/` 下的文件。

### C. 回测实验室

点击顶部「回测实验室」，选择起始/结束年份并运行。页面展示当前口径的样本数、M0 平均绝对误差、行业均值基准 MAE、公司迁徙率收缩 M0 MAE、Huber 稳健回归 M1 MAE、相关系数、前瞻因子显著/回退样本数、分年度表现与个股明细；可下载回测 Excel 与 Markdown 导出。说明：前瞻因子已加显著性门槛，当前样本斜率不显著时回退 1.0（M1=M0）；替代模型（迁徙率向行业收缩 n/(n+2)、Huber IRLS 稳健回归 delta=1.345）仅作方法对照，不替代默认生产口径；结果全部由当前仓库 `core/backtest.py` 按默认 2022–2025 样本可复现（默认配置：124 条匹配样本，M0 MAE 4.82pp，行业均值基准 MAE 6.52pp（留一法剔除被预测公司自身披露值），M0 与披露值相关系数 0.88；前瞻因子 0/124 显著、全部回退 1.0）。历史核销率（流量）与披露综合计提率（存量）口径不同，不计算历史均值基准 MAE；未随仓库附脚本/数据的旧研究数字不在对外材料中引用。

### 单表任意表怎么被读懂（两套机制 + 人工兜底）

- **AI 语义映射**：把每个 sheet 前 12 行原始网格 + 列统计发给你配置的模型，要求返回严格的 JSON 映射（sheet/表头行/单位/字段列/跳过行）。对不支持的 `response_format` 服务自动去掉该参数重试一次；AI 结果缺必需字段时自动回退规则。
- **内置规则兜底**：中英文表头正则（含账龄、应收账款合计、披露计提率、实际核销、代码/名称/年份）、单位词识别、合计行识别、多 sheet 打分选表；不联网也能处理常见中英文报表。
- **手动映射**：完全看不出含义的列名，在左侧下拉指定即可，无需重传文件。

## 三阶段流水线与数据隔离

```
用户表格 ──► Agent A 读入校验 ──► Agent B 盲算 M0/M1 ──► [盲算锁定] ──► Agent C 判卷对比 ──► 交付物
             结构/勾稽/口径        仅用账龄+历史迁徙/宏观      才读取判分参考(35家公司)       Excel/Word/PPT/MD/工单
```

- **Agent A/B 计算不使用公司当期披露计提率，也不读取判分参考文件**；Agent C 在盲算锁定后才加载判分参考数据做对比。B 阶段结果不含 `disclosed_rate`、`actual_writeoff` 字段（有测试断言）。注意 B 阶段会使用 `data/历史核销标签.csv` 的历史实际核销额来算历史均值与前瞻因子，这是历史已实现数据，不是当期答案。
- 若拖入的公司不在 35 家判分参考样本中：
  - 若表内自带**多年六档账龄**，可用自身相邻年度迁徙率；
  - 否则按历史库同档位中位数（行业回退）计算，并在结果里给出提示；
  - 若表内自带「披露计提率 / 本期核销」列，Agent C 会用**表内自带值**做对比，并标注「表内自带」，与判分参考答案库来源区分。
- 若上传的行与历史库同公司同年，以用户上传为准（可做假设情景覆盖）。

## 目录结构

```
ecl-agent/
├─ app/
│  ├─ desktop.py        桌面启动入口（自动端口、打开浏览器、错误弹窗/日志）
│  └─ server.py         本地 HTTP 服务（127.0.0.1，静态页面 + API + SSE）
├─ core/
│  ├─ local_llm.py       内置 llama.cpp 本地模型管理（GGUF 导入/启动/停止/配置恢复）
│  ├─ workspace.py      证据工作区：文档读取、AI 证据抽取、候选合并与校验
│  ├─ backtest.py       盲算回测实验室（滚动年度指标）
│  ├─ pipeline.py       A→B→C 流水线、字段标准化、事件回调
│  ├─ smart_ingest.py   任意 Excel/CSV 读取、规则/AI 映射、单位/年份/比率解析
│  ├─ ecl_core_std.py   纯 Python 计算内核（OLS、损失率、中位数）
│  └─ report_gen.py     Excel/Word/PPT/Markdown/复核工单
├─ web/                 index.html / style.css / app.js（无前端框架、无外部 CDN）
├─ data/                35 家样本清单、历史账龄库、核销标签、宏观时序、判分参考（公开年报披露值）、输入模板、workspace_samples 示例工作区；答案册_v1.4.1.xlsx 为研究归档（不打包进应用）
├─ docs/                方法契约、汇报稿、测试记录、优化建议、截图
├─ llama/               构建时拉取的 llama.cpp Windows 预编译包（gitignore；CI 构建时自动拉取并打包）
├─ licenses/            第三方许可（llama.cpp MIT 等）
├─ tests/               pytest 自动化测试 + 数值金标准 golden.json（含 legacy M0 校验）
├─ assets/              应用图标（icon.ico / icon.png / icon.svg）
├─ installer/           Inno Setup Windows 安装包脚本
├─ scripts/             Windows zip / Linux tar.gz 打包、fetch_llama_cpp.py（拉取 llama.cpp）、package.py / package_linux.py
├─ LICENSE              MIT 许可证
├─ ECL-Agent.spec       PyInstaller onedir 构建配置
└─ .github/workflows/build.yml   测试 + Windows/Linux 构建 + 安装包冒烟 + 多平台 Release
```

## 测试与验证

```bash
pytest -q
```

本地盲测记录：用本地 Qwen4 从外部新抓取的达刚控股 300103 2024 年报账龄片段抽取（输入不含披露率/坏账准备答案），经工作区确认后跑通 A→B→C，M0=33.74%，事后与年报独立披露的 34.34% 相差 −0.60pp；详见 `docs/测试与验证记录.md` 第 16 节；另有多公司多年份盲测（3 家陌生公司×8 个公司-年）见第 17 节。

覆盖：数值金标准回归（模板 4 行 + 历史 163 个数字年份行；M0 等字段 legacy 校验与老版本一致，前瞻因子按显著性修复、行业均值改留一法后同步更新金标准，见 `tests/golden.json`）、前瞻因子显著性门槛、2000 行缓存性能、2026H1 半年报年份、非标准中文表头/英文表头/合并档/元与万元/计提率 auto·decimal·percent/CSV 编码、手动映射、证据工作区（文档解析、规则/AI 抽取、SSE 抽取进度流、来源文件名/证据摘录弱校验、单位缺失与六档/合并档冲突校验、合并去重、AI 复核意见层（AI mock/规则兜底/文件输出/API）、候选记录在线编辑/删除/重新校验、确认后计量、`prefer_input` 优先使用证据披露值、`ECL_ANSWER_KEY` 外部文件）、报告证据来源附录（Excel/Word/Markdown）、回测实验室（当前口径 + 公司迁徙率收缩 + Huber 稳健回归对照 + Excel/Markdown 导出与下载）、AI mock 请求与重试/回退/跨 origin 重定向保护、API Key 不回显/不跨主机复用/重定向保护、Host/Origin 校验、跨站 GET/iframe 拦截、文件上传与路径穿越、内置 llama.cpp 本地模型（假服务真实子进程启动/配置恢复/崩溃恢复/模型导入安全）、SSE 流水线事件顺序、下载与历史、报告与工单、桌面端口辅助。本地 `pytest` 当前 **128 passed**（Linux 实测；CI 在 Ubuntu 与 Windows 均跑完整 pytest，POSIX 假可执行脚本用例在 Windows 明确跳过，Windows 打包仍保留冒烟测试）。版本号唯一来源为根目录 `VERSION`，`app/server.py` 运行时读取、构建时由 `scripts/sync_version.py` 同步安装包脚本，CI 校验 tag 与 VERSION 一致；方法契约见 [docs/Agent提示词与工作流契约.md](docs/Agent提示词与工作流契约.md)，数据来源见 [docs/数据可用性清单.md](docs/数据可用性清单.md)，字段口径见 [docs/数据字典.md](docs/数据字典.md)，小组同步稿见 [docs/给小组同步_当前进展.md](docs/给小组同步_当前进展.md)，详见 [docs/测试与验证记录.md](docs/测试与验证记录.md)。

**与老版本的行为差异**：
1. 修复老版本遇到 `2026H1` 时 `int('2026H1')` 崩溃的问题；
2. 前瞻因子按“统计显著才启用”执行：年度样本不足 3 个、缺少当期宏观数据，或斜率 `|t|` 未超过双侧 5% 临界值时，`forward_factor=1.0`、`M1=M0`（并保留 `beta/t/r2/n_years` 供界面展示）。该修改会改变 M1 与前瞻因子，M0、迁徙率、历史均值、披露对比等字段仍与老版本一致（由 `tests/golden.json` 的 legacy M0 哈希校验）；
3. 保留老版本 2021 年无历史迁徙对时的 0 基线行为。

## 已知限制（诚实版）

- 这是本地工具，不是多用户服务：没有账号体系，服务只绑定 `127.0.0.1`，请勿直接暴露到公网。工作区 AI 抽取质量取决于所配置模型；本地已验证 `Qwen4-35B-A3B-SC117-NVFP4` 可正确跨文件抽取示例工作区。Windows 包已内置 llama.cpp CPU 预编译引擎（见「内置本地模型」），Linux 包未内置；也可以在设置中配置任意外部 OpenAI 兼容接口。
- PDF 文本层解析依赖系统 `pdftotext`，扫描/无文本层 PDF 的页面渲染依赖系统 `pdftoppm`；图片降采样依赖 `pillow`（已列入 requirements.txt）。没有这些命令/依赖时会给出可读错误或提示改用文本片段。
- 视觉通道的上限：扫描 PDF 只渲染前 4 页，每次最多 8 张图，单图上传上限 12MB，发送前最长边不超过 1600px，整次图像原始字节总上限 16MB；超出部分进入未解决片段。视觉模型对密集年报表格的识别仍可能出错，必须依赖来源引用、本地校验与人工确认。
- 工作区候选记录需人工确认；规则兜底只可靠处理结构化表格片段，复杂文字标注应配置 AI 或改用单表映射。
- Windows 内置 llama.cpp 为 CPU 预编译版，加载大模型较慢且推理速度取决于 CPU；模型文件不随安装包分发，需要用户自行导入合法来源的 `.gguf`。该内置引擎目前仅在 Windows 构建中打包，Linux 绿色版未包含。
- Windows exe 未做代码签名，SmartScreen/杀毒误报需要用户手动放行；企业内分发建议自签名或做代码签名。
- Word 报告优先用 `python-docx` 生成；没装时自动切换到内置纯标准库 OOXML 生成器（已验证 Word/LibreOffice/pandoc 可打开），不会再出现「Word 报告未生成」。PPT 报告依赖 `python-pptx`；官方 Windows 构建已包含 `python-docx` 与 `python-pptx`。
- 判分参考数据仅覆盖研究样本 35 家公司（2021–2026H1）；其他公司只能走自身多年迁徙/行业回退，或使用表内自带披露值对比。`data/判分参考_公司披露值.csv` 来自公开年报、随仓库公开用于对比，不是保密文件；A/B 隔离是代码契约而非操作系统隔离。严格盲测可用环境变量 `ECL_ANSWER_KEY` 指向仓库外文件。
- 2021 年没有可用的前一年迁徙对，按老版本口径迁徙率全 0（ECL 仅来自 5年以上/3年以上吸收档）；这是为严格回归保留的历史行为，不建议用 2021 单年做模型优劣结论。
- 前瞻因子 OLS 年度样本只有 3–5 个，斜率 |t| 未超过双侧 5% 临界值（或样本不足 3 个）时按规则回退 1.0；界面的节点详情会展示 beta/t/R² 与回退状态，模型局限详见 [docs/优化建议.md](docs/优化建议.md)。

## 研究结论（本项目方法背景与当前可复现实测）

- 样本：35 家工程机械行业公司、198 份年报/半年报；判分参考值来源为年报自披露坏账准备/综合计提率。
- 当前仓库内置回测（`core/backtest.py`，默认 2022–2025）：135 条输入记录得到 124 条匹配披露值的结果；**M0 MAE 4.82pp**，行业均值基准 MAE **6.52pp**（同年行业披露均值采用留一法剔除被预测公司自身披露值后再做预测的朴素基线，公式 `|行业均值-公司披露|`），M0 与披露值相关系数 **0.88**（分年度 0.81–0.93）。迁徙率向行业收缩的对照 M0 MAE 3.78pp，Huber 稳健对照 M1 MAE 4.77pp，仅作方法对照。历史核销率为流量口径，与披露综合计提率（存量）不可直接相减，不计算历史均值基准 MAE。前瞻因子只使用严格先验训练对（s+1 ≤ T-1，不含评估年度 T 核销标签），归一化基准 ybar 也仅用 s ≤ T-1 已实现年度，并按公司代码对齐分子分母，默认样本因先验年度对不足/不显著全部回退 1.0。
- 前瞻因子按严格先验口径与显著性门槛执行：训练对 `s+1 ≤ T-1`、归一化基准 `ybar` 仅用 `s ≤ T-1` 已实现年度、按公司代码对齐分子分母；默认样本 124 条中 0 条显著、124 条回退 1.0（91 条先验年度对不足、33 条斜率不显著），因此当前 **M1=M0**；不把未出现的前瞻改善当作结论。
- 旧研究文档中未随仓库附脚本/数据、且与当前 `backtest.py` 不可比的历史数字已从对外材料移除，不作为当前结论引用。
- 因此产品把 M0/M1/历史均值/行业均值并列展示，定位为**辅助复核与差异定位工具**，不宣称替代公司财务判断。

## 构建绿色版（Windows / Linux）

GitHub Actions 在每次 push / PR 时自动跑测试；测试通过后分别由 `windows-latest`（PyInstaller onedir + Inno Setup 安装包）和 `ubuntu-latest`（PyInstaller onedir + tar.gz）构建，并上传 artifact；推送 `v*` tag 时自动把 Windows 绿色 zip、Windows 安装包和 Linux 包发布到同一个 GitHub Release。

本地 Windows 构建：

```powershell
pip install -r requirements.txt pyinstaller
pyinstaller --noconfirm --clean ECL-Agent.spec
python scripts/package.py
# 产物：dist\ECL-Agent-windows-x64.zip
# 安装包（需 Inno Setup 6）：ISCC.exe installer\ecl-agent.iss → dist\ECL-Agent-Setup-3.5.0.exe
```

本地 Linux 构建：

```bash
python -m pip install -r requirements.txt pyinstaller
pyinstaller --noconfirm --clean ECL-Agent.spec
python scripts/package_linux.py
# 产物：dist/ECL-Agent-linux-x64.tar.gz
```

构建说明：不包含 Langflow / LangChain；PyInstaller 关闭 UPX 以降低误报；`datas` 把 `web/data/docs` 打进 `_internal`，同级的 `outputs/` 与 `logs/` 为可写工作目录。Linux 包内附带 `启动.sh`，并保留可执行权限。

## License

MIT License，见 [LICENSE](LICENSE)。`data/` 下的研究数据来自公开年报，仅用于研究与演示。
