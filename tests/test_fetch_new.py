"""fetch_new 增量写出回归测试（mock 客户端 + 隔离数据目录）

覆盖四种场景：新增活动 / 已有活动字段更新 / 自定义标题保护 / 完全重复记录。
不触碰正式 data/ 与 Garmin 在线服务。
"""

import copy
import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

import src.personal_api as pa
from conftest import PROJECT_ROOT

FIT_FIXTURE = Path(__file__).parent / 'fixtures' / '659451010.fit'

DATA_FILES = ("running_data.parquet", "running_data_cleaned.csv",
              "activities_cache.json", "lap_data.parquet", "last_fetch.json")

LATEST_ID = 663963971  # 当前缓存中最新的活动（2026-11-19；旧值 663271931/2026-11-17）
# 更新依据：11-19 活动 663963971 正式入库后成为缓存最新活动


class FakeClient:
    """最小 Personal API 客户端替身（fetch_new 只需 search_activities + close）"""

    def __init__(self, activities):
        self._activities = activities
        self.closed = False

    def search_activities(self, **kwargs):
        return list(self._activities)

    def close(self):
        self.closed = True


def _fake_laps_factory(calls: list):
    def _fake_laps(client, activity_id, archive_dir=None):
        calls.append(activity_id)
        return [{
            'activity_id': activity_id, 'lap_index': 1, 'distance_m': 1000.0,
            'duration_sec': 400.0, 'pace_sec_per_km': 400.0, 'avg_hr': 140.0,
            'max_hr': 150.0, 'avg_power': 240.0, 'cadence': 188.0,
            'elevation_gain_m': 1.0,
        }]
    return _fake_laps


@pytest.fixture()
def sandbox(tmp_path, monkeypatch):
    """隔离数据目录（复制正式数据文件到 tmp），mock 客户端与分圈拉取"""
    data_dir = tmp_path / 'data'
    data_dir.mkdir()
    for name in DATA_FILES:
        src = PROJECT_ROOT / 'data' / name
        if src.exists():
            (data_dir / name).write_bytes(src.read_bytes())
    monkeypatch.setitem(pa.DEFAULT_CONFIG, 'data_dir', str(data_dir))
    monkeypatch.setitem(pa.DEFAULT_CONFIG, 'state_file', str(data_dir / 'last_fetch.json'))
    monkeypatch.setattr(pa.time, 'sleep', lambda s: None)
    # 备份动作也隔离，避免测试向正式 .runtime/backups/ 写副本
    monkeypatch.setattr(pa, '_backup_data_files', lambda: None)
    lap_calls = []
    monkeypatch.setattr(pa, '_fetch_laps_from_fit', _fake_laps_factory(lap_calls))

    cache = json.loads((data_dir / 'activities_cache.json').read_text(encoding='utf-8'))
    box = SimpleNamespace(data_dir=data_dir, cache=cache, lap_calls=lap_calls,
                          parquet_before=pd.read_parquet(data_dir / 'running_data.parquet'))
    yield box


def _client_for(activities, monkeypatch):
    fake = FakeClient(activities)
    monkeypatch.setattr(pa, '_build_client', lambda: (fake, None))
    return fake


def _latest_record(box):
    rec = next(a for a in box.cache if a.get('activityId') == LATEST_ID)
    return rec


def _latest_record_by_id(box, activity_id):
    rec = next(a for a in box.cache if a.get('activityId') == activity_id)
    return rec


def _read_parquet(box):
    df = pd.read_parquet(box.data_dir / 'running_data.parquet')
    return df


def _read_csv(box):
    return pd.read_csv(box.data_dir / 'running_data_cleaned.csv')


