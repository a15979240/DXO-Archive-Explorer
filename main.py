# -*- coding: utf-8 -*-
"""DXO Archive Explorer - 遠端影像自動化降噪與 Web 歸檔系統 (單檔重構版)."""

import asyncio
import hmac
import io
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import uuid
from collections import defaultdict
from contextlib import ExitStack, asynccontextmanager
from datetime import datetime
from fractions import Fraction
from typing import List

import requests
import uvicorn
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from PIL import Image, ImageCms
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

try:
    import rawpy
except ImportError:
    rawpy = None

try:
    import pyautogui
except Exception:
    pyautogui = None

try:
    import pillow_avif  # noqa: F401
except ImportError:
    pillow_avif = None

mimetypes.add_type("image/avif", ".avif", strict=True)
mimetypes.add_type("image/avif", ".avif", strict=False)


# ==============================================================================
# 1. 設定載入與執行期參數 (Configuration & Runtime Constants)
# ==============================================================================

# 1) DxO 自動化點擊座標（1080P 全螢幕參考值，依實際解析度與 DPI 調整）
BTN_X1, BTN_Y1 = 1881, 1010  # 「處理」按鈕座標
BTN_X2, BTN_Y2 = 1081, 789   # 「立即處理」按鈕座標

# 2) DxO 自動處理節奏與等待時間（秒）
TIME_TO_OPEN = 20    # DxO 啟動等待時間
TIME_PER_PHOTO = 19  # 每張照片預估處理時間
TIME_PER_PHOTO2 = 3  # 批次完成後緩衝等待
TIME_PER_PHOTO3 = 3  # 關閉程式後緩衝等待
BATCH_SIZE = 6       # 每批最多處理的檔案數
WAIT_TIMEOUT = 22    # 等待同批新檔案的超時時間


def configure_console_encoding() -> None:
    """僅在直接執行主程式時設定 UTF-8 輸出，避免干擾 pytest 擷取 stdout。"""
    if hasattr(sys.stdout, "buffer"):
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "buffer"):
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")


def parse_discord_channels(raw_value) -> dict:
    """解析 Discord webhook 設定，支援 dict、JSON 字串或 key:value; 分號字串。"""
    if raw_value is None:
        return {}
    if isinstance(raw_value, dict):
        return {str(k).strip(): str(v).strip() for k, v in raw_value.items() if str(k).strip()}

    text = str(raw_value).strip()
    if not text:
        return {}

    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return {str(k).strip(): str(v).strip() for k, v in parsed.items() if str(k).strip()}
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


def load_dotenv_file(path=None) -> dict:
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


#sym:get_runtime_config
def get_runtime_config() -> dict:
    """取得執行期設定，優先使用環境變數，其次 .env，最後回退預設值。"""
    base_dir = os.path.dirname(os.path.abspath(__file__))
    dotenv_values = load_dotenv_file(os.path.join(base_dir, ".env"))
    runtime_values = {**dotenv_values, **dict(os.environ)}

    #sym:default_paths
    default_paths = {
        "ACCESS_KEY": "",
        "DXO_PATH": r"C:\Program Files\DxO\DxO PureRAW 6\PureRAWv6.exe",
        "INCOMING_DIR": r"D:\RAW",
        "RESULTS_DIR": r"D:\JPGL",
        "RESULTS_ORIGIN_DIR": r"D:\DXOJPG",
        "A6700_AILUT": r"G:\DXOSONYLOOK",
        "DNG_OUTPUT_DIR": r"D:\DXODNG",
        "TEMP_OUTPUT_DIR": r"D:\DXOJPGT",
        "AVIF_OUTPUT_DIR": r"D:\DXOAVIF",
        "DISCORD_PASSWORD": "",
    }

    merged = {}
    for key, default_value in default_paths.items():
        merged[key] = str(runtime_values.get(key, default_value)).strip() or default_value

    discord_channels_raw = runtime_values.get("DISCORD_CHANNELS_JSON")
    if discord_channels_raw is None:
        discord_channels_raw = runtime_values.get("DISCORD_CHANNELS", "{}")
    merged["DISCORD_CHANNELS"] = parse_discord_channels(discord_channels_raw)

    return merged


def should_start_background_processing(env=None, argv=None) -> bool:
    """判斷是否要啟動 RAW/JPG 背景監看與自動處理，預設跟隨 main 啟動。"""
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


def get_result_file_kind(file_path: str):
    """判斷結果檔案類型，支援 JPG 與 DNG。"""
    if not file_path:
        return None
    ext = os.path.splitext(file_path)[1].lower()
    if ext == ".jpg":
        return "jpg"
    if ext == ".dng":
        return "dng"
    return None


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
RUNTIME_CONFIG = get_runtime_config()
BACKGROUND_PROCESSING_ENABLED = should_start_background_processing()

ACCESS_KEY = RUNTIME_CONFIG["ACCESS_KEY"]
DXO_PATH = RUNTIME_CONFIG["DXO_PATH"]
DISCORD_CHANNELS = RUNTIME_CONFIG["DISCORD_CHANNELS"]
DISCORD_PASSWORD = RUNTIME_CONFIG["DISCORD_PASSWORD"]

INCOMING_DIR = os.path.join(BASE_DIR, RUNTIME_CONFIG["INCOMING_DIR"])
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")
OUTPUT_DIR = os.path.join(BASE_DIR, RUNTIME_CONFIG["RESULTS_DIR"])
OUTPUT_ORIGIN_DIR = os.path.join(BASE_DIR, RUNTIME_CONFIG["RESULTS_ORIGIN_DIR"])
A6700_AILUT = os.path.join(BASE_DIR, RUNTIME_CONFIG["A6700_AILUT"])
DNG_OUTPUT_DIR = os.path.join(BASE_DIR, RUNTIME_CONFIG["DNG_OUTPUT_DIR"])
TEMP_OUTPUT_DIR = os.path.join(BASE_DIR, RUNTIME_CONFIG["TEMP_OUTPUT_DIR"])
AVIF_OUTPUT_DIR = os.path.join(BASE_DIR, RUNTIME_CONFIG["AVIF_OUTPUT_DIR"])

CATEGORY_DIRS = {
    "thumb": OUTPUT_DIR,
    "xd3": OUTPUT_ORIGIN_DIR,
    "lut": A6700_AILUT,
    "dng": DNG_OUTPUT_DIR,
    "avif": AVIF_OUTPUT_DIR,
}

CATEGORY_URL_ROOTS = {
    "thumb": "/results",
    "xd3": "/origin",
    "lut": "/unmodified",
    "dng": "/dng",
    "avif": "/avif",
}

CATEGORY_THUMB_ROOTS = {
    "thumb": "/results",
    "xd3": "/results",
    "lut": "/unmodified",
    "dng": "/dng",
    "avif": "/results",
}

REQUEST_LOG_FILE = os.path.join(BASE_DIR, "request_log.json")
METADATA_CACHE_FILE = os.path.join(BASE_DIR, "metadata_cache.json")

# 全域執行期狀態
global_queue = None
result_queue = None
loop = None
FOLDER_SUBSCRIBERS = defaultdict(list)
METADATA_CACHE = {}
METADATA_CACHE_DIRTY = False

processing_state = {
    "queue_size": 0,
    "batch_total": 0,
    "batch_current": 0,
    "current_file": "",
    "waiting": False,
}


def init_runtime_environment() -> None:
    """建立必要資料夾並載入快取（延後至啟動期，確保 pytest import 無副作用）。"""
    for directory in [
        INCOMING_DIR,
        UPLOAD_DIR,
        OUTPUT_DIR,
        OUTPUT_ORIGIN_DIR,
        A6700_AILUT,
        DNG_OUTPUT_DIR,
        TEMP_OUTPUT_DIR,
        AVIF_OUTPUT_DIR,
    ]:
        os.makedirs(directory, exist_ok=True)
    load_metadata_cache()


# ==============================================================================
# 2. 安全驗證、路徑防禦與通用工具 (Security & Path Validation)
# ==============================================================================

BLOCKED_PATHS = [
    ".well-known", "solr", "admin", ".git",
    "wp-admin", "phpmyadmin", ".env", "config.php", ".sql",
    "web.config", "web.xml", "axis", "actuator", "swagger",
    "api-docs", "api/swagger", "graphql",
]


def normalize_category(category: str) -> str:
    if not category:
        return ""
    return category.strip().lower()


def category_display_name(category: str) -> str:
    names = {
        "thumb": "縮圖夾",
        "xd3": "XD3 夾",
        "lut": "lut 夾",
        "dng": "DNG 夾",
        "avif": "AVIF 夾",
    }
    return names.get(normalize_category(category), "")


def normalize_folder_id(folder_id: str) -> str:
    if not folder_id:
        return ""
    return folder_id if folder_id.startswith("ROC") else f"ROC{folder_id}"


def extract_year_month(folder_id: str) -> str:
    """從 ROC1150704 或 ROC1150704_low 提取民國年月 YYYMM（如 11507）。"""
    if not folder_id:
        return ""
    if len(folder_id) >= 10 and folder_id.startswith("ROC"):
        date_part = folder_id[3:10]
        return date_part[0:3] + date_part[3:5]
    return ""


def _is_within_directory(root_dir: str, target_path: str) -> bool:
    """使用 commonpath 驗證目標路徑確實位於根目錄內，防止同前綴與 ../ 繞過。"""
    try:
        root_abs = os.path.realpath(os.path.abspath(root_dir))
        target_abs = os.path.realpath(os.path.abspath(target_path))
        return os.path.commonpath([root_abs, target_abs]) == root_abs
    except ValueError:
        # Windows 跨磁碟機（例如 C: 與 D:）會觸發 ValueError，直接視為不安全
        return False


