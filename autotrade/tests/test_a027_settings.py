"""A-027：交易設定同步到網站。全部用假的資料庫，不連網。"""

from __future__ import annotations

import json
import os
import shutil
from datetime import datetime
from pathlib import Path

from autotrade.model import TAIPEI
from autotrade.relay import Relay
from autotrade.settings_sync import settings_row
from test_a011_relay import FakeDb
from test_a014_runner import CONFIG_PATH

NOW = datetime(2026, 12, 4, 8, 40, tzinfo=TAIPEI)
LIVE_PATH = CONFIG_PATH.parent / "tmf_live.toml"


class FakeSettings:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str]] = []

    def ensure_settings(self) -> None:
        pass

    def push_settings(self, row: tuple[str, str, str]) -> None:
        self.rows.append(row)


def test_ac1_the_row_carries_the_numbers_people_set() -> None:
    mode, payload, updated = settings_row(CONFIG_PATH, "sim", NOW)
    body = json.loads(payload)
    assert (mode, updated) == ("sim", NOW.isoformat())
    assert body["ok"] and body["symbol"] == "TMF" and body["file"] == "tmf_sim.toml"
    assert body["daily_loss_limit_twd"] == 5000.0 and body["position_stop_loss_twd"] == 3000.0
    assert body["entry_start"] == "08:45:00" and body["send_orders"] is False
    assert "env" not in payload and str(CONFIG_PATH.parent) not in payload  # 不送路徑、金鑰


def test_ac1_a_file_that_does_not_load_is_sent_with_the_reason(tmp_path: Path) -> None:
    broken = tmp_path / "broken.toml"
    broken.write_text(
        CONFIG_PATH.read_text(encoding="utf-8").replace('mode = "sim"', 'mode = "x"'), "utf-8"
    )
    _, payload, _ = settings_row(broken, "sim", NOW)
    body = json.loads(payload)
    assert not body["ok"] and "mode" in body["error"]
    live = json.loads(settings_row(LIVE_PATH, "live", NOW)[1])
    assert live["ok"] and live["send_orders"] is True  # 真單設定檔：會真的送單


def test_ac2_the_relay_sends_it_when_the_file_changes(tmp_path: Path) -> None:
    config = tmp_path / "tmf_sim.toml"
    shutil.copyfile(CONFIG_PATH, config)
    sink = FakeSettings()
    relay = Relay(FakeDb(), "sim", tmp_path, 2.0, settings=config, settings_db=sink)
    assert relay.step(NOW).settings_pushed and len(sink.rows) == 1
    assert not relay.step(NOW).settings_pushed  # 沒變不再送
    text = config.read_text(encoding="utf-8").replace(
        "daily_loss_limit_twd = 5000.0", "daily_loss_limit_twd = 5001.0"
    )
    config.write_text(text, encoding="utf-8")
    stat = config.stat()
    os.utime(config, (stat.st_atime, stat.st_mtime + 5))
    assert relay.step(NOW).settings_pushed
    assert json.loads(sink.rows[-1][1])["daily_loss_limit_twd"] == 5001.0
