"""PowerFun 6.0 F1：原始 FIT 归档测试

覆盖：原始字节不变、manifest 完整、SHA-256 校验、重复归档幂等、
内容 hash 变化失效信息、归档损坏检测、stage 隔离（POWERFUN_FIT_DIR）。
"""

import io
import json
import zipfile
from pathlib import Path

import pytest

import src.fit_archive as fa
from conftest import PROJECT_ROOT

FIT_FIXTURE = PROJECT_ROOT / 'tests' / 'fixtures' / '659451010.fit'


def _zip_of(fit_bytes: bytes, member: str = '659451010_ACTIVITY.fit') -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as zf:
        zf.writestr(member, fit_bytes)
    return buf.getvalue()


@pytest.fixture()
def fit_dir(tmp_path, monkeypatch):
    d = tmp_path / 'fit'
    monkeypatch.setenv(fa.FIT_DIR_ENV, str(d))
    return d


def test_archive_raw_bytes_unchanged_and_manifest_complete(fit_dir):
    raw = FIT_FIXTURE.read_bytes()
    r = fa.archive_fit('659451010', zip_bytes=_zip_of(raw))

    assert r['status'] == 'archived'
    assert (fit_dir / '659451010.fit').read_bytes() == raw  # 原始字节不变
    m = json.loads((fit_dir / '659451010.manifest.json').read_text(encoding='utf-8'))
    assert m['archive_version'] == fa.FIT_ARCHIVE_VERSION == 1
    assert m['activity_id'] == '659451010'
    assert m['zip_member'] == '659451010_ACTIVITY.fit'
    assert m['byte_count'] == len(raw)
    assert m['sha256'] == r['sha256']
    assert m['fetched_at']
    assert 'fitparse' in m['parser']
    assert m['validation'] == 'ok'


def test_rearchive_same_content_is_idempotent(fit_dir):
    raw = FIT_FIXTURE.read_bytes()
    r1 = fa.archive_fit('659451010', zip_bytes=_zip_of(raw))
    mtime1 = (fit_dir / '659451010.manifest.json').stat().st_mtime_ns
    r2 = fa.archive_fit('659451010', zip_bytes=_zip_of(raw))

    assert r1['status'] == 'archived'
    assert r2['status'] == 'unchanged'
    assert r2['sha256'] == r1['sha256']
    # 幂等：不产生重复文件、不重复写入
    assert sorted(p.name for p in fit_dir.iterdir()) == [
        '659451010.fit', '659451010.manifest.json']
    assert (fit_dir / '659451010.manifest.json').stat().st_mtime_ns == mtime1


def test_content_change_records_previous_sha(fit_dir):
    raw = FIT_FIXTURE.read_bytes()
    fa.archive_fit('659451010', zip_bytes=_zip_of(raw))
    changed = raw[:100] + bytes([raw[100] ^ 0xFF]) + raw[101:]

    r = fa.archive_fit('659451010', zip_bytes=_zip_of(changed))
    assert r['status'] == 'updated'
    assert r['previous_sha256'] == fa._sha256(raw)
    assert r['sha256'] == fa._sha256(changed)
    m = json.loads((fit_dir / '659451010.manifest.json').read_text(encoding='utf-8'))
    assert m['previous_sha256'] == fa._sha256(raw)
    # 重归原始内容 → 再次 updated（内容级失效，不静默沿用）
    r2 = fa.archive_fit('659451010', zip_bytes=_zip_of(raw))
    assert r2['status'] == 'updated'


def test_corrupt_archive_detected(fit_dir):
    raw = FIT_FIXTURE.read_bytes()
    fa.archive_fit('659451010', zip_bytes=_zip_of(raw))
    # 篡改 FIT 字节（manifest SHA 不变）→ 损坏
    (fit_dir / '659451010.fit').write_bytes(raw[:200] + b'\x00' * 32 + raw[232:])
    assert fa.verify_archive('659451010') is False
    with pytest.raises(fa.FitArchiveError):
        fa.load_fit_bytes('659451010')


def test_missing_archive_errors(fit_dir):
    fit_dir.mkdir(parents=True, exist_ok=True)
    with pytest.raises(fa.FitArchiveError):
        fa.load_fit_bytes('000000000')
    (fit_dir / '000000000.fit').write_bytes(b'x')
    with pytest.raises(fa.FitArchiveError):
        fa.load_fit_bytes('000000000')  # manifest 缺失


def test_load_bytes_roundtrip(fit_dir):
    raw = FIT_FIXTURE.read_bytes()
    fa.archive_fit('659451010', zip_bytes=_zip_of(raw))
    assert fa.load_fit_bytes('659451010') == raw
    assert fa.verify_archive('659451010') is True


def test_stage_isolation_env_override(fit_dir, monkeypatch):
    """POWERFUN_FIT_DIR 覆盖归档目录；默认目录不受影响"""
    raw = FIT_FIXTURE.read_bytes()
    fa.archive_fit('659451010', zip_bytes=_zip_of(raw))
    assert (fit_dir / '659451010.fit').exists()
    monkeypatch.delenv(fa.FIT_DIR_ENV)
    default_dir = fa.fit_dir()
    assert str(fit_dir) != str(default_dir)