def is_safe_path(rel_path: str) -> bool:
    """驗證相對於 OUTPUT_ORIGIN_DIR 的路徑是否安全。"""
    if not rel_path:
        return True
    if "\x00" in rel_path or os.path.isabs(rel_path) or rel_path.startswith(("/", "\\")):
        return False
    target_path = os.path.join(OUTPUT_ORIGIN_DIR, rel_path)
    return _is_within_directory(OUTPUT_ORIGIN_DIR, target_path)


def is_safe_category_path(category: str, rel_path: str) -> bool:
    """驗證分類目錄下的相對路徑是否安全，防止 Directory Traversal 攻擊。"""
    normalized = normalize_category(category)
    if normalized in {"dxo", "origin"}:
        normalized = "xd3"
    if normalized not in CATEGORY_DIRS:
        return False
    if not rel_path:
        return True
    if "\x00" in rel_path or os.path.isabs(rel_path) or rel_path.startswith(("/", "\\")):
        return False
    root_dir = CATEGORY_DIRS[normalized]
    target_path = os.path.join(root_dir, rel_path)
    return _is_within_directory(root_dir, target_path)


def verify_secret(provided: str, expected: str) -> bool:
    """固定時間密碼比對；若伺服器端未設定密碼（空字串），一律拒絕通過。"""
    if not expected or not provided:
        return False
    return hmac.compare_digest(str(provided), str(expected))


def parse_discord_specs(raw_files: List[str], default_category: str = "xd3") -> list:
    """將 Discord 請求中的檔案規格整理成 (category, rel_path) 列表。"""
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


def log_request(ip: str, endpoint: str, status_code: int) -> None:
    """記錄 HTTP 請求日誌。"""
    try:
        with open(REQUEST_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"[{datetime.now()}] {ip} {endpoint} {status_code}\n")
    except Exception:
        pass


def notify_folder_subscribers(category: str, folder_name: str) -> None:
    """通知所有訂閱該 category+year_month 的 SSE 客戶端。"""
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


def get_extensions_for_category(category: str) -> list:
    category = normalize_category(category)
    if category == "dng":
        return [".dng"]
    if category == "avif":
        return [".avif"]
    return [".jpg"]


def get_folder_list(category: str = "xd3"):
    """獲取指定類別下包含照片的民國日期資料夾。"""
    category = normalize_category(category)
    root_dir = CATEGORY_DIRS.get(category, OUTPUT_ORIGIN_DIR)
    folder_map = {"root": "根目錄 (主資料夾本體)"}
    id_counter = 1
    id_to_path = {"root": ""}

    if not os.path.exists(root_dir):
        return {}, {}

    extensions = get_extensions_for_category(category)
    try:
        for item in sorted(os.listdir(root_dir), reverse=True):
            item_path = os.path.join(root_dir, item)
            if os.path.isdir(item_path) and item.startswith("ROC") and len(item) == 10:
                has_photo = any(
                    any(f.lower().endswith(ext) for ext in extensions)
                    for f in os.listdir(item_path)
                )
                if has_photo:
                    folder_id = f"f_{id_counter}"
                    folder_map[folder_id] = f"民國 {item[3:6]}/{item[6:8]}/{item[8:10]}"
                    id_to_path[folder_id] = item
                    id_counter += 1
    except Exception:
        pass

    return folder_map, id_to_path


def get_category_items(category: str) -> list:
    """取得指定類別的資料夾清單。"""
    category = normalize_category(category)
    items = []
    root_dir = CATEGORY_DIRS.get(category)
    if not root_dir or not os.path.exists(root_dir):
        return items

    extensions = get_extensions_for_category(category)
    try:
        for folder in sorted(os.listdir(root_dir), reverse=True):
            is_valid_folder = (
                (folder.endswith("_low") and len(folder) > 4)
                if category == "thumb"
                else (folder.startswith("ROC") and len(folder) == 10)
            )
            if not is_valid_folder:
                continue
            folder_path = os.path.join(root_dir, folder)
            if not os.path.isdir(folder_path):
                continue
            count = len([
                f for f in os.listdir(folder_path)
                if any(f.lower().endswith(ext) for ext in extensions)
            ])
            if count > 0:
                date_str = folder[3:10]
                display = f"民國 {date_str[0:3]}/{date_str[3:5]}/{date_str[5:7]}"
                items.append({"id": folder, "name": display, "count": count})
    except Exception:
        pass
    return items


# ==============================================================================
# 3. Metadata 解析與批次快取管理 (EXIF / XMP / RAW & Cache)
# ==============================================================================

