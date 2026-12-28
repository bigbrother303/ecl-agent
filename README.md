# ECL Agent · 应收账款预期信用损失三 Agent 计量台

本地桌面式应用：导入 Excel/CSV 应收账款账龄表，由 AI 或内置规则识别表头与口径，三 Agent 流水线执行盲算，并生成 Excel / Word / PPT / Markdown 交付物与复核工单。双击 Windows exe 即可运行；纯本地计算，不包含 Langflow，也不依赖预置固定模板。

![首页](docs/screenshots/01-home.png)

## 它能做什么

- **任意表格读入**：`.xlsx / .xlsm / .xls / .csv`，支持多 sheet、前置标题行、多级表头、合并/说明行、`万元/千元/元/百万元/亿元` 单位、`2024` / `2024年` / `2024-12-31` / `2024H1` 等年份写法、百分比/小数计提率。
- **AI 智能识表（可选）**：兼容任意 OpenAI 接口（Base URL + API Key + 模型名，内置 DeepSeek / OpenAI / Ollama 预设）。没配置 Key 时自动退回内置规则；AI 失败也自动回退规则，不会让程序卡死。
- **可手动修正的字段映射**：左侧 14 个标准字段逐列下拉选择，实时显示列样例；修改后点击「按当前映射重新解析」，预览与有效性检查立即更新，也支持为表头不规范的表格从零建立映射。
- **真实三 Agent 流水线 + 实时画布**：Agent A 校验勾稽 → Agent B 盲算 M0/M1（不读披露答案）→ Agent C 判卷对比 → 生成交付物。画布节点、连线标签、进度脉冲由真实 SSE 事件驱动；点击任意节点可查看输入、公式、逐家明细与口径。
- **交付物**：`outputs/` 下生成 Excel 对比底稿（含复核工单 sheet）、Word 报告、PPT 汇报、Markdown 摘要；差异 > 3pp 自动列复核工单；结果支持网页下载、历史记录回看。
- **桌面启动**：`ECL计量Agent.exe`（onedir 绿色版）自动选空闲端口（8765–8785）、已启动则直接打开浏览器；服务只监听 `127.0.0.1`。

![字段映射](docs/screenshots/02-prepare.png)

![流水线画布与结果](docs/screenshots/03-workbench.png)

![节点详情抽屉](docs/screenshots/04-drawer.png)

## 快速开始

### 方式一：Windows（推荐）

