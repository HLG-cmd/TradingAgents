# lifecycle: reusable
# created: 2026-10-10
# usage: from wb_analysis._report_html import render_html_report
"""单页自包含 HTML 报告渲染器（对齐上游 v0.6.0 双栏吸顶目录与离线规范）

特点：
1. 零外部依赖：纯内联 CSS、无外部 JS/字体 CDN、受 Content-Security-Policy 保护。
2. 原版双栏吸顶导航：桌面端左侧 sticky 侧边目录与正文并排，移动端堆叠并提供悬浮「↑ 目录」按钮；
   支持平滑滚动、scroll-margin-top 与 `:target` 锚点高亮定位。
3. 响应式与自适应：自动适配深色/浅色模式（prefers-color-scheme），支持打印（print CSS）。
"""
from __future__ import annotations

import html
import re
import sys

from wb_analysis import _clock

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

try:
    from markdown_it import MarkdownIt
    _HAS_MARKDOWN_IT = True
except ImportError:
    _HAS_MARKDOWN_IT = False


_CSS = """
:root {
  --font-sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
  --font-mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
  --bg-page: #f8fafc;
  --bg-card: #ffffff;
  --text-main: #0f172a;
  --text-muted: #64748b;
  --border-rule: #e2e8f0;
  --accent: #2563eb;
  --accent-light: #eff6ff;
  --color-buy: #059669;
  --color-hold: #d97706;
  --color-sell: #dc2626;
  --code-bg: #f1f5f9;
}

@media (prefers-color-scheme: dark) {
  :root {
    --bg-page: #0b0f19;
    --bg-card: #131b2e;
    --text-main: #f1f5f9;
    --text-muted: #94a3b8;
    --border-rule: #26334d;
    --accent: #3b82f6;
    --accent-light: #172554;
    --color-buy: #10b981;
    --color-hold: #f59e0b;
    --color-sell: #ef4444;
    --code-bg: #1e293b;
  }
}

* { box-sizing: border-box; margin: 0; padding: 0; }
html { scroll-behavior: smooth; }
@media (prefers-reduced-motion: reduce) {
  html { scroll-behavior: auto; }
}

body {
  font-family: var(--font-sans);
  background-color: var(--bg-page);
  color: var(--text-main);
  line-height: 1.65;
  font-size: 15px;
  -webkit-font-smoothing: antialiased;
}

.container {
  max-width: 1320px;
  margin: 1.75rem auto;
  padding: 0 1.5rem;
}

.report-header {
  background: var(--bg-card);
  border: 1px solid var(--border-rule);
  border-radius: 12px;
  padding: 2rem 2.25rem;
  margin-bottom: 1.75rem;
  box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.05);
}

.header-top {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 1rem;
  margin-bottom: 1.25rem;
  border-bottom: 1px solid var(--border-rule);
  padding-bottom: 1.25rem;
}

.ticker-title {
  font-size: 2.15rem;
  font-weight: 800;
  letter-spacing: -0.025em;
  display: flex;
  align-items: center;
  gap: 1rem;
}

.badge {
  display: inline-block;
  padding: 0.35rem 0.85rem;
  border-radius: 9999px;
  font-size: 0.875rem;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.05em;
}

.badge-buy { background: rgba(5, 150, 105, 0.15); color: var(--color-buy); border: 1px solid var(--color-buy); }
.badge-hold { background: rgba(217, 119, 6, 0.15); color: var(--color-hold); border: 1px solid var(--color-hold); }
.badge-sell { background: rgba(220, 38, 38, 0.15); color: var(--color-sell); border: 1px solid var(--color-sell); }
.badge-neutral { background: var(--accent-light); color: var(--accent); border: 1px solid var(--accent); }

.meta-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
  gap: 1.25rem;
  font-size: 0.9rem;
}

.meta-item dt { color: var(--text-muted); font-size: 0.8rem; font-weight: 600; text-transform: uppercase; margin-bottom: 0.2rem; }
.meta-item dd { font-weight: 600; color: var(--text-main); }

.layout-grid {
  display: grid;
  grid-template-columns: 1fr;
  gap: 1.75rem;
  align-items: start;
}

@media (min-width: 960px) {
  .layout-grid {
    grid-template-columns: 270px minmax(0, 1fr);
  }
  .toc-sidebar {
    position: sticky;
    top: 1.25rem;
    max-height: calc(100vh - 2.5rem);
    overflow-y: auto;
  }
}

.nav-index {
  background: var(--bg-card);
  border: 1px solid var(--border-rule);
  border-radius: 12px;
  padding: 1.25rem;
}

.nav-index h3 {
  font-size: 0.85rem;
  margin-bottom: 0.85rem;
  color: var(--text-muted);
  text-transform: uppercase;
  letter-spacing: 0.05em;
}

.nav-group { margin-bottom: 0.9rem; }
.nav-group:last-child { margin-bottom: 0; }
.nav-group-title {
  display: block;
  font-size: 0.78rem;
  font-weight: 700;
  color: var(--text-muted);
  margin-bottom: 0.35rem;
  text-decoration: none;
}
.nav-group-title:hover { color: var(--accent); }

.nav-pills {
  display: flex;
  flex-wrap: wrap;
  gap: 0.4rem;
  list-style: none;
}

@media (min-width: 960px) {
  .nav-pills {
    flex-direction: column;
    gap: 0.3rem;
  }
}

.nav-pills a {
  display: block;
  padding: 0.38rem 0.7rem;
  background: var(--bg-page);
  border: 1px solid var(--border-rule);
  border-radius: 6px;
  color: var(--text-main);
  text-decoration: none;
  font-size: 0.84rem;
  font-weight: 500;
  transition: all 0.15s ease;
}

.nav-pills a:hover {
  background: var(--accent);
  color: #ffffff;
  border-color: var(--accent);
}

main {
  min-width: 0;
  padding-bottom: 40vh;
}

.section-card {
  background: var(--bg-card);
  border: 1px solid var(--border-rule);
  border-radius: 12px;
  padding: 1.75rem 2.25rem;
  margin-bottom: 1.75rem;
  box-shadow: 0 2px 4px rgba(0, 0, 0, 0.02);
  scroll-margin-top: 1.25rem;
}

.section-card > h2 {
  font-size: 1.4rem;
  font-weight: 800;
  margin-bottom: 1.25rem;
  padding-bottom: 0.65rem;
  border-bottom: 2px solid var(--border-rule);
  color: var(--text-main);
}

.role-block {
  padding: 1.15rem 1.25rem;
  margin-bottom: 1.5rem;
  border: 1px solid var(--border-rule);
  border-left: 4px solid var(--border-rule);
  border-radius: 10px;
  scroll-margin-top: 1.25rem;
  transition: border-color 0.2s ease, background-color 0.2s ease;
}

.role-block:last-child { margin-bottom: 0; }

.role-block:target {
  border-color: var(--accent);
  border-left-width: 5px;
  background: color-mix(in srgb, var(--accent-light) 35%, var(--bg-card));
}

.role-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 0.75rem;
  margin-bottom: 1rem;
  padding-bottom: 0.6rem;
  border-bottom: 1px dashed var(--border-rule);
}

.role-header h3 {
  font-size: 1.25rem;
  font-weight: 700;
  color: var(--accent);
  margin: 0;
}

.role-top {
  font-size: 0.78rem;
  color: var(--text-muted);
  text-decoration: none;
  padding: 0.15rem 0.5rem;
  border: 1px solid var(--border-rule);
  border-radius: 5px;
  white-space: nowrap;
}

.role-top:hover {
  color: var(--accent);
  border-color: var(--accent);
}

.role-body h1 { font-size: 1.15rem; font-weight: 700; margin: 1.1rem 0 0.75rem; color: var(--text-main); }
.role-body h2 { font-size: 1.08rem; font-weight: 700; margin: 1.15rem 0 0.65rem; color: var(--text-main); border-bottom: 1px solid var(--border-rule); padding-bottom: 0.3rem; }
.role-body h3 { font-size: 1.0rem; font-weight: 600; margin: 1rem 0 0.5rem; color: var(--text-main); }
.role-body h4 { font-size: 0.95rem; font-weight: 600; margin: 0.85rem 0 0.45rem; }

.role-body p, .role-body ul, .role-body ol { margin-bottom: 0.95rem; }
.role-body ul, .role-body ol { padding-left: 1.5rem; }
.role-body li { margin-bottom: 0.35rem; }

.role-body blockquote {
  border-left: 4px solid var(--accent);
  background: var(--accent-light);
  padding: 0.75rem 1.15rem;
  border-radius: 0 8px 8px 0;
  margin: 1rem 0;
  color: var(--text-main);
}

.role-body pre {
  background: var(--code-bg);
  padding: 0.9rem 1.15rem;
  border-radius: 8px;
  overflow-x: auto;
  margin: 1rem 0;
  font-family: var(--font-mono);
  font-size: 0.86rem;
  border: 1px solid var(--border-rule);
}

.role-body code {
  font-family: var(--font-mono);
  background: var(--code-bg);
  padding: 0.12rem 0.35rem;
  border-radius: 4px;
  font-size: 0.9em;
}

.role-body table {
  width: 100%;
  border-collapse: collapse;
  margin: 1.25rem 0;
  font-size: 0.88rem;
  display: block;
  overflow-x: auto;
}

.role-body th, .role-body td {
  padding: 0.6rem 0.8rem;
  border: 1px solid var(--border-rule);
  text-align: left;
}

.role-body th { background: var(--code-bg); font-weight: 600; }
.role-body hr { border: 0; border-top: 1px solid var(--border-rule); margin: 1.5rem 0; }

.back-top {
  position: fixed;
  right: 1.25rem;
  bottom: 1.25rem;
  padding: 0.55rem 0.9rem;
  background: var(--bg-card);
  border: 1px solid var(--border-rule);
  border-radius: 9999px;
  color: var(--text-main);
  text-decoration: none;
  font-size: 0.84rem;
  font-weight: 600;
  box-shadow: 0 4px 12px rgba(0, 0, 0, 0.12);
}

.back-top:hover {
  background: var(--accent);
  color: #ffffff;
  border-color: var(--accent);
}

footer {
  text-align: center;
  padding: 2rem 0;
  color: var(--text-muted);
  font-size: 0.85rem;
  border-top: 1px solid var(--border-rule);
}

@media print {
  body { background: #ffffff; color: #000000; font-size: 11pt; }
  .container { max-width: 100%; padding: 0; margin: 0; }
  .layout-grid { display: block; }
  .toc-sidebar, .role-top, .back-top { display: none; }
  main { padding-bottom: 0; }
  .report-header, .section-card { box-shadow: none; border: 1px solid #ccc; padding: 1.25rem; }
  .role-block { border-color: #ddd; page-break-inside: avoid; }
}
"""


