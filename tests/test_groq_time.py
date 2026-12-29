"""Проверки Groq Tool Calling без микрофона, моделей и сети."""

import datetime
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError


ROOT = Path(__file__).resolve().parents[1]
GROQ_ENV = {"GROQ_API_KEY": "test-key", "GROQ_MODEL": "test-model"}
FALLBACK_PHRASE = "Системные часы?"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def response(**message):
    return io.StringIO(json.dumps({"choices": [{"message": message}]}))


def tool_call(name="get_current_time", arguments="{}"):
    return {
        "id": "test-call",
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


class GroqTimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        audio_modules = (
            "speech_recognition", "vosk", "torch", "torch.package", "sounddevice",
            "soundfile", "pyaudio", "openwakeword", "openwakeword.model",
        )
        with patch.dict(sys.modules, {name: Mock() for name in audio_modules}):
            cls.voice = load_module("tested_voice_helper", ROOT / "voice_helper.py")

    def setUp(self):
        self.vh = self.voice.VoiceHelper()
        self.vh.say = Mock()
        self.vh.say_random = Mock()
        with patch.dict(sys.modules, {"core": Mock(vh=self.vh)}):
            self.plugin = load_module(
                "tested_current_time", ROOT / "plugins/current_time/plugin.py",
            )

        clock = self.enterContext(patch.object(self.plugin, "datetime"))
        clock.datetime.now.return_value = datetime.datetime(2025, 1, 1, 7, 5)
        self.clock = clock.datetime.now
        self.vh.intents.update(self.plugin.intents)
        self.http = self.enterContext(patch.object(self.voice, "urlopen"))
        self.env = self.enterContext(patch.dict(os.environ, GROQ_ENV))

    def test_local_time_uses_existing_voice_format_without_http(self):
        self.vh.process_command("Который час?")
        self.http.assert_not_called()
        self.vh.say_random.assert_called_once()
        self.assertIn("сейчас семь часов пять минут", self.vh.say_random.call_args.args[0])

    def test_unmatched_phrase_round_trips_tool_result(self):
        for path in (ROOT / "plugins").glob("*/intents.json"):
            if path.parent.name not in {"current_time", "demo_plugin"}:
                self.vh.intents.update(json.loads(path.read_text(encoding="utf-8")))
        self.assertEqual(self.vh.get_intent(self.vh.normalize(FALLBACK_PHRASE)), {})

        self.http.side_effect = [
            response(tool_calls=[tool_call()]),
            response(content="Сейчас семь часов пять минут."),
        ]
        self.vh.process_command(FALLBACK_PHRASE)
        first, second = self.http.call_args_list
        self.assertEqual(first.kwargs["timeout"], 10)
        self.assertEqual(first.args[0].full_url, "https://api.groq.com/openai/v1/chat/completions")
        first_body = json.loads(first.args[0].data)
        second_body = json.loads(second.args[0].data)
        self.assertEqual(first_body["model"], "test-model")
        self.assertEqual(first_body["messages"][-1]["content"], FALLBACK_PHRASE)
        self.assertEqual(
            [tool["function"]["name"] for tool in first_body["tools"]],
            ["get_current_time"],
        )
        self.assertEqual(second_body["messages"][-2]["tool_calls"], [tool_call()])
        self.assertEqual(second_body["messages"][-1], {
            "role": "tool", "tool_call_id": "test-call", "content": "07:05",
        })
        self.assertEqual(second_body["tool_choice"], "none")
        self.vh.say.assert_called_once_with("Сейчас семь часов пять минут.")

    def test_invalid_calls_are_rejected(self):
        for call in (
            tool_call(name="other_tool"),
            tool_call(arguments='{"timezone": "UTC"}'),
            tool_call(arguments="[]"),
            tool_call(arguments="invalid json"),
        ):
            with self.subTest(call=call):
                self.http.reset_mock()
                self.vh.say.reset_mock()
                self.http.return_value = response(tool_calls=[call])
                self.vh.process_command(FALLBACK_PHRASE)
                self.http.assert_called_once()
                self.clock.assert_not_called()
                self.vh.say.assert_called_once_with("Команда не распознана.")

    def test_response_without_tool_is_not_spoken(self):
        self.http.return_value = response(content="Сейчас полдень.")
        self.vh.process_command(FALLBACK_PHRASE)
        self.clock.assert_not_called()
        self.vh.say.assert_called_once_with("Команда не распознана.")

    def test_api_error_allows_next_local_command(self):
        self.http.side_effect = URLError("unavailable")
        self.vh.process_command(FALLBACK_PHRASE)
        self.vh.say.assert_called_once_with("Команда не распознана.")
        self.vh.process_command("Который час?")
        self.vh.say_random.assert_called_once()
        self.http.assert_called_once()

    def test_debug_reports_successful_tool_call(self):
        self.http.side_effect = [
            response(tool_calls=[tool_call()]),
            response(content="Сейчас семь часов пять минут."),
        ]
        with patch.dict(os.environ, {"GROQ_DEBUG": "1"}), patch.object(self.voice, "cprint") as output:
            self.vh.ask_groq(FALLBACK_PHRASE)

        log = "\n".join(call.args[0] for call in output.call_args_list)
        self.assertIn("Выполняю get_current_time", log)
        self.assertIn("07:05", log)
        self.assertIn("Итоговый ответ получен", log)
        self.assertNotIn(FALLBACK_PHRASE, log)
        self.assertNotIn(GROQ_ENV["GROQ_API_KEY"], log)

    def test_debug_reports_http_status_only_when_enabled(self):
        self.http.side_effect = HTTPError(
            "https://api.groq.com", 401, GROQ_ENV["GROQ_API_KEY"], None, None,
        )
        with patch.object(self.voice, "cprint") as output:
            with patch.dict(os.environ, {"GROQ_DEBUG": "0"}):
                self.assertIsNone(self.vh.ask_groq(FALLBACK_PHRASE))
            output.assert_not_called()

            with patch.dict(os.environ, {"GROQ_DEBUG": "1"}):
                self.assertIsNone(self.vh.ask_groq(FALLBACK_PHRASE))
            output.assert_called_with("[Groq Tool Calling] Ошибка HTTP 401 от Groq.", "cyan")
            self.assertNotIn(GROQ_ENV["GROQ_API_KEY"], str(output.call_args_list))

    def test_missing_settings_keep_local_mode(self):
        for name in GROQ_ENV:
            with self.subTest(name=name), patch.dict(os.environ, {name: ""}):
                self.vh.say.reset_mock()
                self.vh.say_random.reset_mock()
                self.vh.process_command(FALLBACK_PHRASE)
                self.vh.say.assert_called_once_with("Команда не распознана.")
                self.vh.process_command("Который час?")
                self.vh.say_random.assert_called_once()
                self.http.assert_not_called()
