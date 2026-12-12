# 元大期貨交易 API

使用者的期貨戶在元大期貨（2026-11-12：「我要用元大 富邦不要了」）。這裡放接元大交易 API 的程式與筆記。
**這個資料夾只有連線測試。** 會送單的只有 `autotrade` 的驗證指令 `yuanta-verify`（掛一口遠價單再刪掉，要本人在鍵盤確認；DECISIONS.md D-233、`autotrade/SPEC.md` A-009）。接真單的決定與風控見 D-222。

## 現況（2026-11-16）

| 項目 | 狀態 |
|---|---|
| 64 位元元件註冊 | 完成（`Yuanta.YuantaOrdCtrl.64`） |
| `yuanta_check.py --component-only` | 通過（元件建立成功） |
| 登入、查權益數、查未平倉 | **2026-11-16 20:58 第一次成功**（正式主機 80 埠，使用者要求下由 AI 代跑）：登入成功、憑證有讀到、期貨帳號 1 個；權益數（FA003）回「查詢完成」、未平倉（FA001）回 0 筆；已登出。沒有送任何委託 |
| 測試主機 `apitest.yuantafutures.com.tw:80` | 2026-11-12 晚上連不到；2026-11-13 21:19 再試，80 與 443 都被拒絕連線（網域查得到，是主機沒在聽）。**2026-11-16 08:57（白天）與 20:56 再測，80／443／82／442 都連不到**——不是時段問題，原因要問元大 |
| 正式主機 `api.yuantafutures.com.tw` 80／443 | 連接埠通；登入用 80 埠成功（元件實際連到的是另一個位址的 80 埠，由主機指過去）。443 埠在修好訊息迴圈之後還沒重試 |

**之前一直停在「線路連線中」，原因在我們自己的測試程式，不在元大也不在帳號**：元件靠一般的視窗訊息推進連線與登入，
原本用 comtypes 的 `PumpEvents` 等回報，它只處理 COM 自己的訊息、不派送那些訊息。2026-11-16 實測：線路其實已經連上
（看得到那支程序的 TCP 連線建立），30 秒卻沒有任何登入回報；改成完整的訊息迴圈（`PeekMessage`／`DispatchMessage`）後不到 1 秒就登入成功。
也就是說那之前帳密從來沒有送出去過。之後接元大的正式程式（autotrade A-009）一樣要自己跑訊息迴圈。

## 官方資料

- 下載頁：<https://www.yuantafutures.com.tw/ytf/easywin/api/download.html>
  （「交易API元件及說明文件」1.6.1.3，2022-08-05；另有 Python 交易範例）
- 申請：官網「線上服務」<https://www.yuantafutures.com.tw/apisigning>，登入後簽
  「API風險預告暨申請使用聲明書」，核准開通後才能用（登入後的畫面沒看過，簽署位置是推斷）。
- 客服 (02)2326-1000。元大不提供程式開發教學。
- 元件與官方文件不放進 repo，要用時從下載頁重新抓。

## 這套 API 是什麼

- Windows 專用的 ActiveX 元件（`YuantaOrd64.ocx`），要用系統管理員執行
  `C:\Yuanta\API_x64\install_YTFutOrdAP64.bat` 註冊。只能在使用者的 Windows 電腦上跑，雲端排程用不了。
- Python 透過 `comtypes` 呼叫；Python 位元數要跟元件一樣。元件要掛在一個視窗上才能建立，
  `yuanta_check.py` 用隱藏視窗＋ATL，不需要官方範例的 wxPython。
- 用歸戶身分證字號＋電子交易密碼登入，下單另需憑證。
- 只管下單與帳務；行情是另一包「國內行情API」。沒有現股下單。

| 功能 | 元件的函式 | 回報事件 |
|---|---|---|
| 登入／登出 | `SetFutOrdConnection`、`DoLogout` | `OnLogonS` |
| 國內期權下單、減量、刪單、改價 | `SendOrderF` | `OnOrdResult`、`OnOrdRptF`（委託）、`OnOrdMatF`（成交） |
| 國外期貨下單、刪單 | `RfSendOrder` | `OnRfOrdResult`、`OnRfOrdRptRF`、`OnRfOrdMatRF` |
| 查當日委託／成交 | `ReportQuery`、`DealQuery` | `OnReportQuery`、`OnDealQuery` |
| 未平倉、部位、權益數 | `UserDefinsFunc`（FA001／FA002／FA009／RA003／FA003） | `OnUserDefinsFuncResult` |

國內委託：市價、限價、一定範圍市價；ROD／IOC／FOK；新倉、平倉、當沖或自動。
商品代碼例：期貨 `TXFD9`、價差 `TXFD9/E9`、選擇權 `TXO04500E9`。

## 連線測試怎麼跑

程式與環境放在 repo 外（`C:\t\yuanta`，Python 3.12＋comtypes），在 repo 外執行。
帳密只放 `D:\project\twquant\.env`：`YUANTA_ID`、`YUANTA_PASSWORD`。

