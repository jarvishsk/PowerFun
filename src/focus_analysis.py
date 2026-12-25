"""PowerFun 6.2：重点专项分析报告编排

职责（PRD 6）：
- record 确定性分析缓存（cache/fit_record/record_<id>.json）：
  键入 FIT sha256、analyzer 版本、选段/课型配置、race plan、阈值；
- focus LLM 两阶段协议（当前 FOCUS_LLM_PROMPT_VERSION = 5）：
  独立 request / response / 校验 / 缓存（cache/llm/focus/focus_<id>.md），
  沿用 KimiWork 两阶段模式，不引入任何外部模型 API；
- LLM request 白名单：只包含确定性结构化摘要、必要赛段事实和跑者自述；
  原始逐秒 record、GPS 坐标、凭据、超出白名单的隐私字段一律不得进入；
- HTML：reports/PowerFun_Reports/run_focus_YYYYMMDD_<activity_id>.html，
  固定五部分、确定性关键对比、合并过程图与三口径/血缘图例，
  与标准深析和综合报告互链（只扫描已有文件）；
- 机器可读状态：FIT_NOT_FOUND / FIT_DOWNLOAD_FAILED / FIT_PARSE_FAILED /
  FIT_RECORD_EMPTY / INSUFFICIENT_COVERAGE / SEGMENT_DEFINITION_MISSING /
  RACE_PLAN_MISSING / AMBIGUOUS_ACTIVITY / LLM_RESPONSE_INVALID。
"""

import hashlib
import json
import logging
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional

from src.config import DEFAULT_CONFIG, USER_CONFIG
from src.fit_record_analyzer import (
    FIT_RECORD_ANALYZER_VERSION,
    FitRecordAnalyzer,
    FitRecordParseError,
)

logger = logging.getLogger("PowerFun.focus_analysis")

# 重点报告 LLM Prompt 版本（独立缓存；prompt 结构或事实约束变更时 +1）
# v2：暂停数、Pa:Hr 符号与证据边界；v3：资深马拉松教练视角与中文可读性
# v4：统一三维评价、训练／比赛分流、表现机制与能力证据边界
# v5：新增确定性关键对比；固定表格移出模型正文，检查点只解释执行结果
FOCUS_LLM_PROMPT_VERSION = 5

# 教练点评五个必需小节（完整且顺序固定）
FOCUS_REQUIRED_SECTIONS = [
    '## 🎯 训练目标与完成评价',
    '## 🔬 关键过程与能力表现',
    '## 🔁 关键对比',
    '## 📐 关键数据与风险提示',
    '## 💡 总结与下一步建议',
]

# 第一小节必须分别交代三项判断；这是评价维度，不新增报告章节。
FOCUS_REQUIRED_EVALUATIONS = ('计划与执行', '实际表现', '能力证据')

FOCUS_BRIEF_BEGIN = '<<<BRIEF>>>'
FOCUS_BRIEF_END = '<<<END>>>'


class FocusError(Exception):
    """重点报告机器可读错误（code 属性为状态码）。"""

    def __init__(self, code: str, message: str):
        super().__init__(f"[{code}] {message}")
        self.code = code


# ------------------------------------------------------------------
# 路径
# ------------------------------------------------------------------
def record_cache_path(activity_id) -> Path:
    return Path(DEFAULT_CONFIG['cache_dir']) / 'fit_record' / f'record_{activity_id}.json'


def focus_llm_cache_path(activity_id) -> Path:
    return Path(DEFAULT_CONFIG['cache_dir']) / 'llm' / 'focus' / f'focus_{activity_id}.md'


def focus_llm_runtime_dir(activity_id) -> Path:
    return Path(DEFAULT_CONFIG['llm_runtime_dir']) / 'focus' / str(activity_id)


def focus_report_path(analysis_dir: Path, date_str: str, activity_id) -> Path:
    return Path(analysis_dir) / f'run_focus_{date_str.replace("-", "")}_{activity_id}.html'


# ------------------------------------------------------------------
# 确定性序列化与哈希（与 main.py 同一口径语义，独立实现避免循环依赖）
# ------------------------------------------------------------------
def _json_safe(obj):
    import numpy as np
    import pandas as pd
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    if isinstance(obj, np.ndarray):
        return _json_safe(obj.tolist())
    if isinstance(obj, np.generic):
        return _json_safe(obj.item())
    if isinstance(obj, float) and obj != obj:
        return None
    try:
        if obj is not None and pd.isna(obj):
            return None
    except (TypeError, ValueError):
        pass
    return obj


def stable_hash(obj) -> str:
    blob = json.dumps(_json_safe(obj), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode('utf-8')).hexdigest()


def _user_note_hash(user_note: Optional[str]) -> str:
    return hashlib.sha256(user_note.encode('utf-8')).hexdigest() if user_note else ''


# ------------------------------------------------------------------
# FIT 获取（归档优先，按需补取历史活动）
# ------------------------------------------------------------------
def obtain_fit_bytes(activity_id, fetcher=None) -> bytes:
    """读取本地归档；缺失时按需下载并归档。失败抛 FocusError。"""
    from src.fit_archive import FitArchiveError, archive_fit, load_fit_bytes, verify_archive
    try:
        if verify_archive(activity_id):
            return load_fit_bytes(activity_id)
    except FitArchiveError as e:
        raise FocusError('FIT_PARSE_FAILED', f'FIT 归档损坏: {e}')

    if fetcher is None:
        from src.personal_api import _build_client
        client, _ = _build_client()
        if client is None:
            raise FocusError('FIT_DOWNLOAD_FAILED',
                             '本地无 FIT 归档且无法构建 Garmin 客户端（密钥缺失）')
        try:
            zip_bytes = client.download_activity(int(activity_id))
        except Exception as e:
            raise FocusError('FIT_DOWNLOAD_FAILED', f'FIT 下载失败: {e}')
        finally:
            try:
                client.close()
            except Exception:
                pass
    else:
        zip_bytes = fetcher(activity_id)
        if not zip_bytes:
            raise FocusError('FIT_DOWNLOAD_FAILED', f'FIT 下载失败 (id={activity_id})')

    try:
        archive_fit(activity_id, zip_bytes=zip_bytes)
        return load_fit_bytes(activity_id)
    except FitArchiveError as e:
        raise FocusError('FIT_PARSE_FAILED', f'FIT 归档损坏: {e}')


# ------------------------------------------------------------------
# record 分析缓存
# ------------------------------------------------------------------
def display_cache_key() -> str:
    """显示层独立键；只控制 display 降采样，不参与确定性指标缓存键。"""
    from src.fit_record_analyzer import DISPLAY_BUCKET_SEC, DISPLAY_MAX_POINTS
    return stable_hash({'bucket_sec': DISPLAY_BUCKET_SEC,
                        'max_points': DISPLAY_MAX_POINTS})


def record_cache_key(fit_sha256: str, override: dict, race_plan: Optional[dict],
                     temp_mid: Optional[float] = None,
                     max_hr: Optional[int] = None) -> str:
    """确定性指标缓存键：只纳入会影响指标、选段或计划判断的输入。

    display 参数由 display_cache_key 单独管理；其变化只重建 display 序列，
    不得重新执行完整 analyze，也不得使 focus LLM 缓存失效。
    """
    from src.fit_record_analyzer import (
        HR_ANOMALY_MIN_DURATION_SEC, HR_ANOMALY_THRESHOLD_OFFSET_BPM,
        PA_HR_MIN_COVERAGE, PA_HR_MIN_DISTANCE_M,
        RECORD_GAP_THRESHOLD_SEC, SHORT_GAP_MAX_SEC,
    )
    return stable_hash({
        'fit_sha256': fit_sha256,
        'analyzer_version': FIT_RECORD_ANALYZER_VERSION,
        'override': override or {},
        'race_plan': race_plan or {},
        'temp_mid': temp_mid,
        'max_hr': max_hr,
        'thresholds': {
            'record_gap_threshold_sec': RECORD_GAP_THRESHOLD_SEC,
            'short_gap_max_sec': SHORT_GAP_MAX_SEC,
            'pa_hr_min_coverage': PA_HR_MIN_COVERAGE,
            'pa_hr_min_distance_m': PA_HR_MIN_DISTANCE_M,
            'hr_anomaly_threshold_offset_bpm': HR_ANOMALY_THRESHOLD_OFFSET_BPM,
            'hr_anomaly_min_duration_sec': HR_ANOMALY_MIN_DURATION_SEC,
        },
    })


