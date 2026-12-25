"""数据完整性测试（PRD 6.1）

口径：固定迁移基线 + 已验证增量。
- MIGRATION_BASELINE 是迁移验收时逐项核实的数量，不得改动；
- VERIFIED_INCREMENTS 是每次正式 fetch-new 验收通过后登记的增量活动。
测试断言「当前数据 == 基线 + 已登记增量」，执行期间出现的新活动应先走隔离验证、
正式写入后登记到这里，而不是把新数字硬编码进断言。
"""

import pandas as pd

from conftest import CACHE_LLM_DIR, DEEP_DIR, PROJECT_ROOT

# 固定迁移基线（2026-11-06 验收时核实）
MIGRATION_BASELINE = {
    'cache_activities': 153,   # 原始活动缓存
    'main_rows': 150,          # 分析主表
    'lap_rows': 2740,          # 分圈数据
    'deep_html': 94,           # 历史深析 HTML（PRD 记录 95，经核实 95 含 cache 目录项）
    'llm_cache': 22,           # LLM 缓存
    'max_date': '2026-11-06',  # 主表最晚活动日期
}

# 已验证增量：正式写入并逐字段验收通过的活动（id、日期、分圈行数）
VERIFIED_INCREMENTS = [
    {'activity_id': 660164388, 'date': '2026-11-08', 'lap_rows': 17},
    {'activity_id': 660460268, 'date': '2026-11-09', 'lap_rows': 16},
    {'activity_id': 661585068, 'date': '2026-11-12', 'lap_rows': 17},
    # 登记依据：5.0 发布批次（2026-11-13）正式写入 11-15 横店半马 662381792，
    # 逐字段验收通过（主表 1 行、分圈 22 行、深析 HTML 与 LLM 缓存各 +1）。
    {'activity_id': 662381792, 'date': '2026-11-15', 'lap_rows': 22},
    # 登记依据：6.0 改造前基线核对（2026-11-19），11-17 活动 663271931 已正式入库
    # （主表 1 行、分圈 17 行、深析 HTML 与 LLM 缓存各 +1），按本文件登记协议补登。
    {'activity_id': 663271931, 'date': '2026-11-17', 'lap_rows': 17},
    # 2026-11-19 节奏课：主表 1 行、分圈 15 行、深析 HTML 与 LLM 缓存各 +1。
    {'activity_id': 663963971, 'date': '2026-11-19', 'lap_rows': 15},
    # 2026-11-22 嘉兴半马：正式入库并逐项核实，主表 1 行、分圈 22 行，
    # 深析 HTML 与 LLM 缓存各 +1；按既有登记协议补登，不改动固定迁移基线。
    {'activity_id': 664777236, 'date': '2026-11-22', 'lap_rows': 22},
    # 2026-11-25 嘉马后恢复跑 / 11-27 放松跑 / 11-29 千岛湖半马 / 12-02 恢复跑：
    # 各次正式 fetch-new 验收通过（主表各 1 行、分圈行数如下、深析 HTML 与 LLM 缓存各 +1），补登。
    {'activity_id': 666040859, 'date': '2026-11-25', 'lap_rows': 17},
    {'activity_id': 666733344, 'date': '2026-11-27', 'lap_rows': 15},
    {'activity_id': 667223830, 'date': '2026-11-29', 'lap_rows': 22},
    {'activity_id': 668560002, 'date': '2026-12-02', 'lap_rows': 17},
    # 2026-12-05 / 12-06 / 12-10 三次轻松跑：各次正式 fetch-new 验收通过
    # （主表各 1 行、深析 HTML 与 LLM 缓存各 +1），补登。
    {'activity_id': 669612776, 'date': '2026-12-05', 'lap_rows': 17},
    {'activity_id': 669968310, 'date': '2026-12-06', 'lap_rows': 16},
    {'activity_id': 671179606, 'date': '2026-12-10', 'lap_rows': 17},
    # 2026-12-12 越山向海苏州站接力三棒（仅最后一棒出深析，按跑者要求）：
    # 三棒正式入库并核对（主表各 1 行、分圈行数如下）。
    {'activity_id': 671508092, 'date': '2026-12-12', 'lap_rows': 10, 'deep': False},
    {'activity_id': 671546918, 'date': '2026-12-12', 'lap_rows': 12, 'deep': False},
    {'activity_id': 671656799, 'date': '2026-12-12', 'lap_rows': 10},
    # 2026-12-15 室内跑步机（无温度数据，属正常）/ 2026-12-17 冷天户外慢跑：
    # 正式入库并核对（主表各 1 行、分圈行数如下）。12-15 未出深析（跑步机routine课）。
    {'activity_id': 672666781, 'date': '2026-12-15', 'lap_rows': 16, 'deep': False},
    {'activity_id': 673147668, 'date': '2026-12-17', 'lap_rows': 18},
    {'activity_id': 674003424, 'date': '2026-12-20', 'lap_rows': 17},
    {'activity_id': 674685183, 'date': '2026-12-22', 'lap_rows': 18},
    {'activity_id': 675567687, 'date': '2026-12-25', 'lap_rows': 18},
]


