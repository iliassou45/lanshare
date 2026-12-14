# LanShare — laptop-to-laptop file sharing over Wi-Fi

One file, no installs beyond Python 3.8+. Works on Windows, macOS and Linux.

## Run it (do this on BOTH laptops)
1. Make sure Python 3 is installed (`python3 --version`; on Windows `py --version`, or get it from python.org).
2. Copy `lanshare.py` to each laptop.
3. Start it:
   - macOS / Linux: `python3 lanshare.py`
   - Windows: `py lanshare.py` (or double-click the file)
4. LanShare opens in its own window (on Windows it uses Edge or Chrome in app mode, with its own taskbar icon; elsewhere a browser tab at http://127.0.0.1:41817). Within ~2 seconds each laptop lists the other under "Devices on this Wi-Fi".
5. Click the other laptop, then drop files or whole folders on the box (or use **Choose a folder**). Files arrive in `~/Downloads/LanShare` on the receiving laptop; a folder arrives as the same folder, with its subfolders.
6. The first time a device sends, you're asked to Accept. Leave **Always accept from this device** ticked and it won't ask again; remove it under **Trusted devices**.

**Windows:** when the firewall asks, allow Python on **Private networks**.
**macOS:** allow incoming connections if prompted.

## If the other laptop doesn't show up
- Both laptops must be on the same Wi-Fi network (not a guest network; guest Wi-Fi often isolates devices).
- Open "Not showing up? Add by IP" and type the other laptop's IP (shown at the top of its LanShare page).
- Ports used: TCP 41817 (transfers) and UDP 41818 (discovery).

## Options
`--name "Zari's Mac"`  name others see · `--dir PATH` where to save · `--port N` · `--no-browser`

## How it works
- Discovery: every 2 s each laptop broadcasts a small UDP "hello" on port 41818; peers answer directly.
- Transfer: the file is streamed over a plain TCP/HTTP connection straight to the other laptop's disk in 1 MB chunks. Speed is limited only by your Wi-Fi (on one machine it does ~175 MB/s).
- The control page only answers this laptop (127.0.0.1); other devices can only push files. Uncheck "Accept files" to refuse incoming files. Meant for a trusted home network: there is no encryption or pairing yet.
- Phones later: the same protocol (UDP hello + `PUT /upload?name=…`) can be spoken by a Flutter phone app.

## Repository layout
- `lanshare.py`: the laptop app (Python stdlib only, browser UI).
- `LanShare.bat` / `LanShare.vbs`: Windows launchers (console / no console). They expect `lanshare.py` in a `LanShare\` folder next to them. Add `--name "My laptop"` to set the name others see.
- `portable/`: the portable zip's `Install LanShare.bat`, `Start LanShare.bat` and `READ ME FIRST.txt`; the installer (bundles an embedded Python in `python\`, not kept in git).
- `android/`: the Android app sources (Kotlin, Jetpack Compose, package `com.example.wifisharinglaptop`): `app/src/main` only, drop into an Android Studio project.
- `icon/`: app icon sources (SVG, PNG, ICO).

## Updates
LanShare checks GitHub for a newer version a minute after it starts and every 6 hours, and the
**Check for updates** button checks right away. When one is found, a banner offers **Update now**:
LanShare downloads the new files, checks their SHA-256 against `update.json`, swaps them in
(the previous copies are kept as `*.old`) and restarts itself on the same port.
If the repo is ever private, an **Update key** button appears: paste a fine-grained GitHub token
with read-only *Contents* access to this repo. It is saved in `settings.json` on that laptop only.

## Releasing a change
1. Edit `lanshare.py` and bump `VERSION` at the top.
2. `python tools/release.py "what changed"` (rewrites `update.json`).
3. Commit both files and push to `main`. Every laptop picks it up on its next check.
