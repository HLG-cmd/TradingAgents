# lifecycle: reusable
# created: 2026-12-26
# usage: from quant.value_radar_core import StockMetrics, run_radar_funnel   （库；由 quant/value_radar.py 调用）
"""双市场·双轨「优质被低估」四层排雷核心引擎（纯函数，零网络 IO）。

设计原则（严格承接 `docs/SCREENER.md` 与 `docs/DOMAINS.md` 的实证教训）：
1. **排雷漏斗而非算命打分**：把全池用硬质检压缩到少数「确实干净、且低估原因清晰」的候选，
   再交给 12 角色深度投研；优先级分仅作研究先后参考，附带诚实回测声明。
2. **四层透明关卡**：
   - 第 1 层（池清洗与赛道隔离）：流动性/市值底线、ST 剔除，金融与强周期单独标签；
     GARP 赛道默认排除金融与强周期，防止周期顶点低 PE 陷阱混入成长榜。
   - 第 2 层（质量与假便宜排雷）：盈利含金量（OCF/净利、FCF>0）、非经常项穿透
     （美股 Q3/Q4/Q5 收益质量门禁；A 股 归母/扣非 >=1.25 剔除、1.10~1.25 警示）、
     防缩股杠杆失真（净利率/ROE >1.8）、多年复合增长（3 年 CAGR）、周期顶点拦截
     （低 PE + 高 5 年 PB 分位）。
   - 第 3 层（多锚点真低估与行业中性化）：行业内相对折价 + FCF 收益率 / 股息利差 / PB 分位，
     并自动输出「低估归因标签」。
   - 第 4 层（右侧防飞刀门控）：直接复用 `wb_analysis._bull_gate.evaluate_bull_gate`（铁律 62），
     把通过标的分为「🟢 右侧确认」与「🟡 左侧观察」，杜绝左侧盲接飞刀。
"""
from __future__ import annotations

import statistics
from dataclasses import asdict, dataclass, field
from typing import Any

from wb_analysis._bull_gate import BULL_GATE_ALLOW, evaluate_bull_gate

# ── 统一阈值常量（单一定义源）────────────────────────────────────────────────
MIN_CAP_US_USD = 2e9          # 美股市值底线：20 亿美元
MIN_TURNOVER_US_USD = 1e7     # 美股日均成交额底线：1,000 万美元
MIN_CAP_CN_CNY = 1e10         # A 股市值底线：100 亿元
MIN_TURNOVER_CN_CNY = 5e7     # A 股日成交额底线：5,000 万元

MIN_OCF_NI_RATIO = 0.80       # 非金融经营现金流 / 净利润底线
MAX_MARGIN_TO_ROE = 1.80      # 非金融 净利率 / ROE 上限（防回购/高杠杆缩权益假 ROE）
MAX_DEBT_ASSETS_PCT = 65.0    # 非金融资产负债率上限（%）
MAX_DEBT_EQUITY_PCT = 150.0   # 缺资产负债率时的有息/总负债权益比上限（%）
NP_CUT_REJECT_RATIO = 1.25    # A 股 归母净利 / 扣非净利 >=1.25 直接剔除（DOMAINS.md）
NP_CUT_WARN_RATIO = 1.10      # A 股 1.10~1.25 软警示降权
CYCLICAL_PEAK_PE = 12.0       # 周期顶点陷阱：低 PE (<12) 且高 5Y PB 分位 (>=70%)
CYCLICAL_PEAK_PB_PCT = 70.0

GARP_MIN_CAGR3_PCT = 6.0      # GARP 3 年复合增速底线（%）
GARP_MIN_ROIC_PCT = 8.0       # GARP ROIC 底线（%）
GARP_MIN_ROE_PCT = 12.0       # 缺 ROIC 时的 ROE 底线（%）
GARP_MAX_PE = 28.0            # GARP 正常化/TTM PE 上限
GARP_MAX_PEG = 1.60           # GARP PEG 上限

