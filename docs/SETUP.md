# SETUP —— 从零跑通（新机器 / 别人下载后）

> **这份文档解决一件事**：在一台**没装过本项目**的机器上，从 `git clone` 走到「跑出第一份报告」。
> 运行手册见 [`WORKFLOW.md`](WORKFLOW.md)，目录职责见 [`PROJECT_MAP.md`](PROJECT_MAP.md)。
>
> **先说结论**：代码本身是自包含的（CI 在干净 checkout 上跑 Ubuntu 3.10–3.13 全绿），
> 但有 **3 样东西不在仓库里**，缺了就跑不起来 —— 见第 3 节。

---

## 1. 环境

| 项 | 要求 | 说明 |
|---|---|---|
| Python | **≥ 3.10** | CI 实测 3.10 / 3.11 / 3.12 / 3.13 全绿；本机开发用 3.13 |
| 操作系统 | Windows / macOS / Linux | CI 在 Ubuntu 验证；`scripts/*.ps1` 只在 Windows 下用，**非必需** |
| 网络 | 需访问外部数据源 | Yahoo（yfinance）、FRED、SEC、Alpha Vantage、westock 服务端、同花顺公开 API（`fuyao.aicubes.cn`，可选）；公司代理环境需自行放行 |
| 磁盘 | 每轮报告约 100–200 KB | `reports/` 会持续增长，`_health` 有「堆积预算」门禁盯着 |

```bash
git clone https://github.com/HLG-cmd/TradingAgents.git
cd TradingAgents

python -m venv .venv
# Windows:
.venv\Scripts\activate
# macOS / Linux:
source .venv/bin/activate

pip install -e ".[dev]"        # dev 额外装 ruff / pytest，跑门禁和测试要用
```

> 只用核心功能（不跑测试/门禁）时 `pip install -e .` 就够；但 `_health.py` 的「回归基线」
> 需要 pytest，建议装 `[dev]`。

---

## 2. `.env`（凭证）

```bash
cp .env.example .env           # macOS / Linux
copy .env.example .env         # Windows
```

**必填与选填**（`.env.example` 里逐项有注释，这里只列判据）：