def _increments_present(ids) -> list[dict]:
    id_set = {str(x) for x in ids}
    return [i for i in VERIFIED_INCREMENTS if str(i['activity_id']) in id_set]


def test_activities_cache_count(activities_cache):
    """原始活动缓存 == 基线 + 已验证增量数"""
    ids = {str(_aid(a)) for a in activities_cache}
    assert len(activities_cache) == MIGRATION_BASELINE['cache_activities'] + len(ids & _inc_ids())


def test_main_table_shape(df):
    """主表行数/唯一 id == 基线 + 已验证增量；列数不变

    列数口径：62（5.0 基线）+ 7（2026-12-17 Connect 活动天气列：
    weather_temp_c / weather_apparent_temp_c / weather_humidity /
    weather_wind_speed / weather_desc / weather_station / weather_issue_time）
    """
    inc = _increments_present(df['activity_id'].astype(str))
    assert len(df) == MIGRATION_BASELINE['main_rows'] + len(inc)
    assert df['activity_id'].nunique() == MIGRATION_BASELINE['main_rows'] + len(inc)
    assert len(df.columns) == 69


def test_lap_data_integrity(lap_df, df):
    """分圈行数 == 基线 + 已验证增量分圈；覆盖主表全部活动"""
    inc = _increments_present(df['activity_id'].astype(str))
    expected = MIGRATION_BASELINE['lap_rows'] + sum(i['lap_rows'] for i in inc)
    assert len(lap_df) == expected
    assert lap_df['activity_id'].nunique() == df['activity_id'].nunique()
    assert set(lap_df['activity_id'].astype(str)) == set(df['activity_id'].astype(str))


def test_three_filtered_records_absent(df, activities_cache):
    """三个过滤记录继续缺席主表，且缺席原因符合原规则：
    1 次 138.85 km 超长记录 + 2 次标题含「间歇跑」"""
    dist_filtered = [a for a in activities_cache if _dist_km(a) > 50]
    title_filtered = [a for a in activities_cache if '间歇跑' in _title(a)]
    assert len(dist_filtered) == 1
    assert abs(_dist_km(dist_filtered[0]) - 138.85) < 0.01
    assert len(title_filtered) == 2

    in_table = set(df['activity_id'].astype(str))
    for a in dist_filtered + title_filtered:
        assert str(_aid(a)) not in in_table


def test_historical_assets_count(df):
    """历史深析 HTML / LLM 缓存 == 基线 + 已验证增量；外部 PRD 数固定"""
    deep_html = list(DEEP_DIR.glob('run_analysis_*.html'))
    inc = _increments_present(df['activity_id'].astype(str))
    deep_inc = [i for i in inc if i.get('deep', True)]
    assert len(deep_html) == MIGRATION_BASELINE['deep_html'] + len(deep_inc)
    # 每个已验证增量都应有对应的深析 HTML（deep=False 的除外，如接力赛仅出最后一棒）
    for i in deep_inc:
        assert list(DEEP_DIR.glob(f"run_analysis_*_{i['activity_id']}.html")), \
            f"缺增量深析: {i['activity_id']}"
    llm_caches = list(CACHE_LLM_DIR.glob('llm_*.md'))
    assert len(llm_caches) == MIGRATION_BASELINE['llm_cache'] + len(deep_inc)
    for i in deep_inc:
        assert (CACHE_LLM_DIR / f"llm_{i['activity_id']}.md").exists(), \
            f"缺增量 LLM 缓存: {i['activity_id']}"
    assert len(list((PROJECT_ROOT / 'docs' / 'prd' / 'external').glob('*.md'))) == 16


def test_data_date_range(df):
    """数据起点固定；终点 == max(基线日期, 已验证增量最晚日期)"""
    assert df['date'].min().strftime('%Y-%m-%d') == '2025-10-24'
    expected_max = max([MIGRATION_BASELINE['max_date']] + [i['date'] for i in VERIFIED_INCREMENTS])
    assert df['date'].max().strftime('%Y-%m-%d') == expected_max


# ------------------------------------------------------------------
# 工具函数（与原测试同口径）
# ------------------------------------------------------------------
def _aid(a: dict):
    return (a.get("activity_id") or a.get("activityId") or
            a.get("id") or a.get("activityID") or 0)


def _inc_ids() -> set[str]:
    return {str(i['activity_id']) for i in VERIFIED_INCREMENTS}


def _dist_km(a: dict) -> float:
    d = a.get('distance') or (a.get('summaryDTO') or {}).get('distance') or 0
    return d / 1000.0


def _title(a: dict) -> str:
    return a.get('activityName') or (a.get('summaryDTO') or {}).get('activityName') or ''
