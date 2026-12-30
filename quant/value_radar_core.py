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

import math
import re
import statistics
from dataclasses import asdict, dataclass, field, replace
from typing import Any

from quant.value_radar_events import EventAudit
from quant.value_radar_models import (
    INS_MAX_PE_CN,
    INS_MAX_PE_US,
    check_bank_valuation_and_score,
    check_forward_valuation,
    check_insurance_valuation_and_score,
    check_reit_valuation_and_score,
    classify_action_quadrant,
    classify_valuation_model,
    compute_timing_score,
    normalize_cn_sector_name,
)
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
CYCLICAL_PEAK_PE = 12.0       # 非周期/通用周期顶点陷阱：低 PE (<12) 且高 5Y PB 分位 (>=70%) 或高于 5Y ROE 中枢
CYCLICAL_PEAK_PE_CYC = 18.0   # 强周期高 PB 分位陷阱 PE 上限（与深价值 18x 上限对齐，拦高位周期股如中金黄金/潍柴动力）
CYCLICAL_PEAK_PB_PCT = 70.0
CORE_HIGH_PB_WARN_PCT = 80.0  # 非周期标的 5Y PB 分位 >=80% 时挂估值高位软警示
CYCLICAL_PEAK_LOW_PE = 10.0   # 强周期单期盈利顶：PE <10 且 ROE>=20% 或 FCF>=12%
CYCLICAL_PEAK_ROE_PCT = 20.0
CYCLICAL_PEAK_FCF_PCT = 12.0
CYCLICAL_SURGE_CAGR_PCT = 50.0  # 强周期 3 年净利暴增 >=50% 且 ROIC 偏低（防造船/订单高峰接盘）

GARP_MIN_CAGR3_PCT = 6.0      # GARP 3 年复合增速底线（%）
GARP_MIN_ROIC_PCT = 14.0      # GARP ROIC 底线（%），锁定真正高资本回报龙头
GARP_MIN_ROE_PCT = 16.0       # 缺 ROIC 时的 ROE 底线（%）
GARP_MIN_GROSS_MARGIN_PCT = 22.0  # GARP 非金融护城河底线（毛利率 <22% 且净利率 <10% 剔除）
GARP_MIN_FCF_YIELD_PCT = 2.0  # GARP 真实(扣SBC) FCF 收益率底线（%）
GARP_MAX_PE = 28.0            # GARP 有效 PE 硬上限（准入门槛，不再自证为低估锚点）
GARP_MAX_PEG = 1.60           # GARP PEG 低估锚点线（增速封顶 30%，防周期尖峰拉低 PEG）
GARP_HARD_MAX_PEG = 2.20      # GARP PEG 硬上限（阻断如 CPRT PEG=3.7x 靠其他锚点混入成长低估）
GARP_GROWTH_CAP_PCT = 30.0    # PEG 与优先分增速封顶（%）
GARP_MAX_NI_DROP_PCT = -15.0  # 当期净利同比跌超 15% 拦截（防“增收不增利”伪错杀）

MIN_F_SCORE_HARD_RATIO = 4.0 / 9.0   # 通用硬排雷：仅拦截极端财务恶化（≤3/9）
MIN_F_SCORE_VALUE_RATIO = 6.0 / 9.0  # 深价值破净防雷底线（≥6/9）；GARP 4~5/9 记软警示不误杀扩产龙头
MIN_F_SCORE_RATIO = MIN_F_SCORE_VALUE_RATIO  # 兼容旧引用别名
MIN_FCF_POS_YEARS_3Y = 2      # 近 3 年自由现金流至少 2 年为正（防单年脉冲现金流）
MAX_SHARE_DILUTION_PCT = 3.0  # 近 3 年年化股本净稀释上限（%，金融可转债转股/REIT 独立口径）
MIN_INTEREST_COVERAGE = 4.0   # 非金融/非REIT 利息覆盖倍数底线（EBIT / 利息支出 >= 4x）
MAX_SUPPLIER_INT_DEBT_PCT = 35.0  # 占款型高总负债豁免上限：有息负债/总资产 <=35% 且利息覆盖 >=10x

VALUE_MIN_DIV_PCT = 3.0       # 高息深价值股息率底线（%）
VALUE_MIN_FCF_YIELD_PCT = 5.0 # 高息深价值 FCF 收益率底线（%）（非金融基准，叠加无风险+2.5pp）
VALUE_FCF_RISK_PREMIUM_PP = 2.5   # 非金融深价值 FCF 相对 10Y 无风险利率最低风险溢价（pp）
REIT_MIN_DIV_PCT = 4.0        # REIT 现金分派底线（%；防止低息高估 REIT 混入深价值）
REIT_MIN_FCF_YIELD_PCT = 4.5  # REIT 现金流收益率底线（%；替代受折旧扭曲的 GAAP PE）
REIT_MAX_PB_PCT_5Y = 75.0     # REIT 5 年 PB 分位上限（拦截 5 年最贵区间如 ESS 100%）
REIT_MIN_INT_COV = 2.5        # REIT 利息覆盖倍数底线（拦截高息承压 REIT 如 DOC 1.9x）
REIT_MAX_DILUTION_PCT = 5.0   # REIT 近 3 年年化股本稀释上限（拦截高频增发稀释如 EXR +16%）
VALUE_MAX_PE_CORE = 18.0      # 非金融深价值 PE 上限
VALUE_MAX_PE_FIN = 10.0       # A 股金融深价值 PE 上限
VALUE_MAX_PE_FIN_US = 13.0    # 美股金融深价值 PE 上限（适配美股银行/险企回购估值中枢）
VALUE_MIN_ROE_PCT = 10.0      # 非金融深价值 ROE 底线（%）
VALUE_MIN_ROIC_PCT = 8.0      # 非金融深价值 ROIC 底线（%，挡住高杠杆低回报伪便宜）
FIN_MIN_ROE_PCT = 10.5        # 金融深价值 ROE 底线（%，剔除弱城商行/弱券商）
FIN_MIN_DIV_SPREAD_PP = 2.0   # 金融深价值股息率须跑赢 10Y 无风险利率 >=2.0pp
BANK_MAX_NPL_PCT = 1.50       # 银行不良贷款率红线（%，超线硬拦截如郑州银行 1.67%）
BANK_MIN_PROVISION_PCT = 180.0  # 银行拨备覆盖率硬红线（%，低于 180% 硬拦截如光大/兰州银行）
BANK_WARN_PROVISION_PCT = 200.0  # 银行拨备覆盖率偏紧软警示线（180%–200% 如中国银行 198% 记软警示）
BANK_MIN_CAR_PCT = 11.0       # 银行资本充足率底线（%，逼近监管红线硬拦截）
VALUE_MIN_NET_MARGIN_PCT = 6.0    # 非金融深价值净利率底线（%）
VALUE_MIN_REV_CAGR3_PCT = -5.0    # 深价值防萎缩底线：3 年营收 CAGR >= -5%
VALUE_MIN_NI_CAGR3_PCT = -3.0     # 深价值防萎缩底线：3 年净利 CAGR >= -3%
VALUE_MAX_PAYOUT_PCT = 95.0   # 派息率可持续上限（%）（优先按 FCF 派息率判定）
REIT_MAX_PAYOUT_PCT = 120.0   # REIT 法定分配 >=90%，放宽上限并提示人工核 AFFO
MAX_FIN_PER_SECTOR = 4        # 单市场同金融细分行业最多保留前 4 龙头（防银行/券商刷屏）

HONEST_CAVEAT = (
    "本看板为「四层排雷研究漏斗」，核心价值是排除假便宜/价值陷阱并将全市场压缩为高信噪比候选；"
    "优先级分仅用于安排 12 角色深度投研的先后顺序，不代表统计显著的超额收益预测"
    "（本仓 17 年基本面与 26 年趋势行业中性化回测详情见 docs/SCREENER.md）。"
)

