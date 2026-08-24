# DXO Archive Explorer

該專案是以 FastAPI 為基礎的DXO遠端降躁與瀏覽系統，支援分類目錄、年月資料夾瀏覽、個人化上傳密碼、以及發送到 Discord，適合給攝影師在外面攝影臨時需要給照片降躁後分享或載回DNG檔在手機上套LUT修圖等或節省回家後的操作流程用的。

使用該專案的網頁功能時，需要有自己的DDNS或固定IP。
如果沒有辦法使用網頁功能，則至少要有雲端同步方案，像是Google雲端、Onedrive、私有NAS等，只要能確保照片能同步回家中電腦及產出的結果能拉回手機或其他設備即可。

該專案因為DXO及作者沒有MAC的關係，目前只適用在Windows上執行。

在使用前，先手動使用DXOpureraw跑一遍降躁流程，使其將後續設定固定下來，因為DXO並未對其設計CLI功能，只能透過座標點擊以及上次使用的設定對它進行操作，另外請定期檢查更新以避免啟動後跳出更新導致干擾。

## 1. 專案概覽

- 主要入口：`main.py`
- 前端模板：`templates/`
- 上傳暫存：`uploads/`
- 執行時配置：`.env`（`.env.example`）

## 2. 去敏化重點

這個版本已經移除硬編碼的敏感資訊，所有私人設定改為從環境變數或 `.env` 載入：

- `ACCESS_KEY`：手機/網頁上傳密碼
- `DXO_PATH`：DxO PureRAW 安裝路徑
- `DISCORD_PASSWORD`：Discord 發送密碼
- `DISCORD_CHANNELS_JSON`：Discord webhook 對照表
- 本機資料夾路徑：`INCOMING_DIR`、`RESULTS_DIR` 等

注意：實際機密值不要寫死在程式碼中，請只在本機 `.env` 裡設定。

## 3. 安裝依賴

```powershell
python -m pip install fastapi uvicorn watchdog pillow requests rawpy
```

如果你要使用 AVIF 轉檔能力，請確認 `pillow-avif` 也已安裝：

```powershell
python -m pip install pillow-avif
```

## 4. 設定本機環境

設定入口集中在 `get_runtime_config()`，可在 `main.py` 中找到 `#sym:get_runtime_config` 註記；而預設路徑與預設值則位於 `default_paths`（`#sym:default_paths`）。

使用者可以依照以下順序修改：

1. 先看 `default_paths`，確認每個欄位是什麼用途
2. 若要覆蓋本機環境，優先使用 `.env` 或環境變數
3. 若需要調整 DxO 自動處理參數，直接修改 `main.py` 開頭的座標與等待時間設定

1. 複製範例檔：

```powershell
copy .env.example .env
```

2. 編輯 `.env`，填入你的實際值：

```env
ACCESS_KEY=change-me
DXO_PATH=C:\Program Files\DxO\DxO PureRAW 6\PureRAWv6.exe
INCOMING_DIR=D:\RAW
RESULTS_DIR=D:\JPGL
RESULTS_ORIGIN_DIR=D:\DXOJPG
UNMODIFIED_JPG_DIR=D:\NODXOJPG
DNG_OUTPUT_DIR=D:\DXODNG
TEMP_OUTPUT_DIR=D:\DXOJPGT
AVIF_OUTPUT_DIR=D:\DXOAVIF
DISCORD_PASSWORD=your-discord-password
DISCORD_CHANNELS_JSON={"general":"https://discord.com/api/webhooks/REPLACE/YOUR/WEBHOOK"}
DXO_AUTO_PROCESS=1
```
# DISCORD機器人上傳容量受制於伺服器等級

3. 其餘欄位可依實際機器路徑調整。

## 5. 啟動方式

在專案根目錄執行：

```powershell
python main.py
```

若需要停用背景自動處理：

```powershell
python main.py --disable-processing
```

若需要強制啟用背景自動處理：

```powershell
python main.py --enable-processing
```

預設會啟動於 `0.0.0.0:0000`，請自訂並確認埠號未被佔用；如要指定端口，可在環境變數中設定：

```powershell
$env:PORT = "0000"
python main.py
```

## 5.1 自動處理參數（示例值，需依環境調整）

這些參數位於 `main.py` 檔案開頭，使用者只需要修改這一區即可：

```python
# 1) DxO 自動化點擊座標，下面是DXO在1080P全螢幕的參考值
BTN_X1, BTN_Y1 = 1881, 1010
BTN_X2, BTN_Y2 = 1081, 789

# 2) DxO 自動處理節奏與等待時間，下面是RTX2070的參考值
TIME_TO_OPEN = 20
TIME_PER_PHOTO = 18
TIME_PER_PHOTO2 = 3
TIME_PER_PHOTO3 = 3
BATCH_SIZE = 6
WAIT_TIMEOUT = 22
```

修改方式：
- 若點擊失敗，先調整 `BTN_X1 / BTN_Y1` 與 `BTN_X2 / BTN_Y2`
- 若處理速度較慢，調整 `TIME_TO_OPEN`、`TIME_PER_PHOTO` 與 `TIME_PER_PHOTO2 / TIME_PER_PHOTO3`
- 若批次處理過慢或過快，微調 `BATCH_SIZE` 與 `WAIT_TIMEOUT`

這些值不是固定通用設定，請依實際螢幕解析度、DxO 視窗大小、系統 DPI 與處理器速度做微調。

## 6. 重要 API / 使用方式

### 6.1 上傳圖片

路由：`POST /upload?key={ACCESS_KEY}`

表單參數：
- `files`: 檔案列表
- `key`: 上傳密碼，須與 `.env` 中 `ACCESS_KEY` 一致

### 6.2 取得 Discord 頻道

```http
GET /discord-channels
```

回應範例：

```json
{"channels": ["general"]}
```

### 6.3 發送到 Discord

```http
POST /send-discord
```

表單參數：
- `password`: `DISCORD_PASSWORD`
- `channel`: 頻道名稱（例如 `general`）
- `message`: 訊息內容
- `files`: 可選，格式為 `category|rel_path` 或直接 `rel_path`
- `category`: 可選，預設 `xd3`

## 7. 專案背景與開發說明

這個專案的核心架構與功能流程大部分是由 AI 協助產出，包含：

- 專案初始化與功能框架
- FastAPI 路由、模板整合與資料夾管理
- Discord 傳送、檔案分類與展示邏輯
- 自動處理與 GUI 點擊流程的骨架建置

後續則由人工進行修正與調整，包含：

- 安全設定抽離與去敏化處理
- 路徑與環境變數修正
- 錯誤處理與功能驗證
- 使用方式整理與公開版本文件補強

即本專案是「AI 輔助生成 + 人工修正優化」的成果。

## 8. 安全提醒

- 不要將 `.env` 提交到公開儲存庫
- 不要將 Discord webhook URL、上傳密碼、內網路徑直接寫死在程式碼中
- 若要共用專案，請提供 `.env.example` 作為設定範本即可

## 9. 資料夾說明

- `templates/`：前端頁面模板
- `uploads/`：接收上傳檔案的臨時目錄
- `.env.example`：示範設定檔
- `.gitignore`：避免提交敏感資料
