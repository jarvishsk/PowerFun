"""PowerFun 6.0：重点专项分析报告编排测试

- record 缓存四类命中/失效（首算 miss / 同输入 hit / override 变化 miss /
  analyzer 版本变化 miss / force miss）；
- focus LLM 两阶段协议（request 写出 → response 校验入缓存 → 缓存命中）；
- response 校验失败抛 LLM_RESPONSE_INVALID 且不落盘；
- 隐私白名单：request 文本不得出现 GPS 坐标、逐秒序列、display.series；
- 互链为纯文件扫描，不触发任何分析或模型调用；
- CLI 互斥（--focus-analyze 与 --deep-analyze/--fetch-new/--dry-run 等）。
"""

import json
import logging
import sys
from pathlib import Path

import pandas as pd
import pytest

from conftest import PROJECT_ROOT
from src.focus_analysis import (
    FOCUS_LLM_PROMPT_VERSION,
    FOCUS_REQUIRED_SECTIONS,
    FocusError,
    build_llm_payload,
    build_record_analysis,
    parse_brief,
    read_focus_llm_cache,
    render_focus_html,
    render_prompt,
    resolve_focus_llm,
    validate_focus_response,
)
from tests.test_fit_record_analyzer import _analyzer  # noqa: F401  (复用 stub 基建)

FIXTURE_FIT = PROJECT_ROOT / 'tests' / 'fixtures' / '659451010.fit'

VALID_RESPONSE = f"""{FOCUS_REQUIRED_SECTIONS[0]}

计划与执行：计划符合度良好，调整有事实依据。
实际表现：输出稳定，目标完成，生理代价可控。
能力证据：本次证据强度中等，仅支持当前距离与强度下的表现。

{FOCUS_REQUIRED_SECTIONS[1]}

执行事实描述。

{FOCUS_REQUIRED_SECTIONS[2]}

两次活动仅构成有限表现证据，差异需结合条件解释。

{FOCUS_REQUIRED_SECTIONS[3]}

指标核验。

{FOCUS_REQUIRED_SECTIONS[4]}

建议。

<<<BRIEF>>>
这是三行以内的简报。
第二行。
<<<END>>>
"""


@pytest.fixture()
def iso(tmp_path, monkeypatch):
    """隔离运行环境：FIT 归档、record 缓存、focus LLM 运行时全部指向 tmp_path。"""
    monkeypatch.setenv('POWERFUN_FIT_DIR', str(tmp_path / 'fit'))
    monkeypatch.setenv('POWERFUN_CACHE_DIR', str(tmp_path / 'cache'))
    monkeypatch.setenv('POWERFUN_LLM_RUNTIME_DIR', str(tmp_path / 'llm'))
    import importlib
    import src.config as config
    importlib.reload(config)
    monkeypatch.setattr('src.focus_analysis.DEFAULT_CONFIG', config.DEFAULT_CONFIG)
    monkeypatch.setattr('src.focus_analysis.USER_CONFIG', config.USER_CONFIG)
    # FIT 字节直接来自 fixture（跳过下载），其余走真实归档/缓存/编排路径
    fit_bytes = FIXTURE_FIT.read_bytes()
    monkeypatch.setattr('src.focus_analysis.obtain_fit_bytes',
                        lambda aid, fetcher=None: fit_bytes)
    return tmp_path


def _row(**kw):
    base = {'activity_id': 659451010, 'date': '2026-11-06 19:20:00',
            'title': '节奏跑', 'category': 'easy_run', 'category_source': 'llm',
            'distance': 15.11, 'duration_min': 83.2, 'avg_hr': 163.0, 'max_hr': 176,
            'min_temperature': 18.0, 'max_temperature': 22.0}
    base.update(kw)
    return base


# ------------------------------------------------------------------
# record 缓存命中/失效
# ------------------------------------------------------------------
def test_record_cache_miss_then_hit(iso):
    ra1 = build_record_analysis(_row())
    assert ra1.get('cache') == 'miss'
    ra2 = build_record_analysis(_row())
    assert ra2.get('cache') == 'hit'
    # 命中值必须与重算一致（缓存是真正的结果复用）
    assert ra2['pa_hr']['pa_hr_pct'] == ra1['pa_hr']['pa_hr_pct']
    assert ra2['time']['moving_sec']['value'] is None  # 官方 moving 缺失保持 None


# ------------------------------------------------------------------
# 验收问题 3：无 override 时必须继承活动行有效课型
# ------------------------------------------------------------------
def test_focus_inherits_intensity_run_category(iso):
    """间歇课型无 override：整场 Pa:Hr 不适用，且不得猜工作/恢复段。"""
    ra = build_record_analysis(_row(category='intensity_run'))
    assert ra['selection']['config']['category'] == 'intensity_run'
    assert ra['pa_hr']['applicable'] is False
    assert ra['pa_hr']['reason'] == 'interval_not_applicable'
    assert ra['segments']['status'] == 'segment_definition_missing'


