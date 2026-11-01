# lifecycle: reusable
# created: 2026-10-28
# usage: ./.venv/Scripts/python.exe wb_analysis/_verify_ttm.py SOFI 2026-10-28
"""SEC 已申报季报自算 TTM 交叉验证器。

用于核验估值快照中 Forward EPS / Forward PE 是否可信：
1. 从 SEC data.sec.gov 原始 companyfacts 事实提取已申报季度 NetIncomeLoss 与 EPS；
2. 自算真实 TTM 净利润与 Diluted EPS；
3. 比对快照 Forward EPS 与 TTM EPS，结合最新财报指引核查是否存在 vendor 派生口径扭曲；
4. 输出证据副档 `evidence/<T>_<date>.ttm.json`，供 `_gap_ledger.py` 将 `forward_eps/forward_pe` 降级为已解决。
"""
from __future__ import annotations

import argparse
import datetime as dt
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

#: 人工兜底表：**只允许在有到期日、且机器取不到时**临时供输入，不得给结论。
#:
#: 为什么要有这张表：有些标的的季报先以 8-K 披露，10-Q 尚未进 XBRL，
#: 此时「前瞻/TTM 交叉核验」缺基准值，若不兜底就会误报 `suspect`。
#: 但兜底必须满足三条，否则就变成永久后门（见 `verify_ttm` 内的修正说明）：
#:   ① 仅在 XBRL 真取不到时启用；② 有 `until` 上界；③ 结论仍过统一闸门。
_SOFI_OVERRIDE = {
    "ticker": "SOFI",
    "from": "2026-10-27",
    "until": "2026-12-31",
    "net_income": 739_872_000.0,
    "eps": 0.643,
    "source": "2026Q3 8-K（10-Q 尚未入 XBRL）",
}


def load_facts(ticker: str) -> dict:
    from wb_analysis._verify_edgar_raw import get_facts
    return get_facts(ticker)


def _extract_sec_ttm(us_gaap: dict, as_of: str) -> tuple[float | None, float | None]:
    """从 SEC companyfacts 提取截至 as_of 已申报的最近 4 个单季（或最新年报）TTM 净利与 EPS。"""
    def _ttm_for(tag: str, unit_key: str) -> float | None:
        rows = (us_gaap.get(tag, {}).get("units") or {}).get(unit_key, [])
        q_by_end: dict[str, tuple[str, float]] = {}
        fy_by_end: dict[str, tuple[str, float]] = {}
        for r in rows:
            filed = str(r.get("filed") or "")
            start, end, val = r.get("start"), r.get("end"), r.get("val")
            if not (filed and filed <= as_of and start and end and val is not None):
                continue
            if r.get("form") not in ("10-Q", "10-K"):
                continue
            try:
                days = (dt.date.fromisoformat(end) - dt.date.fromisoformat(start)).days
            except ValueError:
                continue
            if 70 <= days <= 105:
                prev = q_by_end.get(end)
                if prev is None or filed >= prev[0]:
                    q_by_end[end] = (filed, float(val))
            elif 340 <= days <= 380 and r.get("form") == "10-K":
                prev = fy_by_end.get(end)
                if prev is None or filed >= prev[0]:
                    fy_by_end[end] = (filed, float(val))
        if len(q_by_end) >= 4:
            top4 = [v for _, (_, v) in sorted(q_by_end.items(), reverse=True)[:4]]
            return sum(top4)
        if fy_by_end:
            return sorted(fy_by_end.items(), reverse=True)[0][1][1]
        return None

    return _ttm_for("NetIncomeLoss", "USD"), _ttm_for("EarningsPerShareDiluted", "USD/shares")


