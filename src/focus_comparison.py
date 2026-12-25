"""PowerFun 6.2 重点报告确定性参照选择与关键对比。

本模块只处理结构化事实：活动选择、比较口径、指标差值和方向均在这里完成；
HTML 展示与教练文字分别由 focus_analysis 和当前 KimiWork 会话负责。
"""

from __future__ import annotations

import hashlib
import json
from typing import Callable, Optional

import pandas as pd


FOCUS_COMPARISON_RULE_VERSION = 1


def analysis_fingerprint(record_analysis: dict) -> str:
    """双方完整分析事实的独立哈希；展示序列与缓存状态不使对比缓存失效。"""
    payload = {k: v for k, v in record_analysis.items()
               if k not in ('cache', 'display', 'cache_key', 'display_key')}
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode('utf-8')).hexdigest()
RACE_CATEGORIES = {'half_marathon', 'full_marathon'}
WORKOUT_CATEGORIES = {'tempo_run', 'intensity_run'}


def _value(metric):
    return metric.get('value') if isinstance(metric, dict) else metric


def _number(value):
    try:
        value = float(_value(value))
        return value if pd.notna(value) else None
    except (TypeError, ValueError):
        return None


def _activity_brief(row) -> dict:
    date = pd.Timestamp(row.get('date'))
    return {
        'activity_id': str(row.get('activity_id')),
        'date': date.isoformat(),
        'title': str(row.get('title') or ''),
        'category': str(row.get('category') or ''),
        'distance_km': _number(row.get('distance')),
        'duration_min': _number(row.get('duration_min')),
        'temperature_mid_c': _mid_temperature(row),
    }


def _mid_temperature(row):
    lo, hi = _number(row.get('min_temperature')), _number(row.get('max_temperature'))
    return round((lo + hi) / 2.0, 1) if lo is not None and hi is not None else None


def _whole_metrics(record_analysis: dict) -> dict:
    full = (record_analysis.get('metrics') or {}).get('full_activity') or {}
    pa = record_analysis.get('pa_hr') or {}
    pace = _value(full.get('pace_sec_per_km'))
    hr = _value(full.get('avg_hr_weighted'))
    return {
        'scope': '整场',
        'selection_id': 'full_activity',
        'distance_m': _number(full.get('distance_m')),
        'timer_sec': _number(full.get('timer_sec')),
        'elapsed_sec': _number((record_analysis.get('time') or {}).get('elapsed_sec')),
        'pace_sec_per_km': pace,
        'avg_hr': hr,
        'avg_power': _value(full.get('avg_power_weighted')),
        'pa_hr_pct': _number(pa.get('pa_hr_pct')) if pa.get('status') == 'ok' else None,
        'first_half_pace_sec': _number((pa.get('first_half') or {}).get('pace_sec_per_km')),
        'second_half_pace_sec': _number((pa.get('second_half') or {}).get('pace_sec_per_km')),
        'efficiency': 3600000.0 / (pace * hr) if pace and hr else None,
        'completion_text': None,
        'stability_pace_sec': None,
    }


