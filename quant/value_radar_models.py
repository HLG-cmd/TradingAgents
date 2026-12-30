# lifecycle: reusable
# created: 2026-12-30
# usage: from quant.value_radar_models import classify_valuation_model, compute_timing_score, evaluate_bank_model, evaluate_insurance_model, evaluate_reit_model   （库；由 quant/value_radar_core.py 调用）
"""价值雷达独立行业估值模型与基本面/时机解耦引擎（纯函数，零网络 IO）。

覆盖三大专业化升级：
1. **三轨盈利估值核验**：区分 `PE_TTM` / `PE_NORM`(正常化或扣非) / `PE_FWD`(一致预期 NTM)，
   叠加「前瞻盈利断崖防御」（卖方一致预期盈利暴跌超 30% 时拦截假低估）。
2. **三大独立行业估值体系**：
   - 银行（`bank`）：PB–ROE 理论市净率折价模型 + 不良率/拨备覆盖/资本充足率硬门控；
   - 保险（`insurance`）：PB/5Y-PB + ROE 中枢稳定性 + 综合偿付能力(CN)/承保赔付率(US)；
   - REIT（`reit`）：NAREIT 实算 `P/FFO` + `FFO收益率` + `股息/FFO` 安全垫（缺 FFO 时透明降级 FCF 近似）。
3. **基本面分与时机分彻底解耦**：
   - `fundamental_score` (0~100)：纯基本面与估值安全边际，不含任何价格/均线/动量输入；
   - `timing_score` (0~100)：纯技术入场时机（均线结构 + RS20D + 反追高健康带 + HV20 控波）；
   - 四象限策略动作标签：`⭐ 优先建仓` / `⏳ 优质等回踩` / `👀 优质等右侧` / `🔍 观察复核`。
"""
from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

from wb_analysis._bull_gate import BULL_GATE_ALLOW, BullGateVerdict

# ── 前瞻估值与行业模型常数 ────────────────────────────────────────────────────
FWD_CLIFF_REJECT_MULT = 1.45     # 预测 PE > 1.45×TTM（隐含一致预期盈利下滑 >31%）→ 拦截假便宜
FWD_CLIFF_WARN_MULT = 1.20       # 预测 PE > 1.20×TTM（隐含盈利下滑 >17%）→ 软警示
FWD_MIN_ANALYSTS = 3             # 至少 3 家机构覆盖才触发硬性前瞻盈利断崖拦截

BANK_ERP_CN_PP = 9.0             # A 股银行股权风险溢价（隐含坏账/净息差压缩风险，Ke 保底 10.5%）
BANK_ERP_US_PP = 5.5             # 美股银行股权风险溢价（Ke 保底 9.5%）
BANK_KE_CN_FLOOR = 10.5          # A 股银行股权要求回报率下限（%）
BANK_KE_US_FLOOR = 9.5           # 美股银行股权要求回报率下限（%）
BANK_G_CN = 2.0                  # A 股名义永续增长保守假设（%）
BANK_G_US = 2.5                  # 美股名义永续增长保守假设（%）
BANK_MAX_PB_TO_FAIR = 1.35       # 银行 PB 高于 PB–ROE 理论值 1.35 倍硬拦截
BANK_WARN_PB_TO_FAIR = 1.10      # 1.10x–1.35x 记软警示

INS_MIN_SOLVENCY_HARD = 150.0    # A 股险企综合偿付能力硬底线（%）；监管底线 100%，机构安全线 150%
INS_MIN_SOLVENCY_WARN = 180.0    # 150%–180% 记软警示
INS_MAX_LOSS_RATIO_HARD = 88.0   # 美股财险赔付率硬上限（%）（仅适用财险，寿险按 ROE 稳定性与 P/EV 评估）
INS_MAX_LOSS_RATIO_WARN = 80.0   # 80%–88% 记软警示
INS_MAX_PE_CN = 12.0             # A 股保险 PE 上限（略宽于银行，兼容险资权益波动）
INS_MAX_PE_US = 14.0             # 美股保险 PE 上限
INS_MAX_PB = 2.60                # 保险绝对 PB 上限（除超高 ROE 财险外防止高 PB 接盘）