```bash
# 只檢查元件（不登入）
C:/t/yuanta/.venv/Scripts/python.exe C:/t/yuanta/yuanta_check.py --component-only
# 登入（預設測試環境）
C:/t/yuanta/.venv/Scripts/python.exe C:/t/yuanta/yuanta_check.py --env D:/project/twquant/.env
# 正式環境（只登入、查詢、登出）
C:/t/yuanta/.venv/Scripts/python.exe C:/t/yuanta/yuanta_check.py --env D:/project/twquant/.env --host api.yuantafutures.com.tw --port 443
```

登入與之後的真實送單都由使用者自己啟動。

## 陷阱與還不確定的事

- **元件預設會把往來封包寫成檔案**（文件：一般程式寫在執行檔路徑下），可能含身分證字號。
  程式登入前先 `SetLog(False)`，而且一律在 repo 外執行（富邦 SDK 的 log 曾被推上公開 repo）。
- 卡在「呼叫回傳：3 線路連線中」有兩種：連不到主機（先測連接埠）；或連接埠通、但程式沒有在跑視窗訊息迴圈（見上面「現況」）。
- 權益數查詢（FA003）的參數是照文件欄位表拼的，文件只有未平倉（FA001）的範例；2026-11-16 對正式主機查過，回「查詢完成」、欄位齊全。
- 測試環境收不收正式帳密，文件沒寫。
- 寫下單程式之前要先讓測試環境通，不拿正式帳戶試單。
- repo 的券商介面 `src/twquant/execution/broker.py` 只描述現股整張限價單，
  沒有合約月份、新平倉、市價單、改單刪單；要接元大得先擴充（另開任務）。
- 小台的價格規則九年重測全部不及格（`research/momentum_scalping`）。
  **2026-11-12 使用者決定（D-222）**：仍要把「動能順勢」接上真單，微台 1 口、全自動、要有風控；
  原本這裡寫的「不是讓那些規則自動下真單」作廢。回測事實不變。

## 元大 SPARK API（2026-12-12 開始接，還沒登入過）

元大**證券**新出的跨平台 API（.NET 8 元件＋pythonnet），文件 <https://www.yuanta.com.tw/file-repository/content/sparkapi_docs/1.%E5%89%8D%E8%A8%80/1.%E7%B0%A1%E4%BB%8B/index.html>。
**也收元大期貨帳號**：帳號種類 `F`，格式 `F` + 分公司 7+3 碼 + 帳號 7 碼（共 18 碼，例 `FF021000P001234567`），用電子交易密碼登入；期貨只能在正式環境（測試環境只給證券測試帳號，而且要登記固定 IP）。

跟上面的 ActiveX 元件比：不用註冊元件、不用跑視窗訊息迴圈；每個查詢都有 `…Sync` 版本直接回結果；
欄位都有名字（部位查詢 `GetFutStoreSummary` 回 `BS`、`Qty`）；登入就自動訂閱委託／成交回報（`RR_RealReport`）。

| 用途 | 函式 | 備註 |
|---|---|---|
| 連線／登入／登出 | `Open(enumEnvironmentMode.PROD)`、`Login(帳號, 密碼)`、`LogOut()`、`Close()`、`Dispose()` | 登入結果從 `OnResponse`（strIndex=`Login`，`MsgCode` 0001 成功）回來；沒有同步版 |
| 期貨下單／刪單／改價 | `SendFutureOrder(帳號, List[FutureOrder], 語系)` | 微台等商品用「下單代碼」（台指 `FITX`），月份 `SettlementMonth1=202612`；`FunctionCode` 00 新單、04 取消、05 改量、07 改價；`OpenOffsetKind` 0 新倉／1 平倉／2 自動；`OrderType` 1 市價／2 限價／3 範圍市價；`OrderCond` 空白 ROD／I FOK／2 IOC（照文件，要實測） |
| 未平倉 | `GetFutStoreSummary(Sync)` | 每筆有 `BS`、`Qty`（Int64）、`Commodity1`、`SettlementMonth1`、`StkCode1`（行情代碼） |
| 權益數 | `GetFutInterestStore(Sync)(帳號, "1", "TWD", 語系)` | `Equity`、`CanuseMargin`、`FloatMargin`、`GlToday` |
| 當日委託成交 | `GetOrderTradeReport(Sync)`、`GetRealReport(Sync)` | |
| 即時回報 | `OnResponse` intMark=2、strIndex=`RR_RealReport` | `RptType` 2 期貨委託／3 期貨成交；`OrderStatus` 0 委託成功、2 取消成功、8 已成交、24 失效… |
| 行情 | `SubscribeStockTick`、`SubscribeFiveTickA`、`GetStkTickDetail` | 期貨行情代碼：`TXF1`（近月）、`TXFL6`（2026/12）；PM 盤 `TXFPM1` |

**使用限制（超量會停 1 分鐘，一小時被停 10 次整個帳號的 API 會被關）**：帳務類每秒 3 次、每分鐘 600 次；交易類每秒 10 次；
登入失敗 4 秒內不能再登；已登入不能重登；一個帳號最多同時 10 條連線、每天 1,000 次登入。

### 環境（2026-12-12 裝好）

