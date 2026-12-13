from dataclasses import replace
import json
import unittest
from unittest.mock import Mock, patch

from src.audio_io import VoiceIO
from src.command_parser import CommandType, extract_command_after_wake, parse_command_text
from src.config_loader import Settings
from src.desktop_settings import AIProfile, DesktopSettings
from main import process_turn
from tools.smoke_test_v11_daily_workflow import make_context


class EnglishVoiceTests(unittest.TestCase):
    def test_allowed_commands_use_existing_typed_routes(self):
        examples = (
            ("what time is it?", CommandType.GET_TIME, ""),
            ("minimize window", CommandType.WINDOW_CONTROL, "minimize"),
            ("open Notepad", CommandType.OPEN_APP, "блокнот"),
            ("find file Roadmap 2026.pdf", CommandType.FILE_SEARCH, "Roadmap 2026.pdf"),
            ("research online What changed?", CommandType.WEB_ANSWER, "What changed"),
        )
        for phrase, kind, target in examples:
            with self.subTest(phrase=phrase):
                result = extract_command_after_wake(f"Hey Astra, {phrase}", ["astra", "hey astra"])
                self.assertEqual((result.type, result.target), (kind, target))
        self.assertEqual(extract_command_after_wake("open Notepad", ["astra"]).type, CommandType.NO_WAKE)
        self.assertNotEqual(parse_command_text("open file ../secrets.txt").type, CommandType.FILE_OPEN)
        self.assertEqual(parse_command_text("сколько времени").type, CommandType.GET_TIME)

    def test_profile_selects_english_stt_and_matching_stock_voice(self):
        store = DesktopSettings()
        with patch.object(store, "load", return_value=AIProfile(speech_language="en-US", avatar_id="male_ren")):
            settings = store.apply(Settings(tts_engine="yandex"))
        self.assertFalse(settings.stt_prefer_cyrillic)
        self.assertIn("hey astra", settings.wake_phrases)
        self.assertEqual(settings.tts_engine, "edge")
        voice = object.__new__(VoiceIO)
        voice.settings = settings
        voice.recognizer = Mock()
        voice.recognizer.recognize_google.return_value = {"alternative": [{"transcript": "Astra, show commands"}]}
        audio = Mock()
        self.assertEqual(voice._recognize_google_alternatives(audio), ["Astra, show commands"])
        voice.recognizer.recognize_google.assert_called_once_with(audio, language="en-US", show_all=True)
        self.assertEqual(voice._edge_voice_pair()[0], "en-US-GuyNeural")

    def test_english_web_command_cannot_bypass_permission(self):
        ctx, responses, *_ = make_context()
        research = Mock()
        ctx = replace(ctx, settings=replace(ctx.settings, wake_phrases=["astra"]), web_answer=research)
        process_turn("Astra, research online Python releases", ctx)
        research.assert_not_called()
        self.assertIn("отключён", responses[-1])

    def test_reminder_preserves_original_text_and_bounded_delay(self):
        parsed = parse_command_text("Remind me in 2 minutes to Call Sam")
        self.assertEqual(parsed.type, CommandType.REMINDER)
        self.assertEqual(json.loads(parsed.target), {"delay": 120, "text": "Call Sam"})
        self.assertNotEqual(parse_command_text("remind me in 99999 hours to Call Sam").type, CommandType.REMINDER)
