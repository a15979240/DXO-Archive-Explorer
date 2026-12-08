# DXO Archive Explorer

以 **FastAPI + Watchdog + asyncio** 建置的遠端影像自動化降噪與 Web 歸檔瀏覽系統。支援外拍 RAW 檔自動監測、批次呼叫 DxO PureRAW 降噪、自動縮圖與 AVIF 動態壓縮、民國日期分類瀏覽（含外部 AI 自動套用 Sony 風格檔後的 LUT 儲存區瀏覽），以及整合 Discord Webhook 快速分發照片。

適合攝影師在外拍攝時，臨時將高 ISO 照片回傳家中電腦完成降噪並即時分享，大幅節省回家後的重複作業流程。

## 1. 核心特色與系統能力

* **非同步端到端自動化管線**：結合 `Watchdog` 目錄監看、`asyncio.Queue` 動態批次蒐集與超時觸發，並將縮圖生成、AVIF 壓縮與檔案歸檔拆分為獨立背景 Worker，不阻塞 Web 服務。

* **WebDAV 檔案就緒三重驗證**：針對外拍慢速網路同步情境，實作「檔案大小／修改時間靜止觀察」＋「OS 讀寫鎖定測試」＋「`rawpy` 實體解碼驗證」，並具備連續停滯熔斷機制，防止 DxO 讀取半殘檔或無限卡死。

* **AVIF 動態品質二分搜尋**：在不降低解析度的前提下，針對目標檔案大小上限（對應 Discord 上傳限制）透過二分搜尋自動逼近最佳壓縮品質，大幅減少重複編碼次數。

* **四層 EXIF / XMP / RAW 備援解析與批次快取**：依序透過 Pillow → `exifread` → XMP 內嵌區塊 → 原始 RAW 檔反查拍攝參數，並以檔案簽名（`size + mtime_ns`）與原子寫入快取減少磁碟 I/O。

* **即時介面與非同步 Discord 分發**：支援民國日期分類目錄（縮圖夾、XD3 夾、LUT 夾、AVIF 夾）、Server-Sent Events（SSE）新資料夾即時推送，以及非阻塞式 Discord Webhook 圖檔發送。

* **基礎安全與測試覆蓋**：抽離機密設定至 `.env`，實作 `commonpath` 路徑穿越防禦、常數時間密碼比對（拒絕空密碼繞過）與常見掃描路徑阻擋 Middleware，並附有 `pytest` 單元與整合測試。

## 2. 使用前提與注意事項

* **作業系統限制**：因 DxO PureRAW 執行與作者本機環境因素，本系統目前僅支援 **Windows**。

* **遠端存取方案**：

  * 若要使用本系統的 Web 瀏覽與網頁上傳功能，需具備自己的 **DDNS** 或 **固定 IP**。

  * 若無法架設對外網頁，仍可搭配雲端同步方案（如 WebDAV、Google Drive、OneDrive、私有 NAS）將 RAW 檔同步至家中電腦的監看目錄，並由雲端拉回產出結果。

* **DxO PureRAW 初次設定**：由於 DxO PureRAW 未提供官方 CLI，自動化流程係透過批次傳參啟動並搭配座標點擊（`PyAutoGUI`）執行。**首次使用前請先手動跑完一次降噪流程**，以固定輸出目錄與降噪設定；另建議定期確認軟體更新，避免啟動時跳出更新視窗干擾自動化點擊。

## 3. 安裝依賴

請先確認已安裝 Python 3.10 以上版本，於專案根目錄執行：

```powershell
python -m pip install fastapi uvicorn jinja2 python-multipart watchdog pillow requests rawpy pyautogui
```

### 選用依賴（建議安裝）

* **AVIF 轉檔支援**：

```powershell
python -m pip install pillow-avif-plugin
```

* **進階 JPEG / RAW EXIF 解析備援**：

```powershell
python -m pip install exifread
```

* **執行自動化測試（開發／驗證用）**：

```powershell
python -m pip install pytest httpx
```

## 4. 設定本機環境

所有環境與執行期設定集中於 `main.py` 的 `get_runtime_config()`（標記 `#sym:get_runtime_config`），預設路徑位於 `default_paths`（標記 `#sym:default_paths`），載入優先序為：**系統環境變數 > `.env` > 預設值**。

### 4.1 建立 `.env` 設定檔

1. 複製範例設定檔：

```powershell
copy .env.example .env
```

2. 編輯 `.env` 填入實際本機路徑與憑證：

