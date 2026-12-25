"""PowerFun 6.0 F2—F7：record 确定性内核测试

手算短序列固定以下口径（不得改动实现来迁就测试）：
- 时间加权：心率/功率按有效采样区间时长加权，非 record 条数算术平均；
- 暂停：timer 事件区间从权重与分母中扣除；
- 长缺口（> 5s）：不插值、不计入加权分母；
- 三时间口径：moving 仅官方字段，缺失恒 None；
- 精确 Pa:Hr：中点按累计距离定位，覆盖率 < 90% 返回 insufficient_data；
- 血缘：每个指标带 value_kind/source/selection_id/time_basis/weighting/
  coverage/missing_reason/algorithm_version；
- 缺失值保持 None，绝不补 0。
"""

from datetime import datetime, timedelta

import pytest

from src.fit_record_analyzer import (
    FIT_RECORD_ANALYZER_VERSION, PA_HR_MIN_COVERAGE,
    FitRecordAnalyzer, FitRecordParseError,
)
from conftest import PROJECT_ROOT

T0 = datetime(2026, 11, 6, 12, 0, 0)  # UTC stub 起点


class StubMsg:
    def __init__(self, d):
        self.d = d

    def get_value(self, name, default=None):
        return self.d.get(name, default)


class StubFit:
    """最小 fit 对象：{消息类型: [StubMsg]}"""

    def __init__(self, msgs):
        self.msgs = msgs

    def get_messages(self, name):
        return iter(self.msgs.get(name, []))


def _rec(t_sec, dist=None, hr=None, power=None, cadence=None):
    return StubMsg({'timestamp': T0 + timedelta(seconds=t_sec), 'distance': dist,
                    'heart_rate': hr, 'power': power, 'cadence': cadence})


def _session(elapsed=100.0, timer=90.0, moving=None, dist=1000.0):
    return StubMsg({'start_time': T0, 'total_elapsed_time': elapsed,
                    'total_timer_time': timer, 'total_moving_time': moving,
                    'total_distance': dist, 'avg_heart_rate': 150,
                    'max_heart_rate': 170, 'num_laps': 1})


def _analyzer(recs, sessions=None, laps=None, events=None, **kw):
    fit = StubFit({'record': recs, 'session': sessions or [_session()],
                   'lap': laps or [], 'event': events or []})
    return FitRecordAnalyzer(fit, 'test_activity', **kw)


# ------------------------------------------------------------------
# 手算时间加权（证明非条数算术平均）
# ------------------------------------------------------------------
def test_time_weighting_hand_computed():
    """t=0,1,3,4,5s，hr=[100,110,120,None,130]。

    权重（端点约定：末样本权重 0）= [1,2,1,0,0]，
    加权均值 = (100×1 + 110×2 + 120×1) / (1+2+1) = 440/4 = 110.0；
    条数算术平均 = 460/4 = 115.0 —— 两者不同即证明时间加权。
    """
    an = _analyzer([
        _rec(0, dist=0, hr=100), _rec(1, dist=1, hr=110),
        _rec(3, dist=3, hr=120), _rec(4, dist=4, hr=None),
        _rec(5, dist=5, hr=130),
    ])
    sel = an._analyze_selection('full_activity')
    assert sel['status'] == 'ok'
    assert sel['avg_hr_weighted']['value'] == pytest.approx(110.0, abs=1e-9)
    assert sel['avg_hr_weighted']['value'] != 115.0
    assert sel['avg_hr_weighted']['weighting'] == 'time_weighted'
    # 缺失心率不补 0：None 样本权重 0，不计入分子分母
    assert sel['avg_hr_weighted']['value'] == (100 * 1 + 110 * 2 + 120 * 1) / 4


def test_pause_excluded_from_weight_and_timer():
    """暂停区间 [1.5, 2.5]s：interval [1,2] 重叠 0.5s，权重 0.5；[2,3] 重叠 1s，权重 0。"""
    events = [StubMsg({'timestamp': T0 + timedelta(seconds=1.5), 'event': 'timer',
                       'event_type': 'stop_all'}),
              StubMsg({'timestamp': T0 + timedelta(seconds=2.5), 'event': 'timer',
                       'event_type': 'start'})]
    an = _analyzer([_rec(0, dist=0, hr=100), _rec(1, dist=1, hr=110),
                    _rec(2, dist=2, hr=120), _rec(3, dist=3, hr=130)], events=events)
    sel = an._analyze_selection('full_activity')
    # interval [0,1] w=1；[1,2] 与暂停 [1.5,2.5] 重叠 0.5 → w=0.5；
    # [2,3] 重叠 0.5 → w=0.5；端点 0。timer = 2.0
    assert sel['timer_sec'] == pytest.approx(2.0, abs=1e-6)
    # 加权心率 = (100×1 + 110×0.5 + 120×0.5) / 2.0 = 215/2 = 107.5
    assert sel['avg_hr_weighted']['value'] == pytest.approx(107.5, abs=1e-6)


