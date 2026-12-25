# lifecycle: maintenance
# created: 2026-09-23
# usage: ./.venv/Scripts/python.exe wb_analysis/_gap_ledger.py
"""数据缺口台账：把「缺什么」变成**可检查的结构化记录**，而不是散落在文字里的声明。

## 要解决的问题
数据缺失会**改变最终结论**，但现在只有一个松散约定「缺了就声明」。后果有三个：
  ① **看不见**：缺口埋在几万字证据包里，角色可能没读到；
  ② **不对等**：缺一个社交源（次要）和缺整个期权维度（决定性）被同等对待；
  ③ **不落地**：声明完就完了，没有人说「这个缺口把哪个判断挡掉了」「怎么补」「能不能用代理」。

## 解法
每一轮生成 `wb_analysis/evidence/<T>_<date>.gaps.json`，每条缺口登记六个字段：

| 字段 | 含义 |
|---|---|
| `label` | 缺口名（用于在简报里做字符串校验） |
| `cls` | **A** 上游真缺 / **B** 阈值误伤 / **C** 采集器 bug / **S** 时点不对（可重采） |
| `decisive` | **是否影响结论方向**（True ⇒ 阻止给出方向性评级） |
| `blocks` | 它把哪个判断挡掉了（写清"因此无法回答……"） |
| `remedy` | 怎么补（换时点 / 换口径 / 换来源 / 修代码） |
| `fallback` | 能用的代理（**必须注明口径不同**） |

分类依据是**证据包里的客观信号**（通道健康度的 `成功 N/M` 与非全绿列表、章节是否被上游扣留），
再用一张**人工维护的规则表**给出 decisive/blocks/remedy/fallback —— 规则表里没有的通道
一律标 `cls="?"` 并**在原样输出里提示人工归类**（不静默忽略）。

## 用法
  ./.venv/Scripts/python.exe wb_analysis/_gap_ledger.py NFLX 2026-09-21          # 生成台账
  ./.venv/Scripts/python.exe wb_analysis/_gap_ledger.py NFLX 2026-09-21 --check wb_analysis/drafts/NFLX_2026-09-21
                                                                                # 门禁：决定性缺口必须在简报里声明
"""
import argparse
import json
import re
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
EVID = ROOT / "wb_analysis" / "evidence"

from wb_analysis._log import log_gap  # noqa: E402

