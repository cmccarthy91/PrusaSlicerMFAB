# MFAB changes to PrusaSlicer

A modified copy of PrusaSlicer, under the same license, AGPL v3. Every change to Prusa's files gets a
line here: date, file, what changed and why. The license asks modified copies to say so.

Starting point: PrusaSlicer 2.9.8, commit 9d6d12461f0ac466fa3f923a266a6ba818ef464a.

| Date | File | Change |
| --- | --- | --- |
| 2026-12-30 | `mfab/`, `.github/workflows/mfab.yml` | Added the slicer service, its build and its tests. |
| 2027-01-01 | `mfab/slicer_service.py`, `mfab/tests/test_service.py` | A slice under way stops when the service is stopped. |
| 2027-01-01 | `mfab/profiles/mk3s-04-*`, `.github/workflows/mfab.yml` | Added settings for the Original Prusa i3 MK3S, copied from Prusa's own in `resources/profiles/PrusaResearch.ini`. Added numbered releases. |
| 2026-12-30 | `.github/workflows/build_flatpak.yml`, `build_osx.yml`, `build_windows.yml` | Removed. They call Prusa's private build repositories and failed on every push. |

## Taking in a new Prusa release

1. Merge Prusa's release tag, never its daily code, on a branch.
2. Keep each line in the table above true, or remove it.
3. Run the MFAB slicer workflow. The test parts must give the saved answers, or the pull request says why they moved.
