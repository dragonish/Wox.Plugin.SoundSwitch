"""Unit tests for the SoundSwitch plugin.

Tests use a fake SoundSwitch.CLI script to simulate the official CLI's
`--json` behavior, storing state in a JSON file next to the script. The fake
script is run through `sys.executable` rather than directly via a shebang,
because Windows cannot execute shebang scripts.

The fake script's `switch` is asynchronous: it records a pending switch and
only reflects the new device in `status` about 0.3 seconds later, which
verifies that the plugin's polling confirmation logic really waits.
"""

import asyncio
import json
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from wox_plugin import ActionContext, Context, Query, QueryEnv, QueryType, Selection

from src.main import SoundSwitchPlugin, find_cli, next_device, parse_query

MANIFEST = json.loads((Path(__file__).resolve().parent.parent / "plugin.json").read_text(encoding="utf-8"))
TRANSLATIONS: dict[str, dict[str, str]] = MANIFEST["I18n"]

FAKE_CLI = '''"""Fake SoundSwitch.CLI that simulates the official CLI's --json behavior."""

import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATE_PATH = HERE / "state.json"
CALLS_PATH = HERE / "calls.log"


def load():
    return json.loads(STATE_PATH.read_text(encoding="utf-8"))


def save(state):
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, STATE_PATH)


def fail(message):
    print(json.dumps({"error": message}, ensure_ascii=False))
    return 1


def main(argv):
    with CALLS_PATH.open("a", encoding="utf-8") as handle:
        handle.write(" ".join(argv) + "\\n")
    state = load()
    # A pending switch only reaches the current device after its deadline, simulating official async switching.
    pending = state.get("pending")
    if pending and time.time() >= pending["effective_at"]:
        if pending["type"] == "Playback":
            state["currentPlayback"] = pending["device"]
        else:
            state["currentRecording"] = pending["device"]
        state["pending"] = None
        save(state)

    if not state.get("running", True):
        return fail("Failed to connect to SoundSwitch. Is SoundSwitch running?")

    command = argv[0] if argv else ""
    if command == "status":
        print(json.dumps({
            "activeProfile": state.get("activeProfile", ""),
            "playbackDevice": state["currentPlayback"],
            "recordingDevice": state["currentRecording"],
            "playbackCommunicationDevice": state["currentPlayback"],
            "recordingCommunicationDevice": state["currentRecording"],
        }, ensure_ascii=False))
        return 0
    if command == "devices":
        print(json.dumps({
            "playbackDevices": state["playbackDevices"],
            "recordingDevices": state["recordingDevices"],
        }, ensure_ascii=False))
        return 0
    if command == "mute":
        if "--toggle" in argv:
            state["muted"] = not state["muted"]
            save(state)
        elif "--state" in argv:
            state["muted"] = argv[argv.index("--state") + 1] == "true"
            save(state)
        print(json.dumps({"deviceName": state["micName"], "isMuted": state["muted"]}, ensure_ascii=False))
        return 0
    if command == "profile":
        if "--list" in argv:
            print(json.dumps(state.get("profiles", []), ensure_ascii=False))
            return 0
        name = argv[argv.index("--name") + 1]
        for profile in state.get("profiles", []):
            if profile["name"] == name:
                state["activeProfile"] = name
                if profile.get("playbackDevice"):
                    state["currentPlayback"] = profile["playbackDevice"]
                if profile.get("recordingDevice"):
                    state["currentRecording"] = profile["recordingDevice"]
                state.setdefault("profileTriggered", []).append(name)
                save(state)
                print(json.dumps({"success": True, "profile": name}, ensure_ascii=False))
                return 0
        return fail(f"Profile not found: {name}")
    if command == "switch":
        device_type = argv[argv.index("--type") + 1]
        devices = state["playbackDevices"] if device_type == "Playback" else state["recordingDevices"]
        current = state["currentPlayback"] if device_type == "Playback" else state["currentRecording"]
        if current in devices:
            target = devices[(devices.index(current) + 1) % len(devices)]
        else:
            target = devices[0]
        state["switchCount"] = state.get("switchCount", 0) + 1
        state["pending"] = {
            "type": device_type,
            "device": target,
            "effective_at": time.time() + state.get("switchDelay", 0.3),
        }
        save(state)
        print(json.dumps({"success": True, "type": device_type}, ensure_ascii=False))
        return 0
    if command == "settings":
        state["settingsOpened"] = state.get("settingsOpened", 0) + 1
        save(state)
        print(json.dumps({"success": True}, ensure_ascii=False))
        return 0
    return fail(f"Unknown command: {command}")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
'''

