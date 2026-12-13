from __future__ import annotations

import argparse
import logging
import json
import os
import platform
import re
import subprocess
import sys
import time
import webbrowser
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from src.ai_client import AIClient, LLMResult
from src.assistant_persona import character_phrase
from src.background_tasks import BackgroundTaskError, BackgroundTaskManager
from src.action_policy import ActionPolicy, action_confirmation_prompt
from src.action_audit import record_action
from src.capability_overrides import CapabilityOverrideStore
from src.capability_inventory import discover_capability_inventory
from src.audio_io import ListenResult, VoiceIO
from src.desktop_cancellation import DesktopCancellationEvent
from src.command_parser import (
    CommandType,
    ParsedCommand,
    AMBIGUOUS_CHAT_TARGET,
    AMBIGUOUS_MUSIC_TARGET,
    CANCEL_NEXT_REMINDER_TARGET,
    CANCEL_REMINDER_MATCH_PREFIX,
    CANCEL_REMINDER_UI_TARGET,
    LIST_UPCOMING_REMINDERS_TARGET,
    MEMORY_FORGET_PREFIX,
    MEMORY_HELP_TARGET,
    MEMORY_LIST_TARGET,
    MEMORY_SAVE_TARGET,
    MEMORY_SEARCH_PREFIX,
    FILE_OPEN_HELP_TARGET,
    FILE_READ_HELP_TARGET,
    FILE_READ_NEXT_TARGET,
    FILE_QUESTION_HELP_TARGET,
    FILE_SEARCH_HELP_TARGET,
    FILE_MUTATION_HELP_TARGET,
    WEB_ANSWER_HELP_TARGET,
    BACKGROUND_TASK_HELP_TARGET,
    MIXED_COMMAND_TARGET,
    UNRESOLVED_CONTEXT_TARGET,
    UNSUPPORTED_CLOSE_TARGET,
    UNSUPPORTED_OPEN_TARGET,
    extract_command_after_wake,
    is_command_like_text,
    normalize_text,
    parse_command_text,
)
from src.config_loader import AppConfig, ConfigError, Settings, load_apps_config, load_settings
from src.folder_controller import FolderController
from src.keyboard_controller import KeyboardController
from src.media_controller import MediaController
from src.runtime_events import emit_activity, emit_assistant_profile, emit_event
from src.routine_controller import RoutineConfigError, RoutineController, RoutineDefinition
from src.system_controller import SystemController
from src.system_discovery import (
    BrowserDiscovery,
    discover_registered_applications,
    discover_vpn_tunnel_services,
    discover_windows_browsers,
    is_supported_vpn_tunnel_service,
    merge_discovered_browsers,
    resolve_browser_preference,
    resolve_vpn_service_preference,
)
from src.vpn_controller import VpnController
from src.window_controller import WindowController
from src.streaming_speech import EarlySpeechCoordinator, FirstSentenceBuffer
from src.logger_setup import setup_logging
from src.task_router import (
    ActionType,
    AssistantAction,
    find_site_url,
    google_search_url,
    normalize_url_or_site,
    youtube_search_url,
)
from src.windows_app_manager import WindowsAppManager


_DIRECT_COMMAND_TYPES = {
    CommandType.OPEN_APP,
    CommandType.CLOSE_APP,
    CommandType.OPEN_URL,
    CommandType.OPEN_FOLDER,
    CommandType.WEB_SEARCH,
    CommandType.GET_TIME,
    CommandType.GET_DATE,
    CommandType.KEYBOARD_SHORTCUT,
    CommandType.MEDIA_CONTROL,
    CommandType.HELP,
    CommandType.VPN_CONTROL,
    CommandType.WINDOW_CONTROL,
    CommandType.VOICE_FEEDBACK,
    CommandType.ROUTINE,
    CommandType.REMINDER,
    CommandType.CLEAR_DIALOGUE,
    CommandType.EXIT,
}

_WAKE_REQUIRED_TYPES = {
    CommandType.TYPE_TEXT,
    CommandType.SCREENSHOT,
    CommandType.SYSTEM_INFO,
    CommandType.MEMORY_NOTE,
    CommandType.FILE_SEARCH,
    CommandType.FILE_OPEN,
    CommandType.FILE_READ,
    CommandType.FILE_QUESTION,
    CommandType.FILE_MUTATION,
    CommandType.WEB_ANSWER,
    CommandType.BACKGROUND_ASK,
    CommandType.BACKGROUND_LIST,
    CommandType.BACKGROUND_CANCEL,
    CommandType.BACKGROUND_RESULT,
    CommandType.CLEAR_DIALOGUE,
}

_ROUTER_BLOCKED_ACTION_TYPES = {
    ActionType.KEYBOARD_SHORTCUT,
    ActionType.MEDIA_CONTROL,
    ActionType.TYPE_TEXT,
    ActionType.SCREENSHOT,
    ActionType.SYSTEM_INFO,
    ActionType.VPN_CONTROL,
    ActionType.WINDOW_CONTROL,
    ActionType.VOICE_FEEDBACK,
    ActionType.ROUTINE,
    ActionType.REMINDER,
    ActionType.MEMORY_NOTE,
    ActionType.FILE_SEARCH,
    ActionType.FILE_OPEN,
    ActionType.FILE_READ,
    ActionType.FILE_QUESTION,
    ActionType.FILE_MUTATION,
    ActionType.WEB_ANSWER,
    ActionType.BACKGROUND_ASK,
    ActionType.BACKGROUND_LIST,
    ActionType.BACKGROUND_CANCEL,
    ActionType.BACKGROUND_RESULT,
    ActionType.CLEAR_DIALOGUE,
}

_REQUIRES_WAKE_TARGET = "__requires_wake__"
_PENDING_TTL_SECONDS = 20.0
_MAX_VPN_VOICE_CHOICES = 9


@dataclass
class TurnState:
    last_router_call_at: float = 0.0
    last_recognized_text: str = ""
    last_assistant_response: str = ""
    microphone_failed: bool = False
    pending_kind: str = ""
    pending_created_at: float = 0.0
    pending_confirmation_action: AssistantAction | None = None
    pending_confirmation_vpn_service: str = ""
    pending_vpn_action: AssistantAction | None = None
    pending_vpn_services: tuple[str, ...] = ()
    pending_discovered_app: object | None = None
    pending_app_identity: tuple[int, int, int, int] | None = None
    last_context_kind: str = ""
    last_context_target: str = ""
    last_context_at: float = 0.0
    private_read_filename: str = ""
    private_read_offset: int = 0
    private_read_updated_at: float = 0.0
    private_read_workspace_generation: int = 0

    def clear_private_read_cursor(self) -> None:
        self.private_read_filename = ""
        self.private_read_offset = 0
        self.private_read_updated_at = 0.0
        self.private_read_workspace_generation = 0


@dataclass(frozen=True)
class TurnContext:
    settings: Settings
    apps: dict[str, AppConfig]
    app_manager: WindowsAppManager
    keyboard: KeyboardController
    folders: FolderController
    system: SystemController
    vpn: VpnController
    windows: WindowController
    ai_client: AIClient
    logger: logging.Logger
    respond: Callable[[str], None]
    get_follow_up: Callable[[], str]
    allow_conversation_without_wake: bool
    respond_to_unknown: bool
    state: TurnState
    routines: RoutineController | None = None
    media: MediaController | None = None
    audit: Callable | None = None
    file_search: Callable | None = None
    file_open: Callable | None = None
    file_read: Callable | None = None
    file_question: Callable | None = None
    speak_private_local: Callable[[str], bool] | None = None
    speak_partial: Callable[[str], bool] | None = None
    respond_streamed: Callable[[str, str], None] | None = None
    background_tasks: BackgroundTaskManager | None = None
    web_answer: Callable[[str], object] | None = None
    web_sources: Callable[[tuple], None] | None = None
    file_mutation: object | None = None
    available_auto_scopes: frozenset[str] | None = None
    cancellation_signal: object | None = None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Голосовой ассистент Астра для Windows")
    parser.add_argument(
        "--text",
        action="store_true",
        help="Текстовый режим для теста без микрофона.",
    )
    parser.add_argument(
        "--stt-test",
        action="store_true",
        help="Безопасная диагностика распознавания речи без выполнения команд.",
    )
    return parser


def ensure_windows(logger: logging.Logger) -> None:
    current_os = platform.system().lower()
    if current_os != "windows":
        logger.warning(
            "Проект рассчитан только на Windows. Текущая ОС: %s",
            platform.system(),
        )
        print("Предупреждение: этот MVP рассчитан только на Windows 10/11.")



def _parsed_for_scoring(text: str, settings: Settings) -> tuple[ParsedCommand, bool]:
    parsed = extract_command_after_wake(text, settings.wake_phrases)
    had_wake = parsed.type != CommandType.NO_WAKE
    if parsed.type == CommandType.NO_WAKE:
        parsed = parse_command_text(text)
    return parsed, had_wake


def score_stt_alternative(
    text: str,
    settings: Settings,
    app_manager: WindowsAppManager,
) -> int:
    parsed, had_wake = _parsed_for_scoring(text, settings)
    normalized = normalize_text(text)
    score = 0

    if had_wake:
        score += 15

    local_types = _DIRECT_COMMAND_TYPES | _WAKE_REQUIRED_TYPES
    if parsed.type in local_types:
        score += 120
    elif parsed.type == CommandType.ASK_LLM:
        score += 20 if is_command_like_text(text) else 5
    elif parsed.type in {CommandType.NO_WAKE, CommandType.EMPTY}:
        score -= 50

    if parsed.type in {CommandType.OPEN_APP, CommandType.CLOSE_APP}:
        if parsed.target and app_manager.find_app(parsed.target) is not None:
            score += 90
        elif parsed.target:
            score += 10
        else:
            score -= 60

    if parsed.type == CommandType.OPEN_URL:
        if find_site_url(parsed.target):
            score += 90
        elif parsed.target:
            score += 10
        else:
            score -= 60

    if parsed.type == CommandType.WEB_SEARCH:
        if parsed.target:
            score += 35
        else:
            score -= 40

    if parsed.type in {CommandType.KEYBOARD_SHORTCUT, CommandType.MEDIA_CONTROL}:
        score += 80
    if parsed.type in {CommandType.GET_TIME, CommandType.GET_DATE, CommandType.HELP}:
        score += 70
    if parsed.type in {CommandType.SCREENSHOT, CommandType.SYSTEM_INFO, CommandType.TYPE_TEXT}:
        score += 60
    if parsed.type == CommandType.VPN_CONTROL:
        score += 85
    if parsed.type == CommandType.WINDOW_CONTROL:
        score += 75
    if parsed.type == CommandType.VOICE_FEEDBACK:
        score += 75
    if parsed.type == CommandType.ROUTINE:
        score += 90

    # Мягкий бонус за внятные латинские технические названия.
    for token in ("vs code", "vscode", "youtube", "chatgpt", "telegram", "firefox", "vpn", "впн"):
        if token in normalized:
            score += 12

    return score


def _repair_stt_command_candidate(text: str) -> list[str]:
    """Return bounded canonical variants for frequent command-only STT errors.

    Repairs are intentionally narrow: they only normalize known local-player
    and window phrases.  No repaired token becomes a path, process name, shell
    command or free-form typed text.
    """
    normalized = normalize_text(text)
    if not normalized:
        return []

    repaired: list[str] = []

    local_short_tails = (" вока", " лока", " локо", " лака", " loco")
    media_markers = (
        "следующий трек",
        "следующая песня",
        "предыдущий трек",
        "предыдущая песня",
        "поставь на паузу",
        "продолжи",
        "останови",
        "перезапусти",
        "начни трек заново",
    )
    if any(marker in normalized for marker in media_markers):
        for tail in local_short_tails:
            if normalized.endswith(tail):
                repaired.append(normalized[: -len(tail)] + " в локальном плеере")
                break

    local_phrase_repairs = {
        "в вокальном плеере": "в локальном плеере",
        "в вокальном пуэре": "в локальном плеере",
        "в локальном пуэре": "в локальном плеере",
        "в вокальном pueri": "в локальном плеере",
        "в локальном pueri": "в локальном плеере",
    }
    if any(marker in normalized for marker in media_markers):
        for bad, good in local_phrase_repairs.items():
            if bad in normalized:
                repaired.append(normalized.replace(bad, good))

    if normalized in {"вока", "лока", "локо", "лака", "loco"}:
        repaired.append("локальную")

    if "верни на обычный размер" in normalized:
        repaired.append(normalized.replace("верни на обычный размер", "верни обычный размер окна"))

    return list(dict.fromkeys(item for item in repaired if item and item != normalized))


def choose_stt_alternative(
    alternatives: list[str],
    settings: Settings,
    app_manager: WindowsAppManager,
    logger: logging.Logger,
) -> str:
    if not alternatives:
        return ""

    candidates: list[tuple[str, int, int]] = []
    seen: set[str] = set()
    for index, raw in enumerate(alternatives):
        clean = raw.strip()
        if clean and clean not in seen:
            seen.add(clean)
            candidates.append((clean, index, 0))
        for repaired in _repair_stt_command_candidate(clean):
            if repaired not in seen:
                seen.add(repaired)
                candidates.append((repaired, index, 6))

    scored = [
        (score_stt_alternative(item, settings, app_manager) + repair_bonus, index, item)
        for item, index, repair_bonus in candidates
    ]
    if not scored:
        return ""

    scored.sort(key=lambda item: (item[0], -item[1]), reverse=True)
    selected = scored[0][2]

    if selected != alternatives[0].strip():
        logger.info("STT command-aware selected: characters=%s candidates=%s", len(selected), len(scored))

    return selected


def shorten_voice_response(message: str, settings: Settings) -> str:
    if not settings.voice_short_responses:
        return message

    limit = max(80, settings.voice_max_speak_chars)
    clean = " ".join(message.strip().split())
    if len(clean) <= limit:
        return clean

    sentence_end_positions = [
        clean.find(marker) for marker in (". ", "! ", "? ") if clean.find(marker) != -1
    ]
    if sentence_end_positions:
        end = min(sentence_end_positions) + 1
        if 30 <= end <= limit:
            return clean[:end] + " Подробности смотри в логах."

    return clean[:limit].rstrip() + "... Подробности смотри в логах."

def clear_pending(state: TurnState) -> None:
    state.pending_kind = ""
    state.pending_created_at = 0.0
    state.pending_confirmation_action = None
    state.pending_confirmation_vpn_service = ""
    state.pending_vpn_action = None
    state.pending_vpn_services = ()
    state.pending_discovered_app = None
    state.pending_app_identity = None


def set_pending(state: TurnState, kind: str) -> None:
    state.pending_kind = kind
    state.pending_created_at = time.monotonic()


def pending_is_active(state: TurnState) -> bool:
    if not state.pending_kind:
        return False
    return time.monotonic() - state.pending_created_at <= _PENDING_TTL_SECONDS