REIT_MAX_P_FFO = 18.0            # REIT P/FFO 估值上限（替代失真的 GAAP PE）
REIT_MIN_FFO_YIELD_PCT = 5.5     # REIT FFO 收益率下限（%）
REIT_FFO_RF_SPREAD_PP = 1.5      # REIT FFO 收益率相对 10Y 无风险利率最低利差（pp）
REIT_MAX_DIV_TO_FFO_PCT = 95.0   # REIT 股息/FFO 可持续覆盖上限（%）

_BANK_KEYS = ("bank", "银行", "农商行", "张家港行")
_NON_BANK_FIN_NAME_KEYS = ("证券", "券商", "信托", "租赁", "金租", "期货", "担保", "资产管理", "capital market", "asset management", "broker", "leasing")
_INSURANCE_KEYS = ("insurance", "insurer", "保险", "人寿", "财险", "太保", "人保", "中国平安", "中国太平")
_LIFE_INSURANCE_KEYS = ("life", "人寿", "寿险", "primerica", "globe life", "metlife", "prudential", "aflac", "unm", "unum", "lincoln national", "principal financial")
_LIFE_INSURANCE_TICKERS = frozenset({"PRI", "GL", "MET", "PRU", "AFL", "UNM", "PFG", "LNC", "EQH", "FG", "601628.SS", "601336.SS"})
_CN_INSURANCE_TICKERS = frozenset({"601318.SS", "601601.SS", "601336.SS", "601628.SS", "601319.SS", "000627.SZ"})
_MODEL_LABELS = {
    "core": "非周期",
    "cyclical": "强周期",
    "bank": "银行",
    "insurance": "保险",
    "fin_other": "多元金融",
    "reit": "REIT",
}


def normalize_cn_sector_name(sector: str) -> str:
    """统一 A 股券商/非银大类命名（将 westock 的「非银行金融」归一化为「非银金融」，避免同一板块被劈成两半）。"""
    s = (sector or "").strip()
    if s == "非银行金融":
        return "非银金融"
    return s


def classify_valuation_model(
    sector: str, industry: str, name: str, bucket: str, ticker: str = ""
) -> str:
    """将标的映射至独立行业估值模型：`core` / `cyclical` / `bank` / `insurance` / `fin_other` / `reit`。"""
    if bucket != "financial":
        return bucket
    if ticker and ticker.strip().upper() in _CN_INSURANCE_TICKERS:
        return "insurance"
    # 先归一化并剔除「非银行金融/非银行」，严防 `"银行" in "非银行金融"` 误把 29 只券商/租赁归为银行
    sec_clean = normalize_cn_sector_name(sector).replace("非银行", "非银").lower()
    ind_clean = normalize_cn_sector_name(industry).replace("非银行", "非银").lower()
    name_low = (name or "").lower()
    blob_clean = f"{sec_clean} {ind_clean} {name_low}"
    if any(k in blob_clean for k in _INSURANCE_KEYS) and "银行" not in name_low:
        return "insurance"
    if any(k in name_low for k in _NON_BANK_FIN_NAME_KEYS):
        return "fin_other"
    if any(k in blob_clean for k in _BANK_KEYS):
        return "bank"
    return "fin_other"


def _is_life_insurer(industry: str, name: str, ticker: str = "") -> bool:
    """区分寿险（低表观赔付率、看 P/EV 与利差）与财险（看赔付率与综合成本率）。"""
    if ticker and ticker.strip().upper() in _LIFE_INSURANCE_TICKERS:
        return True
    blob = f"{industry or ''} {name or ''}".lower()
    if "property" in blob or "casualty" in blob or "财险" in blob:
        return False
    return any(k in blob for k in _LIFE_INSURANCE_KEYS)