def test_focus_inherits_tempo_run_category(iso):
    """节奏课型无 override：缺少人工工作段定义，不回退整场 Pa:Hr。"""
    ra = build_record_analysis(_row(category='tempo_run'))
    assert ra['selection']['config']['category'] == 'tempo_run'
    assert ra['pa_hr']['applicable'] is False
    assert ra['pa_hr']['reason'] == 'missing_manual_segment'


def test_focus_inherits_easy_run_category(iso):
    """普通跑无 override：整场 Pa:Hr 适用（full_activity）。"""
    ra = build_record_analysis(_row(category='easy_run'))
    assert ra['selection']['config']['category'] == 'easy_run'
    assert ra['pa_hr']['applicable'] is True
    assert ra['pa_hr']['scope'] == 'full_activity'
    assert ra['pa_hr']['status'] == 'ok'


def test_focus_override_category_takes_precedence(iso):
    """override 带 category 时以 override 为准（合并规则：override 优先）。"""
    ov = {'category': 'tempo_run', 'pa_hr_laps': [4, 9]}
    ra = build_record_analysis(_row(category='easy_run'), override=ov)
    assert ra['selection']['config']['category'] == 'tempo_run'
    assert ra['pa_hr']['scope'] == 'manual_segment'



def test_record_cache_override_change_invalidates(iso):
    build_record_analysis(_row())
    ov = {'category': 'tempo_run', 'pa_hr_laps': [4, 9]}
    ra = build_record_analysis(_row(), override=ov)
    assert ra.get('cache') == 'miss'
    ra2 = build_record_analysis(_row(), override=ov)
    assert ra2.get('cache') == 'hit'
    # 切回无 override：键不同，必须失效重算；再重复同键才命中
    # （缓存按活动单文件存储，同一时刻只保留一个配置的条目）
    ra3 = build_record_analysis(_row())
    assert ra3.get('cache') == 'miss'
    ra4 = build_record_analysis(_row())
    assert ra4.get('cache') == 'hit'


# ------------------------------------------------------------------
# 验收问题 2：缓存键必须覆盖所有影响结果的输入
# ------------------------------------------------------------------
_HEAT_PLAN = {
    'date': '2026-11-06', 'name': '缓存键测试赛', 'category': 'test',
    'target': '', 'strategy': '', 'weather_rule': '',
    'heat_threshold_c': 20.0,          # 10°C 与 30°C 分居阈值两侧
    'heat_pace_penalty_min_sec': 10, 'heat_pace_penalty_max_sec': 20,
    'heat_adjusted_target': '热调整目标', 'segments': [], 'checkpoints': [],
}


def test_record_cache_temp_change_invalidates(iso):
    """活动均温是结果输入：10°C→30°C 必须 miss，且天气调整使用新温度。"""
    row_cool = _row(min_temperature=8.0, max_temperature=12.0)    # mid 10.0
    row_hot = _row(min_temperature=28.0, max_temperature=32.0)    # mid 30.0
    ra1 = build_record_analysis(row_cool, race_plan=_HEAT_PLAN)
    assert ra1.get('cache') == 'miss'
    assert ra1['race']['weather']['heat_triggered'] is False
    # 同温重复 → hit
    assert build_record_analysis(row_cool, race_plan=_HEAT_PLAN).get('cache') == 'hit'
    # 变温 → 必须 miss，且用新温度计算
    ra2 = build_record_analysis(row_hot, race_plan=_HEAT_PLAN)
    assert ra2.get('cache') == 'miss'
    assert ra2['race']['weather']['heat_triggered'] is True
    assert ra2['race']['weather']['temp_mid_c'] == 30.0
    assert build_record_analysis(row_hot, race_plan=_HEAT_PLAN).get('cache') == 'hit'


def test_record_cache_max_hr_change_invalidates(iso, monkeypatch):
    """max_hr 是结果输入：变化必须 miss，异常阈值随新 max_hr 重算。"""
    import src.focus_analysis as fa
    ra1 = build_record_analysis(_row())
    assert ra1.get('cache') == 'miss'
    assert ra1['anomalies']['hr_threshold_bpm'] == \
        int(fa.USER_CONFIG.get('max_hr') or 188) + 2
    monkeypatch.setitem(fa.USER_CONFIG, 'max_hr', 160)
    ra2 = build_record_analysis(_row())
    assert ra2.get('cache') == 'miss'
    assert ra2['anomalies']['hr_threshold_bpm'] == 162
    assert build_record_analysis(_row()).get('cache') == 'hit'