def load_metadata_cache() -> dict:
    """從磁碟載入 metadata 快取。"""
    global METADATA_CACHE, METADATA_CACHE_DIRTY
    try:
        if os.path.exists(METADATA_CACHE_FILE):
            with open(METADATA_CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                METADATA_CACHE = data
    except Exception as e:
        print(f"⚠️ 載入 metadata cache 失敗: {e}")
        METADATA_CACHE = {}
    METADATA_CACHE_DIRTY = False
    return METADATA_CACHE


def save_metadata_cache() -> None:
    """以原子替換方式將記憶體中的 metadata 快取寫回磁碟。"""
    global METADATA_CACHE_DIRTY
    try:
        tmp_path = f"{METADATA_CACHE_FILE}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(METADATA_CACHE, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, METADATA_CACHE_FILE)
        METADATA_CACHE_DIRTY = False
    except Exception as e:
        print(f"⚠️ 寫入 metadata cache 失敗: {e}")


def flush_metadata_cache() -> None:
    """僅在快取有異動時才寫入磁碟，減少批次掃描時的磁碟 I/O。"""
    if METADATA_CACHE_DIRTY:
        save_metadata_cache()


def get_metadata_cache_signature(file_path: str) -> dict:
    """建立檔案簽名（大小 + 奈秒修改時間）以判斷快取是否有效。"""
    try:
        st = os.stat(file_path)
        return {"size": int(st.st_size), "mtime_ns": int(st.st_mtime_ns)}
    except Exception:
        return {}


def get_cached_metadata(file_path: str):
    """若檔案未改動，直接回傳已快取的 metadata。"""
    if not file_path or not os.path.exists(file_path):
        return None
    abs_path = os.path.abspath(file_path)
    entry = METADATA_CACHE.get(abs_path)
    if not entry:
        return None
    if entry.get("sig") == get_metadata_cache_signature(file_path):
        return entry.get("metadata")
    return None


def set_cached_metadata(file_path: str, metadata: dict, persist: bool = True) -> None:
    """更新快取；批次掃描可傳入 persist=False，結束後再統一 flush。"""
    global METADATA_CACHE_DIRTY
    if not file_path or not os.path.exists(file_path):
        return
    abs_path = os.path.abspath(file_path)
    METADATA_CACHE[abs_path] = {
        "sig": get_metadata_cache_signature(file_path),
        "metadata": metadata,
    }
    METADATA_CACHE_DIRTY = True
    if persist:
        save_metadata_cache()


def get_metadata_source_path(category: str, folder_id: str, filename: str, fallback_path: str) -> str:
    """縮圖與 AVIF 優先讀取對應 XD3 原圖的 EXIF 資訊。"""
    try:
        if category == "thumb":
            xd3_folder = folder_id[:-4] if folder_id.endswith("_low") else folder_id
            candidate = os.path.join(OUTPUT_ORIGIN_DIR, xd3_folder, filename)
        elif category == "avif":
            candidate_name = os.path.splitext(filename)[0] + ".jpg"
            candidate = os.path.join(OUTPUT_ORIGIN_DIR, folder_id, candidate_name)
        else:
            return fallback_path

        if _is_within_directory(OUTPUT_ORIGIN_DIR, candidate) and os.path.exists(candidate):
            return os.path.abspath(candidate)
    except Exception:
        pass
    return fallback_path


def format_file_size(size_bytes: int) -> str:
    """將位元組數格式化為可讀大小字串。"""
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
    """將 EXIF 曝光時間格式化為易讀分數或秒數。"""
    if value in (None, ""):
        return "-"
    try:
        if isinstance(value, (list, tuple)) and len(value) == 2:
            numerator, denominator = value
            value = Fraction(int(numerator), int(denominator))
        else:
            value = Fraction(str(value)).limit_denominator(8000)
    except Exception:
        return str(value)

    if value.denominator == 1:
        return f"{value.numerator} s"
    if value.numerator == 1:
        return f"1/{value.denominator} s"
    return f"{value.numerator}/{value.denominator} s"


def format_aperture(value) -> str:
    """將 EXIF 光圈值格式化為 f/?。"""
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
    """將 EXIF/XMP 拍攝時間格式化為精簡民國日期字串。"""
    if value in (None, ""):
        return "-"
    text = str(value).strip()
    if not text:
        return "-"
    try:
        match = re.search(
            r"(\d{4})[:/-](\d{1,2})[:/-](\d{1,2})(?:[ T](\d{1,2}):(\d{1,2})(?::(\d{1,2}))?)?",
            text,
        )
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
    """將 EXIF 測光模式數值或英文描述轉為中文。"""
    if code is None:
        return "-"
    try:
        c = int(code)
        mapping = {
            0: "未知",
            1: "平均測光",
            2: "中央重點測光",
            3: "點測光",
            4: "多點測光",
            5: "分區測光",
            6: "局部測光",
            255: "其他",
        }
        return mapping.get(c, str(c))
    except Exception:
        pass

    try:
        s = str(code).strip().lower()
        str_map = {
            "center-weighted average": "中央重點測光",
            "centre-weighted": "中央重點測光",
            "center-weighted": "中央重點測光",
            "average": "平均測光",
            "spot": "點測光",
            "multi-spot": "多點測光",
            "pattern": "分區測光",
            "matrix": "分區測光",
            "evaluative": "分區測光",
            "partial": "局部測光",
            "other": "其他",
        }
        for k, v in str_map.items():
            if k in s:
                return v
        return str(code)
    except Exception:
        return str(code)


def _parse_ratio_fnumber(raw_val) -> str:
    val = str(raw_val)
    if val.lower().startswith("f"):
        return val
    if "/" in val:
        parts = val.split("/")
        if len(parts) == 2:
            fv = float(parts[0]) / float(parts[1])
            return format_aperture(fv)
        return val
    return format_aperture(val)


def _parse_focal_tag(focal35_tag, focal_tag):
    if focal35_tag:
        return f"{int(float(str(focal35_tag)))} mm"
    if focal_tag:
        fv = str(focal_tag)
        if "/" in fv:
            parts = fv.split("/")
            if len(parts) == 2:
                return f"{int(float(parts[0]) / float(parts[1]))} mm"
            return fv
        return f"{fv} mm"
    return None


def parse_xmp_fallback(file_path: str) -> dict:
    """從檔案內嵌的 XMP/XML 區塊備援解析 EXIF 欄位。"""
    result = {}
    try:
        with open(file_path, "rb") as f:
            data = f.read()
        text = data.decode("utf-8", errors="ignore")

        def find_tag(patterns):
            for p in patterns:
                m = re.search(p, text, flags=re.IGNORECASE)
                if m:
                    return m.group(1).strip()
            return None

        shutter_raw = find_tag([
            r"<exif:ExposureTime[^>]*>([^<]+)<",
            r"<ExposureTime[^>]*>([^<]+)<",
            r'ExposureTime\s*=\s*"([^"]+)"',
            r"<exif:ShutterSpeedValue[^>]*>([^<]+)<",
        ])
        if shutter_raw:
            result["shutter"] = (
                shutter_raw + " s"
                if "/" in shutter_raw
                else format_exposure_time(shutter_raw)
            )

        aperture_raw = find_tag([
            r"<exif:FNumber[^>]*>([^<]+)<",
            r"<FNumber[^>]*>([^<]+)<",
            r"<aperture[^>]*>([^<]+)<",
            r'FNumber\s*=\s*"([^"]+)"',
        ])
        if aperture_raw:
            result["aperture"] = _parse_ratio_fnumber(aperture_raw)

        iso_raw = find_tag([
            r"<exif:ISOSpeedRatings[^>]*>([^<]+)<",
            r"<ISOSpeedRatings[^>]*>([^<]+)<",
            r"<exif:PhotographicSensitivity[^>]*>([^<]+)<",
            r'PhotographicSensitivity\s*=\s*"([^"]+)"',
            r'ISO\s*=\s*"([^"]+)"',
        ])
        if iso_raw:
            result["iso"] = iso_raw.split(",")[0].strip()

        captured_at = find_tag([
            r"<exif:DateTimeOriginal[^>]*>([^<]+)<",
            r"<DateTimeOriginal[^>]*>([^<]+)<",
            r"<photoshop:DateCreated[^>]*>([^<]+)<",
            r"<xmp:CreateDate[^>]*>([^<]+)<",
            r"<xmp:ModifyDate[^>]*>([^<]+)<",
            r'DateTimeOriginal\s*=\s*"([^"]+)"',
            r'DateCreated\s*=\s*"([^"]+)"',
            r'CreateDate\s*=\s*"([^"]+)"',
        ])
        if captured_at:
            result["capture_datetime"] = format_capture_datetime(captured_at)

        preserved = find_tag([
            r"<xmpMM:PreservedFileName[^>]*>([^<]+)<",
            r"<crs:RawFileName[^>]*>([^<]+)<",
            r'PreservedFileName\s*=\s*"([^"]+)"',
            r'RawFileName\s*=\s*"([^"]+)"',
        ])
        if preserved:
            result["preserved"] = preserved

        focal35_raw = find_tag([
            r"<exif:FocalLengthIn35mmFilm[^>]*>([^<]+)<",
            r"<FocalLengthIn35mmFilm[^>]*>([^<]+)<",
            r'FocalLengthIn35mmFilm\s*=\s*"([^"]+)"',
            r'FocalLengthIn35mm\s*=\s*"([^"]+)"',
        ])
        if focal35_raw:
            try:
                result["focal35"] = f"{int(float(focal35_raw))} mm"
            except Exception:
                result["focal35"] = focal35_raw

        met_raw = find_tag([
            r"<exif:MeteringMode[^>]*>([^<]+)<",
            r"<MeteringMode[^>]*>([^<]+)<",
            r'MeteringMode\s*=\s*"([^"]+)"',
        ])
        if met_raw:
            result["metering"] = map_metering_mode(met_raw)

        return result
    except Exception:
        return {}


def find_original_raw(preserved_name: str) -> str:
    """依 XMP 保留檔名在系統目錄中反查原始 RAW 檔路徑。"""
    if not preserved_name:
        return ""
    target_lower = preserved_name.lower()
    candidates = [
        INCOMING_DIR,
        DNG_OUTPUT_DIR,
        A6700_AILUT,
        OUTPUT_ORIGIN_DIR,
        OUTPUT_DIR,
    ]
    try:
        for root in candidates:
            if not root or not os.path.exists(root):
                continue
            for dirpath, _, filenames in os.walk(root):
                for fn in filenames:
                    if fn == preserved_name or fn.lower() == target_lower:
                        return os.path.join(dirpath, fn)
    except Exception:
        pass
    return ""


def extract_exif_from_raw(raw_path: str) -> dict:
    """使用 exifread 解析 RAW/JPEG 檔案的 EXIF。"""
    out = {}
    if not raw_path or not os.path.exists(raw_path):
        return out
    try:
        import exifread
    except ImportError:
        return out

    try:
        with open(raw_path, "rb") as f:
            tags = exifread.process_file(f, details=False)

        shutter = tags.get("EXIF ExposureTime") or tags.get("EXIF ShutterSpeedValue")
        fnumber = tags.get("EXIF FNumber") or tags.get("EXIF ApertureValue")
        iso = (
            tags.get("EXIF ISOSpeedRatings")
            or tags.get("EXIF PhotographicSensitivity")
            or tags.get("Image PhotographicSensitivity")
        )
        focal35_tag = tags.get("EXIF FocalLengthIn35mmFilm")
        focal_tag = tags.get("EXIF FocalLength")
        metering_tag = tags.get("EXIF MeteringMode")
        captured_at = (
            tags.get("EXIF DateTimeOriginal")
            or tags.get("EXIF DateTimeDigitized")
            or tags.get("Image DateTime")
        )

        if shutter:
            out["shutter"] = str(shutter)
        if fnumber:
            try:
                out["aperture"] = _parse_ratio_fnumber(fnumber)
            except Exception:
                out["aperture"] = str(fnumber)
        if iso:
            out["iso"] = str(iso)
        try:
            focal = _parse_focal_tag(focal35_tag, focal_tag)
            if focal:
                out["focal35"] = focal
        except Exception:
            pass
        if metering_tag:
            out["metering"] = map_metering_mode(str(metering_tag))
        if captured_at:
            out["capture_datetime"] = format_capture_datetime(str(captured_at))
        return out
    except Exception:
        return {}


def get_file_metadata(file_path: str, persist_cache: bool = True) -> dict:
    """四層備援讀取圖片 metadata：Pillow EXIF → exifread → XMP → 原始 RAW。"""
    if not file_path or not os.path.exists(file_path):
        return {
            "shutter": "-",
            "aperture": "-",
            "iso": "-",
            "size": "0 B",
            "focal35": "-",
            "metering": "-",
            "capture_datetime": "-",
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
        "_metadata_version": 5,
    }

    try:
        metadata["size"] = format_file_size(os.path.getsize(file_path))
    except Exception:
        pass

    # 第 1 層：Pillow EXIF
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

                focal35 = exif.get(41989)
                if focal35 not in (None, ""):
                    metadata["focal35"] = (
                        f"{int(focal35)} mm" if str(focal35).isdigit() else str(focal35)
                    )

                met = exif.get(37383)
                if met not in (None, ""):
                    metadata["metering"] = map_metering_mode(met)

                captured_at = exif.get(36867) or exif.get(36868) or exif.get(306)
                if captured_at not in (None, ""):
                    metadata["capture_datetime"] = format_capture_datetime(captured_at)
    except Exception as e:
        print(f"⚠️ 讀取照片 metadata 失敗: {e}")

    def _merge_missing(source_dict: dict) -> None:
        if not source_dict:
            return
        for field in ("shutter", "aperture", "iso", "focal35", "metering", "capture_datetime"):
            if metadata.get(field) in (None, "-") and source_dict.get(field):
                metadata[field] = source_dict[field]

    # 第 2 層：exifread (JPEG)
    if file_path.lower().endswith((".jpg", ".jpeg")):
        _merge_missing(extract_exif_from_raw(file_path))

    # 第 3 & 4 層：XMP 備援與反查原始 RAW
    needs_fallback = any(
        metadata.get(field) in (None, "-")
        for field in ("shutter", "aperture", "iso", "capture_datetime")
    )
    if needs_fallback:
        xmp = parse_xmp_fallback(file_path)
        _merge_missing(xmp)
        preserved = xmp.get("preserved") if isinstance(xmp, dict) else None
        still_missing = any(
            metadata.get(field) in (None, "-")
            for field in ("shutter", "aperture", "iso", "capture_datetime")
        )
        if preserved and still_missing:
            raw_path = find_original_raw(preserved)
            if raw_path:
                _merge_missing(extract_exif_from_raw(raw_path))

    if metadata.get("capture_datetime") in (None, "-"):
        try:
            mtime_str = datetime.fromtimestamp(os.path.getmtime(file_path)).strftime(
                "%Y:%m:%d %H:%M:%S"
            )
            metadata["capture_datetime"] = format_capture_datetime(mtime_str)
        except Exception:
            pass

    set_cached_metadata(file_path, metadata, persist=persist_cache)
    return metadata


# ==============================================================================
# 4. 影像處理管線與非同步 Discord 通知 (Image Pipeline & Discord Client)
# ==============================================================================

def close_dxo() -> None:
    """強制結束 DxO PureRAW 處理程序。"""
    print("[系統] 正在關閉 DXO...")
    try:
        subprocess.run(["taskkill", "/F", "/IM", "PureRAWv6.exe"], capture_output=True)
    except Exception as e:
        print(f"[錯誤] 關閉 DXO 時發生問題: {e}")


def _post_discord_webhook(webhook_url: str, file_paths: list, custom_message: str) -> dict:
    """同步執行 Discord Webhook multipart 上傳，搭配 ExitStack 確保安全關閉檔案。"""
    with ExitStack() as stack:
        files_payload = {}
        success_count = 0
        for i, file_path in enumerate(file_paths):
            try:
                filename = os.path.basename(file_path)
                fh = stack.enter_context(open(file_path, "rb"))
                mime_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
                files_payload[f"file{i}"] = (filename, fh, mime_type)
                success_count += 1
            except Exception:
                continue

        if success_count == 0:
            return {"status": "error", "message": "找不到任何安全檔案"}

        payload = {"content": custom_message} if custom_message else {}
        timeout_sec = 3 + success_count * 4
        response = requests.post(
            webhook_url, data=payload, files=files_payload, timeout=timeout_sec
        )
        if response.status_code in (200, 204):
            return {"status": "success", "count": success_count}
        return {"status": "error", "message": f"Discord 回傳錯誤: {response.status_code}"}


async def send_to_discord(rel_paths, channel_name: str, custom_message: str = "") -> dict:
    """非同步發送照片到 Discord 頻道（透過 to_thread 避免阻塞事件迴圈）。"""
    webhook_url = DISCORD_CHANNELS.get(channel_name)
    if not webhook_url:
        return {"status": "error", "message": "找不到該頻道"}

    valid_file_paths = []
    for spec in rel_paths:
        if isinstance(spec, (tuple, list)) and len(spec) == 2:
            category, rel_path = spec
        elif "|" in str(spec):
            category, rel_path = str(spec).split("|", 1)
        else:
            category, rel_path = "xd3", str(spec)

        category = normalize_category(category) or "xd3"
        rel_path = str(rel_path).strip()
        if not rel_path or not is_safe_category_path(category, rel_path):
            continue

        root_dir = CATEGORY_DIRS.get(category)
        if not root_dir:
            continue

        file_path = os.path.abspath(os.path.join(root_dir, rel_path))
        if os.path.isfile(file_path):
            valid_file_paths.append(file_path)

    if not valid_file_paths:
        return {"status": "error", "message": "找不到任何安全檔案"}

    try:
        result = await asyncio.to_thread(
            _post_discord_webhook, webhook_url, valid_file_paths, custom_message
        )
        if result.get("status") == "success":
            return {
                "status": "success",
                "message": f"成功發送 {result['count']} 張照片到「{channel_name}」",
            }
        return result
    except Exception as e:
        return {"status": "error", "message": f"發送失敗: {str(e)}"}


def _encode_avif_bytes(img: Image.Image, quality: int, icc: bytes) -> bytes:
    """以統一參數將 Pillow 影像編碼為 AVIF 位元組。"""
    bio = io.BytesIO()
    img.save(
        bio,
        format="AVIF",
        quality=quality,
        max_threads=4,
        speed=7,
        tile_rows=1,
        tile_cols=1,
        icc_profile=icc,
    )
    return bio.getvalue()


def convert_jpg_to_avif(
    src_jpg_path: str,
    avif_root: str,
    target_bytes: int = int(11.7 * 1024 * 1024),
    max_bytes: int = int(11.9 * 1024 * 1024),
) -> bool:
    """將 JPG 轉為不降解析度的 AVIF；改用二分搜尋將編碼次數由 21 次降至約 1~6 次。"""
    try:
        if not os.path.exists(src_jpg_path):
            return False

        dirname = os.path.dirname(src_jpg_path)
        filename = os.path.basename(src_jpg_path)

        roc_folder = None
        for part in reversed(dirname.split(os.sep)):
            if part.startswith("ROC"):
                roc_folder = part
                break
        if not roc_folder:
            today = datetime.now()
            roc_year = str(today.year - 1911).zfill(3)
            roc_folder = f"ROC{roc_year}{today.month:02d}{today.day:02d}"

        target_dir = os.path.join(avif_root, roc_folder)
        os.makedirs(target_dir, exist_ok=True)
        target_path = os.path.join(target_dir, os.path.splitext(filename)[0] + ".avif")

        with Image.open(src_jpg_path) as src_img:
            img = src_img.convert("RGB")

        srgb = ImageCms.createProfile("sRGB")
        icc = ImageCms.ImageCmsProfile(srgb).tobytes()

        qualities_asc = [
            20, 25, 30, 35, 40, 45, 50, 55, 60, 65,
            70, 75, 80, 85, 90, 95, 96, 97, 98, 99, 100,
        ]

        best_result = None
        best_diff = None
        fallback_result = None
        saved_scale = 1.0

        def _record_candidate(q: int, payload: bytes) -> int:
            nonlocal best_result, best_diff, fallback_result
            size = len(payload)
            if size <= max_bytes:
                diff = abs(size - target_bytes)
                if best_result is None or diff < best_diff:
                    best_result = (q, payload, size)
                    best_diff = diff
            if fallback_result is None or size < fallback_result[2]:
                fallback_result = (q, payload, size)
            return size

        # 快速路徑：先測最高品質 q=100，若已小於等於目標體積直接採用（只需編碼 1 次）
        top_q = qualities_asc[-1]
        top_bytes = _encode_avif_bytes(img, top_q, icc)
        top_size = _record_candidate(top_q, top_bytes)

        if top_size > target_bytes:
            low, high = 0, len(qualities_asc) - 2
            while low <= high:
                mid = (low + high) // 2
                q = qualities_asc[mid]
                payload = _encode_avif_bytes(img, q, icc)
                size = _record_candidate(q, payload)
                if size > max_bytes or size > target_bytes:
                    high = mid - 1
                else:
                    low = mid + 1

        if best_result is not None:
            saved_quality, output_bytes, _ = best_result
        elif fallback_result is not None and fallback_result[2] <= max_bytes:
            saved_quality, output_bytes, _ = fallback_result
        else:
            q10_bytes = _encode_avif_bytes(img, 10, icc)
            if fallback_result is None or len(q10_bytes) < fallback_result[2]:
                saved_quality, output_bytes = 10, q10_bytes
            else:
                saved_quality, output_bytes, _ = fallback_result

        with open(target_path, "wb") as f:
            f.write(output_bytes)

        try:
            output_size = os.path.getsize(target_path)
            log_path = os.path.join(avif_root, "avif_conversion.log")
            with open(log_path, "a", encoding="utf-8") as logf:
                logf.write(
                    f"{datetime.now().isoformat()}\t{src_jpg_path}\t{target_path}"
                    f"\tquality={saved_quality}\tscale={saved_scale}\tsize={output_size}\n"
                )
        except Exception:
            pass

        return True
    except Exception as e:
        print(f"❌ convert_jpg_to_avif error: {e}")
        return False


async def shrink_and_archive_image(file_path: str) -> bool:
    """從 TEMP_OUTPUT_DIR 讀取 JPG，產生縮圖、AVIF 並歸檔至民國日期目錄。"""
    attempts = 0
    while attempts < 5:
        today = datetime.now()
        roc_year = str(today.year - 1911).zfill(3)
        roc_date_folder = f"ROC{roc_year}{today.month:02d}{today.day:02d}"

        archive_dir = os.path.join(OUTPUT_ORIGIN_DIR, roc_date_folder)
        os.makedirs(archive_dir, exist_ok=True)
        try:
            await asyncio.sleep(3)
            if not os.path.exists(file_path):
                return False

            filename = os.path.basename(file_path)

            # 使用 context manager 確保 Windows 立即釋放檔案鎖定
            with Image.open(file_path) as img:
                original_width, original_height = img.size
                new_size = (max(1, original_width // 4), max(1, original_height // 4))
                small_img = img.resize(new_size, Image.Resampling.LANCZOS)

                thumb_dir = os.path.join(OUTPUT_DIR, roc_date_folder + "_low")
                os.makedirs(thumb_dir, exist_ok=True)
                thumb_path = os.path.join(thumb_dir, filename)
                small_img.save(thumb_path, quality=90)

            for _ in range(3):
                try:
                    avif_root = CATEGORY_DIRS.get("avif")
                    if avif_root:
                        await asyncio.to_thread(convert_jpg_to_avif, file_path, avif_root)
                        print(f"✅ 產生 AVIF 成功: {file_path}")
                    break
                except Exception as e:
                    print(f"⚠️ 產生 AVIF 失敗: {e}")
                    await asyncio.sleep(2)

            archive_path = os.path.join(archive_dir, filename)
            shutil.copy(file_path, archive_path)
            print(f"✅ 已處理: {filename} → {roc_date_folder} / {roc_date_folder}_low")

            retries = 10
            while os.path.exists(file_path) and retries > 0:
                try:
                    os.remove(file_path)
                except Exception:
                    pass
                await asyncio.sleep(1)
                retries -= 1

            if os.path.exists(file_path):
                print(f"❌ 警告：XD3JPG 暫時無法清除（被程式鎖定）：{filename}")
            else:
                print(f"✅ XD3JPG 已轉移並於暫存區清除: {filename} → {roc_date_folder}")
            return True
        except Exception as e:
            print(f"❌ 圖像處理失敗({attempts}): {e} === {file_path}")
            attempts += 1

    print(f"❌ 圖像處理失敗超過 5 次，放棄: {file_path}")
    return False


async def process_dng_file(dng_file_path: str) -> bool:
    """將處理完成的 DNG 轉移到 DNG_OUTPUT_DIR 民國日期目錄。"""
    try:
        if not os.path.exists(dng_file_path):
            return False

        if not await wait_for_file_ready(dng_file_path):
            print(f"⚠️ DNG 檔案讀取逾時，仍嘗試轉移: {os.path.basename(dng_file_path)}")

        filename = os.path.basename(dng_file_path)
        today = datetime.now()
        roc_year = str(today.year - 1911).zfill(3)
        roc_date_folder = f"ROC{roc_year}{today.month:02d}{today.day:02d}"

        dng_dir = os.path.join(DNG_OUTPUT_DIR, roc_date_folder)
        os.makedirs(dng_dir, exist_ok=True)

        dng_output_path = os.path.join(dng_dir, filename)
        shutil.copy(dng_file_path, dng_output_path)

        retries = 10
        while os.path.exists(dng_file_path) and retries > 0:
            try:
                os.remove(dng_file_path)
            except Exception:
                pass
            await asyncio.sleep(1)
            retries -= 1

        if os.path.exists(dng_file_path):
            print(f"❌ 警告：DNG 暫時無法清除（被程式鎖定）：{filename}")
        else:
            print(f"✅ DNG 已轉移並於暫存區清除: {filename} → {roc_date_folder}")
        return True
    except Exception as e:
        print(f"❌ DNG 轉移失敗: {e}")
        return False


# ==============================================================================
# 5. 檔案監控與背景自動化 Worker (Watchdog, WebDAV Readiness & DxO Robot)
# ==============================================================================

class FolderMonitor(FileSystemEventHandler):
    def on_created(self, event):
        if not event.is_directory and event.src_path.lower().endswith((".arw", ".dng")):
            print(f"📂 偵測到資料夾新檔: {os.path.basename(event.src_path)}")
            if global_queue is not None and loop is not None:
                asyncio.run_coroutine_threadsafe(
                    global_queue.put((event.src_path, os.path.basename(event.src_path))),
                    loop,
                )


class ResultMonitor(FileSystemEventHandler):
    """監測 TEMP_OUTPUT_DIR 的新生成 JPG / DNG 檔案。"""

    def on_created(self, event):
        if event.is_directory:
            return
        file_path = event.src_path
        kind = get_result_file_kind(file_path)
        if kind == "jpg" and result_queue is not None and loop is not None:
            print(f"📸 偵測到新結果: {os.path.basename(file_path)}")
            asyncio.run_coroutine_threadsafe(result_queue.put(file_path), loop)
        elif kind == "dng" and loop is not None:
            print(f"📦 偵測到新 DNG 結果: {os.path.basename(file_path)}")
            asyncio.run_coroutine_threadsafe(process_dng_file(file_path), loop)


async def wait_for_file_ready(
    file_path: str,
    timeout: float = 1200,
    check_interval: float = 2,
    stable_threshold: int = 30,
) -> bool:
    """
    三重檔案就緒檢測：
    1) 檔案大小與修改時間連續 3 次靜止；
    2) 作業系統讀寫模式鎖定測試（open r+）；
    3) rawpy.imread 結構真實解碼（防範半殘檔）。
    若連續 stable_threshold 次檔案毫無進展且驗證持續失敗，則觸發卡死熔斷。
    """
    last_size = -1
    last_mtime = -1
    unchanged_count = 0
    start_time = time.time()

    while time.time() - start_time < timeout:
        if not os.path.exists(file_path):
            print(f"❌ [檢測系統] 檔案在中途消失: {os.path.basename(file_path)}")
            return False

        try:
            current_size = os.path.getsize(file_path)
            current_mtime = os.path.getmtime(file_path)

            if current_size > 0:
                if current_size == last_size and current_mtime == last_mtime:
                    unchanged_count += 1

                    # 門檻 1：連續 3 次無變動即嘗試實質完整性驗證
                    if unchanged_count >= 3:
                        try:
                            with open(file_path, "r+b"):
                                pass
                            if rawpy is not None:
                                with rawpy.imread(file_path):
                                    pass
                            return True
                        except Exception:
                            # 驗證失敗時保留 unchanged_count，讓連續停滯能觸發門檻 2 熔斷
                            pass

                    # 門檻 2：死亡宣告（連續多次毫無進展且驗證皆失敗）
                    if unchanged_count >= stable_threshold:
                        print(
                            f"⚠️ [檢測系統] 確定卡死：連續 {unchanged_count * check_interval:.1f} 秒"
                            "毫無進展且驗證失敗。"
                        )
                        return False
                else:
                    # 檔案大小或時間仍有變動，代表傳輸持續進行中，歸零停滯計數
                    unchanged_count = 0

                last_size = current_size
                last_mtime = current_mtime
        except (OSError, IOError):
            unchanged_count = 0
            last_size = -1
            last_mtime = -1

        await asyncio.sleep(check_interval)

    print(f"⏱️ [檢測系統] 總傳輸超時（超過 {timeout} 秒），放棄該檔案。")
    return False


async def result_processor_worker() -> None:
    """後台 Worker：專門處理 JPG 縮圖、AVIF 轉檔與歸檔。"""
    while True:
        file_path = None
        try:
            file_path = await result_queue.get()
            await shrink_and_archive_image(file_path)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"❌ JPG 處理異常: {e}")
        finally:
            if file_path is not None:
                result_queue.task_done()


async def dxo_robot_worker() -> None:
    """背景機器人：動態批次蒐集 RAW 檔並驅動 DxO PureRAW 降噪。"""
    await asyncio.sleep(1)

    while True:
        file_paths = []
        ready_file_paths = []
        try:
            # 第 1 步：非阻塞蒐集佇列中已有的檔案
            for _ in range(BATCH_SIZE):
                try:
                    item_path, original_name = global_queue.get_nowait()
                    file_paths.append((item_path, original_name))
                except asyncio.QueueEmpty:
                    break

            processing_state["queue_size"] = global_queue.qsize()
            processing_state["batch_total"] = len(file_paths)
            processing_state["batch_current"] = 0
            processing_state["waiting"] = len(file_paths) < BATCH_SIZE

            # 第 2 步：未滿 BATCH_SIZE 時等待新檔案或超時
            if len(file_paths) < BATCH_SIZE:
                while len(file_paths) < BATCH_SIZE:
                    try:
                        item_path, original_name = await asyncio.wait_for(
                            global_queue.get(),
                            timeout=WAIT_TIMEOUT,
                        )
                        file_paths.append((item_path, original_name))
                        print(f"   ➕ 新檔案進來: {original_name} (共 {len(file_paths)} 張)")
                    except asyncio.TimeoutError:
                        break

            if not file_paths:
                continue

            processing_state["queue_size"] = global_queue.qsize()
            processing_state["batch_total"] = len(file_paths)
            processing_state["waiting"] = False

            print(f"\n🚀 本批次蒐集 {len(file_paths)} 張檔案，進行就緒驗證...")

            # 第 3 步：逐檔執行三重就緒檢查
            for idx, (file_path, original_name) in enumerate(file_paths, start=1):
                processing_state["batch_current"] = idx
                processing_state["current_file"] = original_name
                print(f"📡 檢查檔案: {original_name}...")
                if not await wait_for_file_ready(file_path):
                    print(f"⚠️ 檔案異常或卡死，已自動跳過: {original_name}")
                    continue
                ready_file_paths.append((file_path, original_name))

            print(
                f"✅ 檢查完畢。成功就緒: {len(ready_file_paths)} 張，"
                f"跳過: {len(file_paths) - len(ready_file_paths)} 張。"
            )

            # 若整批皆為壞檔，跳過啟動 DxO 與 GUI 點擊
            if not ready_file_paths:
                print("⚠️ 本批次無可用檔案，略過啟動 DxO。")
                continue

            # 第 4 步：批次啟動 DxO 與 GUI 自動點擊
            args = [DXO_PATH] + [fp for fp, _ in ready_file_paths]
            file_names = " ".join(os.path.basename(fp) for fp, _ in ready_file_paths)
            print(f"📋 命令: {DXO_PATH} {file_names}")

            await asyncio.sleep(0.5)
            subprocess.Popen(args)
            await asyncio.sleep(TIME_TO_OPEN)

            if pyautogui is not None:
                pyautogui.click(BTN_X1, BTN_Y1)
                await asyncio.sleep(3.5)
                pyautogui.click(BTN_X2, BTN_Y2)
            else:
                print("⚠️ 未載入 pyautogui，略過 GUI 點擊。")

            total_wait_time = 8 + TIME_PER_PHOTO * len(ready_file_paths)
            print(f"⏳ 正在批量降噪 {len(ready_file_paths)} 張 ({total_wait_time} 秒)...")
            await asyncio.sleep(total_wait_time)

            await asyncio.to_thread(close_dxo)
            await asyncio.sleep(TIME_PER_PHOTO3)

            print(f"✅ 批次完成：{len(ready_file_paths)} 張檔案已處理 → JPG 進入歸檔")
            await asyncio.sleep(TIME_PER_PHOTO2)

        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"❌ 機器人異常: {e}")
        finally:
            # 清理來自網頁上傳的暫存檔案
            for file_path, _ in file_paths:
                if _is_within_directory(UPLOAD_DIR, file_path) and os.path.exists(file_path):
                    try:
                        os.remove(file_path)
                    except Exception:
                        pass

            # 確保本批次取出的每一個佇列項目皆正確記帳 task_done
            for _ in file_paths:
                try:
                    global_queue.task_done()
                except ValueError:
                    break

            processing_state["queue_size"] = global_queue.qsize() if global_queue else 0
            processing_state["batch_total"] = 0
            processing_state["batch_current"] = 0
            processing_state["current_file"] = ""
            processing_state["waiting"] = False


# ==============================================================================
# 6. FastAPI 應用生命週期與中介層 (App Lifespan & Middleware)
# ==============================================================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    global global_queue, result_queue, loop
    init_runtime_environment()

    loop = asyncio.get_running_loop()
    global_queue = asyncio.Queue()
    result_queue = asyncio.Queue()

    observer = None
    result_observer = None
    raw_worker_task = None
    result_worker_tasks = []

    if not BACKGROUND_PROCESSING_ENABLED:
        print("ℹ️ 背景自動處理已停用，僅啟動 Web UI 與 API。")
        try:
            yield
        finally:
            flush_metadata_cache()
        return

    observer = Observer()
    observer.schedule(FolderMonitor(), INCOMING_DIR, recursive=False)
    observer.start()

    result_observer = Observer()
    result_observer.schedule(ResultMonitor(), TEMP_OUTPUT_DIR, recursive=False)
    result_observer.start()

    raw_worker_task = asyncio.create_task(dxo_robot_worker())
    result_worker_tasks = [asyncio.create_task(result_processor_worker()) for _ in range(2)]

    print("✅ 系統就緒：RAW 處理和 JPG 歸檔隨 main 啟動與關閉")
    try:
        yield
    finally:
        flush_metadata_cache()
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
        tasks_to_await = [t for t in [raw_worker_task, *result_worker_tasks] if t is not None]
        if tasks_to_await:
            await asyncio.gather(*tasks_to_await, return_exceptions=True)


app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def security_middleware(request: Request, call_next):
    """安全中介層：攔截常見掃描探測並加上基礎安全標頭。"""
    client_ip = request.client.host if request.client else "unknown"
    path = request.url.path.lower()

    if any(blocked in path for blocked in BLOCKED_PATHS):
        print(f"🔴 阻止掃描探測: {request.method} {request.url.path} | IP: {client_ip}")
        log_request(client_ip, request.url.path, 403)
        return JSONResponse({"error": "Access Denied"}, status_code=403)

    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    log_request(client_ip, request.url.path, response.status_code)
    return response


app.mount("/results", StaticFiles(directory=OUTPUT_DIR, check_dir=False), name="results")
app.mount("/dng", StaticFiles(directory=DNG_OUTPUT_DIR, check_dir=False), name="dng")
app.mount("/unmodified", StaticFiles(directory=A6700_AILUT, check_dir=False), name="unmodified")

templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))