_FINANCIAL_KEYS = (
    "financial", "bank", "insurance", "broker", "capital market",
    "银行", "保险", "证券", "多元金融", "非银金融", "信托", "期货",
)
# 轻资产金融基础设施（支付网络/交易所/评级数据/保险经纪）：高 ROIC 轻资产复利机器，归回 core 而非放贷银行
# 注意：不含 "credit services"（Yahoo 把发卡放贷行 SYF/AXP/COF 也归入 Credit Services），支付网络靠白名单精准识别
_LIGHT_ASSET_FIN_KEYS = (
    "payment", "transaction & payment", "financial exchanges", "financial data",
    "stock exchanges", "insurance brokers",
)
_LIGHT_ASSET_FIN_TICKERS = frozenset({
    "V", "MA", "SPGI", "MCO", "MSCI", "CME", "ICE", "NDAQ", "CBOE", "FDS",
    "AON", "AJG", "MMC", "BRO", "WTW", "FIS", "FISV", "FI", "GPN", "CPAY",
    "JKHY", "PYPL", "XYZ",
})
_REIT_KEYS = (
    "reit", "real estate investment trust", "不动产信托",
)
_CYCLICAL_KEYS = (
    "energy", "oil", "gas", "coal", "mining", "metal", "steel", "chemical",
    "shipping", "marine", "real estate", "basic materials", "materials", "commodity",
    "copper", "gold", "construction materials", "paper & forest", "packaging",
    "shipbuilding", "heavy machinery", "airlines", "residential construction",
    "homebuilding", "solar", "data storage", "semiconductor memory",
    "auto manufacturers", "farm & heavy construction machinery",
    "石油", "石化", "煤炭", "有色", "钢铁", "化工", "基础化工", "航运",
    "港口", "船舶", "造船", "海工", "工程机械", "机械设备", "重工", "房地产",
    "汽车", "汽车零部件", "客车", "重卡",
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
    pe_fwd: float | None = None             # 一致预期 NTM 前瞻 PE（三轨展示 + 盈利断崖防御，不拉低 effective_pe）
    fwd_eps_growth_pct: float | None = None  # 一致预期前瞻 EPS 增速（%）
    analyst_count: int | None = None        # 卖方覆盖机构数（≥3 家触发前瞻盈利断崖硬拦截）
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
    interest_debt_assets_pct: float | None = None  # 有息负债 / 总资产 (%)（用于占款型龙头豁免）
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
    f_score: int | None = None              # Piotroski F-Score 得分（0~9）
    f_score_max: int | None = None          # F-Score 实际可计算项数（一般 6~9）
    fcf_pos_years_3y: int | None = None     # 近 3 年自由现金流为正的年数（0~3）
    fcf_3y_avg_yield_pct: float | None = None   # 近 3 年均 FCF / 当日市值（%）
    fcf_ex_sbc_yield_pct: float | None = None   # 扣 SBC 真实自由现金流收益率（%）
    shareholder_yield_pct: float | None = None  # 股东总回报率 = 股息率 + 净回购率（%）
    share_dilution_3y_pct: float | None = None  # 近 3 年年化股本净变化率（%，负=净回购）
    share_dilution_years_up: int | None = None  # 近 3 年中股本显著扩充(>1.5%)的年数（区分持续稀释 vs 一次性重组/送转）
    interest_coverage: float | None = None  # 利息覆盖倍数（EBIT / 利息支出）
    npl_ratio_pct: float | None = None      # 银行不良贷款率（%，东财 A 股银行原生披露）
    provision_coverage_pct: float | None = None  # 银行拨备覆盖率（%）
    capital_adequacy_pct: float | None = None    # 银行资本充足率（%）
    solvency_ratio_pct: float | None = None      # A 股险企综合偿付能力充足率（%）
    nbv_yoy_pct: float | None = None             # A 股险企寿险 NBV 同比增速（%）
    ins_loss_ratio_pct: float | None = None      # 美股险企赔付率（%，赔付支出/营业收入）
    p_ffo: float | None = None                   # REIT 实算 NAREIT P/FFO
    ffo_yield_pct: float | None = None           # REIT 实算 NAREIT FFO 收益率（%）
    div_to_ffo_pct: float | None = None          # REIT 股息/FFO 派息覆盖比（%）
    ffo_source: str = ""                         # REIT FFO 口径标记（NAREIT_FFO_TTM / NAREIT_FFO_FY）
    fin_to_usd_fx: float = 1.0              # 美股 ADR 财报币种→USD 换算汇率（防 CNY/TWD/JPY 财报 ÷ USD 市值放大 FCF）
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
    gross_margin_pct: float | None = None
    ocf_ni_ratio: float | None = None
    fcf_yield_pct: float | None = None
    fcf_ex_sbc_yield_pct: float | None = None
    fcf_pos_years_3y: int | None = None
    div_yield_pct: float | None = None
    div_spread_pct: float | None = None
    shareholder_yield_pct: float | None = None
    share_dilution_3y_pct: float | None = None
    rev_cagr3_pct: float | None = None
    ni_cagr3_pct: float | None = None
    debt_assets_pct: float | None = None
    interest_coverage: float | None = None
    npl_ratio_pct: float | None = None
    provision_coverage_pct: float | None = None
    capital_adequacy_pct: float | None = None
    f_score: int | None = None
    f_score_max: int | None = None
    np_to_cut_ratio: float | None = None
    drawdown_52w_pct: float | None = None
    vs_sector_pe_pct: float | None = None   # 相对同行业 PE 中位数折溢价（负=更便宜）
    is_sector_peer: bool = False            # True=同行业≥3家同行中位数；False=全市场兜底基准
    garp_passed: bool = False
    value_passed: bool = False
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
    valuation_model: str = "core"           # "core" | "cyclical" | "bank" | "insurance" | "fin_other" | "reit"
    pe_fwd: float | None = None
    fwd_eps_growth_pct: float | None = None
    analyst_count: int | None = None
    fair_pb: float | None = None
    pb_roe_discount_pct: float | None = None
    solvency_ratio_pct: float | None = None
    nbv_yoy_pct: float | None = None
    ins_loss_ratio_pct: float | None = None
    p_ffo: float | None = None
    ffo_yield_pct: float | None = None
    div_to_ffo_pct: float | None = None
    fundamental_score: float = 0.0          # 纯基本面+估值安全边际评分（0~100，零趋势输入）
    timing_score: float = 0.0               # 纯技术入场时机评分（0~100，零基本面输入）
    action_quadrant: str = "—"              # 四象限策略动作标签
    event_status: str = "UNCHECKED"         # "CLEAR" | "YELLOW" | "RED" | "UNCHECKED"
    event_flags: tuple[str, ...] = ()
    event_sources: tuple[str, ...] = ()
    event_checked_count: int = 0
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


_FINANCIAL_NAME_KEYS = (
    "银行", "农商行", "张家港行", "证券", "保险", "人寿", "财险", "期货", "信托", "金控",
    "bancorp", "bank ", "financial", "insurance", "securities",
)
_REIT_NAME_KEYS = ("reit", "不动产信托", "realty", "properties trust", "property trust")


def classify_sector_bucket(sector: str, industry: str, name: str = "", ticker: str = "") -> str:
    """将中英文行业名归类为 `reit` / `financial` / `cyclical` / `core`（纯函数；代码覆写 + 轻资产非银释放 + 名称兜底）。"""
    up_tk = ticker.strip().upper() if ticker else ""
    if up_tk in _CYCLICAL_TICKERS:
        return "cyclical"
    if up_tk in _LIGHT_ASSET_FIN_TICKERS:
        return "core"
    blob = f"{sector or ''} {industry or ''}".lower()
    if any(k in blob for k in _REIT_KEYS):
        return "reit"
    if any(k in blob for k in _LIGHT_ASSET_FIN_KEYS):
        return "core"
    if any(k in blob for k in _FINANCIAL_KEYS):
        return "financial"
    if any(k in blob for k in _CYCLICAL_KEYS):
        return "cyclical"
    name_low = (name or "").lower()
    if name_low:
        unclassified = not blob.strip() or all(tok == "未分类" for tok in blob.split())
        if unclassified:
            if any(k in name_low for k in _REIT_NAME_KEYS):
                return "reit"
            if any(k in name_low for k in _FINANCIAL_NAME_KEYS):
                return "financial"
        if any(k in name_low for k in _CYCLICAL_NAME_KEYS):
            return "cyclical"
    return "core"


def classify_regime_state(vetoes: tuple[str, ...], bg_status: str) -> tuple[str, str]:
    """将铁律 62 门控细分为三档：右侧确认 / 右侧过热(防追高) / 左侧观察。"""
    if bg_status == BULL_GATE_ALLOW:
        return BULL_GATE_ALLOW, "右侧确认"
    has_left_or_weak = any(
        v.startswith(("TREND_BROKEN", "INSUFFICIENT_BARS", "RS20_WEAK"))
        for v in vetoes
    )
    if vetoes and not has_left_or_weak and any(v.startswith("OVEREXTENDED_CHASE") for v in vetoes):
        return "OVERHEAT", "右侧过热"
    return "WATCH_LEFT", "左侧观察"


def regime_sort_rank(status: str) -> int:
    """三档形态排序优先级：右侧确认(0) → 右侧过热等回踩(1) → 左侧观察(2)。"""
    return 0 if status == BULL_GATE_ALLOW else (1 if status == "OVERHEAT" else 2)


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
        raw_sec = m.sector or m.industry or "未分类"
        sec = (normalize_cn_sector_name(raw_sec) if m.market == "CN" else raw_sec).strip() or "未分类"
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


def effective_fcf_yield(m: StockMetrics) -> float | None:
    """保守自由现金流收益率：美股若存在扣 SBC 真实 FCF 收益率则优先取其较小值，杜绝期权注水。"""
    if m.fcf_ex_sbc_yield_pct is not None and m.fcf_yield_pct is not None:
        return round(min(m.fcf_ex_sbc_yield_pct, m.fcf_yield_pct), 2)
    if m.fcf_ex_sbc_yield_pct is not None:
        return round(m.fcf_ex_sbc_yield_pct, 2)
    return round(m.fcf_yield_pct, 2) if m.fcf_yield_pct is not None else None


def _is_asset_manager(m: StockMetrics) -> bool:
    """资产管理公司（如 TROW/BLK）无银行存贷杠杆表，须接受 F-Score 检验而不豁免。"""
    return "asset management" in f"{m.sector or ''} {m.industry or ''}".lower()


def _check_statement_quality(
    m: StockMetrics, bucket: str, fails: list[str], warns: list[str]
) -> None:
    """三表制度级质量校验：区分持续稀释与一次性重组/送转；资管不豁免 F-Score；通用硬线仅拦极端恶化(≤3/9)。"""
    if bucket == "financial":
        if m.share_dilution_3y_pct is not None and m.share_dilution_3y_pct > 10.0:
            warns.append(f"金融股本扩充较快(近3年年化+{m.share_dilution_3y_pct:.1f}%，核查转债转股/增发摊薄)")
        if _is_asset_manager(m) and m.f_score is not None and m.f_score_max and m.f_score_max >= 5:
            hard_req = math.ceil(MIN_F_SCORE_HARD_RATIO * m.f_score_max)
            if m.f_score < hard_req:
                fails.append(f"财务趋势极弱(Piotroski F-Score={m.f_score}/{m.f_score_max}<{hard_req}/{m.f_score_max})")
        return
    max_dil = REIT_MAX_DILUTION_PCT if bucket == "reit" else MAX_SHARE_DILUTION_PCT
    if m.share_dilution_3y_pct is not None and m.share_dilution_3y_pct > max_dil:
        if m.share_dilution_years_up is not None and m.share_dilution_years_up < 2:
            warns.append(
                f"历史一次性扩股/重组换股(近3年年化+{m.share_dilution_3y_pct:.2f}%，仅{m.share_dilution_years_up}年变动，核查送转或并购摊薄)"
            )
        else:
            fails.append(f"股本持续稀释(近3年年化+{m.share_dilution_3y_pct:.2f}%>{max_dil:.1f}%)")
    if bucket != "reit" and m.f_score is not None and m.f_score_max and m.f_score_max >= 5:
        hard_req = math.ceil(MIN_F_SCORE_HARD_RATIO * m.f_score_max)
        if m.f_score < hard_req:
            fails.append(f"财务趋势极弱(Piotroski F-Score={m.f_score}/{m.f_score_max}<{hard_req}/{m.f_score_max})")
    if m.fcf_pos_years_3y is not None and m.fcf_pos_years_3y < MIN_FCF_POS_YEARS_3Y:
        fails.append(f"自由现金流不稳定(近3年仅{m.fcf_pos_years_3y}年为正<{MIN_FCF_POS_YEARS_3Y}年)")
    if m.fcf_3y_avg_yield_pct is not None and m.fcf_3y_avg_yield_pct <= 0:
        fails.append(f"近3年均自由现金流为负(3Y均FCF收益率={m.fcf_3y_avg_yield_pct:.2f}%)")
    if m.fcf_ex_sbc_yield_pct is not None and m.fcf_ex_sbc_yield_pct <= 0:
        fails.append(f"扣SBC真实自由现金流为负({m.fcf_ex_sbc_yield_pct:.2f}%，股权激励吞噬FCF)")
    min_ic = REIT_MIN_INT_COV if bucket == "reit" else MIN_INTEREST_COVERAGE
    if m.interest_coverage is not None and m.interest_coverage < min_ic:
        fails.append(f"利息覆盖不足(EBIT/利息={m.interest_coverage:.2f}x<{min_ic:.1f}x)")


def _check_non_financial_quality(
    m: StockMetrics, bucket: str, fails: list[str], warns: list[str]
) -> None:
    """非金融/非REIT质量与杠杆排雷（有息负债率占款豁免 + 负净资产 + 现金流校验）。"""
    if (m.pb is not None and m.pb <= 0) or (m.debt_equity_pct is not None and m.debt_equity_pct < 0):
        fails.append("负净资产(资不抵债/巨额回购缩权益)")
    _check_statement_quality(m, bucket, fails, warns)
    if bucket == "financial":
        return

    if m.deep_audited and bucket != "reit" and m.ocf_ni_ratio is None and m.fcf_yield_pct is None:
        fails.append("现金流数据双缺(OCF/净利与FCF均缺失)")
    if bucket != "reit" and m.ocf_ni_ratio is not None and m.ocf_ni_ratio < MIN_OCF_NI_RATIO:
        fails.append(f"现金含金量不足(OCF/净利={m.ocf_ni_ratio:.2f}<{MIN_OCF_NI_RATIO:.2f})")
    if m.fcf_yield_pct is not None and m.fcf_yield_pct <= 0:
        fails.append(f"自由现金流为负(FCF收益率={m.fcf_yield_pct:.2f}%)")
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
            f"杠杆放大ROE失真(ROE-ROIC={m.roe_pct - m.roic_pct:.2f}pp>{MAX_ROE_ROIC_GAP_PP:.1f}pp且高负债)"
        )

    if m.debt_assets_pct is not None and m.debt_assets_pct > MAX_DEBT_ASSETS_PCT:
        # 占款型龙头（如家电/整车/零售应付账款高）：改看「有息负债/总资产 <=35% 且利息覆盖 >=10x」
        safe_supplier_credit = (
            m.interest_coverage is not None
            and m.interest_coverage >= 10.0
            and m.interest_debt_assets_pct is not None
            and m.interest_debt_assets_pct <= MAX_SUPPLIER_INT_DEBT_PCT
        )
        if safe_supplier_credit:
            warns.append(
                f"经营占款型高总负债(总负债率={m.debt_assets_pct:.2f}%，但有息负债率仅{m.interest_debt_assets_pct:.1f}%且利息覆盖{m.interest_coverage:.1f}x)"
            )
        else:
            fails.append(f"负债率偏高({m.debt_assets_pct:.2f}%>{MAX_DEBT_ASSETS_PCT:.1f}%)")
    elif (
        m.debt_assets_pct is None
        and m.debt_equity_pct is not None
        and m.debt_equity_pct > MAX_DEBT_EQUITY_PCT
    ):
        fails.append(f"杠杆偏高(D/E={m.debt_equity_pct:.1f}%>{MAX_DEBT_EQUITY_PCT:.1f}%)")