def test_display_params_change_only_rerenders(iso, monkeypatch):
    """display 参数变化只重建显示序列：完整指标分析与 LLM hash 均复用。"""
    from src.focus_analysis import stable_hash
    import src.fit_record_analyzer as fra
    calls = []
    original = fra.FitRecordAnalyzer.analyze

    def counted(self):
        calls.append(self.activity_id)
        return original(self)

    monkeypatch.setattr(fra.FitRecordAnalyzer, 'analyze', counted)
    ra1 = build_record_analysis(_row())
    assert ra1['display']['bucket_sec'] == 30
    strip = lambda ra: {k: v for k, v in ra.items()  # noqa: E731
                        if k not in ('cache', 'display', 'cache_key', 'display_key')}
    h1 = stable_hash(strip(ra1))

    monkeypatch.setattr(fra, 'DISPLAY_BUCKET_SEC', 60)
    ra2 = build_record_analysis(_row())
    assert ra2.get('cache') == 'hit'           # 确定性指标缓存直接复用
    assert ra2['display']['bucket_sec'] == 60  # 仅显示序列按新参数重建
    assert len(calls) == 1, 'display 变化不得再次执行完整 analyzer.analyze'
    h2 = stable_hash(strip(ra2))
    assert h1 == h2, 'analysis_hash 不得包含 display 或其独立缓存键'
    assert ra2['pa_hr']['pa_hr_pct'] == ra1['pa_hr']['pa_hr_pct']


def test_record_cache_analyzer_version_change_invalidates(iso, monkeypatch):
    build_record_analysis(_row())
    import src.focus_analysis as fa
    monkeypatch.setattr(fa, 'FIT_RECORD_ANALYZER_VERSION', 999)
    ra = build_record_analysis(_row(), force=True)
    assert ra.get('cache') == 'miss'
    assert ra['analyzer_version'] != 999  # 实际分析仍由真实内核版本执行


def test_record_cache_force_invalidates(iso):
    ra1 = build_record_analysis(_row())
    assert ra1.get('cache') == 'miss'
    ra2 = build_record_analysis(_row(), force=True)
    assert ra2.get('cache') == 'miss'


# ------------------------------------------------------------------
# LLM 两阶段协议
# ------------------------------------------------------------------
def _stage1(iso):
    ra = build_record_analysis(_row())
    out = resolve_focus_llm(ra, _row(), None)
    assert out is None  # 第一阶段：request 已写出，等待 response
    req = iso / 'llm' / 'focus' / '659451010' / 'request.md'
    ctx = iso / 'llm' / 'focus' / '659451010' / 'context.json'
    assert req.exists() and ctx.exists()
    assert str(json.loads(ctx.read_text(encoding='utf-8'))['prompt_version']) == \
        str(FOCUS_LLM_PROMPT_VERSION)
    return ra, req, ctx


def test_two_stage_protocol(iso, capsys, caplog):
    ra, req, ctx = _stage1(iso)
    assert 'LLM_REQUEST_REQUIRED=' in capsys.readouterr().out

    # 第二阶段：response 与 context.json 同目录
    resp = req.parent / 'response.md'
    resp.write_text(VALID_RESPONSE, encoding='utf-8')
    content, model = resolve_focus_llm(ra, _row(), None, response_path=str(resp))
    assert content == VALID_RESPONSE
    assert parse_brief(content) == '这是三行以内的简报。\n第二行。'

    # 再跑第一阶段语义（无 response_path）：缓存命中（日志通道）
    with caplog.at_level(logging.INFO, logger='PowerFun.focus_analysis'):
        cached = resolve_focus_llm(ra, _row(), None)
    assert cached is not None
    assert 'FOCUS_LLM_CACHE_HIT' in caplog.text


def test_response_without_context_rejected(iso):
    ra, req, _ = _stage1(iso)
    orphan = iso / 'elsewhere' / 'response.md'
    orphan.parent.mkdir(parents=True)
    orphan.write_text(VALID_RESPONSE, encoding='utf-8')
    with pytest.raises(FocusError, match='LLM_RESPONSE_INVALID'):
        resolve_focus_llm(ra, _row(), None, response_path=str(orphan))


def test_response_wrong_context_rejected(iso):
    ra, req, ctx = _stage1(iso)
    data = json.loads(ctx.read_text(encoding='utf-8'))
    data['analysis_hash'] = '0' * 64
    ctx.write_text(json.dumps(data), encoding='utf-8')
    resp = req.parent / 'response.md'
    resp.write_text(VALID_RESPONSE, encoding='utf-8')
    with pytest.raises(FocusError, match='上下文不一致'):
        resolve_focus_llm(ra, _row(), None, response_path=str(resp))


