"""Garmin Connect 活动天气取数（消费者端，中国区）。

Connect 活动天气来自离路线最近的官方气象站（非手表传感器），作为气温真值：
手表温度受体温/日晒/佩戴影响，冷天系统性偏高 7~10°C。

- ID 体系：中国区消费者端活动 ID 与 Personal API 一致，无需映射。
- 认证：.secrets/garmin-cn-tokens.json（首次需 MFA，token 长效自动刷新）。
- 原始响应缓存：data/weather/{activity_id}.json。
"""
import json
import logging
import time
from functools import lru_cache
from pathlib import Path
from typing import Optional

import pandas as pd

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CRED_PATH = PROJECT_ROOT / ".secrets" / "garmin-connect-credentials"
TOKENSTORE = PROJECT_ROOT / ".secrets" / "garmin-cn-tokens.json"
WEATHER_CACHE_DIR = PROJECT_ROOT / "data" / "weather"

# Connect 天气 temp 原始单位为华氏度（该账号实测 41°F ≈ 5.0°C，与实况一致）
F_TO_C = lambda f: round((float(f) - 32) * 5 / 9, 1) if f is not None else None

WEATHER_COLUMNS = [
    "weather_temp_c", "weather_apparent_temp_c", "weather_humidity",
    "weather_wind_speed", "weather_desc", "weather_station", "weather_issue_time",
]


def _load_credentials() -> tuple[str, str]:
    creds = dict(
        l.split("=", 1)
        for l in CRED_PATH.read_text().splitlines()
        if "=" in l and not l.strip().startswith("#")
    )
    return creds["email"].strip(), creds["password"].strip()


@lru_cache(maxsize=1)
def _get_client():
    """登录并缓存客户端（进程内复用）。"""
    from garminconnect import Garmin

    email, password = _load_credentials()
    gc = Garmin(email, password, is_cn=True, return_on_mfa=True)
    status, _ = gc.login(tokenstore=str(TOKENSTORE))
    if status == "needs_mfa":
        raise RuntimeError(
            "Garmin CN token 失效且需 MFA；请重新运行 "
            ".runtime/garmin_cn_login.py 完成验证后再取天气"
        )
    return gc


def fetch_activity_weather(activity_id) -> Optional[dict]:
    """取单场活动天气，返回标准化 dict；无天气数据（如室内）返回 None。

    返回字段：weather_temp_c / weather_apparent_temp_c / weather_humidity /
    weather_wind_speed（原始单位）/ weather_desc / weather_station / weather_issue_time
    """
    aid = str(int(activity_id))
    cache = WEATHER_CACHE_DIR / f"{aid}.json"
    WEATHER_CACHE_DIR.mkdir(parents=True, exist_ok=True)

    raw = None
    if cache.exists():
        raw = json.loads(cache.read_text())
    else:
        gc = _get_client()
        try:
            raw = gc.get_activity_weather(aid)
        except Exception as e:
            # 404 = 该活动无天气记录（室内等），按 None 缓存
            if "404" in str(e):
                raw = None
            else:
                raise
        cache.write_text(json.dumps({"_no_weather": True} if raw is None else raw,
                                    ensure_ascii=False))

    if not raw or raw.get("_no_weather") or raw.get("temp") is None:
        # 200 但字段全空 = Garmin 侧无该活动的天气记录（室内/供应商缺口），按无数据缓存
        if raw is not None and not raw.get("_no_weather"):
            cache.write_text(json.dumps({"_no_weather": True}, ensure_ascii=False))
        return None

    wtype = raw.get("weatherTypeDTO") or {}
    station = raw.get("weatherStationDTO") or {}
    return {
        "weather_temp_c": F_TO_C(raw.get("temp")),
        "weather_apparent_temp_c": F_TO_C(raw.get("apparentTemp")),
        "weather_humidity": raw.get("relativeHumidity"),
        "weather_wind_speed": raw.get("windSpeed"),
        "weather_desc": wtype.get("desc"),
        "weather_station": station.get("name"),
        "weather_issue_time": raw.get("issueDate"),
    }


def enrich_dataframe(df: pd.DataFrame, activity_ids=None,
                     sleep_sec: float = 0.6) -> pd.DataFrame:
    """为主表补天气列；activity_ids 限定只补这些活动，否则补所有缺天气的行。

    网络/认证失败的活动保持空值并记日志，不抛异常（天气是增强，不阻断主流程）。
    """
    df = df.copy()
    for col in WEATHER_COLUMNS:
        if col not in df.columns:
            df[col] = None

    if activity_ids is None:
        mask = df["weather_temp_c"].isna() & df["weather_issue_time"].isna()
        targets = df.loc[mask, "activity_id"].tolist()
    else:
        existing = set(df["activity_id"].astype(str))
        targets = [a for a in activity_ids if str(a) in existing]

    ok = fail = 0
    for aid in targets:
        try:
            w = fetch_activity_weather(aid)
            if w is None:
                # 无天气（室内）：标记 issue_time 为 "none" 防止重复拉取
                df.loc[df["activity_id"].astype(str) == str(aid), "weather_issue_time"] = "none"
                continue
            mask = df["activity_id"].astype(str) == str(aid)
            for k, v in w.items():
                df.loc[mask, k] = v
            ok += 1
        except Exception as e:
            logger.warning(f"活动 {aid} 天气获取失败: {e}")
            fail += 1
        time.sleep(sleep_sec)

    logger.info(f"天气回填完成: 成功 {ok}，失败 {fail}，无数据 {len(targets) - ok - fail}")
    return df