def test_long_gap_no_interpolation():
    """长缺口（>5s）：缺口不计入 timer/加权分母，elapsed 保留缺口。"""
    an = _analyzer([_rec(0, dist=0, hr=100), _rec(1, dist=10, hr=110),
                    _rec(2, dist=20, hr=120),
                    _rec(20, dist=30, hr=130), _rec(21, dist=40, hr=140)])
    sel = an._analyze_selection('full_activity')
    assert sel['status'] == 'ok'
    assert sel['elapsed_sec'] == pytest.approx(21.0, abs=1e-6)
    # timer = 1+1 + 0(长缺口) + 1 + 0(端点) = 3
    assert sel['timer_sec'] == pytest.approx(3.0, abs=1e-6)
    assert len(sel['long_gaps_inside']) == 1
    assert sel['long_gaps_inside'][0]['duration_sec'] == pytest.approx(18.0, abs=1e-6)


# ------------------------------------------------------------------
# 验收问题 6：暂停与记录缺口分列，不混报
# ------------------------------------------------------------------
def test_pause_gaps_separated_from_record_gaps():
    """暂停 [3,12]s 造成的长缺口（2→13）不计入 record_gaps；
    非暂停长缺口（14→24）保留为记录缺口。"""
    events = [StubMsg({'timestamp': T0 + timedelta(seconds=3), 'event': 'timer',
                       'event_type': 'stop_all'}),
              StubMsg({'timestamp': T0 + timedelta(seconds=12), 'event': 'timer',
                       'event_type': 'start'})]
    an = _analyzer([_rec(0, dist=0, hr=100), _rec(1, dist=10, hr=105),
                    _rec(2, dist=20, hr=110),
                    _rec(13, dist=30, hr=115), _rec(14, dist=40, hr=120),
                    _rec(24, dist=50, hr=125), _rec(25, dist=60, hr=130)],
                   events=events)
    t = an._whole_time()
    assert len(t['pauses']) == 1
    assert len(t['gaps']) == 2                       # 全部长缺口（含暂停重叠）
    assert len(t['record_gaps']) == 1                # 仅非暂停缺口
    assert t['record_gaps'][0]['start'] == (T0 + timedelta(seconds=14)).isoformat()
    anom = an._anomalies()
    assert anom['gaps']['count'] == 1
    assert anom['gaps']['pause_overlapped_count'] == 1
    assert '暂停' in (anom['gaps'].get('note') or '')


def test_display_series_flags_gap_breaks():
    """长缺口后的 display 桶必须带 gap_before=True（曲线拆段依据）。
    采样 1s（< 5s 阈值），90s 处存在 60s 长缺口。"""
    recs = [_rec(t, dist=t, hr=100) for t in range(0, 91)]
    recs += [_rec(t, dist=t - 40, hr=150) for t in range(150, 191)]
    an = _analyzer(recs)
    d = an.analyze()['display']
    flags = {p['elapsed_sec']: p['gap_before'] for p in d['series']}
    assert not flags[0], "首个桶不应有断线标记"
    # 90–150s 缺口后的第一个桶（150s）必须断线；缺口前桶不断
    assert flags[150] is True
    assert flags[60] is False


# ------------------------------------------------------------------
# 验收问题 5：FIT workout_step 标记映射 / 赛段边界精确化 / record 判定
# ------------------------------------------------------------------
def _wkt_step(intensity, dur_type, dur_val, name=None):
    return StubMsg({'intensity': intensity, 'duration_type': dur_type,
                    'duration_value': dur_val, 'wkt_step_name': name})


