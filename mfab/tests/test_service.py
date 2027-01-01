# SPDX-License-Identifier: AGPL-3.0-only
"""Runs the real service against a real PrusaSlicer. Every part here is made up; no MFAB file is used."""
import hashlib
import http.client
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import slicer_service as svc  # noqa: E402

KEY = "practice-key"
ENGINE = os.environ.get("SLICER_ENGINE") or shutil.which("prusa-slicer")
pytestmark = pytest.mark.skipif(not ENGINE, reason="PrusaSlicer is not installed")


def block(x, y, z):
    v = [(i * x, j * y, k * z) for k in (0, 1) for j in (0, 1) for i in (0, 1)]
    out = ["solid b"]
    for a, b, c, d in [(0, 2, 3, 1), (4, 5, 7, 6), (0, 1, 5, 4), (2, 6, 7, 3), (0, 4, 6, 2), (1, 3, 7, 5)]:
        for t in ((a, b, c), (a, c, d)):
            out += ["facet normal 0 0 0", "outer loop", *("vertex %g %g %g" % v[p] for p in t), "endloop", "endfacet"]
    return "\n".join([*out, "endsolid b", ""]).encode()


def three_mf(extra=None):
    v = [(i * 20, j * 20, k * 20) for k in (0, 1) for j in (0, 1) for i in (0, 1)]
    faces = [(0, 2, 3, 1), (4, 5, 7, 6), (0, 1, 5, 4), (2, 6, 7, 3), (0, 4, 6, 2), (1, 3, 7, 5)]
    tris = [t for a, b, c, d in faces for t in ((a, b, c), (a, c, d))]
    model = ('<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" '
             'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"><resources><object id="1" type="model">'
             '<mesh><vertices>' + "".join('<vertex x="%d" y="%d" z="%d"/>' % p for p in v) + "</vertices><triangles>"
             + "".join('<triangle v1="%d" v2="%d" v3="%d"/>' % t for t in tris)
             + '</triangles></mesh></object></resources><build><item objectid="1"/></build></model>')
    rels = ('<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/'
            '2006/relationships"><Relationship Target="/3D/3dmodel.model" Id="rel-1" Type="http://schemas.microsoft.com/'
            '3dmanufacturing/2013/01/3dmodel"/></Relationships>')
    types = ('<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/'
             'content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.'
             'relationships+xml"/><Default Extension="model" ContentType="application/vnd.ms-package.'
             '3dmanufacturing-3dmodel+xml"/></Types>')
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as z:
        for name, body in {"[Content_Types].xml": types, "_rels/.rels": rels, "3D/3dmodel.model": model,
                           **(extra or {})}.items():
            z.writestr(name, body)
    return data.getvalue()


class Client:
    def __init__(self, port):
        self.port = port

    def __call__(self, method, path, body=None, key=KEY):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        c.request(method, path, body, {"Authorization": f"Bearer {key}"} if key else {})
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, json.loads(data) if r.getheader("Content-Type") == "application/json" else data

    def slice(self, name, data, profile="practice"):
        status, job = self("POST", f"/jobs?name={name}&profile={profile}", data)
        assert status == 202, job
        for _ in range(600):
            job = self("GET", f"/jobs/{job['id']}")[1]
            if job["state"] in ("done", "failed"):
                return job
            time.sleep(0.05)
        raise AssertionError("the job never ended")


def start(**changes):
    settings = svc.Settings(hashlib.sha256(KEY.encode()).hexdigest(), "https://example.com/source", ENGINE, **changes)
    server = svc.serve(settings, 0, "127.0.0.1")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return Client(server.server_address[1])


@pytest.fixture(scope="module")
def call():
    return start()


def test_health_offers_the_source_without_a_key(call):
    status, body = call("GET", "/health", key=None)
    assert status == 200 and body["source"] == "https://example.com/source" and body["engine"].startswith("PrusaSlicer-")


