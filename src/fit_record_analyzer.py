"""PowerFun 6.0 F2—F7：FIT record 确定性分析层

职责（PRD 5.2）：
- 解析已校验 FIT 的 record／session／lap／event 消息，构建统一时间轴；
- 时间口径三口径（F6）：elapsed（含暂停）／timer（扣显式暂停）／moving（仅官方字段，
  缺失恒为 None，绝不用速度阈值冒充）；
- 心率／功率按有效采样区间时长加权，不做 record 条数算术平均（F2）；
- 显式暂停与超过阈值的长缺口不跨段插值、不连成正常变化（F2）；
- 精确 Pa:Hr（F3）：按累计有效距离找中点，双值展示（lap 参考 vs record 精确），
  覆盖率默认 90%，不足返回 insufficient_data，不给伪精确值；
- 间歇／节奏工作段与恢复段（F4）：仅使用人工配置或 FIT 明确标记，无证据返回
  segment_definition_missing，绝不按阈值猜组；
- 比赛精细复盘（F5）：复用 src/race_plans.py 计划与计划证据语义，检查点/赛段精确到
  record 位置，长缺口处返回不确定；异常模块只输出可复核事实；
- 数据血缘（F7）：每个指标携带 value/unit/value_kind/source/selection_id/
  time_basis/weighting/coverage/missing_reason/algorithm_version。

原始逐秒数组与 GPS 坐标不离开本模块的 display 降采样之外——
display 降采样序列同样不含 GPS；LLM request 只接收 focus_analysis 的白名单摘要。
"""

import io
import logging
from datetime import datetime, timedelta
from typing import Optional

import fitparse

logger = logging.getLogger("PowerFun.fit_record_analyzer")

# ============================================================
# 版本与阈值（集中配置，全部进入 analysis hash）
# ============================================================
# v2（2026-11-19 验收返工）：暂停/记录缺口分列、Pa:Hr 全精度计算、
# display 断线标记、赛段边界精确化 + record 判定、workout_step 标记映射
FIT_RECORD_ANALYZER_VERSION = 3
RECORD_ANALYZER_SCHEMA_VERSION = 2

# 相邻 record 间隔超过该值视为长缺口：不插值、不计入任何加权分母
RECORD_GAP_THRESHOLD_SEC = 5.0
# 短缺口上限（<=）：仅允许时间/距离边界线性精确化；心率/功率仍不虚构
SHORT_GAP_MAX_SEC = 5.0
# record 精确 Pa:Hr 每半有效心率覆盖率下限
PA_HR_MIN_COVERAGE = 0.90
# Pa:Hr 最短距离（沿用标准深析口径）
PA_HR_MIN_DISTANCE_M = 3000.0
# 异常事实核验：心率持续超阈值（沿用既有 max_hr 配置之上限口径）
HR_ANOMALY_THRESHOLD_OFFSET_BPM = 2.0   # > max_hr + 2
HR_ANOMALY_MIN_DURATION_SEC = 10.0      # 持续异常最小时长；短于此为单点尖峰
# 本地时区（配置时间戳用，Asia/Shanghai 固定偏移，无 DST）
LOCAL_TZ = timedelta(hours=8)

# 数据有效性合理域（与 src.config 校验口径一致）
MIN_REASONABLE_HR = 40
MAX_REASONABLE_HR = 220

# 图表降采样桶宽（秒）；仅影响 display，不影响任何指标
DISPLAY_BUCKET_SEC = 30
DISPLAY_MAX_POINTS = 400


class FitRecordParseError(Exception):
    """FIT record 解析失败或 record 为空（FIT_PARSE_FAILED / FIT_RECORD_EMPTY）。"""


# ============================================================
# 数据血缘辅助（F7）
# ============================================================
def metric(value, unit: str, value_kind: str, source: str, selection_id: str,
           time_basis: str, weighting: str, coverage: Optional[float],
           missing_reason: Optional[str], algorithm_version: int,
           extra: Optional[dict] = None) -> dict:
    """构造带完整血缘的指标项；缺失值保持 None 并给出原因。"""
    m = {
        'value': value,
        'unit': unit,
        'value_kind': value_kind,          # recorded | aggregated | inferred
        'source': source,                  # FIT record | FIT lap/session | Garmin 汇总 | 人工配置 | race plan | 跑者自述 | 模型解释
        'selection_id': selection_id,
        'time_basis': time_basis,          # elapsed | timer | moving
        'weighting': weighting,            # time_weighted | none | distance_sum
        'coverage': coverage,
        'missing_reason': missing_reason,
        'algorithm_version': algorithm_version,
    }
    if extra:
        m.update(extra)
    return m


def _none_metric(unit, source, selection_id, time_basis, weighting, missing_reason,
                 algorithm_version, value_kind='aggregated') -> dict:
    return metric(None, unit, value_kind, source, selection_id, time_basis,
                  weighting, None, missing_reason, algorithm_version)


# ============================================================
# 解析
# ============================================================
def _get(msg, name, default=None):
    try:
        v = msg.get_value(name)
        return default if v is None else v
    except Exception:
        return default


class _Timeline:
    """record 时间轴：去重、单调性处理、缺口与暂停标注。"""

    def __init__(self, records: list[dict]):
        # records: [{'t': datetime(UTC), 'dist': m|None, 'hr': bpm|None,
        #            'power': W|None, 'cadence': spm|None, 'speed': m/s|None}]
        self.records = records
        self.duplicate_timestamps = 0
        self.nonmonotonic_distance = 0
        self.long_gaps = []   # [{'start','end','duration_sec'}]
        self._build()

    def _build(self):
        recs = sorted(self.records, key=lambda r: r['t'])
        out = []
        seen = {}
        for r in recs:
            key = r['t']
            if key in seen:
                self.duplicate_timestamps += 1
                out[seen[key]] = r  # 保留最后一条
                continue
            seen[key] = len(out)
            out.append(r)
        # 距离单调性：钳制到累计最大，留痕
        max_d = None
        for r in out:
            d = r.get('dist')
            if d is None:
                continue
            if max_d is not None and d < max_d:
                self.nonmonotonic_distance += 1
                r['dist'] = max_d
            else:
                max_d = d
        self.records = out
        # 长缺口检测
        for a, b in zip(out, out[1:]):
            dt = (b['t'] - a['t']).total_seconds()
            if dt > RECORD_GAP_THRESHOLD_SEC:
                self.long_gaps.append({
                    'start': a['t'].isoformat(), 'end': b['t'].isoformat(),
                    'duration_sec': round(dt, 3),
                })

    def between(self, start: datetime, end: datetime) -> list[dict]:
        return [r for r in self.records if start <= r['t'] <= end]

    def weights(self, recs: list[dict], paused: list[tuple]) -> list[float]:
        """每个样本的计时权重：到下一样本的 dt，扣除暂停重叠，长缺口记 0。

        端点约定：最后一个样本权重恒为 0（不做前向外推），
        该约定由 tests/test_fit_record_analyzer.py 手算样例固定。
        """
        n = len(recs)
        w = [0.0] * n
        for i in range(n - 1):
            dt = (recs[i + 1]['t'] - recs[i]['t']).total_seconds()
            if dt <= 0 or dt > RECORD_GAP_THRESHOLD_SEC:
                continue  # 长缺口：不跨段插值
            overlap = _paused_overlap(recs[i]['t'], recs[i + 1]['t'], paused)
            w[i] = max(dt - overlap, 0.0)
        return w


