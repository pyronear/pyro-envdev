"""Fake Reolink camera.

Answers the Reolink HTTP API (``/cgi-bin/api.cgi?cmd=...``) the way the real
``pyro_camera_api`` Reolink adapter expects, serving the frames of a scenario.
One process is one camera: ``SCENARIO`` and ``CAMERA`` select
``<SCENARIOS_DIR>/<SCENARIO>/<CAMERA>/``. A preset (a key of ``poses`` in
``scenario.json``) plays the frames of ``<CAMERA>/<preset>/*.jpg`` (sorted, last
frame held), or else the camera-level ``<CAMERA>/*.jpg``, so a scenario can put
smoke on one pose only. Each preset keeps its own position: it moves to its next
frame on its next visit, the first Snap after a ToPos, so snaps taken in place
(autofocus) see the same frame. A camera never positioned (static) plays the
camera-level frames and moves on every Snap.

``GET /scenario`` is not part of the Reolink API: it reports the camera state
(scenario, preset, azimuth, frame and frames of the current preset, finished,
and visits, frame and frames of every declared preset) so tests know where the
scenario is. ``finished`` means every declared preset is on its last frame, a
preset never visited counting as not finished.
"""

import json
import logging
import os
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# A Reolink PTZ camera exposes 64 preset slots, ids 0..63.
PRESET_SLOTS = 64
# PTZ operations that leave the current preset; Stop and zoom/focus do not pan.
NO_PAN_OPS = {"ToPos", "Stop", "ZoomInc", "ZoomDec", "FocusInc", "FocusDec"}

CAM_USER = os.environ.get("CAM_USER", "")
CAM_PWD = os.environ.get("CAM_PWD", "")
# Replay the scenario from the start once the last frame is reached.
LOOP = os.environ.get("LOOP", "false").lower() in ("1", "true", "yes")


def frame_index(visits, n_frames, loop=False):
    """Frame served on the `visits`-th visit of a preset (1 = first).

    The last frame is held, or the scenario starts again with `loop`.
    """
    index = max(0, visits - 1)
    return index % n_frames if loop else min(n_frames - 1, index)


def reply(cmd, value=None, error=None):
    if error:
        return [{"cmd": cmd, "code": 1, "error": {"detail": error, "rspCode": -9}}]
    return [
        {"cmd": cmd, "code": 0, "value": {"rspCode": 200} if value is None else value}
    ]