VALUE_MIN_DIV_PCT = 3.0       # 高息深价值股息率底线（%）
VALUE_MIN_FCF_YIELD_PCT = 5.0 # 高息深价值 FCF 收益率底线（%）
VALUE_MAX_PE_CORE = 18.0      # 非金融深价值 PE 上限
VALUE_MAX_PE_FIN = 10.0       # 金融深价值 PE 上限
VALUE_MIN_ROE_PCT = 8.0       # 深价值 ROE 底线（%）
VALUE_MAX_PAYOUT_PCT = 95.0   # 派息率可持续上限（%）

HONEST_CAVEAT = (
    "本看板为「四层排雷研究漏斗」，核心价值是排除假便宜/价值陷阱并将全市场压缩为高信噪比候选；"
    "优先级分仅用于安排 12 角色深度投研的先后顺序，不代表统计显著的超额收益预测"
    "（本仓 17 年基本面与 26 年趋势行业中性化回测详情见 docs/SCREENER.md）。"
)

_FINANCIAL_KEYS = (
    "financial", "bank", "insurance", "broker", "capital market",
    "银行", "保险", "证券", "多元金融", "非银金融", "信托", "期货",
)
_CYCLICAL_KEYS = (
    "energy", "oil", "gas", "coal", "mining", "metal", "steel", "chemical",
    "shipping", "marine", "real estate", "basic materials", "commodity",
    "石油", "石化", "煤炭", "有色", "钢铁", "化工", "基础化工", "航运",
    "港口", "房地产", "建筑材料", "水泥", "农林牧渔", "养殖",
)


@dataclass(frozen=True)
class StockMetrics:
    """跨市场统一标准化财务与行情快照（全部百分比均按百分数记，如 15.0 表示 15%）。"""

    ticker: str
    market: str                             # "US" | "CN"
    name: str = ""
    sector: str = ""
    industry: str = ""
    price: float | None = None
    market_cap: float | None = None         # 原始币种（US=USD, CN=CNY）
    daily_turnover: float | None = None     # 日成交额（原始币种）
    pe_ttm: float | None = None
    pe_norm: float | None = None            # 美股正常化/经营性 PE；A 股扣非 PE
    pb: float | None = None
    pb_pct_5y: float | None = None          # 5 年历史 PB 分位（0~100）
    ps_ttm: float | None = None
    pcf_ttm: float | None = None
    roe_pct: float | None = None            # ROE (%)
    roic_pct: float | None = None           # ROIC (%)
    net_margin_pct: float | None = None     # 净利率 (%)
    gross_margin_pct: float | None = None   # 毛利率 (%)
    debt_assets_pct: float | None = None    # 资产负债率 (%)
    debt_equity_pct: float | None = None    # 负债权益比 (%)
    ocf_ni_ratio: float | None = None       # 经营现金流 / 净利润
    fcf_yield_pct: float | None = None      # 自由现金流收益率 (%)
    div_yield_pct: float | None = None      # TTM 股息率 (%)
    payout_ratio_pct: float | None = None   # 现金派息率 (%)
    rev_cagr3_pct: float | None = None      # 3 年营收 CAGR (%)
    ni_cagr3_pct: float | None = None       # 3 年净利 CAGR (%)
    rev_yoy_pct: float | None = None        # 单期营收同比 (%)
    ni_yoy_pct: float | None = None         # 单期净利同比 (%)
    np_to_cut_ratio: float | None = None    # A 股 归母净利 / 扣非净利
    drawdown_52w_pct: float | None = None   # 距 52 周高点回撤（负数，如 -18.5）
    ret_20d_pct: float | None = None
    ret_60d_pct: float | None = None
    bench_ret_20d_pct: float | None = None
    closes: tuple[float, ...] = ()          # 旧→新日收盘序列（供铁律 62 机算）
    eq_ok: bool | None = None               # 美股 `_verify_earnings_quality` 判定
    eq_reasons: tuple[str, ...] = ()
    eq_warns: tuple[str, ...] = ()
    sbc_oi_pct: float | None = None
    mc_fcf_sbc: float | None = None
    hithink_pe_ttm: float | None = None     # 同花顺交叉核验 PE（A 股）
    hithink_pb: float | None = None         # 同花顺交叉核验 PB（A 股）
    data_sources: tuple[str, ...] = ()
    data_note: str = ""


