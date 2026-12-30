# Agent 职责、提示词与数据契约（本地实现）

> 适用版本：当前仓库 `app/server.py`、`core/pipeline.py`、`core/smart_ingest.py`、`core/report_gen.py`、`core/ecl_core_std.py`。
> 本文只描述仓库中真实存在的实现与文件，不再引用旧项目脚本。

## 0. 先明确“三个 Agent”的含义

本项目的 **Agent A / B / C 是三个确定性的程序角色（代码阶段）**，不是三个带工具权限的 LLM：

- **LLM 只在导入阶段使用**：`core/smart_ingest.py` 的 `ai_map()` 把工作表预览发给用户配置的 OpenAI 兼容接口，由模型返回字段映射 JSON；不发送工具定义，不执行模型返回的代码/命令；未配置或失败时回退内置规则。
- **Agent A（校验）**：`core/pipeline.py: agent_a_validate()`。
- **Agent B（盲算）**：`core/pipeline.py: agent_b_compute()`，只使用账龄、历史迁徙、历史核销标签与宏观时序；不读取判分参考数据。
- **Agent C（判卷与报告）**：`core/pipeline.py: agent_c_judge()` 与 `core/report_gen.py: generate_reports()`；盲算完成并锁定后才读取 `data/判分参考_公司披露值.csv`（可用环境变量 `ECL_ANSWER_KEY` 指向仓库外文件），或在用户表格自带披露率列时使用表内自带值（`disclosed_source='input'`）。

数据流：

```
用户 Excel/CSV
  -> core/smart_ingest.py（可选 LLM/规则/手动字段映射 + 单位/年份/计提率口径解析）
  -> Agent A 校验（必需字段、账龄完整性、勾稽容差 ±2 千元）
  -> Agent B 盲算（历史迁徙率/自身迁徙率 -> h -> M0；OLS 前瞻因子 -> M1）
  -> Agent C 判卷（答案库或表内自带披露值、行业平均、差异与 3pp 复核工单）
  -> core/report_gen.py（Excel / Word / PPT / Markdown）
```

## 0.1 证据工作区（主入口，v3.0.0）

- 入口：`core/workspace.py`；文档读取支持 `.xlsx/.xlsm/.xls/.csv/.txt/.md/.json/.pdf/.png/.jpg/.jpeg/.webp`（文本层 PDF 用 `pdftotext`；扫描/无文本层 PDF 用 `pdftoppm` 渲染前 4 页为 PNG；图片直接作为视觉输入）。
- 视觉通道：若工作区含图片或扫描 PDF 页面，`_chat` 会构造 OpenAI 兼容多模态消息（`content` 为 `[{type:text}, {type:image_url, image_url.url:"data:image/png;base64,..."}]`）；每次最多 8 张图，单图上限约 12MB，PDF 最多渲染 4 页。模型需支持 `image_url` 视觉输入；纯文本模型会失败并回退规则/提示。文本层 PDF 优先走文本提取。
- AI 权限：读取当前工作区上传的全部文档、跨文件归并公司-年份、按契约输出候选记录；候选必须带 `source_file/source_locator/evidence_quote/confidence`；不访问工作区外路径，不执行代码或系统命令。AI 不直接写正式底稿，候选记录 `confirmed=False`，用户确认后才可用。
- 本地校验：来源文件必须属于当前工作区；金额按记录 `unit` 统一换算为千元；计提率按 `rate_unit`（`auto/decimal/percent`）归一为小数；六档/四档勾稽容差 ±2 千元；校验不通过或来源缺失标记 `needs_review`。
- 在线修正：单条候选记录可编辑字段（金额按千元、计提率按小数）后重新校验，确认状态会重置；也可删除单条候选记录。
- 运行：确认后的记录组成标准 DataFrame，经 `prefer_input=True` 进入 A/B/C；C 阶段优先使用输入/证据底稿提供的披露值与核销额（`disclosed_source='input'`）。
- 报告附录：工作区运行会把已确认证据来源（文件/定位/摘录/置信度）写入 Excel「证据来源」sheet、Word 附录与 Markdown 证据来源附录。
- 规则兜底：无 AI 时表格片段走 `smart_ingest` 规则抽取；文字/PDF 片段仅支持简单字段式文本，复杂文档需配置 AI。

## 1. 可选 AI 识表契约（`core/smart_ingest.py`）