def build_record_analysis(activity_row, override: Optional[dict] = None,
                          race_plan: Optional[dict] = None,
                          force: bool = False, fetcher=None) -> dict:
    """构建 record 分析；指标与 display 分层缓存，display 变化不重算指标。"""
    activity_id = str(activity_row.get('activity_id'))
    fit_bytes = obtain_fit_bytes(activity_id, fetcher=fetcher)
    import hashlib as _h
    fit_sha = _h.sha256(fit_bytes).hexdigest()

    def _f(v):
        try:
            import pandas as pd
            return float(v) if v is not None and not pd.isna(v) else None
        except (TypeError, ValueError):
            return None
    tmin, tmax = _f(activity_row.get('min_temperature')), _f(activity_row.get('max_temperature'))
    temp_mid = round((tmin + tmax) / 2.0, 1) if tmin is not None and tmax is not None else None
    max_hr = int(USER_CONFIG.get('max_hr') or 188)

    # 活动行已经应用人工课型覆盖；override 缺 category 时继承其有效课型。
    import pandas as _pd
    eff_override = dict(override) if override else {}
    _ov_cat = eff_override.get('category')
    if not _ov_cat or (_pd.isna(_ov_cat) if not isinstance(_ov_cat, (list, dict)) else True):
        _row_cat = activity_row.get('category')
        if _row_cat is not None and not _pd.isna(_row_cat):
            eff_override['category'] = str(_row_cat)

    key = record_cache_key(fit_sha, eff_override, race_plan,
                           temp_mid=temp_mid, max_hr=max_hr)
    display_key = display_cache_key()
    cache_p = record_cache_path(activity_id)

    def _new_analyzer():
        return FitRecordAnalyzer(
            fit_bytes, activity_id, override=eff_override, race_plan=race_plan,
            max_hr=max_hr, temp_mid=temp_mid, humidity=None)

    def _save(ra):
        cache_p.parent.mkdir(parents=True, exist_ok=True)
        cache_p.write_text(json.dumps(_json_safe(ra), ensure_ascii=False, indent=1),
                           encoding='utf-8')

    if not force and cache_p.exists():
        try:
            cached = json.loads(cache_p.read_text(encoding='utf-8'))
            if cached.get('cache_key') == key:
                # 指标缓存直接复用；仅显示参数变化时，只从 FIT 重建降采样序列。
                if cached.get('display_key') != display_key:
                    cached['display'] = _new_analyzer()._display_series()
                    cached['display_key'] = display_key
                    _save(cached)
                cached['cache'] = 'hit'
                return cached
        except (json.JSONDecodeError, IOError):
            pass  # 缓存损坏：重算

    try:
        ra = _new_analyzer().analyze()
    except FitRecordParseError as e:
        code = 'FIT_RECORD_EMPTY' if 'FIT_RECORD_EMPTY' in str(e) else 'FIT_PARSE_FAILED'
        raise FocusError(code, str(e))

    ra['cache_key'] = key
    ra['display_key'] = display_key
    ra['cache'] = 'miss'
    _save(ra)
    return ra


# ------------------------------------------------------------------
# LLM request 白名单摘要（隐私边界：无原始逐秒、无 GPS）
# ------------------------------------------------------------------
def _m(metric: dict):
    """指标摘要：值 + 口径 + 覆盖率 + 缺失原因（不带扩展字段）。"""
    if not isinstance(metric, dict):
        return metric
    return {
        'value': metric.get('value'), 'unit': metric.get('unit'),
        'value_kind': metric.get('value_kind'), 'source': metric.get('source'),
        'time_basis': metric.get('time_basis'), 'weighting': metric.get('weighting'),
        'coverage': metric.get('coverage'), 'missing_reason': metric.get('missing_reason'),
    }


def checkpoint_execution(checkpoint: dict) -> dict:
    """检查点只保留执行事实；分圈对照与误差字段留在内部分析／测试中。"""
    precise = checkpoint.get('record_precise') or {}
    actual = precise.get('elapsed_sec')
    anchor, upper = checkpoint.get('anchor_sec'), checkpoint.get('upper_sec')
    delta = result = None
    if isinstance(actual, (int, float)) and isinstance(anchor, (int, float)):
        if actual < anchor:
            delta = round(actual - anchor, 1)
            result = 'ahead_of_anchor'
        elif isinstance(upper, (int, float)) and actual <= upper:
            delta = round(actual - anchor, 1)
            result = 'within_window'
        else:
            delta = round(actual - anchor, 1)
            result = 'beyond_upper'
    return {
        'distance_km': checkpoint.get('distance_km'),
        'anchor_sec': anchor, 'upper_sec': upper,
        'actual_elapsed_sec': actual,
        'plan_delta_sec': delta, 'execution_result': result,
    }


def race_segment_execution(segment: dict) -> dict:
    """比赛赛段只向模型提供执行结果，不提供 record／lap 核对字段。"""
    precise = segment.get('record_precise') or {}
    return {
        'start_km': segment.get('start_km'), 'end_km': segment.get('end_km'),
        'note': segment.get('note'),
        'planned_pace_min_sec': segment.get('planned_pace_min_sec'),
        'planned_pace_max_sec': segment.get('planned_pace_max_sec'),
        'actual_pace_sec_per_km': precise.get('pace_sec_per_km'),
        'actual_avg_hr': precise.get('avg_hr_weighted'),
        'execution_result': segment.get('record_deviation'),
    }


