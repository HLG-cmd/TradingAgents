# lifecycle: reusable
# created: 2026-12-26
# usage: from quant.value_radar_html import render_radar_html, export_radar_csvs   （库；由 quant/value_radar.py 调用）
"""双市场·双轨「优质被低估」选股看板：自包含单页交互 HTML + UTF-8-SIG CSV 导出器。

设计规范（对齐 `wb_analysis/_report_html.py`）：
- 零外部依赖（无 CDN / 外部字体 / 外部脚本），双击离线可用，支持深浅色自适应；
- 安全嵌入数据（`</` 转义防脚本注入，前端全部用 `textContent` / 显式转义渲染）；
- 三标签页切换（GARP 成长低估 / 高息深价值 / 排雷淘汰审计）、多维过滤、表头排序、
  行展开查看四层排雷明细与一键复制 12 角色深度投研命令。
"""
from __future__ import annotations

import csv
import html
import json
from pathlib import Path

from quant.value_radar_core import EvaluationRow, RadarOutput
from wb_analysis import _clock

_DASHBOARD_CSS = """
:root {
  --font-sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Microsoft YaHei", sans-serif;
  --font-mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  --bg: #f8fafc; --card: #ffffff; --text: #0f172a; --muted: #64748b;
  --border: #e2e8f0; --accent: #2563eb; --accent-bg: #eff6ff;
  --green: #059669; --green-bg: #ecfdf5; --amber: #d97706; --amber-bg: #fffbeb;
  --red: #dc2626; --red-bg: #fef2f2; --code-bg: #f1f5f9;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0b101b; --card: #131c2e; --text: #f1f5f9; --muted: #94a3b8;
    --border: #25324a; --accent: #3b82f6; --accent-bg: #172554;
    --green: #10b981; --green-bg: #052e23; --amber: #f59e0b; --amber-bg: #3b2407;
    --red: #f87171; --red-bg: #3b1116; --code-bg: #1e293b;
  }
}
* { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: var(--font-sans); background: var(--bg); color: var(--text); line-height: 1.55; font-size: 14px; }
.wrap { max-width: 1440px; margin: 0 auto; padding: 1.25rem 1.5rem 3rem; }
.hero { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 1.35rem 1.6rem; margin-bottom: 1rem; }
.hero-top { display: flex; justify-content: space-between; align-items: baseline; flex-wrap: wrap; gap: 0.75rem; }
.hero h1 { font-size: 1.5rem; font-weight: 800; letter-spacing: -0.02em; }
.meta { color: var(--muted); font-size: 0.85rem; }
.caveat { margin-top: 0.8rem; padding: 0.65rem 0.9rem; border-radius: 8px; background: var(--amber-bg); border: 1px solid var(--border); color: var(--text); font-size: 0.84rem; }
.kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(175px, 1fr)); gap: 0.75rem; margin: 1rem 0; }
.kpi { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 0.85rem 1rem; }
.kpi-label { color: var(--muted); font-size: 0.8rem; }
.kpi-val { font-size: 1.55rem; font-weight: 800; margin-top: 0.15rem; font-family: var(--font-mono); }
.kpi-sub { font-size: 0.78rem; color: var(--muted); margin-top: 0.15rem; }
.toolbar { display: flex; flex-wrap: wrap; gap: 0.6rem; align-items: center; background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 0.75rem 1rem; margin-bottom: 0.85rem; }
.tabs { display: flex; gap: 0.4rem; flex-wrap: wrap; }
.tab { border: 1px solid var(--border); background: transparent; color: var(--text); padding: 0.42rem 0.85rem; border-radius: 8px; cursor: pointer; font-weight: 600; font-size: 0.85rem; }
.tab.active { background: var(--accent); color: #fff; border-color: var(--accent); }
.filters { display: flex; gap: 0.5rem; flex-wrap: wrap; margin-left: auto; align-items: center; }
select, input[type="search"] { padding: 0.38rem 0.65rem; border-radius: 7px; border: 1px solid var(--border); background: var(--bg); color: var(--text); font-size: 0.84rem; }
.table-box { background: var(--card); border: 1px solid var(--border); border-radius: 12px; overflow-x: auto; }
table { width: 100%; border-collapse: collapse; font-size: 0.86rem; }
th, td { padding: 0.62rem 0.7rem; border-bottom: 1px solid var(--border); text-align: left; white-space: nowrap; }
th { background: var(--code-bg); color: var(--muted); font-weight: 700; cursor: pointer; user-select: none; position: sticky; top: 0; }
th:hover { color: var(--text); }
tr.row-main { cursor: pointer; }
tr.row-main:hover { background: var(--accent-bg); }
.num { font-family: var(--font-mono); text-align: right; }
.pill { display: inline-block; padding: 0.14rem 0.48rem; border-radius: 999px; font-size: 0.75rem; font-weight: 700; margin-right: 0.25rem; }
.pill-green { background: var(--green-bg); color: var(--green); }
.pill-amber { background: var(--amber-bg); color: var(--amber); }
.pill-red { background: var(--red-bg); color: var(--red); }
.pill-blue { background: var(--accent-bg); color: var(--accent); }
.pill-gray { background: var(--code-bg); color: var(--muted); }
.detail-row td { background: var(--bg); white-space: normal; padding: 0.9rem 1.1rem; }
.detail-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 0.75rem; }
.dcard { background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 0.75rem 0.9rem; }
.dcard h4 { font-size: 0.84rem; color: var(--muted); margin-bottom: 0.45rem; }
.cmd-bar { display: flex; gap: 0.5rem; align-items: center; margin-top: 0.6rem; flex-wrap: wrap; }
.cmd-code { font-family: var(--font-mono); font-size: 0.8rem; background: var(--code-bg); padding: 0.35rem 0.6rem; border-radius: 6px; word-break: break-all; }
.btn-copy { padding: 0.35rem 0.75rem; border-radius: 6px; border: 1px solid var(--accent); background: var(--accent); color: #fff; cursor: pointer; font-size: 0.8rem; font-weight: 600; }
.empty { padding: 2rem; text-align: center; color: var(--muted); }
"""