def _assert_parquet_csv_consistent(box):
    """Parquet 与 CSV 行数一致、活动集合一致、无重复 activity_id"""
    df = _read_parquet(box)
    csv = _read_csv(box)
    assert len(csv) == len(df)
    assert df['activity_id'].nunique() == len(df), "主表出现重复 activity_id"
    key = ['date_str', 'distance', 'avg_hr', 'max_hr']
    csv_keys = sorted(map(tuple, csv[key].astype(str).values.tolist()))
    df_keys = sorted(map(tuple, df[key].astype(str).values.tolist()))
    assert csv_keys == df_keys, "CSV 与 Parquet 活动集合不一致"


# ------------------------------------------------------------------
# 场景 1：新增活动 → 主表 +1、CSV 同步、无重复
# ------------------------------------------------------------------
def test_new_activity_appends_to_parquet_and_csv(sandbox, monkeypatch):
    new_rec = copy.deepcopy(_latest_record(sandbox))
    new_rec['activityId'] = 661000001
    new_local = pd.Timestamp(new_rec['startTimeLocal']) + pd.Timedelta(days=1)
    new_rec['startTimeLocal'] = new_local.strftime('%Y-%m-%d %H:%M:%S')
    new_rec['startTimeGMT'] = (pd.Timestamp(new_rec['startTimeGMT']) + pd.Timedelta(days=1)) \
        .strftime('%Y-%m-%d %H:%M:%S.0')
    new_rec['activityName'] = '杭州市 跑步'
    _client_for([new_rec], monkeypatch)

    assert pa.fetch_new() is True
    df = _read_parquet(sandbox)
    assert len(df) == len(sandbox.parquet_before) + 1
    assert '661000001' in set(df['activity_id'].astype(str))
    csv = _read_csv(sandbox)
    assert len(csv) == len(df)
    new_date = new_local.strftime('%Y-%m-%d')
    assert new_date in set(csv['date_str']), "合成新记录日期未进入 CSV"
    previous_max = pd.to_datetime(sandbox.parquet_before['date_str']).max().strftime('%Y-%m-%d')
    assert csv['date_str'].max() == max(previous_max, new_date), "CSV 最后日期未同步"
    assert sandbox.lap_calls == [661000001]
    _assert_parquet_csv_consistent(sandbox)


# ------------------------------------------------------------------
# 场景 2：已有活动字段更新 → 回流主表与 CSV
# ------------------------------------------------------------------
def test_existing_activity_field_update_upserts_main_table(sandbox, monkeypatch):
    rec = copy.deepcopy(_latest_record(sandbox))
    rec['calories'] = float(rec.get('calories') or 0) + 100.0
    _client_for([rec], monkeypatch)

    assert pa.fetch_new() is True
    df = _read_parquet(sandbox)
    row = df[df['activity_id'].astype(str) == str(LATEST_ID)].iloc[0]
    assert row['calories'] == rec['calories'], "字段更新未回流主表"
    assert len(df) == len(sandbox.parquet_before), "行数不应变化"
    assert sandbox.lap_calls, "已有活动更新应同步刷新分圈"
    _assert_parquet_csv_consistent(sandbox)


# ------------------------------------------------------------------
# 场景 3：自定义标题保护 → 缓存保留自定义标题，但其他字段照常更新
# ------------------------------------------------------------------
def test_custom_title_protection_does_not_block_field_updates(sandbox, monkeypatch):
    # 专用常量：标题保护仅对「自动标题以"跑步"结尾」的活动生效（personal_api._is_auto_title），
    # 故场景 3 固定使用自动标题活动 661585068，而不随 LATEST_ID 切换到赛事活动
    # （旧值：复用 LATEST_ID=661585068；更新依据：5.0.1 批次 LATEST_ID 改为 662381792 后
    #  该活动自动标题为「金华市 - 横店马拉松」，不属于受保护的自动标题形态）
    title_id = 661585068
    cache_file = sandbox.data_dir / 'activities_cache.json'
    cache = json.loads(cache_file.read_text(encoding='utf-8'))
    rec = next(a for a in cache if a.get('activityId') == title_id)
    rec['activityName'] = '出差归来的恢复跑'  # 用户在 Connect 自定义的标题
    cache_file.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding='utf-8')

    fetched = copy.deepcopy(_latest_record_by_id(sandbox, title_id))
    assert str(fetched.get('activityName')).endswith('跑步'), "拉取记录应为自动标题"
    fetched['calories'] = float(fetched.get('calories') or 0) + 50.0
    _client_for([fetched], monkeypatch)

    assert pa.fetch_new() is True
    after = json.loads(cache_file.read_text(encoding='utf-8'))
    rec_after = next(a for a in after if a.get('activityId') == title_id)
    assert rec_after['activityName'] == '出差归来的恢复跑', "自定义标题被覆盖"
    assert rec_after['calories'] == fetched['calories'], "标题保护不应阻断其他字段更新"

    df = _read_parquet(sandbox)
    row = df[df['activity_id'].astype(str) == str(title_id)].iloc[0]
    assert row['calories'] == fetched['calories'], "其他字段更新未回流主表"
    assert row['title'] == '出差归来的恢复跑', "主表标题未保留自定义标题"
    _assert_parquet_csv_consistent(sandbox)


