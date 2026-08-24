# -*- coding: utf-8 -*-
import os, subprocess, shutil, uuid, asyncio, pyautogui, time, signal, sys
import io
import json
from collections import defaultdict
import requests
import urllib.parse
import mimetypes
from http.server import BaseHTTPRequestHandler
mimetypes.add_type('image/avif', '.avif', strict=True)
mimetypes.add_type('image/avif', '.avif', strict=False)
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8')
# 8月計畫:DXO處理間格期間(或是點擊重新監測鈕後)檢查站存區是否有殘留檔案及是否影正在轉檔AVIF的工作，若有則再次執行轉檔或等待完成
# from fastapi import FastAPI, UploadFile, File, Request, Form
# from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi import FastAPI, UploadFile, File, Request, HTTPException, Form
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse,FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from typing import List
from contextlib import asynccontextmanager
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler
import rawpy
try:
    import pillow_avif
except ImportError:
    pillow_avif = None
from PIL import Image
from PIL import ImageCms
# from PIL.ImageCms import profileToProfile, createProfile
from datetime import datetime
from fastapi.middleware.cors import CORSMiddleware
from datetime import datetime, timedelta
import uvicorn


def parse_discord_channels(raw_value):
    """解析 Discord webhook 設定，支援 JSON 字串或 key:value 字串。"""
    if raw_value is None:
        return {}
    if isinstance(raw_value, dict):
        return {str(k): str(v) for k, v in raw_value.items() if str(k).strip()}

    text = str(raw_value).strip()
    if not text:
        return {}

    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return {str(k): str(v) for k, v in parsed.items() if str(k).strip()}
    except Exception:
        pass

    channels = {}
    for part in text.split(";"):
        item = part.strip()
        if not item or ":" not in item:
            continue
        key, value = item.split(":", 1)
        key = key.strip()
        value = value.strip()
        if key:
            channels[key] = value
    return channels


