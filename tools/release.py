#!/usr/bin/env python3
"""Write update.json for the version in lanshare.py.

Laptops read update.json from the main branch to decide whether an update exists and to
verify what they download. After changing lanshare.py:
  1. bump VERSION in lanshare.py
  2. python tools/release.py "what changed"
  3. commit lanshare.py and update.json together and push to main
"""
import hashlib
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# name on the laptop -> path in the repo
FILES = {"lanshare.py": "lanshare.py", "lanshare.ico": "icon/lanshare.ico"}


def main():
    src = open(os.path.join(ROOT, "lanshare.py"), encoding="utf-8").read()
    version = re.search(r'^VERSION = "([^"]+)"', src, re.M).group(1)
    out = os.path.join(ROOT, "update.json")
    notes = sys.argv[1] if len(sys.argv) > 1 else ""
    if not notes and os.path.exists(out):
        old = json.load(open(out, encoding="utf-8"))
        notes = old.get("notes", "") if old.get("version") == version else ""
    files = {}
    for name, path in FILES.items():
        data = open(os.path.join(ROOT, path), "rb").read()
        files[name] = {"path": path, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        json.dump({"version": version, "notes": notes, "files": files}, f, indent=2)
        f.write("\n")
    print(f"update.json -> {version}")


if __name__ == "__main__":
    main()