# ── 规则表：通道 → 缺口属性（人工维护；新增通道必须在这里登记，否则报 "?" 要求归类）──
RULES: dict[str, dict] = {
    "option_iv": {"kw": ["option_iv", "期权维度", "IV 等级", "期权链"], "cls": "S", "decisive": True,
                  "blocks": "无法回答「期权市场如何为下行风险定价」——IV 与偏斜缺失使下行保护成本不可评估",
                  "remedy": "改在美东 09:30–16:00 重采；或接受该维度缺失并把结论降为条件式",
                  "fallback": "^VIX / ^VXN（**30 天前瞻 IV，口径不同，不可线性换算回个股**）",
                  "remedy_file": "options.json"},
    "option_skew": {"kw": ["option_skew", "偏斜"], "cls": "S", "decisive": True, "blocks": "无法判断看跌/看涨的相对贵贱",
                    "remedy": "同 option_iv", "fallback": "无可靠代理",
                    "remedy_file": "options.json"},
    "option_oi": {"kw": ["option_oi", "持仓量"], "cls": "A", "decisive": False, "blocks": "—（持仓量本来就不承担论证重量）",
                  "remedy": "不需修；继续只用成交量口径的 P/C", "fallback": "P/C（成交量口径）"},
    "option_quote_freshness": {"kw": ["option_quote_freshness", "报价新鲜度", "新鲜度", "残留快照"], "cls": "S", "decisive": True, "blocks": "无法确认期权报价是否为当日快照 ⇒ 任何 IV 读数都不可用",
                               "remedy": "改在美东盘中重采", "fallback": "同 option_iv"},
    "option_quote": {"cls": "S", "decisive": True, "blocks": "同上", "remedy": "改在美东盘中重采", "fallback": "同 option_iv"},
    "social:StockTwits": {"kw": ["StockTwits"], "cls": "A", "decisive": False,
                          "blocks": "情绪缺少「散户一侧」的独立来源 ⇒ 置信度上限压到 Low",
                          "remedy": "换时点/换标签重试；仍无则如实降置信度", "fallback": "Yahoo 新闻语气（口径不同）"},
    "social:Reddit": {"kw": ["Reddit"], "cls": "A", "decisive": False,
                      "blocks": "情绪只剩单一来源 ⇒ 置信度上限压到 Low",
                      "remedy": "2026-11-09 实测：失败是**突发限流（429）**而非永久封禁——连发第 4 次 429、"
                                "第 5 次即 200。`fetch_reddit_posts` 已加「循环后延迟补采一次」"
                                "（`_DEFERRED_RETRY_SECONDS`），单次 429 不再连坐后续子版块；"
                                "若仍 unavailable 则按缺失处理，不要手工反复重试",
                      "fallback": "Yahoo 新闻语气（口径不同）"},
    # ★ 2026-11-20 新增：Reddit 官方 RSS/JSON/公共镜像均已是对本机出口 IP 的
    #   **结构性源站封锁**（官方 RSS 任意 UA 均返回 266 字节空 feed、JSON 403、
    #   redlib/teddit/RSSHub/pullpush 全 WAF/验证码）。采集器已把社媒第二源换为
    #   Hacker News（Algolia 官方免费搜索）。本规则与 social:Reddit 同为 A 类、
    #   非决定性：HN 若也取不到，情绪仍只剩 StockTwits 单一来源，压 Low 置信度。
    "social:HackerNews": {"kw": ["HackerNews", "Hacker News"], "cls": "A", "decisive": False,
                          "blocks": "情绪只剩单一来源 ⇒ 置信度上限压到 Low",
                          "remedy": "HN 用 Algolia 官方只读搜索 API（免 key、无反爬）；"
                                    "失败多为上游短暂 5xx，`_safe_call` 已有退避重试；"
                                    "若仍 unavailable 则按缺失处理，不要手工反复重试",
                          "fallback": "Yahoo 新闻语气（口径不同）"},
    # ★ 2026-10-31 新增：Polymarket 命题级失败此前**没有规则**，且数据层用「返回道歉文案」
    #   代替抛异常 ⇒ 通道被记 ok、台账也无从归类（GOOG 2026-10-31 轮实测：Fed rate cut 403，
    #   健康度仍 35/35 全绿）。现由 `collect.py` 识别 `<polymarket unavailable>` 标记并记缺口。
    "prediction": {"kw": ["prediction", "Polymarket", "预测市场"], "cls": "A", "decisive": False,
                   "blocks": "缺少该命题的市场隐含概率 ⇒ 「事件被定价到几成」只能靠新闻语气推断",
                   "remedy": "Gamma public-search 偶发 403（上游 WAF 抖动，同秒重试即 200），已内置 3 次重试；仍失败则接受缺失",
                   "fallback": "同主题的其它命题（如以「US recession」替代「Fed rate cut」只能给方向、不可替代）"},
    # ⚠️ remedy_file：补救产物一旦落地，该缺口即降级为「口径说明」而不再计为决定性缺口。
    #    否则台账会永远把「采集时缺过、事后已补齐」的通道报成未解决 —— 那会让简报被迫
    #    反复声明一个已不存在的问题（2026-10-03 NFLX 轮实测：§3 快照已由 supplement 补全，
    #    但台账仍报「决定性缺口 1 条」，导致 12 个角色文件里出现 40+ 处重复缺口声明）。
    "profile": {"kw": ["§3", "基本面快照", "快照被上游扣留", "vendor 拒答"], "cls": "A", "decisive": True,
                "blocks": "缺估值快照 ⇒ 市盈率/PB/市值/52 周区间全部不可用（除非另建替代源）",
                "remedy": "生成 `<T>_<date>.supplement.md`（直取当日快照 + 报表自算）",
                "fallback": "supplement（**与年报口径不同，须分别声明**）",
                "remedy_file": "supplement.md"},
    "verify_earnings_quality": {"cls": "?", "decisive": False, "blocks": "—", "remedy": "人工归类", "fallback": "—"},

    "quarterly_income": {
        "kw": ["quarterly_income", "季度利润表", "4.4"],
        "cls": "A", "decisive": False,
        "blocks": "缺 yfinance 季度利润表拆解 ⇒ 单季边际趋势须改读 §4.7 SEC EDGAR 8-K/10-Q 原表",
        "remedy": "检查 §4.7 SEC EDGAR 季报/8-K 业绩附表",
        "fallback": "§4.1 年报利润表与 §4.7 SEC EDGAR 官方季报/8-K"},
    "quarterly_balance": {
        "kw": ["quarterly_balance", "季度资产负债表", "4.5"],
        "cls": "A", "decisive": False,
        "blocks": "缺 yfinance 季度资产负债表 ⇒ 最新季末现金/债务/营运资本改读 §4.7 SEC 原表",
        "remedy": "检查 §4.7 SEC EDGAR 季报/8-K 资产负债表",
        "fallback": "§4.2 年报资产负债表与 §4.7 SEC EDGAR 官方季报/8-K"},
    "quarterly_cashflow": {
        "kw": ["quarterly_cashflow", "季度现金流量表", "4.6"],
        "cls": "A", "decisive": False,
        "blocks": "缺 yfinance 季度现金流量表 ⇒ 季度 FCF 与资本开支改读 §4.7 SEC 原表",
        "remedy": "检查 §4.7 SEC EDGAR 季报/8-K 现金流量表",
        "fallback": "§4.3 年报现金流量表与 §4.7 SEC EDGAR 官方现金流"},
    "sec_filings": {
        "kw": ["sec_filings", "SEC EDGAR", "8-K", "10-Q", "4.7"],
        "cls": "A", "decisive": False,
        "blocks": "缺 SEC EDGAR 官方 8-K/10-Q 原文（如网络超时或尚未披露）⇒ 最新财季详细分项与管理层评述受限",
        "remedy": "确认 `.env` 中 `SEC_USER_AGENT` 合规后重采 `collect.py`",
        "fallback": "§4.1–§4.6 yfinance 财务报表与 §5 新闻"},

    # ★ 2026-10-22 新增（NDX 轮，用户点名要求的基础数据）：跨资产基准三通道。
    #   decisive=True 的理由：这不是「锦上添花」的维度，而是用户明确要求必须具备的
    #   基础数据；任一缺失即视为交付不完整，必须进 0_brief.md 并把结论降为条件式。
    #   cls=A（上游真缺/取数失败），因为三个代码都在 yfinance 免费通道上，失败即真缺。
    "cross_asset:nq_futures": {
        "kw": ["cross_asset:nq_futures", "NQ 期货", "纳指期货", "纳斯达克100期货", "NQ=F", "期现"],
        "cls": "A", "decisive": True,
        "blocks": "看不到同一标的在衍生品市场的定价（隔夜信息/展期成本）⇒ 「期现背离」类判断缺失",
        "remedy": "yfinance NQ=F 日线重采；持续失败则改用 QQQ 盘后收益替代并声明口径不同",
        "fallback": "QQQ 盘后/盘前收益（口径不同：ETF 含溢折价，非期货基差）"},
    "cross_asset:crude": {
        "kw": ["cross_asset:crude", "原油", "WTI", "布伦特", "CL=F", "BZ=F"],
        "cls": "A", "decisive": True,
        "blocks": "缺少通胀与风险偏好的跨资产锚 ⇒ 宏观传导链断一环",
        "remedy": "yfinance CL=F / BZ=F 日线重采",
        "fallback": "FRED DCOILWTICO / DCOILBRENTEU（T+2 滞后，口径为现货结算价）"},
    "cross_asset:treasury": {
        "kw": ["cross_asset:treasury", "美债收益率", "收益率曲线", "^TNX", "^FVX", "^TYX"],
        "cls": "A", "decisive": True,
        "blocks": "无风险利率与衰退定价缺当日口径 ⇒ ERP 与估值判断只能用滞后值",
        "remedy": "yfinance ^TNX/^FVX/^TYX 日线重采（当日收盘，补 FRED H.15 的 T+2 滞后）",
        "fallback": "FRED DGS10/DGS5/DGS30（约一个工作日发布滞后，须披露数据日期）"},

    # ⚠️ 2026-10-09 NVDA 轮补登记：**「通道报 ok 但数值不自洽」这一类缺口此前完全漏检**。
    #    既有门禁（channel_health / _PLACEHOLDER_MARKERS / _audit_empty_sections）全部只看
    #    「调用是否成功、内容是否非空」，而 NVDA 的 Forward EPS 15.9146 = EPS(TTM) 7.91 的 2.01 倍
    #    （隐含未来 12M 净利 +99.2%，与其 SEC 自算 TTM 192,880M 严重冲突）—— 通道照报 ok。
    #    ⇒ clss 判为 **C**：不是上游没发布，也不是阈值误伤，而是 vendor 的**派生字段不可信**。
    #    ⇒ decisive=True：据此算出的 Forward PE 14.4x / PEG 0.28 是整份报告里最强的多头论据，
    #      一旦它为假，「NVDA 很便宜」这个结论就没有立足点 —— 与 UBER 轮「假便宜 PE」同类。
    #    ⇒ 自动检出由 `_verify_snapshot_consistency.py` 负责；本条目只提供六要素。
    "forward_eps": {"kw": ["forward_eps", "Forward EPS", "前瞻 EPS", "前瞻每股"], "cls": "C", "decisive": True,
                    "blocks": "无法确认「前瞻盈利」是否可信 ⇒ Forward PE / PEG 均不可用作估值锚点，"
                              "也就无法回答「当前股价相对其成长性是否便宜」",
                    "remedy": "用 SEC 已申报季报自算 TTM（本项目已有 `scripts/_oneoff/_verify_nvda_ttm.py` 范式）；"
                              "在拿到独立的分析师一致预期前，不得引用 forward 系列字段",
                    "fallback": "市值 / SEC 自算 TTM 净利、市值 / TTM 经营现金流（**口径不同，须分别声明**）",
                    "remedy_file": "ttm.json"},
    "forward_pe": {"kw": ["forward_pe", "Forward PE", "前瞻市盈率", "PEG"], "cls": "C", "decisive": True,
                   "blocks": "同 forward_eps：前瞻市盈率与 PEG 均建立在未经验证的分母上",
                   "remedy": "同 forward_eps",
                   "fallback": "同为 SEC 自算 TTM 口径的倍数",
                   "remedy_file": "ttm.json"},
    # ★ 2026-10-15 新增：币种不一致（外国发行人 ADR 的**根因级**失真）。
    #   实测 SKHY（SK 海力士美股 ADR）：`currency=USD` 而 `financialCurrency=KRW`
    #   ⇒ 快照把美元价格/市值与韩元财报混算，产出「净利率 85.6%」「Forward EPS 34.48」。
    #   它同时**解释了** forward_eps / forward_pe 两条可疑 ⇒ 判 C（vendor 派生字段不可信），非 A。
    "currency_mismatch": {"kw": ["currency_mismatch", "币种", "Financial Currency", "汇率", "混算"],
                          "cls": "C", "decisive": True,
                          "blocks": "快照把**价格/市值口径**与**财报口径**的两套币种混算 ⇒ 一切跨币种的倍数"
                                    "（PE / Forward PE / PEG / PB）与带币种的绝对金额"
                                    "（市值 / 营收 / 净利 / FCF / EBITDA）**全部不可信**，"
                                    "「贵 / 便宜」类论断在换算到同一币种之前不成立",
                          "remedy": "改用 §4 财务报表口径（同币种、内部自洽）自行复算；或先做汇率换算再计算倍数",
                          "fallback": "**纯比率**（毛利率 / 净利率 / 营业利润率 / ROE / ROA / 流动比率）—— "
                                      "分子分母同币种，比值与币种无关，可继续使用",
                          "remedy_file": "currency.json"},
    "etf:option_iv": {"kw": ["option_iv", "期权维度", "IV 等级", "期权链", "SPY 期权"], "cls": "S", "decisive": True,
                      "blocks": "无法回答「期权市场如何为下行风险定价」——IV 与偏斜缺失使下行保护成本不可评估",
                      "remedy": "改在美东 09:30–16:00 重采；或接受该维度缺失并把结论降为条件式",
                      "fallback": "^VIX / ^VXN（**30 天前瞻 IV，口径不同，不可线性换算**）"},
    "etf:option_skew": {"kw": ["option_skew", "偏斜"], "cls": "S", "decisive": True, "blocks": "无法判断看跌/看涨的相对贵贱",
                        "remedy": "同 etf:option_iv", "fallback": "无可靠代理"},
    # ⚠️ 2026-10-02 补登记：NDX 采集时报出 `etf:option_oi` 未归类（规则表漏了带前缀的 OI 通道，
    #    只有无前缀的 `option_oi`），导致台账标 cls="?" 并提示人工归类。
    #    语义与 `option_oi` 完全一致（持仓量不承担论证重量），只是通道名带 `etf:` 前缀。
    "etf:option_oi": {"kw": ["option_oi", "持仓量", "未平仓"], "cls": "A", "decisive": False,
                      "blocks": "—（持仓量本来就不承担论证重量）",
                      "remedy": "不需修；继续只用成交量口径的 P/C", "fallback": "P/C（成交量口径）"},
    "etf:option_quote_freshness": {"kw": ["option_quote_freshness", "报价新鲜度", "新鲜度", "残留快照"], "cls": "S", "decisive": True,
                                   "blocks": "无法确认期权报价是否为当日快照 ⇒ 任何 IV 读数都不可用",
                                   "remedy": "改在美东盘中重采", "fallback": "同 etf:option_iv"},
    # ⚠️ 2026-10-04 泛化：A 股 ETF 分「行业 ETF」（512400）与「策略/主题 ETF」（515100 红利低波）两类，
    #    两类均无场内期权。原措辞只提"行业ETF"，对策略 ETF 不准确，故改为"A股行业/策略 ETF"。
    # ⚠️ 2026-10-19 修正：原文案写死「A 股行业/策略 ETF 均无场内期权」，港股个股
    #    （0700.HK）跑出来也照报这句 —— 市场口径错配，会误导角色以为「港股没有股票期权」。
    #    改为市场无关表述，并分别给出 A 股/港股/美股的处置口径。
    "option_structure": {"kw": ["option_structure", "期权", "期权维度", "场内期权"], "cls": "A", "decisive": True,
                         "blocks": "无法回答「期权市场如何为下行风险定价」——本证据包无可用期权链数据，"
                                   "下行保护成本不可评估",
                         "remedy": "按市场处理：A 股个股/行业与策略 ETF 无场内期权（结构性缺失）；"
                                   "港股虽有股票期权但本采集器未接期权链；美股可改在美东盘中重采。"
                                   "三者均须把结论降为条件式",
                         "fallback": "A 股→宽基 ETF 期权 IV；港股→恒指波幅指数；美股→^VIX"
                                     "（**均为前瞻 IV，口径不同，不可线性换算**）+ 本标的历史 HV"},
    # ⚠️ 2026-10-04 新增（A 股 ETF 轮）：下面两条属「数据陈旧」而非「通道失败」——
    #    通道**取到了值**，但值的时间戳与基准日不符。登记它们是为了让下游看见，
    #    否则会被当成基准日当日值使用（铁律 26 快照不得脱离时间戳 / 铁律 32 缺口须被下游看见）。
    "macro_yield_stale": {"kw": ["macro_yield_stale", "国债收益率", "无风险利率"], "cls": "B", "decisive": False,
                          "blocks": "无风险利率不是基准日当日值 ⇒ ERP / 股息率溢价的绝对水平只能作量级参照，"
                                    "不可用于跨日或跨标的比较",
                          "remedy": "`cn_yield_curve` 为季度频率，滞后是常态；用最新可得值并**同时披露其数据日期**",
                          "fallback": "以最新可得值替代，口径注明「滞后 N 天」"},
    "etf_nav_unupdated": {"kw": ["etf_nav_unupdated", "净值未更新", "NAV"], "cls": "B", "decisive": False,
                          "blocks": "当日单位净值疑似未更新 ⇒ 由 NAV 与收盘价反算的折溢价不可直接采信",
                          "remedy": "当日净值通常 T+1 公布；改用 `etf overview` 的 `etfDisc`（IOPV）或 `.ths.md` 同花顺净值快照交叉核验",
                          "fallback": "`etfDisc`（IOPV 口径）或 `<T>_<date>.ths.md` 同花顺净值快照（口径不同，须分别声明）"},
    "westock_hithink_fallback": {"kw": ["westock_hithink_fallback", "同花顺灾备", "异源"], "cls": "B", "decisive": False,
                                 "blocks": "westock 部分核心通道失败，已自动切换同花顺公开 REST API 灾备补齐 ⇒ 复权/成交量单位口径须与主源对照说明",
                                 "remedy": "待 westock 恢复后重采比对；当前灾备数据合法可用，引用时注明来自同花顺灾备口径",
                                 "fallback": "同花顺公开 REST API（前复权日线 / 单位净值）"},
    # ⚠️ 2026-10-13 新增（512400.SS 有色金属轮实测）。**这条不是「取不到」，而是「取到了但不可信」**：
    #    `sector finance pt01801050` 回传 `stockCnt=1`（申万一级有色金属实际成分股远大于 1），
    #    且行业级 TTM 毛利率 **−9.22%**、净利率 **−56.74%**、ROE **−103.27%**、
    #    经营现金流占收入 **−37.12%**，**而同一行 `netProfitYoY = +30.14%`** ——
    #    「行业净利同比 +30%」与「行业毛利率为负」在逻辑上互斥，不可能同时为真。
    #    ⇒ 判 **C 类（上游聚合退化）**：不是 A（上游真缺）、不是 B（阈值误伤）、不是 S（时点不对）。
    #    ⇒ decisive=True：它挡掉的是「申万行业财务质量」这一整条腿。若不登记，下游会把
    #      「行业毛利率为负、ROE −103%」当成本标的/行业的基本面证据，从而得出与事实相反的方向
    #      —— 这正是本轮实测差点发生的事（证据包照报「成功 14/14」，通道全绿）。
    #    ⇒ 检测器 = `collect_a_etf.py::_sector_fin_gaps()`。**键名必须是通道名** `sector_fin_degenerate`
    #      （不是语义名），否则台账会标 `?` 并要求人工归类。
    "sector_fin_degenerate": {"kw": ["sector_fin_degenerate", "sector_fin", "申万行业财务", "行业财务",
                                    "毛利率为负", "成分股数", "聚合退化"],
                              "cls": "C", "decisive": True,
                              "blocks": "申万一级行业聚合财务退化为单一成分股口径（stockCnt=1）且盈亏互斥"
                                        " ⇒「行业毛利率 / ROE / 现金流质量」这一整条腿不可用；"
                                        "任何「行业盈利质量恶化」或「行业在亏损」的论断都失去依据",
                              "remedy": "上游 sector finance 聚合退化（非本仓 bug，亦非标的经营真的差）⇒ "
                                        "改用 ETF 聚合估值 + 板块估值横截面 + 机构一致盈利预测 + 持仓穿透"
                                        "作为基本面锚，并**弃用该通道的绝对值**",
                              "fallback": "ETF `etf overview` 聚合估值（PE/PB/PEG/ROE 及历史分位）"
                                          "+ `sector valuation` 横截面 + `sector forecast` 两年复合增长"
                                          "（**口径不同，须分别声明**）"},
    # ⚠️ 2026-10-13：A 股 ETF 的 `option_structure` 与 `social:StockTwits` 两条**早就登记在 RULES 里**
    #    （见下方与上方条目），但此前**从没有发射方** —— 它们只以散文形式写在证据包 §0，
    #    而台账靠正则抓「非全绿通道」行 ⇒ 永不被登记。现由 `collect_a_etf.py::_structural_gaps()`
    #    统一发射（只往登记行追加，不影响 `成功 N/M` 的分子分母）。
    "macro:10y_treasury": {"kw": ["10y_treasury", "国债", "DGS10", "^TNX"], "cls": "A", "decisive": False,
                           "blocks": "—", "remedy": "重试", "fallback": "^TNX"},
    # ⚠️ 2026-10-05 新增（NFLX 轮实测）：`realtime_close` 是 §13「最新交易日实时收盘补充」通道，
    #    作用是当日线接口尚未发布当日 bar 时，用实时字段 + 1 分钟 bar 把「最新交易日」补回来。
    #    实测缺失成因为 **yfinance 限流**（`YFRateLimitError: Too Many Requests`）
    #    ⇒ 属 **B 类（限流/阈值误伤）**，不是 C 类采集器 bug，也不是 A 类上游真缺。
    #    未登记时台账会标 `cls="?"` 并提示「决定性判断会漏」——故补录。
    # ⚠️ 2026-10-20 新增（688836 轮实测）：A股个股 `get_stock_data` / `get_fundamentals`
    #    / 三大报表 / 长周期指标在 yfinance 侧失败。根因实测为 **YFRateLimitError:
    #    Too Many Requests**（短时间多次调用触发限流）⇒ 属 **B 类（限流/阈值误伤）**，
    #    不是 C 类采集器 bug，也不是 A 类上游真缺。
    #    ⚠️ 关键：westock 侧通道（quote/kline/technical/chip/…）**不受影响**，
    #    A股个股的主口径数据（价、量、均线、KDJ/RSI/MACD、筹码）来自 westock，
    #    故该缺口**不阻断交付**，但须在简报中声明「估值快照与年报口径缺失」。
    "get_stock_data": {"kw": ["get_stock_data", "yfinance", "YFRateLimit", "估值快照", "限流"],
                       "cls": "B", "decisive": False,
                       "blocks": "yfinance 侧（估值快照 / 三大报表 / MA60-250 等长周期指标）取不到 ⇒ "
                                 "**市盈率、PB、年报财务、年线**该轮不可用；"
                                 "**westock 侧主口径（价、量、短中期均线、KDJ/RSI/MACD、筹码、资金流）不受影响**",
                       "remedy": "等待数分钟让限流窗口重置后重跑 `collect_a_stock.py`；"
                                 "或用 westock 的 `profile` / `finance` 通道人工补齐",
                       "fallback": "westock `technical`（MA5/10/20、BOLL、MACD、KDJ、RSI）+ `finance` 口径"
                                   "（**与年报口径不同，须分别声明**）"},
    "realtime_close": {"kw": ["realtime_close", "实时收盘", "最新交易日实时"], "cls": "B", "decisive": False,
                       "blocks": "取不到「最新交易日」的实时价 ⇒ **口径 B（盘中价）不可用**，"
                                 "「实时时段比日线末日新 N 个交易日」的对比无法进行；"
                                 "**主口径（最后完整 bar）不受影响**",
                       "remedy": "多为 yfinance 限流（YFRateLimitError）；等数分钟后重跑，或接受缺失",
                       "fallback": "以上一个完整交易日收盘价为准（口径 A），并显式声明「本轮无盘中口径 B」"},
    # ⚠️ 2026-10-08 新增（GOOG 轮实测）：§6 全球宏观新闻「仅标题无正文」。
    #    根因（实测）：yfinance 1.7.0 两条新闻通道**都不保证正文** ——
    #      ① `Ticker().news` / `get_news()` 设计上含 summary，但该端点在 2026-10-08
    #         对**所有 symbol**（^GSPC/SPY/AAPL/GOOG…）一律返回 0 条 ⇒ 上游降级；
    #      ② 兜底 `Search().news` 为平铺结构，顶层键并集固定 8 个，
    #         **不含 summary/content/description** ⇒ 结构性无正文。
    #    ⇒ 这不是「取错接口」（铁律 35 的形态），主通道选型是对的、只是上游失效；
    #      兜底接口则**历史上就不带正文**。两者叠加 ⇒ 宏观新闻恒剩「标题 + Link」。
    #    修法：采集层新增**按需正文回填**（抓新闻页 → 限 `article-body` 容器取 `<p>`）。
    #    ⚠️ 不得在全页匹配 `<p>`：Yahoo 页面后半段有编码混淆脚本，实测首段会变乱码。
    #    回填上限 8 篇、单篇截断 1200 字符、失败静默降级 ⇒ **非 100% 成功**，
    #    故仍需登记：拿到正文的是常态，个别条目仍可能只有标题。
    "global_news_body": {"kw": ["全球宏观新闻", "宏观新闻", "Global Market News", "仅有标题", "无正文"],
                         "cls": "B", "decisive": False,
                         "blocks": "宏观新闻可能只剩「标题 + Link」⇒ 无法从正文提取事件细节与语气，"
                                   "只能按标题做粗粒度定性（**但标题与量化数据仍可用**）",
                         "remedy": "采集层已加按需正文回填（`backfill_missing_summaries`）；"
                                   "个别条目仍可能抓取失败 ⇒ 如实声明该条仅有标题",
                         "fallback": "标题本身（真实、可用）+ FRED 实测值补足宏观量化"},
    # ⚠️ 2026-10-08 新增（GOOG 轮实测）：个股新闻通道整体归零。
    #    实测 `Ticker().news` / `.get_news()` 对**所有 symbol**（含 GOOG/AAPL/SPY）
    #    一律返回 0 条 ⇒ 上游端点降级（非本仓 bug，非「取错接口」）。
    #    曾尝试 `Search(canonical)` 兜底，**已否决**，两条理由：
    #      ① 语义不专属：`Search("GOOG")` 返回泛科技/能源新闻，引进来是噪声；
    #      ② 窗口过滤后仍为空：Search() 只回最新快讯，回溯窗口下被 in_window 全部挡掉。
    #    ⇒ 当前选择「如实报空 + 台账声明降级」，不引入噪声源。属 B 类（上游降级）。
    #    ⚠️ 键名必须是**证据包「非全绿通道」里出现的通道名**（`get_news`），
    #       不是语义名 —— 台账按通道名查表，写错会标 `?` 并要求人工归类。
    # ★ 2026-11-30 补：上述「不引入噪声源」的结论**只否掉了 `Search()`**，不等于无解。
    #   Google News RSS（`when:Nd` 检索 + 本地 pubDate 硬过滤）返回的条目**落在窗口内**，
    #   语义上等价窗口新闻，故采集层改为「主通道 → 窗口化 RSS → 1 小时头条流」三级。
    #   补到窗口内容时采集层落 `{TICKER}_{date}.news.json`（status=verified），
    #   本行 `remedy_file` 让台账把它降级为口径说明；**通道状态本身不改**，
    #   因此「主通道挂了」这件事仍可在通道健康度里看见，不会被假绿。
    "get_news": {"kw": ["个股新闻", "§5 个股新闻", "No news found"],
                 "cls": "B", "decisive": False,
                 "remedy_file": "news.json",
                 "blocks": "无个股新闻 ⇒ 失去「公司层面的当期事件」这一证据类；"
                           "**但 §4 财报、§6 宏观、§3 快照均不受影响，估值/技术面论证照常可做**",
                 "remedy": "上游 `Ticker().news` 端点降级（全 symbol 0 条）；"
                           "采集层已加 Google News RSS 窗口化替代（落 `news.json`），"
                           "或等端点恢复后重采。**仍不要用 `Search()` 兜底**（语义不专属、窗口过滤后为空）",
                 "fallback": "窗口化 RSS 的标题 + 来源 + 日期（真实、可核日期）；"
                             "§6 宏观新闻（含正文回填后，常含个股级线索）；§3/§4 基本面数据"},
    # ⚠️ 2026-10-11 新增（SKHY 轮实测）。**注意这一条与其它条目的结构不同**：
    #    `edgar_raw` **不是采集通道** —— 它既不出现在证据包的「通道健康度」里，
    #    也不在 `_verify_snapshot_consistency` 的覆盖内 ⇒ 上面那条
    #    `for name, status in info["channels"]` 循环**永远碰不到它**，
    #    **光在这里登记规则是够不着的**（这正是 O4 的实质发现）。
    #    ⇒ 唯一的发射方是 `_verify_edgar_raw.py` 落的状态副档
    #      `evidence/<T>_<date>.edgar.json`（消费逻辑见 build() 末尾）。
    #    实测：SKHY 的 CIK 0002120882 的 companyfacts **只含 `ffd` 税种 5 个概念**
    #    （全是**申报费披露**），**无 us-gaap / ifrs-full** ⇒ 外国私人发行人无
    #    US-GAAP XBRL，13 项核心科目**全部无法独立核验** ⇒ 每个财务数字都是单一来源。
    "edgar_raw": {"kw": ["edgar_raw", "SEC 核验", "独立核验", "单一来源", "结构性缺失"],
                  "cls": "A", "decisive": True,
                  "blocks": "全部财务数字**只有单一来源**（供应商快照）而无法独立核验 ⇒ "
                            "任何「利润 / 负债 / 现金流」类论断都缺少第二信源背书",
                  "remedy": "跑 `_verify_edgar_raw.py <T> <date>`；若为外国私人发行人，"
                            "必须打开 companyfacts 缓存看**税种键**（无 us-gaap 即结构性不可得，"
                            "反复重试无意义）",
                  "fallback": "交易所 / 供应商口径（**与快照同源，不构成独立核验**）；"
                              "公司 IR 原始财报（人工核验）"},
    # ⚠️ 2026-10-12 新增（GOOG 轮）。与 `edgar_raw` **同族**：都是「**手工触发的一步**，
    #    结论原本只存在于终端输出里」⇒ 简报作者忘写，就没有任何门禁能发现。
    #    发射方 = `_verify_earnings_quality.py --tickers <T> --as-of <date>` 落的
    #    `evidence/<T>_<date>.earnings.json`（消费逻辑见 build() 末尾）。
    #    实测 GOOG：非经营/非常规收益占 TTM 净利 **60.9%** ⇒ 报表 PE(TTM) 17.4x
    #    被抬到经营性 **44.6x**（这正是铁律 40 记录的 GOOG 事件）。
    #    注意：这不是「数据缺失」，而是**报表数字本身被扭曲** ⇒ 与 `forward_eps` 同类，
    #    判 **C**（vendor 派生字段不可信），而不是 A（上游真缺）。
    "earnings_quality": {"kw": ["earnings_quality", "收益质量", "非经营", "经营性 PE", "浮盈"],
                         "cls": "C", "decisive": True,
                         "blocks": "报表净利被一次性 / 非经营项目抬高 ⇒ **报表 PE 不是可信的"
                                   "估值锚点**，「便宜」类论断在改用经营性口径重算前不成立",
                         "remedy": "跑 `_verify_earnings_quality.py --tickers <T> --as-of <date>`；"
                                   "判 FAIL 时必须扣非、重算经营性 PE 之后再与同业比较",
                         "fallback": "经营性 PE = 市值 ÷（TTM 净利 − TTM 非经营 / 非常规收益）"
                                     "（**与报表 PE 口径不同，引用须分别声明**）"},

    # ⚠️ 2026-10-17 新增（CBOE 期权源接入配套）。**这一条不是「数据缺失」，而是「口径位移」。**
    #    背景：yfinance 的期权链只在美东 09:30–16:00 实时刷新，盘前/盘后只返回上一交易日的
    #    残留挂单（`bid`/`ask` 格式合法但 `lastTradeDate` 陈旧数周）⇒ 期权维度整体不可用。
    #    对策：非盘中时段自动切 **CBOE 官方延迟报价**（做市商报价链，不依赖「当天有没有成交」）
    #    ⇒ 盘前仍能重建完整期限结构（实测 17/17 个到期日可算 ATM IV）。
    #    ⚠️ 但它**拿的是上一时段收盘快照，不是实时报价**：
    #      · CBOE 延长时段（GTH 20:15–09:25）仅覆盖 SPX/SPXW/XSP，**不含股票与 ETF 期权**
    #        ⇒ 盘前拿到的成交**必然止于上一交易日**（市场本身没成交，非接口缺陷）；
    #      · 接口本身还有 **15 分钟延迟**（路径即 `delayed_quotes`）。
    #    ⇒ 判 **B 类**（非上游真缺、非阈值误伤，而是受「采集时点」影响的口径位移），
    #      但 **decisive=True** —— 因为它挡掉的是「此刻/盘中」这一类论断：期权读数相对
    #      报告基准日的价格数据**旧一个交易日**，跨时点不可比（铁律 1、铁律 36）。
    #      凡引用 IV / 偏斜 / 期限结构，**必须写明来源为 CBOE 延迟报价并标注其快照时点**。
    #    ⇒ 检测源 = 证据包「采集时点」行（`_should_use_cboe_source()` 写入的 session_note）
    #      中含「切 CBOE 官方延迟报价」⇒ 无需新增副档，避免副档与证据包各自漂移。
    # ★ 2026-10-30：指数采集器上报的通道名是 `index:get_news`，而 RULES 里只有
    #   `get_news` ⇒ 台账报「未归类」并警告「决定性判断会漏」。两者语义相同
    #   （都是「个股/指数新闻整节为空」），故单独登记一条，措辞按指数语境改写。
    "index:get_news": {
        "kw": ["指数相关新闻", "index:get_news", "No news found"],
        "cls": "B", "decisive": False,
        "blocks": "指数新闻整节为空 ⇒ 失去「哪只成分股在驱动指数」这一事件线索；"
                  "**但 §1 行情、§3 成分股聚合估值、§4 广度、§8 全球宏观均不受影响**，"
                  "方向性论证照常可做",
        "remedy": "已加 ETF 代理回退（`ETF_PROXY`，实测 QQQ 有完整新闻流）；"
                  "若代理也空，则如实声明「该项数据缺失」，不要用 Search 兜底",
        "fallback": "§8 全球宏观新闻 + §3 成分股基本面（事件影响可从成分股财报反推）",
    },
    # ★ 2026-10-30：期权链与所取 spot 不自洽。parity 反解股息率被用来当「体温计」：
    #   它偏离成分股聚合股息率 2 倍以上，说明求解器把 spot 误差吸收进了股息率。
    "option_chain_parity_mismatch": {
        "kw": ["option_chain_parity_mismatch", "parity", "反解股息率", "spot 错位"],
        "cls": "C", "decisive": True,
        "blocks": "期权链反解股息率 **{q_opt:.2f}%** 与成分股聚合股息率 **{q_agg:.2f}%** "
                  "相差 **{ratio:.2f} 倍** ⇒ parity 求解器把 **spot 误差吸收进了股息率** "
                  "⇒ ATM 行权价按错位的 spot 选取，**ATM IV 与 25Δ 偏斜整体失真**，"
                  "而 IV 等级仍可能报 FULL。**⇒ 偏斜只能读方向，不得读精确幅度**",
        "remedy": "改用链内 parity 反解的隐含标的（近月平值 C−P+K·e^(−rT) 的中位数）"
                  "作 spot，并固定股息率为已知值，而不是反解股息率",
        "fallback": "OTM put IV ÷ ATM put IV（不依赖 call 侧样本）+ P/C 成交量 + ^VIX/^VXN",
    },
    "CBOE_fallback_used": {
        "kw": ["CBOE", "CBOE_fallback_used", "官方延迟报价", "delayed_quotes",
               "上一时段收盘快照", "交易所模型"],
        "cls": "B", "decisive": True,
        "blocks": "期权 IV / 偏斜 / 期限结构来自 **CBOE 官方延迟报价的上一时段收盘快照**"
                  "（非实时报价）⇒ **不可用于「此刻 / 盘中」的任何期权论断**，"
                  "也不得与盘中 yfinance 口径的 IV 跨轮直接比较（跨时点不可比）；"
                  "**收盘级分析（下行保护成本、事件定价位置）仍可用**",
        "remedy": "若必须拿到实时期权读数，改在美东 09:30–16:00 常规时段重采（走 yfinance 主源）；"
                  "否则接受「上一时段快照」并在简报中声明来源与快照时点",
        "fallback": "收盘级 IV / 偏斜 / 期限结构（**CBOE 交易所模型口径，"
                    "与项目自建 BSM 反解数值不可混用**）；波动率环境代理 ^VIX / ^VXN",
        "remedy_file": "options.json"},
}