@dataclass(frozen=True)
class EvaluationRow:
    """单只标的四层排雷与双轨裁定结果。"""

    ticker: str
    market: str
    name: str
    sector: str
    industry: str
    sector_bucket: str                      # "core" | "financial" | "cyclical"
    price: float | None
    market_cap_b: float | None              # 美股=十亿美元；A股=亿元
    pe_effective: float | None
    pe_ttm: float | None
    pe_norm: float | None
    pb: float | None
    pb_pct_5y: float | None
    roe_pct: float | None
    roic_pct: float | None
    net_margin_pct: float | None
    ocf_ni_ratio: float | None
    fcf_yield_pct: float | None
    div_yield_pct: float | None
    div_spread_pct: float | None
    rev_cagr3_pct: float | None
    ni_cagr3_pct: float | None
    debt_assets_pct: float | None
    np_to_cut_ratio: float | None
    drawdown_52w_pct: float | None
    vs_sector_pe_pct: float | None          # 相对同行业 PE 中位数折溢价（负=更便宜）
    garp_passed: bool
    value_passed: bool
    garp_reasons: tuple[str, ...] = ()
    value_reasons: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    attribution_tags: tuple[str, ...] = ()
    regime_status: str = "WATCH_LEFT"       # "ALLOW_BULL" | "WATCH_LEFT"
    regime_label: str = "左侧观察"
    regime_vetoes: tuple[str, ...] = ()
    ma20: float | None = None
    vs_ma20_pct: float | None = None
    rs_20d_pct: float | None = None
    hv20_pct: float | None = None
    garp_priority: float = 0.0
    value_priority: float = 0.0
    deep_dive_cmd: str = ""
    data_sources: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RadarOutput:
    """完整双市场·双轨选股结果对象。"""

    as_of: str
    markets: tuple[str, ...]
    cn_rf_yield_pct: float | None
    us_rf_yield_pct: float | None
    bench_20d: dict[str, float | None]
    total_scanned: int
    garp_rows: list[EvaluationRow] = field(default_factory=list)
    value_rows: list[EvaluationRow] = field(default_factory=list)
    rejected_rows: list[EvaluationRow] = field(default_factory=list)
    caveat: str = HONEST_CAVEAT
    notes: list[str] = field(default_factory=list)


def classify_sector_bucket(sector: str, industry: str) -> str:
    """将中英文行业名归类为 `financial` / `cyclical` / `core`（纯函数）。"""
    blob = f"{sector or ''} {industry or ''}".lower()
    if any(k in blob for k in _FINANCIAL_KEYS):
        return "financial"
    if any(k in blob for k in _CYCLICAL_KEYS):
        return "cyclical"
    return "core"


def effective_pe(m: StockMetrics) -> float | None:
    """保守估值 PE：若存在更高（更严）的正常化/扣非 PE，优先采用它，防止假便宜漏网。"""
    cands = [v for v in (m.pe_ttm, m.pe_norm) if v is not None and 0 < v < 1000]
    if not cands:
        return None
    return round(max(cands), 2)


