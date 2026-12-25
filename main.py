#!/usr/bin/env python3
"""PowerFun - 跑步数据分析主程序

整合 Garmin Connect (China) 数据获取 + 跑步数据分析 + 可视化报告生成。

数据流（核心原则：parquet 是唯一数据源）:

    正常模式:
      API → 清洗 → 过滤 → 心率分类 → 跑分类 → 保存 parquet
                                                        ↓ 读取
                                          跑步分析报告 ─┤
                                          深度分析报告 ─┤

    --load-parquet 模式:
      读取 parquet（已处理完毕的最终数据）
          ↓ 读取
          跑步分析报告 ─┤
          深度分析报告 ─┤

    --test-data 模式:
      本地 JSON → 清洗 → 过滤 → 心率分类 → 跑分类 → 保存 parquet
                                                        ↓ 读取
                                          跑步分析报告 ─┤
                                          深度分析报告 ─┤

使用方式:
    # 首次运行 (输入账号密码)
    python main.py

    # 指定账号密码
    python main.py --email YOUR_EMAIL --password YOUR_PASSWORD

    # 指定天数
    python main.py --email YOUR_EMAIL --password YOUR_PASSWORD --days 90

    # 指定最大心率
    python main.py --email YOUR_EMAIL --password YOUR_PASSWORD --max-hr 180

    # 使用已保存的 token (无需输入密码)
    python main.py --days 30

    # 从全量数据文件加载（跳过 API 拉取和清洗）
    python main.py --load-parquet

    # 仅拉取数据，不生成报告
    python main.py --dry-run

    # 输出 JSON 数据
    python main.py --json-out data.json

    # 使用本地测试数据
    python main.py --test-data /path/to/activities.json
"""

import argparse
import hashlib
import json
import logging
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
import pandas as pd

# 添加项目根目录到路径
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from src.config import DEFAULT_CONFIG, USER_CONFIG, HR_ZONE_PERCENTAGES, FIELD_MAPPING
from src.utils import (
    format_duration_hm,
    format_duration_hhmmss,
    format_pace_chinese,
    format_pace_mmss,
    ensure_report_assets,
)
from src.data_fetcher import GarminDataFetcher
from src.data_processor import DataProcessor
from src.classifier import HeartRateClassifier, RunClassifier
from src.chart_generator import BAND_MIN_SAMPLES, ChartGenerator
from src.report_generator import ReportGenerator

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("PowerFun")

# LLM prompt 缓存版本号：prompt 结构变更时 +1，旧版本缓存视为无效
# 5.0.2 F6：比赛参照池/技术语义/比赛计划/点评指令变更，13 → 14（旧缓存安全未命中）
# 6.1：标准深析改为读取完整归档自述，与重点报告共用原文，14 → 15。
LLM_PROMPT_VERSION = 15