def build_llm_payload(record_analysis: dict, activity_row, user_note: Optional[str],
                      comparison: Optional[dict] = None) -> dict:
    """构造进入模型请求的白名单结构化摘要。

    明确排除：display.series（降采样序列）、任何逐秒数组、GPS 坐标、
    凭据、非白名单隐私字段。新增字段必须同步更新
    tests/test_focus_analysis.py 的隐私白名单测试。
    """
    pa = record_analysis.get('pa_hr') or {}
    segs = record_analysis.get('segments') or {}
    race = record_analysis.get('race') or {}
    anomalies = record_analysis.get('anomalies') or {}

    def _seg_brief(items):
        out = []
        for it in items or []:
            out.append({k: (it.get(k) if not isinstance(it.get(k), dict) else _m(it[k]))
                        for k in ('index', 'label', 'start', 'end', 'distance_m',
                                  'timer_sec', 'duration_sec', 'hr_coverage',
                                  'hr_at_start', 'hr_at_end', 'hr_drop', 'status',
                                  'missing_reason') if k in it}
                        | {k: _m(it[k]) for k in
                           ('pace_sec_per_km', 'avg_hr_weighted', 'max_hr',
                            'avg_power_weighted', 'avg_cadence_weighted') if k in it})
        return out

    payload = {
        'activity': {
            'activity_id': str(activity_row.get('activity_id')),
            'date': str(activity_row.get('date'))[:19],
            'title': activity_row.get('title'),
            'category': activity_row.get('category'),
            'category_source': activity_row.get('category_source'),
            'distance_km': _json_safe(activity_row.get('distance')),
            'duration_min': _json_safe(activity_row.get('duration_min')),
            'avg_hr': _json_safe(activity_row.get('avg_hr')),
            'max_hr': _json_safe(activity_row.get('max_hr')),
        },
        'provenance': {
            'fit_sha256': record_analysis.get('fit_sha256'),
            'analyzer_version': record_analysis.get('analyzer_version'),
            'schema_version': record_analysis.get('schema_version'),
            'thresholds': (record_analysis.get('source') or {}).get('thresholds'),
            'record_count': (record_analysis.get('source') or {}).get('record_count'),
        },
        'time': {**{k: _m(v) for k, v in (record_analysis.get('time') or {}).items()
                    if isinstance(v, dict)},
                 # 暂停/记录缺口摘要（验收问题 4：模型必须知道暂停数才能如实表述；
                 # 仅边界时间+时长，不含任何逐秒数据）
                 'pauses': (record_analysis.get('time') or {}).get('pauses') or [],
                 'record_gaps': (record_analysis.get('time') or {}).get('record_gaps') or []},
        'pa_hr': {k: v for k, v in pa.items() if k not in ('lap_reference', 'difference')},
        'segments': {
            'status': segs.get('status'), 'evidence': segs.get('evidence'),
            'category': segs.get('category'),
            'work': _seg_brief(segs.get('work')),
            'recovery': _seg_brief(segs.get('recovery')),
            'group_changes': segs.get('group_changes'),
            'tempo_work_segment': segs.get('tempo_work_segment'),
            'full_pa_hr': segs.get('full_pa_hr'),
        },
        'race': {
            'status': race.get('status'),
            'plan': race.get('plan'),
            'weather': race.get('weather'),
            'checkpoints': [checkpoint_execution(cp) for cp in race.get('checkpoints') or []],
            'segments': [race_segment_execution(s) for s in race.get('segments') or []],
            'start_finish': race.get('start_finish'),
        } if race.get('status') == 'ok' else {'status': race.get('status'),
                                              'note': race.get('note')},
        'anomalies': {
            'hr_threshold_bpm': anomalies.get('hr_threshold_bpm'),
            'sustained_high_hr': anomalies.get('sustained_high_hr'),
            'single_point_spikes_count': len(anomalies.get('single_point_spikes') or []),
            'gaps': {k: v for k, v in (anomalies.get('gaps') or {}).items()
                     if k != 'intervals'},
            'nonmonotonic_distance_count': anomalies.get('nonmonotonic_distance_count'),
            'duplicate_timestamp_count': anomalies.get('duplicate_timestamp_count'),
            'metric_coverage': anomalies.get('metric_coverage'),
        },
        'selection_config': (record_analysis.get('selection') or {}).get('config'),
        'comparison': comparison or {
            'status': 'unavailable', 'message': '暂无可比活动',
            'evidence_boundary': '没有参照时不强行比较。',
        },
        'user_note': user_note or '',
    }
    return payload


def render_prompt(payload: dict) -> str:
    """将白名单摘要渲染为两阶段 KimiWork 请求文本。"""
    body = json.dumps(_json_safe(payload), ensure_ascii=False, indent=1, sort_keys=True)
    n_pauses = len((payload.get('time') or {}).get('pauses') or []) \
        if isinstance(payload.get('time'), dict) else 0
    activity = payload.get('activity') or {}
    race = payload.get('race') or {}
    is_race = activity.get('category') == 'half_marathon' or race.get('status') == 'ok'
    if is_race:
        track_name = '比赛复盘'
        track_focus = """重点回答：赛前目标与天气修正是否合理，配速策略是否执行，检查点和赛段偏差如何形成成绩，
速度释放与生理负荷有什么关系，比赛付出了什么代价。区分“按计划执行”和“临场调整合理”；
偏离计划不自动等于失误，达成目标也不自动等于策略优秀。建议面向下一场同类比赛。"""
    else:
        track_name = '训练分析'
        track_focus = """重点回答：训练目的与目标强度是什么，主体训练是否实现预期刺激，输出是否稳定，
配速、心率、功率与跑者体感是否一致，为这次刺激付出了什么训练成本。无明确计划时，
“计划符合度”写不适用，只评价实际执行稳定性；建议面向下一次同类训练。"""

    return f"""你是一名资深马拉松教练。请基于以下确定性数据，为这场重要活动写专业复盘。
报告服务于训练或比赛决策，不要写成数据审计报告，不讨论算法版本、缓存、文件哈希或系统配置。
本次分析轨道：{track_name}
{track_focus}

内部分析顺序（用于思考，不得扩成七个章节）：
目标与背景 → 表现与执行 → 表现形成机制 → 训练刺激／比赛策略 → 限制与代价 → 能力证据与更新 → 综合评价。
先找证据链，再下结论；全文只突出 1—2 个最关键发现，不堆砌指标。

统一评价层（必须执行）：
1. 计划与执行：分别判断计划符合度与调整合理性，说明偏差及代价；无计划时明确写不适用。
2. 实际表现：判断输出、稳定性、目标达成和生理代价，不与“执行优秀”混为一谈。
3. 能力证据：说明本次活动支持什么能力、证据强度及适用范围；不得由单次表现随意外推。
在第一小节用三个独立短段明确写出“计划与执行：”“实际表现：”“能力证据：”，每项都有判断和理由；
不强制打“优秀／良好”等等级，但不得用一句笼统好评替代三项评价。目标完成 ≠ 执行优秀 ≠ 能力优秀。

证据边界（违反即视为编造）：
A. 只允许使用本 request JSON 内的事实与数值，不使用外部数据，不引用其他报告；推断必须标注为推断。
B. 未提供跑者自述时，只评价实际行为及结果，不声称知道跑者的真实决策意图，不从结果反推决策过程。
C. 单次活动不能识别有氧、意志力等因素各自贡献，也不能单独证明阈值或其他能力已经提升。
D. 即使提供两次活动对比，也只构成有限的表现证据，不得写确定的能力进步、退步或历史能力更新。
   天气、赛道、课程结构与目标不同必须明确降级结论；能力证据限定于本次距离、强度和条件能支持的范围。
E. 暂停与缺口：本场显式暂停数以 request 中 time.pauses 数组为准——本请求记录到 {n_pauses} 段。
   pauses 非空时禁止写“无停表／未停表／没有暂停”，明确写段数时必须与 {n_pauses} 一致；
   pauses 为空时才可写“全程无停表”。记录缺口与暂停不得混为一谈或重复计数。
F. Pa:Hr：负值表示后半程单位心率推进效率下降，正值表示上升。其正负不能单独断定心率升降；
   心率方向必须依据 first_half／second_half 的 avg_hr_weighted 实际值陈述。
G. comparison 内的参照选择、数值、差值与方向均为 Python 已计算事实，不得重算或改写。
   关键对比表格由系统展示，模型只解释输出变化、成本变化、策略／条件差异及下一次如何使用证据；
   非同类参照只解释共同口径，不作同场能力判断；参照不可用时简要说明，不强行比较。
H. 检查点只讨论计划执行、偏差形成、调整合理性与成绩意义，不讨论 record／lap 数据核对或准确性验证。

表达与输出：
1. 全部使用自然、简洁的中文；英文缩写只保留确有必要的 Pa:Hr，并优先写“心率效率漂移”。
2. 配速写“分:秒/公里”，心率和功率取整数，百分比最多一位小数，时长写“分:秒”。
3. 不展示无训练价值的高精度小数，不讨论分圈与逐记录之间的微小误差。
4. 跑者自述中的课型、训练目的和课程结构是明确的人工信息，应据此解读；不得要求跑者处理系统配置。
5. 若存在节奏工作段或间歇工作／恢复段，优先分析训练主体，不用整场热身和返程稀释结论。
6. 暂停、缺口和异常只在足以影响判断时提及；无实质影响时一句带过或不展开。
7. 只解释已给出的计算事实，不重新计算、创造新指标、改变选段边界或把缺失值补成事实。
8. 输出必须依次包含且仅包含以下五个固定小节（标题一字不差）：
{chr(10).join(FOCUS_REQUIRED_SECTIONS)}
9. 第二小节解释 1—2 个关键发现的形成机制；第三小节在表格后只写 1—2 个最重要判断。
10. 第五小节只保留支撑结论的数据和真实限制，只允许段落和列表，不写 Markdown 表格。
11. 第五小节把三项评价合成为简洁结论，并给出具体到下一次同类训练或比赛的执行建议。
12. 全文末尾保留独立简短摘要标记块：{FOCUS_BRIEF_BEGIN}一行简报{FOCUS_BRIEF_END}

确定性数据：
{body}
"""


