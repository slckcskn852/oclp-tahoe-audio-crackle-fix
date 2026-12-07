# oclp-tahoe-audio-crackle-fix (AudioGuard)

A lightweight, zero-`sudo` macOS LaunchAgent (`~0.0%` idle CPU) to prevent and automatically recover from built-in audio crackling, post-sleep audio glitches, and sample-rate resampling issues on Intel Macs running **macOS Tahoe (macOS 26)** via **OpenCore Legacy Patcher (OCLP)** with legacy `AppleHDA.kext`.

## Why This Happens

macOS Tahoe removed native `AppleHDA.kext`, so unsupported Intel Macs (such as the 2017 MacBook Pro `MacBookPro14,2` with a Cirrus Logic CS8409 codec) rely on OCLP's legacy `AppleHDA` root patch. Common crackle triggers on this setup include:

1. **Post-wake `AppleHDAController` resets** — Waking from sleep triggers `AppleHDAController` sound assertions and codec jack-detect transitions that can leave `IOAudioEngine` / `coreaudiod` with a desynced stream pipeline.
2. **Sample-rate mismatches (`44.1 kHz` vs `48 kHz`)** — Built-in Output/Input often default to `44,100 Hz`, while modern video, browser, DisplayPort, and call streams run at `48,000 Hz`, forcing continuous real-time software resampling in `coreaudiod`.
3. **CoreAudio IO overloads (`kAudioDeviceProcessorOverload`)** — Under CPU/interrupt spikes, `coreaudiod` drops IO cycles and can get stuck distorting until the hardware stream is reset.

## What AudioGuard Does

Using native macOS `CoreAudio.framework`, `CoreFoundation`, and `IOKit` bindings via Python `ctypes` (no third-party packages, no `sudo`):

- **Global 48 kHz Sample-Rate Lock** — Keeps Built-in Output and Built-in Input matched at `48,000 Hz` (verified in `IORegistry`), eliminating continuous `48 → 44.1 kHz` software resampling.
- **Post-Wake Pipeline Flush** — Hooks `kIOMessageSystemHasPoweredOn` (after a `1.8s` settle window for `AppleHDAController`), re-attaches CoreAudio listeners, and performs a clean `44.1 → 48 kHz` sample-rate bounce on idle Built-in Output to flush `IOAudioEngine` & `coreaudiod` without needing `sudo killall coreaudiod`.
- **Real-Time Overload Monitoring & Storm Recovery** — Subscribes directly to CoreAudio's native `kAudioDeviceProcessorOverload` callback, logs every dropout with 1-minute load average, `coreaudiod` %CPU, `lowpowermode` state, and top CPU processes, and automatically flushes the hardware stream if an overload storm occurs (`≥ 3` overloads within `15s`, `60s` cooldown).
- **Automatic Low-Latency Bypass** — Automatically enters hands-off mode whenever a DAW (**GarageBand**, **Logic Pro**, **Ableton Live**, **REAPER**, **MainStage**, **Audacity**, etc.) is running, **Hog Mode** is active, or an external **USB audio interface** (e.g., Rocksmith USB Guitar Adapter, USB mics/DACs) is connected or active.

> **Technical note on buffer sizes:** On macOS CoreAudio HAL, `kAudioDevicePropertyBufferFrameSize` (`fsiz`) is per-client-process (the hardware runs at the minimum requested by active audio apps), so a background helper cannot force a larger buffer onto other apps. AudioGuard therefore focuses on what works genuinely system-wide without root privileges.

## Requirements

- macOS with `/usr/bin/python3` (Apple Command Line Tools: `xcode-select --install`)
- No `sudo` / root access required
- No external Python dependencies

## Install

```bash
git clone https://github.com/slckcskn852/oclp-tahoe-audio-crackle-fix.git
cd oclp-tahoe-audio-crackle-fix
./install.sh
```

This installs:
- Helper script: `~/Library/Application Support/AudioGuard/audio_guard.py`
- LaunchAgent: `~/Library/LaunchAgents/com.local.audio-guard.plist`
- State file: `~/Library/Application Support/AudioGuard/state.json`
- Log file: `~/Library/Logs/audio-guard.log`

## Usage & Diagnostics

Check live status, sample rates, bypass state, and wake/overload counters:
```bash
/usr/bin/python3 "$HOME/Library/Application Support/AudioGuard/audio_guard.py" --status
```

Trigger an immediate zero-`sudo` audio pipeline flush (`44.1 → 48 kHz` bounce):
```bash
/usr/bin/python3 "$HOME/Library/Application Support/AudioGuard/audio_guard.py" --flush
```

Watch live wake/overload logs:
```bash
tail -f ~/Library/Logs/audio-guard.log
```

Restore built-in devices back to `44,100 Hz`:
```bash
/usr/bin/python3 "$HOME/Library/Application Support/AudioGuard/audio_guard.py" --reset-defaults
```

## Uninstall

```bash
./uninstall.sh
```

## License

MIT — see [LICENSE](LICENSE).