def _paused_overlap(a: datetime, b: datetime, paused: list[tuple]) -> float:
    """interval [a,b] 与暂停区间列表 [(stop,start)] 的重叠秒数。"""
    ov = 0.0
    for s, e in paused:
        lo = max(a, s)
        hi = min(b, e)
        if hi > lo:
            ov += (hi - lo).total_seconds()
    return ov


def _iso_dt(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


def _intervals_overlap(a0: datetime, a1: datetime, b0: datetime, b1: datetime) -> bool:
    """两闭区间是否存在正长度重叠（仅端点相接不算）。"""
    return min(a1, b1) > max(a0, b0)


class FitRecordAnalyzer:
    """record 确定性分析内核。所有数值由本模块计算，模型不得重算。"""

    def __init__(self, fit_bytes: bytes, activity_id,
                 override: Optional[dict] = None,
                 race_plan: Optional[dict] = None,
                 max_hr: int = 188,
                 temp_mid: Optional[float] = None,
                 humidity: Optional[float] = None):
        self.activity_id = str(activity_id)
        self.override = override or {}
        self.race_plan = race_plan
        self.max_hr = max_hr
        self.temp_mid = temp_mid
        self.humidity = humidity
        # FIT 标记映射结果（_segments 内填充）：供 _selection_bounds 回退查找
        self._marked_cfgs = {'work': [], 'recovery': []}
        if isinstance(fit_bytes, (bytes, bytearray)):
            try:
                fit_source = fitparse.FitFile(io.BytesIO(bytes(fit_bytes)))
            except Exception as e:
                raise FitRecordParseError(f"FIT 解析失败: {e}") from e
            import hashlib
            self.fit_sha256 = hashlib.sha256(bytes(fit_bytes)).hexdigest()
        else:
            fit_source = fit_bytes  # 已解析的 fit 对象或测试 stub
            self.fit_sha256 = None
        self._parse(fit_source)

    # ---------------- 解析 ----------------
    def _parse(self, fit) -> None:
        try:
            msgs = {name: list(fit.get_messages(name))
                    for name in ('record', 'session', 'lap', 'event', 'workout_step')}
        except Exception as e:
            raise FitRecordParseError(f"FIT 解析失败: {e}") from e

        recs = []
        self.fields_present = set()
        for m in msgs['record']:
            t = _get(m, 'timestamp')
            if t is None:
                continue
            r = {
                't': t,
                'dist': _get(m, 'distance'),
                'hr': _get(m, 'heart_rate'),
                'power': _get(m, 'power'),
                'cadence': _get(m, 'cadence'),
                'speed': _get(m, 'enhanced_speed') or _get(m, 'speed'),
            }
            for k, v in r.items():
                if k != 't' and v is not None:
                    self.fields_present.add(k)
            recs.append(r)
        if not recs:
            raise FitRecordParseError("FIT record 为空（FIT_RECORD_EMPTY）")
        self.timeline = _Timeline(recs)
        self.record_count = len(self.timeline.records)

        # session 官方字段
        self.session = {}
        for m in msgs['session']:
            self.session = {
                'start_time': _get(m, 'start_time'),
                'total_elapsed_time': _get(m, 'total_elapsed_time'),
                'total_timer_time': _get(m, 'total_timer_time'),
                'total_moving_time': _get(m, 'total_moving_time'),  # 官方 moving，缺失保持 None
                'total_distance': _get(m, 'total_distance'),
                'avg_heart_rate': _get(m, 'avg_heart_rate'),
                'max_heart_rate': _get(m, 'max_heart_rate'),
                'avg_power': _get(m, 'avg_power'),
                'num_laps': _get(m, 'num_laps'),
            }
            break

        # lap（含墙钟范围，供选段精确化）
        self.laps = []
        for i, m in enumerate(msgs['lap'], 1):
            st = _get(m, 'start_time')
            el = _get(m, 'total_elapsed_time') or 0.0
            self.laps.append({
                'lap_index': i,
                'start_time': st,
                'end_time': st + timedelta(seconds=el) if st else None,
                'distance_m': _get(m, 'total_distance') or 0.0,
                'duration_sec': _get(m, 'total_timer_time') or 0.0,
                'elapsed_sec': float(el),
                'avg_hr': _get(m, 'avg_heart_rate'),
                'max_hr': _get(m, 'max_heart_rate'),
                'avg_power': _get(m, 'avg_power'),
                'lap_trigger': str(_get(m, 'lap_trigger')),
                'pace_sec_per_km': None,
            })
            d = self.laps[-1]['distance_m']
            tt = self.laps[-1]['duration_sec']
            if d and tt:
                self.laps[-1]['pace_sec_per_km'] = round(tt / (d / 1000.0), 2)

        # event：timer 暂停区间（stop_all/stop → 后续 start）
        self.pauses = []
        _stop = None
        for m in msgs['event']:
            ev = str(_get(m, 'event'))
            et = str(_get(m, 'event_type'))
            ts = _get(m, 'timestamp')
            if ev != 'timer' or ts is None:
                continue
            if et in ('stop_all', 'stop'):
                _stop = ts
            elif et == 'start' and _stop is not None:
                self.pauses.append((_stop, ts))
                _stop = None
        self.paused_intervals = [(s, e) for s, e in self.pauses if (e - s).total_seconds() > 0]

        # workout_step 明确标记（F4 FIT 标记路径）：按文件顺序保存，
        # 由 _fit_marked_segments 映射到 record 时间轴；无该消息时为空列表
        self.workout_steps = []
        for m in msgs.get('workout_step', []):
            self.workout_steps.append({
                'intensity': _get(m, 'intensity'),
                'duration_type': _get(m, 'duration_type'),
                'duration_value': _get(m, 'duration_value'),
                'wkt_step_name': _get(m, 'wkt_step_name'),
            })

        # 验收问题 6：长缺口中与显式暂停重叠的部分属于"暂停"口径，
        # 不得再计入"记录缺口"（避免同一段时间双重计数）。
        self.record_gaps = [
            g for g in self.timeline.long_gaps
            if not any(
                _intervals_overlap(
                    _iso_dt(g['start']), _iso_dt(g['end']), ps, pe)
                for ps, pe in self.paused_intervals)
        ]

    # ---------------- 时间口径（F6） ----------------
    def _whole_time(self) -> dict:
        s = self.session
        return {
            'elapsed_sec': metric(s.get('total_elapsed_time'), 's', 'recorded',
                                  'FIT lap/session', 'full_activity', 'elapsed', 'none',
                                  None, None, FIT_RECORD_ANALYZER_VERSION),
            'timer_sec': metric(s.get('total_timer_time'), 's', 'recorded',
                                'FIT lap/session', 'full_activity', 'timer', 'none',
                                None, None, FIT_RECORD_ANALYZER_VERSION),
            # 官方 moving 缺失时保持 None，不得用速度阈值冒充
            'moving_sec': metric(s.get('total_moving_time'), 's', 'recorded',
                                 'FIT lap/session', 'full_activity', 'moving', 'none',
                                 None, ('官方 total_moving_time 缺失'
                                        if s.get('total_moving_time') is None else None),
                                 FIT_RECORD_ANALYZER_VERSION),
            'pauses': [
                {'start': s.isoformat(), 'end': e.isoformat(),
                 'duration_sec': round((e - s).total_seconds(), 3)}
                for s, e in self.paused_intervals
            ],
            # 全部长缺口（含与暂停重叠的）；record_gaps 为剔除暂停重叠后的记录缺口
            'gaps': self.timeline.long_gaps,
            'record_gaps': self.record_gaps,
        }

    # ---------------- 选段与加权 ----------------
    def _selection_bounds(self, selection_id: str):
        """返回 (start, end) UTC 墙钟；未知选段返回 None。"""
        if selection_id == 'full_activity':
            rs = self.timeline.records
            return rs[0]['t'], rs[-1]['t']
        ov = self.override or {}
        # 节奏/间歇人工工作段（lap 范围 → 墙钟）
        laps_range = ov.get('pa_hr_laps')
        if selection_id == 'manual_lap_segment' and laps_range:
            s, e = laps_range
            if 1 <= s <= e <= len(self.laps):
                return self.laps[s - 1]['start_time'], self.laps[e - 1]['end_time']
            return None
        # 人工墙钟配置段（work/recovery_segments）；FIT 标记映射段作回退
        for kind, prefix in (('work_segments', 'work'), ('recovery_segments', 'recovery')):
            if selection_id.startswith(prefix + ':'):
                idx = int(selection_id.split(':', 1)[1])
                segs = ov.get(kind) or self._marked_cfgs.get(prefix) or []
                if 0 <= idx < len(segs):
                    sg = segs[idx]
                    st = datetime.strptime(sg['start_local'], '%Y-%m-%d %H:%M:%S') - LOCAL_TZ
                    en = datetime.strptime(sg['end_local'], '%Y-%m-%d %H:%M:%S') - LOCAL_TZ
                    return st, en
                return None
        return None

    def _analyze_selection(self, selection_id: str) -> dict:
        """选段确定性指标：距离/timer 配速 + 时间加权心率/功率/步频 + 覆盖率。"""
        bounds = self._selection_bounds(selection_id)
        V = FIT_RECORD_ANALYZER_VERSION
        if bounds is None:
            return {'selection_id': selection_id, 'status': 'selection_invalid',
                    'missing_reason': '选段定义无法映射到 record 时间轴'}
        start, end = bounds
        recs = self.timeline.between(start, end)
        if len(recs) < 2:
            return {'selection_id': selection_id, 'status': 'insufficient_data',
                    'missing_reason': '选段内有效 record 不足'}

        w = self.timeline.weights(recs, self.paused_intervals)
        timer_sec = sum(w)
        elapsed_sec = (recs[-1]['t'] - recs[0]['t']).total_seconds()

        # 距离（record 累计增量；非单调已钳制留痕）
        dists = [r['dist'] for r in recs if r.get('dist') is not None]
        distance_m = (dists[-1] - dists[0]) if len(dists) >= 2 else None
        if distance_m is None or distance_m <= 0:
            distance_m = None

        def _weighted(key):
            num = den = 0.0
            for r, wi in zip(recs, w):
                v = r.get(key)
                if v is None or wi <= 0:
                    continue
                num += v * wi
                den += wi
            return (num / den, den) if den > 0 else (None, 0.0)

        avg_hr, hr_time = _weighted('hr')
        avg_power, power_time = _weighted('power')
        cad, cad_time = _weighted('cadence')
        max_hr = max((r['hr'] for r in recs if r.get('hr') is not None), default=None)
        hr_cov = (hr_time / timer_sec) if timer_sec > 0 else None

        pace = round(timer_sec / (distance_m / 1000.0), 1) \
            if distance_m and timer_sec > 0 else None

        return {
            'selection_id': selection_id,
            'status': 'ok',
            'start': start.isoformat(), 'end': end.isoformat(),
            'record_count': len(recs),
            'elapsed_sec': round(elapsed_sec, 3),
            'timer_sec': round(timer_sec, 3),
            'distance_m': round(distance_m, 1) if distance_m is not None else None,
            'pace_sec_per_km': metric(
                pace, 's/km', 'aggregated', 'FIT record', selection_id, 'timer',
                'distance_sum', None,
                None if pace is not None else '选段距离或有效计时不足',
                V, extra={'formula': 'timer_sec / (distance_m/1000)'}),
            'avg_hr_weighted': metric(
                round(avg_hr, 1) if avg_hr is not None else None, 'bpm', 'aggregated',
                'FIT record', selection_id, 'timer', 'time_weighted', hr_cov,
                None if avg_hr is not None else '选段内无有效心率 record',
                V, extra={'valid_sec': round(hr_time, 3)}),
            'max_hr': metric(max_hr, 'bpm', 'recorded', 'FIT record', selection_id,
                             'timer', 'none', hr_cov,
                             None if max_hr is not None else '选段内无有效心率 record', V),
            'avg_power_weighted': metric(
                round(avg_power, 1) if avg_power is not None else None, 'W', 'aggregated',
                'FIT record', selection_id, 'timer', 'time_weighted',
                (power_time / timer_sec) if timer_sec > 0 else None,
                None if avg_power is not None else '选段内无有效功率 record', V,
                extra={'valid_sec': round(power_time, 3)}),
            'avg_cadence_weighted': metric(
                round(cad, 1) if cad is not None else None, 'spm', 'aggregated',
                'FIT record', selection_id, 'timer', 'time_weighted',
                (cad_time / timer_sec) if timer_sec > 0 else None,
                None if cad is not None else '选段内无有效步频 record', V),
            'hr_coverage': round(hr_cov, 4) if hr_cov is not None else None,
            'long_gaps_inside': [
                g for g in self.timeline.long_gaps
                if start.isoformat() <= g['start'] and g['end'] <= end.isoformat()
            ],
        }

    # ---------------- 精确 Pa:Hr（F3） ----------------
    def _precise_pa_hr(self):
        """record 精确 Pa:Hr：与标准深析同一公式/符号/最短距离，只精确化边界与加权。"""
        from src.deep_analyzer import DeepRunAnalyzer, select_pa_hr_scope

        category = self.override.get('category', '')
        laps_range = self.override.get('pa_hr_laps')
        sel = select_pa_hr_scope(
            category, self.laps,
            laps_range[0] if laps_range else None,
            laps_range[1] if laps_range else None)
        scope = sel['scope']
        reason = sel.get('reason')
        if scope == 'not_applicable':
            return {'applicable': False, 'scope': 'not_applicable',
                    'reason': reason,
                    'note': '间歇跑为工作/恢复交替结构，整场 Pa:Hr 不适用'
                            if reason == 'interval_not_applicable' else reason}
        if reason == 'missing_manual_segment':
            return {'applicable': False, 'scope': 'not_applicable',
                    'reason': 'missing_manual_segment',
                    'note': '节奏跑缺少人工指定工作段，不回退整场'}

        selection_id = 'full_activity' if scope == 'full_activity' else 'manual_lap_segment'

        # lap 参考值：沿用标准深析同一实现（锚点 -6.14% / -4.12% / +0.92% 的来源函数）
        lap_ref = DeepRunAnalyzer._calc_pa_hr(self, sel['laps']) if sel['laps'] else None

        # record 精确值
        bounds = self._selection_bounds(selection_id)
        recs = self.timeline.between(*bounds) if bounds else []
        recs = [r for r in recs if r.get('dist') is not None]
        if len(recs) < 2:
            return {'applicable': True, 'scope': scope,
                    'selection_id': selection_id, 'status': 'insufficient_data',
                    'lap_reference': lap_ref,
                    'missing_reason': '选段内有效 record 不足'}
        total_dist = recs[-1]['dist'] - recs[0]['dist']
        if total_dist < PA_HR_MIN_DISTANCE_M:
            return {'applicable': True, 'scope': scope,
                    'selection_id': selection_id, 'status': 'insufficient_data',
                    'lap_reference': lap_ref,
                    'missing_reason': f'选段距离 {total_dist:.0f} m < {PA_HR_MIN_DISTANCE_M:.0f} m'}

        half = total_dist / 2.0
        mid_idx = None
        for i in range(1, len(recs)):
            if recs[i]['dist'] - recs[0]['dist'] >= half:
                mid_idx = i
                break
        halves = {'first': recs[:mid_idx + 1], 'second': recs[mid_idx:]}

        def _half_metrics(hrecs):
            w = self.timeline.weights(hrecs, self.paused_intervals)
            timer = sum(w)
            dist = hrecs[-1]['dist'] - hrecs[0]['dist']
            elapsed = (hrecs[-1]['t'] - hrecs[0]['t']).total_seconds()
            num = den = 0.0
            for r, wi in zip(hrecs, w):
                if r.get('hr') is not None and wi > 0:
                    num += r['hr'] * wi
                    den += wi
            avg_hr = num / den if den > 0 else None
            cov = (den / timer) if timer > 0 else None
            speed = (dist / timer) if timer > 0 else None
            # 全精度参与比率计算（验收小项②）；返回的展示字段才舍入
            disp = {
                'distance_m': round(dist, 1), 'timer_sec': round(timer, 3),
                'elapsed_sec': round(elapsed, 3),
                'pace_sec_per_km': round(timer / (dist / 1000.0), 1) if dist > 0 else None,
                'avg_hr_weighted': round(avg_hr, 2) if avg_hr is not None else None,
                'hr_coverage': round(cov, 4) if cov is not None else None,
                'speed_mps': round(speed, 5) if speed is not None else None,
            }
            return disp, avg_hr, speed

        first, hr1, sp1 = _half_metrics(halves['first'])
        second, hr2, sp2 = _half_metrics(halves['second'])

        # 覆盖率门槛：默认 90%，不足返回 insufficient_data，不给伪精确值
        for h in (first, second):
            if h['hr_coverage'] is None or h['hr_coverage'] < PA_HR_MIN_COVERAGE \
                    or h['avg_hr_weighted'] is None:
                return {'applicable': True, 'scope': scope,
                        'selection_id': selection_id,
                        'status': 'insufficient_data',
                        'reason': 'insufficient_coverage',
                        'threshold': PA_HR_MIN_COVERAGE,
                        'first_half': first, 'second_half': second,
                        'lap_reference': lap_ref}

        # 全精度比率（验收小项②：不得先舍入半段心率/速度再算比率），仅最终展示舍入
        if not (hr1 and sp1 and hr2 and sp2):
            return {'applicable': True, 'scope': scope,
                    'selection_id': selection_id,
                    'status': 'insufficient_data',
                    'reason': 'half_metrics_missing',
                    'first_half': first, 'second_half': second,
                    'lap_reference': lap_ref}
        r1 = sp1 / hr1
        r2 = sp2 / hr2
        pa_hr_pct = (r2 - r1) / r1 * 100 if r1 else 0.0
        pa_hr_abs = abs(pa_hr_pct)
        if pa_hr_abs < 3:
            verdict, vclass, vemoji = '很稳定', 'excellent', '🟢'
        elif pa_hr_abs < 5:
            verdict, vclass, vemoji = '正常', 'good', '🟡'
        elif pa_hr_abs < 8:
            verdict, vclass, vemoji = '有明显漂移', 'warning', '🟠'
        else:
            verdict, vclass, vemoji = '热疲劳/耐力不足', 'poor', '🔴'

        # 差异：Python 计算，事实型原因
        diff = None
        if lap_ref:
            diff = {
                'record_minus_lap_pct_point': round(pa_hr_pct - lap_ref['pa_hr_pct'], 2),
                'lap_pct': round(lap_ref['pa_hr_pct'], 2),
                'record_pct': round(pa_hr_pct, 2),
                'supported_reasons': self._pa_hr_diff_reasons(
                    selection_id, mid_idx, halves),
            }

        return {
            'applicable': True, 'scope': scope, 'selection_id': selection_id,
            'status': 'ok',
            'pa_hr_pct': round(pa_hr_pct, 2), 'pa_hr_abs': round(pa_hr_abs, 2),
            'verdict': verdict, 'verdict_class': vclass, 'verdict_emoji': vemoji,
            'coverage_threshold': PA_HR_MIN_COVERAGE,
            'first_half': first, 'second_half': second,
            'total_distance_km': round(total_dist / 1000.0, 3),
            'algorithm': 'speed/hr ratio, midpoint by cumulative record distance',
            'algorithm_version': FIT_RECORD_ANALYZER_VERSION,
            'lap_reference': lap_ref,
            'difference': diff,
        }

    def _pa_hr_diff_reasons(self, selection_id, mid_idx, halves) -> list:
        reasons = []
        if selection_id == 'manual_lap_segment':
            reasons.append('选段为人工工作段（lap 边界），中点按 record 累计距离定位')
        else:
            reasons.append('中点按 record 累计距离精确定位，跨中点 lap 不再整圈计入')
        # 中点是否落在某 lap 内部
        try:
            from datetime import datetime as _dt
            mid_t = halves['second'][0]['t']
            for lp in self.laps:
                if lp['start_time'] and lp['end_time'] \
                        and lp['start_time'] < mid_t < lp['end_time']:
                    reasons.append(f"中点落在第 {lp['lap_index']} 圈内部（lap 参考值按整圈均值）")
                    break
        except Exception:
            pass
        recs_all = halves['first'] + halves['second']
        gaps = [g for g in self.timeline.long_gaps
                if recs_all[0]['t'].isoformat() <= g['start']
                and g['end'] <= recs_all[-1]['t'].isoformat()]
        if gaps:
            reasons.append(f"选段内存在 {len(gaps)} 处长缺口（> {RECORD_GAP_THRESHOLD_SEC:.0f}s），"
                           "record 值不计缺口分母")
        if self.paused_intervals:
            reasons.append('心率按有效采样区间时长加权（非 lap 均值）')
        return reasons

    # ---------------- 间歇/节奏工作恢复段（F4） ----------------
    def _segments(self):
        ov = self.override or {}
        category = ov.get('category', '')
        work_cfg = ov.get('work_segments') or []
        rec_cfg = ov.get('recovery_segments') or []
        evidence = None
        conflict = None
        # 即使存在人工配置也读取 FIT 明确标记：人工优先，但必须披露冲突。
        marked = self._fit_marked_segments()
        if work_cfg:
            evidence = 'manual_config'
            if marked:
                fit_work, fit_recovery = marked

                def _signature(items):
                    return [(x.get('start_local'), x.get('end_local')) for x in items]

                manual_shape = (_signature(work_cfg), _signature(rec_cfg))
                fit_shape = (_signature(fit_work), _signature(fit_recovery))
                if manual_shape != fit_shape:
                    conflict = {
                        'reason': 'manual_fit_segment_conflict',
                        'note': '人工配置与 FIT 明确标记的工作／恢复段数量或边界不一致；'
                                '本报告按人工配置分析，FIT 标记未用于覆盖人工边界',
                        'manual_counts': {'work': len(work_cfg), 'recovery': len(rec_cfg)},
                        'fit_marked_counts': {'work': len(fit_work),
                                              'recovery': len(fit_recovery)},
                    }
        elif marked:
            # FIT 明确标记（workout_step）：映射结果登记到 _marked_cfgs，
            # 供 _selection_bounds 回退查找；无标记不猜测
            evidence = 'fit_marked'
            work_cfg, rec_cfg = marked
            self._marked_cfgs = {'work': list(work_cfg),
                                 'recovery': list(rec_cfg)}

        if evidence is None:
            # 间歇跑必须有分组证据，否则明确缺定义、不猜组；
            # 其他课型无工作/恢复配置属正常（节奏课走 pa_hr_laps 工作段）
            if category == 'intensity_run':
                return {'status': 'segment_definition_missing',
                        'note': '无人工配置且无 FIT 明确工作/恢复标记，不自动猜组',
                        'work': [], 'recovery': []}
            work_cfg, rec_cfg = [], []

        V = FIT_RECORD_ANALYZER_VERSION
        work, recovery = [], []
        for i, _sg in enumerate(work_cfg):
            sid = f'work:{i}'
            an = self._analyze_selection(sid)
            if an.get('status') != 'ok':
                work.append({'index': i + 1, 'selection_id': sid,
                             'status': an.get('status'),
                             'missing_reason': an.get('missing_reason')})
                continue
            work.append({
                'index': i + 1, 'selection_id': sid,
                'label': _sg.get('label') or f'工作段 {i + 1}',
                'start': an['start'], 'end': an['end'],
                'distance_m': an['distance_m'], 'timer_sec': an['timer_sec'],
                'pace_sec_per_km': an['pace_sec_per_km'],
                'avg_hr_weighted': an['avg_hr_weighted'], 'max_hr': an['max_hr'],
                'avg_power_weighted': an['avg_power_weighted'],
                'avg_cadence_weighted': an['avg_cadence_weighted'],
                'hr_coverage': an['hr_coverage'],
            })
        for i, _sg in enumerate(rec_cfg):
            sid = f'recovery:{i}'
            an = self._analyze_selection(sid)
            if an.get('status') != 'ok':
                recovery.append({'index': i + 1, 'selection_id': sid,
                                 'status': an.get('status'),
                                 'missing_reason': an.get('missing_reason')})
                continue
            recs = self.timeline.between(
                *_selection_bounds_or_none(self, sid))
            hrs = [r['hr'] for r in recs if r.get('hr') is not None]
            # 停表恢复：record 只在边界存在，墙钟时长与计时口径分列，
            # 不用 timer（扣除停表后趋近 0）冒充恢复时长
            recovery.append({
                'index': i + 1, 'selection_id': sid,
                'start': an['start'], 'end': an['end'],
                'duration_sec': an['elapsed_sec'],
                'timer_sec': an['timer_sec'],
                'distance_m': an['distance_m'],
                'pace_sec_per_km': an['pace_sec_per_km'],
                'hr_at_start': hrs[0] if hrs else None,
                'hr_at_end': hrs[-1] if hrs else None,
                'hr_drop': (hrs[0] - hrs[-1]) if len(hrs) >= 2 else None,
                'hr_coverage': an['hr_coverage'],
                'sample_count': len(recs),
            })

        # 组间变化：工作配速衰减与心率变化（确定性事实）
        changes = []
        ok_work = [w for w in work
                   if (w.get('pace_sec_per_km') or {}).get('value') is not None]
        for a, b in zip(ok_work, ok_work[1:]):
            pa_ = a['pace_sec_per_km']['value']
            pb_ = b['pace_sec_per_km']['value']
            changes.append({
                'from_index': a['index'], 'to_index': b['index'],
                'pace_change_sec_per_km': round(pb_ - pa_, 1),
                'hr_change_bpm': (
                    round(b['avg_hr_weighted']['value'] - a['avg_hr_weighted']['value'], 1)
                    if a['avg_hr_weighted']['value'] is not None
                    and b['avg_hr_weighted']['value'] is not None else None),
            })

        out = {
            'status': 'ok', 'evidence': evidence,
            'category': category,
            'work': work, 'recovery': recovery,
            'group_changes': changes,
            'full_pa_hr': {'applicable': False,
                           'reason': 'interval_not_applicable' if category == 'intensity_run'
                                     else 'see_pa_hr_module',
                           'note': '间歇跑整场 Pa:Hr 不适用；不得拼接工作段变相生成'},
        }
        if conflict:
            out['conflict'] = conflict
        # 节奏课：工作段 = 人工 pa_hr_laps（已在 pa_hr 模块精确化）
        if category == 'tempo_run' and ov.get('pa_hr_laps'):
            an = self._analyze_selection('manual_lap_segment')
            if an.get('status') == 'ok':
                out['tempo_work_segment'] = {
                    'selection_id': 'manual_lap_segment',
                    'lap_range': ov['pa_hr_laps'],
                    'distance_m': an['distance_m'], 'timer_sec': an['timer_sec'],
                    'pace_sec_per_km': an['pace_sec_per_km'],
                    'avg_hr_weighted': an['avg_hr_weighted'],
                    'avg_power_weighted': an['avg_power_weighted'],
                    'hr_coverage': an['hr_coverage'],
                }
        return out

    def _fit_marked_segments(self):
        """FIT workout_step 明确标记映射（验收问题 5）。

        按消息顺序在 record 距离/时间轴上逐步定位每段墙钟边界：
        - duration_type='distance'：目标距离 = 距离游标 + duration_value（m），
          在 record 距离轴线性内插（<=5s 短缺口允许精确化；长缺口钳到缺口前
          一条 record 并标记 uncertain）；
        - duration_type='time'：目标时间 = 时间游标 + duration_value（s），
          时间轴线性内插（同上的缺口规则）；
        - 其他 duration_type 或 duration_value 缺失：无法确定边界 → 返回 None
          （不猜测）。
        intensity='active' → 工作段；'rest'/'recovery' → 恢复段；其余 intensity
        仅推进游标，不产生分组。

        Returns:
            (work_cfg, recovery_cfg) 或 None。cfg 形状与人工配置一致
            （start_local/end_local/label），直接复用 _selection_bounds。
        """
        steps = getattr(self, 'workout_steps', None)
        if not steps:
            return None
        recs = [r for r in self.timeline.records if r.get('dist') is not None]
        if len(recs) < 2:
            return None

        def _interp_distance(target_d):
            """record 距离轴 → (墙钟, uncertain, 另一侧候选)。

            长缺口内钳制：默认取缺口前一条 record；若该侧不晚于当前游标
            （如 rest 段横跨停表缺口），改用缺口后第一条 record。
            """
            if target_d <= recs[0]['dist']:
                return recs[0]['t'], False, recs[0]['t']
            if target_d >= recs[-1]['dist']:
                return recs[-1]['t'], False, recs[-1]['t']
            for i in range(1, len(recs)):
                d0, d1 = recs[i - 1]['dist'], recs[i]['dist']
                if d1 >= target_d:
                    dt = (recs[i]['t'] - recs[i - 1]['t']).total_seconds()
                    if dt > SHORT_GAP_MAX_SEC:
                        return recs[i - 1]['t'], True, recs[i]['t']
                    frac = 0.0 if d1 <= d0 else (target_d - d0) / (d1 - d0)
                    t = recs[i - 1]['t'] + timedelta(seconds=dt * frac)
                    return t, False, t
            return recs[-1]['t'], False, recs[-1]['t']

        def _interp_time(target_t):
            """时间轴 → (墙钟, uncertain, 另一侧候选)。"""
            if target_t <= recs[0]['t']:
                return recs[0]['t'], False, recs[0]['t']
            if target_t >= recs[-1]['t']:
                return recs[-1]['t'], False, recs[-1]['t']
            for i in range(1, len(recs)):
                if recs[i]['t'] >= target_t:
                    dt = (recs[i]['t'] - recs[i - 1]['t']).total_seconds()
                    if dt > SHORT_GAP_MAX_SEC:
                        return recs[i - 1]['t'], True, recs[i]['t']
                    if dt <= 0:
                        return recs[i]['t'], False, recs[i]['t']
                    frac = (target_t - recs[i - 1]['t']).total_seconds() / dt
                    t = recs[i - 1]['t'] + timedelta(seconds=dt * frac)
                    return t, False, t
            return recs[-1]['t'], False, recs[-1]['t']

        def _dist_at_time(target_t):
            if target_t <= recs[0]['t']:
                return recs[0]['dist']
            if target_t >= recs[-1]['t']:
                return recs[-1]['dist']
            for i in range(1, len(recs)):
                if recs[i]['t'] >= target_t:
                    dt = (recs[i]['t'] - recs[i - 1]['t']).total_seconds()
                    d0, d1 = recs[i - 1]['dist'], recs[i]['dist']
                    if dt <= 0:
                        return d1
                    frac = (target_t - recs[i - 1]['t']).total_seconds() / dt
                    return d0 + (d1 - d0) * frac
            return recs[-1]['dist']

        cursor_t, cursor_d = recs[0]['t'], recs[0]['dist']
        spans = []
        for st in steps:
            dur_type = str(st.get('duration_type') or '')
            dur_val = st.get('duration_value')
            if dur_val is None:
                return None  # 边界无法确定，不猜测
            dur_val = float(dur_val)
            if dur_type == 'distance':
                end_t, unc, alt_t = _interp_distance(cursor_d + dur_val)
                cursor_d = cursor_d + dur_val
            elif dur_type == 'time':
                end_t, unc, alt_t = _interp_time(cursor_t + timedelta(seconds=dur_val))
                cursor_d = _dist_at_time(end_t)
            else:
                return None  # 不支持的边界类型，不猜测
            if end_t <= cursor_t and alt_t > cursor_t:
                # 长缺口钳制取侧不当（如 rest 段横跨停表缺口）→ 换另一侧
                end_t = alt_t
            spans.append({'intensity': str(st.get('intensity') or '').lower(),
                          'name': st.get('wkt_step_name'),
                          'start': cursor_t, 'end': end_t, 'uncertain': unc})
            cursor_t = end_t

        fmt = '%Y-%m-%d %H:%M:%S'
        work_cfg, rec_cfg = [], []
        for i, sp in enumerate(spans):
            if sp['end'] <= sp['start']:
                return None  # 标记与 record 轴矛盾，不猜测
            cfg = {'start_local': (sp['start'] + LOCAL_TZ).strftime(fmt),
                   'end_local': (sp['end'] + LOCAL_TZ).strftime(fmt),
                   'label': sp['name'] or f'FIT 标记段 {i + 1}'}
            if sp['intensity'] == 'active':
                work_cfg.append(cfg)
            elif sp['intensity'] in ('rest', 'recovery'):
                rec_cfg.append(cfg)
        if not work_cfg:
            return None
        return work_cfg, rec_cfg

    # ---------------- 比赛精细复盘（F5） ----------------
    def _race(self):
        plan = self.race_plan
        if not plan:
            return {'status': 'race_plan_missing',
                    'note': '无结构化比赛计划，仅输出 record 事实复盘，不生成计划执行偏差'}

        from src.race_plans import compute_plan_evidence
        laps_for_evidence = [
            {'lap_index': lp['lap_index'], 'distance_m': lp['distance_m'],
             'duration_sec': lp['duration_sec'], 'avg_hr': lp['avg_hr'],
             'avg_power': lp['avg_power'], 'elevation_gain_m': 0.0}
            for lp in self.laps
        ]
        lap_evidence = compute_plan_evidence(plan, laps_for_evidence,
                                             temp_mid=self.temp_mid,
                                             humidity=self.humidity)

        # record 精确检查点：按累计距离定位；长缺口处不确定
        recs = [r for r in self.timeline.records if r.get('dist') is not None]
        checkpoints = []
        for cp in lap_evidence['checkpoints']:
            target = cp['distance_km'] * 1000.0
            precise = self._time_at_distance(recs, target)
            entry = dict(cp)
            entry['record_precise'] = precise
            if precise and cp.get('actual_elapsed_sec') is not None:
                entry['record_minus_lap_interp_sec'] = round(
                    precise['elapsed_sec'] - cp['actual_elapsed_sec'], 1)
            checkpoints.append(entry)

        # record 精确计划赛段：边界精确化 + deviation 用 record 配速重算（lap 只作参考）
        weather = lap_evidence['weather']
        segments = []
        for seg in lap_evidence['segments']:
            s_m, e_m = seg['start_km'] * 1000.0, seg['end_km'] * 1000.0
            precise = self._segment_precise(recs, s_m, e_m)
            entry = dict(seg)
            entry['record_precise'] = precise
            rp_pace = precise.get('pace_sec_per_km')
            if rp_pace is not None:
                lo, hi = seg['planned_pace_min_sec'], seg['planned_pace_max_sec']
                entry['record_deviation'] = (
                    'in_range' if lo <= rp_pace <= hi
                    else ('faster' if rp_pace < lo else 'slower'))
                if weather.get('heat_triggered'):
                    adj_lo = lo + weather['adjusted_pace_penalty_sec'][0]
                    adj_hi = hi + weather['adjusted_pace_penalty_sec'][1]
                    entry['record_adjusted_deviation'] = (
                        'in_range' if adj_lo <= rp_pace <= adj_hi
                        else ('faster' if rp_pace < adj_lo else 'slower'))
            else:
                entry['record_deviation'] = None
            segments.append(entry)

        return {
            'status': 'ok',
            'plan': lap_evidence['plan'],
            'weather': lap_evidence['weather'],
            'checkpoints': checkpoints,
            'segments': segments,
            'start_finish': self._start_finish(recs),
            'algorithm_version': FIT_RECORD_ANALYZER_VERSION,
        }

    def _temp_mid(self):
        """活动均温（Garmin 汇总口径）；缺失返回 None（湿度同理，不参与判断）"""
        return self.temp_mid

    def _time_at_distance(self, recs, target_m):
        """在 record 距离轴上定位目标距离的时间；跨越长缺口返回 uncertain。"""
        if not recs or target_m > recs[-1]['dist'] + 1e-6:
            return None
        for i in range(1, len(recs)):
            d0, d1 = recs[i - 1]['dist'], recs[i]['dist']
            if d1 >= target_m:
                dt = (recs[i]['t'] - recs[i - 1]['t']).total_seconds()
                if dt > SHORT_GAP_MAX_SEC:
                    return {'status': 'uncertain',
                            'reason': f'目标距离位于 {dt:.0f}s 长缺口内，边界不可精确'}
                frac = 0.0 if d1 <= d0 else (target_m - d0) / (d1 - d0)
                frac = min(max(frac, 0.0), 1.0)
                t = recs[i - 1]['t'] + timedelta(seconds=dt * frac)
                elapsed = (t - recs[0]['t']).total_seconds()
                return {'status': 'ok', 'timestamp': t.isoformat(),
                        'elapsed_sec': round(elapsed, 1)}
        return None

    def _segment_precise(self, recs, start_m, end_m):
        """计划赛段 record 精确执行（验收问题 5）。

        起止边界在 record 距离轴上按短缺口线性规则精确化（<=5s 内插；
        >5s 长缺口 → uncertain）；配速按精确化边界的有效 timer / 精确距离计算，
        lap 口径只作参考。心率/功率按边界内 record 时间加权（边界部分区间
        无 record 值，不虚构）。
        """
        if not recs or end_m <= start_m:
            return {'status': 'insufficient_data'}
        start_pos = self._time_at_distance(recs, start_m)
        end_pos = self._time_at_distance(recs, end_m)
        if start_pos is None or end_pos is None:
            return {'status': 'insufficient_data'}
        boundary_uncertain = (start_pos['status'] == 'uncertain'
                              or end_pos['status'] == 'uncertain')
        if boundary_uncertain:
            # 长缺口内没有可证明的精确墙钟边界：直接结构化降级，
            # 不得读取不存在的 timestamp，也不得钳到 record 后继续给伪精确配速。
            reasons = []
            if start_pos['status'] == 'uncertain':
                reasons.append(f"起点：{start_pos.get('reason') or '长缺口内边界不确定'}")
            if end_pos['status'] == 'uncertain':
                reasons.append(f"终点：{end_pos.get('reason') or '长缺口内边界不确定'}")
            return {
                'status': 'uncertain',
                'gap_reason': '；'.join(reasons),
                'boundary_refined': False,
                'distance_m': round(end_m - start_m, 1),
                'timer_sec': None, 'pace_sec_per_km': None,
                'avg_hr_weighted': None,
            }
        t_start = _iso_dt(start_pos['timestamp'])
        t_end = _iso_dt(end_pos['timestamp'])
        inside = [r for r in recs if t_start <= r['t'] <= t_end]
        if len(inside) < 2:
            return {'status': 'insufficient_data'}

        def _partial_sec(a, b):
            """边界部分区间的有效计时：扣暂停重叠；自身跨长缺口记 0。"""
            if b <= a:
                return 0.0
            dt = (b - a).total_seconds()
            if dt > SHORT_GAP_MAX_SEC:
                return 0.0
            return max(dt - _paused_overlap(a, b, self.paused_intervals), 0.0)

        w = self.timeline.weights(inside, self.paused_intervals)
        timer = (sum(w) + _partial_sec(t_start, inside[0]['t'])
                 + _partial_sec(inside[-1]['t'], t_end))
        dist = end_m - start_m  # 精确化边界距离（plan 目标打在 record 轴上）
        gaps = [g for g in self.timeline.long_gaps
                if t_start.isoformat() <= g['start']
                and g['end'] <= t_end.isoformat()]
        num = den = 0.0
        for r, wi in zip(inside, w):
            if r.get('hr') is not None and wi > 0:
                num += r['hr'] * wi
                den += wi
        uncertain = bool(gaps) or boundary_uncertain
        reasons = []
        if gaps:
            reasons.append(f'赛段内 {len(gaps)} 处长缺口')
        if boundary_uncertain:
            reasons.append('赛段起止边界落在长缺口内（已钳到 record），边界不完全确定')
        return {
            'status': 'uncertain' if uncertain else 'ok',
            'gap_reason': ('；'.join(reasons) if reasons else None),
            'start_timestamp': t_start.isoformat(),
            'end_timestamp': t_end.isoformat(),
            'boundary_refined': True,
            'distance_m': round(dist, 1), 'timer_sec': round(timer, 1),
            'pace_sec_per_km': round(timer / (dist / 1000.0), 1) if dist > 0 else None,
            'avg_hr_weighted': round(num / den, 1) if den > 0 else None,
        }

    def _start_finish(self, recs):
        """起跑段与冲刺段事实（前/末 1km，record 口径）。"""
        out = {}
        if len(recs) >= 2 and recs[-1]['dist'] > recs[0]['dist']:
            total = recs[-1]['dist'] - recs[0]['dist']
            for label, lo, hi in (('first_km', 0.0, 1000.0),
                                  ('last_km', total - 1000.0, total)):
                seg = self._segment_precise(recs, recs[0]['dist'] + lo,
                                            recs[0]['dist'] + hi)
                out[label] = seg
        return out

    # ---------------- 异常事实核验（F5.3） ----------------
    def _anomalies(self):
        recs = self.timeline.records
        thr = self.max_hr + HR_ANOMALY_THRESHOLD_OFFSET_BPM

        # 持续超阈 vs 单点尖峰（缺口切断连续性）
        sustained, spikes, run = [], [], []
        for a, b in zip(recs, recs[1:]):
            dt = (b['t'] - a['t']).total_seconds()
            if dt <= 0 or dt > RECORD_GAP_THRESHOLD_SEC:
                _flush_hr_run(run, sustained, spikes, thr)
                run = []
                continue
            ha, hb = a.get('hr'), b.get('hr')
            if ha is not None and (ha < MIN_REASONABLE_HR or ha > MAX_REASONABLE_HR):
                spikes.append({'timestamp': a['t'].isoformat(), 'hr': ha,
                               'kind': 'out_of_range'})
            if hb is not None and hb > thr:
                run.append((b['t'], dt))
            else:
                _flush_hr_run(run, sustained, spikes, thr)
                run = []
        _flush_hr_run(run, sustained, spikes, thr)

        metric_cov = {}
        full = self._analyze_selection('full_activity')
        if full.get('status') == 'ok':
            for key, label in (('avg_hr_weighted', 'heart_rate'),
                               ('avg_power_weighted', 'power'),
                               ('avg_cadence_weighted', 'cadence')):
                m = full.get(key) or {}
                cov = m.get('coverage')
                metric_cov[label] = {
                    'coverage': cov,
                    'missing_reason': m.get('missing_reason'),
                }
        return {
            'hr_threshold_bpm': thr,
            'sustained_high_hr': sustained,
            'single_point_spikes': spikes,
            'gaps': {
                # 验收问题 6：记录缺口与显式暂停分列计数，不混报
                'count': len(self.record_gaps),
                'total_sec': round(sum(g['duration_sec'] for g in self.record_gaps), 1),
                'max_gap_sec': max((g['duration_sec'] for g in self.record_gaps),
                                   default=None),
                'intervals': self.record_gaps,
                'pause_overlapped_count': len(self.timeline.long_gaps) - len(self.record_gaps),
                'note': '记录缺口已剔除与显式暂停重叠部分；暂停单独计数',
            },
            'nonmonotonic_distance_count': self.timeline.nonmonotonic_distance,
            'duplicate_timestamp_count': self.timeline.duplicate_timestamps,
            'metric_coverage': metric_cov,
            'note': '仅可复核事实；不据单点尖峰判定设备故障，不写因果诊断',
        }

    # ---------------- display 降采样（不进指标、不含 GPS） ----------------
    def _display_series(self):
        recs = self.timeline.records
        step = DISPLAY_BUCKET_SEC
        n = max(1, int((recs[-1]['t'] - recs[0]['t']).total_seconds() // step) + 1)
        if n > DISPLAY_MAX_POINTS:
            step = int((recs[-1]['t'] - recs[0]['t']).total_seconds() / DISPLAY_MAX_POINTS) + 1
        t0 = recs[0]['t']
        buckets = {}
        gap_break_buckets = set()   # 验收问题 6：长缺口处断线，不跨缺口连线
        prev = None
        for idx, r in enumerate(recs):
            b = int((r['t'] - t0).total_seconds() // step)
            if prev is not None and (r['t'] - prev['t']).total_seconds() > RECORD_GAP_THRESHOLD_SEC:
                gap_break_buckets.add(b)
            bk = buckets.setdefault(b, {'hr': [], 'power': [], 'dist': []})
            if r.get('hr') is not None:
                bk['hr'].append(r['hr'])
            if r.get('power') is not None:
                bk['power'].append(r['power'])
            if r.get('dist') is not None:
                bk['dist'].append(r['dist'])
            prev = r
        series = []
        for b in sorted(buckets):
            bk = buckets[b]
            d = bk['dist']
            pace = None
            if len(d) >= 2 and d[-1] > d[0]:
                pace = round(step / ((d[-1] - d[0]) / 1000.0), 1)
            series.append({
                'elapsed_sec': b * step,
                'hr': round(sum(bk['hr']) / len(bk['hr']), 1) if bk['hr'] else None,
                'power': round(sum(bk['power']) / len(bk['power']), 1) if bk['power'] else None,
                'pace_sec_per_km': pace,
                # 该桶首个 record 之前存在长缺口 → 曲线从此处新起一段
                'gap_before': b in gap_break_buckets,
            })
        return {
            'bucket_sec': step,
            'note': '仅显示降采样，指标未降采样；序列不含 GPS 坐标；长缺口处曲线断线',
            'series': series,
        }

    # ---------------- 顶层入口 ----------------
    def analyze(self) -> dict:
        full = self._analyze_selection('full_activity')
        selections = {'full_activity': full}
        ov = self.override or {}
        if ov.get('category') == 'tempo_run' and ov.get('pa_hr_laps'):
            selections['manual_lap_segment'] = self._analyze_selection('manual_lap_segment')
        for kind in ('work_segments', 'recovery_segments'):
            for i, _sg in enumerate(ov.get(kind) or []):
                prefix = 'work' if kind == 'work_segments' else 'recovery'
                selections[f'{prefix}:{i}'] = self._analyze_selection(f'{prefix}:{i}')

        time_info = self._whole_time()
        return {
            'schema_version': RECORD_ANALYZER_SCHEMA_VERSION,
            'analyzer_version': FIT_RECORD_ANALYZER_VERSION,
            'activity_id': self.activity_id,
            'fit_sha256': self.fit_sha256,
            'source': {
                'parser': f'fitparse {getattr(fitparse, "__version__", "unknown")}',
                'file': f'{self.activity_id}.fit',
                'record_count': self.record_count,
                'fields_present': sorted(self.fields_present),
                'lap_count': len(self.laps),
                'thresholds': {
                    'record_gap_threshold_sec': RECORD_GAP_THRESHOLD_SEC,
                    'short_gap_max_sec': SHORT_GAP_MAX_SEC,
                    'pa_hr_min_coverage': PA_HR_MIN_COVERAGE,
                    'pa_hr_min_distance_m': PA_HR_MIN_DISTANCE_M,
                    'hr_anomaly_threshold_bpm': self.max_hr + HR_ANOMALY_THRESHOLD_OFFSET_BPM,
                    'hr_anomaly_min_duration_sec': HR_ANOMALY_MIN_DURATION_SEC,
                },
            },
            'time': time_info,
            'selection': {
                'available': list(selections.keys()),
                'config': {
                    'category': ov.get('category'),
                    'pa_hr_laps': ov.get('pa_hr_laps'),
                    'work_segments': ov.get('work_segments'),
                    'recovery_segments': ov.get('recovery_segments'),
                },
            },
            'coverage': {
                sel_id: {
                    'hr_coverage': sel.get('hr_coverage'),
                    'record_count': sel.get('record_count'),
                    'long_gaps_inside': sel.get('long_gaps_inside'),
                } for sel_id, sel in selections.items() if isinstance(sel, dict)
            },
            'metrics': selections,
            'pa_hr': self._precise_pa_hr(),
            'segments': self._segments(),
            'race': self._race(),
            'anomalies': self._anomalies(),
            'display': self._display_series(),
        }


def _flush_hr_run(run, sustained, spikes, thr):
    if not run:
        return
    dur = sum(d for _, d in run)
    entry = {'start': run[0][0].isoformat(), 'end': run[-1][0].isoformat(),
             'duration_sec': round(dur, 1), 'hr_max': None}
    if dur >= HR_ANOMALY_MIN_DURATION_SEC:
        sustained.append(entry)
    else:
        entry['kind'] = 'brief_over_threshold'
        spikes.append(entry)


def _selection_bounds_or_none(analyzer, selection_id):
    return analyzer._selection_bounds(selection_id) or (None, None)