# ------------------------------------------------------------------
# response 校验与缓存
# ------------------------------------------------------------------
def validate_focus_response(content: str, payload: Optional[dict] = None) -> list:
    """response 结构 + 针对性事实校验（验收问题 4）。

    payload 提供时执行事实规则：
    - 暂停数一致性：request 有暂停时禁止"无停表/未停表"类表述；暂停数 >1 时
      禁止"唯一一次停表"类表述；无暂停时禁止"有/次停表"类表述；
    - 心率方向一致性：后半实际心率高于前半时，禁止"心率下降/略降"类结论
      （Pa:Hr 正值不得解释为心率下降）。
    """
    problems = []
    pos = 0
    for sec in FOCUS_REQUIRED_SECTIONS:
        idx = content.find(sec, pos)
        if idx == -1:
            problems.append(f"缺少或顺序错误的小节: {sec}")
            break
        pos = idx + len(sec)
    if FOCUS_BRIEF_BEGIN not in content or FOCUS_BRIEF_END not in content:
        problems.append(f"缺少 {FOCUS_BRIEF_BEGIN}...{FOCUS_BRIEF_END} 简报块")

    # 三项评价必须落在第一小节，避免把执行、表现和能力证据混成一句总评。
    first = content.find(FOCUS_REQUIRED_SECTIONS[0])
    second = content.find(FOCUS_REQUIRED_SECTIONS[1])
    if first != -1 and second > first:
        evaluation_text = content[first + len(FOCUS_REQUIRED_SECTIONS[0]):second]
        for dimension in FOCUS_REQUIRED_EVALUATIONS:
            if f'{dimension}：' not in evaluation_text and f'{dimension}:' not in evaluation_text:
                problems.append(f"第一小节缺少评价维度: {dimension}")

    # 固定对比表由 Python 渲染；模型在关键对比和数据风险节只写解释文字。
    import re
    for section_index in (2, 3):
        start = content.find(FOCUS_REQUIRED_SECTIONS[section_index])
        end = content.find(FOCUS_REQUIRED_SECTIONS[section_index + 1], start + 1)
        if start != -1 and end > start:
            section_text = content[start + len(FOCUS_REQUIRED_SECTIONS[section_index]):end]
            if re.search(r'^\s*\|?.+\|.+\|?\s*$', section_text, flags=re.MULTILINE):
                problems.append(f'{FOCUS_REQUIRED_SECTIONS[section_index]} 不允许模型手写 Markdown 表格')

    if payload:
        n_pauses = len(((payload.get('time') or {}).get('pauses')) or [])
        # 明确写出的暂停段数必须与 request 一致；同时覆盖“2 段显式暂停”
        # 与“暂停共 2 段”两类常用语序。只写暂停事实而未写数量时不强制补数字。
        import re
        number = r'\d+|零|〇|一|二|两|三|四|五|六|七|八|九|十'
        chinese = {'零': 0, '〇': 0, '一': 1, '二': 2, '两': 2, '三': 3,
                   '四': 4, '五': 5, '六': 6, '七': 7, '八': 8, '九': 9, '十': 10}
        patterns = [
            rf'(?P<count>{number})\s*(?:段|次)\s*(?:显式)?\s*(?:停表|暂停)',
            rf'(?:停表|暂停)\s*(?:记录到|记录了|为|共|计|有|到|：|:|\s)*'
            rf'(?P<count>{number})\s*(?:段|次)',
        ]
        for pattern in patterns:
            for match in re.finditer(pattern, content):
                token = match.group('count')
                stated = int(token) if token.isdigit() else chinese[token]
                if stated != n_pauses:
                    problems.append(
                        f"事实矛盾: request 记录 {n_pauses} 段显式暂停，"
                        f"response 明确写为 {stated} 段／次")
        if n_pauses > 0:
            for bad in ('无停表', '未停表', '没有停表', '全程无暂停', '未出现停表',
                        '无暂停', '没有暂停'):
                if bad in content:
                    problems.append(
                        f"事实矛盾: request 记录 {n_pauses} 段显式暂停，"
                        f"response 出现「{bad}」")
        if n_pauses > 1:
            for bad in ('唯一停表', '唯一一次停表', '唯一一次暂停', '仅一次停表',
                        '仅一次暂停', '只有一次停表', '只有一次暂停'):
                if bad in content:
                    problems.append(
                        f"事实矛盾: request 记录 {n_pauses} 段显式暂停，"
                        f"response 出现「{bad}」")
        if n_pauses == 0:
            for bad in ('有停表', '出现停表', '次停表', '有暂停', '出现暂停', '次暂停'):
                if bad in content:
                    problems.append(
                        f"事实矛盾: request 记录 0 段显式暂停，"
                        f"response 出现「{bad}」")
        # 心率方向：以后半/前半实际加权心率为准
        pa = payload.get('pa_hr') or {}
        fh = (pa.get('first_half') or {}).get('avg_hr_weighted')
        sh = (pa.get('second_half') or {}).get('avg_hr_weighted')
        if isinstance(fh, (int, float)) and isinstance(sh, (int, float)):
            if sh > fh + 0.05:
                for bad in ('心率略降', '心率下降', '心率降低', '心率走低'):
                    if bad in content:
                        problems.append(
                            f"事实矛盾: 后半加权心率 {sh} 高于前半 {fh}，"
                            f"response 出现「{bad}」")
            elif sh < fh - 0.05:
                for bad in ('心率上升', '心率升高', '心率走高'):
                    if bad in content:
                        problems.append(
                            f"事实矛盾: 后半加权心率 {sh} 低于前半 {fh}，"
                            f"response 出现「{bad}」")
    return problems


def parse_brief(content: str) -> str:
    s = content.find(FOCUS_BRIEF_BEGIN)
    e = content.find(FOCUS_BRIEF_END)
    if s == -1 or e == -1 or e <= s:
        return ''
    return content[s + len(FOCUS_BRIEF_BEGIN):e].strip()


def strip_brief(content: str) -> str:
    """正文展示前移除内部简报标记块；简报只在页首展示一次。"""
    s = content.find(FOCUS_BRIEF_BEGIN)
    e = content.find(FOCUS_BRIEF_END)
    if s == -1 or e == -1 or e <= s:
        return content
    return (content[:s] + content[e + len(FOCUS_BRIEF_END):]).strip()


def read_focus_llm_cache(activity_id, user_note: Optional[str], analysis_hash: str):
    p = focus_llm_cache_path(activity_id)
    if not p.exists():
        return None
    try:
        lines = p.read_text(encoding='utf-8').split('\n')
        if len(lines) < 6:
            return None
        if not lines[0].startswith('user_note_hash: ') or not lines[1].startswith('model: '):
            return None
        if not lines[2].startswith('prompt_version: '):
            return None
        if not lines[3].startswith('analysis_hash: '):
            return None
        if lines[2].split(': ', 1)[1].strip() != str(FOCUS_LLM_PROMPT_VERSION):
            return None
        if lines[3].split(': ', 1)[1].strip() != analysis_hash:
            return None
        if lines[0].split(': ', 1)[1] != _user_note_hash(user_note):
            return None
        return '\n'.join(lines[5:]), lines[1].split(': ', 1)[1]
    except Exception as e:
        logger.warning(f"focus LLM 缓存读取失败，忽略: {e}")
        return None


def write_focus_llm_cache(activity_id, user_note, content: str,
                          analysis_hash: str, model: str = 'KimiWork') -> None:
    p = focus_llm_cache_path(activity_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        f"user_note_hash: {_user_note_hash(user_note)}\n"
        f"model: {model}\n"
        f"prompt_version: {FOCUS_LLM_PROMPT_VERSION}\n"
        f"analysis_hash: {analysis_hash}\n"
        f"\n"
        f"{content}",
        encoding='utf-8')


