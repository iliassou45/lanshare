# LanShare

- Every change to the app is committed and pushed to `main` here; this repo is the source of truth.
- Laptops self-update from `update.json` on `main`. When `lanshare.py` or `icon/lanshare.ico` changes:
  bump `VERSION` in `lanshare.py`, run `python tools/release.py "notes"`, and commit `update.json` with it.
  A push that changes `lanshare.py` without a new `update.json` leaves laptops on the old version,
  and an `update.json` whose hashes don't match makes their update fail.
- Keep `lanshare.py` stdlib-only (it also runs on the embedded Python in the portable zip).
- Phones self-update from `phone.json` on `main`, which points to `LanShare.apk` in the GitHub release `v<versionName>`.
  Upload the APK first, push `phone.json` second. Steps: "Releasing a change" in README.md.
- `releases/latest/download/LanShare.apk` and `.../LanShare-Portable.zip` are the install links in the README, so every
  release needs both files with exactly these names.
- The APK must be signed with the one LanShare key, which lives only on the owner's laptop and in their backup.
  Never commit it, never put it in GitHub secrets, never create a second one: phones would refuse the update.
- Laptop and phone speak the same protocol (`/hello`, `/offer`, `/upload`, `/partial`, `/discard`). Older versions stay in
  use for a while, so new parameters must be optional and unknown paths are answered with 404 (phone) or 403 (laptop).