DEFAULT_STATE: dict[str, Any] = {
    "running": True,
    "playbackDevices": ["Speakers (Realtek)", "Headphones (USB)", "Monitor Audio"],
    "recordingDevices": ["Microphone Array", "Headset Microphone"],
    "currentPlayback": "Speakers (Realtek)",
    "currentRecording": "Microphone Array",
    "pending": None,
    "muted": False,
    "micName": "Headset Microphone",
    "profiles": [],
    "activeProfile": "",
    "switchCount": 0,
    "switchDelay": 0.3,
    "settingsOpened": 0,
    "profileTriggered": [],
}


class FakeApi:
    """Records plugin calls to the host API for assertions."""

    def __init__(self, locale: str = "en_US") -> None:
        self.settings = {"soundswitch_path": ""}
        self.locale = locale
        self.copied: list[str] = []
        self.toasts: list[str] = []
        self.changed_queries: list[str] = []
        self.refresh_count = 0

    async def get_setting(self, ctx: Any, key: str) -> str:
        return self.settings.get(key, "")

    async def get_translation(self, ctx: Any, key: str) -> str:
        return TRANSLATIONS[self.locale].get(key, key)

    async def on_setting_changed(self, ctx: Any, callback: Any) -> None:
        return None

    async def copy(self, ctx: Any, params: Any) -> None:
        self.copied.append(params.text)

    async def show_toast_msg(self, ctx: Any, option: Any) -> None:
        self.toasts.append(option.message)

    async def change_query(self, ctx: Any, param: Any) -> None:
        self.changed_queries.append(param.query_text or "")

    async def refresh_query(self, ctx: Any, param: Any) -> None:
        self.refresh_count += 1

    async def log(self, ctx: Any, level: Any, message: str) -> None:
        return None