def compute_sector_medians(items: list[StockMetrics]) -> dict[tuple[str, str], dict[str, float]]:
    """计算行业中性化估值中位数；同行不足 3 家时回退到市场整体中位数。"""
    by_sec: dict[tuple[str, str], list[StockMetrics]] = {}
    by_mkt: dict[str, list[StockMetrics]] = {}
    for m in items:
        by_mkt.setdefault(m.market, []).append(m)
        sec = (m.sector or m.industry or "未分类").strip()
        by_sec.setdefault((m.market, sec), []).append(m)

    def _meds(group: list[StockMetrics]) -> dict[str, float]:
        pes = [p for x in group if (p := effective_pe(x)) is not None]
        pbs = [x.pb for x in group if x.pb is not None and 0 < x.pb < 50]
        out: dict[str, float] = {}
        if pes:
            out["pe"] = float(statistics.median(pes))
        if pbs:
            out["pb"] = float(statistics.median(pbs))
        return out

    mkt_meds = {mkt: _meds(grp) for mkt, grp in by_mkt.items()}
    result: dict[tuple[str, str], dict[str, float]] = {}
    for key, grp in by_sec.items():
        mkt = key[0]
        base = dict(mkt_meds.get(mkt, {}))
        if len(grp) >= 3:
            base.update(_meds(grp))
        result[key] = base
    return result


def evaluate_common_red_flags(m: StockMetrics, bucket: str) -> tuple[list[str], list[str]]:
    """第 1+2 层通用硬排雷（不区分赛道），返回 `(hard_fails, warnings)`。"""
    fails: list[str] = []
    warns: list[str] = []
    name_up = (m.name or "").upper()
    if any(tok in name_up for tok in ("ST", "退市", "*ST")):
        fails.append("ST/退市风险股")

    if m.market == "CN":
        if m.market_cap is not None and m.market_cap < MIN_CAP_CN_CNY:
            fails.append(f"市值偏小({m.market_cap / 1e8:.0f}亿<100亿)")
        if m.daily_turnover is not None and m.daily_turnover < MIN_TURNOVER_CN_CNY:
            fails.append(f"流动性不足({m.daily_turnover / 1e4:.0f}万<5000万)")
    else:
        if m.market_cap is not None and m.market_cap < MIN_CAP_US_USD:
            fails.append(f"市值偏小(${m.market_cap / 1e9:.1f}B<$2B)")
        if m.daily_turnover is not None and m.daily_turnover < MIN_TURNOVER_US_USD:
            fails.append(f"流动性不足(${m.daily_turnover / 1e6:.1f}M<$10M)")

    pe_eff = effective_pe(m)
    if pe_eff is None:
        fails.append("亏损或PE缺失/异常")
    if m.eq_ok is False:
        fails.extend(f"收益质量FAIL:{r}" for r in (m.eq_reasons or ("未通过Q3/Q4/Q5",)))
    warns.extend(f"收益质量提示:{w}" for w in m.eq_warns)

    if m.np_to_cut_ratio is not None:
        if m.np_to_cut_ratio >= NP_CUT_REJECT_RATIO or m.np_to_cut_ratio < 0:
            fails.append(f"非经常损益占比过高(归母/扣非={m.np_to_cut_ratio:.2f}x)")
        elif m.np_to_cut_ratio >= NP_CUT_WARN_RATIO:
            warns.append(f"扣非偏离警示(归母/扣非={m.np_to_cut_ratio:.2f}x)")

    if bucket != "financial":
        if m.ocf_ni_ratio is not None and m.ocf_ni_ratio < MIN_OCF_NI_RATIO:
            fails.append(f"现金含金量不足(OCF/净利={m.ocf_ni_ratio:.2f}<{MIN_OCF_NI_RATIO:.1f})")
        if m.fcf_yield_pct is not None and m.fcf_yield_pct <= 0:
            fails.append(f"自由现金流为负(FCF收益率={m.fcf_yield_pct:.1f}%)")
        if (
            m.net_margin_pct is not None
            and m.roe_pct is not None
            and m.roe_pct > 0
            and (m.net_margin_pct / m.roe_pct) > MAX_MARGIN_TO_ROE
        ):
            ratio = m.net_margin_pct / m.roe_pct
            fails.append(f"缩股/杠杆ROE失真(净利率/ROE={ratio:.2f}>{MAX_MARGIN_TO_ROE:.1f})")
        if m.debt_assets_pct is not None and m.debt_assets_pct > MAX_DEBT_ASSETS_PCT:
            fails.append(f"负债率偏高({m.debt_assets_pct:.1f}%>{MAX_DEBT_ASSETS_PCT:.0f}%)")
        elif (
            m.debt_assets_pct is None
            and m.debt_equity_pct is not None
            and m.debt_equity_pct > MAX_DEBT_EQUITY_PCT
        ):
            fails.append(f"杠杆偏高(D/E={m.debt_equity_pct:.0f}%>{MAX_DEBT_EQUITY_PCT:.0f}%)")

    if (
        pe_eff is not None
        and pe_eff < CYCLICAL_PEAK_PE
        and m.pb_pct_5y is not None
        and m.pb_pct_5y >= CYCLICAL_PEAK_PB_PCT
    ):
        fails.append(
            f"周期顶点低PE陷阱(PE={pe_eff:.1f}x但5年PB分位={m.pb_pct_5y:.0f}%≥{CYCLICAL_PEAK_PB_PCT:.0f}%)"
        )

    if (
        m.hithink_pe_ttm is not None
        and m.pe_ttm is not None
        and m.pe_ttm > 0
        and abs(m.hithink_pe_ttm - m.pe_ttm) / m.pe_ttm > 0.25
    ):
        warns.append(f"双源PE口径差异(westock={m.pe_ttm:.1f}x vs 同花顺={m.hithink_pe_ttm:.1f}x)")

    return fails, warns


