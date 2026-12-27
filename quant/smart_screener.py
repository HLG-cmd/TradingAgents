# lifecycle: reusable
# created: 2026-09-23
# usage: ./.venv/Scripts/python.exe quant/smart_screener.py
"""Smart Screener v2.0（Legacy）—— 多因子 GARP 初筛 + 上游 TradingAgentsGraph 付费 LLM 终审。

说明：本项目主线已转为「零付费 LLM API + 12 角色协同推理」；选股排雷请优先使用
`quant/value_radar.py`（A股+美股双轨四层排雷漏斗），或使用本脚本 `--skip-agent`
仅做传统多因子初筛对照。
"""
from __future__ import annotations

import argparse
import datetime
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

PROJECT_ROOT = Path(__file__).parent.parent  # quant/ 的上一级才是项目根
# ── 包内引导（2026-09-23 收进 quant/ 时加入）──────────────────────────────
# 直接运行本文件时（python quant/smart_screener.py）sys.path[0] 是 quant/，
# **项目根不在路径里** ⇒ `from quant.xxx import ...` 会报 No module named 'quant'。
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

load_dotenv(PROJECT_ROOT / ".env")

import questionary
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from quant.screener_engine import (
    FACTOR_WEIGHTS,
    export_radar_csv,
    run_quant_screening,
)
from quant.stock_pools import (
    SP_500_CORE,
    get_latest_nasdaq_100,
    get_latest_sp500,
)
from tradingagents.default_config import DEFAULT_CONFIG
from tradingagents.graph.trading_graph import TradingAgentsGraph
from wb_analysis import _clock

# rich 在非 TTY（管道/批处理/重定向）下会退化到 80 列，13 列的多因子表会被
# 全部截断成「…」，输出不可读。这里显式放宽宽度，保证脚本化运行时也完整。
console = Console(width=max(200, os.environ.get("COLUMNS") and int(os.environ["COLUMNS"]) or 200))


def _resolve_pool_selection(args) -> tuple[list[str], str, str]:
    choice = args.pool
    if not choice and not args.tickers:
        choice = questionary.select(
            "请选择选股目标池:",
            choices=[
                questionary.Choice("1. 纳斯达克 100 成分股 (科技/成长龙头, 支持动态同步)", "nasdaq"),
                questionary.Choice("2. 标普 500 全量成分股 (约 503 只, 支持动态同步)", "sp500"),
                questionary.Choice("3. 标普 500 核心成分股 (99 只精选大盘核心)", "sp500_core"),
                questionary.Choice("4. 自定义股票池 (手动输入多只代码)", "custom"),
            ],
        ).ask()

    if args.tickers:
        tickers = [t.strip().upper() for t in args.tickers.split(",") if t.strip()]
        return tickers, "自定义股票池", "custom"
    if choice == "nasdaq":
        return get_latest_nasdaq_100(), "纳斯达克100", "nasdaq"
    if choice == "sp500":
        return get_latest_sp500(), "标普500全量", "sp500"
    if choice == "sp500_core":
        return SP_500_CORE, "标普500核心", "sp500_core"
    raw_input = questionary.text("请输入股票代码 (逗号分隔，如 NVDA, AAPL, GOOGL, TSLA, MSFT):").ask() or ""
    tickers = [t.strip().upper() for t in raw_input.split(",") if t.strip()]
    return tickers, "自定义股票池", "custom"


def _render_radar_table(top_10, pool_name: str) -> None:
    table = Table(title=f"[Top 10] {pool_name} 四维 GARP 多因子雷达天梯榜", border_style="green")
    table.add_column("排名", justify="center", style="bold")
    table.add_column("代码", justify="center", style="bold cyan")
    table.add_column("现价", justify="right")
    table.add_column("综合分", justify="right", style="bold magenta")
    table.add_column("质量分", justify="right", style="cyan")
    table.add_column("估值分", justify="right", style="green")
    table.add_column("成长分", justify="right", style="yellow")
    table.add_column("动量分", justify="right", style="blue")
    table.add_column("市盈率PE", justify="right")
    table.add_column("ROE%", justify="right")
    table.add_column("净利率%", justify="right")
    table.add_column("营收增速%", justify="right")
    table.add_column("60日%", justify="right")

    for idx, row in top_10.iterrows():
        table.add_row(
            str(idx + 1),
            row["Ticker"],
            f"{row['Price']:.2f}",
            f"{row['综合量化分']:.1f}",
            f"{row['quality_score']:.1f}",
            f"{row['val_score']:.1f}",
            f"{row['growth_score']:.1f}",
            f"{row['trend_score']:.1f}",
            str(row["PE"]),
            str(row["ROE%"]),
            str(row["净利率%"]),
            str(row["营收增速%"]),
            f"{row['60日涨幅%']:+.1f}%",
        )
    console.print(table)


