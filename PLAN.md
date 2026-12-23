# ShareBuds Phase 0

## System inspection

| Component | Installed / observed |
| --- | --- |
| OS and kernel | CachyOS rolling, 6.18.68-1-cachyos-lts |
| Desktop | Hyprland 0.57.2, current session reports Wayland; GNOME Shell 51.2 also installed |
| Python | 3.14.10 |
| PyGObject, GTK4, libadwaita | 3.58.2, 4.24.2, 1.10.0; Python imports verified |
| PipeWire, pipewire-audio, pipewire-pulse | 1.6.12 |
| WirePlumber | 0.5.21 |
| libpulse | 17.0+r134 |
| BlueZ and bluez-utils | 5.88 |
| Bluetooth hardware | One visible `hci0`, Intel Wireless-AC 3165, `btusb` driver |
| LC3 | liblc3 and PipeWire's BlueZ LC3 codec library installed |
| Testing | `python -m pytest --version` works (8.4.2, user site) |
| Packaging | Git, makepkg, base-devel, python-setuptools, python-wheel present; python-build and python-installer absent |

The runtime package names in SPEC.md were checked against the local Arch package database. All required runtime packages are installed. No package installation is needed before Phase 1. The distribution package `python-pytest` is absent, but pytest works in the current Python environment. Packaging tools can be addressed in Phase 6 with permission.

Live PipeWire and PulseAudio commands (`pw-dump`, `wpctl status`, `pactl info`) and BlueZ system D-Bus queries were denied or unable to connect in the sandbox. The desktop display was also unavailable despite successful GTK imports. The user subsequently confirmed PipeWire and its PulseAudio server are running, with only `auto_null` (Dummy Output) available and the Bluetooth adapter powered off. GUI behavior, playback on real output nodes and Auracast support remain untested. No real audio settings, packages or system files were changed by development or testing.

## Implementation plan

### Phase 1 — Command-line sharing and recovery

1. Build Python models, configuration/state storage, an audio backend and a controller that the future GTK interface can reuse. Implement `list`, `share`, `restore` and `doctor` in the CLI.
2. Discover real output nodes through `pw-dump` and PulseAudio JSON queries. Stable device identifiers use Bluetooth MAC addresses and other devices' node names. Filter ShareBuds virtual nodes from discovery.
3. Use an exclusive user-runtime lock to prevent simultaneous sharing sessions. Save the effective default sink, configured default selection, volumes, mute states, card profiles, relevant WirePlumber setting and active stream routing in an atomic recovery file before any audio changes. Recover an interrupted session before starting a fresh one. Inspect configured default metadata using `pw-dump`; restore via the installed `pw-metadata` interface when the selection was automatic or names an unavailable sink.
4. Switch selected Bluetooth cards to an available A2DP profile. Temporarily disable automatic headset profile switching using the locally documented `wpctl settings bluetooth.autoswitch-to-headset-profile false`. Preserve and restore the prior setting. Rediscover sinks because a profile change may recreate them.
5. Start a child PipeWire instance with a generated combine-stream config in `$XDG_RUNTIME_DIR/sharebuds/`, targeting only the selected real sinks in this first phase. Set a previously unseen device's volume to 40% and reuse saved volumes for known devices. Wait for the combined sink and verify the links to all selected targets before setting it as default. Redirect existing playback streams, excluding ShareBuds internal streams. The final per-device delay topology arrives in Phase 2.
6. Implement transactional rollback, graceful shutdown and crash recovery. Child processes will die with the owning application using Linux parent-death signaling, set in a small child launcher before it executes PipeWire, with a parent identity check to cover the launch race. Recovery must be repeatable and retain the journal until restoration succeeds. Only modify the app's generated files and owned processes.
7. Verify `list`, `doctor` and fake-backend rollback tests. Hardware acceptance is sound from two selected devices, followed by restoration of normal audio on Ctrl+C. Check a forced termination and subsequent `restore` as well.

### Phase 2 — Synchronization and calibration

