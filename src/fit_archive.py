"""PowerFun 6.0 F1：原始 FIT 归档

职责：
- 从 ``download_activity`` 返回的 ZIP 中提取原始 ``*_ACTIVITY.fit`` member 字节并归档，
  保存的是原始 member 字节，不做任何重新编码；
- 每个 FIT 配一个 ``<activity_id>.manifest.json``：archive_version、activity_id、
  ZIP member 名、字节数、SHA-256、获取时间、解析器/解析库版本、校验状态；
- 归档幂等：相同 activity + 相同 SHA-256 重复归档不产生重复文件；
- 同一 activity 内容 hash 变化：保留 previous_sha256 可审计信息，
  返回 status='updated'，调用方必须使相关 record／focus 缓存失效；
- FIT 内容与 manifest SHA-256 不一致视为归档损坏（FitArchiveError）；
- stage 隔离：归档目录可用环境变量 ``POWERFUN_FIT_DIR`` 覆盖（验收/隔离运行指向
  stage 目录），默认 ``data/fit/``；``data/`` 已被 .gitignore 忽略，不得上传。
"""

import hashlib
import io
import json
import logging
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from src.config import PROJECT_ROOT

logger = logging.getLogger("PowerFun.fit_archive")

# 归档版本：归档结构或字段语义变化时 +1
FIT_ARCHIVE_VERSION = 1

# 归档目录环境变量（验收/隔离运行时指向 stage 目录）
FIT_DIR_ENV = "POWERFUN_FIT_DIR"


class FitArchiveError(Exception):
    """FIT 归档损坏或不可用（如 SHA-256 不一致）。"""


def fit_dir() -> Path:
    """FIT 归档根目录（可用 POWERFUN_FIT_DIR 覆盖，默认 data/fit/）

    仅作缺省值：调用方若显式传 archive_dir（如 fetch_new --stage），
    必须以此为准，不得依赖全局环境状态。
    """
    import os
    override = os.environ.get(FIT_DIR_ENV)
    if override:
        return Path(override).expanduser()
    return PROJECT_ROOT / "data" / "fit"


def _resolve_dir(archive_dir=None) -> Path:
    return Path(archive_dir).expanduser() if archive_dir else fit_dir()


def _fit_path(activity_id, archive_dir=None) -> Path:
    return _resolve_dir(archive_dir) / f"{activity_id}.fit"


def _manifest_path(activity_id, archive_dir=None) -> Path:
    return _resolve_dir(archive_dir) / f"{activity_id}.manifest.json"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _parser_version() -> str:
    try:
        import fitparse
        return f"fitparse {getattr(fitparse, '__version__', 'unknown')}"
    except Exception:
        return "fitparse unknown"


def extract_fit_member(zip_bytes: bytes) -> tuple[str, bytes]:
    """从 download_activity ZIP 中提取原始 FIT member 字节。

    Returns:
        (member_name, fit_bytes)

    Raises:
        ValueError: ZIP 内无 FIT 文件或损坏。
    """
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        names = [n for n in zf.namelist() if n.lower().endswith(".fit")]
        if not names:
            raise ValueError("活动 ZIP 内无 FIT 文件")
        return names[0], zf.read(names[0])


def read_manifest(activity_id, archive_dir=None) -> Optional[dict]:
    """读取归档 manifest；不存在返回 None

    archive_dir: 显式归档目录（优先于 POWERFUN_FIT_DIR/默认），stage 隔离用。
    """
    p = _manifest_path(activity_id, archive_dir=archive_dir)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, IOError) as e:
        raise FitArchiveError(f"manifest 解析失败 (activity={activity_id}): {e}")


