<div align="center">

# 🎧 ShareBuds

**One laptop. Two (or more) pairs of earbuds. Zero passing one earbud back and forth.**

Watch a movie together, vibe to the same playlist, or share a video on Linux -> everyone gets their own earbuds, in sync, at their own volume.

![Linux](https://img.shields.io/badge/Linux-Arch%20%7C%20CachyOS-1793d1?style=flat-square&logo=archlinux&logoColor=white)
![PipeWire](https://img.shields.io/badge/Audio-PipeWire-3b82f6?style=flat-square)
![GTK4](https://img.shields.io/badge/UI-GTK4%20%2F%20libadwaita-4a86cf?style=flat-square)
![Status](https://img.shields.io/badge/Status-Private%20Beta-22c55e?style=flat-square)

</div>

---

## Why I built this

You know that awkward moment when two people want to watch something on one laptop, and someone ends up with the left earbud while the other gets the right?

Yeah, no more of that.

Open **ShareBuds**, tick the earbuds you want, hit **Start Sharing**, and press play. That's it.

---

## A peek inside

| Ready to share | Sharing live + sync delay |
| :---: | :---: |
| ![ShareBuds ready to share](docs/screenshots/sharebuds-dark.png) | ![ShareBuds sharing live](docs/screenshots/sharebuds-sharing.png) |

---

## What it does (the fun stuff)

- **Multi-output audio:** Mix Bluetooth earbuds, wired headphones, USB, or HDMI speakers together at the same time.
- **Individual volume & mute:** One friend likes it loud, the other doesn't? Everyone gets their own slider (plus a Master slider when you just want to shush everything).
- **Live delay sync:** Different earbuds lag differently. Slide the delay (`0-500 ms`) while music is playing until the beats line up.
- **Built-in click calibration:** Plays a steady tick so you can tune two pairs together like a mini DJ.
- **Safe cleanup:** Hit Stop (or close the window) and your normal audio settings come right back. No broken sound left behind.
- **Friendly UI:** Clean solid GTK4/libadwaita window with live codec & battery badges.

---

## Quick start

### Requirements
Linux with **PipeWire**, **WirePlumber**, **BlueZ**, **Python 3.11+**, and **GTK4 / libadwaita** (tested on CachyOS / Arch with Hyprland).

### Run the app
```bash
git clone https://github.com/aotlover9-base-eth/sharebuds.git
cd sharebuds
PYTHONPATH=src python -m sharebuds gui
```

### Or from the terminal
```bash
# See what's connected
PYTHONPATH=src python -m sharebuds list

# Share to two devices
PYTHONPATH=src python -m sharebuds share <DEVICE_ID_1> <DEVICE_ID_2>

# Nudge one pair into sync (0-500 ms)
PYTHONPATH=src python -m sharebuds delay <DEVICE_ID> 40

# Play a steady click to line them up by ear
PYTHONPATH=src python -m sharebuds calibrate

# Bring your normal audio back if anything got interrupted
PYTHONPATH=src python -m sharebuds restore
```

---

## How it feels in practice

1. Connect your earbuds like normal.
2. Open **ShareBuds**.
3. Check the boxes next to the ones you want.
4. Hit **Start Sharing**.
5. If one pair sounds slightly ahead, expand it and bump the **Sync Delay** until both sound like one.

Enjoy your movie night 🍿

---

<div align="center">

Made for sharing good sound without sharing earwax.

</div>