def test_response_missing_section_rejected_and_not_cached(iso):
    ra, req, _ = _stage1(iso)
    bad = VALID_RESPONSE.replace(FOCUS_REQUIRED_SECTIONS[2], '## 📐 改过的标题')
    resp = req.parent / 'response.md'
    resp.write_text(bad, encoding='utf-8')
    with pytest.raises(FocusError, match='LLM_RESPONSE_INVALID'):
        resolve_focus_llm(ra, _row(), None, response_path=str(resp))
    from src.focus_analysis import focus_llm_cache_path
    assert not focus_llm_cache_path('659451010').exists()


def test_validate_focus_response_detects_problems():
    problems = validate_focus_response('没有任何小节')
    assert problems
    assert validate_focus_response(VALID_RESPONSE) == []


# ------------------------------------------------------------------
# 验收问题 4：针对性事实校验（暂停数一致性、心率方向一致性）
# ------------------------------------------------------------------
def _payload_with(pauses=0, first_hr=None, second_hr=None):
    pa = {}
    if first_hr is not None and second_hr is not None:
        pa = {'first_half': {'avg_hr_weighted': first_hr},
              'second_half': {'avg_hr_weighted': second_hr}}
    return {'time': {'pauses': [{'start': 'x', 'end': 'y', 'duration_sec': 5}
                                for _ in range(pauses)]},
            'pa_hr': pa}


def test_validate_pause_count_consistency():
    """有暂停禁止"无停表"；暂停>1 禁止"唯一一次"；无暂停禁止"有停表"。"""
    # 660460268 型错误：1 段暂停写"无停表"
    assert validate_focus_response(VALID_RESPONSE + '全程无停表。',
                                   _payload_with(pauses=1))
    # 661585068 型错误：4 段暂停写"唯一一次停表"
    p = validate_focus_response(VALID_RESPONSE + '这是唯一一次停表。',
                                _payload_with(pauses=4))
    assert any('唯一' in x for x in p)
    # 无暂停写"有停表"
    p = validate_focus_response(VALID_RESPONSE + '中途有停表一次。',
                                _payload_with(pauses=0))
    assert any('停表' in x for x in p)
    # 明确数字必须一致：request 4 段，response 写 2 段不得通过
    p = validate_focus_response(VALID_RESPONSE + '本场有 2 段停表。',
                                _payload_with(pauses=4))
    assert any('2' in x and '4' in x for x in p)
    p = validate_focus_response(VALID_RESPONSE + '暂停共二段。',
                                _payload_with(pauses=4))
    assert any('事实矛盾' in x for x in p)
    # 两种语序的正确数量均通过
    assert validate_focus_response(VALID_RESPONSE + '本场 4 段显式暂停。',
                                   _payload_with(pauses=4)) == []
    assert validate_focus_response(VALID_RESPONSE + '暂停共 4 段。',
                                   _payload_with(pauses=4)) == []
    # 表述与事实一致 → 通过（包括明确写 0 段）
    ok = VALID_RESPONSE + '全程无停表，计时连续。'
    assert validate_focus_response(ok, _payload_with(pauses=0)) == []
    assert validate_focus_response(VALID_RESPONSE + '0 段显式暂停。',
                                   _payload_with(pauses=0)) == []


def test_validate_hr_direction_consistency():
    """后半心率实际上升时，禁止"心率略降"类解释（Pa:Hr 正值陷阱）。"""
    bad = VALID_RESPONSE + '正值表示后半程心率略降。'
    p = validate_focus_response(bad, _payload_with(first_hr=142.42, second_hr=150.87))
    assert any('心率' in x for x in p)
    # 与事实同向的表述 → 通过
    ok = VALID_RESPONSE + '后半程心率由 142.42 升至 150.87 bpm。'
    assert validate_focus_response(ok, _payload_with(first_hr=142.42,
                                                     second_hr=150.87)) == []


@pytest.mark.parametrize('dimension', ('计划与执行', '实际表现', '能力证据'))
def test_validate_required_evaluation_dimensions(dimension):
    """三项评价缺一不可，防止重新退化为一句笼统的“优秀”。"""
    bad = VALID_RESPONSE.replace(f'{dimension}：', '')
    problems = validate_focus_response(bad)
    assert any(dimension in problem for problem in problems)