def archive_fit(activity_id, zip_bytes: bytes = None, fit_bytes: bytes = None,
                fetched_at: str = None, archive_dir=None) -> dict:
    """归档原始 FIT 字节 + manifest（幂等）。

    Args:
        activity_id: Garmin 活动 ID
        zip_bytes: download_activity 返回的 ZIP 字节（与 fit_bytes 二选一）
        fit_bytes: 已提取的原始 FIT member 字节（本地补写/测试用）
        fetched_at: 获取时间 ISO 串（默认当前 UTC 时间）
        archive_dir: 显式归档目录（优先于 POWERFUN_FIT_DIR/默认 data/fit）。
            fetch_new --stage 时必须传 stage 目录，避免污染正式归档。

    Returns:
        {'status': 'archived'|'unchanged'|'updated', 'sha256': str,
         'previous_sha256': str|None, 'manifest': dict}

        - archived：首次写入；unchanged：SHA 相同，未产生重复写入；
        - updated：同一 activity 内容变化，已重写并保留 previous_sha256，
          调用方必须使 record／focus 缓存失效。
    """
    member_name = f"{activity_id}.fit"
    if fit_bytes is None:
        if zip_bytes is None:
            raise ValueError("archive_fit 需要 zip_bytes 或 fit_bytes")
        # 记录 ZIP 内真实 member 名（小项①：不得写死 <id>_ACTIVITY.fit）
        member_name, fit_bytes = extract_fit_member(zip_bytes)

    aid = str(activity_id)
    sha = _sha256(fit_bytes)
    d = _resolve_dir(archive_dir)
    d.mkdir(parents=True, exist_ok=True)

    fit_path = _fit_path(aid, archive_dir=archive_dir)
    man_path = _manifest_path(aid, archive_dir=archive_dir)
    prev_manifest = None
    if man_path.exists():
        prev_manifest = read_manifest(aid, archive_dir=archive_dir)
        if prev_manifest.get("sha256") == sha and fit_path.exists() \
                and _sha256(fit_path.read_bytes()) == sha:
            return {'status': 'unchanged', 'sha256': sha,
                    'previous_sha256': None, 'manifest': prev_manifest}
        # 内容变化：保留可审计信息，重写归档
        logger.warning(
            f"FIT 内容变化 (activity={aid}): "
            f"{prev_manifest.get('sha256')} → {sha}；旧 record/focus 缓存必须失效")

    manifest = {
        'archive_version': FIT_ARCHIVE_VERSION,
        'activity_id': aid,
        'zip_member': member_name,
        'byte_count': len(fit_bytes),
        'sha256': sha,
        'fetched_at': fetched_at or datetime.now(timezone.utc).isoformat(),
        'parser': _parser_version(),
        'validation': 'ok',
    }
    if prev_manifest is not None:
        manifest['previous_sha256'] = prev_manifest.get('sha256')
        manifest['updated_at'] = manifest['fetched_at']

    fit_path.write_bytes(fit_bytes)
    # 校验写入字节与源字节一致
    if _sha256(fit_path.read_bytes()) != sha:
        raise FitArchiveError(f"FIT 写入校验失败 (activity={aid})")
    man_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                        encoding='utf-8')

    status = 'updated' if prev_manifest is not None else 'archived'
    return {'status': status, 'sha256': sha,
            'previous_sha256': manifest.get('previous_sha256'), 'manifest': manifest}


def load_fit_bytes(activity_id, archive_dir=None) -> bytes:
    """读取已归档 FIT 字节并校验 SHA-256；损坏时抛 FitArchiveError。

    archive_dir: 显式归档目录（优先于 POWERFUN_FIT_DIR/默认），stage 隔离用。

    Raises:
        FitArchiveError: 归档缺失、manifest 损坏或 SHA-256 不一致。
    """
    aid = str(activity_id)
    fit_path = _fit_path(aid, archive_dir=archive_dir)
    if not fit_path.exists():
        raise FitArchiveError(f"FIT 归档不存在 (activity={aid}): {fit_path}")
    manifest = read_manifest(aid, archive_dir=archive_dir)
    if manifest is None:
        raise FitArchiveError(f"FIT manifest 缺失 (activity={aid})")
    data = fit_path.read_bytes()
    sha = _sha256(data)
    if sha != manifest.get('sha256'):
        raise FitArchiveError(
            f"FIT 归档损坏 (activity={aid}): 文件 SHA-256 与 manifest 不一致")
    return data


def verify_archive(activity_id, archive_dir=None) -> bool:
    """归档完整性校验（存在且 SHA-256 一致）"""
    try:
        load_fit_bytes(activity_id, archive_dir=archive_dir)
        return True
    except FitArchiveError:
        return False