def _get_markdown_parser():
    if not _HAS_MARKDOWN_IT:
        return None
    md = MarkdownIt("commonmark", {"html": False}).enable("table")
    return md


def render_markdown(text: str) -> str:
    """将 Markdown 正文渲染为受信任的静态 HTML 片段。"""
    md = _get_markdown_parser()
    if md is not None:
        return md.render(text)
    safe = html.escape(text)
    safe = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", safe)
    safe = re.sub(r"\*(.+?)\*", r"<em>\1</em>", safe)
    safe = re.sub(r"`(.+?)`", r"<code>\1</code>", safe)
    paragraphs = [f"<p>{p.strip()}</p>" for p in safe.split("\n\n") if p.strip()]
    return "\n".join(paragraphs)


def _badge_class(rating: str) -> str:
    u = (rating or "").upper()
    if "BUY" in u or "OVERWEIGHT" in u:
        return "badge-buy"
    if "SELL" in u or "UNDERWEIGHT" in u:
        return "badge-sell"
    if "HOLD" in u:
        return "badge-hold"
    return "badge-neutral"


def _build_sections_spec(data: dict) -> list[tuple[str, list[tuple[str, str]]]]:
    analysts = data.get("analysts") or {}
    research = data.get("research") or {}
    trading = data.get("trading") or {}
    risk = data.get("risk") or {}
    return [
        ("1. 分析师研判 (Analysts)", [
            ("市场量化 (Market)", analysts.get("market", "")),
            ("情绪指标 (Sentiment)", analysts.get("sentiment", "")),
            ("新闻事件 (News)", analysts.get("news", "")),
            ("基本面分析 (Fundamentals)", analysts.get("fundamentals", "")),
        ]),
        ("2. 多空辩论 (Research Debate)", [
            ("看多立场 (Bull)", research.get("bull", "")),
            ("看空立场 (Bear)", research.get("bear", "")),
            ("研究经理 (Research Manager)", research.get("manager", "")),
        ]),
        ("3. 交易计划 (Trading Strategy)", [
            ("执行交易员 (Trader)", trading.get("trader", "")),
        ]),
        ("4. 风险评估与终局决策 (Risk & Decision)", [
            ("激进风控 (Aggressive Risk)", risk.get("aggressive", "")),
            ("保守风控 (Conservative Risk)", risk.get("conservative", "")),
            ("中性风控 (Neutral Risk)", risk.get("neutral", "")),
            ("投资组合经理 (Portfolio Manager)", risk.get("portfolio_manager", "")),
        ]),
    ]