def test_prompt_states_pause_count_and_evidence_bounds(iso):
    """明示本请求暂停数、Pa:Hr 符号语义与证据边界。"""
    ra, req, _ = _stage1(iso)
    text = req.read_text(encoding='utf-8')
    assert '本请求记录到 2 段' in text  # fixture 659451010 有 2 段暂停
    assert '负值表示后半程单位心率推进效率下降' in text
    assert '只允许使用本 request JSON 内的事实与数值' in text
    # 暂停摘要必须进入 payload（模型此前拿不到暂停数才会编造）
    payload = build_llm_payload(ra, _row(), None)
    assert len(payload['time']['pauses']) == 2
    assert 'record_gaps' in payload['time']


def test_training_prompt_uses_three_layer_workout_framework():
    payload = {'activity': {'category': 'tempo_run'}, 'race': {'status': 'none'},
               'time': {'pauses': []}, 'user_note': ''}
    text = render_prompt(payload)
    assert '本次分析轨道：训练分析' in text
    for expected in ('训练刺激', '输出是否稳定', '训练成本', '计划符合度与调整合理性',
                     '计划与执行：', '实际表现：', '能力证据：', '1—2 个最关键发现'):
        assert expected in text
    assert '无明确计划时' in text and '计划符合度' in text
    assert '即使提供两次活动对比，也只构成有限的表现证据' in text
    assert '不得写确定的能力进步、退步或历史能力更新' in text
    assert '不声称知道跑者的真实决策意图' in text


def test_race_prompt_uses_strategy_review_framework():
    payload = {'activity': {'category': 'half_marathon'}, 'race': {'status': 'ok'},
               'time': {'pauses': []}, 'user_note': ''}
    text = render_prompt(payload)
    assert '本次分析轨道：比赛复盘' in text
    for expected in ('天气修正', '配速策略', '检查点和赛段偏差', '比赛付出了什么代价',
                     '偏离计划不自动等于失误', '不从结果反推决策过程'):
        assert expected in text


def test_focus_prompt_version_bumped_for_comparison_v5():
    """确定性对比与检查点执行协议变更必须升版本，使旧缓存失效。"""
    assert FOCUS_LLM_PROMPT_VERSION == 5



def test_user_note_change_invalidates_llm_cache(iso):
    ra, req, _ = _stage1(iso)
    resp = req.parent / 'response.md'
    resp.write_text(VALID_RESPONSE, encoding='utf-8')
    resolve_focus_llm(ra, _row(), None, response_path=str(resp))
    assert resolve_focus_llm(ra, _row(), None) is not None          # 无备注命中
    assert resolve_focus_llm(ra, _row(), '体感偏累') is None        # 备注变化 → 重新请求


# ------------------------------------------------------------------
# 隐私白名单
# ------------------------------------------------------------------
def test_request_privacy_whitelist(iso):
    ra, req, _ = _stage1(iso)
    text = req.read_text(encoding='utf-8')
    for forbidden in ('position_lat', 'position_long', 'latitude', 'longitude',
                      'gps', 'display', 'series', 'enhanced_altitude'):
        assert forbidden not in text.lower(), f'request 泄漏隐私字段: {forbidden}'
    # 逐秒级长数组不得进入（record_count 量级摘要允许，原始序列不允许）：
    # 单行不应出现 40 个以上的数字（降采样/逐秒序列的特征；sha256 等摘要除外不可能达到）
    import re
    for line in text.splitlines():
        nums = re.findall(r'\d+', line)
        assert len(nums) < 40, f'疑似逐秒序列进入 request: {line[:120]}…'
    # 白名单关键事实必须在（摘要确实进入了模型请求）
    assert 'Pa:Hr' in text or 'pa_hr' in text
    payload = build_llm_payload(ra, _row(), None)
    assert 'display' not in json.dumps(payload)


def test_llm_payload_excludes_display_series(iso):
    ra = build_record_analysis(_row())
    assert ra.get('display') is not None  # display 只存在于本地 record 缓存
    payload = build_llm_payload(ra, _row(), '体感良好')
    blob = json.dumps(payload, ensure_ascii=False)
    assert 'series' not in blob
    assert payload['user_note'] == '体感良好'


