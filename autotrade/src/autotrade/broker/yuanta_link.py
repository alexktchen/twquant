"""元大下單元件的連線層（A-009 第二段）：把 Windows 的 ActiveX 元件包成一般的 Python 物件。

這一支只管「跟元件講話」：登入、把一筆組好的委託交給元件、查詢、把元件丟回來的事件照順序收好。
要送什麼、送不送，是呼叫的人決定的——現在只有驗證指令（`yuanta_verify`）會叫 `send`，自動交易還不會。

元件靠一般的視窗訊息推進連線與登入，所以等任何東西都要自己跑完整的訊息迴圈（`pump_messages`；
2026-11-16 實測，見 research/yuanta/README.md）。comtypes 只在真的要開元件時才 import，
所以沒裝 comtypes 的環境照樣能 import 這一支、跑測試（測試用假的元件）。
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from autotrade.broker.yuanta import Account, SendFields, SendResult, parse_send_result

PROGID = "Yuanta.YuantaOrdCtrl.64"  # 64 位元的下單元件（C:\Yuanta\API_x64，要用系統管理員註冊）
FUTURES_MARKET = "2"  # 登入回來的帳號清單裡，市場別 2 是期貨
LOGON_OK = 2
LOGON_FAILED = frozenset({4, 5})  # 無效憑證、密碼錯誤；另外所有負值也是失敗
# 說明文件「連線狀況 TLinkStatus」
LINK_STATUS = {
    -102: "無 API 權限（還沒核准開通）",
    -101: "登入結果訊息有誤",
    -100: "無法執行登入作業",
    -10: "帳號錯誤：此帳號沒有設定 MKTT",
    -9: "作業代號錯誤",
    -8: "參數錯誤：Cflg",
    -7: "參數錯誤：Kind",
    -6: "參數錯誤：Stus",
    -5: "參數錯誤：Func",
    -4: "帳號錯誤",
    -3: "參數錯誤",
    -2: "網路連線失敗",
    -1: "網路連線中斷",
    0: "未進行連線",
    1: "線路已連上",
    2: "登入成功",
    3: "線路連線中",
    4: "無效憑證",
    5: "密碼錯誤",
    100: "連線訊息傳送中",
    201: "線路已連線，正在載入設定",
    202: "線路已連線，登入訊息已送出",
}
# 查詢的參數（文件「國內期權手動委託回報查詢」「一般通用查詢」）
QUERY_FUTURES_OPTIONS = "F"
STATUS_ALL, STATUS_WORKING = "0", "1"  # 委託狀態：全部、未成交
KIND_ALL = "*"
SCOPE_CANCELLABLE, SCOPE_TODAY = "0", "1"  # 可刪減的、當日全部
OPEN_POSITION = "FA001"  # 未平倉查詢
EQUITY = "FA003"  # 權益數查詢
PM_REMOVE = 0x0001
QS_ALLINPUT = 0x04FF
PUMP_WAIT_MS = 50


class YuantaLinkError(RuntimeError):
    """跟元大元件講話失敗：元件沒裝、連不上、登入被拒、等不到回應。"""


def status_text(status: int) -> str:
    """連線狀態代碼的白話。"""
    return f"{status} {LINK_STATUS.get(status, '（文件沒列的代碼）')}"


class Control(Protocol):
    """用到的元件函式（名稱是元大定的）。"""

    def SetLog(self, enable: int) -> Any:
        """要不要把往來封包寫成檔案。"""
        ...

    def SetFutOrdConnection(self, user_id: str, password: str, host: str, port: str) -> int:
        """連線並登入。"""
        ...

    def SendOrderF(self, *fields: str) -> str:
        """國內期權的下單、刪單、改單。"""
        ...

    def ReportQuery(
        self, func: str, bhno: str, acno: str, suba: str, stus: str, kind: str, cflg: str
    ) -> int:
        """查委託。"""
        ...

    def UserDefinsFunc(self, params: str, work_id: str) -> int:
        """一般通用查詢（未平倉、權益數）。"""
        ...

    def DoLogout(self) -> Any:
        """登出。"""
        ...


@dataclass(frozen=True)
class Logon:
    """一筆登入回報。"""

    status: int
    accounts: tuple[Account, ...]  # 只留期貨帳號
    has_cert: bool  # 有沒有帶憑證序號（下單要憑證）
    cert_status: str

    @property
    def finished(self) -> bool:
        """登入有結果了（成功或失敗），不是還在半路。"""
        return self.status == LOGON_OK or self.status < 0 or self.status in LOGON_FAILED


def parse_accounts(acc_list: str) -> tuple[Account, ...]:
    """帳號清單「市場別-分公司-帳號-子帳-姓名;…」裡的期貨帳號。姓名不留。"""
    accounts = []
    for item in acc_list.split(";"):
        parts = [part.strip() for part in item.split("-")]
        if len(parts) >= 4 and parts[0] == FUTURES_MARKET:
            accounts.append(Account(parts[1], parts[2], parts[3]))
    return tuple(accounts)


def _text(value: object) -> str:
    return "" if value is None else str(value)


@dataclass
class Inbox:
    """元件丟回來的事件，照到的順序放。事件名稱是元大定的，comtypes 照名字找函式。"""

    logons: list[Logon] = field(default_factory=list)
    reports: list[tuple[str, ...]] = field(default_factory=list)  # 委託回報，一筆 32 欄
    deals: list[tuple[str, ...]] = field(default_factory=list)  # 成交回報，一筆 20 欄
    results: list[tuple[str, str]] = field(default_factory=list)  # 送單後的結果事件（編號、內容）
    order_queries: list[tuple[int, str]] = field(default_factory=list)  # 委託查詢（筆數、內容）
    queries: dict[str, tuple[int, str]] = field(default_factory=dict)  # 通用查詢：代號 → 結果

    def OnLogonS(self, this: object, status: int, acc_list: str, casq: str, cast: str) -> None:
        """登入回報。"""
        self.logons.append(
            Logon(int(status), parse_accounts(_text(acc_list)), bool(_text(casq)), _text(cast))
        )

    def OnOrdRptF(self, this: object, *values: object) -> None:
        """委託主動回報。"""
        self.reports.append(tuple(_text(value) for value in values))

    def OnOrdMatF(self, this: object, *values: object) -> None:
        """成交主動回報。"""
        self.deals.append(tuple(_text(value) for value in values))

    def OnOrdResult(self, this: object, result_id: object, result: object) -> None:
        """送單後的結果事件。"""
        self.results.append((_text(result_id), _text(result)))

    def OnReportQuery(self, this: object, row_count: int, results: object) -> None:
        """委託查詢的結果。"""
        self.order_queries.append((int(row_count), _text(results)))

    def OnUserDefinsFuncResult(
        self, this: object, row_count: int, results: object, work_id: object
    ) -> None:
        """通用查詢的結果。"""
        self.queries[_text(work_id)] = (int(row_count), _text(results))


Pump = Callable[[Callable[[], bool], float], bool]


class YuantaLink:
    """一條跟元大下單元件的連線。pump(done, 秒數)＝處理視窗訊息直到 done() 為真或逾時。"""

    def __init__(self, control: Control, inbox: Inbox, pump: Pump) -> None:
        self._control, self.inbox, self._pump = control, inbox, pump
        self._queries = 0
        # 元件預設會把往來封包寫成檔案（可能含身分證字號），一建立就關掉。
        control.SetLog(0)

    def wait(self, done: Callable[[], bool], timeout_s: float) -> bool:
        """等到 done() 為真；逾時回 False。等的時候元件的事件才進得來。"""
        return self._pump(done, timeout_s)

    def logon(self, user_id: str, password: str, host: str, port: str, timeout_s: float) -> Logon:
        """連線並登入，回傳登入結果；連不上、被拒絕、逾時都 raise（訊息裡不會有帳號密碼）。"""
        seen = len(self.inbox.logons)
        ret = int(self._control.SetFutOrdConnection(user_id, password, host, port))
        if ret < 0:
            raise YuantaLinkError(f"連線 {host}:{port} 失敗：{status_text(ret)}")

        def finished() -> bool:
            return any(logon.finished for logon in self.inbox.logons[seen:])

        if not self.wait(finished, timeout_s):
            last = self.inbox.logons[-1].status if len(self.inbox.logons) > seen else ret
            raise YuantaLinkError(
                f"{timeout_s:.0f} 秒內沒有等到登入結果（最後狀態：{status_text(last)}）。"
                f"多半是連不到 {host}:{port}"
            )
        logon = next(item for item in self.inbox.logons[seen:] if item.finished)
        if logon.status != LOGON_OK:
            raise YuantaLinkError(f"登入失敗：{status_text(logon.status)}")
        return logon

    def send(self, fields: SendFields) -> SendResult:
        """把一筆組好的委託（或刪單）交給元件。**這一行就是真的送出去。**"""
        return parse_send_result(_text(self._control.SendOrderF(*fields.args())))

    def orders(
        self, account: Account, status: str, scope: str, timeout_s: float
    ) -> tuple[int, str]:
        """查委託（期貨與選擇權）：回傳（筆數、元大給的原文）。"""
        seen = len(self.inbox.order_queries)
        ret = int(
            self._control.ReportQuery(
                QUERY_FUTURES_OPTIONS,
                account.branch,
                account.number,
                account.sub,
                status,
                KIND_ALL,
                scope,
            )
        )
        if ret < 0:
            raise YuantaLinkError(f"委託查詢送不出去：{status_text(ret)}")
        if not self.wait(lambda: len(self.inbox.order_queries) > seen, timeout_s):
            raise YuantaLinkError(f"委託查詢 {timeout_s:.0f} 秒內沒有回應")
        return self.inbox.order_queries[seen]

    def _query(self, func: str, params: str, timeout_s: float) -> tuple[int, str]:
        """一般通用查詢：送出、等結果。"""
        self._queries += 1
        work_id = f"{func}-{self._queries}"
        ret = int(self._control.UserDefinsFunc(f"Func={func}|{params}", work_id))
        if ret < 0:
            raise YuantaLinkError(f"{func} 查詢送不出去：{status_text(ret)}")
        if not self.wait(lambda: work_id in self.inbox.queries, timeout_s):
            raise YuantaLinkError(f"{func} 查詢 {timeout_s:.0f} 秒內沒有回應")
        return self.inbox.queries[work_id]

    def equity(self, account: Account, timeout_s: float) -> tuple[int, str]:
        """查權益數（台幣基幣）：回傳（筆數、元大給的原文）。"""
        params = (
            f"bhno={account.branch}|acno={account.number}|suba={account.sub}|type=1|currency=TWD"
        )
        return self._query(EQUITY, params, timeout_s)

    def open_position(self, account: Account, timeout_s: float) -> tuple[int, str]:
        """查未平倉（合計）：回傳（筆數、元大給的原文）。"""
        params = f"bhno={account.branch}|acno={account.number}|suba={account.sub}|kind=A|FC=N"
        return self._query(OPEN_POSITION, params, timeout_s)

    def logout(self) -> None:
        """登出。"""
        self._control.DoLogout()


def pump_messages(done: Callable[[], bool], timeout_s: float) -> bool:
    """跑完整的視窗訊息迴圈，直到 done() 為真或逾時。

    comtypes 的 PumpEvents 只處理 COM 自己的訊息，不派送元件用來推進連線的那些：
    線路其實連上了，元件卻永遠停在「線路連線中」。
    """
    if sys.platform != "win32":
        raise YuantaLinkError("元大的元件只能在 Windows 上跑")
    import ctypes
    from ctypes import POINTER, byref, wintypes

    user32 = ctypes.windll.user32
    user32.PeekMessageW.argtypes = [
        POINTER(wintypes.MSG),
        wintypes.HWND,
        wintypes.UINT,
        wintypes.UINT,
        wintypes.UINT,
    ]
    user32.PeekMessageW.restype = wintypes.BOOL
    user32.TranslateMessage.argtypes = [POINTER(wintypes.MSG)]
    user32.DispatchMessageW.argtypes = [POINTER(wintypes.MSG)]
    user32.MsgWaitForMultipleObjects.argtypes = [
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    msg = wintypes.MSG()
    deadline = time.monotonic() + timeout_s
    while True:
        # 先把已經到的訊息處理完再看 done()：timeout 0 也會處理一輪（交易程式每筆行情來時就是這樣用）
        while user32.PeekMessageW(byref(msg), None, 0, 0, PM_REMOVE):
            user32.TranslateMessage(byref(msg))
            user32.DispatchMessageW(byref(msg))
        if done():
            return True
        if time.monotonic() >= deadline:
            return False
        user32.MsgWaitForMultipleObjects(0, None, False, PUMP_WAIT_MS, QS_ALLINPUT)


@dataclass
class OpenedLink:
    """開好的連線，連同一定要留著的那幾樣東西（放掉了事件就收不到）。"""

    link: YuantaLink
    keep: tuple[object, ...]


def host_control(progid: str, install_hint: str, events: object) -> tuple[Any, tuple[object, ...]]:
    """在一個看不見的視窗裡建立一個元大的 ActiveX 元件並接上事件；回傳（元件、一定要留著的那幾樣東西）。

    元大的元件（下單、行情）都要掛在視窗上才會動，也都要靠完整的視窗訊息迴圈推進（pump_messages）。
    """
    if sys.platform != "win32":
        raise YuantaLinkError("元大的元件只能在 Windows 上跑")
    import ctypes
    from ctypes import POINTER, byref, wintypes

    try:
        import comtypes
        from comtypes import GUID, IUnknown
        from comtypes.client import GetBestInterface, GetEvents
    except ImportError as exc:
        raise YuantaLinkError("這個 Python 環境沒有 comtypes（pip install comtypes）") from exc

    comtypes.CoInitialize()
    try:
        GUID.from_progid(progid)
    except OSError as exc:
        raise YuantaLinkError(f"找不到元件 {progid}。{install_hint}") from exc
    user32 = ctypes.windll.user32
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        wintypes.LPVOID,
    ]
    hwnd = user32.CreateWindowExW(0, "STATIC", "autotrade", 0, 0, 0, 0, 0, None, None, None, None)
    if not hwnd:
        raise YuantaLinkError("建立隱藏視窗失敗")
    atl = ctypes.windll.atl
    atl.AtlAxWinInit()
    atl.AtlAxCreateControlEx.restype = ctypes.HRESULT
    atl.AtlAxCreateControlEx.argtypes = [
        wintypes.LPCWSTR,
        wintypes.HWND,
        ctypes.c_void_p,
        POINTER(POINTER(IUnknown)),
        POINTER(POINTER(IUnknown)),
        POINTER(GUID),
        POINTER(IUnknown),
    ]
    container = POINTER(IUnknown)()
    control = POINTER(IUnknown)()
    try:
        atl.AtlAxCreateControlEx(
            progid, hwnd, None, byref(container), byref(control), byref(GUID()), POINTER(IUnknown)()
        )
    except OSError as exc:
        raise YuantaLinkError(f"元件建立失敗：{exc}") from exc
    if not control:
        raise YuantaLinkError("元件建立失敗：沒有拿到元件")
    ctrl = GetBestInterface(control)
    connection = GetEvents(ctrl, events)
    return ctrl, (connection, container, control)


def open_link() -> OpenedLink:
    """在一個看不見的視窗裡建立元大下單元件並接上事件。只建立，不連線、不登入。"""
    inbox = Inbox()
    ord_ctrl, keep = host_control(
        PROGID, "請用系統管理員執行 C:\\Yuanta\\API_x64\\install_YTFutOrdAP64.bat", inbox
    )
    return OpenedLink(YuantaLink(ord_ctrl, inbox, pump_messages), keep)