def _garp_check(
    m: StockMetrics,
    bucket: str,
    sector_med: dict[str, float],
    common_fails: list[str],
) -> tuple[bool, list[str], list[str], float]:
    """赛道一：GARP 稳健成长低估评估（纯函数）。"""
    fails = list(common_fails)
    tags: list[str] = []
    if bucket in ("financial", "cyclical"):
        fails.append(f"GARP赛道隔离({bucket}不与非周期成长混比)")

    cap_ret_ok = False
    if m.roic_pct is not None:
        cap_ret_ok = m.roic_pct >= GARP_MIN_ROIC_PCT
        if not cap_ret_ok:
            fails.append(f"ROIC不足({m.roic_pct:.1f}%<{GARP_MIN_ROIC_PCT:.0f}%)")
    elif m.roe_pct is not None:
        cap_ret_ok = m.roe_pct >= GARP_MIN_ROE_PCT
        if not cap_ret_ok:
            fails.append(f"ROE不足({m.roe_pct:.1f}%<{GARP_MIN_ROE_PCT:.0f}%)")
    else:
        fails.append("缺ROIC与ROE数据")

    growth_anchor = m.rev_cagr3_pct if m.rev_cagr3_pct is not None else m.rev_yoy_pct
    if growth_anchor is None:
        fails.append("缺多年营收增速")
    elif growth_anchor < GARP_MIN_CAGR3_PCT:
        label = "3年营收CAGR" if m.rev_cagr3_pct is not None else "营收同比"
        fails.append(f"{label}偏低({growth_anchor:.1f}%<{GARP_MIN_CAGR3_PCT:.0f}%)")
    if m.ni_cagr3_pct is not None and m.ni_cagr3_pct < 0:
        fails.append(f"3年净利CAGR为负({m.ni_cagr3_pct:.1f}%)")

    pe_eff = effective_pe(m)
    sec_pe = sector_med.get("pe")
    val_anchors = 0
    if pe_eff is not None and pe_eff <= GARP_MAX_PE:
        val_anchors += 1
    elif pe_eff is not None:
        fails.append(f"估值偏贵(有效PE={pe_eff:.1f}x>{GARP_MAX_PE:.0f}x)")
    if pe_eff is not None and sec_pe and pe_eff <= sec_pe * 0.95:
        val_anchors += 1
        tags.append("行业折价")
    if pe_eff is not None and growth_anchor and growth_anchor > 0 and (pe_eff / growth_anchor) <= GARP_MAX_PEG:
        val_anchors += 1
        tags.append("PEG合理")
    if m.fcf_yield_pct is not None and m.fcf_yield_pct >= 3.5:
        val_anchors += 1
        tags.append("现金流充裕")
    if m.pb_pct_5y is not None and m.pb_pct_5y <= 45.0:
        val_anchors += 1
        tags.append("PB历史低位")
    if val_anchors < 2:
        fails.append(f"低估锚点不足({val_anchors}<2)")

    if m.drawdown_52w_pct is not None and m.drawdown_52w_pct <= -12.0 and (growth_anchor or 0) >= 10.0:
        tags.insert(0, "错杀成长型")
    elif not fails:
        tags.insert(0, "稳健折价型")

    score = 0.0
    if not fails and pe_eff:
        g_part = min(35.0, max(0.0, (growth_anchor or 0.0) * 1.4))
        q_part = min(30.0, max(0.0, (m.roic_pct or m.roe_pct or 0.0) * 1.2))
        v_part = min(25.0, max(0.0, (GARP_MAX_PE - pe_eff) * 1.2))
        c_part = min(10.0, max(0.0, (m.fcf_yield_pct or 0.0) * 1.2))
        score = round(g_part + q_part + v_part + c_part, 1)
    return not fails, fails, list(dict.fromkeys(tags)), score


