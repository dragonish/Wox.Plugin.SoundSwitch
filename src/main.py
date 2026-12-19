"""Wox plugin for controlling SoundSwitch.

The plugin reads data and performs actions through SoundSwitch's official
command-line program, `SoundSwitch.CLI.exe`: every command passes `--json`
and prints machine-readable JSON; on failure it prints `{"error": "..."}`
and exits with code 1. The CLI communicates with the running SoundSwitch
application, so every command fails while the application is not running.

The official CLI's `switch` command only cycles to the next device and
cannot target a named device directly. The plugin's "switch to this device"
action is implemented as "cycle and poll `status` to confirm": it cycles
once per step and polls the current device until it reaches the target.
Switching is asynchronous, and the default device may not have changed when
the command returns, so it must poll to confirm instead of checking status
once and concluding. With more than two devices, intermediate devices
briefly become the default device; this is inherent to this approach.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from wox_plugin import (
    ActionContext,
    ChangeQueryParam,
    Context,
    CopyParams,
    CopyType,
    LogLevel,
    Plugin,
    PluginInitParams,
    PublicAPI,
    Query,
    QueryResponse,
    QueryType,
    RefreshQueryParam,
    Result,
    ResultAction,
    ResultTail,
    ResultTailTextCategory,
    ResultTailType,
    ShowToastMsgOption,
    WoxImage,
    WoxImageType,
    WoxPreview,
    WoxPreviewType,
)

PLUGIN_ICON = "images/app.png"
# Default trigger keyword from plugin.json; used only when the query carries no trigger keyword.
DEFAULT_TRIGGER_KEYWORD = "ss"
CLI_NAME = "SoundSwitch.CLI.exe"
# Timeout for a single CLI call. Wox's Python host is shared by all plugins, so waits must be bounded.
CLI_TIMEOUT_SECONDS = 4.0
# Cache duration for query data. Search filtering uses the cache instead of restarting the CLI for every character.
CACHE_TTL_SECONDS = 3.0
# Polling interval and per-step timeout when switching to a named device.
POLL_INTERVAL_SECONDS = 0.25
STEP_TIMEOUT_SECONDS = 5.0

# Command alias to internal mode mapping. Modes: all, playback, recording, mute, profile, settings, help.
COMMAND_MODES = {
    "playback": "playback",
    "play": "playback",
    "recording": "recording",
    "record": "recording",
    "mute": "mute",
    "mic": "mute",
    "profile": "profile",
    "profiles": "profile",
    "settings": "settings",
    "help": "help",
}

# Device type to status field name, list field name, and i18n label key.
DEVICE_TYPES = {
    "Playback": ("playbackDevice", "playbackDevices", "device_type_playback"),
    "Recording": ("recordingDevice", "recordingDevices", "device_type_recording"),
}

# All translation keys resolved for one plugin operation.
MESSAGE_KEYS = (
    "device_type_playback",
    "device_type_recording",
    "error_cli_start_failed",
    "error_cli_timeout",
    "error_cli_exit_code",
    "error_invalid_response",
    "error_cli_reported",
    "error_cli_not_found",
    "error_configured_path_missing",
    "error_internal",
    "error_title_cli_not_found",
    "error_subtitle_cli_not_found",
    "error_title_not_running",
    "error_subtitle_not_running",
    "error_title_timeout",
    "error_subtitle_timeout",
    "error_title_query_failed",
    "error_preview_raw_message",
    "action_view_usage",
    "action_cycle_device",
    "action_switch_to_device",
    "action_toggle_mute",
    "action_trigger_profile",
    "action_open_settings",
    "action_copy_device_name",
    "action_copy_profile_name",
    "action_try_it",
    "action_view_all",
    "toast_no_cycling_devices",
    "toast_single_cycle_device",
    "toast_switched_device",
    "toast_switch_unconfirmed",
    "toast_already_current_device",
    "toast_device_not_in_cycle",
    "toast_switch_step_timeout",
    "toast_target_not_reached",
    "toast_mic_muted",
    "toast_mic_unmuted",
    "toast_mic_toggled",
    "toast_profile_triggered",
    "help_ss",
    "help_playback",
    "help_recording",
    "help_mute",
    "help_profile",
    "help_settings",
    "help_keyword_title",
    "help_keyword",
    "settings_subtitle",
    "group_switch",
    "group_playback_devices",
    "group_recording_devices",
    "group_microphone",
    "group_profiles",
    "tail_cycle",
    "tail_current",
    "tail_muted",
    "tail_unmuted",
    "tail_active",
    "subtitle_current_next",
    "subtitle_current",
    "subtitle_current_unknown",
    "preview_cycle",
    "preview_unknown",
    "preview_next_unavailable",
    "subtitle_is_current_device",
    "subtitle_device_switch_hint",
    "preview_device_current",
    "preview_device_switch",
    "subtitle_mute_unknown",
    "subtitle_mute_with_device",
    "subtitle_profile_playback",
    "subtitle_profile_recording",
    "subtitle_profile_fallback",
    "no_results_title",
    "no_results_subtitle",
    "profiles_empty_title",
    "profiles_empty_subtitle",
)


class Messages:
    """Resolved translation templates for one plugin operation."""

    def __init__(self, values: dict[str, str]) -> None:
        self._values = values

    def __call__(self, key: str, **params: Any) -> str:
        template = self._values.get(key, key)
        return template.format(**params) if params else template


class SoundSwitchError(Exception):
    """An error that can be shown to the user as a single result row."""

    def __init__(self, key: str, **params: Any) -> None:
        super().__init__(key)
        self.key = key
        self.params = params


def device_label(t: Messages, device_type: str) -> str:
    """Return the localized label for a device type."""
    return t(DEVICE_TYPES[device_type][2])


# ---------------------------------------------------------------------------
# Locating SoundSwitch.CLI.exe
# ---------------------------------------------------------------------------


def _candidate_paths() -> list[Path]:
    """List candidate locations in probe order: PATH, Scoop, and common install folders."""
    candidates: list[Path] = []

    for name in (CLI_NAME, "SoundSwitch.CLI"):
        which = shutil.which(name)
        if which:
            candidates.append(Path(which))

    scoop_roots = [Path.home() / "scoop"]
    scoop_env = os.environ.get("SCOOP", "").strip()
    if scoop_env:
        scoop_roots.insert(0, Path(os.path.expandvars(scoop_env)))
    for scoop_root in scoop_roots:
        candidates.append(scoop_root / "apps" / "soundswitch" / "current" / CLI_NAME)
        candidates.append(scoop_root / "soundswitch" / "current" / CLI_NAME)
        candidates.append(scoop_root / "shims" / CLI_NAME)

    for variable in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        base = os.environ.get(variable, "").strip()
        if not base:
            continue
        candidates.append(Path(base) / "SoundSwitch" / CLI_NAME)
        candidates.append(Path(base) / "Programs" / "SoundSwitch" / CLI_NAME)
    return candidates


def find_cli(configured: str = "") -> str | None:
    """Locate SoundSwitch.CLI.exe.

    The setting takes precedence. It can be the full path to the CLI or the
    folder containing it; when empty, PATH, Scoop, and common install folders
    are probed in order. Returns None when not found without raising.
    """
    configured = configured.strip().strip('"')
    if configured:
        path = Path(os.path.expandvars(os.path.expanduser(configured)))
        if path.is_dir():
            path = path / CLI_NAME
        return str(path) if path.is_file() else None

    seen: set[str] = set()
    for candidate in _candidate_paths():
        key = str(candidate).lower()
        if key in seen:
            continue
        seen.add(key)
        if candidate.is_file():
            return str(candidate)
    return None


# ---------------------------------------------------------------------------
# Invoking the CLI
# ---------------------------------------------------------------------------


async def run_cli(command: list[str], arguments: list[str], timeout: float = CLI_TIMEOUT_SECONDS) -> Any:
    """Start the CLI once and parse its JSON output.

    `command` is the command prefix: the path to `SoundSwitch.CLI.exe` in
    production, or `[sys.executable, fake_cli_script]` in tests. Arguments
    are passed as a list rather than a shell string, so profile names with
    spaces or non-ASCII characters work safely. Waiting is asynchronous and
    must not block Wox's Python host process.
    """
    creationflags = 0
    if sys.platform == "win32":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            *arguments,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=creationflags,
        )
    except OSError as exc:
        raise SoundSwitchError("error_cli_start_failed", error=str(exc)) from exc
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        raise SoundSwitchError("error_cli_timeout") from None

    text = stdout.decode("utf-8-sig", errors="replace").strip()
    try:
        answer = json.loads(text)
    except ValueError:
        detail = text or stderr.decode("utf-8-sig", errors="replace").strip()
        if process.returncode:
            if detail:
                raise SoundSwitchError("error_cli_reported", message=detail) from None
            raise SoundSwitchError("error_cli_exit_code", returncode=process.returncode) from None
        raise SoundSwitchError("error_invalid_response") from None
    if isinstance(answer, dict) and answer.get("error"):
        raise SoundSwitchError("error_cli_reported", message=str(answer["error"]))
    if process.returncode:
        raise SoundSwitchError("error_cli_exit_code", returncode=process.returncode)
    return answer


# ---------------------------------------------------------------------------
# Data snapshot
# ---------------------------------------------------------------------------


def _text(value: Any) -> str:
    """Convert a JSON value to a string safely; non-strings become empty strings."""
    return value if isinstance(value, str) else ""


def _text_list(value: Any) -> list[str]:
    """Convert a JSON value to a string list safely, dropping non-strings and empty strings."""
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item]


@dataclass
class Snapshot:
    """All data from one query; search filtering and result building use it."""

    status: dict[str, Any] = field(default_factory=dict)
    playback_devices: list[str] = field(default_factory=list)
    recording_devices: list[str] = field(default_factory=list)
    # None when reading microphone status fails (for example, no default microphone), without failing the whole query.
    mute: dict[str, Any] | None = None
    # Empty list when no profiles exist; profile rows are omitted entirely in that case.
    profiles: list[dict[str, Any]] = field(default_factory=list)

    def current_device(self, device_type: str) -> str:
        """Return the current default device name for the given type, or an empty string if unknown."""
        status_key = DEVICE_TYPES[device_type][0]
        return _text(self.status.get(status_key))

    def devices(self, device_type: str) -> list[str]:
        """Return the devices that participate in cycling for the given type."""
        return self.playback_devices if device_type == "Playback" else self.recording_devices


def next_device(devices: list[str], current: str) -> str | None:
    """Infer the next device in cycling order, or return None if it cannot be determined.

    Returns None when the current device is not in the cycle list or when the
    list has only one device; the subtitle then shows only the current device.
    """
    if len(devices) < 2 or current not in devices:
        return None
    return devices[(devices.index(current) + 1) % len(devices)]


# ---------------------------------------------------------------------------
# Presentation helpers
# ---------------------------------------------------------------------------


def md_escape(text: str) -> str:
    """Escape pipes and newlines in Markdown previews so tables stay intact."""
    return text.replace("|", "\\|").replace("\n", " ")


def icon(relative: str = PLUGIN_ICON) -> WoxImage:
    """Build an icon from a relative path."""
    return WoxImage(image_type=WoxImageType.RELATIVE, image_data=relative)


def tail(text: str, category: ResultTailTextCategory = ResultTailTextCategory.DEFAULT) -> ResultTail:
    """Build a text marker at the end of a result row."""
    return ResultTail(type=ResultTailType.TEXT, text=text, text_category=category)


def markdown_preview(text: str) -> WoxPreview:
    """Build a Markdown preview."""
    return WoxPreview(preview_type=WoxPreviewType.MARKDOWN, preview_data=text)


def looks_not_running(message: str) -> bool:
    """Check whether an error message looks like the SoundSwitch app is not running.

    The CLI's wording when it fails to communicate with the app varies by
    version, so match several keywords loosely: failed connection, missing
    named pipe, explicitly not running, and so on.
    """
    lowered = message.lower()
    markers = (
        "not running",
        "is soundswitch running",
        "failed to connect",
        "could not connect",
        "connection",
        "pipe",
    )
    return any(marker in lowered for marker in markers)


def friendly_error(t: Messages, error: SoundSwitchError) -> str:
    """Translate a CLI error into a message the user can act on."""
    message = t(error.key, **error.params)
    if looks_not_running(message):
        return t("error_subtitle_not_running")
    return message


# ---------------------------------------------------------------------------
# Query parsing
# ---------------------------------------------------------------------------


def parse_query(command: str, search: str) -> tuple[str, str]:
    """Split a query into (mode, filter text).

    Modes are all, playback, recording, mute, profile, settings, and help.
    Without a command, the first word of the search is treated as a command if
    it is a known command; otherwise the entire search is the filter text.
    """
    command = (command or "").strip().lower()
    search = (search or "").strip()
    if command:
        if command in COMMAND_MODES:
            return COMMAND_MODES[command], search
        return "all", f"{command} {search}".strip()
    if not search:
        return "all", ""
    head, _, rest = search.partition(" ")
    if head.lower() in COMMAND_MODES:
        return COMMAND_MODES[head.lower()], rest.strip()
    return "all", search


# ---------------------------------------------------------------------------
# Main plugin class
# ---------------------------------------------------------------------------


class SoundSwitchPlugin(Plugin):
    """SoundSwitch plugin: switch devices, toggle microphone mute, and trigger profiles."""

    api: PublicAPI

    def __init__(self) -> None:
        self._cache: tuple[float, Snapshot] | None = None
        self._cache_lock = asyncio.Lock()
        # Serialize switch actions so rapid Enter presses do not make two cycles fight each other.
        self._action_lock = asyncio.Lock()
        # Test injection point: command prefix, for example [sys.executable, fake_cli_script].
        self.command_override: list[str] | None = None
        # Polling parameters are instance attributes so tests can shorten the interval to run faster.
        self.poll_interval_seconds = POLL_INTERVAL_SECONDS
        self.step_timeout_seconds = STEP_TIMEOUT_SECONDS
        # Cache resolved translations and refresh them if the Wox locale changes.
        self._messages_cache: Messages | None = None
        self._translation_probe: str | None = None

    async def init(self, ctx: Context, params: PluginInitParams) -> None:
        """Store the host API and subscribe to setting changes."""
        self.api = params.api
        await self.api.on_setting_changed(ctx, self._on_setting_changed)

    async def _on_setting_changed(self, ctx: Context, key: str, value: str) -> None:
        """Drop the cache after the path setting changes so the next query re-probes."""
        if key == "soundswitch_path":
            self._cache = None

    async def _messages(self, ctx: Context) -> Messages:
        """Load all message templates through the Wox translation API, refreshing when the locale changes."""
        probe_key = "device_type_playback"
        try:
            probe = await self.api.get_translation(ctx, probe_key)
        except Exception:  # noqa: BLE001 - fall back to key-based detection when probing fails
            probe = probe_key
        if self._messages_cache is not None and self._translation_probe == probe:
            return self._messages_cache
        raw = await asyncio.gather(
            *(self.api.get_translation(ctx, key) for key in MESSAGE_KEYS),
            return_exceptions=True,
        )
        values = {key: value if isinstance(value, str) and value and value != key else key for key, value in zip(MESSAGE_KEYS, raw)}
        self._messages_cache = Messages(values)
        self._translation_probe = values[probe_key]
        return self._messages_cache

    # -- Settings and command lookup -----------------------------------------

    async def _setting(self, ctx: Context, key: str, default: str = "") -> str:
        """Read one setting, returning the default on failure so the whole query does not fail."""
        try:
            value = await self.api.get_setting(ctx, key)
        except Exception:  # noqa: BLE001 - a failed setting read must not break the query
            return default
        value = (value or "").strip()
        return value if value else default

    async def _command(self, ctx: Context) -> list[str]:
        """Resolve the command prefix to launch, or raise a displayable error if the CLI is missing."""
        if self.command_override:
            return list(self.command_override)
        configured = await self._setting(ctx, "soundswitch_path")
        executable = find_cli(configured)
        if executable is None:
            if configured:
                raise SoundSwitchError("error_configured_path_missing", path=configured)
            raise SoundSwitchError("error_cli_not_found")
        return [executable]

    # -- Data fetching -------------------------------------------------------

    async def _snapshot(self, ctx: Context, force: bool = False) -> Snapshot:
        """Fetch a data snapshot with a roughly 3-second cache and a lock against duplicate fetches.

        Status and the device list are required, and failure fails the whole
        query. Microphone status and the profile list degrade to empty on
        failure so they do not break the query (for example, mute status can
        fail without a default microphone while device switching still works).
        """
        if not force and self._cache and time.monotonic() - self._cache[0] < CACHE_TTL_SECONDS:
            return self._cache[1]
        async with self._cache_lock:
            if not force and self._cache and time.monotonic() - self._cache[0] < CACHE_TTL_SECONDS:
                return self._cache[1]
            command = await self._command(ctx)
            results = await asyncio.gather(
                run_cli(command, ["status", "--json"]),
                run_cli(command, ["devices", "--json"]),
                run_cli(command, ["mute", "--json"]),
                run_cli(command, ["profile", "--list", "--json"]),
                return_exceptions=True,
            )
            status, devices, mute, profiles = results
            if isinstance(status, BaseException):
                if isinstance(status, SoundSwitchError):
                    raise status
                raise SoundSwitchError("error_cli_reported", message=str(status))
            if isinstance(devices, BaseException):
                if isinstance(devices, SoundSwitchError):
                    raise devices
                raise SoundSwitchError("error_cli_reported", message=str(devices))
            if not isinstance(status, dict) or not isinstance(devices, dict):
                raise SoundSwitchError("error_invalid_response")
            snapshot = Snapshot(
                status=status,
                playback_devices=_text_list(devices.get("playbackDevices")),
                recording_devices=_text_list(devices.get("recordingDevices")),
                mute=mute if isinstance(mute, dict) else None,
                profiles=[item for item in profiles if isinstance(item, dict)] if isinstance(profiles, list) else [],
            )
            self._cache = (time.monotonic(), snapshot)
            return snapshot

    def _invalidate(self) -> None:
        """Invalidate the cache after an action so the next query fetches fresh data."""
        self._cache = None

    # -- Feedback helpers ----------------------------------------------------

    async def _toast(self, ctx: Context, message: str) -> None:
        """Show a toast message to the user."""
        await self.api.show_toast_msg(ctx, ShowToastMsgOption(message=message))

    async def _refresh(self, ctx: Context) -> None:
        """Refresh the current query so result rows show the state after the action."""
        try:
            await self.api.refresh_query(ctx, RefreshQueryParam(preserve_selected_index=True))
        except Exception as exc:  # noqa: BLE001 - the toast was already sent; only log refresh failures
            await self.api.log(ctx, LogLevel.WARNING, f"soundswitch plugin refresh failed: {exc!r}")

    def _change_query_action(self, name: str, query_text: str) -> ResultAction:
        """Build an action that changes the query to the given text."""

        async def run(ctx: Context, action_ctx: ActionContext) -> None:
            await self.api.change_query(
                ctx,
                ChangeQueryParam(query_type=QueryType.INPUT, query_text=query_text),
            )

        return ResultAction(name=name, icon=icon("images/search.svg"), prevent_hide_after_action=True, action=run)

    def _copy_action(self, name: str, text: str) -> ResultAction:
        """Build an action that copies the given text."""

        async def run(ctx: Context, action_ctx: ActionContext) -> None:
            await self.api.copy(ctx, CopyParams(type=CopyType.TEXT, text=text))

        return ResultAction(name=name, icon=icon("images/copy.svg"), action=run)

    # -- Action implementations ----------------------------------------------

    async def _wait_for_change(self, command: list[str], device_type: str, previous: str) -> str | None:
        """Poll the current device until it differs from before the switch or the step times out.

        Switching is asynchronous, and the default device may not have changed
        when the command returns, so wait for the state to actually change.
        Returns None if it is still unchanged when the timeout expires.
        """
        status_key = DEVICE_TYPES[device_type][0]
        deadline = time.monotonic() + self.step_timeout_seconds
        while True:
            await asyncio.sleep(self.poll_interval_seconds)
            try:
                status = await run_cli(command, ["status", "--json"])
            except SoundSwitchError:
                status = None
            if isinstance(status, dict):
                current = _text(status.get(status_key))
                if current and current != previous:
                    return current
            if time.monotonic() >= deadline:
                return None

    async def _cycle(self, ctx: Context, device_type: str) -> None:
        """Cycle to the next device, confirm it by polling, and toast the actual device reached."""
        t = await self._messages(ctx)
        label = device_label(t, device_type)
        async with self._action_lock:
            try:
                command = await self._command(ctx)
                snapshot = await self._snapshot(ctx, force=True)
                devices = snapshot.devices(device_type)
                if not devices:
                    await self._toast(ctx, t("toast_no_cycling_devices", label=label))
                    return
                if len(devices) == 1 and snapshot.current_device(device_type) == devices[0]:
                    await self._toast(ctx, t("toast_single_cycle_device", label=label, device=devices[0]))
                    return
                previous = snapshot.current_device(device_type)
                await run_cli(command, ["switch", "--type", device_type, "--json"])
                self._invalidate()
                current = await self._wait_for_change(command, device_type, previous)
                if current:
                    await self._toast(ctx, t("toast_switched_device", label=label, device=current))
                else:
                    await self._toast(ctx, t("toast_switch_unconfirmed", label=label))
            except SoundSwitchError as exc:
                await self._toast(ctx, friendly_error(t, exc))
            await self._refresh(ctx)

    async def _switch_to(self, ctx: Context, device_type: str, target: str) -> None:
        """Switch directly to a named device by cycling and polling until it is reached.

        Cycles at most the length of the device list. If a step times out
        without a change, or the cycle count is exhausted without reaching the
        target, report an error and stop to avoid an infinite loop.
        """
        t = await self._messages(ctx)
        label = device_label(t, device_type)
        async with self._action_lock:
            try:
                command = await self._command(ctx)
                snapshot = await self._snapshot(ctx, force=True)
                previous = snapshot.current_device(device_type)
                if previous == target:
                    await self._toast(ctx, t("toast_already_current_device", label=label, device=target))
                    return
                devices = snapshot.devices(device_type)
                if target not in devices:
                    await self._toast(ctx, t("toast_device_not_in_cycle", label=label, device=target))
                    return
                for _ in range(len(devices)):
                    await run_cli(command, ["switch", "--type", device_type, "--json"])
                    self._invalidate()
                    current = await self._wait_for_change(command, device_type, previous)
                    if current is None:
                        await self._toast(ctx, t("toast_switch_step_timeout", label=label))
                        await self._refresh(ctx)
                        return
                    if current == target:
                        await self._toast(ctx, t("toast_switched_device", label=label, device=target))
                        await self._refresh(ctx)
                        return
                    previous = current
                await self._toast(ctx, t("toast_target_not_reached", label=label, device=target))
            except SoundSwitchError as exc:
                await self._toast(ctx, friendly_error(t, exc))
            await self._refresh(ctx)

    async def _toggle_mute(self, ctx: Context) -> None:
        """Toggle microphone mute and toast the new state from the response."""
        t = await self._messages(ctx)
        async with self._action_lock:
            try:
                command = await self._command(ctx)
                answer = await run_cli(command, ["mute", "--toggle", "--json"])
                self._invalidate()
                if isinstance(answer, dict) and answer.get("deviceName"):
                    device = _text(answer.get("deviceName"))
                    key = "toast_mic_muted" if answer.get("isMuted") else "toast_mic_unmuted"
                    await self._toast(ctx, t(key, device=device))
                else:
                    await self._toast(ctx, t("toast_mic_toggled"))
            except SoundSwitchError as exc:
                await self._toast(ctx, friendly_error(t, exc))
            await self._refresh(ctx)

    async def _trigger_profile(self, ctx: Context, name: str) -> None:
        """Trigger a SoundSwitch profile."""
        t = await self._messages(ctx)
        async with self._action_lock:
            try:
                command = await self._command(ctx)
                await run_cli(command, ["profile", "--name", name, "--json"])
                self._invalidate()
                await self._toast(ctx, t("toast_profile_triggered", name=name))
            except SoundSwitchError as exc:
                await self._toast(ctx, friendly_error(t, exc))
            await self._refresh(ctx)

    async def _open_settings(self, ctx: Context) -> None:
        """Open the SoundSwitch settings window."""
        t = await self._messages(ctx)
        try:
            command = await self._command(ctx)
            await run_cli(command, ["settings", "--json"])
        except SoundSwitchError as exc:
            await self._toast(ctx, friendly_error(t, exc))

    # -- Action builders -----------------------------------------------------

    def _cycle_action(self, t: Messages, device_type: str) -> ResultAction:
        """Build the cycle-switch action."""
        label = device_label(t, device_type)

        async def run(ctx: Context, action_ctx: ActionContext) -> None:
            await self._cycle(ctx, device_type)

        return ResultAction(
            name=t("action_cycle_device", label=label),
            icon=icon("images/execute.svg"),
            is_default=True,
            prevent_hide_after_action=True,
            action=run,
        )

    def _switch_to_action(self, t: Messages, device_type: str, target: str, is_current: bool) -> ResultAction:
        """Build the switch-to-named-device action; the current device only shows a toast."""
        label = device_label(t, device_type)

        async def run(ctx: Context, action_ctx: ActionContext) -> None:
            if is_current:
                messages = await self._messages(ctx)
                await self._toast(
                    ctx,
                    messages(
                        "toast_already_current_device",
                        label=device_label(messages, device_type),
                        device=target,
                    ),
                )
                return
            await self._switch_to(ctx, device_type, target)

        return ResultAction(
            name=t("action_switch_to_device", label=label),
            icon=icon("images/execute.svg"),
            is_default=True,
            prevent_hide_after_action=True,
            context_data={"device_type": device_type, "device": target},
            action=run,
        )

    def _mute_action(self, t: Messages) -> ResultAction:
        """Build the microphone mute toggle action."""

        async def run(ctx: Context, action_ctx: ActionContext) -> None:
            await self._toggle_mute(ctx)

        return ResultAction(
            name=t("action_toggle_mute"),
            icon=icon("images/execute.svg"),
            is_default=True,
            prevent_hide_after_action=True,
            action=run,
        )

    def _profile_action(self, t: Messages, name: str) -> ResultAction:
        """Build the trigger-profile action."""

        async def run(ctx: Context, action_ctx: ActionContext) -> None:
            await self._trigger_profile(ctx, name)

        return ResultAction(
            name=t("action_trigger_profile"),
            icon=icon("images/execute.svg"),
            is_default=True,
            prevent_hide_after_action=True,
            context_data={"profile": name},
            action=run,
        )

    def _settings_action(self, t: Messages) -> ResultAction:
        """Build the open-settings action."""

        async def run(ctx: Context, action_ctx: ActionContext) -> None:
            await self._open_settings(ctx)

        return ResultAction(name=t("action_open_settings"), icon=icon("images/settings.svg"), is_default=True, action=run)

    # -- Query entry point ---------------------------------------------------

    async def query(self, ctx: Context, query: Query) -> QueryResponse:
        """Query entry point: assemble rows by mode and turn any failure into an error row."""
        mode, argument = parse_query(query.command, query.search)
        trigger = (query.trigger_keyword or "").strip() or DEFAULT_TRIGGER_KEYWORD
        try:
            t = await self._messages(ctx)
            if mode == "help":
                results = self._help_results(t, trigger)
            elif mode == "settings":
                await self._command(ctx)
                results = [self._settings_result(t, score=1000)]
            else:
                snapshot = await self._snapshot(ctx)
                results = self._results(t, snapshot, mode, argument, trigger)
        except SoundSwitchError as exc:
            t = await self._messages(ctx)
            results = self._error_results(t, exc, trigger)
        except Exception as exc:  # noqa: BLE001 - never leave the user with an empty list
            await self.api.log(ctx, LogLevel.ERROR, f"soundswitch plugin query failed: {exc!r}")
            t = await self._messages(ctx)
            results = self._error_results(t, SoundSwitchError("error_internal", error=str(exc)), trigger)
        return QueryResponse(results=results)

    def _error_results(self, t: Messages, error: SoundSwitchError, trigger: str) -> list[Result]:
        """Turn an error into one result row with actionable guidance."""
        message = t(error.key, **error.params)
        if error.key in ("error_cli_not_found", "error_configured_path_missing"):
            title, subtitle = t("error_title_cli_not_found"), t("error_subtitle_cli_not_found")
        elif error.key == "error_cli_timeout":
            title, subtitle = t("error_title_timeout"), t("error_subtitle_timeout")
        elif looks_not_running(message):
            title, subtitle = t("error_title_not_running"), t("error_subtitle_not_running")
        else:
            title, subtitle = t("error_title_query_failed"), message
        return [
            Result(
                title=title,
                sub_title=subtitle,
                icon=icon(),
                score=1000,
                preview=markdown_preview(
                    f"**{md_escape(title)}**\n\n{md_escape(subtitle)}\n\n" + t("error_preview_raw_message", message=md_escape(message))
                ),
                actions=[self._change_query_action(t("action_view_usage"), f"{trigger} help")],
            )
        ]

    def _help_results(self, t: Messages, trigger: str) -> list[Result]:
        """Usage rows; pressing Enter on a row jumps to the corresponding query."""
        rows = (
            (trigger, t("help_ss"), trigger),
            (f"{trigger} playback", t("help_playback"), f"{trigger} playback"),
            (f"{trigger} recording", t("help_recording"), f"{trigger} recording"),
            (f"{trigger} mute", t("help_mute"), f"{trigger} mute"),
            (f"{trigger} profile", t("help_profile"), f"{trigger} profile"),
            (f"{trigger} settings", t("help_settings"), f"{trigger} settings"),
            (t("help_keyword_title", trigger=trigger), t("help_keyword"), trigger),
        )
        results: list[Result] = []
        for index, (command, description, example) in enumerate(rows):
            results.append(
                Result(
                    title=command,
                    sub_title=description,
                    icon=icon(),
                    score=1000 - index,
                    actions=[self._change_query_action(t("action_try_it"), example)],
                )
            )
        return results

    # -- Result assembly -----------------------------------------------------

    def _settings_result(self, t: Messages, score: int) -> Result:
        """Result row that opens SoundSwitch settings."""
        return Result(
            title=t("action_open_settings"),
            sub_title=t("settings_subtitle"),
            icon=icon("images/settings.svg"),
            score=score,
            group="SoundSwitch",
            group_score=100,
            actions=[self._settings_action(t)],
        )

    def _cycle_result(self, t: Messages, snapshot: Snapshot, device_type: str, score: int) -> Result:
        """Cycle-switch row; the subtitle shows the current device and the inferred next device."""
        label = device_label(t, device_type)
        current = snapshot.current_device(device_type)
        upcoming = next_device(snapshot.devices(device_type), current)
        if current and upcoming:
            subtitle = t("subtitle_current_next", current=current, upcoming=upcoming)
        elif current:
            subtitle = t("subtitle_current", current=current)
        else:
            subtitle = t("subtitle_current_unknown", label=label)
        preview = t(
            "preview_cycle",
            label=label,
            current=md_escape(current) if current else t("preview_unknown"),
            next=md_escape(upcoming) if upcoming else t("preview_next_unavailable"),
        )
        return Result(
            title=t("action_cycle_device", label=label),
            sub_title=subtitle,
            icon=icon(),
            score=score,
            group=t("group_switch"),
            group_score=600,
            tails=[tail(t("tail_cycle"))],
            preview=markdown_preview(preview),
            actions=[self._cycle_action(t, device_type)],
        )

    def _device_result(self, t: Messages, snapshot: Snapshot, device_type: str, device: str, score: int) -> Result:
        """One row per device; the current device is marked explicitly."""
        label = device_label(t, device_type)
        is_current = device == snapshot.current_device(device_type)
        subtitle = t("subtitle_is_current_device", label=label) if is_current else t("subtitle_device_switch_hint", label=label)
        group_key = "group_playback_devices" if device_type == "Playback" else "group_recording_devices"
        preview = t(
            "preview_device_current" if is_current else "preview_device_switch",
            device=md_escape(device),
            label=label,
        )
        return Result(
            title=device,
            sub_title=subtitle,
            icon=icon(),
            score=score,
            group=t(group_key),
            group_score=500 if device_type == "Playback" else 400,
            tails=[tail(t("tail_current"), ResultTailTextCategory.SUCCESS)] if is_current else [],
            preview=markdown_preview(preview),
            actions=[
                self._switch_to_action(t, device_type, device, is_current),
                self._copy_action(t("action_copy_device_name"), device),
            ],
        )

    def _mute_result(self, t: Messages, snapshot: Snapshot, score: int) -> Result:
        """Microphone mute toggle row; the subtitle shows the current state."""
        if snapshot.mute is None:
            subtitle = t("subtitle_mute_unknown")
            tails: list[ResultTail] = []
        else:
            device = _text(snapshot.mute.get("deviceName"))
            is_muted = bool(snapshot.mute.get("isMuted"))
            state = t("tail_muted" if is_muted else "tail_unmuted")
            subtitle = t("subtitle_mute_with_device", state=state, device=device) if device else state
            tails = [tail(state, ResultTailTextCategory.WARNING if is_muted else ResultTailTextCategory.SUCCESS)]
        return Result(
            title=t("action_toggle_mute"),
            sub_title=subtitle,
            icon=icon(),
            score=score,
            group=t("group_microphone"),
            group_score=300,
            tails=tails,
            actions=[self._mute_action(t)],
        )

    def _profile_result(self, t: Messages, snapshot: Snapshot, profile: dict[str, Any], score: int) -> Result:
        """One row per profile; the active profile is marked."""
        name = _text(profile.get("name"))
        playback = _text(profile.get("playbackDevice"))
        recording = _text(profile.get("recordingDevice"))
        parts = [
            part
            for part in (
                t("subtitle_profile_playback", device=playback) if playback else "",
                t("subtitle_profile_recording", device=recording) if recording else "",
            )
            if part
        ]
        is_active = bool(name) and name == _text(snapshot.status.get("activeProfile"))
        return Result(
            title=name,
            sub_title=" · ".join(parts) if parts else t("subtitle_profile_fallback"),
            icon=icon(),
            score=score,
            group=t("group_profiles"),
            group_score=200,
            tails=[tail(t("tail_active"), ResultTailTextCategory.SUCCESS)] if is_active else [],
            actions=[self._profile_action(t, name), self._copy_action(t("action_copy_profile_name"), name)],
        )

    def _results(self, t: Messages, snapshot: Snapshot, mode: str, argument: str, trigger: str) -> list[Result]:
        """Assemble result rows by mode, then filter by a case-insensitive substring."""
        results: list[Result] = []
        score = 1000

        def add(result: Result) -> None:
            nonlocal score
            result.score = score
            score -= 1
            results.append(result)

        if mode in ("all", "playback"):
            add(self._cycle_result(t, snapshot, "Playback", score))
        if mode in ("all", "recording"):
            add(self._cycle_result(t, snapshot, "Recording", score))
        if mode in ("all", "playback"):
            for device in snapshot.playback_devices:
                add(self._device_result(t, snapshot, "Playback", device, score))
        if mode in ("all", "recording"):
            for device in snapshot.recording_devices:
                add(self._device_result(t, snapshot, "Recording", device, score))
        if mode in ("all", "mute"):
            add(self._mute_result(t, snapshot, score))
        if mode in ("all", "profile"):
            # When there are no profiles, omit profile rows entirely and do not prompt to create one;
            # only mention that there are no profiles when the user explicitly enters the profile command.
            if snapshot.profiles:
                for profile in snapshot.profiles:
                    add(self._profile_result(t, snapshot, profile, score))
            elif mode == "profile":
                add(
                    Result(
                        title=t("profiles_empty_title"),
                        sub_title=t("profiles_empty_subtitle"),
                        icon=icon(),
                        score=score,
                        group=t("group_profiles"),
                        group_score=200,
                        actions=[self._change_query_action(t("action_view_all"), trigger)],
                    )
                )
        if mode == "all":
            add(self._settings_result(t, score))

        needle = argument.strip().lower()
        if needle:
            results = [result for result in results if needle in result.title.lower() or needle in (result.sub_title or "").lower()]
            if not results:
                results = [
                    Result(
                        title=t("no_results_title"),
                        sub_title=t("no_results_subtitle", query=argument.strip()),
                        icon=icon(),
                        score=1000,
                        actions=[self._change_query_action(t("action_view_all"), trigger)],
                    )
                ]
        return results


plugin = SoundSwitchPlugin()