def _check_cyclical_peak_traps(
    m: StockMetrics, bucket: str, pe_eff: float | None, fails: list[str], warns: list[str]
) -> None:
    """周期/景气顶点陷阱拦截：破净金融豁免高PB分位硬拦截；金融相对ROE峰值与跨行业PB+ROE双高硬拦截。"""
    if pe_eff is None:
        return
    if bucket == "cyclical":
        pb_peak_pe = CYCLICAL_PEAK_PE_CYC
    elif bucket == "financial" and m.pb is not None and m.pb > 1.0:
        pb_peak_pe = VALUE_MAX_PE_FIN_US
    else:
        pb_peak_pe = CYCLICAL_PEAK_PE
    if pe_eff < pb_peak_pe and m.pb_pct_5y is not None and m.pb_pct_5y >= CYCLICAL_PEAK_PB_PCT:
        if bucket == "financial" and m.pb is not None and 0 < m.pb <= 1.0:
            warns.append(
                f"破净金融相对PB分位偏高(5Y分位={m.pb_pct_5y:.1f}%，但PB={m.pb:.2f}x仍破净豁免硬拦截)"
            )
        elif bucket == "financial":
            fails.append(
                f"非破净金融PB高位(PE={pe_eff:.2f}x且5年PB分位={m.pb_pct_5y:.1f}%≥{CYCLICAL_PEAK_PB_PCT:.0f}%)"
            )
        else:
            fails.append(
                f"周期顶点低PE陷阱(PE={pe_eff:.2f}x但5年PB分位={m.pb_pct_5y:.1f}%≥{CYCLICAL_PEAK_PB_PCT:.0f}%)"
            )
    if (
        bucket == "financial"
        and pe_eff < CYCLICAL_PEAK_PE
        and m.roe_med_5y_pct is not None
        and m.roe_med_5y_pct > 0
        and m.roe_pct is not None
        and m.roe_pct >= 10.0
        and m.roe_pct >= m.roe_med_5y_pct * 1.50
    ):
        fails.append(
            f"金融周期盈利高点陷阱(PE={pe_eff:.2f}x且ROE={m.roe_pct:.1f}%远高于5年中枢{m.roe_med_5y_pct:.1f}%)"
        )
    elif (
        bucket != "financial"
        and m.pb_pct_5y is not None
        and m.pb_pct_5y >= CYCLICAL_PEAK_PB_PCT
        and m.roe_med_5y_pct is not None
        and m.roe_med_5y_pct > 0
        and m.roe_pct is not None
        and m.roe_pct >= CYCLICAL_PEAK_ROE_PCT
        and m.roe_pct >= m.roe_med_5y_pct * 1.50
    ):
        fails.append(
            f"PB高位+ROE异常(5年PB分位={m.pb_pct_5y:.1f}%≥{CYCLICAL_PEAK_PB_PCT:.0f}%且ROE={m.roe_pct:.1f}%为5年中枢{m.roe_med_5y_pct:.1f}%的{m.roe_pct / m.roe_med_5y_pct:.1f}倍，核查景气顶或回购缩权益)"
        )
    elif (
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
    if bucket != "reit" and pe_eff is None:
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

    _check_non_financial_quality(m, bucket, fails, warns)
    _check_cyclical_peak_traps(m, bucket, pe_eff, fails, warns)
    check_forward_valuation(
        m.pe_ttm, m.pe_fwd, m.fwd_eps_growth_pct, m.analyst_count, bucket, fails, warns, []
    )
    if bucket == "core" and m.pb_pct_5y is not None and m.pb_pct_5y >= CORE_HIGH_PB_WARN_PCT:
        warns.append(f"PB处5年高位(分位={m.pb_pct_5y:.1f}%≥{CORE_HIGH_PB_WARN_PCT:.0f}%)，留意估值回落风险")
    elif bucket == "core" and m.deep_audited and m.pb_pct_5y is None:
        warns.append("缺5Y_PB分位，历史PB高位护栏未运行(请人工复核估值位置)")
    if bucket == "cyclical" and m.deep_audited and m.pb_pct_5y is None:
        warns.append("周期股缺5Y_PB分位，周期顶点PB门控未完全运行，请人工复核周期位置")
    if m.roe_med_5y_pct is not None and m.roe_med_5y_pct <= 0:
        warns.append(f"5年ROE中枢非正({m.roe_med_5y_pct:.1f}%)，核查历史亏损或重组后的盈利持续性")
    if bucket != "financial" and (
        (m.ocf_ni_ratio is not None and m.ocf_ni_ratio > 3.0)
        or (m.fcf_yield_pct is not None and m.fcf_yield_pct > 25.0)
    ):
        ocf_s = f"{m.ocf_ni_ratio:.2f}x" if m.ocf_ni_ratio is not None else "—"
        fcf_s = f"{m.fcf_yield_pct:.1f}%" if m.fcf_yield_pct is not None else "—"
        warns.append(f"现金流显著高于净利(OCF/净利={ocf_s} / FCF={fcf_s})，核查资产处置或营运资本异动")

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
    rf_yield_pct: float | None,
    common_fails: list[str],
) -> tuple[bool, list[str], list[str], list[str], float]:
    """赛道一：GARP 稳健成长低估评估（纯函数；PEG硬上限 + FCF锚定无风险利率 + F-Score 4~5/9 记软警示）。"""
    if bucket in ("financial", "cyclical", "reit"):
        return False, [*common_fails, f"GARP赛道隔离({bucket}不与非周期成长混比)"], [], [], 0.0
    fails = list(common_fails)
    garp_warns: list[str] = []
    tags: list[str] = []

    if m.f_score is not None and m.f_score_max and m.f_score_max >= 5:
        val_req = math.ceil(MIN_F_SCORE_VALUE_RATIO * m.f_score_max)
        hard_req = math.ceil(MIN_F_SCORE_HARD_RATIO * m.f_score_max)
        if hard_req <= m.f_score < val_req:
            garp_warns.append(f"扩产期财务动量中性(F-Score={m.f_score}/{m.f_score_max}，留意CapEx/杠杆变化)")

    if m.roic_pct is not None:
        if m.roic_pct < GARP_MIN_ROIC_PCT:
            fails.append(f"ROIC不足({m.roic_pct:.2f}%<{GARP_MIN_ROIC_PCT:.1f}%)")
    elif m.roe_pct is not None:
        if m.roe_pct < GARP_MIN_ROE_PCT:
            fails.append(f"ROE不足({m.roe_pct:.2f}%<{GARP_MIN_ROE_PCT:.1f}%)")
    else:
        fails.append("缺ROIC与ROE数据")

    rev_g = m.rev_cagr3_pct if m.rev_cagr3_pct is not None else m.rev_yoy_pct
    ni_g = m.ni_cagr3_pct if m.ni_cagr3_pct is not None else m.ni_yoy_pct
    if rev_g is None:
        fails.append("缺多年营收增速")
    elif rev_g < GARP_MIN_CAGR3_PCT:
        label = "3年营收CAGR" if m.rev_cagr3_pct is not None else "营收同比"
        fails.append(f"{label}偏低({rev_g:.2f}%<{GARP_MIN_CAGR3_PCT:.1f}%)")
    if m.ni_cagr3_pct is not None and m.ni_cagr3_pct < 0:
        fails.append(f"3年净利CAGR为负({m.ni_cagr3_pct:.2f}%)")
    if m.ni_yoy_pct is not None and m.ni_yoy_pct < GARP_MAX_NI_DROP_PCT:
        fails.append(f"当期净利大幅下滑({m.ni_yoy_pct:.2f}%<{GARP_MAX_NI_DROP_PCT:.1f}%)")

    if ni_g is not None:
        base_peg_g = min(rev_g, ni_g, GARP_GROWTH_CAP_PCT) if (ni_g > 0 and rev_g and rev_g > 0) else (min(ni_g, GARP_GROWTH_CAP_PCT) if ni_g > 0 else None)
    else:
        base_peg_g = min(rev_g, GARP_GROWTH_CAP_PCT) if (rev_g is not None and rev_g > 0) else None
    # 当期净利转负不发“PEG合理”；当期显著降速时按 min(3Y增速, 当期YoY) 校验 PEG 锚点防历史高基数虚低 PEG
    if m.ni_yoy_pct is not None and m.ni_yoy_pct <= 0:
        peg_g = None
    elif base_peg_g is not None and m.ni_yoy_pct is not None:
        peg_g = min(base_peg_g, m.ni_yoy_pct)
    else:
        peg_g = base_peg_g

    if m.gross_margin_pct is not None and m.gross_margin_pct < GARP_MIN_GROSS_MARGIN_PCT:
        if m.net_margin_pct is None or m.net_margin_pct < 10.0:
            fails.append(f"护城河偏薄(毛利率={m.gross_margin_pct:.2f}%<{GARP_MIN_GROSS_MARGIN_PCT:.1f}%且净利率<10%)")
    eff_fcf = effective_fcf_yield(m)
    if eff_fcf is not None and eff_fcf < GARP_MIN_FCF_YIELD_PCT:
        fails.append(f"真实FCF收益率偏低({eff_fcf:.2f}%<{GARP_MIN_FCF_YIELD_PCT:.1f}%)")

    pe_eff = effective_pe(m)
    sec_pe = sector_med.get("pe")
    is_peer = bool(sector_med.get("is_sector_peer"))
    if pe_eff is not None and pe_eff > GARP_MAX_PE:
        fails.append(f"估值偏贵(有效PE={pe_eff:.2f}x>{GARP_MAX_PE:.1f}x)")
    if pe_eff is not None and base_peg_g and (pe_eff / base_peg_g) > GARP_HARD_MAX_PEG:
        fails.append(f"PEG偏贵(PEG={pe_eff / base_peg_g:.2f}x>{GARP_HARD_MAX_PEG:.1f}x)")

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
    if rf_yield_pct is None:
        garp_warns.append("无风险利率缺失，FCF锚点按保守基准推算")
    eff_rf_g = rf_yield_pct if rf_yield_pct is not None else (4.0 if m.market == "US" else 2.0)
    fcf_anchor_min = max(3.5, round(eff_rf_g + 0.5, 2))
    if eff_fcf is not None and eff_fcf >= fcf_anchor_min:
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
        # 单季净利微幅波动(-10%~0%)时仅撤销「PEG合理」锚点并按 65 折保留 3Y 成长分，不粗暴清零全部 35 分成长权重
        if peg_g is not None:
            score_g = peg_g
        elif base_peg_g is not None and (m.ni_yoy_pct is None or m.ni_yoy_pct >= -10.0):
            score_g = base_peg_g * 0.65
            garp_warns.append(f"当期净利微幅波动({m.ni_yoy_pct:.1f}%)，未发PEG合理锚，成长分按65折保守计入")
        else:
            score_g = 0.0
        g_part = min(35.0, max(0.0, score_g * 1.15))
        q_part = min(30.0, max(0.0, (m.roic_pct or m.roe_pct or 0.0) * 1.1))
        v_part = min(25.0, max(0.0, (GARP_MAX_PE - pe_eff) * 1.2))
        c_part = min(10.0, max(0.0, min(eff_fcf or 0.0, 10.0) * 1.0))
        score = round(g_part + q_part + v_part + c_part, 1)
    return not fails, fails, garp_warns, list(dict.fromkeys(tags)), score


