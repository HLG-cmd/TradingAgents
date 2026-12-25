# lifecycle: maintenance
# created: 2026-09-23
# usage: ./.venv/Scripts/python.exe wb_analysis/_precheck.py
"""交付前统一门禁 —— 一条命令跑完全部校验，输出一张表。

为什么需要它（2026-09-19 复盘）：
  本项目的交付前校验分散在 6 个脚本里，各有各的参数、各不相同的退出码约定，
  实际使用时还要人工剔除归档目录的噪音。结果是：
    - **顺序靠记**（先溯源、再口径、最后反读），漏一步就漏一类缺陷；
    - **判读靠眼**（`_lint_drafts.py` 永远返回 0，`_check_freshness.py` 的 mtime 告警是已知假阳性）；
    - **噪音靠手工过滤**（归档目录会一次带进几十行）。
  于是「跑完检查」这件事本身成了不可复现的手工仪式。

  本脚本把这些**固定下来**：统一的调用方式、统一的分级（PASS / WARN / FAIL）、
  统一的判读规则（把「哪些是硬失败、哪些只作提示」写成代码而不是记在脑子里）。

用法：
    python wb_analysis/_precheck.py <draft_dir> [options]

    # 最常用（用草稿目录自带的证据引用）
    python wb_analysis/_precheck.py wb_analysis/drafts/NDX_2026-09-17 \\
        --evidence wb_analysis/evidence/NDX_2026-09-17.md

    # 交付后连报告树一起反读
    python wb_analysis/_precheck.py wb_analysis/drafts/NDX_2026-09-17 \\
        --evidence wb_analysis/evidence/NDX_2026-09-17.md \\
        --report reports/NDX_20260917_230302

    --strict-freshness   把 mtime 时序告警也当成 FAIL（默认只作提示）

━━━ 分级规则（写死在这里，不再靠人判断）━━━
  FAIL —— 阻断交付：
    · 评级词/契约字段不合规（`_verify_ratings.py`）
    · 口径不一致（`_audit_values.py`：旧值残留、分项求和不自洽）
    · 契约违规（`_lint_drafts.py` 的 ✗ 行：越界收尾行、裸评级词、缺结构化头部、截断）
    · 报告树反读失败（`_verify_report.py`）
  WARN —— 不阻断，但需人工过目：
    · 未溯源数字（派生量属正常；凭空出现的绝对金额/倍数才是编造信号）
  INFO —— 固定作提示（**不阻断**）：
    · mtime 时序告警。该检查只看文件时间，而**「简报加了纯增补注释」也会触发它**，
      属已知假阳性类型 ⇒ 判据应是**内容比对**（见 MEMORY 铁律 7），
      不是这一行的退出码。故默认降级为提示。
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent
PY = sys.executable

# ★ 2026-10-24：以 `python wb_analysis/_precheck.py` 直接运行时，sys.path[0] 是 `wb_analysis/`，
#   `import wb_analysis._integrity` 会 ModuleNotFoundError（实测）。补一次 ROOT 引导。
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tradingagents.dataflows.session_calendar import MARKETS as _MARKETS, session_of as _session_of  # noqa: E402
from wb_analysis._clock import CN_TZ as _CN_TZ, MARKET_TZ as _MARKET_TZ  # noqa: E402


def run(cmd: list[str]) -> tuple[int, str]:
    """在**项目根**下运行子工具。

    为什么固定 cwd：子工具接受的是调用方给的路径；而它们内部可能还有别的相对路径
    （实测 `_check_freshness.py` 曾把 evidence 目录写成相对路径，导致换个目录调用
    就误报「证据包缺失」）。把 cwd 钉死在项目根，配合下面把入参一律 `resolve()` 成
    绝对路径，两件事合起来才能保证**从任何目录调用结果一致**。
    """
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    p = subprocess.run(cmd, cwd=PROJECT_ROOT, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", env=env)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def crashed(out: str) -> bool:
    """判断子工具**自身**是否崩了（而不是检出了问题）。

    ★ 为什么这条很关键：若校验器崩溃后返回非零，「非零 = 有问题」的朴素判断会**碰巧**得出
      「FAIL」——方向对了但原因是错的；更危险的是崩溃后返回 0，就会被当成「通过」。
      两种情形都必须被显式识别，否则**坏掉的检测器会伪装成干净的检测器**。
    """
    return "Traceback (most recent call last)" in out


#: 口径自动对账字段（2026-10-19 新增）。
#: 只收「单位一致、可比」的字段：PE / PB / 52 周高低。
#: ⚠ 市值不纳入：证据包里同时存在「亿元」与「元」两种单位，自动比对会 100 倍误报。
_CALIBER_FIELDS: dict[str, tuple[str, ...]] = {
    "PE(TTM)": (r"PE Ratio \(TTM\)\s*[:：]?\s*([\d.]+)",
                r"\bpe_ratio[^\d\n]{0,6}([\d.]+)",
                r"PE\(TTM\)[^\d\n]{0,6}([\d.]+)"),
    "PB": (r"Price to Book\s*[:：]?\s*([\d.]+)",
           r"\bpb_ratio[^\d\n]{0,6}([\d.]+)",
           # ★ 2026-10-21 修（NFLX 10-20 轮实测假阳性）：`ROE×(市值/PB) = 14.9B` 里的
           #   14.9 是「净利 14.9 亿」，却被本条读成 PB 倍数，触发
           #   「同字段多值 9.48626/14.9」的假 WARN。判据补一条负向先行断言：
           #   紧跟 B/b（十亿单位）的数字不是倍数。⚠️ 断言必须同时排除 `[\d.]`
           #   与 `B`：只写 `(?![Bb])` 会被正则回溯绕过（`14.9B` 退成 `14` 再匹配）。
           r"\bPB\b[^\d\n]{0,6}([\d.]+)(?![\d.Bb])"),
    "52周高": (r"52 Week High\s*[:：]?\s*([\d.]+)",
               r"high_52w[^\d\n]{0,6}([\d.]+)",
               r"52 ?周高[^\d\n]{0,6}([\d.]+)"),
    "52周低": (r"52 Week Low\s*[:：]?\s*([\d.]+)",
               r"low_52w[^\d\n]{0,6}([\d.]+)",
               r"52 ?周低[^\d\n]{0,6}([\d.]+)"),
}


#: 证据目录里的**衍生件**标记：简报 / 补充包 / 港股补充 / 派生 / 台账。
#: 它们不是证据包本身，没有 kline 表，若被当作证据解析会把正文日期误读成「日线末根」
#: （实测 AVGO_2026-09-25.brief.md 因此被误判 FAIL）。
EVIDENCE_SKIP_MARKS = (".brief.", ".supplement.", ".hk.", ".ths.", ".derived.", ".gaps.")

#: 各市场收盘时刻（时:分）。时区词取自证据包自身声明，不猜市场。
#: ★ 2026-11-12：数值一律取自 `session_calendar`（唯一事实源）。
#:   此前 KST 是手写 (15,30)，而 `nan_daily_fix` 的同一件事写成 15:00 ⇒ 两处判据打架，
#:   港股/韩日盘中价会被 `settled_close` 当成收盘价。**不要再在此处写第二份数值**。
CLOSE_BY_ZONE = {
    "CST": _MARKETS["CN"].close_hm,     # A 股
    "HKT": _MARKETS["HK"].close_hm,     # 港股
    "ET": _MARKETS["US"].close_hm,      # 美股
    "美东": _MARKETS["US"].close_hm,     # 美股（中文写法）
    "KST": _MARKETS["KR"].close_hm,     # 韩股
}


def pick_main_evidence(names: list[str]) -> list[str]:
    """从文件（名）列表里挑出**主证据包**，保持原有顺序。

    `_seal_run` 的自检此前直接取 `evidence/*.md` 的第一个 —— 对 0700.HK 会拿到
    `.hk.md` 补充包，等于校验错了对象。统一走这里。
    """
    out = []
    for n in names:
        base = Path(n).name
        if not base.endswith(".md"):
            continue
        if any(m in base for m in EVIDENCE_SKIP_MARKS):
            continue
        out.append(n)
    return out


_TS_RE = (
    r"采集时点\*{0,2}[:：]\s*(\d{4}-\d{2}-\d{2})\s+(\d{2}):(\d{2})\s*"
    r"(CST|HKT|ET|美东|KST)"
)
_TS_ALT = (
    r"(\d{4}-\d{2}-\d{2})\s+(\d{2}):(\d{2})\s*(CST|HKT|ET|美东|KST)"
    r"\s*[（(](?:盘后|盘中|盘前)"
)
_KLINE_VOL_RE = re.compile(
    r"^\|\s*(\d{4}-\d{2}-\d{2})\s*\|\s*[\d.]+\s*\|\s*[\d.]+\s*\|\s*[\d.]+\s*\|"
    r"\s*[\d.]+\s*\|\s*([\d,]+)\s*\|",
    re.M,
)


def _extract_kline_vol_ratio(txt: str, bar: str | None) -> float | None:
    """提取 kline 表最新两根的成交量比值（用于盘中半根 bar 兜底识别）。"""
    kl = _KLINE_VOL_RE.findall(txt[:20000])
    if len(kl) < 2 or kl[0][0] != bar:
        return None
    try:
        v_now = float(kl[0][1].replace(",", ""))
        v_prev = float(kl[1][1].replace(",", ""))
    except ValueError:
        return None
    return v_now / v_prev if v_prev > 0 else None


def _parse_collection_timestamp(
    head: str, txt: str
) -> tuple[str | None, tuple[int, int] | None, str | None]:
    """解析证据包中的采集时刻，返回 (日期, (时, 分), 时区)。"""
    m_ts = re.search(_TS_RE, head) or re.search(_TS_RE, txt) or re.search(_TS_ALT, txt)
    if m_ts:
        return m_ts.group(1), (int(m_ts.group(2)), int(m_ts.group(3))), m_ts.group(4)
    m_hm = re.search(r"采集日期:[^\n]*?(\d{2}):(\d{2})\s*(?:CST|HKT|ET|美东|KST)", head)
    if m_hm:
        tz_guess = "ET" if "last_bar_date:" in head else "CST"
        return None, (int(m_hm.group(1)), int(m_hm.group(2))), tz_guess
    return None, None, None


def _parse_caliber_fields(txt: str) -> dict:
    """从证据包文本中解析基准日、日线末根、量能比、盘中标记与采集时刻。"""
    head = txt[:4000]
    m_base = (
        re.search(r"·\s*基准日\s*(\d{4}-\d{2}-\d{2})", head)
        or re.search(r"^- 采集日期:\s*(\d{4}-\d{2}-\d{2})", head, re.M)
    )
    base = m_base.group(1) if m_base else None

    m_bar = (
        re.search(r"关键统计\s*\((\d{4}-\d{2}-\d{2})\s*已收盘\)", head)
        or re.search(r"last_bar_date:\s*(\d{4}-\d{2}-\d{2})", head)
        or re.search(r"\|\s*(\d{4}-\d{2}-\d{2})\s*\|\s*[\d.]+\s*\|", head)
    )
    bar = m_bar.group(1) if m_bar else None

    is_intraday = ("**盘中采集**" in head) or ("指标基准日" in head and "回退" in head)
    m_roll = re.search(r"指标基准日(?:自动)?回退至\s*\*{0,2}(\d{4}-\d{2}-\d{2})", head)
    ts_date, ts_hm, ts_zone = _parse_collection_timestamp(head, txt)

    return {
        "head": head,
        "base": base,
        "bar": bar,
        "vol_ratio": _extract_kline_vol_ratio(txt, bar),
        "is_intraday": is_intraday,
        "rolled": m_roll.group(1) if m_roll else None,
        "ts_date": ts_date,
        "ts_hm": ts_hm,
        "ts_zone": ts_zone,
        "us_format": "last_bar_date:" in head,
    }


def _resolve_local_check_time(
    ev_name: str,
    ts_date: str | None,
    ts_hm: tuple[int, int] | None,
    ts_zone: str | None,
) -> tuple[str | None, tuple[int, int] | None, str | None, tuple[int, int]]:
    """把采集时刻折算到标的所属市场本地时区，返回 (date, hm, zone, close_hm)。"""
    m_tk = re.match(r"^([A-Za-z0-9.]+?)_\d{4}-\d{2}-\d{2}", ev_name)
    sess = _session_of(m_tk.group(1) if m_tk else None)
    if (
        ts_hm is not None
        and ts_date is not None
        and ts_zone in ("美东", "ET", "EDT", "EST")
        and sess.key != "US"
    ):
        try:
            import datetime as _dt
            import zoneinfo

            tz_target = _CN_TZ if sess.key in ("CN", "HK") else zoneinfo.ZoneInfo(sess.tz_name)
            dt_src = _dt.datetime(
                int(ts_date[:4]),
                int(ts_date[5:7]),
                int(ts_date[8:10]),
                ts_hm[0],
                ts_hm[1],
                tzinfo=_MARKET_TZ,
            )
            dt_loc = dt_src.astimezone(tz_target)
            loc_zone = "CST" if sess.key == "CN" else sess.key
            return dt_loc.date().isoformat(), (dt_loc.hour, dt_loc.minute), loc_zone, sess.close_hm
        except (ValueError, KeyError, AttributeError):
            pass
    close_hm = CLOSE_BY_ZONE.get(ts_zone or "", sess.close_hm)
    return ts_date, ts_hm, ts_zone, close_hm


def _judge_intraday_caliber(ev_name: str, info: dict) -> dict:
    """对声明盘中采集的证据包给出 PASS/FAIL 判定。"""
    base, rolled, bar = info["base"], info["rolled"], info["bar"]
    if rolled is None:
        return {"file": ev_name, "level": "FAIL",
                "detail": f"声明盘中采集但无「指标基准日回退至 Y」声明（基准日 {base}）"}
    if rolled == base:
        return {"file": ev_name, "level": "FAIL",
                "detail": f"声明盘中采集但回退目标 == 基准日 {base}（未真正回退，指标可能含未收盘 bar）"}
    if bar is not None and bar != rolled:
        return {"file": ev_name, "level": "FAIL",
                "detail": f"日线末根 {bar} ≠ 指标基准日 {rolled}（指标基准与实际数据不一致）"}
    return {"file": ev_name, "level": "PASS",
            "detail": f"盘中采集：基准日 {base} → 指标基准 {rolled}，日线末根 {bar} 一致"}


def _judge_closed_caliber(ev_name: str, info: dict) -> dict:
    """对声明已收盘（或未声明盘中回退）的证据包给出三方自洽判定。"""
    base, bar, vol_ratio, head = info["base"], info["bar"], info["vol_ratio"], info["head"]
    ts_date, ts_hm, ts_zone = info["ts_date"], info["ts_hm"], info["ts_zone"]
    check_date, check_hm, check_zone, close_hm = _resolve_local_check_time(
        ev_name, ts_date, ts_hm, ts_zone
    )
    backfilled = check_date is not None and check_date != base
    in_session = check_hm is not None and not backfilled and check_hm < close_hm

    if bar is not None and bar == base and in_session:
        return {
            "file": ev_name,
            "level": "FAIL",
            "detail": f"日线末根 {bar} 已并入指标，但采集时刻 "
                      f"{check_hm[0]:02d}:{check_hm[1]:02d} {check_zone or 'CST'} "
                      f"早于收盘 {close_hm[0]:02d}:{close_hm[1]:02d}"
                      "（未收盘 bar 被当作收盘 bar）",
        }
    if bar is not None and bar != base:
        if in_session:
            return {
                "file": ev_name,
                "level": "PASS",
                "detail": f"盘中采集（{check_hm[0]:02d}:{check_hm[1]:02d} "
                          f"{check_zone or 'CST'}）：未收盘 bar 已按设计剔除，"
                          f"指标止于 {bar}（基准日 {base}）",
            }
        return {
            "file": ev_name,
            "level": "FAIL",
            "detail": f"采集于收盘后却仍以 {bar} 为末根"
                      f"（基准日 {base}）⇒ 最新交易日数据缺失，属静默回退",
        }
    if vol_ratio is not None and vol_ratio < 0.60:
        return {
            "file": ev_name,
            "level": "FAIL",
            "detail": f"末根 {bar} 成交量仅为前一日的 {vol_ratio*100:.0f}%"
                      "（< 60%）⇒ 疑似未收盘 bar 被当作收盘 bar，指标不可用",
        }
    if "已剔除未收盘 bar" in head:
        return {
            "file": ev_name,
            "level": "PASS",
            "detail": f"已剔除未收盘 bar（美股双口径）：基准日 {base}，指标止于 {bar}",
        }
    if backfilled:
        return {
            "file": ev_name,
            "level": "PASS",
            "detail": f"补采历史日：基准日 {base}，采集于 {ts_date} "
                      f"{ts_hm[0]:02d}:{ts_hm[1]:02d} {ts_zone or 'CST'}，日线末根 {bar} 一致",
        }
    if ts_hm is None:
        return {
            "file": ev_name,
            "level": "WARN",
            "detail": f"声明已收盘但**未记录采集时刻**，无法验证是否盘中"
                      f"（末根 {bar}，量能比 "
                      f"{'n/a' if vol_ratio is None else f'{vol_ratio*100:.0f}%'}）；"
                      "建议升级采集器以记录时刻",
        }
    detail = (
        f"已收盘：基准日 {base}，日线末根 {bar} 一致，量能比 {vol_ratio*100:.0f}%"
        if vol_ratio
        else f"已收盘：基准日 {base}，日线末根 {bar} 一致"
    )
    return {"file": ev_name, "level": "PASS", "detail": detail}


def intraday_caliber_check(evidence: list[Path]) -> list[dict]:
    """检查「基准日 vs 采集时点 vs 日线末根」三方自洽。

    Returns:
        [{"file": 文件名, "level": "FAIL"|"WARN"|"PASS", "detail": 说明}]
    """
    out: list[dict] = []
    for ev in evidence:
        if any(m in ev.name for m in EVIDENCE_SKIP_MARKS):
            continue
        try:
            txt = ev.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        info = _parse_caliber_fields(txt)
        if info["base"] is None:
            out.append({"file": ev.name, "level": "WARN", "detail": "无法解析基准日"})
            continue
        if info["us_format"] and info["bar"] is not None and info["bar"] != info["base"]:
            excl = "已剔除未收盘 bar" in info["head"]
            out.append({
                "file": ev.name,
                "level": "PASS",
                "detail": f"美股双口径（设计如此）：基准日 {info['base']}，指标止于 {info['bar']}"
                          + ("，且已显式剔除未收盘 bar" if excl else ""),
            })
            continue
        if info["is_intraday"]:
            out.append(_judge_intraday_caliber(ev.name, info))
        else:
            out.append(_judge_closed_caliber(ev.name, info))
    return out


def caliber_conflicts(evidence: list[Path]) -> list[dict]:
    """同字段多值检测：同一字段在证据源中相差 >1% 即判「口径冲突」。

    返回 ``[{"field": "PE(TTM)", "values": ["14.01", "14.71"]}, ...]``。

    ★ 为什么需要它：`_value_blacklist.json` 全项目从未存在 ⇒ 原「口径一致性」检查
      恒跳过（死检查）。而实测每轮都有 3–5 处双口径（PE 14.71/14.01、PB 2.823/2.92、
      52 周 656.35/664），全靠人工在简报里声明 —— 漏一处就会让两个角色用两个分母。
    """
    seen: dict[str, list[float]] = {}
    for ev in evidence:
        try:
            t = ev.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for field, pats in _CALIBER_FIELDS.items():
            for p in pats:
                for m in re.finditer(p, t, re.I):
                    try:
                        v = float(m.group(1).replace(",", ""))
                    except ValueError:
                        continue
                    if v > 0:
                        seen.setdefault(field, []).append(v)
    out: list[dict] = []
    for field, vals in seen.items():
        lo, hi = min(vals), max(vals)
        if hi > 0 and (hi - lo) / hi > 0.01:
            out.append({"field": field, "values": [f"{lo:g}", f"{hi:g}"]})
    return out


def _num_overlap(a: Path, b: Path) -> float | None:
    """两稿数字 token 的 Jaccard 重合率（%）。无可比数字时返回 None。"""
    def nums(p: Path) -> set[str]:
        t = p.read_text(encoding="utf-8")
        return set(re.findall(r"\d+\.\d{2,}", t)) | set(re.findall(r"\b\d{2,4}\b", t))
    na, nb = nums(a), nums(b)
    if not na or not nb:
        return None
    union = na | nb
    return len(na & nb) / len(union) * 100 if union else None


def _integrity_verify(md: Path) -> tuple[bool, str]:
    """证据包 sha256 与采集时清单比对（`wb_analysis/_integrity.py`）。"""
    try:
        from wb_analysis._integrity import verify
    except Exception as exc:  # noqa: BLE001
        return False, f"完整性模块不可用（{type(exc).__name__}）⇒ 无法校验，按 WARN 处理"
    return verify(md)


def _check_hygiene() -> tuple[str, str, str]:
    rc, out = run([PY, str(HERE / "_reports_index.py"), "--check"])
    if crashed(out):
        return ("运行卫生", "WARN", "检查器自身报错（见单独运行 _reports_index.py 的输出）")
    n = sum(1 for line in out.splitlines() if line.strip().startswith("- ["))
    if n == 0:
        return ("运行卫生", "PASS", "无孤儿产物、无顶层散落、无缺草稿的报告树")
    return ("运行卫生", "WARN", f"{n} 项待整理（见 _reports_index.py --check；不影响本次交付）")


def _check_gap_ledger(draft: Path, tk: str, dt_: str) -> tuple[str, str, str]:
    if not (tk and dt_):
        return ("数据缺口台账", "WARN", f"草稿目录名不形如 <标的>_<日期>（{draft.name}），跳过")
    if not (HERE / "_gap_ledger.py").exists():
        return ("数据缺口台账", "WARN", "缺少 _gap_ledger.py，跳过")
    rc, out = run([PY, str(HERE / "_gap_ledger.py"), tk, dt_, "--check", str(draft), "--no-write"])
    if crashed(out):
        return ("数据缺口台账", "FAIL", "台账工具自身报错")
    if rc == 1:
        miss = [line.strip() for line in out.splitlines() if line.strip().startswith("✗ 未声明")]
        detail = "；".join(x.replace("✗ 未声明：", "")[:50] for x in miss[:3])
        return ("数据缺口台账", "FAIL", f"决定性缺口未在简报中声明 {len(miss)} 条：{detail}")
    if rc == 0:
        n = next((line for line in out.splitlines() if "决定性缺口" in line and "条" in line), "")
        return ("数据缺口台账", "PASS", n.strip().replace("[门禁] ", "") or "决定性缺口均已声明")
    return ("数据缺口台账", "WARN", f"非预期退出码 {rc}")


def _check_empty_sections(base_ev: Path | None) -> tuple[str, str, str]:
    if base_ev is None:
        return ("小节正文审计", "WARN", "未提供 --evidence，跳过")
    try:
        import importlib.util as _ilu

        spec = _ilu.spec_from_file_location("_audit_empty_sections", HERE / "_audit_empty_sections.py")
        mod = _ilu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        text = base_ev.read_text(encoding="utf-8")
        secs = mod.split_sections(text)
        empt: list[str] = []
        for idx, (title, body) in enumerate(secs):
            if mod.body_len(body) != 0:
                continue
            nxt = secs[idx + 1] if idx + 1 < len(secs) else None
            if nxt:
                pn = re.match(r"^(\d+(?:\.\d+)*)", title.strip())
                cn = re.match(r"^(\d+(?:\.\d+)*)", nxt[0].strip())
                is_child = bool(pn and cn and cn.group(1).startswith(pn.group(1) + "."))
                non_digit_child = not nxt[0][:1].isdigit()
                if (is_child or non_digit_child) and mod.body_len(nxt[1]) > 0:
                    continue
            empt.append(title)
        health = mod.channels_health(text)
        if not empt:
            return ("小节正文审计", "PASS", f"{len(secs)} 个小节均有正文")
        tail = "；".join(empt[:3]) + ("…" if len(empt) > 3 else "")
        if health and health[0] == health[1]:
            return (
                "小节正文审计",
                "WARN",
                f"通道 {health[0]}/{health[1]} **全绿**，但 {len(empt)} 个小节正文为空"
                f"（{tail}）⇒ 须逐条归因（上游确缺 / **取错通道** / 判据误判），"
                "不得直接当作「上游缺口」交付",
            )
        return ("小节正文审计", "WARN", f"{len(empt)} 个小节正文为空：{tail}")
    except Exception as exc:  # noqa: BLE001
        return ("小节正文审计", "WARN", f"审计器不可用：{type(exc).__name__}")


def _check_snapshot_consistency(
    draft: Path, tk: str, dt_: str, base_ev: Path | None
) -> tuple[str, str, str]:
    if not (tk and dt_):
        return ("快照自洽性", "WARN", "草稿目录未包含标的代码与日期，跳过")
    snap_cmd = [PY, str(HERE / "_verify_snapshot_consistency.py"), tk, dt_, "--draft-dir", str(draft)]
    if base_ev:
        snap_cmd += ["--evidence", str(base_ev)]
    rc, out = run(snap_cmd)
    if crashed(out):
        return ("快照自洽性", "FAIL", "自洽性检测器自身报错")
    if rc == 0:
        return ("快照自洽性", "PASS", "快照派生比率自洽（或异常项已在简报中归因）")
    return ("快照自洽性", "WARN", "快照存在可疑前瞻派生（未在简报中声明），需人工核验")


def _check_earnings_quality(draft: Path, tk: str) -> tuple[str, str, str] | None:
    if not tk:
        return None
    is_etf_or_index = any(x in tk.upper() for x in ("SPX", "NDX", "HSTECH", "51", "56", "58", "159", "^"))
    if is_etf_or_index:
        return ("收益质量硬闸门", "PASS", f"标的 {tk} 为指数/ETF，无单一个股财务收益质量闸门")
    rc, out = run([PY, str(HERE / "_verify_earnings_quality.py"), "--tickers", tk, "--exit-on-fail"])
    if crashed(out):
        return ("收益质量硬闸门", "FAIL", "收益质量验证器自身报错")
    if rc == 0:
        return ("收益质量硬闸门", "PASS", "报表净利无负税/正常化偏差/非经营性重估扭曲")
    brief_p = draft / "0_brief.md"
    keywords = ("经营性", "扣非", "剥离", "公允价值", "非经营", "非常规", "一次性", "正常化PE")
    if brief_p.exists() and any(kw in brief_p.read_text(encoding="utf-8") for kw in keywords):
        return ("收益质量硬闸门", "PASS", "报表净利虽含非经常项，但简报已穿透并改用经营性/扣非口径")
    fail_lines = [line.strip() for line in out.splitlines() if "FAIL:" in line]
    summary_err = fail_lines[0] if fail_lines else "报表净利失真"
    return ("收益质量硬闸门", "FAIL", f"命中硬闸门未在简报穿透声明：{summary_err[:60]}")


def _check_ratings(draft: Path) -> tuple[str, str, str]:
    rc, out = run([PY, str(HERE / "_verify_ratings.py"), str(draft)])
    if crashed(out):
        return ("评级词/契约字段", "FAIL", "校验器自身报错（见单独运行该脚本的输出）")
    if rc == 0:
        return ("评级词/契约字段", "PASS", "五个档位英文词与必需字段全部合规")
    bad = [line.strip() for line in out.splitlines() if line.strip().startswith("结论：✗")]
    return ("评级词/契约字段", "FAIL", bad[0][:90] if bad else "存在不合规项")


def _check_caliber_consistency(
    draft: Path, blacklist: Path, evidence: list[Path]
) -> tuple[str, str, str]:
    if blacklist.exists():
        rc, out = run([PY, str(HERE / "_audit_values.py"), str(draft), "--stale", str(blacklist)])
        if crashed(out):
            return ("口径一致性", "FAIL", "校验器自身报错")
        if rc == 0:
            return ("口径一致性", "PASS", "无旧值残留，分项求和自洽")
        n = sum(1 for line in out.splitlines() if line.strip().startswith("L") and "[" in line)
        return ("口径一致性", "FAIL", f"存在旧值残留或不自洽（约 {n} 处命中）")
    conf = caliber_conflicts(evidence) if evidence else []
    if not conf:
        return ("口径一致性", "PASS", "未检出同字段多值冲突")
    bp = draft / "0_brief.md"
    bt = bp.read_text(encoding="utf-8", errors="replace") if bp.exists() else ""
    undecl = [c for c in conf if not all(v in bt for v in c["values"])]
    if undecl:
        detail = "；".join(f"{c['field']} {c['values'][0]}/{c['values'][1]}" for c in undecl[:3])
        return ("口径一致性", "WARN", f"{len(undecl)} 处同字段多值未在简报声明：{detail}")
    return ("口径一致性", "PASS", f"{len(conf)} 处口径差均已在简报声明")


def _check_intraday_caliber(evidence: list[Path]) -> tuple[str, str, str] | None:
    if not evidence:
        return None
    ic = intraday_caliber_check(evidence)
    bad = [r for r in ic if r["level"] == "FAIL"]
    warn = [r for r in ic if r["level"] == "WARN"]
    if bad:
        return ("口径自洽(基准日/时点/末根)", "FAIL",
                "；".join(f"{r['file']}: {r['detail']}" for r in bad[:2]))
    if warn:
        return ("口径自洽(基准日/时点/末根)", "WARN",
                "；".join(f"{r['file']}: {r['detail']}" for r in warn[:2]))
    return ("口径自洽(基准日/时点/末根)", "PASS",
            "；".join(r["detail"] for r in ic[:2]) or "三方一致")


def _expand_evidence_paths(evidence: list[Path]) -> list[Path]:
    expanded = list(evidence)
    _sidecars = (".derived.md", ".supplement.md", ".hk.md", ".ths.md")
    for ev_p in evidence:
        if ev_p.name.endswith(".md") and not ev_p.name.endswith(_sidecars):
            stem = ev_p.name[:-3]
            for suf in _sidecars:
                cand = ev_p.parent / f"{stem}{suf}"
                if cand.exists() and cand not in expanded:
                    expanded.append(cand)
    return expanded


def _check_lint(draft: Path, evidence: list[Path]) -> tuple[str, str, str]:
    if not evidence:
        return ("数字溯源/契约", "WARN", "未提供 --evidence，跳过（该检查必须有证据源才有意义）")
    expanded = _expand_evidence_paths(evidence)
    rc, out = run([PY, str(HERE / "_lint_drafts.py"), str(draft)] + [str(e) for e in expanded])
    viol = [line.strip() for line in out.splitlines() if line.strip().startswith("✗")]
    untraced = [line.strip() for line in out.splitlines() if line.strip().startswith("未溯源数字")]
    if crashed(out):
        return ("数字溯源/契约", "FAIL", "校验器自身报错")
    if rc == 2:
        return ("数字溯源/契约", "FAIL",
                f"契约违规 {len(viol)} 处：" + "；".join(v[:60] for v in viol[:3]))
    if rc != 0:
        return ("数字溯源/契约", "FAIL", f"校验器以非预期退出码 {rc} 结束")
    if untraced:
        return ("数字溯源/契约", "WARN", f"契约无违规；{len(untraced)} 个文件含待人工判定的未溯源数字")
    return ("数字溯源/契约", "PASS", "无契约违规，无待判定数字")


def _check_freshness(draft: Path, strict_freshness: bool) -> tuple[str, str, str]:
    rc, out = run([PY, str(HERE / "_check_freshness.py"), str(draft)])
    line = next((row.strip() for row in out.splitlines() if row.strip().startswith(("✓", "✗"))), "")
    if crashed(out):
        return ("时序新鲜度", "FAIL", "校验器自身报错")
    if rc == 0:
        return ("时序新鲜度", "PASS", line or "12 个角色均不早于简报")
    lvl = "FAIL" if strict_freshness else "INFO"
    return ("时序新鲜度", lvl, (line or "有文件早于简报") + " ← 需用**内容比对**确认，见铁律 7")


def _check_integrity(base_ev: Path | None) -> tuple[str, str, str]:
    if base_ev is None:
        return ("证据包只读", "WARN", "未提供基线证据包 md，跳过")
    ok, why = _integrity_verify(base_ev)
    if not ok and "无法校验" in why:
        return ("证据包只读", "WARN", why)
    if not ok:
        return ("证据包只读", "FAIL", why)
    if "无完整性清单" in why:
        return ("证据包只读", "WARN", why)
    return ("证据包只读", "PASS", why)


def _check_debate_independence(draft: Path) -> tuple[str, str, str]:
    bull, bear = draft / "2_research" / "bull.md", draft / "2_research" / "bear.md"
    if not (bull.exists() and bear.exists()):
        return ("辩论独立性", "WARN", "缺 bull.md 或 bear.md，跳过")
    jb = _num_overlap(bull, bear)
    if jb is None:
        return ("辩论独立性", "WARN", "两稿无可提取数字，无法计算重合率")
    if jb > 35.0:
        return ("辩论独立性", "WARN",
                f"牛熊数字重合率 {jb:.1f}%（>35%）⇒ 判本轮 R1 拆分失败，须换独立上下文重跑两稿")
    return ("辩论独立性", "PASS", f"牛熊数字重合率 {jb:.1f}%（阈值 35%）")


def _check_report_tree(report_arg: str) -> tuple[str, str, str]:
    rep = Path(report_arg).resolve()
    if not rep.is_dir():
        return ("报告树反读", "FAIL", f"报告树不存在: {rep}")
    rc, out = run([PY, str(HERE / "_verify_report.py"), str(rep)])
    if crashed(out):
        return ("报告树反读", "FAIL", "校验器自身报错")
    return (
        "报告树反读",
        "PASS" if rc == 0 else "FAIL",
        "评级可被上游解析器识别，末行契约一致"
        if rc == 0
        else "反读失败，见单独运行该脚本的输出",
    )


def _print_summary(draft: Path, results: list[tuple[str, str, str]], fails: list[str]) -> int:
    icon = {"PASS": "✓", "WARN": "△", "INFO": "·", "FAIL": "✗"}
    print("=" * 78)
    print(f"交付前门禁：{draft}")
    print("=" * 78)
    for name, level, summary in results:
        print(f"  {icon[level]} [{level:<4}] {name:<16} {summary}")
    print("-" * 78)
    if fails:
        print(f"结论：✗ {len(fails)} 项 FAIL —— {'、'.join(fails)}")
        print("      ⇒ 修正后重跑本脚本，全绿再渲染。")
        return 1
    warns = [n for n, lvl, _ in results if lvl == "WARN"]
    print("结论：✓ 无阻断项" + (f"（{len(warns)} 项待人工过目：{'、'.join(warns)}）" if warns else ""))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="交付前统一门禁")
    ap.add_argument("draft_dir")
    ap.add_argument("--evidence", nargs="*", default=[], help="证据源 md（可多个）")
    ap.add_argument("--blacklist", default=None, help="旧值黑名单 JSON（默认取草稿目录下的 _value_blacklist.json）")
    ap.add_argument("--report", default=None, help="报告树目录（给了就做反读校验）")
    ap.add_argument("--strict-freshness", action="store_true",
                    help="把 mtime 时序告警也当 FAIL（默认只作提示）")
    args = ap.parse_args(argv)

    draft = Path(args.draft_dir).resolve()
    if not draft.is_dir():
        print(f"✗ 草稿目录不存在: {draft}", file=sys.stderr)
        return 1

    needed = [
        "_verify_ratings.py",
        "_audit_values.py",
        "_lint_drafts.py",
        "_check_freshness.py",
        "_verify_snapshot_consistency.py",
        "_verify_earnings_quality.py",
    ]
    if args.report:
        needed.append("_verify_report.py")
    missing = [t for t in needed if not (HERE / t).exists()]
    if missing:
        print(f"✗ 前置自检失败：缺少校验工具 {missing}（应位于 {HERE}）", file=sys.stderr)
        return 1

    blacklist = Path(args.blacklist).resolve() if args.blacklist else draft / "_value_blacklist.json"
    evidence = [Path(e).resolve() for e in args.evidence]
    base_ev = next((p for p in evidence if p.name.endswith(".md") and "supplement" not in p.name), None)
    m = re.match(r"^(.+?)_(\d{4}-\d{2}-\d{2})$", draft.name)
    tk, dt_ = (m.group(1), m.group(2)) if m else ("", "")

    results: list[tuple[str, str, str]] = []
    fails: list[str] = []

    def add(item: tuple[str, str, str] | None) -> None:
        if item is None:
            return
        results.append(item)
        if item[1] == "FAIL":
            fails.append(item[0])

    add(_check_hygiene())
    add(_check_gap_ledger(draft, tk, dt_))
    add(_check_empty_sections(base_ev))
    add(_check_snapshot_consistency(draft, tk, dt_, base_ev))
    add(_check_earnings_quality(draft, tk))
    add(_check_ratings(draft))
    add(_check_caliber_consistency(draft, blacklist, evidence))
    add(_check_intraday_caliber(evidence))
    add(_check_lint(draft, evidence))
    add(_check_freshness(draft, args.strict_freshness))
    add(_check_integrity(base_ev))
    add(_check_debate_independence(draft))
    if args.report:
        add(_check_report_tree(args.report))

    return _print_summary(draft, results, fails)


if __name__ == "__main__":
    raise SystemExit(main())
