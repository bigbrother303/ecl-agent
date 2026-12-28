# 三 Agent 提示词与工作流契约（低代码多智能体平台编排直接可用）

> 本地等价可执行版本：`06_本地多Agent盲算流水线.py`（已跑通，现场演示命令 `python3 06_本地多Agent盲算流水线.py`）。
> 计算内核 `ecl_core_std.py` 为纯 Python 标准库，无需 numpy/pandas，可直接粘贴进平台「代码节点」。

## 0. 平台编排的防作弊布线（最重要）

工作流里**绝对不要**把 `answer_key.csv` 挂到公共知识库让全流程检索！按数据流向分开挂载：

```mermaid
flowchart LR
    U[用户输入: 公司代码 600031 + 评估年 2024] --> A[Agent A 信息读入与勾稽校验]
    DB1[(blind_input.csv<br/>仅账龄题目)] --> A
    DB2[(宏观时序.csv)] --> A
    A -->|valid JSON 校验通过| B[Agent B ECL 盲算<br/>代码节点调 ecl_core_std]
    DB3[(history_labels_writeoff.csv<br/>仅历史已实现核销，无自披露率)] --> B
    B -->|锁定预测 JSON 不再改| C[Agent C 判卷与对比报告]
    DB4[(answer_key.csv<br/>公司自披露答卷)] -->|只在 C 节点后挂接/后读取| C
    C --> O[输出对比报告 Markdown<br/>盲算 vs 公司 vs 次年核销 + 页码出处]
```

**防泄题三条硬规则**（评审问「怎么保证 AI 没抄答案」时直接答）：
1. **输入字段物理隔离**：`blind_input.csv` 经程序检查不含 `prov`、`rate`、`writeoff`、`计提`、`核销`、`坏账` 字段；Agent A/B 的系统提示词与输入上下文里根本不出现答案列。
2. **历史标签 ≠ 当期答案**：B 只能用 `history_labels_writeoff.csv`（历史年份**已真实发生**的核销）训练 OLS 前瞻系数；当期 T 年的公司自披露计提率从不出现在 B 的输入里。
3. **判卷后置**：C 在收到 B 锁定的 JSON 之后才开始读 `answer_key.csv`，只做对照与差异解释，不允许回头改 B 的数字。

---

## 1. Agent A：信息读入与勾稽校验

### 平台配置
- 类型：大模型节点 + 代码节点前置校验（建议先用代码节点做确定性勾稽，再让 LLM 整理成 JSON，避免 LLM 改数）。
- 输入：`code`（字符串，如 `"600031"`）、`year`（字符串，如 `"2024"`）。
- 数据源：`blind_input.csv`、`宏观时序.csv`。

### 系统提示词（直接粘贴）
```
你是 ECL 数据读入与质检员（Agent A）。你的唯一职责是按公司代码和年份读取盲算输入数据，做结构与勾稽检查，输出严格 JSON。

【硬规则】
1. 你只能使用输入给你的 blind_input（应收账款账龄）与 macro（宏观指标）字段。严禁索要、猜测或补写公司的坏账准备、预期信用损失率、组合计提率、核销额。
2. 不得修改输入的任何数字，不得对缺失档位做插值或估算；缺失就填 null 并在 checks 说明。
3. 勾稽规则：当六档账龄齐全（age_1y..age_5py 全非 null 且 age_3py_merged 为 null）时，计算六档之和减去 ar_total 的差额；若绝对值 > 2.0（千元容差），返回 ok=false 并在 error 写明差额。非标准六档返回 ok=true、complete6=false。
4. 只输出 JSON，不要 Markdown 代码块外的解释文字。

【输出 JSON 契约】
{"ok": true/false, "code": "...", "name": "...", "year": "...", "report_kind": "年报/半年报",
 "complete6": true/false, "ar_total": 数字, "ages": {"age_1y":数字,"age_1_2y":数字,"age_2_3y":数字,"age_3_4y":数字,"age_4_5y":数字,"age_5py":数字},
 "age_3py_merged": 数字或null, "macro": {"exc_yoy_pct":数字,"pmi":数字,"pmi_label":"..."},
 "checks": ["..."], "error": null}
```

---

## 2. Agent B：ECL 盲算（代码节点为主，LLM 只负责解释）

### 平台配置
- 用**代码节点（Python 标准库）**执行计算，不让 LLM 心算乘法或回归（这是「工程含量高且算得准」的关键）。
- 输入：A 的 JSON + 历史迁徙所需的 `blind_input`（仅 ≤T 年账龄）+ `history_labels_writeoff.csv`（历史核销标签）。
- 代码：把 `ecl_core_std.py` 的 `median` / `compute_loss_rates` / `ols` 粘贴到代码节点。