def _check_payout_sustainability(
    m: StockMetrics, bucket: str, fails: list[str], warns: list[str]
) -> None:
    """派息可持续性校验：非金融优先看扣SBC真实 FCF 覆盖，REIT 走法定高派息例外。"""
    div, fcf = m.div_yield_pct, effective_fcf_yield(m)
    if bucket == "reit":
        warns.append("REIT赛道(法定高派息/高杠杆，请人工复核AFFO与到期债务)")
        if fcf and fcf > 0 and div and (div / fcf * 100.0) > REIT_MAX_PAYOUT_PCT:
            fails.append(f"REIT派息超现金流覆盖(股息/FCF={div / fcf * 100.0:.1f}%>{REIT_MAX_PAYOUT_PCT:.1f}%)")
        return
    if bucket != "financial" and div and div > 0 and fcf and fcf > 0:
        fcf_payout = (div / fcf) * 100.0
        if fcf_payout > VALUE_MAX_PAYOUT_PCT:
            fails.append(f"派息超FCF覆盖(股息/FCF={fcf_payout:.1f}%>{VALUE_MAX_PAYOUT_PCT:.1f}%)")
        elif m.payout_ratio_pct is not None and m.payout_ratio_pct > VALUE_MAX_PAYOUT_PCT:
            warns.append(f"GAAP派息率偏高({m.payout_ratio_pct:.1f}%，但FCF可覆盖:{fcf_payout:.1f}%)")
        return
    if m.payout_ratio_pct is not None and m.payout_ratio_pct > VALUE_MAX_PAYOUT_PCT:
        fails.append(f"派息不可持续(派息率={m.payout_ratio_pct:.1f}%>{VALUE_MAX_PAYOUT_PCT:.1f}%)")