# ★ 2026-10-20 NFLX 轮实测：美股采集器（`collect.py`）的通道名是 **`get_fundamentals`**，
#   而 §3 扣留的六要素只登记在语义键 `profile` 下；台账按**通道名精确查表**
#   （`RULES.get(name)`）⇒ 未登记时 cls 被判成 `?`、decisive 漏判，
#   并打印「未归类：请把该通道登记进 RULES 表」。
#   与 2026-10-13 `sector_fin_degenerate` 的教训同源（键名必须是通道名）。
#   ⇒ 不复制第二份六要素（两处写必漂移），直接**别名**到 `profile`；
#     `remedy_file` 也随之生效：supplement 一旦落地，该通道自动降级为「已解决（口径说明）」。
RULES["get_fundamentals"] = RULES["profile"]

# ★ 2026-10-21 新增：盘前/盘后（扩展时段）通道。取不到时不阻断方向判断
#   （常规时段收盘与日线已覆盖决策所需价格），但必须让下游看见「事件反应未知」。
RULES["extended_hours"] = {
    "kw": ["extended_hours", "盘前", "盘后", "扩展时段", "prepost"],
    "cls": "A", "decisive": False,
    "blocks": "无法观察事件在扩展时段的第一反应（盘前/盘后成交）⇒ 「事件后开盘跳空」只能从常规时段推断",
    "remedy": "yfinance 1 分钟 bar 带 prepost=True 重采；该标的若无扩展时段成交则接受缺失",
    "fallback": "常规时段首根 15 分钟 bar 的开盘缺口（口径不同：只反映集合竞价结果）",
}

