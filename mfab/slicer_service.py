# SPDX-License-Identifier: AGPL-3.0-only
"""MFAB slicer service: a part file goes in, a print file comes out.

A small web service around the PrusaSlicer command. Python standard library only. It knows nothing about Kerf:
any caller with the key can use it. README.md is the interface document.
"""
from __future__ import annotations

import ctypes
import hashlib
import hmac
import io
import json
import os
import queue
import re
import resource
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
KINDS = (".stl", ".3mf", ".step", ".stp")
MB = 1024 * 1024
JOB_ID = re.compile(r"[0-9a-f]{32}")


@dataclass
class Settings:
    key_sha256: str
    source_url: str
    engine: str = "prusa-slicer"
    profiles: Path = HERE / "profiles"
    max_upload: int = 50 * MB
    max_unpacked: int = 300 * MB
    max_result: int = 300 * MB
    memory: int = 1536 * MB
    seconds: float = 600
    waiting: int = 5
    keep_seconds: float = 3600

    @classmethod
    def from_env(cls) -> "Settings":
        env = os.environ
        key = env.get("SLICER_KEY_SHA256", "").strip().lower()
        packed = HERE / "SOURCE"  # written by pack.sh, so a packed build always names its own source
        source = env.get("SLICER_SOURCE_URL", packed.read_text() if packed.is_file() else "").strip()
        if not re.fullmatch(r"[0-9a-f]{64}", key):
            raise SystemExit("SLICER_KEY_SHA256 must be the SHA-256 of the caller's key.")
        # The license's source offer (AGPL v3, section 13): no address, no service.
        if not source.startswith("https://"):
            raise SystemExit("SLICER_SOURCE_URL must be the https address of the exact source this build came from.")
        return cls(key, source, env.get("SLICER_ENGINE", "prusa-slicer"),
                   Path(env.get("SLICER_PROFILES", HERE / "profiles")),
                   memory=int(env.get("SLICER_MEMORY_MB", "1536")) * MB,
                   seconds=float(env.get("SLICER_SECONDS", "600")))


PRCTL = getattr(ctypes.CDLL(None), "prctl", None)  # Linux only