def _value_check(
    m: StockMetrics,
    bucket: str,
    sector_med: dict[str, float],
    rf_yield_pct: float | None,
    common_fails: list[str],
) -> tuple[bool, list[str], list[str], float, float | None]:
    """赛道二：高息深价值现金奶牛评估（纯函数）。"""
    fails = list(common_fails)
    tags: list[str] = []
    pe_eff = effective_pe(m)
    max_pe = VALUE_MAX_PE_FIN if bucket == "financial" else VALUE_MAX_PE_CORE
    if pe_eff is not None and pe_eff > max_pe:
        fails.append(f"深价值PE超限({pe_eff:.1f}x>{max_pe:.0f}x)")

    if m.roe_pct is None or m.roe_pct < VALUE_MIN_ROE_PCT:
        roe_s = f"{m.roe_pct:.1f}%" if m.roe_pct is not None else "缺失"
        fails.append(f"深价值ROE偏低({roe_s}<{VALUE_MIN_ROE_PCT:.0f}%)")

    div = m.div_yield_pct
    fcf = m.fcf_yield_pct
    div_spread = round(div - rf_yield_pct, 2) if (div is not None and rf_yield_pct is not None) else None
    yield_ok = False
    if div is not None and div >= VALUE_MIN_DIV_PCT:
        yield_ok = True
        tags.append("高息奶牛")
    if fcf is not None and fcf >= VALUE_MIN_FCF_YIELD_PCT:
        yield_ok = True
        tags.append("高FCF收益")
    if not yield_ok:
        fails.append(f"股东现金回报不足(股息率<{VALUE_MIN_DIV_PCT:.0f}%且FCF收益率<{VALUE_MIN_FCF_YIELD_PCT:.0f}%)")

    if m.payout_ratio_pct is not None and m.payout_ratio_pct > VALUE_MAX_PAYOUT_PCT:
        fails.append(f"派息不可持续(派息率={m.payout_ratio_pct:.0f}%>{VALUE_MAX_PAYOUT_PCT:.0f}%)")

    if m.pb is not None and m.pb < 1.0:
        tags.append("破净防御")
    if m.pb_pct_5y is not None and m.pb_pct_5y <= 40.0:
        tags.append("5Y低PB分位")
    if pe_eff is not None and sector_med.get("pe") and pe_eff <= sector_med["pe"] * 0.90:
        tags.append("行业深折价")
    if bucket in ("financial", "cyclical"):
        tags.append("金融底仓" if bucket == "financial" else "周期现金牛")

    score = 0.0
    if not fails and pe_eff:
        d_part = min(40.0, max(0.0, (div or 0.0) * 6.5))
        f_part = min(30.0, max(0.0, (fcf or 0.0) * 3.0))
        v_part = min(20.0, max(0.0, (max_pe - pe_eff) * 1.5))
        p_part = min(10.0, max(0.0, (50.0 - (m.pb_pct_5y if m.pb_pct_5y is not None else 50.0)) * 0.25))
        score = round(d_part + f_part + v_part + p_part, 1)
    return not fails, fails, list(dict.fromkeys(tags)), score, div_spread