def write_focus_request(activity_id, prompt: str, user_note,
                        analysis_hash: str) -> Path:
    req_dir = focus_llm_runtime_dir(activity_id)
    req_dir.mkdir(parents=True, exist_ok=True)
    (req_dir / 'request.md').write_text(prompt, encoding='utf-8')
    (req_dir / 'context.json').write_text(json.dumps({
        'activity_id': str(activity_id),
        'user_note_hash': _user_note_hash(user_note),
        'prompt_version': FOCUS_LLM_PROMPT_VERSION,
        'analysis_hash': analysis_hash,
    }, ensure_ascii=False, indent=2), encoding='utf-8')
    return req_dir / 'request.md'


def resolve_focus_llm(record_analysis: dict, activity_row, user_note: Optional[str],
                      force: bool = False, response_path: Optional[str] = None,
                      comparison: Optional[dict] = None):
    """两阶段编排，返回 (llm_report, model)。

    - 缓存命中（非 force）：返回缓存内容；
    - response_path（第二阶段）：校验 context.json 与五小节+简报块，
      通过后写缓存；失败抛 FocusError(LLM_RESPONSE_INVALID) 且不落盘；
    - 未命中（第一阶段）：写 request.md 后返回 None（调用方打印
      LLM_REQUEST_REQUIRED 并退出）。
    """
    activity_id = str(activity_row.get('activity_id'))
    # analysis_hash 不得包含易变的缓存状态字段（cache='miss'/'hit'），
    # 否则第一阶段与第二阶段对同一分析会得到不同哈希；
    # 也不得包含 display 降采样数据与 cache_key（验收问题 2）：显示参数变化
    # 只重渲染，不重算指标、不使点评缓存失效
    a_hash = stable_hash({
        'record_analysis': {k: v for k, v in record_analysis.items()
                            if k not in ('cache', 'display', 'cache_key', 'display_key')},
        # 参照对象、双方分析事实及规则版本进入同一上下文哈希；换参照即失效。
        'comparison': comparison or {'status': 'unavailable', 'message': '暂无可比活动'},
    })

    if response_path is not None:
        resp_file = Path(response_path).expanduser()
        if not resp_file.exists():
            raise FocusError('LLM_RESPONSE_INVALID', f'response 文件不存在: {resp_file}')
        content = resp_file.read_text(encoding='utf-8')
        ctx_file = resp_file.parent / 'context.json'
        if not ctx_file.exists():
            raise FocusError('LLM_RESPONSE_INVALID',
                             f'缺少请求上下文: {ctx_file}；response 必须与 context.json 同目录提供')
        try:
            ctx = json.loads(ctx_file.read_text(encoding='utf-8'))
        except json.JSONDecodeError as e:
            raise FocusError('LLM_RESPONSE_INVALID', f'context.json 解析失败: {e}')
        cur = {'activity_id': activity_id,
               'user_note_hash': _user_note_hash(user_note),
               'prompt_version': str(FOCUS_LLM_PROMPT_VERSION),
               'analysis_hash': a_hash}
        for k, v in cur.items():
            if str(ctx.get(k)) != str(v):
                raise FocusError('LLM_RESPONSE_INVALID',
                                 f'response 上下文不一致: {k} 期望 {v!r} 实际 {ctx.get(k)!r}')
        payload = build_llm_payload(record_analysis, activity_row, user_note, comparison=comparison)
        problems = validate_focus_response(content, payload)
        if problems:
            raise FocusError('LLM_RESPONSE_INVALID',
                             '；'.join(problems) + '；未写缓存、未生成正式报告')
        write_focus_llm_cache(activity_id, user_note, content, a_hash)
        logger.info("✅ focus response 校验通过，已写入 focus LLM 缓存")
        return content, 'KimiWork'

    if not force:
        cached = read_focus_llm_cache(activity_id, user_note, a_hash)
        if cached is not None:
            logger.info("FOCUS_LLM_CACHE_HIT")
            return cached

    payload = build_llm_payload(record_analysis, activity_row, user_note, comparison=comparison)
    request_path = write_focus_request(activity_id, render_prompt(payload),
                                       user_note, a_hash)
    print(f"LLM_REQUEST_REQUIRED={request_path}")
    return None


# ------------------------------------------------------------------
# HTML 渲染
# ------------------------------------------------------------------
def _fmt_pace(sec):
    if sec is None:
        return '—'
    sec = int(round(sec))
    return f"{sec // 60}:{sec % 60:02d}"

def _fmt_dur(sec):
    if sec is None:
        return '—'
    sec = int(round(sec))
    return f"{sec // 60}:{sec % 60:02d}"

def _fmt_ts(iso):
    if not iso:
        return '—'
    return iso[11:19] if 'T' in iso else iso


def _fmt_coverage(value):
    return f'{value * 100:.1f}%' if isinstance(value, (int, float)) else '—'


def _fmt_deviation(value):
    return {
        'slower': '慢于计划',
        'faster': '快于计划',
        'in_range': '在计划内',
        'ahead_of_anchor': '领先参照点',
        'within_window': '在计划窗口内',
        'beyond_upper': '晚于窗口上限',
    }.get(value, value or '—')


def _metric_cell(m, fmt=None):
    if not isinstance(m, dict):
        return '—'
    if m.get('value') is None:
        reason = m.get('missing_reason') or '缺失'
        return f'<span class="missing">缺失：{reason}</span>'
    v = m['value']
    if fmt:
        v = fmt(v)
    elif isinstance(v, float) and m.get('unit') in ('bpm', 'W', 'spm'):
        v = f'{v:.0f}'
    unit = {'bpm': '次/分', 'W': '瓦', 'spm': '步/分',
            's/km': '/公里', 's': '秒'}.get(m.get('unit'), m.get('unit') or '')
    coverage = m.get('coverage')
    coverage_text = f'{coverage * 100:.0f}%' if isinstance(coverage, (int, float)) else '—'
    title = (f"来源：{m.get('source') or '—'}｜覆盖率：{coverage_text}｜"
             f"数值类型：{m.get('value_kind') or '—'}")
    return f'<span class="metric" title="{title}">{v} <small>{unit}</small></span>'


def _sparkline_svg(series, key, color, w=560, h=90):
    """降采样曲线；长缺口（gap_before）处拆为多段 polyline，不跨缺口连线。"""
    vals = [(p['elapsed_sec'], p.get(key)) for p in series if p.get(key) is not None]
    if len(vals) < 2:
        return ''
    # 带断点信息的点序列：缺 key 值的桶同样造成断段
    pts_in = []
    for p in series:
        if p.get(key) is None:
            continue
        pts_in.append((p['elapsed_sec'], p[key], bool(p.get('gap_before'))))
    xs = [v[0] for v in pts_in]
    ys = [v[1] for v in pts_in]
    x0, x1 = min(xs), max(xs)
    y0, y1 = min(ys), max(ys)
    if x1 <= x0 or y1 <= y0:
        return ''
    segs = []           # 每段是连续 points 字符串列表
    cur = []
    for x, y, brk in pts_in:
        if brk and cur:
            segs.append(cur)
            cur = []
        cur.append(f"{10 + (x - x0) / (x1 - x0) * (w - 20):.1f},"
                   f"{h - 10 - (y - y0) / (y1 - y0) * (h - 20):.1f}")
    if cur:
        segs.append(cur)
    lines = ''.join(
        f'<polyline points="{" ".join(s)}" fill="none" stroke="{color}" stroke-width="1.5"/>'
        for s in segs if len(s) >= 2)
    return (f'<svg viewBox="0 0 {w} {h}" class="spark" role="img">'
            f'{lines}'
            f'<text x="10" y="14" class="spark-label">{y1:.0f}</text>'
            f'<text x="10" y="{h - 4}" class="spark-label">{y0:.0f}</text></svg>')


