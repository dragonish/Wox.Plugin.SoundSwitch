# SoundSwitch

A [Wox](https://www.woxlauncher.com/) plugin for controlling [SoundSwitch](https://soundswitch.aaflalo.me/) on Windows. Switch playback and recording devices, toggle microphone mute, trigger SoundSwitch profiles, and open SoundSwitch settings directly from Wox.

The plugin uses SoundSwitch's official command-line program, `SoundSwitch.CLI.exe`, to read device state and perform actions. SoundSwitch must be installed and running in the system tray.

## Screenshots

![SoundSwitch plugin results for the ss command](screenshots/screenshot.jpg)

![SoundSwitch plugin help results for the ss help command](screenshots/help.jpg)

## Requirements

- Windows
- Wox `2.0.4` or later
- SoundSwitch installed and running in the system tray
- `SoundSwitch.CLI.exe` available to the plugin. It is auto-detected from `PATH`, Scoop, and common install locations, or you can set its path in the plugin settings.

## Install

```shell
wpm install SoundSwitch
```

## Usage

Trigger the plugin with `ss`:

| Command | Aliases | Description |
| --- | --- | --- |
| `ss` | | Show playback devices, recording devices, microphone mute, and the SoundSwitch settings entry |
| `ss <keyword>` | | Filter devices and profiles by name |
| `ss playback` | `play` | Show playback devices only |
| `ss recording` | `record` | Show recording devices only |
| `ss mute` | `mic` | Toggle microphone mute |
| `ss profile` | `profiles` | List and trigger SoundSwitch profiles (shown only when profiles exist) |
| `ss settings` | | Open SoundSwitch settings |
| `ss help` | | Show usage |

### Actions

- **Cycle devices**: Select "Switch playback device" or "Switch recording device" and press Enter to cycle to the next device in the SoundSwitch cycle list.
- **Switch to a specific device**: Select a device row and press Enter. The official CLI only supports cycling, so the plugin cycles and polls until the target device becomes active. With more than two devices, intermediate devices briefly become the default device.
- **Toggle microphone mute**: Select "Toggle microphone mute" and press Enter. The result subtitle shows the current mute state and microphone name.
- **Trigger profiles**: Select a profile and press Enter to apply it. The active profile is marked in the results.
- **Copy names**: Use the result actions to copy a device name or profile name.

## Settings

| Setting | Description |
| --- | --- |
| Path to SoundSwitch.CLI.exe | Leave empty to auto-detect `PATH`, Scoop, and common install locations. You can enter either the full path to `SoundSwitch.CLI.exe` or the folder containing it. |

## Troubleshooting

- **SoundSwitch is not running**: Start SoundSwitch and keep it running in the system tray, then try again.
- **`SoundSwitch.CLI.exe` not found**: Set the path to `SoundSwitch.CLI.exe` or its folder in the plugin settings.
- **No profiles are shown**: Profiles appear only when SoundSwitch has profiles configured. Switching devices does not require a profile.

## Localization

The plugin interface is available in English (`en_US`) and Simplified Chinese (`zh_CN`).
