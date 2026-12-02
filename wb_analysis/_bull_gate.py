# lifecycle: reusable
# created: 2026-12-02
# usage: from wb_analysis._bull_gate import evaluate_bull_gate, format_bull_gate_block, parse_bull_gate_status   （库；不单独运行）
"""铁律 62「多头评级前置门控」的**唯一定义源**（Bullish Regime Gate）。

## 为什么需要（2026-12-02 实证）
对 `reports/` 全量 189 轮（交易日去重 161 笔）历史报告做真实后验回测（`wb_analysis/_outcome_tracker.py`）发现：
- 看空信号（Underweight/Sell）+10D 胜率 70.0%、+20D 胜率 85.7%，`Hold` +20D 躲过 72.2% 大跌；
- 但**看多信号（Buy/Overweight）+10D 胜率 0.0%（0/15，均收益 -10.19%，Alpha -7.21%）、+20D 胜率 0.0%（0/7）**。
逐笔复盘全部 18 笔历史看多，失败集中在四类结构性陷阱（16/16 可评估样本全落入下列任一条件）：
1. **趋势破位 / 左侧接飞刀（`TREND_BROKEN`）**：`Close <= MA20` 或 `MA5 < MA20`；
2. **相对基准持续失血（`RS20_WEAK`）**：相对所属市场基准 20 日超额收益 `RS_20D < -2.0%`；
3. **短期暴涨追高过热（`OVEREXTENDED_CHASE`）**：`ret_5d > +10.0%` 或 `距 MA20 偏离 > +10.0%`；
4. **极端高波剧震（`EXTREME_HV20`）**：`HV20 > 65.0%`（仅允许 `Hold` + 小仓位右侧条件试仓）。

本模块把上述四条硬门控与前瞻卖方 EPS 预期修正警示收成唯一纯函数，供 `_derive_stock` / `_derive_a_etf`
机算落盘至 `0_derived.md`，并由 `_lint_drafts` 读取同名标记 `[BULL_GATE: ...]` 做可执行拦截。
"""
from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass

__all__ = [
    "BULL_GATE_ALLOW",
    "BULL_GATE_BLOCK",
    "MAX_HV20_PCT",
    "MAX_MA20_EXT_PCT",
    "MAX_RET5_CHASE_PCT",
    "MIN_RS20_PCT",
    "BullGateVerdict",
    "evaluate_bull_gate",
    "format_bull_gate_block",
    "parse_bull_gate_status",
    "parse_eps_revision_net",
]

BULL_GATE_ALLOW = "ALLOW_BULL"
BULL_GATE_BLOCK = "BLOCK_BULL_CAP_NEUTRAL"

#: 相对市场基准 20 日超额收益下限（低于此值视为相对失血，禁发无条件看多）。
MIN_RS20_PCT = -2.0
#: 5 日累计涨幅追高警戒线（高于此值视为短期急拉过热，应等回踩而非追高看多）。
MAX_RET5_CHASE_PCT = 10.0
#: 现价相对 MA20 的正偏离警戒线（高于此值视为远离均线过热）。
MAX_MA20_EXT_PCT = 10.0
#: 20 日年化历史波动率上限（超过此值属极端剧震区，禁发无条件看多评级）。
MAX_HV20_PCT = 65.0

_GATE_TOKEN_RE = re.compile(r"\[BULL_GATE:\s*(ALLOW_BULL|BLOCK_BULL_CAP_NEUTRAL)\]")
_VETO_LINE_RE = re.compile(r"触发否决项[:：]\s*([^\n]+)")
_EPS_NET_RE = re.compile(r"eps_rev_net_30d\s*[:：]\s*([+-]?\d+)")


@dataclass(frozen=True)
class BullGateVerdict:
    """多头前置门控机算结果。"""

    status: str
    vetoes: tuple[str, ...]
    warnings: tuple[str, ...]
    close: float | None = None
    ma5: float | None = None
    ma20: float | None = None
    vs_ma20_pct: float | None = None
    ret_5d_pct: float | None = None
    rs_20d_pct: float | None = None
    hv20_pct: float | None = None
    eps_rev_net_30d: int | None = None

    @property
    def blocked(self) -> bool:
        return self.status == BULL_GATE_BLOCK