_DASHBOARD_JS = """
const DATA = __PAYLOAD_JSON__;
let state = { tab: 'garp', market: 'ALL', regime: 'ALL', bucket: 'ALL', q: '', sortKey: 'priority', sortDir: -1, openKey: null };

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function fmt(v, suf='', nd=1) {
  if (v === null || v === undefined || Number.isNaN(v)) return '—';
  return Number(v).toFixed(nd) + suf;
}
function bucketCn(b) { return b === 'core' ? '非周期' : (b === 'financial' ? '金融' : '强周期'); }
function currentRows() {
  const src = state.tab === 'garp' ? DATA.garp : (state.tab === 'value' ? DATA.value : DATA.rejected);
  const q = state.q.trim().toLowerCase();
  const filtered = src.filter(r => {
    if (state.market !== 'ALL' && r.market !== state.market) return false;
    if (state.regime !== 'ALL' && r.regime_status !== state.regime) return false;
    if (state.bucket !== 'ALL' && r.sector_bucket !== state.bucket) return false;
    if (q) {
      const hay = [r.ticker, r.name, r.sector, r.industry, ...(r.attribution_tags||[]), ...(r.garp_reasons||[]), ...(r.value_reasons||[])].join(' ').toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
  const key = state.sortKey === 'priority' ? (state.tab === 'value' ? 'value_priority' : 'garp_priority') : state.sortKey;
  return filtered.sort((a, b) => {
    const va = a[key], vb = b[key];
    if (va === null || va === undefined) return 1;
    if (vb === null || vb === undefined) return -1;
    if (typeof va === 'string') return va.localeCompare(vb) * state.sortDir;
    return (va - vb) * state.sortDir;
  });
}

function renderDetail(r) {
  const capUnit = r.market === 'CN' ? '亿元' : 'B USD';
  const fails = state.tab === 'garp' ? r.garp_reasons : (state.tab === 'value' ? r.value_reasons : [...new Set([...r.garp_reasons, ...r.value_reasons])]);
  const failHtml = fails.length ? fails.map(x => `<div>• ${esc(x)}</div>`).join('') : '<div class="pill pill-green">全部排雷关卡通过</div>';
  const warnHtml = r.warnings.length ? r.warnings.map(x => `<div>△ ${esc(x)}</div>`).join('') : '<div style="color:var(--muted)">无软警示</div>';
  const gateHtml = r.regime_vetoes.length ? r.regime_vetoes.map(x => `<div>• ${esc(x)}</div>`).join('') : '<div class="pill pill-green">铁律 62 四项结构门控全部通过</div>';
  return `<tr class="detail-row"><td colspan="12">
    <div class="detail-grid">
      <div class="dcard">
        <h4>📊 估值与质量锚点（数据源：${esc((r.data_sources||[]).join(' + '))}）</h4>
        <div>市值：<b>${fmt(r.market_cap_b, ' ' + capUnit, 1)}</b> ｜ 行业：${esc(r.sector)} / ${esc(r.industry)}（${bucketCn(r.sector_bucket)}）</div>
        <div>有效PE：<b>${fmt(r.pe_effective, 'x', 2)}</b>（TTM ${fmt(r.pe_ttm, 'x', 2)} / 正常化或扣非 ${fmt(r.pe_norm, 'x', 2)}，相对行业 ${fmt(r.vs_sector_pe_pct, '%', 1)}）</div>
        <div>PB：<b>${fmt(r.pb, 'x', 2)}</b>（5Y分位 ${fmt(r.pb_pct_5y, '%', 1)}）｜ 净利率 ${fmt(r.net_margin_pct, '%', 1)} ｜ 负债率 ${fmt(r.debt_assets_pct, '%', 1)}</div>
        <div>OCF/净利：<b>${fmt(r.ocf_ni_ratio, 'x', 2)}</b> ｜ 归母/扣非：<b>${fmt(r.np_to_cut_ratio, 'x', 2)}</b> ｜ 距52周高点：${fmt(r.drawdown_52w_pct, '%', 1)}</div>
      </div>
      <div class="dcard">
        <h4>🛡️ 排雷审计与软警示</h4>
        ${failHtml}
        <div style="margin-top:0.45rem;border-top:1px dashed var(--border);padding-top:0.4rem;">${warnHtml}</div>
      </div>
      <div class="dcard">
        <h4>🚦 铁律 62 右侧交易门控</h4>
        <div>MA20：${fmt(r.ma20, '', 2)}（偏离 ${fmt(r.vs_ma20_pct, '%', 2)}）｜ RS20D：${fmt(r.rs_20d_pct, '%', 2)} ｜ HV20：${fmt(r.hv20_pct, '%', 1)}</div>
        <div style="margin-top:0.35rem">${gateHtml}</div>
      </div>
    </div>
    <div class="cmd-bar">
      <span style="font-size:0.8rem;color:var(--muted)">一键 12 角色深度投研采证：</span>
      <code class="cmd-code">${esc(r.deep_dive_cmd)}</code>
      <button class="btn-copy" onclick="copyCmd(event, '${esc(r.deep_dive_cmd)}')">复制命令</button>
    </div>
  </td></tr>`;
}

function copyCmd(ev, cmd) {
  ev.stopPropagation();
  if (navigator.clipboard) {
    navigator.clipboard.writeText(cmd);
    ev.target.textContent = '已复制 ✓';
    setTimeout(() => { ev.target.textContent = '复制命令'; }, 1400);
  }
}

function render() {
  const rows = currentRows();
  const tbody = document.getElementById('tbody');
  document.getElementById('shown-count').textContent = `当前显示 ${rows.length} 只`;
  if (!rows.length) {
    tbody.innerHTML = '<tr><td colspan="12" class="empty">当前过滤条件下无匹配标的</td></tr>';
    return;
  }
  const html = [];
  for (const r of rows) {
    const key = r.market + ':' + r.ticker;
    const mktBadge = r.market === 'CN' ? '<span class="pill pill-red">A股</span>' : '<span class="pill pill-blue">美股</span>';
    const regBadge = r.regime_status === 'ALLOW_BULL' ? '<span class="pill pill-green">🟢 右侧确认</span>' : '<span class="pill pill-amber">🟡 左侧观察</span>';
    const tags = (r.attribution_tags || []).slice(0, 3).map(t => `<span class="pill pill-gray">${esc(t)}</span>`).join('');
    const reasonPreview = state.tab === 'rejected'
      ? esc([...new Set([...r.garp_reasons, ...r.value_reasons])].slice(0, 2).join('；'))
      : tags;
    const prio = state.tab === 'value' ? r.value_priority : r.garp_priority;
    html.push(`<tr class="row-main" onclick="toggleRow('${esc(key)}')">
      <td>${mktBadge}<b>${esc(r.ticker)}</b></td>
      <td>${esc(r.name)}<div style="font-size:0.75rem;color:var(--muted)">${esc(r.sector)} · ${bucketCn(r.sector_bucket)}</div></td>
      <td>${regBadge}</td>
      <td class="num">${fmt(r.price, '', 2)}</td>
      <td class="num">${fmt(r.pe_effective, 'x', 1)}</td>
      <td class="num">${fmt(r.pb, 'x', 2)}</td>
      <td class="num">${fmt(r.roic_pct ?? r.roe_pct, '%', 1)}</td>
      <td class="num">${fmt(r.rev_cagr3_pct, '%', 1)}</td>
      <td class="num">${fmt(r.fcf_yield_pct, '%', 1)}</td>
      <td class="num">${fmt(r.div_yield_pct, '%', 2)}</td>
      <td class="num"><b>${state.tab === 'rejected' ? '—' : fmt(prio, '', 1)}</b></td>
      <td style="white-space:normal;max-width:260px">${reasonPreview}</td>
    </tr>`);
    if (state.openKey === key) html.push(renderDetail(r));
  }
  tbody.innerHTML = html.join('');
}

function toggleRow(key) { state.openKey = (state.openKey === key ? null : key); render(); }
function setTab(tab) {
  state.tab = tab; state.openKey = null;
  document.querySelectorAll('.tab').forEach(b => b.classList.toggle('active', b.dataset.tab === tab));
  render();
}
function sortBy(key) {
  if (state.sortKey === key) state.sortDir *= -1;
  else { state.sortKey = key; state.sortDir = (key === 'pe_effective' || key === 'pb') ? 1 : -1; }
  render();
}
document.addEventListener('DOMContentLoaded', () => {
  document.getElementById('f-market').onchange = e => { state.market = e.target.value; render(); };
  document.getElementById('f-regime').onchange = e => { state.regime = e.target.value; render(); };
  document.getElementById('f-bucket').onchange = e => { state.bucket = e.target.value; render(); };
  document.getElementById('f-q').oninput = e => { state.q = e.target.value; render(); };
  render();
});
"""