def valuation_model_label(model: str) -> str:
    """返回估值模型的中文展示名。"""
    return _MODEL_LABELS.get(model, model)


def compute_bank_fair_pb(
    roe_pct: float | None,
    eff_rf: float,
    market: str = "US",
    roe_med_5y_pct: float | None = None,
) -> float | None:
    """银行/保险 PB–ROE 理论合理市净率（可持续衰退 ROE + 合理高 Ke）：`Fair PB = (ROE_sust - g) / (Ke - g)`。"""
    if roe_pct is None or roe_pct <= 0:
        return None
    base_roe = min(roe_pct, roe_med_5y_pct) if (roe_med_5y_pct is not None and roe_med_5y_pct > 0) else roe_pct
    sust_roe = base_roe * 0.80 + 10.0 * 0.20
    if market == "CN":
        g = BANK_G_CN
        ke = max(eff_rf + BANK_ERP_CN_PP, BANK_KE_CN_FLOOR, g + 8.0)
    else:
        g = BANK_G_US
        ke = max(eff_rf + BANK_ERP_US_PP, BANK_KE_US_FLOOR, g + 6.5)
    raw = (sust_roe - g) / (ke - g)
    return round(max(0.30, min(2.20, raw)), 2)


def compute_pb_roe_discount(pb: float | None, fair_pb: float | None) -> float | None:
    """计算相对 PB–ROE 理论值的折溢价（%，负数代表折价便宜）。"""
    if pb is None or pb <= 0 or fair_pb is None or fair_pb <= 0:
        return None
    return round((pb / fair_pb - 1.0) * 100.0, 1)


def check_forward_valuation(
    pe_ttm: float | None,
    pe_fwd: float | None,
    fwd_eps_growth_pct: float | None,
    analyst_count: int | None,
    bucket: str,
    fails: list[str],
    warns: list[str],
    tags: list[str],
) -> None:
    """三轨盈利核验：用一致预期 NTM `pe_fwd` 防御前瞻盈利断崖，绝不拉低 `effective_pe` 放水。"""
    if bucket == "reit" or pe_fwd is None or pe_fwd <= 0 or pe_ttm is None or pe_ttm <= 0:
        return
    ratio = pe_fwd / pe_ttm
    reliable = analyst_count is not None and analyst_count >= FWD_MIN_ANALYSTS
    if ratio >= FWD_CLIFF_REJECT_MULT:
        if reliable:
            fails.append(
                f"前瞻盈利断崖(预测PE={pe_fwd:.2f}x远高于TTM {pe_ttm:.2f}x，{analyst_count}家一致预期盈利下滑超30%)"
            )
        else:
            cnt_s = f"{analyst_count}家" if analyst_count is not None else "覆盖机构数缺失"
            warns.append(
                f"预测PE显著高于TTM(预测{pe_fwd:.2f}x vs TTM {pe_ttm:.2f}x，{cnt_s}<{FWD_MIN_ANALYSTS}家，降级软警示)"
            )
    elif ratio >= FWD_CLIFF_WARN_MULT:
        warns.append(
            f"预测PE高于TTM(预测{pe_fwd:.2f}x vs TTM {pe_ttm:.2f}x，卖方预期盈利下修)"
        )
    elif ratio <= 0.88 and (fwd_eps_growth_pct is None or fwd_eps_growth_pct >= 10.0):
        tags.append("前瞻估值消化")