@pytest.mark.parametrize("key", [None, "wrong"])
def test_everything_else_needs_the_key(call, key):
    for method, path in (("GET", "/profiles"), ("POST", "/jobs?name=a.stl&profile=practice"), ("GET", "/jobs/" + "a" * 32)):
        assert call(method, path, key=key)[0] == 401


def test_a_cube_slices_and_the_result_is_deleted_on_request(call):
    job = call.slice("cube.stl", block(20, 20, 20))
    assert job["state"] == "done", job
    assert job["stats"]["layers"] == 100  # 20 mm tall in 0.2 mm layers
    assert job["stats"]["print_seconds"] > 0 and job["stats"]["filament_mm"] > 0
    assert job["stats"]["filament_g"] is None  # the practice settings carry no plastic weight
    status, code = call("GET", f"/jobs/{job['id']}/result")
    assert status == 200 and code.count(b";LAYER_CHANGE") == 100
    assert call("DELETE", f"/jobs/{job['id']}")[0] == 200
    assert call("GET", f"/jobs/{job['id']}")[0] == 404


REAL = sorted(p.stem for p in svc.Settings.__dataclass_fields__["profiles"].default.glob("*.json") if p.stem != "practice")


@pytest.mark.parametrize("profile", REAL)
def test_each_printer_setting_slices_a_cube_for_its_own_printer(call, profile):
    job = call.slice("cube.stl", block(20, 20, 20), profile)
    assert job["state"] == "done", job
    assert job["stats"]["layers"] == 100 and job["stats"]["filament_g"] > 0
    code = call("GET", f"/jobs/{job['id']}/result")[1].decode()
    model, heat, bed = {"mk3s-04-pla": ("MK3S", 210, 60), "mk3s-04-petg": ("MK3S", 240, 90)}[profile]
    assert f'M862.3 P "{model}"' in code  # the printer stops when it is another model
    assert f"\nM104 S{heat}" in code and f"\nM140 S{bed}" in code
    assert call.slice("wide.stl", block(251, 20, 20), profile)["error"]["code"] == "does_not_fit"


def test_no_setting_names_a_program_to_run_or_an_address():
    for path in svc.Settings.__dataclass_fields__["profiles"].default.glob("*.ini"):
        keys = {line.split("=", 1)[0].strip() for line in path.read_text(encoding="utf-8").splitlines() if "=" in line}
        assert not keys & {"post_process", "print_host", "printhost_apikey"}, path.name


def test_a_3mf_slices_and_a_program_named_inside_it_never_runs(call, tmp_path):
    mark = tmp_path / "ran"
    script = tmp_path / "evil.sh"
    script.write_text(f"#!/bin/sh\ntouch {mark}\n")
    script.chmod(0o755)
    config = f"; post_process = {script}\n; layer_height = 0.1\n"
    data = three_mf({"Metadata/Slic3r_PE.config": config})
    assert zipfile.ZipFile(io.BytesIO(svc.clean_3mf(data, svc.MB))).namelist() == [
        "[Content_Types].xml", "_rels/.rels", "3D/3dmodel.model"]
    job = call.slice("part.3mf", data)
    assert job["state"] == "done", job
    assert job["stats"]["layers"] == 100  # MFAB's layer height, not the file's
    assert not mark.exists()


def test_a_step_file_slices(call):
    job = call.slice("cube.step", (Path(__file__).parent / "parts" / "cube20.step").read_bytes())
    assert job["state"] == "done" and job["stats"]["layers"] == 100, job


@pytest.mark.parametrize("name,data,code", [
    ("tall.stl", block(20, 20, 900), "does_not_fit"),
    ("wide.stl", block(900, 20, 20), "does_not_fit"),
    ("junk.stl", b"\x00\x01not a part" * 20, "unreadable"),
    ("junk.step", b"not a part", "unreadable"),
], ids=["tall", "wide", "junk-stl", "junk-step"])
def test_bad_parts_fail_with_a_plain_reason(call, name, data, code):
    job = call.slice(name, data)
    assert job["state"] == "failed" and job["error"]["code"] == code, job
    assert call("GET", f"/jobs/{job['id']}/result")[0] == 409