def _vpn_choice_index(answer: str, count: int) -> int | None:
    """Parse a bounded, exact ordinal answer without accepting service text."""
    if not 1 <= count <= _MAX_VPN_VOICE_CHOICES:
        return None
    ordinals = {
        "1": 0, "один": 0, "одна": 0, "первый": 0, "первая": 0, "первое": 0, "номер один": 0,
        "2": 1, "два": 1, "две": 1, "второй": 1, "вторая": 1, "второе": 1, "номер два": 1,
        "3": 2, "три": 2, "третий": 2, "третья": 2, "третье": 2, "номер три": 2,
        "4": 3, "четыре": 3, "четвёртый": 3, "четвертый": 3, "четвёртая": 3, "четвертая": 3,
        "четвёртое": 3, "четвертое": 3, "номер четыре": 3,
        "5": 4, "пять": 4, "пятый": 4, "пятая": 4, "пятое": 4, "номер пять": 4,
        "6": 5, "шесть": 5, "шестой": 5, "шестая": 5, "шестое": 5, "номер шесть": 5,
        "7": 6, "семь": 6, "седьмой": 6, "седьмая": 6, "седьмое": 6, "номер семь": 6,
        "8": 7, "восемь": 7, "восьмой": 7, "восьмая": 7, "восьмое": 7, "номер восемь": 7,
        "9": 8, "девять": 8, "девятый": 8, "девятая": 8, "девятое": 8, "номер девять": 8,
    }
    index = ordinals.get(normalize_text(answer))
    return index if index is not None and index < count else None


def _vpn_service_choice_label(service_name: str, number: int) -> str:
    """Build a short voice label from a discovered service, never user speech."""
    folded = service_name.casefold()
    provider = "WireGuard" if folded.startswith("wireguardtunnel$") else "AmneziaWG"
    profile = service_name.partition("$")[2]
    profile = re.sub(r"[^\w.-]", " ", profile, flags=re.UNICODE)
    profile = " ".join(profile.split())[:24]
    return f"{number}. {provider}" + (f" {profile}" if profile else "")


def remember_context(ctx: TurnContext, kind: str, target: str) -> None:
    clean_target = target.strip()
    if not kind or not clean_target:
        return
    ctx.state.last_context_kind = kind
    ctx.state.last_context_target = clean_target
    ctx.state.last_context_at = time.monotonic()
    ctx.logger.info("context_saved kind=%s", kind)


def clear_context(state: TurnState) -> None:
    state.last_context_kind = ""
    state.last_context_target = ""
    state.last_context_at = 0.0


def context_is_active(ctx: TurnContext) -> bool:
    if not ctx.state.last_context_kind or not ctx.state.last_context_target:
        return False
    ttl = max(0.0, ctx.settings.context_ttl_seconds)
    if ttl <= 0 or time.monotonic() - ctx.state.last_context_at > ttl:
        clear_context(ctx.state)
        return False
    return True


def resolve_context_reference(parsed: ParsedCommand, ctx: TurnContext) -> ParsedCommand:
    """Resolve only narrow pronouns against the last successful local action."""
    pronouns = {"его", "ее", "её", "это", "последнее", "последний"}

    if parsed.type == CommandType.CLOSE_APP and normalize_text(parsed.target) in pronouns:
        if not context_is_active(ctx):
            return ParsedCommand(
                CommandType.CLOSE_APP,
                text=parsed.text,
                target=UNRESOLVED_CONTEXT_TARGET,
            )
        if ctx.state.last_context_kind == "app":
            return ParsedCommand(
                CommandType.CLOSE_APP,
                text=parsed.text,
                target=ctx.state.last_context_target,
            )
        if ctx.state.last_context_kind == "site":
            return ParsedCommand(
                CommandType.KEYBOARD_SHORTCUT,
                text=parsed.text,
                target="close_tab",
            )
        return ParsedCommand(
            CommandType.CLOSE_APP,
            text=parsed.text,
            target=UNRESOLVED_CONTEXT_TARGET,
        )

    if parsed.type == CommandType.WINDOW_CONTROL and parsed.target.startswith("focus:"):
        focus_target = normalize_text(parsed.target.removeprefix("focus:"))
        if focus_target not in pronouns:
            return parsed
        if not context_is_active(ctx):
            return ParsedCommand(
                CommandType.WINDOW_CONTROL,
                text=parsed.text,
                target=f"focus:{UNRESOLVED_CONTEXT_TARGET}",
            )
        targets_by_kind = {
            "app": ctx.state.last_context_target,
            "site": "браузер",
            "folder": "проводник",
            "window": ctx.state.last_context_target,
        }
        target = targets_by_kind.get(ctx.state.last_context_kind, "")
        if target:
            return ParsedCommand(
                CommandType.WINDOW_CONTROL,
                text=parsed.text,
                target=f"focus:{target}",
            )
        return ParsedCommand(
            CommandType.WINDOW_CONTROL,
            text=parsed.text,
            target=f"focus:{UNRESOLVED_CONTEXT_TARGET}",
        )

    return parsed


def _clean_follow_up_target(raw_text: str) -> str:
    value = normalize_text(raw_text)
    for prefix in ("на ", "no ", "в ", "к ", "ко "):
        if value.startswith(prefix):
            return value.removeprefix(prefix).strip()
    return value.strip()


def _strip_wake_prefix_for_follow_up(raw_text: str, settings: Settings) -> str:
    """Возвращает follow-up без имени ассистента, если пользователь повторил wake phrase.

    В wake-only режиме после уточнения пользователь может сказать как "ютуб", так и
    "Астра, ютуб". Pending-follow-up должен понимать оба варианта.
    """
    clean_text = raw_text.strip()
    if not clean_text:
        return ""

    lowered = clean_text.lower().replace("ё", "е")
    wake_phrases = sorted(settings.wake_phrases, key=len, reverse=True)

    for phrase in wake_phrases:
        normalized_phrase = normalize_text(phrase)
        if not normalized_phrase:
            continue
        phrase_pattern = r"\s+".join(re.escape(part) for part in normalized_phrase.split())
        pattern = rf"^\s*{phrase_pattern}(?=\s|[,.:;!?-]|$)"
        match = re.match(pattern, lowered, flags=re.IGNORECASE)
        if match:
            return clean_text[match.end():].strip(" \t\r\n,.!?;:-")

    return clean_text


def resolve_pending_follow_up(raw_text: str, ctx: TurnContext) -> AssistantAction | None:
    """Обрабатывает короткий ответ пользователя после уточнения Астры.

    Примеры:
    - Астра: "Что открыть?" -> пользователь: "ютуб" -> открыть YouTube.
    - Астра: "На какое окно переключиться?" -> "на Firefox" -> focus:firefox.
    - Астра: "Какой чат открыть?" -> "чат gpt" -> открыть ChatGPT.

    Это закрывает часть STT-проблем, когда длинная команда распалась на два
    распознавания и конец фразы пришёл отдельным turn-ом.
    """
    if not pending_is_active(ctx.state):
        clear_pending(ctx.state)
        return None

    follow_up_text = _strip_wake_prefix_for_follow_up(raw_text, ctx.settings)

    direct = parse_command_text(follow_up_text)
    if direct.type == CommandType.EXIT:
        return None

    # Если пользователь сказал полноценную новую локальную команду, она важнее
    # старого уточнения. Bare target вроде "чат gpt" обычно остаётся ASK_LLM.
    if direct.type in _DIRECT_COMMAND_TYPES and direct.type != CommandType.VOICE_FEEDBACK:
        if direct.target and direct.target not in {
            AMBIGUOUS_CHAT_TARGET,
            AMBIGUOUS_MUSIC_TARGET,
            MIXED_COMMAND_TARGET,
            UNSUPPORTED_OPEN_TARGET,
            UNSUPPORTED_CLOSE_TARGET,
        }:
            return None

    target = _clean_follow_up_target(follow_up_text)
    if not target:
        return None

    kind = ctx.state.pending_kind

    if kind == "ambiguous_chat":
        if any(token in target for token in ("gpt", "гпт", "джипити", "чат")):
            parsed = parse_command_text("открой чат gpt")
            return parsed_to_action(parsed, source="pending_followup")
        if any(token in target for token in ("telegram", "телеграм", "телега", "тг")):
            parsed = parse_command_text("открой телеграм")
            return parsed_to_action(parsed, source="pending_followup")

    if kind == "ambiguous_music":
        if any(token in target for token in ("яндекс", "yandex")):
            parsed = parse_command_text("открой яндекс музыку")
            return parsed_to_action(parsed, source="pending_followup")
        if target in {
            "локальную",
            "локальная",
            "локальный плеер",
            "локальный проигрыватель",
            "медиаплеер",
            "медиа плеер",
            "плеер",
            "вока",
            "лока",
            "локо",
            "лака",
            "loco",
            "groove",
            "грув",
            "музыка groove",
            "музыка грув",
        }:
            return AssistantAction(
                type=ActionType.MEDIA_CONTROL,
                text=raw_text,
                target="open_play_local",
                confidence=1.0,
                source="pending_followup",
            )

    if kind == "window_focus":
        return AssistantAction(
            type=ActionType.WINDOW_CONTROL,
            text=raw_text,
            target=f"focus:{target}",
            confidence=1.0,
            source="pending_followup",
        )

    if kind == "open":
        parsed = parse_command_text(f"открой {target}")
        if parsed.type in {CommandType.OPEN_APP, CommandType.OPEN_URL, CommandType.OPEN_FOLDER}:
            return parsed_to_action(parsed, source="pending_followup")

    if kind == "close":
        parsed = parse_command_text(f"закрой {target}")
        if parsed.type in {CommandType.CLOSE_APP, CommandType.KEYBOARD_SHORTCUT}:
            return parsed_to_action(parsed, source="pending_followup")

    if kind == "open_url":
        parsed = parse_command_text(f"открой {target}")
        if parsed.type == CommandType.OPEN_URL:
            return parsed_to_action(parsed, source="pending_followup")

    if kind == "search":
        return AssistantAction(
            type=ActionType.WEB_SEARCH,
            text=raw_text,
            query=target,
            confidence=1.0,
            source="pending_followup",
        )

    if kind == "youtube_search":
        return AssistantAction(
            type=ActionType.WEB_SEARCH,
            text=raw_text,
            query=f"youtube:{target}",
            confidence=1.0,
            source="pending_followup",
        )

    return None


def parsed_to_action(parsed: ParsedCommand, source: str = "local") -> AssistantAction:
    mapping = {
        CommandType.OPEN_APP: ActionType.OPEN_APP,
        CommandType.CLOSE_APP: ActionType.CLOSE_APP,
        CommandType.OPEN_URL: ActionType.OPEN_URL,
        CommandType.OPEN_FOLDER: ActionType.OPEN_FOLDER,
        CommandType.WEB_SEARCH: ActionType.WEB_SEARCH,
        CommandType.WEB_ANSWER: ActionType.WEB_ANSWER,
        CommandType.GET_TIME: ActionType.GET_TIME,
        CommandType.GET_DATE: ActionType.GET_DATE,
        CommandType.KEYBOARD_SHORTCUT: ActionType.KEYBOARD_SHORTCUT,
        CommandType.MEDIA_CONTROL: ActionType.MEDIA_CONTROL,
        CommandType.TYPE_TEXT: ActionType.TYPE_TEXT,
        CommandType.SCREENSHOT: ActionType.SCREENSHOT,
        CommandType.SYSTEM_INFO: ActionType.SYSTEM_INFO,
        CommandType.VPN_CONTROL: ActionType.VPN_CONTROL,
        CommandType.WINDOW_CONTROL: ActionType.WINDOW_CONTROL,
        CommandType.VOICE_FEEDBACK: ActionType.VOICE_FEEDBACK,
        CommandType.ROUTINE: ActionType.ROUTINE,
        CommandType.REMINDER: ActionType.REMINDER,
        CommandType.MEMORY_NOTE: ActionType.MEMORY_NOTE,
        CommandType.FILE_SEARCH: ActionType.FILE_SEARCH,
        CommandType.FILE_OPEN: ActionType.FILE_OPEN,
        CommandType.FILE_READ: ActionType.FILE_READ,
        CommandType.FILE_QUESTION: ActionType.FILE_QUESTION,
        CommandType.FILE_MUTATION: ActionType.FILE_MUTATION,
        CommandType.BACKGROUND_ASK: ActionType.BACKGROUND_ASK,
        CommandType.BACKGROUND_LIST: ActionType.BACKGROUND_LIST,
        CommandType.BACKGROUND_CANCEL: ActionType.BACKGROUND_CANCEL,
        CommandType.BACKGROUND_RESULT: ActionType.BACKGROUND_RESULT,
        CommandType.CLEAR_DIALOGUE: ActionType.CLEAR_DIALOGUE,
        CommandType.HELP: ActionType.HELP,
        CommandType.ASK_LLM: ActionType.ASK_LLM,
        CommandType.EXIT: ActionType.EXIT,
        CommandType.EMPTY: ActionType.EMPTY,
    }

    # Для локальных команд нельзя подставлять полный текст в query,
    # иначе "найди" без запроса превращается в поиск слова "найди".
    query = parsed.target
    if parsed.type == CommandType.ASK_LLM:
        query = parsed.target or parsed.text
    elif parsed.type == CommandType.MEMORY_NOTE and parsed.target == MEMORY_SAVE_TARGET:
        query = parsed.text
    elif parsed.type == CommandType.FILE_SEARCH:
        query = parsed.target
    elif parsed.type == CommandType.FILE_OPEN:
        query = parsed.target
    elif parsed.type == CommandType.FILE_READ:
        query = parsed.target
    elif parsed.type == CommandType.FILE_QUESTION:
        query = parsed.query
    elif parsed.type == CommandType.FILE_MUTATION:
        query = parsed.query
    elif parsed.type == CommandType.WEB_ANSWER:
        query = parsed.target if parsed.target != WEB_ANSWER_HELP_TARGET else ""
    elif parsed.type == CommandType.BACKGROUND_ASK:
        query = parsed.query

    return AssistantAction(
        type=mapping.get(parsed.type, ActionType.UNKNOWN),
        text=parsed.text,
        target=parsed.target,
        query=query,
        url=parsed.target,
        confidence=1.0,
        source=source,
    )

def parse_without_wake_if_allowed(
    raw_text: str,
    allow_without_wake: bool,
    logger: logging.Logger | None = None,
) -> ParsedCommand:
    """
    Разрешает команды без имени ассистента только для явных локальных команд.

    Обычные разговорные фразы не считаются командами на этом этапе.
    """
    if not allow_without_wake:
        return ParsedCommand(CommandType.NO_WAKE, text=raw_text)

    direct_command = parse_command_text(raw_text)

    if direct_command.type in _WAKE_REQUIRED_TYPES:
        if logger is not None:
            logger.info(
                "Команда требует wake phrase и пропущена без имени: %s",
                direct_command.type.value,
            )
        return ParsedCommand(
            CommandType.NO_WAKE,
            text=raw_text,
            target=_REQUIRES_WAKE_TARGET,
        )

    if direct_command.type in _DIRECT_COMMAND_TYPES:
        if logger is not None:
            logger.info("Команда без wake phrase разрешена: %s", direct_command.type.value)
        return direct_command

    return ParsedCommand(CommandType.NO_WAKE, text=raw_text)