| 变量 | 必需性 | 缺了会怎样 |
|---|---|---|
| `SEC_USER_AGENT` | **必需** | EDGAR 原值核验返回 **403**（SEC 要求可联系的标识，格式 `你的名字 你的邮箱`） |
| `FRED_API_KEY` | 用宏观/利率通道时必需 | 该通道报错；免费申请 |
| `ALPHA_VANTAGE_API_KEY` | 只用 AV 通道时必需 | 该通道报错；免费额度 25 次/天 |
| `HITHINK_FINANCE_API_KEY` | 可选（A 股 / ETF 增强） | 缺省自动跳过 `.ths.md` 补充包与 `westock` 灾备；免费申请见 [fuyao.aicubes.cn/admin/](https://fuyao.aicubes.cn/admin/)（基于 [`Hithink-Tech-Org/Financial-API`](https://github.com/Hithink-Tech-Org/Financial-API)） |
| `WESTOCK_BIN` | 跑 A 股 / 港股时必需 | 见第 3 节 |
| `GOOGLE_API_KEY` / `DEEPSEEK_API_KEY` / `OPENAI_API_KEY` … | **不需要** | 本项目 12 角色**不调任何 LLM API**（见第 4 节）；只有跑上游 `cli/` 才要 |

> `.env` 已被 `.gitignore` 忽略，不会入库。**不要**把真实密钥写进 `.env.example`。

---

## 3. 仓库里没有、但跑起来必需的三样

### 3.1 `westock` 可执行文件（A 股 / 港股 / A 股 ETF 的主数据源）

**仓库里只有 `wb_analysis/_westock.py`（调用方），没有二进制。** 缺了它，`collect_a_stock.py` /
`collect_a_etf.py` / `collect_hk_*.py` 会明确报「未找到 westock」，**A 股与港股主包无法采集**；
美股 / 美股指数不受影响。
> 注：若在 `.env` 配置了可选的 `HITHINK_FINANCE_API_KEY`（同花顺公开金融数据 API），A 股个股与 A 股/跨境 ETF 会自动生成 `.ths.md` 补充包（净值核验、QDII 额度、持有人回撤、宽基期权 PCR、涨停/龙虎榜/热榜/竞价/公告），并在 `westock` 核心通道异常时自动灾备补齐；单独运行 `wb_analysis/collect_a_hithink.py` 亦不依赖 `westock`。

查找顺序（`_westock.resolve_westock()`，只解析一次）：

1. 环境变量 `WESTOCK_BIN`（显式指定，最高优先）
2. `PATH` 里的 `westock`
3. 本机约定路径 `~/.local/bin/westock.exe`（Windows）/ `~/.local/bin/westock`（Unix）

```bash
# 确认是否就绪
python -c "from wb_analysis._westock import WESTOCK; print(WESTOCK, WESTOCK.exists())"
```

### 3.2 `.env`

见第 2 节。**没有 `.env` 时采集能跑，但 EDGAR 核验会 403。**

### 3.3 宿主代理（写 12 份角色稿的那个"人"）

见第 4 节 —— 这不是软件依赖，但**缺了它跑不出报告**。

---

## 4. 12 个角色稿由谁写（最容易被误解的一步）

`_role_prompt.py` **只生成提示词**，不调用任何 LLM API。稿子由**宿主代理**
（WorkBuddy / Claude Code 等具备文件读写能力的代理）在**各自独立的上下文**里写成 `.md`。

| 有什么 | 能跑什么 |
|---|---|
| 只有 Python 环境 | 采集、派生、渲染、四道门禁、封存、体检 —— **跑不出角色稿** |
| Python + 宿主代理 | 全流程 |

**为什么要求"独立上下文"**：12 个角色塞进一个上下文时，报告照样能过所有门禁，但牛熊论证会
高度同质 —— 这是唯一「形式全合规、实质失效」的失败模式。`_precheck.py` 会算牛熊引用数字的
重合率，>35% 告警（协议见 [`AGENT_PROTOCOL.md`](AGENT_PROTOCOL.md)）。

---

## 5. 验证安装

```bash
python scripts/_health.py --ci     # 9 项「仓库内生」检查，新机器上应全绿
python scripts/_health.py          # 17 项完整检查
```

**新机器上完整模式会看到什么**（2026-10-25 在干净克隆上实测）：

| 检查项 | 实测结果 | 说明 |
|---|---|---|
| 门禁自检 / 代码规范 / 脚本生命周期 / 版本库忽略 / 根目录整洁 / 工具私有目录 / 换行归一化 / 长函数预算 / 文档漂移 | ✓ PASS | 只看仓库内容，装好依赖就绿 |
| 报告卫生 / 堆积预算 / 质量记分卡 / 待封存产物 / **回归基线** | ✓ PASS | 空仓库返回「0 棵 / 0 轮」；回归基线与本地一致（相关用例已自带夹具，不依赖本机报告树） |
| **自建包与凭证** | ✗ **FAIL** | **预期，且是唯一一个**：`SEC_USER_AGENT` 还是 `.env.example` 里的占位符。填成 `名字 邮箱` 后转 PASS |

> 也就是说：**刚 clone 下来跑 `_health.py` 只会看到 1 个 FAIL** —— 它在提醒你配凭证，不是装坏了。
> 配好后应为 **17 PASS · 0 FAIL**。
> `--ci` 模式（CI 用）不看这两项，所以干净克隆上 `_health.py --ci` 一定是 **9 PASS**。

## 6. 跑一轮（命令顺序）

不在这里重复，见 [`WORKFLOW.md`](WORKFLOW.md) 与 README 的**冷启动清单**。最短路径：

```bash
# 1) 认标的 → 选采集器（五条链路见 README）
python wb_analysis/collect.py GOOG --date 2026-10-24
# 2) 派生指标 + 简报
python wb_analysis/_gen_derived_stock.py GOOG 2026-10-24
# 3) 12 角色 → 宿主代理按提示词写 wb_analysis/drafts/GOOG_2026-10-24/
python wb_analysis/_role_prompt.py GOOG 2026-10-24 market
# 4) 渲染（必须 --from-dir，直接给 ticker 会命中空骨架）
python wb_analysis/assemble.py --from-dir wb_analysis/drafts/GOOG_2026-10-24
# 5) 四道门禁 → 封存
python wb_analysis/_precheck.py wb_analysis/drafts/GOOG_2026-10-24 --evidence wb_analysis/evidence/GOOG_2026-10-24.md
python wb_analysis/_seal_run.py --run GOOG 2026-10-24 --apply
```

---

## 7. 换机后**不会**有的东西（都是设计如此）

| 东西 | 为什么没有 | 需要吗 |
|---|---|---|
| `reports/` 历史 | 本地产出，`.gitignore` 忽略；报告是私产，不上传 | 不需要，新跑会生成 |
| `scripts/_oneoff/` | 本地一次性脚本收件箱，`.gitignore` 忽略 | 不需要 |
| `wb_analysis/evidence/`、`drafts/`、`analysis/` | 瞬态目录，跑完即封存清空 | 不需要 |
| `.env` | 含密钥 | **要自己建**（第 2 节） |
| 各类缓存 | 可再生 | 不需要 |

---

## 8. 常见故障对照

| 症状 | 原因 | 处置 |
|---|---|---|
| `未找到 westock` | 第 3.1 节三样没备齐 | 放二进制或设 `WESTOCK_BIN` |
| EDGAR 403 | 缺 `SEC_USER_AGENT` | 填 `名字 邮箱` |
| `assemble.py` 渲染出空骨架 | 直接传了 ticker 而不是 `--from-dir` | 用 `--from-dir <草稿目录>` |
| 报告能出但内容雷同 | 12 角色挤在同一上下文 | 换独立上下文重跑（第 4 节） |
| 日期对不上（美股） | `--date` 口径是**美东当日**，不是本机日期 | 按美东日期传参 |