def _render_nav_and_body(sections: list[tuple[str, list[tuple[str, str]]]]) -> tuple[str, str]:
    nav_groups = []
    body_sections = []

    for sec_idx, (group_title, items) in enumerate(sections, start=1):
        group_id = f"group-{sec_idx}"
        group_links = []
        role_blocks = []
        for item_idx, (item_title, item_body) in enumerate(items, start=1):
            sub_id = f"sec-{sec_idx}-{item_idx}"
            esc_title = html.escape(item_title)
            group_links.append(f'<li><a href="#{sub_id}">{esc_title}</a></li>')
            rendered = render_markdown((item_body or "").strip() or "*暂无正文*")
            role_blocks.append(
                f'<section class="role-block" id="{sub_id}">\n'
                f'<div class="role-header"><h3>{esc_title}</h3>'
                f'<a class="role-top" href="#top">↑ 目录</a></div>\n'
                f'<div class="role-body">\n{rendered}\n</div>\n'
                f'</section>'
            )
        nav_groups.append(
            f'<div class="nav-group">\n'
            f'<a class="nav-group-title" href="#{group_id}">{html.escape(group_title)}</a>\n'
            f'<ul class="nav-pills">\n{"".join(group_links)}\n</ul>\n'
            f'</div>'
        )
        body_sections.append(
            f'<div class="section-card" id="{group_id}">\n'
            f'<h2>{html.escape(group_title)}</h2>\n'
            + "\n".join(role_blocks)
            + "\n</div>"
        )
    return "\n".join(nav_groups), "\n".join(body_sections)


