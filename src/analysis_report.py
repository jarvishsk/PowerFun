"""跑步深度分析报告生成器"""

import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Optional

from jinja2 import Template, Environment, BaseLoader

from src.config import ZONE_COLORS as _ZONE_COLORS
from src.utils import load_version, format_pace_chinese

logger = logging.getLogger("PowerFun.analysis_report")


# 创建共享 Environment
_env = Environment(loader=BaseLoader())

# ============================================================
# 自定义过滤器和全局函数
# ============================================================

def trend_class(diff: float) -> str:
    if diff < 0: return 'down'
    elif diff > 0: return 'up'
    return 'flat'

def signed(val: float) -> str:
    return f"+{val:.0f}" if val > 0 else f"{val:.0f}"

def markdown_to_html(md_text: str) -> str:
    """转换标题、加粗、列表、分割线及标准 pipe table，并保留 XSS 过滤。"""
    if not md_text:
        return ""
    # XSS 过滤（沿用既有边界；固定表格不走模型输入）。
    md_text = re.sub(r'<script[^>]*>.*?</script>', '', md_text, flags=re.DOTALL | re.IGNORECASE)
    md_text = re.sub(r'<iframe[^>]*>', '', md_text, flags=re.IGNORECASE)
    md_text = re.sub(r'\bon\w+\s*=', '', md_text, flags=re.IGNORECASE)

    def inline(text):
        # 冒号前缀（段落/列表项的标签，如「短期（近 60 天）：」）自动加粗，
        # 由 .llm-report strong 样式与小标题同色同字重。
        # 仅限行首到第一个中文冒号、前缀 ≤50 字符且不含句读，避免误伤普通句子（2026-12-03）。
        # 行首（含编号）已显式 ** 加粗的整体跳过，防止编号回溯造成嵌套错误。
        if not re.match(r'^(\d+\.\s+)?\*\*', text):
            text = re.sub(r'^(\d+\.\s+)?([^：\n，。；！？*]{2,50})：',
                          lambda m: (m.group(1) or '') + '**' + m.group(2) + '**：', text)
        return re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', text)

    def cells(line):
        return [cell.strip() for cell in line.strip().strip('|').split('|')]

    def is_separator(line):
        parts = cells(line)
        return bool(parts) and all(re.fullmatch(r':?-{3,}:?', part.replace(' ', ''))
                                   for part in parts)

    lines = md_text.split('\n')
    result = []
    in_list = False

    def close_list():
        nonlocal in_list
        if in_list:
            result.append('</ul>')
            in_list = False

    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        if not stripped:
            close_list()
            i += 1
            continue
        # 标准表格：表头 + 分隔行；单元格内加粗按普通行内语法处理。
        if '|' in stripped and i + 1 < len(lines) and is_separator(lines[i + 1]):
            close_list()
            headers = cells(stripped)
            result.append('<table><thead><tr>'
                          + ''.join(f'<th>{inline(cell)}</th>' for cell in headers)
                          + '</tr></thead><tbody>')
            i += 2
            while i < len(lines) and '|' in lines[i] and lines[i].strip():
                values = cells(lines[i])
                values += [''] * (len(headers) - len(values))
                result.append('<tr>' + ''.join(f'<td>{inline(cell)}</td>'
                                               for cell in values[:len(headers)]) + '</tr>')
                i += 1
            result.append('</tbody></table>')
            continue
        if stripped == '---':
            close_list()
            result.append('<hr>')
        else:
            heading = re.match(r'^(#{2,3})\s+(.+)$', stripped)
            list_match = re.match(r'^[\*\-]\s+(.+)$', stripped)
            if heading:
                close_list()
                level = len(heading.group(1))
                result.append(f'<h{level}>{inline(heading.group(2))}</h{level}>')
            elif list_match:
                if not in_list:
                    result.append('<ul>')
                    in_list = True
                result.append(f'<li>{inline(list_match.group(1))}</li>')
            else:
                close_list()
                result.append(f'<p>{inline(stripped)}</p>')
        i += 1

    close_list()
    return '\n'.join(result)

def truncate_text(text, max_len):
    return text[:max_len] if text else ''

def format_pace(secs):
    return format_pace_chinese(secs)

def fmt2(val):
    """格式化数字为保留两位小数，0 也显示（如 0.40）"""
    try:
        return f"{float(val):.2f}"
    except (ValueError, TypeError):
        return str(val)

# 注册所有过滤器和全局函数
_env.filters['trend_class'] = trend_class
_env.filters['signed'] = signed
_env.filters['markdown_to_html'] = markdown_to_html
_env.filters['truncate_text'] = truncate_text
_env.filters['format_pace'] = format_pace
_env.filters['fmt2'] = fmt2
_env.globals['trend_class'] = trend_class