def load_dotenv_file(path=None):
    """讀取 .env 檔案，供本機設定不直接寫進程式碼。"""
    base_dir = os.path.dirname(os.path.abspath(__file__))
    if path is None:
        path = os.path.join(base_dir, ".env")
    if not os.path.exists(path):
        return {}

    values = {}
    with open(path, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key:
                values[key] = value
    return values


# --- 使用者設定入口：get_runtime_config / 調整參數 ---
# 1) DxO 自動化點擊座標
#    若點擊失敗，請先調整這兩個值。這是實際 UI 位置，不同解析度/縮放會不同。
BTN_X1, BTN_Y1 = 1881, 1010  # 「處理」按鈕座標：請改成你實際測得的值
BTN_X2, BTN_Y2 = 1081, 789  # 「立即處理」按鈕座標：請改成你實際測得的值

# 2) DxO 自動處理節奏與等待時間
#    這些是穩定性參數，不是敏感資訊；若你電腦較慢，請適度增加等待時間。
TIME_TO_OPEN = 20    # DxO 啟動等待時間（秒）：給程式載入與介面穩定的時間
TIME_PER_PHOTO = 18  # 每張照片處理等待時間（秒）：依實際處理速度調整
TIME_PER_PHOTO2 = 3  # 防呆等待時間 1（秒）：點擊後留出 UI 切換緩衝
TIME_PER_PHOTO3 = 3  # 防呆等待時間 2（秒）：第二次確認/切換時的緩衝
BATCH_SIZE = 6       # 每批最多處理的檔案數：太大容易卡住，太小則效率較低
WAIT_TIMEOUT = 22    # 等待新文件的超時時間（秒）：若沒有新檔，會在這段時間後繼續下一輪

#sym:get_runtime_config
# 這裡是所有環境/執行期設定的集中入口：
# - 路徑設定（RAW、輸出、AVIF、DxO 執行檔）
# - 上傳密碼（ACCESS_KEY）
# - Discord webhook / 頻道設定
# - 其他需要依環境調整的參數
# 若要修改設定，請直接在此處或 .env 中調整。
def get_runtime_config():
    """取得執行期設定，優先使用環境變數，其次 .env。"""
    base_dir = os.path.dirname(os.path.abspath(__file__))
    dotenv_values = load_dotenv_file(os.path.join(base_dir, ".env"))
    runtime_values = {**dotenv_values, **dict(os.environ)}

    #sym:default_paths
    # 這裡是預設路徑與預設值：
    # - ACCESS_KEY：手機/網頁上傳密碼
    # - DXO_PATH：DxO PureRAW 執行檔路徑
    # - INCOMING_DIR：RAW 暫存目錄
    # - RESULTS_DIR：縮圖輸出目錄
    # - RESULTS_ORIGIN_DIR：原始 JPG 輸出目錄
    # - UNMODIFIED_JPG_DIR：未經 DxO 處理的 JPG 目錄
    # - DNG_OUTPUT_DIR：DNG 輸出目錄
    # - TEMP_OUTPUT_DIR：DxO 暫存輸出目錄
    # - AVIF_OUTPUT_DIR：AVIF 輸出目錄
    # - DISCORD_PASSWORD：Discord 發送驗證密碼
    # 若你是自訂本機環境，請在 .env 或覆寫環境變數，而不是直接改這裡的預設值。
    default_paths = {
        "ACCESS_KEY": "",
        "DXO_PATH": r"C:\Program Files\DxO\DxO PureRAW 6\PureRAWv6.exe",
        "INCOMING_DIR": r"D:\RAW",
        "RESULTS_DIR": r"D:\JPGL",
        "RESULTS_ORIGIN_DIR": r"D:\DXOJPG",
        "UNMODIFIED_JPG_DIR": r"D:\NODXOJPG",
        "DNG_OUTPUT_DIR": r"D:\DXODNG",
        "TEMP_OUTPUT_DIR": r"D:\DXOJPGT",
        "AVIF_OUTPUT_DIR": r"D:\DXOAVIF",
        "DISCORD_PASSWORD": "",
    }

    merged = {**default_paths, **{k: v for k, v in runtime_values.items() if k in default_paths or k in {"DISCORD_CHANNELS_JSON", "DISCORD_CHANNELS"}}}

    for key, default_value in default_paths.items():
        merged[key] = str(runtime_values.get(key, default_value)).strip() or default_value

    discord_channels_raw = runtime_values.get("DISCORD_CHANNELS_JSON")
    if discord_channels_raw is None:
        discord_channels_raw = runtime_values.get("DISCORD_CHANNELS", "{}")
    merged["DISCORD_CHANNELS"] = parse_discord_channels(discord_channels_raw)

    return merged


global_queue = None
result_queue = None
loop = None


def should_start_background_processing(env=None, argv=None):
    """判斷是否要啟動 RAW/JPG 背景監看與自動處理。預設跟隨 main 啟動。"""
    if env is None:
        env = os.environ
    if argv is None:
        argv = sys.argv[1:]

    args = [str(item).lower() for item in argv]
    if "--disable-processing" in args:
        return False
    if "--enable-processing" in args or "--auto-process" in args:
        return True

    raw_value = str(env.get("DXO_AUTO_PROCESS", "")).strip().lower()
    if raw_value in {"0", "false", "no", "off", "disable", "disabled"}:
        return False
    return True


def get_result_file_kind(file_path):
    """判斷結果檔案類型，支援 JPG 與 DNG/TIFF。"""
    if not file_path:
        return None
    ext = os.path.splitext(file_path)[1].lower()
    if ext == ".jpg":
        return "jpg"
    # if ext in ['.tif', '.tiff']:
    #     return 'tiff'
    if ext == ".dng":
        return "dng"
    return None


BACKGROUND_PROCESSING_ENABLED = should_start_background_processing()

# 新增：处理状态跟踪
processing_state = {
    "queue_size": 0,
    "batch_total": 0,
    "batch_current": 0,
    "current_file": "",
    "waiting": False
}

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
RUNTIME_CONFIG = get_runtime_config()
ACCESS_KEY = RUNTIME_CONFIG["ACCESS_KEY"]
DXO_PATH = RUNTIME_CONFIG["DXO_PATH"]

incoming = RUNTIME_CONFIG["INCOMING_DIR"]
results = RUNTIME_CONFIG["RESULTS_DIR"]
results_origin = RUNTIME_CONFIG["RESULTS_ORIGIN_DIR"]
unmodified_jpg = RUNTIME_CONFIG["UNMODIFIED_JPG_DIR"]
dng_output = RUNTIME_CONFIG["DNG_OUTPUT_DIR"]
tempresults = RUNTIME_CONFIG["TEMP_OUTPUT_DIR"]
avif_output = RUNTIME_CONFIG["AVIF_OUTPUT_DIR"]
# --- 路徑自動建立 ---
INCOMING_DIR = os.path.join(BASE_DIR, incoming) # 監測 WebDAV 同步的目錄
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")   # 網頁上傳的目錄
OUTPUT_DIR = os.path.join(BASE_DIR, results)   # 縮圖夾 (縮小版 JPG)
OUTPUT_ORIGIN_DIR = os.path.join(BASE_DIR, results_origin)  # XD3夾 (DXO 輸出的原始 JPG)
UNMODIFIED_JPG_DIR = os.path.join(BASE_DIR, unmodified_jpg)  # 無修夾 (上傳的原始 JPG)
DNG_OUTPUT_DIR = os.path.join(BASE_DIR, dng_output)  # DNG 輸出目錄
TEMP_OUTPUT_DIR = os.path.join(BASE_DIR, tempresults)   # DxO 的暫存輸出目錄
for d in [INCOMING_DIR, UPLOAD_DIR, OUTPUT_DIR, OUTPUT_ORIGIN_DIR, UNMODIFIED_JPG_DIR, DNG_OUTPUT_DIR, TEMP_OUTPUT_DIR]: os.makedirs(d, exist_ok=True)
os.makedirs(os.path.join(BASE_DIR, avif_output), exist_ok=True)

CATEGORY_DIRS = {
    'thumb': OUTPUT_DIR,
    'xd3': OUTPUT_ORIGIN_DIR,
    'raw': UNMODIFIED_JPG_DIR,
    'dng': DNG_OUTPUT_DIR,
    'avif': os.path.join(BASE_DIR, avif_output)
}

CATEGORY_URL_ROOTS = {
    'thumb': '/results',
    'xd3': '/origin',
    'raw': '/unmodified',
    'dng': '/dng',
    'avif': '/avif'
}

CATEGORY_THUMB_ROOTS = {
    'thumb': '/results',
    'xd3': '/results',
    'raw': '/unmodified',
    'dng': '/dng',
    'avif': '/results'
}

# SSE subscribers: mapping (category, year_month) -> list of asyncio.Queue
FOLDER_SUBSCRIBERS = defaultdict(list)


class CustomPipelineHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        # 偵測到請求路徑包含 /origin/ 
        if "/origin/" in self.path:
            try:
                # 1. 把 Discord 傳過來的 %20、%E4.. 等編碼還原成實體「空格與中文」
                decoded_path = urllib.parse.unquote(self.path)
                
                # 2. 【核心防禦】同時檢查半形 '?' 與 全形 '？'，把問號後面的參數全部切掉
                clean_decoded_path = decoded_path.split('?')[0].split('？')[0]
                
                # 3. 擷取 /origin/ 後面的相對路徑，並與實體資料夾組合
                relative_path = clean_decoded_path.split("/origin/")[-1].replace('/', os.sep)
                file_path = os.path.join(OUTPUT_ORIGIN_DIR, relative_path)
                
                # 4. 檢查硬碟裡有沒有這個檔案
                if os.path.exists(file_path) and os.path.isfile(file_path):
                    # 5. 發送標準 200 狀態碼
                    self.send_response(200)
                    self.send_header('Content-Type', 'image/jpeg')
                    self.send_header('Content-Length', str(os.path.getsize(file_path)))
                    
                    # 6. 【核心關鍵】告知 Discord 這是可直接內嵌顯示的圖片(inline)，而不是下載物件(attachment)
                    filename = os.path.basename(file_path)
                    encoded_filename = filename.encode('utf-8').decode('latin-1')
                    self.send_header('Content-Disposition', f'inline; filename="{encoded_filename}"')
                    
                    # 允許跨網域存取
                    self.send_header('Access-Control-Allow-Origin', '*') 
                    self.end_headers()
                    
                    # 7. 以二進位讀取影像檔案並倒出流量
                    with open(file_path, 'rb') as f:
                        self.wfile.write(f.read())
                    return
                else:
                    # 找不到檔案回傳 404
                    self.send_error(404, f"File Not Found: {relative_path}")
                    return
                    
            except Exception as e:
                self.send_error(500, f"Server Error: {str(e)}")
                return

def notify_folder_subscribers(category: str, folder_name: str):
    """通知所有訂閱該 category+year_month 的 subscribers（非同步安全，使用 put_nowait）。"""
    try:
        ym = extract_year_month(folder_name)
        if not ym:
            return
        key = (normalize_category(category), ym)
        queues = list(FOLDER_SUBSCRIBERS.get(key, []))
        for q in queues:
            try:
                q.put_nowait(folder_name)
            except Exception:
                pass
    except Exception as e:
        print(f"❌ notify_folder_subscribers error: {e}")

def normalize_category(category: str) -> str:
    if not category:
        return ''
    return category.strip().lower()

def category_display_name(category: str) -> str:
    names = {
        'thumb': '縮圖夾',
        'xd3': 'XD3 夾',
        'raw': '無修夾',
        'dng': 'DNG 夾',
        'avif': 'AVIF 夾'
    }
    return names.get(normalize_category(category), '')

# 简化安全配置
MAX_REQUESTS_PER_MINUTE = 60  # 每分钟最多请求数
REQUEST_TRACKER = {}  # {ip: [timestamps]}
REQUEST_LOG_FILE = os.path.join(BASE_DIR, "request_log.json")
METADATA_CACHE_FILE = os.path.join(BASE_DIR, "metadata_cache.json")
METADATA_CACHE = {}

# 防範常見的掃描和探測路徑
BLOCKED_PATHS = [
    ".well-known", "solr", "admin", ".git",
    "wp-admin", "phpmyadmin", ".env", "config.php", ".sql",
    "web.config", "web.xml", "axis", "actuator", "swagger",
    "api-docs", "api/swagger", "graphql"
]

# ==================== Discord Webhook 設定 ====================
DISCORD_CHANNELS = RUNTIME_CONFIG["DISCORD_CHANNELS"]
# DISCORD_CHANNELS = {
    # "頻道名稱":"機器人URL",
# }
DISCORD_PASSWORD = RUNTIME_CONFIG["DISCORD_PASSWORD"]  # Discord 功能的密碼，EX:password
# ============================================================

def log_request(ip: str, endpoint: str, status_code: int):
    """记录请求日志"""
    try:
        with open(REQUEST_LOG_FILE, "a") as f:
            f.write(f"[{datetime.now()}] {ip} {endpoint} {status_code}\n")
    except:
        pass

# ==================== Discord 和資料夾功能 ====================
def parse_discord_specs(raw_files: List[str], default_category: str = "xd3"):
    """將 Discord 請求中的檔案規格整理成 (category, rel_path) 的列表。"""
    specs = []
    default_category = normalize_category(default_category) or "xd3"

    if not raw_files:
        return specs

    for item in raw_files:
        if not item:
            continue
        for part in str(item).split(","):
            spec = part.strip()
            if not spec:
                continue
            if "|" in spec:
                category, rel_path = spec.split("|", 1)
                category = normalize_category(category) or default_category
                rel_path = rel_path.strip()
                if rel_path:
                    specs.append((category, rel_path))
            else:
                specs.append((default_category, spec))
    return specs


def is_safe_path(rel_path):
    """確保路徑安全的防禦函數：防止 Directory Traversal 攻擊"""
    if not rel_path:
        return True
    target_path = os.path.abspath(os.path.join(OUTPUT_ORIGIN_DIR, rel_path))
    return target_path.startswith(OUTPUT_ORIGIN_DIR)


def is_safe_category_path(category: str, rel_path: str):
    """確保分類路徑安全的防禦函數：防止 Directory Traversal 攻擊"""
    if category not in CATEGORY_DIRS:
        normalized = normalize_category(category)
        if normalized == 'dxo':
            category = 'xd3'
        elif normalized == 'origin':
            category = 'xd3'
        else:
            return False
    if not rel_path:
        return True
    root_dir = os.path.abspath(CATEGORY_DIRS[category])
    target_path = os.path.abspath(os.path.join(root_dir, rel_path))
    return target_path.startswith(root_dir)


def get_metadata_source_path(category: str, folder_id: str, filename: str, fallback_path: str) -> str:
    """Use XD3 originals as the metadata source for thumbnails and AVIF files."""
    try:
        if category == "thumb":
            xd3_folder = folder_id[:-4] if folder_id.endswith("_low") else folder_id
            candidate = os.path.abspath(os.path.join(OUTPUT_ORIGIN_DIR, xd3_folder, filename))
        elif category == "avif":
            candidate_name = os.path.splitext(filename)[0] + ".jpg"
            candidate = os.path.abspath(os.path.join(OUTPUT_ORIGIN_DIR, folder_id, candidate_name))
        else:
            return fallback_path

        origin_root = os.path.abspath(OUTPUT_ORIGIN_DIR)
        if candidate.startswith(origin_root) and os.path.exists(candidate):
            return candidate
    except Exception:
        pass
    return fallback_path


def get_folder_list(category: str = "xd3"):
    """獲取指定類別下包含照片的民國日期資料夾。預設以 XD3 夾為基底。"""
    category = normalize_category(category)
    root_dir = CATEGORY_DIRS.get(category, OUTPUT_ORIGIN_DIR)
    folder_map = {"root": "根目錄 (主資料夾本體)"}
    id_counter = 1
    id_to_path = {"root": ""}

    if not os.path.exists(root_dir):
        return {}, {}

    try:
        for item in sorted(os.listdir(root_dir), reverse=True):
            item_path = os.path.join(root_dir, item)
            if os.path.isdir(item_path) and item.startswith("ROC") and len(item) == 10:
                if category == 'dng':
                    extensions = ['.dng']
                elif category == 'avif':
                    extensions = ['.avif']
                else:
                    extensions = ['.jpg']
                has_photo = any(any(f.lower().endswith(ext) for ext in extensions) for f in os.listdir(item_path))
                if has_photo:
                    folder_id = f"f_{id_counter}"
                    folder_map[folder_id] = f"民國 {item[3:6]}/{item[6:8]}/{item[8:10]}"
                    id_to_path[folder_id] = item
                    id_counter += 1
    except Exception:
        pass

    return folder_map, id_to_path





def load_metadata_cache() -> dict:
    """從磁碟載入 metadata 快取，方便後續重啟時直接命中。"""
    global METADATA_CACHE
    try:
        if os.path.exists(METADATA_CACHE_FILE):
            with open(METADATA_CACHE_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, dict):
                METADATA_CACHE = data
    except Exception as e:
        print(f"⚠️ 載入 metadata cache 失敗: {e}")
        METADATA_CACHE = {}
    return METADATA_CACHE


def save_metadata_cache() -> None:
    """將記憶體中的 metadata 快取寫回磁碟。"""
    try:
        with open(METADATA_CACHE_FILE, 'w', encoding='utf-8') as f:
            json.dump(METADATA_CACHE, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"⚠️ 寫入 metadata cache 失敗: {e}")


def get_metadata_cache_signature(file_path: str) -> dict:
    """建立檔案的快取簽名，依據大小與修改時間判斷是否需要重算。"""
    try:
        st = os.stat(file_path)
        return {"size": int(st.st_size), "mtime_ns": int(st.st_mtime_ns)}
    except Exception:
        return {}


def get_cached_metadata(file_path: str):
    """若檔案未改動，直接回傳已快取的 metadata。"""
    global METADATA_CACHE
    if not file_path or not os.path.exists(file_path):
        return None
    abs_path = os.path.abspath(file_path)
    entry = METADATA_CACHE.get(abs_path)
    if not entry:
        return None
    current_sig = get_metadata_cache_signature(file_path)
    if entry.get("sig") == current_sig:
        return entry.get("metadata")
    return None


def set_cached_metadata(file_path: str, metadata: dict) -> None:
    """儲存已解析完的 metadata，供後續直接使用。"""
    global METADATA_CACHE
    if not file_path or not os.path.exists(file_path):
        return
    abs_path = os.path.abspath(file_path)
    METADATA_CACHE[abs_path] = {
        "sig": get_metadata_cache_signature(file_path),
        "metadata": metadata
    }
    save_metadata_cache()


load_metadata_cache()


def format_file_size(size_bytes: int) -> str:
    """把位元組數量格式化為可讀的檔案大小。"""
    try:
        size_bytes = int(size_bytes)
    except (TypeError, ValueError):
        return "0 B"

    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def format_exposure_time(value) -> str:
    """把 EXIF 的曝光時間格式化為易讀文字。"""
    if value in (None, ""):
        return "-"
    try:
        from fractions import Fraction
        if isinstance(value, (list, tuple)) and len(value) == 2:
            numerator, denominator = value
            value = Fraction(int(numerator), int(denominator))
        else:
            value = Fraction(str(value))
    except Exception:
        return str(value)

    if value.denominator == 1:
        return f"{value.numerator} s"
    if value.numerator == 1:
        return f"1/{value.denominator} s"
    return f"{value.numerator}/{value.denominator} s"


def format_aperture(value) -> str:
    """把 EXIF 的光圈值格式化為 f/?."""
    if value in (None, ""):
        return "-"
    try:
        numeric_value = float(value)
    except (TypeError, ValueError):
        return str(value)
    if numeric_value.is_integer():
        return f"f/{int(numeric_value)}"
    return f"f/{numeric_value:.1f}"


def format_capture_datetime(value) -> str:
    """Format EXIF/XMP capture datetime for compact gallery display."""
    if value in (None, ""):
        return "-"
    text = str(value).strip()
    if not text:
        return "-"
    try:
        import re
        match = re.search(r"(\d{4})[:/-](\d{1,2})[:/-](\d{1,2})(?:[ T](\d{1,2}):(\d{1,2})(?::(\d{1,2}))?)?", text)
        if match:
            year, month, day, hour, minute, second = match.groups()
            text = f"{year}:{int(month):02d}:{int(day):02d}"
            if hour is not None and minute is not None:
                text += f" {int(hour):02d}:{int(minute):02d}:{int(second or 0):02d}"
    except Exception:
        text = text.replace("T", " ").strip()
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y:%m:%d", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(text[:19 if "%H" in fmt else 10], fmt)
            roc_year = dt.year - 1911
            if "H" in fmt:
                return f"{roc_year:03d}/{dt:%m/%d %H:%M:%S}"
            return f"{roc_year:03d}/{dt:%m/%d}"
        except Exception:
            pass
    return text[:16] if len(text) > 16 else text


def map_metering_mode(code) -> str:
    """將 EXIF 測光模式數值或常見英文字串轉為可讀中文描述。"""
    if code is None:
        return "-"
    # 嘗試數值轉換
    try:
        c = int(code)
        mapping = {
            0: '未知',
            1: '平均測光',
            2: '中央重點測光',
            3: '點測光',
            4: '多點測光',
            5: '分區測光',
            6: '局部測光',
            255: '其他'
        }
        return mapping.get(c, str(c))
    except Exception:
        pass
    # 嘗試對常見英文描述做映射
    try:
        s = str(code).strip().lower()
        str_map = {
            'average': '平均測光',
            'center-weighted average': '中央重點測光',
            'centre-weighted': '中央重點測光',
            'center-weighted': '中央重點測光',
            'spot': '點測光',
            'multi-spot': '多點測光',
            'pattern': '分區測光',
            'matrix': '分區測光',
            'evaluative': '分區測光',
            'partial': '局部測光',
            'other': '其他'
        }
        for k, v in str_map.items():
            if k in s:
                return v
        return str(code)
    except Exception:
        return str(code)


def get_file_metadata(file_path: str) -> dict:
    """讀取圖片的曝光、光圈、ISO 與檔案大小資訊。"""
    if not file_path or not os.path.exists(file_path):
        return {
            "shutter": "-",
            "aperture": "-",
            "iso": "-",
            "size": "0 B",
            "focal35": "-",
            "metering": "-",
            "capture_datetime": "-"
        }

    cached = get_cached_metadata(file_path)
    if cached and cached.get("_metadata_version") == 5:
        return cached

    metadata = {
        "shutter": "-",
        "aperture": "-",
        "iso": "-",
        "size": "0 B",
        "focal35": "-",
        "metering": "-",
        "capture_datetime": "-",
        "_metadata_version": 5
    }

    try:
        metadata["size"] = format_file_size(os.path.getsize(file_path))
    except Exception:
        pass

    try:
        with Image.open(file_path) as img:
            exif = img.getexif()
            if exif:
                shutter = exif.get(33434)
                if shutter not in (None, ""):
                    metadata["shutter"] = format_exposure_time(shutter)

                aperture = exif.get(33437)
                if aperture not in (None, ""):
                    metadata["aperture"] = format_aperture(aperture)

                iso = exif.get(34855)
                if iso is None:
                    iso = exif.get(34864)
                if iso not in (None, ""):
                    if isinstance(iso, (tuple, list)):
                        iso = iso[0] if iso else ""
                    metadata["iso"] = str(iso)

                # 35mm 等效焦距與測光模式（若存在）
                try:
                    focal35 = exif.get(41989)
                    if focal35 not in (None, ""):
                        metadata['focal35'] = f"{int(focal35)} mm" if str(focal35).isdigit() else str(focal35)
                except Exception:
                    pass
                try:
                    met = exif.get(37383)
                    if met not in (None, ""):
                        metadata['metering'] = map_metering_mode(met)
                except Exception:
                    pass
                try:
                    captured_at = exif.get(36867) or exif.get(36868) or exif.get(306)
                    if captured_at not in (None, ""):
                        metadata['capture_datetime'] = format_capture_datetime(captured_at)
                except Exception:
                    pass
    except Exception as e:
        print(f"⚠️ 讀取照片 metadata 失敗: {e}")

    # 若 PIL 未取得常見 EXIF 欄位，直接用 exifread 嘗試解析 JPEG 檔案內的 EXIF（exifread 對 JPEG/RAW 都支援）
    try:
        if file_path.lower().endswith(('.jpg', '.jpeg')):
            try:
                import exifread
                with open(file_path, 'rb') as f:
                    tags = exifread.process_file(f, details=False)

                shutter = tags.get('EXIF ExposureTime') or tags.get('EXIF ShutterSpeedValue')
                fnumber = tags.get('EXIF FNumber') or tags.get('EXIF ApertureValue')
                iso = tags.get('EXIF ISOSpeedRatings') or tags.get('EXIF PhotographicSensitivity') or tags.get('Image PhotographicSensitivity')
                focal35_tag = tags.get('EXIF FocalLengthIn35mmFilm')
                focal_tag = tags.get('EXIF FocalLength')
                metering_tag = tags.get('EXIF MeteringMode')
                captured_at = tags.get('EXIF DateTimeOriginal') or tags.get('EXIF DateTimeDigitized') or tags.get('Image DateTime')

                if shutter and (metadata.get('shutter', '-') in (None, '-')):
                    try:
                        metadata['shutter'] = str(shutter)
                    except Exception:
                        metadata['shutter'] = str(shutter)

                if fnumber and (metadata.get('aperture', '-') in (None, '-')):
                    try:
                        val = str(fnumber)
                        if '/' in val and not val.lower().startswith('f'):
                            parts = val.split('/')
                            if len(parts) == 2:
                                num, den = float(parts[0]), float(parts[1])
                                fv = num/den
                                metadata['aperture'] = f"f/{fv:.1f}"
                            else:
                                metadata['aperture'] = val
                        elif val.lower().startswith('f'):
                            metadata['aperture'] = val
                        else:
                            try:
                                fv = float(val)
                                metadata['aperture'] = f"f/{fv:.1f}"
                            except Exception:
                                metadata['aperture'] = val
                    except Exception:
                        metadata['aperture'] = str(fnumber)

                if iso and (metadata.get('iso', '-') in (None, '-')):
                    try:
                        metadata['iso'] = str(iso)
                    except Exception:
                        metadata['iso'] = str(iso)

                # 35mm 等效焦距與測光（exifread）
                try:
                    if focal35_tag:
                        metadata['focal35'] = f"{int(str(focal35_tag))} mm"
                    elif focal_tag:
                        # EXIF FocalLength may be Ratio like '50/1'
                        fv = str(focal_tag)
                        if '/' in fv:
                            parts = fv.split('/')
                            try:
                                num, den = float(parts[0]), float(parts[1])
                                metadata['focal35'] = f"{int(num/den)} mm"
                            except Exception:
                                metadata['focal35'] = fv
                        else:
                            metadata['focal35'] = f"{fv} mm"
                except Exception:
                    pass
                try:
                    if metering_tag and (metadata.get('metering', '-') in (None, '-')):
                        metadata['metering'] = map_metering_mode(str(metering_tag))
                except Exception:
                    pass
                try:
                    if captured_at:
                        metadata['capture_datetime'] = format_capture_datetime(str(captured_at))
                except Exception:
                    pass
            except Exception:
                pass
    except Exception:
        pass

    # 若常見 EXIF 欄位缺失，嘗試從 XMP / 檔案內文做備援解析（針對 DXO 可能將資訊放在 XMP）
    try:
        if (metadata.get("shutter", "-") in (None, "-") or
            metadata.get("aperture", "-") in (None, "-") or
            metadata.get("iso", "-") in (None, "-") or
            metadata.get("capture_datetime", "-") in (None, "-")):
            try:
                xmp = parse_xmp_fallback(file_path)
                if xmp:
                    if metadata.get("shutter", "-") in (None, "-") and xmp.get("shutter"):
                        metadata["shutter"] = xmp["shutter"]
                    if metadata.get("aperture", "-") in (None, "-") and xmp.get("aperture"):
                        metadata["aperture"] = xmp["aperture"]
                    if metadata.get("iso", "-") in (None, "-") and xmp.get("iso"):
                        metadata["iso"] = xmp["iso"]
                    if metadata.get("capture_datetime", "-") in (None, "-") and xmp.get("capture_datetime"):
                        metadata["capture_datetime"] = xmp["capture_datetime"]
                    # 若仍缺少，且 XMP 指示原始檔名，嘗試在系統中尋找原始 RAW 並解析其 EXIF
                    try:
                        preserved = xmp.get('preserved') if isinstance(xmp, dict) else None
                        if preserved and (metadata.get("shutter", "-") in (None, "-") or
                                          metadata.get("aperture", "-") in (None, "-") or
                                          metadata.get("iso", "-") in (None, "-") or
                                          metadata.get("capture_datetime", "-") in (None, "-")):
                            raw_path = find_original_raw(preserved)
                            if raw_path:
                                raw_meta = extract_exif_from_raw(raw_path)
                                if raw_meta:
                                    if metadata.get("shutter", "-") in (None, "-") and raw_meta.get('shutter'):
                                        metadata['shutter'] = raw_meta.get('shutter')
                                    if metadata.get("aperture", "-") in (None, "-") and raw_meta.get('aperture'):
                                        metadata['aperture'] = raw_meta.get('aperture')
                                    if metadata.get("iso", "-") in (None, "-") and raw_meta.get('iso'):
                                        metadata['iso'] = raw_meta.get('iso')
                                    if metadata.get("capture_datetime", "-") in (None, "-") and raw_meta.get('capture_datetime'):
                                        metadata['capture_datetime'] = raw_meta.get('capture_datetime')
                    except Exception:
                        pass
            except Exception:
                pass
    except Exception:
        pass

    if metadata.get("capture_datetime", "-") in (None, "-"):
        try:
            metadata["capture_datetime"] = format_capture_datetime(datetime.fromtimestamp(os.path.getmtime(file_path)).strftime("%Y:%m:%d %H:%M:%S"))
        except Exception:
            pass

    set_cached_metadata(file_path, metadata)
    return metadata


def parse_xmp_fallback(file_path: str) -> dict:
    """嘗試從檔案內的 XMP / XML 區塊解析 ExposureTime、FNumber、ISOSpeedRatings 等欄位。
    這是備援方法，用於 EXIF 缺失或被移除的情況（例如某些 DXO 輸出）。
    返回的值已格式化為與 get_file_metadata 一致的字串。
    """
    result = {}
    try:
        with open(file_path, 'rb') as f:
            data = f.read()
        try:
            text = data.decode('utf-8', errors='ignore')
        except Exception:
            text = str(data)

        # 常見 XMP 標籤（名稱空間可能不同），使用寬鬆的 regex 抓取內容
        import re

        def find_tag(patterns):
            for p in patterns:
                m = re.search(p, text, flags=re.IGNORECASE)
                if m:
                    return m.group(1).strip()
            return None

        # 曝光時間：可能為 1/125 或 0.008
        shutter_raw = find_tag([
            r"<exif:ExposureTime[^>]*>([^<]+)<",
            r"<ExposureTime[^>]*>([^<]+)<",
            r"ExposureTime\s*=\s*\"([^\"]+)\"",
            r"<exif:ShutterSpeedValue[^>]*>([^<]+)<",
        ])
        if shutter_raw:
            # 有時候為小數秒，或分數；嘗試轉成可讀格式
            if '/' in shutter_raw:
                result['shutter'] = shutter_raw + ' s'
            else:
                try:
                    fval = float(shutter_raw)
                    if fval < 1 and fval > 0:
                        from fractions import Fraction
                        frac = Fraction(fval).limit_denominator(8000)
                        if frac.numerator == 1:
                            result['shutter'] = f"1/{frac.denominator} s"
                        else:
                            result['shutter'] = f"{frac.numerator}/{frac.denominator} s"
                    else:
                        result['shutter'] = f"{fval} s"
                except Exception:
                    result['shutter'] = shutter_raw

        # 光圈
        aperture_raw = find_tag([
            r"<exif:FNumber[^>]*>([^<]+)<",
            r"<FNumber[^>]*>([^<]+)<",
            r"<aperture[^>]*>([^<]+)<",
            r"FNumber\s*=\s*\"([^\"]+)\"",
        ])
        if aperture_raw:
            try:
                if aperture_raw.lower().startswith('f/'):
                    result['aperture'] = aperture_raw
                else:
                    vald = float(aperture_raw)
                    result['aperture'] = f"f/{vald:.1f}" if not vald.is_integer() else f"f/{int(vald)}"
            except Exception:
                result['aperture'] = aperture_raw

        # ISO
        iso_raw = find_tag([
            r"<exif:ISOSpeedRatings[^>]*>([^<]+)<",
            r"<ISOSpeedRatings[^>]*>([^<]+)<",
            r"<exif:PhotographicSensitivity[^>]*>([^<]+)<",
            r"PhotographicSensitivity\s*=\s*\"([^\"]+)\"",
            r"ISO\s*=\s*\"([^\"]+)\"",
        ])
        if iso_raw:
            iso_val = iso_raw.split(',')[0].strip()
            result['iso'] = iso_val

        captured_at = find_tag([
            r"<exif:DateTimeOriginal[^>]*>([^<]+)<",
            r"<DateTimeOriginal[^>]*>([^<]+)<",
            r"<photoshop:DateCreated[^>]*>([^<]+)<",
            r"<xmp:CreateDate[^>]*>([^<]+)<",
            r"<xmp:ModifyDate[^>]*>([^<]+)<",
            r"DateTimeOriginal\s*=\s*\"([^\"]+)\"",
            r"DateCreated\s*=\s*\"([^\"]+)\"",
            r"CreateDate\s*=\s*\"([^\"]+)\"",
        ])
        if captured_at:
            result['capture_datetime'] = format_capture_datetime(captured_at)

        # preserved original filename (DxO often sets xmpMM:PreservedFileName)
        preserved = find_tag([
            r"<xmpMM:PreservedFileName[^>]*>([^<]+)<",
            r"<crs:RawFileName[^>]*>([^<]+)<",
            r"PreservedFileName\s*=\s*\"([^\"]+)\"",
            r"RawFileName\s*=\s*\"([^\"]+)\"",
        ])
        if preserved:
            result['preserved'] = preserved

        # 35mm 等效焦距
        focal35_raw = find_tag([
            r"<exif:FocalLengthIn35mmFilm[^>]*>([^<]+)<",
            r"<FocalLengthIn35mmFilm[^>]*>([^<]+)<",
            r"FocalLengthIn35mmFilm\s*=\s*\"([^\"]+)\"",
            r"FocalLengthIn35mm\s*=\s*\"([^\"]+)\"",
        ])
        if focal35_raw:
            try:
                val = int(float(focal35_raw))
                result['focal35'] = f"{val} mm"
            except Exception:
                result['focal35'] = focal35_raw

        # 測光模式
        met_raw = find_tag([
            r"<exif:MeteringMode[^>]*>([^<]+)<",
            r"<MeteringMode[^>]*>([^<]+)<",
            r"MeteringMode\s*=\s*\"([^\"]+)\"",
        ])
        if met_raw:
            result['metering'] = met_raw

        return result
    except Exception as e:
        return {}


def find_original_raw(preserved_name: str) -> str:
    """嘗試在可能的原始資料夾中尋找 preserved 原始檔名，回傳絕對路徑或空字串。"""
    if not preserved_name:
        return ''
    # 可能的搜尋目錄
    candidates = [INCOMING_DIR, DNG_OUTPUT_DIR, UNMODIFIED_JPG_DIR, OUTPUT_ORIGIN_DIR]
    try:
        for root in candidates:
            if not root or not os.path.exists(root):
                continue
            for dirpath, dirnames, filenames in os.walk(root):
                for fn in filenames:
                    if fn == preserved_name or fn.lower() == preserved_name.lower():
                        return os.path.join(dirpath, fn)
        # 若找不到，嘗試在 OUTPUT_ORIGIN_DIR 的同名資料夾中搜尋（有時會放在旁邊）
        for root in [OUTPUT_ORIGIN_DIR, OUTPUT_DIR]:
            if not root or not os.path.exists(root):
                continue
            for dirpath, dirnames, filenames in os.walk(root):
                for fn in filenames:
                    if fn == preserved_name or fn.lower() == preserved_name.lower():
                        return os.path.join(dirpath, fn)
    except Exception:
        pass
    return ''


def extract_exif_from_raw(raw_path: str) -> dict:
    """使用 exifread 解析 RAW 檔案的 EXIF（若可用），回傳與 get_file_metadata 相容的字典。
    如果系統未安裝 exifread 或解析失敗則回傳空 dict。
    """
    out = {}
    if not raw_path or not os.path.exists(raw_path):
        return out
    try:
        import exifread
    except Exception:
        return out

    try:
        with open(raw_path, 'rb') as f:
            tags = exifread.process_file(f, details=False)

        # 常見 tag keys
        shutter = tags.get('EXIF ExposureTime') or tags.get('EXIF ShutterSpeedValue')
        fnumber = tags.get('EXIF FNumber') or tags.get('EXIF ApertureValue')
        iso = tags.get('EXIF ISOSpeedRatings') or tags.get('EXIF PhotographicSensitivity') or tags.get('Image PhotographicSensitivity')
        focal35_tag = tags.get('EXIF FocalLengthIn35mmFilm')
        focal_tag = tags.get('EXIF FocalLength')
        metering_tag = tags.get('EXIF MeteringMode')
        captured_at = tags.get('EXIF DateTimeOriginal') or tags.get('EXIF DateTimeDigitized') or tags.get('Image DateTime')

        if shutter:
            try:
                out['shutter'] = str(shutter)
            except Exception:
                out['shutter'] = str(shutter)
        if fnumber:
            try:
                val = str(fnumber)
                # fnumber may appear as Ratio
                if '/' in val and not val.lower().startswith('f'):
                    # try to parse numeric
                    parts = val.split('/')
                    if len(parts) == 2:
                        num, den = float(parts[0]), float(parts[1])
                        fv = num/den
                        out['aperture'] = f"f/{fv:.1f}"
                    else:
                        out['aperture'] = val
                elif val.lower().startswith('f'):
                    out['aperture'] = val
                else:
                    try:
                        fv = float(val)
                        out['aperture'] = f"f/{fv:.1f}"
                    except Exception:
                        out['aperture'] = val
            except Exception:
                out['aperture'] = str(fnumber)
        if iso:
            out['iso'] = str(iso)
        # focal length and metering
        try:
            if focal35_tag:
                out['focal35'] = f"{int(str(focal35_tag))} mm"
            elif focal_tag:
                fv = str(focal_tag)
                if '/' in fv:
                    parts = fv.split('/')
                    try:
                        num, den = float(parts[0]), float(parts[1])
                        out['focal35'] = f"{int(num/den)} mm"
                    except Exception:
                        out['focal35'] = fv
                else:
                    out['focal35'] = f"{fv} mm"
        except Exception:
            pass
        try:
            if metering_tag:
                out['metering'] = map_metering_mode(str(metering_tag))
        except Exception:
            pass
        try:
            if captured_at:
                out['capture_datetime'] = format_capture_datetime(str(captured_at))
        except Exception:
            pass
        return out
    except Exception:
        return {}


def close_dxo():
    """
    關閉 DXO 程式
    """
    print("[系統] 正在關閉 DXO...")
    try:
        # 請根據你實際的 DXO 執行檔名稱修改，例如 DxO.PhotoLab.exe
        subprocess.run(["taskkill", "/F", "/IM", "PureRAWv6.exe"], capture_output=True)
        # subprocess.run(["taskkill", "/F", "/IM", "DxO.PhotoLab.exe"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        print(f"[錯誤] 關閉 DXO 時發生問題: {e}")

'''
# FAIL
def monitor_dxo_processing(processing_list, temp_folder, base_wait_time):
    """
    動態監控 DXO 轉檔進度。
    
    :param processing_list: list, 原始檔案清單 (可含副檔名，如 ['DSC00012.jpg', 'DSC00013.ARW'])
    :param temp_folder: str, DXO 轉檔輸出暫存區路徑
    :param base_wait_time: int, 基礎等待時間 (原本的 數量 * 每張秒數)
    """
    # 建立「純檔名 (Stem)」與「原始檔名」的對照表
    # 例如：{"DSC00012": "DSC00012.jpg", "DSC00013": "DSC00013.ARW"}
    expected_map = {os.path.splitext(f)[0]: f for f in processing_list}
    expected_stems = set(expected_map.keys())
    
    found_stems = set()  # 用於記錄已經在暫存區出現過的純檔名
    
    last_new_file_time = time.time()  # 記錄最後一次發現新檔案的時間 (用於 40 秒超時)
    start_time = time.time()
    
    print(f"\n======== DXO 監測啟動 ========")
    print(f"預期處理數量: {len(expected_stems)} 個")
    print(f"基礎等待時間: {base_wait_time} 秒")
    
    def check_files():
        """偵測暫存區，進行純檔名模糊比對"""
        nonlocal last_new_file_time
        
        if not os.path.exists(temp_folder):
            return False
            
        current_folder_files = os.listdir(temp_folder)
        new_matches = set()
        
        # 僅比對尚未偵測到的純檔名
        remaining_stems = expected_stems - found_stems
        
        for stem in remaining_stems:
            for actual_file in current_folder_files:
                # 模糊比對：只要純主檔名 (如 DSC00012) 包含在暫存區檔名 (如 DSC00012_dxoxd3.jpg) 中
                if stem in actual_file:
                    new_matches.add(stem)
                    break  # 已找到，跳出內層對照
                    
        # 若有新偵測到的檔案
        if new_matches:
            found_stems.update(new_matches)  # 永久記錄（就算後續暫存檔被移走也沒關係）
            last_new_file_time = time.time()  # 重置 45 秒計時器
            print(f"[進度] 偵測到新產出！目前進度: {len(found_stems)}/{len(expected_stems)}")
            print(f"      本次配對成功: {[expected_map[s] for s in new_matches]}")
            
        return len(found_stems) == len(expected_stems)

    # ---------------- 階段 1：基礎等待期間 ----------------
    while time.time() - start_time < base_wait_time:
        if check_files():
            print("\n[成功] 基礎時間內所有檔案已完成！")
            print("[動作] 額外等待 10 秒後關閉 DXO...")
            time.sleep(10)
            close_dxo()
            return True
            
        # 檢查 40 秒內是否完全沒有新檔案產出
        if time.time() - last_new_file_time >= 45:
            print("\n[超時] 45秒內未新增任何檔案，且清單仍有未完成檔案。")
            close_dxo()
            return False
            
        time.sleep(1)  # 每 1 秒偵測一次

    # ---------------- 階段 2：加時偵測期間 ----------------
    print("\n[提示] 基礎時間已到，仍有檔案未完成。進入自動加時機制...")
    
    while True:
        # 每 10 秒為一個加時單位 (每 1 秒偵測一次，共 10 次)
        for _ in range(10):
            if check_files():
                print("\n[成功] 加時期間所有檔案已完成！")
                print("[動作] 額外等待 10 秒後關閉 DXO...")
                time.sleep(10)
                close_dxo()
                return True
            
            # 加時期間同樣嚴格監控 45 秒超時條件
            if time.time() - last_new_file_time >= 45:
                print("\n[超時] 45秒內未新增任何檔案，且清單仍有未完成檔案。")
                close_dxo()
                return False
                
            time.sleep(1)
            
        print("[加時] 10秒內仍未完成，繼續加時 10 秒...")
'''

async def send_to_discord(rel_paths, channel_name: str, custom_message: str = ""):
    """發送照片到 Discord 頻道"""
    webhook_url = DISCORD_CHANNELS.get(channel_name)
    if not webhook_url:
        return {"status": "error", "message": "找不到該頻道"}
    
    files_payload = {}
    opened_files = []
    success_count = 0
    
    try:
        for i, spec in enumerate(rel_paths):
            if isinstance(spec, tuple) and len(spec) == 2:
                category, rel_path = spec
            elif isinstance(spec, list) and len(spec) == 2:
                category, rel_path = spec
            else:
                if '|' in str(spec):
                    category, rel_path = str(spec).split('|', 1)
                else:
                    category, rel_path = 'xd3', str(spec)

            category = normalize_category(category) or 'xd3'
            rel_path = str(rel_path).strip()
            if not rel_path:
                continue

            if not is_safe_category_path(category, rel_path):
                continue

            root_dir = CATEGORY_DIRS.get(category)
            if not root_dir:
                continue

            file_path = os.path.abspath(os.path.join(root_dir, rel_path))
            if os.path.exists(file_path):
                try:
                    filename = os.path.basename(file_path)
                    f = open(file_path, 'rb')
                    opened_files.append(f)
                    mime_type = mimetypes.guess_type(filename)[0] or 'application/octet-stream'
                    files_payload[f'file{i}'] = (filename, f, mime_type)
                    success_count += 1
                except Exception:
                    continue
        
        if success_count > 0:
            payload = {}
            if custom_message:
                payload['content'] = custom_message
            success_count_tt=3+success_count*4
            response = requests.post(webhook_url, data=payload, files=files_payload, timeout=success_count_tt)
            
            for f in opened_files:
                f.close()
            
            if response.status_code in [200, 204]:
                return {"status": "success", "message": f"成功發送 {success_count} 張照片到「{channel_name}」"}
            else:
                return {"status": "error", "message": f"Discord 回傳錯誤: {response.status_code}"}
        else:
            return {"status": "error", "message": "找不到任何安全檔案"}
    
    except Exception as e:
        for f in opened_files:
            try:
                f.close()
            except:
                pass
        return {"status": "error", "message": f"發送失敗: {str(e)}"}
# ============================================================
# --- 圖像處理函數 ---
async def shrink_and_archive_image(file_path):
    """
    從 TEMP_OUTPUT_DIR 讀取圖像
    將圖像像素縮小 9 倍，保存到 OUTPUT_ORIGIN_DIR/{ROC_date}_low 資料夾
    原始檔案複製到 OUTPUT_ORIGIN_DIR/{ROC_date} 資料夾
    """
    aj=0
    while aj < 5:
        # 使用當前日期（民國紀年）
        today = datetime.now()
        year = today.year
        month = today.month
        day = today.day
        roc_year = str(year - 1911).zfill(3)
        roc_date_folder = f"ROC{roc_year}{month:02d}{day:02d}"
        
        # 建立民國日期子資料夾（原始檔案用）
        archive_dir = os.path.join(OUTPUT_ORIGIN_DIR, roc_date_folder)
        os.makedirs(archive_dir, exist_ok=True)
        try:
            await asyncio.sleep(3)
            
            if not os.path.exists(file_path):
                return False
            # file_path = event.src_path

            # kind = get_result_file_kind(file_path)

            # if kind == 'jpg':
            filename = os.path.basename(file_path)
            
            # 讀取原始圖像
            img = Image.open(file_path)
            original_width, original_height = img.size
            
            # 縮小 9 倍像素
            new_size = (original_width // 3, original_height // 3)
            small_img = img.resize(new_size, Image.Resampling.LANCZOS)
            
            
            # 建立民國日期_low 資料夾在根目錄（縮圖用）
            thumb_dir = os.path.join(OUTPUT_DIR, roc_date_folder + "_low")
            os.makedirs(thumb_dir, exist_ok=True)
            
            # 保存縮小版本到根目錄的 _low 資料夾
            thumb_path = os.path.join(thumb_dir, filename)
            small_img.save(thumb_path, quality=75)
            av=0
                
            while av < 3:
                try:
                    avif_root = CATEGORY_DIRS.get('avif')
                    if avif_root:
                        await asyncio.get_running_loop().run_in_executor(None, convert_jpg_to_avif, file_path, avif_root)
                        print(f"✅ 產生 AVIF 成功: {file_path}")
                    break
                except Exception as e:
                    print(f"⚠️ 產生 AVIF 失敗: {e}")
                    await asyncio.sleep(2)
                    av += 1
            # 原始檔案複製到民國日期子資料夾
            archive_path = os.path.join(archive_dir, filename)
            shutil.copy(file_path, archive_path)
        
        
            print(f"✅ 已處理: {filename} → {roc_date_folder} / {roc_date_folder}_low")
           
            retries = 10  # 最多嘗試 10 次（10 * 1秒 = 10秒）

            # 只要檔案還在，且還沒超過嘗試次數，就繼續試
            while os.path.exists(file_path) and retries > 0:
                try:
                    os.remove(file_path)
                except Exception:
                    pass
                await asyncio.sleep(1)
                retries -= 1  # 每次扣掉一次次數

            # 最後實體檢查一次，確認結果
            if os.path.exists(file_path):
                print(f"❌ 警告：XD3JPG 被其他程式強力鎖定，暫時無法清除（已放棄等待）：{filename}")
            else:
                print(f"✅ 警告：XD3JPG 已轉移: {filename} → {roc_date_folder}，並確認已於暫存區清除")

            break
        except Exception as e:
            print(f"❌ 圖像處理失敗{aj}: {e}==={file_path}")
            aj += 1
    if aj>=5:
        print(f"❌ 圖像處理失敗超過 5 次，放棄: {file_path}")
        return False
    else:
        return True
# 
async def process_dng_file(dng_file_path):
    """處理 DNG 文件 - 將完成處理的 DNG 轉移到 DNG_OUTPUT_DIR。"""
    try:
        if not os.path.exists(dng_file_path):
            return False

        if not await wait_for_file_ready(dng_file_path):
            print(f"⚠️ DNG 檔案讀取逾時，仍嘗試轉移: {os.path.basename(dng_file_path)}")

        filename = os.path.basename(dng_file_path)

        # 建立民國日期子資料夾（DNG 用）
        today = datetime.now()
        year = today.year
        month = today.month
        day = today.day
        roc_year = str(year - 1911).zfill(3)
        roc_date_folder = f"ROC{roc_year}{month:02d}{day:02d}"

        # 建立民國日期資料夾
        dng_dir = os.path.join(DNG_OUTPUT_DIR, roc_date_folder)
        os.makedirs(dng_dir, exist_ok=True)

        # 複製 DNG 文件到輸出資料夾
        dng_output_path = os.path.join(dng_dir, filename)
        shutil.copy(dng_file_path, dng_output_path)
        retries = 10  # 最多嘗試 10 次（10 * 1秒 = 10秒）

        # 只要檔案還在，且還沒超過嘗試次數，就繼續試
        while os.path.exists(dng_file_path) and retries > 0:
            try:
                os.remove(dng_file_path)
            except Exception:
                pass
            await asyncio.sleep(1)
            retries -= 1  # 每次扣掉一次次數

        # 最後實體檢查一次，確認結果
        if os.path.exists(dng_file_path):
            print(f"❌ 警告：DNG 被其他程式強力鎖定，暫時無法清除（已放棄等待）：{filename}")
        else:
            print(f"✅ DNG 已轉移: {filename} → {roc_date_folder}，並確認已於暫存區清除")

        # try:
        #     os.remove(dng_file_path)
        #     print(f"✅ DNG 已轉移: {filename} → {roc_date_folder}，並於暫存區清除")
        # except Exception:
        #     pass
            
            
        print(f"✅ DNG 已轉移: {filename} → {roc_date_folder}")
        return True
    except Exception as e:
        print(f"❌ DNG 轉移失敗: {e}")
        return False

def convert_jpg_to_avif(src_jpg_path: str, avif_root: str, target_bytes: int = int(11.7* 1024 * 1024), max_bytes: int = int(11.9 * 1024 * 1024)):
    """將指定的 tiff or jpg 轉為 AVIF，儲存在 avif_root 相同 ROC 資料夾結構。
    會在所有品質設定中選出最接近 target_bytes 的結果，且不超過 max_bytes。
    """
    # EXIFTOOL = shutil.which("exiftool") or r"H:\exiftool-13.59_64\exiftool.exe"
    try:
        if not os.path.exists(src_jpg_path):
            return False

        # 推算 ROC 資料夾與檔名
        dirname = os.path.dirname(src_jpg_path)
        filename = os.path.basename(src_jpg_path)
        # 如果 src 路徑 可能包含 ROCxxxx，嘗試尋找最靠近的 ROC 資料夾名稱
        parts = dirname.split(os.sep)
        roc_folder = None
        for p in reversed(parts):
            if p.startswith('ROC'):
                roc_folder = p
                break
        if not roc_folder:
            # fallback: 使用今天日期
            today = datetime.now()
            roc_year = str(today.year - 1911).zfill(3)
            roc_folder = f"ROC{roc_year}{today.month:02d}{today.day:02d}"

        target_dir = os.path.join(avif_root, roc_folder)
        os.makedirs(target_dir, exist_ok=True)

        target_path = os.path.join(target_dir, os.path.splitext(filename)[0] + '.avif')

        # 目標：解析度不得低於 100%，僅透過 quality 調整以符合 max_bytes
        from io import BytesIO
        img = Image.open(src_jpg_path).convert('RGB')
 
        srgb = ImageCms.createProfile("sRGB")
        icc = ImageCms.ImageCmsProfile(srgb).tobytes()

        qualities = [100, 99, 98, 97, 96, 95, 90, 85, 80, 75, 70, 65, 60, 55, 50, 45, 40, 35, 30, 25, 20]
        saved_quality = None
        saved_scale = 1.0
        best_result = None
        best_diff = None
        fallback_result = None
        # exif_data = img.info.get("exif")
        for q in qualities:
            bio = BytesIO()
            try:
                img.save(
                    bio, 
                    format='AVIF', 
                    quality=q,          # 由你的變數 q 決定畫質（建議 75 - 85 之間）
                    
                    # --- 8700K 效能與品質優化參數 ---
                    max_threads=4,      # 限制使用執行緒數量：留 4 個執行緒給系統與 DXO
                    speed=7,            # 品質/速度折衷值：維持官方預設的高畫質標準6
                    tile_rows=1,        # 啟用瓦片併行運算 (2^1 = 2)
                    tile_cols=1,         # 啟用瓦片併行運算 (2^1 = 2)
                    icc_profile=icc,
                    # subsampling='4:2:2'        # 0 = 4:4:4 (無色度降採樣)，1 = 4:2:0，2 = 4:2:2
                    
                )
            except Exception:
                img.save(
                    bio, 
                    format='AVIF', 
                    quality=q,          # 由你的變數 q 決定畫質（建議 75 - 85 之間）
                    
                    # --- 8700K 效能與品質優化參數 ---
                    max_threads=4,      # 限制使用執行緒數量：留 4 個執行緒給系統與 DXO
                    speed=7,            # 品質/速度折衷值：維持官方預設的高畫質標6
                    tile_rows=1,        # 啟用瓦片併行運算 (2^1 = 2)
                    tile_cols=1,         # 啟用瓦片併行運算 (2^1 = 2)
                    icc_profile=icc,
                    # subsampling='4:2:2'        # 0 = 4:4:4 (無色度降採樣)，1 = 4:2:0，2 = 4:2:2
                    
                )

            size = bio.tell()
            if best_result is None or (size <= max_bytes and (best_diff is None or abs(size - target_bytes) < best_diff)):
                best_result = (q, bio.getvalue(), size)
                best_diff = abs(size - target_bytes)

            if fallback_result is None or size < fallback_result[2]:
                fallback_result = (q, bio.getvalue(), size)

        if best_result is None:
            if fallback_result is None:
                bio = BytesIO()
                try:
                    img.save(
                        bio, 
                        format='AVIF', 
                        quality=10,          # 由你的變數 q 決定畫質（建議 75 - 85 之間）
                        
                        # --- 8700K 效能與品質優化參數 ---
                        max_threads=4,      # 限制使用執行緒數量：留 4 個執行緒給系統與 DXO
                        speed=7,            # 品質/速度折衷值：維持官方預設的高畫質標準
                        tile_rows=1,        # 啟用瓦片併行運算 (2^1 = 2)
                        tile_cols=1,         # 啟用瓦片併行運算 (2^1 = 2)
                        icc_profile=icc,
                        # subsampling='4:2:2'        # 0 = 4:4:4 (無色度降採樣)，1 = 4:2:0，2 = 4:2:2
                        
                    )
                except Exception:
                    img.save(
                        bio, 
                        format='AVIF', 
                        quality=10,          # 由你的變數 q 決定畫質（建議 75 - 85 之間）
                        
                        # --- 8700K 效能與品質優化參數 ---
                        max_threads=4,      # 限制使用執行緒數量：留 4 個執行緒給系統與 DXO
                        speed=7,            # 品質/速度折衷值：維持官方預設的高畫質標準
                        tile_rows=1,        # 啟用瓦片併行運算 (2^1 = 2)
                        tile_cols=1,         # 啟用瓦片併行運算 (2^1 = 2)
                        icc_profile=icc,
                        # subsampling='4:2:2'        # 0 = 4:4:4 (無色度降採樣)，1 = 4:2:0，2 = 4:2:2
                        
                    )
                fallback_result = (10, bio.getvalue(), bio.tell())
            saved_quality, output_bytes, _ = fallback_result
        else:
            saved_quality, output_bytes, _ = best_result

        with open(target_path, 'wb') as f:
            f.write(output_bytes)
        
        # 記錄實際品質與縮放（寫入轉檔日誌）
        try:
            output_size = os.path.getsize(target_path)
        except Exception:
            output_size = None

        try:
            log_path = os.path.join(avif_root, 'avif_conversion.log')
            with open(log_path, 'a', encoding='utf-8') as logf:
                now = datetime.now().isoformat()
                logf.write(f"{now}\t{src_jpg_path}\t{target_path}\tquality={saved_quality}\tscale={saved_scale}\tsize={output_size}\n")
        except Exception:
            pass

        # 不再為 AVIF 產生獨立的 _low 預覽，前端會重用 JPG 的 low-preview
        return True
    except Exception as e:
        print(f"❌ convert_jpg_to_avif error: {e}")
        return False

# --- Watchdog 監測類別 ---
class FolderMonitor(FileSystemEventHandler):
    def on_created(self, event):
        if not event.is_directory and event.src_path.lower().endswith(('.arw', '.dng')):
            print(f"📂 偵測到 資料夾 新檔: {os.path.basename(event.src_path)}")
            asyncio.run_coroutine_threadsafe(
                global_queue.put((event.src_path, os.path.basename(event.src_path))), 
                loop
            )

class ResultMonitor(FileSystemEventHandler):
    """監測 TEMP_OUTPUT_DIR 的新生成 JPG / DNG 檔案。"""
    def on_created(self, event):
        if event.is_directory:
            return

        file_path = event.src_path
        kind = get_result_file_kind(file_path)
        if kind == 'jpg' :
            # or kind == 'tiff':
            print(f"📸 偵測到新結果: {os.path.basename(file_path)}")
            asyncio.run_coroutine_threadsafe(result_queue.put(file_path), loop)
        elif kind == 'dng':
            print(f"📦 偵測到新 DNG 結果: {os.path.basename(file_path)}")
            asyncio.run_coroutine_threadsafe(process_dng_file(file_path), loop)


# 視傳輸方案
async def wait_for_file_ready(file_path, timeout=1200, check_interval=2):
    """
    檔案就緒檢測系統：針對 WebDAV 慢速(50KB/s)與快速(20秒)環境最佳化。
    確保 DxO 啟動時，檔案已 100% 寫入完畢。
    """
    last_size = -1
    last_mtime = -1
    unchanged_count = 0
    
    # 死亡宣告門檻：連續 30 次（60秒）檔案大小與時間完全沒變，且驗證失敗，才判定為真卡死
    STABLE_THRESHOLD = 30 
    
    start_time = time.time()
    
    while time.time() - start_time < timeout:
        if not os.path.exists(file_path):
            print(f"❌ [檢測系統] 檔案在中途消失: {os.path.basename(file_path)}")
            return False
            
        try:
            current_size = os.path.getsize(file_path)
            current_mtime = os.path.getmtime(file_path)
            
            # 忽略 WebDAV 剛建立的 0 KB 空殼檔案
            if current_size > 0:
                # 判斷檔案是否進入「靜態觀察期」（大小和修改時間都沒變）
                if current_size == last_size and current_mtime == last_mtime:
                    unchanged_count += 1
                    
                    # 門檻 1：連續 3 次（6秒）沒變動，開始進行「實質完整性驗證」
                    if unchanged_count >= 3:
                        try:
                            # 【驗證 A】系統鎖定測試：嘗試以讀寫模式開檔
                            # 如果 WebDAV 還在背景偷偷寫入像素，作業系統會鎖定它，這裡會噴 PermissionError
                            with open(file_path, 'r+') as f:
                                pass
                                
                            # 【驗證 B】RAW 結構真實解碼
                            # 避開 WebDAV 只寫入 Header 的陷阱
                            with rawpy.imread(file_path) as raw:
                                pass
                            
                            # 雙重驗證通過，代表檔案真的傳完了！
                            return True
                            
                        except (PermissionError, IOError):
                            # 檔案被鎖定，代表高機率還在慢速傳輸中，重設觀察計數，繼續等
                            unchanged_count = 0
                        except rawpy.LibRawError:
                            # 結構不完整（例如 50KB/s 只傳了一半），重設觀察計數，繼續等
                            unchanged_count = 0
                        except Exception:
                            unchanged_count = 0
                            
                    # 門檻 2：死亡宣告
                    # 如果連續 60 秒都沒動靜，且上面所有驗證都失敗，代表真的斷線或卡死了
                    if unchanged_count >= STABLE_THRESHOLD:
                        print(f"⚠️ [檢測系統] 確定卡死：連續 {unchanged_count * check_interval} 秒毫無進展且驗證失敗。")
                        return False
                else:
                    # 只要大小有變（即使慢速網路每幾秒擠出幾十 KB），就代表有進展，計數器歸零
                    unchanged_count = 0
                
                last_size = current_size
                last_mtime = current_mtime
                
        except (OSError, IOError):
            # 獲取屬性時被系統鎖定，代表還在寫入，安全歸零
            unchanged_count = 0
            last_size = -1
            last_mtime = -1

        await asyncio.sleep(check_interval)
        
    print(f"⏱️ [檢測系統] 總傳輸超時（超過 {timeout} 秒），放棄該檔案。")
    return False
# --- 新增：JPG 處理 Worker（獨立） ---
async def result_processor_worker():
    """後台 Worker：專門處理 JPG 轉移和縮小"""
    while True:
        file_path = None
        try:
            file_path = await result_queue.get()
            await shrink_and_archive_image(file_path)
            result_queue.task_done()
        except asyncio.CancelledError:
            break
        except Exception as e:
            print(f"❌ JPG 處理異常: {e}")
            if file_path:
                result_queue.task_done()

# --- 視窗自動化機器人 ---
async def dxo_robot_worker():
    """ 背景機器人：專門處理 RAW 檔案的 XD3 降噪 - 智能批量處理 """
    time.sleep(1)

    while True:
        file_paths = []
        try:
            # 第 1 步：快速收集最多 BATCH_SIZE 個文件（非阻塞）
            print("📥 開始收集檔案...")
            for _ in range(BATCH_SIZE):
                try:
                    item_path, original_name = global_queue.get_nowait()
                    file_paths.append((item_path, original_name))
                except asyncio.QueueEmpty:
                    break

            # 更新狀態
            processing_state["queue_size"] = global_queue.qsize()
            processing_state["batch_total"] = len(file_paths)
            processing_state["batch_current"] = 0
            processing_state["waiting"] = len(file_paths) < BATCH_SIZE
            
            # 第 2 步：如果收集少於 BATCH_SIZE 張，等待新文件或超時
            if len(file_paths) < BATCH_SIZE:
                print(f"⏳ 已收集 {len(file_paths)} 張，等待 {WAIT_TIMEOUT} 秒看有沒有新檔案...")
                
                # 直接等待，不要複雜的 for loop
                while len(file_paths) < BATCH_SIZE:
                    try:
                        item_path, original_name = await asyncio.wait_for(
                            global_queue.get(),
                            timeout=WAIT_TIMEOUT
                        )
                        file_paths.append((item_path, original_name))
                        print(f"   ➕ 新檔案進來: {original_name} (共 {len(file_paths)} 張)")
                    except asyncio.TimeoutError:
                        # 等待超時，用現有的檔案開始
                        print(f"⏰ 等待超時，用 {len(file_paths)} 張開始處理")
                        break
            
            print(f"📦 本批次收集 {len(file_paths)} 張檔案，隊列中還有 {global_queue.qsize()} 張")
           
            # 第 3 步：一次性處理整批文件，等待 DXO 運算
            if len(file_paths) == 0:
                continue
            
            print(f"\n🚀 一次性處理 {len(file_paths)} 張檔案")
            
            # 驗證所有文件已準備好
            ready_file_paths = []

            for file_path, original_name in file_paths:
                print(f"📡 檢查檔案: {original_name}...")
                
                # 開始進行安全檢查
                if not await wait_for_file_ready(file_path):
                    print(f"⚠️ 檔案異常或卡死，已自動跳過: {original_name}")
                    continue  # 👈 關鍵：直接跳過，不加入 ready 清單，DxO 就不會讀到壞檔
                    
                # 成功過關的檔案才保留
                ready_file_paths.append((file_path, original_name))

            print(f"✅ 檢查完畢。成功就緒: {len(ready_file_paths)} 張，跳過: {len(file_paths) - len(ready_file_paths)} 張。")

            # 後續丟給 DxO 處理時，改用 ready_file_paths
            # for file_path, original_name in ready_file_paths:
            #     ... 呼叫 DxO ...
                    
            # 構建命令：DXO + 所有文件路徑
            args = [DXO_PATH] + [fp for fp, _ in ready_file_paths]
            file_names = ' '.join([os.path.basename(fp) for fp, _ in ready_file_paths])
            print(f"📋 命令: {DXO_PATH} {file_names}")
            
            # 1. 一次性啟動 DxO（傳入所有文件）
            print(f"🚀 啟動 DXO 處理 {len(ready_file_paths)} 張檔案...")
            await asyncio.sleep(0.5)
            subprocess.Popen(args)
            await asyncio.sleep(TIME_TO_OPEN) 
            # await asyncio.sleep(7) #for DXO6 TEST

            # 2. 開啟視窗(這邊建議預設放大至全螢幕)並執行雙擊
            pyautogui.click(BTN_X1, BTN_Y1)
            await asyncio.sleep(3.5)
            pyautogui.click(BTN_X2, BTN_Y2)
            
            # 3. 等待 DXO 運算（根據文件數量調整時間）
            total_wait_time = 8 + TIME_PER_PHOTO * len(ready_file_paths)
            print(f"⏳ 正在批量降噪 {len(ready_file_paths)} 張 ({total_wait_time}秒)...")
            await asyncio.sleep(total_wait_time)


            # 4. 強制關閉
            subprocess.run(["taskkill", "/F", "/IM", "PureRAWv6.exe"], capture_output=True) 
            await asyncio.sleep(TIME_PER_PHOTO3) 
            
            print(f"✅ 批次完成：{len(ready_file_paths)} 張檔案已處理 → JPG 進入歸檔")
            await asyncio.sleep(TIME_PER_PHOTO2)
            
            # 刪除暫存檔案（來自手機上傳）
            for file_path, _ in file_paths:
                if UPLOAD_DIR in file_path and os.path.exists(file_path):
                    try: 
                        os.remove(file_path)
                    except: 
                        pass
            
            # 標記所有文件完成
            for _ in ready_file_paths:
                global_queue.task_done()
            
            # 更新狀態
            processing_state["batch_current"] = 0
            processing_state["current_file"] = ""

        except Exception as e:
            print(f"❌ 機器人異常: {e}")
            # 確保所有已收集的文件都標記為完成
            for _ in ready_file_paths:
                try:
                    global_queue.task_done()
                except:
                    pass

@asynccontextmanager
async def lifespan(app: FastAPI):
    global global_queue, result_queue, loop
    loop = asyncio.get_running_loop()
    global_queue = asyncio.Queue()
    result_queue = asyncio.Queue()  # 新增

    observer = None
    result_observer = None
    raw_worker_task = None
    result_worker_tasks = []

    if not BACKGROUND_PROCESSING_ENABLED:
        print("ℹ️ 背景自動處理已停用，僅啟動 Web UI 與 API。可使用 --disable-processing 明確關閉，或直接啟動 main.py 讓其跟隨主程式運行。")
        yield
        return

    # 啟動資料夾監測器 (RAW 輸入)
    observer = Observer()
    observer.schedule(FolderMonitor(), INCOMING_DIR, recursive=False)
    observer.start()

    # 啟動結果資料夾監測器 (JPG 暫存輸出)
    result_observer = Observer()
    result_observer.schedule(ResultMonitor(), TEMP_OUTPUT_DIR, recursive=False)
    result_observer.start()

    # 啟動 RAW 處理機器人
    raw_worker_task = asyncio.create_task(dxo_robot_worker())

    # 啟動 JPG 處理 Worker（可多個以加快轉移）
    NUM_WORKERS = 2
    result_worker_tasks = [
        asyncio.create_task(result_processor_worker())
        for _ in range(NUM_WORKERS)
    ]

    print("✅ 系統就緒：RAW 處理和 JPG 歸檔隨 main 啟動與關閉")
    try:
        yield
    finally:
        if observer is not None:
            observer.stop()
            observer.join(timeout=2)
        if result_observer is not None:
            result_observer.stop()
            result_observer.join(timeout=2)
        if raw_worker_task is not None:
            raw_worker_task.cancel()
        for task in result_worker_tasks:
            task.cancel()
        await asyncio.gather(*(task for task in [raw_worker_task, *result_worker_tasks] if task is not None), return_exceptions=True)

app = FastAPI(lifespan=lifespan)

@app.get('/favicon.ico', response_class=PlainTextResponse)
async def favicon_route():
    return PlainTextResponse('', status_code=204)

# CORS 設定 - 允許國外IP存取，方便 Discord Webhook 與其他跨域應用
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 防護中間件
@app.middleware("http")
async def security_middleware(request, call_next):
    """安全中間件 - 防範掃描和探測"""
    client_ip = request.client.host if request.client else "unknown"
    path = request.url.path.lower()
    
    # 🔴 阻止常見掃描路徑
    if any(blocked in path for blocked in BLOCKED_PATHS):
        print(f"🔴 阻止掃描探測: {request.method} {request.url.path} | IP: {client_ip}")
        log_request(client_ip, request.url.path, 403)
        return JSONResponse({"error": "Access Denied"}, status_code=403)
    
    response = await call_next(request)
    
    # 添加安全頭
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    
    # 記錄請求
    log_request(client_ip, request.url.path, response.status_code)
    
    return response
app.mount("/results", StaticFiles(directory=OUTPUT_DIR), name="results")
@app.get("/origin/{path_param:path}")
async def get_origin_file(path_param: str, request: Request):
    try:
        # 1. 取得原始未經 FastAPI 拆解的完整路徑，並還原網址編碼（解決中文、空格、特殊字元問題）
        raw_uri = request.url.path
        decoded_path = urllib.parse.unquote(raw_uri)
        
        # 2. 強效防禦：同時切除半形 '?' 與 全形 '？'，把 Discord 帶來的快取雜質參數剁掉
        clean_path = decoded_path.split('?')[0].split('？')[0]
        
        # 3. 擷取 /origin/ 後面的相對路徑，並與你的實體資料夾組合
        relative_path = clean_path.split("/origin/")[-1].replace('/', os.sep)
        file_path = os.path.join(OUTPUT_ORIGIN_DIR, relative_path)
        
        # 4. 呼叫你程式內原本就有的安全檢查
        if not is_safe_category_path('dxo', relative_path):
            raise HTTPException(status_code=400, detail="Invalid Path")
            
        if os.path.exists(file_path) and os.path.isfile(file_path):
            # 5. 回傳檔案，並強制指定媒體格式為標準的 image/jpeg
            response = FileResponse(file_path, media_type="image/jpeg")
            
            # 6. 【最核心】強制將 Content-Disposition 改為 inline，命令 Discord 必須當場展開圖片預覽
            filename = os.path.basename(file_path)
            encoded_filename = filename.encode('utf-8').decode('latin-1')
            response.headers["Content-Disposition"] = f'inline; filename="{encoded_filename}"'
            
            # 7. 允許跨網域存取
            response.headers["Access-Control-Allow-Origin"] = "*"
            return response
            
    except Exception as e:
        print(f"❌ 讀取原圖發生錯誤: {e}")
        
    raise HTTPException(status_code=404, detail="File Not Found")

app.mount("/dng", StaticFiles(directory=DNG_OUTPUT_DIR), name="dng")
app.mount("/unmodified", StaticFiles(directory=UNMODIFIED_JPG_DIR), name="unmodified")

@app.get("/avif/{path_param:path}")
async def get_avif_file(path_param: str, request: Request):
    try:
        raw_uri = request.url.path
        decoded_path = urllib.parse.unquote(raw_uri)
        clean_path = decoded_path.split('?')[0].split('？')[0]
        relative_path = clean_path.split("/avif/")[-1].replace('/', os.sep)
        file_path = os.path.join(CATEGORY_DIRS.get('avif'), relative_path)
        if not is_safe_category_path('avif', relative_path):
            raise HTTPException(status_code=400, detail="Invalid Path")
        if os.path.exists(file_path) and os.path.isfile(file_path):
            response = FileResponse(file_path, media_type="image/avif")
            response.headers["Access-Control-Allow-Origin"] = "*"
            return response
    except Exception as e:
        print(f"❌ 讀取 AVIF 發生錯誤: {e}")
    raise HTTPException(status_code=404, detail="File Not Found")

templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))