def _compute_hv20(closes: Sequence[float]) -> float | None:
    if len(closes) < 21:
        return None
    tail = [float(x) for x in closes[-21:] if x is not None and float(x) > 0]
    if len(tail) < 21:
        return None
    rets = [math.log(tail[i] / tail[i - 1]) for i in range(1, len(tail))]
    mean = sum(rets) / len(rets)
    var = sum((x - mean) ** 2 for x in rets) / (len(rets) - 1)
    return round(math.sqrt(var * 252.0) * 100.0, 2)


def evaluate_bull_gate(
    closes: Sequence[float],
    *,
    ret_5d_pct: float | None = None,
    ret_20d_pct: float | None = None,
    bench_ret_20d_pct: float | None = None,
    rs_20d_pct: float | None = None,
    hv20_pct: float | None = None,
    eps_rev_net_30d: int | None = None,
) -> BullGateVerdict:
    """纯函数：按四条硬结构门控 + 卖方 EPS 修正警示判定是否允许给出 `Buy / Overweight`。

    `closes` 按时间从旧到新排列（至少需要 20 根收盘价以计算 MA20；不足 20 根时判趋势不可确认并阻断）。
    """
    clean = [float(x) for x in closes if x is not None and float(x) > 0]
    vetoes: list[str] = []
    warnings: list[str] = []

    close = clean[-1] if clean else None
    ma5 = (sum(clean[-5:]) / 5.0) if len(clean) >= 5 else None
    ma20 = (sum(clean[-20:]) / 20.0) if len(clean) >= 20 else None
    vs_ma20 = round((close / ma20 - 1.0) * 100.0, 2) if (close and ma20) else None

    if ret_5d_pct is None and len(clean) >= 6:
        ret_5d_pct = round((clean[-1] / clean[-6] - 1.0) * 100.0, 2)
    if ret_20d_pct is None and len(clean) >= 21:
        ret_20d_pct = round((clean[-1] / clean[-21] - 1.0) * 100.0, 2)
    if rs_20d_pct is None and ret_20d_pct is not None and bench_ret_20d_pct is not None:
        rs_20d_pct = round(ret_20d_pct - bench_ret_20d_pct, 2)
    if hv20_pct is None:
        hv20_pct = _compute_hv20(clean)

    # 1. 趋势多头确认
    if close is None or ma5 is None or ma20 is None:
        vetoes.append("INSUFFICIENT_BARS(有效日线<20根，无法确认均线多头)")
    elif close <= ma20 or ma5 < ma20:
        vetoes.append(
            f"TREND_BROKEN(Close={close:.2f}, MA5={ma5:.2f}, MA20={ma20:.2f}；未满足 Close>MA20 且 MA5>=MA20)"
        )

    # 2. 相对大盘 20 日强弱
    if rs_20d_pct is not None and rs_20d_pct < MIN_RS20_PCT:
        vetoes.append(f"RS20_WEAK(20日相对基准={rs_20d_pct:+.2f}% < {MIN_RS20_PCT:+.1f}%)")

    # 3. 禁止短期暴涨过热追高
    chase_reasons: list[str] = []
    if ret_5d_pct is not None and ret_5d_pct > MAX_RET5_CHASE_PCT:
        chase_reasons.append(f"5日涨幅={ret_5d_pct:+.2f}%>{MAX_RET5_CHASE_PCT:.0f}%")
    if vs_ma20 is not None and vs_ma20 > MAX_MA20_EXT_PCT:
        chase_reasons.append(f"距MA20={vs_ma20:+.2f}%>{MAX_MA20_EXT_PCT:.0f}%")
    if chase_reasons:
        vetoes.append(f"OVEREXTENDED_CHASE({'；'.join(chase_reasons)})")

    # 4. 极端高波封顶
    if hv20_pct is not None and hv20_pct > MAX_HV20_PCT:
        vetoes.append(f"EXTREME_HV20(HV20={hv20_pct:.2f}% > {MAX_HV20_PCT:.0f}%)")

    # 5. 前瞻卖方 EPS 修正警示（软警示，供基本面与终审重点核查）
    if eps_rev_net_30d is not None and eps_rev_net_30d < 0:
        warnings.append(f"EPS_REV_DOWN(近30日卖方EPS净修正={eps_rev_net_30d:+d}，下修多于上修)")

    status = BULL_GATE_BLOCK if vetoes else BULL_GATE_ALLOW
    return BullGateVerdict(
        status=status,
        vetoes=tuple(vetoes),
        warnings=tuple(warnings),
        close=round(close, 4) if close is not None else None,
        ma5=round(ma5, 4) if ma5 is not None else None,
        ma20=round(ma20, 4) if ma20 is not None else None,
        vs_ma20_pct=vs_ma20,
        ret_5d_pct=ret_5d_pct,
        rs_20d_pct=rs_20d_pct,
        hv20_pct=hv20_pct,
        eps_rev_net_30d=eps_rev_net_30d,
    )