# ------------------------------------------------------------------
# 场景 4：完全重复记录 → 不重复处理、不拉分圈、主表与 CSV 不变
# ------------------------------------------------------------------
def test_identical_record_is_noop(sandbox, monkeypatch):
    duplicate = copy.deepcopy(_latest_record(sandbox))
    parquet_bytes_before = (sandbox.data_dir / 'running_data.parquet').read_bytes()
    csv_before = _read_csv(sandbox)
    _client_for([duplicate], monkeypatch)

    assert pa.fetch_new() is True
    assert sandbox.lap_calls == [], "完全重复记录不应触发分圈拉取"
    assert (sandbox.data_dir / 'running_data.parquet').read_bytes() == parquet_bytes_before
    # 无待处理活动时：parquet 不变；幂等刷新使 CSV 与主表对齐（修复陈旧 CSV）
    df_after = _read_parquet(sandbox)
    csv_after = _read_csv(sandbox)
    assert len(csv_after) == len(df_after)
    _assert_parquet_csv_consistent(sandbox)


# ------------------------------------------------------------------
# FIT 分圈基准回归：659451010 与历史缓存逐圈零差异
# ------------------------------------------------------------------
def test_fit_laps_match_historical_cache():
    """基准 FIT 的逐圈零差异结论回归（distance/时长/心率/功率/步频/爬升/配速）"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as zf:
        zf.writestr('659451010_ACTIVITY.fit', FIT_FIXTURE.read_bytes())

    laps = pa._parse_fit_laps(buf.getvalue(), 659451010)
    assert len(laps) == 16

    hist = pd.read_parquet(PROJECT_ROOT / 'data' / 'lap_data.parquet')
    old = hist[hist['activity_id'] == 659451010].sort_values('lap_index')
    merged = old.merge(pd.DataFrame(laps), on='lap_index', suffixes=('_hist', '_fit'))
    assert len(merged) == 16
    for col in ['distance_m', 'duration_sec', 'avg_hr', 'max_hr',
                'avg_power', 'cadence', 'elevation_gain_m', 'pace_sec_per_km']:
        diff = (merged[f'{col}_hist'].astype(float) - merged[f'{col}_fit'].astype(float)).abs().max()
        assert diff == 0, f"{col} 与历史缓存差异 {diff}"


# ------------------------------------------------------------------
# 6.0 验收修复（独立验收问题 1）：fetch_new --stage 的 FIT 归档隔离
# 不 mock _fetch_laps_from_fit / archive_fit，走真实归档链路；
# 断言归档落在 stage/fit、正式路径（含 POWERFUN_FIT_DIR 指向的目录）零写入。
# ------------------------------------------------------------------
def _zip_of(fit_bytes: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as zf:
        zf.writestr('659451010_ACTIVITY.fit', fit_bytes)
    return buf.getvalue()


class _DownloadClient(FakeClient):
    """在 FakeClient 基础上提供 download_activity（真实 FIT ZIP 字节）"""

    def __init__(self, activities):
        super().__init__(activities)
        self.downloaded: list = []

    def download_activity(self, activity_id):
        self.downloaded.append(activity_id)
        return _zip_of(FIT_FIXTURE.read_bytes())


@pytest.fixture()
def sandbox_real_archive(tmp_path, monkeypatch):
    """与 sandbox 相同的数据隔离，但绝不 mock 分圈/归档链路"""
    data_dir = tmp_path / 'data'
    data_dir.mkdir()
    for name in DATA_FILES:
        src = PROJECT_ROOT / 'data' / name
        if src.exists():
            (data_dir / name).write_bytes(src.read_bytes())
    monkeypatch.setitem(pa.DEFAULT_CONFIG, 'data_dir', str(data_dir))
    monkeypatch.setitem(pa.DEFAULT_CONFIG, 'state_file', str(data_dir / 'last_fetch.json'))
    monkeypatch.setattr(pa.time, 'sleep', lambda s: None)
    monkeypatch.setattr(pa, '_backup_data_files', lambda: None)
    # 仿真"正式归档目录"：若实现错误地回落到全局 env，文件会写进这里
    fake_official_fit = tmp_path / 'official_fit'
    fake_official_fit.mkdir()
    monkeypatch.setenv('POWERFUN_FIT_DIR', str(fake_official_fit))
    cache = json.loads((data_dir / 'activities_cache.json').read_text(encoding='utf-8'))
    yield SimpleNamespace(data_dir=data_dir, cache=cache,
                          fake_official_fit=fake_official_fit)


def test_stage_fetch_archives_fit_inside_stage_only(sandbox_real_archive, monkeypatch):
    """stage 模式：FIT 归档必须落在 stage/fit，正式路径（默认 data/fit 与
    POWERFUN_FIT_DIR 指向目录）零写入。"""
    new_rec = copy.deepcopy(_latest_record(sandbox_real_archive))
    new_rec['activityId'] = 661000002
    new_local = pd.Timestamp(new_rec['startTimeLocal']) + pd.Timedelta(days=1)
    new_rec['startTimeLocal'] = new_local.strftime('%Y-%m-%d %H:%M:%S')
    new_rec['startTimeGMT'] = (pd.Timestamp(new_rec['startTimeGMT']) + pd.Timedelta(days=1)) \
        .strftime('%Y-%m-%d %H:%M:%S.0')
    new_rec['activityName'] = '杭州市 跑步'
    client = _DownloadClient([new_rec])
    monkeypatch.setattr(pa, '_build_client', lambda: (client, None))

    stage = sandbox_real_archive.data_dir.parent / 'stage_out'
    assert pa.fetch_new(stage_dir=str(stage)) is True
    assert client.downloaded == [661000002], "应真实下载 FIT 字节"

    # 归档落在 stage/fit（验收问题 1 的正面断言）
    staged = list((stage / 'fit').glob('*')) if (stage / 'fit').exists() else []
    staged_names = {p.name for p in staged}
    assert f'{661000002}.fit' in staged_names, f"stage/fit 缺少归档: {staged_names}"
    assert f'{661000002}.manifest.json' in staged_names
    manifest = json.loads(
        (stage / 'fit' / f'{661000002}.manifest.json').read_text(encoding='utf-8'))
    # 小项①：manifest 记录 ZIP 内真实 member 名
    assert manifest['zip_member'] == '659451010_ACTIVITY.fit'
    assert manifest['sha256']

    # 正式路径零写入：全局 env 指向的目录与默认 data/fit 都必须为空
    from src.fit_archive import fit_dir
    assert list(sandbox_real_archive.fake_official_fit.iterdir()) == [], \
        "stage 模式污染了 POWERFUN_FIT_DIR 指向的正式归档目录"
    default_fit = fit_dir()  # env 已被 monkeypatch 指向 fake_official_fit，此处即该目录
    assert default_fit == sandbox_real_archive.fake_official_fit