def test_fit_marked_segments_from_workout_steps():
    """合成带 workout_step 标记的 FIT：active 400m → rest 60s → active 400m。

    record 1m/s 连续采样（t=dist）；rest 60s 按时间轴精确映射。
    间歇课型无人工配置时必须走 FIT 标记路径，不得 segment_definition_missing。
    """
    recs = [_rec(t, dist=t, hr=150 + (t % 50)) for t in range(0, 861)]
    fit = StubFit({'record': recs, 'session': [_session()],
                   'lap': [], 'event': [],
                   'workout_step': [
                       _wkt_step('active', 'distance', 400, '快速 400m'),
                       _wkt_step('rest', 'time', 60),
                       _wkt_step('active', 'distance', 400, '快速 400m'),
                   ]})
    an = FitRecordAnalyzer(fit, 'test_marked', override={'category': 'intensity_run'})
    segs = an.analyze()['segments']
    assert segs['status'] == 'ok'
    assert segs['evidence'] == 'fit_marked'
    assert len(segs['work']) == 2
    assert len(segs['recovery']) == 1
    # 工作段距离精确映射（400m  each）；配速 = 400s / 0.4km = 1000 s/km
    for w in segs['work']:
        assert w['distance_m'] == pytest.approx(400.0, abs=1e-6)
        assert w['pace_sec_per_km']['value'] == pytest.approx(1000.0, abs=1e-6)
        assert w['label'] == '快速 400m'
    # 恢复段覆盖 60s 停表墙钟（边界钳到 record：401–461）
    rec = segs['recovery'][0]
    assert rec['duration_sec'] == pytest.approx(60.0, abs=1e-6)
    assert rec['hr_at_start'] is not None and rec['hr_at_end'] is not None


def test_fit_marked_segments_unsupported_duration_returns_none():
    """duration_type 不支持 / 缺失 → 返回 None（不猜测）。"""
    recs = [_rec(t, dist=t, hr=150) for t in range(0, 200)]
    fit = StubFit({'record': recs, 'session': [_session()], 'lap': [], 'event': [],
                   'workout_step': [_wkt_step('active', 'open', None)]})
    an = FitRecordAnalyzer(fit, 'test', override={'category': 'intensity_run'})
    assert an._fit_marked_segments() is None
    # 无 workout_step 的普通文件同样 None（Garmin 现网导出即此事实）
    assert _analyzer([_rec(t, dist=t, hr=150) for t in range(10)]) \
        ._fit_marked_segments() is None


def test_segment_precise_boundary_refinement():
    """赛段边界在 record 距离轴线性精确化：距离用精确边界（非 record 钳制）。"""
    # dist = t²/10（加速），1s 采样
    recs = [_rec(t, dist=t * t / 10.0, hr=150) for t in range(0, 100)]
    an = _analyzer(recs)
    rp = an._segment_precise([r for r in an.timeline.records if r['dist'] is not None],
                             100.0, 301.0)
    assert rp['status'] == 'ok'
    assert rp['boundary_refined'] is True
    assert rp['distance_m'] == pytest.approx(201.0, abs=1e-6)
    # 起止墙钟为内插值（不落在任何 record 整数秒上）
    from datetime import datetime as _dt
    st = _dt.fromisoformat(rp['start_timestamp'])
    en = _dt.fromisoformat(rp['end_timestamp'])
    assert st.microsecond != 0 and en.microsecond != 0
    # 独立复算：dist=t²/10 → t = √(10·d)；配速 = (t(301)-t(100)) / 0.201
    import math
    expected_pace = round((math.sqrt(10 * 301.0) - math.sqrt(10 * 100.0)) / 0.201, 1)
    assert rp['timer_sec'] == pytest.approx(math.sqrt(3010.0) - math.sqrt(1000.0), abs=0.05)
    assert rp['pace_sec_per_km'] == pytest.approx(expected_pace, abs=1e-9)


def test_race_segment_deviation_from_record_pace():
    """比赛赛段判定以 record 精确配速重算（lap 判定仅参考）。"""
    recs = [_rec(t, dist=d, hr=150) for t, d in
            [(0, 0), (1, 50), (2, 150), (3, 250), (4, 350)]]
    plan = {
        'date': '2026-11-06', 'name': 'stub 测试赛', 'category': 'test',
        'target': '', 'strategy': '', 'weather_rule': '',
        'heat_threshold_c': 30.0, 'heat_pace_penalty_min_sec': 0,
        'heat_pace_penalty_max_sec': 0, 'heat_adjusted_target': None,
        'segments': [{'start_km': 0.0, 'end_km': 0.35,
                      'pace_min_sec': 200, 'pace_max_sec': 400, 'note': ''}],
        'checkpoints': [],
    }
    an = _analyzer(recs, race_plan=plan)
    seg = an.analyze()['race']['segments'][0]
    # record 精确配速 = 4s / 0.35km = 11.4 s/km → 快于窗口下限 → faster
    assert seg['record_precise']['pace_sec_per_km'] == pytest.approx(11.4, abs=1e-6)
    assert seg['record_deviation'] == 'faster'
    # 无 lap 时 lap 参考判定缺失（None），record 判定独立成立——lap 只作参考
    assert seg.get('deviation') is None