def _safe_json_for_script(obj: object) -> str:
    """序列化 JSON 并转义 `</` 以防内联 `<script>` 闭合注入。"""
    return json.dumps(obj, ensure_ascii=False).replace("</", "<\\/")


def render_radar_html(output: RadarOutput) -> str:
    """渲染零外部依赖单页交互选股看板 HTML（纯函数）。"""
    payload = {
        "garp": [r.to_dict() for r in output.garp_rows],
        "value": [r.to_dict() for r in output.value_rows],
        "rejected": [r.to_dict() for r in output.rejected_rows],
    }
    survivors_unique = {
        (r.market, r.ticker): r for r in (*output.garp_rows, *output.value_rows)
    }
    n_bull = sum(1 for r in survivors_unique.values() if r.regime_status == "ALLOW_BULL")
    cn_rf = f"{output.cn_rf_yield_pct:.3f}%" if output.cn_rf_yield_pct is not None else "缺失"
    us_rf = f"{output.us_rf_yield_pct:.3f}%" if output.us_rf_yield_pct is not None else "缺失"
    now_str = _clock.now().strftime("%Y-%m-%d %H:%M")
    notes_html = "".join(f" · {html.escape(n)}" for n in output.notes)
    js_body = _DASHBOARD_JS.replace("__PAYLOAD_JSON__", _safe_json_for_script(payload))

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline';">
<title>双市场·双轨优质低估选股看板 · {html.escape(output.as_of)}</title>
<style>{_DASHBOARD_CSS}</style>
</head>
<body>
<div class="wrap">
  <div class="hero">
    <div class="hero-top">
      <h1>🎯 双市场·双轨「优质被低估」排雷选股看板</h1>
      <div class="meta">基准日：{html.escape(output.as_of)} ｜ 生成：{html.escape(now_str)} ｜ 10Y无风险基准：中债 {cn_rf} / 美债 {us_rf}{notes_html}</div>
    </div>
    <div class="caveat">⚠️ {html.escape(output.caveat)}</div>
  </div>
  <div class="kpis">
    <div class="kpi"><div class="kpi-label">深度审计总数</div><div class="kpi-val">{output.total_scanned}</div><div class="kpi-sub">覆盖市场：{html.escape(", ".join(output.markets) or "—")}</div></div>
    <div class="kpi"><div class="kpi-label">🚀 GARP 成长低估通过</div><div class="kpi-val" style="color:var(--accent)">{len(output.garp_rows)}</div><div class="kpi-sub">仅非周期 · 3年CAGR+质量+双锚低估</div></div>
    <div class="kpi"><div class="kpi-label">💰 高息深价值通过</div><div class="kpi-val" style="color:var(--green)">{len(output.value_rows)}</div><div class="kpi-sub">高股息/高FCF · 严防周期顶点陷阱</div></div>
    <div class="kpi"><div class="kpi-label">🟢 铁律 62 右侧确认</div><div class="kpi-val" style="color:var(--green)">{n_bull}</div><div class="kpi-sub">去重幸存 {len(survivors_unique)} 只中趋势达标</div></div>
    <div class="kpi"><div class="kpi-label">🛡️ 排雷淘汰（可审计）</div><div class="kpi-val" style="color:var(--red)">{len(output.rejected_rows)}</div><div class="kpi-sub">逐只列明命中的红线与假便宜项</div></div>
  </div>
  <div class="toolbar">
    <div class="tabs">
      <button class="tab active" data-tab="garp" onclick="setTab('garp')">🚀 GARP 稳健成长低估 ({len(output.garp_rows)})</button>
      <button class="tab" data-tab="value" onclick="setTab('value')">💰 高息深价值现金奶牛 ({len(output.value_rows)})</button>
      <button class="tab" data-tab="rejected" onclick="setTab('rejected')">🛡️ 排雷淘汰审计 ({len(output.rejected_rows)})</button>
    </div>
    <div class="filters">
      <select id="f-market"><option value="ALL">全部市场</option><option value="CN">仅 A 股</option><option value="US">仅美股</option></select>
      <select id="f-regime"><option value="ALL">全部形态</option><option value="ALLOW_BULL">🟢 右侧确认</option><option value="WATCH_LEFT">🟡 左侧观察</option></select>
      <select id="f-bucket"><option value="ALL">全部赛道</option><option value="core">非周期</option><option value="financial">金融</option><option value="cyclical">强周期</option></select>
      <input id="f-q" type="search" placeholder="搜索代码 / 名称 / 行业 / 雷点...">
      <span id="shown-count" class="meta"></span>
    </div>
  </div>
  <div class="table-box">
    <table>
      <thead><tr>
        <th onclick="sortBy('ticker')">代码</th>
        <th onclick="sortBy('name')">名称 / 行业</th>
        <th onclick="sortBy('regime_status')">铁律62状态</th>
        <th class="num" onclick="sortBy('price')">现价</th>
        <th class="num" onclick="sortBy('pe_effective')">有效PE</th>
        <th class="num" onclick="sortBy('pb')">PB</th>
        <th class="num" onclick="sortBy('roe_pct')">ROIC/ROE</th>
        <th class="num" onclick="sortBy('rev_cagr3_pct')">3Y营收CAGR</th>
        <th class="num" onclick="sortBy('fcf_yield_pct')">FCF收益率</th>
        <th class="num" onclick="sortBy('div_yield_pct')">股息率</th>
        <th class="num" onclick="sortBy('priority')">研究优先分</th>
        <th>归因标签 / 淘汰主因（点击行展开）</th>
      </tr></thead>
      <tbody id="tbody"></tbody>
    </table>
  </div>