@app.get("/archives")
async def get_archives():
    """獲取所有民國日期資料夾"""
    archives = []
    try:
        for folder in os.listdir(OUTPUT_ORIGIN_DIR):
            folder_path = os.path.join(OUTPUT_ORIGIN_DIR, folder)
            # 識別民國格式資料夾：ROC+3位年+2位月+2位日 = 10字元
            if os.path.isdir(folder_path) and folder.startswith("ROC") and len(folder) == 10:
                file_count = len([f for f in os.listdir(folder_path) if f.lower().endswith('.jpg')])
                # 格式化顯示：民國 115/06/01
                display_name = f"民國 {folder[3:6]}/{folder[6:8]}/{folder[8:10]}"
                archives.append({"date": folder, "display": display_name, "count": file_count})
        # 按民國年月日倒序排列
        archives.sort(key=lambda x: x["date"], reverse=True)
    except:
        pass
    return {"archives": archives}

@app.get("/debug-archives")
async def debug_archives():
    """調試端點 - 查看資料夾掃描情況"""
    debug_info = {
        "OUTPUT_ORIGIN_DIR": OUTPUT_ORIGIN_DIR,
        "OUTPUT_ORIGIN_DIR_exists": os.path.exists(OUTPUT_ORIGIN_DIR),
        "all_items": [],
        "roc_folders": [],
        "roc_folders_detail": []
    }
    
    try:
        items = os.listdir(OUTPUT_ORIGIN_DIR)
        debug_info["all_items"] = items
        
        for folder in items:
            folder_path = os.path.join(OUTPUT_ORIGIN_DIR, folder)
            is_dir = os.path.isdir(folder_path)
            
            if is_dir:
                is_roc = folder.startswith("ROC")
                is_10_len = len(folder) == 10
                
                if is_roc and is_10_len:
                    try:
                        jpg_files = [f for f in os.listdir(folder_path) if f.lower().endswith('.jpg')]
                        debug_info["roc_folders"].append(folder)
                        debug_info["roc_folders_detail"].append({
                            "folder": folder,
                            "jpg_count": len(jpg_files),
                            "all_files": os.listdir(folder_path)
                        })
                    except Exception as e:
                        debug_info["roc_folders_detail"].append({
                            "folder": folder,
                            "error": str(e)
                        })
    except Exception as e:
        debug_info["error"] = str(e)
    
    return debug_info