def check_bank_valuation_and_score(
    m: Any,
    pe_eff: float | None,
    eff_rf: float,
    max_pe: float,
    fails: list[str],
    warns: list[str],
    tags: list[str],
) -> tuple[float | None, float | None, float]:
    """银行独立估值体系：可持续 PB–ROE 理论折价校验 + 资产质量安全垫评分（纯函数，0~100）。"""
    fair_pb = compute_bank_fair_pb(m.roe_pct, eff_rf, m.market, getattr(m, "roe_med_5y_pct", None))
    pb_disc = compute_pb_roe_discount(m.pb, fair_pb)
    if fair_pb is not None and m.pb is not None and m.pb > fair_pb * BANK_MAX_PB_TO_FAIR:
        fails.append(
            f"银行PB高于PB-ROE合理值(PB={m.pb:.2f}x>{fair_pb * BANK_MAX_PB_TO_FAIR:.2f}x，合理PB≈{fair_pb:.2f}x)"
        )
    elif fair_pb is not None and m.pb is not None and m.pb > fair_pb * BANK_WARN_PB_TO_FAIR:
        warns.append(f"银行PB略高于PB-ROE理论值(PB={m.pb:.2f}x vs 合理PB≈{fair_pb:.2f}x)")
    elif pb_disc is not None and pb_disc <= -12.0:
        tags.append(f"理论PB折价({max(pb_disc, -50.0):.0f}%)")
    if getattr(m, "deep_audited", False) and getattr(m, "pb_pct_5y", None) is None:
        warns.append("银行缺5Y_PB分位，历史PB高位护栏未运行(请人工复核估值位置)")

    if fails or pe_eff is None:
        return fair_pb, pb_disc, 0.0

    # 1) 理论 PB–ROE 折价边际（压缩至 0~20，防单一假设主宰中美银行排序）
    if pb_disc is not None:
        pbr_part = min(20.0, max(0.0, (-pb_disc + 5.0) * 0.45))
    else:
        pbr_part = min(14.0, max(0.0, (max_pe - pe_eff) * 1.8))
    # 2) ROE 资本回报（0~25）
    roe_part = min(25.0, max(0.0, ((m.roe_pct or 0.0) - 8.0) * 2.6))
    # 3) 股东现金回报（0~30）
    capped_div = min(m.div_yield_pct or 0.0, 8.0)
    sh_ret = (m.shareholder_yield_pct or 0.0) * 0.75 if m.market == "US" else 0.0
    ret_part = min(30.0, max(0.0, min(max(capped_div, sh_ret), 8.5) * 3.6))
    # 4) 资产质量安全垫（0~25；未核资产质量封顶 12 分中性，不伪造满分）
    if m.npl_ratio_pct is not None and m.provision_coverage_pct is not None:
        npl_s = min(10.0, max(0.0, (1.6 - m.npl_ratio_pct) * 11.0))
        prov_s = min(10.0, max(0.0, (m.provision_coverage_pct - 160.0) / 28.0))
        car_s = min(5.0, max(0.0, ((m.capital_adequacy_pct or 13.0) - 11.0) * 1.1))
        aq_part = npl_s + prov_s + car_s
    else:
        aq_part = 12.0
    return fair_pb, pb_disc, round(min(100.0, pbr_part + roe_part + ret_part + aq_part), 1)