def test_segment_precise_long_gap_boundary_returns_uncertain():
    """赛段终点落在长缺口：结构化降级，不读取不存在的 timestamp。"""
    recs = [_rec(0, dist=0, hr=140), _rec(1, dist=100, hr=150),
            _rec(20, dist=200, hr=160), _rec(21, dist=300, hr=160)]
    plan = {
        'date': '2026-11-06', 'name': '长缺口测试', 'category': 'test',
        'target': '', 'strategy': '', 'weather_rule': '',
        'heat_threshold_c': 30.0, 'heat_pace_penalty_min_sec': 0,
        'heat_pace_penalty_max_sec': 0, 'heat_adjusted_target': None,
        'segments': [{'start_km': 0.1, 'end_km': 0.2,
                      'pace_min_sec': 200, 'pace_max_sec': 400, 'note': ''}],
        'checkpoints': [{'distance_km': 0.2, 'anchor_sec': 10,
                         'upper_sec': 20, 'action': ''}],
    }
    an = _analyzer(recs, race_plan=plan)
    race = an.analyze()['race']
    precise = race['segments'][0]['record_precise']
    assert precise['status'] == 'uncertain'
    assert precise['boundary_refined'] is False
    assert precise['pace_sec_per_km'] is None
    assert '长缺口' in precise['gap_reason']
    assert race['checkpoints'][0]['record_precise']['status'] == 'uncertain'


def test_manual_fit_segment_conflict_is_disclosed_with_manual_precedence():
    """人工与 FIT 标记边界不同：人工优先，同时输出机器可读冲突说明。"""
    recs = [_rec(t, dist=t, hr=150) for t in range(0, 861)]
    fit = StubFit({'record': recs, 'session': [_session()], 'lap': [], 'event': [],
                   'workout_step': [_wkt_step('active', 'distance', 400, 'FIT 工作段'),
                                    _wkt_step('rest', 'time', 60),
                                    _wkt_step('active', 'distance', 400)]})
    manual = {'category': 'intensity_run', 'work_segments': [{
        'label': '人工不同边界', 'start_local': '2026-11-06 20:00:00',
        'end_local': '2026-11-06 20:05:00'}]}
    segs = FitRecordAnalyzer(fit, 'conflict', override=manual).analyze()['segments']
    assert segs['evidence'] == 'manual_config'
    assert len(segs['work']) == 1
    assert segs['work'][0]['label'] == '人工不同边界'
    assert segs['conflict']['reason'] == 'manual_fit_segment_conflict'
    assert segs['conflict']['fit_marked_counts'] == {'work': 2, 'recovery': 1}
    assert '人工配置' in segs['conflict']['note']


# ------------------------------------------------------------------
# F6 三时间口径
# ------------------------------------------------------------------
def test_moving_only_official_never_fabricated():
    """官方 moving 缺失 → None + 原因；存在 → 记录值。不得由速度推算。"""
    an = _analyzer([_rec(0, dist=0, hr=100), _rec(5, dist=50, hr=110)],
                   sessions=[_session(elapsed=10.0, timer=10.0, moving=None)])
    t = an.analyze()['time']
    assert t['moving_sec']['value'] is None
    assert '缺失' in (t['moving_sec']['missing_reason'] or '')
    assert t['moving_sec']['value_kind'] == 'recorded'

    an2 = _analyzer([_rec(0, dist=0, hr=100), _rec(5, dist=50, hr=110)],
                    sessions=[_session(elapsed=10.0, timer=10.0, moving=8.0)])
    assert an2.analyze()['time']['moving_sec']['value'] == 8.0


def test_elapsed_timer_official_fields():
    an = _analyzer([_rec(0, dist=0, hr=100), _rec(5, dist=50, hr=110)],
                   sessions=[_session(elapsed=120.0, timer=100.0)])
    t = an.analyze()['time']
    assert t['elapsed_sec']['value'] == 120.0
    assert t['timer_sec']['value'] == 100.0
    assert t['elapsed_sec']['time_basis'] == 'elapsed'
    assert t['timer_sec']['time_basis'] == 'timer'