def render_comparison_table(comparison: Optional[dict]) -> str:
    """固定关键对比表由 Python 直接生成，模型不输出 Markdown 表格。"""
    import html
    if not comparison or comparison.get('status') != 'ok':
        message = (comparison or {}).get('message') or '暂无可比活动'
        return f'<p class="note">{html.escape(str(message))}，本次不强行比较。</p>'
    ref = comparison.get('reference') or {}
    label = html.escape(comparison.get('comparison_label') or '参照')
    scope = html.escape(comparison.get('scope') or '共同口径')
    heading = (f'<p class="note">{label}：{html.escape(str(ref.get("date", ""))[:10])} '
               f'{html.escape(str(ref.get("title") or ref.get("activity_id") or ""))}'
               f'｜比较范围：{scope}。两次活动仅作表现对照，不直接判定能力变化。</p>')
    completion = comparison.get('completion') or {}
    completion_html = ''
    if completion.get('target') or completion.get('reference'):
        completion_html = (f'<p class="note">主段完成度：本次 {html.escape(str(completion.get("target") or "—"))}'
                           f'；参照 {html.escape(str(completion.get("reference") or "—"))}。</p>')
    rows = ''.join(
        '<tr>'
        f'<td>{html.escape(str(row.get("label") or ""))}</td>'
        f'<td>{html.escape(str(row.get("current_text") or "—"))}</td>'
        f'<td>{html.escape(str(row.get("reference_text") or "—"))}</td>'
        f'<td>{html.escape(str(row.get("delta_text") or "—"))}</td>'
        f'<td>{html.escape(str(row.get("direction") or "—"))}</td>'
        '</tr>' for row in comparison.get('metrics') or [])
    return (heading + completion_html + '<div class="table-scroll"><table class="comparison-table">'
            '<thead><tr><th>指标</th><th>本次</th><th>参照</th>'
            '<th>差值（本次−参照）</th><th>方向</th></tr></thead><tbody>'
            + rows + '</tbody></table></div>')


def _combined_process_svg(series, w=760, h=290):
    """共享时间轴：心率左轴、配速右轴（反向）、功率蓝色阴影与三值提示。"""
    import html
    if not series:
        return ''
    left, right, top, bottom = 62, 70, 48, 42
    pw, ph = w - left - right, h - top - bottom
    times = [float(p['elapsed_sec']) for p in series]
    x0, x1 = min(times), max(times)
    if x1 <= x0:
        return ''

    def values(key):
        return [float(p[key]) for p in series if p.get(key) is not None]

    def domain(key, fallback):
        vals = values(key)
        if not vals:
            return fallback
        lo, hi = min(vals), max(vals)
        pad = max((hi - lo) * 0.08, 1.0)
        return lo - pad, hi + pad

    hr_lo, hr_hi = domain('hr', (80, 200))
    pace_lo, pace_hi = domain('pace_sec_per_km', (240, 480))
    power_vals = values('power')
    power_lo, power_hi = (min(power_vals), max(power_vals)) if power_vals else (0, 1)
    if power_hi <= power_lo:
        power_hi = power_lo + 1

    def x(value):
        return left + (float(value) - x0) / (x1 - x0) * pw

    def y_hr(value):
        return top + (hr_hi - float(value)) / (hr_hi - hr_lo) * ph

    def y_pace(value):
        # 配速数值越小（越快）越靠上。
        return top + (float(value) - pace_lo) / (pace_hi - pace_lo) * ph

    def y_power(value):
        return top + ph - (float(value) - power_lo) / (power_hi - power_lo) * ph

    def segments(key):
        output, current = [], []
        for point in series:
            if point.get(key) is None:
                continue
            if point.get('gap_before') and current:
                output.append(current)
                current = []
            current.append(point)
        if current:
            output.append(current)
        return [segment for segment in output if len(segment) >= 2]

    parts = [f'<svg viewBox="0 0 {w} {h}" class="process-svg" role="img" '
             'aria-label="心率、配速与功率共享时间轴过程图">']
    # 网格、左右轴和共享时间轴。
    for i in range(5):
        fraction = i / 4
        yy = top + fraction * ph
        hr_value = hr_hi - fraction * (hr_hi - hr_lo)
        pace_value = pace_lo + fraction * (pace_hi - pace_lo)
        pace_text = _fmt_pace(pace_value)
        parts.append(f'<line x1="{left}" y1="{yy:.1f}" x2="{left + pw}" y2="{yy:.1f}" class="grid"/>')
        parts.append(f'<text x="{left - 8}" y="{yy + 3:.1f}" text-anchor="end" class="axis hr-axis">{hr_value:.0f}</text>')
        parts.append(f'<text x="{left + pw + 8}" y="{yy + 3:.1f}" class="axis pace-axis">{pace_text}</text>')
    for i in range(5):
        value = x0 + (x1 - x0) * i / 4
        xx = x(value)
        parts.append(f'<text x="{xx:.1f}" y="{top + ph + 21}" text-anchor="middle" class="axis">{_fmt_dur(value)}</text>')
    parts.append(f'<text x="12" y="18" class="axis hr-axis">心率 次/分</text>'
                 f'<text x="{w - 8}" y="18" text-anchor="end" class="axis pace-axis">配速 分:秒/公里</text>')
    power_range = (f'{power_lo:.0f}–{power_hi:.0f} 瓦' if power_vals else '无数据')
    parts.append(f'<text x="{left}" y="26" class="legend-hr">● 心率</text>'
                 f'<text x="{left + 75}" y="26" class="legend-pace">● 配速（越快越向上）</text>'
                 f'<text x="{left + 245}" y="26" class="legend-power">■ 功率阴影 {html.escape(power_range)}（点按查看）</text>')

    for segment in segments('power'):
        points = ' '.join(f'{x(p["elapsed_sec"]):.1f},{y_power(p["power"]):.1f}' for p in segment)
        first_x, last_x = x(segment[0]['elapsed_sec']), x(segment[-1]['elapsed_sec'])
        parts.append(f'<path d="M {first_x:.1f} {top + ph} L {points} L {last_x:.1f} {top + ph} Z" '
                     'class="power-area"/>')
    for key, mapper, css in [('hr', y_hr, 'hr-line'), ('pace_sec_per_km', y_pace, 'pace-line')]:
        for segment in segments(key):
            points = ' '.join(f'{x(p["elapsed_sec"]):.1f},{mapper(p[key]):.1f}' for p in segment)
            parts.append(f'<polyline points="{points}" class="{css}"/>')

    # 每个降采样时间点提供三项实际值；<title> 同时支持桌面悬浮和手机点按。
    for point in series:
        hr = f'{point["hr"]:.0f} 次/分' if point.get('hr') is not None else '—'
        power = f'{point["power"]:.0f} 瓦' if point.get('power') is not None else '—'
        pace = f'{_fmt_pace(point.get("pace_sec_per_km"))}' if point.get('pace_sec_per_km') is not None else '—'
        anchor_y = y_hr(point['hr']) if point.get('hr') is not None else top + ph / 2
        tooltip = f'时间 {_fmt_dur(point["elapsed_sec"])}\n心率 {hr}\n配速 {pace}\n功率 {power}'
        parts.append(f'<circle cx="{x(point["elapsed_sec"]):.1f}" cy="{anchor_y:.1f}" r="6" class="tooltip-point">'
                     f'<title>{html.escape(tooltip)}</title></circle>')
    parts.append('</svg>')
    return ''.join(parts)