def check_insurance_valuation_and_score(
    m: Any,
    pe_eff: float | None,
    eff_rf: float,
    fails: list[str],
    warns: list[str],
    tags: list[str],
) -> tuple[float | None, float | None, float]:
    """保险独立估值体系：区分寿险(偿付+ROE稳定性+P/EV提示)与财险(承保赔付率)，消除跨险种打分偏置。"""
    fair_pb = compute_bank_fair_pb(m.roe_pct, eff_rf, m.market, getattr(m, "roe_med_5y_pct", None))
    pb_disc = compute_pb_roe_discount(m.pb, fair_pb)
    is_life = _is_life_insurer(getattr(m, "industry", ""), getattr(m, "name", ""), getattr(m, "ticker", ""))

    if m.pb is not None and m.pb > INS_MAX_PB and (fair_pb is None or m.pb > fair_pb * 1.10):
        fails.append(f"保险PB估值偏贵(PB={m.pb:.2f}x>{INS_MAX_PB:.2f}x)")

    solv = getattr(m, "solvency_ratio_pct", None)
    loss_r = getattr(m, "ins_loss_ratio_pct", None)
    nbv_g = getattr(m, "nbv_yoy_pct", None)
    aq_verified = False

    if solv is not None:
        aq_verified = True
        if solv < INS_MIN_SOLVENCY_HARD:
            fails.append(f"险企综合偿付能力不足({solv:.1f}%<{INS_MIN_SOLVENCY_HARD:.0f}%)")
        elif solv < INS_MIN_SOLVENCY_WARN:
            warns.append(f"险企综合偿付能力偏紧({solv:.1f}%，介于{INS_MIN_SOLVENCY_HARD:.0f}%~{INS_MIN_SOLVENCY_WARN:.0f}%)")
        else:
            tags.append(f"偿付能力足({solv:.0f}%)")
    if loss_r is not None and not is_life:
        aq_verified = True
        if loss_r > INS_MAX_LOSS_RATIO_HARD:
            fails.append(f"财险赔付率过高({loss_r:.1f}%>{INS_MAX_LOSS_RATIO_HARD:.0f}%)")
        elif loss_r > INS_MAX_LOSS_RATIO_WARN:
            warns.append(f"财险赔付率偏高({loss_r:.1f}%，核查综合成本率)")
        else:
            tags.append(f"财险承保稳({loss_r:.0f}%)")
    elif is_life and solv is None:
        tags.append("寿险(须核P/EV与利差)")
    if nbv_g is not None and nbv_g >= 10.0:
        tags.append(f"NBV高增(+{nbv_g:.0f}%)")

    if not aq_verified:
        if is_life:
            warns.append("寿险未核偿付能力/内含价值(P/EV与投资利差须人工复核)")
        else:
            warns.append("险企未核偿付能力/赔付率(须人工复核P/EV与综合成本率)")
    else:
        warns.append("保险专项提示(请结合内含价值P/EV与投资端利率敏感性复核)")
    if getattr(m, "deep_audited", False) and getattr(m, "pb_pct_5y", None) is None:
        warns.append("险企缺5Y_PB分位，历史PB高位护栏未运行(请人工复核估值位置)")

    if fails or pe_eff is None:
        return fair_pb, pb_disc, 0.0

    # 1) PB 与 5Y PB 分位（0~25）
    pb_pct_part = min(13.0, max(0.0, (65.0 - (m.pb_pct_5y if m.pb_pct_5y is not None else 45.0)) * 0.25))
    pbr_part = min(12.0, max(0.0, (-pb_disc + 8.0) * 0.25)) if pb_disc is not None else 6.0
    # 2) ROE 水平与稳定性（0~30）
    roe_lvl = min(20.0, max(0.0, ((m.roe_pct or 0.0) - 8.0) * 1.8))
    stab = 10.0 if (m.roe_med_5y_pct is not None and m.roe_med_5y_pct >= 11.0) else (6.0 if (m.roe_med_5y_pct is not None and m.roe_med_5y_pct >= 8.0) else 4.0)
    # 3) 股东回报（0~25）
    capped_div = min(m.div_yield_pct or 0.0, 8.0)
    sh_ret = (m.shareholder_yield_pct or 0.0) * 0.75 if m.market == "US" else 0.0
    ret_part = min(25.0, max(0.0, min(max(capped_div, sh_ret), 8.5) * 3.2))
    # 4) 偿付/承保质量（0~20）：寿险绝不拿低表观赔付率吃满 20 分
    if solv is not None:
        aq_part = min(20.0, max(4.0, (solv - 140.0) * 0.16))
    elif not is_life and loss_r is not None:
        aq_part = min(20.0, max(4.0, (88.0 - loss_r) * 0.70))
    elif is_life:
        aq_part = 13.0 if (m.roe_med_5y_pct is not None and m.roe_med_5y_pct >= 12.0) else 10.0
    else:
        aq_part = 10.0
    return fair_pb, pb_disc, round(min(100.0, pb_pct_part + pbr_part + roe_lvl + stab + ret_part + aq_part), 1)