@app.get("/archives/{date}")
async def get_archive_files(date: str):
    """獲取特定日期資料夾中的檔案"""
    archive_path = os.path.join(OUTPUT_ORIGIN_DIR, date)
    if not os.path.isdir(archive_path):
        return {"error": "資料夾不存在", "files": []}
    
    files = []
    try:
        for f in os.listdir(archive_path):
            if f.lower().endswith('.jpg'):
                full_path = os.path.join(archive_path, f)
                size_kb = os.path.getsize(full_path) / 1024
                # 縮圖路徑：{date}_low 資料夾
                thumb_path = os.path.join(date + "_low", f).replace("\\", "/")
                files.append({
                    "name": f,
                    "date": date,
                    "size": f"{size_kb:.1f}KB" if size_kb < 1024 else f"{size_kb/1024:.1f}MB",
                    "thumb_path": thumb_path
                })
        files.sort(key=lambda x: os.path.getmtime(os.path.join(archive_path, x["name"])), reverse=True)
    except Exception as e:
        print(f"❌ 獲取資料夾檔案失敗: {e}")
    return {"files": files}

@app.get("/reindex")
async def reindex():
    """手動觸發重新掃描"""
    return {"status": "success", "message": "已觸發重新掃描"}

@app.get("/thumbnails")
async def get_thumbnails():
    """獲取所有縮略圖列表（從 _low 資料夾掃描）"""
    files = []
    try:
        # 掃描根目錄中的所有 _low 資料夾
        if os.path.exists(OUTPUT_DIR):
            for folder in os.listdir(OUTPUT_DIR):
                if folder.endswith("_low") and len(folder) > 4:  # ROC{date}_low
                    folder_path = os.path.join(OUTPUT_DIR, folder)
                    if os.path.isdir(folder_path):
                        for f in os.listdir(folder_path):
                            if f.lower().endswith('.jpg'):
                                full_path = os.path.join(folder_path, f)
                                if os.path.isfile(full_path):
                                    size_kb = os.path.getsize(full_path) / 1024
                                    rel_path = os.path.join(folder, f).replace("\\", "/")
                                    files.append({
                                        "name": f,
                                        "path": rel_path,
                                        "size": f"{size_kb:.1f}KB" if size_kb < 1024 else f"{size_kb/1024:.1f}MB"
                                    })
        files.sort(key=lambda x: x["name"], reverse=True)
    except Exception as e:
        print(f"❌ 獲取縮略圖失敗: {e}")
    return {"files": files}