- Add a stereo delay filter per device. Route the combined sink to these filters using the anchored name pattern `~^sharebuds[.]delay[.].*$`. Verify each filter's playback links point to its intended physical sink before sharing.
- The installed filter-chain documentation confirms the `delay` builtin, `max-delay`, input/output ports `In` and `Out`, and the `Delay (s)` control. The stereo `Props` payload was verified offline with the installed SPA JSON-to-pod library. Live updates first enumerate the actual filter controls with `pw-cli enum-params ID Props`, write both channel values together, and read them back before saving the new delay.
- Add 0–500 ms manual delay control through the CLI/backend and save calibration per device. The foreground sharing session owns a private Unix socket so a second CLI can adjust the filters without restarting them. Play a generated calibration click once per second with `pw-cat --playback --target=sharebuds_combined`. Test automatic latency compensation against manual adjustment and disable it if it cancels the adjustment. Test mpv and a browser for lip sync and inspect `pw-link -t`, `pactl list sinks`, and node latency parameters.
- On each delay output, set `target.object` to the exact physical node name, `node.dont-fallback = true`, `node.dont-move = true`, `node.dont-reconnect = true`, `node.passive = true` and `state.restore-target = false`. Installed WirePlumber scripts confirm that the first two `dont-*` properties prevent fallback and metadata redirection, and that target restoration can be disabled for owned streams. Recreate a branch when a target returns because `dont-reconnect` can destroy its stream when the target disappears. Verify the real links with `pw-link -l`.

### Phase 3 — Desktop interface

- Build the single libadwaita window with accessible device selection, start/stop status, delay and volume controls, and system light/dark styling. Keep audio operations off the GTK main thread and share the backend with the CLI. Process `pw-dump --monitor --no-colors` as a sequence of JSON arrays, updating nodes by object ID. Validate keyboard navigation and both Wayland desktops.

### Phase 4 — Bluetooth and groups

- Use Gio D-Bus ObjectManager and property-change signals for BlueZ device discovery and connection state. Use the documented Adapter1 and Device1 methods for scan, pair, trust, connect, disconnect and forget; implement a lifetime Agent1 with asynchronous PIN/passkey and confirmation prompts. Register an app-specific agent and retain adapter/object-path information for multi-adapter setups.
- Handle device loss and return without interrupting other devices. Stop and restore when the final device disappears. Implement per-device volume/mute, master volume, saved device preferences and named groups. Start previously unseen devices at 40% volume. Show battery and codec only when reported.

### Phase 5 — Error handling and automated tests

- Complete every failure case in SPEC.md §8, including one attempted child restart, damaged-settings backups, recovery from partially completed operations and actionable diagnostics.
- Test with fake backends and anonymized graph fixtures. Cover state transitions, rollbacks, config generation, delay calculations and removal/reconnection. Tests will leave real audio settings untouched.

### Phase 6 — Installation

- Add PKGBUILD, desktop entry, icon and beginner-friendly README. Validate build dependencies against the installed Arch package database and ask before package installation. Test `makepkg -si` and launching from the desktop menu after authorization.

### Phase 7 — Optional Auracast

- Proceed only when `doctor` establishes broadcast support in the real controller, kernel, BlueZ and PipeWire configuration. Keep the feature off by default and independent of ordinary sharing. LC3 availability alone does not establish broadcast support.

## Verified local interfaces

- Installed PipeWire man pages `libpipewire-module-combine-stream(7)` and `libpipewire-module-filter-chain(7)` document combine-stream rules, automatic latency compensation and the delay controls. `/usr/share/pipewire/filter-chain.conf` supplies the process config structure and supporting modules.
- `pactl --format=json list sinks`, `pactl --format=json list sink-inputs` and `pactl --format=json list cards` are supported, as are `get-default-sink`, `set-default-sink` and `move-sink-input`.
- `wpctl settings`, `wpctl get-profile DEVICE_ID` and `wpctl set-profile ID INDEX` are available. `wpctl --version` is unavailable in this installed version, so use `pacman -Q wireplumber`.
- Installed BlueZ man pages document Adapter1 `StartDiscovery`, `StopDiscovery`, `SetDiscoveryFilter`, `RemoveDevice`; Device1 `Pair`, `Connect`, `Disconnect`, `ConnectProfile`, `CancelPairing`; optional Battery1 `Percentage`; and AgentManager1 `RegisterAgent`, `UnregisterAgent`. Live introspection is still pending.