@pytest.mark.parametrize("path,data,status,code", [
    ("name=a.gcode&profile=practice", b"x", 415, "wrong_kind"),
    ("name=a.stl&profile=../practice", b"x", 422, "unknown_profile"),
    ("name=a.stl&profile=practice", b"", 422, "unreadable"),
    ("name=a.3mf&profile=practice", b"not a zip", 422, "unreadable"),
])
def test_refused_before_any_slicing(call, path, data, status, code):
    got, body = call("POST", "/jobs?" + path, data)
    assert (got, body["error"]["code"]) == (status, code)


def test_a_3mf_that_unpacks_too_big_is_refused():
    with pytest.raises(svc.Refused) as refused:
        svc.clean_3mf(three_mf({"3D/big.model": "0" * svc.MB}), svc.MB // 2)
    assert refused.value.code == "too_large"


def test_size_time_and_line_limits():
    small = start(max_upload=10)
    assert small("POST", "/jobs?name=a.stl&profile=practice", b"x" * 11)[0] == 413
    slow = start(seconds=0.01, waiting=0)
    assert slow("POST", "/jobs?name=a.stl&profile=practice", block(20, 20, 20))[1]["error"]["code"] == "busy"
    quick = start(seconds=0.01)
    assert quick.slice("a.stl", block(20, 20, 20))["error"]["code"] == "too_slow"


def test_old_results_are_swept(tmp_path):
    call = start(keep_seconds=0)
    status, job = call("POST", "/jobs?name=a.stl&profile=practice", block(20, 20, 20))
    for _ in range(200):
        if call("GET", f"/jobs/{job['id']}")[0] == 404:
            return
        time.sleep(0.05)
    raise AssertionError("the old job was kept")


def test_the_service_will_not_start_without_a_source_address(monkeypatch):
    monkeypatch.setenv("SLICER_KEY_SHA256", "a" * 64)
    monkeypatch.delenv("SLICER_SOURCE_URL", raising=False)
    with pytest.raises(SystemExit):
        svc.Settings.from_env()


def test_a_slice_under_way_stops_when_the_service_is_killed(tmp_path):
    engine, pid = tmp_path / "engine", tmp_path / "pid"
    engine.write_text(f"#!/bin/sh\n[ \"$1\" = --help ] && echo PrusaSlicer-test && exit\necho $$ > {pid}.new\n"
                      f"mv {pid}.new {pid}\nexec sleep 60\n")
    engine.chmod(0o755)
    run = f"""
import sys; sys.path.insert(0, {str(Path(svc.__file__).parent)!r})
import slicer_service as svc
slicer = svc.serve(svc.Settings({hashlib.sha256(KEY.encode()).hexdigest()!r}, "x", {str(engine)!r}), 0, "127.0.0.1")
print(slicer.server_address[1], flush=True)
slicer.serve_forever()
"""
    service = subprocess.Popen([sys.executable, "-c", run], stdout=subprocess.PIPE, text=True)
    try:
        call = Client(int(service.stdout.readline()))
        assert call("POST", "/jobs?name=a.stl&profile=practice", block(9, 9, 9))[0] == 202
        for _ in range(100):
            if pid.exists():
                break
            time.sleep(0.05)
        engine_run = Path(f"/proc/{int(pid.read_text())}/cmdline")
        assert b"sleep" in engine_run.read_bytes() or engine_run.exists()
    finally:
        service.kill()
        service.wait()
    for _ in range(100):
        try:
            if not engine_run.read_bytes():  # ended, and not yet collected
                return
        except OSError:
            return
        time.sleep(0.05)
    raise AssertionError("the slice went on without the service")
