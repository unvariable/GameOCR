"""Çok Motorlu Çeviri İstemcisi (DeepL Bulut, Google Cloud Translation v2 & Lokal CTranslate2/Argos).

Desteklenen modlar (`translation_engine`):
  * `deepl`: DeepL Free/Pro API (anahtardan uç nokta otomatik seçilir).
  * `google`: Google Cloud Translation API v2 Basic (REST / X-Goog-Api-Key).
  * `local`: Tamamen çevrimdışı çalışan CTranslate2 / Argos lokal dil modeli.
  * `auto_fallback`: Sırasıyla DeepL -> Google Cloud Translation -> Lokal çevrimdışı
    motor zincirini izler (anahtar yoksa, kota dolmuşsa veya ağ hatası alınırsa
    otomatik olarak bir sonraki uygun motora düşer).
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

import deepl
import requests

from .config import GOOGLE_USAGE_FILE, DeepLConfig, GoogleTranslateConfig
from .languages import to_google_lang
from .local_models import LocalModelError, LocalModelManager, LocalModelNotInstalledError
from .logging_utils import log_stage_exception
from .security import atomic_replace, harden_private_path, redact_secrets, validate_https_url

log = logging.getLogger(__name__)

GOOGLE_TRANSLATE_ENDPOINT = "https://translation.googleapis.com/language/translate/v2"
GOOGLE_LANGUAGES_ENDPOINT = "https://translation.googleapis.com/language/translate/v2/languages"


class TranslatorError(Exception):
    def __init__(self, message: str, fatal: bool = False) -> None:
        super().__init__(message)
        self.fatal = fatal


class _MonthlyCharTracker:
    """Google Cloud Translation v2 için ay bazlı yerel karakter kullanım sayacı."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    @staticmethod
    def _current_month() -> str:
        return time.strftime("%Y-%m")

    def _read_unlocked(self) -> int:
        if not self.path.exists():
            return 0
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return 0
        if not isinstance(raw, dict):
            return 0
        if raw.get("month") != self._current_month():
            return 0
        try:
            return max(0, int(raw.get("chars", 0)))
        except (TypeError, ValueError):
            return 0

    def read_count(self) -> int:
        with self._lock:
            return self._read_unlocked()

    def add_chars(self, count: int) -> int:
        delta = max(0, int(count))
        with self._lock:
            current = self._read_unlocked()
            total = current + delta
            month = self._current_month()
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                harden_private_path(self.path.parent, is_dir=True)
                tmp = self.path.with_name(
                    f"{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
                )
                try:
                    tmp.write_text(
                        json.dumps({"month": month, "chars": total}, ensure_ascii=False),
                        encoding="utf-8",
                    )
                    harden_private_path(tmp, is_dir=False)
                    atomic_replace(tmp, self.path)
                    harden_private_path(self.path, is_dir=False)
                finally:
                    tmp.unlink(missing_ok=True)
            except Exception as exc:
                log.debug("Google Cloud kullanım sayacı yazılamadı: %s", exc)
            return total


