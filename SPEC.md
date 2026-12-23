# SPEC: ShareBuds, one screen and one sound on many earbuds

## 0. How you (Codex) must work

1. Read this whole file before doing anything.
2. Work in the phases in section 12. Do **one phase**, report, then **stop and wait** for my reply.
3. In Phase 0, create a short `AGENTS.md` (under 80 lines) holding the rules from this section and section 11, so later sessions follow them.
4. I am a beginner in Python. Write readable code and explain each phase in plain English: what you built, why, and how I test it.
5. Your sandbox may block network access, D-Bus, the PipeWire socket or writes outside the project. If a command fails for that reason, ask for approval, or give me the exact command to run and wait for the output. Do not work around the sandbox.
6. You cannot hear audio. Never say sound, sync or Bluetooth behaviour works unless I have confirmed it or command output proves it. Say "untested" otherwise.
7. Do not invent commands, module options, properties or D-Bus methods. Check the installed versions with `--help`, man pages and introspection. If this spec disagrees with them, follow the system and tell me.

## 1. Goal

Several people watch one laptop screen. Each wears their own earbuds or headphones, or uses a speaker. All hear the same audio, at the same time, in sync with the video.

The user opens the app, ticks the devices, presses **Start Sharing**, and plays any video. No terminal needed.

**Out of scope:** streaming video to other screens, Windows/macOS/Android, microphone or voice chat, anything that needs root.

## 2. Target system

- CachyOS (Arch-based); must also work on plain Arch
- GNOME and Hyprland, both on Wayland. Do not depend on a system tray or on GNOME-only services
- PipeWire + WirePlumber + pipewire-pulse, BlueZ
- Python 3, PyGObject, GTK4, libadwaita. Use Gio for D-Bus; avoid extra pip packages

Likely packages (verify names before asking me to install): `python python-gobject gtk4 libadwaita pipewire pipewire-audio pipewire-pulse wireplumber libpulse bluez bluez-utils python-pytest`

## 3. Audio design

```
 mpv / browser / any app
            |
   sharebuds_combined          (default output, combine-stream)
     /        |        \
 delay.A    delay.B    delay.C   (one filter-chain delay per device)
    |          |          |
  Buds A     Buds B     HDMI
```

- The combined sink matches delay nodes by name prefix, so a device can join or leave without reloading the whole graph.
- All PipeWire modules run in **child processes owned by the app** (for example `pipewire -c <generated file>`, modelled on the shipped `filter-chain.conf`). Never edit global config or restart PipeWire.
- Generate config files in `$XDG_RUNTIME_DIR/sharebuds/`.
- **No feedback loops:** a delay node's output must only ever link to its own real device. If that device disappears, it must not fall back to the default sink, which is the combined sink. Set the needed properties and verify with `pw-link -l`.
- Hide the app's own virtual nodes from the device list.

Starting shape for the configs (verify against the installed man pages):

```
# combined sink
{ name = libpipewire-module-combine-stream
  args = {
    combine.mode = sink
    node.name = "sharebuds_combined"
    node.description = "ShareBuds"
    combine.latency-compensate = true
    combine.props = { audio.position = [ FL FR ] }
    stream.rules = [
      { matches = [ { media.class = "Audio/Sink" node.name = "~sharebuds.delay.*" } ]
        actions = { create-stream = { } } }
    ]
  } }

# one per device
{ name = libpipewire-module-filter-chain
  args = {
    node.description = "ShareBuds delay"
    filter.graph = {
      nodes = [
        { type = builtin name = dl label = delay config = { "max-delay" = 1.0 } control = { "Delay (s)" = 0.0 } }
        { type = builtin name = dr label = delay config = { "max-delay" = 1.0 } control = { "Delay (s)" = 0.0 } }
      ]
      inputs  = [ "dl:In"  "dr:In" ]
      outputs = [ "dl:Out" "dr:Out" ]
    }
    capture.props  = { node.name = "sharebuds.delay.<id>" media.class = Audio/Sink audio.position = [ FL FR ] }
    playback.props = { node.name = "sharebuds.out.<id>" target.object = "<real sink>"
                       node.dont-reconnect = true node.passive = true audio.position = [ FL FR ] }
  } }
```

## 4. Behaviour

### 4.1 Start Sharing
1. Check at least two devices are ticked and available.
2. Save the current default output, device volumes and Bluetooth profiles to `~/.local/state/sharebuds/state.json` **before** changing anything.
3. Switch Bluetooth devices to A2DP.
4. Create the delay nodes, then the combined sink. Wait for each to appear, with a timeout.
5. Set the combined sink as default and move streams that are already playing.
6. If any step fails, undo the earlier steps and show which one failed.

States: `Idle -> Starting -> Sharing -> Stopping -> Idle`, plus `Error`. Disable buttons that do not apply.

### 4.2 Stop and recovery
- Stop, window close, Ctrl+C and SIGTERM all restore the saved settings.
- Child processes must not outlive the app, even if it crashes.
- On launch, if a leftover `state.json` exists, restore from it first.
- Only one copy of the app may run.

### 4.3 Devices
- List Bluetooth, wired, USB and HDMI outputs, updating live from signals or `pw-dump --monitor`, not a polling loop.
- For each: name, type, connection state, codec and battery (only if reported).
- Identify Bluetooth devices by MAC address and others by node name.
- Scan, pair, trust, connect, disconnect and forget through BlueZ D-Bus, with a pairing agent for the app's lifetime.
- Never use the HFP/HSP headset profile while sharing.