def check_reit_valuation_and_score(
    m: Any,
    eff_rf: float,
    eff_fcf: float | None,
    reit_min_div: float,
    reit_min_fcf: float,
    reit_max_pb_pct: float,
    reit_max_payout_fcf: float,
    fails: list[str],
    warns: list[str],
    tags: list[str],
) -> tuple[float | None, float]:
    """REIT 独立估值体系：优先按实算 NAREIT `P/FFO` + `FFO收益率` + `股息/FFO` 裁定，缺 FFO 降级 FCF 近似。"""
    div = m.div_yield_pct
    div_spread = round(div - eff_rf, 2) if div is not None else None
    div_below_rf = div is not None and round(div, 2) < round(eff_rf, 2)
    p_ffo = getattr(m, "p_ffo", None)
    ffo_y = getattr(m, "ffo_yield_pct", None)
    div_to_ffo = getattr(m, "div_to_ffo_pct", None)
    has_ffo = p_ffo is not None and p_ffo > 0 and ffo_y is not None and ffo_y > 0

    if m.pb_pct_5y is not None and m.pb_pct_5y > reit_max_pb_pct:
        fails.append(f"REIT估值处5年高位(PB分位={m.pb_pct_5y:.1f}%>{reit_max_pb_pct:.0f}%)")
    elif getattr(m, "deep_audited", False) and m.pb_pct_5y is None:
        warns.append("REIT缺5Y_PB分位，5年高位护栏未运行(请人工复核估值位置)")

    if has_ffo:
        if p_ffo > REIT_MAX_P_FFO:
            fails.append(f"REIT估值偏贵(P/FFO={p_ffo:.2f}x>{REIT_MAX_P_FFO:.1f}x)")
        min_ffo_y = max(REIT_MIN_FFO_YIELD_PCT, round(eff_rf + REIT_FFO_RF_SPREAD_PP, 2))
        if ffo_y < min_ffo_y:
            fails.append(f"REIT_FFO收益率不足({ffo_y:.2f}%<{min_ffo_y:.1f}%，需覆盖10Y+{REIT_FFO_RF_SPREAD_PP:.1f}pp)")
        if div is None or div < reit_min_div:
            fails.append(f"REIT股息率不足({div or 0.0:.2f}%<{reit_min_div:.1f}%)")
        elif div_below_rf:
            warns.append(f"REIT股息率({div:.2f}%)低于10Y无风险利率({eff_rf:.2f}%)，但FFO收益率{ffo_y:.2f}%具安全垫")
        if div_to_ffo is not None and div_to_ffo > REIT_MAX_DIV_TO_FFO_PCT:
            fails.append(f"REIT派息超FFO覆盖(股息/FFO={div_to_ffo:.1f}%>{REIT_MAX_DIV_TO_FFO_PCT:.1f}%)")
        if not fails:
            tags.extend(["REIT·P/FFO低估", "FFO覆盖安全"])
            warns.append(f"REIT赛道(已核NAREIT_FFO: P/FFO={p_ffo:.1f}x/股息占FFO {div_to_ffo or 0:.1f}%，仍须核查到期债务)")
    else:
        warns.append("REIT赛道(缺NAREIT_FFO降级FCF近似，请人工复核AFFO与到期债务)")
        min_reit_fcf = max(reit_min_fcf, round(eff_rf + 2.0, 2))
        beat_rf = (div_spread is not None and div_spread > 0) or (eff_fcf is not None and eff_fcf >= min_reit_fcf)
        if not (div is not None and div >= reit_min_div and eff_fcf is not None and eff_fcf >= reit_min_fcf and beat_rf):
            fails.append(
                f"REIT现金回报不足(需股息≥{reit_min_div:.1f}%且跑赢10Y无风险利率，或FCF≥{min_reit_fcf:.1f}%)"
            )
        if eff_fcf and eff_fcf > 0 and div and (div / eff_fcf * 100.0) > reit_max_payout_fcf:
            fails.append(f"REIT派息超FCF近似覆盖(股息/FCF={div / eff_fcf * 100.0:.1f}%>{reit_max_payout_fcf:.1f}%)")
        if div_below_rf and div is not None and div >= reit_min_div:
            warns.append(f"REIT股息率({div:.2f}%)低于10Y无风险利率({eff_rf:.2f}%)")
        if not fails:
            tags.extend(["REIT收息", "现金流覆盖"])

    if fails:
        return div_spread, 0.0

    # 独立 REIT 基本面评分（0~100）
    if has_ffo:
        pffo_part = min(30.0, max(0.0, (REIT_MAX_P_FFO - p_ffo) * 3.0 + 6.0))
        ffoy_part = min(25.0, max(0.0, (ffo_y - eff_rf) * 5.0))
        cov_cushion = max(0.0, 100.0 - (div_to_ffo or 95.0))
        div_part = min(25.0, max(0.0, min(div or 0.0, 8.0) * 2.5 + cov_cushion * 0.25))
        ic_s = min(10.0, max(0.0, ((m.interest_coverage or 3.0) - 2.0) * 2.5))
        pb_s = min(10.0, max(0.0, (70.0 - (m.pb_pct_5y if m.pb_pct_5y is not None else 45.0)) * 0.18))
        return div_spread, round(min(100.0, pffo_part + ffoy_part + div_part + ic_s + pb_s), 1)

    d_part = min(40.0, max(0.0, min(div or 0.0, 8.0) * 5.0))
    f_part = min(35.0, max(0.0, min(eff_fcf or 0.0, 12.0) * 2.8))
    p_part = min(25.0, max(0.0, (70.0 - (m.pb_pct_5y if m.pb_pct_5y is not None else 50.0)) * 0.40))
    return div_spread, round(min(100.0, d_part + f_part + p_part), 1)