# ★ 2026-10-24 新增：商品型 ETF 持仓通道（商品 ETF 无权益股票持仓，为结构性不可用）。
RULES["etf_holdings"] = {
    "kw": ["etf_holdings", "持仓", "成分股", "成分"],
    "cls": "A", "decisive": False,
    "blocks": "商品型 ETF 标的为贵金属现货合约（如 Au99.99），无权益股票持仓穿透",
    "remedy": "商品型 ETF 不适用股票持仓，直接以底层商品现货价格走势与产品要素为准",
    "fallback": "底层商品现货（Au99.99 / 伦敦金）价格与契约要素",
}

# ★ 2026-11-02：补齐「采集器会写进 health、但 RULES 里查不到」的通道。
#
# 背景（NVDA / NDX 两轮实测审计）：`collect.py` + `collect_index.py` 一共会写 33 个
# 健康键，而 RULES 只登记了其中 19 个。查不到时 `RULES.get(name)` 返回 None ⇒
# `cls` 被判成 `"?"`、`decisive` 被判成 **False**（旧默认值）⇒ **fail-open**：
# 该通道整段丢失，却因为「非决定性」而不被 `_precheck --check` 要求写进简报。
# 也就是说：**最危险的那类缺口（没人认得它）恰好最容易被放行。**
# 本例最典型的是 `macro:*` —— 2026-11-01 NVDA 首轮 5 条 FRED 通道整片 500 时，
# 台账把它们记成 `cls="?" / decisive=False`，简报一句不写也能过门禁。
#
# 两条修正同时落地，缺一不可：
#   1. 本段**逐条登记**，让每个通道都有明确类别与阻断说明；
#   2. `_rule_for()` 增加前缀回落，`decisive` 的缺省改为 **True**（fail-closed）——
#      今后任何新通道漏登记，都会被当作决定性缺口逼进简报，而不是悄悄放行。
RULES["index:get_stock_data"] = {
    "kw": ["index:get_stock_data", "指数行情", "指数价格序列"],
    "cls": "A", "decisive": True,
    "blocks": "指数自身的日线序列缺失 ⇒ **收盘价、均线、布林、ATR、52 周高低全部不可定**，"
              "价位与止损无处锚定，方向判断失去唯一合法的价格口径",
    "remedy": "重采该通道；若上游持续失败，改用 ETF 代理（QQQ/SPY）**仅作方向参照**，"
              "并声明「指数点位不可由代理换算」",
    "fallback": "无 —— 指数点位没有等价替代品",
}