def _check_value_anti_shrinkage(m: StockMetrics, bucket: str, fails: list[str]) -> None:
    """深价值防基本面萎缩底线：兼顾 3Y CAGR 萎缩与当期净利/营收大幅恶化（REIT 折旧失真仅守营收）。"""
    rev3, ni3 = m.rev_cagr3_pct, m.ni_cagr3_pct
    if bucket == "reit":
        if rev3 is not None and rev3 < -3.0:
            fails.append(f"REIT营收萎缩(3年营收CAGR={rev3:.1f}%<-3%)")
        return
    if m.ni_yoy_pct is not None and m.ni_yoy_pct < GARP_MAX_NI_DROP_PCT:
        fails.append(f"当期净利大幅下滑({m.ni_yoy_pct:.2f}%<{GARP_MAX_NI_DROP_PCT:.1f}%)")
    elif m.rev_yoy_pct is not None and m.rev_yoy_pct < -10.0 and m.ni_yoy_pct is not None and m.ni_yoy_pct < 0:
        fails.append(f"当期营收净利双降(营收{m.rev_yoy_pct:.1f}%/净利{m.ni_yoy_pct:.1f}%)")
    if m.roe_med_5y_pct is not None and m.roe_med_5y_pct <= 0 and (ni3 is None or ni3 <= 0):
        fails.append(f"5年ROE中枢非正({m.roe_med_5y_pct:.1f}%)且缺3年净利正增长证明")
    if rev3 is not None and ni3 is not None and rev3 < 0 and ni3 < 0:
        fails.append(f"基本面持续萎缩(3年营收{rev3:.1f}%且净利{ni3:.1f}%双降)")
    elif rev3 is not None and rev3 < VALUE_MIN_REV_CAGR3_PCT:
        fails.append(f"3年营收萎缩({rev3:.1f}%<{VALUE_MIN_REV_CAGR3_PCT:.0f}%)")
    elif ni3 is not None and ni3 < VALUE_MIN_NI_CAGR3_PCT:
        fails.append(f"3年净利萎缩({ni3:.1f}%<{VALUE_MIN_NI_CAGR3_PCT:.0f}%)")


def _check_value_yield(
    m: StockMetrics,
    bucket: str,
    rf_yield_pct: float | None,
    fails: list[str],
    val_warns: list[str],
    tags: list[str],
) -> tuple[float | None, float | None]:
    """深价值现金回报校验：锚定 10Y 无风险利率的风险溢价 + 美股股东总回报(股息+净回购)。"""
    div = m.div_yield_pct
    fcf = effective_fcf_yield(m)
    if rf_yield_pct is None:
        val_warns.append("无风险利率缺失，股息与FCF风险溢价按保守基准推算")
    eff_rf = rf_yield_pct if rf_yield_pct is not None else (4.0 if m.market == "US" else 2.0)
    div_spread = round(div - eff_rf, 2) if div is not None else None
    yield_ok = False
    if bucket == "reit":
        if m.pb_pct_5y is not None and m.pb_pct_5y > REIT_MAX_PB_PCT_5Y:
            fails.append(f"REIT估值处5年高位(PB分位={m.pb_pct_5y:.1f}%>{REIT_MAX_PB_PCT_5Y:.0f}%)")
        min_reit_fcf = max(REIT_MIN_FCF_YIELD_PCT, round(eff_rf + 2.0, 2))
        beat_rf = (div_spread is not None and div_spread > 0) or (fcf is not None and fcf >= min_reit_fcf)
        if div is not None and div >= REIT_MIN_DIV_PCT and fcf is not None and fcf >= REIT_MIN_FCF_YIELD_PCT and beat_rf:
            yield_ok = True
            tags.extend(["REIT收息", "现金流覆盖"])
        if div_spread is not None and div_spread <= 0 and div is not None and div >= REIT_MIN_DIV_PCT:
            val_warns.append(f"REIT股息率({div:.2f}%)低于10Y无风险利率({eff_rf:.2f}%)")
        if not yield_ok:
            fails.append(
                f"REIT现金回报不足(需股息≥{REIT_MIN_DIV_PCT:.1f}%且跑赢10Y无风险利率，或FCF≥{min_reit_fcf:.1f}%)"
            )
        return div_spread, fcf

    if bucket == "financial":
        min_spread = FIN_MIN_DIV_SPREAD_PP
        if div is not None and div >= VALUE_MIN_DIV_PCT and (div_spread is not None and div_spread >= min_spread):
            yield_ok = True
            tags.append("高息奶牛")
        elif div is not None and div >= VALUE_MIN_DIV_PCT and div_spread is not None:
            val_warns.append(f"金融股息利差偏窄({div_spread:+.2f}pp<{min_spread:.1f}pp)")
        # 美股金融以回购为主流资本回报，允许通过股东总回报(息+净回购 ≥ 无风险+1.5pp)达标
        sh_y = m.shareholder_yield_pct
        min_us_fin_sh = max(4.0, round(eff_rf + 1.5, 2))
        if m.market == "US" and sh_y is not None and sh_y >= min_us_fin_sh:
            yield_ok = True
            tags.append("金融股东高回报(息+回购)")
        if not yield_ok:
            if m.market == "US":
                fails.append(f"美股金融股东回报不足(股息利差<{min_spread:.1f}pp且股东总回报<{min_us_fin_sh:.1f}%)")
            else:
                fails.append(f"金融深价值股息率不足(需≥{VALUE_MIN_DIV_PCT:.0f}%且跑赢10Y无风险利率≥{min_spread:.1f}pp)")
        return div_spread, fcf

    min_fcf = max(VALUE_MIN_FCF_YIELD_PCT, round(eff_rf + VALUE_FCF_RISK_PREMIUM_PP, 2))
    # 防止单期营运资本/资产处置撑起虚高 FCF 锚点（如 OCF/净利 >3x 时按 3Y 均 FCF 与 2.5×盈利收益率封顶）
    fcf_anchor = fcf
    pe_eff_y = effective_pe(m)
    if fcf_anchor is not None and (
        (m.ocf_ni_ratio is not None and m.ocf_ni_ratio > 3.0)
        or (pe_eff_y and fcf_anchor > (250.0 / pe_eff_y))
    ):
        if pe_eff_y and pe_eff_y > 0:
            fcf_anchor = min(fcf_anchor, round(250.0 / pe_eff_y, 2))
        if m.fcf_3y_avg_yield_pct is not None and m.fcf_3y_avg_yield_pct > 0:
            fcf_anchor = min(fcf_anchor, round(m.fcf_3y_avg_yield_pct, 2))
    if div is not None and div >= VALUE_MIN_DIV_PCT:
        if div_spread is not None and round(div, 2) < round(eff_rf, 2):
            val_warns.append(f"股息率({div:.2f}%)低于10Y无风险利率({eff_rf:.2f}%)")
        elif div_spread is not None and div_spread <= 0:
            val_warns.append(f"股息率({div:.2f}%)未明显跑赢10Y无风险利率({eff_rf:.2f}%)")
        else:
            yield_ok = True
            tags.append("高息奶牛")
    if fcf_anchor is not None and fcf_anchor >= min_fcf:
        yield_ok = True
        tags.append("高FCF收益")
    sh_y = m.shareholder_yield_pct
    min_sh = max(VALUE_MIN_DIV_PCT, round(eff_rf + 1.0, 2))
    if sh_y is not None and sh_y >= min_sh and (fcf is None or fcf >= sh_y * 0.7):
        yield_ok = True
        tags.append("股东高回报(息+回购)")
    if not yield_ok:
        if div is not None and div >= VALUE_MIN_DIV_PCT and div_spread is not None and div_spread <= 0:
            fails.append(
                f"股息率({div:.2f}%)未跑赢10Y无风险利率({eff_rf:.2f}%)且真实FCF收益率<{min_fcf:.1f}%"
            )
        else:
            fails.append(
                f"股东现金回报不足(股息未达标且真实FCF收益率<{min_fcf:.1f}%)"
            )
    return div_spread, fcf