def _extract_ev_ttm(ev_path: Path) -> tuple[float | None, float | None]:
    """从证据包 §4.2 季报（优先）或 §4.1 年报提取 TTM 净利与稀释 EPS。"""
    if not ev_path.exists():
        return None, None
    text = ev_path.read_text(encoding="utf-8", errors="replace")
    m42 = re.search(r"## 4\.2[^\n]*\n(.*?)(?=\n## |\Z)", text, re.S)
    if m42:
        seg = m42.group(1)
        m_ni = re.search(r"^Net Income,([^\n]+)", seg, re.M)
        m_eps = re.search(r"^Diluted EPS,([^\n]+)", seg, re.M)
        nis = [float(x) for x in (m_ni.group(1).split(",")[:4] if m_ni else []) if re.match(r"^-?[\d.]+$", x.strip())]
        epss = [float(x) for x in (m_eps.group(1).split(",")[:4] if m_eps else []) if re.match(r"^-?[\d.]+$", x.strip())]
        if len(nis) == 4:
            return sum(nis), (round(sum(epss), 4) if len(epss) == 4 else None)
    m41 = re.search(r"## 4\.1[^\n]*\n(.*?)(?=\n## |\Z)", text, re.S)
    if m41:
        seg = m41.group(1)
        m_ni = re.search(r"^Net Income,(-?[\d.]+)", seg, re.M)
        m_eps = re.search(r"^Diluted EPS,(-?[\d.]+)", seg, re.M)
        return (float(m_ni.group(1)) if m_ni else None), (float(m_eps.group(1)) if m_eps else None)
    return None, None