# 单个技术指标。`{ind}` 由 `_rule_for()` 前缀回落命中。
RULES["indicator"] = {
    "kw": ["indicator", "技术指标", "指标整段不可用"],
    "cls": "B", "decisive": False,
    "blocks": "该指标整段无有效值 ⇒ 若为 `close_50_sma` / `close_200_sma` / `close_10_ema` / "
              "`boll` / `atr` 之一，趋势分界与止损锚点退化（其余指标可交叉佐证，不单独阻断）",
    "remedy": "重采该指标；或换窗口长度重算并声明「窗口已变更」",
    "fallback": "同族指标的相邻窗口（如 50SMA↔60SMA）—— 必须在简报声明口径差异",
}
RULES["index:indicator"] = RULES["indicator"]

# 指数级：成分股聚合估值（NDX/SPX 的 PE、ERP、Forward PE 全部由它派生）。
RULES["aggregate_valuation"] = {
    "kw": ["aggregate_valuation", "聚合估值", "成分股聚合 PE"],
    "cls": "A", "decisive": True,
    "blocks": "无成分股聚合估值 ⇒ **PE / Forward PE / PB / PS / ERP / 盈利收益率全部不可算**，"
              "估值端只能定性描述，任何「贵/便宜」的判断都失去数字依据",
    "remedy": "重采成分股基本面并重新聚合；样本覆盖率 < 90% 时不得出聚合倍数",
    "fallback": "ETF 代理（QQQ/SPY）自身 PE —— ⚠️ 与聚合口径**不可互换**（PB 尤其："
                "ETF 的 PB 是「每份价格/每份账面值」，与成分股权益无关）",
}

RULES["breadth"] = {
    "kw": ["breadth", "市场广度", "站上 200SMA 比例", "涨跌家数"],
    "cls": "A", "decisive": True,
    "blocks": "无市场广度 ⇒ **无法区分「普跌」与「权重拖累」**，"
              "而这两者对结论的方向含义相反（前者是趋势破坏，后者是结构换轨）",
    "remedy": "重采成分股日线并重算广度；样本覆盖率 < 90% 时须声明",
    "fallback": "等权指数 / 中位成分股收益 —— 只能替代「广度」的一半语义",
}

RULES["constituents:info"] = {
    "kw": ["constituents:info", "成分股基本面", "成分股池"],
    "cls": "B", "decisive": False,
    "blocks": "成分股基本面取数失败 ⇒ 聚合估值随之缺失（该情形由 `aggregate_valuation` "
              "单独记为决定性缺口，此处不重复计数）",
    "remedy": "重采；或缩小样本并在简报声明覆盖率",
    "fallback": "—",
}

RULES["constituents:insiders"] = {
    "kw": ["constituents:insiders", "成分股内部人", "内部人聚合"],
    "cls": "B", "decisive": False,
    "blocks": "无成分股内部人聚合 ⇒ 失去「指数级内部人态度」这一辅助信号；"
              "价格、估值、广度均不受影响",
    "remedy": "重采权重股内部人交易",
    "fallback": "—（该信号本身只是情绪佐证，无替代必要）",
}

RULES["etf:get_fundamentals"] = {
    "kw": ["etf:get_fundamentals", "ETF 快照", "QQQ 快照"],
    "cls": "B", "decisive": False,
    "blocks": "ETF 代理快照缺失 ⇒ 少一套交叉校验；**指数估值走聚合口径，不依赖 ETF 快照**",
    "remedy": "重采 ETF 快照",
    "fallback": "成分股聚合口径（本就是主口径）",
}

RULES["etf:top_holdings"] = {
    "kw": ["etf:top_holdings", "前十大权重", "官方权重"],
    "cls": "B", "decisive": False,
    "blocks": "无 ETF 公布的前十大权重 ⇒ 集中度只能用纯市值口径推算，"
              "与官方修正口径可能差 20pp 量级（NDX 实测 46.68% vs 68.24%）",
    "remedy": "重采 ETF 持仓；不可用则明确声明「本次集中度为纯市值口径」",
    "fallback": "纯市值前十合计 —— ⚠️ `OFFICIAL_TOP10_FALLBACK` 常量是历史快照、"
                "会漂移，引用必须声明「兜底常量，非当期值」",
}

RULES["etf:option_structure"] = {
    "kw": ["etf:option_structure", "期权结构", "QQQ 期权"],
    "cls": "A", "decisive": False,
    "blocks": "无 ETF 代理期权结构 ⇒ 失去「市场如何为下行定价」的**唯一**量化证据"
              "（指数本身无期权）；价格与估值不受影响",
    "remedy": "改在美东 09:30–16:00 常规时段重采（CBOE 快照在非交易日不刷新）",
    "fallback": "波动率代理 ^VIX / ^VXN（只能给波动率水平，给不出偏斜与期限结构）",
}

RULES["get_global_news"] = {
    "kw": ["get_global_news", "宏观新闻", "全球市场新闻"],
    "cls": "B", "decisive": False,
    "blocks": "无宏观新闻 ⇒ 政策/地缘的当期叙事缺失；宏观数字（§11 FRED）与跨资产（§14）不受影响",
    "remedy": "重采；或改抓替代源并声明来源变更",
    "fallback": "§11 宏观指标 + §14 跨资产（只给数字，给不出事件叙事）",
}

RULES["get_insider_transactions"] = {
    "kw": ["get_insider_transactions", "内部人交易", "高管增减持"],
    "cls": "B", "decisive": False,
    "blocks": "无个股内部人交易 ⇒ 少一个辅助信号；价格、财报、估值不受影响",
    "remedy": "重采（SEC Form 4 可作独立源）",
    "fallback": "—（该信号只是情绪佐证）",
}

RULES["vol_proxies"] = {
    "kw": ["vol_proxies", "波动率代理", "债券代理", "^VIX", "^TNX"],
    "cls": "B", "decisive": False,
    "blocks": "无波动率/债券代理 ⇒ FRED 一旦同时缺失，波动率环境与无风险利率将**双双没有当日口径**",
    "remedy": "重采代理通道；它与 FRED 是互为备份关系，两者同时失败才升级为决定性缺口",
    "fallback": "FRED 主口径（`macro:*`）",
}

# 宏观：`macro:10y_treasury` / `macro:cpi` / … 统一按通道名前缀回落到这一条。
# 10Y 与 VIX 直接进 ERP 与波动率判断，故整体判为决定性。
RULES["macro"] = {
    "kw": ["macro", "宏观指标", "FRED", "10Y 美债", "DGS10", "FEDFUNDS"],
    "cls": "A", "decisive": True,
    "blocks": "该条宏观序列缺失 ⇒ **ERP（盈利收益率 − 10Y）无法计算**、或通胀/就业/波动率的"
              "当期口径缺失 ⇒ 估值端只能停在绝对倍数，做不出「相对无风险利率贵不贵」的判断",
    "remedy": "重采；FRED 5xx 风暴已在请求层加 6 次指数退避（2026-11-01），仍失败则改采 "
              "ALFRED / BLS / 财政部替代源并声明来源变更",
    "fallback": "§12 波动率与债券代理（^VIX / ^VXN / ^TNX）—— ⚠️ 口径不同，只能给方向",
}
# `prediction:*` 同理按前缀回落到既有的 `prediction` 规则（见 `_rule_for`）。


def _rule_for(name: str) -> dict | None:
    """按通道名取规则：先精确命中，再按 `:` 分段做**最长前缀**回落。

    为什么需要（2026-11-02）：采集器写进 `health` 的键带参数后缀
    （`indicator:close_50_sma`、`macro:10y_treasury`、`prediction:fed_rate_cut`、
    `index:indicator:rsi`），而 RULES 只能按语义族登记一份。原实现 `RULES.get(name)`
    精确查表 ⇒ 这些键**全部落空**、被记成 `cls="?" / decisive=False`。
    """
    if name in RULES:
        return RULES[name]
    parts = name.split(":")
    while parts:
        parts.pop()
        cand = ":".join(parts)
        if cand in RULES:
            return RULES[cand]
    return None


BODY_NOTE = {"stale": "报价陈旧（超过新鲜度闸门）", "unavailable": "通道不可用", "missing": "无数据",
             "empty": "返回为空", "N/A": "上游未提供"}
_VALID_REMEDY_STATUS = {"verified", "calibrated", "verified_exempt", "resolved"}