class Refused(Exception):
    """A problem to show the person: an HTTP status, a fixed code and a plain sentence."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


@dataclass
class Job:
    id: str
    folder: Path
    kind: str
    profile: str
    state: str = "queued"
    error: dict | None = None
    stats: dict | None = None
    finished: float | None = None
    gone: bool = False
    made: float = field(default_factory=time.time)

    def public(self) -> dict:
        return {"id": self.id, "state": self.state, "profile": self.profile, "error": self.error, "stats": self.stats}


def clean_3mf(data: bytes, limit: int) -> bytes:
    """Keep only the shapes of a 3MF. Print settings saved inside one can name programs to run, so they go."""
    out = io.BytesIO()
    total = 0
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as old, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as new:
            for item in old.infolist():
                name = item.filename
                shape = name.lower().startswith("3d/") and name.lower().endswith((".model", ".rels"))
                if not (shape or name in ("[Content_Types].xml", "_rels/.rels")) or ".." in name:
                    continue
                with old.open(item) as part:
                    body = part.read(limit - total + 1)
                total += len(body)
                if total > limit:
                    raise Refused(413, "too_large", "This 3MF file unpacks to more than the slicer accepts.")
                new.writestr(name, body)
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, OSError, EOFError, ValueError) as problem:
        raise Refused(422, "unreadable", "This 3MF file could not be read.") from problem
    return out.getvalue()


MOVE = re.compile(r"G[0-3] ")
AXIS = re.compile(r"([XY])(-?\d*\.?\d+)")


def corners_of(bed: str) -> list[tuple[float, float]]:
    return [tuple(map(float, corner.split("x"))) for corner in bed.split(",")]


def bed_middle(settings_file: Path) -> str:
    """Where to put the part. A 3MF keeps its own position otherwise, which can hang off the bed."""
    bed = re.search(r"^bed_shape\s*=\s*(\S+)", settings_file.read_text(encoding="utf-8"), re.MULTILINE)
    if not bed:
        raise Refused(422, "bad_profile", "That printer setting has no bed size. Report this.")
    corners = corners_of(bed.group(1))
    return ",".join(f"{(min(c[i] for c in corners) + max(c[i] for c in corners)) / 2:g}" for i in (0, 1))


def read_result(path: Path) -> tuple[dict, bool]:
    """The slicer's own numbers, and whether every move of the part stays on the bed.

    PrusaSlicer run by command checks the height but not the width: it writes a print file for a part wider than
    the bed. Moves before the first layer are the printer's own start-up moves, which may leave the bed on purpose.
    A number the slicer did not write is null, never a guess.
    """
    layers = 0
    low, high = {"X": 1e9, "Y": 1e9}, {"X": -1e9, "Y": -1e9}
    found: dict[str, str] = {}
    wanted = {"estimated printing time (normal mode)": "time", "filament used [mm]": "mm",
              "filament used [cm3]": "cm3", "filament used [g]": "g", "bed_shape": "bed"}
    with path.open(encoding="utf-8", errors="replace") as lines:
        for line in lines:
            if line.startswith(";LAYER_CHANGE"):
                layers += 1
            elif layers and "E" in line and MOVE.match(line):
                for axis, at in AXIS.findall(line):
                    low[axis], high[axis] = min(low[axis], float(at)), max(high[axis], float(at))
            elif line.startswith("; ") and " = " in line:
                name, value = line[2:].split(" = ", 1)
                if name in wanted:
                    found[wanted[name]] = value.strip()
    seconds = None
    if re.fullmatch(r"(?:\d+[dhms]\s*)+", found.get("time", "")):
        size = {"d": 86400, "h": 3600, "m": 60, "s": 1}
        seconds = sum(int(n) * size[u] for n, u in re.findall(r"(\d+)([dhms])", found["time"]))

    def number(name: str) -> float | None:
        try:
            return sum(float(v) for v in found[name].split(","))
        except (KeyError, ValueError):
            return None

    corners = corners_of(found["bed"]) if "bed" in found else []
    fits = bool(corners) and all(
        min(c[i] for c in corners) <= low[axis] and high[axis] <= max(c[i] for c in corners)
        for i, axis in enumerate("XY"))
    grams = number("g")
    stats = {"print_seconds": seconds, "filament_mm": number("mm"), "filament_cm3": number("cm3"),
            # The slicer writes 0 grams when the settings carry no plastic weight. That is unknown, not zero.
            "filament_g": grams if grams else None, "layers": layers}
    return stats, fits


class Slicer:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.jobs: dict[str, Job] = {}
        self.lock = threading.Lock()
        self.line: queue.Queue[Job] = queue.Queue()
        self.root = Path(tempfile.mkdtemp(prefix="slicer-"))
        self.running: subprocess.Popen | None = None
        self.running_job: str | None = None
        self.engine_version = self._version()
        threading.Thread(target=self._work, daemon=True).start()

    def _version(self) -> str:
        done = subprocess.run([self.settings.engine, "--help"], capture_output=True, text=True, timeout=60,
                              env=self._env(self.root))
        match = re.search(r"PrusaSlicer-\S+", done.stdout + done.stderr)
        if not match:
            raise SystemExit("The slicer program did not start.")
        return match.group(0)

    @staticmethod
    def _env(home: Path) -> dict[str, str]:
        # The slicer gets no service settings, so a hostile part file has nothing to read there.
        return {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(home), "TMPDIR": str(home), "LC_ALL": "C.UTF-8"}

    def profiles(self) -> list[dict]:
        found = []
        for path in sorted(self.settings.profiles.glob("*.json")):
            card = json.loads(path.read_text(encoding="utf-8"))
            found.append({"id": path.stem, "name": card["name"], "approved": card["approved"] is True})
        return found

    def add(self, name: str, profile: str, data: bytes) -> Job:
        kind = Path(name).suffix.lower()
        if kind not in KINDS:
            raise Refused(415, "wrong_kind", "The slicer takes STL, 3MF and STEP files.")
        if profile not in {p["id"] for p in self.profiles()}:
            raise Refused(422, "unknown_profile", "That printer setting is not on the approved list.")
        if not data:
            raise Refused(422, "unreadable", "The file is empty.")
        if kind == ".3mf":
            data = clean_3mf(data, self.settings.max_unpacked)
        self.sweep()
        with self.lock:
            if sum(j.state == "queued" for j in self.jobs.values()) >= self.settings.waiting:
                raise Refused(429, "busy", "The slicer has a full line. Try again in a few minutes.")
            job = Job(uuid.uuid4().hex, Path(tempfile.mkdtemp(dir=self.root)), kind, profile)
            # The person's file name never reaches the command line.
            (job.folder / f"part{kind}").write_bytes(data)
            self.jobs[job.id] = job
        self.line.put(job)
        return job

    def get(self, job_id: str) -> Job:
        self.sweep()
        with self.lock:
            job = self.jobs.get(job_id)
        if job is None:
            raise Refused(404, "not_found", "The slicer no longer has that job.")
        return job

    def remove(self, job_id: str) -> None:
        job = self.get(job_id)
        with self.lock:
            job.gone = True
            self.jobs.pop(job.id, None)
            if self.running_job == job.id and self.running:
                self._kill(self.running)
        if job.state != "running":
            shutil.rmtree(job.folder, ignore_errors=True)

    def sweep(self) -> None:
        cut = time.time() - self.settings.keep_seconds
        with self.lock:
            old = [j for j in self.jobs.values() if j.finished and j.finished < cut]
            for job in old:
                del self.jobs[job.id]
        for job in old:
            shutil.rmtree(job.folder, ignore_errors=True)

    @staticmethod
    def _kill(process: subprocess.Popen) -> None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def _work(self) -> None:
        while True:
            job = self.line.get()
            with self.lock:
                if job.gone:
                    continue
                job.state = "running"
            try:
                stats, error = self._slice(job), None
            except Refused as problem:
                stats, error = None, {"code": problem.code, "message": problem.message}
            except Exception:  # noqa: BLE001 - one bad job must not stop the line
                stats, error = None, {"code": "slicer_failed", "message": "The slicer stopped. Try again."}
            with self.lock:
                self.running = self.running_job = None
                job.stats, job.error = stats, error
                job.finished = time.time()
                job.state = "failed" if error else "done"
                gone = job.gone
            if gone:
                shutil.rmtree(job.folder, ignore_errors=True)
            else:
                (job.folder / f"part{job.kind}").unlink(missing_ok=True)

    def _limits(self) -> None:
        s = self.settings
        if PRCTL:  # when this service is stopped, a slice under way stops with it
            PRCTL(1, signal.SIGKILL)
        os.nice(10)  # answering the caller comes before slicing
        resource.setrlimit(resource.RLIMIT_AS, (s.memory, s.memory))
        resource.setrlimit(resource.RLIMIT_FSIZE, (s.max_result, s.max_result))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

    def _slice(self, job: Job) -> dict:
        s = self.settings
        result = job.folder / "result.gcode"
        chosen = s.profiles / f"{job.profile}.ini"
        command = [s.engine, "--export-gcode", "--threads", "2", "--load", str(chosen), "--center", bed_middle(chosen),
                   # Settings on the command line win over every file, so nothing can ask for a program to run.
                   "--post-process", "", "--output", str(result), str(job.folder / f"part{job.kind}")]
        log = job.folder / "log.txt"
        with log.open("wb") as out:
            process = subprocess.Popen(command, cwd=job.folder, env=self._env(job.folder), stdin=subprocess.DEVNULL,
                                       stdout=out, stderr=subprocess.STDOUT, start_new_session=True,
                                       preexec_fn=self._limits)
            with self.lock:
                self.running, self.running_job = process, job.id
                if job.gone:
                    self._kill(process)
            try:
                code = process.wait(timeout=s.seconds)
            except subprocess.TimeoutExpired:
                raise Refused(422, "too_slow", "This part took too long to slice.") from None
            finally:
                self._kill(process)
                process.wait()
        said = log.read_text(encoding="utf-8", errors="replace")[-20000:].lower()
        if code == 0 and result.is_file() and result.stat().st_size:
            stats, fits = read_result(result)
            if stats["layers"] and fits:
                return stats
            result.unlink()
            if stats["layers"]:
                raise Refused(422, "does_not_fit", "This part does not fit the printer.")
        if "outside of the print volume" in said or "fits the print volume" in said or "exceeds the maximum build" in said:
            raise Refused(422, "does_not_fit", "This part does not fit the printer.")
        if "loading of a model file failed" in said or "err stepfile" in said or "empty" in said:
            raise Refused(422, "unreadable", "The slicer could not read a shape in this file.")
        if "bad_alloc" in said or "out of memory" in said:
            raise Refused(422, "too_big", "This part needs more memory than the slicer has.")
        raise Refused(422, "slicer_failed", "The slicer could not make a print file from this part.")


def handler(slicer: Slicer) -> type[BaseHTTPRequestHandler]:
    settings = slicer.settings

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version, sys_version = "MFABSlicer", ""
        timeout = 60

        def log_message(self, *args) -> None:  # addresses can hold part names, so none are logged
            pass

        def _send(self, status: int, body: dict) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _signed_in(self) -> None:
            given = self.headers.get("Authorization", "").removeprefix("Bearer ").encode()
            if not hmac.compare_digest(hashlib.sha256(given).hexdigest(), settings.key_sha256):
                raise Refused(401, "wrong_key", "The slicer key is missing or wrong.")

        def _body(self) -> bytes:
            length = self.headers.get("Content-Length", "")
            if not length.isdigit():
                raise Refused(411, "no_length", "The file size is missing.")
            if int(length) > settings.max_upload:
                raise Refused(413, "too_large", f"The slicer takes files up to {settings.max_upload // MB} MB.")
            data = self.rfile.read(int(length))
            if len(data) != int(length):
                raise Refused(400, "cut_short", "The upload was cut short.")
            return data

        def _run(self, method: str) -> None:
            try:
                self._route(method)
            except Refused as problem:
                self.close_connection = True  # an unread upload must not be taken for the next request
                self._send(problem.status, {"error": {"code": problem.code, "message": problem.message}})

        def _route(self, method: str) -> None:
            address = urlsplit(self.path)
            parts = [p for p in address.path.split("/") if p]
            if method == "GET" and parts == ["health"]:
                return self._send(200, {"ok": True, "engine": slicer.engine_version, "source": settings.source_url})
            self._signed_in()
            if method == "GET" and parts == ["profiles"]:
                return self._send(200, {"profiles": slicer.profiles()})
            if method == "POST" and parts == ["jobs"]:
                asked = {k: v[0] for k, v in parse_qs(address.query).items()}
                data = self._body()
                return self._send(202, slicer.add(asked.get("name", ""), asked.get("profile", ""), data).public())
            if parts[:1] == ["jobs"] and len(parts) in (2, 3) and JOB_ID.fullmatch(parts[1]):
                if method == "GET" and len(parts) == 2:
                    return self._send(200, slicer.get(parts[1]).public())
                if method == "DELETE" and len(parts) == 2:
                    slicer.remove(parts[1])
                    return self._send(200, {"deleted": True})
                if method == "GET" and parts[2] == "result":
                    return self._result(slicer.get(parts[1]))
            raise Refused(404, "not_found", "There is nothing at that address.")

        def _result(self, job: Job) -> None:
            if job.state != "done":
                raise Refused(409, "not_ready", "That job has no print file.")
            with (job.folder / "result.gcode").open("rb") as file:
                self.send_response(200)
                self.send_header("Content-Type", "text/x.gcode")
                self.send_header("Content-Length", str(os.fstat(file.fileno()).st_size))
                self.end_headers()
                shutil.copyfileobj(file, self.wfile)

        def do_GET(self) -> None: self._run("GET")
        def do_POST(self) -> None: self._run("POST")
        def do_DELETE(self) -> None: self._run("DELETE")

    return Handler


def serve(settings: Settings, port: int, host: str = "0.0.0.0") -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), handler(Slicer(settings)))


if __name__ == "__main__":
    serve(Settings.from_env(), int(os.environ.get("PORT", "8080")),
          os.environ.get("SLICER_HOST", "0.0.0.0")).serve_forever()