# ==============================================================================
# 7. 頁面與 API 路由 (Web Pages & REST / SSE Endpoints)
# ==============================================================================

@app.get("/favicon.ico", response_class=PlainTextResponse)
async def favicon_route():
    return PlainTextResponse("", status_code=204)


@app.get("/origin/{path_param:path}")
async def get_origin_file(path_param: str, request: Request):
    raw_uri = request.url.path
    decoded_path = urllib.parse.unquote(raw_uri)
    clean_path = decoded_path.split("?")[0].split("？")[0]
    relative_path = clean_path.split("/origin/")[-1].replace("/", os.sep)

    if not is_safe_category_path("dxo", relative_path):
        raise HTTPException(status_code=400, detail="Invalid Path")

    file_path = os.path.join(OUTPUT_ORIGIN_DIR, relative_path)
    if os.path.isfile(file_path):
        response = FileResponse(file_path, media_type="image/jpeg")
        filename = os.path.basename(file_path)
        quoted_utf8 = urllib.parse.quote(filename)
        ascii_fallback = filename.encode("ascii", "ignore").decode("ascii") or "image.jpg"
        response.headers["Content-Disposition"] = (
            f'inline; filename="{ascii_fallback}"; filename*=UTF-8\'\'{quoted_utf8}'
        )
        response.headers["Access-Control-Allow-Origin"] = "*"
        return response

    raise HTTPException(status_code=404, detail="File Not Found")