@app.get("/verify")
async def verify_integrity():
    """驗證文件完整性 - 比對處理過的 RAW 檔案數量，未處理的重新加入隊列"""
    verification = {
        "raw_processed": 0,
        "thumb_count": 0,
        "archive_count": 0,
        "unprocessed": [],
        "status": "ok"
    }
    
    try:
        # 計算縮略圖數量（從根目錄的 _low 資料夾掃描）
        thumb_files = []
        thumb_basenames = set()
        if os.path.exists(OUTPUT_DIR):
            for folder in os.listdir(OUTPUT_DIR):
                if folder.endswith("_low") and len(folder) > 4:
                    folder_path = os.path.join(OUTPUT_DIR, folder)
                    if os.path.isdir(folder_path):
                        for f in os.listdir(folder_path):
                            if f.lower().endswith('.jpg'):
                                thumb_files.append(f)
                                thumb_basenames.add(os.path.splitext(f)[0])
        verification["thumb_count"] = len(thumb_files)
        
        # 計算原始檔案總數
        archive_count = 0
        archive_details = {}
        for folder in os.listdir(OUTPUT_ORIGIN_DIR):
            folder_path = os.path.join(OUTPUT_ORIGIN_DIR, folder)
            # 改成檢查民國日期資料夾 (ROC+3位年+2位月+2位日 = 10字元)
            if os.path.isdir(folder_path) and folder.startswith("ROC") and len(folder) == 10:
                archive_files = [f for f in os.listdir(folder_path) if f.lower().endswith('.jpg')]
                archive_count += len(archive_files)
                # 格式化顯示
                display_name = f"{folder[3:6]}/{folder[6:8]}/{folder[8:10]}"
                archive_details[display_name] = len(archive_files)
        
        verification["archive_count"] = archive_count
        verification["archive_details"] = archive_details
        verification["raw_processed"] = archive_count
        
        # 檢查未處理的 RAW 檔案
        unprocessed_files = []
        if os.path.isdir(INCOMING_DIR):
            for raw_file in os.listdir(INCOMING_DIR):
                if raw_file.lower().endswith(('.arw', '.dng')):
                    raw_basename = os.path.splitext(raw_file)[0]
                    
                    # 修復：檢查是否存在以該 RAW 基名開頭的縮略圖（DXO 會加上後綴）
                    found = any(thumb_base.startswith(raw_basename) for thumb_base in thumb_basenames)
                    
                    if not found:
                        # 未處理
                        full_path = os.path.join(INCOMING_DIR, raw_file)
                        unprocessed_files.append({
                            "name": raw_file,
                            "path": full_path
                        })
                        print(f"⚠️ 發現未處理 RAW 檔案: {raw_file}，重新加入隊列")
                        # 將未處理的 RAW 檔案重新加入隊列
                        asyncio.run_coroutine_threadsafe(
                            global_queue.put((full_path, raw_file)),
                            loop
                        )
        
        verification["unprocessed"] = [f["name"] for f in unprocessed_files]
        
        # 比對：縮略圖數量應等於原始檔案總數
        if verification["thumb_count"] != archive_count:
            verification["status"] = "mismatch"
            verification["message"] = f"❌ 不匹配：縮略圖 {verification['thumb_count']} 張，原始檔案 {archive_count} 張"
            if unprocessed_files:
                verification["message"] += f"，已將 {len(unprocessed_files)} 個未處理的 RAW 重新加入隊列"
        else:
            verification["status"] = "ok"
            verification["message"] = f"✅ 完整：已處理 {verification['raw_processed']} 個 RAW 檔案"
            
    except Exception as e:
        verification["status"] = "error"
        verification["message"] = f"❌ 驗證失敗: {e}"
    
    return verification