```env
ACCESS_KEY=change-me
DXO_PATH=C:\Program Files\DxO\DxO PureRAW 6\PureRAWv6.exe
INCOMING_DIR=D:\RAW
RESULTS_DIR=D:\DXOJPGL
RESULTS_ORIGIN_DIR=D:\DXOJPG
A6700_AILUT=G:\DXOSONYLOOK
DNG_OUTPUT_DIR=D:\DXODNG
TEMP_OUTPUT_DIR=D:\DXOJPGT
AVIF_OUTPUT_DIR=D:\DXOAVIF
DISCORD_PASSWORD=your-discord-password
DISCORD_CHANNELS_JSON={"general":"https://discord.com/api/webhooks/REPLACE/YOUR/WEBHOOK"}
DXO_AUTO_PROCESS=1
PORT=8000
```

* `A6700_AILUT`（LUT 夾）：供外部 AI 專案判斷合適的 Sony 風格檔並自動套用後的圖片儲存區（若未使用該外部專案，此資料夾留空即可）。
* `DNG_OUTPUT_DIR`（DNG 夾）：目前僅作為降噪後 DNG 檔案之本機歸檔儲存使用，不參與社群分享功能。

> **注意**：
>
> * 為防止空密碼繞過，若 `ACCESS_KEY` 或 `DISCORD_PASSWORD` 留空，對應的 `/upload` 與 `/send-discord` 端點將直接回傳 `503` 拒絕請求。
>
> * Discord Webhook 單檔上傳容量上限受制於目標伺服器的加成（Boost）等級。

### 4.2 DxO 自動化點擊與等待參數

以下參數位於 `main.py` 頂部設定區，請依實際螢幕解析度、Windows DPI 縮放比例與硬體運算效能微調：

```python
# 1) DxO 自動化點擊座標（1080P 全螢幕參考值）
BTN_X1, BTN_Y1 = 1881, 1010  # 「處理」按鈕座標
BTN_X2, BTN_Y2 = 1081, 789   # 「立即處理」按鈕座標

# 2) DxO 自動處理節奏與等待時間（RTX 2070 參考值，單位：秒）
TIME_TO_OPEN = 20    # DxO 啟動載入等待時間
TIME_PER_PHOTO = 18  # 每張照片預估降噪時間
TIME_PER_PHOTO2 = 3  # 批次完成後緩衝等待
TIME_PER_PHOTO3 = 3  # 關閉程式後緩衝等待
BATCH_SIZE = 6       # 單批最大處理張數
WAIT_TIMEOUT = 22    # 等待同批新檔案的超時時間
```

* 若自動化點擊偏移或失敗，優先重新量測 `BTN_X1 / BTN_Y1` 與 `BTN_X2 / BTN_Y2`。

* 若電腦處理較慢導致尚未轉檔完成就被關閉，請調高 `TIME_TO_OPEN` 與 `TIME_PER_PHOTO`。

## 5. 啟動方式

於專案根目錄執行：

```powershell
python main.py
```

### 啟動參數與埠號設定

* **僅啟動 Web UI 與 API（停用背景 RAW 監看與自動處理）**：

```powershell
python main.py --disable-processing
```

* **強制啟用背景自動處理（覆寫 `.env` 中的 `DXO_AUTO_PROCESS=0`）**：

```powershell
python main.py --enable-processing
```

* **自訂監聽埠號**（預設為 `0.0.0.0:8000`）：

```powershell
$env:PORT = "8080"
python main.py
```

## 6. 重要 API 端點說明

### 6.1 上傳圖片至處理佇列

* **路由**：`POST /upload?key={ACCESS_KEY}`

* **表單參數**：

  * `files`：待處理的圖片檔案列表（單次上限 100 個）

  * `key`：上傳驗證密碼，須與 `.env` 中 `ACCESS_KEY` 一致

### 6.2 取得 Discord 頻道列表

```http
GET /discord-channels
```

回應範例：

```json
{"channels": ["general"]}
```

### 6.3 發送照片到 Discord

* **路由**：`POST /send-discord`

* **表單參數**：

  * `password`：須與 `.env` 中 `DISCORD_PASSWORD` 一致

  * `channel`：目標頻道名稱（例如 `general`）

  * `message`：附加文字訊息（選填）

  * `files`：指定檔案列表，格式為 `category|rel_path` 或 `rel_path`（單次上限 10 張）

  * `category`：預設分類（選填，預設為 `xd3`，可選 `thumb` / `xd3` / `lut` / `avif`）

  * `folder_id`：未指定 `files` 時可改傳資料夾 ID 作為回退（選填）

### 6.4 系統監控與歸檔管理

* `GET /status`：查詢目前待處理佇列長度與批次進度狀態。