def _render_failed_records(failed_records: list[dict]) -> None:
    if not failed_records:
        return
    console.print(f"\n[yellow][!] 本次扫描共有 {len(failed_records)} 只标的因数据缺失/退市/停牌被安全剔除：[/yellow]")
    fail_table = Table(title="异常/剔除标的审计清单", border_style="yellow")
    fail_table.add_column("标的代码", justify="center", style="bold red")
    fail_table.add_column("剔除原因", justify="left")
    for rec in failed_records[:8]:
        fail_table.add_row(rec["ticker"], rec["reason"])
    if len(failed_records) > 8:
        fail_table.add_row("...", f"等其余 {len(failed_records) - 8} 只标的")
    console.print(fail_table)


def _export_screening_csv(res, pool_key: str) -> None:
    try:
        src_df = res.get("full_df") if isinstance(res, dict) else res
        if src_df is not None and not src_df.empty:
            reports_dir = PROJECT_ROOT / "reports" / "_datasets"
            reports_dir.mkdir(parents=True, exist_ok=True)
            csv_file = reports_dir / f"radar_{pool_key}_{_clock.iso_today()}.csv"
            export_radar_csv(src_df, str(csv_file))
            console.print(f"\n[green][OK] 量化明细已导出（UTF-8 BOM，Excel 可直接打开）: {csv_file.name}[/green]")
    except Exception as exc:  # noqa: BLE001
        console.print(f"\n[yellow][WARN] CSV 导出失败: {exc}[/yellow]")


def _configure_agent_session(args, candidates: list[str]) -> tuple[dict, int] | None:
    if args.skip_agent:
        console.print("[yellow]已指定 --skip-agent，完成第一阶段量化筛选，跳过多智能体终审。[/yellow]")
        return None

    do_agent = True
    if args.rounds is None and not args.provider:
        do_agent = questionary.confirm(
            f"是否立即启动 TradingAgents 多智能体团队，对这 {len(candidates)} 只优选标的进行【终审多空对抗会诊】？",
            default=True,
        ).ask()
    if not do_agent:
        console.print("[yellow]已完成第一阶段量化筛选，未启动多智能体终审。[/yellow]")
        return None

    debate_choice = args.rounds
    if debate_choice is None:
        debate_choice = questionary.select(
            "请选择多智能体对抗辩论轮数 (解决一轮流无反驳问题):",
            choices=[
                questionary.Choice("2 轮对抗辩论 (推荐：牛熊充分交锋挑刺，结论客观扎实)", 2),
                questionary.Choice("1 轮快速会诊 (省时/极速体验)", 1),
                questionary.Choice("3 轮深度博弈 (极致严谨，多空全面攻防)", 3),
            ],
            default=2,
        ).ask()

    provider = args.provider or os.getenv("TRADINGAGENTS_LLM_PROVIDER")
    if not provider:
        provider = questionary.select(
            "请选择会诊使用的模型:",
            choices=[
                questionary.Choice("Google Gemini (免费/速度极快)", "google"),
                questionary.Choice("DeepSeek (官方推理/中文犀利)", "deepseek"),
            ],
        ).ask()

    config = DEFAULT_CONFIG.copy()
    config["llm_provider"] = provider
    if provider == "google":
        config["quick_think_llm"] = "gemini-2.5-flash"
        config["deep_think_llm"] = "gemini-2.5-flash"
    elif provider == "deepseek":
        config["quick_think_llm"] = "deepseek-chat"
        config["deep_think_llm"] = "deepseek-chat"
    config["max_debate_rounds"] = int(debate_choice)
    config["max_risk_discuss_rounds"] = int(debate_choice)
    config["output_language"] = "Chinese"
    return config, int(debate_choice)


