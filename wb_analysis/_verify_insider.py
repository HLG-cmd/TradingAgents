# lifecycle: reusable
# created: 2026-10-28
# usage: python wb_analysis/_verify_insider.py SKHY 2026-10-28
"""外国私人发行人（FPI / ADR）内部人交易空节法理核验。

解决痛点：
当标的为外国私人发行人（Foreign Private Issuer，如 SKHY、TSM、BABA 等）时，
依据美国 1934 年证券交易法 Rule 3a12-3，该类公司依法豁免向美国 SEC 提交 Form 3/4/5 内部人申报。
韩国本土公司的内部人交易均直接向韩国金融监督院（DART）申报。
因此，数据供应商（yfinance §8）返回空表属管辖权制度性使然，并非数据管道爬取断裂。

本脚本核验该制度性豁免，生成 `{ticker}_{date}.insider.json`，
将台账中的 `insider_transactions` 空节由「决定性数据缺失」降级为已闭环的「法理说明」。
"""

from __future__ import annotations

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

# 已知外国私人发行人管辖映射
FPI_REGISTRY = {
    "SKHY": {
        "company": "SK hynix Inc.",
        "jurisdiction": "South Korea (KRX: 000660)",
        "regulatory_system": "DART (Korea Financial Supervisory Service)",
        "us_sec_status": "Foreign Private Issuer (Exempt under SEC Rule 3a12-3)",
        "note": "高管与控股股东的交易向韩国 DART 申报，不受美股 Form 4 管辖",
    },
    "TSM": {
        "company": "Taiwan Semiconductor Manufacturing Co.",
        "jurisdiction": "Taiwan (TWSE: 2330)",
        "regulatory_system": "MOPS (Taiwan Market Observation Post System)",
        "us_sec_status": "Foreign Private Issuer (Exempt under SEC Rule 3a12-3)",
        "note": "内部人向台湾 MOPS 申报，美股无 Form 4 记录",
    },
    "ASML": {
        "company": "ASML Holding N.V.",
        "jurisdiction": "Netherlands (Euronext: ASML)",
        "regulatory_system": "AFM ( Dutch Authority for the Financial Markets)",
        "us_sec_status": "Foreign Private Issuer (Exempt under SEC Rule 3a12-3)",
        "note": "内部人交易向荷兰 AFM 申报，豁免美国 SEC Section 16 Form 4",
    },
    "BABA": {
        "company": "Alibaba Group Holding Limited",
        "jurisdiction": "Cayman Islands / Hong Kong (HKEX: 9988)",
        "regulatory_system": "HKEX SDI (Disclosure of Interests)",
        "us_sec_status": "Foreign Private Issuer (Exempt under SEC Rule 3a12-3)",
        "note": "内部人权益变动向港交所披露易申报，豁免 SEC Form 4",
    },
}

# 常见美股 ETF / 指数信托清单（依据 1940 年投资公司法设立，依法不设企业内部人与 Form 4 申报）
ETF_REGISTRY = {
    "QQQ": {
        "company": "Invesco QQQ Trust, Series 1",
        "jurisdiction": "United States (Investment Company Act of 1940)",
        "regulatory_system": "SEC EDGAR (Form N-PORT / N-CSR / 13F)",
        "us_sec_status": "Exempt (Unit Investment Trust - No Section 16 Form 4)",
        "note": "交易所交易基金（ETF），依法不设公司高管与董事会股权激励，豁免 SEC Form 4",
    },
    "SPY": {
        "company": "SPDR S&P 500 ETF Trust",
        "jurisdiction": "United States (Investment Company Act of 1940)",
        "regulatory_system": "SEC EDGAR (Form N-PORT / N-CSR / 13F)",
        "us_sec_status": "Exempt (Unit Investment Trust - No Section 16 Form 4)",
        "note": "标普 500 ETF 信托，无企业高管股权激励，豁免 SEC Form 4",
    },
    "IWM": {
        "company": "iShares Russell 2000 ETF",
        "jurisdiction": "United States (Investment Company Act of 1940)",
        "regulatory_system": "SEC EDGAR (Form N-PORT / N-CSR / 13F)",
        "us_sec_status": "Exempt (Open-End Management Investment Company - No Section 16 Form 4)",
        "note": "罗素 2000 ETF，无企业内部人变动申报，豁免 SEC Form 4",
    },
    "DIA": {
        "company": "SPDR Dow Jones Industrial Average ETF Trust",
        "jurisdiction": "United States (Investment Company Act of 1940)",
        "regulatory_system": "SEC EDGAR (Form N-PORT / N-CSR / 13F)",
        "us_sec_status": "Exempt (Unit Investment Trust - No Section 16 Form 4)",
        "note": "道琼斯工业指数 ETF，豁免 SEC Form 4",
    },
}