def build_deep_dive_command(market: str, ticker: str) -> str:
    """生成对应标的的一键 12 角色投研采证命令。"""
    if market == "CN":
        return f"./.venv/Scripts/python.exe wb_analysis/collect_a_stock.py --ticker {ticker}"
    return f"./.venv/Scripts/python.exe wb_analysis/collect.py {ticker}"


def evaluate_candidate(
    m: StockMetrics,
    sector_meds: dict[tuple[str, str], dict[str, float]],
    *,
    cn_rf_yield_pct: float | None = None,
    us_rf_yield_pct: float | None = None,
) -> EvaluationRow:
    """对单只标的执行完整四层排雷 + 铁律 62 门控（纯函数）。"""
    bucket = classify_sector_bucket(m.sector, m.industry)
    sec_key = (m.market, (m.sector or m.industry or "未分类").strip())
    smed = sector_meds.get(sec_key, {})
    rf = cn_rf_yield_pct if m.market == "CN" else us_rf_yield_pct

    common_fails, warns = evaluate_common_red_flags(m, bucket)
    garp_ok, garp_fails, garp_tags, garp_score = _garp_check(m, bucket, smed, common_fails)
    val_ok, val_fails, val_tags, val_score, div_spread = _value_check(m, bucket, smed, rf, common_fails)

    bg = evaluate_bull_gate(
        m.closes,
        ret_20d_pct=m.ret_20d_pct,
        bench_ret_20d_pct=m.bench_ret_20d_pct,
    )
    regime_status = BULL_GATE_ALLOW if bg.status == BULL_GATE_ALLOW else "WATCH_LEFT"
    regime_label = "右侧确认" if regime_status == BULL_GATE_ALLOW else "左侧观察"

    pe_eff = effective_pe(m)
    vs_sec = (
        round((pe_eff / smed["pe"] - 1.0) * 100.0, 1)
        if (pe_eff is not None and smed.get("pe"))
        else None
    )
    cap_b = (
        round(m.market_cap / (1e8 if m.market == "CN" else 1e9), 1)
        if m.market_cap is not None
        else None
    )
    active_tags: list[str] = []
    if garp_ok:
        active_tags.extend(garp_tags)
    if val_ok:
        active_tags.extend(val_tags)
    all_tags = tuple(dict.fromkeys(active_tags))
    return EvaluationRow(
        ticker=m.ticker,
        market=m.market,
        name=m.name or m.ticker,
        sector=m.sector or m.industry or "未分类",
        industry=m.industry or m.sector or "未分类",
        sector_bucket=bucket,
        price=round(m.price, 2) if m.price is not None else None,
        market_cap_b=cap_b,
        pe_effective=pe_eff,
        pe_ttm=round(m.pe_ttm, 2) if m.pe_ttm is not None else None,
        pe_norm=round(m.pe_norm, 2) if m.pe_norm is not None else None,
        pb=round(m.pb, 2) if m.pb is not None else None,
        pb_pct_5y=round(m.pb_pct_5y, 1) if m.pb_pct_5y is not None else None,
        roe_pct=round(m.roe_pct, 1) if m.roe_pct is not None else None,
        roic_pct=round(m.roic_pct, 1) if m.roic_pct is not None else None,
        net_margin_pct=round(m.net_margin_pct, 1) if m.net_margin_pct is not None else None,
        ocf_ni_ratio=round(m.ocf_ni_ratio, 2) if m.ocf_ni_ratio is not None else None,
        fcf_yield_pct=round(m.fcf_yield_pct, 2) if m.fcf_yield_pct is not None else None,
        div_yield_pct=round(m.div_yield_pct, 2) if m.div_yield_pct is not None else None,
        div_spread_pct=div_spread,
        rev_cagr3_pct=round(m.rev_cagr3_pct, 1) if m.rev_cagr3_pct is not None else None,
        ni_cagr3_pct=round(m.ni_cagr3_pct, 1) if m.ni_cagr3_pct is not None else None,
        debt_assets_pct=round(m.debt_assets_pct, 1) if m.debt_assets_pct is not None else None,
        np_to_cut_ratio=round(m.np_to_cut_ratio, 2) if m.np_to_cut_ratio is not None else None,
        drawdown_52w_pct=round(m.drawdown_52w_pct, 1) if m.drawdown_52w_pct is not None else None,
        vs_sector_pe_pct=vs_sec,
        garp_passed=garp_ok,
        value_passed=val_ok,
        garp_reasons=tuple(garp_fails),
        value_reasons=tuple(val_fails),
        warnings=tuple(warns),
        attribution_tags=all_tags,
        regime_status=regime_status,
        regime_label=regime_label,
        regime_vetoes=bg.vetoes,
        ma20=bg.ma20,
        vs_ma20_pct=bg.vs_ma20_pct,
        rs_20d_pct=bg.rs_20d_pct,
        hv20_pct=bg.hv20_pct,
        garp_priority=garp_score,
        value_priority=val_score,
        deep_dive_cmd=build_deep_dive_command(m.market, m.ticker),
        data_sources=m.data_sources,
    )