</div>
<script>{js_body}</script>
</body>
</html>
"""


_CSV_HEADERS = [
    "市场", "代码", "名称", "行业", "赛道分类", "通过赛道", "铁律62状态",
    "现价", "市值(亿CNY/十亿USD)", "有效PE", "PE_TTM", "正常化或扣非PE",
    "相对行业PE%", "PB", "5年PB分位%", "ROE%", "ROIC%", "净利率%",
    "OCF/净利", "FCF收益率%", "股息率%", "股息利差pp", "3年营收CAGR%",
    "3年净利CAGR%", "资产负债率%", "归母/扣非", "距52周高%", "研究优先分",
    "归因标签", "软警示", "淘汰原因", "12角色深研命令",
]


def _row_to_csv(r: EvaluationRow, track_label: str) -> list[object]:
    prio = max(r.garp_priority, r.value_priority) if (r.garp_passed or r.value_passed) else ""
    reasons = (
        ""
        if (r.garp_passed or r.value_passed)
        else "；".join(dict.fromkeys([*r.garp_reasons, *r.value_reasons]))
    )
    return [
        r.market, r.ticker, r.name, r.sector, r.sector_bucket, track_label, r.regime_label,
        r.price, r.market_cap_b, r.pe_effective, r.pe_ttm, r.pe_norm,
        r.vs_sector_pe_pct, r.pb, r.pb_pct_5y, r.roe_pct, r.roic_pct, r.net_margin_pct,
        r.ocf_ni_ratio, r.fcf_yield_pct, r.div_yield_pct, r.div_spread_pct, r.rev_cagr3_pct,
        r.ni_cagr3_pct, r.debt_assets_pct, r.np_to_cut_ratio, r.drawdown_52w_pct, prio,
        "、".join(r.attribution_tags), "；".join(r.warnings), reasons, r.deep_dive_cmd,
    ]


def export_radar_csvs(output: RadarOutput, out_dir: Path, stem: str) -> dict[str, Path]:
    """以 `utf-8-sig` 导出候选清单与淘汰审计清单（Excel 打开零乱码，纯 LF 换行）。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    cand_path = out_dir / f"{stem}_candidates.csv"
    rej_path = out_dir / f"{stem}_rejected.csv"

    merged: dict[tuple[str, str], tuple[EvaluationRow, list[str]]] = {}
    for r in output.garp_rows:
        merged[(r.market, r.ticker)] = (r, ["GARP"])
    for r in output.value_rows:
        key = (r.market, r.ticker)
        if key in merged:
            merged[key][1].append("高息深价值")
        else:
            merged[key] = (r, ["高息深价值"])

    with cand_path.open("w", encoding="utf-8-sig", newline="\n") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(_CSV_HEADERS)
        for r, tracks in merged.values():
            w.writerow(_row_to_csv(r, "+".join(tracks)))

    with rej_path.open("w", encoding="utf-8-sig", newline="\n") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(_CSV_HEADERS)
        for r in output.rejected_rows:
            w.writerow(_row_to_csv(r, "排雷淘汰"))

    return {"candidates_csv": cand_path, "rejected_csv": rej_path}