# ------------------------------------------------------------------
# HTML 渲染与互链（纯文件扫描）
# ------------------------------------------------------------------
def test_focus_html_render_and_backlink(iso):
    ra = build_record_analysis(_row())
    analysis_dir = iso / 'reports' / 'PowerFun_Reports'
    analysis_dir.mkdir(parents=True)
    # 放一个同活动标准深析报告，验证 focus → 深析 互链出现
    (analysis_dir / 'run_analysis_20261106_659451010.html').write_text('<html/>')
    p = render_focus_html(ra, VALID_RESPONSE, _row(), analysis_dir,
                          brief='简报')
    html = p.read_text(encoding='utf-8')
    assert p.name == 'run_focus_20261106_659451010.html'
    for sec in FOCUS_REQUIRED_SECTIONS:
        assert sec.lstrip('# ').strip() in html  # markdown 已渲染为 HTML 标题
    assert 'run_analysis_20261106_659451010.html' in html  # 互链
    assert '🧭 教练复盘' in html
    assert '数据质量与技术口径' not in html and 'class="technical"' not in html
    assert "class='process-chart'" in html and html.count('class="process-svg"') == 1
    assert 'chart-stack' not in html and 'chart-row' not in html
    assert '暂无可比活动' in html  # 未提供参照时保留关键对比小节与降级说明
    assert '<<<BRIEF>>>' not in html and '<<<END>>>' not in html
    assert '这是三行以内的简报' not in html  # 内部简报块不在正文重复展示
    assert '记录值 recorded' not in html and '推断值 inferred' not in html
    # 隐私：HTML 面向展示，但不含 GPS 原始坐标
    assert 'position_lat' not in html


def test_deep_report_focus_link_is_scan_only(iso):
    """深析 → focus 互链只扫描已存在的文件，不触发分析/模型调用。"""
    from src.analysis_report import AnalysisReportGenerator
    gen = AnalysisReportGenerator(str(iso / 'r'))
    assert gen._focus_link_html(659451010, '2026-11-06') == ''
    (iso / 'r').mkdir(exist_ok=True)
    (iso / 'r' / 'run_focus_20261106_659451010.html').write_text('<html/>')
    link = gen._focus_link_html(659451010, '2026-11-06')
    assert 'run_focus_20261106_659451010.html' in link
    assert gen._focus_link_html(659451010, '') == ''  # 无日期不猜文件名


def test_main_report_focus_link_scan(iso):
    """综合报告表格的 focus 链接为独立扫描字段，不与深析字段混用。"""
    from src.report_generator import ReportGenerator
    df = pd.DataFrame({
        'date': pd.to_datetime(['2026-11-06']),
        'title': ['节奏跑'], 'category_name': ['节奏跑'], 'category_color': ['#fff'],
        'distance': [15.11], 'avg_pace_fmt': ['5:30'], 'avg_hr': [163.0],
        'avg_power': [250.0], 'cadence': [180.0], 'vO2_max': [50.0],
        'activity_id': [659451010],
    })
    gen = ReportGenerator()
    d = iso / 'a'
    d.mkdir(exist_ok=True)
    rec = gen._prepare_table_data(df, analysis_dir=str(d))[0]
    assert 'focus_analysis_link' not in rec
    (d / 'run_focus_20261106_659451010.html').write_text('<html/>')
    rec = gen._prepare_table_data(df, analysis_dir=str(d))[0]
    assert rec['focus_analysis_link'] == 'run_focus_20261106_659451010.html'
    assert 'deep_analysis_link' not in rec  # 无深析报告时 focus 链接独立存在


# ------------------------------------------------------------------
# CLI 互斥
# ------------------------------------------------------------------
def _parse(argv):
    from main import parse_args
    old = sys.argv
    sys.argv = ['main.py'] + argv
    try:
        return parse_args()
    finally:
        sys.argv = old


def test_cli_focus_analyze_conflict_deep():
    with pytest.raises(SystemExit):
        _parse(['--load-parquet', '--focus-analyze', 'latest',
                '--deep-analyze', 'latest'])


def test_cli_focus_analyze_conflict_fetch_new():
    with pytest.raises(SystemExit):
        _parse(['--focus-analyze', 'latest', '--fetch-new'])


def test_cli_focus_analyze_conflict_dry_run():
    with pytest.raises(SystemExit):
        _parse(['--load-parquet', '--focus-analyze', 'latest', '--dry-run'])


def test_cli_focus_analyze_ok_with_prepare_llm():
    args = _parse(['--load-parquet', '--focus-analyze', 'latest', '--prepare-llm'])
    assert args.focus_analyze == 'latest'


def test_cli_llm_response_requires_analyze_mode():
    with pytest.raises(SystemExit):
        _parse(['--load-parquet', '--llm-response', 'response.md'])


# ------------------------------------------------------------------
# race plan 边界
# ------------------------------------------------------------------
def test_race_plan_missing_status():
    from tests.test_fit_record_analyzer import _rec as rec  # noqa
    an = _analyzer([_mk_rec(t, d, 150) for t, d in
                    [(0, 0), (10, 100), (20, 200)]])
    r = an.analyze()
    assert r['race']['status'] == 'race_plan_missing'


def _mk_rec(t, d, hr):
    from datetime import timedelta
    from tests.test_fit_record_analyzer import StubMsg, T0
    return StubMsg({'timestamp': T0 + timedelta(seconds=t), 'distance': d,
                    'heart_rate': hr})