def _is_remedy_valid(remedy_path: Path | None) -> bool:
    """校验补救副档是否真实有效（防止未校准/核验失败的 JSON 副档将决定性缺口假绿降级）。"""
    if remedy_path is None or not remedy_path.exists():
        return False
    if remedy_path.suffix.lower() != ".json":
        try:
            return bool(remedy_path.read_text(encoding="utf-8", errors="replace").strip())
        except OSError:
            return False
    try:
        data = json.loads(remedy_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        log_gap(f"gap_ledger.remedy_json.{remedy_path.name}", exc)
        return False
    if not isinstance(data, dict) or "error" in data:
        return False
    st = data.get("status")
    return True if st is None else (st in _VALID_REMEDY_STATUS)


def detect_structure_gaps(text: str, ticker: str = "", date: str = "") -> list[dict]:
    """检测证据包内部的**结构异常**——「通道报 ok 但内容结构变了」。

    ★ 2026-10-26 事故（本函数的存在理由）：`sector_fore` 通道报 ok、返回 552 字符，
      但表格**三行无逐行标签**，且首行 revenue 与同通道历史输出差 7.5 倍
      （342,272,565.65 → 45,678,914.19）⇒ 三行数据全部无法确认含义，实际不可用。
      当时全靠人工读表发现，台账一条都没报。本函数把该判断固化。

    判定规则：
      · 「申万行业未来盈利预测」段内，表格数据行 ≥ 2 但标签行 ≤ 1
        ⇒ 行与标签无法一一对应 ⇒ 登记为决定性缺口（C 类，vendor 结构不明）。

    Returns:
        [gap dict]，可直接并入台账 gaps 列表。
    """
    out: list[dict] = []

    # ── §8 内部人交易为空 ⇒ **数据缺失**，不是「没有内部人交易」 ──
    #  ★ 2026-10-26 实测（NFLX）：采集时 §8 返回
    #    `No insider transactions reported for symbol 'NFLX'`，而同一时刻
    #    `yf.Ticker("NFLX").insider_transactions` 直查有 150 条 —— Yahoo 在限流窗口
    #    对 insider 接口返回「无数据的正常响应」，通道健康度照样记 ok。
    #    这类空节若不入台账，下游会把它读成「管理层无卖出」这一**事实判断**。
    m8 = text.find("## 8. 内部人交易")
    if m8 >= 0:
        seg8 = text[m8:m8 + 1200]
        if "No insider transactions reported" in seg8 or "INSIDER_DATA_MISSING" in seg8:
            g = {
                "channel": "insider_transactions", "status": "empty_payload",
                "cls": "C", "decisive": True,
                "blocks": "§8 内部人交易**整节为空**（vendor 返回空表，非「无交易」）⇒ "
                          "**不得**据此判断「管理层无卖出 / 无买入」，"
                          "也不得计算任何内部人买卖比率",
                "remedy": "重采（已内置退避重试）；仍为空则在简报中写「该项数据缺失」",
                "fallback": "无替代源（美国 SEC Form 4 未接入）",
                "label": "insider_transactions",
                "kw": ["内部人", "insider", "该项数据缺失", "无内部人交易"],
            }
            rf = EVID / f"{ticker}_{date}.insider.json"
            if _is_remedy_valid(rf):
                g.update({
                    "status": "resolved",
                    "decisive": False,
                    "resolved_by": rf.relative_to(ROOT).as_posix(),
                    "note": "经外国私人发行人（FPI）身份核验与本土信披规则确认，该项空节属法理豁免而非数据爬取断裂 ⇒ 降级为「口径说明」",
                })
            out.append(g)

    i = text.find("申万行业未来盈利预测")
    if i < 0:
        return out
    seg = text[i:i + 3000]
    # 标签：`**有色金属**（申万一级，pt01801050，预测日 20261025）`
    n_labels = len(re.findall(r"^\*\*[^*\n]+\*\*（", seg, re.M))
    # 数据行：以 `| 数字` 开头
    n_rows = len(re.findall(r"^\|\s*[\d.]", seg, re.M))
    if n_rows >= 2 and n_labels <= 1:
        # ★ 2026-10-29：光报「缺标签」不够 —— 读者会以为猜出年份顺序就能用。
        #   实测三行**行间**隐含市值差 6.85 倍、营收差 11.63 倍，而一个板块只有
        #   一个市值 ⇒ 至多一行有效，任何年份假设都救不回来。必须把这条证据写进
        #   blocks，否则下游仍会挑一行「看起来合理」的 pe 去算前瞻估值。
        _diag = ""
        try:
            _hdr = None
            _rows: list[list[str]] = []
            for _ln in seg.splitlines():
                _s = _ln.strip()
                if _s.startswith("| revenue |"):
                    _hdr = [x.strip() for x in _s.strip("|").split("|")]
                elif _hdr and _s.startswith("|") and re.match(r"^\|\s*[\d.]", _s):
                    _rows.append([x.strip() for x in _s.strip("|").split("|")])
            if _hdr and len(_rows) >= 2:
                _ix = {k: i for i, k in enumerate(_hdr)}
                _caps, _revs = [], []
                for _r in _rows:
                    _pe = float(_r[_ix["pe"]])
                    _np = float(_r[_ix["netProfit"]])
                    _caps.append(_pe * _np)
                    _revs.append(float(_r[_ix["revenue"]]))
                if min(_caps) > 0 and min(_revs) > 0:
                    _dc = max(_caps) / min(_caps)
                    _dr = max(_revs) / min(_revs)
                    if _dc >= 2.0 or _dr >= 2.0:
                        _diag = (f"；**且行间本身不自洽**：各行 PE×净利 得到的隐含市值"
                                 f"相差 **{_dc:.2f} 倍**（{max(_caps):,.0f} vs {min(_caps):,.0f}）、"
                                 f"营收相差 **{_dr:.2f} 倍** —— 一个板块只有一个市值，"
                                 f"**至多一行有效，任何年份顺序假设都救不回来**")
        except (KeyError, ValueError, IndexError, ZeroDivisionError):
            _diag = ""
        out.append({
            "channel": "sector_fore_structure", "status": "structure_unclear",
            "cls": "C", "decisive": True,
            "blocks": f"盈利预测表有 {n_rows} 行数据但只有 {n_labels} 个标签 ⇒ "
                      "行与标签无法一一对应，无法确认各行对应年份/子行业 ⇒ "
                      "**前瞻 PE / 2年净利 CAGR / 远期 PEG 全部不可引用**" + _diag,
            "remedy": "要求上游为每行补标签" + ("**并核对行间口径**" if _diag else "")
                      + "；或改用板块估值横截面（§4.1）与 TTM 口径自算倍数",
            "fallback": "§4.1 板块估值横截面（PE/PB/PCF/PS 分位）+ ETF 聚合估值（§3.1）",
            "label": "sector_fore_structure",
            "kw": ["sector_fore_structure", "前瞻 PE", "净利 CAGR", "远期 PEG", "盈利预测表"],
        })
    return out


def detect_ttm_vendor_gap(text: str, ticker: str = "", date: str = "") -> list[dict]:
    """快照 TTM 每股收益 / 营收 相对年度报表的比值背离过大 ⇒ 倍数不可引用。

    判据：`EPS(TTM) ÷ EPS(FY)` 显著高于 `Revenue(TTM) ÷ Revenue(FY)`。
    成熟公司的净利增速不可能长期比营收高几十个百分点；一旦出现，
    要么有巨额一过性损益（需剔除），要么 TTM 字段错配（需弃用）。
    两种情况都意味着 **PE(TTM) 不能直接引用**。

    实测 GOOG：1.84 ÷ 1.107 = 1.66 倍背离，EPS 增速比营收高 73pp。
    """
    import re as _re
    out: list[dict] = []

    def _grab(pat: str, src: str) -> float | None:
        m = _re.search(pat, src)
        if not m:
            return None
        try:
            return float(m.group(1).replace(",", ""))
        except ValueError:
            return None

    sec3 = text[text.find("## 3."):text.find("## 4.1")]
    if not sec3:
        return out
    eps_ttm = _grab(r"EPS \(TTM\):\s*([\d.,]+)", sec3)
    rev_ttm = _grab(r"Revenue \(TTM\):\s*([\d.,]+)", sec3)
    pe_ttm = _grab(r"PE Ratio \(TTM\):\s*([\d.,]+)", sec3)

    sec41 = text[text.find("## 4.1"):text.find("## 4.2")]
    if not sec41:
        return out
    # §4.1 是 CSV：表头年份在前，取**最新一列**（第二列，第一列是行名）
    rev_fy = _grab(r"^Total Revenue,([\d.]+),", sec41)
    eps_fy = _grab(r"^Diluted EPS,([\d.]+),", sec41)
    if not rev_fy:
        m = _re.search(r"^Total Revenue,([\d.]+)", sec41, _re.M)
        rev_fy = float(m.group(1)) if m else None
    if not eps_fy:
        m = _re.search(r"^Diluted EPS,([\d.]+)", sec41, _re.M)
        eps_fy = float(m.group(1)) if m else None

    if not (eps_ttm and rev_ttm and eps_fy and rev_fy) or eps_fy <= 0 or rev_fy <= 0:
        return out

    eps_r = eps_ttm / eps_fy
    rev_r = rev_ttm / rev_fy
    if rev_r <= 0:
        return out
    divergence = eps_r / rev_r
    growth_gap_pp = (eps_r - rev_r) * 100.0
    if divergence < 1.35 or growth_gap_pp < 25.0:
        return out

    out.append({
        "channel": "snapshot:TTM_vs_FY",
        "status": "used",
        "cls": "C",
        "decisive": True,
        "blocks": (
            f"快照 EPS(TTM) **{eps_ttm}** ÷ 年报稀释 EPS **{eps_fy}** = **{eps_r:.2f} 倍**，"
            f"而营收 TTM/FY 仅 **{rev_r:.3f} 倍**（背离 {divergence:.2f} 倍，"
            f"净利增速比营收高 **{growth_gap_pp:.0f}pp**）⇒ 净利增长无法由经营解释"
            f"（巨额一过性损益，或 TTM 字段错配）⇒ **PE(TTM) {pe_ttm} 不得作为估值锚**"
        ),
        "remedy": (
            "用 §4.1 年报稀释 EPS 与最新季度实际 EPS 重算倍数；"
            "若年报含 `Total Unusual Items`，先按 `净利 − 非经常项×(1−税率)` 剔干净再算"
        ),
        "fallback": (
            f"按年报 EPS {eps_fy} 计算：收盘价 ÷ {eps_fy} = 见派生层；"
            "**引用任何倍数必须写明用的是年报 EPS、季度年化 EPS 还是快照 TTM**"
        ),
        "label": "TTM_vs_FY",
        "kw": ["TTM", "非经常", f"{eps_ttm}", f"{eps_fy}"],
        "note": f"EPS(TTM)/EPS(FY)={eps_r:.2f} vs 营收比={rev_r:.3f}",
    })
    return out


def detect_extended_hours_gap(text: str, ticker: str = "", date: str = "") -> list[dict]:
    """盘后/盘前相对常规收盘的跳空 ≥5% ⇒ 登记为决定性缺口。

    为什么必须独立检测：§14 扩展时段是**采集成功**的通道，通道健康度全绿；
    数值也不矛盾（盘后价就是真实的盘后成交）。既有检测器一律看不见它。
    但它在语义上是决定性的：常规收盘价已不再代表可成交价位，
    而全部技术指标都锚在那个收盘价上。

    实测（2026-10-28 GOOG）：收盘 321.89 → 盘后 290.52（-9.74%，最低 285.05），
    台账当时只有 CBOE 一条，报告若照 321.89 给触发价即为不可执行。
    """
    out: list[dict] = []
    i = text.find("## 14.")
    if i < 0:
        return out
    seg = text[i:text.find("\n---", i) if text.find("\n---", i) > 0 else len(text)]

    # 常规收盘：优先取 §1 关键统计的 latest_close
    close = None
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("- latest_close:"):
            try:
                close = float(s.split(":", 1)[1].strip())
            except ValueError:
                pass
            break

    last_bar = ""
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("- last_bar_date:"):
            last_bar = s.split(":", 1)[1].strip()
            break

    import re as _re
    # | 交易日 | 时段 | 开 | 高 | 低 | 末 | 分钟数 | 成交量 | 参照收盘 | 相对变动 |
    row_re = _re.compile(
        r"^\|\s*(\d{4}-\d{2}-\d{2})\s*\|\s*(盘前|盘后|夜盘)\s*\|\s*([\d.,]+)\s*\|\s*([\d.,]+)\s*\|"
        r"\s*([\d.,]+)\s*\|\s*\**([\d.,]+)\**\s*\|",
        _re.M,
    )
    rows = row_re.findall(seg)
    if not rows:
        return out

    def _f(x: str) -> float:
        return float(x.replace(",", ""))

    # 语义判据：**只有「发生在日线末根收盘之后」的读数**才算「收盘后的跳空」。
    #   · 盘后（D）：D 收盘之后的成交 ⇒ 要求 D ≥ last_bar（更早的盘后已被次日日线吸收）
    #   · 盘前（D）：D 开盘之前的成交，参照的是 D-1 收盘 ⇒ 只有当 D > last_bar
    #     （即末根已是 D-1）时它才在收盘之后；D == last_bar 的盘前发生在**当日收盘之前**，跳过。
    #
    # ★ 2026-11-12 修①：原判据 `d != last_bar → skip` 把**比末根更新**的读数也跳过 ——
    #   盘前采集时 数据基准日 = D、日线末根 = D-1，当日盘前恰恰是最新且最决定性的一条
    #   （实测 NVDA 2026-11-12 盘前 153.50 / -11.64% 被整条漏检）。
    # ★ 2026-11-13 修②：只放开成 `d >= last_bar` 又造出**假阳性** ——
    #   11-12 自己的盘前 151.00（参照 11-11 收盘 173.73，-13.08%）被拿去和 11-12 收盘
    #   166.19 相比，得出「收盘 166.19 之后盘前跌到 151.00（-9.14%）」这种时序倒置的
    #   决定性缺口。盘前与盘后的参照系不同，必须分开判。
    for d, sess, _o, _h, lo_s, lastp in rows:
        if last_bar:
            if sess == "盘后" and d < last_bar:
                continue
            if sess in ("盘前", "夜盘") and d <= last_bar:
                continue
        if close is None or close <= 0:
            continue
        p = _f(lastp)
        mv = (p / close - 1.0) * 100.0
        if abs(mv) < 5.0:
            continue
        lo = _f(lo_s)
        # 参照收盘的归属要按**时段**说清楚：盘后相对「当日」收盘，盘前相对「前一交易日」收盘。
        # ★ 2026-11-12：原句恒写「{d} 常规收盘 {close} 之后」，盘前采集时会说成
        #   「2026-11-12 常规收盘 173.73」—— 而 11-12 根本没有收盘（bar 还没生成），
        #   173.73 是 11-11 的。决定性缺口里的事实句必须能逐字站住。
        ref_desc = (
            f"{d} 常规收盘 **{close:.2f}** 之后，{sess}价格已到 **{p:.2f}**"
            if sess == "盘后" else
            f"前一交易日（{last_bar or '日线末根'}）常规收盘 **{close:.2f}** 之后，"
            f"{d} {sess}价格已到 **{p:.2f}**"
        )
        out.append({
            "channel": f"extended_hours_gap:{d}",
            "status": "used",
            "cls": "S",  # 时点不对：常规时段已收盘，价格发生在扩展时段
            "decisive": True,
            "blocks": (
                f"{ref_desc}"
                f"（{mv:+.2f}%，{sess}最低 {lo:.2f}）⇒ **常规收盘价与全部技术指标"
                f"（MA / MACD / RSI / BOLL / ATR 均以 {close:.2f} 计算）已不代表可成交价位**；"
                f"任何以该收盘价推导的触发价 / 止损 / 目标都不再可执行"
            ),
            "remedy": (
                "① 若已知是财报/事件驱动，把事件反应价当作「跳空后参考价」显式写进简报，"
                "交易方案一律以跳空后价格带表达并标注不可成交区间；"
                "② 需要以真实收盘价作锚，则等下一交易日 09:30-16:00 常规时段收盘后重采"
            ),
            "fallback": (
                f"扩展时段末价 {p:.2f} / 扩展时段最低 {lo:.2f}（**流动性低、点差宽，"
                "只作事件反应证据，不得用于止损 / 目标 / 估值锚定**）；"
                "技术指标仍用常规收盘口径并声明已滞后一个跳空"
            ),
            "label": "extended_hours_gap",
            "kw": ["盘后", "盘前", "跳空", "扩展时段", f"{p:.2f}"],
            "note": f"{sess} {p:.2f} vs 常规收盘 {close:.2f} = {mv:+.2f}%",
        })
    return out


def parse_evidence(ticker: str, date: str) -> dict:
    p = EVID / f"{ticker}_{date}.md"
    if not p.exists():
        return {"error": f"证据包不存在: {p.relative_to(ROOT).as_posix()}"}
    t = p.read_text(encoding="utf-8", errors="replace")
    m = re.search(r"成功:\s*(\d+)\s*/\s*(\d+)", t)
    n_ok, n_tot = (int(m.group(1)), int(m.group(2))) if m else (None, None)
    bad = re.search(r"(?:非全绿通道\*\*?|失败或不可用):\s*(.+)", t)
    channels = []
    if bad:
        for item in re.split(r"[、,，]", bad.group(1).strip().rstrip("。")):
            item = item.strip()
            if not item or item in ("无", "none", "None", "无（全绿）", "—"):
                continue
            name, _, status = item.partition("=")
            channels.append((name.strip(), status.strip() or "unavailable"))
    # §3 被上游扣留 = 事实上的 profile 缺口
    withheld = bool(re.search(r"Profile fundamentals are withheld", t))
    # ★ 2026-10-17：期权是否走了 CBOE 延迟报价回退（非盘中采集）。
    #   判据是采集器写进证据包的「采集时点」行 —— **不新增副档**，避免副档与证据包各自漂移。
    cboe_fallback = bool(re.search(r"切\s*CBOE\s*官方延迟报价", t)) and "回退 yfinance 主源" not in t
    return {"n_ok": n_ok, "n_total": n_tot, "channels": channels, "profile_withheld": withheld,
            "cboe_fallback": cboe_fallback, "path": p.relative_to(ROOT).as_posix()}


def _collect_text_structure_gaps(ticker: str, date: str) -> list[dict]:
    """读取证据包文本，汇总结构异常、盘后/盘前跳空与 TTM 厂商口径背离缺口。"""
    ev = EVID / f"{ticker}_{date}.md"
    if not ev.exists():
        return []
    try:
        txt = ev.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        log_gap(f"gap_ledger.read_evidence.{ev.name}", exc)
        return []
    gaps: list[dict] = []
    gaps.extend(detect_structure_gaps(txt, ticker=ticker, date=date))
    gaps.extend(detect_extended_hours_gap(txt, ticker=ticker, date=date))
    gaps.extend(detect_ttm_vendor_gap(txt, ticker=ticker, date=date))
    return gaps


def _collect_channel_gaps(ticker: str, date: str, info: dict) -> list[dict]:
    """把证据包非全绿通道与 §3 profile 扣留转成缺口台账条目。"""
    gaps: list[dict] = []
    for name, status in info["channels"]:
        rule = _rule_for(name)
        g = {
            "channel": name,
            "status": status,
            "cls": (rule or {}).get("cls", "?"),
            "decisive": bool((rule or {}).get("decisive", True)),
            "blocks": (rule or {}).get("blocks", "**未归类：请把该通道登记进 _gap_ledger.py 的 RULES 表**"),
            "remedy": (rule or {}).get("remedy", "人工归类"),
            "fallback": (rule or {}).get("fallback", "—"),
            "label": name,
            "kw": (rule or {}).get("kw", [name]),
        }
        rf = (rule or {}).get("remedy_file")
        if rf:
            remedy_path = EVID / f"{ticker}_{date}.{rf}"
            if _is_remedy_valid(remedy_path):
                g.update({
                    "status": "resolved",
                    "decisive": False,
                    "resolved_by": remedy_path.relative_to(ROOT).as_posix(),
                    "note": "采集时确缺该通道，但补救产物已落地 ⇒ 降级为「口径说明」，引用时标明口径即可",
                })
        if status == "not_applicable":
            g.update({
                "status": "resolved",
                "decisive": False,
                "note": "该通道在本数据源下按设计不适用（非缺口）；"
                        "引用相关读数时须标明来源与快照时点",
            })
        gaps.append(g)

    if info["profile_withheld"]:
        rule = RULES["profile"]
        rf = rule.get("remedy_file")
        remedy_path = EVID / f"{ticker}_{date}.{rf}" if rf else None
        if _is_remedy_valid(remedy_path):
            gaps.append({
                "channel": "profile (§3 快照)",
                "status": "resolved",
                "cls": rule["cls"],
                "decisive": False,
                "blocks": rule["blocks"],
                "remedy": rule["remedy"],
                "fallback": rule["fallback"],
                "label": "profile",
                "kw": rule["kw"],
                "resolved_by": remedy_path.relative_to(ROOT).as_posix(),
                "note": "采集时确缺该通道，但补救产物已落地 ⇒ 降级为「口径说明」，引用时标明口径即可",
            })
        else:
            gaps.append({
                "channel": "profile (§3 快照)",
                "status": "withheld",
                "cls": rule["cls"],
                "decisive": rule["decisive"],
                "blocks": rule["blocks"],
                "remedy": rule["remedy"],
                "fallback": rule["fallback"],
                "label": "profile",
                "kw": rule["kw"],
            })
    return gaps


def _collect_snapshot_gaps(ticker: str, date: str) -> list[dict]:
    """调用快照内部自洽性检测器并汇总缺口（已落地 TTM 补救副档时降级为 resolved）。"""
    try:
        from _verify_snapshot_consistency import check as _check_snapshot
    except ImportError:
        from wb_analysis._verify_snapshot_consistency import check as _check_snapshot
    gaps: list[dict] = []
    for f in _check_snapshot(ticker, date):
        rule = RULES.get(f["label"], {})
        g = {
            "channel": f"snapshot:{f['label']}",
            "status": f["severity"],
            "cls": rule.get("cls", "C"),
            "decisive": bool(rule.get("decisive", True)),
            "blocks": rule.get("blocks", f["detail"]),
            "remedy": rule.get("remedy", "用 SEC 自算 TTM 交叉验证后再决定是否引用"),
            "fallback": rule.get("fallback", "SEC 自算 TTM 口径的倍数"),
            "label": f["label"],
            "kw": rule.get("kw", [f["label"]]),
            "note": f["detail"],
        }
        rf = rule.get("remedy_file")
        if rf:
            remedy_path = EVID / f"{ticker}_{date}.{rf}"
            if _is_remedy_valid(remedy_path):
                g.update({
                    "status": "resolved",
                    "decisive": False,
                    "resolved_by": remedy_path.relative_to(ROOT).as_posix(),
                    "note": "经 SEC 已申报季报自算 TTM 交叉验证，排除了 vendor 派生口径扭曲 ⇒ 降级为「口径说明」",
                })
        gaps.append(g)
    return gaps


def _collect_option_parity_gaps(ticker: str, date: str) -> list[dict]:
    """检查指数/ETF 证据 JSON 中的期权平价股息率与成分股聚合股息率是否背离 >2x。"""
    jpath = EVID / f"{ticker}_{date}.json"
    if not jpath.exists():
        return []
    try:
        data = json.loads(jpath.read_text(encoding="utf-8"))
        opt = data.get("option_structure") or {}
        val = data.get("valuation") or {}
        q_opt = opt.get("div_yield_used")
        q_agg = val.get("agg_div_yield_pct")
        if q_opt is None or q_agg is None:
            return []
        q_opt_pct = float(q_opt) * 100.0
        q_agg_f = float(q_agg)
        if q_agg_f <= 0 or q_opt_pct <= 0:
            return []
        ratio = q_opt_pct / q_agg_f
        if ratio > 2.0 or ratio < 0.5:
            rule = RULES["option_chain_parity_mismatch"]
            return [{
                "channel": "option_chain_parity_mismatch",
                "status": "mismatch",
                "cls": rule["cls"],
                "decisive": rule["decisive"],
                "blocks": rule["blocks"].format(q_opt=q_opt_pct, q_agg=q_agg_f, ratio=ratio),
                "remedy": rule["remedy"],
                "fallback": rule["fallback"],
                "label": "option_chain_parity_mismatch",
                "kw": rule["kw"],
                "note": f"div_yield_used={q_opt_pct:.2f}% vs 聚合 {q_agg_f:.2f}% = {ratio:.2f}x",
            }]
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, KeyError, TypeError) as exc:
        log_gap(f"gap_ledger.option_parity.{jpath.name}", exc)
    return []


