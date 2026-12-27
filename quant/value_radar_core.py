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

import re
import statistics
from dataclasses import asdict, dataclass, field
from typing import Any

from wb_analysis._bull_gate import BULL_GATE_ALLOW, evaluate_bull_gate

_CN_ST_RE = re.compile(r"^(?:\*?ST|S\*?ST)", re.IGNORECASE)

# ── 统一阈值常量（单一定义源）────────────────────────────────────────────────
MIN_CAP_US_USD = 2e9          # 美股市值底线：20 亿美元
MIN_TURNOVER_US_USD = 1e7     # 美股日均成交额底线：1,000 万美元
MIN_CAP_CN_CNY = 1e10         # A 股市值底线：100 亿元
MIN_TURNOVER_CN_CNY = 5e7     # A 股日成交额底线：5,000 万元

MIN_OCF_NI_RATIO = 0.80       # 非金融经营现金流 / 净利润底线
MAX_ROE_ROIC_GAP_PP = 25.0    # 非金融 ROE - ROIC 最大允许裂口（仅在 ROIC<20% 且高杠杆时拦截）
HIGH_ROIC_EXEMPT_PCT = 20.0   # 真实高资本回报（ROIC>=20%）绝不误判为假 ROE
MAX_DEBT_ASSETS_PCT = 65.0    # 非金融资产负债率上限（%）
MAX_DEBT_EQUITY_PCT = 150.0   # 缺资产负债率时的有息/总负债权益比上限（%）
NP_CUT_REJECT_RATIO = 1.25    # A 股 归母净利 / 扣非净利 >=1.25 直接剔除（DOMAINS.md）
NP_CUT_WARN_RATIO = 1.10      # A 股 1.10~1.25 软警示降权
CYCLICAL_PEAK_PE = 12.0       # 周期顶点陷阱：低 PE (<12) 且高 5Y PB 分位 (>=70%) 或高于 5Y ROE 中枢
CYCLICAL_PEAK_PB_PCT = 70.0
CYCLICAL_PEAK_LOW_PE = 10.0   # 强周期单期盈利顶：PE <10 且 ROE>=20% 或 FCF>=12%
CYCLICAL_PEAK_ROE_PCT = 20.0
CYCLICAL_PEAK_FCF_PCT = 12.0
CYCLICAL_SURGE_CAGR_PCT = 50.0  # 强周期 3 年净利暴增 >=50% 且 ROIC 偏低（防造船/订单高峰接盘）

GARP_MIN_CAGR3_PCT = 6.0      # GARP 3 年复合增速底线（%）
GARP_MIN_ROIC_PCT = 10.0      # GARP ROIC 底线（%），高于 A/美股常规 WACC
GARP_MIN_ROE_PCT = 12.0       # 缺 ROIC 时的 ROE 底线（%）
GARP_MAX_PE = 28.0            # GARP 有效 PE 硬上限（准入门槛，不再自证为低估锚点）
GARP_MAX_PEG = 1.60           # GARP PEG 上限（增速封顶 30%，防周期尖峰拉低 PEG）
GARP_GROWTH_CAP_PCT = 30.0    # PEG 与优先分增速封顶（%）
GARP_MAX_NI_DROP_PCT = -15.0  # 当期净利同比跌超 15% 拦截（防“增收不增利”伪错杀）

VALUE_MIN_DIV_PCT = 3.0       # 高息深价值股息率底线（%）
VALUE_MIN_FCF_YIELD_PCT = 5.0 # 高息深价值 FCF 收益率底线（%）（非金融）
REIT_MIN_DIV_PCT = 3.5        # REIT 现金分派底线（%）
REIT_MIN_FCF_YIELD_PCT = 4.5  # REIT 现金流收益率底线（%；替代受折旧扭曲的 GAAP PE）
VALUE_MAX_PE_CORE = 18.0      # 非金融深价值 PE 上限
VALUE_MAX_PE_FIN = 10.0       # 金融深价值 PE 上限
VALUE_MIN_ROE_PCT = 8.0       # 深价值 ROE 底线（%）
VALUE_MAX_PAYOUT_PCT = 95.0   # 派息率可持续上限（%）（优先按 FCF 派息率判定）
REIT_MAX_PAYOUT_PCT = 120.0   # REIT 法定分配 >=90%，放宽上限并提示人工核 AFFO