def router_cooldown_active(settings: Settings, state: TurnState) -> bool:
    cooldown = max(0.0, settings.router_cooldown_seconds)
    if cooldown <= 0:
        return False

    return time.monotonic() - state.last_router_call_at < cooldown


def resolve_action(
    raw_text: str,
    parsed: ParsedCommand,
    had_wake: bool,
    ctx: TurnContext,
) -> AssistantAction:
    """
    Порядок обработки строго фиксирован:
    1. Локальный parser.
    2. Router только для command-like фраз.
    3. Conversation fallback, если он разрешён для текущего режима.
    """
    if parsed.type not in {CommandType.ASK_LLM, CommandType.NO_WAKE}:
        return parsed_to_action(parsed, source="local_parser")

    command_like = is_command_like_text(raw_text)

    if command_like and not had_wake and not ctx.settings.allow_commands_without_wake:
        ctx.logger.info(
            "Command-like phrase without wake phrase blocked before LLM-router: %s",
            "[command content omitted]",
        )
        return AssistantAction(
            type=ActionType.UNKNOWN,
            text=raw_text,
            confidence=0.0,
            source="wake_required_guard",
            reason="Command-like action requires wake phrase when commands without wake are disabled.",
        )

    can_use_router = (
        ctx.settings.llm_router_enabled
        and ctx.settings.llm_enabled
        and ctx.ai_client.is_available
        and command_like
        and not router_cooldown_active(ctx.settings, ctx.state)
    )

    router_returned_unknown = False

    if can_use_router:
        ctx.state.last_router_call_at = time.monotonic()
        route = ctx.ai_client.route_command(raw_text, ctx.apps)

        if route.ok:
            action = route.action
            ctx.logger.info("LLM-router action=%s", action.type.value)

            if action.type in _ROUTER_BLOCKED_ACTION_TYPES:
                ctx.logger.warning(
                    "LLM-router вернул локальное действие, заблокировано в v0.8.3: %s",
                    action.type.value,
                )
                router_returned_unknown = True
            elif (
                action.confidence >= ctx.settings.llm_router_min_confidence
                and action.type != ActionType.UNKNOWN
            ):
                return action
            else:
                ctx.logger.info(
                    "LLM-router confidence too low or unknown: %s < %s",
                    action.confidence,
                    ctx.settings.llm_router_min_confidence,
                )
                if action.type == ActionType.UNKNOWN:
                    router_returned_unknown = True

    elif command_like and router_cooldown_active(ctx.settings, ctx.state):
        ctx.logger.info("LLM-router пропущен: активен cooldown.")

    if router_returned_unknown and command_like:
        return AssistantAction(
            type=ActionType.UNKNOWN,
            text=raw_text,
            confidence=0.0,
            source="router_unknown_guard",
            reason="Command-like phrase was rejected by router.",
        )

    if ctx.allow_conversation_without_wake or had_wake:
        return AssistantAction(
            type=ActionType.ASK_LLM,
            text=raw_text,
            query=raw_text,
            confidence=1.0,
            source="conversation_fallback",
        )

    return AssistantAction(
        type=ActionType.UNKNOWN,
        text=raw_text,
        confidence=0.0,
        source="fallback",
    )


def build_help_text(topic: str = "general", settings: Settings | None = None) -> str:
    topic = (topic or "general").strip().lower()

    help_by_topic = {
        "general": (
            "Я умею открывать сайты, приложения и папки, управлять вкладками, "
            "VPN, окнами, музыкой, громкостью и рабочим столом. "
            "Также доступен рабочий режим и напоминания: напомни через пять минут сделать перерыв, "
            "или напомни завтра в 9 позвонить. "
            "С локальным Ollama можно запустить вопрос в фоне фразой «спроси в фоне …», "
            "узнать состояние и забрать ответ позже. "
            "Веб-ответ с источниками доступен только при включённом «Веб-исследовании» "
            "и выбранном локальном Ollama. "
            "В приложении открой «Команды», чтобы найти пример и вставить его в чат. "
            "Для новой темы скажи: имя ассистента, начни новый диалог."
        ),
        "browser": (
            "Браузер: открой ютуб, закрой вкладку, обнови страницу, "
            "новая вкладка, новое окно браузера, открой загрузки браузера."
        ),
        "vpn": (
            "VPN: статус VPN, включи VPN, выключи VPN. "
            "Я управляю только настроенной службой AmneziaWG."
        ),
        "window": (
            "Окна: какие окна открыты, активное окно, переключись на Firefox, "
            "сверни Telegram, разверни окно на весь экран, верни обычный размер, "
            "покажи рабочий стол."
        ),
        "system": (
            "Система: Астра, статус интернета, сколько памяти, сколько места, "
            "что доступно на этом компьютере, сделай скриншот."
        ),
        "voice": (
            f"Голос: повтори, что ты {character_phrase(settings, female='услышала', male='услышал')}, стоп. "
            "Если фраза обрезалась, скажи команду короче или ответь на уточнение. "
            "Для нового диалога назови имя ассистента и скажи: начни новый диалог."
        ),
    }

    return help_by_topic.get(topic, help_by_topic["general"])


def _open_web_url(url: str, logger: logging.Logger) -> bool:
    try:
        return bool(webbrowser.open(url))
    except Exception:
        logger.exception("Browser open failed: url=%r", url)
        return False


def _action_policy(ctx: TurnContext) -> ActionPolicy:
    """Build the action policy from grants, user overrides and current discovery."""
    return ActionPolicy(
        ctx.settings.action_permissions,
        automatic_safe_actions=ctx.settings.automatic_safe_actions,
        denied_auto_scopes=ctx.settings.denied_auto_scopes,
        available_auto_scopes=getattr(ctx, "available_auto_scopes", None),
    )


def _execute_routine(routine: RoutineDefinition, ctx: TurnContext) -> tuple[int, int]:
    """Execute only the controller-validated local steps in a routine."""
    succeeded = 0
    for step in routine.steps:
        ok = False
        detail = ""
        step_type = {"open_app": ActionType.OPEN_APP, "open_url": ActionType.OPEN_URL, "open_folder": ActionType.OPEN_FOLDER}.get(step.action)
        if step_type is None or not _action_policy(ctx).check(AssistantAction(type=step_type, target=step.target, source="routine")).allowed:
            ctx.logger.info("policy routine step denied: action=%s", step.action)
            continue

        if step.action == "open_app":
            app = ctx.app_manager.find_app(step.target)
            if app is None:
                detail = "application is not in whitelist"
            else:
                focused = ctx.windows.focus_target(app.name)
                if focused.ok:
                    ok = True
                    detail = "focused existing window"
                else:
                    result = ctx.app_manager.open_app(step.target)
                    ok = result.ok
                    detail = result.message
                if ok:
                    remember_context(ctx, "app", app.name)

        elif step.action == "open_url":
            url = normalize_url_or_site(step.target)
            if url:
                ok = _open_web_url(url, ctx.logger)
                detail = url if ok else "browser rejected URL"
                if ok:
                    remember_context(ctx, "site", url)
            else:
                detail = "URL is empty"

        elif step.action == "open_folder":
            result = ctx.folders.open_folder(step.target)
            ok = result.ok
            detail = result.message
            if ok:
                remember_context(ctx, "folder", step.target)

        if ok:
            succeeded += 1
        ctx.logger.info(
            "decision_source=routine routine=%s step=%s target=%r ok=%s detail=%r",
            routine.name,
            step.action,
            step.target,
            ok,
            detail,
        )

    return succeeded, len(routine.steps)


def _format_upcoming_reminders(reminders, now: datetime | None = None) -> str:
    """Build a short, factual local-time summary for a voice reminder query."""
    items = list(reminders)
    if not items:
        return "Активных напоминаний нет."

    local_now = (now or datetime.now().astimezone()).astimezone()
    tomorrow = local_now.date() + timedelta(days=1)
    summaries = []
    for item in items[:3]:
        due = datetime.fromtimestamp(item.due).astimezone()
        if due.date() == local_now.date():
            due_text = f"сегодня в {due:%H:%M}"
        elif due.date() == tomorrow:
            due_text = f"завтра в {due:%H:%M}"
        elif due.year == local_now.year:
            due_text = due.strftime("%d.%m в %H:%M")
        else:
            due_text = due.strftime("%d.%m.%Y в %H:%M")

        safe_text = " ".join("".join(char if char.isprintable() else " " for char in item.text).split())
        if len(safe_text) > 100:
            safe_text = safe_text[:99].rstrip() + "…"
        summaries.append(f"{due_text} — {safe_text or 'напоминание без текста'}")

    response = "Ближайшие напоминания: " + "; ".join(summaries) + "."
    if len(items) > 3:
        response += " Полный список есть в разделе «Задачи» приложения Astra."
    return response


def _format_background_task_status(task_id: int, status: str) -> str:
    names = {
        "queued": "в очереди",
        "running": "выполняется",
        "cancelling": "отменяется",
        "done": "готов",
        "failed": "завершился с ошибкой",
        "cancelled": "отменён",
    }
    return f"Фоновый запрос {task_id}: {names.get(status, 'состояние неизвестно')}."


def _notify_background_task(task_id: int, status: str) -> None:
    label = "готов" if status == "done" else "завершился с ошибкой"
    message = (
        f"Фоновый запрос {task_id} {label}. Чтобы получить результат, "
        f"скажи: результат фонового запроса {task_id}."
    )
    if not emit_event("assistant", message):
        print(f"Астра: {message}")


def _handle_background_action(action: AssistantAction, ctx: TurnContext) -> bool:
    manager = ctx.background_tasks
    if manager is None:
        ctx.respond("Фоновые запросы сейчас недоступны в этом режиме запуска Astra.")
        return True

    if action.type == ActionType.BACKGROUND_ASK:
        if action.target == BACKGROUND_TASK_HELP_TARGET:
            ctx.respond("Скажи: спроси в фоне и затем вопрос. Например: спроси в фоне, как устроен DNS.")
            return True
        try:
            task_id = manager.start(action.query)
        except BackgroundTaskError as exc:
            ctx.respond(str(exc))
            return True
        ctx.respond(
            f"Фоновый запрос {task_id} поставлен в очередь. Он использует только локальный Ollama. "
            f"Вопрос и ответ хранятся только в памяти до закрытия Astra. "
            f"Результат можно запросить фразой: результат фонового запроса {task_id}."
        )
        return True

    if action.type == ActionType.BACKGROUND_LIST:
        if action.target:
            try:
                task_id = int(action.target)
            except (TypeError, ValueError):
                ctx.respond("Назови номер фонового запроса.")
                return True
            task = manager.get_result(task_id)
            ctx.respond(
                _format_background_task_status(task_id, task.status)
                if task is not None
                else f"Фоновый запрос {task_id} не найден."
            )
            return True
        tasks = manager.list_tasks(limit=5)
        if not tasks:
            ctx.respond("Фоновых запросов пока нет.")
        else:
            ctx.respond("Последние фоновые запросы: " + " ".join(
                _format_background_task_status(task.id, task.status)
                for task in tasks
            ))
        return True

    if action.type == ActionType.BACKGROUND_CANCEL:
        if action.target == BACKGROUND_TASK_HELP_TARGET:
            ctx.respond("Скажи: отмени фоновый запрос и его номер.")
            return True
        try:
            task_id = int(action.target)
        except (TypeError, ValueError):
            ctx.respond("Назови номер фонового запроса для отмены.")
            return True
        status = manager.cancel(task_id)
        messages = {
            "cancelled": f"Фоновый запрос {task_id} отменён.",
            "cancelling": f"Останавливаю фоновый запрос {task_id}.",
            "done": f"Запрос {task_id} уже готов. Его результат можно получить голосом.",
            "failed": f"Запрос {task_id} уже завершился с ошибкой.",
            "not_found": f"Фоновый запрос {task_id} не найден.",
        }
        ctx.respond(messages.get(status, f"Запрос {task_id} уже не выполняется."))
        return True

    if action.type == ActionType.BACKGROUND_RESULT:
        if action.target == BACKGROUND_TASK_HELP_TARGET:
            ctx.respond("Скажи: результат фонового запроса и его номер.")
            return True
        try:
            task_id = int(action.target)
        except (TypeError, ValueError):
            ctx.respond("Назови номер фонового запроса.")
            return True
        task = manager.get_result(task_id)
        if task is None:
            ctx.respond(f"Фоновый запрос {task_id} не найден.")
        elif task.status == "done":
            ctx.respond(task.result)
        elif task.status == "failed":
            ctx.respond(task.error or "Локальная модель не смогла ответить.")
        else:
            ctx.respond(_format_background_task_status(task_id, task.status))
        return True

    return False


def _personal_memory_store(settings: Settings):
    from src.personal_memory import PersonalMemory

    path = (
        Path(settings.personal_memory_path)
        if settings.personal_memory_path
        else Path(os.environ.get("LOCALAPPDATA", str(Path.home())))
        / "AstraVoiceAssistant"
        / "memory.sqlite"
    )
    return PersonalMemory(path)