def _run_agent_consultations(candidates: list[str], config: dict, trade_date: str) -> list[dict]:
    final_results: list[dict] = []
    ta = TradingAgentsGraph(debug=False, config=config)
    for i, ticker in enumerate(candidates, start=1):
        console.print(f"\n[bold cyan][{i}/{len(candidates)}] 正在会诊标的: {ticker}...[/bold cyan]")
        try:
            state, signal = ta.propagate(ticker, trade_date)
            decision_text = str(signal)
            full_decision = state.get("final_trade_decision") or "无终审决策内容"
            summary = full_decision[:150].replace("\n", " ") + "..."
            final_results.append({
                "Ticker": ticker,
                "Signal": decision_text,
                "Summary": summary,
                "FullDecision": full_decision,
                "TraderPlan": state.get("trader_investment_plan") or "",
                "ResearchPlan": state.get("investment_plan") or "",
            })
            console.print(f"[green][OK] {ticker} 会诊完成！评级: {decision_text}[/green]")
        except Exception as exc:  # noqa: BLE001
            console.print(f"[red][FAIL] {ticker} 会诊出现异常: {exc}[/red]")
            final_results.append({
                "Ticker": ticker,
                "Signal": "ERR",
                "Summary": str(exc)[:100],
                "FullDecision": str(exc),
                "TraderPlan": "",
                "ResearchPlan": "",
            })
    return final_results


def _render_and_save_report(
    pool_name: str,
    pool_key: str,
    debate_choice: int,
    top_10,
    failed_records: list[dict],
    final_results: list[dict],
) -> Path:
    console.print("\n" + "=" * 60)
    console.print(Panel("[bold green][Top Ranking] 多智能体终审决断对比总榜[/bold green]", border_style="green"))

    final_table = Table(title="候选股终审裁决对比", border_style="cyan")
    final_table.add_column("标的代码", justify="center", style="bold cyan")
    final_table.add_column("AI 投资评级", justify="center", style="bold yellow")
    final_table.add_column("核心策略与逻辑摘要", justify="left")
    for res in final_results:
        sig = res["Signal"]
        style = "green" if "BUY" in sig.upper() else ("yellow" if "HOLD" in sig.upper() else "red")
        final_table.add_row(res["Ticker"], f"[{style}]{sig}[/{style}]", res["Summary"])
    console.print(final_table)

    now = datetime.datetime.now(datetime.timezone.utc).astimezone()
    reports_dir = PROJECT_ROOT / "reports" / "_other"
    reports_dir.mkdir(parents=True, exist_ok=True)
    report_file = reports_dir / f"screener_{pool_key}_{now.strftime('%Y%m%d_%H%M%S')}.md"

    w_str = (
        f"质量 {FACTOR_WEIGHTS['quality'] * 100:.0f}% + "
        f"估值 {FACTOR_WEIGHTS['value'] * 100:.0f}% + "
        f"成长 {FACTOR_WEIGHTS['growth'] * 100:.0f}% + "
        f"趋势 {FACTOR_WEIGHTS['trend'] * 100:.0f}%"
    )
    parts = [
        f"# {pool_name} 智能量化漏斗与终审报告 (v2.0)\n\n"
        f"- **生成时间**: {now.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"- **多因子模型**: 四维 GARP ({w_str})\n"
        f"- **辩论轮数**: {debate_choice} 轮对抗交锋\n\n"
        "## 一、四维 GARP 多因子初筛 Top 10\n\n"
    ]
    try:
        parts.append(top_10.to_markdown(index=False) + "\n\n")
    except Exception:  # noqa: BLE001
        parts.append(top_10.to_string(index=False) + "\n\n")

    if failed_records:
        parts.append(f"### [!] 异常/剔除标的清单 ({len(failed_records)} 只)\n\n")
        for rec in failed_records:
            parts.append(f"- **{rec['ticker']}**: {rec['reason']}\n")
        parts.append("\n")

    parts.append("## 二、多智能体深度会诊裁决与策略详情\n\n")
    for res in final_results:
        parts.append(f"### 【{res['Ticker']}】AI 评级: {res['Signal']}\n\n")
        parts.append("#### 1. 投资组合经理终审决策 (Portfolio Decision)\n\n")
        parts.append(f"{res.get('FullDecision', res['Summary'])}\n\n")
        if res.get("TraderPlan"):
            parts.append("#### 2. 交易员执行与建仓方案 (Trader Proposal)\n\n")
            parts.append(f"{res['TraderPlan']}\n\n")
        if res.get("ResearchPlan"):
            parts.append("#### 3. 研究经理多空裁定方案 (Research Plan)\n\n")
            parts.append(f"{res['ResearchPlan']}\n\n")

    report_file.write_text("".join(parts), encoding="utf-8", newline="\n")
    console.print(f"\n[bold green][OK] 完整选股研报已保存至:[/bold green] {report_file.resolve()}")
    return report_file