HONEST_CAVEAT = (
    "本看板为「四层排雷研究漏斗」，核心价值是排除假便宜/价值陷阱并将全市场压缩为高信噪比候选；"
    "优先级分仅用于安排 12 角色深度投研的先后顺序，不代表统计显著的超额收益预测"
    "（本仓 17 年基本面与 26 年趋势行业中性化回测详情见 docs/SCREENER.md）。"
)

_FINANCIAL_KEYS = (
    "financial", "bank", "insurance", "broker", "capital market",
    "银行", "保险", "证券", "多元金融", "非银金融", "信托", "期货",
)
_REIT_KEYS = (
    "reit", "real estate investment trust", "不动产信托",
)
_CYCLICAL_KEYS = (
    "energy", "oil", "gas", "coal", "mining", "metal", "steel", "chemical",
    "shipping", "marine", "real estate", "basic materials", "commodity",
    "shipbuilding", "heavy machinery", "airlines", "residential construction",
    "homebuilding", "solar", "data storage", "semiconductor memory",
    "石油", "石化", "煤炭", "有色", "钢铁", "化工", "基础化工", "航运",
    "港口", "船舶", "造船", "海工", "工程机械", "重工", "房地产",
    "建筑材料", "水泥", "农林牧渔", "养殖",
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
    pe_norm: float | None = None            # 美股正常化/经营性 PE（仅 EQ 派生）；A 股扣非 PE
    pe_fwd: float | None = None             # 参考前瞻 PE（不参与 effective_pe 裁定）
    pb: float | None = None
    pb_pct_5y: float | None = None          # 5 年历史 PB 分位（0~100；CN=westock，US=EDGAR时点）
    pb_pct_5y_is_proxy: bool = False        # 保留扩展位（仅在估算分位时置 True）
    ps_ttm: float | None = None
    pcf_ttm: float | None = None
    roe_pct: float | None = None            # ROE (%)
    roe_med_5y_pct: float | None = None     # 5 年 ROE 中枢（%；用于识别单期盈利顶点）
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
    deep_audited: bool = True               # 是否已完成深度财务/收益质量审计（轻量快照为 False）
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
    deep_audited: bool = True
    data_coverage: str = ""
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
    universe_size: int = 0
    deep_audited_count: int = 0
    garp_rows: list[EvaluationRow] = field(default_factory=list)
    value_rows: list[EvaluationRow] = field(default_factory=list)
    rejected_rows: list[EvaluationRow] = field(default_factory=list)
    pending_rows: list[EvaluationRow] = field(default_factory=list)
    etf_rows: list[Any] = field(default_factory=list)
    etf_rejected_rows: list[Any] = field(default_factory=list)
    failed_records: list[dict[str, str]] = field(default_factory=list)
    caveat: str = HONEST_CAVEAT
    notes: list[str] = field(default_factory=list)


_CYCLICAL_TICKERS = frozenset({
    "SNDK", "MU", "WDC", "STX", "UAL", "DAL", "AAL", "LUV",
    "600295.SS", "601919.SS",
})
_CYCLICAL_NAME_KEYS = (
    "船舶", "造船", "海工", "重工", "航运", "海运", "海控", "远洋",
    "铝业", "铜业", "锡业", "锂业", "金业", "稀土", "硅业",
    "煤业", "矿业", "钢铁", "特钢", "化肥", "石化", "航空",
    "sandisk", "micron", "western digital", "seagate", "airlines", "airline",
)


def classify_sector_bucket(sector: str, industry: str, name: str = "", ticker: str = "") -> str:
    """将中英文行业名归类为 `reit` / `financial` / `cyclical` / `core`（纯函数；代码覆写 + `sector+industry` 优先）。"""
    if ticker and ticker.strip().upper() in _CYCLICAL_TICKERS:
        return "cyclical"
    blob = f"{sector or ''} {industry or ''}".lower()
    if any(k in blob for k in _REIT_KEYS):
        return "reit"
    if any(k in blob for k in _FINANCIAL_KEYS):
        return "financial"
    if any(k in blob for k in _CYCLICAL_KEYS):
        return "cyclical"
    name_low = (name or "").lower()
    if name_low and any(k in name_low for k in _CYCLICAL_NAME_KEYS):
        return "cyclical"
    return "core"


def effective_pe(m: StockMetrics) -> float | None:
    """保守估值 PE：若存在更高（更严）的正常化/扣非 PE，优先采用它，防止假便宜漏网。"""
    cands = [v for v in (m.pe_ttm, m.pe_norm) if v is not None and 0 < v < 1000]
    if not cands:
        return None
    return round(max(cands), 2)


def compute_sector_medians(items: list[StockMetrics]) -> dict[tuple[str, str], dict[str, Any]]:
    """计算行业中性化估值中位数；明确区分真同行（≥3 家且非「未分类」）与市场兜底。"""
    by_sec: dict[tuple[str, str], list[StockMetrics]] = {}
    by_mkt: dict[str, list[StockMetrics]] = {}
    for m in items:
        by_mkt.setdefault(m.market, []).append(m)
        sec = (m.sector or m.industry or "未分类").strip() or "未分类"
        by_sec.setdefault((m.market, sec), []).append(m)

    def _meds(group: list[StockMetrics]) -> tuple[dict[str, float], int]:
        pes = [p for x in group if (p := effective_pe(x)) is not None]
        pbs = [x.pb for x in group if x.pb is not None and 0 < x.pb < 50]
        out: dict[str, float] = {}
        if pes:
            out["pe"] = float(statistics.median(pes))
        if pbs:
            out["pb"] = float(statistics.median(pbs))
        return out, len(pes)

    mkt_meds = {mkt: _meds(grp)[0] for mkt, grp in by_mkt.items()}
    result: dict[tuple[str, str], dict[str, Any]] = {}
    for key, grp in by_sec.items():
        mkt, sec = key
        base: dict[str, Any] = dict(mkt_meds.get(mkt, {}))
        sec_m, valid_pe_cnt = _meds(grp)
        is_peer = sec != "未分类" and valid_pe_cnt >= 3
        if is_peer:
            base.update(sec_m)
        base["is_sector_peer"] = is_peer
        base["peer_count"] = valid_pe_cnt
        result[key] = base
    return result


def _check_non_financial_quality(m: StockMetrics, bucket: str, fails: list[str]) -> None:
    """非金融/非REIT质量与杠杆排雷（含负净资产、现金流双缺与不误杀高 ROIC 的杠杆失真校验）。"""
    if (m.pb is not None and m.pb <= 0) or (m.debt_equity_pct is not None and m.debt_equity_pct < 0):
        fails.append("负净资产(资不抵债/巨额回购缩权益)")
    if bucket == "financial":
        return

    if m.deep_audited and bucket != "reit" and m.ocf_ni_ratio is None and m.fcf_yield_pct is None:
        fails.append("现金流数据双缺(OCF/净利与FCF均缺失)")
    if m.ocf_ni_ratio is not None and m.ocf_ni_ratio < MIN_OCF_NI_RATIO:
        fails.append(f"现金含金量不足(OCF/净利={m.ocf_ni_ratio:.2f}<{MIN_OCF_NI_RATIO:.1f})")
    if m.fcf_yield_pct is not None and m.fcf_yield_pct <= 0:
        fails.append(f"自由现金流为负(FCF收益率={m.fcf_yield_pct:.1f}%)")
    if bucket == "reit":
        return

    high_lev = (
        (m.debt_assets_pct is not None and m.debt_assets_pct > MAX_DEBT_ASSETS_PCT)
        or (m.debt_equity_pct is not None and m.debt_equity_pct > 120.0)
    )
    if (
        m.roe_pct is not None
        and m.roic_pct is not None
        and m.roic_pct < HIGH_ROIC_EXEMPT_PCT
        and (m.roe_pct - m.roic_pct) > MAX_ROE_ROIC_GAP_PP
        and high_lev
    ):
        fails.append(
            f"杠杆放大ROE失真(ROE-ROIC={m.roe_pct - m.roic_pct:.1f}pp>{MAX_ROE_ROIC_GAP_PP:.0f}pp且高负债)"
        )

    if m.debt_assets_pct is not None and m.debt_assets_pct > MAX_DEBT_ASSETS_PCT:
        fails.append(f"负债率偏高({m.debt_assets_pct:.1f}%>{MAX_DEBT_ASSETS_PCT:.0f}%)")
    elif (
        m.debt_assets_pct is None
        and m.debt_equity_pct is not None
        and m.debt_equity_pct > MAX_DEBT_EQUITY_PCT
    ):
        fails.append(f"杠杆偏高(D/E={m.debt_equity_pct:.0f}%>{MAX_DEBT_EQUITY_PCT:.0f}%)")


def _check_cyclical_peak_traps(m: StockMetrics, bucket: str, pe_eff: float | None, fails: list[str]) -> None:
    """周期顶点低 PE 陷阱拦截：兼顾高 5Y PB 分位、高于 5Y ROE 中枢与强周期单期高 ROE/FCF/订单爆发峰值。"""
    if pe_eff is None:
        return
    if pe_eff < CYCLICAL_PEAK_PE and m.pb_pct_5y is not None and m.pb_pct_5y >= CYCLICAL_PEAK_PB_PCT:
        fails.append(
            f"周期顶点低PE陷阱(PE={pe_eff:.1f}x但5年PB分位={m.pb_pct_5y:.0f}%≥{CYCLICAL_PEAK_PB_PCT:.0f}%)"
        )
    if (
        pe_eff < CYCLICAL_PEAK_PE
        and m.roe_med_5y_pct is not None
        and m.roe_med_5y_pct > 0
        and m.roe_pct is not None
        and m.roe_pct >= CYCLICAL_PEAK_ROE_PCT
        and m.roe_pct >= m.roe_med_5y_pct * 1.50
    ):
        fails.append(
            f"盈利高点低PE陷阱(PE={pe_eff:.1f}x且ROE={m.roe_pct:.1f}%远高于5年中枢{m.roe_med_5y_pct:.1f}%)"
        )
    elif (
        bucket == "cyclical"
        and pe_eff < CYCLICAL_PEAK_LOW_PE
        and (
            (m.roe_pct is not None and m.roe_pct >= CYCLICAL_PEAK_ROE_PCT)
            or (m.fcf_yield_pct is not None and m.fcf_yield_pct >= CYCLICAL_PEAK_FCF_PCT)
        )
    ):
        fails.append(
            f"周期盈利顶点陷阱(强周期PE={pe_eff:.1f}x伴随单期ROE/FCF峰值)"
        )
    elif (
        bucket == "cyclical"
        and m.ni_cagr3_pct is not None
        and m.ni_cagr3_pct >= CYCLICAL_SURGE_CAGR_PCT
        and (m.roic_pct is None or m.roic_pct < 12.0)
    ):
        fails.append(
            f"强周期盈利爆发顶(3年净利CAGR={m.ni_cagr3_pct:.1f}%≥{CYCLICAL_SURGE_CAGR_PCT:.0f}%但ROIC偏低)"
        )
    elif (
        pe_eff < CYCLICAL_PEAK_LOW_PE
        and m.roe_med_5y_pct is None
        and m.roe_pct is not None
        and m.roe_pct >= 50.0
        and m.drawdown_52w_pct is not None
        and m.drawdown_52w_pct <= -40.0
    ):
        fails.append(
            f"极端单期暴利低PE陷阱(缺5年ROE中枢、PE={pe_eff:.1f}x、ROE={m.roe_pct:.1f}%且较52周高点回撤{m.drawdown_52w_pct:.1f}%)"
        )


def evaluate_common_red_flags(m: StockMetrics, bucket: str) -> tuple[list[str], list[str]]:
    """第 1+2 层通用硬排雷（不区分赛道），返回 `(hard_fails, warnings)`。"""
    fails: list[str] = []
    warns: list[str] = []
    if m.market == "CN":
        name_clean = (m.name or "").strip().replace(" ", "")
        if _CN_ST_RE.match(name_clean) or "退市" in name_clean:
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
    if not m.deep_audited:
        fails.append("未完成深度财务审计(仅轻量快照)")
    elif m.market == "US" and m.eq_ok is None:
        fails.append("未完成美股收益质量深检(eq_ok缺失)")
    if m.eq_ok is False:
        fails.extend(f"收益质量FAIL:{r}" for r in (m.eq_reasons or ("未通过Q3/Q4/Q5",)))
    warns.extend(f"收益质量提示:{w}" for w in m.eq_warns)

    if m.np_to_cut_ratio is not None:
        if m.np_to_cut_ratio >= NP_CUT_REJECT_RATIO or m.np_to_cut_ratio < 0:
            fails.append(f"非经常损益占比过高(归母/扣非={m.np_to_cut_ratio:.2f}x)")
        elif m.np_to_cut_ratio >= NP_CUT_WARN_RATIO:
            warns.append(f"扣非偏离警示(归母/扣非={m.np_to_cut_ratio:.2f}x)")

    _check_non_financial_quality(m, bucket, fails)
    _check_cyclical_peak_traps(m, bucket, pe_eff, fails)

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
    sector_med: dict[str, Any],
    common_fails: list[str],
) -> tuple[bool, list[str], list[str], float]:
    """赛道一：GARP 稳健成长低估评估（纯函数；独立双锚，PEG 采用保守盈利/营收增速并封顶）。"""
    fails = list(common_fails)
    tags: list[str] = []
    if bucket in ("financial", "cyclical", "reit"):
        fails.append(f"GARP赛道隔离({bucket}不与非周期成长混比)")

    if m.roic_pct is not None:
        if m.roic_pct < GARP_MIN_ROIC_PCT:
            fails.append(f"ROIC不足({m.roic_pct:.1f}%<{GARP_MIN_ROIC_PCT:.0f}%)")
    elif m.roe_pct is not None:
        if m.roe_pct < GARP_MIN_ROE_PCT:
            fails.append(f"ROE不足({m.roe_pct:.1f}%<{GARP_MIN_ROE_PCT:.0f}%)")
    else:
        fails.append("缺ROIC与ROE数据")

    rev_g = m.rev_cagr3_pct if m.rev_cagr3_pct is not None else m.rev_yoy_pct
    ni_g = m.ni_cagr3_pct if m.ni_cagr3_pct is not None else m.ni_yoy_pct
    if rev_g is None:
        fails.append("缺多年营收增速")
    elif rev_g < GARP_MIN_CAGR3_PCT:
        label = "3年营收CAGR" if m.rev_cagr3_pct is not None else "营收同比"
        fails.append(f"{label}偏低({rev_g:.1f}%<{GARP_MIN_CAGR3_PCT:.0f}%)")
    if m.ni_cagr3_pct is not None and m.ni_cagr3_pct < 0:
        fails.append(f"3年净利CAGR为负({m.ni_cagr3_pct:.1f}%)")
    if m.ni_yoy_pct is not None and m.ni_yoy_pct < GARP_MAX_NI_DROP_PCT:
        fails.append(f"当期净利大幅下滑({m.ni_yoy_pct:.1f}%<{GARP_MAX_NI_DROP_PCT:.0f}%)")

    if ni_g is not None:
        if ni_g > 0 and rev_g is not None and rev_g > 0:
            peg_g = min(rev_g, ni_g, GARP_GROWTH_CAP_PCT)
        elif ni_g > 0:
            peg_g = min(ni_g, GARP_GROWTH_CAP_PCT)
        else:
            peg_g = None  # 净利增速<=0 时严禁拿营收增速伪造 PEG
    elif rev_g is not None and rev_g > 0:
        peg_g = min(rev_g, GARP_GROWTH_CAP_PCT)
    else:
        peg_g = None

    pe_eff = effective_pe(m)
    sec_pe = sector_med.get("pe")
    is_peer = bool(sector_med.get("is_sector_peer"))
    if pe_eff is not None and pe_eff > GARP_MAX_PE:
        fails.append(f"估值偏贵(有效PE={pe_eff:.1f}x>{GARP_MAX_PE:.0f}x)")

    val_anchors = 0
    if pe_eff is not None and sec_pe:
        if is_peer and pe_eff <= sec_pe * 0.95:
            val_anchors += 1
            tags.append("行业折价")
        elif not is_peer and pe_eff <= sec_pe * 0.90:
            tags.append("市场折价")
    if pe_eff is not None and peg_g and (pe_eff / peg_g) <= GARP_MAX_PEG:
        val_anchors += 1
        tags.append("PEG合理")
    if m.fcf_yield_pct is not None and m.fcf_yield_pct >= 3.5:
        val_anchors += 1
        tags.append("现金流充裕")
    if m.pb_pct_5y is not None and m.pb_pct_5y <= 45.0:
        val_anchors += 1
        tags.append("PB历史低位")
    if val_anchors < 2:
        fails.append(f"独立低估锚点不足({val_anchors}<2)")

    if m.drawdown_52w_pct is not None and m.drawdown_52w_pct <= -12.0 and (peg_g or 0) >= 10.0:
        tags.insert(0, "错杀成长型")
    elif not fails:
        tags.insert(0, "稳健折价型")

    score = 0.0
    if not fails and pe_eff:
        g_part = min(35.0, max(0.0, (peg_g or 0.0) * 1.15))
        q_part = min(30.0, max(0.0, (m.roic_pct or m.roe_pct or 0.0) * 1.1))
        v_part = min(25.0, max(0.0, (GARP_MAX_PE - pe_eff) * 1.2))
        c_part = min(10.0, max(0.0, min(m.fcf_yield_pct or 0.0, 10.0) * 1.0))
        score = round(g_part + q_part + v_part + c_part, 1)
    return not fails, fails, list(dict.fromkeys(tags)), score


