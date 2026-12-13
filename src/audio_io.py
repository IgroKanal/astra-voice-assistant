from __future__ import annotations

import asyncio
import ctypes
import hashlib
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import pyttsx3
import speech_recognition as sr

from src.config_loader import Settings
from src.audio_device_discovery import discover_audio_inputs, resolve_audio_input_index
from src.runtime_events import emit_activity, emit_event


@dataclass(frozen=True)
class ListenResult:
    ok: bool
    text: str = ""
    error: str = ""
    alternatives: list[str] = field(default_factory=list)
    failure_kind: str = ""


class VoiceIO:
    """Распознавание речи и озвучка ответа."""

    _EDGE_DEFAULT_FEMALE_VOICE = "ru-RU-SvetlanaNeural"
    _EDGE_DEFAULT_MALE_VOICE = "ru-RU-DmitryNeural"

    _EDGE_TTS_FAILURE_COOLDOWN_SECONDS = 90.0
    _STT_DIAGNOSTIC_MAX_BYTES = 1_000_000

    _RUSSIAN_VOICE_MARKERS = (
        "ru",
        "ru-ru",
        "russian",
        "рус",
        "irina",
        "pavel",
        "elena",
        "dmitry",
        "svetlana",
    )
    _FEMALE_VOICE_MARKERS = (
        "female", "feminine", "жен", "irina", "elena", "svetlana", "anna",
        "olga", "natalia", "marina", "tatyana", "tatiana", "yulia", "julia",
        "sarah", "aria", "zira",
    )
    _MALE_VOICE_MARKERS = (
        "male", "masculine", "муж", "dmitry", "dmitri", "pavel", "andrey",
        "andrei", "sergey", "sergei", "ivan", "mikhail", "nikolai",
        "alexander", "vladimir", "david", "mark",
    )

    def __init__(
        self,
        settings: Settings,
        logger: logging.Logger | None = None,
    ) -> None:
        self.settings = settings
        self.logger = logger or logging.getLogger(__name__)
        self.recognizer = sr.Recognizer()
        self.microphone: sr.Microphone | None = None
        self._enable_microphone_recovery = True

        self.tts_engine: Any | None = None
        self.tts_has_russian_voice = False
        self._sapi_tts_init_attempted = False
        self._sapi_tts_lock = threading.RLock()
        self._edge_tts_retry_after = 0.0
        self._response_cancellation_check: Callable[[], bool] | None = None
        self.edge_playback_command: str | None = None
        self.edge_tts_command: str | None = None
        self.tts_cache_dir = self._resolve_tts_cache_dir()
        self.alternative_selector: Callable[[list[str]], str] | None = None

        self._apply_recognizer_settings()
        self._init_microphone()
        self._init_tts()

    def set_alternative_selector(
        self,
        selector: Callable[[list[str]], str] | None,
    ) -> None:
        self.alternative_selector = selector

    def _apply_recognizer_settings(self) -> None:
        self.recognizer.dynamic_energy_threshold = (
            self.settings.stt_dynamic_energy_threshold
        )

        if self.settings.stt_energy_threshold > 0:
            self.recognizer.energy_threshold = self.settings.stt_energy_threshold

        self.recognizer.pause_threshold = self.settings.stt_pause_threshold
        self.recognizer.non_speaking_duration = (
            self.settings.stt_non_speaking_duration
        )
        self.recognizer.operation_timeout = min(
            60.0,
            max(1.0, self.settings.stt_recognition_timeout_seconds),
        )

        self.logger.info(
            "STT настройки: dynamic_energy=%s, energy=%s, pause=%s, non_speaking=%s",
            self.recognizer.dynamic_energy_threshold,
            self.recognizer.energy_threshold,
            self.recognizer.pause_threshold,
            self.recognizer.non_speaking_duration,
        )

    def _init_microphone(self) -> None:
        configured_index = getattr(self.settings, "stt_device_index", None)
        device_identity = getattr(self.settings, "stt_device_identity", "")
        endpoint_identity = getattr(
            self.settings, "stt_device_endpoint_identity", ""
        )
        device_index = configured_index
        if device_identity or endpoint_identity:
            device_index = resolve_audio_input_index(
                device_identity,
                discover_audio_inputs(),
                endpoint_identity=endpoint_identity,
            )
        candidates = (device_index, None) if device_index is not None else (None,)
        self.microphone = None
        for candidate in candidates:
            try:
                microphone = sr.Microphone(device_index=candidate)
                with microphone as source:
                    self.recognizer.adjust_for_ambient_noise(
                        source,
                        duration=self.settings.ambient_noise_duration_seconds,
                    )
                self.microphone = microphone
                if candidate is None and (
                    configured_index is not None
                    or bool(device_identity)
                    or bool(endpoint_identity)
                ):
                    message = "Сохранённый микрофон не найден; используется микрофон Windows по умолчанию."
                    self.logger.warning(message)
                    print(message)
                    emit_event("state", message)
                else:
                    self.logger.info("Микрофон инициализирован")
                return
            except Exception:
                self.logger.warning("Не удалось инициализировать микрофон%s", " по умолчанию" if candidate is None else " из настроек", exc_info=True)

    def _init_tts(self) -> None:
        if not self.settings.tts_enabled:
            self.logger.info("TTS отключён в настройках")
            return

        if self.settings.tts_engine == "edge":
            self._init_edge_tts()
            return

        if self.settings.tts_engine == "yandex":
            if not self.settings.tts_yandex_api_key:
                self.logger.warning(
                    "Yandex SpeechKit выбран, но YANDEX_SPEECHKIT_API_KEY не задан. "
                    "Сетевой запрос не выполнялся."
                )
            else:
                self.logger.info(
                    "Yandex SpeechKit TTS включён явно; текст голосовых ответов "
                    "будет отправляться поставщику."
                )
            return

        if self.settings.tts_engine in {"sapi", "pyttsx3"}:
            self._init_sapi_tts()
            return

        self.logger.warning(
            "Неизвестный TTS_ENGINE=%r. Использую edge.",
            self.settings.tts_engine,
        )
        self._init_edge_tts()

    def _init_edge_tts(self) -> None:
        playback_command = self._find_script_command("edge-playback")
        tts_command = self._find_script_command("edge-tts")

        if playback_command is None:
            self.edge_playback_command = None
            self.logger.error(
                "edge-playback не найден. Установи пакет: pip install edge-tts"
            )
            return

        self.edge_playback_command = playback_command
        self.edge_tts_command = tts_command

        if self.settings.tts_cache_enabled:
            self.tts_cache_dir.mkdir(parents=True, exist_ok=True)

        primary_voice, fallback_voice = self._edge_voice_pair()
        self.logger.info(
            "Edge TTS инициализирован. voice=%s, fallback=%s, rate=%s, "
            "volume=%s, pitch=%s, cache=%s, cache_dir=%s",
            primary_voice,
            fallback_voice,
            self.settings.tts_edge_rate,
            self.settings.tts_edge_volume,
            self.settings.tts_edge_pitch,
            self.settings.tts_cache_enabled,
            self.tts_cache_dir,
        )

        if self.settings.tts_cache_enabled and self.edge_tts_command is None:
            self.logger.warning(
                "edge-tts не найден. TTS-кэш не сможет генерировать mp3, "
                "но прямой edge-playback останется доступен."
            )

        if (
            self.settings.tts_cache_enabled
            and self.settings.tts_cache_prewarm_enabled
            and self.edge_tts_command is not None
        ):
            self._prewarm_tts_cache()

    def _find_script_command(self, command_name: str) -> str | None:
        scripts_dir = Path(sys.executable).parent
        for candidate in (
            scripts_dir / f"{command_name}.exe",
            scripts_dir / command_name,
        ):
            if candidate.exists():
                return str(candidate)

        command_from_path = shutil.which(command_name)
        if command_from_path:
            return command_from_path

        return None

    def _resolve_tts_cache_dir(self) -> Path:
        configured = getattr(self.settings, "tts_cache_dir", "").strip()
        if configured:
            return Path(configured).expanduser()

        local_app_data = os.getenv("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / "AstraVoiceAssistant" / "tts_cache"

        return Path.home() / ".astra_voice_assistant" / "tts_cache"

    def _prewarm_tts_cache(self) -> None:
        start = time.perf_counter()
        ready = 0
        generated = 0
        attempted = 0
        skipped_missing = 0
        max_new = max(0, self.settings.tts_cache_prewarm_max_new_phrases)
        primary_voice, _fallback_voice = self._edge_voice_pair()

        for phrase in self.settings.tts_cache_prewarm_phrases:
            phrase = phrase.strip()
            if not phrase:
                continue

            cache_path = self._edge_cache_path(text=phrase, voice=primary_voice)
            if cache_path.exists():
                self.logger.info("TTS cache hit: %s", cache_path.name)
                ready += 1
                continue

            # v0.10.6: не генерируем десятки новых фраз синхронно при старте.
            # Иначе запуск голосового режима может висеть 40-60 секунд.
            if attempted >= max_new:
                skipped_missing += 1
                self.logger.debug("TTS prewarm skip missing: %s", cache_path.name)
                continue

            attempted += 1
            cached = self._ensure_edge_cached_audio(
                text=phrase,
                voice=primary_voice,
            )
            if cached is not None and cached.exists():
                ready += 1
                generated += 1

        elapsed = time.perf_counter() - start
        self.logger.info(
            "TTS prewarm завершён: phrases=%s, ready=%s, attempted=%s, generated=%s, "
            "skipped_missing=%s, elapsed=%.2fs",
            len(self.settings.tts_cache_prewarm_phrases),
            ready,
            attempted,
            generated,
            skipped_missing,
            elapsed,
        )

    def _init_sapi_tts(self) -> None:
        self._sapi_tts_init_attempted = True
        try:
            engine = pyttsx3.init()
            voices = list(engine.getProperty("voices") or [])

            self._log_available_voices(voices)

            selected_voice = self._select_sapi_voice(voices)
            if selected_voice is not None:
                engine.setProperty("voice", selected_voice.id)
                self.tts_has_russian_voice = self._is_russian_sapi_voice(
                    selected_voice
                )
                self.logger.info(
                    "Выбран SAPI TTS-голос: %s | %s",
                    selected_voice.name,
                    selected_voice.id,
                )
            else:
                self.logger.warning(
                    "Совместимый с выбранным персонажем SAPI TTS-голос не найден."
                )

            engine.setProperty("rate", self.settings.tts_rate)
            engine.setProperty("volume", self.settings.tts_volume)

            self.tts_engine = engine
            self.logger.info(
                "SAPI TTS инициализирован. rate=%s, volume=%s, russian_voice=%s",
                self.settings.tts_rate,
                self.settings.tts_volume,
                self.tts_has_russian_voice,
            )
        except Exception:
            self.tts_engine = None
            self.logger.exception("Не удалось инициализировать SAPI TTS")

    def _log_available_voices(self, voices: list[Any]) -> None:
        if not self.settings.tts_debug_voices:
            return

        self.logger.info("Доступно SAPI TTS-голосов: %s", len(voices))
        for index, voice in enumerate(voices):
            self.logger.info(
                "SAPI voice #%s: name=%s | id=%s",
                index,
                getattr(voice, "name", ""),
                getattr(voice, "id", ""),
            )

    def _select_sapi_voice(self, voices: list[Any]) -> Any | None:
        if not voices:
            return None

        requested_voice = self.settings.tts_voice_name.strip().lower()
        if requested_voice:
            for voice in voices:
                voice_name = str(getattr(voice, "name", "")).lower()
                voice_id = str(getattr(voice, "id", "")).lower()

                if requested_voice in voice_name or requested_voice in voice_id:
                    return voice

        russian_voices = [voice for voice in voices if self._is_russian_sapi_voice(voice)]
        desired_gender = getattr(self.settings, "assistant_gender", "female")
        if desired_gender in {"female", "male"}:
            for voice in russian_voices:
                if self._sapi_voice_gender(voice) == desired_gender:
                    return voice

            # A voice with no reliable gender metadata is a safer fallback
            # than one the OS explicitly identifies as the opposite gender.
            for voice in russian_voices:
                if not self._sapi_voice_gender(voice):
                    return voice

            # Do not silently speak Russian in a voice known to contradict the
            # selected character. The caller can keep text output or use an
            # explicitly configured online voice instead.
            if russian_voices:
                return None

        if russian_voices:
            return russian_voices[0]

        return voices[0]

    def _edge_voice_pair(self) -> tuple[str, str]:
        """Resolve the built-in Edge pair to the active character's gender.

        Custom voice IDs are preserved. The two stock Russian voices used by
        the default configuration are treated as a pair so the character's
        primary voice does not silently stay female for a male profile.
        """
        primary = str(getattr(self.settings, "tts_edge_voice", "") or "").strip()
        fallback = str(
            getattr(self.settings, "tts_edge_fallback_voice", "") or ""
        ).strip()
        defaults = {
            (self._EDGE_DEFAULT_FEMALE_VOICE, self._EDGE_DEFAULT_MALE_VOICE),
            (self._EDGE_DEFAULT_MALE_VOICE, self._EDGE_DEFAULT_FEMALE_VOICE),
        }
        if (primary, fallback) in defaults:
            if getattr(self.settings, "assistant_gender", "female") == "male":
                return self._EDGE_DEFAULT_MALE_VOICE, self._EDGE_DEFAULT_FEMALE_VOICE
            return self._EDGE_DEFAULT_FEMALE_VOICE, self._EDGE_DEFAULT_MALE_VOICE
        if (primary, fallback) == ("en-US-AriaNeural", "en-US-GuyNeural") and getattr(self.settings, "assistant_gender", "female") == "male":
            return fallback, primary
        return primary, fallback

    def _sapi_voice_gender(self, voice: Any) -> str:
        """Return SAPI gender metadata, with conservative name hints as fallback."""
        metadata = str(getattr(voice, "gender", "") or "").strip().casefold()
        if metadata in {"female", "male"}:
            return metadata

        voice_text = (
            f"{getattr(voice, 'name', '')} {getattr(voice, 'id', '')}"
        ).casefold()
        if any(marker in voice_text for marker in self._FEMALE_VOICE_MARKERS):
            return "female"
        if any(marker in voice_text for marker in self._MALE_VOICE_MARKERS):
            return "male"
        return ""

    def _is_russian_sapi_voice(self, voice: Any) -> bool:
        voice_text = (
            f"{getattr(voice, 'name', '')} "
            f"{getattr(voice, 'id', '')} "
            f"{getattr(voice, 'languages', '')}"
        ).lower()

        return any(marker in voice_text for marker in self._RUSSIAN_VOICE_MARKERS)

    def _has_cyrillic(self, text: str) -> bool:
        return any("а" <= char.lower() <= "я" or char.lower() == "ё" for char in text)

    def listen_once(
        self,
        *,
        timeout_seconds: int | float | None = None,
        phrase_time_limit_seconds: int | float | None = None,
        prompt: str = "Слушаю...",
    ) -> ListenResult:
        options = dict(timeout_seconds=timeout_seconds, phrase_time_limit_seconds=phrase_time_limit_seconds, prompt=prompt)
        result = self._listen_once(**options)
        if result.failure_kind != "microphone" or not getattr(self, "_enable_microphone_recovery", False):
            return result
        from src.microphone_recovery import recover_microphone

        def reinitialize_and_listen() -> bool:
            nonlocal result
            self._init_microphone()
            if self.microphone is None:
                return False
            result = self._listen_once(**options)
            return result.failure_kind != "microphone"

        recovered = recover_microphone(
            reinitialize_and_listen,
            time.sleep,
            lambda attempt: emit_event("state", f"Восстанавливаю микрофон · попытка {attempt} из 2"),
        )
        if recovered:
            self.logger.info("Microphone capture recovered")
        return result

    def _listen_once(
        self,
        *,
        timeout_seconds: int | float | None = None,
        phrase_time_limit_seconds: int | float | None = None,
        prompt: str = "Слушаю...",
    ) -> ListenResult:
        if self.microphone is None:
            return ListenResult(False, error="Микрофон не доступен.", failure_kind="microphone")

        start = time.perf_counter()
        capture_elapsed = 0.0
        recognition_elapsed = 0.0
        timeout = (
            self.settings.listen_timeout_seconds
            if timeout_seconds is None
            else timeout_seconds
        )
        phrase_time_limit = (
            self.settings.phrase_time_limit_seconds
            if phrase_time_limit_seconds is None
            else phrase_time_limit_seconds
        )

        capture_completed = False
        try:
            capture_start = time.perf_counter()
            capture_active = False
            try:
                with self.microphone as source:
                    emit_event("state", "Слушаю · микрофон включён")
                    emit_activity("listening", True)
                    capture_active = True
                    if prompt:
                        print(prompt)
                    audio = self.recognizer.listen(
                        source,
                        timeout=timeout,
                        phrase_time_limit=phrase_time_limit,
                    )
                capture_completed = True
            finally:
                if capture_active:
                    emit_activity("listening", False)
                capture_elapsed = time.perf_counter() - capture_start

            emit_event("state", "Распознаю речь…")
            recognition_start = time.perf_counter()
            emit_activity("recognizing", True)
            try:
                alternatives = self._recognize_google_alternatives(audio)
            finally:
                emit_activity("recognizing", False)
                recognition_elapsed = time.perf_counter() - recognition_start
            if not alternatives:
                self._log_stt_timing(
                    start,
                    capture_elapsed,
                    recognition_elapsed,
                    "unknown",
                )
                return ListenResult(False, error="Не удалось распознать речь.")

            text = self._select_best_stt_alternative(alternatives)
            self._log_stt_timing(
                start,
                capture_elapsed,
                recognition_elapsed,
                "ok",
            )
            emit_event("transcript", text)
            self.logger.info("Речь распознана: %s символов", len(text))

            elapsed = time.perf_counter() - start

            if len(alternatives) > 1:
                self.logger.info("STT alternatives count=%s", len(alternatives))
                if text != alternatives[0].strip():
                    self._log_stt_diagnostic(
                        kind="alternative_selected",
                        text=text,
                        alternatives=alternatives,
                        elapsed=elapsed,
                    )

            return ListenResult(True, text=text, alternatives=alternatives)
        except sr.WaitTimeoutError:
            elapsed = time.perf_counter() - start
            self._log_stt_timing(
                start,
                capture_elapsed,
                recognition_elapsed,
                "timeout",
            )
            self._log_stt_diagnostic(
                kind="timeout",
                text="",
                alternatives=[],
                elapsed=elapsed,
            )
            return ListenResult(False, error="Речь не распознана.")
        except sr.UnknownValueError:
            elapsed = time.perf_counter() - start
            self._log_stt_timing(
                start,
                capture_elapsed,
                recognition_elapsed,
                "unknown",
            )
            self._log_stt_diagnostic(
                kind="unknown",
                text="",
                alternatives=[],
                elapsed=elapsed,
            )
            return ListenResult(False, error="Не удалось распознать речь.")
        except sr.RequestError:
            elapsed = time.perf_counter() - start
            self._log_stt_timing(
                start,
                capture_elapsed,
                recognition_elapsed,
                "request_error",
            )
            self.logger.exception("Ошибка сервиса распознавания речи")
            return ListenResult(
                False,
                error="Сервис распознавания речи недоступен. Проверь интернет.",
            )
        except Exception as exc:
            elapsed = time.perf_counter() - start
            self._log_stt_timing(
                start,
                capture_elapsed,
                recognition_elapsed,
                "error",
            )
            if not capture_completed:
                self.microphone = None
                self.logger.error("Ошибка захвата микрофона (%s); голосовой режим остановлен", type(exc).__name__)
                return ListenResult(False, error="Микрофон недоступен. Проверь устройство и перезапусти голосовой режим.", failure_kind="microphone")
            self.logger.exception("Непредвиденная ошибка STT")
            return ListenResult(False, error="Произошла ошибка распознавания речи.")

    def _log_stt_timing(
        self,
        start: float,
        capture_elapsed: float,
        recognition_elapsed: float,
        status: str,
    ) -> None:
        total_elapsed = time.perf_counter() - start
        self.logger.info(
            "STT timing: capture=%.2fs recognition=%.2fs total=%.2fs [%s]",
            capture_elapsed,
            recognition_elapsed,
            total_elapsed,
            status,
        )

    def _recognize_google_alternatives(self, audio: sr.AudioData) -> list[str]:
        if not self.settings.stt_show_alternatives:
            text = self.recognizer.recognize_google(
                audio,
                language=self.settings.speech_language,
            )
            return [text.strip()] if text.strip() else []

        raw_result = self.recognizer.recognize_google(
            audio,
            language=self.settings.speech_language,
            show_all=True,
        )

        if not isinstance(raw_result, dict):
            return []

        alternatives: list[str] = []
        for item in raw_result.get("alternative", []):
            transcript = str(item.get("transcript", "")).strip()
            if transcript:
                alternatives.append(transcript)

        return alternatives

    def _select_best_stt_alternative(self, alternatives: list[str]) -> str:
        if not alternatives:
            return ""

        cleaned = [item.strip() for item in alternatives if item.strip()]
        if not cleaned:
            return ""

        if (
            self.settings.stt_command_aware_alternatives
            and self.alternative_selector is not None
        ):
            try:
                selected = self.alternative_selector(cleaned).strip()
                if selected:
                    return selected
            except Exception:
                self.logger.exception("Ошибка command-aware выбора STT alternative")

        if not self.settings.stt_prefer_cyrillic:
            return cleaned[0]

        def score(text: str) -> tuple[int, int]:
            cyrillic_count = sum(
                1 for char in text if "а" <= char.lower() <= "я" or char == "ё"
            )
            return cyrillic_count, len(text)

        return max(cleaned, key=score).strip()

    def _log_stt_diagnostic(
        self,
        kind: str,
        text: str,
        alternatives: list[str],
        elapsed: float,
    ) -> None:
        if not self.settings.stt_mistake_log_enabled:
            return

        try:
            path = Path(self.settings.stt_mistake_log_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            line = (
                f"{time.strftime('%Y-%m-%d %H:%M:%S')} | "
                f"{kind} | elapsed={elapsed:.2f}s | "
                f"selected={text!r} | alternatives={alternatives!r}\n"
            )
            encoded_size = len(line.encode("utf-8"))
            current_size = path.stat().st_size if path.exists() else 0
            if current_size + encoded_size > self._STT_DIAGNOSTIC_MAX_BYTES:
                return
            with path.open("a", encoding="utf-8") as stream:
                stream.write(line)
        except Exception:
            self.logger.debug("Не удалось записать STT diagnostic log", exc_info=True)

    def set_response_cancellation_check(
        self, cancelled: Callable[[], bool] | None
    ) -> None:
        """Connect a runtime-owned response cancellation signal to TTS."""
        if cancelled is not None and not callable(cancelled):
            raise TypeError("Cancellation check must be callable")
        self._response_cancellation_check = cancelled

    @staticmethod
    def _is_cancelled(cancelled: Callable[[], bool] | None) -> bool:
        if cancelled is None:
            return False
        try:
            return bool(cancelled())
        except Exception:
            # A broken cancellation channel must fail closed for playback.
            return True

    def speak(self, text: str, *, cancelled: Callable[[], bool] | None = None) -> None:
        text = text.strip()
        if not text:
            return

        self.publish_response(text)
        self.speak_audio_only(text, cancelled=cancelled)

    def publish_response(self, text: str) -> None:
        """Show one complete assistant answer without starting another TTS pass."""
        text = text.strip()
        if not text:
            return
        if not emit_event("assistant", text):
            print(f"Астра: {text}")
        self.logger.info("Ответ подготовлен: %s символов", len(text))

    def speak_audio_only(
        self,
        text: str,
        *,
        manage_state: bool = True,
        cancelled: Callable[[], bool] | None = None,
    ) -> bool:
        """Speak one bounded answer fragment without duplicating the chat event."""
        text = text.strip()
        if not text or not self.settings.tts_enabled:
            return False
        if cancelled is None:
            cancelled = getattr(self, "_response_cancellation_check", None)
        if self._is_cancelled(cancelled):
            return False
        if manage_state:
            emit_event("state", "Говорю…")
        emit_activity("speaking", True)
        try:
            if self.settings.tts_engine == "edge":
                if cancelled is None:
                    return self._speak_edge(text)
                return self._speak_edge(text, cancelled=cancelled)
            if self.settings.tts_engine == "yandex":
                if cancelled is None:
                    return self._speak_yandex(text)
                return self._speak_yandex(text, cancelled=cancelled)
            if cancelled is None:
                return self._speak_sapi(text)
            return self._speak_sapi(text, cancelled=cancelled)
        finally:
            emit_activity("speaking", False)
            if manage_state:
                emit_event("state", "Голосовой режим · микрофон включён")

    def speak_private_local(self, text: str) -> bool:
        """Speak a bounded document excerpt with SAPI without emitting its text."""
        if not self.settings.tts_enabled or self.settings.tts_engine != "sapi" or self.tts_engine is None:
            return False
        from src.desktop_file_search import normalize_spoken_excerpt

        try:
            excerpt = normalize_spoken_excerpt(text)
        except (TypeError, ValueError):
            return False
        if self._has_cyrillic(excerpt) and not self.tts_has_russian_voice:
            return False
        emit_event("state", "Читаю выбранный документ локально…")
        emit_activity("speaking", True)
        started = time.perf_counter()
        try:
            self._run_sapi(excerpt)
            return True
        except Exception as exc:
            # Never log the spoken document text or a third-party engine's
            # exception message; either may include the input payload.
            self.logger.error("Приватная локальная SAPI-озвучка завершилась ошибкой (%s)", type(exc).__name__)
            return False
        finally:
            emit_activity("speaking", False)
            self._log_tts_timing(started, "sapi_private")
            emit_event("state", "Голосовой режим · микрофон включён")

    def _speak_edge(
        self, text: str, *, cancelled: Callable[[], bool] | None = None
    ) -> bool:
        start = time.perf_counter()
        primary_voice, fallback_voice = self._edge_voice_pair()
        if self._is_cancelled(cancelled):
            return False

        if self.edge_playback_command is None:
            self.logger.error("Edge TTS недоступен: edge-playback не найден.")
            return self._speak_sapi_fallback(
                text, start, reason="helper_missing", cancelled=cancelled
            )

        if self.settings.tts_cache_enabled:
            # Dynamic replies use direct playback on a miss. Persisting every
            # unique answer duplicates synthesis and can grow the cache forever;
            # only the explicitly bounded startup prewarm writes new phrases.
            cached = self._edge_cache_path(
                text=text,
                voice=primary_voice,
            )
            played = False
            if cached.is_file():
                if cancelled is None:
                    played = self._play_cached_audio(cached)
                else:
                    played = self._play_cached_audio(cached, cancelled=cancelled)
            if played:
                self._log_tts_timing(start, "cache")
                return True
            if self._is_cancelled(cancelled):
                return False
            self.logger.debug("TTS cache miss: using direct playback to avoid synthesis wait")

        retry_after = getattr(self, "_edge_tts_retry_after", 0.0)
        now = time.monotonic()
        if retry_after > now:
            self.logger.info(
                "Edge TTS временно пропущен после недавнего сбоя; локальный резервный голос"
            )
            return self._speak_sapi_fallback(
                text, start, reason="cooldown", cancelled=cancelled
            )

        playback_timeout = min(
            60.0,
            max(1.0, self.settings.tts_playback_timeout_seconds),
        )
        deadline = time.monotonic() + playback_timeout
        primary_budget = deadline - time.monotonic()
        if primary_budget > 0 and self._speak_edge_direct(
            text,
            primary_voice,
            timeout_seconds=primary_budget,
            **({"cancelled": cancelled} if cancelled is not None else {}),
        ):
            self._edge_tts_retry_after = 0.0
            self._log_tts_timing(start, "direct")
            return True
        if self._is_cancelled(cancelled):
            return False

        if fallback_voice and fallback_voice != primary_voice:
            self.logger.warning(
                "Edge TTS primary voice failed. Пробую fallback voice: %s",
                fallback_voice,
            )
            fallback_budget = deadline - time.monotonic()
            if fallback_budget > 0 and self._speak_edge_direct(
                text,
                fallback_voice,
                timeout_seconds=fallback_budget,
                **({"cancelled": cancelled} if cancelled is not None else {}),
            ):
                self._edge_tts_retry_after = 0.0
                self._log_tts_timing(start, "direct_fallback_voice")
                return True
            if self._is_cancelled(cancelled):
                return False

        self._edge_tts_retry_after = (
            time.monotonic() + self._EDGE_TTS_FAILURE_COOLDOWN_SECONDS
        )
        if self._speak_sapi_fallback(
            text, start, reason="edge_failed", cancelled=cancelled
        ):
            return True
        self._log_tts_timing(start, "failed")
        print("[TTS ошибка] Не удалось озвучить ответ.")
        return False

    def _speak_yandex(
        self, text: str, *, cancelled: Callable[[], bool] | None = None
    ) -> bool:
        """Play opt-in Yandex PCM chunks as the v3 REST stream arrives."""
        from src.yandex_speechkit import (
            AUDIO_SAMPLE_RATE_HZ,
            YandexSpeechKitCancelled,
            YandexSpeechKitClient,
            resolve_russian_voice,
            split_text_for_requests,
        )

        if cancelled is None:
            cancelled = getattr(self, "_response_cancellation_check", None)
        if self._is_cancelled(cancelled):
            return False
        api_key = str(getattr(self.settings, "tts_yandex_api_key", "") or "").strip()
        if not api_key:
            self.logger.warning(
                "Yandex SpeechKit TTS не запущен: API-ключ не настроен"
            )
            return False

        audio = None
        output_stream = None
        first_audio_at: float | None = None
        started = time.perf_counter()
        try:
            voice = resolve_russian_voice(
                avatar_id=getattr(self.settings, "assistant_avatar_id", ""),
                gender=getattr(self.settings, "assistant_gender", "female"),
                requested_voice=getattr(self.settings, "tts_voice_name", ""),
            )
            phrases = split_text_for_requests(text)
            if not phrases:
                return False

            total_budget = min(
                60.0,
                max(1.0, float(getattr(self.settings, "tts_playback_timeout_seconds", 25.0))),
            )
            deadline = time.monotonic() + total_budget
            request_timeout = min(
                60.0,
                max(1.0, float(getattr(self.settings, "tts_yandex_timeout_seconds", 25.0))),
                total_budget,
            )
            client = YandexSpeechKitClient(
                api_key,
                folder_id=getattr(self.settings, "tts_yandex_folder_id", ""),
                timeout_seconds=request_timeout,
            )

            # PyAudio is already a runtime dependency for microphone capture;
            # no additional audio package or model is downloaded for TTS.
            import pyaudio

            audio = pyaudio.PyAudio()
            output_stream = audio.open(
                format=pyaudio.paInt16,
                channels=1,
                rate=AUDIO_SAMPLE_RATE_HZ,
                output=True,
            )

            def play_chunk(pcm: bytes) -> None:
                nonlocal first_audio_at
                if self._is_cancelled(cancelled):
                    raise YandexSpeechKitCancelled("Синтез отменён")
                if time.monotonic() >= deadline:
                    raise TimeoutError("SpeechKit playback budget exceeded")
                if first_audio_at is None:
                    first_audio_at = time.perf_counter()
                    if self.settings.tts_log_timing:
                        self.logger.info(
                            "TTS timing: %.2fs [yandex_first_audio]",
                            first_audio_at - started,
                        )
                # Keep each blocking audio write short so the next check can
                # observe Stop even when a provider returns a large chunk.
                block_bytes = 2 * (AUDIO_SAMPLE_RATE_HZ // 20)
                for offset in range(0, len(pcm), block_bytes):
                    if self._is_cancelled(cancelled):
                        raise YandexSpeechKitCancelled("Синтез отменён")
                    if time.monotonic() >= deadline:
                        raise TimeoutError("SpeechKit playback budget exceeded")
                    output_stream.write(
                        pcm[offset:offset + block_bytes], exception_on_underflow=False
                    )

            def synthesis_cancelled() -> bool:
                return self._is_cancelled(cancelled) or time.monotonic() >= deadline

            for phrase in phrases:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("SpeechKit playback budget exceeded")
                client.timeout_seconds = min(request_timeout, remaining)
                client.stream_synthesize(
                    phrase,
                    voice=voice.voice_id,
                    on_audio_chunk=play_chunk,
                    cancelled=synthesis_cancelled,
                )

            self._log_tts_timing(started, "yandex_speechkit_stream")
            return first_audio_at is not None
        except YandexSpeechKitCancelled:
            self.logger.info("Yandex SpeechKit TTS остановлен или исчерпал лимит ожидания")
            return False
        except Exception as exc:
            # Provider/HTTP error text can contain request content; keep logs
            # limited to exception type and never silently fall back to a
            # different remote or gender-mismatched voice.
            self.logger.error(
                "Yandex SpeechKit TTS завершился ошибкой (%s)",
                type(exc).__name__,
            )
            return False
        finally:
            if output_stream is not None:
                try:
                    output_stream.stop_stream()
                except Exception:
                    pass
                try:
                    output_stream.close()
                except Exception:
                    pass
            if audio is not None:
                try:
                    audio.terminate()
                except Exception:
                    pass

    def _ensure_sapi_tts(self) -> bool:
        if getattr(self, "tts_engine", None) is not None:
            return True

        lock = getattr(self, "_sapi_tts_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._sapi_tts_lock = lock

        with lock:
            if getattr(self, "tts_engine", None) is not None:
                return True
            if getattr(self, "_sapi_tts_init_attempted", False):
                return False

            self._sapi_tts_init_attempted = True
            self._init_sapi_tts()
            return self.tts_engine is not None

    def _speak_sapi_fallback(
        self,
        text: str,
        start: float,
        *,
        reason: str,
        cancelled: Callable[[], bool] | None = None,
    ) -> bool:
        if self._is_cancelled(cancelled):
            return False
        # A desktop response uses the SAPI engine on the runtime thread.
        # A failed early fragment is retried there as part of the final reply.
        if cancelled is not None and threading.current_thread() is not threading.main_thread():
            return False
        if not self._ensure_sapi_tts():
            self.logger.warning(
                "Локальный резервный SAPI-голос недоступен; причина=%s", reason
            )
            self._log_tts_timing(start, "failed")
            return False

        self.logger.warning("Использую локальный SAPI-голос как резерв; причина=%s", reason)
        if cancelled is None:
            return self._speak_sapi(text)
        return self._speak_sapi(text, cancelled=cancelled)

    def _ensure_edge_cached_audio(self, text: str, voice: str) -> Path | None:
        cache_path = self._edge_cache_path(text=text, voice=voice)
        if cache_path.exists():
            self.logger.info("TTS cache hit: %s", cache_path.name)
            return cache_path

        if self.edge_tts_command is None:
            return None

        self.logger.info("TTS cache miss: %s", cache_path.name)
        cache_path.parent.mkdir(parents=True, exist_ok=True)

        tmp_path = cache_path.with_suffix(".tmp.mp3")
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)

        command = [
            self.edge_tts_command,
            "--voice",
            voice,
            "--rate",
            self.settings.tts_edge_rate,
            "--volume",
            self.settings.tts_edge_volume,
            "--pitch",
            self.settings.tts_edge_pitch,
            "--text",
            text,
            "--write-media",
            str(tmp_path),
        ]

        try:
            subprocess.run(
                command,
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=max(5, self.settings.tts_cache_generation_timeout_seconds),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            tmp_path.replace(cache_path)
            return cache_path
        except subprocess.TimeoutExpired:
            self.logger.warning(
                "Не удалось создать TTS cache: timeout after %ss",
                max(5, self.settings.tts_cache_generation_timeout_seconds),
            )
            tmp_path.unlink(missing_ok=True)
            return None
        except subprocess.CalledProcessError as exc:
            error_text = (exc.stderr or "").strip()
            if not error_text:
                error_text = "edge-tts вернул ошибку без текста stderr"
            self.logger.warning("Не удалось создать TTS cache: %s", error_text)
            tmp_path.unlink(missing_ok=True)
            return None
        except Exception:
            self.logger.exception("Непредвиденная ошибка создания TTS cache")
            tmp_path.unlink(missing_ok=True)
            return None

    def _edge_cache_path(self, text: str, voice: str) -> Path:
        cache_key = "|".join(
            (
                voice,
                self.settings.tts_edge_rate,
                self.settings.tts_edge_volume,
                self.settings.tts_edge_pitch,
                text,
            )
        )
        digest = hashlib.sha256(cache_key.encode("utf-8")).hexdigest()[:24]
        return self.tts_cache_dir / f"{digest}.mp3"

    def _play_cached_audio(
        self, path: Path, *, cancelled: Callable[[], bool] | None = None,
        deadline: float | None = None,
    ) -> bool:
        """
        Воспроизводит mp3 из кэша через Windows MCI.

        Это не использует PowerShell и не запускает отдельный плеер.
        Поэтому нет ParserError и нет зависания на WMPlayer.OCX.
        """
        alias = "astra_tts_" + hashlib.md5(
            f"{path}|{time.perf_counter()}".encode("utf-8")
        ).hexdigest()[:10]

        opened = False

        try:
            if self._is_cancelled(cancelled) or (deadline is not None and time.monotonic() >= deadline):
                return False
            self._mci_send(f'open "{path}" type mpegvideo alias {alias}')
            opened = True
            if cancelled is None:
                self._mci_send(f"play {alias} wait")
                return True

            self._mci_send(f"play {alias}")
            if deadline is None:
                deadline = time.monotonic() + min(60.0, max(1.0, self.settings.tts_playback_timeout_seconds))
            while True:
                if self._is_cancelled(cancelled) or time.monotonic() >= deadline:
                    try:
                        self._mci_send(f"stop {alias}")
                    except Exception:
                        self.logger.debug("Не удалось остановить TTS cache через MCI")
                    return False
                mode = self._mci_query(f"status {alias} mode").casefold()
                if mode != "playing":
                    return mode == "stopped"
                time.sleep(0.05)
        except Exception as exc:
            self.logger.warning("Не удалось воспроизвести TTS cache через MCI: %s", exc)
            return False
        finally:
            if opened:
                try:
                    self._mci_send(f"close {alias}")
                except Exception:
                    self.logger.debug("Не удалось закрыть MCI alias: %s", alias)

    def _mci_send(self, command: str) -> None:
        winmm = ctypes.windll.winmm
        error_code = winmm.mciSendStringW(command, None, 0, None)

        if error_code == 0:
            return

        buffer = ctypes.create_unicode_buffer(512)
        winmm.mciGetErrorStringW(error_code, buffer, len(buffer))
        raise RuntimeError(f"MCI error {error_code}: {buffer.value}; command={command}")

    def _mci_query(self, command: str) -> str:
        winmm = ctypes.windll.winmm
        buffer = ctypes.create_unicode_buffer(128)
        error_code = winmm.mciSendStringW(command, buffer, len(buffer), None)
        if error_code != 0:
            raise RuntimeError(f"MCI query failed with error {int(error_code)}")
        return buffer.value

    def _speak_edge_direct(
        self,
        text: str,
        voice: str,
        *,
        timeout_seconds: float,
        cancelled: Callable[[], bool] | None = None,
    ) -> bool:
        if self.edge_playback_command is None:
            return False

        command = [
            self.edge_playback_command,
            "--voice",
            voice,
            "--rate",
            self.settings.tts_edge_rate,
            "--volume",
            self.settings.tts_edge_volume,
            "--pitch",
            self.settings.tts_edge_pitch,
            "--text",
            text,
        ]

        if self._is_cancelled(cancelled):
            return False
        if cancelled is not None:
            return self._speak_edge_cancellable(text, voice, timeout_seconds, cancelled)

        try:
            env = os.environ.copy()
            helper_dir = str(Path(self.edge_playback_command).resolve().parent)
            env["PATH"] = helper_dir + os.pathsep + env.get("PATH", "")
            subprocess.run(
                command,
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_seconds,
                env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return True
        except subprocess.TimeoutExpired:
            self.logger.warning(
                "Edge TTS превысил лимит ожидания %.1fс",
                timeout_seconds,
            )
            return False
        except subprocess.CalledProcessError as exc:
            self.logger.error("Ошибка Edge TTS: %s", exc.stderr)
            return False
        except Exception:
            self.logger.exception("Непредвиденная ошибка Edge TTS")
            return False

    def _speak_edge_cancellable(
        self, text: str, voice: str, timeout_seconds: float, cancelled: Callable[[], bool]
    ) -> bool:
        from edge_tts import Communicate

        deadline = time.monotonic() + timeout_seconds

        async def synthesize(path: Path) -> bool:
            engine = Communicate(
                text, voice, rate=self.settings.tts_edge_rate,
                volume=self.settings.tts_edge_volume, pitch=self.settings.tts_edge_pitch,
            )
            task = asyncio.create_task(engine.save(str(path)))
            try:
                while not self._is_cancelled(cancelled):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    done, _ = await asyncio.wait({task}, timeout=min(0.05, remaining))
                    if done:
                        task.result()
                        return not self._is_cancelled(cancelled)
                return False
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

        try:
            with tempfile.TemporaryDirectory(prefix="astra-tts-") as directory:
                path = Path(directory) / "reply.mp3"
                if not asyncio.run(synthesize(path)):
                    return False
                return self._play_cached_audio(path, cancelled=cancelled, deadline=deadline)
        except Exception as exc:
            self.logger.warning("Ошибка синтеза Edge TTS (%s)", type(exc).__name__)
            return False

    def _log_tts_timing(self, start: float, mode: str) -> None:
        if not self.settings.tts_log_timing:
            return

        elapsed = time.perf_counter() - start
        self.logger.info("TTS timing: %.2fs [%s]", elapsed, mode)

    def _speak_sapi(
        self, text: str, *, cancelled: Callable[[], bool] | None = None
    ) -> bool:
        if self.tts_engine is None:
            return False
        if self._is_cancelled(cancelled):
            return False

        if self._has_cyrillic(text) and not self.tts_has_russian_voice:
            self.logger.warning(
                "Ответ содержит кириллицу, но совместимый русский SAPI-голос "
                "для выбранного персонажа не найден. "
                "Озвучка пропущена."
            )
            return False

        started = time.perf_counter()
        try:
            return self._run_sapi(text, cancelled=cancelled)
        except Exception:
            self.logger.exception("Ошибка SAPI TTS")
            print("[TTS ошибка] Не удалось озвучить ответ, но текст выведен.")
            return False
        finally:
            self._log_tts_timing(started, "sapi")

    def _run_sapi(
        self, text: str, *, cancelled: Callable[[], bool] | None = None
    ) -> bool:
        lock = getattr(self, "_sapi_tts_lock", None)
        if lock is None:
            lock = threading.RLock()
        with lock:
            if self._is_cancelled(cancelled):
                return False
            self.tts_engine.say(text)
            if cancelled is None or not all(
                callable(getattr(self.tts_engine, name, None))
                for name in ("startLoop", "iterate", "isBusy", "stop", "endLoop")
            ):
                self.tts_engine.runAndWait()
                return not self._is_cancelled(cancelled)

            loop_started = False
            deadline = time.monotonic() + min(60.0, max(1.0, self.settings.tts_playback_timeout_seconds))
            try:
                self.tts_engine.startLoop(False)
                loop_started = True
                while True:
                    if self._is_cancelled(cancelled) or time.monotonic() >= deadline:
                        self.tts_engine.stop()
                        return False
                    self.tts_engine.iterate()
                    if not self.tts_engine.isBusy():
                        return True
                    time.sleep(0.01)
            finally:
                if loop_started:
                    self.tts_engine.endLoop()