# HTML 模板
ANALYSIS_HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>跑步深度分析 - {{ date }} {{ category_name }}</title>
    <style>
        * { margin: 0; padding: 0; box-sizing: border-box; }
        body { font-family: -apple-system, 'PingFang SC', 'Microsoft YaHei', sans-serif; background: #f5f5f5; color: #333; line-height: 1.6; }
        .container { max-width: 800px; margin: 0 auto; padding: 24px 16px; }
        .header { background: linear-gradient(135deg, #667eea 0%, #764ba2 100%); color: white; padding: 32px 24px; border-radius: 16px; margin-bottom: 24px; text-align: center; }
        .header h1 { font-size: 24px; margin-bottom: 8px; }
        .header .meta { font-size: 14px; opacity: 0.9; }
        .section { background: white; border-radius: 12px; padding: 24px; margin-bottom: 16px; box-shadow: 0 2px 8px rgba(0,0,0,0.06); }
        .section h2 { font-size: 18px; color: #667eea; margin-bottom: 16px; padding-bottom: 8px; border-bottom: 2px solid #f0f0f0; }
        .section h3 { font-size: 15px; color: #555; margin: 12px 0 8px; }
        .stat-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr)); gap: 12px; margin-bottom: 16px; }
        .stat-card { background: #f8f9fa; border-radius: 8px; padding: 12px; text-align: center; }
        .stat-card .value { font-size: 24px; font-weight: 600; color: #667eea; }
        .stat-card .label { font-size: 12px; color: #888; margin-top: 4px; }
        .zone-bar { display: flex; height: 24px; border-radius: 12px; overflow: hidden; margin: 8px 0; }
        .zone-bar div { display: flex; align-items: center; justify-content: center; font-size: 11px; color: white; font-weight: 500; }
        .eval-badge { display: inline-block; padding: 2px 10px; border-radius: 12px; font-size: 12px; font-weight: 500; }
        .eval-excellent { background: #d4edda; color: #155724; }
        .eval-good { background: #cce5ff; color: #004085; }
        .eval-normal { background: #fff3cd; color: #856404; }
        .eval-poor { background: #f8d7da; color: #721c24; }
        .eval-missing { background: #e9ecef; color: #999999; }
        .trend-up { color: #28a745; }
        .trend-down { color: #dc3545; }
        .trend-flat { color: #6c757d; }
        .finding { padding: 8px 12px; background: #f0f4ff; border-left: 3px solid #667eea; border-radius: 4px; margin: 8px 0; }
        .llm-report { background: #fafafa; border-radius: 8px; padding: 20px; line-height: 1.8; font-size: 16px; }
        .llm-report h2 { color: #8B0000; margin: 18px 0 10px; font-size: 18px; font-weight: 700; }
        .llm-report h3 { color: #8B0000; margin: 16px 0 8px; font-size: 16px; font-weight: 600; }
        .llm-report strong, .llm-report p > strong:only-child { color: #8B0000; font-weight: 600; font-size: inherit; }
        .llm-report h2:first-child { margin-top: 0; }
        .llm-report h3:first-child { margin-top: 0; }
        .llm-report ul { margin: 8px 0 8px 20px; padding: 0; list-style: disc; }
        .llm-report li { margin: 4px 0; }
        .llm-report hr { border: none; border-top: 1px solid #e0e0e0; margin: 16px 0; }
        .llm-report p { margin: 8px 0; }
        .footer { text-align: center; padding: 16px; font-size: 12px; color: #999; }
        /* 状态与趋势区块 */
        .status-row { display: flex; justify-content: space-between; align-items: center; padding: 8px 0; border-bottom: 1px solid #eee; }
        .status-row:last-child { border-bottom: none; }
        .status-label { font-size: 13px; color: #666; }
        .status-value { font-size: 14px; font-weight: 500; color: #333; }
        @media print { body { background: white; } .section { box-shadow: none; border: 1px solid #eee; } }
    </style>
    <script src="../assets/plotly-2.27.0.min.js"></script>
</head>
<body>
<div class="container">
    <div class="header">
        <h1>🏃 深度分析报告</h1>
        <div class="meta">{{ date }} | {{ category_name }} | {{ distance_km }}km | {{ duration_min }}分钟</div>
        {% if focus_link_html %}{{ focus_link_html|safe }}{% endif %}
    </div>

    <div class="section">
        <h2>📊 本次跑步总结</h2>
        <p>主训练区间：<strong>{{ dominant_zone }}</strong>（占比 {{ zone_pct.get(dominant_zone, 0)|int }}%）</p>
        {% if brief_summary %}
        <p style="margin-top:12px;color:#555;font-size:14px;line-height:1.8;">{{ brief_summary|markdown_to_html|truncate_text(500) }}</p>
        {% endif %}
        <div class="zone-bar">
            {% for zone in ['Z1-有氧基础', 'Z2-有氧耐力', 'Z3-乳酸阈值', 'Z4-无氧耐力', 'Z5-最大强度'] %}
            {% if zone_pct.get(zone, 0) > 0 %}
            <div style="width: {{ zone_pct.get(zone, 0)|int }}%; background: {{ zone_colors.get(zone, '#999') }};">{{ zone_pct.get(zone, 0)|int }}%</div>
            {% endif %}
            {% endfor %}
        </div>
        <div class="stat-grid">
            <div class="stat-card"><div class="value">{{ avg_hr }}</div><div class="label">平均心率</div></div>
            <div class="stat-card"><div class="value">{{ max_hr }}</div><div class="label">最大心率</div></div>
            <div class="stat-card"><div class="value">{{ avg_power }}</div><div class="label">平均功率</div></div>
            <div class="stat-card"><div class="value">{{ cadence }}</div><div class="label">步频</div></div>
        </div>
    </div>

    <div class="section">
        <h2>💪 强度与负荷</h2>
        <h3>心率分布</h3>
        {% for zone_key, zone_info in hr_zone_ranges.items() %}
        {% if hr_zone_pct.get(zone_key, 0) > 0 %}
        <div style="display:flex;justify-content:space-between;padding:4px 8px;border-radius:4px;
            background:{{ zone_colors.get(zone_key + '-' + zone_info.label, '#999') }};color:white;margin:2px 0;">
            <span>{{ zone_key }}-{{ zone_info.label }}（{{ zone_info.min_hr }}-{{ zone_info.max_hr }} bpm）</span>
            <span>{{ hr_zone_pct.get(zone_key, 0)|int }}%</span>
        </div>
        {% endif %}
        {% endfor %}
        <h3>功率与训练效果</h3>
        <div class="stat-grid">
            <div class="stat-card"><div class="value">{{ avg_power }}</div><div class="label">平均功率 (W)</div></div>
            <div class="stat-card"><div class="value">{{ max_power }}</div><div class="label">最大功率 (W)</div></div>
            <div class="stat-card"><div class="value">{{ aerobic_te }}</div><div class="label">有氧 TE</div></div>
            <div class="stat-card"><div class="value">{{ anaerobic_te }}</div><div class="label">无氧 TE</div></div>
        </div>
        <p>本次卡路里总消耗：{{ total_calories }}kcal = {{ calories }} kcal（运动）+ {{ bmr_calories }} kcal（基础代谢）</p>
    </div>

    <div class="section">
        <h2>👟 效率与技术</h2>
        <div class="stat-grid">
            <div class="stat-card"><div class="value">{{ cadence }}</div><div class="label">步频 (spm)</div></div>
            <div class="stat-card"><div class="value">{{ stride_length }}<span style="font-size:14px">cm</span></div><div class="label">步幅</div></div>
            <div class="stat-card"><div class="value">{{ vertical_ratio }}%</div><div class="label">垂直振幅比</div></div>
            <div class="stat-card"><div class="value">{{ ground_contact }}</div><div class="label">触地时间 (ms)</div></div>
        </div>
        <!-- 横排评价（居中） -->
        <div style="display:flex;gap:16px;margin:12px 0;flex-wrap:wrap;justify-content:center;">
            <span>步频：<span class="eval-badge eval-{{ cadence_eval_class }}">{{ cadence_eval }}</span></span>
            <span>垂直振幅比：<span class="eval-badge eval-{{ vr_eval_class }}">{{ vr_eval }}</span></span>
            <span>触地时间：<span class="eval-badge eval-{{ gct_eval_class }}">{{ gct_eval }}</span></span>
        </div>
        <!-- 参考标准（断行） -->
        <p style="color:#999;font-size:12px;margin-top:8px;">
        <strong>参考标准</strong><br>
        <strong>步频</strong>：优秀≥180 良好170-179 一般160-169 偏低<160（spm）<br>
        <strong>垂直振幅比</strong>：优秀≤6.3% 良好6.4-8.0% 一般8.1-10.0% 偏高>10.0%<br>
        <strong>触地时间</strong>：优秀≤210 良好211-240 一般241-270 偏长>270（ms）
        </p>
    </div>

    {% if lap_pace_chart_html or lap_hr_chart_html %}
    <div class="section">
        <h2>📊 每公里配速</h2>
        {% if lap_baseline_note %}<p style="color:#999;font-size:12px;margin:-2px 0 10px;">对比前 {{ lap_sample_size }} 次同类型跑步（{{ lap_baseline_note }}）</p>{% endif %}
        {% if lap_sample_size > 0 and not lap_median_available %}
        <p style="color:#999;font-size:12px;margin:-2px 0 10px;">历史中位线需每公里至少 5 个有效样本；本次各公里样本不足，仅展示本次曲线。</p>
        {% elif lap_partial_median %}
        <p style="color:#999;font-size:12px;margin:-2px 0 10px;">部分公里历史样本不足 5 个，中位线/区间仅在有足够样本的公里显示。</p>
        {% endif %}
        <div id="lap-pace-chart" style="border-radius:8px;overflow:hidden;"></div>

    </div>
    {% if lap_pace_chart_html %}
    <script>
    (function(){
        try {
            var data = {{ lap_pace_chart_html | safe }};
            if (data && data.data && data.data.length > 0) {
                Plotly.newPlot('lap-pace-chart', data.data, data.layout, {responsive: true});
            }
        } catch(e) { console.error('lap pace chart render error:', e); }
    })();
    </script>
    {% endif %}

    {% if lap_hr_chart_html %}
    <div class="section">
        <h2>📊 每公里心率</h2>
        <div id="lap-hr-chart" style="border-radius:8px;overflow:hidden;"></div>
    </div>
    <script>
    (function(){
        try {
            var data = {{ lap_hr_chart_html | safe }};
            if (data && data.data && data.data.length > 0) {
                Plotly.newPlot('lap-hr-chart', data.data, data.layout, {responsive: true});
            }
        } catch(e) { console.error('lap hr chart render error:', e); }
    })();
    </script>
    {% endif %}
    {% endif %}
    
    {% if pa_hr %}
    <div class="section">
        <h2>🔄 有氧解耦分析（Pa:Hr）{% if pa_hr_scope_label %}<span style="font-size:12px;color:#999;font-weight:normal;">（{{ pa_hr_scope_label }}）</span>{% endif %}</h2>
        <style>
        .pa-hr-row {
            display: flex;
            align-items: center;
            padding: 8px 0;
            border-bottom: 1px solid #f0f0f0;
        }
        .pa-hr-row:last-child { border-bottom: none; }
        .pa-hr-label { flex: 0 0 100px; font-size: 14px; color: #555; }
        .pa-hr-values { flex: 1; text-align: center; font-size: 14px; }
        .pa-hr-trend { flex: 0 0 120px; text-align: right; }
        .pa-hr-badge { 
            display: inline-block;
            background: #dc3545;
            color: white;
            padding: 2px 8px;
            border-radius: 4px;
            font-weight: bold;
            font-size: 12px;
            margin: 0 6px;
        }
        .pa-hr-header { font-size: 12px; color: #999; }
        </style>
        
        <!-- 列标题 -->
        <div class="pa-hr-row" style="border-bottom: 2px solid #e0e0e0;">
            <div class="pa-hr-label"></div>
            <div class="pa-hr-values"><span class="pa-hr-header">前半程</span> <span class="pa-hr-badge">VS</span> <span class="pa-hr-header">后半程</span></div>
            <div class="pa-hr-trend"></div>
        </div>
        
        <!-- 配速 -->
        <div class="pa-hr-row">
            <div class="pa-hr-label">🏃 配速</div>
            <div class="pa-hr-values">{{ pa_hr.first_half_pace|format_pace }} <span class="pa-hr-badge">VS</span> {{ pa_hr.second_half_pace|format_pace }}</div>
            <div class="pa-hr-trend"><span class="trend-badge" style="background:{{ '#d4edda' if pa_hr.second_half_pace <= pa_hr.first_half_pace else '#f8d7da' }};color:{{ '#155724' if pa_hr.second_half_pace <= pa_hr.first_half_pace else '#721c24' }};">{{ '更快' if pa_hr.second_half_pace <= pa_hr.first_half_pace else '掉速' }}</span></div>
        </div>
        
        <!-- 心率 -->
        <div class="pa-hr-row">
            <div class="pa-hr-label">💓 心率</div>
            <div class="pa-hr-values">{{ pa_hr.first_half_hr|round(0)|int }} bpm <span class="pa-hr-badge">VS</span> {{ pa_hr.second_half_hr|round(0)|int }} bpm</div>
            <div class="pa-hr-trend"><span class="trend-badge" style="background:{{ '#e3f2fd' if (pa_hr.second_half_hr - pa_hr.first_half_hr) < 3 else ('#d4edda' if pa_hr.second_half_hr < pa_hr.first_half_hr else '#f8d7da') }};color:{{ '#17a2b8' if (pa_hr.second_half_hr - pa_hr.first_half_hr) < 3 else ('#155724' if pa_hr.second_half_hr < pa_hr.first_half_hr else '#721c24') }};">{{ '持平' if (pa_hr.second_half_hr - pa_hr.first_half_hr)|abs < 3 else ('更低' if pa_hr.second_half_hr < pa_hr.first_half_hr else '升高') }}</span></div>
        </div>
        
        <!-- 效率 -->
        <div class="pa-hr-row">
            <div class="pa-hr-label">⚡ 效率<span style="font-size:10px;color:#999;display:block;">(m/h)/bpm</span></div>
            <div class="pa-hr-values">{{ (pa_hr.first_half_speed * 3600 / pa_hr.first_half_hr)|fmt2 }} <span class="pa-hr-badge">VS</span> {{ (pa_hr.second_half_speed * 3600 / pa_hr.second_half_hr)|fmt2 }}</div>
            {% set eff_curr = pa_hr.second_half_speed * 3600 / pa_hr.second_half_hr %}
            {% set eff_first = pa_hr.first_half_speed * 3600 / pa_hr.first_half_hr %}
            {% set eff_diff = eff_curr - eff_first %}
            <div class="pa-hr-trend"><span class="trend-badge" style="background:{{ '#d4edda' if eff_curr >= eff_first else '#f8d7da' }};color:{{ '#155724' if eff_curr >= eff_first else '#721c24' }};">{{ '更好' if eff_diff > 2 else ('持平' if eff_diff >= -2 else '下降') }}</span></div>
        </div>
        
        <!-- Pa:Hr -->
        <div class="pa-hr-row">
            <div class="pa-hr-label">📊 Pa:Hr</div>
            <div class="pa-hr-values">{{ pa_hr.pa_hr_pct|round(1) }}% {{ pa_hr.verdict_emoji }}</div>
            <div class="pa-hr-trend"><span class="trend-badge" style="background:{{ '#d4edda' if pa_hr.verdict_class == 'excellent' else ('#cce5ff' if pa_hr.verdict_class == 'good' else ('#fff3cd' if pa_hr.verdict_class == 'warning' else '#f8d7da')) }};color:{{ '#155724' if pa_hr.verdict_class == 'excellent' else ('#004085' if pa_hr.verdict_class == 'good' else ('#856404' if pa_hr.verdict_class == 'warning' else '#721c24')) }};">{{ pa_hr.verdict }}</span></div>
        </div>
        
        <!-- 历史趋势图 -->
        <div id="pa-hr-trend-chart" style="border-radius:8px;overflow:hidden;margin-top:16px;"></div>

        {% if pa_hr_history %}
        <script>
        (function(){
            try {
                var data = {{ pa_hr_history | safe }};
                if (data && data.data && data.data.length > 0) {
                    Plotly.newPlot('pa-hr-trend-chart', data.data, data.layout, {responsive: true});
                }
            } catch(e) { console.error('pa-hr trend chart render error:', e); }
        })();
        </script>
        {% endif %}
    </div>
    {% elif pa_hr_na_reason %}
    <div class="section">
        <h2>🔄 有氧解耦分析（Pa:Hr）</h2>
        <p style="color:#666;font-size:13px;">{{ pa_hr_na_reason }}。</p>
    </div>
    {% endif %}
    
    {% if comparison %}
    <div class="section">
        {% if comparison.get('comparison_kind') == 'same_distance_race_history' %}
        <h2>📈 对比分析（同距离历史比赛·成绩参照）</h2>
        {% else %}
        <h2>📈 对比分析（同类型中位数）</h2>
        {% endif %}

        {% if comparison.get('sample_size', 0) >= 1 %}
        {% if comparison.get('comparison_kind') == 'same_distance_race_history' %}
        <p style="color:#0c5460;font-size:12px;background:#d1ecf1;border-radius:4px;padding:6px 10px;">
            同距离历史比赛成绩参照：参照池共 {{ comparison.sample_size }} 场历史{% if comparison.get('pool_category') == 'half_marathon' %}半程马拉松{% else %}全程马拉松{% endif %}（跨全年，不限温区/赛道/爬升/比赛目标）。成绩与执行比较允许；纯能力方向结论不得仅凭该池推出。
        </p>
        {% set desc_only = false %}
        {% elif comparison.get('descriptive_only') %}
        <p style="color:#856404;font-size:12px;background:#fff3cd;border-radius:4px;padding:6px 10px;">
            跨全年描述性基线：基线池共 {{ comparison.sample_size }} 次同类型活动（不限温区）{% if comparison.get('near_subset_size') %}，心率/配速/功率/效率使用距离相近子集 {{ comparison.near_subset_size }} 次{% endif %}——课程、天气、比赛目标可能不同，仅作描述，不构成能力方向证据。
        </p>
        {% set desc_only = comparison.get('descriptive_only') %}
        {% else %}
        {% set desc_only = false %}
        {% endif %}
        {% if comparison.get('ability') %}
        <h3>能力变化</h3>
        <style>
        .comparison-row {
            display: flex;
            align-items: center;
            padding: 8px 0;
            border-bottom: 1px solid #f0f0f0;
        }
        .comparison-row:last-child { border-bottom: none; }
        .metric-label { flex: 0 0 100px; font-size: 14px; color: #555; }
        .metric-values { flex: 1; text-align: center; font-size: 14px; }
        .metric-trend { flex: 0 0 120px; text-align: right; }
        .vs-badge { 
            display: inline-block;
            background: #dc3545;
            color: white;
            padding: 2px 8px;
            border-radius: 4px;
            font-weight: bold;
            font-size: 12px;
            margin: 0 6px;
        }
        .trend-badge {
            display: inline-block;
            padding: 2px 8px;
            border-radius: 12px;
            font-size: 12px;
            font-weight: 500;
        }
        .pa-hr-header { font-size: 12px; color: #999; }
        /* 结论性标签底色加强 */
        .trend-badge.good { background: #d4edda; color: #155724; }
        .trend-badge.bad { background: #f8d7da; color: #721c24; }
        .trend-badge.neutral { background: #e3f2fd; color: #17a2b8; }
        .trend-badge.warn { background: #fff3cd; color: #856404; }
        </style>
        
        <!-- 能力变化区块首行 -->
        <div class="comparison-row" style="border-bottom: 2px solid #e0e0e0;">
            <div class="metric-label"></div>
            <div class="metric-values"><span class="pa-hr-header">本次</span> <span class="vs-badge">VS</span> <span class="pa-hr-header">往次</span></div>
            <div class="metric-trend"></div>
        </div>
        
        {% if comparison.ability.get('hr_trend') %}
        <div class="comparison-row">
            <div class="metric-label">💓 心率</div>
            <div class="metric-values">{{ comparison.ability.hr_trend.current|int }}bpm <span class="vs-badge">VS</span> {{ comparison.ability.hr_trend.history_median|int }}bpm</div>
            <div class="metric-trend">{% if desc_only %}<span class="trend-badge warn">仅作描述</span>{% else %}<span class="trend-badge {{ 'neutral' if comparison.ability.hr_trend.verdict == '持平' else ('good' if (comparison.ability.hr_trend.diff < 0) else 'bad') }}">{{ comparison.ability.hr_trend.verdict }}</span>{% endif %}</div>
        </div>
        {% endif %}
        
        {% if comparison.ability.get('pace_trend') %}
        <div class="comparison-row">
            <div class="metric-label">🏃 配速</div>
            <div class="metric-values">{{ comparison.ability.pace_trend.current|format_pace }} <span class="vs-badge">VS</span> {{ comparison.ability.pace_trend.history_median|format_pace }}</div>
            <div class="metric-trend">{% if desc_only %}<span class="trend-badge warn">仅作描述</span>{% else %}<span class="trend-badge {{ 'neutral' if comparison.ability.pace_trend.verdict == '持平' else ('good' if (comparison.ability.pace_trend.diff < 0) else 'bad') }}">{{ comparison.ability.pace_trend.verdict }}</span>{% endif %}</div>
        </div>
        {% endif %}
        
        {% if comparison.ability.get('power_trend') %}
        <div class="comparison-row">
            <div class="metric-label">⚡ 功率</div>
            <div class="metric-values">{{ comparison.ability.power_trend.current|int }}W <span class="vs-badge">VS</span> {{ comparison.ability.power_trend.history_median|int }}W</div>
            <div class="metric-trend">{% if desc_only %}<span class="trend-badge warn">仅作描述</span>{% else %}<span class="trend-badge {{ 'neutral' if comparison.ability.power_trend.verdict == '持平' else ('good' if (comparison.ability.power_trend.diff > 0) else 'bad') }}">{{ comparison.ability.power_trend.verdict }}</span>{% endif %}</div>
        </div>
        {% endif %}
        {% endif %}
        
        {% if comparison.get('economy') %}
        <h3>跑步经济性</h3>
        
        <!-- 跑步经济性区块首行 -->
        <div class="comparison-row" style="border-bottom: 2px solid #e0e0e0;">
            <div class="metric-label"></div>
            <div class="metric-values"><span class="pa-hr-header">本次</span> <span class="vs-badge">VS</span> <span class="pa-hr-header">往次</span></div>
            <div class="metric-trend"></div>
        </div>
        {% if comparison.economy.get('vr_trend') %}
        <div class="comparison-row">
            <div class="metric-label">📐 垂直振幅比</div>
            <div class="metric-values">{{ comparison.economy.vr_trend.current|round(1) }}% <span class="vs-badge">VS</span> {{ comparison.economy.vr_trend.history_median|round(1) }}%</div>
            <div class="metric-trend">{% if desc_only %}<span class="trend-badge warn">仅作描述</span>{% else %}<span class="trend-badge {{ 'neutral' if comparison.economy.vr_trend.verdict == '持平' else ('good' if (comparison.economy.vr_trend.diff < 0) else 'bad') }}">{{ comparison.economy.vr_trend.verdict }}</span>{% endif %}</div>
        </div>
        {% endif %}
        {% if comparison.economy.get('hr_pace_ratio') %}
        <div class="comparison-row">
            <div class="metric-label">⚡ 效率 <span style="color:#999;font-size:11px;">(m/h)/bpm</span></div>
            <div class="metric-values">{{ comparison.economy.hr_pace_ratio.current|fmt2 }} <span class="vs-badge">VS</span> {{ comparison.economy.hr_pace_ratio.history_median|fmt2 }}</div>
            <div class="metric-trend">{% if desc_only %}<span class="trend-badge warn">仅作描述</span>{% else %}<span class="trend-badge {{ 'neutral' if comparison.economy.hr_pace_ratio.verdict == '持平' else ('good' if (comparison.economy.hr_pace_ratio.diff > 0) else 'bad') }}">{{ comparison.economy.hr_pace_ratio.verdict }}</span>{% endif %}</div>
        </div>
        {% endif %}
        {% endif %}
        
        <p style="text-align:right;color:#999;font-size:12px;margin-top:16px;">{% if comparison.get('comparison_kind') == 'same_distance_race_history' %}参照池共 {{ comparison.sample_size }} 场同距离历史比赛（跨全年，不限温区/赛道条件）· 成绩/执行比较允许，纯能力结论禁止{% elif comparison.get('baseline_window') == 'all_history' %}基线池共 {{ comparison.sample_size }} 次（跨全年，不限温区）{% if comparison.get('near_subset_size') %} · 距离相近子集 {{ comparison.near_subset_size }} 次{% endif %}{% else %}有效样本{{ comparison.sample_size }}个{% if comparison.get('baseline_scope') == 'all_temp' %} ·跨温区基线{% endif %}{% endif %}</p>
        {% else %}
        <p style="color:#999;font-size:13px;">无法形成同类型基线：{{ comparison.get('message') or '样本不足' }}。本节无数值可展示；下方「状态与趋势」中的短期、长期等模块独立计算。</p>
        {% endif %}
    </div>
    {% endif %}
    
    {% if comparison.get('short_term') or comparison.get('long_term') or comparison.get('percentile') or comparison.get('expected_pace') %}
    <div class="section">
        <h2>📈 状态与趋势</h2>
        
        {% if comparison.get('short_term') and not comparison.short_term.get('message') %}
        <div class="status-row">
            <span class="status-label">今日状态（{{ comparison.short_term.sample_size }} 次同类型）</span>
            <span class="status-value"></span>
        </div>
        {% set st = comparison.short_term %}
        <div class="status-row">
            <span class="status-label">  心率</span>
            {% set v = st.get('verdict_hr') %}
            <span class="status-value"><span class="trend-badge {{ 'neutral' if not v else ('neutral' if v == '持平' else ('good' if '轻松' in v else 'bad')) }}">{{ v if v else '样本有限' }}</span>{% if st.get('baseline_scope') == 'all_temp' %}<span style="color:#999;font-size:11px;"> ·跨温区基线</span>{% endif %}{% if st.get('hr_current') is not none and st.get('hr_baseline') is not none %}　当前 {{ st.get('hr_current')|int }} vs 近{{ st.get('sample_size') }}次中位 {{ st.get('hr_baseline')|int }}（{{ (st.get('hr_current') - st.get('hr_baseline'))|signed }}）{% endif %}</span>
        </div>
        <div class="status-row">
            <span class="status-label">  配速</span>
            {% set v = st.get('verdict_pace') %}
            <span class="status-value"><span class="trend-badge {{ 'neutral' if not v else ('neutral' if v == '持平' else ('good' if '快' in v else 'bad')) }}">{{ v if v else '样本有限' }}</span>{% if st.get('baseline_scope') == 'all_temp' %}<span style="color:#999;font-size:11px;"> ·跨温区基线</span>{% endif %}{% if st.get('pace_current_sec') is not none and st.get('pace_baseline_sec') is not none %}　当前 {{ st.get('pace_current_sec')|format_pace }} vs 近{{ st.get('sample_size') }}次中位 {{ st.get('pace_baseline_sec')|format_pace }}（{{ (st.get('pace_current_sec') - st.get('pace_baseline_sec'))|signed }} 秒）{% endif %}</span>
        </div>
        <div class="status-row">
            <span class="status-label">  效率</span>
            {% set v = st.get('verdict_efficiency') %}
            <span class="status-value"><span class="trend-badge {{ 'neutral' if not v else ('neutral' if v == '持平' else ('good' if '经济' in v else 'bad')) }}">{{ v if v else '样本有限' }}</span>{% if st.get('baseline_scope') == 'all_temp' %}<span style="color:#999;font-size:11px;"> ·跨温区基线</span>{% endif %}{% if st.get('eff_current') is not none and st.get('eff_baseline') is not none %}　当前 {{ st.get('eff_current')|fmt2 }} vs 近{{ st.get('sample_size') }}次中位 {{ st.get('eff_baseline')|fmt2 }}（{{ '+' if (st.get('eff_current') - st.get('eff_baseline')) > 0 else '' }}{{ (st.get('eff_current') - st.get('eff_baseline'))|fmt2 }}）{% endif %}</span>
        </div>
        {% if st.get('verdict_allowed') == false and st.get('evidence_level') == 'descriptive' %}
        <div class="status-row">
            <span class="status-label"></span>
            <span class="status-value" style="color:#999;font-size:11px;">{{ st.get('evidence_reason') or '样本有限，仅作描述' }}</span>
        </div>
        {% endif %}
        {% elif comparison.get('short_term') %}
        <div class="status-row">
            <span class="status-label">今日状态</span>
            <span class="status-value"><span class="trend-badge neutral">{{ comparison.short_term.get('message') or '数据不足' }}{% if comparison.short_term.get('sample_size') is not none %}（同类型样本 {{ comparison.short_term.sample_size }} 个）{% endif %}</span></span>
        </div>
        {% else %}
        <div class="status-row">
            <span class="status-label">今日状态</span>
            <span class="status-value"><span class="trend-badge neutral">数据不足</span></span>
        </div>
        {% endif %}
        
        {% set lt = comparison.get('long_term') or {} %}
        {% set yoy = lt.get('yoy', {}) %}
        {% if comparison.get('long_term') and (lt.get('trend') or (yoy and yoy.get('hr_median') is not none)) %}
        <div class="status-row">
            <span class="status-label">长期趋势</span>
            <span class="status-value">
                {% if lt.get('verdict') %}
                <span class="trend-badge {{ 'good' if lt.verdict == '进步' else ('bad' if lt.verdict == '退步' else ('warn' if lt.verdict == '分化' else 'neutral')) }}">{{ lt.verdict }}</span>
                {% endif %}
                {% if lt.get('reason') %}
                （{{ lt.reason }}）
                {% endif %}
            </span>
        </div>
        {% if yoy and yoy.get('hr_median') is not none %}
        <div class="status-row">
            <span class="status-label">去年同期</span>
            <span class="status-value">心率 {{ yoy.get('current_hr')|int }} vs {{ yoy.get('hr_median')|int }} bpm{% if yoy.get('pace_median_sec') is not none %}，配速 {{ yoy.get('current_pace_sec')|format_pace }} vs {{ yoy.get('pace_median_sec')|format_pace }}{% endif %}</span>
        </div>
        {% endif %}
        {% set syoy = lt.get('summer_yoy') %}
        {% if syoy and syoy.get('prev_hr_median') is not none %}
        <div class="status-row">
            <span class="status-label">夏季同比</span>
            <span class="status-value">（6-9月）心率 {{ syoy.get('curr_hr_median')|int }} vs {{ syoy.get('prev_hr_median')|int }} bpm{% if syoy.get('prev_pace_median_sec') is not none %}，配速 {{ syoy.get('curr_pace_median_sec')|format_pace }} vs {{ syoy.get('prev_pace_median_sec')|format_pace }}{% endif %}</span>
        </div>
        {% endif %}
        {% elif comparison.get('long_term') %}
        <div class="status-row">
            <span class="status-label">长期趋势</span>
            <span class="status-value"><span class="trend-badge neutral">{{ lt.get('message') or '数据不足（样本积累中）' }}</span></span>
        </div>
        {% endif %}
        
        {% if comparison.get('percentile') %}
        <div class="status-row">
            <span class="status-label">历史排名</span>
            <span class="status-value"><span class="trend-badge {{ 'good' if comparison.percentile.value >= 75 else ('warn' if comparison.percentile.value >= 25 else 'bad') }}">{{ comparison.percentile.rank_label }}</span>（{{ comparison.percentile.sample_size }} 次同类型，超过 {{ comparison.percentile.value|int }}%）</span>
        </div>
        {% endif %}
        
        {% if comparison.get('expected_pace') %}
        <div class="status-row">
            <span class="status-label">同类型中位数</span>
            <span class="status-value">
                中位数 {{ comparison.expected_pace.expected_pace_sec|format_pace }}，
                实际 {{ comparison.expected_pace.actual_pace_sec|format_pace }}，
                {% if comparison.expected_pace.diff_sec < 0 %}
                <span class="trend-badge good">快 {{ (comparison.expected_pace.diff_sec | abs) | int }} 秒</span>
                {% elif comparison.expected_pace.diff_sec > 0 %}
                <span class="trend-badge bad">慢 {{ comparison.expected_pace.diff_sec | int }} 秒</span>
                {% else %}
                <span class="trend-badge neutral">基本持平</span>
                {% endif %}
            </span>
        </div>
        {% endif %}
    </div>
    {% endif %}

    {% if llm_report %}
    <div class="section">
        <h2>🤖 教练点评</h2>
        <div class="llm-report">{{ llm_report | markdown_to_html | safe }}</div>
    </div>
    {% endif %}

    <div class="footer">
        PowerFun v{{ version }} | AI分析由 {{ model_name }} 完成 | 生成时间：{{ generated_at }}
    </div>
</div>
</body>
</html>
"""

class AnalysisReportGenerator:
    """深度分析报告生成器"""
    
    ZONE_COLORS = {
        'Z1-有氧基础': _ZONE_COLORS['Z1'],
        'Z2-有氧耐力': _ZONE_COLORS['Z2'],
        'Z3-乳酸阈值': _ZONE_COLORS['Z3'],
        'Z4-无氧耐力': _ZONE_COLORS['Z4'],
        'Z5-最大强度': _ZONE_COLORS['Z5'],
    }
    
    def __init__(self, output_dir: str):
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
    
    def generate(self, analysis_data: dict, llm_report: str,
                 lap_pace_chart_html: str = '', lap_hr_chart_html: str = '',
                 lap_count: int = 0, pa_hr: dict = None, pa_hr_history: list = None,
                 model_name: str = 'AI模型') -> str:
        """生成 HTML 报告

        Args:
            analysis_data: DeepRunAnalyzer.analyze() 返回的结果
            llm_report: LLM 生成的文字报告
            lap_pace_chart_html: 分圈配速图表 HTML（可选）
            lap_hr_chart_html: 分圈心率图表 HTML（可选）
            lap_count: 分圈数量（可选）
            pa_hr: 当前活动 Pa:Hr 结果（带 scope/segment_laps 段落说明）
            pa_hr_history: Pa:Hr 历史趋势图（可选）

        Returns:
            HTML 文件路径
        """
        pa_hr_context = analysis_data.get('pa_hr_context') or {}
        summary = analysis_data.get('summary', {})
        intensity = analysis_data.get('intensity', {})
        efficiency = analysis_data.get('efficiency', {})
        comparison = analysis_data.get('comparison', {})
        findings = analysis_data.get('findings', [])
        raw = analysis_data.get('raw_data', {})
        
        context = {
            'date': raw.get('date', ''),
            'category_name': raw.get('category_name', '跑步'),
            'distance_km': f"{raw.get('distance_km', 0):.1f}",
            'duration_min': f"{raw.get('duration_min', 0):.0f}",
            'dominant_zone': summary.get('dominant_zone', '未知'),
            'zone_pct': summary.get('zone_pct', {}),
            'zone_colors': self.ZONE_COLORS,
            'avg_hr': f"{raw.get('avg_hr', 0):.0f}",
            'max_hr': f"{raw.get('max_hr', 0):.0f}",
            'avg_power': f"{raw.get('avg_power', 0):.0f}",
            'max_power': f"{raw.get('max_power', 0):.0f}",
            'cadence': f"{raw.get('cadence', 0):.0f}",
            'stride_length': f"{raw.get('stride_length_cm', 0):.0f}",
            'vertical_ratio': f"{raw.get('vertical_ratio_pct', 0):.1f}",
            'ground_contact': f"{raw.get('ground_contact_ms', 0):.0f}",
            'aerobic_te': f"{raw.get('aerobic_te', 0):.1f}",
            'anaerobic_te': f"{raw.get('anaerobic_te', 0):.1f}",
            'calories': f"{raw.get('calories', 0):.0f}",
            'bmr_calories': f"{raw.get('bmr_calories', 0):.0f}",
            'total_calories': f"{raw.get('calories', 0) + raw.get('bmr_calories', 0):.0f}",
            'hr_zone_pct': intensity.get('hr_zone_pct', {}),
            'hr_zone_ranges': analysis_data.get('hr_zone_ranges', {}),
            'cadence_eval': efficiency.get('cadence_eval', ''),
            'cadence_eval_class': self._eval_class(efficiency.get('cadence_eval', '')),
            'vr_eval': efficiency.get('vertical_ratio_eval', ''),
            'vr_eval_class': self._eval_class(efficiency.get('vertical_ratio_eval', '')),
            'gct_eval': efficiency.get('ground_contact_eval', ''),
            'gct_eval_class': self._eval_class(efficiency.get('ground_contact_eval', '')),
            'comparison': comparison,
            'findings': findings,
            'brief_summary': analysis_data.get('brief_summary', ''),
            'llm_report': llm_report if llm_report and '未配置' not in llm_report and '失败' not in llm_report else '',
            'lap_pace_chart_html': lap_pace_chart_html,
            'lap_hr_chart_html': lap_hr_chart_html,
            'lap_count': lap_count,
            'lap_baseline_note': (analysis_data.get('laps') or {}).get('baseline_note', ''),
            'lap_sample_size': (analysis_data.get('laps') or {}).get('sample_size', 0),
            # 5.0.1 F1 4.4：历史中位线不可用时的明确原因标注
            'lap_median_available': any(
                (h or {}).get('pace_sec') is not None
                for h in ((analysis_data.get('laps') or {}).get('history_median') or [])),
            'lap_partial_median': any(
                (h or {}).get('pace_sec') is not None
                for h in ((analysis_data.get('laps') or {}).get('history_median') or [])) and not all(
                (h or {}).get('pace_sec') is not None
                for h in ((analysis_data.get('laps') or {}).get('history_median') or [])),
            'pa_hr': pa_hr,
            'pa_hr_context': pa_hr_context,
            'pa_hr_scope_label': self._pa_hr_scope_label(pa_hr, pa_hr_context),
            'pa_hr_na_reason': self._pa_hr_na_reason(pa_hr_context),
            'pa_hr_history': pa_hr_history,
            'generated_at': datetime.now().strftime('%Y-%m-%d %H:%M'),
            'version': load_version(),
            'model_name': model_name,
            # 6.0：同活动重点专项报告互链（只扫描已存在的 run_focus_*.html）
            'focus_link_html': self._focus_link_html(raw.get('activity_id'),
                                                     raw.get('date', '')),
        }
        
        # 使用共享 Environment 编译模板
        template = _env.from_string(ANALYSIS_HTML_TEMPLATE)
        html = template.render(**context)
        
        # 文件名：run_analysis_{YYYYMMDD}_{activity_id}.html（避免同一天多次跑步覆盖）
        date_str = raw.get('date', '').replace('-', '')  # Convert YYYY-MM-DD to YYYYMMDD
        activity_id = raw.get('activity_id')
        if not date_str:
            # 如果无法获取日期，则使用activity_id或当前时间
            date_str = activity_id or datetime.now().strftime('%Y%m%d%H%M')
        if activity_id and str(activity_id) not in ('', 'unknown', 'None'):
            html_path = self.output_dir / f"run_analysis_{date_str}_{activity_id}.html"
        else:
            html_path = self.output_dir / f"run_analysis_{date_str}.html"
        html_path.write_text(html, encoding='utf-8')
        
        logger.info(f"深度分析报告已生成: {html_path}")
        return str(html_path)
    
    def _focus_link_html(self, activity_id, date_str: str) -> str:
        """6.0 互链：同活动存在 run_focus_*.html 时返回链接 HTML，否则空串。
        只读扫描既有文件，不触发任何 focus 计算或模型调用。"""
        if not activity_id or str(activity_id) in ('', 'unknown', 'None'):
            return ''
        try:
            d = str(date_str).replace('-', '')
            p = self.output_dir / f"run_focus_{d}_{activity_id}.html"
            if p.exists():
                return (f'<div style="margin-top:12px;"><a href="{p.name}" '
                        f'style="color:#ffe9a8;font-size:14px;">🎯 查看重点专项分析 →</a></div>')
        except Exception:
            pass
        return ''

    @staticmethod
    def _pa_hr_scope_label(pa_hr: dict, pa_hr_context: dict) -> str:
        """Pa:Hr 段落说明：「整场」或「人工工作段第 X—Y 圈」"""
        if not pa_hr:
            return ''
        segment = pa_hr.get('segment_laps') or (pa_hr_context or {}).get('segment_laps')
        if pa_hr.get('scope') == 'manual_segment' and segment:
            return f'人工工作段第 {segment[0]}—{segment[1]} 圈'
        return '整场'

    @staticmethod
    def _pa_hr_na_reason(pa_hr_context: dict) -> str:
        """Pa:Hr 不适用时的简短原因（空串表示不适用或已计算）"""
        if not pa_hr_context or pa_hr_context.get('scope') != 'not_applicable':
            return ''
        return {
            'missing_manual_segment': '节奏跑缺少人工指定工作段，本次不计算 Pa:Hr',
            'interval_not_applicable': '间歇跑为工作/恢复交替结构，默认不计算整场 Pa:Hr',
            'insufficient_lap_data': '人工工作段有效数据不足（需 ≥3 km 且有心率），本次不计算 Pa:Hr',
        }.get(pa_hr_context.get('reason'), str(pa_hr_context.get('reason', '')))

    def _eval_class(self, eval_text: str) -> str:
        mapping = {'优秀': 'excellent', '良好': 'good', '一般': 'normal', '暂无数据': 'missing'}
        return mapping.get(eval_text, 'poor')


