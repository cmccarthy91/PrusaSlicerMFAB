# MFAB slicer service

A small web service around the PrusaSlicer command. A part file goes in, a print file comes out. License: AGPL v3,
the same as PrusaSlicer. This repository is public: never add job files, customer names or keys.

## Interface

Every address except `/health` needs `Authorization: Bearer <key>`. Errors are `{"error": {"code", "message"}}`, and the
message is written for the person using it.

| Call | What it does |
| --- | --- |
| `GET /health` | Slicer version and the address of its exact source. Callers must show that link to their users. |
| `GET /profiles` | The printer settings allowed: `id`, `name`, `approved` |
| `POST /jobs?name=part.stl&profile=ID` | Body is the file (STL, 3MF, STEP). Answers 202 with the job |
| `GET /jobs/{id}` | `state` is `queued`, `running`, `done` or `failed`, with `stats` or `error` |
| `GET /jobs/{id}/result` | The print file, once `done` |
| `DELETE /jobs/{id}` | Stops the job and deletes its files |

`stats`: `print_seconds`, `filament_mm`, `filament_cm3`, `filament_g`, `layers`. Null means the slicer did not say.

Failure codes: `does_not_fit`, `unreadable`, `too_slow`, `too_big`, `bad_profile`, `slicer_failed`.

## Behavior

- One part slices at a time, five wait. The uploaded part is deleted when slicing ends, the print file after one hour.
- Jobs live in memory. A restart loses them and the caller sends the part again.
- Print settings inside a 3MF are thrown away, because they can name a program to run.
- Every part is placed in the middle of the bed. A part that leaves the bed is refused. PrusaSlicer run by command does not check width by itself.
- Only settings files in `profiles/` can be used. `practice` is for tests. Never print from it.

## Settings

| Name | Meaning |
| --- | --- |
| `SLICER_KEY_SHA256` | Required. SHA-256 of the caller's key, never the key |
| `SLICER_SOURCE_URL` | Address of the exact source this build came from. A packed build fills it in. Without it the service will not start |
| `SLICER_ENGINE`, `SLICER_PROFILES`, `SLICER_MEMORY_MB`, `SLICER_SECONDS`, `PORT` | Optional |
| `SLICER_HOST` | Optional. `127.0.0.1` answers only callers on the same machine. Every address by default |

## Test

`python -m pytest -q tests` (needs `prusa-slicer` on the path)

## Build

`sh mfab/build.sh . OUT` compiles, `sh mfab/pack.sh OUT COMMIT PACKED` makes the archive a server installs. GitHub does
both in the "MFAB slicer" workflow and slices the test parts with the result. MFAB's changes are listed in CHANGES.md.

Making a release on GitHub with a new tag such as `2.9.8-mfab.1` on the `mfab` branch builds it and adds the files to that release. Servers fetch
it by number and check its SHA-256. A published number is never replaced: a change gets the next number.