def test_race_checkpoint_precise_on_stub():
    """小 plan 匹配 stub 距离轴：检查点 record 精确定位。

    采样间隔 1s（< 5s 长缺口阈值），200m 落在 150m@2s 与 250m@3s 之间，
    线性内插 = 2.5s。
    """
    recs = [_mk_rec(t, d, 150) for t, d in
            [(0, 0), (1, 50), (2, 150), (3, 250), (4, 350)]
            ]
    plan = {
        'date': '2026-11-06', 'name': 'stub 测试赛', 'category': 'test',
        'target': '', 'strategy': '', 'weather_rule': '',
        'heat_threshold_c': 30.0, 'heat_pace_penalty_min_sec': 0,
        'heat_pace_penalty_max_sec': 0, 'heat_adjusted_target': None,
        'segments': [{'start_km': 0.0, 'end_km': 0.35,
                      'pace_min_sec': 200, 'pace_max_sec': 400, 'note': ''}],
        'checkpoints': [{'distance_km': 0.2, 'anchor_sec': 100,
                         'upper_sec': 200, 'action': ''}],
    }
    an = _analyzer(recs, race_plan=plan)
    r = an.analyze()
    assert r['race']['status'] == 'ok'
    cp = r['race']['checkpoints'][0]
    assert cp['record_precise']['status'] == 'ok'
    # 200m 落在 150m@2s 与 250m@3s 之间，线性内插 = 2.5s
    assert cp['record_precise']['elapsed_sec'] == pytest.approx(2.5, abs=1e-6)


# ------------------------------------------------------------------
# 单张共享时间轴过程图、双轴与缺口处理
# ------------------------------------------------------------------
def test_combined_process_svg_axes_tooltip_and_gaps():
    from src.focus_analysis import _combined_process_svg
    series = [
        {'elapsed_sec': 0, 'hr': 140, 'power': 240, 'pace_sec_per_km': 330},
        {'elapsed_sec': 30, 'hr': 145, 'power': 250, 'pace_sec_per_km': 320},
        {'elapsed_sec': 60, 'hr': 150, 'power': 260, 'pace_sec_per_km': 310,
         'gap_before': True},
        {'elapsed_sec': 90, 'hr': 155, 'power': 270, 'pace_sec_per_km': 300},
    ]
    svg = _combined_process_svg(series)
    assert svg.count('class="process-svg"') == 1
    assert svg.count('<polyline') == 4  # 心率、配速各两段，不跨缺口
    assert svg.count('class="power-area"') == 2
    assert svg.count('class="tooltip-point"') == 4
    assert '心率 次/分' in svg and '配速 分:秒/公里' in svg
    assert '功率阴影 240–270 瓦' in svg
    assert '时间 1:30\n心率 155 次/分\n配速 5:00\n功率 270 瓦' in svg
    # 配速 5:30 → 5:00 数值下降，反向轴上应变快并向上（y 变小）。
    import re
    pace_line = re.search(r'<polyline points="([^"]+)" class="pace-line"/>', svg).group(1)
    y_values = [float(point.split(',')[1]) for point in pace_line.split()]
    assert y_values[1] < y_values[0]


def test_focus_html_keeps_pause_facts_internal_and_merges_charts(iso):
    """分析层保留暂停事实；展示层仅有一张图，三条序列均按缺口拆段。"""
    ra = build_record_analysis(_row())
    assert len(ra['time']['pauses']) == 2
    assert len(ra['time']['record_gaps']) == 0  # 2 个长缺口均与暂停重叠
    out = render_focus_html(ra, VALID_RESPONSE, _row(), iso / 'reports')
    html = out.read_text(encoding='utf-8')
    for text in ('数据质量与技术口径', '显式暂停（手表计时事件）',
                 '已剔除暂停重叠', '暂停与记录缺口明细'):
        assert text not in html
    assert html.count('class="process-svg"') == 1
    assert html.count('<polyline') == 4  # 心率和配速各 2 段
    assert html.count('class="power-area"') == 2
    assert 'chart-stack' not in html