class Translator:
    def __init__(
        self,
        cfg: DeepLConfig,
        max_attempts: int = 4,
        engine: str = "deepl",
        local_manager: LocalModelManager | None = None,
        google_cfg: GoogleTranslateConfig | None = None,
        usage_file: Path | None = None,
    ) -> None:
        self.cfg = cfg
        self.google_cfg = google_cfg or GoogleTranslateConfig()
        self.max_attempts = max_attempts
        self.engine = (engine or "deepl").strip().lower()
        self.local_manager = local_manager or LocalModelManager()
        self._client: Any = None
        self._key = ""
        self._google_session: requests.Session | None = None
        self._google_usage = _MonthlyCharTracker(usage_file or GOOGLE_USAGE_FILE)
        self._lock = threading.Lock()
        self.last_latency_ms: float = 0.0
        self.last_provider: str = self.engine

    def _get_client(self) -> Any:
        key = self.cfg.resolved_key()
        if not key:
            raise TranslatorError("DeepL API anahtarı yok (Ayarlar → DeepL)", fatal=True)
        with self._lock:
            if self._client is None or key != self._key:
                client_cls = getattr(deepl, "DeepLClient", None) or getattr(deepl, "Translator", None)
                if client_cls is None:
                    raise TranslatorError(
                        "DeepL istemci sınıfı bulunamadı (uyumsuz deepl sürümü)",
                        fatal=True,
                    )
                self._client = client_cls(key, send_platform_info=False)
                self._key = key
                log.info("DeepL istemcisi hazır (%s)", "Free" if key.endswith(":fx") else "Pro")
            return self._client

    def _get_google_session(self) -> requests.Session:
        with self._lock:
            if self._google_session is None:
                self._google_session = requests.Session()
            return self._google_session

    def update_config(
        self,
        cfg: DeepLConfig,
        engine: str | None = None,
        google_cfg: GoogleTranslateConfig | None = None,
    ) -> None:
        self.cfg = cfg
        if google_cfg is not None:
            self.google_cfg = google_cfg
        if engine is not None:
            new_engine = engine.strip().lower()
            if new_engine != self.engine:
                log.info("Çeviri motoru değiştirildi: %s -> %s", self.engine, new_engine)
                if new_engine in ("deepl", "google"):
                    self.local_manager.unload_model()
                self.engine = new_engine

    def active_cloud_provider(self) -> str:
        """Aktif moda ve kayıtlı anahtarlara göre birincil çeviri sağlayıcısını döndürür."""
        if self.engine in ("deepl", "google", "local"):
            return self.engine
        if self.cfg.resolved_key():
            return "deepl"
        if self.google_cfg.resolved_key():
            return "google"
        return "local"

    def translate(self, text: str, src: str, tgt: str, context: str = "") -> str:
        t0 = time.perf_counter()
        try:
            if self.engine == "local":
                res = self._translate_local(text, src, tgt)
                self.last_provider = "local"
                self.last_latency_ms = (time.perf_counter() - t0) * 1000.0
                log.debug(
                    "[TRANSLATE] engine=local | %.2f ms | %s->%s | '%s' -> '%s'",
                    self.last_latency_ms,
                    src,
                    tgt,
                    text,
                    res,
                )
                return res

            if self.engine == "google":
                res = self._translate_google(text, src, tgt)
                self.last_provider = "google"
                self.last_latency_ms = (time.perf_counter() - t0) * 1000.0
                log.debug(
                    "[TRANSLATE] engine=google | %.2f ms | %s->%s | chars=%d",
                    self.last_latency_ms,
                    src,
                    tgt,
                    len(text),
                )
                return res

            if self.engine == "auto_fallback":
                if self.cfg.resolved_key():
                    try:
                        res = self._translate_deepl(text, src, tgt, context=context)
                        self.last_provider = "deepl"
                        self.last_latency_ms = (time.perf_counter() - t0) * 1000.0
                        log.debug("[TRANSLATE] engine=deepl(auto) | %.2f ms", self.last_latency_ms)
                        return res
                    except TranslatorError as deepl_exc:
                        log.warning("DeepL kullanılamadı (%s), sonraki motora geçiliyor…", deepl_exc)

                if self.google_cfg.resolved_key():
                    try:
                        res = self._translate_google(text, src, tgt)
                        self.last_provider = "google"
                        self.last_latency_ms = (time.perf_counter() - t0) * 1000.0
                        log.debug("[TRANSLATE] engine=google(auto) | %.2f ms", self.last_latency_ms)
                        return res
                    except TranslatorError as google_exc:
                        log.warning(
                            "Google Cloud kullanılamadı (%s), lokal çeviri motoruna düşülüyor…",
                            google_exc,
                        )

                res = self._translate_local(text, src, tgt)
                self.last_provider = "local"
                self.last_latency_ms = (time.perf_counter() - t0) * 1000.0
                log.debug("[TRANSLATE] engine=local(fallback) | %.2f ms", self.last_latency_ms)
                return res

            res = self._translate_deepl(text, src, tgt, context=context)
            self.last_provider = "deepl"
            self.last_latency_ms = (time.perf_counter() - t0) * 1000.0
            log.debug(
                "[TRANSLATE] engine=deepl | %.2f ms | %s->%s | chars=%d",
                self.last_latency_ms,
                src,
                tgt,
                len(text),
            )
            return res
        except TranslatorError:
            raise
        except Exception as exc:
            log_stage_exception(log, f"translate_{self.engine}", exc, src=src, tgt=tgt)
            raise TranslatorError(f"Çeviri hatası ({self.engine}): {exc}") from exc

    def _translate_local(self, text: str, src: str, tgt: str) -> str:
        try:
            return self.local_manager.translate(text, src, tgt)
        except LocalModelNotInstalledError as exc:
            raise TranslatorError(str(exc), fatal=True) from exc
        except LocalModelError as exc:
            raise TranslatorError(f"Lokal çeviri hatası: {exc}", fatal=False) from exc

    @staticmethod
    def _extract_google_error(resp: requests.Response) -> str:
        detail = ""
        try:
            body = resp.json()
            if isinstance(body, dict):
                err_obj = body.get("error")
                if isinstance(err_obj, dict):
                    detail = str(err_obj.get("message") or "").strip()
        except Exception:
            detail = ""
        if not detail:
            detail = (resp.text or "").strip()[:200] or f"HTTP {resp.status_code}"
        return redact_secrets(detail)

    def _translate_google(self, text: str, src: str, tgt: str) -> str:
        key = self.google_cfg.resolved_key()
        if not key:
            raise TranslatorError("Google Cloud API anahtarı yok (Ayarlar → Çevirmen)", fatal=True)

        endpoint = validate_https_url(GOOGLE_TRANSLATE_ENDPOINT)
        session = self._get_google_session()

        payload: dict[str, Any] = {
            "q": text,
            "target": to_google_lang(tgt),
            "format": "text",
        }
        src_code = to_google_lang(src)
        if src_code:
            payload["source"] = src_code
        model = (self.google_cfg.model or "nmt").strip().lower()
        if model in ("nmt", "base"):
            payload["model"] = model

        headers = {
            "X-Goog-Api-Key": key,
            "Content-Type": "application/json; charset=utf-8",
        }

        delay = 0.25
        for attempt in range(1, self.max_attempts + 1):
            try:
                resp = session.post(endpoint, headers=headers, json=payload, timeout=10.0)
            except requests.RequestException as exc:
                safe_err = redact_secrets(str(exc))
                if attempt == self.max_attempts:
                    raise TranslatorError(f"Google Cloud'a ulaşılamadı: {safe_err}") from exc
                log.warning("Google Cloud geçici bağlantı hatası (%s), %.1f sn sonra tekrar", safe_err, delay)
                time.sleep(delay)
                delay *= 2
                continue

            if resp.status_code == 200:
                try:
                    data = resp.json()
                    translations = data["data"]["translations"]
                    translated = str(translations[0]["translatedText"])
                except (ValueError, KeyError, IndexError, TypeError) as exc:
                    raise TranslatorError(f"Google Cloud geçersiz yanıt biçimi: {exc}") from exc
                self._google_usage.add_chars(len(text))
                return translated

            detail = self._extract_google_error(resp)
            if resp.status_code in (400, 401, 403):
                low = detail.lower()
                if any(tok in low for tok in ("quota", "limit", "billing")):
                    raise TranslatorError(f"Google Cloud kota/faturalandırma hatası: {detail}", fatal=True)
                raise TranslatorError(
                    f"Google Cloud API anahtarı geçersiz veya servis etkin değil: {detail}",
                    fatal=True,
                )

            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt == self.max_attempts:
                    raise TranslatorError(f"Google Cloud'a ulaşılamadı (HTTP {resp.status_code}): {detail}")
                log.warning("Google Cloud geçici hata (HTTP %d), %.1f sn sonra tekrar", resp.status_code, delay)
                time.sleep(delay)
                delay *= 2
                continue

            raise TranslatorError(f"Google Cloud hatası (HTTP {resp.status_code}): {detail}")

        raise TranslatorError("Google Cloud: bilinmeyen hata")

    def verify_google_key(self) -> tuple[bool, str]:
        """Karakter kotası harcamadan Google Cloud API anahtarını doğrular."""
        key = self.google_cfg.resolved_key()
        if not key:
            return False, "API anahtarı girilmedi"
        try:
            endpoint = validate_https_url(GOOGLE_LANGUAGES_ENDPOINT)
            session = self._get_google_session()
            resp = session.get(
                endpoint,
                headers={"X-Goog-Api-Key": key},
                params={"target": "en"},
                timeout=10.0,
            )
            if resp.status_code == 200:
                body = resp.json()
                langs = body.get("data", {}).get("languages")
                if isinstance(langs, list):
                    return True, ""
                return False, "Geçersiz API yanıtı"
            return False, self._extract_google_error(resp)
        except Exception as exc:
            return False, redact_secrets(str(exc))

    def _translate_deepl(self, text: str, src: str, tgt: str, context: str = "") -> str:
        client = self._get_client()
        kwargs: dict[str, object] = {
            "split_sentences": "nonewlines",
        }
        # Formality yalnızca desteklenen dillerde gönderilir (TR desteklemez)
        if self.cfg.formality != "default":
            tgt_norm = tgt.upper().replace("_", "-")
            if any(tgt_norm.startswith(f) for f in ("DE", "ES", "FR", "IT", "JA", "NL", "PL", "PT", "RU")):
                kwargs["formality"] = self.cfg.formality
        if context and context.strip():
            kwargs["context"] = context.strip()
        delay = 0.25
        for attempt in range(1, self.max_attempts + 1):
            try:
                result = client.translate_text(text, source_lang=src, target_lang=tgt, **kwargs)
                return result.text  # type: ignore[union-attr]
            except deepl.AuthorizationException as exc:
                raise TranslatorError("DeepL anahtarı geçersiz", fatal=True) from exc
            except deepl.QuotaExceededException as exc:
                raise TranslatorError("DeepL aylık kotası doldu", fatal=True) from exc
            except (deepl.TooManyRequestsException, deepl.ConnectionException) as exc:
                if attempt == self.max_attempts:
                    raise TranslatorError(f"DeepL'e ulaşılamadı: {exc}") from exc
                log.warning("DeepL geçici hata (%s), %.1f sn sonra tekrar", exc, delay)
                time.sleep(delay)
                delay *= 2
            except deepl.DeepLException as exc:
                raise TranslatorError(f"DeepL hatası: {exc}") from exc
        raise TranslatorError("DeepL: bilinmeyen hata")

    def _deepl_usage(self) -> tuple[int, int] | None:
        try:
            u = self._get_client().get_usage()
        except (TranslatorError, deepl.DeepLException) as exc:
            log.debug("Kullanım bilgisi alınamadı: %s", exc)
            return None
        except Exception as exc:
            log.warning("DeepL kullanım bilgisi alınırken beklenmeyen hata: %s", exc)
            return None
        char = getattr(u, "character", None)
        if char is None or not getattr(char, "valid", True):
            return None
        count = getattr(char, "count", None)
        if count is None:
            return None
        limit = getattr(char, "limit", None)
        return int(count), int(limit or self.cfg.free_char_limit)

    def _google_local_usage(self) -> tuple[int, int] | None:
        if not self.google_cfg.resolved_key():
            return None
        limit = max(1, int(getattr(self.google_cfg, "free_char_limit", 500_000) or 500_000))
        return self._google_usage.read_count(), limit

    def usage(self) -> tuple[int, int] | None:
        """(kullanılan, limit) karakter; lokal moddaysa veya alınamazsa None."""
        if self.engine == "local":
            return None
        if self.engine == "google":
            return self._google_local_usage()
        if self.engine == "auto_fallback":
            if self.cfg.resolved_key():
                deepl_usage = self._deepl_usage()
                if deepl_usage is not None:
                    return deepl_usage
            return self._google_local_usage()
        return self._deepl_usage()