def _read_sidecar_json(path: Path, tag: str) -> tuple[dict | None, str | None]:
    """读取核验副档 JSON；损坏或非 dict 时记录 log_gap 并返回错误说明（fail-closed）。"""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        log_gap(f"gap_ledger.{tag}.{path.name}", exc)
        return None, f"副档损坏无法解析（{type(exc).__name__}: {exc}）"
    if not isinstance(raw, dict):
        err = f"副档格式异常（期望 JSON object，实际 {type(raw).__name__}）"
        log_gap(f"gap_ledger.{tag}.{path.name}", err)
        return None, err
    return raw, None


def _collect_verification_sidecar_gaps(ticker: str, date: str) -> list[dict]:
    """读取 `.edgar.json` 与 `.earnings.json` 核验副档；文件存在但损坏时按 fail-closed 登记缺口。"""
    gaps: list[dict] = []

    sc = EVID / f"{ticker}_{date}.edgar.json"
    if sc.exists():
        rule = RULES["edgar_raw"]
        st, err = _read_sidecar_json(sc, "edgar_sidecar")
        if err is not None:
            gaps.append({
                "channel": "edgar_raw",
                "status": "corrupt",
                "cls": "C",
                "decisive": True,
                "blocks": rule["blocks"],
                "remedy": rule["remedy"],
                "fallback": rule["fallback"],
                "label": "edgar_raw",
                "kw": rule["kw"],
                "note": err,
            })
        elif st is not None and st.get("status") != "verified":
            stat = st.get("status")
            cls, dec = {
                "mismatch": ("C", True),
                "taxonomy_missing": ("A", True),
                "partial": ("A", False),
                "fetch_failed": ("B", False),
            }.get(stat, ("A", False))
            gaps.append({
                "channel": "edgar_raw",
                "status": stat,
                "cls": cls,
                "decisive": dec,
                "blocks": rule["blocks"],
                "remedy": rule["remedy"],
                "fallback": rule["fallback"],
                "label": "edgar_raw",
                "kw": rule["kw"],
                "note": st.get("detail", ""),
            })
        elif st is not None:
            gaps.append({
                "channel": "edgar_raw",
                "status": "resolved",
                "cls": rule["cls"],
                "decisive": False,
                "blocks": rule["blocks"],
                "remedy": rule["remedy"],
                "fallback": rule["fallback"],
                "label": "edgar_raw",
                "kw": rule["kw"],
                "resolved_by": sc.relative_to(ROOT).as_posix(),
                "note": st.get("detail", ""),
            })

    eq = EVID / f"{ticker}_{date}.earnings.json"
    if eq.exists():
        rule = RULES["earnings_quality"]
        eqst, err = _read_sidecar_json(eq, "earnings_sidecar")
        if err is not None:
            gaps.append({
                "channel": "earnings_quality",
                "status": "corrupt",
                "cls": "C",
                "decisive": True,
                "blocks": rule["blocks"],
                "remedy": rule["remedy"],
                "fallback": rule["fallback"],
                "label": "earnings_quality",
                "kw": rule["kw"],
                "note": err,
            })
        elif eqst is not None and eqst.get("status") in ("FAIL", "WARN"):
            gaps.append({
                "channel": "earnings_quality",
                "status": eqst.get("status"),
                "cls": rule["cls"],
                "decisive": eqst.get("status") == "FAIL",
                "blocks": rule["blocks"],
                "remedy": rule["remedy"],
                "fallback": rule["fallback"],
                "label": "earnings_quality",
                "kw": rule["kw"],
                "note": eqst.get("detail", ""),
            })
    return gaps


