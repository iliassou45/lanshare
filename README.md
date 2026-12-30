# LanShare: send files between your laptops and phones over Wi-Fi

No internet, no account: files go straight from one device to the other.

## Install
| | |
|---|---|
| **Android phone** (Android 11 or newer) | On the phone, open **[LanShare.apk](https://github.com/iliassou45/lanshare/releases/latest/download/LanShare.apk)**. When Android asks, allow your browser to install apps, then tap Install. |
| **Windows laptop** | Download **[LanShare-Portable.zip](https://github.com/iliassou45/lanshare/releases/latest/download/LanShare-Portable.zip)**, unzip it and double-click `Install LanShare.bat`. Python is included. Windows may warn about an unknown publisher: More info > Run anyway. |
| **Mac, Linux, or Windows with Python** | Download `lanshare.py` and run it, see below. |

Open LanShare on both devices, on the same Wi-Fi. After that, both the laptop and the phone app update themselves from this page.

**Had the older phone app?** It had a different internal name, so the new one installs next to it. Uninstall the old one; received files stay in Downloads/LanShare.

## Run it with your own Python (do this on both laptops)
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

## What it can do
- Files and whole folders, with their subfolders.
- **Select, copy, delete** (laptop 1.8.0): on the Files page, tick files (Shift+click for a range, Ctrl+A for all), then Copy puts them on the clipboard to paste anywhere with Ctrl+V, and Delete sends received files to the Recycle Bin. Sent files only leave the list; the originals are never touched.
- **Messages**: a chat with each of your devices (the Messages page on the laptop, the Messages tab on the phone). Send text and links; tap or click a message to copy it, links open in the browser. A message from a trusted device is also put on the clipboard right away, ready to paste. Needs laptop 1.6.0 or phone 1.8.0 on both sides.
- **Share from any phone app**: in Gallery, WhatsApp, Chrome and so on, tap Share, then LanShare, then the device.
- If the Wi-Fi drops, it continues by itself where it stopped. **Cancel** stops a transfer, **Try again** restarts a failed one.
- **History** of sent and received files, with Open and Show in folder. It is kept after a restart.
- Windows: an icon next to the clock and a notification when files arrive. At the bottom of the page you can turn on **Start LanShare when Windows starts** and the right-click **Send to > LanShare** menu (on Windows 11 under "Show more options"). Both are plain shortcuts; nothing is written to the registry.

## If the other laptop doesn't show up
- Both laptops must be on the same Wi-Fi network (not a guest network; guest Wi-Fi often isolates devices).
- Open "Not showing up? Add by IP" and type the other laptop's IP (shown at the top of its LanShare page).
- Ports used: TCP 41817 (transfers) and UDP 41818 (discovery).
- A VPN can block it. Disconnect the VPN, or allow local network (LAN) connections in its settings.

## Options
`--name "Zari's Mac"`  name others see · `--dir PATH` where to save · `--port N` · `--no-browser` · `--send FILE...` opens LanShare with these files ready to send

## How it works
- Discovery: every 2 s each laptop broadcasts a small UDP "hello" on port 41818; peers answer directly.
- Transfer: the file is streamed over a plain TCP/HTTP connection straight to the other laptop's disk in 1 MB chunks. Speed is limited only by your Wi-Fi (on one machine it does ~175 MB/s).
- The control page only answers this laptop (127.0.0.1); other devices can only push files. Uncheck "Accept files" to refuse incoming files. Meant for a trusted home network: there is no encryption or pairing yet.
- Text: `POST /text?from=…&id=…` with `{"text": "…"}` (at most 100,000 characters). Older versions answer 404 (phone) or 403 (laptop), and the sender says to update.
- Continuing: each file gets a random id (`tid`). After a break the sender asks `GET /partial?tid=…` how much arrived and uploads the rest with `offset=…`. An unfinished file is deleted after two days, or at once when the sender cancels (`POST /discard?tid=…`).

## Repository layout
- `lanshare.py`: the laptop app (Python stdlib only, browser UI).
- `LanShare.bat` / `LanShare.vbs`: Windows launchers (console / no console). They expect `lanshare.py` in a `LanShare\` folder next to them. Add `--name "My laptop"` to set the name others see.
- `portable/`: the portable zip's `Install LanShare.bat`, `Start LanShare.bat` and `READ ME FIRST.txt`; the installer (bundles an embedded Python in `python\`, not kept in git).
- `android/`: the Android app (Kotlin, Jetpack Compose), a complete Android Studio project. App id `io.github.iliassou45.lanshare`.
- `tools/release.py`: writes `update.json` and `phone.json`, and builds the portable zip.
- `icon/`: app icon sources (SVG, PNG, ICO).

## The app
Four pages in the sidebar: **Share** (devices, drop zone, a box for text, transfers), **Messages** (one conversation per device), **History** (grouped by day, with filters for received, sent, folders, photos, videos, documents and text) and **Settings** (name, accept files, save folder, theme, Windows options, trusted devices, updates, quit). Search with **Ctrl+K**. The theme follows Windows by default; the sun/moon button or Settings switches light and dark.

## Updates
LanShare checks GitHub for a newer version a minute after it starts and every 6 hours, and the
**Check for updates** button checks right away. When one is found, a banner offers **Update now**:
LanShare downloads the new files, checks their SHA-256 against `update.json`, swaps them in
(the previous copies are kept as `*.old`) and restarts itself on the same port.
If the repo is ever private, an **Update key** button appears: paste a fine-grained GitHub token
with read-only *Contents* access to this repo. It is saved in `settings.json` on that laptop only.

The phone app works the same way with `phone.json`: it downloads the new APK from the GitHub release, checks
its SHA-256 and hands it to Android. Android only accepts it when it is signed with the same key.

## Releasing a change
Laptop:
1. Edit `lanshare.py` and bump `VERSION` at the top.
2. `python tools/release.py "what changed"` (rewrites `update.json`).
3. Commit both files and push to `main`. Every laptop picks it up on its next check.

Phone:
1. Raise `versionCode` and `versionName` in `android/app/build.gradle.kts`.
2. Build the signed APK with `gradlew assembleRelease`. The signing key is not in this repo: `android/keystore.properties` (ignored by git) points to it.
3. `python tools/release.py --phone LanShare.apk "what changed"` (rewrites `phone.json`).
4. Create the GitHub release `v<versionName>` with `LanShare.apk` and `LanShare-Portable.zip`, and only then push `phone.json` to `main`.
