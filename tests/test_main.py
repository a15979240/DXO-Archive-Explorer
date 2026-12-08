# -*- coding: utf-8 -*-
"""DXO Archive Explorer 核心單元與整合測試（放置於 tests/test_main.py）。"""

import asyncio
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from PIL import Image

# 讓測試無論放在根目錄或 tests/ 下都能穩定匯入 main.py
PROJECT_ROOT = Path(__file__).resolve().parent
if not (PROJECT_ROOT / "main.py").exists():
    PROJECT_ROOT = PROJECT_ROOT.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import main  # noqa: E402


# ==============================================================================
# 1. 安全驗證與路徑穿越防禦
# ==============================================================================

class TestSecurity:
    @pytest.mark.parametrize(
        "rel_path,expected",
        [
            ("", True),
            ("ROC1151126/DSC00001.jpg", True),
            ("../secret.txt", False),
            ("ROC1151126/../../secret.txt", False),
            ("/etc/passwd", False),
            ("\\Windows\\System32\\cmd.exe", False),
            ("ROC1151126/a\x00b.jpg", False),
        ],
    )
    def test_is_safe_category_path_traversal(self, tmp_path, monkeypatch, rel_path, expected):
        origin_dir = tmp_path / "DXOJPG"
        origin_dir.mkdir()
        monkeypatch.setitem(main.CATEGORY_DIRS, "xd3", str(origin_dir))
        assert main.is_safe_category_path("xd3", rel_path) is expected

    def test_same_prefix_sibling_directory_blocked(self, tmp_path, monkeypatch):
        """驗證同前綴兄弟目錄（DXOJPG_secret）無法繞過路徑檢查。"""
        origin_dir = tmp_path / "DXOJPG"
        sibling_dir = tmp_path / "DXOJPG_secret"
        origin_dir.mkdir()
        sibling_dir.mkdir()
        monkeypatch.setattr(main, "OUTPUT_ORIGIN_DIR", str(origin_dir))
        monkeypatch.setitem(main.CATEGORY_DIRS, "xd3", str(origin_dir))

        assert main.is_safe_path("../DXOJPG_secret/leak.jpg") is False
        assert main.is_safe_category_path("xd3", "../DXOJPG_secret/leak.jpg") is False

    def test_category_aliases_and_unknown_category(self, tmp_path, monkeypatch):
        origin_dir = tmp_path / "DXOJPG"
        origin_dir.mkdir()
        monkeypatch.setitem(main.CATEGORY_DIRS, "xd3", str(origin_dir))

        assert main.is_safe_category_path("dxo", "ROC1151126/a.jpg") is True
        assert main.is_safe_category_path("origin", "ROC1151126/a.jpg") is True
        assert main.is_safe_category_path("unknown_cat", "a.jpg") is False

    @pytest.mark.parametrize(
        "provided,expected_secret,result",
        [
            ("", "", False),          # 伺服器未設定密碼時必須拒絕
            ("abc", "", False),       # 伺服器未設定密碼時必須拒絕
            ("", "secret123", False),
            ("wrong", "secret123", False),
            ("secret123", "secret123", True),
        ],
    )
    def test_verify_secret_prevents_empty_password_bypass(self, provided, expected_secret, result):
        assert main.verify_secret(provided, expected_secret) is result


# ==============================================================================
# 2. 設定與 Discord 規格解析
# ==============================================================================

class TestConfigAndParsers:
    def test_parse_discord_channels_json_and_semicolon(self):
        assert main.parse_discord_channels('{"general": "https://hook/1"}') == {
            "general": "https://hook/1"
        }
        assert main.parse_discord_channels("a:https://h/1; b : https://h/2 ") == {
            "a": "https://h/1",
            "b": "https://h/2",
        }
        assert main.parse_discord_channels("") == {}
        assert main.parse_discord_channels(None) == {}

    def test_parse_discord_specs(self):
        raw = ["xd3|ROC1151126/a.jpg, avif|ROC1151126/b.avif", "ROC1151126/c.jpg"]
        assert main.parse_discord_specs(raw, default_category="lut") == [
            ("xd3", "ROC1151126/a.jpg"),
            ("avif", "ROC1151126/b.avif"),
            ("lut", "ROC1151126/c.jpg"),
        ]

    @pytest.mark.parametrize(
        "env,argv,expected",
        [
            ({}, [], True),
            ({"DXO_AUTO_PROCESS": "0"}, [], False),
            ({"DXO_AUTO_PROCESS": "false"}, [], False),
            ({"DXO_AUTO_PROCESS": "0"}, ["--enable-processing"], True),
            ({"DXO_AUTO_PROCESS": "1"}, ["--disable-processing"], False),
        ],
    )
    def test_should_start_background_processing(self, env, argv, expected):
        assert main.should_start_background_processing(env=env, argv=argv) is expected

    def test_extract_year_month_and_result_kind(self):
        assert main.extract_year_month("ROC1151126") == "11511"
        assert main.extract_year_month("ROC1151126_low") == "11511"
        assert main.extract_year_month("invalid") == ""
        assert main.get_result_file_kind("photo.JPG") == "jpg"
        assert main.get_result_file_kind("photo.dng") == "dng"
        assert main.get_result_file_kind("photo.arw") is None