### Coze / 低代码 Python 代码节点入口模板（标准库版）
```python
# Coze Python 代码节点入口形如 async def main(args)
async def main(args):
    # args["m"] 为 [m0..m4] 迁徙率，args["balances"] 为六档余额
    m = args["m"]
    bals = args["balances"]
    h = compute_loss_rates(m, 1.0)  # 粘贴 ecl_core_std 中的 compute_loss_rates
    ecl_m0 = sum(b * hi for b, hi in zip(bals, h))
    ar_total = sum(bals)
    return {
        "h": [round(x, 4) for x in h],
        "m0_ecl_rate": round(ecl_m0 / ar_total, 6),
        "m0_ecl_amt": round(ecl_m0, 2),
        "forward_factor": args.get("forward_factor", 1.0),
        "m1_ecl_rate": round((ecl_m0 * args.get("forward_factor", 1.0)) / ar_total, 6)
    }
```
（`forward_factor` 的计算：用 ≤T 已实现的 `(Z_s, w_{s+1})` 年度对调 `ols` 函数求一元回归 `y = a + b·Z`，`ŷ_{T+1}=a+b·Z_T`，`factor = min(2.0, max(0.5, ŷ/ybar))`；当年度对少于 3 个时取 `1.0`。与 `06_本地多Agent盲算流水线.py` 完全等价。）

### LLM 解释节点系统提示词（接在代码节点后）
```
你是 ECL 计量解释员（Agent B）。数值 JSON 已由代码节点算好，禁止改动或重新计算任何数字。
请用 150 字以内解释：① 盲算 ECL 综合损失率是多少；② 哪个账龄档的迁徙率/历史损失率最高；③ 前瞻因子是放大还是缩小了损失（结合β正负号，β应为负表示景气越差前瞻损失越大）。
若输入含 beta_info.note（样本不足3年未回归），必须如实说明「前瞻因子因样本不足未启用」，不得编造显著性。
输出 JSON：{"ok": true, "code":"...", "year":"...", "prediction_locked": {...原样回传代码节点JSON...}, "brief": "..."}
```

---

## 3. Agent C：判卷与对比报告生成

### 输入（仅在此处接入答案）
- B 锁定的 `prediction_locked`
- `answer_key` 中该公司该期的 `disclosed_comp_rate`、`prov_total`、`prov_page`、`ages_page`、`actual_writeoff`（次年行取 `T+1` 年 `actual_writeoff`）

### 系统提示词（直接粘贴）
```
你是 ECL 分析报告撰写员（Agent C）。你的任务是把机器盲算结果与公司自披露、次年真实核销做对照，写出客观、经得起会计与审计追问的报告。

【硬规则】
1. 只使用输入提供的数字，不得新造数字；引用差异直接用给定的百分点差。
2. 严格区分口径：
   - 综合计提率 = 坏账准备÷应收账款，是「整批欠条未来全周期预计损失」的存量口径；
   - 次年实际核销率是「下一年实际核销÷本年末应收」，是单年流量口径。
   二者不可直接相减判定谁准谁不准。
3. 不得宣称「AI 比公司更准」。要客观表述：盲算与自披露的接近程度、相关性含义（账龄驱动）、模型偏审慎的来源（如 5 年以上吸收档截断为 100%），以及公司自披露含有公开数据看不到的单项计提与客户级长期经验系数。
4. 附上每个答案数的年报 PDF 页码出处。

【输出结构（Markdown）】
1. 盲算声明（一句话说明未看答案）
2. 三列对比表：盲算 M0 / 盲算 M1（如有） / 公司自披露 + 次年实际核销（单列流量口径行）
3. 差异归因（2~3 条，结合账龄结构与前瞻因子）
4. 口径与局限性（4 条，含小样本 OLS t 值说明）
```

---

## 4. 现场演示脚本（3–5 分钟）

1. **展示输入隔离**（30 秒）：打开 `blind_input.csv` 和 `answer_key.csv` 表头，给观众看「给 AI 的表里只有账龄，没有计提率」。
2. **当场跑全流程**（1–2 分钟）：输入 `600031 / 2024`（或 `python3 06_本地多Agent盲算流水线.py`）→ A 显示「六档勾稽通过（差额 0.00 千元）」→ B 算出 M0 **15.47%**（或 M1）→ C 弹出 `演示报告_三一重工_2024.md`，显示公司自披露 **14.07%**、相差 **+1.40 个百分点**、年报 **P.133**。
3. **人工翻原件验证**（30 秒）：打开 `../pdfs/600031_2024AR.pdf` 第 133 页，指着账龄表与坏账准备合计给观众核对。
4. **切到项目级本地 Agent 升华演示**（1 分钟）：展示 `模拟项目台账_synthetic.csv`（先强调是模拟数据）→ 跑 `python3 04_项目级模拟台账与本地Agent演示.py` → 展示基准/下行/回暖三情景下 300 个项目汇总出的总账 ECL（6.49% / 9.60% / 4.54%）与 Top10 高风险项目清单，说明「接入真实企业内部项目台账时只需换数据源，可在本地闭环完成，不上传云端」。