def main(argv: list[str] | None = None):
    parser = argparse.ArgumentParser(description="TradingAgents Smart Screener v2.0")
    parser.add_argument(
        "--pool",
        choices=["nasdaq", "sp500", "sp500_core", "custom"],
        help="股票池: nasdaq, sp500(全量动态), sp500_core(99只核心), 或 custom",
    )
    parser.add_argument("--tickers", help="自定义股票代码，逗号分隔 (如 NVDA,AAPL,GOOGL)")
    parser.add_argument("--top", type=int, default=3, help="深度会诊的候选股票数量 (默认 3)")
    parser.add_argument("--rounds", type=int, choices=[1, 2, 3], help="对抗辩论轮数 (默认 2)")
    parser.add_argument("--provider", choices=["google", "deepseek"], help="LLM 服务商")
    parser.add_argument("--skip-agent", action="store_true", help="仅执行量化初筛，跳过智能体会诊")
    parser.add_argument("--force-refresh", action="store_true", help="强制重新下载数据，不读取本地日内缓存")
    args = parser.parse_args(argv)

    console.print(Panel.fit(
        "[bold cyan]TradingAgents 智能选股雷达与终审系统 (v2.0 升级版)[/bold cyan]\n"
        "[green]四维 GARP 多因子初筛 (质量+估值+成长+动量) + 多智能体多轮对抗会诊[/green]",
        border_style="cyan",
    ))

    tickers, pool_name, pool_key = _resolve_pool_selection(args)
    if not tickers:
        console.print("[red]未提供有效股票代码，退出。[/red]")
        return

    console.print(f"\n[bold yellow]=== 阶段一：{pool_name} 四维 GARP 多因子量化扫描 ===[/bold yellow]")
    res = run_quant_screening(tickers, top_n=10, pool_name=pool_key, force_refresh=args.force_refresh, return_details=True)

    if isinstance(res, dict):
        top_10 = res["top_df"]
        failed_records = res.get("failed_records", [])
    else:
        top_10 = res.head(10)
        failed_records = getattr(res, "failed_records", getattr(res, "attrs", {}).get("failed_records", []))

    if top_10.empty:
        console.print("[red]未能获取到有效的量化行情数据，请检查网络或代理后重试。[/red]")
        return

    _render_radar_table(top_10, pool_name)
    _render_failed_records(failed_records)
    _export_screening_csv(res, pool_key)

    candidates = list(top_10["Ticker"].head(args.top or 3))
    console.print(f"\n[bold cyan]阶段一优胜前 {len(candidates)} 名决赛候选：[/bold cyan] [bold yellow]{', '.join(candidates)}[/bold yellow]")

    session = _configure_agent_session(args, candidates)
    if session is None:
        return
    config, debate_choice = session

    trade_date = _clock.iso_today()
    console.print(f"\n[bold magenta]=== 阶段二：启动 TradingAgents 终极会诊 (基准日期: {trade_date}，辩论轮数: {debate_choice}轮) ===[/bold magenta]")
    final_results = _run_agent_consultations(candidates, config, trade_date)
    _render_and_save_report(pool_name, pool_key, debate_choice, top_10, failed_records, final_results)


if __name__ == "__main__":
    main()