class PluginTestCase(unittest.TestCase):
    """Each test puts a fake CLI script and state file in a temporary directory."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.directory = Path(self._tmp.name)
        self.fake_cli = self.directory / "fake-soundswitch-cli.py"
        self.fake_cli.write_text(FAKE_CLI, encoding="utf-8")
        self.state_path = self.directory / "state.json"
        self.write_state()

    def write_state(self, **overrides: Any) -> None:
        """Write the default state with overrides applied to the state file."""
        state = dict(DEFAULT_STATE)
        state.update(overrides)
        self.state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

    def read_state(self) -> dict[str, Any]:
        """Read back the state maintained by the fake CLI."""
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def call_count(self) -> int:
        """Return how many times the fake CLI was started."""
        calls = self.directory / "calls.log"
        return len(calls.read_text(encoding="utf-8").splitlines()) if calls.exists() else 0

    def make_plugin(self, locale: str = "en_US") -> tuple[SoundSwitchPlugin, FakeApi]:
        """Build a plugin pointing at the fake CLI, with a short poll interval to speed up tests."""
        plugin = SoundSwitchPlugin()
        api = FakeApi(locale)
        plugin.api = api  # type: ignore[assignment]
        # Windows cannot execute shebang scripts directly, so run the fake script through the current interpreter.
        plugin.command_override = [sys.executable, str(self.fake_cli)]
        plugin.poll_interval_seconds = 0.05
        return plugin, api

    def run_query(self, plugin: SoundSwitchPlugin, search: str, command: str = "", trigger_keyword: str = "ss") -> Any:
        """Run a plugin query synchronously."""
        raw_query = " ".join(part for part in (trigger_keyword, command, search) if part)
        query = Query(
            id="test",
            type=QueryType.INPUT,
            env=QueryEnv(),
            raw_query=raw_query,
            selection=Selection(),
            trigger_keyword=trigger_keyword,
            command=command,
            search=search,
        )
        return asyncio.run(plugin.query(Context.new(), query))

    def run_action(self, result: Any, index: int = 0) -> None:
        """Run the index-th action of a result row synchronously."""
        action = result.actions[index]
        asyncio.run(action.action(Context.new(), ActionContext(context_data=action.context_data)))


class TestI18n(unittest.TestCase):
    """Checks that the translation catalogs stay complete and consistent."""

    def test_catalog_keys_and_placeholders_match(self) -> None:
        en = TRANSLATIONS["en_US"]
        zh = TRANSLATIONS["zh_CN"]
        self.assertEqual(set(en), set(zh))
        pattern = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
        for key in en:
            self.assertTrue(en[key].strip(), f"empty en_US value for {key}")
            self.assertTrue(zh[key].strip(), f"empty zh_CN value for {key}")
            self.assertEqual(
                set(pattern.findall(en[key])),
                set(pattern.findall(zh[key])),
                f"placeholder mismatch for {key}",
            )


class TestParsing(unittest.TestCase):
    """Pure logic tests for query parsing, next-device inference, and CLI lookup."""

    def test_parse_query(self) -> None:
        self.assertEqual(parse_query("", ""), ("all", ""))
        self.assertEqual(parse_query("", "headphones"), ("all", "headphones"))
        self.assertEqual(parse_query("playback", ""), ("playback", ""))
        self.assertEqual(parse_query("", "mute"), ("mute", ""))
        self.assertEqual(parse_query("", "profile game"), ("profile", "game"))
        self.assertEqual(parse_query("mic", ""), ("mute", ""))
        self.assertEqual(parse_query("unknown", "abc"), ("all", "unknown abc"))

    def test_next_device(self) -> None:
        devices = ["A", "B", "C"]
        self.assertEqual(next_device(devices, "A"), "B")
        self.assertEqual(next_device(devices, "C"), "A")
        self.assertIsNone(next_device(devices, "not in list"))
        self.assertIsNone(next_device(["A"], "A"))
        self.assertIsNone(next_device([], ""))

    def test_find_cli_configured_directory_and_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            executable = Path(tmp) / "SoundSwitch.CLI.exe"
            executable.write_bytes(b"")
            # A directory setting resolves to SoundSwitch.CLI.exe inside it.
            self.assertEqual(find_cli(tmp), str(executable))
            # A full file path setting is returned unchanged.
            self.assertEqual(find_cli(str(executable)), str(executable))
            # A setting pointing to a missing location returns None without raising.
            self.assertIsNone(find_cli(str(Path(tmp) / "missing")))


class TestQueries(PluginTestCase):
    """Tests for empty queries, filtering, command modes, and error rows."""

    def test_empty_query_rows_and_current_marker(self) -> None:
        plugin, _ = self.make_plugin()
        response = self.run_query(plugin, "")
        titles = [result.title for result in response.results]
        self.assertEqual(
            titles,
            [
                "Switch playback device",
                "Switch recording device",
                "Speakers (Realtek)",
                "Headphones (USB)",
                "Monitor Audio",
                "Microphone Array",
                "Headset Microphone",
                "Toggle microphone mute",
                "Open SoundSwitch settings",
            ],
        )
        # Without profiles, no profile rows appear at all.
        self.assertFalse(any(result.group == "Profiles" for result in response.results))
        # The cycle row shows the current and next device.
        self.assertIn("Current: Speakers (Realtek)", response.results[0].sub_title)
        self.assertIn("Next: Headphones (USB)", response.results[0].sub_title)
        # The current device is marked explicitly; other devices show a switch hint.
        current_row = response.results[2]
        self.assertEqual(current_row.sub_title, "Current playback device")
        self.assertEqual([item.text for item in current_row.tails], ["Current"])
        self.assertIn("Press Enter to switch to this playback device", response.results[3].sub_title)
        # The mute row shows the current state and microphone name.
        mute_row = response.results[7]
        self.assertIn("Unmuted", mute_row.sub_title)
        self.assertIn("Headset Microphone", mute_row.sub_title)

    def test_search_filter_is_case_insensitive(self) -> None:
        plugin, _ = self.make_plugin()
        response = self.run_query(plugin, "headphones")
        titles = [result.title for result in response.results]
        self.assertIn("Headphones (USB)", titles)
        self.assertNotIn("Monitor Audio", titles)
        # The subtitle participates in matching: searching "Current playback" finds the current device row.
        response = self.run_query(plugin, "Current playback")
        self.assertEqual([result.title for result in response.results], ["Speakers (Realtek)"])
        # With no matches, show an explanatory row instead of an empty list.
        response = self.run_query(plugin, "nonexistent device")
        self.assertEqual(response.results[0].title, "No matching results")

    def test_command_modes(self) -> None:
        plugin, _ = self.make_plugin()
        response = self.run_query(plugin, "", command="playback")
        titles = [result.title for result in response.results]
        self.assertEqual(titles, ["Switch playback device", "Speakers (Realtek)", "Headphones (USB)", "Monitor Audio"])

        plugin, _ = self.make_plugin()
        response = self.run_query(plugin, "mute")
        self.assertEqual([result.title for result in response.results], ["Toggle microphone mute"])

        plugin, _ = self.make_plugin()
        response = self.run_query(plugin, "", command="help")
        self.assertTrue(any(result.title == "ss playback" for result in response.results))

    def test_help_rows_follow_custom_trigger_keyword(self) -> None:
        plugin, api = self.make_plugin()
        response = self.run_query(plugin, "", command="help", trigger_keyword="sound")
        titles = [result.title for result in response.results]
        self.assertIn("sound", titles)
        self.assertIn("sound playback", titles)
        self.assertIn("sound <keyword>", titles)
        self.assertNotIn("ss playback", titles)
        playback_row = next(result for result in response.results if result.title == "sound playback")
        self.run_action(playback_row)
        self.assertEqual(api.changed_queries[-1], "sound playback")
        keyword_row = next(result for result in response.results if result.title == "sound <keyword>")
        self.run_action(keyword_row)
        self.assertEqual(api.changed_queries[-1], "sound")

        plugin_zh, _ = self.make_plugin("zh_CN")
        response = self.run_query(plugin_zh, "", command="help", trigger_keyword="sound")
        self.assertIn("sound 关键词", [result.title for result in response.results])

    def test_custom_trigger_keyword_in_action_queries(self) -> None:
        # Error "View usage" action uses the actual trigger keyword.
        plugin, api = self.make_plugin()
        plugin.command_override = None
        with mock.patch("src.main.find_cli", return_value=None):
            response = self.run_query(plugin, "", trigger_keyword="sound")
        self.run_action(response.results[0])
        self.assertEqual(api.changed_queries[-1], "sound help")

        # No-results "View all" action uses the actual trigger keyword.
        plugin, api = self.make_plugin()
        response = self.run_query(plugin, "nonexistent device", trigger_keyword="sound")
        self.assertEqual(response.results[0].title, "No matching results")
        self.run_action(response.results[0])
        self.assertEqual(api.changed_queries[-1], "sound")

        # Empty profiles "View all" action uses the actual trigger keyword.
        plugin, api = self.make_plugin()
        response = self.run_query(plugin, "", command="profile", trigger_keyword="sound")
        self.assertEqual(response.results[0].title, "No SoundSwitch profiles")
        self.run_action(response.results[0])
        self.assertEqual(api.changed_queries[-1], "sound")

    def test_empty_trigger_keyword_falls_back_to_default(self) -> None:
        plugin, _ = self.make_plugin()
        response = self.run_query(plugin, "", command="help", trigger_keyword="")
        self.assertIn("ss playback", [result.title for result in response.results])

    def test_profile_command_without_profiles(self) -> None:
        plugin, _ = self.make_plugin()
        response = self.run_query(plugin, "", command="profile")
        self.assertEqual(response.results[0].title, "No SoundSwitch profiles")

    def test_query_uses_cache(self) -> None:
        plugin, _ = self.make_plugin()
        self.run_query(plugin, "")
        first_count = self.call_count()
        self.assertEqual(first_count, 4)
        # Re-querying and filtering within the cache window do not restart the CLI.
        self.run_query(plugin, "headphones")
        self.run_query(plugin, "")
        self.assertEqual(self.call_count(), first_count)

    def test_cli_not_found_error_row(self) -> None:
        plugin, _ = self.make_plugin()
        plugin.command_override = None
        with mock.patch("src.main.find_cli", return_value=None):
            response = self.run_query(plugin, "")
        self.assertEqual(response.results[0].title, "SoundSwitch.CLI.exe not found")
        self.assertIn("plugin settings", response.results[0].sub_title)

    def test_configured_path_missing_error_row(self) -> None:
        plugin, api = self.make_plugin()
        plugin.command_override = None
        api.settings["soundswitch_path"] = str(self.directory / "missing-dir")
        response = self.run_query(plugin, "")
        self.assertEqual(response.results[0].title, "SoundSwitch.CLI.exe not found")

    def test_app_not_running_error_row(self) -> None:
        self.write_state(running=False)
        plugin, _ = self.make_plugin()
        response = self.run_query(plugin, "")
        self.assertEqual(response.results[0].title, "SoundSwitch is not running")
        self.assertIn("Start SoundSwitch", response.results[0].sub_title)

    def test_chinese_locale_rows_and_filtering(self) -> None:
        plugin, _ = self.make_plugin("zh_CN")
        response = self.run_query(plugin, "")
        titles = [result.title for result in response.results]
        self.assertEqual(
            titles,
            [
                "切换播放设备",
                "切换录音设备",
                "Speakers (Realtek)",
                "Headphones (USB)",
                "Monitor Audio",
                "Microphone Array",
                "Headset Microphone",
                "切换麦克风静音",
                "打开 SoundSwitch 设置",
            ],
        )
        self.assertIn("当前：Speakers (Realtek)", response.results[0].sub_title)
        self.assertIn("下一个：Headphones (USB)", response.results[0].sub_title)
        self.assertEqual(response.results[2].sub_title, "当前播放设备")
        self.assertIn("未静音", response.results[7].sub_title)
        # Filtering also works against the localized subtitle.
        response = self.run_query(plugin, "当前播放")
        self.assertEqual([result.title for result in response.results], ["Speakers (Realtek)"])
        self.assertEqual(response.results[0].sub_title, "当前播放设备")

    def test_chinese_locale_error_row(self) -> None:
        self.write_state(running=False)
        plugin, _ = self.make_plugin("zh_CN")
        response = self.run_query(plugin, "")
        self.assertEqual(response.results[0].title, "SoundSwitch 未运行")
        self.assertIn("请先启动 SoundSwitch", response.results[0].sub_title)

    def test_translation_cache_refreshes_on_locale_change(self) -> None:
        plugin, api = self.make_plugin("en_US")
        response = self.run_query(plugin, "")
        self.assertEqual(response.results[0].title, "Switch playback device")
        api.locale = "zh_CN"
        response = self.run_query(plugin, "")
        self.assertEqual(response.results[0].title, "切换播放设备")


class TestActions(PluginTestCase):
    """Tests for switch, mute, profile, and settings actions."""

    def test_switch_to_device_cycles_twice_and_waits(self) -> None:
        plugin, api = self.make_plugin()
        response = self.run_query(plugin, "")
        target_row = next(result for result in response.results if result.title == "Monitor Audio")
        started = time.monotonic()
        self.run_action(target_row)
        elapsed = time.monotonic() - started
        state = self.read_state()
        # Going from Speakers to Monitor Audio takes two cycles: Speakers -> Headphones -> Monitor.
        self.assertEqual(state["switchCount"], 2)
        self.assertEqual(state["currentPlayback"], "Monitor Audio")
        self.assertTrue(any("Switched playback device: Monitor Audio" in toast for toast in api.toasts))
        # Each switch takes effect after about 0.3 seconds, so two steps wait at least about 0.6 seconds;
        # this shows polling really waits for the async switch instead of concluding after one check.
        self.assertGreaterEqual(elapsed, 0.5)
        self.assertGreaterEqual(api.refresh_count, 1)

    def test_switch_to_current_device_does_nothing(self) -> None:
        plugin, api = self.make_plugin()
        response = self.run_query(plugin, "")
        current_row = next(result for result in response.results if result.title == "Speakers (Realtek)")
        self.run_action(current_row)
        self.assertEqual(self.read_state()["switchCount"], 0)
        self.assertTrue(any("Already the current playback device" in toast for toast in api.toasts))

    def test_cycle_action_reports_actual_device(self) -> None:
        plugin, api = self.make_plugin()
        response = self.run_query(plugin, "")
        self.run_action(response.results[0])
        state = self.read_state()
        self.assertEqual(state["switchCount"], 1)
        self.assertEqual(state["currentPlayback"], "Headphones (USB)")
        self.assertTrue(any("Switched playback device: Headphones (USB)" in toast for toast in api.toasts))

    def test_cycle_with_single_device_does_nothing(self) -> None:
        self.write_state(playbackDevices=["Speakers (Realtek)"])
        plugin, api = self.make_plugin()
        response = self.run_query(plugin, "")
        self.run_action(response.results[0])
        self.assertEqual(self.read_state()["switchCount"], 0)
        self.assertTrue(any("Only one playback device" in toast for toast in api.toasts))

    def test_switch_timeout_stops(self) -> None:
        # If a switch never takes effect, the step times out with an error and stops instead of looping forever.
        self.write_state(switchDelay=30.0)
        plugin, api = self.make_plugin()
        plugin.step_timeout_seconds = 0.6
        response = self.run_query(plugin, "")
        target_row = next(result for result in response.results if result.title == "Headphones (USB)")
        self.run_action(target_row)
        self.assertEqual(self.read_state()["switchCount"], 1)
        self.assertTrue(any("Timed out" in toast for toast in api.toasts))

    def test_mute_toggle(self) -> None:
        plugin, api = self.make_plugin()
        response = self.run_query(plugin, "", command="mute")
        self.run_action(response.results[0])
        self.assertTrue(self.read_state()["muted"])
        self.assertTrue(any("Microphone muted" in toast for toast in api.toasts))
        # The action invalidates the cache so the next query fetches fresh data and shows the new state.
        response = self.run_query(plugin, "", command="mute")
        self.assertIn("Muted", response.results[0].sub_title)

    def test_mute_toggle_chinese_locale(self) -> None:
        plugin, api = self.make_plugin("zh_CN")
        response = self.run_query(plugin, "", command="mute")
        self.run_action(response.results[0])
        self.assertTrue(any("麦克风已静音" in toast for toast in api.toasts))

    def test_profiles_shown_and_triggered(self) -> None:
        self.write_state(
            profiles=[
                {
                    "name": "游戏模式",
                    "playbackDevice": "Headphones (USB)",
                    "playbackCommunicationDevice": "",
                    "recordingDevice": "Headset Microphone",
                    "recordingCommunicationDevice": "",
                },
                {
                    "name": "影音模式",
                    "playbackDevice": "Monitor Audio",
                    "playbackCommunicationDevice": "",
                    "recordingDevice": "",
                    "recordingCommunicationDevice": "",
                },
            ],
            activeProfile="影音模式",
        )
        plugin, api = self.make_plugin()
        response = self.run_query(plugin, "")
        profile_rows = [result for result in response.results if result.group == "Profiles"]
        self.assertEqual([result.title for result in profile_rows], ["游戏模式", "影音模式"])
        self.assertIn("Playback: Headphones (USB)", profile_rows[0].sub_title)
        self.assertEqual([item.text for item in profile_rows[1].tails], ["Active"])
        self.run_action(profile_rows[0])
        state = self.read_state()
        self.assertEqual(state["profileTriggered"], ["游戏模式"])
        self.assertEqual(state["currentPlayback"], "Headphones (USB)")
        self.assertTrue(any("Profile triggered: 游戏模式" in toast for toast in api.toasts))

    def test_open_settings_action(self) -> None:
        plugin, _ = self.make_plugin()
        response = self.run_query(plugin, "", command="settings")
        self.assertEqual(response.results[0].title, "Open SoundSwitch settings")
        self.run_action(response.results[0])
        self.assertEqual(self.read_state()["settingsOpened"], 1)


if __name__ == "__main__":
    unittest.main()