# ------------------------------------------------------------------
# 解析健壮性
# ------------------------------------------------------------------
def test_duplicate_timestamps_and_nonmonotonic_distance():
    an = _analyzer([
        _rec(0, dist=0, hr=100), _rec(1, dist=10, hr=110),
        _rec(1, dist=12, hr=115),      # 重复时间戳：保留最后
        _rec(2, dist=5, hr=120),       # 非单调距离：钳制
        _rec(3, dist=30, hr=130),
    ])
    assert an.timeline.duplicate_timestamps == 1
    assert an.timeline.nonmonotonic_distance == 1
    sel = an._analyze_selection('full_activity')
    assert sel['distance_m'] == pytest.approx(30.0 - 0, abs=1e-6)  # 钳制后 5→12


def test_empty_record_and_corrupt_fit():
    with pytest.raises(FitRecordParseError):
        _analyzer([])
    with pytest.raises(FitRecordParseError):
        FitRecordAnalyzer(b'not a fit file at all', 'x')


def test_missing_values_stay_none_with_reason():
    an = _analyzer([_rec(0, dist=0, hr=None), _rec(5, dist=50, hr=None)])
    sel = an._analyze_selection('full_activity')
    m = sel['avg_hr_weighted']
    assert m['value'] is None
    assert m['missing_reason']
    assert m['value'] != 0
    p = sel['pace_sec_per_km']
    # timer=5s（1 个 interval），dist=50m → 5 / 0.05 = 100 s/km
    assert p['value'] == pytest.approx(100.0, abs=1e-6)


# ------------------------------------------------------------------
# F3 精确 Pa:Hr（手算：-6.25%）
# ------------------------------------------------------------------
def _pa_hr_fixture(hr_second=160, drop_hr_in_second=False):
    """前 3000m 匀速 hr=150，后 3000m 匀速 hr=160（2s 采样，2m/样本）。

    中点 3000m 恰为后半起点。两半 timer 各 3000s/2998s、距离各 3000m/2998m，
    速度均为 1.0 m/s，理论 pct = (150/160 − 1) = −6.25%（精确）。
    """
    recs = []
    for i in range(1500):
        recs.append(_rec(2 * i, dist=2.0 * i, hr=150, power=300))
    for i in range(1500):
        hr = None if (drop_hr_in_second and i % 2 == 0) else hr_second
        recs.append(_rec(3000 + 2 * i, dist=3000 + 2.0 * i, hr=hr, power=300))
    return _analyzer(recs, sessions=[_session(elapsed=6020.0, timer=6020.0,
                                              dist=6000.0)])


def test_precise_pa_hr_hand_computed():
    an = _pa_hr_fixture()
    pa = an.analyze()['pa_hr']
    assert pa['status'] == 'ok'
    assert pa['pa_hr_pct'] == pytest.approx(-6.25, abs=0.01)
    assert pa['first_half']['distance_m'] == pytest.approx(3000.0, abs=1.0)
    assert pa['first_half']['avg_hr_weighted'] == pytest.approx(150.0, abs=0.1)
    assert pa['second_half']['avg_hr_weighted'] == pytest.approx(160.0, abs=0.1)
    assert pa['first_half']['hr_coverage'] >= PA_HR_MIN_COVERAGE
    assert pa['verdict'] == '有明显漂移'


def test_precise_pa_hr_insufficient_coverage():
    an = _pa_hr_fixture(drop_hr_in_second=True)  # 后半覆盖率 ~50% < 90%
    pa = an.analyze()['pa_hr']
    assert pa['status'] == 'insufficient_data'
    assert pa['reason'] == 'insufficient_coverage'
    assert 'pa_hr_pct' not in pa  # 不给伪精确值


def test_interval_pa_hr_not_applicable():
    an = _pa_hr_fixture()
    an.override = {'category': 'intensity_run'}
    ra = an.analyze()
    assert ra['pa_hr']['applicable'] is False
    assert ra['pa_hr']['reason'] == 'interval_not_applicable'
    assert ra['segments']['status'] == 'segment_definition_missing'


