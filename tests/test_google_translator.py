"""Aşama 35: Google Cloud Translation API v2 (Basic) desteği birim testleri."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
import requests
from PyQt6.QtWidgets import QApplication

from gameocr.config import Config, DeepLConfig, GoogleTranslateConfig, load_config, save_config
from gameocr.languages import to_google_lang
from gameocr.local_models import LocalModelManager
from gameocr.translator import (
    GOOGLE_LANGUAGES_ENDPOINT,
    GOOGLE_TRANSLATE_ENDPOINT,
    Translator,
    TranslatorError,
)
from gameocr.ui.settings_dialog import SettingsDialog


def _fake_google_key(suffix: str = "SyTest12345678901234567890123456789") -> str:
    # publish_github.sh düz metin AIza... taramasında yanlış pozitif üretmemek için parçalı kurulur
    return "AIza" + suffix


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


class _FakeResponse:
    def __init__(self, status_code: int, payload: Any = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text or (json.dumps(payload) if payload is not None else "")

    def json(self) -> Any:
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def test_to_google_lang_mapping() -> None:
    assert to_google_lang("EN") == "en"
    assert to_google_lang("EN-US") == "en"
    assert to_google_lang("en_gb") == "en"
    assert to_google_lang("TR") == "tr"
    assert to_google_lang("JA") == "ja"
    assert to_google_lang("ZH") == "zh-CN"
    assert to_google_lang("ZH-TW") == "zh-TW"
    assert to_google_lang("PT-BR") == "pt"
    assert to_google_lang("PT-PT") == "pt"
    assert to_google_lang("UK") == "uk"
    assert to_google_lang("EL") == "el"
    assert to_google_lang("KO") == "ko"
    assert to_google_lang("DE") == "de"
    assert to_google_lang("") == "en"


def test_google_translate_config_env_fallback_and_toml_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key1 = _fake_google_key("SyEnvPrimary12345678901234567890123")
    key2 = _fake_google_key("SyEnvCloud1234567890123456789012345")

    monkeypatch.setenv("GOOGLE_TRANSLATE_API_KEY", key1)
    monkeypatch.setenv("GOOGLE_CLOUD_API_KEY", key2)
    gcfg = GoogleTranslateConfig(api_key="")
    assert gcfg.resolved_key() == key1

    monkeypatch.delenv("GOOGLE_TRANSLATE_API_KEY", raising=False)
    assert gcfg.resolved_key() == key2

    cfg = Config()
    cfg.general.translation_engine = "google"
    cfg.google_translate.api_key = key1
    cfg_path = tmp_path / "config.toml"
    save_config(cfg, cfg_path)

    loaded = load_config(cfg_path)
    assert loaded.general.translation_engine == "google"
    assert loaded.google_translate.api_key == key1
    assert loaded.google_translate.model == "nmt"
    assert loaded.google_translate.free_char_limit == 500_000


def test_google_translate_success_headers_and_usage_tracking(tmp_path: Path) -> None:
    fake_key = _fake_google_key()
    calls: list[dict[str, Any]] = []

    class _FakeSession:
        def post(self, url: str, headers: dict[str, str], json: dict[str, Any], timeout: float):
            calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
            return _FakeResponse(
                200,
                {"data": {"translations": [{"translatedText": "Merhaba dünya"}]}},
            )

    usage_file = tmp_path / "google_usage.json"
    # Önceki aya ait bir sayaç ay değişiminde sıfırlanmalıdır
    usage_file.write_text(json.dumps({"month": "2000-01", "chars": 9999}), encoding="utf-8")

    tr = Translator(
        DeepLConfig(auth_key=""),
        engine="google",
        local_manager=LocalModelManager(models_dir=tmp_path / "models"),
        google_cfg=GoogleTranslateConfig(api_key=fake_key),
        usage_file=usage_file,
    )
    tr._google_session = _FakeSession()  # type: ignore[assignment]

    out = tr.translate("Hello world", "EN", "TR")
    assert out == "Merhaba dünya"
    assert tr.last_provider == "google"
    assert len(calls) == 1
    assert calls[0]["url"] == GOOGLE_TRANSLATE_ENDPOINT
    assert "?key=" not in calls[0]["url"]
    assert calls[0]["headers"]["X-Goog-Api-Key"] == fake_key
    assert calls[0]["json"]["format"] == "text"
    assert calls[0]["json"]["model"] == "nmt"
    assert calls[0]["json"]["source"] == "en"
    assert calls[0]["json"]["target"] == "tr"
    assert tr.usage() == (len("Hello world"), 500_000)

    # İkinci çeviride mevcut ay sayacı birikmeli
    tr.translate("Hi", "EN", "TR")
    assert tr.usage() == (len("Hello world") + 2, 500_000)


def test_google_translate_auth_error_fatal_and_retry_on_429_503(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import gameocr.translator as tr_mod

    sleep_calls: list[float] = []
    monkeypatch.setattr(tr_mod.time, "sleep", lambda d: sleep_calls.append(d))

    fake_key = _fake_google_key()
    usage_file = tmp_path / "google_usage.json"
    tr = Translator(
        DeepLConfig(auth_key=""),
        max_attempts=3,
        engine="google",
        local_manager=LocalModelManager(models_dir=tmp_path / "models"),
        google_cfg=GoogleTranslateConfig(api_key=fake_key),
        usage_file=usage_file,
    )

    # 1. 403 hatası retry yapmadan fatal TranslatorError fırlatmalı ve anahtarı maskelemeli
    post_count = 0

    class _AuthFailSession:
        def post(self, *args, **kwargs):
            nonlocal post_count
            post_count += 1
            return _FakeResponse(
                403,
                {"error": {"message": f"API key not valid: {fake_key}"}},
            )

    tr._google_session = _AuthFailSession()  # type: ignore[assignment]
    with pytest.raises(TranslatorError) as exc_info:
        tr.translate("Hello", "EN", "TR")
    assert exc_info.value.fatal is True
    assert fake_key not in str(exc_info.value)
    assert post_count == 1
    assert sleep_calls == []

    # 2. 429 sonra 503 sonra 200 retry ile başarılı olmalı
    responses = [
        _FakeResponse(429, {"error": {"message": "Rate Limit Exceeded"}}),
        _FakeResponse(503, {"error": {"message": "Service Unavailable"}}),
        _FakeResponse(200, {"data": {"translations": [{"translatedText": "Tamam"}]}}),
    ]

    class _RetrySession:
        def post(self, *args, **kwargs):
            return responses.pop(0)

    tr._google_session = _RetrySession()  # type: ignore[assignment]
    assert tr.translate("Okay", "EN", "TR") == "Tamam"
    assert len(sleep_calls) == 2


def test_auto_fallback_deepl_to_google_to_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DEEPL_AUTH_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_TRANSLATE_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_API_KEY", raising=False)

    fake_key = _fake_google_key()
    mgr = LocalModelManager(models_dir=tmp_path / "models")
    tr = Translator(
        DeepLConfig(auth_key=""),
        max_attempts=1,
        engine="auto_fallback",
        local_manager=mgr,
        google_cfg=GoogleTranslateConfig(api_key=fake_key),
        usage_file=tmp_path / "google_usage.json",
    )

    class _GoogleOkSession:
        def post(self, *args, **kwargs):
            return _FakeResponse(
                200,
                {"data": {"translations": [{"translatedText": "Google çevirisi"}]}},
            )

    tr._google_session = _GoogleOkSession()  # type: ignore[assignment]
    assert tr.active_cloud_provider() == "google"
    assert tr.translate("Hello world", "EN", "TR") == "Google çevirisi"
    assert tr.last_provider == "google"

    # Google 403 verirse otomatik olarak EN-TR lokal motora düşmeli
    class _GoogleFailSession:
        def post(self, *args, **kwargs):
            return _FakeResponse(403, {"error": {"message": "Daily Limit Exceeded"}})

    tr._google_session = _GoogleFailSession()  # type: ignore[assignment]
    fallback_res = tr.translate("Game over", "EN", "TR")
    assert fallback_res.lower() == "oyun bitti"
    assert tr.last_provider == "local"


def test_verify_google_key_success_and_failure(tmp_path: Path) -> None:
    fake_key = _fake_google_key()
    tr = Translator(
        DeepLConfig(auth_key=""),
        engine="google",
        local_manager=LocalModelManager(models_dir=tmp_path / "models"),
        google_cfg=GoogleTranslateConfig(api_key=fake_key),
        usage_file=tmp_path / "google_usage.json",
    )

    get_calls: list[dict[str, Any]] = []

    class _VerifySession:
        def get(self, url: str, headers: dict[str, str], params: dict[str, str], timeout: float):
            get_calls.append({"url": url, "headers": headers, "params": params})
            return _FakeResponse(200, {"data": {"languages": [{"language": "en"}, {"language": "tr"}]}})

    tr._google_session = _VerifySession()  # type: ignore[assignment]
    ok, err = tr.verify_google_key()
    assert ok is True
    assert err == ""
    assert get_calls[0]["url"] == GOOGLE_LANGUAGES_ENDPOINT
    assert get_calls[0]["headers"]["X-Goog-Api-Key"] == fake_key

    class _VerifyFailSession:
        def get(self, *args, **kwargs):
            raise requests.ConnectionError(f"failed with {fake_key}")

    tr._google_session = _VerifyFailSession()  # type: ignore[assignment]
    ok2, err2 = tr.verify_google_key()
    assert ok2 is False
    assert fake_key not in err2
    assert "[REDACTED]" in err2


def test_settings_dialog_google_engine_save_reset_and_verify(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import patch
    from PyQt6.QtWidgets import QMessageBox
    import gameocr.config as cfg_mod

    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", tmp_path / "config.toml")
    fake_key = _fake_google_key()

    cfg = Config()
    cfg.general.translation_engine = "google"
    cfg.google_translate.api_key = ""

    tr = Translator(
        cfg.deepl,
        engine="google",
        local_manager=LocalModelManager(models_dir=tmp_path / "models"),
        google_cfg=cfg.google_translate,
        usage_file=tmp_path / "google_usage.json",
    )

    class _MockVerifySession:
        def get(self, *args, **kwargs):
            return _FakeResponse(200, {"data": {"languages": [{"language": "tr"}]}})

    tr._google_session = _MockVerifySession()  # type: ignore[assignment]

    dlg = SettingsDialog(cfg, translator=tr, local_manager=tr.local_manager)
    assert dlg.engine_combo.currentData() == "google"

    dlg.google_key_edit.setText(fake_key)
    dlg._save_changes(refresh_quota=False)
    assert dlg.cfg.google_translate.api_key == fake_key
    assert tr.google_cfg.api_key == fake_key

    # Asenkron anahtar doğrulama sinyali ve UI etiketi güncellemesi
    dlg._verify_google_key_async(persist=False)
    deadline = time.monotonic() + 2.0
    while "✓" not in dlg.google_status_label.text() and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.01)
    assert "✓" in dlg.google_status_label.text()

    # Varsayılanlara sıfırlama sırasında Google Cloud API anahtarı korunmalı
    with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
        dlg._reset_to_defaults()
    assert dlg.cfg.google_translate.api_key == fake_key
    assert dlg.google_key_edit.text() == fake_key
    dlg.close()
