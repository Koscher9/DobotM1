"""Tests für Bahnoptimierung und erzeugte M1Studio-Scripts.

Die Scripts laufen gegen einen simulierten M1 (FakeApi): Queue-Befehle werden
nacheinander ausgeführt, die Pose springt jeweils aufs Ziel. So lässt sich ohne
Roboter prüfen, was gezeichnet würde und ob der Stift bei Leerfahrten oben ist.
"""

import ctypes
import importlib.util
import math
import time
from pathlib import Path

import pytest

import Dobot_M1_SVG_Optimierung as opt

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("zeichenprogramm", ROOT / "Dobot_M1_Zeichenprogramm.py")
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)


# ---------------------------------------------------------------- Optimierung

def test_simplify_keeps_endpoints_and_drops_collinear_points():
    line = tuple((x / 10, 0.0) for x in range(11))
    assert opt.simplify(line, 0.01) == ((0.0, 0.0), (1.0, 0.0))


def test_simplify_keeps_closed_contour_closed():
    circle = tuple((math.cos(t / 40 * 2 * math.pi), math.sin(t / 40 * 2 * math.pi)) for t in range(41))
    result = opt.simplify(circle, 0.05)
    assert math.dist(result[0], result[-1]) < 1e-9
    assert 8 < len(result) < len(circle)


def test_optimize_merges_reverses_and_filters():
    strokes = [
        ((0, 0), (10, 0)),
        ((30, 0), (40, 0)),
        ((20, 0), (10, 0)),          # rückwärts, schließt an Strich 1 an
        ((40, 5), (40.1, 5)),        # Mini-Strich
    ]
    result, stats = opt.optimize_strokes(strokes, min_stroke_mm=0.3)
    assert stats.removed_short == 1
    assert stats.merged >= 1
    assert result[0] == ((0, 0), (10, 0), (20, 0))
    assert stats.travel_after < stats.travel_before


def test_optimize_never_increases_travel_and_keeps_points():
    import random
    rng = random.Random(4)
    strokes = [tuple((rng.uniform(0, 100), rng.uniform(0, 100)) for _ in range(rng.randint(2, 6)))
               for _ in range(60)]
    result, stats = opt.optimize_strokes(strokes, simplify_mm=0, merge_mm=0, min_stroke_mm=0)
    assert stats.travel_after <= stats.travel_before + 1e-9
    original = {opt._clean(s) for s in strokes} | {opt._clean(s)[::-1] for s in strokes}
    assert all(stroke in original for stroke in result)
    assert len(result) == len(strokes)


def test_optimize_rejects_drawing_with_only_tiny_strokes():
    with pytest.raises(ValueError):
        opt.optimize_strokes([((0, 0), (0.1, 0))], min_stroke_mm=0.3)


# ---------------------------------------------------------------- Simulierter M1

class Pose(ctypes.Structure):
    _fields_ = [(name, ctypes.c_float) for name in
                ("x", "y", "z", "r", "joint1", "joint2", "joint3", "joint4")]


class PTPCmd(ctypes.Structure):
    _fields_ = [("ptpMode", ctypes.c_ubyte)] + [(n, ctypes.c_float) for n in ("x", "y", "z", "rHead")]


class CPCmd(ctypes.Structure):
    _fields_ = [("cpMode", ctypes.c_ubyte)] + [(n, ctypes.c_float) for n in ("x", "y", "z", "velocity")]


class CPParams(ctypes.Structure):
    _fields_ = [(n, ctypes.c_float) for n in ("planAcc", "junctionVel", "acc")] + [("realTimeTrack", ctypes.c_ubyte)]


class WAITCmd(ctypes.Structure):
    _fields_ = [("waitTime", ctypes.c_uint32)]


class PTPCommonParams(ctypes.Structure):
    _fields_ = [("velocityRatio", ctypes.c_float), ("accelerationRatio", ctypes.c_float)]


class FakeDType:
    Pose, PTPCmd, CPCmd, CPParams, WAITCmd, PTPCommonParams = (
        Pose, PTPCmd, CPCmd, CPParams, WAITCmd, PTPCommonParams)


def target(pointer):
    return pointer._obj


class FakeApi:
    def __init__(self, start):
        self.pose = list(start)
        self.queue = []
        self.executed = 0
        self.running = True
        self.trace = [tuple(start)]

    def _push(self, command, index_pointer):
        self.queue.append(command)
        target(index_pointer).value = len(self.queue)
        return 0

    def GetPose(self, pointer):
        pose = target(pointer)
        pose.x, pose.y, pose.z, pose.r = self.pose
        pose.joint1, pose.joint2, pose.joint3, pose.joint4 = 0, -30, self.pose[2], self.pose[3]
        return 0

    def SetArmOrientation(self, _orientation, _queued, index):
        return self._push(("noop",), index)

    def SetPTPCommonParams(self, _params, _queued, index):
        return self._push(("noop",), index)

    def SetCPParams(self, _params, _queued, _index):
        return 0

    def SetPTPCmd(self, pointer, _queued, index):
        cmd = target(pointer)
        return self._push(("move", cmd.x, cmd.y, cmd.z, cmd.rHead), index)

    def SetCPCmd(self, pointer, _queued, index):
        cmd = target(pointer)
        return self._push(("move", cmd.x, cmd.y, cmd.z, None), index)

    def SetWAITCmd(self, _pointer, _queued, index):
        return self._push(("noop",), index)

    def GetQueuedCmdCurrentIndex(self, pointer):
        if self.running and self.executed < len(self.queue):
            command = self.queue[self.executed]
            self.executed += 1
            if command[0] == "move":
                x, y, z, r = command[1:]
                self.pose = [x, y, z, self.pose[3] if r is None else r]
                self.trace.append(tuple(self.pose))
        target(pointer).value = self.executed
        return 0

    def SetQueuedCmdStopExec(self):
        self.running = False
        return 0

    def SetQueuedCmdStartExec(self):
        self.running = True
        return 0

    def SetQueuedCmdForceStopExec(self):
        return 0

    def SetQueuedCmdClear(self):
        return 0


