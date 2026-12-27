"""元大 SPARK API 連線檢查：登入 → 查期貨部位、權益數、權限、當日委託 → 登出。**不送任何委託。**

這支只為了看清楚元大實際回什麼，好讓交易程式照真實格式寫（2026-12-09 的事故就是讀錯欄位名）。
查到的內容去掉姓名、身分證字號後存成 JSON，放在 repo 外的 --out 資料夾。

元件與環境放 repo 外（預設 C:\\t\\yuanta_spark），也要在 repo 外執行：元件會在 log 資料夾寫往來紀錄。

    C:/t/yuanta_spark/.venv/Scripts/python.exe C:/t/yuanta_spark/spark_check.py --component-only
    C:/t/yuanta_spark/.venv/Scripts/python.exe C:/t/yuanta_spark/spark_check.py --env D:/project/twquant/.env

.env 要有 YUANTA_SPARK_ACCOUNT（期貨：F + 分公司 7+3 碼 + 帳號 7 碼，共 18 碼，例 FF021000P001234567）；
密碼讀 YUANTA_SPARK_PASSWORD，沒有就用 YUANTA_PASSWORD（電子交易密碼）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

DEFAULT_HOME = Path(r"C:\t\yuanta_spark")
DEFAULT_SDK = DEFAULT_HOME / "sdk" / "YuantaSparkAPI_win-x64_Python"
LOGIN_OK = ("0001", "00001")
HIDDEN = {"Name", "InvestorID", "StkCName"}  # 不落地：姓名、身分證字號
MAX_DEPTH = 6


def read_env(path: Path) -> dict[str, str]:
    """讀 KEY=VALUE 格式的 .env（不認引號以外的語法）。"""
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        out[key.strip()] = value.strip().strip('"').strip("'")
    return out


def mask(account: str) -> str:
    """帳號只留頭 2 碼與尾 3 碼。"""
    return (
        account[:2] + "*" * max(len(account) - 5, 0) + account[-3:]
        if len(account) > 5
        else "*" * len(account)
    )


def load_sdk(sdk: Path) -> Any:
    """用 pythonnet 載入 .NET 8 的 YuantaSparkAPI.dll，回傳 YuantaOneAPI 模組。"""
    if not (sdk / "YuantaSparkAPI.dll").exists():
        raise SystemExit(f"找不到 {sdk / 'YuantaSparkAPI.dll'}；--sdk 要指到解壓後的元件資料夾")
    from pythonnet import load

    load("coreclr")
    import clr

    sys.path.append(str(sdk))
    os.add_dll_directory(str(sdk))
    clr.AddReference("YuantaSparkAPI")
    import YuantaOneAPI

    return YuantaOneAPI


def to_plain(value: Any, depth: int = 0) -> Any:
    """把 .NET 物件（欄位、List、結構）轉成可存 JSON 的 dict/list，拿掉姓名與身分證字號。"""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if depth > MAX_DEPTH:
        return str(value)
    import System

    if isinstance(value, System.Enum):
        return f"{value}={int(value)}"
    if isinstance(value, System.Collections.IEnumerable) and not isinstance(value, System.String):
        return [to_plain(item, depth + 1) for item in value]
    fields = value.GetType().GetFields()
    if len(fields) == 0:
        return str(value)
    out: dict[str, Any] = {}
    for f in fields:
        if f.Name in HIDDEN:
            out[f.Name] = "<hidden>"
            continue
        out[f.Name] = to_plain(f.GetValue(value), depth + 1)
    return out


def sync_result(name: str, resp: Any) -> dict[str, Any]:
    """*Sync 方法回傳的 OnResponse<T> 轉成 dict。"""
    return {
        "call": name,
        "Success": bool(resp.Success),
        "intMark": int(resp.intMark),
        "dwIndex": int(resp.dwIndex),
        "strIndex": str(resp.strIndex),
        "ErrorMessage": str(resp.ErrorMessage) if resp.ErrorMessage is not None else None,
        "objValue": to_plain(resp.objValue),
    }


def connect_only(api: Any, trader: Any, mode_name: str, wait_s: float) -> int:
    """Open 之後等系統回應（mark 0：1=Connect、2=Disconnect、3=網路異常、5=尚未連線），不登入。"""
    seen: list[tuple[int, str]] = []
    connected = threading.Event()

    def on_response(int_mark: int, dw_index: int, str_index: str, handle: Any, value: Any) -> None:
        seen.append((int(dw_index), str(value)))
        print(f"[系統] mark={int(int_mark)} index={int(dw_index)} {value}")
        if int(int_mark) == 0 and int(dw_index) == 1:
            connected.set()

    trader.OnResponse += api.OnResponseEventHandler(on_response)
    print(f"連線 {mode_name}（不登入）")
    try:
        trader.Open(getattr(api.enumEnvironmentMode, mode_name))
        ok = connected.wait(wait_s)
    finally:
        trader.Close()
        trader.Dispose()
    print("主機連得上" if ok else f"{wait_s:.0f} 秒內沒有連線成功的回應：{seen}")
    return 0 if ok else 4


def main() -> int:
    """登入、查詢、登出；不送單。"""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--sdk", type=Path, default=DEFAULT_SDK)
    ap.add_argument("--env", type=Path, help="含 YUANTA_SPARK_ACCOUNT 的 .env")
    ap.add_argument("--mode", choices=["PROD", "UAT"], default="PROD")
    ap.add_argument("--out", type=Path, default=DEFAULT_HOME / "out")
    ap.add_argument("--log-dir", type=Path, default=DEFAULT_HOME / "log")
    ap.add_argument("--wait", type=float, default=15.0, help="登入最多等幾秒")
    ap.add_argument("--component-only", action="store_true", help="只載入元件、建物件，不連線")
    ap.add_argument(
        "--connect-only", action="store_true", help="只開連線看主機通不通（不登入、不用帳密）"
    )
    args = ap.parse_args()

    here = Path.cwd().resolve()
    if (here / ".git").exists() or any((p / ".git").exists() for p in here.parents):
        raise SystemExit(f"請在 repo 外執行（現在在 {here}）：元件會寫往來紀錄檔")

    api = load_sdk(args.sdk)
    args.log_dir.mkdir(parents=True, exist_ok=True)
    trader = api.YuantaSparkAPITrader(str(args.log_dir))
    trader.SetLogType(api.enumLogType.NONE)
    print("元件載入成功、物件建立成功")
    if args.component_only:
        trader.Dispose()
        return 0
    if args.connect_only:
        return connect_only(api, trader, args.mode, args.wait)

    if args.env is None:
        raise SystemExit("要登入請給 --env")
    env = read_env(args.env)
    account = env.get("YUANTA_SPARK_ACCOUNT", "")
    password = env.get("YUANTA_SPARK_PASSWORD") or env.get("YUANTA_PASSWORD", "")
    if not account or not password:
        raise SystemExit(
            ".env 缺 YUANTA_SPARK_ACCOUNT 或密碼（YUANTA_SPARK_PASSWORD／YUANTA_PASSWORD）"
        )

    events: list[dict[str, Any]] = []
    login_done = threading.Event()
    login: dict[str, Any] = {}

    def on_response(int_mark: int, dw_index: int, str_index: str, handle: Any, value: Any) -> None:
        try:
            row = {
                "at": datetime.now().isoformat(timespec="milliseconds"),
                "intMark": int(int_mark),
                "dwIndex": int(dw_index),
                "strIndex": str(str_index) if str_index is not None else None,
                "objValue": to_plain(value) if int_mark != 0 else str(value),
            }
        except Exception as exc:  # noqa: BLE001 — 回呼裡丟例外會被元件吞掉，所以記下來
            row = {"intMark": int(int_mark), "decode_error": repr(exc)}
        events.append(row)
        print(
            f"[回應] mark={row.get('intMark')} index={row.get('dwIndex')} 功能={row.get('strIndex')}"
        )
        if row.get("strIndex") == "Login":
            login.update(row)
            login_done.set()

    trader.OnResponse += api.OnResponseEventHandler(on_response)
    mode = getattr(api.enumEnvironmentMode, args.mode)
    report: dict[str, Any] = {
        "mode": args.mode,
        "account": mask(account),
        "started": datetime.now().isoformat(),
    }
    try:
        trader.Open(mode)
        time.sleep(1.0)
        print(f"登入 {mask(account)}（{args.mode}）")
        trader.Login(account, password)
        if not login_done.wait(args.wait):
            report["login"] = "逾時沒有登入回應"
            print(report["login"])
            return 2
        status = (login.get("objValue") or {}).get("LoginStatus") or {}
        report["login"] = status
        print(f"登入結果：{status.get('MsgCode')} {status.get('MsgContent')}")
        if status.get("MsgCode") not in LOGIN_OK:
            return 3

        lang = api.enumLangType.UTF8
        queries = [
            ("GetUserPermission", lambda: trader.GetUserPermissionSync(account, lang)),
            ("GetFutStoreSummary", lambda: trader.GetFutStoreSummarySync(account, lang)),
            (
                "GetFutInterestStore",
                lambda: trader.GetFutInterestStoreSync(account, "1", "TWD", lang),
            ),
            ("GetOrderTradeReport", lambda: trader.GetOrderTradeReportSync(False, account, lang)),
            ("GetRealReport", lambda: trader.GetRealReportSync(account, lang)),
        ]
        report["queries"] = []
        for name, call in queries:
            time.sleep(1.0)  # 帳務類每秒最多 3 次；超量會被停用，寧可慢
            try:
                result = sync_result(name, call())
            except Exception as exc:  # noqa: BLE001 — 一項查詢失敗照樣記下來、繼續查下一項
                result = {"call": name, "exception": repr(exc)}
            report["queries"].append(result)
            print(
                f"{name}: Success={result.get('Success')} {result.get('ErrorMessage') or result.get('exception') or ''}"
            )
    finally:
        try:
            trader.LogOut()
            time.sleep(1.0)
        finally:
            trader.Close()
            trader.Dispose()
        report["events"] = events
        args.out.mkdir(parents=True, exist_ok=True)
        path = args.out / f"spark_check_{datetime.now():%Y%m%d_%H%M%S}.json"
        path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )
        print(f"已登出；結果存在 {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