## Risks and verification

| Risk | Planned mitigation |
| --- | --- |
| Redirecting a detached delay branch to the combined default sink could create a feedback loop. | Use exact targets and disable fallback, reconnection and metadata movement. Validate graph links on startup and after device changes. |
| Bluetooth profile changes recreate audio nodes or trigger HFP/HSP while sharing. | Save state, temporarily disable headset auto-switching, select A2DP, rediscover nodes and restore settings when stopping. |
| A crash or partial startup leaves the combined output selected. | Atomic recovery journal, runtime lock, owned child processes and repeatable restoration before any fresh sharing session. |
| One adapter may stutter beyond two or three devices. | Test increasing device counts, offer SBC where supported and support extra USB adapters. |
| Bluetooth latency reports can be inaccurate. | Test audible delay adjustments, calibrate manually and measure lip sync with mpv and a browser. Perfect synchronization is uncertain. |
| The headphone jack and speakers may share a physical output. | Present actual distinct sinks and validate the laptop's available outputs. |
| Live graph and D-Bus access were blocked in the sandbox. | Obtain read-only command output from the user, validate assumptions on the real desktop, and keep hardware behavior marked untested. |
| Auracast hardware/firmware compatibility is uncertain. | Gate Phase 7 on verified broadcast capability in `doctor`. |

## Phase 0 desktop checks

Run these in your ordinary desktop terminal. These are read-only checks. You can redact identifying device names, MAC addresses and serial numbers from output before sharing it.

1. Confirm the audio system is active and see the output list. `wpctl status` and `pactl info` should show working PipeWire/WirePlumber and pipewire-pulse. `pactl list short sinks` should list available physical outputs. `pw-link -l` should list current graph links.

   ```bash
   systemctl --user is-active pipewire pipewire-pulse wireplumber
   wpctl status
   pactl info
   pactl list short sinks
   pw-link -l
   ```

2. Confirm BlueZ and Bluetooth status. Expect the Bluetooth service to be active and the adapter listed. A missing or blocked adapter will be addressed before Bluetooth sharing.

   ```bash
   systemctl is-active bluetooth.service
   bluetoothctl list
   bluetoothctl show
   rfkill list bluetooth
   busctl --system introspect org.bluez /org/bluez/hci0 org.bluez.Media1
   ```

3. Confirm the Python GTK display is available on your desktop. Expect `True True`.

   ```bash
   python -c 'import gi; gi.require_version("Gtk", "4.0"); from gi.repository import Gtk, Gdk; print(Gtk.init_check(), Gdk.Display.get_default() is not None)'
   ```

4. Optionally inspect Bluetooth management capabilities now. These may require permissions depending on the system. If denied, skip until Phase 7.

   ```bash
   bluetoothctl mgmt.info
   bluetoothctl mgmt.expinfo
   ```

Paste the output, including errors, and approve the plan to begin Phase 1. No audio playback or synchronization tests have been performed in Phase 0.

## Implementation status

- Phase 1: the user confirmed sharing with two Bluetooth outputs and restoring audio. Bluetooth card matching was corrected after testing actual device discovery.
- Phase 2: delay and combine configurations pass the installed PipeWire config parser; live delay updates, calibration and routing safeguards are implemented. The user confirmed Phase 2 works. Detailed graph-link output and separate mpv/browser lip-sync results have not been provided. Two real Unix socket tests must run in the user's desktop because the sandbox denies the bind operation; fake protocol and audio tests pass.
- Phase 3: native libadwaita window, asynchronous controls, device-monitor events, calibration, diagnostics and restoration are implemented. GTK/PyGObject imports and fake backend/service tests pass. Actual desktop window and controls await the user's hardware test; Bluetooth pairing and groups follow in Phase 4.