- **安装版（推荐）**：到 [Releases](https://github.com/bigbrother303/ecl-agent/releases) 下载并双击 **`ECL-Agent-Setup-2.0.3.exe`**，按向导安装（无需管理员权限）；完成后自动创建桌面与开始菜单快捷方式，并启动 `ECL计量Agent.exe`。
- **绿色版**：下载 **`ECL-Agent-windows-x64.zip`**，解压后双击 `ECL计量Agent.exe` 即可（免安装，便于放到 U 盘或共享目录）。
1. 启动后会打开本地页面 `http://127.0.0.1:8765`。
2. 将 Excel/CSV 文件拖入页面，或点击「载入示例数据」。

> 未签名 exe 首次运行时可能出现 SmartScreen 或安全软件提示，选择「仍要运行」即可。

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

- API Key 只写入本机工作目录的 `ecl_agent_config.json`（已在 `.gitignore` 中），不会入库、不会随仓库分发；界面/接口返回不回显 Key。
- 点「测试连接」会请求一次模型接口确认可用；不填 Key 时页面显示「内置规则识表」，所有功能仍可用。

## 使用流程

1. **拖入表格 / 示例数据**：后端自动读 sheet、猜表头行、识别单位和字段；页面显示「已识别 N 行、跳过 M 行」与逐字段来源。
2. **检查映射**：左侧可改 sheet、表头行、金额单位、默认年份、14 个字段对应列（含 `3年以上合并` 档）；右侧预览标准化后的数据与缺失项提示。必需项 = 应收账款合计 + 六档齐全（或 1年以内/1-2年/2-3年/3年以上合并四档）。
3. **开始计量**：画布实时展示 A→B→C→交付物 的状态与数据流；完成后出现结果表、统计卡片、提示与下载按钮。
4. **查看/下载**：点节点看明细；或点「打开输出文件夹」直接拿到 `outputs/` 下的文件。

### 任意表怎么被读懂（两套机制 + 人工兜底）

- **AI 语义映射**：把每个 sheet 前 12 行原始网格 + 列统计发给你配置的模型，要求返回严格的 JSON 映射（sheet/表头行/单位/字段列/跳过行）。对不支持的 `response_format` 服务自动去掉该参数重试一次；AI 结果缺必需字段时自动回退规则。
- **内置规则兜底**：中英文表头正则（含账龄、应收账款合计、披露计提率、实际核销、代码/名称/年份）、单位词识别、合计行识别、多 sheet 打分选表；不联网也能处理常见中英文报表。
- **手动映射**：完全看不出含义的列名，在左侧下拉指定即可，无需重传文件。

## 三 Agent 与数据隔离

```
用户表格 ──► Agent A 读入校验 ──► Agent B 盲算 M0/M1 ──► [盲算锁定] ──► Agent C 判卷对比 ──► 交付物
             结构/勾稽/口径        仅用账龄+历史迁徙/宏观      才读取判分答案库(35家公司)       Excel/Word/PPT/MD/工单
```

- **Agent A/B 不读取公司披露率与判分答案**；Agent C 在盲算锁定后才读答案库做对比。代码层面 A/B 结果里不含 `disclosed_rate`、`actual_writeoff` 字段（有测试断言）。
- 若拖入的公司不在 35 家判分答案库中：
  - 若表内自带**多年六档账龄**，可用自身相邻年度迁徙率；
  - 否则按历史库同档位中位数（行业回退）计算，并在结果里给出提示；
  - 若表内自带「披露计提率 / 本期核销」列，Agent C 会用**表内自带值**做对比，并标注「表内自带」，与判分答案库来源区分。
- 若上传的行与历史库同公司同年，以用户上传为准（可做假设情景覆盖）。

## 目录结构

```
ecl-agent/
├─ app/
│  ├─ desktop.py        桌面启动入口（自动端口、打开浏览器、错误弹窗/日志）
│  └─ server.py         本地 HTTP 服务（127.0.0.1，静态页面 + API + SSE）
├─ core/
│  ├─ pipeline.py       A→B→C 流水线、字段标准化、事件回调
│  ├─ smart_ingest.py   任意 Excel/CSV 读取、规则/AI 映射、单位/年份/比率解析
│  ├─ ecl_core_std.py   纯 Python 计算内核（OLS、损失率、中位数）
│  └─ report_gen.py     Excel/Word/PPT/Markdown/复核工单
├─ web/                 index.html / style.css / app.js（无前端框架、无外部 CDN）
├─ data/                35 家历史账龄库、核销标签、宏观时序、判分答案库、输入模板
├─ docs/                方法契约、汇报稿、测试记录、优化建议、截图
├─ tests/               pytest 自动化测试 + 老版本回归金标准 golden.json
├─ scripts/package.py   Windows 绿色 zip 打包
├─ ECL-Agent.spec       PyInstaller onedir 构建配置
└─ .github/workflows/build.yml   测试 + Windows exe 构建 + 冒烟测试 + artifact
```

## 测试与验证

```bash
pytest -q     # 53 passed
```

覆盖：老版本数值回归（模板 4 行 + 历史 163 个数字年份行，逐字段与老版本一致，金标准哈希见 `tests/golden.json`）、2026H1 半年报年份、非标准中文表头/英文表头/合并档/元与万元/CSV 编码、手动映射、AI mock 请求与重试/回退、文件上传与路径穿越/跨站拦截、SSE 流水线事件顺序、下载与历史、报告与工单、桌面端口辅助。详见 [docs/测试与验证记录.md](docs/测试与验证记录.md)。

**强调**：算法/公式未改动；只增加了输入标准化与进度回调。唯一与老版本的行为差异是修复了老版本遇到 `2026H1` 时 `int('2026H1')` 崩溃的问题（老版本对 2021 年无历史迁徙对的 0 基线行为按原样保留）。

## 已知限制（诚实版）

- 这是本地工具，不是多用户服务：没有账号体系，服务只绑定 `127.0.0.1`，请勿直接暴露到公网。
- Windows exe 未做代码签名，SmartScreen/杀毒误报需要用户手动放行；企业内分发建议自签名或做代码签名。
- Word 报告优先用 `python-docx` 生成；没装时自动切换到内置纯标准库 OOXML 生成器（已验证 Word/LibreOffice/pandoc 可打开），不会再出现「Word 报告未生成」。PPT 报告依赖 `python-pptx`；官方 Windows 构建已包含 `python-docx` 与 `python-pptx`。
- 判分答案库仅覆盖研究样本 35 家公司（2021–2026H1）；其他公司只能走自身多年迁徙/行业回退，或使用表内自带披露值对比。
- 2021 年没有可用的前一年迁徙对，按老版本口径迁徙率全 0（ECL 仅来自 5年以上/3年以上吸收档）；这是为严格回归保留的历史行为，不建议用 2021 单年做模型优劣结论。
- 前瞻因子 OLS 只有 3 个年度点，统计不显著时回退为 1.0；模型局限详见 [docs/优化建议.md](docs/优化建议.md)。

## 研究结论（本项目方法背景）

- 样本：35 家工程机械行业公司、198 份年报/半年报；判分答案库来源为年报自披露坏账准备/综合计提率。
- 盲算回测：盲算 M0 与公司自披露综合计提率的截面相关性 0.83–0.94；公平增量回测中 MAE 从 0.407pp 降至 0.319pp（−21.7%），逐公司改善比例 44.9%，宏观前瞻因子显著性不足。
- 因此产品把 M0/M1/历史均值/行业均值并列展示，定位为**辅助复核与差异定位工具**，不宣称替代公司财务判断。

## 构建绿色版（Windows / Linux）

GitHub Actions 在每次 push / PR 时自动跑测试；测试通过后分别由 `windows-latest`（PyInstaller onedir + Inno Setup 安装包）和 `ubuntu-latest`（PyInstaller onedir + tar.gz）构建，并上传 artifact；推送 `v*` tag 时自动把 Windows 绿色 zip、Windows 安装包和 Linux 包发布到同一个 GitHub Release。

本地 Windows 构建：

```powershell
pip install -r requirements.txt pyinstaller
pyinstaller --noconfirm --clean ECL-Agent.spec
python scripts/package.py
# 产物：dist\ECL-Agent-windows-x64.zip
# 安装包（需 Inno Setup 6）：ISCC.exe installer\ecl-agent.iss → dist\ECL-Agent-Setup-2.0.3.exe
```

本地 Linux 构建：

```bash
python -m pip install -r requirements.txt pyinstaller
pyinstaller --noconfirm --clean ECL-Agent.spec
python scripts/package_linux.py
# 产物：dist/ECL-Agent-linux-x64.tar.gz
```

构建说明：不包含 Langflow / LangChain；PyInstaller 关闭 UPX 以降低误报；`datas` 把 `web/data/docs` 打进 `_internal`，同级的 `outputs/` 与 `logs/` 为可写工作目录。Linux 包内附带 `启动.sh`，并保留可执行权限。