def comparison_metrics(record_analysis: dict) -> dict:
    """提取主比较段；节奏／间歇不混入热身与恢复。"""
    category = str(((record_analysis.get('selection') or {}).get('config') or {}).get('category') or '')
    if category not in WORKOUT_CATEGORIES:
        return _whole_metrics(record_analysis)

    segments = record_analysis.get('segments') or {}
    if category == 'tempo_run':
        work = segments.get('tempo_work_segment') or {}
        if not work:
            return {'status': 'missing_work_segment'}
        distance = _number(work.get('distance_m'))
        timer = _number(work.get('timer_sec'))
        pace = _value(work.get('pace_sec_per_km'))
        hr = _value(work.get('avg_hr_weighted'))
        pa = record_analysis.get('pa_hr') or {}
        first = _number((pa.get('first_half') or {}).get('pace_sec_per_km'))
        second = _number((pa.get('second_half') or {}).get('pace_sec_per_km'))
        return {
            'status': 'ok', 'scope': '主工作段', 'selection_id': work.get('selection_id'),
            'distance_m': distance, 'timer_sec': timer, 'elapsed_sec': timer,
            'pace_sec_per_km': pace, 'avg_hr': hr,
            'avg_power': _value(work.get('avg_power_weighted')),
            'pa_hr_pct': _number(pa.get('pa_hr_pct')) if pa.get('status') == 'ok' else None,
            'efficiency': 3600000.0 / (pace * hr) if pace and hr else None,
            'completion_text': '1/1 主段有效',
            'stability_pace_sec': abs(second - first) if first is not None and second is not None else None,
        }

    work = segments.get('work') or []
    valid = [w for w in work if _number(w.get('distance_m')) and _number(w.get('timer_sec'))]
    if not valid:
        return {'status': 'missing_work_segment'}
    distance = sum(_number(w.get('distance_m')) for w in valid)
    timer = sum(_number(w.get('timer_sec')) for w in valid)

    def weighted(key):
        num = den = 0.0
        for item in valid:
            metric = item.get(key) or {}
            value, seconds = _number(_value(metric)), _number(metric.get('valid_sec'))
            if value is None:
                continue
            # 老缓存没有 valid_sec 时，以该段 timer 作为确定性的时间权重。
            weight = seconds if seconds and seconds > 0 else _number(item.get('timer_sec'))
            if weight and weight > 0:
                num += value * weight
                den += weight
        return round(num / den, 2) if den else None

    paces = [_value(w.get('pace_sec_per_km')) for w in valid]
    paces = [_number(p) for p in paces if _number(p) is not None]
    pace = timer / (distance / 1000.0) if distance > 0 and timer > 0 else None
    hr = weighted('avg_hr_weighted')
    return {
        'status': 'ok', 'scope': '主工作段合计', 'selection_id': 'work_segments',
        'distance_m': distance, 'timer_sec': timer, 'elapsed_sec': timer,
        'pace_sec_per_km': pace, 'avg_hr': hr, 'avg_power': weighted('avg_power_weighted'),
        'pa_hr_pct': None, 'efficiency': 3600000.0 / (pace * hr) if pace and hr else None,
        'completion_text': f'{len(valid)}/{len(work)} 工作段有效',
        'stability_pace_sec': max(paces) - min(paces) if len(paces) >= 2 else None,
    }


def has_comparison_evidence(record_analysis: dict, category: str) -> bool:
    metrics = comparison_metrics(record_analysis)
    return bool(metrics.get('status', 'ok') == 'ok'
                and metrics.get('distance_m') and metrics.get('timer_sec')
                and metrics.get('pace_sec_per_km'))