### 4.4 Sync (the hardest part, prove it early)
- `latency-compensate` is only a starting point. Bluetooth latency reports can be wrong.
- Each device has a manual delay of 0 to 500 ms, changeable while audio plays.
- Test that moving the slider changes what is heard. If automatic compensation cancels the manual delay, turn it off and calculate all delays in the app instead.
- Calibration mode: generate a short click in Python, play it once a second through the combined sink, and let me adjust sliders until the clicks merge.
- Save delays per device.
- Test lip sync in mpv and one browser. If video runs ahead of audio or behind it, find out whether the combined sink reports its latency, and tell me the result.

### 4.5 Volume and groups
- Volume and mute per device, plus master volume.
- A device never used before starts at 40% to protect ears. After that, use its saved volume.
- Save named groups such as "Movie night" and start one in a click.

## 5. Interface

One window, using libadwaita, following the system light/dark setting.

```
+--------------------------------------------+
| ShareBuds                [Scan]  [Menu]    |
| Status: Ready. Pick at least two devices.  |
+--------------------------------------------+
| [x] Buds A      AAC · 80%      vol ----o-- |
|       > Delay: 0 ms  -----o-----           |
| [x] Buds B      SBC            vol ---o--- |
| [ ] HDMI TV                    vol -----o- |
+--------------------------------------------+
| Master ------o----        [Start Sharing]  |
+--------------------------------------------+
```

- Menu: saved groups, calibration, diagnostics, restore audio.
- Friendly empty state when no devices are found.
- Keyboard accessible, with labels on every control.
- Never block the UI thread.

## 6. Command line (for testing)

| Command | Does |
|---|---|
| `sharebuds list` | Show outputs and their IDs |
| `sharebuds share ID ID` | Share in the foreground until Ctrl+C |
| `sharebuds delay ID MS` | Change delay on a running share |
| `sharebuds restore` | Put audio back after a crash |
| `sharebuds doctor` | Check services, versions, adapters and LE Audio support |

The CLI and the window must use the same backend code.

## 7. Project layout

```
sharebuds/
  SPEC.md  AGENTS.md  README.md  pyproject.toml  PKGBUILD
  src/sharebuds/
    __main__.py  cli.py  models.py  controller.py  config.py  recovery.py
    audio/       (graph queries, config generation, processes)
    bluetooth/   (BlueZ D-Bus)
    ui/          (GTK only, no audio logic)
  tests/
  data/          (.desktop file, icon)
```

Settings live in `~/.config/sharebuds/config.json`:

```json
{
  "devices": {"AA:BB:CC:DD:EE:FF": {"delay_ms": 120, "volume": 40}},
  "groups": {"Movie night": ["AA:BB:CC:DD:EE:FF", "alsa_output.example"]}
}
```

## 8. Errors

| Situation | Required behaviour |
|---|---|
| Bluetooth off or blocked | Explain, and offer to turn it on |
| PipeWire not running | Say so and disable sharing |
| One device disconnects | Others keep playing; retry it, then add it back |
| All devices disconnect | Stop sharing and restore audio |
| Pairing fails | Show the BlueZ reason and a retry button |
| A child process exits | Recover once, else stop safely |
| Settings file damaged | Back it up, start with defaults, tell the user |

Error messages say what happened and what to do next. Full details go to a log file.

## 9. Known limits (tell the user, do not hide)

- One Bluetooth adapter may stutter beyond 2 or 3 audio devices. It depends on the chipset and codec. Support extra USB adapters and allow SBC as a fallback.
- Laptop speakers and the headphone jack often share one output and may not play together.
- Perfect sync is not promised. The target is no noticeable echo.

## 10. Testing

- Unit tests with fake backends: state changes, rollback, config generation, delay maths, damaged settings, device removal.
- Use saved `pw-dump` output as test data. Remove MAC addresses and names first.
- Tests must not change my real audio settings.
- After each phase, give me a numbered hardware test: what to do, what I should see or hear, and which command output to paste if it fails.

## 11. Code rules

- Run as a normal user. Never use `sudo` inside the app.
- Pass subprocess arguments as lists. Never use `shell=True`.
- Treat device names as untrusted text: escape them in configs and UI.
- Ask before installing packages or changing system files.
- Type hints, short docstrings, small functions.
- Commit after each phase with a clear message.

## 12. Phases

| Phase | Build | Finished when |
|---|---|---|
| 0 | Inspect my system, write `AGENTS.md`, plan, list risks. No app code | I approve the plan |
| 1 | CLI: `list`, `share`, `restore`, `doctor` | Two devices play together and audio restores after Ctrl+C |
| 2 | Delay nodes and calibration | A slider change is clearly audible and no loop is possible |
| 3 | GTK window | I can share without the terminal |
| 4 | Bluetooth pairing, reconnect, groups | A new pair of buds can be added from the app |
| 5 | Error handling and tests | Every row in section 8 is handled |
| 6 | `PKGBUILD`, desktop file, icon, README | `makepkg -si` installs it and it opens from the menu |
| 7 | Optional Auracast | Only if `doctor` shows broadcast support |

**Auracast (Phase 7):** experimental and off by default. It needs a supported adapter, a suitable kernel, BlueZ and PipeWire with LC3, and compatible earbuds. It must not affect the normal sharing mode.

## 13. Definition of done

- [ ] Two Bluetooth devices and one wired or HDMI output play the same video
- [ ] No noticeable echo after calibration
- [ ] Unplugging one device does not stop the others
- [ ] Quitting or killing the app leaves audio recoverable or already restored
- [ ] Works on both GNOME and Hyprland
- [ ] Tests pass