@app.get("/avif/{path_param:path}")
async def get_avif_file(path_param: str, request: Request):
    raw_uri = request.url.path
    decoded_path = urllib.parse.unquote(raw_uri)
    clean_path = decoded_path.split("?")[0].split("？")[0]
    relative_path = clean_path.split("/avif/")[-1].replace("/", os.sep)

    if not is_safe_category_path("avif", relative_path):
        raise HTTPException(status_code=400, detail="Invalid Path")

    file_path = os.path.join(CATEGORY_DIRS["avif"], relative_path)
    if os.path.isfile(file_path):
        response = FileResponse(file_path, media_type="image/avif")
        response.headers["Access-Control-Allow-Origin"] = "*"
        return response

    raise HTTPException(status_code=404, detail="File Not Found")


@app.get("/archives")
async def get_archives():
    """獲取所有民國日期資料夾。"""
    archives = []
    try:
        for folder in os.listdir(OUTPUT_ORIGIN_DIR):
            folder_path = os.path.join(OUTPUT_ORIGIN_DIR, folder)
            if os.path.isdir(folder_path) and folder.startswith("ROC") and len(folder) == 10:
                file_count = len([f for f in os.listdir(folder_path) if f.lower().endswith(".jpg")])
                display_name = f"民國 {folder[3:6]}/{folder[6:8]}/{folder[8:10]}"
                archives.append({"date": folder, "display": display_name, "count": file_count})
        archives.sort(key=lambda x: x["date"], reverse=True)
    except Exception:
        pass
    return {"archives": archives}