_NON_US_SUFFIXES = (".HK", ".SS", ".SZ", ".KS", ".KQ", ".T", ".TW", ".L", ".DE", ".PA")
_US_COUNTRIES = {"UNITED STATES", "USA", "US", "U.S.", "U.S.A."}


def _detect_fpi_info(ticker: str, ev_path: Path) -> dict | None:
    """判定标的是否确实属于豁免 SEC Form 4 的外国私人发行人（FPI）、非美市场标的或 ETF 基金。"""
    sym = ticker.upper()
    if sym in FPI_REGISTRY:
        return FPI_REGISTRY[sym]
    if sym in ETF_REGISTRY:
        return ETF_REGISTRY[sym]
    if sym.endswith(_NON_US_SUFFIXES):
        return {
            "company": f"{sym} Issuer",
            "jurisdiction": f"Non-US Market ({sym.rsplit('.', 1)[-1]})",
            "regulatory_system": "Local Exchange Disclosure System",
            "us_sec_status": "Non-US Listed Security (Outside SEC Section 16)",
            "note": "非美股上市标的，不适用美国 SEC Form 4 内部人申报",
        }
    if not ev_path.exists():
        return None
    text = ev_path.read_text(encoding="utf-8", errors="replace")
    m_country = re.search(r"Country:\s*([^\n]+)", text)
    country = m_country.group(1).strip() if m_country else ""
    m_fin_cur = re.search(r"Financial Currency:\s*([A-Z]+)", text)
    fin_cur = m_fin_cur.group(1).strip().upper() if m_fin_cur else ""

    if country and country.upper() not in _US_COUNTRIES:
        return {
            "company": f"{sym} Issuer",
            "jurisdiction": country,
            "regulatory_system": f"{country} Local Securities Authority",
            "us_sec_status": "Foreign Private Issuer (Exempt under SEC Rule 3a12-3)",
            "note": f"注册/总部位于 {country}，豁免 SEC Section 16 Form 4 申报",
        }
    if not country and fin_cur and fin_cur != "USD":
        return {
            "company": f"{sym} Issuer",
            "jurisdiction": f"Non-US Jurisdiction (Financial Currency: {fin_cur})",
            "regulatory_system": "Local Securities Authority",
            "us_sec_status": "Foreign Private Issuer (Exempt under SEC Rule 3a12-3)",
            "note": f"财报本位币为 {fin_cur}，属外国发行人豁免范围",
        }
    return None