@app.get("/status")
async def get_status():
    return {
        "qsize": global_queue.qsize() if global_queue else 0,
        "batch_total": processing_state["batch_total"],
        "batch_current": processing_state["batch_current"],
        "current_file": processing_state["current_file"],
        "waiting": processing_state["waiting"]
    }

@app.get("/categories")
async def get_categories():
    """獲取四大類別：縮圖夾、XD3夾、AVIF夾、無修夾"""
    categories = {
        "thumb": {"name": "縮圖夾", "count": 0, "items": []},
        "xd3": {"name": "XD3夾", "count": 0, "items": []},
        "raw": {"name": "無修夾", "count": 0, "items": []},
        "avif": {"name": "AVIF夾", "count": 0, "items": []}
    }
    
    try:
        # 1. 縮圖夾 - OUTPUT_DIR 中的 _low 資料夾 
        if os.path.exists(OUTPUT_DIR):
            for folder in os.listdir(OUTPUT_DIR):
                if folder.endswith("_low") and len(folder) > 4:
                    folder_path = os.path.join(OUTPUT_DIR, folder)
                    if os.path.isdir(folder_path):
                        count = len([f for f in os.listdir(folder_path) if f.lower().endswith('.jpg')])
                        if count > 0:
                            date_str = folder[3:10]
                            display = f"民國 {date_str[0:3]}/{date_str[3:5]}/{date_str[5:7]}"
                            categories["thumb"]["items"].append({"id": folder, "name": display, "count": count})
        categories["thumb"]["count"] = len(categories["thumb"]["items"])
        
        # 2. XD3夾 - OUTPUT_ORIGIN_DIR 中的 DXO 輸出的原始 JPG 
        if os.path.exists(OUTPUT_ORIGIN_DIR):
            for folder in os.listdir(OUTPUT_ORIGIN_DIR):
                if folder.startswith("ROC") and len(folder) == 10 and not folder.endswith("_low"):
                    folder_path = os.path.join(OUTPUT_ORIGIN_DIR, folder)
                    if os.path.isdir(folder_path):
                        count = len([f for f in os.listdir(folder_path) if f.lower().endswith('.jpg')])
                        if count > 0:
                            display = f"民國 {folder[3:6]}/{folder[6:8]}/{folder[8:10]}"
                            categories["xd3"]["items"].append({"id": folder, "name": display, "count": count})
        categories["xd3"]["count"] = len(categories["xd3"]["items"])
        
        # DNG 不列在主視覺分類按鈕中，但仍保留 DNG 轉移與 API 支援在後端
        
        # 4. 無修夾 - UNMODIFIED_JPG_DIR 中上傳的原始 JPG 檔案 
        if os.path.exists(UNMODIFIED_JPG_DIR):
            for folder in os.listdir(UNMODIFIED_JPG_DIR):
                if folder.startswith("ROC") and len(folder) == 10:
                    folder_path = os.path.join(UNMODIFIED_JPG_DIR, folder)
                    if os.path.isdir(folder_path):
                        count = len([f for f in os.listdir(folder_path) if f.lower().endswith('.jpg')])
                        if count > 0:
                            display = f"民國 {folder[3:6]}/{folder[6:8]}/{folder[8:10]}"
                            categories["raw"]["items"].append({"id": folder, "name": display, "count": count})
        categories["raw"]["count"] = len(categories["raw"]["items"])

        # 5. AVIF夾 
        avif_root = CATEGORY_DIRS.get('avif')
        if avif_root and os.path.exists(avif_root):
            for folder in os.listdir(avif_root):
                if folder.startswith("ROC") and len(folder) == 10 and not folder.endswith("_low"):
                    folder_path = os.path.join(avif_root, folder)
                    if os.path.isdir(folder_path):
                        count = len([f for f in os.listdir(folder_path) if f.lower().endswith('.avif')])
                        if count > 0:
                            display = f"民國 {folder[3:6]}/{folder[6:8]}/{folder[8:10]}"
                            categories["avif"]["items"].append({"id": folder, "name": display, "count": count})
        categories["avif"]["count"] = len(categories["avif"]["items"])
        
        # 排序縮圖、DXO、DNG、無修夾
        categories["thumb"]["items"].sort(key=lambda x: x["id"], reverse=True)
        categories["xd3"]["items"].sort(key=lambda x: x["id"], reverse=True)
        categories["raw"]["items"].sort(key=lambda x: x["id"], reverse=True)
        categories["avif"]["items"].sort(key=lambda x: x["id"], reverse=True)
        
    except Exception as e:
        print(f"❌ 獲取類別數據失敗: {e}")
    
    return categories