def _check_payout_sustainability(
    m: StockMetrics, bucket: str, fails: list[str], warns: list[str]
) -> None:
    """派息可持续性校验：非金融优先看 FCF 覆盖（避免误杀一次性减值股），REIT 走法定高派息例外。"""
    div, fcf = m.div_yield_pct, m.fcf_yield_pct
    if bucket == "reit":
        warns.append("REIT赛道(法定高派息/高杠杆，请人工复核AFFO与到期债务)")
        if fcf and fcf > 0 and div and (div / fcf * 100.0) > REIT_MAX_PAYOUT_PCT:
            fails.append(f"REIT派息超现金流覆盖(股息/FCF={div / fcf * 100.0:.0f}%>{REIT_MAX_PAYOUT_PCT:.0f}%)")
        return
    if bucket != "financial" and div and div > 0 and fcf and fcf > 0:
        fcf_payout = (div / fcf) * 100.0
        if fcf_payout > VALUE_MAX_PAYOUT_PCT:
            fails.append(f"派息超FCF覆盖(股息/FCF={fcf_payout:.0f}%>{VALUE_MAX_PAYOUT_PCT:.0f}%)")
        elif m.payout_ratio_pct is not None and m.payout_ratio_pct > VALUE_MAX_PAYOUT_PCT:
            warns.append(f"GAAP派息率偏高({m.payout_ratio_pct:.0f}%，但FCF可覆盖:{fcf_payout:.0f}%)")
        return
    if m.payout_ratio_pct is not None and m.payout_ratio_pct > VALUE_MAX_PAYOUT_PCT:
        fails.append(f"派息不可持续(派息率={m.payout_ratio_pct:.0f}%>{VALUE_MAX_PAYOUT_PCT:.0f}%)")