# ==============================================================================
# 3. Metadata 格式化與批次快取
# ==============================================================================

class TestMetadata:
    def test_format_helpers(self):
        assert main.format_file_size(512) == "512 B"
        assert main.format_file_size(2048) == "2.0 KB"
        assert main.format_file_size(5 * 1024 * 1024) == "5.0 MB"
        assert main.format_exposure_time((1, 250)) == "1/250 s"
        assert main.format_exposure_time("2") == "2 s"
        assert main.format_aperture(2.8) == "f/2.8"
        assert main.format_aperture(4.0) == "f/4"
        assert main.format_capture_datetime("2026:11:26 09:15:30") == "115/11/26 09:15:30"
        assert main.map_metering_mode(5) == "分區測光"
        assert main.map_metering_mode("Center-Weighted Average") == "中央重點測光"

    def test_metadata_cache_batched_flush(self, tmp_path, monkeypatch):
        cache_file = tmp_path / "metadata_cache.json"
        sample_file = tmp_path / "sample.jpg"
        Image.new("RGB", (10, 10), color="red").save(sample_file)

        monkeypatch.setattr(main, "METADATA_CACHE_FILE", str(cache_file))
        monkeypatch.setattr(main, "METADATA_CACHE", {})
        monkeypatch.setattr(main, "METADATA_CACHE_DIRTY", False)

        # persist=False 時不應立即寫入磁碟
        main.set_cached_metadata(str(sample_file), {"iso": "100", "_metadata_version": 5}, persist=False)
        assert not cache_file.exists()
        assert main.get_cached_metadata(str(sample_file))["iso"] == "100"

        # flush 後才統一落盤
        main.flush_metadata_cache()
        assert cache_file.exists()
        assert main.METADATA_CACHE_DIRTY is False


# ==============================================================================
# 4. WebDAV 三重檔案就緒驗證
# ==============================================================================

class TestWaitForFileReady:
    def test_file_ready_after_stable_checks(self, tmp_path, monkeypatch):
        f = tmp_path / "DSC0001.ARW"
        f.write_bytes(b"RAWDATA" * 10)

        fake_rawpy = MagicMock()
        fake_rawpy.imread.return_value.__enter__.return_value = object()
        monkeypatch.setattr(main, "rawpy", fake_rawpy)

        result = asyncio.run(
            main.wait_for_file_ready(str(f), timeout=5, check_interval=0.01, stable_threshold=10)
        )
        assert result is True
        fake_rawpy.imread.assert_called_once_with(str(f))

    def test_missing_file_returns_false_immediately(self, tmp_path):
        missing = tmp_path / "gone.ARW"
        result = asyncio.run(
            main.wait_for_file_ready(str(missing), timeout=2, check_interval=0.01)
        )
        assert result is False

    def test_corrupted_stalled_file_triggers_fuse(self, tmp_path, monkeypatch):
        """驗證半殘檔持續卡死時會觸發 stable_threshold 熔斷，不會無限死等。"""
        f = tmp_path / "broken.ARW"
        f.write_bytes(b"PARTIAL_HEADER")

        class FakeLibRawError(Exception):
            pass

        fake_rawpy = MagicMock()
        fake_rawpy.LibRawError = FakeLibRawError
        fake_rawpy.imread.side_effect = FakeLibRawError("corrupted raw")
        monkeypatch.setattr(main, "rawpy", fake_rawpy)

        result = asyncio.run(
            main.wait_for_file_ready(str(f), timeout=5, check_interval=0.005, stable_threshold=5)
        )
        assert result is False


# ==============================================================================
# 5. DxO Robot Worker 佇列記帳與空批次防護
# ==============================================================================