def extract_year_month(folder_id: str) -> str:
    """從資料夾名稱 ROC1150704 提取年月 1507 (民國115年7月)"""
    if len(folder_id) >= 10 and folder_id.startswith('ROC'):
        # 處理 ROCYYMMDD 或 ROCDDDDDDD 格式
        date_part = folder_id[3:10]  # 取出 7 位數字部分
        # 前3位是年份，中間2位是月份
        year = date_part[0:3]
        month = date_part[3:5]
        return year + month  # 返回 YYYMM 格式
    elif len(folder_id) > 4 and folder_id.endswith("_low"):
        # 縮圖夾格式，如 ROC1150704_low
        date_part = folder_id[3:10]
        year = date_part[0:3]
        month = date_part[3:5]
        return year + month
    return ""


def get_category_items(category: str):
    category = normalize_category(category)

    """取得指定類別的資料夾清單"""
    items = []
    try:
        if category == 'thumb':
            root_dir = OUTPUT_DIR
            for folder in sorted(os.listdir(root_dir), reverse=True):
                if folder.endswith('_low') and len(folder) > 4:
                    folder_path = os.path.join(root_dir, folder)
                    if os.path.isdir(folder_path):
                        count = len([f for f in os.listdir(folder_path) if f.lower().endswith('.jpg')])
                        if count > 0:
                            date_str = folder[3:10]
                            display = f"民國 {date_str[0:3]}/{date_str[3:5]}/{date_str[5:7]}"
                            items.append({"id": folder, "name": display, "count": count})
        elif category == 'xd3':
            root_dir = OUTPUT_ORIGIN_DIR
            for folder in sorted(os.listdir(root_dir), reverse=True):
                if folder.startswith('ROC') and len(folder) == 10:
                    folder_path = os.path.join(root_dir, folder)
                    if os.path.isdir(folder_path):
                        count = len([f for f in os.listdir(folder_path) if f.lower().endswith('.jpg')])
                        if count > 0:
                            display = f"民國 {folder[3:6]}/{folder[6:8]}/{folder[8:10]}"
                            items.append({"id": folder, "name": display, "count": count})
        elif category == 'raw':
            root_dir = UNMODIFIED_JPG_DIR
            for folder in sorted(os.listdir(root_dir), reverse=True):
                if folder.startswith('ROC') and len(folder) == 10:
                    folder_path = os.path.join(root_dir, folder)
                    if os.path.isdir(folder_path):
                        count = len([f for f in os.listdir(folder_path) if f.lower().endswith('.jpg')])
                        if count > 0:
                            display = f"民國 {folder[3:6]}/{folder[6:8]}/{folder[8:10]}"
                            items.append({"id": folder, "name": display, "count": count})
        elif category == 'dng':
            root_dir = DNG_OUTPUT_DIR
            for folder in sorted(os.listdir(root_dir), reverse=True):
                if folder.startswith('ROC') and len(folder) == 10:
                    folder_path = os.path.join(root_dir, folder)
                    if os.path.isdir(folder_path):
                        count = len([f for f in os.listdir(folder_path) if f.lower().endswith('.dng')])
                        if count > 0:
                            display = f"民國 {folder[3:6]}/{folder[6:8]}/{folder[8:10]}"
                            items.append({"id": folder, "name": display, "count": count})
        elif category == 'avif':
            root_dir = CATEGORY_DIRS.get('avif')
            if root_dir:
                for folder in sorted(os.listdir(root_dir), reverse=True):
                    if folder.startswith('ROC') and len(folder) == 10:
                        folder_path = os.path.join(root_dir, folder)
                        if os.path.isdir(folder_path):
                            count = len([f for f in os.listdir(folder_path) if f.lower().endswith('.avif')])
                            if count > 0:
                                display = f"民國 {folder[3:6]}/{folder[6:8]}/{folder[8:10]}"
                                items.append({"id": folder, "name": display, "count": count})
    except Exception:
        pass
    return items


@app.get("/api/category-years/{category}")
async def get_category_years(category: str):
    """獲取指定類別的年份+月份列表（去重、排序）"""
    category = normalize_category(category)
    
    if category not in CATEGORY_DIRS:
        return {"error": "未知的類別", "years": []}
    
    root_dir = CATEGORY_DIRS[category]
    year_months = set()
    
    try:
        if os.path.exists(root_dir):
            for folder in os.listdir(root_dir):
                ym = extract_year_month(folder)
                if ym:
                    year_months.add(ym)
        
        # 轉換為顯示格式並排序
        year_month_list = []
        for ym in sorted(year_months, reverse=True):
            year = int(ym[:3])
            month = int(ym[3:5])
            display = f"民國 {year:03d}年 {month:02d}月"
            year_month_list.append({"id": ym, "name": display})
        
        return {"years": year_month_list}
    except Exception as e:
        print(f"❌ 獲取類別年月失敗: {e}")
        return {"error": str(e), "years": []}


@app.get("/api/category-folders/{category}/{year_month}")
async def get_category_folders(category: str, year_month: str):
    """獲取指定類別和年月下的日期資料夾列表（返回簡化 ID 供 /api/folder/ 使用）"""
    category = normalize_category(category)
    
    if category not in CATEGORY_DIRS:
        return {"error": "未知的類別", "folders": []}
    
    if ".." in year_month or year_month.startswith(('/', '\\')):
        return {"error": "非法參數", "folders": []}
    
    root_dir = CATEGORY_DIRS[category]
    folders = []
    
    try:
        # 先獲取簡化 ID 的對應關係
        _, id_to_path = get_folder_list(category)
        path_to_id = {v: k for k, v in id_to_path.items()}  # 反向映射
        
        if os.path.exists(root_dir):
            for folder in os.listdir(root_dir):
                ym = extract_year_month(folder)
                if ym == year_month:
                    folder_path = os.path.join(root_dir, folder)
                    if os.path.isdir(folder_path):
                        # 計算該資料夾內的檔案數
                        if category == 'dng':
                            extensions = ['.dng']
                        elif category == 'avif':
                            extensions = ['.avif']
                        else:
                            extensions = ['.jpg']
                        count = len([f for f in os.listdir(folder_path) if any(f.lower().endswith(ext) for ext in extensions)])
                        if count > 0:
                            # 提取日期顯示
                            if len(folder) >= 10 and folder.startswith('ROC'):
                                display = f"民國 {folder[3:6]}/{folder[6:8]}/{folder[8:10]}"
                            elif folder.endswith("_low"):
                                display = f"民國 {folder[3:7]}"
                            else:
                                display = folder
                            
                            # 取得簡化 ID（若無則使用完整路徑）
                            simple_id = path_to_id.get(folder, folder)
                            
                            folders.append({
                                "id": simple_id,      # 用於 /api/folder/ API 調用
                                "path": folder,       # 用於 URL 和檔案路徑（完整 ROC ID）
                                "name": display,
                                "count": count
                            })
        
        # 依照資料夾名稱（ROC 日期）由新到舊排序
        folders.sort(key=lambda x: x["path"], reverse=True)
        return {"folders": folders}
    except Exception as e:
        print(f"❌ 獲取類別資料夾失敗: {e}")
        return {"error": str(e), "folders": []}


@app.post('/api/create-folder')
async def api_create_folder(req: Request):
    """在指定類別根目錄下建立子資料夾（不遞迴）"""
    try:
        data = await req.json()
        category = normalize_category(data.get('category'))
        folder_name = data.get('folder')
        if category not in CATEGORY_DIRS:
            return JSONResponse({"status": "error", "message": "未知的類別"}, status_code=400)

        if not folder_name or '..' in folder_name or folder_name.startswith(('/', '\\')):
            return JSONResponse({"status": "error", "message": "非法的資料夾名稱"}, status_code=400)

        root = CATEGORY_DIRS[category]
        target = os.path.abspath(os.path.join(root, folder_name))
        if not target.startswith(os.path.abspath(root)):
            return JSONResponse({"status": "error", "message": "非法路徑"}, status_code=400)

        os.makedirs(target, exist_ok=True)
        # 通知訂閱者（若 folder 名稱包含民國年月）
        created_folder = os.path.basename(target)
        try:
            notify_folder_subscribers(category, created_folder)
        except Exception:
            pass
        return {"status": "success", "message": "資料夾已建立", "path": target}
    except Exception as e:
        print(f"❌ 建立資料夾失敗: {e}")
        return JSONResponse({"status": "error", "message": str(e)}, status_code=500)


@app.get("/thumb", response_class=HTMLResponse)
async def thumb_page(request: Request):
    return templates.TemplateResponse("category.html", {
        "request": request,
        "category": "thumb",
        "display_name": "縮圖夾",
        "items": get_category_items('thumb'),
        "year_month": "",
        "folder_id": ""
    })

@app.get("/xd3", response_class=HTMLResponse)
async def xd3_page(request: Request):
    return templates.TemplateResponse("category.html", {
        "request": request,
        "category": "xd3",
        "display_name": "XD3 夾",
        "items": get_category_items('xd3'),
        "year_month": "",
        "folder_id": ""
    })


@app.get("/avif", response_class=HTMLResponse)
async def avif_page(request: Request):
    return templates.TemplateResponse("category.html", {
        "request": request,
        "category": "avif",
        "display_name": "AVIF 夾",
        "items": get_category_items('avif'),
        "year_month": "",
        "folder_id": ""
    })

@app.get("/raw", response_class=HTMLResponse)
async def raw_page(request: Request):
    return templates.TemplateResponse("category.html", {
        "request": request,
        "category": "raw",
        "display_name": "無修夾",
        "items": get_category_items('raw'),
        "year_month": "",
        "folder_id": ""
    })