def _value_check(
    m: StockMetrics,
    bucket: str,
    sector_med: dict[str, Any],
    rf_yield_pct: float | None,
    common_fails: list[str],
) -> tuple[bool, list[str], list[str], list[str], float, float | None]:
    """赛道二：高息深价值现金奶牛评估（纯函数；金融桶禁用 FCF 准入/打分并提示资产质量）。"""
    fails = list(common_fails)
    val_warns: list[str] = []
    tags: list[str] = []
    pe_eff = effective_pe(m)
    max_pe = VALUE_MAX_PE_FIN if bucket == "financial" else VALUE_MAX_PE_CORE
    if bucket != "reit" and pe_eff is not None and pe_eff > max_pe:
        fails.append(f"深价值PE超限({pe_eff:.1f}x>{max_pe:.0f}x)")

    if bucket != "reit" and (m.roe_pct is None or m.roe_pct < VALUE_MIN_ROE_PCT):
        roe_s = f"{m.roe_pct:.1f}%" if m.roe_pct is not None else "缺失"
        fails.append(f"深价值ROE偏低({roe_s}<{VALUE_MIN_ROE_PCT:.0f}%)")

    div = m.div_yield_pct
    fcf = m.fcf_yield_pct
    div_spread = round(div - rf_yield_pct, 2) if (div is not None and rf_yield_pct is not None) else None
    yield_ok = False
    if bucket == "reit":
        if div is not None and div >= REIT_MIN_DIV_PCT and fcf is not None and fcf >= REIT_MIN_FCF_YIELD_PCT:
            yield_ok = True
            tags.extend(["REIT收息", "现金流覆盖"])
        if div_spread is not None and div_spread <= 0 and div is not None and div >= REIT_MIN_DIV_PCT:
            val_warns.append(f"REIT股息率({div:.2f}%)低于10Y无风险利率({rf_yield_pct:.2f}%)")
        if not yield_ok:
            fails.append(f"REIT现金回报不足(需股息率≥{REIT_MIN_DIV_PCT:.1f}%且FCF收益率≥{REIT_MIN_FCF_YIELD_PCT:.1f}%)")
    else:
        if div is not None and div >= VALUE_MIN_DIV_PCT:
            if div_spread is not None and div_spread <= 0:
                val_warns.append(f"股息率({div:.2f}%)低于10Y无风险利率({rf_yield_pct:.2f}%)")
            else:
                yield_ok = True
                tags.append("高息奶牛")
        if bucket != "financial" and fcf is not None and fcf >= VALUE_MIN_FCF_YIELD_PCT:
            yield_ok = True
            tags.append("高FCF收益")
        if not yield_ok:
            if bucket == "financial":
                fails.append("金融深价值股息率不足(需≥3%且跑赢10Y无风险利率)")
            elif div is not None and div >= VALUE_MIN_DIV_PCT and div_spread is not None and div_spread <= 0:
                fails.append(
                    f"股息率({div:.2f}%)未跑赢10Y无风险利率({rf_yield_pct:.2f}%)且FCF收益率<{VALUE_MIN_FCF_YIELD_PCT:.0f}%"
                )
            else:
                fails.append(
                    f"股东现金回报不足(股息率<{VALUE_MIN_DIV_PCT:.0f}%且FCF收益率<{VALUE_MIN_FCF_YIELD_PCT:.0f}%)"
                )

    _check_payout_sustainability(m, bucket, fails, val_warns)
    if bucket == "financial":
        val_warns.append("金融业需人工复核资产质量(不良率/拨备覆盖/资本充足率或险企P/EV)")

    if m.pb is not None and 0 < m.pb < 1.0:
        tags.append("破净防御")
    if m.pb_pct_5y is not None and m.pb_pct_5y <= 40.0:
        tags.append("5Y低PB分位")
    if pe_eff is not None and sector_med.get("pe") and pe_eff <= sector_med["pe"] * 0.90:
        tags.append("行业深折价" if sector_med.get("is_sector_peer") else "市场折价")
    if bucket == "financial":
        tags.append("金融底仓")
    elif bucket == "cyclical":
        tags.append("周期现金牛")
    elif bucket == "reit":
        tags.append("REIT收息")

    score = 0.0
    if not fails and pe_eff:
        capped_div = min(div or 0.0, 8.0)
        if bucket == "financial":
            d_part = min(45.0, max(0.0, capped_div * 6.0))
            q_part = min(20.0, max(0.0, (m.roe_pct or 0.0) * 1.2))
            v_part = min(20.0, max(0.0, (max_pe - pe_eff) * 2.0))
            if m.pb_pct_5y is not None:
                p_part = min(15.0, max(0.0, (50.0 - m.pb_pct_5y) * 0.35))
                score = round(d_part + q_part + v_part + p_part, 1)
            else:
                score = round((d_part + q_part + v_part) * (100.0 / 85.0), 1)
        else:
            capped_fcf = min(fcf or 0.0, 12.0)
            d_part = min(40.0, max(0.0, capped_div * 5.2))
            f_part = min(30.0, max(0.0, capped_fcf * 2.5))
            v_part = min(20.0, max(0.0, (max_pe - pe_eff) * 1.5))
            if m.pb_pct_5y is not None:
                p_part = min(10.0, max(0.0, (50.0 - m.pb_pct_5y) * 0.25))
                score = round(d_part + f_part + v_part + p_part, 1)
            else:
                score = round((d_part + f_part + v_part) * (100.0 / 90.0), 1)
    return not fails, fails, val_warns, list(dict.fromkeys(tags)), score, div_spread