def parse_eps_revision_net(md: str) -> int | None:
    """从证据包 §3 的卖方预期修正块提取 `eps_rev_net_30d` 整数值。"""
    m = _EPS_NET_RE.search(md or "")
    return int(m.group(1)) if m else None


def format_bull_gate_block(verdict: BullGateVerdict) -> str:
    """格式化输出至 `0_derived.md` 的标准化多头门控段落（含机读标记 `[BULL_GATE: ...]`）。"""
    parts: list[str] = []
    if verdict.close is not None and verdict.ma5 is not None and verdict.ma20 is not None:
        parts.append(
            f"Close={verdict.close:.2f} / MA5={verdict.ma5:.2f} / MA20={verdict.ma20:.2f}"
            f"（距MA20 {verdict.vs_ma20_pct:+.2f}%）"
        )
    if verdict.ret_5d_pct is not None:
        parts.append(f"5日涨跌={verdict.ret_5d_pct:+.2f}%")
    if verdict.rs_20d_pct is not None:
        parts.append(f"RS_20D={verdict.rs_20d_pct:+.2f}%")
    if verdict.hv20_pct is not None:
        parts.append(f"HV20={verdict.hv20_pct:.2f}%")
    if verdict.eps_rev_net_30d is not None:
        parts.append(f"卖方30D EPS净修正={verdict.eps_rev_net_30d:+d}")

    lines = [
        f"  判定：[BULL_GATE: {verdict.status}]",
        f"  核心读数：{' | '.join(parts) if parts else '(不足)'}",
    ]
    if verdict.blocked:
        lines.append(f"  触发否决项：{'；'.join(verdict.vetoes)}")
        lines.append(
            "  ⇒ ⛔ **硬门控约束（铁律 62）**：研究经理 / 交易员 / 组合经理**不得**输出无条件"
            "看多评级（须维持观望或更谨慎档位），看多逻辑一律改写为「右侧放量站稳均线/回踩确认后的条件单」。"
        )
    else:
        lines.append("  触发否决项：无（趋势、相对强弱、乖离与波动率四项结构门控全部通过）")
        lines.append(
            "  ⇒ ✓ 多头结构放行：仍须结合估值、盈亏比 ≥2:1 与不利证据综合裁定，不代表自动看多。"
        )
    for w in verdict.warnings:
        lines.append(f"  ⚠️ 前瞻警示：{w}")
    return "\n".join(lines)


def parse_bull_gate_status(derived_text: str) -> tuple[str | None, list[str]]:
    """从 `0_derived.md` 文本中解析 `[BULL_GATE: ...]` 状态及否决项列表。"""
    m = _GATE_TOKEN_RE.search(derived_text or "")
    if not m:
        return None, []
    status = m.group(1)
    reasons: list[str] = []
    vm = _VETO_LINE_RE.search(derived_text[m.start():])
    if vm and status == BULL_GATE_BLOCK:
        raw = vm.group(1).strip()
        if raw and not raw.startswith("无"):
            reasons = [x.strip() for x in raw.split("；") if x.strip()]
    return status, reasons