class Camera:
    def __init__(self, scenario_dir, name, scenario=None):
        meta = json.loads((scenario_dir / "scenario.json").read_text())
        self.name = name
        self.scenario = scenario  # reported by /scenario
        # preset id -> real-world azimuth, informational only (see /scenario)
        self.azimuths = {
            int(k): float(v) for k, v in meta["cameras"][name]["poses"].items()
        }
        camera_dir = scenario_dir / name
        # Camera-level frames: the fallback of a preset without a folder, and what a
        # Snap sees before any ToPos (a static camera).
        self.frames = sorted(camera_dir.glob("*.jpg"))
        # preset id -> its own frames, or the camera-level ones
        self.preset_frames = {}
        for preset in self.azimuths:
            own = sorted((camera_dir / str(preset)).glob("*.jpg"))
            if not (own or self.frames):
                raise SystemExit(
                    f"no frames for scenario {scenario or scenario_dir.name}, "
                    f"camera {name}, preset {preset}: expected "
                    f"{camera_dir / str(preset)}/*.jpg or {camera_dir}/*.jpg, "
                    "run `make fetch-scenario` first"
                )
            self.preset_frames[preset] = own or self.frames
        if not self.preset_frames and not self.frames:
            raise SystemExit(
                f"no frames in {camera_dir}, run `make fetch-scenario` first"
            )
        if not self.frames:
            # A Snap before any ToPos has no camera-level frames: use the first preset's
            self.frames = self.preset_frames[min(self.preset_frames)]
        self.lock = threading.Lock()
        self.preset = None  # unknown until a ToPos; stays None on a static camera
        self.visits = {}  # preset -> visits that took a Snap
        self.arrived = True  # the next Snap is the first at the current position
        self.enabled = set(self.azimuths)
        self.zoom, self.focus, self.autofocus_disabled = 0, 720, 0

    def _frames(self, preset):
        return self.preset_frames.get(preset, self.frames)

    def _frame(self, preset):
        return frame_index(self.visits.get(preset, 0), len(self._frames(preset)), LOOP)

    def _on_last_frame(self, preset):
        return self.visits.get(preset, 0) >= len(self._frames(preset))

    def snap(self):
        with self.lock:
            if self.arrived or self.preset is None:
                self.visits[self.preset] = self.visits.get(self.preset, 0) + 1
                self.arrived = False
            return self._frames(self.preset)[self._frame(self.preset)].read_bytes()

    def status(self):
        with self.lock:
            return {
                "scenario": self.scenario,
                "camera": self.name,
                "preset": self.preset,
                "azimuth": self.azimuths.get(self.preset),
                "frame": self._frame(self.preset),
                "frames": len(self._frames(self.preset)),
                "loop": LOOP,
                "finished": not LOOP and self._finished(),
                "presets": {
                    str(p): {
                        "visits": self.visits.get(p, 0),
                        "frame": self._frame(p),
                        "frames": len(self._frames(p)),
                    }
                    for p in sorted(self.preset_frames)
                },
            }

    def _finished(self):
        if self.preset_frames:
            # Snaps before any ToPos (preset None) neither block nor trigger this
            return all(self._on_last_frame(p) for p in self.preset_frames)
        return bool(self.visits) and all(self._on_last_frame(p) for p in self.visits)

    def command(self, cmd, param):
        with self.lock:
            if cmd == "PtzCtrl":
                op = param.get("op")
                if op == "ToPos":
                    idx = int(param.get("id", 0))
                    if idx not in self.enabled:
                        return reply(cmd, error=f"preset {idx} is not set")
                    self.preset = idx
                    self.arrived = True
                elif op not in NO_PAN_OPS:
                    self.preset = None
                return reply(cmd)
            if cmd == "GetPtzPreset":
                presets = [
                    {
                        "channel": 0,
                        "enable": int(i in self.enabled),
                        "id": i,
                        "name": f"pos{i}",
                    }
                    for i in range(PRESET_SLOTS)
                ]
                return reply(cmd, {"PtzPreset": presets})
            if cmd == "SetPtzPreset":
                preset = param.get("PtzPreset", {})
                idx = int(preset.get("id", 0))
                if preset.get("enable", 1):
                    self.enabled.add(idx)
                else:
                    self.enabled.discard(idx)
                return reply(cmd)
            if cmd == "GetZoomFocus":
                zoom_focus = {
                    "channel": 0,
                    "focus": {"pos": self.focus},
                    "zoom": {"pos": self.zoom},
                }
                return reply(cmd, {"ZoomFocus": zoom_focus})
            if cmd == "StartZoomFocus":
                zoom_focus = param.get("ZoomFocus", {})
                if zoom_focus.get("op") == "FocusPos":
                    self.focus = int(zoom_focus.get("pos", self.focus))
                else:
                    self.zoom = int(zoom_focus.get("pos", self.zoom))
                return reply(cmd)
            if cmd == "GetAutoFocus":
                return reply(
                    cmd,
                    {"AutoFocus": {"channel": 0, "disable": self.autofocus_disabled}},
                )
            if cmd == "SetAutoFocus":
                self.autofocus_disabled = int(
                    param.get("AutoFocus", {}).get("disable", 0)
                )
                return reply(cmd)
            if cmd == "Reboot":
                return reply(cmd)
            return reply(cmd, error=f"unsupported command {cmd}")


camera = None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        # The default logs the full URL, which carries the camera password.
        logging.info("%s %s", self.command, urlparse(self.path).path)

    def _send(self, status, body, content_type="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data):
        self._send(200, json.dumps(data).encode())

    def do_GET(self):
        self._dispatch()

    def do_POST(self):
        self._dispatch()

    def _dispatch(self):
        url = urlparse(self.path)
        query = parse_qs(url.query)
        if url.path == "/scenario":
            return self._json(camera.status())
        if url.path != "/cgi-bin/api.cgi":
            return self._send(404, b"not found", "text/plain")
        cmd = query.get("cmd", [""])[0]
        if (query.get("user", [""])[0], query.get("password", [""])[0]) != (
            CAM_USER,
            CAM_PWD,
        ):
            return self._json(
                [
                    {
                        "cmd": cmd,
                        "code": 1,
                        "error": {"detail": "please login first", "rspCode": -6},
                    }
                ]
            )
        if cmd == "Snap":
            return self._send(200, camera.snap(), "image/jpeg")
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"[]")
        param = body[0].get("param", {}) if body else {}
        return self._json(camera.command(cmd, param))


def main():
    global camera
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    scenario = os.environ["SCENARIO"]
    camera = Camera(
        Path(os.environ.get("SCENARIOS_DIR", "/scenarios")) / scenario,
        os.environ["CAMERA"],
        scenario,
    )
    port = int(os.environ.get("PORT", "443"))
    here = Path(__file__).parent
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(
        os.environ.get("CERT_FILE", here / "cert.pem"),
        os.environ.get("KEY_FILE", here / "key.pem"),
    )
    httpd = ThreadingHTTPServer(("", port), Handler)
    httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
    logging.info(
        "fake camera %s plays scenario %s%s: "
        "one frame per preset visit, frames per preset %s, presets %s, port %d",
        camera.name,
        scenario,
        " in a loop" if LOOP else "",
        {p: len(f) for p, f in sorted(camera.preset_frames.items())}
        or len(camera.frames),
        sorted(camera.enabled),
        port,
    )
    httpd.serve_forever()


if __name__ == "__main__":
    main()
