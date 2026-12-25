"""PowerFun 6.2：确定性参照选择、关键对比与缓存边界测试。"""

import copy
from pathlib import Path

import pandas as pd
import pytest

from main import _select_activity
from src.focus_comparison import (
    build_comparison,
    comparison_metrics,
    select_automatic_reference,
)


def _row(activity_id, date, title='测试活动', category='half_marathon',
         distance=21.1, duration_min=105.0, **kwargs):
    return {
        'activity_id': activity_id, 'date': pd.Timestamp(date), 'title': title,
        'category': category, 'distance': distance, 'duration_min': duration_min,
        'min_temperature': 10.0, 'max_temperature': 14.0, **kwargs,
    }


def _analysis(row, pace=300.0, hr=160.0, power=260.0, pa_hr=-5.0,
              first_pace=295.0, second_pace=305.0, work=None, marker=None):
    timer = float(row['duration_min']) * 60
    result = {
        'selection': {'config': {'category': row['category']}},
        'metrics': {'full_activity': {
            'distance_m': float(row['distance']) * 1000,
            'timer_sec': timer,
            'pace_sec_per_km': {'value': 500.0 if work else pace},
            'avg_hr_weighted': {'value': 150.0 if work else hr},
            'avg_power_weighted': {'value': 220.0 if work else power},
        }},
        'time': {'elapsed_sec': {'value': timer}},
        'pa_hr': {
            'status': 'ok', 'pa_hr_pct': pa_hr,
            'first_half': {'pace_sec_per_km': first_pace},
            'second_half': {'pace_sec_per_km': second_pace},
        },
        'race': {'plan': {'target': '测试目标'}, 'checkpoints': [{
            'distance_km': 10.0, 'record_precise': {'elapsed_sec': timer * 0.48},
        }]},
        'segments': {},
    }
    if work:
        result['segments'] = work
    if marker is not None:
        result['internal_fact_marker'] = marker
    return result


def _metric(value, seconds=300.0):
    return {'value': value, 'valid_sec': seconds}


def test_real_jiaxing_auto_and_explicit_reference_are_hengdian(df):
    target = _select_activity(df, '664777236')
    target_analysis = _analysis(target, pace=293.7, hr=173.4, power=298.9)
    reference, _, reason = select_automatic_reference(
        df, target, target_analysis, lambda row: _analysis(row))
    assert str(reference['activity_id']) == '662381792'
    assert reason['rule'] == 'same_kind_structure_distance_duration_pace_recency'
    explicit = _select_activity(df, '横店马拉松')
    assert str(explicit['activity_id']) == str(reference['activity_id'])
    assert str(_select_activity(df, '662381792')['activity_id']) == '662381792'


def test_ambiguous_explicit_reference_stops_without_substitution():
    frame = pd.DataFrame([
        _row(1, '2026-01-01', title='重复赛事'),
        _row(2, '2026-01-02', title='重复赛事'),
    ])
    frame['date'] = pd.to_datetime(frame['date'])
    with pytest.raises(SystemExit):
        _select_activity(frame, '重复赛事')
    with pytest.raises(SystemExit):
        _select_activity(frame, '不存在')


def test_auto_reference_excludes_self_future_and_other_categories():
    target = _row(10, '2026-06-10')
    frame = pd.DataFrame([
        target,
        _row(11, '2026-06-01', category='easy_run'),
        _row(12, '2026-06-11'),
        _row(13, '2026-05-01'),
    ])
    reference, _, _ = select_automatic_reference(
        frame, target, _analysis(target), lambda row: _analysis(row))
    assert str(reference['activity_id']) == '13'


def test_no_same_kind_or_no_record_evidence_returns_no_reference():
    target = _row(10, '2026-06-10', category='lsd')
    frame = pd.DataFrame([target, _row(11, '2026-06-01', category='easy_run')])
    reference, analysis, reason = select_automatic_reference(
        frame, target, _analysis(target), lambda row: _analysis(row))
    assert reference is None and analysis is None
    assert reason['rule'] == 'no_same_kind_prior_activity'

    interval_target = _row(20, '2026-06-10', category='intensity_run', distance=8.0)
    interval_old = _row(21, '2026-06-01', category='intensity_run', distance=8.0)
    frame = pd.DataFrame([interval_target, interval_old])
    target_analysis = _analysis(interval_target, work={'work': [{
        'distance_m': 4000, 'timer_sec': 1200,
        'pace_sec_per_km': _metric(300), 'avg_hr_weighted': _metric(170),
        'avg_power_weighted': _metric(300),
    }]})
    reference, _, reason = select_automatic_reference(
        frame, interval_target, target_analysis, lambda row: _analysis(row))
    assert reference is None
    assert reason['rule'] == 'no_candidate_with_common_record_evidence'