def run_radar_funnel(
    items: list[StockMetrics],
    *,
    as_of: str,
    cn_rf_yield_pct: float | None = None,
    us_rf_yield_pct: float | None = None,
    bench_20d: dict[str, float | None] | None = None,
    notes: list[str] | None = None,
) -> RadarOutput:
    """运行四层排雷漏斗并产出双轨榜单与透明淘汰审计表（纯函数）。"""
    sector_meds = compute_sector_medians(items)
    evaluated = [
        evaluate_candidate(
            m,
            sector_meds,
            cn_rf_yield_pct=cn_rf_yield_pct,
            us_rf_yield_pct=us_rf_yield_pct,
        )
        for m in items
    ]
    garp_rows = sorted(
        [r for r in evaluated if r.garp_passed],
        key=lambda r: (0 if r.regime_status == BULL_GATE_ALLOW else 1, -r.garp_priority),
    )
    value_rows = sorted(
        [r for r in evaluated if r.value_passed],
        key=lambda r: (0 if r.regime_status == BULL_GATE_ALLOW else 1, -r.value_priority),
    )
    rejected_rows = sorted(
        [r for r in evaluated if not r.garp_passed and not r.value_passed],
        key=lambda r: (r.market, len(r.garp_reasons) + len(r.value_reasons), r.ticker),
    )
    markets = tuple(sorted({m.market for m in items}))
    return RadarOutput(
        as_of=as_of,
        markets=markets,
        cn_rf_yield_pct=cn_rf_yield_pct,
        us_rf_yield_pct=us_rf_yield_pct,
        bench_20d=dict(bench_20d or {}),
        total_scanned=len(items),
        garp_rows=garp_rows,
        value_rows=value_rows,
        rejected_rows=rejected_rows,
        notes=list(notes or []),
    )