`ai_map()` 请求体只包含：`model`、`temperature=0`、`messages`（系统提示 + 工作表预览 JSON）；服务不支持 `response_format` 时去掉该参数重试一次。

发给模型的工作表预览包含：sheet 名、行列数、每列表头猜测、最多前 12 行（单元格截断到 36 字）、列统计。不发送：本地文件路径、环境变量、配置文件、API Key、判分参考数据。

模型返回 JSON 被严格限制为：

- `sheet`：工作簿中的 sheet 名（不存在时按名称模糊匹配/回退）；
- `header_row`：表头行（1-based）；
- `unit`：金额单位（`元/千元/万元/百万元/亿元`）；
- `rate_unit`：可选，计提率写法（`auto/decimal/percent`）；AI 提示词不强制要求返回，缺省为 `auto`，可在界面手动选择；
- `columns`：仅允许 `code/name/year/ar_total/age_1y/age_1_2y/age_2_3y/age_3_4y/age_4_5y/age_5py/age_3py_merged/disclosed_comp_rate/actual_writeoff/prov_total` 等白名单字段；未知字段与 null 被忽略；
- `default_year`、`skip_row_patterns`、`confidence`、`notes`。

解析结果必须先在界面映射面板可见，用户点击「开始计量」后才运行流水线。模型输出异常时回退内置规则或提示手动映射。

## 2. Agent A：输入校验（确定性）

入口：`agent_a_validate(df)`。

- 必需：`ar_total`（正数）、`year`（可解析出 4 位年份）、六档齐全或 `age_3py_merged` 四档齐全；
- 六档勾稽：`|sum(age_*) - ar_total| <= 2.0` 千元；四档：`|age_1y+age_1_2y+age_2_3y+age_3py_merged - ar_total| <= 2.0`；
- 异常行写入 `errors`，行号优先使用 `_src_row`（原表实际行号）。

## 3. Agent B：盲算与前瞻因子（确定性）

入口：`agent_b_compute(rows, hist, labels, macro)`。

- 迁徙率：全样本/行业各档中位数（`<=T` 的历史年度对，严格不使用未来数据）；新公司若输入表含自身多年六档数据，可优先使用自身相邻年度迁徙率；
- 历史损失率：`compute_loss_rates(m, 1.0)` -> `h`；`M0 = sum(余额_j * h_j) / ar_total`；
- 前瞻因子：用 `s in [2021, T-1]` 的宏观景气 `Z_s` 与 `w_{s+1}/ar_s` 做 OLS；归一化基准 `ybar` 只用 `s <= T-1` 的已实现年度，不使用评估年度 `T` 的核销标签；
  - 年度样本对 `< 3`、`T` 不在宏观时序中或缺少当期宏观 Z -> 因子 `1.0`（`fallback_reason` 标记原因）；
  - 否则计算双侧 5% t 临界值（按自由度 `df = n - 2` 查表，大自由度使用保守临界值）；若 `|t| < 临界值` -> `forward_factor = 1.0`（`forward_significant=false`，`forward_fallback='not_significant'`），仍保留 `beta/t/r2/n_years` 供界面与报告展示；
  - 仅当斜率显著时：`factor = min(2.0, max(0.5, yhat_T / ybar))`；
  - `M1 = M0 * forward_factor`；
- 结果缓存：迁徙率按 `(公司, T)`、前瞻因子按年度 `T`、历史均值按 `(公司, T)` 缓存，避免每行重算全量历史。

## 4. Agent C：判卷与报告（确定性）

入口：`agent_c_judge(results, answer_key, fallback)`。

- 先完成 B 阶段，C 才加载判分参考数据；
- 优先匹配 `data/判分参考_公司披露值.csv`（或 `ECL_ANSWER_KEY` 指定的文件）中的 `disclosed_comp_rate`、`actual_writeoff`、`prov_page`；
- 未收录时，若输入表自带 `disclosed_comp_rate`/`actual_writeoff`，使用输入值并标记 `disclosed_source='input'`；
- 行业平均 = 同年判分参考数据中 `disclosed_comp_rate` 的留一法均值（剔除被预测公司自身的披露值）；
- 差异绝对值 > 3 个百分点进入复核工单；
- **数据可见性说明**：`判分参考_公司披露值.csv` 来自公开年报，随仓库公开提供用于对比演示，不是加密秘密；A/B 的隔离是代码执行顺序与字段契约（B 不使用当期披露率，C 才加载判分参考文件），不是操作系统级隔离。严格盲测时请用 `ECL_ANSWER_KEY` 指向不在被测环境可读路径的文件。

