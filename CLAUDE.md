# LanShare

- Every change to the app is committed and pushed to `main` here; this repo is the source of truth.
- Laptops self-update from `update.json` on `main`. When `lanshare.py` or `icon/lanshare.ico` changes:
  bump `VERSION` in `lanshare.py`, run `python tools/release.py "notes"`, and commit `update.json` with it.
  A push that changes `lanshare.py` without a new `update.json` leaves laptops on the old version,
  and an `update.json` whose hashes don't match makes their update fail.
- Keep `lanshare.py` stdlib-only (it also runs on the embedded Python in the portable zip).
- `android/` holds only `app/src/main`; the full Android Studio project is on the user's laptop.