def _fmt_duration(seconds, signed=False):
    seconds = _number(seconds)
    if seconds is None:
        return '—'
    sign = ''
    if signed:
        sign = '+' if seconds > 0 else ('−' if seconds < 0 else '')
    seconds = abs(seconds)
    total = int(round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f'{sign}{hours}:{minutes:02d}:{secs:02d}' if hours else f'{sign}{minutes}:{secs:02d}'


def _fmt_pace(seconds):
    seconds = _number(seconds)
    if seconds is None:
        return '—'
    seconds = int(round(seconds))
    return f'{seconds // 60}:{seconds % 60:02d}/公里'


def _row(label, key, current, reference, kind):
    current, reference = _number(current), _number(reference)
    if current is None or reference is None:
        return None
    delta = current - reference
    rounded = round(delta)
    if kind == 'pace':
        direction = '持平' if rounded == 0 else ('更快' if rounded < 0 else '更慢')
        delta_text = '持平' if rounded == 0 else f'{"快" if rounded < 0 else "慢"} {abs(rounded)} 秒/公里'
        current_text, reference_text = _fmt_pace(current), _fmt_pace(reference)
    elif kind == 'stability':
        direction = '持平' if rounded == 0 else ('更不稳定' if rounded > 0 else '更稳定')
        delta_text = '持平' if rounded == 0 else f'{"大" if rounded > 0 else "小"} {abs(rounded)} 秒/公里'
        current_text = f'{current:.1f} 秒/公里' if current is not None else '—'
        reference_text = f'{reference:.1f} 秒/公里' if reference is not None else '—'
    elif kind in ('elapsed', 'duration'):
        direction = '持平' if rounded == 0 else ('用时更少' if rounded < 0 else '用时更多')
        delta_text = '持平' if rounded == 0 else f'{"少" if rounded < 0 else "多"} {_fmt_duration(abs(rounded))}'
        current_text, reference_text = _fmt_duration(current), _fmt_duration(reference)
    elif kind == 'hr':
        direction = '持平' if rounded == 0 else ('更高' if rounded > 0 else '更低')
        delta_text = '持平' if rounded == 0 else f'{"高" if rounded > 0 else "低"} {abs(rounded)} 次/分'
        current_text, reference_text = f'{current:.0f} 次/分', f'{reference:.0f} 次/分'
    elif kind == 'power':
        direction = '持平' if rounded == 0 else ('更高' if rounded > 0 else '更低')
        delta_text = '持平' if rounded == 0 else f'{"高" if rounded > 0 else "低"} {abs(rounded)} 瓦'
        current_text, reference_text = f'{current:.0f} 瓦', f'{reference:.0f} 瓦'
    elif kind == 'pct':
        value = round(delta, 1)
        direction = '持平' if value == 0 else ('数值更高' if value > 0 else '数值更低')
        delta_text = '持平' if value == 0 else f'{"+" if value > 0 else "−"}{abs(value):.1f} 个百分点'
        current_text, reference_text = f'{current:.1f}%', f'{reference:.1f}%'
    elif kind == 'efficiency':
        value = round(delta, 1)
        direction = '持平' if value == 0 else ('更高' if value > 0 else '更低')
        delta_text = '持平' if value == 0 else f'{"+" if value > 0 else "−"}{abs(value):.1f} (米/小时)/(次/分)'
        current_text, reference_text = f'{current:.1f}', f'{reference:.1f}'
    elif kind == 'distance':
        value = round(delta / 1000.0, 2)
        direction = '相同' if value == 0 else ('更长' if value > 0 else '更短')
        delta_text = '相同' if value == 0 else f'{"+" if value > 0 else "−"}{abs(value):.2f} 公里'
        current_text, reference_text = f'{current / 1000:.2f} 公里', f'{reference / 1000:.2f} 公里'
    else:
        raise ValueError(f'unknown metric kind: {kind}')
    return {
        'key': key, 'label': label, 'current': current, 'reference': reference,
        'delta': delta, 'unit_kind': kind, 'current_text': current_text,
        'reference_text': reference_text, 'delta_text': delta_text, 'direction': direction,
    }


def build_comparison(target_row, target_analysis: dict, reference_row,
                     reference_analysis: dict, explicit: bool = False,
                     selection_reason: Optional[dict] = None) -> dict:
    """生成双方 record 事实的结构化比较，不做能力进步／退步判断。"""
    target_category = str(target_row.get('category') or '')
    reference_category = str(reference_row.get('category') or '')
    same_kind = target_category == reference_category
    if same_kind and target_category in WORKOUT_CATEGORIES:
        current, reference = comparison_metrics(target_analysis), comparison_metrics(reference_analysis)
        scope = current.get('scope') or '主工作段'
    else:
        # 跨类指定只比较双方整场共同口径，避免主段对整场。
        current, reference = _whole_metrics(target_analysis), _whole_metrics(reference_analysis)
        scope = '整场'

    race = target_category in RACE_CATEGORIES and reference_category in RACE_CATEGORIES
    definitions = [
        ('comparison_distance', '比较距离', 'distance_m', 'distance'),
        ('elapsed', '总成绩' if race else '比较段用时', 'elapsed_sec', 'elapsed'),
        ('pace', '平均配速', 'pace_sec_per_km', 'pace'),
        ('hr', '平均心率', 'avg_hr', 'hr'),
        ('power', '平均功率', 'avg_power', 'power'),
    ]
    if race:
        definitions += [
            ('pa_hr', '心率效率漂移', 'pa_hr_pct', 'pct'),
            ('first_half_pace', '前半程配速', 'first_half_pace_sec', 'pace'),
            ('second_half_pace', '后半程配速', 'second_half_pace_sec', 'pace'),
        ]
    elif same_kind and target_category in WORKOUT_CATEGORIES:
        definitions += [
            ('efficiency', '主段心率效率', 'efficiency', 'efficiency'),
            ('stability', '配速稳定性（数值越小越稳定）', 'stability_pace_sec', 'stability'),
        ]
    rows = [r for r in (_row(label, key, current.get(field), reference.get(field), kind)
                        for key, label, field, kind in definitions) if r]

    checkpoints = []
    if race:
        ref_cps = {float(cp.get('distance_km')): cp
                   for cp in ((reference_analysis.get('race') or {}).get('checkpoints') or [])}
        for cp in ((target_analysis.get('race') or {}).get('checkpoints') or []):
            distance = _number(cp.get('distance_km'))
            other = ref_cps.get(distance)
            if not other:
                continue
            cur_time = _number((cp.get('record_precise') or {}).get('elapsed_sec'))
            ref_time = _number((other.get('record_precise') or {}).get('elapsed_sec'))
            row = _row(f'共同检查点 {distance:g} 公里', f'checkpoint_{distance:g}',
                       cur_time, ref_time, 'elapsed')
            if row:
                row['direction'] = ('同时到达' if round(row['delta']) == 0
                                    else ('更早到达' if row['delta'] < 0 else '更晚到达'))
                checkpoints.append(row)
    rows += checkpoints

    return {
        'status': 'ok' if rows else 'insufficient_data',
        'rule_version': FOCUS_COMPARISON_RULE_VERSION,
        'selection': 'manual' if explicit else 'auto',
        'same_kind': same_kind,
        'comparison_label': '同类参照' if same_kind else '非同类参照',
        'scope': scope,
        'target': _activity_brief(target_row),
        'reference': _activity_brief(reference_row),
        'target_analysis_hash': analysis_fingerprint(target_analysis),
        'reference_analysis_hash': analysis_fingerprint(reference_analysis),
        'selection_reason': selection_reason or {
            'rule': 'runner_specified' if explicit else 'same_kind_structure_distance_pace_recency',
        },
        'metrics': rows,
        'conditions': {
            'target_plan': ((target_analysis.get('race') or {}).get('plan') or {}).get('target'),
            'reference_plan': ((reference_analysis.get('race') or {}).get('plan') or {}).get('target'),
            'target_temperature_mid_c': _mid_temperature(target_row),
            'reference_temperature_mid_c': _mid_temperature(reference_row),
            'note': '天气、赛道、课程结构与目标差异只用于解释；两次活动不构成确定能力变化。',
        },
        'completion': {
            'target': current.get('completion_text'),
            'reference': reference.get('completion_text'),
        } if same_kind and target_category in WORKOUT_CATEGORIES else None,
        'evidence_boundary': '仅比较共同口径；不得据此直接判定能力进步或退步。',
    }


def unavailable_comparison(reason: str, reference_row=None, explicit=False) -> dict:
    return {
        'status': 'unavailable', 'rule_version': FOCUS_COMPARISON_RULE_VERSION,
        'selection': 'manual' if explicit else 'auto', 'message': str(reason),
        'reference': _activity_brief(reference_row) if reference_row is not None else None,
        'evidence_boundary': '参照不可用时不伪造比较数据。',
    }


def select_automatic_reference(df: pd.DataFrame, target_row, target_analysis: dict,
                               analysis_builder: Callable) -> tuple:
    """按 PRD 的硬门槛与三级排序选择参照，返回 (row, analysis, reason)。"""
    target_date = pd.Timestamp(target_row.get('date'))
    category = str(target_row.get('category') or '')
    if not has_comparison_evidence(target_analysis, category):
        return None, None, {'rule': 'target_missing_common_record_evidence'}
    candidates = df[(df['activity_id'].astype(str) != str(target_row.get('activity_id')))
                    & (pd.to_datetime(df['date']) < target_date)
                    & (df['category'].astype(str) == category)].copy()
    if candidates.empty:
        return None, None, {'rule': 'no_same_kind_prior_activity'}

    target_metrics = comparison_metrics(target_analysis)
    evaluated = []
    for _, candidate in candidates.sort_values('date').iterrows():
        try:
            analysis = analysis_builder(candidate)
        except Exception:
            # 自动候选的 FIT 获取／分析失败只淘汰该候选；主报告继续生成。
            continue
        if not has_comparison_evidence(analysis, category):
            continue
        metrics = comparison_metrics(analysis)
        distance_delta = abs((metrics.get('distance_m') or 0) - (target_metrics.get('distance_m') or 0))
        duration_delta = abs((metrics.get('timer_sec') or 0) - (target_metrics.get('timer_sec') or 0))
        pace_delta = abs((metrics.get('pace_sec_per_km') or 0) - (target_metrics.get('pace_sec_per_km') or 0))
        evaluated.append((distance_delta, duration_delta, -pd.Timestamp(candidate['date']).value,
                          pace_delta, candidate, analysis, metrics))
    if not evaluated:
        return None, None, {'rule': 'no_candidate_with_common_record_evidence'}
    # 100 米／60 秒以内视为同一规模档，避免比赛 GPS 的厘米级距离差
    # 压倒更有意义的时长与强度差异；再比配速，仍相同取日期最近者。
    evaluated.sort(key=lambda item: (int(item[0] // 100.0), int(item[1] // 60.0),
                                     item[3], item[2], item[0], item[1]))
    distance_delta, duration_delta, _, pace_delta, row, analysis, metrics = evaluated[0]
    reason = {
        'rule': 'same_kind_structure_distance_duration_pace_recency',
        'category': category, 'scope': metrics.get('scope'),
        'distance_delta_m': round(distance_delta, 1),
        'duration_delta_sec': round(duration_delta, 1),
        'pace_delta_sec_per_km': round(pace_delta, 1),
        'text': (f'同类同结构；主比较段距离差 {distance_delta / 1000:.2f} 公里、'
                 f'时长差 {duration_delta:.0f} 秒、配速差 {pace_delta:.0f} 秒/公里；'
                 '仍相同则取日期最近者。'),
    }
    return row, analysis, reason