def test_tempo_reference_uses_main_segment_and_applied_category():
    target = _row(30, '2026-06-10', category='tempo_run', distance=16.0,
                  duration_min=90.0)
    older = _row(31, '2026-05-01', category='tempo_run', distance=14.0,
                 duration_min=80.0)
    closer = _row(32, '2026-06-01', category='tempo_run', distance=15.0,
                  duration_min=85.0)
    frame = pd.DataFrame([target, older, closer])

    def tempo_analysis(row, distance, timer, pace):
        work = {'tempo_work_segment': {
            'distance_m': distance, 'timer_sec': timer,
            'pace_sec_per_km': _metric(pace, timer),
            'avg_hr_weighted': _metric(165, timer),
            'avg_power_weighted': _metric(280, timer),
        }}
        return _analysis(row, work=work)

    target_analysis = tempo_analysis(target, 10000, 3000, 300)
    analyses = {
        31: tempo_analysis(older, 7000, 2100, 320),
        32: tempo_analysis(closer, 9500, 2850, 305),
    }
    reference, _, reason = select_automatic_reference(
        frame, target, target_analysis, lambda row: analyses[int(row['activity_id'])])
    assert str(reference['activity_id']) == '32'
    assert reason['scope'] == '主工作段'
    metrics = comparison_metrics(target_analysis)
    assert metrics['pace_sec_per_km'] == 300  # 不使用整场 500 秒/公里
    assert metrics['avg_hr'] == 165
    assert metrics['completion_text'] == '1/1 主段有效'


def test_interval_metrics_merge_work_segments_with_time_weights():
    row = _row(40, '2026-06-10', category='intensity_run', distance=12.0)
    work = {'work': [
        {'distance_m': 1000, 'timer_sec': 300, 'pace_sec_per_km': _metric(300),
         'avg_hr_weighted': _metric(150), 'avg_power_weighted': _metric(250)},
        {'distance_m': 1000, 'timer_sec': 300, 'pace_sec_per_km': _metric(300),
         'avg_hr_weighted': _metric(160), 'avg_power_weighted': _metric(270)},
    ]}
    metrics = comparison_metrics(_analysis(row, work=work))
    assert metrics['scope'] == '主工作段合计'
    assert metrics['distance_m'] == 2000 and metrics['timer_sec'] == 600
    assert metrics['pace_sec_per_km'] == 300
    assert metrics['avg_hr'] == 155 and metrics['avg_power'] == 260
    assert metrics['completion_text'] == '2/2 工作段有效'
    assert metrics['stability_pace_sec'] == 0


def test_failed_candidate_is_skipped_and_reference_failure_can_degrade():
    target = _row(50, '2026-06-10')
    good = _row(51, '2026-05-01')
    failed = _row(52, '2026-06-01')
    frame = pd.DataFrame([target, good, failed])

    def builder(row):
        if int(row['activity_id']) == 52:
            raise RuntimeError('FIT unavailable')
        return _analysis(row)

    reference, _, _ = select_automatic_reference(
        frame, target, _analysis(target), builder)
    assert str(reference['activity_id']) == '51'