def test_focus_html_discloses_manual_fit_segment_conflict(iso):
    """人工与 FIT 分段冲突必须出现在确定性报告，不只存在内部日志。"""
    from tests.test_fit_record_analyzer import (
        FitRecordAnalyzer, StubFit, _rec, _session, _wkt_step,
    )
    recs = [_rec(t, dist=t, hr=150) for t in range(0, 861)]
    fit = StubFit({'record': recs, 'session': [_session()], 'lap': [], 'event': [],
                   'workout_step': [_wkt_step('active', 'distance', 400),
                                    _wkt_step('rest', 'time', 60),
                                    _wkt_step('active', 'distance', 400)]})
    manual = {'category': 'intensity_run', 'work_segments': [{
        'start_local': '2026-11-06 20:00:00',
        'end_local': '2026-11-06 20:05:00'}]}
    ra = FitRecordAnalyzer(fit, '659451010', override=manual).analyze()
    ra['fit_sha256'] = '0' * 64
    out = render_focus_html(ra, VALID_RESPONSE, _row(category='intensity_run'), iso / 'reports')
    html = out.read_text()
    assert '分组证据冲突' in html
    assert '按人工配置分析' in html
    assert 'FIT 标记未用于覆盖人工边界' in html


# ------------------------------------------------------------------
# 6.2：检查点执行展示、模型数据边界与 compare-to CLI
# ------------------------------------------------------------------
def test_checkpoint_report_only_shows_execution_results(iso):
    recs = [_mk_rec(t, d, 150) for t, d in
            [(0, 0), (1, 50), (2, 150), (3, 250), (4, 350)]]
    plan = {
        'date': '2026-11-06', 'name': '检查点执行测试赛', 'category': 'test',
        'target': '完赛', 'strategy': '', 'weather_rule': '',
        'heat_threshold_c': 30.0, 'heat_pace_penalty_min_sec': 0,
        'heat_pace_penalty_max_sec': 0, 'heat_adjusted_target': None,
        'segments': [], 'checkpoints': [{'distance_km': 0.2, 'anchor_sec': 100,
                                      'upper_sec': 200, 'action': '降档'}],
    }
    ra = _analyzer(recs, race_plan=plan).analyze()
    assert ra['race']['checkpoints'][0]['record_precise']['elapsed_sec'] == 2.5
    out = render_focus_html(ra, VALID_RESPONSE, _row(), iso / 'reports')
    text = out.read_text(encoding='utf-8')
    assert '🚩 计划检查点执行' in text
    for header in ('<th>距离</th>', '<th>计划参照点／窗口</th>',
                   '<th>实际累计时间</th>', '<th>与计划偏差</th>', '<th>执行结果</th>'):
        assert header in text
    assert '0:02' in text and '领先参照点' in text and '-98 秒' in text
    for removed in ('逐记录精确值与分圈插值对照', '<th>动作</th>', '降档',
                    '累计时间（分圈）', '分圈参考'):
        assert removed not in text


def test_model_race_payload_excludes_internal_record_lap_reconciliation():
    recs = [_mk_rec(t, d, 150) for t, d in
            [(0, 0), (1, 50), (2, 150), (3, 250), (4, 350)]]
    plan = {
        'date': '2026-11-06', 'name': '数据边界测试赛', 'category': 'test',
        'target': '', 'strategy': '', 'weather_rule': '',
        'heat_threshold_c': 30.0, 'heat_pace_penalty_min_sec': 0,
        'heat_pace_penalty_max_sec': 0, 'heat_adjusted_target': None,
        'segments': [{'start_km': 0.0, 'end_km': 0.35,
                      'pace_min_sec': 200, 'pace_max_sec': 400, 'note': ''}],
        'checkpoints': [{'distance_km': 0.2, 'anchor_sec': 100,
                         'upper_sec': 200, 'action': '内部测试动作'}],
    }
    ra = _analyzer(recs, race_plan=plan).analyze()
    payload = build_llm_payload(ra, _row(), None)
    checkpoint = payload['race']['checkpoints'][0]
    segment = payload['race']['segments'][0]
    assert set(checkpoint) == {'distance_km', 'anchor_sec', 'upper_sec',
                               'actual_elapsed_sec', 'plan_delta_sec', 'execution_result'}
    assert 'record_precise' not in segment and 'deviation' not in segment
    assert segment['execution_result'] == 'faster'
    assert 'pa_hr_lap_reference' not in payload
    assert 'difference' not in payload['pa_hr']  # record／lap 核对只留内部


def test_cli_compare_to_requires_focus_and_accepts_activity_id():
    with pytest.raises(SystemExit):
        _parse(['--load-parquet', '--compare-to', '662381792'])
    args = _parse(['--load-parquet', '--focus-analyze', '664777236',
                   '--compare-to', '横店马拉松'])
    assert args.focus_analyze == '664777236'
    assert args.compare_to == '横店马拉松'


def test_model_table_rejection_in_comparison_and_data_sections():
    for section in (FOCUS_REQUIRED_SECTIONS[2], FOCUS_REQUIRED_SECTIONS[3]):
        bad = VALID_RESPONSE.replace(section, section + '\n| 指标 | 结果 |\n|---|---|')
        assert any('不允许模型手写' in problem
                   for problem in validate_focus_response(bad))