def render_focus_html(record_analysis: dict, llm_report: str, activity_row,
                      analysis_dir: Path, brief: str = '',
                      model_name: str = 'KimiWork', comparison: Optional[dict] = None) -> Path:
    """渲染教练版重点报告：五小节、关键对比、合并过程图与互链。"""
    analysis_dir = Path(analysis_dir)
    analysis_dir.mkdir(parents=True, exist_ok=True)
    activity_id = str(activity_row.get('activity_id'))
    date_str = str(activity_row.get('date'))[:10]

    pa = record_analysis.get('pa_hr') or {}
    segs = record_analysis.get('segments') or {}
    race = record_analysis.get('race') or {}
    display = record_analysis.get('display') or {}

    # ---- 第 2 部分：精细执行复盘 ----
    exec_html = ''
    if segs.get('conflict'):
        exec_html += (f"<p class='note'>⚠️ 分组证据冲突："
                      f"{segs['conflict'].get('note') or '已按人工配置分析'}</p>")
    if (segs.get('status') == 'ok' and segs.get('work')
            and segs.get('category') != 'tempo_run'):
        rows = []
        for w in segs['work']:
            rows.append(
                f"<tr><td>{w.get('index')}</td><td>{w.get('label') or '—'}</td>"
                f"<td>{_fmt_ts(w.get('start'))}–{_fmt_ts(w.get('end'))}</td>"
                f"<td>{(w.get('distance_m') or 0) / 1000:.2f} km</td>"
                f"<td>{_fmt_dur(w.get('timer_sec'))}</td>"
                f"<td>{_metric_cell(w.get('pace_sec_per_km'), _fmt_pace)}</td>"
                f"<td>{_metric_cell(w.get('avg_hr_weighted'))}</td>"
                f"<td>{_metric_cell(w.get('max_hr'))}</td>"
                f"<td>{_metric_cell(w.get('avg_power_weighted'))}</td>"
                f"<td>{_fmt_coverage(w.get('hr_coverage'))}</td></tr>")
        exec_html += (f"<h3>🏃 工作段（证据：{'人工配置' if segs.get('evidence') == 'manual_config' else 'FIT 标记'}）</h3>"
                      "<table><tr><th>#</th><th>段</th><th>时间</th><th>距离</th><th>计时</th>"
                      "<th>配速</th><th>均心率</th><th>最大心率</th><th>均功率</th><th>覆盖率</th></tr>"
                      + ''.join(rows) + "</table>")
        if segs.get('recovery'):
            rrows = []
            for r in segs['recovery']:
                rrows.append(
                    f"<tr><td>{r.get('index')}</td>"
                    f"<td>{_fmt_ts(r.get('start'))}–{_fmt_ts(r.get('end'))}</td>"
                    f"<td>{_fmt_dur(r.get('duration_sec'))}</td>"
                    f"<td>{((r.get('distance_m') or 0)) / 1000:.2f} km</td>"
                    f"<td>{r.get('hr_at_start') or '—'} → {r.get('hr_at_end') or '—'}</td>"
                    f"<td>{('−' + format(r['hr_drop'], '.0f')) if r.get('hr_drop') is not None else '—'}</td></tr>")
            exec_html += ("<h3>🌬️ 恢复段</h3>"
                          "<table><tr><th>#</th><th>时间</th><th>时长</th><th>距离</th>"
                          "<th>心率起→止</th><th>下降</th></tr>" + ''.join(rrows) + "</table>")
        if segs.get('group_changes'):
            crows = ''.join(
                f"<tr><td>工作段 {c['from_index']}→{c['to_index']}</td>"
                f"<td>{'+' if (c.get('pace_change_sec_per_km') or 0) >= 0 else ''}"
                f"{c.get('pace_change_sec_per_km')} s/km</td>"
                f"<td>{('+' + format(c['hr_change_bpm'], '.1f')) if c.get('hr_change_bpm') is not None else '—'} bpm</td></tr>"
                for c in segs['group_changes'])
            exec_html += ("<h3>📉 组间变化（事实）</h3><table><tr><th>组</th><th>配速变化</th>"
                          "<th>心率变化</th></tr>" + crows + "</table>")
    if segs.get('tempo_work_segment'):
        tw = segs['tempo_work_segment']
        exec_html += (f"<h3>🎽 {(tw.get('distance_m') or 0) / 1000:.1f} 公里节奏段</h3>"
                      "<table><tr><th>用时</th><th>平均配速</th><th>平均心率</th><th>平均功率</th></tr>"
                      f"<tr><td>{_fmt_dur(tw.get('timer_sec'))}</td>"
                      f"<td>{_metric_cell(tw.get('pace_sec_per_km'), _fmt_pace)}</td>"
                      f"<td>{_metric_cell(tw.get('avg_hr_weighted'))}</td>"
                      f"<td>{_metric_cell(tw.get('avg_power_weighted'))}</td></tr></table>")
    if race.get('status') == 'ok':
        srows = []
        for s in race.get('segments') or []:
            rp = s.get('record_precise') or {}
            # 展示仅使用 record 执行结论；lap 对照继续留在内部分析与测试中。
            dev_show = _fmt_deviation(s.get('record_deviation'))
            hr = rp.get('avg_hr_weighted')
            hr_text = f'{hr:.0f}' if hr is not None else '—'
            srows.append(
                f"<tr><td>{s['start_km']}–{s['end_km']} 公里</td><td>{s.get('note') or ''}</td>"
                f"<td>{_fmt_pace(s['planned_pace_min_sec'])}–{_fmt_pace(s['planned_pace_max_sec'])}</td>"
                f"<td>{_fmt_pace(rp.get('pace_sec_per_km')) if rp.get('pace_sec_per_km') else '—'}"
                f"{' ⚠️' if rp.get('status') == 'uncertain' else ''}</td>"
                f"<td>{hr_text}</td><td>{dev_show}</td></tr>")
        exec_html += (f"<h3>🏁 计划赛段执行（{race['plan'].get('name')}｜目标：{race['plan'].get('target')}）</h3>"
                      "<table><tr><th>赛段</th><th>说明</th><th>计划配速</th><th>实际配速（逐记录）</th>"
                      "<th>平均心率</th><th>执行判定</th></tr>" + ''.join(srows) + "</table>")
        if (race.get('weather') or {}).get('heat_triggered'):
            w = race['weather']
            exec_html += (f"<p class='note'>🌡️ 天气触发：均温 {w.get('temp_mid_c')}°C &gt; 阈值 "
                          f"{race['plan'].get('heat_threshold_c')}°C；调整后目标：{w.get('adjusted_target')}"
                          f"（每公里降速 {w.get('adjusted_pace_penalty_sec')[0]}–{w.get('adjusted_pace_penalty_sec')[1]} 秒；"
                          f"湿度{'参与' if w.get('humidity_participated') else '未参与'}判断）</p>")
        crows = []
        for cp in race.get('checkpoints') or []:
            execution = checkpoint_execution(cp)
            cls = {'ahead_of_anchor': 'ok', 'within_window': 'ok',
                   'beyond_upper': 'bad'}.get(execution.get('execution_result'), '')
            delta = execution.get('plan_delta_sec')
            delta_text = f'{delta:+.0f} 秒' if delta is not None else '—'
            crows.append(
                f"<tr><td>{execution['distance_km']} 公里</td>"
                f"<td>{_fmt_dur(execution.get('anchor_sec'))} / {_fmt_dur(execution.get('upper_sec'))}</td>"
                f"<td>{_fmt_dur(execution.get('actual_elapsed_sec'))}</td>"
                f"<td>{delta_text}</td>"
                f"<td class='{cls}'>{_fmt_deviation(execution.get('execution_result'))}</td></tr>")
        exec_html += ("<h3>🚩 计划检查点执行</h3><div class='table-scroll'>"
                      "<table><tr><th>距离</th><th>计划参照点／窗口</th><th>实际累计时间</th>"
                      "<th>与计划偏差</th><th>执行结果</th></tr>" + ''.join(crows)
                      + "</table></div>")
        sf = race.get('start_finish') or {}
        if sf:
            first = sf.get('first_km') or {}
            last = sf.get('last_km') or {}
            first_hr = first.get('avg_hr_weighted')
            last_hr = last.get('avg_hr_weighted')
            exec_html += ("<h3>🎬 起跑与冲刺段（首末 1 公里）</h3><table>"
                          f"<tr><th>首 1 公里</th><td>配速 {_fmt_pace(first.get('pace_sec_per_km'))}｜"
                          f"心率 {f'{first_hr:.0f}' if first_hr is not None else '—'} 次/分</td></tr>"
                          f"<tr><th>末 1 公里</th><td>配速 {_fmt_pace(last.get('pace_sec_per_km'))}｜"
                          f"心率 {f'{last_hr:.0f}' if last_hr is not None else '—'} 次/分</td></tr></table>")
    if not exec_html:
        exec_html = ("<p class='note'>本次重点跑无结构化分段证据；"
                     "精细执行复盘仅展示全场与 lap 事实（见精确指标部分）。</p>")

    # ---- 第 3 部分：精确指标与异常核验 ----
    if pa.get('applicable') is False:
        pa_html = f"<p class='note'>Pa:Hr 整场不适用：{pa.get('note') or pa.get('reason')}</p>"
    elif pa.get('status') == 'insufficient_data':
        pa_html = (f"<p class='note'>Pa:Hr 数据不足（{pa.get('reason') or pa.get('missing_reason')}），"
                   "不给伪精确值。</p>")
    else:
        pa_value = pa.get('pa_hr_pct')
        pa_text = f'{pa_value:.1f}%' if isinstance(pa_value, (int, float)) else '—'
        pa_html = f"""
        <p><strong>心率效率漂移：{pa_text}</strong>（{pa.get('verdict_emoji')} {pa.get('verdict')}）</p>
        <table><tr><th></th><th>前半</th><th>后半</th></tr>
        <tr><td>配速</td><td>{_fmt_pace(pa['first_half'].get('pace_sec_per_km'))}/公里</td>
        <td>{_fmt_pace(pa['second_half'].get('pace_sec_per_km'))}/公里</td></tr>
        <tr><td>平均心率</td><td>{pa['first_half'].get('avg_hr_weighted'):.0f} 次/分</td>
        <td>{pa['second_half'].get('avg_hr_weighted'):.0f} 次/分</td></tr></table>"""

    series = display.get('series') or []
    charts = ''
    if series:
        charts = ("<p class='note'>心率、配速与功率共享时间轴；悬浮或点按查看同一时刻的三项数值。</p>"
                  f"<div class='process-chart'>{_combined_process_svg(series)}</div>")

    # ---- 互链（只扫描已有文件） ----
    links = []
    deep_candidates = [f'run_analysis_{date_str.replace("-", "")}_{activity_id}.html',
                       f'run_analysis_{date_str.replace("-", "")}.html']
    for c in deep_candidates:
        if (analysis_dir / c).exists():
            links.append(f'<a href="{c}">📄 查看标准深度分析</a>')
            break
    main_report = analysis_dir.parent / 'PowerFun.html'
    if main_report.exists():
        links.append(f'<a href="../PowerFun.html">📊 返回综合分析报告</a>')
    links_html = ' ｜ '.join(links)

    # ---- LLM 五部分正文；固定对比表插在第三小节标题之后 ----
    from src.analysis_report import markdown_to_html
    llm_html = markdown_to_html(strip_brief(llm_report)) if llm_report else \
        '<p class="note">（本报告由确定性内核生成；模型响应后重渲染可补充专项结论）</p>'
    comparison_heading = '<h2>🔁 关键对比</h2>'
    if comparison_heading in llm_html:
        llm_html = llm_html.replace(
            comparison_heading, comparison_heading + render_comparison_table(comparison), 1)
    elif comparison:
        llm_html += comparison_heading + render_comparison_table(comparison)

    version = ''
    try:
        from src.utils import load_version
        version = load_version()
    except Exception:
        pass

    html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>重点专项分析 {date_str} · {activity_row.get('title', '')}</title>