def _check_bank_asset_quality(
    m: StockMetrics, bucket: str, fails: list[str], val_warns: list[str], tags: list[str]
) -> None:
    """银行/金融资产质量核验：有东财原生不良率/拨备覆盖/资本充足率时执行硬门槛，缺源时显式提示未核。"""
    if bucket != "financial":
        return
    has_aq = (
        m.npl_ratio_pct is not None
        or m.provision_coverage_pct is not None
        or m.capital_adequacy_pct is not None
    )
    if not has_aq:
        val_warns.append("金融未核资产质量(数据源无不良率/拨备/P/EV，须人工复核)")
        return
    aq_ok = True
    if m.npl_ratio_pct is not None and m.npl_ratio_pct > BANK_MAX_NPL_PCT:
        fails.append(f"银行不良率偏高({m.npl_ratio_pct:.2f}%>{BANK_MAX_NPL_PCT:.2f}%)")
        aq_ok = False
    if m.provision_coverage_pct is not None:
        if m.provision_coverage_pct < BANK_MIN_PROVISION_PCT:
            fails.append(f"银行拨备覆盖不足({m.provision_coverage_pct:.1f}%<{BANK_MIN_PROVISION_PCT:.0f}%)")
            aq_ok = False
        elif m.provision_coverage_pct < BANK_WARN_PROVISION_PCT:
            val_warns.append(
                f"银行拨备覆盖率偏紧({m.provision_coverage_pct:.1f}%，介于{BANK_MIN_PROVISION_PCT:.0f}%~{BANK_WARN_PROVISION_PCT:.0f}%)"
            )
    if m.capital_adequacy_pct is not None and m.capital_adequacy_pct < BANK_MIN_CAR_PCT:
        fails.append(f"银行资本充足率偏低({m.capital_adequacy_pct:.2f}%<{BANK_MIN_CAR_PCT:.1f}%)")
        aq_ok = False
    elif m.capital_adequacy_pct is None and m.npl_ratio_pct is not None:
        val_warns.append("银行缺资本充足率(CAR)最新披露，仅核不良率与拨备，请人工复核")
    if aq_ok and m.npl_ratio_pct is not None and m.provision_coverage_pct is not None:
        tags.append(f"资产质量优(不良{m.npl_ratio_pct:.2f}%/拨备{m.provision_coverage_pct:.0f}%)")


def _score_generic_value(
    m: StockMetrics, bucket: str, pe_eff: float, max_pe: float, fcf: float | None
) -> float:
    """多元金融与非金融深价值通用基本面打分（纯函数，0~100）。"""
    capped_div = min(m.div_yield_pct or 0.0, 8.0)
    if bucket == "financial":
        fin_ret = min(max(capped_div, (m.shareholder_yield_pct or 0.0) * 0.75 if m.market == "US" else 0.0), 8.0)
        d_part = min(45.0, max(0.0, fin_ret * 6.0))
        q_part = min(20.0, max(0.0, (m.roe_pct or 0.0) * 1.2))
        v_part = min(20.0, max(0.0, (max_pe - pe_eff) * 2.0))
        if m.pb_pct_5y is not None:
            p_part = min(15.0, max(0.0, (50.0 - m.pb_pct_5y) * 0.35))
            return round(d_part + q_part + v_part + p_part, 1)
        return round((d_part + q_part + v_part) * (100.0 / 85.0), 1)
    capped_fcf = min(fcf or 0.0, 12.0)
    cash_ret = min(max(capped_div, (m.shareholder_yield_pct or 0.0) * 0.7), 8.0)
    d_part = min(40.0, max(0.0, cash_ret * 5.2))
    f_part = min(30.0, max(0.0, capped_fcf * 2.5))
    v_part = min(20.0, max(0.0, (max_pe - pe_eff) * 1.5))
    if m.pb_pct_5y is not None:
        p_part = min(10.0, max(0.0, (50.0 - m.pb_pct_5y) * 0.25))
        return round(d_part + f_part + v_part + p_part, 1)
    return round((d_part + f_part + v_part) * (100.0 / 90.0), 1)


def _value_check(
    m: StockMetrics,
    bucket: str,
    sector_med: dict[str, Any],
    rf_yield_pct: float | None,
    common_fails: list[str],
) -> tuple[bool, list[str], list[str], list[str], float, float | None, float | None, float | None]:
    """赛道二：高息深价值评估（银行 PB–ROE / 保险偿付赔付 / REIT P/FFO 三大独立估值体系）。"""
    fails = list(common_fails)
    val_warns: list[str] = []
    tags: list[str] = []
    vmodel = classify_valuation_model(m.sector, m.industry, m.name, bucket, m.ticker)
    pe_eff = effective_pe(m)
    if vmodel == "insurance":
        max_pe = INS_MAX_PE_US if m.market == "US" else INS_MAX_PE_CN
    elif bucket == "financial":
        max_pe = VALUE_MAX_PE_FIN_US if m.market == "US" else VALUE_MAX_PE_FIN
    else:
        max_pe = VALUE_MAX_PE_CORE
    if bucket != "reit" and pe_eff is not None and pe_eff > max_pe:
        fails.append(f"深价值PE超限({pe_eff:.2f}x>{max_pe:.1f}x)")

    min_roe = FIN_MIN_ROE_PCT if bucket == "financial" else VALUE_MIN_ROE_PCT
    if bucket != "reit" and (m.roe_pct is None or m.roe_pct < min_roe):
        roe_s = f"{m.roe_pct:.2f}%" if m.roe_pct is not None else "缺失"
        fails.append(f"深价值ROE偏低({roe_s}<{min_roe:.1f}%)")
    if bucket not in ("financial", "reit") and m.roic_pct is not None and m.roic_pct < VALUE_MIN_ROIC_PCT:
        fails.append(f"深价值ROIC偏低({m.roic_pct:.2f}%<{VALUE_MIN_ROIC_PCT:.1f}%)")
    if bucket not in ("financial", "reit") and m.net_margin_pct is not None and m.net_margin_pct < VALUE_MIN_NET_MARGIN_PCT:
        fails.append(f"盈利能力偏薄(净利率={m.net_margin_pct:.2f}%<{VALUE_MIN_NET_MARGIN_PCT:.1f}%)")
    if bucket != "reit" and m.f_score is not None and m.f_score_max and m.f_score_max >= 5:
        val_req = math.ceil(MIN_F_SCORE_VALUE_RATIO * m.f_score_max)
        if m.f_score < val_req:
            fails.append(f"深价值财务趋势偏弱(Piotroski F-Score={m.f_score}/{m.f_score_max}<{val_req}/{m.f_score_max})")

    _check_value_anti_shrinkage(m, bucket, fails)
    eff_rf = rf_yield_pct if rf_yield_pct is not None else (4.0 if m.market == "US" else 2.0)
    fair_pb: float | None = None
    pb_disc: float | None = None
    score = 0.0

    if vmodel == "reit":
        if rf_yield_pct is None:
            val_warns.append("无风险利率缺失，REIT利差按保守基准推算")
        eff_fcf = effective_fcf_yield(m)
        div_spread, score = check_reit_valuation_and_score(
            m, eff_rf, eff_fcf, REIT_MIN_DIV_PCT, REIT_MIN_FCF_YIELD_PCT,
            REIT_MAX_PB_PCT_5Y, REIT_MAX_PAYOUT_PCT, fails, val_warns, tags,
        )
    else:
        div_spread, fcf = _check_value_yield(m, bucket, rf_yield_pct, fails, val_warns, tags)
        _check_payout_sustainability(m, bucket, fails, val_warns)
        if vmodel == "bank":
            _check_bank_asset_quality(m, bucket, fails, val_warns, tags)
            fair_pb, pb_disc, score = check_bank_valuation_and_score(m, pe_eff, eff_rf, max_pe, fails, val_warns, tags)
        elif vmodel == "insurance":
            fair_pb, pb_disc, score = check_insurance_valuation_and_score(m, pe_eff, eff_rf, fails, val_warns, tags)
        else:
            if bucket == "financial":
                _check_bank_asset_quality(m, bucket, fails, val_warns, tags)
            if not fails and pe_eff:
                score = _score_generic_value(m, bucket, pe_eff, max_pe, fcf)

    if m.pb is not None and 0 < m.pb < 1.0:
        tags.append("破净防御")
    if m.pb_pct_5y is not None and m.pb_pct_5y <= 40.0:
        tags.append("5Y低PB分位")
    if pe_eff is not None and sector_med.get("pe") and pe_eff <= sector_med["pe"] * 0.90:
        tags.append("行业深折价" if sector_med.get("is_sector_peer") else "市场折价")
    model_tag = {"bank": "银行PB-ROE", "insurance": "保险底仓", "fin_other": "金融底仓", "cyclical": "周期现金牛", "reit": "REIT收息"}.get(vmodel)
    if model_tag:
        tags.append(model_tag)
    return not fails, fails, val_warns, list(dict.fromkeys(tags)), score, div_spread, fair_pb, pb_disc


