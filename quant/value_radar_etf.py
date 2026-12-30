# lifecycle: reusable
# created: 2026-12-26
# usage: from quant.value_radar_etf import fetch_cn_etf_metrics, run_etf_funnel   （库；由 quant/value_radar.py 调用）
"""A 股与跨境 ETF 排雷与估值雷达（核心纯函数 + westock/同花顺双源适配器）。

设计原则（不套用个股 ROE/OCF/扣非 规则，按 ETF 与资产大类独立建模）：
1. 第 1 层（流动性与溢价踩踏硬排雷）：规模 >=2 亿、近月日均成交 >=1000 万、
   双源真实折溢价 <=+3.0%（防 QDII 限购高溢价杀猪盘）；
2. 第 2 层（分资产类别估值与配置锚点）：
   - 权益类 ETF（宽基 / 红利 / 行业 / 港美跨境）：拦截 PE/PB 历史双极高位（>=85%/80%），
     以历史低估分位、ERP 股债性价比、高息利差、深度回调与折价筹码作为独立锚点；
   - 商品与债券防御 ETF（黄金 / 大宗 / 国债）：豁免股票 PE/PB，按回调低吸、折价与趋势配置评估；
3. 第 3 层（铁律 62 右侧门控）：复用 `wb_analysis._bull_gate.evaluate_bull_gate` 区分右侧确认与左侧观察，
   并直出 `wb_analysis/collect_a_etf.py --ticker <代码>` 一键 12 角色深研命令。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from quant.value_radar_core import classify_regime_state, regime_sort_rank
from quant.value_radar_data import (
    CACHE_DIR,
    _batch_westock_klines,
    _batch_westock_quotes,
    _fetch_cn_macro_and_bench,
    _fetch_us_benchmark,
    _fetch_us_info_with_retry,
    _is_westock_rate_limited,
    _purge_stale_caches,
    _sfloat,
    _sync_system_proxy_env,
    atomic_write_text,
    normalize_cn_code,
)
from tradingagents.dataflows.stockstats_utils import load_ohlcv
from wb_analysis import _clock
from wb_analysis._bull_gate import BULL_GATE_ALLOW, evaluate_bull_gate
from wb_analysis._fmt import fnum
from wb_analysis._hithink import (
    HithinkClient,
    HithinkError,
    is_configured as hithink_configured,
    shanghai_date_from_ms,
    to_thscode,
)
from wb_analysis._log import log_gap
from wb_analysis._westock import WESTOCK, run_westock

ETF_CACHE_SCHEMA = 5
_CROSS_MARKET_US_ETFS = frozenset({"VT", "EFA", "EEM", "KWEB", "VXUS", "EWJ", "INDA", "FXI", "MCHI"})

MIN_ETF_AUM_CNY = 2e8           # A股ETF规模底线：2 亿元（防清盘）
MIN_ETF_TURNOVER_CNY = 1e7      # A股ETF近月日均成交底线：1,000 万元
MIN_ETF_AUM_USD = 5e8           # 美股ETF规模底线：5 亿美元
MIN_ETF_TURNOVER_USD = 1e7      # 美股ETF日均成交底线：1,000 万美元
MAX_ETF_PREMIUM_REJECT = 3.0    # 折溢价硬拦截上限（%+，防 QDII 高溢价踩踏）
MAX_ETF_PREMIUM_WARN = 1.5      # 折溢价软警示线（%+）
MAX_ETF_FEE_WARN = 0.80         # 管理费+托管费偏高警示（%）
OVERHEAT_PE_PCT = 85.0          # 权益类 ETF 估值过热双高线：PE 分位 >=85% 且 PB 分位 >=80%
OVERHEAT_PB_PCT = 80.0
MIN_ETF_ERP_PCT = 5.0           # A股股债性价比锚点：100/PE - 10Y国债 >= 5.0pp
MIN_ETF_DIV_PCT = 3.0           # A股红利锚点：股息率 >= 3.0% 且跑赢 10Y 国债 >= 1.2pp
MIN_ETF_DIV_SPREAD_PP = 1.2

# 64 只主流高流动性 A 股 / 跨境 / 商品 / 国债 ETF 默认池（格式: (代码, 分类)）
CN_ETF_UNIVERSE: tuple[tuple[str, str], ...] = (
    # 宽基 (10)
    ("510300", "broad"), ("510050", "broad"), ("510500", "broad"), ("512100", "broad"),
    ("159915", "broad"), ("588000", "broad"), ("512050", "broad"), ("563300", "broad"),
    ("159949", "broad"), ("588200", "broad"),
    # 红利 / 低波策略 (9)
    ("510880", "dividend"), ("515100", "dividend"), ("512890", "dividend"), ("515080", "dividend"),
    ("515180", "dividend"), ("513630", "dividend"), ("513950", "dividend"), ("159545", "dividend"),
    ("513530", "dividend"),
    # 核心行业 (24)
    ("512800", "sector"), ("512880", "sector"), ("512010", "sector"), ("512170", "sector"),
    ("512690", "sector"), ("159928", "sector"), ("512480", "sector"), ("515030", "sector"),
    ("515790", "sector"), ("512400", "sector"), ("515220", "sector"), ("512660", "sector"),
    ("515880", "sector"), ("512980", "sector"), ("512580", "sector"), ("159869", "sector"),
    ("159851", "sector"), ("516160", "sector"), ("515210", "sector"), ("512200", "sector"),
    ("516950", "sector"), ("515230", "sector"), ("159995", "sector"), ("515050", "sector"),
    # 港股 / 美股 / 全球跨境 QDII (13)
    ("513180", "crossborder"), ("513060", "crossborder"), ("513050", "crossborder"),
    ("159920", "crossborder"), ("513100", "crossborder"), ("513500", "crossborder"),
    ("513520", "crossborder"), ("513030", "crossborder"), ("513300", "crossborder"),
    ("513090", "crossborder"), ("513770", "crossborder"), ("513120", "crossborder"),
    ("510900", "crossborder"),
    # 黄金 / 商品 / 国债 / 转债防御 (8)
    ("518880", "commodity_bond"), ("159934", "commodity_bond"), ("518850", "commodity_bond"),
    ("159985", "commodity_bond"), ("511010", "commodity_bond"), ("511090", "commodity_bond"),
    ("511260", "commodity_bond"), ("511380", "commodity_bond"),
)

# 50 只主流高流动性美股原生 ETF 默认池（宽基 / 全球 / 行业 / 红利因子 / 债券黄金大宗 / REITs）
US_ETF_UNIVERSE: tuple[tuple[str, str], ...] = (
    # 美股与全球宽基 (15)
    ("SPY", "broad"), ("QQQ", "broad"), ("IWM", "broad"), ("VTI", "broad"),
    ("VO", "broad"), ("VB", "broad"), ("VT", "broad"), ("VXUS", "broad"),
    ("EFA", "broad"), ("EEM", "broad"), ("KWEB", "broad"), ("EWJ", "broad"),
    ("INDA", "broad"), ("FXI", "broad"), ("MCHI", "broad"),
    # 美股核心行业 (16)
    ("XLK", "sector"), ("XLF", "sector"), ("XLV", "sector"), ("XLE", "sector"),
    ("XLP", "sector"), ("XLY", "sector"), ("XLI", "sector"), ("XLU", "sector"),
    ("XLB", "sector"), ("XLC", "sector"), ("SMH", "sector"), ("IBB", "sector"),
    ("ITA", "sector"), ("IGV", "sector"), ("KRE", "sector"), ("GDX", "sector"),
    # 红利 / 价值 / 质量因子 (6)
    ("SCHD", "dividend"), ("VIG", "dividend"), ("VYM", "dividend"), ("QUAL", "dividend"),
    ("VTV", "dividend"), ("AVUV", "dividend"),
    # 美债 / 信用债 / 黄金 / 大宗避险 (10)
    ("SHY", "commodity_bond"), ("IEF", "commodity_bond"), ("TLT", "commodity_bond"),
    ("TIP", "commodity_bond"), ("AGG", "commodity_bond"), ("HYG", "commodity_bond"),
    ("LQD", "commodity_bond"), ("GLD", "commodity_bond"), ("SLV", "commodity_bond"),
    ("DBC", "commodity_bond"),
    # 美股 REITs (3)
    ("VNQ", "reit"), ("XLRE", "reit"), ("SCHH", "reit"),
)

_ETF_CAT_MAP: dict[str, str] = {**dict(CN_ETF_UNIVERSE), **dict(US_ETF_UNIVERSE)}
_CAT_LABEL: dict[str, str] = {
    "broad": "宽基指数",
    "dividend": "红利/因子",
    "sector": "行业主题",
    "crossborder": "跨境QDII",
    "commodity_bond": "商品/债券",
    "reit": "REITs",
}


@dataclass(frozen=True)
class EtfMetrics:
    """单只中美 ETF 标准化快照（CN 金额为元，US 金额为美元）。"""

    ticker: str
    market: str = "CN"                    # "CN" | "US"
    name: str = ""
    category: str = "broad"               # broad | dividend | sector | crossborder | commodity_bond | reit
    track_index: str = ""
    is_t0: bool = False
    purchase_status: str = ""
    price: float | None = None
    unit_nav: float | None = None
    aum_cny: float | None = None          # 基金规模（元）
    avg_turnover_cny: float | None = None # 近月日均成交额（元）
    premium_ws_pct: float | None = None   # westock 折溢价（%）
    premium_ht_pct: float | None = None   # 同花顺 unit_nav 复算折溢价（%）
    total_fee_pct: float | None = None    # 管理费 + 托管费（%）
    pe_ttm: float | None = None
    pe_pct: float | None = None           # 历史 PE 分位（0~100）
    pb: float | None = None
    pb_pct: float | None = None           # 历史 PB 分位（0~100）
    div_yield_pct: float | None = None
    roe_pct: float | None = None
    max_dd_1y_pct: float | None = None    # 近 1 年最大回撤（负数，如 -22.2）
    max_dd_3y_pct: float | None = None    # 近 3 年最大回撤（负数）
    drawdown_52w_pct: float | None = None
    ret_20d_pct: float | None = None
    ret_60d_pct: float | None = None
    ret_ytd_pct: float | None = None
    bench_ret_20d_pct: float | None = None
    closes: tuple[float, ...] = ()
    data_sources: tuple[str, ...] = ()


@dataclass(frozen=True)
class EtfEvaluationRow:
    """单只 ETF 排雷、估值锚点与铁律 62 裁定结果。"""

    ticker: str
    market: str
    name: str
    category: str
    category_label: str
    track_index: str
    is_t0: bool
    price: float | None
    aum_b: float | None                   # CN=亿元；US=十亿美元
    avg_turnover_m: float | None          # CN=百万CNY；US=百万USD
    premium_pct: float | None             # 保守折溢价（%）
    total_fee_pct: float | None
    pe_ttm: float | None
    pe_pct: float | None
    pb: float | None
    pb_pct: float | None
    erp_pct: float | None
    div_yield_pct: float | None
    div_spread_pct: float | None
    max_dd_3y_pct: float | None
    drawdown_52w_pct: float | None
    ret_20d_pct: float | None
    ret_ytd_pct: float | None
    passed: bool
    reasons: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    regime_status: str = "WATCH_LEFT"
    regime_label: str = "左侧观察"
    regime_vetoes: tuple[str, ...] = ()
    ma20: float | None = None
    vs_ma20_pct: float | None = None
    rs_20d_pct: float | None = None
    hv20_pct: float | None = None
    priority: float = 0.0
    deep_dive_cmd: str = ""
    data_sources: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EtfRadarResult:
    """ETF 排雷漏斗汇总结果。"""

    passed_rows: list[EtfEvaluationRow] = field(default_factory=list)
    rejected_rows: list[EtfEvaluationRow] = field(default_factory=list)
    failed_records: list[dict[str, str]] = field(default_factory=list)
    universe_size: int = 0
    total_scanned: int = 0


def infer_etf_category(code: str, name: str, track_index: str, is_t0: bool) -> str:
    """推断 ETF 资产大类（优先白名单映射，其次按名称/标的指数/T+0 推断）。"""
    up = (code or "").strip().upper()
    if up in _ETF_CAT_MAP:
        return _ETF_CAT_MAP[up]
    num = re.sub(r"\D", "", code or "")
    if num in _ETF_CAT_MAP:
        return _ETF_CAT_MAP[num]
    blob = f"{name or ''} {track_index or ''}".lower()
    if any(k in blob for k in ("reit", "real estate", "房地产信托")):
        return "reit"
    if any(k in blob for k in ("黄金", "白银", "豆粕", "有色期货", "能源化工", "国债", "政金债", "城投债", "短融", "可转债", "treasury", "bond", "gold", "silver", "commodit")):
        return "commodity_bond"
    if any(k in blob for k in ("红利", "股息", "低波", "现金流", "dividend", "value", "quality")):
        return "dividend"
    if is_t0 or any(k in blob for k in ("恒生", "港股", "香港", "中概", "纳斯达克", "纳指", "标普", "日经", "德国", "qdii", "海外")):
        return "crossborder"
    if any(k in blob for k in ("沪深300", "上证50", "中证500", "中证1000", "中证2000", "a500", "创业板", "科创50", "宽基", "s&p 500", "nasdaq", "russell", "total stock", "emerging")):
        return "broad"
    return "sector"


def _effective_premium(ws: float | None, ht: float | None) -> float | None:
    """取双源折溢价中偏保守（更高溢价）的值，防滞后净值掩盖 QDII 高溢价。"""
    vals = [v for v in (ws, ht) if v is not None]
    if not vals:
        return None
    return round(max(vals), 2)


def _evaluate_equity_etf(
    m: EtfMetrics,
    prem: float | None,
    cn_rf: float | None,
    regime_status: str,
    fails: list[str],
    warns: list[str],
    *,
    is_offshore: bool = False,
) -> tuple[list[str], float, float | None, float | None]:
    """权益类 ETF 估值锚点与过热拦截（离岸港股/跨境同步适配美债利差门槛，禁止高 PB 分位误拿低估锚）。"""
    tags: list[str] = []
    pe = m.pe_ttm if (m.pe_ttm is not None and m.pe_ttm > 0) else None
    pe_pct = m.pe_pct if (pe is not None and m.pe_pct is not None and m.pe_pct >= 0) else None
    pb_pct = m.pb_pct if (m.pb is not None and m.pb > 0 and m.pb_pct is not None and m.pb_pct >= 0) else None
    if cn_rf is None:
        warns.append("无风险利率缺失，ERP与股息利差按保守基准推算")
    eff_rf = cn_rf if cn_rf is not None else (4.0 if is_offshore else 2.0)
    erp = round((100.0 / pe) - eff_rf, 2) if pe else None
    div = m.div_yield_pct if (m.div_yield_pct is not None and m.div_yield_pct > 0) else None
    div_spread = round(div - eff_rf, 2) if div is not None else None

    abs_deep_val = (
        pe is not None and pe <= 10.0
        and m.pb is not None and 0 < m.pb <= 1.00
        and div is not None and div >= 3.5
    )
    if pe is not None and pe > 38.0 and (erp is None or erp < 1.5):
        fails.append(f"A股ETF绝对估值偏高(PE={pe:.1f}x>38x且股债性价比低)")
    if pe_pct is not None and pb_pct is not None and pe_pct >= OVERHEAT_PE_PCT and pb_pct >= OVERHEAT_PB_PCT:
        if abs_deep_val:
            warns.append(
                f"相对分位偏高(PE分位={pe_pct:.0f}%/PB分位={pb_pct:.0f}%)，但绝对估值深度破净低PE高息(PE={pe:.1f}x/PB={m.pb:.2f}x/股息={div:.2f}%)豁免硬拦截"
            )
        else:
            fails.append(f"估值双高拥挤(PE分位={pe_pct:.0f}%≥85%且PB分位={pb_pct:.0f}%≥80%)")
    elif pe_pct is not None and pe_pct >= OVERHEAT_PE_PCT:
        warns.append(f"PE历史分位偏高({pe_pct:.0f}%，注意追高风险)")

    anchors = 0
    pb_extreme = pb_pct is not None and pb_pct >= OVERHEAT_PB_PCT
    pe_extreme = pe_pct is not None and pe_pct >= OVERHEAT_PE_PCT
    low_pct = (
        ((pe_pct is not None and pe_pct <= 40.0) and not pb_extreme)
        or ((pb_pct is not None and pb_pct <= 35.0) and not pe_extreme)
    )
    deep_dd = m.drawdown_52w_pct is not None and m.drawdown_52w_pct <= -15.0 and not pb_extreme and (pe_pct is None or pe_pct <= 55.0)
    if low_pct:
        tags.append("估值分位偏低")
    if deep_dd:
        tags.append("深度回调低估")
    if low_pct or deep_dd:
        anchors += 1  # 低分位与深度回调同源，合并计 1 个估值锚，须叠加独立确认锚
    min_erp = 2.0 if is_offshore else MIN_ETF_ERP_PCT
    if erp is not None and erp >= min_erp:
        anchors += 1
        tags.append("高股债性价比")
    min_div = 4.0 if is_offshore else MIN_ETF_DIV_PCT
    min_div_sp = 0.0 if is_offshore else MIN_ETF_DIV_SPREAD_PP
    if div is not None and div >= min_div and (div_spread is None or div_spread >= min_div_sp):
        anchors += 1
        tags.append("高息红利")
    if prem is not None and prem <= -1.00:
        anchors += 1
        tags.append("实质折价筹码")
    if regime_status == BULL_GATE_ALLOW and low_pct:
        # 右侧启动仅作标签与排序加分，严禁把同一个 low_pct 重复计成第 2 个独立锚（防高PE软件/科技ETF蒙混过关）
        tags.append("右侧低估启动")

    if anchors < 2:
        fails.append(f"ETF独立配置锚点不足({anchors}<2，低分位/回调/右侧启动不重复计锚)")

    if m.max_dd_3y_pct is not None and m.max_dd_3y_pct <= -40.0:
        warns.append(f"历史3年回撤较深({m.max_dd_3y_pct:.1f}%)")

    score = 0.0
    if not fails:
        pct_ref = (
            min(v for v in (pe_pct, pb_pct) if v is not None)
            if (pe_pct is not None or pb_pct is not None)
            else 50.0
        )
        v_part = min(40.0, max(0.0, (70.0 - pct_ref) * 0.65))
        e_part = min(25.0, max(0.0, (erp or 0.0) * 3.5))
        d_part = min(20.0, max(0.0, min(div or 0.0, 6.0) * 3.2))
        dd_part = min(15.0, max(0.0, (45.0 + (m.max_dd_3y_pct or -30.0)) * 0.45))
        score = round(v_part + e_part + d_part + dd_part, 1)
    return tags, score, erp, div_spread


def _evaluate_us_equity_etf(
    m: EtfMetrics,
    prem: float | None,
    us_rf: float | None,
    regime_status: str,
    fails: list[str],
    warns: list[str],
) -> tuple[list[str], float, float | None, float | None]:
    """美股权益/REITs ETF 估值与配置锚点（合并低PE与ERP正溢价为同源估值锚，须叠加独立锚）。"""
    tags: list[str] = []
    pe = m.pe_ttm if (m.pe_ttm is not None and m.pe_ttm > 0) else None
    if us_rf is None:
        warns.append("美债无风险利率缺失，ERP与股息利差按保守基准推算")
    eff_rf = us_rf if us_rf is not None else 4.0
    erp = round((100.0 / pe) - eff_rf, 2) if pe else None
    div = m.div_yield_pct if (m.div_yield_pct is not None and m.div_yield_pct > 0) else None
    div_spread = round(div - eff_rf, 2) if div is not None else None

    if m.category == "reit":
        tags.append("美股REITs")
        ok = (div is not None and div >= 3.2) and (
            (m.drawdown_52w_pct is not None and m.drawdown_52w_pct <= -6.0)
            or regime_status == BULL_GATE_ALLOW
            or (m.total_fee_pct is not None and m.total_fee_pct <= 0.20)
        )
        if not ok:
            fails.append("美股REITs ETF股息或配置窗口不足")
        if div_spread is not None and div_spread <= 0:
            warns.append(f"REITs股息率({div:.2f}%)低于10Y美债({eff_rf:.2f}%)")
        score = round(min(40.0, (div or 0.0) * 9.0) + (25.0 if regime_status == BULL_GATE_ALLOW else 10.0) + min(25.0, max(0.0, -(m.drawdown_52w_pct or 0.0) * 1.2)), 1) if not fails else 0.0
        return tags, score, erp, div_spread

    if pe is not None and pe > 38.0 and (m.drawdown_52w_pct is None or m.drawdown_52w_pct > -15.0):
        fails.append(f"美股ETF估值偏高(PE={pe:.1f}x>38x且未充分回调)")

    anchors = 0
    low_pe = pe is not None and pe <= 19.0
    pos_erp = erp is not None and erp >= 0.8
    has_val_anchor = low_pe or pos_erp
    if low_pe:
        tags.append("低PE估值")
    if pos_erp:
        tags.append("股债正溢价")
    if has_val_anchor:
        anchors += 1  # 低PE与正ERP同源，合并计 1 个估值锚
    has_div_anchor = div is not None and div >= 2.5
    if has_div_anchor:
        anchors += 1
        tags.append("高股息防御")
    if m.drawdown_52w_pct is not None and m.drawdown_52w_pct <= -10.0:
        anchors += 1
        tags.append("回调低吸窗口")
    # 防止 Yahoo 滞后 NAV 假折价(-1.1%)叠加回调让高估值 ETF (如 SMH PE=29x) 绕过估值门：无任何基本面估值/股息锚时折价不计独立锚
    if prem is not None and prem <= -1.00 and (has_val_anchor or has_div_anchor):
        anchors += 1
        tags.append("实质折价筹码")
    elif prem is not None and prem <= -1.00:
        tags.append("折价(缺估值锚不计入)")
    if regime_status == BULL_GATE_ALLOW and pos_erp and m.total_fee_pct is not None and m.total_fee_pct <= 0.15:
        # 仅作标签与排序加分，不再与 pos_erp 重复计锚
        tags.append("右侧低估启动")
    if anchors < 2:
        fails.append(f"美股ETF独立配置锚点不足({anchors}<2，低PE与ERP合并计1锚，低费率/右侧不重复计锚)")
    elif m.total_fee_pct is not None and m.total_fee_pct <= 0.15:
        tags.append("低费核心")
    if m.max_dd_3y_pct is not None and m.max_dd_3y_pct <= -35.0:
        warns.append(f"历史3年回撤较深({m.max_dd_3y_pct:.1f}%)")

    score = 0.0
    if not fails:
        v_part = min(35.0, max(0.0, (32.0 - (pe or 24.0)) * 2.0))
        d_part = min(25.0, max(0.0, min(div or 0.0, 5.0) * 5.0))
        f_part = min(15.0, max(0.0, (0.60 - (m.total_fee_pct or 0.30)) * 25.0))
        dd_part = min(25.0, max(0.0, (40.0 + (m.max_dd_3y_pct or -25.0)) * 0.7))
        score = round(v_part + d_part + f_part + dd_part, 1)
    return tags, score, erp, div_spread


def _build_etf_deep_dive_cmd(market: str, ticker: str) -> str:
    """生成 ETF 专属 12 角色深研采证命令（美股个股采证器 collect.py 不适配普通美股 ETF）。"""
    if market != "US":
        return f"./.venv/Scripts/python.exe wb_analysis/collect_a_etf.py --ticker {ticker}"
    up_tk = (ticker or "").strip().upper()
    if up_tk in ("SPY", "VTI"):
        return "./.venv/Scripts/python.exe wb_analysis/collect_index.py --index SPX"
    if up_tk == "QQQ":
        return "./.venv/Scripts/python.exe wb_analysis/collect_index.py --index NDX"
    if up_tk in ("TLT", "IEF", "SHY", "TIP", "AGG"):
        return "./.venv/Scripts/python.exe wb_analysis/collect_treasury.py"
    return f"# 美股ETF暂无专用12角色采证器（支持A股ETF/SPX/NDX/美债；collect.py仅适配个股）: {up_tk}"


def _evaluate_commodity_bond_etf(
    m: EtfMetrics,
    prem: float | None,
    rf_cb: float | None,
    regime_status: str,
    fails: list[str],
) -> tuple[list[str], float, float | None]:
    """商品与债券防御 ETF 评估（纯函数；豁免股票 PE/PB，按趋势/回调/票息/折价锚定）。"""
    div_spread = (
        round(m.div_yield_pct - rf_cb, 2)
        if (m.div_yield_pct is not None and m.div_yield_pct > 0 and rf_cb is not None)
        else None
    )
    is_comm = any(k in (m.name or "").lower() for k in ("黄金", "白银", "豆粕", "商品", "gold", "silver", "commodit"))
    tags: list[str] = ["黄金/商品避险" if is_comm else "债券利率防御"]
    cfg_ok = False
    if regime_status == BULL_GATE_ALLOW:
        cfg_ok = True
        tags.append("趋势防御延续")
    if m.drawdown_52w_pct is not None and m.drawdown_52w_pct <= -8.0:
        cfg_ok = True
        tags.append("回调低吸窗口")
    if not is_comm and m.div_yield_pct is not None and m.div_yield_pct >= 4.0:
        cfg_ok = True
        tags.append("高票息防御")
    if prem is not None and prem <= -0.50:
        cfg_ok = True
        tags.append("折价筹码")
    if not cfg_ok:
        fails.append("商品/债券ETF未触发趋势确认或回调/票息/折价配置窗口")
    score = round(
        (35.0 if regime_status == BULL_GATE_ALLOW else 15.0)
        + min(30.0, max(0.0, -(m.drawdown_52w_pct or 0.0) * 1.5))
        + min(20.0, max(0.0, (m.div_yield_pct or 0.0) * 4.0))
        + min(15.0, max(0.0, -(prem or 0.0) * 15.0)),
        1,
    ) if not fails else 0.0
    return tags, score, div_spread


def evaluate_etf_candidate(
    m: EtfMetrics, *, cn_rf_yield_pct: float | None = None, us_rf_yield_pct: float | None = None
) -> EtfEvaluationRow:
    """对单只中美 ETF 执行排雷 + 分大类估值锚点 + 铁律 62 门控（纯函数）。"""
    fails: list[str] = []
    warns: list[str] = []
    if m.market == "US":
        if m.aum_cny is not None and m.aum_cny < MIN_ETF_AUM_USD:
            fails.append(f"规模偏小(${m.aum_cny / 1e6:.0f}M<$500M)")
        if m.avg_turnover_cny is not None and m.avg_turnover_cny < MIN_ETF_TURNOVER_USD:
            fails.append(f"流动性不足(日均成交${m.avg_turnover_cny / 1e6:.1f}M<$10M)")
    else:
        if m.aum_cny is not None and m.aum_cny < MIN_ETF_AUM_CNY:
            fails.append(f"规模偏小({m.aum_cny / 1e8:.1f}亿<2亿，清盘风险)")
        if m.avg_turnover_cny is not None and m.avg_turnover_cny < MIN_ETF_TURNOVER_CNY:
            fails.append(f"流动性不足(日均成交{m.avg_turnover_cny / 1e4:.0f}万<1000万)")

    prem = _effective_premium(m.premium_ws_pct, m.premium_ht_pct)
    if prem is not None:
        if prem > MAX_ETF_PREMIUM_REJECT:
            fails.append(f"高溢价踩踏风险(溢价+{prem:.2f}%>+{MAX_ETF_PREMIUM_REJECT:.1f}%)")
        elif prem > MAX_ETF_PREMIUM_WARN:
            warns.append(f"溢价偏高(+{prem:.2f}%，谨防回落)")
    if (
        m.premium_ws_pct is not None
        and m.premium_ht_pct is not None
        and abs(m.premium_ws_pct - m.premium_ht_pct) > 1.0
    ):
        warns.append(f"双源折溢价差异(westock={m.premium_ws_pct:+.2f}% vs 同花顺={m.premium_ht_pct:+.2f}%)")
    if m.purchase_status and any(k in m.purchase_status for k in ("暂停", "限额")) and (prem or 0.0) > 1.0:
        warns.append(f"申购受限({m.purchase_status})加剧溢价")
    if m.total_fee_pct is not None and m.total_fee_pct > MAX_ETF_FEE_WARN:
        warns.append(f"综合费率偏高({m.total_fee_pct:.2f}%>{MAX_ETF_FEE_WARN:.2f}%)")

    # 跨资产/跨境 ETF（黄金、债券、海外/港股指数）不拿本土股指算 RS20，且权益类离岸标的改用美债无风险利率
    offshore_cn = m.market == "CN" and (
        m.category == "crossborder"
        or any(
            k in f"{m.name} {m.track_index}".lower()
            for k in ("港股", "恒生", "中概", "纳斯达克", "标普500", "日经", "德国", "法国", "海外", "qdii")
        )
    )
    skip_rs_bench = (
        m.category in ("commodity_bond", "crossborder")
        or offshore_cn
        or (m.market == "US" and (m.ticker or "").upper() in _CROSS_MARKET_US_ETFS)
    )
    bg = evaluate_bull_gate(
        m.closes,
        ret_20d_pct=m.ret_20d_pct,
        bench_ret_20d_pct=None if skip_rs_bench else m.bench_ret_20d_pct,
    )
    regime_status, regime_label = classify_regime_state(bg.vetoes, bg.status)

    erp = div_spread = None
    if m.category == "commodity_bond":
        rf_cb = us_rf_yield_pct if m.market == "US" else cn_rf_yield_pct
        tags, score, div_spread = _evaluate_commodity_bond_etf(m, prem, rf_cb, regime_status, fails)
    elif m.market == "US":
        tags, score, erp, div_spread = _evaluate_us_equity_etf(m, prem, us_rf_yield_pct, regime_status, fails, warns)
    else:
        # 跨境/港股通 ETF 改用离岸美债无风险利率并同步适配离岸 ERP/股息门槛
        eq_rf = us_rf_yield_pct if offshore_cn else cn_rf_yield_pct
        tags, score, erp, div_spread = _evaluate_equity_etf(
            m, prem, eq_rf, regime_status, fails, warns, is_offshore=offshore_cn
        )

    cmd = _build_etf_deep_dive_cmd(m.market, m.ticker)
    aum_div = 1e9 if m.market == "US" else 1e8
    is_cb = m.category == "commodity_bond"
    return EtfEvaluationRow(
        ticker=m.ticker,
        market=m.market,
        name=m.name or m.ticker,
        category=m.category,
        category_label=_CAT_LABEL.get(m.category, m.category),
        track_index=m.track_index or "—",
        is_t0=m.is_t0,
        price=round(m.price, 3) if m.price is not None else None,
        aum_b=round(m.aum_cny / aum_div, 1) if m.aum_cny is not None else None,
        avg_turnover_m=round(m.avg_turnover_cny / 1e6, 1) if m.avg_turnover_cny is not None else None,
        premium_pct=prem,
        total_fee_pct=round(m.total_fee_pct, 2) if m.total_fee_pct is not None else None,
        pe_ttm=None if is_cb else (round(m.pe_ttm, 2) if (m.pe_ttm is not None and m.pe_ttm > 0) else None),
        pe_pct=None if is_cb else (round(m.pe_pct, 1) if (m.pe_ttm is not None and m.pe_ttm > 0 and m.pe_pct is not None and m.pe_pct >= 0) else None),
        pb=None if is_cb else (round(m.pb, 2) if (m.pb is not None and m.pb > 0) else None),
        pb_pct=None if is_cb else (round(m.pb_pct, 1) if (m.pb is not None and m.pb > 0 and m.pb_pct is not None and m.pb_pct >= 0) else None),
        erp_pct=None if is_cb else erp,
        div_yield_pct=round(m.div_yield_pct, 2) if (m.div_yield_pct is not None and m.div_yield_pct > 0) else None,
        div_spread_pct=div_spread,
        max_dd_3y_pct=round(m.max_dd_3y_pct, 1) if m.max_dd_3y_pct is not None else None,
        drawdown_52w_pct=round(m.drawdown_52w_pct, 1) if m.drawdown_52w_pct is not None else None,
        ret_20d_pct=round(m.ret_20d_pct, 2) if m.ret_20d_pct is not None else None,
        ret_ytd_pct=round(m.ret_ytd_pct, 2) if m.ret_ytd_pct is not None else None,
        passed=not fails,
        reasons=tuple(fails),
        warnings=tuple(dict.fromkeys(warns)),
        tags=tuple(dict.fromkeys(tags)),
        regime_status=regime_status,
        regime_label=regime_label,
        regime_vetoes=bg.vetoes,
        ma20=bg.ma20,
        vs_ma20_pct=bg.vs_ma20_pct,
        rs_20d_pct=bg.rs_20d_pct,
        hv20_pct=bg.hv20_pct,
        priority=score,
        deep_dive_cmd=cmd,
        data_sources=m.data_sources,
    )


def _etf_dedup_group(r: EtfEvaluationRow) -> str | None:
    """将同质 ETF 归入同一去重组（美债按久期分档不互杀，精确按代码匹配防短名截断）。"""
    nm = (r.name or "").lower()
    idx = (r.track_index or "").strip().lower()
    tk = (r.ticker or "").strip().upper()
    if r.market == "CN":
        if "黄金" in nm or "au99" in idx:
            return "CN:gold"
        if "纳斯达克" in idx or "纳指" in nm:
            return "CN:nasdaq100"
        if idx and idx != "—":
            return f"CN:idx:{idx}"
        return None
    if r.category == "reit":
        return f"US:reit:{idx}" if idx and idx != "—" else None
    # 仅实物黄金商品 ETF 归入 US:gold，严禁把黄金矿业股票 ETF (GDX/GDXJ) 与 GLD 合并去重
    if r.category == "commodity_bond" and (tk in ("GLD", "IAU", "GLDM", "SGOL", "BAR") or ("gold" in nm and "miner" not in nm)):
        return "US:gold"
    if tk in ("TLT", "VGLT", "SPTL"):
        return "US:treasury_long"
    if tk in ("IEF", "VGIT", "IEI"):
        return "US:treasury_mid"
    if tk in ("SHY", "VGSH", "SGOV"):
        return "US:treasury_short"
    if tk in ("AGG", "BND"):
        return "US:agg_bond"
    if tk in ("TIP", "SCHP"):
        return "US:tips"
    return None


def _deduplicate_passed_etfs(
    passed: list[EtfEvaluationRow],
) -> tuple[list[EtfEvaluationRow], list[EtfEvaluationRow]]:
    """同赛道/同指数 ETF 去重：右侧优先 → 综合优先分(兼顾规模/股息) → 更低费率，其余透明转入淘汰表。"""
    groups: dict[str, list[EtfEvaluationRow]] = {}
    unique_rows: list[EtfEvaluationRow] = []
    for r in passed:
        grp = _etf_dedup_group(r)
        if grp is None:
            unique_rows.append(r)
        else:
            groups.setdefault(grp, []).append(r)

    dups: list[EtfEvaluationRow] = []
    for grp, rows in groups.items():
        # 完全同指数/同黄金标的（CN）优先保留更低费率龙头；跨指数宽类（如 US:reit）优先保留综合优先分/规模龙头
        fee_first = grp.startswith("CN:")
        rows_sorted = sorted(
            rows,
            key=lambda x: (
                regime_sort_rank(x.regime_status),
                (x.total_fee_pct if x.total_fee_pct is not None else 0.99) if fee_first else -round(x.priority, 1),
                -round(x.priority, 1) if fee_first else (x.total_fee_pct if x.total_fee_pct is not None else 0.99),
                -(x.aum_b or 0.0),
            ),
        )
        winner = rows_sorted[0]
        unique_rows.append(winner)
        for loser in rows_sorted[1:]:
            dups.append(
                replace(
                    loser,
                    passed=False,
                    reasons=(*loser.reasons, f"同类ETF去重(已保留更优综合/费率龙头 {winner.ticker} {winner.name})"),
                )
            )
    unique_rows.sort(key=lambda r: (regime_sort_rank(r.regime_status), -r.priority))
    return unique_rows, dups


def run_etf_funnel(
    items: list[EtfMetrics],
    *,
    cn_rf_yield_pct: float | None = None,
    us_rf_yield_pct: float | None = None,
    universe_size: int | None = None,
    failed_records: list[dict[str, str]] | None = None,
) -> EtfRadarResult:
    """运行中美 ETF 排雷漏斗（含同类低费率去重），按右侧确认优先 + 优先分降序输出。"""
    rows = [
        evaluate_etf_candidate(m, cn_rf_yield_pct=cn_rf_yield_pct, us_rf_yield_pct=us_rf_yield_pct)
        for m in items
    ]
    raw_passed = sorted(
        [r for r in rows if r.passed],
        key=lambda r: (regime_sort_rank(r.regime_status), -r.priority),
    )
    passed, dup_rejected = _deduplicate_passed_etfs(raw_passed)
    rejected = sorted(
        [*[r for r in rows if not r.passed], *dup_rejected],
        key=lambda r: (r.market, len(r.reasons), r.ticker),
    )
    return EtfRadarResult(
        passed_rows=passed,
        rejected_rows=rejected,
        failed_records=list(failed_records or []),
        universe_size=universe_size if universe_size is not None else len(items),
        total_scanned=len(items),
    )


# ── 数据适配与多表解析（westock + 同花顺批量交叉核验）────────────────────────
def parse_multi_etf_tables(raw_md: str) -> dict[str, dict[str, str]]:
    """解析 `westock etf overview/profile <batch>` 输出的多段 Markdown 表格（纯函数）。

    批量命令会为每只 ETF 输出独立表头（profile 还附带资产配置/经理子表），
    这里仅提取表头含 `code` 且数据行首列为日期、次列为 `sh/sz` 代码的主记录。
    """
    out: dict[str, dict[str, str]] = {}
    cur_headers: list[str] = []
    for raw_line in (raw_md or "").splitlines():
        line = raw_line.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if not cells:
            continue
        if all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
            continue
        if "code" in cells and "name" in cells:
            cur_headers = cells
            continue
        if cur_headers and len(cells) == len(cur_headers):
            row = dict(zip(cur_headers, cells))
            code_v = (row.get("code") or "").strip().lower()
            if re.fullmatch(r"(sh|sz)\d{6}", code_v):
                out[code_v] = row
    return out


def _etf_cache_path(pool_key: str, as_of: str, seed: str) -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^a-z0-9_-]", "", pool_key.lower()) or "custom"
    fp = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:8]
    return CACHE_DIR / f"value_radar_etf_{safe}_{as_of}_{fp}.json"


def _load_same_day_etf_items(prefix: str, as_of: str) -> dict[str, EtfMetrics]:
    """跨池复用当日已抓取的同市场 ETF 缓存（扩池时零重拉已完成的 ETF）。"""
    out: dict[str, EtfMetrics] = {}
    for p in CACHE_DIR.glob(f"value_radar_etf_{prefix}*_{as_of}_*.json"):
        got = _load_etf_cache(p)
        if got is None:
            continue
        for m in got[0]:
            out.setdefault(m.ticker, m)
    return out


def _load_etf_cache(path: Path) -> tuple[list[EtfMetrics], dict[str, Any]] | None:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if raw.get("schema") != ETF_CACHE_SCHEMA:
            return None
        items = []
        for row in raw.get("items", []):
            row = dict(row)
            row["closes"] = tuple(row.get("closes") or ())
            row["data_sources"] = tuple(row.get("data_sources") or ())
            items.append(EtfMetrics(**row))
        meta = dict(raw.get("meta") or {})
        if int(meta.get("failed_count") or 0) > 0:
            return None
        return items, meta
    except (OSError, ValueError, TypeError, KeyError) as exc:
        log_gap("value_radar_etf.cache_load", exc)
        return None


def _save_etf_cache(path: Path, items: list[EtfMetrics], meta: dict[str, Any]) -> None:
    if not items:
        return
    univ = max(int(meta.get("universe_size") or len(items)), 1)
    fail_cnt = int(meta.get("failed_count") or 0)
    if fail_cnt / univ > 0.20:
        log_gap("value_radar_etf.cache_skip_high_failure", RuntimeError(f"ETF失败率过高({fail_cnt}/{univ})，不固化残缺缓存"))
        return
    try:
        _purge_stale_caches(path)
        payload = {"schema": ETF_CACHE_SCHEMA, "meta": meta, "items": [asdict(m) for m in items]}
        atomic_write_text(path, json.dumps(payload, ensure_ascii=False))
    except OSError as exc:
        log_gap("value_radar_etf.cache_save", exc)


def _fetch_one_eastmoney_etf_profile(wcode: str) -> dict[str, str] | None:
    """从东方财富基金概况页提取 ETF 管理费、托管费与跟踪标的（带 514 频控退避重试）。"""
    num = re.sub(r"\D", "", wcode)
    if len(num) != 6:
        return None
    url = f"https://fundf10.eastmoney.com/jbgk_{num}.html"
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                txt = resp.read().decode("utf-8", errors="replace")
            m_mgmt = re.search(r"管理费率</th><td[^>]*>([0-9.]+)%", txt)
            m_cust = re.search(r"托管费率</th><td[^>]*>([0-9.]+)%", txt)
            m_idx = re.search(r"跟踪标的</th><td[^>]*>([^<]+)", txt)
            out: dict[str, str] = {}
            if m_mgmt:
                out["managementFee"] = m_mgmt.group(1)
            if m_cust:
                out["custodyFee"] = m_cust.group(1)
            if m_idx:
                idx_s = m_idx.group(1).strip()
                if idx_s and idx_s != "--":
                    out["trackIndexName"] = idx_s
            return out or None
        except (OSError, ValueError) as exc:
            if attempt == 0 and ("514" in str(exc) or "429" in str(exc)):
                time.sleep(2.5)
                continue
            log_gap(f"value_radar_etf.em_profile.{wcode}", exc)
            return None
    return None


def _batch_cn_etf_profiles(wcodes: list[str]) -> dict[str, dict[str, str]]:
    """拉取并 30 天静态缓存 A 股 ETF 费率与跟踪标的（westock + 东财静态页零限流补全 48/48）。"""
    cache_p = CACHE_DIR / "cn_etf_profiles.json"
    cached: dict[str, dict[str, str]] = {}
    if cache_p.is_file() and (time.time() - cache_p.stat().st_mtime) < 30 * 86400:
        try:
            raw = json.loads(cache_p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cached = {str(k).lower(): dict(v) for k, v in raw.items() if isinstance(v, dict)}
        except (OSError, ValueError, TypeError) as exc:
            log_gap("value_radar_etf.prof_cache_load", exc)

    out: dict[str, dict[str, str]] = {
        wc: dict(cached[wc]) for wc in wcodes if wc in cached and cached[wc].get("managementFee")
    }
    missing = [wc for wc in wcodes if wc not in out]
    updated = False
    if missing:
        ws_got = _batch_westock_etf_cmd("profile", missing, chunk_size=8)
        for wc, rec in ws_got.items():
            out[wc] = dict(rec)
            cached[wc] = dict(rec)
            updated = True
        need_em = [wc for wc in missing if not (out.get(wc) or {}).get("managementFee")]
        for idx_em, wc in enumerate(need_em):
            em_rec = _fetch_one_eastmoney_etf_profile(wc)
            if em_rec:
                merged = {**out.get(wc, {}), **em_rec}
                out[wc] = merged
                cached[wc] = merged
                updated = True
            if idx_em + 1 < len(need_em):
                time.sleep(0.45)
    if updated:
        try:
            atomic_write_text(cache_p, json.dumps(cached, ensure_ascii=False))
        except OSError as exc:
            log_gap("value_radar_etf.prof_cache_save", exc)
    return out


def _batch_westock_etf_cmd(subcmd: str, wcodes: list[str], *, chunk_size: int = 8) -> dict[str, dict[str, str]]:
    """分批调用 `westock etf <overview|profile>`（含限频指数退避与逐票补拉，避免费率与 T+0 漏拉）。"""
    out: dict[str, dict[str, str]] = {}

    def _run(codes: list[str], csz: int, pause_s: float) -> None:
        rl_hits = 0
        for i in range(0, len(codes), csz):
            chunk = codes[i:i + csz]
            raw = run_westock(["etf", subcmd, ",".join(chunk)])
            if _is_westock_rate_limited(raw):
                rl_hits += 1
                time.sleep(min(12.0, 4.0 * rl_hits))
                raw = run_westock(["etf", subcmd, ",".join(chunk)])
            out.update(parse_multi_etf_tables(raw))
            if i + csz < len(codes):
                time.sleep(pause_s)

    _run(wcodes, chunk_size, 1.2)
    for csz, wait_s in ((4, 3.0), (2, 3.5)):
        missing = [wc for wc in wcodes if wc not in out]
        if not missing:
            break
        time.sleep(wait_s)
        _run(missing, csz, 1.5)
    return out


def _batch_hithink_etf_nav(pairs: list[tuple[str, str]], *, enabled: bool = True) -> dict[str, dict[str, float | None]]:
    """用同花顺批量拉取 ETF 市价快照与真实单位净值，交叉复算真实折溢价。"""
    if not enabled or not hithink_configured():
        return {}
    try:
        client = HithinkClient()
    except HithinkError as exc:
        log_gap("value_radar_etf.hithink_init", exc)
        return {}

    ths_to_disp: dict[str, str] = {}
    ths_codes: list[str] = []
    for disp, _ in pairs:
        try:
            tc = to_thscode(disp)
            ths_to_disp[tc] = disp
            ths_codes.append(tc)
        except ValueError:
            continue

    prices: dict[str, tuple[float, str | None]] = {}
    navs: dict[str, tuple[float, str | None]] = {}
    for i in range(0, len(ths_codes), 20):
        chunk = ",".join(ths_codes[i:i + 20])
        if client.daily_limited:
            break
        try:
            ms = client.fund_market_snapshot(chunk) or {}
            mkt_day = shanghai_date_from_ms(ms.get("timestamp")) if isinstance(ms, dict) else None
            for it in ms.get("item", []) if isinstance(ms, dict) else []:
                disp = ths_to_disp.get(str(it.get("thscode") or ""))
                px = _sfloat(it.get("last_price"))
                if disp and px and px > 0:
                    prices[disp] = (px, mkt_day)
            ns = client.fund_nav_snapshot(chunk) or {}
            for it in ns.get("item", []) if isinstance(ns, dict) else []:
                disp = ths_to_disp.get(str(it.get("thscode") or ""))
                nv = _sfloat(it.get("unit_nav"))
                nav_day = shanghai_date_from_ms(it.get("nav_date"))
                if disp and nv and nv > 0:
                    navs[disp] = (nv, nav_day)
        except HithinkError as exc:
            log_gap("value_radar_etf.hithink_nav", exc)
            if client.daily_limited:
                break

    out: dict[str, dict[str, float | None]] = {}
    for disp, (nv, nav_day) in navs.items():
        px_rec = prices.get(disp)
        px = px_rec[0] if px_rec else None
        mkt_day = px_rec[1] if px_rec else None
        # 严禁 T 日市价 ÷ T-1 日净值冒充折溢价（盘中/晚间净值公布前会把当日涨跌幅误判成高溢价踩踏）
        same_day = bool(mkt_day and nav_day and mkt_day == nav_day)
        prem = round((px / nv - 1.0) * 100.0, 2) if (same_day and px and nv > 0) else None
        out[disp] = {"price": px, "unit_nav": nv, "premium_ht_pct": prem}
    return out


def _backfill_cn_etf_drawdowns(items: list[EtfMetrics], as_of: str) -> list[EtfMetrics]:
    """为 westock 偶发缺失 1Y/3Y 最大回撤的 A 股 ETF 用 `load_ohlcv` 历史收盘补算（与美股 ETF 同口径）。"""
    import pandas as pd

    need_idx = [i for i, m in enumerate(items) if m.max_dd_3y_pct is None or m.max_dd_1y_pct is None]
    if not need_idx:
        return items
    _sync_system_proxy_env()

    def _one(tk: str) -> tuple[float | None, float | None]:
        try:
            df = load_ohlcv(tk, as_of)
            if df is None or df.empty or "Close" not in df.columns:
                return None, None
            c = pd.to_numeric(df["Close"], errors="coerce").dropna()
            dd1 = dd3 = None
            for win, is_1y in ((252, True), (756, False)):
                sub = c.iloc[-win:]
                if len(sub) >= 60:
                    v = round(float(((sub / sub.cummax()) - 1.0).min() * 100.0), 1)
                    if is_1y:
                        dd1 = v
                    else:
                        dd3 = v
            return dd1, dd3
        except Exception as exc:  # noqa: BLE001
            log_gap(f"value_radar_etf.cn_dd_ohlcv.{tk}", exc)
            return None, None

    out = list(items)
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(_one, out[i].ticker): i for i in need_idx}
        for fut in as_completed(futs):
            idx = futs[fut]
            dd1, dd3 = fut.result()
            m = out[idx]
            if dd1 is not None or dd3 is not None:
                out[idx] = replace(
                    m,
                    max_dd_1y_pct=m.max_dd_1y_pct if m.max_dd_1y_pct is not None else dd1,
                    max_dd_3y_pct=m.max_dd_3y_pct if m.max_dd_3y_pct is not None else dd3,
                )
    return out


def _assemble_etf_metrics(
    pairs: list[tuple[str, str]],
    ov_map: dict[str, dict[str, str]],
    prof_map: dict[str, dict[str, str]],
    q_map: dict[str, dict[str, str]],
    ht_map: dict[str, dict[str, float | None]],
    kline_map: dict[str, tuple[tuple[float, ...], float | None]],
    bench_20d_pct: float | None,
) -> tuple[list[EtfMetrics], list[dict[str, str]]]:
    """合并多源 ETF 快照与 K 线为标准化 `EtfMetrics` 列表并记录失败标的。"""
    items: list[EtfMetrics] = []
    failed_records: list[dict[str, str]] = []
    for disp, wc in pairs:
        ov = ov_map.get(wc)
        if not ov:
            failed_records.append({"market": "ETF", "ticker": disp, "reason": "westock.etf.overview无返回"})
            continue
        prof = prof_map.get(wc, {})
        q = q_map.get(wc, {})
        ht = ht_map.get(disp, {})
        closes, kl_px = kline_map.get(wc, ((), None))
        price = fnum(q.get("price"), None) or ht.get("price") or kl_px
        hi52 = fnum(q.get("high_52week"), None)
        dd52 = round((price / hi52 - 1.0) * 100.0, 2) if (price and hi52 and hi52 > 0) else fnum(ov.get("maxDrawdown1Y"), None)
        mgmt = fnum(prof.get("managementFee"), None)
        cust = fnum(prof.get("custodyFee"), None)
        total_fee = round((mgmt or 0.0) + (cust or 0.0), 2) if (mgmt is not None or cust is not None) else None
        raw_t0 = str(prof.get("isTPlus0") or "").strip()
        name = str(ov.get("name") or prof.get("name") or q.get("name") or disp)
        track = str(prof.get("trackIndexName") or "")
        cat = infer_etf_category(disp, name, track, raw_t0 in ("✓", "true", "True", "1", "是"))
        # 跨境 QDII 与黄金/国债 ETF 在沪深交易所天然实行 T+0；profile 偶发缺失时按制度兜底不误标“否”
        is_t0 = (
            raw_t0 in ("✓", "true", "True", "1", "是")
            if raw_t0
            else (cat in ("crossborder", "commodity_bond"))
        )
        sources = ["westock"]
        if ht.get("unit_nav") is not None:
            sources.append("hithink")

        items.append(
            EtfMetrics(
                ticker=disp,
                name=name,
                category=cat,
                track_index=track,
                is_t0=is_t0,
                purchase_status=str(prof.get("purchaseStatus") or ""),
                price=price,
                unit_nav=ht.get("unit_nav"),
                aum_cny=fnum(ov.get("etfSize"), None) or fnum(ov.get("totalAsset"), None),
                avg_turnover_cny=fnum(ov.get("etfTurnoverAvgM"), None) or fnum(ov.get("etfTurnover"), None),
                premium_ws_pct=fnum(ov.get("etfDisc"), None),
                premium_ht_pct=ht.get("premium_ht_pct"),
                total_fee_pct=total_fee,
                pe_ttm=fnum(ov.get("peTtm"), None),
                pe_pct=fnum(ov.get("peTtmPct"), None),
                pb=fnum(ov.get("pb"), None),
                pb_pct=fnum(ov.get("pbPct"), None),
                div_yield_pct=fnum(ov.get("divTtm"), None),
                roe_pct=fnum(ov.get("roe"), None),
                max_dd_1y_pct=fnum(ov.get("maxDrawdown1Y"), None),
                max_dd_3y_pct=fnum(ov.get("maxDrawdown3Y"), None),
                drawdown_52w_pct=dd52,
                ret_20d_pct=fnum(ov.get("chgPct20D"), None),
                ret_60d_pct=fnum(ov.get("chgPct60D"), None),
                ret_ytd_pct=fnum(ov.get("chgPctYtd"), None),
                bench_ret_20d_pct=bench_20d_pct,
                closes=closes,
                data_sources=tuple(sources),
            )
        )
    return items, failed_records


def fetch_cn_etf_metrics(
    *,
    tickers: list[str] | None = None,
    as_of: str | None = None,
    cn_rf_yield_pct: float | None = None,
    bench_20d_pct: float | None = None,
    no_hithink: bool = False,
    refresh: bool = False,
) -> tuple[list[EtfMetrics], dict[str, Any]]:
    """拉取 A 股与跨境 ETF 池（westock 批量 overview/profile/quote + 同花顺净值复核 + 65 日 K 线）。"""
    as_of = as_of or _clock.as_of_date(None, _clock.CN_TZ)
    if not WESTOCK.exists():
        return [], {"error": f"westock CLI 不存在: {WESTOCK}", "universe_size": 0, "failed_records": []}

    raw_codes = [t.strip() for t in tickers if t.strip()] if tickers else [c for c, _ in CN_ETF_UNIVERSE]
    pairs = list(dict.fromkeys(normalize_cn_code(c) for c in raw_codes))
    pool_key = "custom" if tickers else f"cn_core{len(CN_ETF_UNIVERSE)}"
    seed = ",".join(sorted(p[0] for p in pairs)) + f"|ht={not no_hithink}"
    cpath = _etf_cache_path(pool_key, as_of, seed)
    if not refresh:
        cached = _load_etf_cache(cpath)
        if cached is not None:
            return cached

    if cn_rf_yield_pct is None or bench_20d_pct is None:
        rf_got, b20_got, _ = _fetch_cn_macro_and_bench(as_of)
        cn_rf_yield_pct = cn_rf_yield_pct if cn_rf_yield_pct is not None else rf_got
        bench_20d_pct = bench_20d_pct if bench_20d_pct is not None else b20_got

    reused_map = {} if (refresh or no_hithink) else _load_same_day_etf_items("cn_", as_of)
    reused_items = [reused_map[d] for d, _ in pairs if d in reused_map]
    fetch_pairs = [(d, wc) for d, wc in pairs if d not in reused_map]
    wcodes = [wc for _, wc in fetch_pairs]
    ov_map = _batch_westock_etf_cmd("overview", wcodes, chunk_size=12) if wcodes else {}
    prof_map = _batch_cn_etf_profiles(wcodes) if wcodes else {}
    ht_map = _batch_hithink_etf_nav(fetch_pairs, enabled=not no_hithink) if fetch_pairs else {}

    valid_pairs = [(d, wc) for d, wc in fetch_pairs if wc in ov_map]
    valid_wcodes = [wc for _, wc in valid_pairs]
    kl_raw = _batch_westock_klines(valid_wcodes, as_of, limit=65) if valid_wcodes else {}
    kline_map: dict[str, tuple[tuple[float, ...], float | None]] = {
        wc: (cl, cl[-1] if cl else None) for wc, cl in kl_raw.items()
    }
    q_map = _batch_westock_quotes(valid_pairs, as_of) if valid_pairs else {}

    new_items, failed_records = _assemble_etf_metrics(fetch_pairs, ov_map, prof_map, q_map, ht_map, kline_map, bench_20d_pct)
    new_items = _backfill_cn_etf_drawdowns(new_items, as_of)
    items = [*reused_items, *new_items]
    meta = {
        "pool": pool_key,
        "universe_size": len(pairs),
        "scanned": len(items),
        "hithink_matched": sum(1 for x in items if "hithink" in x.data_sources),
        "failed_count": len(failed_records),
        "failed_records": failed_records,
        "cn_rf_yield_pct": cn_rf_yield_pct,
        "bench_20d_pct": bench_20d_pct,
    }
    _save_etf_cache(cpath, items, meta)
    return items, meta


def _us_etf_div_pct(info: dict[str, Any]) -> float | None:
    """稳健提取美股 ETF 股息率(%)：交叉核验 `trailingAnnualDividendYield`，防 KWEB(9.48% vs TTM 0%) 历史残值误发高息锚。"""
    t_raw = _sfloat(info.get("trailingAnnualDividendYield"))
    t_pct = round(t_raw * 100.0 if t_raw < 0.5 else t_raw, 2) if (t_raw is not None and t_raw >= 0) else None

    cand: float | None = None
    y = _sfloat(info.get("yield"))
    if y is not None and y >= 0:
        cand = round(y * 100.0 if y < 0.5 else y, 2)
    else:
        dy = _sfloat(info.get("dividendYield"))
        if dy is not None and dy >= 0:
            cand = round(dy * 100.0 if dy < 0.25 else dy, 2)

    if cand is None:
        return t_pct
    if cand > 5.0 and t_pct is not None and t_pct < cand * 0.5:
        return t_pct
    return cand


def _fetch_one_us_etf(
    ticker: str, as_of: str, bench_20d: float | None
) -> tuple[EtfMetrics | None, str | None]:
    """拉取单只美股原生 ETF（`load_ohlcv` 5 年日线 + `yfinance.info` 规模/费率/NAV/PE）。"""
    import pandas as pd

    closes: tuple[float, ...] = ()
    price: float | None = None
    ret_20d = ret_60d = ret_ytd = dd_52w = max_dd_1y = max_dd_3y = avg_to = None
    try:
        df = load_ohlcv(ticker, as_of)
        if df is not None and not df.empty and "Close" in df.columns:
            c = pd.to_numeric(df["Close"], errors="coerce").dropna()
            if len(c) >= 20:
                closes = tuple(round(float(x), 4) for x in c.iloc[-65:].tolist())
                price = float(c.iloc[-1])
                if len(c) >= 21:
                    ret_20d = round((price / float(c.iloc[-21]) - 1.0) * 100.0, 2)
                if len(c) >= 61:
                    ret_60d = round((price / float(c.iloc[-61]) - 1.0) * 100.0, 2)
                hi52 = float(c.iloc[-252:].max())
                if hi52 > 0:
                    dd_52w = round((price / hi52 - 1.0) * 100.0, 2)
                for win, setter in ((252, "1y"), (756, "3y")):
                    sub = c.iloc[-win:]
                    if len(sub) >= 60:
                        dd_min = float(((sub / sub.cummax()) - 1.0).min() * 100.0)
                        if setter == "1y":
                            max_dd_1y = round(dd_min, 1)
                        else:
                            max_dd_3y = round(dd_min, 1)
                if "Date" in df.columns:
                    yr = as_of[:4]
                    ytd_s = df[df["Date"].astype(str).str.startswith(yr)]["Close"]
                    ytd_c = pd.to_numeric(ytd_s, errors="coerce").dropna()
                    if len(ytd_c) >= 2 and float(ytd_c.iloc[0]) > 0:
                        ret_ytd = round((price / float(ytd_c.iloc[0]) - 1.0) * 100.0, 2)
            if "Volume" in df.columns and price:
                v = pd.to_numeric(df["Volume"], errors="coerce").dropna()
                if len(v) >= 5:
                    avg_to = float(v.iloc[-20:].mean()) * price
    except Exception as exc:  # noqa: BLE001
        log_gap(f"value_radar_etf.us_ohlcv.{ticker}", exc)

    info, err = _fetch_us_info_with_retry(ticker, require_equity=False)
    if not info:
        return None, err or "yfinance.info返回空壳"

    price = price or _sfloat(info.get("regularMarketPrice")) or _sfloat(info.get("navPrice"))
    nav = _sfloat(info.get("navPrice"))
    prem = round((price / nav - 1.0) * 100.0, 2) if (price and nav and nav > 0) else None
    if avg_to is None and price and _sfloat(info.get("averageVolume")):
        avg_to = price * float(info["averageVolume"])
    if dd_52w is None and price and _sfloat(info.get("fiftyTwoWeekHigh")):
        hi = float(info["fiftyTwoWeekHigh"])
        if hi > 0:
            dd_52w = round((price / hi - 1.0) * 100.0, 2)
    fee = _sfloat(info.get("netExpenseRatio"))
    if fee is None:
        raw_er = _sfloat(info.get("annualReportExpenseRatio"))
        fee = round(raw_er * 100.0, 2) if (raw_er is not None and raw_er < 0.2) else raw_er
    name = str(info.get("shortName") or info.get("longName") or ticker)
    cat_hint = str(info.get("category") or "")
    cat = infer_etf_category(ticker, name, cat_hint, True)
    raw_pe = _sfloat(info.get("trailingPE"))
    raw_div = _us_etf_div_pct(info)
    # 商品/债券 ETF 不存在股票 PE/PB；美股 ETF 的 yfinance priceToBook 严重失真且不参与筛选，统一置空防误导；
    # 权益 ETF 同步过滤 yfinance 异常离群 PE（如 EEM PE=4.19 假低估）
    clean_pe = None if cat == "commodity_bond" else (raw_pe if (raw_pe is not None and 6.0 <= raw_pe <= 200.0) else None)
    clean_pb = None
    clean_div = raw_div if (raw_div is not None and 0.0 <= raw_div <= 15.0) else None
    return EtfMetrics(
        ticker=ticker,
        market="US",
        name=name,
        category=cat,
        track_index=cat_hint or str(info.get("fundFamily") or "US ETF"),
        is_t0=True,
        price=price,
        unit_nav=nav,
        aum_cny=_sfloat(info.get("totalAssets")),
        avg_turnover_cny=avg_to,
        premium_ws_pct=prem,
        total_fee_pct=round(fee, 2) if fee is not None else None,
        pe_ttm=clean_pe,
        pb=clean_pb,
        div_yield_pct=clean_div,
        max_dd_1y_pct=max_dd_1y,
        max_dd_3y_pct=max_dd_3y,
        drawdown_52w_pct=dd_52w,
        ret_20d_pct=ret_20d,
        ret_60d_pct=ret_60d,
        ret_ytd_pct=ret_ytd,
        bench_ret_20d_pct=bench_20d,
        closes=closes,
        data_sources=("yfinance",),
    ), None


def fetch_us_etf_metrics(
    *,
    tickers: list[str] | None = None,
    as_of: str | None = None,
    us_rf_yield_pct: float | None = None,
    bench_20d_pct: float | None = None,
    refresh: bool = False,
) -> tuple[list[EtfMetrics], dict[str, Any]]:
    """并发拉取美股原生核心 ETF 池（36 只，带日内缓存与自动清理）。"""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    _sync_system_proxy_env()
    as_of = as_of or _clock.iso_today()
    universe = (
        [t.strip().upper() for t in tickers if t.strip()]
        if tickers
        else [c for c, _ in US_ETF_UNIVERSE]
    )
    pool_key = "us_custom" if tickers else f"us_core{len(US_ETF_UNIVERSE)}"
    cpath = _etf_cache_path(pool_key, as_of, ",".join(sorted(universe)))
    if not refresh:
        cached = _load_etf_cache(cpath)
        if cached is not None:
            return cached

    if us_rf_yield_pct is None or bench_20d_pct is None:
        b20_got, rf_got = _fetch_us_benchmark(as_of)
        bench_20d_pct = bench_20d_pct if bench_20d_pct is not None else b20_got
        us_rf_yield_pct = us_rf_yield_pct if us_rf_yield_pct is not None else rf_got

    reused_map = {} if refresh else _load_same_day_etf_items("us_", as_of)
    reused_items = [reused_map[tk] for tk in universe if tk in reused_map]
    to_fetch = [tk for tk in universe if tk not in reused_map]
    new_items: list[EtfMetrics] = []
    failed_records: list[dict[str, str]] = []
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = {ex.submit(_fetch_one_us_etf, tk, as_of, bench_20d_pct): tk for tk in to_fetch}
        for fut in as_completed(futs):
            tk = futs[fut]
            res, err = fut.result()
            if res is not None:
                new_items.append(res)
            else:
                failed_records.append({"market": "US_ETF", "ticker": tk, "reason": err or "拉取失败"})
    items = [*reused_items, *new_items]

    meta = {
        "pool": pool_key,
        "universe_size": len(universe),
        "scanned": len(items),
        "failed_count": len(failed_records),
        "failed_records": failed_records,
        "us_rf_yield_pct": us_rf_yield_pct,
        "bench_20d_pct": bench_20d_pct,
    }
    _save_etf_cache(cpath, items, meta)
    return items, meta
