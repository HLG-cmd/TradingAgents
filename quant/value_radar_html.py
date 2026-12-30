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
body { font-family: var(--font-sans); background: var(--bg); color: var(--text); line-height: 1.5; font-size: 13.5px; }
.wrap { max-width: 100%; margin: 0 auto; padding: 1rem 1.25rem 2.5rem; }
.hero { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 1.15rem 1.4rem; margin-bottom: 0.85rem; }
.hero-top { display: flex; justify-content: space-between; align-items: baseline; flex-wrap: wrap; gap: 0.75rem; }
.hero h1 { font-size: 1.4rem; font-weight: 800; letter-spacing: -0.02em; }
.meta { color: var(--muted); font-size: 0.82rem; }
.caveat { margin-top: 0.65rem; padding: 0.55rem 0.85rem; border-radius: 8px; background: var(--amber-bg); border: 1px solid var(--border); color: var(--text); font-size: 0.82rem; }
.kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(175px, 1fr)); gap: 0.65rem; margin: 0.85rem 0; }
.kpi { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 0.75rem 0.95rem; }
.kpi-label { color: var(--muted); font-size: 0.78rem; }
.kpi-val { font-size: 1.45rem; font-weight: 800; margin-top: 0.12rem; font-family: var(--font-mono); }
.kpi-sub { font-size: 0.76rem; color: var(--muted); margin-top: 0.12rem; }
.toolbar { display: flex; flex-wrap: wrap; gap: 0.5rem; align-items: center; background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 0.65rem 0.9rem; margin-bottom: 0.75rem; }
.tabs { display: flex; gap: 0.35rem; flex-wrap: wrap; }
.tab { border: 1px solid var(--border); background: transparent; color: var(--text); padding: 0.38rem 0.78rem; border-radius: 8px; cursor: pointer; font-weight: 600; font-size: 0.82rem; }
.tab.active { background: var(--accent); color: #fff; border-color: var(--accent); }
.filters { display: flex; gap: 0.45rem; flex-wrap: wrap; margin-left: auto; align-items: center; }
select, input[type="search"] { padding: 0.34rem 0.58rem; border-radius: 7px; border: 1px solid var(--border); background: var(--bg); color: var(--text); font-size: 0.82rem; }
.table-box { background: var(--card); border: 1px solid var(--border); border-radius: 12px; overflow-x: auto; }
table { width: 100%; border-collapse: collapse; font-size: 0.82rem; table-layout: auto; }
th, td { padding: 0.46rem 0.42rem; border-bottom: 1px solid var(--border); text-align: left; vertical-align: middle; }
th { background: var(--code-bg); color: var(--muted); font-weight: 700; cursor: pointer; user-select: none; position: sticky; top: 0; white-space: normal; line-height: 1.25; font-size: 0.77rem; }
th:hover { color: var(--text); }
tr.row-main { cursor: pointer; }
tr.row-main:hover { background: var(--accent-bg); }
.num { font-family: var(--font-mono); text-align: right; white-space: nowrap; }
.col-code { white-space: nowrap; }
.col-name { min-width: 120px; max-width: 210px; white-space: normal; overflow-wrap: break-word; line-height: 1.3; }
.col-pill { white-space: nowrap; }
.col-tags { white-space: normal; min-width: 160px; }
.tag-wrap { display: flex; flex-wrap: wrap; gap: 0.22rem; align-items: center; }
.sub-val { font-size: 0.72rem; color: var(--muted); line-height: 1.2; }
.pill { display: inline-block; padding: 0.1rem 0.42rem; border-radius: 999px; font-size: 0.72rem; font-weight: 700; white-space: nowrap; margin-right: 0.18rem; }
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
let state = { tab: (DATA.garp.length || DATA.value.length) ? 'garp' : (DATA.etf.length ? 'etf' : 'garp'), market: 'ALL', regime: 'ALL', bucket: 'ALL', eventF: 'ALL', audit: 'ALL', etfCat: 'ALL', etfMode: 'PASS', q: '', sortKey: 'fundamental_score', sortDir: -1, etfSortKey: 'priority', etfSortDir: -1, openKey: null };

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function fmt(v, suf='', nd=1) {
  if (v === null || v === undefined || Number.isNaN(v)) return '—';
  return Number(v).toFixed(nd) + suf;
}
function hasVal(v) { return v !== null && v !== undefined && !Number.isNaN(v); }
function regPill(status) {
  if (status === 'ALLOW_BULL') return '<span class="pill pill-green">🟢 右侧确认</span>';
  if (status === 'OVERHEAT') return '<span class="pill pill-red">🟠 右侧过热</span>';
  return '<span class="pill pill-amber">🟡 左侧观察</span>';
}
function quadPill(r) {
  const q = r.action_quadrant || '';
  if (q.startsWith('⭐')) return `<span class="pill pill-green">${esc(q)}</span>`;
  if (q.startsWith('⏳')) return `<span class="pill pill-red">${esc(q)}</span>`;
  if (q.startsWith('👀')) return `<span class="pill pill-blue">${esc(q)}</span>`;
  if (q && q !== '—') return `<span class="pill pill-amber">${esc(q)}</span>`;
  return regPill(r.regime_status);
}
function eventPill(st, flags) {
  if (st === 'CLEAR') return '<span class="pill pill-green">🛡️ 清白</span>';
  if (st === 'YELLOW') return `<span class="pill pill-amber">🟡 警示(${(flags||[]).length})</span>`;
  if (st === 'RED') return `<span class="pill pill-red">🔴 红牌(${(flags||[]).length})</span>`;
  return '<span class="pill pill-gray">未核</span>';
}
function eventMeta(r) {
  const srcs = (r.event_sources || []).join(' + ');
  const cnt = r.event_checked_count || 0;
  if (!srcs) return '';
  return `<span style="margin-left:0.4rem;color:var(--muted);font-size:0.78rem">核验源: ${esc(srcs)}（${cnt}条）</span>`;
}
function modelCn(m, b) {
  const mp = {core:'非周期', cyclical:'强周期', bank:'银行', insurance:'保险', fin_other:'多元金融', reit:'REIT'};
  return mp[m] || (b === 'core' ? '非周期' : (b === 'financial' ? '金融' : (b === 'reit' ? 'REIT' : '强周期')));
}
function currentRows() {
  const src = state.tab === 'garp' ? DATA.garp : (state.tab === 'value' ? DATA.value : (state.tab === 'pending' ? DATA.pending : DATA.rejected));
  const q = state.q.trim().toLowerCase();
  const filtered = src.filter(r => {
    if (state.market !== 'ALL' && r.market !== state.market) return false;
    if (state.regime !== 'ALL') {
      if (state.regime.startsWith('Q:')) {
        if ((r.action_quadrant || '') !== state.regime.slice(2)) return false;
      } else if (r.regime_status !== state.regime) return false;
    }
    if (state.bucket !== 'ALL') {
      const vm = r.valuation_model || r.sector_bucket;
      if (state.bucket === 'financial') {
        if (r.sector_bucket !== 'financial') return false;
      } else if (vm !== state.bucket && r.sector_bucket !== state.bucket) return false;
    }
    if (state.eventF !== 'ALL' && (r.event_status || 'UNCHECKED') !== state.eventF) return false;
    if (state.audit === 'DEEP' && !r.deep_audited) return false;
    if (state.audit === 'FAST' && r.deep_audited) return false;
    if (q) {
      const hay = [r.ticker, r.name, r.sector, r.industry, r.action_quadrant, ...(r.attribution_tags||[]), ...(r.garp_reasons||[]), ...(r.value_reasons||[]), ...(r.event_flags||[])].join(' ').toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
  const key = (state.sortKey === 'priority' || state.sortKey === 'fundamental_score')
    ? (state.tab === 'value' ? 'value_priority' : (state.tab === 'garp' ? 'garp_priority' : 'fundamental_score'))
    : state.sortKey;
  const valOf = (r, k) => {
    if (k === 'cap_return') return (r.roic_pct ?? r.roe_pct);
    if (k === 'pb_or_ffo') return (r.p_ffo ?? r.pb);
    if (k === 'cash_yield') return (r.ffo_yield_pct ?? r.fcf_yield_pct);
    return r[k];
  };
  return filtered.sort((a, b) => {
    const va = valOf(a, key), vb = valOf(b, key);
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
  const vm = r.valuation_model || r.sector_bucket;
  const bankAqHtml = (vm === 'bank' || hasVal(r.npl_ratio_pct) || hasVal(r.provision_coverage_pct) || hasVal(r.fair_pb))
    ? `<div>🏦 银行PB-ROE与资产质量：合理PB <b>${fmt(r.fair_pb, 'x', 2)}</b>（折溢价 <b>${fmt(r.pb_roe_discount_pct, '%', 1)}</b>）｜ 不良率 <b>${fmt(r.npl_ratio_pct, '%', 2)}</b> ｜ 拨备覆盖 <b>${fmt(r.provision_coverage_pct, '%', 1)}</b> ｜ 资本充足 <b>${fmt(r.capital_adequacy_pct, '%', 2)}</b></div>`
    : '';
  const insHtml = (vm === 'insurance')
    ? `<div>🛡️ 保险专项估值：合理PB <b>${fmt(r.fair_pb, 'x', 2)}</b> ｜ 综合偿付能力 <b>${fmt(r.solvency_ratio_pct, '%', 1)}</b> ｜ 寿险NBV同比 <b>${fmt(r.nbv_yoy_pct, '%', 1)}</b> ｜ 美股赔付率 <b>${fmt(r.ins_loss_ratio_pct, '%', 1)}</b></div>`
    : '';
  const reitHtml = (vm === 'reit')
    ? `<div>🏢 REIT专项估值：NAREIT P/FFO <b>${fmt(r.p_ffo, 'x', 2)}</b> ｜ FFO收益率 <b>${fmt(r.ffo_yield_pct, '%', 2)}</b> ｜ 股息/FFO <b>${fmt(r.div_to_ffo_pct, '%', 1)}</b></div>`
    : '';
  const evItems = r.event_flags || [];
  const evHtml = evItems.length
    ? evItems.map(x => `<div>• ${esc(x)}</div>`).join('')
    : (r.event_status === 'CLEAR' ? '<div class="pill pill-green">近90天官方公告 / SEC 8-K / 舆情未命中重大负面事件</div>' : '<div style="color:var(--muted)">未执行事件层核验（非候选或跳过）</div>');
  const fwdMeta = hasVal(r.pe_fwd)
    ? `预测NTM <b>${fmt(r.pe_fwd, 'x', 2)}</b>（预期增速 ${fmt(r.fwd_eps_growth_pct, '%', 1)}${hasVal(r.analyst_count) ? ' · ' + r.analyst_count + '家覆盖' : ''}）`
    : '预测NTM —';
  const fScore = state.tab === 'value' ? r.value_priority : (state.tab === 'garp' ? r.garp_priority : r.fundamental_score);
  return `<tr class="detail-row"><td colspan="14">
    <div class="detail-grid">
      <div class="dcard">
        <h4>📊 三轨盈利估值与行业模型（${modelCn(vm, r.sector_bucket)} · ${esc((r.data_sources||[]).join(' + '))}）</h4>
        <div>市值：<b>${fmt(r.market_cap_b, ' ' + capUnit, 1)}</b> ｜ 行业：${esc(r.sector)} / ${esc(r.industry)}</div>
        <div>三轨PE：有效 <b>${fmt(r.pe_effective, 'x', 2)}</b>（TTM ${fmt(r.pe_ttm, 'x', 2)} ｜ 正常化/扣非 ${fmt(r.pe_norm, 'x', 2)} ｜ ${fwdMeta}；${r.is_sector_peer ? '相对行业' : '相对市场'} ${fmt(r.vs_sector_pe_pct, '%', 1)}）</div>
        <div>PB：<b>${fmt(r.pb, 'x', 2)}</b>（5Y分位 ${hasVal(r.pb_pct_5y) ? fmt(r.pb_pct_5y, '%', 1) : '无分位'}）｜ 毛利率 ${fmt(r.gross_margin_pct, '%', 1)} ｜ 净利率 ${fmt(r.net_margin_pct, '%', 1)} ｜ 负债率 ${fmt(r.debt_assets_pct, '%', 1)}</div>
        <div>OCF/净利：<b>${fmt(r.ocf_ni_ratio, 'x', 2)}</b> ｜ 归母/扣非：<b>${fmt(r.np_to_cut_ratio, 'x', 2)}</b> ｜ 利息覆盖：<b>${fmt(r.interest_coverage, 'x', 1)}</b> ｜ 距52周高：${fmt(r.drawdown_52w_pct, '%', 1)}</div>
        ${bankAqHtml}${insHtml}${reitHtml}
        <div>F-Score：<b>${hasVal(r.f_score) ? (r.f_score + '/' + (r.f_score_max || 9)) : '—'}</b> ｜ 3Y_FCF正年数：<b>${hasVal(r.fcf_pos_years_3y) ? (r.fcf_pos_years_3y + '/3') : '—'}</b> ｜ 扣SBC_FCF%：<b>${fmt(r.fcf_ex_sbc_yield_pct, '%', 2)}</b> ｜ 股东总回报：<b>${fmt(r.shareholder_yield_pct, '%', 2)}</b>（3Y股本年变 ${fmt(r.share_dilution_3y_pct, '%', 1)}）</div>
        <div style="margin-top:0.25rem;color:var(--muted);font-size:0.8rem">覆盖度：${esc(r.data_coverage || (r.deep_audited ? '已深检' : '仅轻量快照'))}</div>
      </div>
      <div class="dcard">
        <h4>🛡️ 财务排雷审计与软警示</h4>
        ${failHtml}
        <div style="margin-top:0.45rem;border-top:1px dashed var(--border);padding-top:0.4rem;">${warnHtml}</div>
      </div>
      <div class="dcard">
        <h4>📰 事件与公告排雷（近90天）</h4>
        <div style="margin-bottom:0.35rem">${eventPill(r.event_status, evItems)}${eventMeta(r)}</div>
        ${evHtml}
      </div>
      <div class="dcard">
        <h4>🚦 解耦评分与铁律 62 买入时机</h4>
        <div>基本面分：<b>${fmt(fScore, '', 1)}/100</b> ｜ 时机分：<b>${fmt(r.timing_score, '', 1)}/100</b> ｜ 象限：<b>${esc(r.action_quadrant || '—')}</b></div>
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

function renderEtfDetail(r) {
  const aumUnit = r.market === 'US' ? ' B USD' : ' 亿CNY';
  const toUnit = r.market === 'US' ? ' M USD' : ' 百万CNY';
  const failHtml = (r.reasons || []).length ? r.reasons.map(x => `<div>• ${esc(x)}</div>`).join('') : '<div class="pill pill-green">全部 ETF 排雷与低估锚点通过</div>';
  const warnHtml = (r.warnings || []).length ? r.warnings.map(x => `<div>△ ${esc(x)}</div>`).join('') : '<div style="color:var(--muted)">无软警示</div>';
  const gateHtml = (r.regime_vetoes || []).length ? r.regime_vetoes.map(x => `<div>• ${esc(x)}</div>`).join('') : '<div class="pill pill-green">铁律 62 四项结构门控全部通过</div>';
  return `<tr class="detail-row"><td colspan="12">
    <div class="detail-grid">
      <div class="dcard">
        <h4>🧺 ${r.market === 'US' ? '美股' : 'A股/跨境'} ETF 估值与费率（数据源：${esc((r.data_sources||[]).join(' + '))}）</h4>
        <div>跟踪/类别：<b>${esc(r.track_index)}</b> ｜ 分类：${esc(r.category_label)} ${r.is_t0 ? '｜ <b>T+0</b>' : ''}</div>
        <div>规模：<b>${fmt(r.aum_b, aumUnit, 1)}</b> ｜ 日均成交：<b>${fmt(r.avg_turnover_m, toUnit, 1)}</b> ｜ 费率：${fmt(r.total_fee_pct, '%', 2)}</div>
        <div>PE：<b>${fmt(r.pe_ttm, 'x', 2)}</b>（分位 ${hasVal(r.pe_pct) ? fmt(r.pe_pct, '%', 1) : '无分位'}）｜ PB：<b>${fmt(r.pb, 'x', 2)}</b>（分位 ${hasVal(r.pb_pct) ? fmt(r.pb_pct, '%', 1) : '无分位'}）｜ ERP：<b>${fmt(r.erp_pct, 'pp', 2)}</b></div>
        <div>股息率：<b>${fmt(r.div_yield_pct, '%', 2)}</b>（利差 ${fmt(r.div_spread_pct, 'pp', 2)}）｜ 3Y最大回撤：${fmt(r.max_dd_3y_pct, '%', 1)} ｜ 距52周高：${fmt(r.drawdown_52w_pct, '%', 1)}</div>
      </div>
      <div class="dcard">
        <h4>🛡️ ETF 排雷审计与软警示</h4>
        ${failHtml}
        <div style="margin-top:0.45rem;border-top:1px dashed var(--border);padding-top:0.4rem;">${warnHtml}</div>
      </div>
      <div class="dcard">
        <h4>🚦 铁律 62 右侧交易门控</h4>
        <div>MA20：${fmt(r.ma20, '', 3)}（偏离 ${fmt(r.vs_ma20_pct, '%', 2)}）｜ RS20D：${fmt(r.rs_20d_pct, '%', 2)} ｜ HV20：${fmt(r.hv20_pct, '%', 1)}</div>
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

function renderEtfTab() {
  const src = state.etfMode === 'ALL' ? [...DATA.etf, ...DATA.etf_rejected] : (state.etfMode === 'REJ' ? DATA.etf_rejected : DATA.etf);
  const q = state.q.trim().toLowerCase();
  const rows = src.filter(r => {
    if (state.market !== 'ALL' && (r.market || 'CN') !== state.market) return false;
    if (state.regime !== 'ALL' && !state.regime.startsWith('Q:') && r.regime_status !== state.regime) return false;
    if (state.etfCat !== 'ALL' && r.category !== state.etfCat) return false;
    if (q) {
      const hay = [r.market, r.ticker, r.name, r.track_index, r.category_label, ...(r.tags||[]), ...(r.reasons||[])].join(' ').toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
  rows.sort((a, b) => {
    const va = a[state.etfSortKey], vb = b[state.etfSortKey];
    if (!hasVal(va)) return 1;
    if (!hasVal(vb)) return -1;
    if (typeof va === 'string') return va.localeCompare(vb) * state.etfSortDir;
    return (va - vb) * state.etfSortDir;
  });
  document.getElementById('shown-count').textContent = `当前显示 ${rows.length} 只 ETF`;
  const thead = document.getElementById('thead-row');
  thead.innerHTML = `<th onclick="sortEtfBy('ticker')">市场 / 代码</th><th onclick="sortEtfBy('name')">名称 / 跟踪指数</th><th onclick="sortEtfBy('regime_status')">铁律62状态</th><th class="num" onclick="sortEtfBy('price')">现价</th><th class="num" onclick="sortEtfBy('aum_b')">规模</th><th class="num" onclick="sortEtfBy('premium_pct')">折溢价%</th><th class="num" onclick="sortEtfBy('pe_ttm')">PE / 分位</th><th class="num" onclick="sortEtfBy('pb')">PB / 分位</th><th class="num" onclick="sortEtfBy('erp_pct')">ERP(pp)</th><th class="num" onclick="sortEtfBy('div_yield_pct')">股息%</th><th class="num" onclick="sortEtfBy('priority')">优先分</th><th>标签 / 淘汰主因（点击展开）</th>`;
  const tbody = document.getElementById('tbody');
  if (!rows.length) { tbody.innerHTML = '<tr><td colspan="12" class="empty">当前过滤条件下无匹配 ETF</td></tr>'; return; }
  const out = [];
  for (const r of rows) {
    const key = 'ETF:' + (r.market || 'CN') + ':' + r.ticker;
    const mktPill = r.market === 'US' ? '<span class="pill pill-blue">美股</span>' : '<span class="pill pill-red">A股</span>';
    const catPill = `<span class="pill ${r.passed ? 'pill-gray' : 'pill-red'}">${esc(r.category_label)}</span>`;
    const regBadge = regPill(r.regime_status);
    const premStr = !hasVal(r.premium_pct) ? '—' : (r.premium_pct >= 0 ? '+' : '') + Number(r.premium_pct).toFixed(2) + '%';
    const peStr = hasVal(r.pe_ttm) ? (hasVal(r.pe_pct) ? `${Number(r.pe_ttm).toFixed(1)}x / ${fmt(r.pe_pct, '%', 0)}` : `${Number(r.pe_ttm).toFixed(1)}x`) : '—';
    const pbStr = hasVal(r.pb) ? (hasVal(r.pb_pct) ? `${Number(r.pb).toFixed(2)}x / ${fmt(r.pb_pct, '%', 0)}` : `${Number(r.pb).toFixed(2)}x`) : '—';
    const aumStr = r.aum_b !== null && r.aum_b !== undefined ? `${Number(r.aum_b).toFixed(1)}${r.market === 'US' ? 'B' : '亿'}` : '—';
    const preview = r.passed
      ? `<div class="tag-wrap">${(r.tags || []).slice(0, 4).map(t => `<span class="pill pill-gray" style="margin:0">${esc(t)}</span>`).join('')}</div>`
      : esc((r.reasons || []).slice(0, 2).join('；'));
    out.push(`<tr class="row-main" onclick="toggleRow('${esc(key)}')">
      <td class="col-code">${mktPill}${catPill}<b>${esc(r.ticker)}</b></td>
      <td class="col-name">${esc(r.name)}<div class="sub-val">${esc(r.track_index)}${r.is_t0 ? ' · T+0' : ''}</div></td>
      <td class="col-pill">${regBadge}</td>
      <td class="num">${fmt(r.price, '', r.market === 'US' ? 2 : 3)}</td>
      <td class="num">${aumStr}</td>
      <td class="num">${premStr}</td>
      <td class="num">${peStr}</td>
      <td class="num">${pbStr}</td>
      <td class="num">${fmt(r.erp_pct, '', 1)}</td>
      <td class="num">${fmt(r.div_yield_pct, '%', 2)}</td>
      <td class="num"><b>${r.passed ? fmt(r.priority, '', 1) : '—'}</b></td>
      <td class="col-tags">${preview}</td>
    </tr>`);
    if (state.openKey === key) out.push(renderEtfDetail(r));
  }
  tbody.innerHTML = out.join('');
}

const STOCK_THEAD = `<th onclick="sortBy('ticker')">代码</th><th onclick="sortBy('name')">名称 / 行业模型</th><th onclick="sortBy('action_quadrant')">策略象限 / 形态</th><th onclick="sortBy('event_status')">事件排雷</th><th class="num" onclick="sortBy('price')">现价</th><th class="num" onclick="sortBy('pe_effective')">有效/预测PE</th><th class="num" onclick="sortBy('pb_or_ffo')">PB / P-FFO</th><th class="num" onclick="sortBy('cap_return')">ROIC/ROE</th><th class="num" onclick="sortBy('rev_cagr3_pct')">3Y营收CAGR</th><th class="num" onclick="sortBy('cash_yield')">FCF/FFO%</th><th class="num" onclick="sortBy('div_yield_pct')">股息率</th><th class="num" onclick="sortBy('fundamental_score')">基本面分</th><th class="num" onclick="sortBy('timing_score')">时机分</th><th>归因标签 / 淘汰主因（点击行展开）</th>`;

function render() {
  const isEtf = state.tab === 'etf';
  document.getElementById('f-market').style.display = '';
  document.getElementById('f-bucket').style.display = isEtf ? 'none' : '';
  document.getElementById('f-event').style.display = isEtf ? 'none' : '';
  document.getElementById('f-audit').style.display = isEtf ? 'none' : '';
  document.getElementById('f-etf-cat').style.display = isEtf ? '' : 'none';
  document.getElementById('f-etf-mode').style.display = isEtf ? '' : 'none';
  if (isEtf) { renderEtfTab(); return; }
  document.getElementById('thead-row').innerHTML = STOCK_THEAD;
  const rows = currentRows();
  const tbody = document.getElementById('tbody');
  document.getElementById('shown-count').textContent = `当前显示 ${rows.length} 只`;
  if (!rows.length) {
    tbody.innerHTML = '<tr><td colspan="14" class="empty">当前过滤条件下无匹配标的</td></tr>';
    return;
  }
  const html = [];
  for (const r of rows) {
    const key = r.market + ':' + r.ticker;
    const mktBadge = r.market === 'CN' ? '<span class="pill pill-red">A股</span>' : '<span class="pill pill-blue">美股</span>';
    const tags = `<div class="tag-wrap">${(r.attribution_tags || []).slice(0, 4).map(t => `<span class="pill pill-gray" style="margin:0">${esc(t)}</span>`).join('')}</div>`;
    const reasonPreview = (state.tab === 'rejected' || state.tab === 'pending')
      ? esc([...new Set([...r.garp_reasons, ...r.value_reasons])].slice(0, 2).join('；'))
      : tags;
    const prio = state.tab === 'value' ? r.value_priority : (state.tab === 'garp' ? r.garp_priority : r.fundamental_score);
    const pePair = hasVal(r.pe_fwd) ? `<div>${fmt(r.pe_effective, 'x', 1)}</div><div class="sub-val">预 ${fmt(r.pe_fwd, 'x', 1)}</div>` : fmt(r.pe_effective, 'x', 1);
    const pbOrFfo = hasVal(r.p_ffo) ? `<div><b>${fmt(r.p_ffo, 'x', 1)}</b></div><div class="sub-val">P/FFO</div>` : fmt(r.pb, 'x', 2);
    const cashY = hasVal(r.ffo_yield_pct) ? `<div>${fmt(r.ffo_yield_pct, '%', 1)}</div><div class="sub-val">FFO</div>` : fmt(r.fcf_yield_pct, '%', 1);
    const tCol = (r.timing_score >= 65) ? 'var(--green)' : ((r.timing_score >= 45) ? 'var(--amber)' : 'var(--muted)');
    html.push(`<tr class="row-main" onclick="toggleRow('${esc(key)}')">
      <td class="col-code">${mktBadge}<b>${esc(r.ticker)}</b></td>
      <td class="col-name">${esc(r.name)}<div class="sub-val">${esc(r.sector)} · ${modelCn(r.valuation_model, r.sector_bucket)}</div></td>
      <td class="col-pill">${quadPill(r)}</td>
      <td class="col-pill">${eventPill(r.event_status, r.event_flags)}</td>
      <td class="num">${fmt(r.price, '', 2)}</td>
      <td class="num">${pePair}</td>
      <td class="num">${pbOrFfo}</td>
      <td class="num">${fmt(r.roic_pct ?? r.roe_pct, '%', 1)}</td>
      <td class="num">${fmt(r.rev_cagr3_pct, '%', 1)}</td>
      <td class="num">${cashY}</td>
      <td class="num">${fmt(r.div_yield_pct, '%', 2)}</td>
      <td class="num"><b>${(state.tab === 'rejected' || state.tab === 'pending') ? '—' : fmt(prio, '', 1)}</b></td>
      <td class="num" style="color:${tCol};font-weight:700">${fmt(r.timing_score, '', 1)}</td>
      <td class="col-tags">${reasonPreview}</td>
    </tr>`);
    if (state.openKey === key) html.push(renderDetail(r));
  }
  tbody.innerHTML = html.join('');
}

function toggleRow(key) { state.openKey = (state.openKey === key ? null : key); render(); }
function setTab(tab) {
  state.tab = tab; state.openKey = null;
  if (tab === 'etf' && state.regime.startsWith('Q:')) {
    state.regime = 'ALL';
    const sel = document.getElementById('f-regime');
    if (sel) sel.value = 'ALL';
  }
  document.querySelectorAll('.tab').forEach(b => b.classList.toggle('active', b.dataset.tab === tab));
  render();
}
function sortBy(key) {
  if (state.sortKey === key) state.sortDir *= -1;
  else { state.sortKey = key; state.sortDir = (key === 'pe_effective' || key === 'pb_or_ffo' || key === 'pb') ? 1 : -1; }
  render();
}
function sortEtfBy(key) {
  if (state.etfSortKey === key) state.etfSortDir *= -1;
  else { state.etfSortKey = key; state.etfSortDir = (key === 'pe_ttm' || key === 'pb' || key === 'premium_pct') ? 1 : -1; }
  render();
}
document.addEventListener('DOMContentLoaded', () => {
  document.getElementById('f-market').onchange = e => { state.market = e.target.value; render(); };
  document.getElementById('f-regime').onchange = e => { state.regime = e.target.value; render(); };
  document.getElementById('f-bucket').onchange = e => { state.bucket = e.target.value; render(); };
  document.getElementById('f-event').onchange = e => { state.eventF = e.target.value; render(); };
  document.getElementById('f-audit').onchange = e => { state.audit = e.target.value; render(); };
  document.getElementById('f-etf-cat').onchange = e => { state.etfCat = e.target.value; render(); };
  document.getElementById('f-etf-mode').onchange = e => { state.etfMode = e.target.value; render(); };
  document.getElementById('f-q').oninput = e => { state.q = e.target.value; render(); };
  document.querySelectorAll('.tab').forEach(b => b.classList.toggle('active', b.dataset.tab === state.tab));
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
        "pending": [r.to_dict() for r in output.pending_rows],
        "etf": [r.to_dict() for r in output.etf_rows],
        "etf_rejected": [r.to_dict() for r in output.etf_rejected_rows],
    }
    survivors_unique = {
        (r.market, r.ticker): r for r in (*output.garp_rows, *output.value_rows)
    }
    n_bull = sum(1 for r in survivors_unique.values() if r.regime_status == "ALLOW_BULL")
    n_etf_total = len(output.etf_rows) + len(output.etf_rejected_rows)
    etf_kpi = (
        f'<div class="kpi"><div class="kpi-label">🧺 中美 ETF 精选</div>'
        f'<div class="kpi-val" style="color:var(--accent)">{len(output.etf_rows)}</div>'
        f'<div class="kpi-sub">扫描 {n_etf_total} 只 · 淘汰 {len(output.etf_rejected_rows)} 只（A股/跨境+美股）</div></div>'
        if n_etf_total else ""
    )
    etf_tab_btn = (
        f'<button class="tab" data-tab="etf" onclick="setTab(\'etf\')">🧺 中美 ETF ({len(output.etf_rows)}/{n_etf_total})</button>'
        if n_etf_total else ""
    )
    cn_rf = f"{output.cn_rf_yield_pct:.3f}%" if output.cn_rf_yield_pct is not None else "缺失"
    us_rf = f"{output.us_rf_yield_pct:.3f}%" if output.us_rf_yield_pct is not None else "缺失"
    now_str = _clock.now(_clock.CN_TZ).strftime("%Y-%m-%d %H:%M CST")
    notes_html = "".join(f" · {html.escape(n)}" for n in output.notes)
    js_body = _DASHBOARD_JS.replace("__PAYLOAD_JSON__", _safe_json_for_script(payload))
    univ_total = output.universe_size or output.total_scanned
    fail_cnt = len(output.failed_records)
    fail_banner = ""
    if fail_cnt:
        sample = "、".join(
            f"{html.escape(str(x.get('ticker', '')))}({html.escape(str(x.get('reason', ''))[:24])})"
            for x in output.failed_records[:8]
        )
        more = f" 等共 {fail_cnt} 只" if fail_cnt > 8 else ""
        fail_banner = f'<div class="caveat" style="background:var(--red-bg);margin-top:0.5rem;">⚠️ 取数失败未入池（{fail_cnt} 只）：{sample}{more}</div>'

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
    {fail_banner}
  </div>
  <div class="kpis">
    <div class="kpi"><div class="kpi-label">候选池 / 快照 / 深度审计</div><div class="kpi-val">{univ_total} → {output.deep_audited_count}</div><div class="kpi-sub">全池快照 {output.total_scanned} · 取数失败 {fail_cnt} · 市场：{html.escape(", ".join(output.markets) or "—")}</div></div>
    <div class="kpi"><div class="kpi-label">🚀 GARP 成长低估通过</div><div class="kpi-val" style="color:var(--accent)">{len(output.garp_rows)}</div><div class="kpi-sub">仅非周期 · 3年CAGR+质量+双锚低估</div></div>
    <div class="kpi"><div class="kpi-label">💰 高息深价值通过</div><div class="kpi-val" style="color:var(--green)">{len(output.value_rows)}</div><div class="kpi-sub">高股息/高FCF · 严防周期顶点陷阱</div></div>
    <div class="kpi"><div class="kpi-label">🟢 铁律 62 右侧确认</div><div class="kpi-val" style="color:var(--green)">{n_bull}</div><div class="kpi-sub">去重幸存 {len(survivors_unique)} 只中趋势达标</div></div>
    {etf_kpi}
    <div class="kpi"><div class="kpi-label">🛡️ 排雷淘汰（真红线）</div><div class="kpi-val" style="color:var(--red)">{len(output.rejected_rows)}</div><div class="kpi-sub">逐只列明命中的红线 · 另有待深检快照 {len(output.pending_rows)} 只</div></div>
  </div>
  <div class="toolbar">
    <div class="tabs">
      <button class="tab active" data-tab="garp" onclick="setTab('garp')">🚀 GARP 稳健成长低估 ({len(output.garp_rows)})</button>
      <button class="tab" data-tab="value" onclick="setTab('value')">💰 高息深价值现金奶牛 ({len(output.value_rows)})</button>
      {etf_tab_btn}
      <button class="tab" data-tab="rejected" onclick="setTab('rejected')">🛡️ 排雷淘汰审计 ({len(output.rejected_rows)})</button>
      <button class="tab" data-tab="pending" onclick="setTab('pending')">⏳ 待深检快照 ({len(output.pending_rows)})</button>
    </div>
    <div class="filters">
      <select id="f-market"><option value="ALL">全部市场</option><option value="CN">仅 A 股</option><option value="US">仅美股</option></select>
      <select id="f-regime"><option value="ALL">全部象限/形态</option><option value="Q:⭐ 优先建仓">⭐ 优先建仓</option><option value="Q:🟡 右侧警示复核">🟡 右侧警示复核</option><option value="Q:⏳ 优质等回踩">⏳ 优质等回踩</option><option value="Q:👀 优质等右侧">👀 优质等右侧</option><option value="ALLOW_BULL">🟢 右侧确认</option><option value="OVERHEAT">🟠 右侧过热</option><option value="WATCH_LEFT">🟡 左侧观察</option></select>
      <select id="f-bucket"><option value="ALL">全部行业模型</option><option value="core">非周期</option><option value="bank">银行(PB-ROE)</option><option value="insurance">保险</option><option value="fin_other">多元金融</option><option value="cyclical">强周期</option><option value="reit">REIT(P/FFO)</option></select>
      <select id="f-event"><option value="ALL">全部事件状态</option><option value="CLEAR">🛡️ 事件清白</option><option value="YELLOW">🟡 事件警示</option><option value="RED">🔴 事件红牌</option></select>
      <select id="f-audit"><option value="ALL">全部覆盖</option><option value="DEEP">仅已深检</option><option value="FAST">仅轻量快照</option></select>
      <select id="f-etf-cat" style="display:none"><option value="ALL">全部ETF分类</option><option value="broad">宽基指数</option><option value="dividend">红利/因子</option><option value="sector">行业主题</option><option value="crossborder">跨境QDII</option><option value="commodity_bond">商品/债券</option><option value="reit">REITs</option></select>
      <select id="f-etf-mode" style="display:none"><option value="PASS">仅看精选通过</option><option value="ALL">全部ETF(含淘汰)</option><option value="REJ">仅看ETF淘汰</option></select>
      <input id="f-q" type="search" placeholder="搜索代码 / 名称 / 行业 / 雷点...">
      <span id="shown-count" class="meta"></span>
    </div>
  </div>
  <div class="table-box">
    <table>
      <thead><tr id="thead-row">
        <th onclick="sortBy('ticker')">代码</th>
        <th onclick="sortBy('name')">名称 / 行业模型</th>
        <th onclick="sortBy('action_quadrant')">策略象限 / 形态</th>
        <th onclick="sortBy('event_status')">事件排雷</th>
        <th class="num" onclick="sortBy('price')">现价</th>
        <th class="num" onclick="sortBy('pe_effective')">有效/预测PE</th>
        <th class="num" onclick="sortBy('pb_or_ffo')">PB / P-FFO</th>
        <th class="num" onclick="sortBy('cap_return')">ROIC/ROE</th>
        <th class="num" onclick="sortBy('rev_cagr3_pct')">3Y营收CAGR</th>
        <th class="num" onclick="sortBy('cash_yield')">FCF/FFO%</th>
        <th class="num" onclick="sortBy('div_yield_pct')">股息率</th>
        <th class="num" onclick="sortBy('fundamental_score')">基本面分</th>
        <th class="num" onclick="sortBy('timing_score')">时机分</th>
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
    "市场", "代码", "名称", "行业", "赛道分类", "独立估值模型", "通过赛道", "策略象限", "铁律62状态",
    "事件排雷状态", "事件核验来源", "事件排雷明细",
    "是否深检", "数据覆盖度",
    "现价", "市值(亿CNY/十亿USD)", "有效PE", "PE_TTM", "正常化或扣非PE", "预测PE(NTM)", "一致预期EPS增速%", "覆盖机构数",
    "相对行业PE%", "PE对比基准", "PB", "5年PB分位%", "PB-ROE合理PB", "PB-ROE折溢价%",
    "ROE%", "ROIC%", "毛利率%", "净利率%",
    "F-Score", "OCF/净利", "FCF收益率%", "扣SBC_FCF收益率%", "3Y_FCF正年数",
    "股息率%", "股息利差pp", "股东总回报%", "3Y股本年变%", "3年营收CAGR%",
    "3年净利CAGR%", "资产负债率%", "利息覆盖x",
    "银行不良率%", "银行拨备覆盖%", "银行资本充足率%",
    "险企偿付能力%", "险企NBV同比%", "险企赔付率%",
    "REIT_P/FFO", "REIT_FFO收益率%", "REIT股息/FFO%",
    "归母/扣非", "距52周高%", "基本面分", "时机分",
    "归因标签", "软警示", "淘汰原因", "12角色深研命令",
]


def _row_to_csv(r: EvaluationRow, track_label: str) -> list[object]:
    f_score = r.fundamental_score if (r.garp_passed or r.value_passed) else ""
    reasons = (
        ""
        if (r.garp_passed or r.value_passed)
        else "；".join(dict.fromkeys([*r.garp_reasons, *r.value_reasons]))
    )
    f_str = f"{r.f_score}/{r.f_score_max}" if (r.f_score is not None and r.f_score_max) else ""
    pe_bench = "同行业中位数" if r.is_sector_peer else "全市场兜底"
    ev_cn = {"CLEAR": "清白", "YELLOW": "警示", "RED": "红牌", "UNCHECKED": "未核"}.get(r.event_status, r.event_status)
    ev_src = f"{'+'.join(r.event_sources)}({r.event_checked_count}条)" if r.event_sources else ""
    return [
        r.market, r.ticker, r.name, r.sector, r.sector_bucket, r.valuation_model, track_label, r.action_quadrant, r.regime_label,
        ev_cn, ev_src, "；".join(r.event_flags),
        "是" if r.deep_audited else "否", r.data_coverage,
        r.price, r.market_cap_b, r.pe_effective, r.pe_ttm, r.pe_norm, r.pe_fwd, r.fwd_eps_growth_pct, r.analyst_count,
        r.vs_sector_pe_pct, pe_bench, r.pb, r.pb_pct_5y, r.fair_pb, r.pb_roe_discount_pct,
        r.roe_pct, r.roic_pct, r.gross_margin_pct, r.net_margin_pct,
        f_str, r.ocf_ni_ratio, r.fcf_yield_pct, r.fcf_ex_sbc_yield_pct, r.fcf_pos_years_3y,
        r.div_yield_pct, r.div_spread_pct, r.shareholder_yield_pct, r.share_dilution_3y_pct, r.rev_cagr3_pct,
        r.ni_cagr3_pct, r.debt_assets_pct, r.interest_coverage,
        r.npl_ratio_pct, r.provision_coverage_pct, r.capital_adequacy_pct,
        r.solvency_ratio_pct, r.nbv_yoy_pct, r.ins_loss_ratio_pct,
        r.p_ffo, r.ffo_yield_pct, r.div_to_ffo_pct,
        r.np_to_cut_ratio, r.drawdown_52w_pct, f_score, r.timing_score,
        "、".join(r.attribution_tags), "；".join(r.warnings), reasons, r.deep_dive_cmd,
    ]


_ETF_CSV_HEADERS = [
    "市场", "代码", "名称", "分类", "跟踪指数/类别", "T+0", "状态", "铁律62状态",
    "现价", "规模(亿CNY/十亿USD)", "日均成交(百万)", "折溢价%", "综合费率%",
    "PE_TTM", "PE分位%", "PB", "PB分位%", "ERP(pp)", "股息率%", "股息利差pp",
    "3Y最大回撤%", "距52周高%", "20日涨跌%", "年内涨跌%", "研究优先分",
    "配置标签", "软警示", "淘汰原因", "12角色深研命令",
]


def _etf_row_to_csv(r) -> list[object]:
    return [
        getattr(r, "market", "CN"), r.ticker, r.name, r.category_label, r.track_index,
        "是" if r.is_t0 else "否",
        "精选通过" if r.passed else "排雷淘汰", r.regime_label,
        r.price, r.aum_b, r.avg_turnover_m, r.premium_pct, r.total_fee_pct,
        r.pe_ttm, r.pe_pct, r.pb, r.pb_pct, r.erp_pct, r.div_yield_pct, r.div_spread_pct,
        r.max_dd_3y_pct, r.drawdown_52w_pct, r.ret_20d_pct, r.ret_ytd_pct,
        r.priority if r.passed else "",
        "、".join(r.tags), "；".join(r.warnings), "；".join(r.reasons), r.deep_dive_cmd,
    ]


def export_radar_csvs(output: RadarOutput, out_dir: Path, stem: str) -> dict[str, Path]:
    """以 `utf-8-sig` 导出候选清单、淘汰审计清单与（如有）ETF 清单（Excel 零乱码，纯 LF 换行）。"""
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
        for r in output.pending_rows:
            w.writerow(_row_to_csv(r, "待深检(未达配额)"))

    paths = {"candidates_csv": cand_path, "rejected_csv": rej_path}
    all_etfs = [*output.etf_rows, *output.etf_rejected_rows]
    if all_etfs:
        etf_path = out_dir / f"{stem}_etfs.csv"
        with etf_path.open("w", encoding="utf-8-sig", newline="\n") as fh:
            w = csv.writer(fh, lineterminator="\n")
            w.writerow(_ETF_CSV_HEADERS)
            for er in all_etfs:
                w.writerow(_etf_row_to_csv(er))
        paths["etfs_csv"] = etf_path
    return paths
