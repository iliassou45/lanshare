#!/usr/bin/env python3
"""Write phone.json for a signed phone APK.

Phones read phone.json from main (see android/.../Updater.kt) and update when its versionCode is
higher than theirs. Usage, after building the signed release APK:
  python tools/phone_release.py path/to/LanShare.apk 10400 1.4.0 "what changed" [url]
The default url is the GitHub release asset: .../releases/download/phone-v<versionName>/LanShare.apk
Upload the APK there with exactly that name before pushing phone.json.
"""
import hashlib
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = "iliassou45/lanshare"


def main():
    if len(sys.argv) < 4:
        sys.exit(__doc__)
    apk, code, name = sys.argv[1], int(sys.argv[2]), sys.argv[3]
    notes = sys.argv[4] if len(sys.argv) > 4 else ""
    url = sys.argv[5] if len(sys.argv) > 5 else \
        f"https://github.com/{REPO}/releases/download/phone-v{name}/LanShare.apk"
    data = open(apk, "rb").read()
    info = {"versionCode": code, "versionName": name, "notes": notes, "url": url,
            "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
    with open(os.path.join(ROOT, "phone.json"), "w", encoding="utf-8", newline="\n") as f:
        json.dump(info, f, indent=2)
        f.write("\n")
    print(json.dumps(info, indent=2))


if __name__ == "__main__":
    main()