<style>
body{{font-family:-apple-system,'PingFang SC','Microsoft YaHei',sans-serif;margin:0;
background:#f5f6f8;color:#222;line-height:1.6}}
.wrap{{max-width:820px;margin:0 auto;padding:16px}}
header{{background:linear-gradient(135deg,#1d2b53,#3d5a99);color:#fff;padding:22px 16px;border-radius:12px;margin-bottom:14px}}
header h1{{margin:0 0 6px;font-size:1.3rem}}
section{{background:#fff;border-radius:12px;padding:16px;margin-bottom:14px;box-shadow:0 1px 3px rgba(0,0,0,.06)}}
h2{{font-size:1.1rem;border-left:4px solid #3d5a99;padding-left:8px;margin:0 0 12px}}
h3{{font-size:.95rem;margin:14px 0 6px}} h4{{margin:6px 0 2px;font-size:.8rem;color:#666}}
table{{border-collapse:collapse;width:100%;font-size:.82rem;margin:6px 0}}
th,td{{border:1px solid #e3e6ea;padding:5px 7px;text-align:left;vertical-align:top}}
th{{background:#f0f3f7}} .ok{{color:#1a9c4b;font-weight:600}} .bad{{color:#d33;font-weight:600}}
.note{{font-size:.8rem;color:#666}} .missing{{color:#b36b00;font-size:.78rem}}
.metric{{cursor:help;border-bottom:1px dashed #9ab}}
.legend span{{display:inline-block;font-size:.75rem;padding:2px 8px;border-radius:10px;margin-right:6px}}
.k-rec{{background:#e3f2e6}} .k-agg{{background:#e6eefc}} .k-inf{{background:#fdeed8}}
.table-scroll{{width:100%;overflow-x:auto;-webkit-overflow-scrolling:touch}}
.table-scroll table{{min-width:560px}}
.process-chart{{width:100%;overflow:hidden}}
.process-svg{{display:block;width:100%;height:auto;background:#fafbfc;border:1px solid #edf0f3;border-radius:8px}}
.process-svg .grid{{stroke:#e7ebef;stroke-width:1}}
.process-svg .axis{{font-size:10px;fill:#77808a}}
.process-svg .hr-axis,.process-svg .legend-hr{{fill:#c94432}}
.process-svg .pace-axis,.process-svg .legend-pace{{fill:#258457}}
.process-svg .legend-power{{fill:#3d7be0}}
.process-svg .legend-hr,.process-svg .legend-pace,.process-svg .legend-power{{font-size:11px}}
.process-svg .hr-line{{fill:none;stroke:#e0533d;stroke-width:2}}
.process-svg .pace-line{{fill:none;stroke:#2ea36b;stroke-width:2}}
.process-svg .power-area{{fill:#3d7be0;fill-opacity:.15;stroke:none}}
.process-svg .tooltip-point{{fill:transparent;stroke:none;cursor:pointer}}
.process-svg .tooltip-point:hover,.process-svg .tooltip-point:focus{{fill:#fff;stroke:#34495e;stroke-width:1}}
a{{color:#2c5fd8}} header a{{color:#fff}} footer{{font-size:.72rem;color:#999;text-align:center;padding:12px}}
.brief{{background:#fff8e6;border:1px solid #f2dfae;border-radius:8px;padding:12px;font-size:1rem;font-weight:600;margin-bottom:14px}}
@media(max-width:600px){{.wrap{{padding:10px}} section{{padding:12px}} body{{font-size:.9rem}}
table{{font-size:.72rem;display:block;overflow-x:auto}} .table-scroll table{{display:table}}
.process-svg .axis{{font-size:12px}} .process-svg .legend-hr,.process-svg .legend-pace,
.process-svg .legend-power{{font-size:13px}}}}
</style></head><body><div class="wrap">
<header><h1>🎯 重点专项分析报告</h1>
<div>{date_str} · {activity_row.get('title', '')} · {activity_row.get('category_name', '')} · {activity_row.get('distance', 0):.1f} 公里</div>
<div style="margin-top:10px">{links_html}</div></header>

<section><h2>🧭 教练复盘</h2>
{f'<div class="brief">📌 {brief}</div>' if brief else ''}
{llm_html}
</section>

<section><h2>🏃 关键执行数据</h2>{exec_html}{charts}</section>

<section><h2>📈 心率效率与前后半程</h2>{pa_html}</section>

<footer>PowerFun v{version} · 重点专项分析报告 · 生成于 {datetime.now().strftime('%Y-%m-%d %H:%M')}</footer>
</div></body></html>"""

    out = focus_report_path(analysis_dir, date_str, activity_id)
    out.write_text(html, encoding='utf-8')
    logger.info(f"✅ 重点专项分析报告已生成: {out}")
    return out