def _build_data_coverage(
    m: StockMetrics, bucket: str = "", vmodel: str = "", event_audit: EventAudit | None = None
) -> str:
    """生成单行数据覆盖度标记，避免把缺项当默认值默默通过或丢弃。"""
    parts: list[str] = ["已深检" if m.deep_audited else "仅轻量快照"]
    if m.market == "US":
        parts.append("EQ已核" if m.eq_ok is not None else "缺EQ")
    if "hithink" in m.data_sources:
        parts.append("同花顺已核")
    if "yf_stmt" in m.data_sources:
        parts.append("YF年报三表")
    if "yfinance_cn_fallback" in m.data_sources:
        parts.append("财报YF兜底")
    if m.pe_fwd is not None and m.pe_fwd > 0:
        parts.append("含一致预期PE")
    if vmodel == "reit":
        parts.append("REIT·FFO已核" if (m.p_ffo and m.p_ffo > 0) else "REIT·FCF近似")
    elif vmodel == "insurance":
        if m.solvency_ratio_pct is not None:
            parts.append("险企偿付已核")
        elif m.ins_loss_ratio_pct is not None:
            parts.append("险企赔付已核")
        elif m.deep_audited:
            parts.append("险企未核指标")
    elif bucket == "financial":
        if m.npl_ratio_pct is not None and m.provision_coverage_pct is not None:
            parts.append("银行资产质量已核")
        elif m.deep_audited:
            parts.append("未核资产质量")
    if m.pb_pct_5y is not None:
        parts.append("5Y_PB分位(估算)" if m.pb_pct_5y_is_proxy else "5Y_PB分位")
    else:
        parts.append("缺5Y_PB分位")
    if event_audit is not None and event_audit.status != "UNCHECKED":
        ev_lbl = {"CLEAR": "事件清白", "YELLOW": "事件警示", "RED": "事件红牌"}.get(event_audit.status, "")
        if ev_lbl:
            parts.append(ev_lbl)
    return " · ".join(parts)


def build_deep_dive_command(market: str, ticker: str) -> str:
    """生成对应标的的一键 12 角色投研采证命令。"""
    if market == "CN":
        return f"./.venv/Scripts/python.exe wb_analysis/collect_a_stock.py --ticker {ticker}"
    return f"./.venv/Scripts/python.exe wb_analysis/collect.py {ticker}"


def _fast_snapshot_reasons(m: StockMetrics, bucket: str, common_fails: list[str]) -> tuple[str, ...]:
    """轻量快照层快速裁定：不伪造空三表文案，仅保留真实 Layer-1 硬红线与数学无损双轨上限。"""
    real_l1 = [f for f in common_fails if not f.startswith("未完成深度财务审计")]
    pe_eff_fast = effective_pe(m)
    vmodel = classify_valuation_model(m.sector, m.industry, m.name, bucket, m.ticker)
    if bucket == "reit":
        if (m.div_yield_pct or 0.0) < REIT_MIN_DIV_PCT:
            real_l1.append(f"REIT股息率不足({m.div_yield_pct or 0.0:.2f}%<{REIT_MIN_DIV_PCT:.1f}%)")
    else:
        if pe_eff_fast is None:
            if not any("PE" in x for x in real_l1):
                real_l1.append("亏损或无有效PE(PE≤0/缺失)")
        else:
            if vmodel == "insurance":
                fin_cap = INS_MAX_PE_US if m.market == "US" else INS_MAX_PE_CN
            else:
                fin_cap = VALUE_MAX_PE_FIN_US if m.market == "US" else VALUE_MAX_PE_FIN
            max_any = fin_cap if bucket == "financial" else (VALUE_MAX_PE_CORE if bucket == "cyclical" else GARP_MAX_PE)
            if pe_eff_fast > max_any:
                real_l1.append(f"估值超双轨上限({bucket}有效PE={pe_eff_fast:.2f}x>{max_any:.1f}x)")
        if bucket == "financial" and m.market == "CN" and (m.div_yield_pct or 0.0) < VALUE_MIN_DIV_PCT:
            real_l1.append(f"金融深价值股息率不足({m.div_yield_pct or 0.0:.2f}%<{VALUE_MIN_DIV_PCT:.1f}%)")
    return tuple(dict.fromkeys(real_l1)) if real_l1 else ("未进入本轮深检配额(轻量快照，非质量淘汰)",)


def _apply_event_audit(
    event_audit: EventAudit | None,
    garp_ok: bool,
    val_ok: bool,
    garp_fails: list[str],
    val_fails: list[str],
    warns: list[str],
) -> tuple[bool, bool, str, tuple[str, ...]]:
    """将事件层红/黄牌结论干净注入候选判定（纯函数：红牌硬否决、黄牌显式警示）。"""
    if event_audit is None:
        return garp_ok, val_ok, "UNCHECKED", ()
    ev_flags = (*event_audit.red_flags, *event_audit.yellow_flags)
    if event_audit.status == "RED":
        red_msgs = [f"事件红牌排雷:{f}" for f in (event_audit.red_flags or ("命中重大负面事件",))]
        garp_fails.extend(red_msgs)
        val_fails.extend(red_msgs)
        return False, False, "RED", ev_flags
    if event_audit.status == "YELLOW":
        warns.extend(f"事件警示:{f}" for f in event_audit.yellow_flags)
    return garp_ok, val_ok, event_audit.status, ev_flags