- 元件：`C:\t\yuanta_spark\sdk\YuantaSparkAPI_win-x64_Python`（官網 `YuantaSparkAPI_win-x64_Python.zip`，2026-12-03 版；含 `IO_Doc\FunctionList.xlsx` 商品代碼表）
- Python：`C:\t\yuanta_spark\.venv`（3.12＋pythonnet）；.NET 8 執行環境這台已經有（8.0.19）
- 元件建立時給 log 資料夾（`YuantaSparkAPITrader(r"C:\t\yuanta_spark\log")`）；`SetLogType(NONE)` 之後還是會寫一個檔，所以一樣在 repo 外跑

### 連線檢查 `spark_check.py`（不送單）

登入 → 查權限、未平倉、權益數、當日委託、回報 → 登出，結果去掉姓名與身分證字號後存 `C:\t\yuanta_spark\out\*.json`。
程式會拒絕在 repo 裡面執行。`.env` 要先加 `YUANTA_SPARK_ACCOUNT`（上面那個 18 碼格式；密碼沿用 `YUANTA_PASSWORD`，不同就另設 `YUANTA_SPARK_PASSWORD`）。

```bash
cd C:/t/yuanta_spark
.venv/Scripts/python.exe spark_check.py --component-only          # 2026-12-12 通過
.venv/Scripts/python.exe spark_check.py --connect-only --mode PROD   # 不登入，只看主機通不通
.venv/Scripts/python.exe spark_check.py --env D:/project/twquant/.env  # 登入由使用者啟動
```

**2026-12-12（週六）連線實測，都沒有登入：**
- 正式環境：交易主機、即時回報、國內期貨報價都連得上（沒登入所以隨即斷線）。
- 測試環境（沙盒）：元件先去 `ystest.yuanta.com.tw:443` 拿主機設定，**TCP 就連不上（逾時）**，訊息「無法取得服務主機設定檔」。
  文件說測試環境要請營業員登記固定 IP 開防火牆；這台對外有固定 IPv4（另有 IPv6，防火牆若只登記 IPv4 要確認程式走 IPv4），還沒確認營業員登記了沒有，也不排除週末沒開。
- **沙盒只給證券測試帳號**（文件：「測試環境僅提供證券測試帳號登入」，公開的測試帳號是證券 `S` 帳號）→ 自動交易程式下的是微台期貨，沙盒裡下不了期貨單，除非營業員另外給期貨測試帳號。

下一步：拿這份 JSON 的真實格式寫交易程式的 SPARK 券商（下單、回報、部位），測試用真實格式當樣本；舊的 ActiveX 接法先留著，換之前照 D-240 的規矩先跑模擬、再有人看著的 1 口。

## 行情 API（2026-11-12 讀官方文件，還沒裝、還沒跑）

來源：下載頁的「國內行情API元件及說明文件」2.1.2.7（裡面的元件是 `YuantaQuote_v2.1.2.9.ocx`）與「Python行情範例」。

- **要另外申請**：請營業員加開「行情API」；沒註明的話只會開交易 API。
- **32 位元**元件，裝在 `C:\Yuanta\QAPI`，系統管理員執行 `install_ytocx.bat`；官方範例是 Python 3.9 32 位元＋comtypes。
  交易元件目前註冊的是 64 位元 → 行情與下單要嘛分兩支程式，要嘛交易也改裝 32 位元（T-474 決定）。
- 主機 `apiquote.yuantafutures.com.tw`；日盤 80 或 443，夜盤 82 或 442。用身分證字號＋密碼登入（`SetMktLogon`）。
- 訂閱 `AddMktReg(商品代碼, 模式)`；商品代碼「與 EASYWIN 期貨報價代碼相同」，**微台的代碼文件沒寫**，要實測。
- 回呼：`OnGetMktAll`（最新成交＋五檔＋總量）；範例程式另有 `OnGetTickData`（逐筆：流水號、時間、當下買賣價、成交價量、總量），
  PDF 沒寫這個事件，參數意義要實測。
- 費用、連線數上限、能不能轉傳，文件都沒寫，要問營業員。

## 下單的限制（影響風控）

- 國內期貨委託種類只有市價、限價、一定範圍市價（M／L／P），條件 ROD／IOC／FOK。
  **沒有停損單**（停損、停損限價只有國外期貨有）→ 停損只能由程式盯價，見 D-222 的看門程式。
- ~~測試環境沒通之前不寫對正式帳戶送單的程式。~~ 2026-12-03 使用者改掉（D-233）：測試主機一直連不到，第一筆委託直接在正式帳戶驗，但只准是驗證指令那一種。
- 元件就算 `SetLog(False)`，還是會在執行的資料夾寫一個小的 `YuantaApiLog.<日期>.log`（2026-12-03 看過兩個，沒有身分證字號）——所以一律在 repo 外跑。

## 獨立的程式交易系統（D-222 修訂，2026-11-12）

使用者要一套**獨立且完整**的程式交易系統，不跟線上的 twquant 放一起；模擬結果可以倒進 twquant 的網站。
放哪裡（新 repo 或本 repo 的獨立資料夾）還沒定。這個資料夾只留連線測試與筆記。