def test_race_comparison_differences_directions_units_and_common_checkpoint():
    target = _row(60, '2026-06-10', distance=21.0, duration_min=105.0)
    reference = _row(61, '2026-06-01', distance=21.1, duration_min=106.0)
    target_analysis = _analysis(target, pace=300, hr=170, power=290,
                                pa_hr=-5.0, first_pace=295, second_pace=310)
    reference_analysis = _analysis(reference, pace=301.4, hr=168, power=280,
                                   pa_hr=-4.5, first_pace=300, second_pace=312)
    target_analysis['race']['checkpoints'][0]['record_precise']['elapsed_sec'] = 3000
    reference_analysis['race']['checkpoints'][0]['record_precise']['elapsed_sec'] = 3030
    comparison = build_comparison(target, target_analysis, reference, reference_analysis)
    assert comparison['status'] == 'ok' and comparison['comparison_label'] == '同类参照'
    assert len(comparison['target_analysis_hash']) == 64
    assert len(comparison['reference_analysis_hash']) == 64
    rows = {row['key']: row for row in comparison['metrics']}
    assert rows['comparison_distance']['delta'] == -100.0  # 内部保留米
    assert rows['comparison_distance']['delta_text'] == '−0.10 公里'
    assert rows['comparison_distance']['direction'] == '更短'
    assert rows['pace']['delta'] == pytest.approx(-1.4)
    assert rows['pace']['delta_text'] == '快 1 秒/公里'
    assert rows['pace']['direction'] == '更快'
    assert rows['hr']['delta_text'] == '高 2 次/分'
    assert rows['power']['delta_text'] == '高 10 瓦'
    assert rows['elapsed']['delta_text'] == '少 1:00'
    assert rows['pa_hr']['delta_text'] == '−0.5 个百分点'
    assert rows['checkpoint_10']['delta_text'] == '少 0:30'
    assert rows['checkpoint_10']['direction'] == '更早到达'
    assert '不构成确定能力变化' in comparison['conditions']['note']


def test_cross_category_explicit_comparison_uses_whole_activity_common_scope():
    target = _row(70, '2026-06-10', category='tempo_run', distance=16.0)
    reference = _row(71, '2026-06-01', category='easy_run', distance=15.0)
    target_analysis = _analysis(target, pace=330, hr=160, power=270, work={
        'tempo_work_segment': {
            'distance_m': 10000, 'timer_sec': 3000,
            'pace_sec_per_km': _metric(300, 3000),
            'avg_hr_weighted': _metric(170, 3000),
            'avg_power_weighted': _metric(300, 3000),
        }})
    comparison = build_comparison(
        target, target_analysis, reference, _analysis(reference, pace=360), explicit=True)
    assert comparison['comparison_label'] == '非同类参照'
    assert comparison['scope'] == '整场'
    pace = next(row for row in comparison['metrics'] if row['key'] == 'pace')
    assert pace['current'] == 500  # 用整场 500，而不是节奏主段 300
    assert comparison['selection'] == 'manual'


def test_comparison_table_is_fixed_python_html_not_markdown():
    target = _row(80, '2026-06-10')
    reference = _row(81, '2026-06-01')
    comparison = build_comparison(
        target, _analysis(target, pace=290), reference, _analysis(reference, pace=300))
    from src.focus_analysis import render_comparison_table
    table = render_comparison_table(comparison)
    assert '<table class="comparison-table">' in table
    assert '<th>差值（本次−参照）</th>' in table
    assert '快 10 秒/公里' in table
    assert '|---|' not in table and '<p>|' not in table
    assert '不直接判定能力变化' in table


def test_markdown_pipe_table_fallback_and_xss_filter():
    from src.analysis_report import markdown_to_html
    rendered = markdown_to_html(
        '## 标题\n\n| 指标 | **结果** |\n|---|---:|\n| 配速 | **5:00** |\n\n'
        '- 项目\n\n---\n<script>alert(1)</script><p onclick="bad">正文</p>')
    assert '<table><thead><tr><th>指标</th><th><strong>结果</strong></th>' in rendered
    assert '<td><strong>5:00</strong></td>' in rendered
    assert rendered.count('</table>') == 1
    assert '<p>|' not in rendered and '|---|' not in rendered
    assert '<h2>标题</h2>' in rendered and '<ul>' in rendered and '<hr>' in rendered
    assert '<script' not in rendered and 'onclick=' not in rendered