@app.get("/debug-archives")
async def debug_archives():
    """調試端點：查看資料夾掃描情況。"""
    debug_info = {
        "OUTPUT_ORIGIN_DIR": OUTPUT_ORIGIN_DIR,
        "OUTPUT_ORIGIN_DIR_exists": os.path.exists(OUTPUT_ORIGIN_DIR),
        "all_items": [],
        "roc_folders": [],
        "roc_folders_detail": [],
    }
    try:
        items = os.listdir(OUTPUT_ORIGIN_DIR)
        debug_info["all_items"] = items
        for folder in items:
            folder_path = os.path.join(OUTPUT_ORIGIN_DIR, folder)
            if os.path.isdir(folder_path) and folder.startswith("ROC") and len(folder) == 10:
                try:
                    all_files = os.listdir(folder_path)
                    jpg_files = [f for f in all_files if f.lower().endswith(".jpg")]
                    debug_info["roc_folders"].append(folder)
                    debug_info["roc_folders_detail"].append({
                        "folder": folder,
                        "jpg_count": len(jpg_files),
                        "all_files": all_files,
                    })
                except Exception as e:
                    debug_info["roc_folders_detail"].append({"folder": folder, "error": str(e)})
    except Exception as e:
        debug_info["error"] = str(e)
    return debug_info


@app.get("/archives/{date}")
async def get_archive_files(date: str):
    """獲取特定民國日期資料夾中的檔案。"""
    if not is_safe_path(date):
        return JSONResponse({"error": "非法路徑", "files": []}, status_code=400)

    archive_path = os.path.join(OUTPUT_ORIGIN_DIR, date)
    if not os.path.isdir(archive_path):
        return {"error": "資料夾不存在", "files": []}

    files = []
    try:
        for f in os.listdir(archive_path):
            if f.lower().endswith(".jpg"):
                full_path = os.path.join(archive_path, f)
                size_kb = os.path.getsize(full_path) / 1024
                thumb_path = os.path.join(date + "_low", f).replace("\\", "/")
                files.append({
                    "name": f,
                    "date": date,
                    "size": f"{size_kb:.1f}KB" if size_kb < 1024 else f"{size_kb / 1024:.1f}MB",
                    "thumb_path": thumb_path,
                })
        files.sort(key=lambda x: os.path.getmtime(os.path.join(archive_path, x["name"])), reverse=True)
    except Exception as e:
        print(f"❌ 獲取資料夾檔案失敗: {e}")
    return {"files": files}


@app.get("/reindex")
async def reindex():
    return {"status": "success", "message": "已觸發重新掃描"}