# ------------------------------------------------------------------
# F4 人工分组
# ------------------------------------------------------------------
def test_manual_work_recovery_segments():
    """工作段 100s 跑 400m、hr=160；恢复段 100s 走 100m、hr 140→120。"""
    recs = []
    for i in range(41):
        t = i * 5
        d = min(i * 20.0, 400.0) if t <= 100 else 400.0  # 工作段 100s 跑 400m
        hr = 160 if t <= 100 else max(160 - (t - 100) * 0.2, 120)
        recs.append(_rec(t, dist=d, hr=round(hr, 1), power=280))
    override = {
        'category': 'intensity_run',
        'work_segments': [{'label': 'w1', 'start_local': '2026-11-06 20:00:00',
                           'end_local': '2026-11-06 20:01:40'}],  # T0=12:00Z=20:00 local
        'recovery_segments': [{'label': 'r1', 'start_local': '2026-11-06 20:01:40',
                               'end_local': '2026-11-06 20:03:20'}],
    }
    an = _analyzer(recs, sessions=[_session(elapsed=200.0, timer=200.0)], override=override)
    segs = an.analyze()['segments']
    assert segs['status'] == 'ok'
    assert segs['evidence'] == 'manual_config'
    w = segs['work'][0]
    assert w['pace_sec_per_km']['value'] == pytest.approx(100 / 0.4, abs=1.0)
    assert w['avg_hr_weighted']['value'] == pytest.approx(160.0, abs=1.0)
    r = segs['recovery'][0]
    assert r['hr_at_start'] == pytest.approx(160.0, abs=1.0)
    assert r['hr_at_end'] == pytest.approx(140.0, abs=1.0)  # 160 − 100s×0.2
    assert r['hr_drop'] == pytest.approx(20.0, abs=1.0)


# ------------------------------------------------------------------
# F7 血缘完整性
# ------------------------------------------------------------------
def test_metric_lineage_complete():
    an = _analyzer([_rec(0, dist=0, hr=100, power=300), _rec(5, dist=50, hr=110, power=310)])
    ra = an.analyze()
    for sel_id, sel in ra['metrics'].items():
        for key in ('pace_sec_per_km', 'avg_hr_weighted', 'avg_power_weighted'):
            m = sel.get(key)
            if not isinstance(m, dict):
                continue
            for field in ('value', 'unit', 'value_kind', 'source', 'selection_id',
                          'time_basis', 'weighting', 'coverage', 'missing_reason',
                          'algorithm_version'):
                assert field in m, f'{sel_id}.{key} 缺血缘字段 {field}'
            assert m['algorithm_version'] == FIT_RECORD_ANALYZER_VERSION
            if m['value'] is None:
                assert m['missing_reason'], f'{sel_id}.{key} 缺失必须有原因'


def test_display_downsampled_without_gps():
    an = _pa_hr_fixture()
    d = an.analyze()['display']
    assert '降采样' in d['note']
    assert 'GPS' in d['note']
    for pt in d['series']:
        assert 'lat' not in pt and 'lon' not in pt and 'position' not in pt


# ------------------------------------------------------------------
# 真实 fixture 集成：659451010 节奏跑锚点
# ------------------------------------------------------------------
def test_real_fit_tempo_anchor():
    raw = (PROJECT_ROOT / 'tests' / 'fixtures' / '659451010.fit').read_bytes()
    an = FitRecordAnalyzer(raw, '659451010',
                           override={'category': 'tempo_run', 'pa_hr_laps': [4, 9]})
    ra = an.analyze()
    pa = ra['pa_hr']
    # lap 参考值沿用标准深析同一实现（锚点 -6.14%）
    assert pa['lap_reference'] is not None
    assert round(pa['lap_reference']['pa_hr_pct'], 2) == -6.14
    # record 精确值独立存在，不要求等于 lap 参考值
    assert pa['status'] == 'ok'
    assert isinstance(pa['pa_hr_pct'], float)
    assert pa['first_half']['hr_coverage'] >= PA_HR_MIN_COVERAGE
    assert pa['second_half']['hr_coverage'] >= PA_HR_MIN_COVERAGE
    # 三口径
    assert ra['time']['moving_sec']['value'] is None
    assert ra['time']['elapsed_sec']['value'] > ra['time']['timer_sec']['value']
    # 16 圈
    assert len(an.laps) == 16
    # 节奏工作段在 pa_hr_laps 上精确化
    assert ra['segments']['tempo_work_segment']['lap_range'] == [4, 9]
    # 差异双值展示
    assert pa['difference']['lap_pct'] == -6.14
    assert isinstance(pa['difference']['record_minus_lap_pct_point'], float)
    assert pa['difference']['supported_reasons']