def parse_args():
    """解析命令行参数"""
    parser = argparse.ArgumentParser(
        description="🏃 PowerFun - 跑步数据分析",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
使用示例:
    # 首次运行
    python main.py --email user@example.com --password mypass

    # 使用已保存的 token
    python main.py --days 90

    # 从全量数据文件加载（跳过 API 拉取和清洗）
    python main.py --load-parquet

    # 指定最大心率
    python main.py --max-hr 180 --resting-hr 60

    # 使用本地测试数据
    python main.py --test-data activities.json

    # 仅拉取数据，不生成报告
    python main.py --dry-run
        """,
    )
    parser.add_argument("--max-hr", type=int, default=DEFAULT_CONFIG.get('max_hr'), help=f"最大心率 (默认 {DEFAULT_CONFIG.get('max_hr')})")
    parser.add_argument("--resting-hr", type=int, default=DEFAULT_CONFIG.get('resting_hr'), help=f"静息心率 (默认 {DEFAULT_CONFIG.get('resting_hr')})")
    parser.add_argument("--output", type=str, default=None, help="报告输出目录")
    parser.add_argument("--dry-run", action="store_true", help="仅拉取数据，不生成报告")
    parser.add_argument("--json-out", type=str, default=None, help="输出 JSON 数据文件")
    parser.add_argument("--test-data", type=str, default=None, help="使用本地测试数据文件 (跳过 API 拉取)")
    parser.add_argument("--deep-analyze", type=str, default=None,
                        help="对指定跑步做深度分析（日期 YYYY-MM-DD、latest 或关键词）")
    parser.add_argument("--focus-analyze", type=str, default=None,
                        help="6.0：对指定跑步生成重点专项分析报告（基于 FIT record 确定性分析；"
                             "日期 YYYY-MM-DD、latest 或关键词）。与 --deep-analyze/--deep-analyze-all/"
                             "--fetch-new 互斥；不更新综合报告、不动标准深析缓存")
    parser.add_argument("--compare-to", type=str, default=None,
                        help="6.2：重点报告指定参照活动（活动 ID、日期 YYYY-MM-DD 或标题关键词）；"
                             "需配合 --focus-analyze，找不到或多候选时停止，不自动替换")
    parser.add_argument("--force", action="store_true",
                        help="强制重新调用 LLM 并覆盖缓存（--deep-analyze / --focus-analyze 有效）")
    parser.add_argument("--deep-analyze-all", action="store_true",
                        help="对所有跑步批量生成深析报告")
    parser.add_argument("--deep-only", action="store_true",
                        help="仅生成深析报告，不生成或更新综合报告（需配合 --deep-analyze）")
    parser.add_argument("--load-parquet", action="store_true",
                        help="从全量数据文件加载（跳过 API 拉取和清洗，直接从 parquet 读取报告数据）")
    parser.add_argument("--prepare-llm", action="store_true",
                        help="第一阶段：计算分析数据并准备 KimiWork 模型请求（写 .runtime/llm/<id>/request.md）")
    parser.add_argument("--llm-response", type=str, default=None,
                        help="第二阶段：使用 KimiWork 已生成的 response.md 渲染深析报告")
    parser.add_argument("--garmin-check", action="store_true",
                        help="仅验证 Garmin Personal API 认证、资料和单次活动读取，不改正式数据")
    parser.add_argument("--fetch-new", action="store_true",
                        help="增量拉取 Garmin 新增数据（默认写正式 data/，配合 --stage 写隔离目录）")
    parser.add_argument("--stage", type=str, default=None,
                        help="隔离输出目录（仅 --fetch-new 有效）：原始响应、处理结果和分圈全部写入该目录，不覆盖正式 data/")
    parser.add_argument("--user-note", type=str, default=None,
                        help="跑者自述；首次提交后按活动归档。未传时自动读取归档，供深析/重点报告复用")

    args = parser.parse_args()
    if args.compare_to and not args.focus_analyze:
        parser.error("--compare-to 需配合 --focus-analyze 使用")
    if args.deep_only and not (args.deep_analyze or args.deep_analyze_all):
        parser.error("--deep-only 需配合 --deep-analyze 或 --deep-analyze-all 使用")
    if args.focus_analyze:
        if args.deep_analyze or args.deep_analyze_all:
            parser.error("--focus-analyze 与 --deep-analyze/--deep-analyze-all 互斥，请分开运行")
        if args.fetch_new:
            parser.error("--focus-analyze 与 --fetch-new 互斥，请先完成增量拉取")
        if args.dry_run:
            parser.error("--focus-analyze 与 --dry-run 互斥")
    if args.llm_response and not (args.deep_analyze or args.focus_analyze):
        parser.error("--llm-response 需配合 --deep-analyze 或 --focus-analyze 使用")
    if args.prepare_llm and not (args.deep_analyze or args.focus_analyze):
        parser.error("--prepare-llm 需配合 --deep-analyze 或 --focus-analyze 使用")
    return args


def _load_df_from_parquet(parquet_path: Path) -> pd.DataFrame:
    """从 parquet 文件加载数据（报告的唯一数据源）"""
    df = pd.read_parquet(parquet_path)
    if "date" in df.columns:
        df["date"] = pd.to_datetime(df["date"])
    logger.info(f"✅ 从 parquet 加载: {parquet_path} ({len(df)} 行 × {len(df.columns)} 列)")
    logger.info(f"   数据时间范围: {df['date'].min()} 至 {df['date'].max()}")
    return df


def _save_df_to_parquet(df: pd.DataFrame, parquet_path: Path) -> None:
    """保存全量数据到 parquet（唯一数据源）"""
    df.to_parquet(parquet_path, index=False)
    logger.info(f"✅ 全量数据已保存到 parquet: {parquet_path} ({len(df)} 行 × {len(df.columns)} 列)")


def _export_csv(df: pd.DataFrame, csv_path: Path) -> None:
    """导出精简 CSV（12 列，供外部查看）"""
    output_cols = [
        "date_str", "distance", "avg_hr", "max_hr", "avg_pace",
        "best_pace", "duration_min", "calories", "cadence",
        "vertical_ratio", "avg_power", "elevation_gain",
    ]
    available = [c for c in output_cols if c in df.columns]
    df[available].to_csv(csv_path, index=False, encoding="utf-8-sig")
    logger.info(f"✅ CSV 已导出: {csv_path} ({len(df)} 行)")


def _load_similar_lap_history(df: pd.DataFrame, category, target_ts, activity_id, N: int,
                               fetcher, temp_bucket=None) -> tuple:
    """加载历史分圈基线：近90天同温区 → 近90天跨温区 → 最近N次同类型（兜底）

    历史池至少需要覆盖区间带所需的每公里样本数，避免池已选定但图表必然无阴影。

    Returns:
        (recent_laps, baseline_note)：recent_laps 为历史分圈数据列表，
        baseline_note 为基线构成标注（如「同温区 12 次」「跨温区 26 次」「跨全年 12 次」）
    """
    from src.deep_analyzer import DeepRunAnalyzer, NO_TEMP_FILTER_CATEGORIES, RACE_CATEGORIES

    if category and 'category' in df.columns:
        df_same = df[df['category'] == category]
    else:
        df_same = df
    # 排除本次
    df_same = df_same[df_same['activity_id'] != activity_id]
    # 排除目标日期之后的所有数据，同时允许同日期更早的记录作为历史基线
    df_same = df_same[df_same['date'] <= target_ts]

    # 5.0.2 F2：半马/全马分圈历史池 = 同距离全部历史比赛（精确 category，与 F1 同距离原则一致；
    # 不执行 90 天窗口/温区/样本数兜底过滤，避免全马或其他赛事混入）
    if category in RACE_CATEGORIES:
        df_sel = df_same.sort_values('date', ascending=False).head(N)
        recent_laps = []
        for _, row in df_sel.iterrows():
            hist_id = row.get('activity_id')
            if hist_id:
                hist_laps = fetcher._load_lap_cache(hist_id)
                if hist_laps:
                    recent_laps.append(hist_laps)
        race_name = '半程马拉松' if category == 'half_marathon' else '全程马拉松'
        return recent_laps, f'全部历史{race_name} {len(df_sel)} 场'

    # 基线选择：近90天同温区(≥10次) → 近90天跨温区(≥10次) → 最近N次同类型(兜底)
    # 与 BAND_MIN_SAMPLES 共用门槛，避免 5 次同温区提前命中却达不到阴影要求。
    # LSD 豁免温度过滤（PRD F1）：跳过同温区优先档直接不限温区档，标注「全部 LSD N 次」
    no_temp = category in NO_TEMP_FILTER_CATEGORIES
    cutoff_90 = target_ts - pd.Timedelta(days=90)
    df_90 = df_same[df_same['date'] >= cutoff_90]

    def _with_temp_bucket(d: pd.DataFrame) -> pd.DataFrame:
        """计算温区桶并剔除无温区记录（与 deep_analyzer._get_temp_bucket 同口径）"""
        d = d.copy()
        d['_temp_bucket'] = d.apply(lambda r: DeepRunAnalyzer._get_temp_bucket(r), axis=1)
        return d[d['_temp_bucket'].notna()]

    df_sel = None
    baseline_note = ''
    if 'min_temperature' in df_same.columns and 'max_temperature' in df_same.columns:
        if temp_bucket is not None and not no_temp:
            d = _with_temp_bucket(df_90)
            d = d[d['_temp_bucket'] == temp_bucket]
            if len(d) >= BAND_MIN_SAMPLES:
                df_sel = d
                baseline_note = f'同温区 {len(d)} 次'
        if df_sel is None:
            d = _with_temp_bucket(df_90)
            if len(d) >= BAND_MIN_SAMPLES:
                df_sel = d
                baseline_note = f'跨温区 {len(d)} 次'
    if df_sel is None:
        # 兜底：最近 N 次同类型（跨全年）
        df_sel = df_same.sort_values('date', ascending=False).head(N)
        baseline_note = f'跨全年 {len(df_sel)} 次'
    if no_temp and len(df_sel) > 0:
        # LSD 统一标注全部同池（PRD F1：baseline_note 不再出现同温区/跨温区/跨全年字样）
        baseline_note = f'全部 LSD {len(df_sel)} 次'

    # 按日期排序，取最近 N 次
    df_sel = df_sel.sort_values('date', ascending=False).head(N)

    recent_laps = []
    for _, row in df_sel.iterrows():
        hist_id = row.get('activity_id')
        if hist_id:
            hist_laps = fetcher._load_lap_cache(hist_id)
            if hist_laps:
                recent_laps.append(hist_laps)
    return recent_laps, baseline_note


def _build_pa_hr_history_chart(df: pd.DataFrame, activity_id, target_ts,
                               max_hr: int, resting_hr: int, fetcher) -> str:
    """构建 Pa:Hr 有氧解耦历史趋势图（>=3km 且非目标跑步）"""
    from src.deep_analyzer import DeepRunAnalyzer
    from src.chart_generator import ChartGenerator

    pa_hr_history_data = df[
        (df['distance'] >= 3.0) &
        (df['activity_id'] != activity_id) &
        (df['date'] <= target_ts)
    ].copy()

    if len(pa_hr_history_data) < 3:
        return None

    pa_hr_history_list = []
    from src.deep_analyzer import select_pa_hr_scope
    for _, row in pa_hr_history_data.iterrows():
        hist_activity_id = row.get('activity_id')
        if hist_activity_id:
            hist_laps = fetcher._load_lap_cache(hist_activity_id)
            if hist_laps:
                # 与当前活动共用同一选段逻辑（F2）：间歇跑等不适用活动不进历史趋势点
                sel = select_pa_hr_scope(row.get('category', ''), hist_laps,
                                         row.get('pa_hr_lap_start'), row.get('pa_hr_lap_end'))
                if sel['scope'] == 'not_applicable':
                    continue
                hist_analyzer = DeepRunAnalyzer(df, max_hr=max_hr, resting_hr=resting_hr)
                hist_pa_hr = hist_analyzer._calc_pa_hr(sel['laps'])
                if hist_pa_hr:
                    pa_hr_history_list.append({
                        'date': row['date'].strftime('%Y-%m-%d'),
                        'category': row.get('category', 'unknown'),
                        'category_color': row.get('category_color', '#999999'),
                        'category_icon': row.get('category_icon', '🏃'),
                        'distance': row.get('distance', 0),
                        'mid_temp': (row.get('min_temperature', 0) + row.get('max_temperature', 0)) / 2
                        if pd.notna(row.get('min_temperature')) and pd.notna(row.get('max_temperature'))
                        else 0,
                        'pa_hr_pct': hist_pa_hr.get('pa_hr_pct', 0),
                        'pa_hr_abs': hist_pa_hr.get('pa_hr_abs', 0)
                    })

    if not pa_hr_history_list:
        return None

    chart_gen = ChartGenerator()
    return chart_gen.create_pa_hr_trend_chart(pa_hr_history_list)


def _llm_cache_path(activity_id):
    """深析 LLM 输出缓存路径（项目级 cache/llm/）；无有效 activity_id 时返回 None（不缓存）"""
    if activity_id and str(activity_id) not in ('', 'unknown', 'None'):
        return Path(DEFAULT_CONFIG['cache_dir']) / "llm" / f"llm_{activity_id}.md"
    return None


def _user_note_hash(user_note: str) -> str:
    """user_note 的 sha256（未传备注时为空串）"""
    import hashlib
    return hashlib.sha256(user_note.encode('utf-8')).hexdigest() if user_note else ''


# 教练点评六个必需小节（完整且顺序固定）
REQUIRED_LLM_SECTIONS = [
    '## 🔥 本次跑步小结',
    '## 🏃 强度与负荷分析',
    '## ⚙️ 技术效率分析',
    '## 📈 能力变化趋势',
    '## 🔄 分圈表现分析',
    '## 🛠️ 问题与修正',
]


def _validate_llm_response(content: str) -> list:
    """校验 KimiWork 生成的 response：六小节完整且顺序正确、含 BRIEF 块。

    Returns:
        问题列表；空列表表示通过
    """
    problems = []
    pos = 0
    for sec in REQUIRED_LLM_SECTIONS:
        idx = content.find(sec, pos)
        if idx == -1:
            problems.append(f"缺少或顺序错误的小节: {sec}")
            break
        pos = idx + len(sec)
    if '<<<BRIEF>>>' not in content or '<<<END>>>' not in content:
        problems.append("缺少 <<<BRIEF>>>...<<<END>>> 简报块")
    return problems


def _write_llm_request(activity_id, prompt: str, user_note: str, analysis_hash: str = None) -> Path:
    """第一阶段：将模型请求写入 .runtime/llm/<activity_id>/，并记录请求上下文"""
    req_dir = Path(DEFAULT_CONFIG['llm_runtime_dir']) / str(activity_id)
    req_dir.mkdir(parents=True, exist_ok=True)
    request_path = req_dir / "request.md"
    request_path.write_text(prompt, encoding='utf-8')
    (req_dir / "context.json").write_text(
        json.dumps({
            'activity_id': str(activity_id),
            'user_note_hash': _user_note_hash(user_note),
            'prompt_version': LLM_PROMPT_VERSION,
            'analysis_hash': analysis_hash or '',
        }, ensure_ascii=False, indent=2),
        encoding='utf-8',
    )
    return request_path


def _json_safe(obj):
    """把 analysis_data 转成确定性 JSON 可序列化结构（兼容 numpy/pandas 标量与日期，NaN→None）"""
    import numpy as np

    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    if isinstance(obj, pd.Timestamp):
        return obj.isoformat()
    if isinstance(obj, (datetime, timedelta)):
        return obj.isoformat() if isinstance(obj, datetime) else str(obj)
    if isinstance(obj, np.ndarray):
        return _json_safe(obj.tolist())
    if isinstance(obj, np.generic):
        return _json_safe(obj.item())
    if isinstance(obj, float) and obj != obj:  # NaN
        return None
    if obj is pd.NaT:
        return None
    try:
        if obj is not None and pd.isna(obj):
            return None
    except (TypeError, ValueError):
        pass
    return obj


def _analysis_hash(analysis_data: dict) -> str:
    """结构化 analysis_data 的稳定 SHA-256（5.0 第一批 F4）

    - 确定性序列化（键排序一致）；在 brief_summary 等后加字段写入前计算；
    - 不包含瞬时 HTML、输出路径、当前时间或 response 内容；
    - 人工课型、Pa:Hr 段落或参照结果变化会自然改变哈希，使旧缓存失效。
    """
    blob = json.dumps(_json_safe(analysis_data), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode('utf-8')).hexdigest()


def _read_llm_cache(cache_path, user_note: str, analysis_hash: str):
    """读取 LLM 缓存。命中返回 (content, model)，未命中返回 None

    命中条件：缓存存在、prompt_version 与当前版本一致、analysis_hash 匹配，
    且（本次未传 --user-note 或 hash 与缓存一致）。
    旧格式缓存（无 analysis_hash 行）按未命中处理，不报错、不删除旧文件。
    """
    if cache_path is None or not cache_path.exists():
        return None
    try:
        lines = cache_path.read_text(encoding='utf-8').split('\n')
        # frontmatter：user_note_hash / model / prompt_version / analysis_hash + 空行 + 正文
        if len(lines) < 6:
            return None
        if not lines[0].startswith('user_note_hash: ') or not lines[1].startswith('model: '):
            return None
        if not lines[2].startswith('prompt_version: '):
            return None
        if not lines[3].startswith('analysis_hash: '):
            return None  # 旧三行格式：安全未命中
        if lines[2].split(': ', 1)[1].strip() != str(LLM_PROMPT_VERSION):
            return None
        if lines[3].split(': ', 1)[1].strip() != analysis_hash:
            return None
        if user_note and lines[0].split(': ', 1)[1] != _user_note_hash(user_note):
            return None
        model = lines[1].split(': ', 1)[1]
        content = '\n'.join(lines[5:])
        return content, model
    except Exception as e:
        logger.warning(f"LLM 缓存读取失败，忽略缓存: {e}")
        return None


def _write_llm_cache(cache_path, user_note: str, model: str, content: str,
                     analysis_hash: str = None) -> None:
    """写入 LLM 缓存（frontmatter 四行 + 正文）"""
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            f"user_note_hash: {_user_note_hash(user_note)}\n"
            f"model: {model}\n"
            f"prompt_version: {LLM_PROMPT_VERSION}\n"
            f"analysis_hash: {analysis_hash or ''}\n"
            f"\n"
            f"{content}",
            encoding='utf-8',
        )
    except Exception as e:
        logger.warning(f"LLM 缓存写入失败: {e}")


def _resolve_llm_report(df: pd.DataFrame, analysis_data: dict, activity_id,
                        user_note: str = None, force: bool = False,
                        response_path: str = None, on_miss: str = 'exit') -> tuple:
    """KimiWork 两阶段模型编排，返回 (llm_report, actual_model)。

    流程：
    - 缓存命中（且非 --force、未指定 --llm-response）：打印 LLM_CACHE_HIT，直接渲染。
    - 指定 --llm-response（第二阶段）：校验同目录 context.json（缺失即拒绝）、
      activity_id/请求上下文、六小节顺序与 BRIEF 块，
      通过后写缓存（model=KimiWork）并渲染；校验失败退出，不写缓存、不生成报告。
    - 缓存未命中（第一阶段）：构建原 Prompt 写入 .runtime/llm/<id>/request.md，
      打印 LLM_REQUEST_REQUIRED=<path> 后退出（on_miss='exit'）或返回 None（on_miss='skip'）。

    任何情况下都不调用外部模型、不用空点评生成正式报告。
    """
    from src.deep_analyzer import LLMReportGenerator

    cache_path = _llm_cache_path(activity_id)

    # 分析事实哈希（F4）：在 brief_summary 等后加字段写入前计算；
    # 缓存命中与 response 校验都以此为准，人工课型/工作段/参照变化自然失效。
    analysis_hash = _analysis_hash(analysis_data)

    if response_path is not None:
        # ---------------- 第二阶段：渲染 KimiWork 已生成的回复 ----------------
        resp_file = Path(response_path).expanduser()
        if not resp_file.exists():
            logger.error(f"response 文件不存在: {resp_file}")
            sys.exit(1)
        content = resp_file.read_text(encoding='utf-8')
        # 请求上下文一致性校验（防止响应错配）：context.json 必须随 response 一起提供，
        # 缺失时拒绝，避免跳过 activity_id/体感/Prompt 版本/analysis_hash 全部校验。
        context_file = resp_file.parent / "context.json"
        if not context_file.exists():
            logger.error(
                f"缺少请求上下文文件: {context_file}。"
                "response.md 必须与同目录 context.json 一起提供；未写缓存、未生成正式报告。"
            )
            sys.exit(1)
        try:
            ctx = json.loads(context_file.read_text(encoding='utf-8'))
        except json.JSONDecodeError as e:
            logger.error(f"请求上下文解析失败: {e}")
            sys.exit(1)
        cur_ctx = {
            'activity_id': activity_id,
            'user_note_hash': _user_note_hash(user_note),
            'prompt_version': LLM_PROMPT_VERSION,
            'analysis_hash': analysis_hash,
        }
        for key, cur_val in cur_ctx.items():
            if str(ctx.get(key)) != str(cur_val):
                logger.error(
                    f"response 上下文不一致: {key} 期望 {cur_val!r}，实际 {ctx.get(key)!r}。"
                    "请确认 response.md 对应当前活动、体感、Prompt 版本和分析数据。"
                )
                sys.exit(1)
        problems = _validate_llm_response(content)
        if problems:
            for p in problems:
                logger.error(f"response 校验失败: {p}")
            logger.error("请修正 response.md 后重试；未写缓存、未生成正式报告。")
            sys.exit(1)
        _write_llm_cache(cache_path, user_note, 'KimiWork', content, analysis_hash=analysis_hash)
        llm_report, brief = LLMReportGenerator._parse_brief(content)
        analysis_data['brief_summary'] = brief
        logger.info("✅ response 校验通过，已写入 LLM 缓存（model=KimiWork）")
        return llm_report, 'KimiWork'

    if not force and cache_path is not None:
        cached = _read_llm_cache(cache_path, user_note, analysis_hash)
        if cached is not None:
            content, model = cached
            print("LLM_CACHE_HIT")
            llm_report, brief = LLMReportGenerator._parse_brief(content)
            analysis_data['brief_summary'] = brief
            return llm_report, model

    # ---------------- 第一阶段：准备模型请求 ----------------
    llm_gen = LLMReportGenerator(df_all=df)
    prompt = llm_gen._build_prompt(analysis_data, user_note=user_note)
    request_path = _write_llm_request(activity_id, prompt, user_note, analysis_hash=analysis_hash)
    print(f"LLM_REQUEST_REQUIRED={request_path}")
    if on_miss == 'skip':
        logger.warning("批量模式：已跳过本次深析报告渲染，等待 response 后单独渲染")
        return None, None
    logger.info("等待 KimiWork 会话生成 response.md 后，使用 --llm-response 重新运行第二阶段")
    sys.exit(0)


def _generate_deep_report(df: pd.DataFrame, target_run: pd.Series,
                          analysis_dir: Path, output_dir: Path,
                          max_hr: int, resting_hr: int,
                          fetcher=None, user_note: str = None,
                          force: bool = False, response_path: str = None,
                          on_miss: str = 'exit') -> str:
    """对单次跑步生成深度分析报告"""

    from src.deep_analyzer import (
        DeepRunAnalyzer,
        LLMReportGenerator,
        RACE_CATEGORIES,
        RACE_LAP_MEDIAN_MIN_SAMPLES,
    )
    from src.analysis_report import AnalysisReportGenerator
    from src.chart_generator import ChartGenerator

    # 加载分圈数据；新自述先归档，未传自述时复用该活动的归档原文。
    activity_id = target_run.get('activity_id')
    from src.runner_notes import resolve_runner_note
    user_note = resolve_runner_note(target_run, user_note, report_dir=output_dir)
    target_ts = pd.Timestamp(target_run.get('date'))  # 目标日期，用于排除未来数据污染
    lap_data = {}
    recent_laps = []
    lap_pace_chart_html = ''
    lap_hr_chart_html = ''
    lap_count = 0
    current_laps = []
    race_plan = None

    if activity_id:
        fetcher_obj = fetcher or GarminDataFetcher(state_file=DEFAULT_CONFIG["state_file"])
        # 加载本次分圈数据
        current_laps = fetcher_obj._load_lap_cache(activity_id)

        if current_laps:
            lap_count = len(current_laps)
            # 加载前 N 次同类型的分圈数据（P20-P80 百分位统计需要足够样本）
            # 图表层会按分类总样本和每公里样本阈值过滤，N 取足够大以保证 per-km 样本量
            category = target_run.get('category', '')
            N = DEFAULT_CONFIG.get('deep_lap_history_n', 100)
            temp_bucket = DeepRunAnalyzer._get_temp_bucket(target_run)
            recent_laps, lap_baseline_note = _load_similar_lap_history(
                df, category, target_ts, activity_id, N, fetcher_obj,
                temp_bucket=temp_bucket,
            )

            # 5.0.2 F5：结构化比赛计划（仅半马/全马；无配置返回 None；配置非法清晰报错停止）
            from src.race_plans import RacePlanError, load_race_plan
            race_plan = None
            if category in RACE_CATEGORIES:
                try:
                    race_plan = load_race_plan(str(target_run.get('date'))[:10])
                except RacePlanError as e:
                    logger.error(f"比赛计划配置非法，停止生成报告: {e}")
                    sys.exit(1)

            # 5.0.2 F2：比赛分圈中位线门槛 n≥3，标签注明实际场次数
            is_race = category in RACE_CATEGORIES
            lap_median_min = (RACE_LAP_MEDIAN_MIN_SAMPLES if is_race else None)
            race_lap_label = None
            if is_race:
                race_name = '半程马拉松' if category == 'half_marathon' else '全程马拉松'
                n_hist = len(recent_laps)
                race_lap_label = f'{n_hist} 场历史{race_name}参考中位' if n_hist > 0 else None

            # 使用 DeepRunAnalyzer 的 _analyze_laps 方法
            analyzer_for_laps = DeepRunAnalyzer(df, target_date=target_run.get('date'),
                                                 max_hr=max_hr, resting_hr=resting_hr)
            lap_data = analyzer_for_laps._analyze_laps(
                current_laps, recent_laps,
                median_min_samples=lap_median_min,
                race_history_label=race_lap_label)
            lap_data['baseline_note'] = lap_baseline_note

            # 生成分圈配速图和心率图（需求 4：拆分为两张图）
            # 5.0.1 F1：两张图只消费 _analyze_laps 的统一每公里历史统计
            # 5.0.2 F2：比赛图注使用「N 场历史半马/全马参考中位」标签
            try:
                cat_name = target_run.get('category_name', '跑步')
                chart_gen = ChartGenerator()
                unified_stats = (lap_data or {}).get('history_stats')
                lap_pace_chart_html = chart_gen.generate_lap_pace_chart_v2(
                    current_laps, unified_stats, cat_name, median_label=race_lap_label)
                lap_hr_chart_html = chart_gen.generate_lap_hr_chart(
                    current_laps, unified_stats, cat_name, median_label=race_lap_label)
            except Exception as e:
                logger.warning(f"分圈图表生成失败: {e}")
                lap_pace_chart_html = ''
                lap_hr_chart_html = ''

    analyzer = DeepRunAnalyzer(df, target_date=target_run.get('date'),
                               max_hr=max_hr, resting_hr=resting_hr, lap_data=lap_data,
                               raw_laps=current_laps, race_plan=race_plan)
    analysis_data = analyzer.analyze(target_run)

    # 计算Pa:Hr历史趋势（如果当前跑步>=3km且有lap数据）
    pa_hr_current = analysis_data.get('pa_hr')
    pa_hr_history_chart = _build_pa_hr_history_chart(
        df, activity_id, target_ts, max_hr, resting_hr,
        fetcher_obj if activity_id and fetcher else fetcher
    )

    llm_report, actual_model = _resolve_llm_report(
        df, analysis_data, activity_id,
        user_note=user_note, force=force,
        response_path=response_path, on_miss=on_miss)
    if llm_report is None:
        return None  # 批量模式等待 response，不渲染正式报告

    report_gen = AnalysisReportGenerator(str(analysis_dir))
    html_path = report_gen.generate(analysis_data, llm_report,
                                    lap_pace_chart_html=lap_pace_chart_html,
                                    lap_hr_chart_html=lap_hr_chart_html,
                                    lap_count=lap_count,
                                    pa_hr=pa_hr_current,
                                    pa_hr_history=pa_hr_history_chart,
                                    model_name=actual_model)

    logger.info(f"✅ 深度分析报告已生成: {html_path}")
    return html_path


def _get_summary_stats(df: pd.DataFrame) -> dict:
    """获取汇总统计 (兼容原始 ReportGenerator 格式)"""
    stats = {}
    stats['total_runs'] = len(df)
    stats['total_distance'] = float(df['distance'].sum()) if 'distance' in df.columns else 0
    stats['total_duration'] = float(df['duration_min'].sum()) if 'duration_min' in df.columns else 0
    stats['avg_hr'] = float(df['avg_hr'].mean()) if 'avg_hr' in df.columns and df['avg_hr'].notna().any() else 0
    stats['avg_pace'] = float(df['avg_pace_sec'].mean()) if 'avg_pace_sec' in df.columns and df['avg_pace_sec'].notna().any() else 0
    if 'date' in df.columns:
        stats['date_range'] = {
            'start': df['date'].min().strftime('%Y-%m-%d'),
            'end': df['date'].max().strftime('%Y-%m-%d'),
        }
    else:
        stats['date_range'] = {'start': '--', 'end': '--'}
    return stats



def _print_summary(stats: dict):
    """打印分析摘要"""
    print("\n" + "=" * 50)
    print("📊 跑步数据分析摘要")
    print("=" * 50)
    print(f"📅 数据时间范围：{stats.get('date_range', {}).get('start', '--')} 至 {stats.get('date_range', {}).get('end', '--')}")
    print(f"🏃 总跑步次数：{stats.get('total_runs', 0)} 次")
    print(f"📏 总跑步距离：{stats.get('total_distance', 0):.1f} km")

    total_min = stats.get('total_duration', 0)
    print(f"⏱️ 总时长：{format_duration_hm(total_min)}")

    pace = stats.get('avg_pace', 0)
    if pace:
        print(f"⚡ 平均配速：{int(pace // 60)}:{int(pace % 60):02d} /km")

    print(f"💓 平均心率：{stats.get('avg_hr', 0):.0f} bpm")
    print("=" * 50)


def _select_activity(df: pd.DataFrame, query: str) -> pd.Series:
    """按 ID / latest / 日期 / 标题关键词选择唯一活动；0 条或多条时停止。"""
    matched = pd.DataFrame()
    query = str(query).strip()

    if query.lower() == 'latest':
        # 字面量 latest：取 parquet 中时间戳最新的一次跑步
        # （按精确时间戳匹配；同日多场时取最晚一场，如接力赛一天多棒）
        matched = df[df['date'] == df['date'].max()]
    elif query.isdigit():
        matched = df[df['activity_id'].astype(str) == query]
    else:
        # 尝试日期格式匹配
        try:
            target_date = pd.Timestamp(query)
            matched = df[df['date'].dt.date == target_date.date()]
        except (ValueError, TypeError, OverflowError):
            pass

        # 标题先匹配独立名称段（“横店马拉松”不会被“浙江横店马拉松”稀释），
        # 无精确名称段时再用关键词；最终仍多候选则按既有规则停止。
        if matched.empty:
            titles = df['title'].fillna('').astype(str)
            exact_part = titles.apply(lambda title: any(
                part.strip().casefold() == query.casefold()
                for part in title.replace('－', '-').split('-')))
            matched = df[exact_part]
            if matched.empty:
                matched = df[titles.str.contains(query, case=False, na=False, regex=False)]

    if len(matched) == 0:
        logger.error(f"未找到匹配的跑步记录: {query}")
        sys.exit(1)
    elif len(matched) > 1:
        logger.error(f"匹配到 {len(matched)} 条记录，请更精确地指定：")
        for _, r in matched.iterrows():
            date_str = r['date'].strftime('%Y-%m-%d') if pd.notna(r.get('date')) else 'unknown'
            logger.error(f"  - {date_str} {r.get('title', '')}")
        sys.exit(1)

    return matched.iloc[0]


def _run_reports(df: pd.DataFrame, output_dir: Path, stats: dict,
                 dry_run: bool, deep_analyze: str, deep_analyze_all: bool,
                 max_hr: int, resting_hr: int, user_note: str = None,
                 fetcher=None, force: bool = False,
                 response_path: str = None, deep_only: bool = False,
                 focus_analyze: str = None, compare_to: str = None) -> None:
    """从 parquet 数据生成报告（跑步分析报告 + 深度分析报告）

    这是报告的统一入口。正常模式和 --load-parquet 模式都走这条路。
    max_hr 和 resting_hr 由 argparse 默认从 DEFAULT_CONFIG 读取。
    """
    from src.config import LLM_CONFIG
    model_name = LLM_CONFIG.get('display_name', 'AI模型')
    
    if dry_run:
        logger.info("Dry-run 模式，跳过报告生成")
        return

    # ----------------------------------------------------------
    # 人工课型覆盖（5.0 第一批 F1）：在任何深析/综合报告使用 df 之前以复制方式应用。
    # 保留 category_auto / category_source，不回写 parquet；
    # stats 仅含总量统计（不含课型维度），覆盖后无需重算。
    # 配置非法时在报告前给出清晰错误并停止。
    # ----------------------------------------------------------
    from src.activity_overrides import ActivityOverrideError, apply_activity_overrides
    try:
        df = apply_activity_overrides(df)
    except ActivityOverrideError as e:
        logger.error(f"人工课型配置错误: {e}")
        sys.exit(1)

    # 确保报告本地静态资源（Plotly/jQuery/DataTables）就位
    ensure_report_assets(output_dir)

    # ----------------------------------------------------------
    # --focus-analyze 模式（6.0）：重点专项分析报告，只读 FIT/record 缓存，
    # 不更新综合报告、不动标准深析缓存；互斥校验在 parse_args 完成
    # ----------------------------------------------------------
    if focus_analyze:
        from src.focus_analysis import FocusError, parse_brief, render_focus_html
        from src.focus_analysis import build_record_analysis, resolve_focus_llm
        from src.focus_comparison import (
            build_comparison, select_automatic_reference, unavailable_comparison,
        )

        target_run = _select_activity(df, focus_analyze)
        from src.runner_notes import resolve_runner_note
        user_note = resolve_runner_note(target_run, user_note, report_dir=output_dir)
        logger.info(f"🎯 重点专项分析: {target_run.get('title', '')} ({target_run.get('date', '')})")

        # 人工课型/分段配置与比赛计划按双方各自活动独立加载。
        from src.activity_overrides import load_activity_overrides
        from src.race_plans import load_race_plan
        overrides = load_activity_overrides()

        def build_activity_analysis(row, force_analysis=False):
            activity_override = overrides.get(str(row.get('activity_id'))) or None
            try:
                activity_plan = load_race_plan(str(row.get('date'))[:10])
            except Exception as e:
                logger.warning(f"race plan 加载失败，按无比赛计划处理: {e}")
                activity_plan = None
            return build_record_analysis(
                row, override=activity_override, race_plan=activity_plan,
                force=force_analysis, fetcher=fetcher)

        analysis_dir = output_dir / "PowerFun_Reports"
        analysis_dir.mkdir(parents=True, exist_ok=True)

        try:
            record_analysis = build_activity_analysis(target_run, force_analysis=force)
        except FocusError as e:
            logger.error(f"重点专项分析失败: {e}")
            sys.exit(1)

        # 指定参照优先；自动参照只从目标开始前的同生效课型活动中选择。
        if compare_to:
            reference_run = _select_activity(df, compare_to)  # 找不到／歧义直接停止
            try:
                reference_analysis = build_activity_analysis(reference_run)
                comparison = build_comparison(
                    target_run, record_analysis, reference_run, reference_analysis,
                    explicit=True)
                logger.info(f"🔁 指定参照: {reference_run.get('title', '')} "
                            f"({reference_run.get('activity_id')})")
            except FocusError as e:
                logger.warning(f"参照活动不可用，主报告继续: {e}")
                comparison = unavailable_comparison(
                    f'参照活动 FIT 获取或分析失败：{e}', reference_run, explicit=True)
        else:
            reference_run, reference_analysis, reason = select_automatic_reference(
                df, target_run, record_analysis, build_activity_analysis)
            if reference_run is None:
                comparison = unavailable_comparison('暂无可比活动')
                logger.info(f"🔁 暂无可比活动: {reason.get('rule')}")
            else:
                comparison = build_comparison(
                    target_run, record_analysis, reference_run, reference_analysis,
                    selection_reason=reason)
                logger.info(f"🔁 自动参照: {reference_run.get('title', '')} "
                            f"({reference_run.get('activity_id')})")

        try:
            resolved = resolve_focus_llm(record_analysis, target_run, user_note,
                                         force=force, response_path=response_path,
                                         comparison=comparison)
        except FocusError as e:
            logger.error(f"重点专项分析失败: {e}")
            sys.exit(1)
        if resolved is None:
            # 第一阶段：request.md 已写出，等待 KimiWork 生成 response
            return

        llm_report, model = resolved
        brief = parse_brief(llm_report)
        html_path = render_focus_html(record_analysis, llm_report, target_run,
                                      analysis_dir, brief=brief, model_name=model,
                                      comparison=comparison)
        logger.info("=" * 60)
        logger.info(f"✅ 重点专项报告已生成: {html_path}")
        logger.info("=" * 60)
        return

    # ----------------------------------------------------------
    # --deep-analyze / --deep-analyze-all 模式
    # ----------------------------------------------------------
    if deep_analyze or deep_analyze_all:
        from src.deep_analyzer import DeepRunAnalyzer, LLMReportGenerator
        from src.analysis_report import AnalysisReportGenerator

        analysis_dir = output_dir / "PowerFun_Reports"
        analysis_dir.mkdir(parents=True, exist_ok=True)

        if deep_analyze:
            target_run = _select_activity(df, deep_analyze)
            logger.info(f"🎯 深度分析: {target_run.get('title', '')} ({target_run.get('date', '')})")

            # 在深度分析分支创建可复用 fetcher（如主流程未提供）
            deep_fetcher = fetcher or GarminDataFetcher(state_file=DEFAULT_CONFIG["state_file"])
            _generate_deep_report(df, target_run, analysis_dir, output_dir,
                                  max_hr=max_hr, resting_hr=resting_hr,
                                  fetcher=deep_fetcher,
                                  user_note=user_note, force=force,
                                  response_path=response_path)
            if not fetcher:
                deep_fetcher.close()
        else:
            # --deep-analyze-all: 遍历所有记录
            logger.info(f"📊 批量深度分析: {len(df)} 条记录...")
            existing_files = set()
            if analysis_dir.exists():
                for f in os.listdir(analysis_dir):
                    if f.startswith('run_analysis_') and f.endswith('.html'):
                        existing_files.add(f)

            # 创建可复用的 fetcher，供分圈缓存读取使用
            shared_fetcher = fetcher or GarminDataFetcher(state_file=DEFAULT_CONFIG["state_file"])

            count = 0
            for idx, row in df.iterrows():
                date_str = row.get('date', pd.Timestamp.now()).strftime('%Y%m%d')
                activity_id = row.get('activity_id')
                if activity_id and str(activity_id) not in ('', 'unknown', 'None'):
                    expected_html = f"run_analysis_{date_str}_{activity_id}.html"
                else:
                    expected_html = f"run_analysis_{date_str}.html"
                if expected_html in existing_files:
                    logger.info(f"⏭️ 跳过已有报告: {expected_html}")
                    continue

                logger.info(f"📝 分析: {row.get('title', '')} ({row.get('date', '')})")
                _generate_deep_report(df, row, analysis_dir, output_dir,
                                      max_hr=max_hr, resting_hr=resting_hr,
                                      fetcher=shared_fetcher,
                                      on_miss='skip')
                count += 1

            # 批量深析完成后关闭复用的 fetcher
            if not fetcher:
                shared_fetcher.close()

            logger.info(f"✅ 批量深度分析完成: 共生成 {count} 条新报告")

    # ----------------------------------------------------------
    # Step 7: 生成深度分析报告（正常模式：最近一次跑步）
    # ----------------------------------------------------------
    if not deep_analyze and not deep_analyze_all:
        logger.info("Step 7/10: 生成深度分析报告（最近一次跑步）...")

        analysis_dir = output_dir / "PowerFun_Reports"
        analysis_dir.mkdir(parents=True, exist_ok=True)

        latest_run = df.iloc[-1]  # DataFrame 已按日期排序

        # 与指定日期/最新/批量共用同一分析路径 _generate_deep_report（5.0 第一批 F5）
        deep_fetcher = fetcher or GarminDataFetcher(state_file=DEFAULT_CONFIG["state_file"])
        try:
            _generate_deep_report(df, latest_run, analysis_dir, output_dir,
                                  max_hr=max_hr, resting_hr=resting_hr,
                                  fetcher=deep_fetcher,
                                  user_note=user_note,
                                  response_path=response_path)
        finally:
            if not fetcher:
                deep_fetcher.close()

    if deep_only:
        logger.info("仅深度分析模式：跳过综合报告，已有 PowerFun.html 不更新")
        return

    # ----------------------------------------------------------
    # Step 8: 生成可视化图表
    # ----------------------------------------------------------
    logger.info("Step 8/10: 生成可视化图表...")
    chart_gen = ChartGenerator()
    charts_data = chart_gen.generate_all_charts(df)
    logger.info(f"✅ 已生成 {len(charts_data)} 个图表")

    # 确保深析报告目录存在（综合报告需要扫描此目录）
    analysis_dir = output_dir / "PowerFun_Reports"
    analysis_dir.mkdir(parents=True, exist_ok=True)

    # ----------------------------------------------------------
    # Step 9: 生成 HTML 综合报告（深析报告已在上一步生成，链接可见）
    # ----------------------------------------------------------
    logger.info("Step 9/10: 生成 HTML 报告...")

    main_report_path = str(output_dir / "PowerFun.html")

    report_gen = ReportGenerator()
    report_gen.generate_html(df, charts_data, stats, main_report_path,
                             analysis_dir=str(analysis_dir),
                             model_name=model_name)

    logger.info("=" * 60)
    logger.info(f"✅ 主报告已生成: {main_report_path}")
    logger.info("=" * 60)

    _print_summary(stats)


def main():
    """主流程"""
    args = parse_args()

    if args.garmin_check:
        from src.personal_api import garmin_check
        ok = garmin_check()
        sys.exit(0 if ok else 1)

    _main_inner(args)


def _main_inner(args):
    """主流程内部逻辑"""
    data_dir = Path(DEFAULT_CONFIG["data_dir"]).expanduser()
    data_dir.mkdir(parents=True, exist_ok=True)
    output_dir = Path(args.output or DEFAULT_CONFIG["report_dir"]).expanduser()
    output_dir.mkdir(parents=True, exist_ok=True)

    parquet_path = data_dir / "running_data.parquet"

    logger.info("=" * 60)
    logger.info("🏃 PowerFun 跑步数据分析")
    logger.info("=" * 60)

    fetcher = None

    # ==========================================================
    # 路径 A: --load-parquet（直接从 parquet 读取，报告数据源）
    # ==========================================================
    if args.load_parquet:
        if not parquet_path.exists():
            logger.error(f"parquet 文件不存在: {parquet_path}，请先正常运行一次程序生成数据")
            sys.exit(1)

        df = _load_df_from_parquet(parquet_path)
        stats = _get_summary_stats(df)
        _run_reports(df, output_dir, stats, args.dry_run,
                     args.deep_analyze, args.deep_analyze_all,
                     args.max_hr, args.resting_hr, user_note=args.user_note,
                     fetcher=fetcher, force=args.force,
                     response_path=args.llm_response, deep_only=args.deep_only,
                     focus_analyze=args.focus_analyze, compare_to=args.compare_to)
        return

    # ==========================================================
    # 路径 A2: --fetch-new（Garmin 增量拉取；--stage 写隔离目录）
    # ==========================================================
    if args.fetch_new:
        from src.personal_api import fetch_new
        ok = fetch_new(stage_dir=args.stage)
        sys.exit(0 if ok else 1)

    # ==========================================================
    # 路径 B: --test-data（从本地 JSON 加载）
    # ==========================================================
    if args.test_data:
        logger.info("📂 测试数据模式: 从本地文件加载数据")
        test_path = Path(args.test_data)
        if not test_path.exists():
            logger.error(f"测试数据文件不存在: {test_path}")
            sys.exit(1)
        with open(test_path, "r", encoding="utf-8") as f:
            activities = json.load(f)
        logger.info(f"加载了 {len(activities)} 条测试活动")
    else:
        # garth SSO 抓取已移除（Personal API 验收通过）。
        # 在线更新请使用 --fetch-new（中国区 Personal API）；
        # 本地报告请使用 --load-parquet；调试请使用 --test-data。
        logger.error("未指定数据来源。在线增量: --fetch-new；本地报告: --load-parquet；测试: --test-data")
        sys.exit(1)

    # ----------------------------------------------------------
    # Step 3: 数据清洗与字段映射
    # ----------------------------------------------------------
    logger.info("Step 3/10: 数据清洗与字段映射...")
    processor = DataProcessor()
    df = processor.process(activities)

    issues = processor.validate(df)
    if issues:
        logger.warning(f"数据质量问题: {issues}")

    if df.empty:
        logger.warning("数据处理后无有效记录，退出")
        sys.exit(0)

    logger.info(f"✅ 有效记录: {len(df)} 条")

    # ----------------------------------------------------------
    # Step 4: 过滤数据
    # ----------------------------------------------------------
    logger.info("Step 4/10: 过滤数据...")

    dist_mask = df['distance'] <= DEFAULT_CONFIG['max_distance_km']
    dist_excluded = int((~dist_mask).sum())

    excluded_keywords = DEFAULT_CONFIG.get('excluded_title_keywords', ['间歇跑'])
    title_pattern = '|'.join(excluded_keywords)
    title_mask = ~df['title'].str.contains(title_pattern, na=False, regex=True)
    title_excluded = int((~title_mask).sum())

    df = df[dist_mask & title_mask].copy()
    total_excluded = int((~(dist_mask & title_mask)).sum())

    if total_excluded > 0:
        logger.info(f"已排除 {total_excluded} 条数据（其中超长距离 {dist_excluded} 条、间歇训练 {title_excluded} 条）")
        logger.info(f"✅ 过滤后有效记录: {len(df)} 条")
    else:
        logger.info("无需过滤")

    if df.empty:
        logger.warning("过滤后无有效记录，退出")
        sys.exit(0)

    # 可选: 输出 JSON
    if args.json_out:
        json_path = Path(args.json_out)
        df_out = df.copy()
        if "date" in df_out.columns:
            df_out["date"] = df_out["date"].dt.strftime("%Y-%m-%d %H:%M:%S")
        df_out.to_json(json_path, orient="records", force_ascii=False, indent=2)
        logger.info(f"JSON 数据已保存: {json_path}")

    # 可选: 输出 CSV（12 列，供外部查看）
    csv_path = data_dir / "running_data_cleaned.csv"
    _export_csv(df, csv_path)

    # ----------------------------------------------------------
    # Step 5: 心率区间分类
    # ----------------------------------------------------------
    logger.info("Step 5/10: 心率区间分类...")
    hr_classifier = HeartRateClassifier(args.max_hr, args.resting_hr)
    df = hr_classifier.classify_dataframe(df)
    logger.info(f"✅ 心率分类完成")

    # ----------------------------------------------------------
    # Step 6: 跑分类
    # ----------------------------------------------------------
    logger.info("Step 6/10: 跑分类...")
    run_classifier = RunClassifier(hr_classifier)
    df = run_classifier.classify_dataframe(df)
    logger.info(f"✅ 跑分类完成")

    # ----------------------------------------------------------
    # Step 7: 保存 parquet（最终数据源，包含所有处理后的列）
    # ----------------------------------------------------------
    _save_df_to_parquet(df, parquet_path)

    # ----------------------------------------------------------
    # Step 7.5: 分圈数据
    # 在线分圈拉取已迁移至 --fetch-new（Personal API + FIT 解析），此处不再拉取
    # ----------------------------------------------------------
    logger.info("Step 7.5/10: 分圈数据由 --fetch-new 维护，本流程跳过")

    # ==========================================================
    # 统一报告入口：所有报告从 parquet 读取
    # ==========================================================
    df = _load_df_from_parquet(parquet_path)
    stats = _get_summary_stats(df)
    _run_reports(df, output_dir, stats, args.dry_run,
                 args.deep_analyze, args.deep_analyze_all,
                 args.max_hr, args.resting_hr, user_note=args.user_note,
                 force=args.force,
                 response_path=args.llm_response, deep_only=args.deep_only,
                 focus_analyze=args.focus_analyze, compare_to=args.compare_to)


if __name__ == "__main__":
    main()