@app.get("/dng", response_class=HTMLResponse)
async def dng_page(request: Request):
    return templates.TemplateResponse("category.html", {
        "request": request,
        "category": "dng",
        "display_name": "DNG 夾",
        "items": get_category_items('dng'),
        "year_month": "",
        "folder_id": ""
    })

def normalize_folder_id(folder_id: str) -> str:
    if not folder_id:
        return ''
    return folder_id if folder_id.startswith('ROC') else f'ROC{folder_id}'

@app.get("/api/folder/{folder_id}")
async def api_get_folder_files_early(folder_id: str, category: str = "xd3"):
    return await get_folder_files(folder_id, category)


@app.get("/{category}/{year_month}", response_class=HTMLResponse)
async def category_year_page(request: Request, category: str, year_month: str):
    category = normalize_category(category)
    if category not in CATEGORY_DIRS:
        return JSONResponse({"error": "未知的類別"}, status_code=404)
    return templates.TemplateResponse("category.html", {
        "request": request,
        "category": category,
        "display_name": category_display_name(category),
        "items": get_category_items(category),
        "year_month": year_month,
        "folder_id": ""
    })

# ==================== 必須在通用 3 參數路由之前 ====================
@app.get("/category-files/{category}/{folder_id}")
async def get_category_files(category: str, folder_id: str):
    """獲取指定類別資料夾的檔案列表"""
    category = normalize_category(category)
    folder_id = normalize_folder_id(folder_id)

    if category not in CATEGORY_DIRS:
        return {"error": "未知的類別", "files": []}

    if ".." in folder_id or folder_id.startswith(('/', '\\')):
        return {"error": "非法資料夾名稱", "files": []}

    root_dir = CATEGORY_DIRS[category]
    folder_path = os.path.abspath(os.path.join(root_dir, folder_id))
    if not folder_path.startswith(os.path.abspath(root_dir)):
        return {"error": "非法路徑", "files": []}

    if not os.path.isdir(folder_path):
        return {"error": "資料夾不存在", "files": []}

    if category == 'dng':
        extensions = ['.dng']
    elif category == 'avif':
        extensions = ['.avif']
    else:
        extensions = ['.jpg']
    files = []
    try:
        file_names = [
            filename for filename in os.listdir(folder_path)
            if any(filename.lower().endswith(ext) for ext in extensions)
        ]
        file_names.sort(key=lambda filename: (os.path.getmtime(os.path.join(folder_path, filename)), filename), reverse=True)
        files.extend(file_names)
    except Exception as e:
        print(f"❌ 讀取類別檔案失敗: {e}")
        return {"error": "讀取檔案失敗", "files": []}

    url_roots = {
        'thumb': '/results',
        'xd3': '/origin',
        'raw': '/unmodified',
        'dng': '/dng',
        'avif': '/avif'
    }
    thumb_roots = {
        'thumb': '/results',
        'xd3': '/results',
        'raw': '/unmodified',
        'dng': '/dng',
        'avif': '/results'
    }

    file_list = []
    quoted_folder_id = urllib.parse.quote(folder_id, safe='')
    for filename in files:
        rel_path = os.path.join(folder_id, filename).replace("\\", "/")
        full_path = os.path.abspath(os.path.join(root_dir, folder_id, filename))
        metadata_path = get_metadata_source_path(category, folder_id, filename, full_path)
        orig_url = f"{url_roots[category]}/{quoted_folder_id}/{urllib.parse.quote(filename, safe='')}"
        if category == 'xd3':
            thumb_folder = f"{folder_id}_low"
            quoted_thumb_folder = urllib.parse.quote(thumb_folder, safe='')
            thumb_url = f"{thumb_roots[category]}/{quoted_thumb_folder}/{urllib.parse.quote(filename, safe='')}"
        else:
            if category == 'avif':
                # avif 主檔在 /avif，但縮圖重用 JPG 的 _low（jpg 副檔名）
                thumb_folder = f"{folder_id}_low"
                quoted_thumb_folder = urllib.parse.quote(thumb_folder, safe='')
                thumb_name = os.path.splitext(filename)[0] + '.jpg'
                thumb_url = f"{thumb_roots['avif']}/{quoted_thumb_folder}/{urllib.parse.quote(thumb_name, safe='')}"
            else:
                thumb_url = f"{thumb_roots[category]}/{quoted_folder_id}/{urllib.parse.quote(filename, safe='')}"

        file_list.append({
            "name": filename,
            "url": orig_url,
            "thumb_url": thumb_url,
            "rel_path": rel_path,
            "metadata": {
                **get_file_metadata(metadata_path),
                "size": format_file_size(os.path.getsize(full_path))
            }
        })

    return {"files": file_list}

@app.get("/{category}/{year_month}/{folder_id}", response_class=HTMLResponse)
async def category_year_folder_page(request: Request, category: str, year_month: str, folder_id: str):
    category = normalize_category(category)
    if category not in CATEGORY_DIRS:
        return JSONResponse({"error": "未知的類別"}, status_code=404)
    # 支援深層連結：把 folder_id 傳到 template，前端會使用已存在的顯示邏輯
    return templates.TemplateResponse("category.html", {
        "request": request,
        "category": category,
        "display_name": category_display_name(category),
        "items": get_category_items(category),
        "year_month": year_month,
        "folder_id": folder_id
    })

@app.get('/api/subscribe-folders/{category}/{year_month}')
async def subscribe_folders(request: Request, category: str, year_month: str):
    """Server-Sent Events：訂閱指定類別與年月下的新資料夾事件。"""
    category = normalize_category(category)
    if category not in CATEGORY_DIRS:
        return JSONResponse({"error": "未知的類別"}, status_code=404)

    root = CATEGORY_DIRS[category]

    async def event_generator():
        # 使用 asyncio.Queue 作為此 client 的接收佇列
        q = asyncio.Queue()
        key = (category, year_month)
        FOLDER_SUBSCRIBERS[key].append(q)
        try:
            # 先不回傳已存在的資料夾（前端會在載入時列出），僅推送新增項目
            while True:
                # 等待新事件或每 15 秒發送 keep-alive
                try:
                    folder = await asyncio.wait_for(q.get(), timeout=15.0)
                    payload = {"event": "new-folder", "folder": folder}
                    yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    # keep-alive comment
                    yield ": keep-alive\n\n"
                if await request.is_disconnected():
                    break
        finally:
            # 清理訂閱佇列
            try:
                FOLDER_SUBSCRIBERS[key].remove(q)
            except Exception:
                pass

    return StreamingResponse(event_generator(), media_type='text/event-stream')

# ==================== Discord 和資料夾瀏覽路由 ====================
@app.get("/category-folders")
async def get_category_folders_overview():
    """獲取各類別的民國日期資料夾"""
    return {
        "categories": {
            category: get_category_items(category)
            for category in ['thumb', 'xd3', 'raw', 'dng']
        }
    }


@app.get("/folders")
async def get_folders(category: str = "xd3"):
    """獲取指定類別下的民國日期資料夾，預設以 XD3 夾為基底。"""
    folders, _ = get_folder_list(category)
    return {"folders": folders}


# 明確路由：在通用 category/year/month 路由之前註冊，避免被通用路由攔截
@app.get("/api/folder/{folder_id}")
async def api_get_folder_files_early(folder_id: str, category: str = "xd3"):
    return await get_folder_files(folder_id, category)

async def get_folder_files(folder_id: str, category: str = "xd3"):
    """獲取特定資料夾中的照片（包含原圖和縮圖路徑）。"""
    category = normalize_category(category)
    root_dir = CATEGORY_DIRS.get(category, OUTPUT_ORIGIN_DIR)
    folders, id_to_path = get_folder_list(category)
    if folder_id not in id_to_path:
        return {"error": "資料夾不存在", "files": []}

    target_rel_path = id_to_path[folder_id]
    target_full_path = os.path.join(root_dir, target_rel_path) if target_rel_path else root_dir

    if not is_safe_category_path(category, target_rel_path):
        return {"error": "非法路徑", "files": []}

    files = []
    try:
        if os.path.exists(target_full_path):
            if category == 'dng':
                file_names = [f for f in os.listdir(target_full_path) if f.lower().endswith('.dng')]
            elif category == 'avif':
                file_names = [f for f in os.listdir(target_full_path) if f.lower().endswith('.avif')]
            else:
                file_names = [f for f in os.listdir(target_full_path) if f.lower().endswith('.jpg')]

            file_names.sort(key=lambda f: (os.path.getmtime(os.path.join(target_full_path, f)), f), reverse=True)
            for f in file_names:
                rel_file_path = os.path.join(target_rel_path, f).replace("\\", "/") if target_rel_path else f
                roc_folder_name = target_rel_path if target_rel_path else "root"
                if category == 'dng':
                    thumb_rel_path = rel_file_path
                elif category == 'avif':
                    # avif 主檔名對應的縮圖使用 JPG _low，副檔名改為 .jpg
                    base = os.path.splitext(f)[0]
                    thumb_rel_path = (roc_folder_name + "_low/" + base + '.jpg').replace("\\", "/") if target_rel_path else "root_low/" + base + '.jpg'
                else:
                    thumb_rel_path = (roc_folder_name + "_low/" + f).replace("\\", "/") if target_rel_path else "root_low/" + f

                full_path = os.path.join(root_dir, target_rel_path, f) if target_rel_path else os.path.join(root_dir, f)
                metadata_path = get_metadata_source_path(category, target_rel_path, f, full_path)
                files.append({
                    "name": f,
                    "rel_path": rel_file_path,
                    "thumb_path": thumb_rel_path,
                    "metadata": {
                        **get_file_metadata(metadata_path),
                        "size": format_file_size(os.path.getsize(full_path))
                    }
                })
    except Exception:
        pass

    return {"files": files}

@app.get("/discord-channels")
async def get_discord_channels():
    """獲取 Discord 頻道列表"""
    return {"channels": list(DISCORD_CHANNELS.keys())}

@app.post("/send-discord")
async def send_discord(request: Request):
    """發送照片到 Discord，支援多種表單格式與資料夾回退。"""
    form = await request.form()
    password = (form.get("password") or "").strip()
    channel = (form.get("channel") or "").strip()
    message = (form.get("message") or "").strip()

    if password != DISCORD_PASSWORD:
        return {"status": "error", "message": "密碼錯誤"}

    try:
        category = normalize_category(form.get("category") or form.get("category_key") or "xd3") or "xd3"
        rel_paths = parse_discord_specs(form.getlist("files"), default_category=category)

        if not rel_paths:
            folder_id = (form.get("folder_id") or "").strip()
            if folder_id:
                _, id_to_path = get_folder_list(category)
                target_rel_path = id_to_path.get(folder_id, "")
                if target_rel_path and is_safe_category_path(category, target_rel_path):
                    target_full_path = os.path.join(CATEGORY_DIRS[category], target_rel_path)
                    if os.path.exists(target_full_path):
                        ext = ".dng" if category == "dng" else ".jpg"
                        for filename in sorted(os.listdir(target_full_path)):
                            if filename.lower().endswith(ext):
                                rel_paths.append((category, os.path.join(target_rel_path, filename).replace("\\", "/")))
            if not rel_paths:
                return {"status": "error", "message": "請選擇至少一張照片"}

        if len(rel_paths) > 10:
            return {"status": "error", "message": "一次最多只能發送 10 張"}

        result = await send_to_discord(rel_paths, channel, message)
        return result
    except Exception as e:
        return {"status": "error", "message": str(e)}


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    folders = []
    # 掃描 OUTPUT_DIR 中的所有 _low 資料夾
    try:
        if os.path.exists(OUTPUT_DIR):
            for folder in os.listdir(OUTPUT_DIR):
                if folder.endswith("_low") and len(folder) > 4:  # ROC{date}_low
                    folder_path = os.path.join(OUTPUT_DIR, folder)
                    if os.path.isdir(folder_path):
                        # 計算資料夾中的照片數量
                        jpg_count = len([f for f in os.listdir(folder_path) if f.lower().endswith('.jpg')])
                        if jpg_count > 0:
                            # 提取民國日期：ROC115060201_low → 115/06/01
                            date_str = folder[3:10]  # 取 ROC後的 7 個字符
                            display_name = f"民國 {date_str[0:3]}/{date_str[3:5]}/{date_str[5:7]}"
                            folders.append({
                                "id": folder,
                                "name": display_name,
                                "count": jpg_count
                            })
        folders.sort(key=lambda x: x["id"], reverse=True)
    except Exception as e:
        print(f"❌ 掃描資料夾失敗: {e}")
    return templates.TemplateResponse("index.html", {"request": request, "files": folders})

@app.post("/upload")
async def upload(request: Request, files: List[UploadFile] = File(...), key: str = None):
    # 检查上传密码
    if key != ACCESS_KEY:
        return {"status": "error", "message": "❌ 密碼錯誤"}
    
    # 限制单次上传文件数
    if len(files) > 100:
        return {"status": "error", "message": "❌ 一次最多上傳 100 個文件"}
    
    # 第 1 步：先保存所有檔案
    tmp_paths = []
    for file in files:
        tmp_name = f"{uuid.uuid4().hex}_{file.filename}"
        tmp_path = os.path.join(UPLOAD_DIR, tmp_name)
        with open(tmp_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)
        tmp_paths.append((tmp_path, file.filename))
    
    # 第 2 步：保存完成後，再全部放入隊列
    for tmp_path, filename in tmp_paths:
        await global_queue.put((tmp_path, filename))
    
    return {"status": "success", "count": len(files)}
def do_GET(self):
    # 列印出所有連進來的客戶端資訊與他們的 User-Agent
    print(f"📡 收到連線! 路徑: {self.path} | 瀏覽器身分: {self.headers.get('User-Agent')}")
if __name__ == "__main__":
    import uvicorn
    if BACKGROUND_PROCESSING_ENABLED:
        print("🔧 背景自動處理已隨 main 啟動")
    else:
        print("ℹ️ 背景自動處理已停用；僅提供 Web UI。使用 --disable-processing 可明確停用。")
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get('PORT', 0000)))
