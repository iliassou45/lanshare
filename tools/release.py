#!/usr/bin/env python3
"""Write the files that LanShare reads to find updates. Standard library only.

Laptops:  python tools/release.py "what changed"
          update.json, from lanshare.py (bump VERSION first). Commit both together and push to main.
Phones:   python tools/release.py --phone LanShare.apk "what changed"
          phone.json, from the signed APK and android/app/build.gradle.kts (bump versionCode and
          versionName first). Upload the APK to the GitHub release v<versionName> as LanShare.apk BEFORE
          pushing phone.json, or phones are offered a file that isn't there yet.
Zip:      python tools/release.py --portable PYTHON_DIR OUT.zip
          the ready-to-install folder for laptops without Python. PYTHON_DIR is the unpacked
          "Windows embeddable package" from python.org.
"""
import hashlib
import json
import os
import re
import sys
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = "https://github.com/iliassou45/lanshare"
# name on the laptop -> path in the repo
FILES = {"lanshare.py": "lanshare.py", "lanshare.ico": "icon/lanshare.ico"}


def read(path):
    with open(os.path.join(ROOT, path), "rb") as f:
        return f.read()


def find(pattern, text):
    return re.search(pattern, text, re.M).group(1)


def write(name, data, key):
    """Keep the old notes when the version is the same and no new ones are given."""
    out = os.path.join(ROOT, name)
    if not data["notes"] and os.path.exists(out):
        with open(out, encoding="utf-8") as f:
            old = json.load(f)
        data["notes"] = old.get("notes", "") if old.get(key) == data[key] else ""
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    print(f"{name} -> {data[key]}")


def laptop(notes=""):
    files = {}
    for name, path in FILES.items():
        data = read(path)
        files[name] = {"path": path, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
    version = find(r'^VERSION = "([^"]+)"', read("lanshare.py").decode("utf-8"))
    write("update.json", {"version": version, "notes": notes, "files": files}, "version")


def phone(apk, notes=""):
    with open(apk, "rb") as f:
        data = f.read()
    gradle = read("android/app/build.gradle.kts").decode("utf-8")
    name = find(r'versionName = "([^"]+)"', gradle)
    write("phone.json", {"versionCode": int(find(r"versionCode = (\d+)", gradle)), "versionName": name, "notes": notes,
                         "url": f"{REPO}/releases/download/v{name}/LanShare.apk",
                         "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}, "versionCode")


def portable(python_dir, out):
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name in os.listdir(os.path.join(ROOT, "portable")):
            if name != "python":
                z.write(os.path.join(ROOT, "portable", name), "LanShare/" + name)
        for name, path in FILES.items():
            z.write(os.path.join(ROOT, path), "LanShare/" + name)
        for d, _, names in os.walk(python_dir):
            for n in names:
                if not n.endswith(".pyc"):
                    full = os.path.join(d, n)
                    z.write(full, "LanShare/python/" + os.path.relpath(full, python_dir).replace(os.sep, "/"))
    print(f"{out}: {os.path.getsize(out) / 1e6:.1f} MB")


if __name__ == "__main__":
    args = sys.argv[1:]
    if args[:1] == ["--phone"]:
        phone(*args[1:])
    elif args[:1] == ["--portable"]:
        portable(*args[1:])
    else:
        laptop(*args)