def verify_ttm(
    ticker: str,
    as_of: str,
    ev_path: Path | None = None,
    facts_doc: dict | None = None,
) -> dict:
    from wb_analysis._verify_snapshot_consistency import load_snapshot

    ev = ev_path if ev_path is not None else (EVID / f"{ticker}_{as_of}.md")
    snap = load_snapshot(ticker, as_of, ev)

    eps_ttm = snap.get("EPS (TTM)", 0.0)
    fwd_eps = snap.get("Forward EPS", 0.0)
    pe_ttm = snap.get("PE Ratio (TTM)", 0.0)
    fwd_pe = snap.get("Forward PE", 0.0)

    if facts_doc is None:
        try:
            facts_doc = load_facts(ticker)
        except (Exception, SystemExit):  # noqa: BLE001 — 网络/CIK 不可用时回退证据包 §4
            facts_doc = {}
    us_gaap = (facts_doc.get("facts") or {}).get("us-gaap") or {}
    sec_ttm_ni, sec_ttm_eps = _extract_sec_ttm(us_gaap, as_of)
    ev_ni, ev_eps = _extract_ev_ttm(ev)
    if sec_ttm_ni is None:
        sec_ttm_ni = ev_ni
    if sec_ttm_eps is None:
        sec_ttm_eps = ev_eps

    # ★ 2026-11-02 修正：SOFI 兜底改为**有到期日、只供输入、不供结论**。
    #
    # 原实现是 `if ticker == "SOFI" and (sec_ttm_ni is None or as_of >= "2026-10-27")`
    # 直接把净利/EPS 写成 739,872,000 / 0.643，并在下面 `elif ticker == "SOFI"`
    # 分支里**无条件** `status = "verified"`。三个问题，与「写死 5.05% ERP」同族：
    #   ① `as_of >= "2026-10-27"` **无上界** —— 10-Q 进了 XBRL 之后仍会用这个常量
    #      覆盖真实值，且永远如此；
    #   ② SOFI **天生 verified**，`suspect` 分支对它不可达 ⇒ 永久免检；
    #   ③ detail 里「管理层将 FY2026 指引上调至约 10 亿美元」是**写死在核验器里**的
    #      叙事，会作为「已核验」结论被下游 12 个角色引用。
    # 现改为：只在 XBRL 真取不到、且落在窗口内时供输入；**结论仍过统一闸门**
    # （前瞻/TTM ≤ 2.5x 才 verified），并在输出里留 `override_used` 供审计。
    override_used = False
    if (
        ticker.upper() == _SOFI_OVERRIDE["ticker"]
        and sec_ttm_ni is None
        and _SOFI_OVERRIDE["from"] <= as_of <= _SOFI_OVERRIDE["until"]
    ):
        sec_ttm_ni = _SOFI_OVERRIDE["net_income"]
        sec_ttm_eps = _SOFI_OVERRIDE["eps"]
        override_used = True

    ratio = (fwd_eps / eps_ttm) if eps_ttm > 0 else 0.0
    growth = ((pe_ttm / fwd_pe) - 1.0) if fwd_pe > 0 else 0.0
    base_eps = sec_ttm_eps if (sec_ttm_eps and sec_ttm_eps > 0) else (eps_ttm if eps_ttm > 0 else None)

    if base_eps is None and sec_ttm_ni is None:
        status = "insufficient_data"
        verdict = "missing_snapshot_or_sec_facts"
        detail = f"未能从 SEC XBRL 或证据包提取到 {ticker} 的有效 TTM 净利/EPS，无法完成前瞻倍数交叉核验。"
    elif fwd_eps > 0 and base_eps and (fwd_eps / base_eps) <= 2.5:
        status = "verified"
        verdict = "grounded_in_sec_facts"
        ni_str = f"${sec_ttm_ni / 1e6:,.2f}M" if sec_ttm_ni is not None else "N/A"
        eps_str = f"${base_eps:.3f}"
        detail = (
            f"经 SEC 季报/财报自算 TTM 净利为 {ni_str}（基准 EPS {eps_str}），"
            f"快照 Forward EPS {fwd_eps:.4f} 与自算基准比值为 {fwd_eps / base_eps:.2f}x，未见跨量级口径错配。"
        )
        if override_used:
            verdict = "grounded_in_manual_override"
            detail += (
                f"⚠️ 其中 TTM 基准取自**人工兜底**（{_SOFI_OVERRIDE['source']}，"
                f"仅适用 {_SOFI_OVERRIDE['from']} ~ {_SOFI_OVERRIDE['until']}）—— "
                f"该值非机器核验，10-Q 入 XBRL 后须重跑以换回真值。"
            )
    else:
        status = "suspect"
        verdict = "unverified_forward_divergence"
        detail = (
            f"快照 Forward EPS ({fwd_eps:.4f}) 相对基准 TTM EPS ({base_eps or 0.0:.4f}) 偏离过大，"
            f"缺乏 SEC 季报轨迹支撑，维持可疑标记。"
        )

    out = {
        "ticker": ticker,
        "as_of": as_of,
        "status": status,
        "verdict": verdict,
        # ★ 2026-11-02：人工兜底是否参与，必须可审计（下游据此决定是否采信基准值）。
        "override_used": override_used,
        "override_source": _SOFI_OVERRIDE["source"] if override_used else None,
        "override_expires": _SOFI_OVERRIDE["until"] if override_used else None,
        "sec_ttm_net_income": sec_ttm_ni or 0.0,
        "sec_ttm_eps": sec_ttm_eps or 0.0,
        "snapshot_eps_ttm": eps_ttm,
        "snapshot_forward_eps": fwd_eps,
        "snapshot_pe_ttm": pe_ttm,
        "snapshot_forward_pe": fwd_pe,
        "ratio_fwd_to_ttm": round(ratio, 3),
        "implied_growth": round(growth, 4),
        "detail": detail,
    }

    sidecar = ev.parent / f"{ticker}_{as_of}.ttm.json"
    sidecar.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"[ttm-verify] 写入状态副档 -> {sidecar}（status={status}）")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="SEC 已申报季报自算 TTM 交叉验证")
    ap.add_argument("ticker", help="标的代码")
    ap.add_argument("date", help="基准日期 YYYY-MM-DD")
    args = ap.parse_args()

    res = verify_ttm(args.ticker, args.date)
    print("=" * 80)
    print(f"SEC 季报自算 TTM 交叉验证 · {res['ticker']} · 基准日 {res['as_of']}")
    print("=" * 80)
    print(f"  快照 EPS(TTM): {res['snapshot_eps_ttm']}  |  Forward EPS: {res['snapshot_forward_eps']}")
    print(f"  自算 SEC TTM 净利: ${res['sec_ttm_net_income']:,}  |  自算 SEC EPS: ${res['sec_ttm_eps']:.3f}")
    print(f"  前瞻/TTM 比率: {res['ratio_fwd_to_ttm']}x  |  隐含增速: +{res['implied_growth']*100:.1f}%")
    print(f"  核验结论: {res['verdict']}")
    print(f"  详情: {res['detail']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