def _collect_cboe_fallback_gap(ticker: str, date: str, info: dict) -> list[dict]:
    """若非盘中采集触发了 CBOE 延迟报价回退，登记跨时点口径缺口。"""
    if not info.get("cboe_fallback"):
        return []
    rule = RULES["CBOE_fallback_used"]
    g = {
        "channel": "CBOE_fallback_used",
        "status": "used",
        "cls": rule["cls"],
        "decisive": rule["decisive"],
        "blocks": rule["blocks"],
        "remedy": rule["remedy"],
        "fallback": rule["fallback"],
        "label": "CBOE_fallback_used",
        "kw": rule["kw"],
        "note": "非盘中采集 ⇒ 期权走 CBOE 官方延迟报价；"
                "所取 IV / 偏斜 / 期限结构为**上一时段收盘快照**（15 分钟延迟），"
                "与项目自建 BSM 反解口径**不可混用**。",
    }
    rf = rule.get("remedy_file")
    if rf:
        remedy_path = EVID / f"{ticker}_{date}.{rf}"
        if _is_remedy_valid(remedy_path):
            g.update({
                "status": "resolved",
                "decisive": False,
                "resolved_by": remedy_path.relative_to(ROOT).as_posix(),
                "note": "已完成期权快照时点与口径校准说明，收盘级下行保护与偏斜可用 ⇒ 降级为「口径说明」",
            })
    return [g]


def build(ticker: str, date: str) -> dict:
    info = parse_evidence(ticker, date)
    if "error" in info:
        return info
    gaps: list[dict] = []
    gaps.extend(_collect_text_structure_gaps(ticker, date))
    gaps.extend(_collect_channel_gaps(ticker, date, info))
    gaps.extend(_collect_snapshot_gaps(ticker, date))
    gaps.extend(_collect_option_parity_gaps(ticker, date))
    gaps.extend(_collect_verification_sidecar_gaps(ticker, date))
    gaps.extend(_collect_cboe_fallback_gap(ticker, date, info))
    return {
        "ticker": ticker,
        "as_of": date,
        "evidence": info["path"],
        "channels_ok": info["n_ok"],
        "channels_total": info["n_total"],
        "gaps": gaps,
        "decisive_count": sum(1 for g in gaps if g["decisive"]),
        "resolved_count": sum(1 for g in gaps if g.get("status") == "resolved"),
        "unclassified": [g["channel"] for g in gaps if g["cls"] == "?"],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("ticker")
    ap.add_argument("date")
    ap.add_argument("--check", default=None, help="给草稿目录，校验决定性缺口是否在简报里声明")
    # ★ 2026-10-19：门禁（_precheck）调用本工具时不应改动仓库状态 ——
    #   铁律 50「判据函数不得带副作用」。此前 `--check` 也会重写 gaps.json，
    #   导致「跑一次门禁 = 改一次台账」，resolved 状态在检查过程中被刷新。
    ap.add_argument("--no-write", action="store_true",
                    help="只计算不落盘（门禁调用时使用）")
    args = ap.parse_args(argv)

    led = build(args.ticker, args.date)
    if "error" in led:
        print(f"✗ {led['error']}")
        return 1

    out = EVID / f"{args.ticker}_{args.date}.gaps.json"
    if not args.no_write:
        out.write_text(json.dumps(led, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")

    print("=" * 100)
    _res = led.get("resolved_count", 0)
    print(f"数据缺口台账：{args.ticker} {args.date}　（通道 {led['channels_ok']}/{led['channels_total']}，"
          f"未解决缺口 {len(led['gaps']) - _res} 条，其中**决定性 {led['decisive_count']} 条**；"
          f"已解决 {_res} 条）")
    print("=" * 100)
    if not led["gaps"]:
        print("  ✓ 无缺口")
    for g in led["gaps"]:
        if g.get("status") == "resolved":
            print(f"\n  [{g['channel']}] ✓ 已解决（降级为口径说明）")
            print(f"      补救产物：{g.get('resolved_by', '—')}")
            print(f"      须知　　：{g.get('note', '')}")
            continue
        tag = "★决定性" if g["decisive"] else "        "
        print(f"\n  [{g['channel']}] 状态={g['status']}  类别={g['cls']}  {tag}")
        print(f"      挡掉了：{g['blocks']}")
        print(f"      怎么补：{g['remedy']}")
        print(f"      代理　：{g['fallback']}")
    if led["unclassified"]:
        print(f"\n  ⚠ 未归类通道 {led['unclassified']} —— 请登记进 RULES 表，否则「决定性」判断会漏")
    print(f"\n[台账] {out.relative_to(ROOT).as_posix()}")

    if args.check:
        draft = Path(args.check)
        brief = draft / "0_brief.md"
        if not brief.exists():
            print(f"\n✗ 简报不存在：{brief}")
            return 2
        text = brief.read_text(encoding="utf-8")
        decisive = [g for g in led["gaps"] if g["decisive"]]
        missing = [g for g in decisive
                   if not any(k in text for k in (g.get("kw") or [g["label"]]))]
        print(f"\n[门禁] 决定性缺口 {len(decisive)} 条，简报中未声明 {len(missing)} 条")
        for g in missing:
            print(f"    ✗ 未声明：{g['channel']}（它挡掉了：{g['blocks'][:40]}…）")
        if missing:
            print("  ⇒ **决定性缺口必须在简报里逐条声明**：缺它的后果是「下游角色不知道这里有洞」，"
                  "可能凭空补出一个方向性结论。")
            return 1
        if decisive:
            print("  ✓ 全部决定性缺口已在简报中声明")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