def _build_data_coverage(m: StockMetrics) -> str:
    """生成单行数据覆盖度标记，避免把缺项当默认值默默通过或丢弃。"""
    parts: list[str] = ["已深检" if m.deep_audited else "仅轻量快照"]
    if m.market == "US":
        parts.append("EQ已核" if m.eq_ok is not None else "缺EQ")
    if "hithink" in m.data_sources:
        parts.append("同花顺已核")
    if "yfinance_cn_fallback" in m.data_sources:
        parts.append("财报YF兜底")
    if m.pb_pct_5y is not None:
        parts.append("5Y_PB分位(估算)" if m.pb_pct_5y_is_proxy else "5Y_PB分位")
    else:
        parts.append("缺5Y_PB分位")
    return " · ".join(parts)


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
    bucket = classify_sector_bucket(m.sector, m.industry, m.name, m.ticker)
    sec_key = (m.market, (m.sector or m.industry or "未分类").strip() or "未分类")
    smed = sector_meds.get(sec_key, {})
    rf = cn_rf_yield_pct if m.market == "CN" else us_rf_yield_pct

    common_fails, warns = evaluate_common_red_flags(m, bucket)
    if not m.deep_audited:
        # 轻量快照：不对其空三表伪造“缺ROE/ROIC”淘汰文案；仅保留真实 Layer-1 硬红线（含数学无损双轨边界）
        real_l1 = [f for f in common_fails if not f.startswith("未完成深度财务审计")]
        pe_eff_fast = effective_pe(m)
        if bucket == "reit":
            if (m.div_yield_pct or 0.0) < REIT_MIN_DIV_PCT:
                real_l1.append(f"REIT股息率不足({m.div_yield_pct or 0.0:.2f}%<{REIT_MIN_DIV_PCT:.1f}%)")
        else:
            if pe_eff_fast is None:
                real_l1.append("亏损或无有效PE(PE≤0/缺失)")
            else:
                max_any = VALUE_MAX_PE_FIN if bucket == "financial" else (VALUE_MAX_PE_CORE if bucket == "cyclical" else GARP_MAX_PE)
                if pe_eff_fast > max_any:
                    real_l1.append(f"估值超双轨上限({bucket}有效PE={pe_eff_fast:.1f}x>{max_any:.0f}x)")
            if bucket == "financial" and (m.div_yield_pct or 0.0) < VALUE_MIN_DIV_PCT:
                real_l1.append(f"金融深价值股息率不足({m.div_yield_pct or 0.0:.2f}%<{VALUE_MIN_DIV_PCT:.1f}%)")
        msg = tuple(real_l1) if real_l1 else ("未进入本轮深检配额(轻量快照，非质量淘汰)",)
        garp_ok = val_ok = False
        garp_fails, val_fails = list(msg), list(msg)
        garp_tags, val_tags = [], []
        garp_score = val_score = 0.0
        div_spread = (
            round(m.div_yield_pct - rf, 2)
            if (m.div_yield_pct is not None and rf is not None)
            else None
        )
    else:
        garp_ok, garp_fails, garp_tags, garp_score = _garp_check(m, bucket, smed, common_fails)
        val_ok, val_fails, val_warns, val_tags, val_score, div_spread = _value_check(
            m, bucket, smed, rf, common_fails
        )
        warns = list(dict.fromkeys([*warns, *val_warns]))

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
        ocf_ni_ratio=None if bucket == "financial" else (round(m.ocf_ni_ratio, 2) if m.ocf_ni_ratio is not None else None),
        fcf_yield_pct=None if bucket == "financial" else (round(m.fcf_yield_pct, 2) if m.fcf_yield_pct is not None else None),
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
        deep_audited=m.deep_audited,
        data_coverage=_build_data_coverage(m),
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
    universe_size: int | None = None,
    failed_records: list[dict[str, str]] | None = None,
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
    pending_marker = "未进入本轮深检配额(轻量快照，非质量淘汰)"
    pending_rows = sorted(
        [
            r for r in evaluated
            if not r.garp_passed and not r.value_passed and not r.deep_audited
            and r.garp_reasons == (pending_marker,)
        ],
        key=lambda r: (r.market, r.pe_effective if r.pe_effective is not None else 999.0, r.ticker),
    )
    pending_keys = {(r.market, r.ticker) for r in pending_rows}
    rejected_rows = sorted(
        [
            r for r in evaluated
            if not r.garp_passed and not r.value_passed and (r.market, r.ticker) not in pending_keys
        ],
        key=lambda r: (0 if r.deep_audited else 1, r.market, len(r.garp_reasons) + len(r.value_reasons), r.ticker),
    )
    markets = tuple(sorted({m.market for m in items}))
    deep_cnt = sum(1 for m in items if m.deep_audited)
    return RadarOutput(
        as_of=as_of,
        markets=markets,
        cn_rf_yield_pct=cn_rf_yield_pct,
        us_rf_yield_pct=us_rf_yield_pct,
        bench_20d=dict(bench_20d or {}),
        total_scanned=len(items),
        universe_size=universe_size if universe_size is not None else len(items),
        deep_audited_count=deep_cnt,
        garp_rows=garp_rows,
        value_rows=value_rows,
        rejected_rows=rejected_rows,
        pending_rows=pending_rows,
        failed_records=list(failed_records or []),
        notes=list(notes or []),
    )