def render_html_report(data: dict) -> str:
    """把报告树字典渲染为自包含的双栏吸顶单页 HTML。"""
    ticker = data.get("ticker", "UNKNOWN")
    as_of = data.get("as_of", "")
    ratings = data.get("ratings") or {}
    pm_rating = ratings.get("portfolio_manager") or ratings.get("research_manager") or "Hold"
    badge_cls = _badge_class(pm_rating)
    nav_html, body_html = _render_nav_and_body(_build_sections_spec(data))
    gen_raw = data.get("rendered_at") or data.get("generated_time")
    if gen_raw:
        s = str(gen_raw).replace("T", " ")
        if "+" in s:
            s = s.split("+")[0]
        if "." in s:
            s = s.split(".")[0]
        generated_time = s.strip()[:19]
    else:
        generated_time = _clock.now().strftime("%Y-%m-%d %H:%M:%S")

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
  <title>{html.escape(ticker)} 深度投研决策报告 ({html.escape(as_of)})</title>
  <style>{_CSS}</style>
</head>
<body id="top">
  <div class="container">
    <header class="report-header">
      <div class="header-top">
        <div class="ticker-title">
          <span>{html.escape(ticker)}</span>
          <span class="badge {badge_cls}">{html.escape(pm_rating)}</span>
        </div>
        <div style="font-size: 0.9rem; color: var(--text-muted);">
          基准日期：<strong>{html.escape(as_of or "—")}</strong>
        </div>
      </div>
      <dl class="meta-grid">
        <div class="meta-item">
          <dt>组合经理决策</dt>
          <dd>{html.escape(ratings.get('portfolio_manager', '—'))}</dd>
        </div>
        <div class="meta-item">
          <dt>交易员建议</dt>
          <dd>{html.escape(ratings.get('trader_action', '—'))}</dd>
        </div>
        <div class="meta-item">
          <dt>研究经理建议</dt>
          <dd>{html.escape(ratings.get('research_manager', '—'))}</dd>
        </div>
        <div class="meta-item">
          <dt>报告生成时间</dt>
          <dd>{html.escape(generated_time)}</dd>
        </div>
      </dl>
    </header>

    <div class="layout-grid">
      <aside class="toc-sidebar">
        <nav class="nav-index" aria-label="报告章节导航">
          <h3>快捷导航 / Contents</h3>
          {nav_html}
        </nav>
      </aside>

      <main>
        {body_html}
      </main>
    </div>

    <a class="back-top" href="#top" aria-label="返回顶部目录">↑ 顶部</a>

    <footer>
      TradingAgents · 深度量化与基本面投研智能体系统 · 离线全量审计报告
    </footer>
  </div>
</body>
</html>
"""