def test_explicit_reference_fit_failure_degrades_main_report(tmp_path, monkeypatch):
    import main
    from src.focus_analysis import FocusError

    target = _row(90, '2026-06-10', title='目标比赛')
    reference = _row(91, '2026-06-01', title='参照比赛')
    frame = pd.DataFrame([target, reference])
    target_analysis = _analysis(target)
    captured = {}

    monkeypatch.setattr(main, 'ensure_report_assets', lambda _: None)
    monkeypatch.setattr('src.activity_overrides.apply_activity_overrides', lambda data: data)
    monkeypatch.setattr('src.activity_overrides.load_activity_overrides', lambda: {})
    monkeypatch.setattr('src.race_plans.load_race_plan', lambda _: None)
    monkeypatch.setattr('src.runner_notes.resolve_runner_note', lambda *args, **kwargs: None)

    def build(row, **kwargs):
        if str(row['activity_id']) == '91':
            raise FocusError('FIT_DOWNLOAD_FAILED', '测试参照 FIT 不可用')
        return target_analysis

    def resolve(*args, **kwargs):
        captured['comparison'] = kwargs['comparison']
        return '', 'KimiWork'

    def render(*args, **kwargs):
        captured['render_comparison'] = kwargs['comparison']
        return tmp_path / 'focus.html'

    monkeypatch.setattr('src.focus_analysis.build_record_analysis', build)
    monkeypatch.setattr('src.focus_analysis.resolve_focus_llm', resolve)
    monkeypatch.setattr('src.focus_analysis.render_focus_html', render)
    main._run_reports(frame, tmp_path, {}, False, None, False, 188, 60,
                      focus_analyze='90', compare_to='91')
    assert captured['comparison']['status'] == 'unavailable'
    assert captured['comparison']['selection'] == 'manual'
    assert captured['comparison']['reference']['activity_id'] == '91'
    assert captured['render_comparison'] is captured['comparison']


@pytest.fixture()
def focus_iso(tmp_path, monkeypatch):
    monkeypatch.setenv('POWERFUN_FIT_DIR', str(tmp_path / 'fit'))
    monkeypatch.setenv('POWERFUN_CACHE_DIR', str(tmp_path / 'cache'))
    monkeypatch.setenv('POWERFUN_LLM_RUNTIME_DIR', str(tmp_path / 'llm'))
    import importlib
    import src.config as config
    importlib.reload(config)
    monkeypatch.setattr('src.focus_analysis.DEFAULT_CONFIG', config.DEFAULT_CONFIG)
    monkeypatch.setattr('src.focus_analysis.USER_CONFIG', config.USER_CONFIG)
    from conftest import PROJECT_ROOT
    fit_bytes = (PROJECT_ROOT / 'tests' / 'fixtures' / '659451010.fit').read_bytes()
    monkeypatch.setattr('src.focus_analysis.obtain_fit_bytes', lambda *args, **kwargs: fit_bytes)
    return tmp_path


def test_same_reference_cache_hit_and_reference_change_invalidates(focus_iso):
    from src.focus_analysis import build_record_analysis, resolve_focus_llm
    from tests.test_focus_analysis import VALID_RESPONSE

    target = _row(659451010, '2026-11-06 19:20:00', category='easy_run', distance=15.11)
    reference = _row(101, '2026-11-01', category='easy_run')
    target_analysis = build_record_analysis(target)
    reference_analysis = _analysis(reference)
    comparison = build_comparison(target, target_analysis, reference, reference_analysis)

    assert resolve_focus_llm(target_analysis, target, None, comparison=comparison) is None
    response = focus_iso / 'llm' / 'focus' / '659451010' / 'response.md'
    response.write_text(VALID_RESPONSE, encoding='utf-8')
    assert resolve_focus_llm(target_analysis, target, None, response_path=str(response),
                             comparison=comparison) is not None
    assert resolve_focus_llm(target_analysis, target, None, comparison=comparison) is not None

    other_reference = _row(102, '2026-10-01', category='easy_run')
    other_comparison = build_comparison(
        target, target_analysis, other_reference, _analysis(other_reference))
    assert resolve_focus_llm(target_analysis, target, None,
                             comparison=other_comparison) is None

    changed_analysis = copy.deepcopy(reference_analysis)
    changed_analysis['internal_fact_marker'] = '参照分析事实已变化'
    changed_comparison = build_comparison(
        target, target_analysis, reference, changed_analysis)
    assert changed_comparison['metrics'] == comparison['metrics']  # 仅哈希变化也应失效
    assert resolve_focus_llm(target_analysis, target, None,
                             comparison=changed_comparison) is None