## 5. 计提率写法（避免 0.85 的歧义）

`core/smart_ingest.py: _rate_to_decimal(v, mode)`：

| 输入 | `auto`（默认） | `decimal`（小数） | `percent`（百分数） |
|---|---|---|---|
| `12.5%` / `0.85%` | 0.125 / 0.0085 | 0.125 / 0.0085 | 0.125 / 0.0085 |
| `0.85` | 0.85（=85%） | 0.85（=85%） | 0.0085（=0.85%） |
| `20` | 0.20（20%） | 20（=2000%，不推荐） | 0.20（20%） |

带 `%` 的值始终只除一次。界面映射面板的「计提率写法」可在 auto/decimal/percent 间选择；修改后点击「按当前映射重新解析」。

## 6. 本地演示步骤（当前真实可用）

1. `python -m pytest -q`（测试见 `tests/`，数值金标准见 `tests/golden.json`）；
2. `python app/desktop.py` 启动本地服务并打开浏览器（或使用 Windows 安装版 / Linux 绿色版）；
3. 默认进入「证据工作区」：点击「载入示例工作区」->「AI 抽取候选底稿」（页面 SSE 显示进度）-> 核对候选记录（可编辑/删除）-> 确认 ->「用已确认底稿开始计量」；
4. 质检/对比：点击 Agent B 节点查看 beta/t/R² 与前瞻因子回退原因；下载 Excel/Word/PPT/Markdown（含证据来源附录）；输出文件位于工作目录 `outputs/`；
5. 切换到「回测实验室」运行 2022–2025 回测，查看当前口径与替代模型对照，并导出 Excel/Markdown；
6. 辅助入口「单表映射」：点击「载入示例数据」或上传任意账龄表，检查映射/计提率写法后运行。


## 7. 内置 llama.cpp 本地模型（Windows，v3.2.0）

- 随包引擎：`_internal/llama/llama-server.exe`（llama.cpp 稳定版对应 Windows x64 CPU 预编译包，由 `scripts/fetch_llama_cpp.py` 在构建时拉取，版本记录在 `llama/VERSION.json`）。
- 模型管理：`core/local_llm.py`；用户通过 `POST /api/models/import` 把 `.gguf` 流式导入工作区 `models/`；模型只能来自该目录。
- 启动：`POST /api/local-llm/start {model, ctx_size?}` 以参数列表启动 `llama-server -m <model> --host 127.0.0.1 --port <free> -c <ctx> --alias <stem>`，轮询 `/health`/`/v1/models`；`POST /api/local-llm/stop` 终止进程。
- 配置切换：启动时保存原 AI 配置并切换到 `http://127.0.0.1:<port>/v1`（占位 Key `local-llama`，模型别名 `<stem>`）；停止且当前配置仍指向本地服务时恢复原配置；状态文件在工作区 `models/local_llm.json`，日志在 `logs/llama-server.log`。
- 边界：不执行 shell、不允许任意路径二进制/模型、只监听 127.0.0.1；Linux 构建不包含 Windows exe；开发/测试可用 `ECL_LLAMA_SERVER` 指向假服务二进制。


## 8. AI 复核意见层（v3.3.0）

- 入口：`core/advice.py`，API `POST /api/advice/run {job_id?}`；输入为最近一次已完成流水线的结果（或指定 job 的最终结果）与 `meta.evidence` 证据来源。
- 输出结构：`summary / findings[{company,year,severity,title,detail,evidence_refs}] / review_questions / suggested_actions / limitations / mode / ai_error / disclaimer`。
- 规则：只能引用输入中已有数字与事实，不得编造或修改数字；findings 需带证据引用；若配置 AI（OpenAI 兼容接口），用系统提示词约束 JSON 输出；未配置或调用失败时回退确定性规则意见并记录 `ai_error`。
- 文件：生成 `outputs/AI复核意见_<ts>.md`，页面提供下载；意见是辅助复核材料，不改变计算/报告中的数字，不替代财务复核判断。
- 安全：发送给模型的内容只包括结果摘要、前 40 条差异样本、错误列表与证据来源摘录；不包含 API Key、本地路径、判分参考文件全文。
- 前端：结果页新增「AI 复核意见」区域，按钮生成并渲染摘要、复核发现、问题、建议、局限与下载链接；未配置 AI 时按钮标注「规则兜底」。