@app.get("/thumbnails")
async def get_thumbnails():
    """獲取所有縮圖列表。"""
    files = []
    try:
        if os.path.exists(OUTPUT_DIR):
            for folder in os.listdir(OUTPUT_DIR):
                if folder.endswith("_low") and len(folder) > 4:
                    folder_path = os.path.join(OUTPUT_DIR, folder)
                    if os.path.isdir(folder_path):
                        for f in os.listdir(folder_path):
                            if f.lower().endswith(".jpg"):
                                full_path = os.path.join(folder_path, f)
                                if os.path.isfile(full_path):
                                    size_kb = os.path.getsize(full_path) / 1024
                                    rel_path = os.path.join(folder, f).replace("\\", "/")
                                    files.append({
                                        "name": f,
                                        "path": rel_path,
                                        "size": (
                                            f"{size_kb:.1f}KB"
                                            if size_kb < 1024
                                            else f"{size_kb / 1024:.1f}MB"
                                        ),
                                    })
        files.sort(key=lambda x: x["name"], reverse=True)
    except Exception as e:
        print(f"❌ 獲取縮略圖失敗: {e}")
    return {"files": files}


@app.get("/verify")
async def verify_integrity():
    """比對縮圖、歸檔與待處理 RAW，若有漏檔則直接補入非同步佇列。"""
    verification = {
        "raw_processed": 0,
        "thumb_count": 0,
        "archive_count": 0,
        "unprocessed": [],
        "status": "ok",
    }

    try:
        thumb_files = []
        thumb_basenames = set()
        if os.path.exists(OUTPUT_DIR):
            for folder in os.listdir(OUTPUT_DIR):
                if folder.endswith("_low") and len(folder) > 4:
                    folder_path = os.path.join(OUTPUT_DIR, folder)
                    if os.path.isdir(folder_path):
                        for f in os.listdir(folder_path):
                            if f.lower().endswith(".jpg"):
                                thumb_files.append(f)
                                thumb_basenames.add(os.path.splitext(f)[0])
        verification["thumb_count"] = len(thumb_files)

        archive_count = 0
        archive_details = {}
        if os.path.exists(OUTPUT_ORIGIN_DIR):
            for folder in os.listdir(OUTPUT_ORIGIN_DIR):
                folder_path = os.path.join(OUTPUT_ORIGIN_DIR, folder)
                if os.path.isdir(folder_path) and folder.startswith("ROC") and len(folder) == 10:
                    archive_files = [f for f in os.listdir(folder_path) if f.lower().endswith(".jpg")]
                    archive_count += len(archive_files)
                    display_name = f"{folder[3:6]}/{folder[6:8]}/{folder[8:10]}"
                    archive_details[display_name] = len(archive_files)

        verification["archive_count"] = archive_count
        verification["archive_details"] = archive_details
        verification["raw_processed"] = archive_count

        unprocessed_files = []
        if os.path.isdir(INCOMING_DIR):
            for raw_file in os.listdir(INCOMING_DIR):
                if raw_file.lower().endswith((".arw", ".dng")):
                    raw_basename = os.path.splitext(raw_file)[0]
                    found = any(tb.startswith(raw_basename) for tb in thumb_basenames)
                    if not found:
                        full_path = os.path.join(INCOMING_DIR, raw_file)
                        unprocessed_files.append({"name": raw_file, "path": full_path})
                        print(f"⚠️ 發現未處理 RAW 檔案: {raw_file}，重新加入隊列")
                        if global_queue is not None:
                            await global_queue.put((full_path, raw_file))

        verification["unprocessed"] = [f["name"] for f in unprocessed_files]

        if verification["thumb_count"] != archive_count:
            verification["status"] = "mismatch"
            verification["message"] = (
                f"❌ 不匹配：縮略圖 {verification['thumb_count']} 張，原始檔案 {archive_count} 張"
            )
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
        "waiting": processing_state["waiting"],
    }


@app.get("/categories")
async def get_categories():
    """獲取四大類別：縮圖夾、XD3夾、lut夾、AVIF夾。"""
    category_meta = [
        ("thumb", "縮圖夾"),
        ("xd3", "XD3夾"),
        ("lut", "lut夾"),
        ("avif", "AVIF夾"),
    ]
    categories = {}
    for key, label in category_meta:
        items = get_category_items(key)
        categories[key] = {"name": label, "count": len(items), "items": items}
    return categories


@app.get("/api/category-years/{category}")
async def get_category_years(category: str):
    """獲取指定類別的民國年月列表。"""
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

        year_month_list = [
            {"id": ym, "name": f"民國 {int(ym[:3]):03d}年 {int(ym[3:5]):02d}月"}
            for ym in sorted(year_months, reverse=True)
        ]
        return {"years": year_month_list}
    except Exception as e:
        print(f"❌ 獲取類別年月失敗: {e}")
        return {"error": str(e), "years": []}


@app.get("/api/category-folders/{category}/{year_month}")
async def get_category_folders(category: str, year_month: str):
    """獲取指定類別與年月下的日期資料夾列表。"""
    category = normalize_category(category)
    if category not in CATEGORY_DIRS:
        return {"error": "未知的類別", "folders": []}
    if ".." in year_month or year_month.startswith(("/", "\\")):
        return {"error": "非法參數", "folders": []}

    root_dir = CATEGORY_DIRS[category]
    extensions = get_extensions_for_category(category)
    folders = []

    try:
        _, id_to_path = get_folder_list(category)
        path_to_id = {v: k for k, v in id_to_path.items()}

        if os.path.exists(root_dir):
            for folder in os.listdir(root_dir):
                if extract_year_month(folder) != year_month:
                    continue
                folder_path = os.path.join(root_dir, folder)
                if not os.path.isdir(folder_path):
                    continue
                count = len([
                    f for f in os.listdir(folder_path)
                    if any(f.lower().endswith(ext) for ext in extensions)
                ])
                if count > 0:
                    if len(folder) >= 10 and folder.startswith("ROC"):
                        display = f"民國 {folder[3:6]}/{folder[6:8]}/{folder[8:10]}"
                    else:
                        display = folder
                    folders.append({
                        "id": path_to_id.get(folder, folder),
                        "path": folder,
                        "name": display,
                        "count": count,
                    })

        folders.sort(key=lambda x: x["path"], reverse=True)
        return {"folders": folders}
    except Exception as e:
        print(f"❌ 獲取類別資料夾失敗: {e}")
        return {"error": str(e), "folders": []}


@app.post("/api/create-folder")
async def api_create_folder(req: Request):
    """在指定類別根目錄下建立子資料夾。"""
    try:
        data = await req.json()
        category = normalize_category(data.get("category"))
        folder_name = str(data.get("folder") or "").strip()

        if category not in CATEGORY_DIRS:
            return JSONResponse({"status": "error", "message": "未知的類別"}, status_code=400)
        if not folder_name or not is_safe_category_path(category, folder_name):
            return JSONResponse({"status": "error", "message": "非法的資料夾名稱"}, status_code=400)

        root = CATEGORY_DIRS[category]
        target = os.path.abspath(os.path.join(root, folder_name))
        os.makedirs(target, exist_ok=True)
        notify_folder_subscribers(category, os.path.basename(target))
        return {"status": "success", "message": "資料夾已建立", "path": target}
    except Exception as e:
        print(f"❌ 建立資料夾失敗: {e}")
        return JSONResponse({"status": "error", "message": str(e)}, status_code=500)


@app.get("/api/folder/{folder_id}")
async def api_get_folder_files(folder_id: str, category: str = "xd3"):
    """獲取特定資料夾中的照片清單（單一註冊，避免重複路由）。"""
    return await get_folder_files(folder_id, category)


async def get_folder_files(folder_id: str, category: str = "xd3"):
    """獲取特定資料夾中的照片（批次更新快取後統一 flush）。"""
    category = normalize_category(category)
    root_dir = CATEGORY_DIRS.get(category, OUTPUT_ORIGIN_DIR)
    _, id_to_path = get_folder_list(category)
    if folder_id not in id_to_path:
        return {"error": "資料夾不存在", "files": []}

    target_rel_path = id_to_path[folder_id]
    if not is_safe_category_path(category, target_rel_path):
        return {"error": "非法路徑", "files": []}

    target_full_path = os.path.join(root_dir, target_rel_path) if target_rel_path else root_dir
    extensions = get_extensions_for_category(category)
    files = []

    try:
        if os.path.exists(target_full_path):
            file_names = [
                f for f in os.listdir(target_full_path)
                if any(f.lower().endswith(ext) for ext in extensions)
            ]
            file_names.sort(
                key=lambda f: (os.path.getmtime(os.path.join(target_full_path, f)), f),
                reverse=True,
            )
            for f in file_names:
                rel_file_path = (
                    os.path.join(target_rel_path, f).replace("\\", "/") if target_rel_path else f
                )
                roc_folder_name = target_rel_path if target_rel_path else "root"
                if category == "dng":
                    thumb_rel_path = rel_file_path
                elif category == "avif":
                    base = os.path.splitext(f)[0]
                    thumb_rel_path = (
                        f"{roc_folder_name}_low/{base}.jpg"
                        if target_rel_path
                        else f"root_low/{base}.jpg"
                    )
                else:
                    thumb_rel_path = (
                        f"{roc_folder_name}_low/{f}" if target_rel_path else f"root_low/{f}"
                    )

                full_path = (
                    os.path.join(root_dir, target_rel_path, f)
                    if target_rel_path
                    else os.path.join(root_dir, f)
                )
                metadata_path = get_metadata_source_path(category, target_rel_path, f, full_path)
                files.append({
                    "name": f,
                    "rel_path": rel_file_path,
                    "thumb_path": thumb_rel_path,
                    "metadata": {
                        **get_file_metadata(metadata_path, persist_cache=False),
                        "size": format_file_size(os.path.getsize(full_path)),
                    },
                })
    except Exception:
        pass
    finally:
        flush_metadata_cache()

    return {"files": files}