@pytest.fixture
def fake_clock(monkeypatch, tmp_path):
    now = [1000.0]
    calls = [0]

    def sleep(seconds):
        calls[0] += 1
        if calls[0] > 200_000:
            raise RuntimeError("Script hängt in einer Warteschleife.")
        now[0] += seconds

    monkeypatch.setattr(time, "sleep", sleep)
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))


STROKES = (
    ((200.0, 0.0), (210.0, 0.0), (210.0, 10.0)),
    ((215.0, 10.0), (220.0, 10.0)),
    ((220.0, 20.0), (205.0, 20.0), (205.0, 25.0)),
)
TRAVEL, WRITE, ROTATION = 55.0, 52.0, -40.0


def run_script(strokes, write_z, **kwargs):
    script = app.m1_svg_script(strokes, TRAVEL, write_z, ROTATION, 0, **kwargs)
    compile(script, "m1.script", "exec")
    api = FakeApi((190.0, 5.0, 60.0, ROTATION))
    exec(script, {"api": api, "dType": FakeDType, "__name__": "m1studio"})
    return api.trace


def drawn_strokes(trace, write_z):
    strokes, current = [], []
    for previous, pose in zip(trace, trace[1:]):
        down = abs(pose[2] - write_z) < 1e-3
        if down and abs(previous[2] - write_z) < 1e-3 and previous[:2] != pose[:2]:
            if not current:
                current = [tuple(round(v, 3) for v in previous[:2])]
            current.append(tuple(round(v, 3) for v in pose[:2]))
        elif not down and current:
            strokes.append(tuple(current))
            current = []
    if current:
        strokes.append(tuple(current))
    return strokes


def assert_pen_up_while_travelling(trace, write_z):
    for previous, pose in zip(trace, trace[1:]):
        if previous[:2] != pose[:2] and (abs(previous[2] - write_z) < 1e-3) != (abs(pose[2] - write_z) < 1e-3):
            pytest.fail(f"Schräges Absenken oder Anheben zwischen {previous} und {pose}.")


@pytest.mark.parametrize("mode", [
    dict(buffered_speed=2, acceleration=2),                 # Zügig (MOVL)
    dict(buffered_speed=10, acceleration=20, cp=True),      # CP
    dict(buffered_speed=None, acceleration=1),              # punktweise
])
def test_generated_script_draws_every_stroke(fake_clock, mode):
    trace = run_script(STROKES, WRITE, **mode)
    assert drawn_strokes(trace, WRITE) == [tuple(s) for s in STROKES]
    assert_pen_up_while_travelling(trace, WRITE)
    assert abs(trace[-1][2] - TRAVEL) < 1e-3, "Stift muss am Ende oben sein."


@pytest.mark.parametrize("cp", [False, True])
def test_dry_run_stays_at_travel_height(fake_clock, cp):
    trace = run_script(STROKES, None, buffered_speed=10 if cp else 2, acceleration=2, cp=cp)
    assert min(pose[2] for pose in trace[1:]) >= TRAVEL - 1e-3


def test_resume_from_stroke(fake_clock):
    trace = run_script(STROKES, WRITE, buffered_speed=2, acceleration=2, start_stroke=2)
    assert drawn_strokes(trace, WRITE) == [tuple(s) for s in STROKES[1:]]


# ---------------------------------------------------------------- SVG-Import

def test_svg_paths_inside_group_inherit_pen_attributes():
    data = (b'<svg xmlns="http://www.w3.org/2000/svg" width="210mm" height="297mm" viewBox="0 0 210 297">'
            b'<g fill="none" stroke="black" stroke-width="0.5"><path d="M 1 1 L 5 5"/>'
            b'<g><path d="M 10 10 L 20 10"/></g></g></svg>')
    drawing = app.parse_svg(data)
    assert drawing.strokes == (((1.0, 1.0), (5.0, 5.0)), ((10.0, 10.0), (20.0, 10.0)))


@pytest.mark.parametrize("svg", [
    b'<svg viewBox="0 0 10 10"><g transform="scale(2)" fill="none" stroke="black"><path d="M 1 1 L 2 2"/></g></svg>',
    b'<svg viewBox="0 0 10 10"><g stroke="black"><path d="M 1 1 L 2 2"/></g></svg>',
    b'<svg viewBox="0 0 10 10"><g fill="none" stroke="red"><path d="M 1 1 L 2 2"/></g></svg>',
])
def test_svg_groups_with_transform_or_wrong_pen_are_rejected(svg):
    with pytest.raises(ValueError):
        app.parse_svg(svg)


def test_swapped_corners_c_and_d_are_detected():
    taught_in_circle = {"A": (210, 24), "B": (375, 36), "C": (372, -75), "D": (185, -87)}
    correct = {"A": (210, 24), "B": (375, 36), "C": (185, -87), "D": (372, -75)}
    assert app.corners_need_swap(taught_in_circle)
    assert not app.corners_need_swap(correct)