def compute_timing_score(
    closes: Sequence[float],
    bg: BullGateVerdict,
    *,
    ret_20d_pct: float | None = None,
    ret_60d_pct: float | None = None,
    drawdown_52w_pct: float | None = None,
) -> float:
    """纯技术入场时机分（0~100），与基本面估值/财务 100% 物理隔离。

    四维等权拆解：
    - 均线多头结构（0~35）：Close > MA20、MA5 >= MA20、MA20 >= MA60；
    - 相对强弱 RS20D（0~25）：相对所属市场指数的 20 日超额收益；
    - 反追高健康带（0~20）：紧贴 MA20 上方 +0.5%~+6% 得分最高，急拉过热(>10%)与深套均扣分；
    - 波动率控波（0~20）：HV20 <=25% 满分，>65% 归零。
    """
    clean = [float(x) for x in closes if x is not None and float(x) > 0]
    if len(clean) < 20 or bg.close is None or bg.ma20 is None:
        return 0.0

    # 1) 均线趋势结构（0~35）
    ma60 = (sum(clean[-60:]) / 60.0) if len(clean) >= 60 else None
    vs_ma20 = bg.vs_ma20_pct if bg.vs_ma20_pct is not None else ((bg.close / bg.ma20 - 1.0) * 100.0)
    if bg.close > bg.ma20:
        trend_s = 15.0
    else:
        trend_s = max(0.0, 10.0 * (1.0 + vs_ma20 / 8.0))
    if bg.ma5 is not None and bg.ma5 >= bg.ma20:
        trend_s += 10.0
    elif bg.ma5 is not None:
        trend_s += max(0.0, 5.0 * (1.0 + (bg.ma5 / bg.ma20 - 1.0) * 100.0 / 5.0))
    if ma60 is not None:
        trend_s += 10.0 if bg.ma20 >= ma60 else (4.0 if bg.close >= ma60 else 0.0)
    else:
        trend_s += 5.0 if (ret_60d_pct is None or ret_60d_pct >= 0) else 2.0

    # 2) 相对强弱 RS20D（0~25）
    rs = bg.rs_20d_pct
    if rs is None:
        rs_s = 12.5
    elif rs <= -8.0:
        rs_s = 0.0
    elif rs <= -2.0:
        rs_s = (rs + 8.0) / 6.0 * 10.0
    elif rs <= 0.0:
        rs_s = 10.0 + (rs + 2.0) / 2.0 * 5.0
    elif rs <= 4.0:
        rs_s = 15.0 + rs / 4.0 * 7.0
    else:
        rs_s = min(25.0, 22.0 + (rs - 4.0) / 4.0 * 3.0)

    # 3) 反追高健康带（0~20）
    ret5 = bg.ret_5d_pct if bg.ret_5d_pct is not None else 0.0
    if vs_ma20 > 10.0 or ret5 > 10.0:
        ext_s = max(3.0, 9.0 - max(vs_ma20 - 10.0, ret5 - 10.0) * 0.5)
    elif 0.5 <= vs_ma20 <= 6.0 and ret5 <= 7.0:
        ext_s = 20.0
    elif 6.0 < vs_ma20 <= 10.0:
        ext_s = 20.0 - (vs_ma20 - 6.0) * 2.0
    elif 0.0 <= vs_ma20 < 0.5:
        ext_s = 16.0
    else:
        ext_s = max(2.0, 12.0 + vs_ma20 * 1.1)
    if ret5 > 7.0 and ext_s > 12.0:
        ext_s = max(10.0, ext_s - (ret5 - 7.0) * 1.5)

    # 4) 波动率控波（0~20）
    hv = bg.hv20_pct
    if hv is None:
        vol_s = 12.0
    elif hv <= 25.0:
        vol_s = 20.0
    elif hv <= 45.0:
        vol_s = 20.0 - (hv - 25.0) * 0.40
    elif hv <= 65.0:
        vol_s = 12.0 - (hv - 45.0) * 0.40
    else:
        vol_s = 0.0

    # 微调：深幅暴跌离 52W 高点过远且仍在左侧时略降分，且未通过铁律 62 门控时封顶 64.0 保证象限与时机分严格单调一致
    total = trend_s + rs_s + ext_s + vol_s
    if bg.status != BULL_GATE_ALLOW:
        if drawdown_52w_pct is not None and drawdown_52w_pct <= -35.0:
            total -= 4.0
        total = min(total, 64.0)
    return round(max(0.0, min(100.0, total)), 1)


def classify_action_quadrant(
    fundamental_score: float,
    timing_score: float,
    regime_status: str,
    passed: bool,
    event_status: str = "CLEAR",
) -> str:
    """将彻底解耦的「基本面分 × 时机分 × 铁律62形态 × 事件状态」映射为四象限研究动作标签（黄牌禁标优先建仓）。"""
    if not passed:
        return "—"
    if event_status == "YELLOW":
        return "🟡 右侧警示复核" if regime_status == BULL_GATE_ALLOW else "🟡 警示观察"
    high_fund = fundamental_score >= 52.0
    if regime_status == BULL_GATE_ALLOW:
        if high_fund and timing_score >= 65.0:
            return "⭐ 优先建仓"
        return "🟢 右侧观察"
    if regime_status == "OVERHEAT":
        return "⏳ 优质等回踩" if high_fund else "🟠 过热观察"
    return "👀 优质等右侧" if high_fund else "🔍 观察复核"


def is_finite_pos(val: float | None) -> bool:
    return val is not None and math.isfinite(val) and val > 0