* `GET /verify`：比對縮圖、歸檔與 `INCOMING_DIR` 內的 RAW 檔，自動將漏處理的 RAW 重新補入佇列。

* `GET /categories`：取得縮圖夾（`thumb`）、XD3 夾（`xd3`）、LUT 夾（`lut`，套用風格檔後的儲存區）與 AVIF 夾（`avif`）的統計與日期列表。

* `GET /api/subscribe-folders/{category}/{year_month}`：Server-Sent Events（SSE）端點，即時推送新增資料夾事件。

## 7. 自動化測試

專案內建 `tests/test_main.py`，涵蓋核心邏輯、安全防禦與異常邊界模擬。在專案根目錄執行：

```powershell
pytest -v
```

### 測試涵蓋範圍

* **路徑穿越與安全防護**：驗證 `../`、絕對路徑、空字元注入、同前綴兄弟目錄（如 `DXOJPG_secret`）攔截，以及未設定密碼時的空密碼防護。

* **設定與規格解析**：驗證 Discord JSON／分號設定解析、多分類檔案規格解析、背景開關優先序與民國年月提取。

* **Metadata 與批次快取**：驗證快門、光圈、民國拍攝時間、測光模式格式化，以及記憶體暫存＋批次 `flush` 原子落盤機制。

* **WebDAV 三重就緒驗證**：模擬檔案就緒、傳輸中途遺失、以及半殘檔觸發 `LibRawError` 連續停滯後的熔斷行為。

* **DxO Worker 佇列記帳**：驗證整批壞檔時正確略過啟動 DxO 與 GUI 點擊，且 `asyncio.Queue` 的 `task_done()` 完全配平。

* **AVIF 二分搜尋壓縮**：驗證編碼嘗試次數從固定 21 次收斂至 7 次以內並命中目標大小。

* **FastAPI 端點整合測試**：驗證掃描黑名單回傳 `403`、未設密碼回傳 `503`、非法路徑回傳 `400` 與 `/status` 回應格式。

## 8. 設計考量與開發說明

本專案源於實際外拍工作流痛點：DxO PureRAW 未提供官方 CLI，且外拍透過 WebDAV 傳回的大尺寸 RAW 檔常因網路波動出現寫入延遲或半殘檔。系統整體流程、異常邊界處理與部署安全規範皆依實務需求設計，開發過程亦結合 AI 工具輔助加速樣板程式碼產出與文件整理：

* **非同步自動化管線設計**：整合 Watchdog 目錄監看、`asyncio.Queue` 動態批次蒐集與超時觸發，並將耗時的影像縮圖、AVIF 轉檔與歸檔拆分為獨立背景 Worker，避免阻塞 Web 服務。

* **WebDAV 檔案就緒三重驗證**：針對慢速網路同步情境，實作「檔案大小／時間戳記靜止觀察」＋「系統讀寫鎖定檢測」＋「`rawpy` 實體解碼驗證」與卡死熔斷，確保自動化軟體不會讀取到不完整的檔案。

* **跨格式 Metadata 備援與壓縮優化**：建立 Pillow → exifread → XMP 解析 → 原始 RAW 反查的多層 EXIF 提取與批次快取機制，並針對 Discord 檔案上限實作不降解析度的 AVIF 二分搜尋品質轉檔。

* **單檔結構權衡**：考量本專案定位為單人維護的本機自動化工具，刻意將核心邏輯集中於單一 `main.py` 並按職責劃分為 8 個清楚區塊（設定、安全、Metadata、影像管線、Worker、Lifespan、路由、進入點），同時延後初始化副作用以支援 `pytest` 無痛匯入，在「低部署維護成本」與「可測試性」之間取得平衡。

## 9. 安全提醒與專案結構

### 安全提醒

* 切勿將 `.env`、`request_log.json` 或實際 Discord Webhook URL 提交至公開儲存庫。

* 若需分享專案，僅提供 `.env.example` 作為設定範本即可。

* 對外開放 Web 服務時，請務必於 `.env` 設定高強度 `ACCESS_KEY` 與 `DISCORD_PASSWORD`，並建議於前端搭配反向代理（HTTPS）。

### 目錄結構

```text
DXO-Archive-Explorer/
├── main.py                # FastAPI 服務與背景自動化管線主程式（8 區塊結構）
├── templates/             # Jinja2 前端頁面模板
├── tests/
│   └── test_main.py       # pytest 單元與整合測試
├── uploads/               # 網頁上傳檔案暫存目錄
├── .env.example           # 環境變數設定範本
├── .gitignore             # 排除機密檔案與快取日誌
└── README.md              # 專案說明文件
```