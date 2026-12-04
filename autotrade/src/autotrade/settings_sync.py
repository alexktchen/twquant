"""交易設定同步到網站（A-027）：指令中繼把交易設定檔的重點送上雲端，網站與桌面程式看到的是同一份。

桌面程式直接讀電腦上的設定檔；網站讀這裡送上去的那一列。設定檔一變（桌面程式按了「儲存」、換了商品）中繼程式下一輪就送。
**只送給網站看，網站不能改設定。** 送的是重點（商品、風控上限、時段），不送金鑰、路徑。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from autotrade.config import Config, ConfigError, load_config
from autotrade.model import require_taipei

SCHEMA = 1
# 一種模式（模擬／真單）一列。跟網站 web/functions/_lib/autotrade_settings.ts 的 SETTINGS_DDL 一字不差。
SETTINGS_DDL: tuple[str, ...] = (
    "CREATE SCHEMA IF NOT EXISTS web",
    "CREATE TABLE IF NOT EXISTS web.autotrade_settings (mode text PRIMARY KEY "
    "CHECK (mode IN ('sim', 'live')), payload jsonb NOT NULL, updated_at timestamptz NOT NULL)",
    "ALTER TABLE web.autotrade_settings ENABLE ROW LEVEL SECURITY",
)
SETTINGS_UPSERT = (
    "INSERT INTO web.autotrade_settings (mode, payload, updated_at) VALUES (%s, %s, %s) "
    "ON CONFLICT (mode) DO UPDATE SET payload = EXCLUDED.payload, updated_at = EXCLUDED.updated_at"
)


def summary(cfg: Config) -> dict[str, Any]:
    """設定檔的重點（給人看的那幾項）。"""
    risk, contract = cfg.risk, cfg.contract
    return {
        "symbol": contract.symbol,
        "point_value": contract.point_value,
        "daily_loss_limit_twd": risk.daily_loss_limit_twd,
        "position_stop_loss_twd": risk.position_stop_loss_twd,
        "max_position": risk.max_position,
        "max_entries_per_day": risk.max_entries_per_day,
        "entry_start": risk.entry_start.isoformat(),
        "entry_end": risk.entry_end.isoformat(),
        "force_flat_time": risk.force_flat_time.isoformat(),
        "max_orders_per_minute": risk.max_orders_per_minute,
        "send_orders": cfg.yuanta is not None and not cfg.yuanta.dry_run,
    }


def settings_row(path: Path, mode: str, now: datetime) -> tuple[str, str, str]:
    """讀設定檔 → 資料表的一列（模式、內容、更新時間）。讀不進來也送一列，寫明原因（網站才知道設定壞了）。"""
    now = require_taipei(now, "settings_row 的 now")
    try:
        body: dict[str, Any] = {"ok": True, "error": None, **summary(load_config(path))}
    except (ConfigError, OSError, ValueError) as exc:
        body = {"ok": False, "error": str(exc)}
    payload = {
        "schema": SCHEMA,
        "mode": mode,
        "file": path.name,
        "updated_at": now.isoformat(),
        **body,
    }
    return mode, json.dumps(payload, ensure_ascii=False), now.isoformat()