def evaluate_candidate(
    m: StockMetrics,
    sector_meds: dict[tuple[str, str], dict[str, float]],
    *,
    cn_rf_yield_pct: float | None = None,
    us_rf_yield_pct: float | None = None,
    event_audit: EventAudit | None = None,
) -> EvaluationRow:
    """对单只标的执行完整四层排雷 + 独立行业模型 + 基本面/时机彻底解耦（纯函数）。"""
    bucket = classify_sector_bucket(m.sector, m.industry, m.name, m.ticker)
    vmodel = classify_valuation_model(m.sector, m.industry, m.name, bucket, m.ticker)
    sec_norm = normalize_cn_sector_name(m.sector or m.industry or "未分类") if m.market == "CN" else (m.sector or m.industry or "未分类")
    sec_key = (m.market, sec_norm.strip() or "未分类")
    smed = sector_meds.get(sec_key, {})
    rf = cn_rf_yield_pct if m.market == "CN" else us_rf_yield_pct

    common_fails, warns = evaluate_common_red_flags(m, bucket)
    fair_pb = pb_disc = None
    if not m.deep_audited:
        msg = _fast_snapshot_reasons(m, bucket, common_fails)
        garp_ok = val_ok = False
        garp_fails, val_fails = list(msg), list(msg)
        garp_tags, val_tags = [], []
        garp_score = val_score = 0.0
        div_spread = round(m.div_yield_pct - rf, 2) if (m.div_yield_pct is not None and rf is not None) else None
    else:
        garp_ok, garp_fails, garp_warns, garp_tags, garp_score = _garp_check(
            m, bucket, smed, rf, common_fails
        )
        val_ok, val_fails, val_warns, val_tags, val_score, div_spread, fair_pb, pb_disc = _value_check(
            m, bucket, smed, rf, common_fails
        )
        warns = list(dict.fromkeys([*warns, *(garp_warns if garp_ok else []), *val_warns]))

    garp_ok, val_ok, ev_status, ev_flags = _apply_event_audit(
        event_audit, garp_ok, val_ok, garp_fails, val_fails, warns
    )
    warns = list(dict.fromkeys(warns))
    bg = evaluate_bull_gate(m.closes, ret_20d_pct=m.ret_20d_pct, bench_ret_20d_pct=m.bench_ret_20d_pct)
    regime_status, regime_label = classify_regime_state(bg.vetoes, bg.status)
    timing_score = compute_timing_score(
        m.closes, bg, ret_20d_pct=m.ret_20d_pct, ret_60d_pct=m.ret_60d_pct, drawdown_52w_pct=m.drawdown_52w_pct
    )
    fund_score = round(max(garp_score if garp_ok else 0.0, val_score if val_ok else 0.0), 1)
    quadrant = classify_action_quadrant(fund_score, timing_score, regime_status, garp_ok or val_ok, event_status=ev_status)

    pe_eff = effective_pe(m)
    vs_sec = round((pe_eff / smed["pe"] - 1.0) * 100.0, 1) if (pe_eff is not None and smed.get("pe")) else None
    cap_b = round(m.market_cap / (1e8 if m.market == "CN" else 1e9), 1) if m.market_cap is not None else None
    active_tags = [*(garp_tags if garp_ok else []), *(val_tags if val_ok else [])]
    if (
        (garp_ok or val_ok) and bucket != "reit" and m.pe_fwd and m.pe_ttm and m.pe_ttm > 0
        and m.pe_fwd <= m.pe_ttm * 0.88 and (m.fwd_eps_growth_pct is None or m.fwd_eps_growth_pct >= 10.0)
    ):
        active_tags.append("前瞻估值消化")
    is_fin = bucket == "financial"
    return EvaluationRow(
        ticker=m.ticker, market=m.market, name=m.name or m.ticker,
        sector=sec_norm or "未分类", industry=normalize_cn_sector_name(m.industry or m.sector or "未分类") if m.market == "CN" else (m.industry or m.sector or "未分类"),
        sector_bucket=bucket, valuation_model=vmodel,
        price=round(m.price, 2) if m.price is not None else None, market_cap_b=cap_b,
        pe_effective=pe_eff, pe_ttm=round(m.pe_ttm, 2) if m.pe_ttm is not None else None,
        pe_norm=round(m.pe_norm, 2) if m.pe_norm is not None else None,
        pe_fwd=round(m.pe_fwd, 2) if (m.pe_fwd is not None and m.pe_fwd > 0) else None,
        fwd_eps_growth_pct=round(m.fwd_eps_growth_pct, 1) if m.fwd_eps_growth_pct is not None else None,
        analyst_count=m.analyst_count,
        pb=round(m.pb, 2) if m.pb is not None else None,
        pb_pct_5y=round(m.pb_pct_5y, 1) if m.pb_pct_5y is not None else None,
        fair_pb=fair_pb, pb_roe_discount_pct=pb_disc,
        roe_pct=round(m.roe_pct, 1) if m.roe_pct is not None else None,
        roic_pct=None if is_fin else (round(m.roic_pct, 1) if m.roic_pct is not None else None),
        net_margin_pct=round(m.net_margin_pct, 1) if m.net_margin_pct is not None else None,
        gross_margin_pct=None if is_fin else (round(m.gross_margin_pct, 1) if m.gross_margin_pct is not None else None),
        ocf_ni_ratio=None if is_fin else (round(m.ocf_ni_ratio, 2) if m.ocf_ni_ratio is not None else None),
        fcf_yield_pct=None if is_fin else (round(m.fcf_yield_pct, 2) if m.fcf_yield_pct is not None else None),
        fcf_ex_sbc_yield_pct=None if is_fin else (round(m.fcf_ex_sbc_yield_pct, 2) if m.fcf_ex_sbc_yield_pct is not None else None),
        fcf_pos_years_3y=None if is_fin else m.fcf_pos_years_3y,
        div_yield_pct=round(m.div_yield_pct, 2) if m.div_yield_pct is not None else None,
        div_spread_pct=div_spread,
        shareholder_yield_pct=round(m.shareholder_yield_pct, 2) if m.shareholder_yield_pct is not None else None,
        share_dilution_3y_pct=round(m.share_dilution_3y_pct, 2) if m.share_dilution_3y_pct is not None else None,
        rev_cagr3_pct=round(m.rev_cagr3_pct, 1) if m.rev_cagr3_pct is not None else None,
        ni_cagr3_pct=round(m.ni_cagr3_pct, 1) if m.ni_cagr3_pct is not None else None,
        debt_assets_pct=round(m.debt_assets_pct, 1) if m.debt_assets_pct is not None else None,
        interest_coverage=None if is_fin else (round(m.interest_coverage, 1) if m.interest_coverage is not None else None),
        npl_ratio_pct=round(m.npl_ratio_pct, 2) if (is_fin and m.npl_ratio_pct is not None) else None,
        provision_coverage_pct=round(m.provision_coverage_pct, 1) if (is_fin and m.provision_coverage_pct is not None) else None,
        capital_adequacy_pct=round(m.capital_adequacy_pct, 2) if (is_fin and m.capital_adequacy_pct is not None) else None,
        solvency_ratio_pct=round(m.solvency_ratio_pct, 1) if (vmodel == "insurance" and m.solvency_ratio_pct is not None) else None,
        nbv_yoy_pct=round(m.nbv_yoy_pct, 1) if (vmodel == "insurance" and m.nbv_yoy_pct is not None) else None,
        ins_loss_ratio_pct=round(m.ins_loss_ratio_pct, 1) if (vmodel == "insurance" and m.ins_loss_ratio_pct is not None) else None,
        p_ffo=round(m.p_ffo, 2) if (vmodel == "reit" and m.p_ffo is not None) else None,
        ffo_yield_pct=round(m.ffo_yield_pct, 2) if (vmodel == "reit" and m.ffo_yield_pct is not None) else None,
        div_to_ffo_pct=round(m.div_to_ffo_pct, 1) if (vmodel == "reit" and m.div_to_ffo_pct is not None) else None,
        f_score=m.f_score, f_score_max=m.f_score_max,
        np_to_cut_ratio=round(m.np_to_cut_ratio, 2) if m.np_to_cut_ratio is not None else None,
        drawdown_52w_pct=round(m.drawdown_52w_pct, 1) if m.drawdown_52w_pct is not None else None,
        vs_sector_pe_pct=vs_sec, is_sector_peer=bool(smed.get("is_sector_peer")),
        garp_passed=garp_ok, value_passed=val_ok,
        garp_reasons=tuple(garp_fails), value_reasons=tuple(val_fails),
        warnings=tuple(warns), attribution_tags=tuple(dict.fromkeys(active_tags)),
        regime_status=regime_status, regime_label=regime_label, regime_vetoes=bg.vetoes,
        ma20=bg.ma20, vs_ma20_pct=bg.vs_ma20_pct, rs_20d_pct=bg.rs_20d_pct, hv20_pct=bg.hv20_pct,
        garp_priority=garp_score if garp_ok else 0.0, value_priority=val_score if val_ok else 0.0,
        fundamental_score=fund_score, timing_score=timing_score, action_quadrant=quadrant,
        event_status=ev_status, event_flags=ev_flags,
        event_sources=event_audit.checked_sources if event_audit is not None else (),
        event_checked_count=event_audit.checked_count if event_audit is not None else 0,
        deep_dive_cmd=build_deep_dive_command(m.market, m.ticker),
        deep_audited=m.deep_audited,
        data_coverage=_build_data_coverage(m, bucket, vmodel, event_audit),
        data_sources=m.data_sources,
    )


def _fin_cap_bucket(r: EvaluationRow) -> tuple[tuple[str, str], int]:
    """金融板块限额分组：美股 Financial Services 按子行业(银行/保险/消费信贷/资管)每类限 2 只，防薄权益资管挤掉商业银行。"""
    if r.market == "CN":
        return (r.market, r.sector), MAX_FIN_PER_SECTOR
    ind = (r.industry or "").lower()
    if "bank" in ind:
        sub = "US:Banks"
    elif "insurance" in ind:
        sub = "US:Insurance"
    elif "credit" in ind or "consumer finance" in ind:
        sub = "US:Credit"
    elif "asset" in ind or "capital market" in ind:
        sub = "US:AssetMgmt"
    else:
        sub = f"US:{r.sector}"
    return (r.market, sub), 2


def _apply_financial_sector_cap(
    value_rows: list[EvaluationRow], max_per_sector: int = MAX_FIN_PER_SECTOR
) -> tuple[list[EvaluationRow], list[EvaluationRow]]:
    """单市场同金融细分行业按龙头质量(形态→ROE→市值→优先分)保留限额龙头，其余移入淘汰审计。"""
    non_fin = [r for r in value_rows if r.sector_bucket != "financial"]
    fin_groups: dict[tuple[str, str], tuple[int, list[EvaluationRow]]] = {}
    for r in value_rows:
        if r.sector_bucket == "financial":
            gkey, gcap = _fin_cap_bucket(r)
            eff_cap = min(max_per_sector, gcap) if r.market == "US" else max_per_sector
            fin_groups.setdefault(gkey, (eff_cap, []))[1].append(r)

    kept_fin: list[EvaluationRow] = []
    overflow: list[EvaluationRow] = []
    for cap_n, grp in fin_groups.values():
        grp_sorted = sorted(
            grp,
            key=lambda x: (
                -round(x.roe_pct or 0.0, 1),
                -x.value_priority,
                -(x.market_cap_b or 0.0),
                -x.timing_score,
            ),
        )
        kept_fin.extend(grp_sorted[:cap_n])
        for r in grp_sorted[cap_n:]:
            overflow.append(
                replace(
                    r,
                    value_passed=False,
                    value_reasons=(*r.value_reasons, f"同金融板块已满额(按ROE/规模留前{cap_n}龙头，避免单类刷屏)"),
                )
            )
    kept = sorted(
        [*non_fin, *kept_fin],
        key=lambda r: (-r.value_priority, -r.timing_score),
    )
    return kept, overflow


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
    events_map: dict[tuple[str, str], EventAudit] | None = None,
) -> RadarOutput:
    """运行四层排雷漏斗 + 事件排雷层并产出双轨榜单与透明淘汰审计表（纯函数）。"""
    sector_meds = compute_sector_medians(items)
    ev_lookup = events_map or {}
    evaluated = [
        evaluate_candidate(
            m,
            sector_meds,
            cn_rf_yield_pct=cn_rf_yield_pct,
            us_rf_yield_pct=us_rf_yield_pct,
            event_audit=ev_lookup.get((m.market, m.ticker)),
        )
        for m in items
    ]
    garp_rows = sorted(
        [r for r in evaluated if r.garp_passed],
        key=lambda r: (-r.garp_priority, -r.timing_score),
    )
    raw_value_rows = sorted(
        [r for r in evaluated if r.value_passed],
        key=lambda r: (-r.value_priority, -r.timing_score),
    )
    value_rows, fin_overflow = _apply_financial_sector_cap(raw_value_rows)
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
    garp_keys = {(r.market, r.ticker) for r in garp_rows}
    rejected_rows = sorted(
        [
            *[
                r for r in evaluated
                if not r.garp_passed and not r.value_passed and (r.market, r.ticker) not in pending_keys
            ],
            *[r for r in fin_overflow if (r.market, r.ticker) not in garp_keys],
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