@app.get("/category-files/{category}/{folder_id}")
async def get_category_files(category: str, folder_id: str):
    """獲取指定類別資料夾的檔案列表（批次更新快取後統一 flush）。"""
    category = normalize_category(category)
    folder_id = normalize_folder_id(folder_id)

    if category not in CATEGORY_DIRS:
        return {"error": "未知的類別", "files": []}
    if not is_safe_category_path(category, folder_id):
        return {"error": "非法資料夾名稱", "files": []}

    root_dir = CATEGORY_DIRS[category]
    folder_path = os.path.abspath(os.path.join(root_dir, folder_id))
    if not os.path.isdir(folder_path):
        return {"error": "資料夾不存在", "files": []}

    extensions = get_extensions_for_category(category)
    try:
        files = [
            filename for filename in os.listdir(folder_path)
            if any(filename.lower().endswith(ext) for ext in extensions)
        ]
        files.sort(
            key=lambda filename: (os.path.getmtime(os.path.join(folder_path, filename)), filename),
            reverse=True,
        )
    except Exception as e:
        print(f"❌ 讀取類別檔案失敗: {e}")
        return {"error": "讀取檔案失敗", "files": []}

    file_list = []
    quoted_folder_id = urllib.parse.quote(folder_id, safe="")
    try:
        for filename in files:
            rel_path = os.path.join(folder_id, filename).replace("\\", "/")
            full_path = os.path.abspath(os.path.join(root_dir, folder_id, filename))
            metadata_path = get_metadata_source_path(category, folder_id, filename, full_path)
            orig_url = (
                f"{CATEGORY_URL_ROOTS[category]}/{quoted_folder_id}/"
                f"{urllib.parse.quote(filename, safe='')}"
            )
            if category == "xd3":
                thumb_folder = urllib.parse.quote(f"{folder_id}_low", safe="")
                thumb_url = (
                    f"{CATEGORY_THUMB_ROOTS[category]}/{thumb_folder}/"
                    f"{urllib.parse.quote(filename, safe='')}"
                )
            elif category == "avif":
                thumb_folder = urllib.parse.quote(f"{folder_id}_low", safe="")
                thumb_name = os.path.splitext(filename)[0] + ".jpg"
                thumb_url = (
                    f"{CATEGORY_THUMB_ROOTS['avif']}/{thumb_folder}/"
                    f"{urllib.parse.quote(thumb_name, safe='')}"
                )
            else:
                thumb_url = (
                    f"{CATEGORY_THUMB_ROOTS[category]}/{quoted_folder_id}/"
                    f"{urllib.parse.quote(filename, safe='')}"
                )

            file_list.append({
                "name": filename,
                "url": orig_url,
                "thumb_url": thumb_url,
                "rel_path": rel_path,
                "metadata": {
                    **get_file_metadata(metadata_path, persist_cache=False),
                    "size": format_file_size(os.path.getsize(full_path)),
                },
            })
    finally:
        flush_metadata_cache()

    return {"files": file_list}


@app.get("/api/subscribe-folders/{category}/{year_month}")
async def subscribe_folders(request: Request, category: str, year_month: str):
    """Server-Sent Events：訂閱指定類別與年月下的新資料夾事件。"""
    category = normalize_category(category)
    if category not in CATEGORY_DIRS:
        return JSONResponse({"error": "未知的類別"}, status_code=404)

    async def event_generator():
        q = asyncio.Queue()
        key = (category, year_month)
        FOLDER_SUBSCRIBERS[key].append(q)
        try:
            while True:
                try:
                    folder = await asyncio.wait_for(q.get(), timeout=15.0)
                    payload = {"event": "new-folder", "folder": folder}
                    yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
                if await request.is_disconnected():
                    break
        finally:
            try:
                FOLDER_SUBSCRIBERS[key].remove(q)
            except ValueError:
                pass

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@app.get("/category-folders")
async def get_category_folders_overview():
    return {
        "categories": {
            category: get_category_items(category)
            for category in ("thumb", "xd3", "lut", "dng")
        }
    }


@app.get("/folders")
async def get_folders(category: str = "xd3"):
    folders, _ = get_folder_list(category)
    return {"folders": folders}


@app.get("/discord-channels")
async def get_discord_channels():
    return {"channels": list(DISCORD_CHANNELS.keys())}


@app.post("/send-discord")
async def send_discord(request: Request):
    """發送照片到 Discord，支援空密碼防護與多分類規格。"""
    if not DISCORD_PASSWORD:
        return JSONResponse(
            {"status": "error", "message": "伺服器尚未設定 DISCORD_PASSWORD"},
            status_code=503,
        )

    form = await request.form()
    password = (form.get("password") or "").strip()
    channel = (form.get("channel") or "").strip()
    message = (form.get("message") or "").strip()

    if not verify_secret(password, DISCORD_PASSWORD):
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
                        extensions = get_extensions_for_category(category)
                        for filename in sorted(os.listdir(target_full_path)):
                            if any(filename.lower().endswith(ext) for ext in extensions):
                                rel_paths.append((
                                    category,
                                    os.path.join(target_rel_path, filename).replace("\\", "/"),
                                ))
            if not rel_paths:
                return {"status": "error", "message": "請選擇至少一張照片"}

        if len(rel_paths) > 10:
            return {"status": "error", "message": "一次最多只能發送 10 張"}

        return await send_to_discord(rel_paths, channel, message)
    except Exception as e:
        return {"status": "error", "message": str(e)}


@app.post("/upload")
async def upload(request: Request, files: List[UploadFile] = File(...), key: str = None):
    """上傳 RAW/JPG 檔並排入處理佇列（拒絕空 ACCESS_KEY）。"""
    if not ACCESS_KEY:
        return JSONResponse(
            {"status": "error", "message": "❌ 伺服器尚未設定上傳密碼 (ACCESS_KEY)"},
            status_code=503,
        )
    if not verify_secret(key or "", ACCESS_KEY):
        return {"status": "error", "message": "❌ 密碼錯誤"}
    if len(files) > 100:
        return {"status": "error", "message": "❌ 一次最多上傳 100 個文件"}

    os.makedirs(UPLOAD_DIR, exist_ok=True)
    tmp_paths = []
    for file in files:
        safe_name = os.path.basename(file.filename or "upload.bin")
        tmp_name = f"{uuid.uuid4().hex}_{safe_name}"
        tmp_path = os.path.join(UPLOAD_DIR, tmp_name)
        with open(tmp_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)
        tmp_paths.append((tmp_path, safe_name))

    if global_queue is not None:
        for tmp_path, filename in tmp_paths:
            await global_queue.put((tmp_path, filename))

    return {"status": "success", "count": len(files)}


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    folders = get_category_items("thumb")
    return templates.TemplateResponse("index.html", {"request": request, "files": folders})


@app.get("/thumb", response_class=HTMLResponse)
async def thumb_page(request: Request):
    return templates.TemplateResponse("category.html", {
        "request": request,
        "category": "thumb",
        "display_name": "縮圖夾",
        "items": get_category_items("thumb"),
        "year_month": "",
        "folder_id": "",
    })


@app.get("/xd3", response_class=HTMLResponse)
async def xd3_page(request: Request):
    return templates.TemplateResponse("category.html", {
        "request": request,
        "category": "xd3",
        "display_name": "XD3 夾",
        "items": get_category_items("xd3"),
        "year_month": "",
        "folder_id": "",
    })


@app.get("/avif", response_class=HTMLResponse)
async def avif_page(request: Request):
    return templates.TemplateResponse("category.html", {
        "request": request,
        "category": "avif",
        "display_name": "AVIF 夾",
        "items": get_category_items("avif"),
        "year_month": "",
        "folder_id": "",
    })


@app.get("/lut", response_class=HTMLResponse)
async def lut_page(request: Request):
    return templates.TemplateResponse("category.html", {
        "request": request,
        "category": "lut",
        "display_name": "lut 夾",
        "items": get_category_items("lut"),
        "year_month": "",
        "folder_id": "",
    })


@app.get("/dng", response_class=HTMLResponse)
async def dng_page(request: Request):
    return templates.TemplateResponse("category.html", {
        "request": request,
        "category": "dng",
        "display_name": "DNG 夾",
        "items": get_category_items("dng"),
        "year_month": "",
        "folder_id": "",
    })


# 通用萬用路由置於最後，確保不攔截前述 API 與固定路由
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
        "folder_id": "",
    })


@app.get("/{category}/{year_month}/{folder_id}", response_class=HTMLResponse)
async def category_year_folder_page(request: Request, category: str, year_month: str, folder_id: str):
    category = normalize_category(category)
    if category not in CATEGORY_DIRS:
        return JSONResponse({"error": "未知的類別"}, status_code=404)
    return templates.TemplateResponse("category.html", {
        "request": request,
        "category": category,
        "display_name": category_display_name(category),
        "items": get_category_items(category),
        "year_month": year_month,
        "folder_id": folder_id,
    })


# ==============================================================================
# 8. 程式進入點 (Entrypoint)
# ==============================================================================

if __name__ == "__main__":
    configure_console_encoding()
    init_runtime_environment()
    if BACKGROUND_PROCESSING_ENABLED:
        print("🔧 背景自動處理已隨 main 啟動")
    else:
        print("ℹ️ 背景自動處理已停用；僅提供 Web UI。使用 --disable-processing 可明確停用。")
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT",8000)))