def _safe_memory_voice_text(value: str, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    clean = " ".join(
        "".join(char if char.isprintable() else " " for char in value).split()
    )
    return clean[:limit].rstrip()


def _format_personal_memory_list(notes) -> str:
    items = list(notes)
    if not items:
        return "Сохранённых заметок нет."
    summaries = []
    for note in items[:3]:
        title = _safe_memory_voice_text(note.title, 100)
        summaries.append(title or "заметка без названия")
    response = "Сохранённые заметки: " + "; ".join(summaries) + "."
    if len(items) > 3:
        response += " Другую заметку можно найти голосом по фрагменту её текста."
    return response


def _voice_web_answer(settings: Settings, query: str):
    from src.web_voice import VoiceWebResearch

    return VoiceWebResearch(settings).answer(query)


def _publish_web_sources(citations: tuple) -> None:
    rows = []
    source_rows = []
    for citation in citations[:3]:
        title = _safe_memory_voice_text(getattr(citation, "title", ""), 160)
        url = _safe_memory_voice_text(getattr(citation, "url", ""), 1000)
        if title and url:
            index = len(source_rows) + 1
            source_rows.append({"index": index, "title": title, "url": url})
            rows.append(f"[{index}] {title} — {url}")
    if not rows:
        return
    message = "Источники: " + "; ".join(rows)
    if not emit_event("assistant", message, data={"kind": "web_sources", "sources": source_rows}):
        print(f"Астра: {message}")


def _assistant_form(ctx: TurnContext, female: str, male: str) -> str:
    return male if getattr(ctx.settings, "assistant_gender", "female") == "male" else female


def _controller_message(ctx: TurnContext, message: str) -> str:
    """Adapt only fixed controller phrases, never model or document text."""
    if getattr(ctx.settings, "assistant_gender", "female") == "male":
        return message
    for male, female in (("Не нашёл ", "Не нашла "),
                         ("Не понял, какую клавишу", "Не поняла, какую клавишу")):
        if message.startswith(male):
            return female + message[len(male):]
    if message == "Открытых окон не нашёл.":
        return "Открытых окон не нашла."
    return message


def _registered_app_matches(item: object, target: str) -> bool:
    aliases = getattr(item, "aliases", ())
    if not isinstance(aliases, (tuple, list, set, frozenset)):
        aliases = ()
    names = (getattr(item, "name", ""), *aliases)
    return any(isinstance(name, str) and normalize_text(name) == target for name in names)


def handle_action(
    action: AssistantAction,
    ctx: TurnContext,
    *,
    confirmation_accepted: bool = False,
) -> bool:
    """
    Выполняет безопасное действие.

    Возвращает False, если нужно завершить приложение.
    """
    decision = _action_policy(ctx).check(action)
    vpn_selection_required: tuple[str, ...] = ()
    vpn_setup_error = ""
    selected_vpn_before = ""
    if (decision.allowed and action.type == ActionType.VPN_CONTROL
            and (action.target or action.query) in {"connect", "disconnect"}
            and isinstance(ctx.vpn, VpnController)):
        if not ctx.vpn.settings.vpn_enabled:
            vpn_setup_error = "VPN-команды отключены в настройках."
        else:
            selected_vpn_before = ctx.vpn.tunnel_service
            if not selected_vpn_before or is_supported_vpn_tunnel_service(selected_vpn_before):
                try:
                    candidates = ctx.vpn.available_tunnel_services()
                except (OSError, ValueError):
                    candidates = ()
                selected_match = next(
                    (item for item in candidates
                     if selected_vpn_before and item.casefold() == selected_vpn_before.casefold()),
                    "",
                )
                if selected_match:
                    if selected_match != selected_vpn_before:
                        ctx.vpn.select_discovered_tunnel(selected_match)
                elif len(candidates) == 1:
                    selection = ctx.vpn.select_discovered_tunnel(candidates[0])
                    if not selection.selected:
                        vpn_setup_error = "Список VPN-подключений изменился. Повтори команду."
                elif len(candidates) > 1:
                    if len(candidates) > _MAX_VPN_VOICE_CHOICES:
                        vpn_setup_error = "Найдено слишком много VPN-туннелей. Укажи нужный в настройках Astra."
                    else:
                        vpn_selection_required = candidates
                elif not selected_vpn_before:
                    vpn_setup_error = "Совместимые VPN-туннели не найдены. Проверь настройки VPN."
    if confirmation_accepted and selected_vpn_before:
        current_vpn = getattr(ctx.vpn, "tunnel_service", "")
        if current_vpn and current_vpn.casefold() != selected_vpn_before.casefold():
            confirmation_accepted = False
    close_target = action.target or action.query
    is_non_action_close_sentinel = (
        action.type == ActionType.CLOSE_APP
        and close_target in {
            UNSUPPORTED_CLOSE_TARGET,
            UNRESOLVED_CONTEXT_TARGET,
            MIXED_COMMAND_TARGET,
        }
    )
    confirmation_required = (
        decision.requires_confirmation
        and not confirmation_accepted
        and not is_non_action_close_sentinel
    )
    if getattr(ctx, "audit", None) is not None:
        if not decision.allowed or vpn_setup_error:
            audit_outcome = "blocked"
        elif vpn_selection_required:
            audit_outcome = "choice_requested"
        elif confirmation_required:
            audit_outcome = "confirmation_requested"
        else:
            audit_outcome = "dispatch_allowed"
        ctx.audit(getattr(action.type, "value", "unknown"), audit_outcome)
    ctx.logger.info(
        "policy action=%s source=%s allowed=%s confirmation=%s choice=%s scope=%s",
        getattr(action.type, "value", "invalid"),
        action.source,
        decision.allowed,
        confirmation_required,
        bool(vpn_selection_required),
        decision.scope,
    )
    if not decision.allowed:
        ctx.respond(decision.reason)
        return True
    if vpn_setup_error:
        ctx.respond(vpn_setup_error)
        return True
    if vpn_selection_required:
        set_pending(ctx.state, "vpn_service_selection")
        ctx.state.pending_vpn_action = action
        ctx.state.pending_vpn_services = vpn_selection_required
        labels = "; ".join(
            _vpn_service_choice_label(service, index)
            for index, service in enumerate(vpn_selection_required, start=1)
        )
        ctx.respond(
            f"Найдено несколько VPN-подключений: {labels}. Назови номер нужного."
        )
        return True
    if confirmation_required:
        set_pending(ctx.state, "action_confirmation")
        ctx.state.pending_confirmation_action = action
        if action.type == ActionType.VPN_CONTROL and isinstance(ctx.vpn, VpnController):
            ctx.state.pending_confirmation_vpn_service = ctx.vpn.tunnel_service
        ctx.respond(action_confirmation_prompt(action))
        return True

    if action.type == ActionType.FILE_MUTATION:
        if action.target == FILE_MUTATION_HELP_TARGET:
            ctx.respond(
                "Назови точный относительный путь внутри выбранной папки. Для новой пустой папки "
                "скажи: «создай папку путь». Для копирования или перемещения укажи исходный файл "
                "и назначение. Последнюю подтверждённую операцию можно отменить командой: "
                "«отмени последнее файловое действие»."
            )
            return True
        if ctx.file_mutation is None:
            ctx.respond("Изменение файлов голосом пока не подключено в этом приложении.")
            return True
        if action.target == "undo":
            from src.file_workspace import WorkspaceDenied
            try:
                result = ctx.file_mutation.undo_last()
                ctx.respond(result.message)
            except WorkspaceDenied:
                ctx.respond("Нет доступного или безопасного для отката файлового действия. Проверь разрешение записи и состояние файла или папки.")
            except Exception:
                ctx.logger.warning("Voice file undo failed")
                ctx.respond("Не удалось отменить последнее файловое действие.")
            return True
        try:
            from src.file_workspace import WorkspaceDenied
            payload = json.loads(action.query)
            if (not isinstance(payload, dict)
                    or set(payload) != {"source", "destination", "destination_is_folder"}
                    or type(payload["destination_is_folder"]) is not bool
                    or action.target not in {"trash", "copy", "move", "mkdir"}):
                raise ValueError("Некорректный запрос")
            prompt = ctx.file_mutation.prepare(
                action.target,
                source=payload["source"],
                destination=payload["destination"],
                destination_is_folder=payload["destination_is_folder"],
            )
        except (ValueError, TypeError, WorkspaceDenied):
            ctx.respond("Не удалось подготовить файловое действие. Проверь выбранную папку, имена и разрешения.")
            return True
        except Exception:
            ctx.logger.warning("Voice file preview failed")
            ctx.respond("Не удалось подготовить файловое действие.")
            return True
        set_pending(ctx.state, "file_mutation_confirmation")
        ctx.respond(prompt)
        return True

    if action.type == ActionType.WEB_ANSWER:
        if action.target == WEB_ANSWER_HELP_TARGET or not action.query:
            ctx.respond(
                "Скажи: «Астра, найди ответ в интернете и назови вопрос». "
                "Нужно отдельно включить «Веб-исследование» и выбрать локальную Ollama."
            )
            return True
        if not ctx.settings.llm_enabled or ctx.settings.llm_provider != "ollama":
            ctx.respond("Ответы по веб-источникам используют только выбранную локальную Ollama.")
            return True
        if not callable(ctx.web_answer):
            ctx.respond("Веб-исследование сейчас недоступно. Проверь разрешения Astra.")
            return True
        from src.web_answer import WebAnswer, WebAnswerDenied
        try:
            result = ctx.web_answer(action.query)
        except WebAnswerDenied as exc:
            if callable(ctx.audit):
                ctx.audit("web_answer", "failed")
            ctx.respond(str(exc))
            return True
        except Exception as exc:
            ctx.logger.warning("Web research failed: error=%s", type(exc).__name__)
            if callable(ctx.audit):
                ctx.audit("web_answer", "failed")
            ctx.respond("Не удалось проверить открытые веб-источники. Попробуй позже.")
            return True
        if (
            not isinstance(result, WebAnswer)
            or not isinstance(result.text, str)
            or not result.text.strip()
            or len(result.text) > 8000
            or not isinstance(result.citations, tuple)
            or not 1 <= len(result.citations) <= 3
        ):
            if callable(ctx.audit):
                ctx.audit("web_answer", "failed")
            ctx.respond("Получен некорректный ответ веб-исследования; он не был показан.")
            return True
        if callable(ctx.web_sources):
            try:
                ctx.web_sources(result.citations)
            except Exception:
                ctx.logger.warning("Web source display failed")
        if callable(ctx.audit):
            ctx.audit("web_answer", "succeeded")
        ctx.respond(result.text.strip())
        return True

    if action.type in {
        ActionType.BACKGROUND_ASK,
        ActionType.BACKGROUND_LIST,
        ActionType.BACKGROUND_CANCEL,
        ActionType.BACKGROUND_RESULT,
    }:
        return _handle_background_action(action, ctx)

    if action.type == ActionType.FILE_SEARCH:
        if action.target == FILE_SEARCH_HELP_TARGET:
            ctx.respond("Скажи: найди файл и его имя. Сначала выбери папку в разделе «Файлы» приложения Astra.")
            return True
        if not callable(ctx.file_search):
            ctx.respond("Голосовой поиск доступен в настольном приложении. Сначала выбери папку в разделе «Файлы».")
            return True
        try:
            result = ctx.file_search(action.query)
        except (ValueError, TypeError):
            ctx.respond("Скажи имя файла без пути. Можно искать фрагмент от двух до 120 символов.")
            return True
        except Exception:
            ctx.respond("Не удалось выполнить поиск в выбранной папке.")
            return True
        if not isinstance(result, dict):
            ctx.respond("Голосовой поиск недоступен. Открой раздел «Файлы» и выбери папку.")
        elif result.get("status") == "no_workspace":
            ctx.respond("Сначала открой раздел «Файлы» приложения Astra и выбери папку для поиска.")
        elif result.get("status") == "cancelled":
            ctx.respond("Поиск отменён: доступ к выбранной папке закрыт.")
        elif result.get("status") != "ok":
            ctx.respond("Поиск не завершился. Попробуй уточнить имя файла.")
        elif (
            type(result.get("count")) is not int
            or not 0 <= result.get("count") <= 500
            or not isinstance(result.get("files"), list)
            or len(result.get("files")) > 3
            or any(not isinstance(value, str) for value in result.get("files", []))
        ):
            ctx.respond("Получен некорректный ответ от поиска файлов.")
        elif result.get("count") == 0:
            ctx.respond("В выбранной папке файл с таким именем не найден.")
        else:
            files = [
                _safe_memory_voice_text(value, 180)
                for value in result.get("files", [])[:3]
                if isinstance(value, str)
            ]
            count = result.get("count", 0)
            count_text = "не менее 500" if count >= 500 else str(count)
            count_word = "совпадение" if count == 1 else "совпадения" if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14 else "совпадений"
            if files:
                found = character_phrase(ctx.settings, female="Нашла", male="Нашёл")
                ctx.respond(f"{found} {count_text} {count_word}: " + "; ".join(files) + ".")
            else:
                found = character_phrase(ctx.settings, female="Нашла", male="Нашёл")
                ctx.respond(f"{found} {count_text} {count_word} по имени. Подробный список открой в окне «Файлы».")
        return True

    if action.type == ActionType.FILE_OPEN:
        if action.target == FILE_OPEN_HELP_TARGET:
            ctx.respond("Скажи: открой файл и его точное имя с расширением. Сначала выбери папку в разделе «Файлы».")
            return True
        if not callable(ctx.file_open):
            ctx.respond("Голосовое открытие доступно в настольном приложении. Сначала выбери папку в разделе «Файлы».")
            return True
        try:
            result = ctx.file_open(action.query)
        except (ValueError, TypeError):
            ctx.respond("Назови точное имя файла с расширением, без пути.")
            return True
        except Exception:
            ctx.respond("Не удалось проверить файл в выбранной папке.")
            return True
        if not isinstance(result, dict):
            ctx.respond("Голосовое открытие недоступно. Открой раздел «Файлы» и выбери папку.")
        elif result.get("status") == "no_workspace":
            ctx.respond("Сначала открой раздел «Файлы» приложения Astra и выбери папку.")
        elif result.get("status") == "not_found":
            ctx.respond("Файл с таким точным именем не найден в выбранной папке.")
        elif result.get("status") == "ambiguous":
            ctx.respond("В выбранной папке несколько файлов с таким именем. Уточни папку или имя.")
        elif result.get("status") == "unsafe_file":
            ctx.respond("Этот тип файла или ссылка не разрешены для голосового открытия.")
        elif result.get("status") == "cancelled":
            ctx.respond("Открытие отменено: доступ к выбранной папке закрыт.")
        elif result.get("status") != "ok":
            ctx.respond("Не удалось открыть файл. Проверь, что для него установлено приложение.")
        elif (
            type(result.get("count")) is not int
            or result.get("count") != 1
            or not isinstance(result.get("files"), list)
            or len(result.get("files")) != 1
            or not isinstance(result.get("files")[0], str)
        ):
            ctx.respond("Получен некорректный ответ от открытия файла.")
        else:
            filename = _safe_memory_voice_text(result["files"][0].replace("\\", "/").rsplit("/", 1)[-1], 160)
            ctx.respond(f"Открываю файл {filename}.")
        return True

    if action.type == ActionType.FILE_READ:
        if action.target == FILE_READ_HELP_TARGET:
            ctx.respond("Скажи: прочитай файл и его точное имя с расширением. Чтобы озвучить следующий отрывок, скажи: прочитай дальше. Сначала выбери папку в разделе «Файлы» и отдельно включи чтение документов в разрешениях.")
            return True
        if not ctx.settings.tts_enabled or ctx.settings.tts_engine != "sapi" or not callable(ctx.speak_private_local):
            ctx.respond("Приватное чтение документов доступно только с включённым локальным голосом Windows SAPI в голосовом режиме.")
            return True
        if not callable(ctx.file_read):
            ctx.respond("Голосовое чтение доступно в настольном приложении. Открой раздел «Файлы» и выбери папку.")
            return True
        continuing = action.target == FILE_READ_NEXT_TARGET
        if continuing:
            if (
                not ctx.state.private_read_filename
                or not ctx.state.private_read_workspace_generation
                or time.monotonic() - ctx.state.private_read_updated_at > 180.0
            ):
                ctx.state.clear_private_read_cursor()
                ctx.respond("Нет активного чтения для продолжения. Назови документ командой «прочитай файл».")
                return True
            filename = ctx.state.private_read_filename
            offset = ctx.state.private_read_offset
            workspace_generation = ctx.state.private_read_workspace_generation
        else:
            ctx.state.clear_private_read_cursor()
            filename = action.query
            offset = 0
            workspace_generation = 0
        try:
            result = (
                ctx.file_read(filename, offset=offset, workspace_generation=workspace_generation)
                if continuing else ctx.file_read(filename)
            )
        except (ValueError, TypeError):
            ctx.state.clear_private_read_cursor()
            ctx.respond("Назови точное имя документа с расширением, без пути.")
            return True
        except Exception:
            ctx.state.clear_private_read_cursor()
            ctx.respond("Не удалось проверить документ в выбранной папке.")
            return True
        if not isinstance(result, dict):
            ctx.state.clear_private_read_cursor()
            ctx.respond("Голосовое чтение недоступно. Открой раздел «Файлы» и выбери папку.")
        elif result.get("status") == "no_workspace":
            ctx.state.clear_private_read_cursor()
            ctx.respond("Сначала открой раздел «Файлы» и выбери папку для чтения.")
        elif result.get("status") == "not_found":
            ctx.state.clear_private_read_cursor()
            ctx.respond("Документ с таким точным именем не найден в выбранной папке.")
        elif result.get("status") == "ambiguous":
            ctx.state.clear_private_read_cursor()
            ctx.respond("В выбранной папке несколько документов с таким именем. Уточни папку или имя.")
        elif result.get("status") == "unsafe_file":
            ctx.state.clear_private_read_cursor()
            ctx.respond("Этот тип файла или ссылка не разрешены для голосового чтения.")
        elif result.get("status") == "cancelled":
            ctx.state.clear_private_read_cursor()
            ctx.respond("Чтение отменено: доступ к выбранной папке закрыт.")
        elif result.get("status") != "ok":
            ctx.state.clear_private_read_cursor()
            ctx.respond("Не удалось прочитать выбранный файл. Поддерживаются текстовые, конфигурационные, исходные и офисные файлы.")
        else:
            from src.desktop_file_search import make_file_read_result
            try:
                checked = make_file_read_result(
                    result.get("request_id"), result.get("status"),
                    result.get("filename"), result.get("text"),
                    result.get("next_offset", 0), result.get("has_more", False),
                    result.get("workspace_generation", 0),
                )
            except (TypeError, ValueError):
                ctx.state.clear_private_read_cursor()
                ctx.respond("Получен некорректный ответ чтения документа.")
                return True
            filename = checked["filename"]
            if checked["has_more"]:
                ctx.state.private_read_filename = filename
                ctx.state.private_read_offset = checked["next_offset"]
                ctx.state.private_read_updated_at = time.monotonic()
                ctx.state.private_read_workspace_generation = checked["workspace_generation"]
            else:
                ctx.state.clear_private_read_cursor()
            part_label = "следующую часть" if continuing else "начало документа"
            ctx.respond(f"Читаю {part_label} «{filename}» локальным голосом. Текст не попадёт в чат.")
            try:
                spoken = ctx.speak_private_local(checked["text"])
            except Exception as exc:
                ctx.logger.error("Приватная локальная озвучка завершилась ошибкой (%s)", type(exc).__name__)
                spoken = False
            if not spoken:
                ctx.state.clear_private_read_cursor()
                ctx.respond("Не удалось озвучить документ локальным голосом. Проверь настройки Windows SAPI и русский голос.")
            elif continuing and not checked["has_more"]:
                ctx.respond("В документе больше нет текста.")
        return True

    if action.type == ActionType.FILE_QUESTION:
        if action.target == FILE_QUESTION_HELP_TARGET:
            ctx.respond("Скажи: спроси по файлу, точное имя с расширением, вопрос, затем сам вопрос. Например: спроси по файлу договор.pdf вопрос какие сроки указаны. Нужны открытая выбранная папка, разрешение «Вопросы по выбранным файлам», локальный Ollama и голос Windows SAPI.")
            return True
        if not ctx.settings.tts_enabled or ctx.settings.tts_engine != "sapi" or not callable(ctx.speak_private_local):
            ctx.respond("Приватный ответ по документу доступен только с включённым локальным голосом Windows SAPI. Содержимое документа не появится в чате и не отправится облачному синтезу.")
            return True
        if not ctx.settings.llm_enabled or ctx.settings.llm_provider != "ollama":
            ctx.respond("Вопросы по документам работают только с выбранным локальным Ollama. Облачная модель для этого навыка не используется.")
            return True
        if not callable(ctx.file_question):
            ctx.respond("Голосовой вопрос по файлу доступен в настольном приложении. Открой раздел «Файлы» и выбери папку.")
            return True
        try:
            result = ctx.file_question(action.target, action.query, timeout_seconds=50.0)
        except (ValueError, TypeError):
            ctx.respond("Назови точное имя одного документа и задай вопрос длиной до 1000 символов.")
            return True
        except Exception:
            ctx.respond("Не удалось выполнить локальный вопрос по выбранному файлу.")
            return True
        if not isinstance(result, dict):
            ctx.respond("Локальный вопрос по файлу недоступен. Открой Astra и выбери папку в разделе «Файлы».")
        elif result.get("status") == "no_workspace":
            ctx.respond("Сначала открой раздел «Файлы» и выбери папку.")
        elif result.get("status") == "not_found":
            ctx.respond("Документ с таким точным именем не найден в выбранной папке.")
        elif result.get("status") == "ambiguous":
            ctx.respond("В выбранной папке есть несколько документов с таким именем. Уточни папку или имя.")
        elif result.get("status") == "unsafe_file":
            ctx.respond("Этот тип файла не поддерживается для вопросов. Выбери поддерживаемый текстовый, конфигурационный, исходный или офисный файл.")
        elif result.get("status") == "cancelled":
            ctx.respond("Вопрос отменён, потому что выбранная папка была закрыта.")
        elif result.get("status") == "local_model_required":
            ctx.respond("Включи разрешение «Вопросы по выбранным файлам» и выбери локальный Ollama в настройках.")
        elif result.get("status") != "ok":
            ctx.respond("Локальная модель не ответила за 40 секунд. Облачный запрос не выполнялся.")
        else:
            from src.desktop_file_search import make_file_question_result
            try:
                checked = make_file_question_result(
                    result.get("request_id"), result.get("status"),
                    result.get("filename"), result.get("answer"),
                )
            except (TypeError, ValueError):
                ctx.respond("Получен некорректный ответ на локальный вопрос.")
                return True
            try:
                spoken = ctx.speak_private_local(checked["answer"])
            except Exception as exc:
                ctx.logger.error("Приватная локальная озвучка ответа по документу завершилась ошибкой (%s)", type(exc).__name__)
                spoken = False
            if spoken:
                ctx.respond("Ответ по документу произнесён локально. Текст не добавлен в чат.")
            else:
                ctx.respond("Не удалось произнести ответ локально. Проверь настройки Windows SAPI и русский голос.")
        return True

    if action.type == ActionType.MEMORY_NOTE:
        if not ctx.settings.personal_memory_enabled or ctx.settings.llm_provider != "ollama":
            ctx.respond("Личная память выключена. Включи её в настройках и выбери локальный Ollama.")
            return True

        try:
            memory = _personal_memory_store(ctx.settings)
            if action.target == MEMORY_LIST_TARGET:
                ctx.respond(_format_personal_memory_list(memory.search()))
                return True

            if action.target == MEMORY_SAVE_TARGET:
                note_text = _safe_memory_voice_text(action.query, 3000)
                if len(note_text) < 3:
                    ctx.respond("Скажи: Астра, запомни, что нужно сохранить.")
                    return True
                title = note_text.split(". ", 1)[0].split("! ", 1)[0].split("? ", 1)[0]
                title = _safe_memory_voice_text(title, 100) or "Голосовая заметка"
                if title != note_text and len(title) == 100:
                    title = title[:-1].rstrip() + "…"
                memory.add(title, note_text)
                remembered = character_phrase(ctx.settings, female="Запомнила", male="Запомнил")
                ctx.respond(f"{remembered}: {title}. Заметка сохранена локально.")
                return True

            if action.target.startswith(MEMORY_SEARCH_PREFIX):
                query = action.target[len(MEMORY_SEARCH_PREFIX):]
                matches = memory.search(query)
                if not matches:
                    ctx.respond(character_phrase(ctx.settings, female="Не нашла заметку с таким фрагментом.", male="Не нашёл заметку с таким фрагментом."))
                elif len(matches) > 1:
                    ctx.respond(character_phrase(ctx.settings, female="Нашла несколько заметок. Скажи более точный фрагмент.", male="Нашёл несколько заметок. Скажи более точный фрагмент."))
                else:
                    note = matches[0]
                    title = _safe_memory_voice_text(note.title, 100) or "без названия"
                    content = _safe_memory_voice_text(note.text, 240)
                    suffix = "…" if len(" ".join(note.text.split())) > len(content) else ""
                    ctx.respond(f"В заметке «{title}»: {content}{suffix}")
                return True

            if action.target.startswith(MEMORY_FORGET_PREFIX):
                query = action.target[len(MEMORY_FORGET_PREFIX):]
                matches = memory.search(query)
                if not matches:
                    ctx.respond(character_phrase(ctx.settings, female="Не нашла заметку с таким фрагментом.", male="Не нашёл заметку с таким фрагментом."))
                elif len(matches) > 1:
                    ctx.respond(character_phrase(ctx.settings, female="Нашла несколько заметок. Скажи более точное название; ничего не удалено.", male="Нашёл несколько заметок. Скажи более точное название; ничего не удалено."))
                elif memory.forget(matches[0].id):
                    title = _safe_memory_voice_text(matches[0].title, 100) or "без названия"
                    ctx.respond(f"Заметка «{title}» забыта.")
                else:
                    ctx.respond("Заметка уже удалена или изменилась.")
                return True

            ctx.respond("Скажи: запомни, что…, покажи сохранённые заметки, найди заметку про… или забудь заметку про…")
        except Exception:
            ctx.respond("Не удалось безопасно изменить локальную память. Проверь раздел «Память» приложения Astra.")
        return True

    if action.type == ActionType.CLEAR_DIALOGUE:
        ctx.ai_client.clear_dialogue()
        clear_pending(ctx.state)
        clear_context(ctx.state)
        ctx.state.last_recognized_text = ""
        emit_event("conversation_reset", "")
        started_dialogue = character_phrase(ctx.settings, female="Начала", male="Начал")
        ctx.respond(
            f"{started_dialogue} новый диалог. Контекст текущего разговора и незавершённое "
            "уточнение очищены; сохранённые заметки и напоминания не затронуты."
        )
        return True

    if action.type == ActionType.REMINDER:
        if action.target == CANCEL_REMINDER_UI_TARGET:
            ctx.respond("Отменить напоминание можно в разделе «Задачи» приложения Astra.")
            return True
        if action.target.startswith(CANCEL_REMINDER_MATCH_PREFIX):
            query = action.target[len(CANCEL_REMINDER_MATCH_PREFIX):]
            try:
                from src.reminders import ReminderStore
                path = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "AstraVoiceAssistant" / "reminders.sqlite"
                result, title = ReminderStore(path).cancel_matching(query)
                if result == "cancelled":
                    safe_title = " ".join("".join(char if char.isprintable() else " " for char in title).split())
                    if len(safe_title) > 100:
                        safe_title = safe_title[:99].rstrip() + "…"
                    ctx.respond(f"Напоминание «{safe_title}» отменено.")
                elif result == "ambiguous":
                    found = character_phrase(ctx.settings, female="Нашла", male="Нашёл")
                    ctx.respond(f"{found} несколько таких напоминаний. Скажи более точное название или попроси показать список.")
                else:
                    ctx.respond("Активное напоминание с таким названием не найдено.")
            except Exception:
                ctx.respond("Не удалось отменить это напоминание. Проверь раздел «Задачи» приложения Astra.")
            return True
        if action.target == LIST_UPCOMING_REMINDERS_TARGET:
            try:
                from src.reminders import ReminderStore
                path = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "AstraVoiceAssistant" / "reminders.sqlite"
                reminders = ReminderStore(path).list_upcoming(limit=4)
                ctx.respond(_format_upcoming_reminders(reminders))
            except Exception:
                ctx.respond("Не удалось прочитать напоминания. Проверь раздел «Задачи» приложения Astra.")
            return True
        if action.target == CANCEL_NEXT_REMINDER_TARGET:
            try:
                from src.reminders import ReminderStore
                path = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "AstraVoiceAssistant" / "reminders.sqlite"
                cancelled = ReminderStore(path).cancel_next()
                ctx.respond(
                    "Ближайшее активное напоминание отменено."
                    if cancelled else "Активных напоминаний для отмены нет."
                )
            except Exception:
                ctx.respond("Не удалось отменить ближайшее напоминание. Проверь раздел «Задачи».")
            return True
        try:
            data = json.loads(action.target)
            if not isinstance(data, dict) or set(data) != {"delay", "text"} or type(data["delay"]) is not int or not 1 <= data["delay"] <= 30 * 86400 or not isinstance(data["text"], str) or not 1 <= len(data["text"]) <= 1000:
                raise ValueError("Invalid reminder")
        except (ValueError, TypeError):
            ctx.respond(
                "Скажи: Астра, напомни через пять минут сделать перерыв, "
                "или Астра, напомни завтра в 9 позвонить."
            )
            return True
        try:
            from src.reminders import ReminderStore
            path = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "AstraVoiceAssistant" / "reminders.sqlite"
            ReminderStore(path).add(data["text"], time.time() + data["delay"])
            ctx.respond(
                "Reminder saved. It will appear while Astra is running."
                if ctx.settings.speech_language.casefold().startswith("en")
                else "Напоминание сохранено. Оно появится в запущенном приложении Astra."
            )
        except Exception:
            ctx.respond("Не удалось сохранить напоминание. Проверь раздел «Задачи».")
        return True

    if action.type == ActionType.EXIT:
        ctx.respond("Завершаю работу.")
        return False

    if action.type == ActionType.OPEN_APP:
        if not action.target:
            set_pending(ctx.state, "open")
            ctx.respond("Что открыть?")
            return True
        if action.target == UNSUPPORTED_OPEN_TARGET:
            ctx.respond("Открытие окна отключено.")
            return True
        if action.target == AMBIGUOUS_CHAT_TARGET:
            set_pending(ctx.state, "ambiguous_chat")
            ctx.respond("Какой чат открыть: ChatGPT или Telegram?")
            return True
        if action.target == AMBIGUOUS_MUSIC_TARGET:
            set_pending(ctx.state, "ambiguous_music")
            ctx.respond("Какую музыку открыть: локальную или Яндекс Музыку?")
            return True
        if action.target == MIXED_COMMAND_TARGET:
            ctx.respond("Смешанные команды отключены.")
            return True
        app = ctx.app_manager.find_app(action.target)
        if app is None and action.source in {"local", "local_parser", "pending_followup"}:
            target = normalize_text(action.target).removesuffix(".exe")
            matches = [item for item in getattr(ctx.app_manager, "registered_apps", ())
                       if _registered_app_matches(item, target)]
            if not matches:
                try:
                    ctx.app_manager.registered_apps = discover_registered_applications()
                    matches = [item for item in ctx.app_manager.registered_apps
                               if _registered_app_matches(item, target)]
                except (OSError, ValueError):
                    ctx.logger.warning("Не удалось обновить список зарегистрированных приложений.")
            if len(matches) == 1:
                candidate = matches[0]
                try:
                    stat = os.stat(candidate.executable)
                    identity = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
                except OSError:
                    ctx.respond("Приложение больше недоступно. Попробуй ещё раз.")
                    return True
                set_pending(ctx.state, "confirm_discovered_app")
                ctx.state.pending_discovered_app = candidate
                ctx.state.pending_app_identity = identity
                ctx.respond(f"Найдено приложение {candidate.name}. Запустить? Скажи да или нет.")
                return True
        result = ctx.app_manager.open_app(action.target)
        if result.ok and app is not None:
            remember_context(ctx, "app", app.name)
        ctx.respond(_controller_message(ctx, result.message))
        return True

    if action.type == ActionType.CLOSE_APP:
        if not action.target:
            set_pending(ctx.state, "close")
            ctx.respond("Что закрыть?")
            return True
        if action.target == UNSUPPORTED_CLOSE_TARGET:
            ctx.respond("Закрытие окна отключено.")
            return True
        if action.target == UNRESOLVED_CONTEXT_TARGET:
            ctx.respond("Не помню, что нужно закрыть. Назови приложение или вкладку.")
            return True
        if action.target == MIXED_COMMAND_TARGET:
            ctx.respond("Смешанные команды отключены.")
            return True
        result = ctx.app_manager.close_app(action.target)
        if result.ok and context_is_active(ctx) and ctx.state.last_context_kind == "app":
            clear_context(ctx.state)
        ctx.respond(_controller_message(ctx, result.message))
        return True

    if action.type == ActionType.OPEN_URL:
        url = normalize_url_or_site(action.url or action.target or action.query)
        if not url:
            set_pending(ctx.state, "open_url")
            ctx.respond("Какой сайт открыть?")
            return True
        if _open_web_url(url, ctx.logger):
            remember_context(ctx, "site", url)
            ctx.respond("Открываю сайт.")
        else:
            ctx.respond("Не удалось открыть сайт.")
        return True

    if action.type == ActionType.OPEN_FOLDER:
        result = ctx.folders.open_folder(action.target or action.query)
        if result.ok:
            remember_context(ctx, "folder", action.target or action.query)
        ctx.respond(result.message)
        return True

    if action.type == ActionType.WEB_SEARCH:
        query = action.query or action.target or action.text
        if not query:
            set_pending(ctx.state, "search")
            ctx.respond("Что найти?")
            return True
        if query.startswith("youtube:"):
            search_query = query.removeprefix("youtube:").strip()
            if not search_query:
                set_pending(ctx.state, "youtube_search")
                ctx.respond("Что найти на YouTube?")
                return True
            url = youtube_search_url(search_query)
        else:
            url = google_search_url(query)
        if _open_web_url(url, ctx.logger):
            remember_context(ctx, "site", url)
            ctx.respond("Ищу.")
        else:
            ctx.respond("Не удалось открыть поиск.")
        return True

    if action.type == ActionType.MEDIA_CONTROL:
        if ctx.media is None:
            media_target = (action.target or action.query).split(":", 1)[0]
            if media_target == "open_play_local":
                result = ctx.app_manager.open_app("медиаплеер")
                ctx.respond(_controller_message(ctx, result.message))
                return True
            fallback = {
                "play_pause": "media_play_pause",
                "next": "media_next",
                "previous": "media_previous",
                "restart_current": "media_previous",
                "stop": "media_stop",
            }.get(media_target)
            if fallback:
                result = ctx.keyboard.send_shortcut(fallback)
                ctx.respond(_controller_message(ctx, result.message))
            else:
                ctx.respond("Управление музыкой недоступно.")
            return True
        result = ctx.media.execute(action.target or action.query)
        ctx.respond(_controller_message(ctx, result.message))
        return True

    if action.type == ActionType.KEYBOARD_SHORTCUT:
        target = action.target or action.query
        media_map = {
            "media_play_pause": "play_pause",
            "media_play": "play",
            "media_next": "next",
            "media_previous": "previous",
            "media_restart_current": "restart_current",
            "media_stop": "stop",
        }
        if target in media_map and ctx.media is not None:
            result = ctx.media.execute(media_map[target])
        else:
            result = ctx.keyboard.send_shortcut(target)
        ctx.respond(_controller_message(ctx, result.message))
        return True

    if action.type == ActionType.TYPE_TEXT:
        text_to_type = action.target or action.query

        if text_to_type.startswith("app=") and ";text=" in text_to_type:
            app_part, text_part = text_to_type.split(";text=", 1)
            app_name = app_part.removeprefix("app=").strip()
            text_to_type = text_part.strip()

            ctx.logger.info(
                "Targeted typing is disabled in v0.8.3: app=%s text_len=%s",
                app_name,
                len(text_to_type),
            )
            ctx.respond(
                "Пока я пишу только в активное окно. "
                f"Кликни в {app_name} и скажи: Астра, напиши {text_to_type}"
            )
            return True

        result = ctx.keyboard.type_text(text_to_type)
        ctx.respond(result.message)
        return True

    if action.type == ActionType.SCREENSHOT:
        result = ctx.system.take_screenshot()
        ctx.respond(result.message)
        return True

    if action.type == ActionType.SYSTEM_INFO:
        result = ctx.system.system_info(action.target or action.query)
        ctx.respond(result.message)
        return True


    if action.type == ActionType.VPN_CONTROL:
        vpn_action = action.target or action.query
        if vpn_action == "connect":
            result = ctx.vpn.connect()
        elif vpn_action == "disconnect":
            result = ctx.vpn.disconnect()
        else:
            result = ctx.vpn.status()
        ctx.respond(result.message)
        return True

    if action.type == ActionType.WINDOW_CONTROL:
        window_action = action.target or action.query
        if window_action == "list":
            result = ctx.windows.describe_open_windows()
        elif window_action == "active":
            result = ctx.windows.describe_active_window()
        elif window_action == "minimize":
            result = ctx.windows.minimize_active_window()
        elif window_action == "maximize":
            result = ctx.windows.maximize_active_window()
        elif window_action == "restore":
            result = ctx.windows.restore_active_window()
        elif window_action.startswith("minimize:"):
            result = ctx.windows.minimize_target(window_action.removeprefix("minimize:"))
        elif window_action.startswith("maximize:"):
            result = ctx.windows.maximize_target(window_action.removeprefix("maximize:"))
        elif window_action.startswith("restore:"):
            result = ctx.windows.restore_target(window_action.removeprefix("restore:"))
        elif window_action == "show_desktop":
            result = ctx.windows.show_desktop()
        elif window_action == "previous":
            result = ctx.windows.focus_previous_window()
        elif window_action == "focus:":
            set_pending(ctx.state, "window_focus")
            ctx.respond("На какое окно переключиться?")
            return True
        elif window_action.startswith("focus:"):
            focus_target = window_action.removeprefix("focus:")
            if focus_target == UNRESOLVED_CONTEXT_TARGET:
                ctx.respond("Не помню предыдущее приложение. Назови окно явно.")
                return True
            result = ctx.windows.focus_target(focus_target)
            if result.ok:
                remember_context(ctx, "window", focus_target)
        else:
            result = ctx.windows.describe_open_windows()
        ctx.respond(_controller_message(ctx, result.message))
        return True

    if action.type == ActionType.ROUTINE:
        if ctx.routines is None or not ctx.routines.enabled:
            ctx.respond("Режимы отключены в настройках.")
            return True
        routine = ctx.routines.resolve(action.target or action.query)
        if routine is None:
            ctx.respond("Не знаю такой режим.")
            return True
        succeeded, total = _execute_routine(routine, ctx)
        if succeeded == total:
            ctx.respond(routine.response)
        elif succeeded:
            ctx.respond("Режим выполнен частично. Подробности смотри в логах.")
        else:
            ctx.respond("Не удалось запустить режим. Подробности смотри в логах.")
        return True

    if action.type == ActionType.VOICE_FEEDBACK:
        feedback_target = action.target or action.query
        if feedback_target == "repeat_last":
            if ctx.state.last_assistant_response:
                ctx.respond(ctx.state.last_assistant_response)
            else:
                ctx.respond("Пока нечего повторять.")
            return True

        if feedback_target == "last_heard":
            if ctx.state.last_recognized_text:
                heard = character_phrase(ctx.settings, female="услышала", male="услышал")
                ctx.respond(f"Я {heard}: {ctx.state.last_recognized_text}.")
            else:
                ctx.respond(character_phrase(ctx.settings, female="Пока ничего не услышала.", male="Пока ничего не услышал."))
            return True

        ctx.respond("Готово.")
        return True

    if action.type == ActionType.HELP:
        if ctx.settings.speech_language.casefold().startswith("en"):
            ctx.respond(
                'Say “Astra” before a voice command. Try “what time is it”, “next track”, '
                '“minimize window”, “open Notepad”, “find file Report.pdf”, or “research online” '
                'followed by your question. File and web commands require permission.'
            )
            return True
        ctx.respond(build_help_text(action.target or action.query or "general", ctx.settings))
        return True

    if action.type == ActionType.GET_TIME:
        now = datetime.now().strftime("%H:%M")
        ctx.respond(f"It's {now}." if ctx.settings.speech_language.casefold().startswith("en") else f"Сейчас {now}.")
        return True

    if action.type == ActionType.GET_DATE:
        now = datetime.now()
        if ctx.settings.speech_language.casefold().startswith("en"):
            weekdays = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
            ctx.respond(f"Today is {weekdays[now.weekday()]}, {now:%Y-%m-%d}.")
            return True
        weekday = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")[now.weekday()]
        ctx.respond(f"Сегодня {weekday}, {now.day:02d}.{now.month:02d}.{now.year}.")
        return True

    if action.type == ActionType.ASK_LLM:
        question = action.query or action.text
        if ctx.cancellation_signal is not None:
            emit_activity("response", True)
        emit_event("state", "Думаю · локальная модель" if ctx.settings.llm_provider == "ollama" else "Думаю · выбранный ИИ")
        emit_activity("thinking", True)
        spoken_parts = []
        can_stream_speech = (
            (ctx.settings.llm_provider != "ollama" or not ctx.settings.ollama_thinking_enabled)
            and callable(ctx.speak_partial)
            and callable(ctx.respond_streamed)
        )
        try:
            try:
                cancelled = getattr(ctx.cancellation_signal, "is_set", None)
                ask_options = {"cancelled": cancelled} if callable(cancelled) else {}
                if can_stream_speech:
                    cleaner = getattr(ctx.ai_client, "_clean_llm_answer", None)
                    first_sentence = FirstSentenceBuffer(cleaner if callable(cleaner) else None)

                    def speak_first_sentence(chunk: str) -> None:
                        sentence = first_sentence.feed(chunk)
                        if not sentence:
                            return
                        try:
                            if ctx.speak_partial(sentence):
                                spoken_parts.append(sentence)
                        except Exception:
                            ctx.logger.warning("Early speech failed; final answer will use regular TTS")

                    result = ctx.ai_client.ask(
                        question,
                        on_text_chunk=speak_first_sentence,
                        **ask_options,
                    )
                else:
                    result = ctx.ai_client.ask(question, **ask_options)
            except Exception as exc:
                # A provider can fail after early audio has already started. Do not
                # log the exception message: it may contain the user's question.
                ctx.logger.warning("AI answer failed unexpectedly (%s)", type(exc).__name__)
                result = LLMResult(False, "Не удалось получить ответ от ИИ. Попробуй ещё раз.")
            finally:
                emit_activity("thinking", False)

            if spoken_parts and callable(ctx.respond_streamed):
                # An incomplete answer must never be treated as the prefix of
                # an error message, but its audio must finish or cancel first.
                prefix = " ".join(spoken_parts) if result.ok else ""
                ctx.respond_streamed(result.message, prefix)
            else:
                ctx.respond(result.message)
        finally:
            # Keep the signal asserted while early or final TTS is running so
            # the same Stop click can interrupt both model generation and audio.
            reset = getattr(ctx.cancellation_signal, "reset", None)
            if callable(reset):
                try:
                    reset()
                except Exception:
                    ctx.logger.warning("Desktop response cancellation signal could not be reset")
            if ctx.cancellation_signal is not None:
                emit_activity("response", False)
        return True

    if action.type == ActionType.EMPTY:
        ctx.respond("Команда пустая.")
        return True

    if action.type == ActionType.UNKNOWN:
        if ctx.respond_to_unknown:
            if action.source == "wake_required_guard":
                ctx.respond("Назови меня перед этой командой.")
            else:
                ctx.respond(character_phrase(ctx.settings, female="Не поняла команду.", male="Не понял команду."))
        return True

    return True


def process_turn(raw_text: str, ctx: TurnContext) -> bool:
    """
    Обрабатывает один пользовательский turn.

    Функция не знает, откуда пришёл текст: из консоли или из микрофона.
    Разница режимов передаётся через callbacks и флаги TurnContext.
    """
    raw_text = raw_text.strip()
    if ctx.state.pending_kind == "file_mutation_confirmation":
        active = pending_is_active(ctx.state)
        clear_pending(ctx.state)
        phrase = normalize_text(_strip_wake_prefix_for_follow_up(raw_text, ctx.settings))
        if ctx.file_mutation is not None:
            if active and phrase == "подтверждаю":
                decision = ActionPolicy(ctx.settings.action_permissions).check(AssistantAction(ActionType.FILE_MUTATION, source="pending_followup"))
                if not decision.allowed:
                    ctx.file_mutation.cancel()
                    ctx.respond(decision.reason)
                    return True
                try:
                    result = ctx.file_mutation.confirm("подтверждаю")
                    ctx.respond(result.message)
                except Exception:
                    ctx.logger.warning("Voice file confirmation failed")
                    ctx.respond("Файловое действие не выполнено. Проверь файл и разрешения.")
                return True
            ctx.file_mutation.cancel()
        if phrase in {"подтверждаю", "отмени", "отмена", "нет"}:
            ctx.respond("Файловое действие отменено или время подтверждения истекло.")
            return True
    if not raw_text:
        if ctx.state.pending_kind == "action_confirmation":
            clear_pending(ctx.state)
            ctx.respond("Подтверждение не распознано. Действие отменено.")
            return True
        if ctx.state.pending_kind == "vpn_service_selection":
            clear_pending(ctx.state)
            ctx.respond("Выбор VPN не распознан. Команда отменена.")
            return True
        ctx.respond(character_phrase(ctx.settings, female="Не расслышала, повтори.", male="Не расслышал, повтори."))
        return True

    if ctx.state.pending_kind == "confirm_discovered_app":
        active = pending_is_active(ctx.state)
        candidate = ctx.state.pending_discovered_app
        identity = ctx.state.pending_app_identity
        answer = normalize_text(_strip_wake_prefix_for_follow_up(raw_text, ctx.settings))
        clear_pending(ctx.state)
        if answer in {"нет", "отмена", "отмени", "не надо"}:
            ctx.respond("Запуск отменён.")
            return True
        if answer not in {"да", "запусти", "подтверждаю"}:
            # A new request cancels the old proposal and goes through the
            # normal wake and action checks; it is not a confirmation.
            return process_turn(raw_text, ctx)
        if not active:
            ctx.respond("Запуск отменён." if active else "Время подтверждения истекло.")
            return True
        if candidate is None or not ActionPolicy(ctx.settings.action_permissions, automatic_safe_actions=ctx.settings.automatic_safe_actions, denied_auto_scopes=ctx.settings.denied_auto_scopes).check(
            AssistantAction(ActionType.OPEN_APP, target=candidate.name, source="local")
        ).allowed:
            ctx.respond("Запуск приложения недоступен.")
            return True
        try:
            stat = os.stat(candidate.executable)
            current = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
            if current != identity or candidate not in discover_registered_applications():
                ctx.respond("Приложение изменилось. Повтори запрос на запуск.")
                return True
            subprocess.Popen([candidate.executable], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError:
            ctx.respond("Не удалось запустить приложение.")
            return True
        remember_context(ctx, "app", candidate.name)
        ctx.respond("Открываю.")
        return True

    if ctx.state.pending_kind == "vpn_service_selection":
        active = pending_is_active(ctx.state)
        pending_action = ctx.state.pending_vpn_action
        choices = ctx.state.pending_vpn_services
        answer = normalize_text(_strip_wake_prefix_for_follow_up(raw_text, ctx.settings))
        clear_pending(ctx.state)
        if answer in {"нет", "отмена", "отмени", "не надо"}:
            ctx.respond("Выбор VPN отменён.")
            return True
        index = _vpn_choice_index(answer, len(choices))
        if not active:
            if index is None:
                return process_turn(raw_text, ctx)
            ctx.respond("Время выбора VPN истекло. Повтори команду.")
            return True
        if index is None:
            # A new command replaces the pending choice and follows normal
            # wake/action validation; it cannot become a service name.
            return process_turn(raw_text, ctx)
        if pending_action is None or not isinstance(ctx.vpn, VpnController):
            ctx.respond("Выбор VPN отменён. Повтори команду.")
            return True
        selected = choices[index]
        try:
            current = ctx.vpn.available_tunnel_services()
        except (OSError, ValueError):
            current = ()
        current_match = next(
            (item for item in current if item.casefold() == selected.casefold()),
            "",
        )
        if not current_match:
            ctx.respond("Список VPN-подключений изменился. Повтори команду.")
            return True
        selection = ctx.vpn.select_discovered_tunnel(current_match, remember=True)
        if not selection.selected:
            ctx.respond("Не удалось выбрать VPN-подключение. Повтори команду.")
            return True
        if not selection.remembered:
            ctx.respond("Выбор VPN сохранён только до перезапуска.")
        handle_action(pending_action, ctx)
        return True

    if ctx.state.pending_kind == "action_confirmation":
        active = pending_is_active(ctx.state)
        pending_action = ctx.state.pending_confirmation_action
        pending_vpn_service = ctx.state.pending_confirmation_vpn_service
        answer = normalize_text(_strip_wake_prefix_for_follow_up(raw_text, ctx.settings))
        clear_pending(ctx.state)
        if answer in {"нет", "отмена", "отмени", "не надо"}:
            ctx.respond("Действие отменено.")
            return True
        if answer not in {"да", "подтверждаю", "выполняй"}:
            return process_turn(raw_text, ctx)
        if not active:
            ctx.respond("Время подтверждения истекло. Повтори команду.")
            return True
        if pending_action is None:
            ctx.respond("Действие отменено.")
            return True
        decision = ActionPolicy(
            ctx.settings.action_permissions,
            automatic_safe_actions=ctx.settings.automatic_safe_actions,
            denied_auto_scopes=ctx.settings.denied_auto_scopes,
        ).check(pending_action)
        if not decision.allowed:
            ctx.respond(decision.reason)
            return True
        if not decision.requires_confirmation:
            ctx.respond("Действие изменилось. Повтори команду.")
            return True
        if (pending_action.type == ActionType.VPN_CONTROL
                and (pending_action.target or pending_action.query) in {"connect", "disconnect"}
                and isinstance(ctx.vpn, VpnController)
                and not ctx.vpn.selected_tunnel_is_current(pending_vpn_service)):
            ctx.respond("VPN-подключение изменилось. Повтори команду и подтверди заново.")
            return True
        handle_action(pending_action, ctx, confirmation_accepted=True)
        return True

    pending_action = resolve_pending_follow_up(raw_text, ctx)
    if pending_action is not None:
        clear_pending(ctx.state)
        ctx.logger.info(
            "decision_source=%s action=%s confidence=%.2f",
            pending_action.source,
            pending_action.type.value,
            pending_action.confidence,
        )
        should_continue = handle_action(pending_action, ctx)
        if pending_action.type not in {ActionType.VOICE_FEEDBACK, ActionType.CLEAR_DIALOGUE} and raw_text:
            ctx.state.last_recognized_text = raw_text
        return should_continue

    parsed = extract_command_after_wake(raw_text, ctx.settings.wake_phrases)
    had_wake = parsed.type != CommandType.NO_WAKE

    if parsed.type == CommandType.NO_WAKE:
        parsed = parse_without_wake_if_allowed(
            raw_text=raw_text,
            allow_without_wake=ctx.settings.allow_commands_without_wake,
            logger=ctx.logger,
        )

        if parsed.target == _REQUIRES_WAKE_TARGET:
            if ctx.respond_to_unknown:
                ctx.respond("Назови меня перед этой командой.")
            return True

    if parsed.type == CommandType.WAKE_ONLY:
        ctx.respond("Слушаю.")
        follow_up = ctx.get_follow_up().strip()

        if not follow_up:
            if ctx.state.microphone_failed:
                return False
            ctx.respond(character_phrase(ctx.settings, female="Не расслышала, повтори.", male="Не расслышал, повтори."))
            return True

        parsed = parse_command_text(follow_up)
        raw_text = follow_up
        had_wake = True

    parsed = resolve_context_reference(parsed, ctx)

    action = resolve_action(
        raw_text=raw_text,
        parsed=parsed,
        had_wake=had_wake,
        ctx=ctx,
    )

    ctx.logger.info(
        "decision_source=%s action=%s confidence=%.2f",
        action.source,
        action.type.value,
        action.confidence,
    )

    clear_pending(ctx.state)
    should_continue = handle_action(action, ctx)

    if action.type not in {ActionType.VOICE_FEEDBACK, ActionType.CLEAR_DIALOGUE} and raw_text:
        ctx.state.last_recognized_text = raw_text

    return should_continue



def run_stt_test_mode(
    settings: Settings,
    apps: dict[str, AppConfig],
    app_manager: WindowsAppManager,
    logger: logging.Logger,
) -> None:
    print("STT test mode. Команды НЕ выполняются. Ctrl+C для выхода.")
    voice = VoiceIO(settings=settings, logger=logger)
    voice.set_alternative_selector(
        lambda alternatives: choose_stt_alternative(
            alternatives,
            settings,
            app_manager,
            logger,
        )
    )

    while True:
        result = voice.listen_once()
        if not result.ok:
            print(f"STT: {result.error}")
            if result.failure_kind == "microphone":
                return
            continue

        parsed, had_wake = _parsed_for_scoring(result.text, settings)
        print("-" * 60)
        print(f"Выбрано: {result.text}")
        print(f"Wake: {had_wake}")
        print(f"Parser: {parsed.type.value} target={parsed.target!r}")
        if result.alternatives:
            print("Варианты:")
            for index, item in enumerate(result.alternatives, start=1):
                score = score_stt_alternative(item, settings, app_manager)
                print(f"  {index}. [{score}] {item}")

def run_text_mode(
    settings: Settings,
    apps: dict[str, AppConfig],
    app_manager: WindowsAppManager,
    keyboard: KeyboardController,
    folders: FolderController,
    system: SystemController,
    vpn: VpnController,
    windows: WindowController,
    ai_client: AIClient,
    logger: logging.Logger,
    routines: RoutineController | None = None,
    media: MediaController | None = None,
    background_tasks: BackgroundTaskManager | None = None,
    available_auto_scopes: frozenset[str] | None = None,
    cancellation_signal: object | None = None,
) -> None:
    print("Текстовый режим. Пиши команды так же, как сказал бы голосом.")
    print(f"Пример с именем: {settings.assistant_name}, открой блокнот")

    if settings.allow_commands_without_wake:
        print("Режим разработки: явные команды можно писать без имени.")
        print("Пример без имени: открой блокнот")
    else:
        print(f"Сначала нужно назвать ассистента: {settings.assistant_name}")

    if settings.allow_text_conversation_without_wake:
        print("Разговорный режим: обычные вопросы можно писать без имени.")

    if settings.allow_commands_without_wake:
        print("Примеры: открой клод, закрой вкладку, включи VPN, статус VPN, помощь")
    else:
        print(
            "Примеры: Астра, открой клод; Астра, закрой вкладку; "
            "Астра, включи VPN; Астра, статус VPN; Астра, помощь"
        )
    print(f"Для выхода: {settings.assistant_name}, стоп")

    state = TurnState()

    def respond(message: str) -> None:
        state.last_assistant_response = message
        if not emit_event("assistant", message):
            print(f"Астра: {message}")

    def get_follow_up() -> str:
        try:
            return input("Ты: ").strip()
        except (EOFError, KeyboardInterrupt):
            return ""

    ctx = TurnContext(
        settings=settings,
        apps=apps,
        app_manager=app_manager,
        keyboard=keyboard,
        folders=folders,
        system=system,
        vpn=vpn,
        windows=windows,
        ai_client=ai_client,
        logger=logger,
        respond=respond,
        get_follow_up=get_follow_up,
        allow_conversation_without_wake=settings.allow_text_conversation_without_wake,
        respond_to_unknown=True,
        audit=record_action,
        state=state,
        routines=routines,
        media=media,
        background_tasks=background_tasks,
        web_answer=lambda query: _voice_web_answer(settings, query),
        web_sources=_publish_web_sources,
        available_auto_scopes=available_auto_scopes,
        cancellation_signal=cancellation_signal,
    )

    while True:
        try:
            user_text = input("Ты: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nАстра: Завершаю работу.")
            return

        should_continue = process_turn(user_text, ctx)
        if not should_continue:
            return


def _wake_only_voice_enabled(settings: Settings) -> bool:
    mode = (settings.voice_runtime_mode or "").strip().lower()
    return settings.wake_only_mode or mode in {"wake_only", "wake", "wake-only"}


def _voice_command_text_with_wake(settings: Settings, command_text: str) -> str:
    return f"{settings.assistant_name}, {command_text.strip()}"


def _stop_after_microphone_failure(result: ListenResult, logger: logging.Logger) -> bool:
    if result.ok or getattr(result, "failure_kind", "") != "microphone":
        return False
    emit_event("error", "Микрофон недоступен. Проверь подключение и перезапусти голосовой режим.")
    logger.error("Voice runtime stopped after microphone capture failure")
    return True


def _listen_pending_voice_follow_up(
    voice: VoiceIO,
    ctx: TurnContext,
    settings: Settings,
    logger: logging.Logger,
) -> bool:
    """Обрабатывает ограниченную цепочку уточнений после вопроса Астры.

    Это сохраняет удобный UX в wake-only режиме: после "Астра, открой" и ответа
    "Что открыть?" пользователь может сказать "ютуб" без повторного wake phrase.
    Окно follow-up существует только если предыдущее действие явно выставило pending.
    """
    for _ in range(3):
        if not pending_is_active(ctx.state):
            clear_pending(ctx.state)
            return True

        follow_up = voice.listen_once(
            timeout_seconds=settings.command_listen_timeout_seconds,
            phrase_time_limit_seconds=settings.command_phrase_time_limit_seconds,
            prompt="Слушаю уточнение...",
        )
        if not follow_up.ok:
            logger.info("Pending command session timeout/unknown: %s", follow_up.error)
            file_confirmation = ctx.state.pending_kind == "file_mutation_confirmation"
            action_confirmation = ctx.state.pending_kind == "action_confirmation"
            vpn_selection = ctx.state.pending_kind == "vpn_service_selection"
            if file_confirmation and ctx.file_mutation is not None:
                ctx.file_mutation.cancel()
            clear_pending(ctx.state)
            if _stop_after_microphone_failure(follow_up, logger):
                return False
            if file_confirmation:
                ctx.respond("Подтверждение не распознано. Файловое действие отменено.")
            elif action_confirmation:
                ctx.respond("Подтверждение не распознано. Действие отменено.")
            elif vpn_selection:
                ctx.respond("Выбор VPN не распознан. Команда отменена.")
            else:
                ctx.respond(character_phrase(settings, female="Не расслышала, повтори.", male="Не расслышал, повтори."))
            return True

        logger.info("pending_command_session characters=%s", len(follow_up.text))
        if not process_turn(follow_up.text, ctx):
            return False

    if ctx.state.pending_kind:
        if ctx.state.pending_kind == "file_mutation_confirmation" and ctx.file_mutation is not None:
            ctx.file_mutation.cancel()
        clear_pending(ctx.state)
        ctx.respond("Уточнений слишком много. Повтори команду целиком.")
    return True


def _run_voice_mode_impl(
    settings: Settings,
    apps: dict[str, AppConfig],
    app_manager: WindowsAppManager,
    keyboard: KeyboardController,
    folders: FolderController,
    system: SystemController,
    vpn: VpnController,
    windows: WindowController,
    ai_client: AIClient,
    logger: logging.Logger,
    routines: RoutineController | None = None,
    media: MediaController | None = None,
    background_tasks: BackgroundTaskManager | None = None,
    file_mutation: object | None = None,
    available_auto_scopes: frozenset[str] | None = None,
    cancellation_signal: object | None = None,
) -> None:
    from src.desktop_file_search import DesktopFileSearchChannel

    file_search_channel = DesktopFileSearchChannel()
    file_search_channel.start_control_reader()
    voice = VoiceIO(settings=settings, logger=logger)
    response_cancelled = getattr(cancellation_signal, "is_set", None)
    if callable(response_cancelled):
        set_cancellation_check = getattr(voice, "set_response_cancellation_check", None)
        if callable(set_cancellation_check):
            set_cancellation_check(response_cancelled)
    if voice.microphone is None:
        emit_event("error", "Микрофон недоступен. Выбери текстовый режим.")
        logger.error("Voice runtime stopped: microphone unavailable")
        return
    voice.set_alternative_selector(
        lambda alternatives: choose_stt_alternative(
            alternatives,
            settings,
            app_manager,
            logger,
        )
    )
    english_speech = settings.speech_language.casefold().startswith("en")
    voice.speak(f"{settings.assistant_name} is ready." if english_speech else f"{settings.assistant_name} на связи.")

    state = TurnState()
    early_speech = EarlySpeechCoordinator(
        lambda sentence: voice.speak_audio_only(sentence, manage_state=False),
        on_error=lambda: logger.warning("Early TTS playback failed"),
    )
    speech_wait_budget = min(60.0, max(1.0, settings.tts_playback_timeout_seconds)) + 2.0

    def respond(message: str) -> None:
        shortened = shorten_voice_response(message, settings)
        if shortened != message:
            logger.info("Voice response shortened. full_characters=%s shortened_characters=%s", len(message), len(shortened))
        state.last_assistant_response = shortened
        if early_speech.wait(speech_wait_budget).finished:
            voice.speak(shortened)
        else:
            # Preserve the text response while an earlier, stalled TTS call is
            # still alive; playing another answer would overlap the old audio.
            voice.publish_response(shortened)
            logger.error("Early TTS is still running; skipping overlapping response audio")
            emit_event("state", "Голосовой режим · микрофон включён")

    def speak_partial(sentence: str) -> bool:
        started = early_speech.start(sentence)
        if started:
            emit_event("state", "Говорю · ответ ещё формируется")
        return started

    def respond_streamed(message: str, spoken_prefix: str) -> None:
        shortened = shorten_voice_response(message, settings)
        state.last_assistant_response = shortened
        voice.publish_response(shortened)
        outcome = early_speech.wait(speech_wait_budget)
        partial_ok = outcome.finished and outcome.succeeded
        if partial_ok and spoken_prefix and outcome.text == spoken_prefix and shortened.startswith(spoken_prefix):
            remainder = shortened[len(spoken_prefix):].strip()
            if remainder:
                voice.speak_audio_only(remainder, manage_state=False)
        elif outcome.finished:
            if partial_ok and spoken_prefix:
                logger.warning("Streamed speech prefix did not match final response; replaying complete answer")
            voice.speak_audio_only(shortened, manage_state=False)
        else:
            logger.error("Early TTS exceeded its playback budget; skipping overlapping final audio")
        emit_event("state", "Голосовой режим · микрофон включён")

    def get_follow_up() -> str:
        follow_up = voice.listen_once(
            timeout_seconds=settings.command_listen_timeout_seconds,
            phrase_time_limit_seconds=settings.command_phrase_time_limit_seconds,
            prompt="Слушаю команду...",
        )
        if not follow_up.ok:
            logger.info("STT follow-up: %s", follow_up.error)
            if _stop_after_microphone_failure(follow_up, logger):
                state.microphone_failed = True
            return ""
        return follow_up.text

    ctx = TurnContext(
        settings=settings,
        apps=apps,
        app_manager=app_manager,
        keyboard=keyboard,
        folders=folders,
        system=system,
        vpn=vpn,
        windows=windows,
        ai_client=ai_client,
        logger=logger,
        respond=respond,
        get_follow_up=get_follow_up,
        allow_conversation_without_wake=settings.allow_voice_conversation_without_wake,
        respond_to_unknown=False,
        audit=record_action,
        state=state,
        routines=routines,
        media=media,
        file_search=file_search_channel.search,
        file_open=file_search_channel.open_exact,
        file_read=file_search_channel.read_exact,
        file_question=file_search_channel.ask_file,
        speak_private_local=getattr(voice, "speak_private_local", None),
        speak_partial=speak_partial if (
            settings.tts_enabled
            and (not callable(response_cancelled) or settings.tts_engine in {"edge", "yandex"})
        ) else None,
        respond_streamed=respond_streamed,
        background_tasks=background_tasks,
        web_answer=lambda query: _voice_web_answer(settings, query),
        web_sources=_publish_web_sources,
        file_mutation=file_mutation,
        available_auto_scopes=available_auto_scopes,
        cancellation_signal=cancellation_signal,
    )

    if _wake_only_voice_enabled(settings):
        logger.info(
            "Wake-only voice runtime enabled. wake_timeout=%s wake_limit=%s command_timeout=%s command_limit=%s",
            settings.wake_listen_timeout_seconds,
            settings.wake_phrase_time_limit_seconds,
            settings.command_listen_timeout_seconds,
            settings.command_phrase_time_limit_seconds,
        )
        print("Wake-only режим: скажи 'Астра' перед командой.")

        while True:
            wake_result = voice.listen_once(
                timeout_seconds=settings.wake_listen_timeout_seconds,
                phrase_time_limit_seconds=settings.wake_phrase_time_limit_seconds,
                prompt="Жду: Астра...",
            )

            if not wake_result.ok:
                logger.info("Wake STT: %s", wake_result.error)
                if _stop_after_microphone_failure(wake_result, logger):
                    return
                continue

            parsed = extract_command_after_wake(
                wake_result.text,
                settings.wake_phrases,
            )

            if parsed.type == CommandType.NO_WAKE:
                logger.info("Wake ignored: no wake phrase; characters=%s", len(wake_result.text))
                continue

            if settings.ollama_warmup_on_wake:
                prewarm = getattr(ai_client, "prewarm_local_async", None)
                if callable(prewarm):
                    prewarm()

            if parsed.type == CommandType.WAKE_ONLY:
                logger.info("wake_detected: wake_only")
                if settings.wake_response_enabled:
                    respond(settings.wake_response_text)

                command_result = voice.listen_once(
                    timeout_seconds=settings.command_listen_timeout_seconds,
                    phrase_time_limit_seconds=settings.command_phrase_time_limit_seconds,
                    prompt="Слушаю команду...",
                )

                if not command_result.ok:
                    logger.info("Command session timeout/unknown: %s", command_result.error)
                    if _stop_after_microphone_failure(command_result, logger):
                        return
                    respond(character_phrase(settings, female="Не расслышала, повтори.", male="Не расслышал, повтори."))
                    continue

                logger.info(
                    "command_session characters=%s",
                    len(command_result.text),
                )
                should_continue = process_turn(
                    _voice_command_text_with_wake(settings, command_result.text),
                    ctx,
                )
                if not should_continue:
                    return

                should_continue = _listen_pending_voice_follow_up(
                    voice=voice,
                    ctx=ctx,
                    settings=settings,
                    logger=logger,
                )
                if not should_continue:
                    return
                continue

            logger.info("wake_detected: direct_command characters=%s", len(wake_result.text))
            if not settings.wake_allow_direct_command:
                logger.info("Direct wake command disabled by WAKE_ALLOW_DIRECT_COMMAND=false")
                if settings.wake_response_enabled:
                    respond(settings.wake_response_text)
                command_result = voice.listen_once(
                    timeout_seconds=settings.command_listen_timeout_seconds,
                    phrase_time_limit_seconds=settings.command_phrase_time_limit_seconds,
                    prompt="Слушаю команду...",
                )
                if not command_result.ok:
                    logger.info("Command session timeout/unknown: %s", command_result.error)
                    if _stop_after_microphone_failure(command_result, logger):
                        return
                    respond(character_phrase(settings, female="Не расслышала, повтори.", male="Не расслышал, повтори."))
                    continue
                should_continue = process_turn(
                    _voice_command_text_with_wake(settings, command_result.text),
                    ctx,
                )
            else:
                should_continue = process_turn(wake_result.text, ctx)

            if not should_continue:
                return

            should_continue = _listen_pending_voice_follow_up(
                voice=voice,
                ctx=ctx,
                settings=settings,
                logger=logger,
            )
            if not should_continue:
                return

    # Legacy/dev mode: старое поведение. Оставлено только для ручной отладки.
    if settings.allow_commands_without_wake:
        logger.info("Режим разработки: явные команды можно выполнять без wake phrase.")
        print("Режим разработки: можно говорить 'открой блокнот' без имени.")

    if settings.allow_voice_conversation_without_wake:
        logger.info("Разговорный режим без wake phrase включён.")
        print("Разговорный режим: можно говорить обычные фразы без имени.")

    while True:
        listen_result = voice.listen_once()
        if not listen_result.ok:
            logger.info("STT: %s", listen_result.error)
            if _stop_after_microphone_failure(listen_result, logger):
                return
            continue

        should_continue = process_turn(listen_result.text, ctx)
        if not should_continue:
            return


def run_voice_mode(
    settings: Settings,
    apps: dict[str, AppConfig],
    app_manager: WindowsAppManager,
    keyboard: KeyboardController,
    folders: FolderController,
    system: SystemController,
    vpn: VpnController,
    windows: WindowController,
    ai_client: AIClient,
    logger: logging.Logger,
    routines: RoutineController | None = None,
    media: MediaController | None = None,
    background_tasks: BackgroundTaskManager | None = None,
    *,
    file_mutation: object | None = None,
    available_auto_scopes: frozenset[str] | None = None,
    cancellation_signal: object | None = None,
) -> None:
    """Run voice mode and always discard an unfinished file-action preview."""
    try:
        return _run_voice_mode_impl(
            settings, apps, app_manager, keyboard, folders, system, vpn,
            windows, ai_client, logger, routines, media, background_tasks,
            file_mutation,
            available_auto_scopes,
            cancellation_signal,
        )
    finally:
        cancel = getattr(file_mutation, "cancel", None)
        if callable(cancel):
            try:
                cancel()
            except Exception:
                logger.warning("Voice file preview cleanup failed")



def main() -> int:
    args = build_parser().parse_args()
    logger = setup_logging()
    logger.info("Запуск ассистента")

    ensure_windows(logger)

    try:
        settings = load_settings()
        if os.environ.get("ASTRA_IGNORE_DESKTOP_SETTINGS") != "1":
            from src.desktop_settings import DesktopSettings
            try:
                settings = DesktopSettings().apply(settings)
            except Exception:
                raise ConfigError("Не удалось прочитать защищённые настройки приложения. Проверь их в окне Astra.") from None
        apps = load_apps_config()
    except ConfigError as exc:
        logger.error("Ошибка конфигурации: %s", exc)
        print(f"Ошибка конфигурации: {exc}")
        return 1

    try:
        browser_discovery = discover_windows_browsers()
    except (OSError, ValueError):
        logger.warning("Не удалось обнаружить браузеры Windows; использую конфигурацию Astra.")
        browser_discovery = BrowserDiscovery({})
    apps = merge_discovered_browsers(apps, browser_discovery)

    capability_override_store = CapabilityOverrideStore()
    try:
        capability_overrides = capability_override_store.load()
    except (OSError, ValueError):
        # A damaged preference file must not prevent the voice runtime from
        # starting; the current Windows default remains available.
        logger.warning("Пользовательские предпочтения возможностей недоступны; использую системный выбор.")
        capability_overrides = None
    if capability_overrides is not None:
        settings = replace(settings, automatic_safe_actions=True,
                           denied_auto_scopes=capability_overrides.disabled_auto_scopes,
                           stt_device_endpoint_identity=capability_overrides.microphone_endpoint_identity)
    try:
        vpn_services = discover_vpn_tunnel_services()
    except (OSError, ValueError):
        logger.warning("Не удалось обнаружить совместимые VPN-службы Windows.")
        vpn_services = ()
    vpn_preferred = resolve_vpn_service_preference(
        settings.vpn_tunnel_service_name,
        capability_overrides.vpn_service_preferred if capability_overrides else "",
        vpn_services,
    )
    if vpn_preferred:
        # Use only a service present in the fresh read-only inventory. A single
        # discovered tunnel adapts automatically; ambiguity never selects a new one.
        settings = replace(settings, vpn_tunnel_service_name=vpn_preferred)
    logger.info("System discovery: supported_vpn_tunnel_services=%d", len(vpn_services))
    browser_preferred = resolve_browser_preference(
        settings.browser_preferred,
        capability_overrides.browser_preferred if capability_overrides else "",
        browser_discovery,
    )
    browser_app = browser_discovery.apps.get(browser_preferred)
    # Window targeting uses executable process names (e.g. msedge.exe),
    # whereas app routing uses the friendly discovered name (edge).
    browser_process = Path(browser_app.process_name).stem if browser_app else browser_preferred
    logger.info(
        "System discovery: browsers=%s default=%s",
        ",".join(sorted(browser_discovery.apps)) or "none",
        browser_discovery.default_browser or "none",
    )
    available_auto_scopes = {"system"}
    if (
        browser_discovery.default_browser
        and browser_discovery.default_browser in browser_discovery.apps
    ):
        available_auto_scopes.add("browser")
    if vpn_services:
        available_auto_scopes.add("vpn")
    logger.info(
        "System discovery: automatic_action_scopes=%s",
        ",".join(sorted(available_auto_scopes)),
    )
    registered_apps = ()
    try:
        registered_apps = discover_registered_applications()
        # Counts only: installed app names and paths remain local and are not
        # turned into permission grants or executable actions.
        logger.info("System discovery: registered_applications=%d", len(registered_apps))
    except (OSError, ValueError):
        logger.warning("Не удалось получить список зарегистрированных приложений Windows.")

    emit_assistant_profile(settings)

    routine_path = Path(settings.routines_config_path)
    if not routine_path.is_absolute():
        routine_path = Path(__file__).resolve().parent / routine_path
    try:
        routines = RoutineController(
            config_path=routine_path,
            enabled=settings.routines_enabled,
            logger=logger,
        )
    except RoutineConfigError as exc:
        logger.error("Ошибка конфигурации routines: %s", exc)
        print(f"Ошибка конфигурации routines: {exc}")
        return 1

    app_manager = WindowsAppManager(
        apps=apps,
        logger=logger,
        browser_preferred=browser_preferred,
    )
    app_manager.registered_apps = registered_apps
    keyboard = KeyboardController(
        logger=logger,
        browser_preferred=browser_process,
        browser_focus_missing_timeout_seconds=settings.browser_focus_missing_timeout_seconds,
    )
    folders = FolderController(logger=logger)
    system = SystemController(
        logger=logger,
        capability_summary=lambda: discover_capability_inventory().describe(),
    )
    vpn = VpnController(
        settings=settings,
        logger=logger,
        override_store=capability_override_store if capability_overrides is not None else None,
    )
    windows = WindowController(
        logger=logger,
        browser_preferred=browser_process,
    )
    ai_client = AIClient(settings=settings, logger=logger)
    media = MediaController(keyboard=keyboard, app_manager=app_manager, logger=logger)
    background_tasks = BackgroundTaskManager(
        settings=settings,
        logger=logger,
        on_complete=_notify_background_task,
    )
    cancellation_signal = None
    if os.environ.get("ASTRA_DESKTOP_EVENTS") == "1":
        try:
            cancellation_signal = DesktopCancellationEvent.open_from_environment()
        except (OSError, ValueError) as exc:
            logger.warning(
                "Desktop response cancellation channel unavailable (%s)",
                type(exc).__name__,
            )
            emit_event("control", "cancel_unavailable")
        else:
            if cancellation_signal is not None:
                emit_event("control", "cancel_ready")

    try:
        if args.stt_test:
            run_stt_test_mode(settings, apps, app_manager, logger)
        elif args.text:
            run_text_mode(
                settings, apps, app_manager, keyboard, folders, system, vpn,
                windows, ai_client, logger, routines, media, background_tasks,
                frozenset(available_auto_scopes),
                cancellation_signal,
            )
        else:
            run_voice_mode(
                settings, apps, app_manager, keyboard, folders, system, vpn,
                windows, ai_client, logger, routines, media, background_tasks,
                available_auto_scopes=frozenset(available_auto_scopes),
                cancellation_signal=cancellation_signal,
            )
    except KeyboardInterrupt:
        print("\nАстра: Завершаю работу.")
        logger.info("Остановка по Ctrl+C")
        return 0
    except Exception:
        logger.exception("Критическая непредвиденная ошибка")
        print("Произошла критическая ошибка. Подробности смотри в logs/app.log")
        return 1
    finally:
        background_tasks.shutdown()
        if cancellation_signal is not None:
            try:
                cancellation_signal.close()
            except OSError:
                logger.warning("Desktop response cancellation channel did not close cleanly")

    logger.info("Ассистент завершил работу")
    return 0


if __name__ == "__main__":
    sys.exit(main())