class TestDxoRobotWorker:
    def test_all_bad_files_skip_dxo_and_complete_queue(self, tmp_path, monkeypatch):
        """整批壞檔時不應啟動 DxO、不應點擊座標，且 task_done 必須完全配平。"""
        upload_dir = tmp_path / "uploads"
        upload_dir.mkdir()
        bad_file = upload_dir / "bad.ARW"
        bad_file.write_bytes(b"BAD")

        async def _always_false(_path):
            return False

        popen_mock = MagicMock()
        click_mock = MagicMock()

        monkeypatch.setattr(main, "UPLOAD_DIR", str(upload_dir))
        monkeypatch.setattr(main, "WAIT_TIMEOUT", 0.02)
        monkeypatch.setattr(main, "BATCH_SIZE", 2)
        monkeypatch.setattr(main, "wait_for_file_ready", _always_false)
        monkeypatch.setattr(main.subprocess, "Popen", popen_mock)
        monkeypatch.setattr(main, "pyautogui", MagicMock(click=click_mock))

        async def _run():
            main.global_queue = asyncio.Queue()
            await main.global_queue.put((str(bad_file), "bad.ARW"))
            worker = asyncio.create_task(main.dxo_robot_worker())
            try:
                await asyncio.wait_for(main.global_queue.join(), timeout=3.0)
            finally:
                worker.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await worker

        asyncio.run(_run())
        popen_mock.assert_not_called()
        click_mock.assert_not_called()
        assert not bad_file.exists()


# ==============================================================================
# 6. AVIF 二分搜尋壓縮優化
# ==============================================================================

class TestAvifConversion:
    def test_avif_binary_search_limits_encode_attempts(self, tmp_path, monkeypatch):
        src_dir = tmp_path / "ROC1151126"
        src_dir.mkdir()
        src_jpg = src_dir / "DSC0001.jpg"
        Image.new("RGB", (64, 64), color="blue").save(src_jpg)

        avif_root = tmp_path / "DXOAVIF"
        avif_root.mkdir()

        calls = []

        def fake_encode(_img, quality, _icc):
            calls.append(quality)
            # 模擬品質越高檔案越大：q=75 約 11.25MB，q=80 約 12.0MB
            return b"x" * (quality * 150_000)

        monkeypatch.setattr(main, "_encode_avif_bytes", fake_encode)

        ok = main.convert_jpg_to_avif(
            str(src_jpg),
            str(avif_root),
            target_bytes=11_700_000,
            max_bytes=11_900_000,
        )
        assert ok is True
        # 原本線性搜尋固定 21 次，二分搜尋應大幅下降（<= 7 次）
        assert len(calls) <= 7
        out_avif = avif_root / "ROC1151126" / "DSC0001.avif"
        assert out_avif.exists()
        assert out_avif.stat().st_size == 75 * 150_000


# ==============================================================================
# 7. FastAPI 路由與安全防護整合測試
# ==============================================================================

class TestFastAPIEndpoints:
    def test_blocked_scanner_paths_return_403(self, monkeypatch):
        monkeypatch.setattr(main, "BACKGROUND_PROCESSING_ENABLED", False)
        client = TestClient(main.app)
        for path in ("/.env", "/wp-admin", "/.git/config"):
            resp = client.get(path)
            assert resp.status_code == 403

    def test_upload_rejects_empty_and_wrong_access_key(self, monkeypatch):
        monkeypatch.setattr(main, "BACKGROUND_PROCESSING_ENABLED", False)
        client = TestClient(main.app)

        monkeypatch.setattr(main, "ACCESS_KEY", "")
        resp_empty = client.post(
            "/upload",
            files=[("files", ("a.arw", b"123", "application/octet-stream"))],
            params={"key": ""},
        )
        assert resp_empty.status_code == 503

        monkeypatch.setattr(main, "ACCESS_KEY", "top-secret")
        resp_wrong = client.post(
            "/upload",
            files=[("files", ("a.arw", b"123", "application/octet-stream"))],
            params={"key": "wrong"},
        )
        assert resp_wrong.json()["status"] == "error"

    def test_send_discord_rejects_empty_server_password(self, monkeypatch):
        monkeypatch.setattr(main, "BACKGROUND_PROCESSING_ENABLED", False)
        monkeypatch.setattr(main, "DISCORD_PASSWORD", "")
        client = TestClient(main.app)

        resp = client.post("/send-discord", data={"password": "", "channel": "general"})
        assert resp.status_code == 503

    def test_archives_rejects_path_traversal(self, monkeypatch):
        monkeypatch.setattr(main, "BACKGROUND_PROCESSING_ENABLED", False)
        client = TestClient(main.app)
        resp = client.get("/archives/..%5Csecret")
        assert resp.status_code == 400

    def test_status_endpoint(self, monkeypatch):
        monkeypatch.setattr(main, "BACKGROUND_PROCESSING_ENABLED", False)
        client = TestClient(main.app)
        resp = client.get("/status")
        assert resp.status_code == 200
        body = resp.json()
        assert {"qsize", "batch_total", "batch_current", "current_file", "waiting"} <= body.keys()