def verify_insider(ticker: str, date: str, ev_path: Path | None = None) -> dict:
    ev = ev_path if ev_path is not None else (EVID / f"{ticker}_{date}.md")
    fpi_info = _detect_fpi_info(ticker, ev)

    if fpi_info is None:
        res = {
            "ticker": ticker.upper(),
            "as_of": date,
            "status": "not_exempt",
            "is_foreign_private_issuer": False,
            "exemption_basis": "none",
            "governing_jurisdiction": "United States (SEC Section 16)",
            "local_regulatory_platform": "SEC EDGAR (Form 3/4/5)",
            "sec_exemption_rule": "Not Exempt (US Domestic Issuer or Unverified)",
            "finding": (
                f"{ticker.upper()} 未检出外国私人发行人（FPI）身份或非美注册地证据；"
                "美国本土发行人依法受 SEC Section 16 (Form 4) 管辖，§8 内部人交易为空属于上游数据缺失，不得按法理豁免消解。"
            ),
            "guideline": "必须保留 insider_transactions 决定性缺口并在简报中声明「该项数据缺失」。",
        }
    elif ticker.upper() in ETF_REGISTRY:
        # ★ 2026-11-29：ETF 与 FPI 是**两套不同法理**。ETF 是美国本土依《1940 年投资公司法》
        #   设立的投资公司/单位投资信托，不设「高管与董事持股」主体 ⇒ 无 Section 16 内部人、
        #   无 Form 4 可申报；它与 Rule 3a12-3 的外国私人发行人豁免**无关**。
        #   原实现让 ETF 走 FPI 分支，会写出「注册于美国，依 Rule 3a12-3 豁免」的自相矛盾结论，
        #   并把 `is_foreign_private_issuer` 置 True（QQQ/SPY 实为美国本土标的）。
        res = {
            "ticker": ticker.upper(),
            "as_of": date,
            "status": "verified_exempt",
            "is_foreign_private_issuer": False,
            "exemption_basis": "investment_company",
            "governing_jurisdiction": fpi_info["jurisdiction"],
            "local_regulatory_platform": fpi_info["regulatory_system"],
            "sec_exemption_rule": fpi_info["us_sec_status"],
            "finding": (
                f"{ticker.upper()}（{fpi_info['company']}）是在美国依《1940 年投资公司法》设立的投资公司/"
                "单位投资信托，不属于「发行人高管与董事持股」的适用主体，依法不产生 Section 16 内部人，"
                "因而不存在 Form 4 可申报。"
                "这与外国私人发行人（FPI）享有的注册豁免是两套不同法理，不可混写。"
                "证据包 §8 返回空表属基金结构的常态，并非数据采集丢失或管道异常。"
            ),
            "guideline": "严禁将 §8 空表引申为「管理层无减持」；ETF 无内部人，亦不可计算内部人交易比率。",
        }
    else:
        res = {
            "ticker": ticker.upper(),
            "as_of": date,
            "status": "verified_exempt",
            "is_foreign_private_issuer": True,
            "exemption_basis": "foreign_private_issuer",
            "governing_jurisdiction": fpi_info["jurisdiction"],
            "local_regulatory_platform": fpi_info["regulatory_system"],
            "sec_exemption_rule": fpi_info["us_sec_status"],
            "finding": (
                f"{ticker} 注册于 {fpi_info['jurisdiction']}，根据美国《1934年证券交易法》第 16 条及 Rule 3a12-3 豁免规则，"
                "外国私人发行人无需向美国 SEC 提交 Form 4 内部人变动申报。"
                f"内部人增减持均受 {fpi_info['regulatory_system']} 实时监管。"
                "因此证据包 §8 返回空表属于两地跨国证券法的结构性常态，并非数据采集丢失或管道异常。"
            ),
            "guideline": "严禁将 §8 空表引申为「管理层无减持」或「零内部人变动」，亦不可算做内部人交易比率；应严格定性为管辖权豁免数据项。",
        }

    out_json = ev.parent / f"{ticker}_{date}.insider.json"
    out_json.write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"[insider-verify] 写入法理核验副档 -> {out_json}（status={res['status']}）")
    return res


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("ticker")
    ap.add_argument("date")
    args = ap.parse_args()
    res = verify_insider(args.ticker, args.date)
    print("=" * 80)
    print(f"内部人法理豁免核验 · {args.ticker} · 基准日 {args.date}")
    print("=" * 80)
    for k, v in res.items():
        print(f"  {k}: {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
