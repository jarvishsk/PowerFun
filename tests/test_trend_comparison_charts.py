"""PowerFun 6.2：综合报告展示窗口与向后滚动 5 次均线测试。"""

import numpy as np
import pandas as pd

from src.chart_generator import ChartGenerator


def test_training_effect_uses_latest_activity_six_month_window_without_mutating_data():
    dates = pd.to_datetime(['2020-01-01', '2020-05-21', '2020-05-22', '2020-11-22'])
    frame = pd.DataFrame({
        'date': dates,
        'title': ['过旧', '窗口外', '窗口边界', '最新'],
        'aerobic_training_effect': [2.0, 2.1, 3.0, 4.0],
        'anaerobic_training_effect': [0.1, 0.2, 0.3, 0.4],
        'vO2_max': [45.0, 46.0, 47.0, 48.0],
    })
    original = frame.copy(deep=True)
    chart = ChartGenerator().create_training_effect_chart(frame)
    assert len(chart['data']) == 3  # 合计、有氧、VO2max 共用同一窗口
    for trace in chart['data']:
        trace_dates = pd.to_datetime(trace['x'])
        assert list(trace_dates) == list(dates[2:])
    pd.testing.assert_frame_equal(frame, original)


def test_training_effect_window_is_anchored_to_snapshot_not_machine_now():
    frame = pd.DataFrame({
        'date': pd.to_datetime(['2019-12-01', '2020-06-01']),
        'title': ['旧', '新'], 'aerobic_training_effect': [2.0, 3.0],
        'anaerobic_training_effect': [0.0, 0.0], 'vO2_max': [40.0, 41.0],
    })
    chart = ChartGenerator().create_training_effect_chart(frame)
    assert len(chart['data'][0]['x']) == 2


def test_vr_gct_backward_rolling_five_valid_samples_with_missing_and_unsorted_input():
    # 故意乱序。排序后 VR 有效序列为 1、2、4、5、6、7；第 3 天缺失。
    frame = pd.DataFrame({
        'date': pd.to_datetime(['2026-01-06', '2026-01-01', '2026-01-03',
                                '2026-01-02', '2026-01-05', '2026-01-04',
                                '2026-01-07']),
        'vertical_ratio': [6.0, 1.0, np.nan, 2.0, 5.0, 4.0, 7.0],
        'ground_contact_time': [70.0, 10.0, 30.0, np.nan, 50.0, 40.0, np.nan],
    })
    original = frame.copy(deep=True)
    chart = ChartGenerator().create_vr_gct_trend_chart(frame)
    assert len(chart['data']) == 4
    vr_raw, vr_avg, gct_raw, gct_avg = chart['data']
    assert vr_raw['opacity'] < 1 and vr_avg['line']['width'] == vr_raw['line']['width'] == 1
    assert gct_raw['opacity'] < 1 and gct_avg['line']['width'] == gct_raw['line']['width'] == 1
    assert vr_avg['mode'] == gct_avg['mode'] == 'lines'
    assert vr_raw['mode'] == gct_raw['mode'] == 'lines+markers'
    assert vr_avg['line']['color'] != vr_raw['line']['color']
    assert gct_avg['line']['color'] != gct_raw['line']['color']

    # 第 5 天只有 4 个 VR 有效样本，不能出均值。
    assert np.isnan(vr_avg['y'][4])
    # 第 6 天：mean(1,2,4,5,6)=3.6；绝不能使用第 7 天的未来值 7。
    assert vr_avg['y'][5] == 3.6
    # 第 7 天：mean(2,4,5,6,7)=4.8。
    assert vr_avg['y'][6] == 4.8
    # GCT 独立跳过自己的缺失：第 6 天 mean(10,30,40,50,70)=40。
    assert gct_avg['y'][5] == 40.0
    assert np.isnan(gct_avg['y'][6])
    # 原始值保留，缺失不填 0；两个原始序列悬浮均带单次值与均线。
    assert np.allclose(vr_raw['y'], [1.0, 2.0, np.nan, 4.0, 5.0, 6.0, 7.0],
                       equal_nan=True)
    assert np.isnan(gct_raw['y'][1])  # 第 2 天 GCT 缺失，第 3 天有效值 30 保留
    assert '垂直振幅比: %{y:.1f}%' in vr_raw['hovertemplate']
    assert '近 5 次均线: %{customdata:.1f}%' in vr_raw['hovertemplate']
    assert '触地时间: %{y:.0f} ms' in gct_raw['hovertemplate']
    assert '近 5 次均线: %{customdata:.0f} ms' in gct_raw['hovertemplate']
    pd.testing.assert_frame_equal(frame, original)


def test_vr_gct_rolling_average_absent_before_five_samples():
    frame = pd.DataFrame({
        'date': pd.to_datetime(['2026-01-01', '2026-01-02', '2026-01-03', '2026-01-04']),
        'vertical_ratio': [7.0, 7.2, 7.1, 7.3],
        'ground_contact_time': [220.0, 221.0, 219.0, 218.0],
    })
    chart = ChartGenerator().create_vr_gct_trend_chart(frame)
    assert all(np.isnan(value) for value in chart['data'][1]['y'])
    assert all(np.isnan(value) for value in chart['data'][3]['y'])


def test_beats_per_km_rolling_five_and_overall_average_mix_all_categories():
    # 排序后的 beats/km 为 600、650、840、660、700、720；轻松跑均值仅 630。
    frame = pd.DataFrame({
        'date': pd.to_datetime(['2026-01-01', '2026-01-02', '2026-01-03',
                                '2026-01-04', '2026-01-05', '2026-01-06']),
        'title': ['轻松 1', 'LSD 1', '比赛', '轻松 2', '有氧', 'LSD 2'],
        'category': ['easy_run', 'lsd', 'half_marathon', 'easy_run', 'aerobic_run', 'lsd'],
        'category_name': ['轻松跑', 'LSD', '半马', '轻松跑', '有氧耐力', 'LSD'],
        'avg_hr': [120.0, 130.0, 140.0, 165.0, 140.0, 120.0],
        'avg_pace_sec': [300.0, 300.0, 360.0, 240.0, 300.0, 360.0],
        'min_temperature': [10.0] * 6,
        'max_temperature': [12.0] * 6,
    }).iloc[[2, 0, 5, 1, 4, 3]].reset_index(drop=True)  # 故意乱序
    original = frame.copy(deep=True)

    chart = ChartGenerator().create_beats_per_km_chart(frame)
    average = next(trace for trace in chart['data'] if trace['name'] == '近 5 次均线（全跑类）')

    assert average['line']['width'] == 1
    assert average['mode'] == 'lines'
    assert list(pd.to_datetime(average['x'])) == list(pd.to_datetime([
        '2026-01-01', '2026-01-02', '2026-01-03',
        '2026-01-04', '2026-01-05', '2026-01-06',
    ]))
    assert np.allclose(average['y'], [np.nan, np.nan, np.nan, np.nan, 690.0, 714.0],
                       equal_nan=True)
    assert chart['layout']['annotations'][0]['text'] == 'Avg: 695 beats/km'
    assert chart['_beats_km_filter']['visibility_matrix']['all'] == [True] * 5
    for key, visibility in chart['_beats_km_filter']['visibility_matrix'].items():
        assert len(visibility) == 5
        if key != 'all':
            assert visibility[-1] is False
    pd.testing.assert_frame_equal(frame, original)
