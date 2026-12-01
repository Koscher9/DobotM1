"""Blattkalibrierung, Formen und SVG-Mittellinien für den klassischen Dobot M1.

Windows: py Dobot_M1_Blattkalibrierung.py
Die App liest Positionen und exportiert ein M1Studio-Script. Beim Start in
M1Studio hebt das Script den Stift bei Bedarf an und fährt zur Kontur.
"""

import ipaddress
import json
import math
import os
import queue
import re
import socket
import struct
import tempfile
import threading
import time
import tkinter as tk
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path
from tkinter import filedialog, messagebox, ttk


CORNERS = ("A · oben links", "B · oben rechts", "C · unten links", "D · unten rechts")
ORDERS = ("A–B–D–C", "A–B–C–D", "A–C–B–D")
ORIENTATIONS = {"Links": 0, "Rechts": 1}
POSE_REQUEST = bytes.fromhex("AA AA 02 0A 00 F6")
EPS = 1e-7
MIN_HEIGHT_DIFFERENCE = 0.2
SHAPES = ("Linie", "Kreis", "Quadrat", "Dreieck")
CIRCLE_MAX_DEVIATION_MM = 0.03
SVG_MODE = "SVG"
SVG_ROTATIONS = ("0°", "90°", "180°", "270°")
SVG_POINTWISE, SVG_BUFFERED = "Punktweise", "Zügig (MOVL)"
SVG_MAX_BYTES = 2 * 1024 * 1024
SVG_MAX_POINTS = 20_000
SVG_NS = "{http://www.w3.org/2000/svg}"
SVG_NUMBER = r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
SVG_TOKEN = re.compile(rf"{SVG_NUMBER}|[A-Za-z]")


@dataclass(frozen=True)
class SvgDrawing:
    view_box: tuple
    strokes: tuple


@dataclass(frozen=True)
class SvgPlacement:
    strokes: tuple
    width: float
    height: float
    center: tuple
    u: tuple
    v: tuple
    limits: tuple

    def sheet_delta(self, dx, dy):
        return self.u[0] * dx + self.u[1] * dy, self.v[0] * dx + self.v[1] * dy


def svg_offset_fits(offset, limits, tolerance=0.0001):
    x, y = offset
    return all(nx * x + ny * y <= bound + tolerance for nx, ny, bound in limits)


def clamp_svg_offset(offset, limits):
    if svg_offset_fits(offset, limits):
        return offset
    x, y = offset
    candidates = [(0.0, 0.0)]
    for nx, ny, bound in limits:
        beyond = nx * x + ny * y - bound
        candidates.append((x - nx * beyond, y - ny * beyond))
    for (ax, ay, a), (bx, by, b) in combinations(limits, 2):
        determinant = ax * by - ay * bx
        if abs(determinant) > EPS:
            candidates.append(((a * by - ay * b) / determinant, (ax * b - a * bx) / determinant))
    return min((point for point in candidates if svg_offset_fits(point, limits, EPS)),
               key=lambda point: math.dist(point, offset))


def svg_tokens(value):
    end = 0
    previous = ""
    for match in SVG_TOKEN.finditer(value):
        token = match.group()
        gap = value[end:match.start()]
        if not re.fullmatch(r"\s*,?\s*", gap) or (
            "," in gap and (not previous or previous.isalpha() or token.isalpha())
        ):
            raise ValueError("Ungültiges Trennzeichen in der SVG.")
        if previous and not previous.isalpha() and not token.isalpha() and not gap:
            if token[0] not in "+-.":
                raise ValueError("SVG-Zahlen brauchen ein Trennzeichen.")
        yield token
        end = match.end()
        previous = token
    if value[end:].strip():
        raise ValueError("Ungültige SVG-Koordinaten.")


def svg_numbers(tokens):
    try:
        values = tuple(float(token) for token in tokens)
    except ValueError:
        raise ValueError("Ungültige SVG-Koordinaten.") from None
    if not all(math.isfinite(value) and abs(value) <= 1e9 for value in values):
        raise ValueError("SVG-Koordinaten sind zu groß oder ungültig.")
    return values


def svg_stroke(data):
    tokens = list(svg_tokens(data))
    if not tokens or tokens[0] != "M":
        raise ValueError("Jeder Pfad muss mit einem absoluten M beginnen.")
    points = []
    command = "M"
    index = 1
    while index < len(tokens):
        if tokens[index].isalpha():
            if command == "M" or tokens[index] != "L":
                raise ValueError("Pro Pfad sind eine M-Startposition und absolute L-Linien erlaubt.")
            index += 1
        pair = svg_numbers(tokens[index:index + 2])
        if len(pair) != 2:
            raise ValueError("Eine SVG-Koordinate braucht X und Y.")
        if not points or pair != points[-1]:
            points.append(pair)
        command = "L"
        index += 2
    if len(points) < 2:
        raise ValueError("Ein Stiftstrich braucht mindestens zwei verschiedene Punkte.")
    return tuple(points)


def load_svg(path):
    with path.open("rb") as source:
        data = source.read(SVG_MAX_BYTES + 1)
    if len(data) > SVG_MAX_BYTES:
        raise ValueError("Die SVG-Datei ist größer als 2 MB.")
    try:
        xml = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("Bitte die SVG als UTF-8 speichern.") from None
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)", xml, re.IGNORECASE):
        raise ValueError("Die SVG darf keine DTD oder Entitäten enthalten.")
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as error:
        raise ValueError(f"SVG-XML ist ungültig. {error}") from None
    namespace = SVG_NS if root.tag == SVG_NS + "svg" else ""
    if root.tag != namespace + "svg":
        raise ValueError("Die Datei hat kein SVG-Wurzelelement.")
    if set(root.attrib) - {"version", "width", "height", "viewBox", "id"}:
        raise ValueError("Die SVG verwendet zusätzliche Einstellungen. Bitte den Mittellinien-Export nutzen.")
    view_box = svg_numbers(svg_tokens(root.get("viewBox", "")))
    if len(view_box) != 4 or min(view_box[2:]) <= 0:
        raise ValueError("Die SVG braucht eine viewBox mit positiver Breite und Höhe.")
    left, top, width, height = view_box
    strokes = []
    point_count = 0
    path_attributes = {"d", "id", "fill", "stroke", "stroke-width", "stroke-linecap", "stroke-linejoin"}
    for element in root:
        if element.tag in (namespace + "title", namespace + "desc"):
            continue
        if (element.tag != namespace + "path" or len(element)
                or set(element.attrib) - path_attributes
                or element.get("fill") != "none" or element.get("stroke", "").lower() not in ("#000000", "#000", "black")):
            raise ValueError("Erwartet werden schwarze Mittellinien-Pfade mit fill=\"none\" direkt in der SVG.")
        try:
            stroke = svg_stroke(element.get("d", ""))
        except ValueError as error:
            raise ValueError(f"Pfad {len(strokes) + 1}. {error}") from None
        if any(not (left <= x <= left + width and top <= y <= top + height) for x, y in stroke):
            raise ValueError(f"Pfad {len(strokes) + 1} liegt außerhalb der viewBox.")
        strokes.append(stroke)
        point_count += len(stroke)
        if point_count > SVG_MAX_POINTS:
            raise ValueError("Die SVG enthält mehr als 20.000 Bahnpunkte. Die Pfade zuerst vereinfachen.")
    if not strokes:
        raise ValueError("Die SVG enthält keine zeichnungsfähigen Pfade.")
    return SvgDrawing(view_box, tuple(strokes))


def number(value):
    try:
        result = float(str(value).strip().replace(",", "."))
    except ValueError:
        raise ValueError("Bitte eine Zahl eingeben.") from None
    if not math.isfinite(result) or abs(result) >= 5000:
        raise ValueError("Wert unplausibel. Koordinate in M1Studio prüfen.")
    return result


def xy(values):
    return tuple(round(number(value), 4) for value in values)


def cross(a, b, c):
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def edges(points):
    return zip(points, (*points[1:], points[0]))


def on_edge(point, a, b):
    return abs(cross(a, b, point)) <= EPS and all(
        min(a[i], b[i]) - EPS <= point[i] <= max(a[i], b[i]) + EPS for i in (0, 1)
    )


def segment_crosses(a, b, c, d):
    p, q = cross(a, b, c), cross(a, b, d)
    r, s = cross(c, d, a), cross(c, d, b)
    opposite_pq = min(p, q) < -EPS and max(p, q) > EPS
    opposite_rs = min(r, s) < -EPS and max(r, s) > EPS
    return (opposite_pq and opposite_rs or on_edge(a, c, d) or on_edge(b, c, d)
            or on_edge(c, a, b) or on_edge(d, a, b))


def outline(corners, order):
    if len(set(corners.values())) != 4:
        raise ValueError("Jede Ecke braucht einen eigenen X/Y-Punkt.")
    choices = ORDERS if order == "Automatisch" else (order,)
    for choice in choices:
        points = tuple(corners[key] for key in choice.split("–"))
        a, b, c, d = points
        area = abs(cross(a, b, c) + cross(a, c, d)) / 2
        if area > EPS and not segment_crosses(a, b, c, d) and not segment_crosses(b, c, d, a):
            return points, choice
    raise ValueError("Der Umriss kreuzt sich oder hat keine Fläche. Eckreihenfolge prüfen.")


def inside(point, polygon):
    x, y = point
    result = False
    for a, b in edges(polygon):
        if on_edge(point, a, b):
            return True
        if (a[1] > y) != (b[1] > y):
            edge_x = a[0] + (y - a[1]) * (b[0] - a[0]) / (b[1] - a[1])
            if x < edge_x:
                result = not result
    return result


def validate_line(start, end, polygon):
    if math.dist(start, end) < 0.01:
        raise ValueError("Start und Ziel müssen mindestens 0,01 mm auseinanderliegen.")
    if not all(inside(point, polygon) for point in (start, end)):
        raise ValueError("Start und Ziel müssen im Umriss liegen.")

    # Zwischen zwei Randtreffern bleibt die Gerade jeweils innen oder außen.
    # Das prüft auch Einbuchtungen bei konkaven Vierecken.
    dx, dy = end[0] - start[0], end[1] - start[1]
    line_length_squared = dx * dx + dy * dy
    cuts = [0.0, 1.0]
    for a, b in edges(polygon):
        fa, fb = cross(start, end, a), cross(start, end, b)
        if abs(fa) <= EPS and abs(fb) <= EPS:
            candidates = (a, b)
        elif min(fa, fb) <= 0 <= max(fa, fb):
            fraction = fa / (fa - fb)
            candidates = ((a[0] + fraction * (b[0] - a[0]),
                           a[1] + fraction * (b[1] - a[1])),)
        else:
            continue
        for x, y in candidates:
            t = ((x - start[0]) * dx + (y - start[1]) * dy) / line_length_squared
            if 0 < t < 1:
                cuts.append(t)
    cuts.sort()
    for a, b in zip(cuts, cuts[1:]):
        t = (a + b) / 2
        if not inside((start[0] + t * dx, start[1] + t * dy), polygon):
            raise ValueError("Die Linie verlässt den Umriss. Start oder Ziel verschieben.")


def shape_path(shape, center, size, angle=0):
    if size < 1:
        raise ValueError("Die Größe muss mindestens 1 mm betragen.")
    if shape == "Kreis":
        radius = size / 2
        # Sehnenabweichung plus Reserve für auf 0,0001 mm gerundete Koordinaten.
        chord_deviation = CIRCLE_MAX_DEVIATION_MM - 0.0001
        count = max(16, math.ceil(math.pi / math.acos(1 - chord_deviation / radius)))
        phase = 0
    else:
        count = {"Quadrat": 4, "Dreieck": 3}[shape]
        radius = size / (2 * math.sin(math.pi / count))
        phase = math.radians(angle) + (math.pi / 4 if shape == "Quadrat" else math.pi / 2)
    vertices = []
    for index in range(count):
        theta = phase + 2 * math.pi * index / count
        vertices.append(xy((center[0] + radius * math.cos(theta), center[1] + radius * math.sin(theta))))
    return (*vertices, vertices[0])


def validate_path(path, polygon):
    for start, end in zip(path, path[1:]):
        validate_line(start, end, polygon)


def place_svg(drawing, corners, margin, percentage, rotation, offset=(0.0, 0.0)):
    if margin < 0 or not 0 < percentage <= 100:
        raise ValueError("SVG-Rand ab 0 mm und Größe über 0 bis 100 % eingeben.")
    a, b, d, c = (corners[key] for key in "ABDC")
    frame = (a, b, d, c)
    turns = [cross(start, end, frame[(index + 2) % 4])
             for index, (start, end) in enumerate(edges(frame))]
    if not (min(turns) > EPS or max(turns) < -EPS):
        raise ValueError("Für SVG die Ecken A oben links, B oben rechts, C unten links und D unten rechts einlernen.")

    direction = 1 if turns[0] > 0 else -1
    center = tuple(sum(point[axis] for point in frame) / 4 for axis in (0, 1))
    top_length = math.dist(a, b)
    ux, uy = (b[0] - a[0]) / top_length, (b[1] - a[1]) / top_length
    vx, vy = -direction * uy, direction * ux
    left, top, width, height = drawing.view_box
    cos, sin = ((1, 0), (0, 1), (-1, 0), (0, -1))[SVG_ROTATIONS.index(rotation)]
    if sin:
        half_width, half_height = height / 2, width / 2
    else:
        half_width, half_height = width / 2, height / 2
    if min(half_width, half_height) <= 0:
        raise ValueError("SVG-viewBox ist zu klein.")

    # An jeder Blattkante muss die gesamte zentrierte SVG-Fläche den Rand einhalten.
    edges_in_sheet = []
    for start, end in edges(frame):
        length = math.dist(start, end)
        nx = direction * (end[1] - start[1]) / length
        ny = -direction * (end[0] - start[0]) / length
        available = direction * cross(start, end, center) / length - margin - 0.001
        right, down = nx * ux + ny * uy, nx * vx + ny * vy
        extent = half_width * abs(right) + half_height * abs(down)
        edges_in_sheet.append((right, down, available, extent))
    if any(available <= 0 for _, _, available, _ in edges_in_sheet):
        raise ValueError("Der eingestellte SVG-Rand lässt keinen Platz für das Motiv.")
    scale = min(available / extent for _, _, available, extent in edges_in_sheet if extent > 0)
    if not math.isfinite(scale):
        raise ValueError("SVG-viewBox ist zu klein.")
    scale *= percentage / 100
    limits = tuple((nx, ny, available - extent * scale) for nx, ny, available, extent in edges_in_sheet)
    if not svg_offset_fits(offset, limits):
        raise ValueError("Motiv überschreitet den eingestellten Blattrand. Position oder Größe korrigieren.")
    center = (center[0] + offset[0] * ux + offset[1] * vx,
              center[1] + offset[0] * uy + offset[1] * vy)
    x_mid, y_mid = left + width / 2, top + height / 2

    def mapped(x, y):
        x, y = x - x_mid, y - y_mid
        u, v = scale * (cos * x - sin * y), scale * (sin * x + cos * y)
        return xy((center[0] + u * ux + v * vx, center[1] + u * uy + v * vy))

    strokes = []
    for index, stroke in enumerate(drawing.strokes, 1):
        points = tuple(mapped(*point) for point in stroke)
        if any(math.dist(start, end) < 0.01 for start, end in zip(points, points[1:])):
            raise ValueError(f"SVG-Strich {index} hat ein Segment unter 0,01 mm. Motiv größer einstellen oder SVG vereinfachen.")
        validate_path(points, frame)
        strokes.append(points)
    return SvgPlacement(tuple(strokes), 2 * half_width * scale, 2 * half_height * scale,
                        center, (ux, uy), (vx, vy), limits)


@dataclass(frozen=True)
class Plot:
    left: float
    top: float
    width: float
    height: float
    x_min: float
    y_min: float
    scale: float

    def to_screen(self, x, y):
        return self.left + (x - self.x_min) * self.scale, self.top + self.height - (y - self.y_min) * self.scale

    def to_world(self, x, y):
        return self.x_min + (x - self.left) / self.scale, self.y_min + (self.top + self.height - y) / self.scale

    def contains(self, x, y):
        return self.left <= x <= self.left + self.width and self.top <= y <= self.top + self.height


def plot_bounds(width, height, points):
    left, top = 66, 17
    width, height = max(width - left - 26, 30), max(height - top - 38, 30)
    xs, ys = zip(*points) if points else ((0, 100), (0, 100))
    x_span, y_span = max(max(xs) - min(xs), 1), max(max(ys) - min(ys), 1)
    scale = min(width / (x_span * 1.30), height / (y_span * 1.30))
    x_min = (min(xs) + max(xs) - width / scale) / 2
    y_min = (min(ys) + max(ys) - height / scale) / 2
    return Plot(left, top, width, height, x_min, y_min, scale)


def grid_ticks(start, span, scale):
    desired = 64 / scale
    decade = 10 ** math.floor(math.log10(desired))
    step = next(factor * decade for factor in (1, 2, 5, 10) if factor * decade >= desired)
    return (index * step for index in range(math.ceil(start / step), math.floor((start + span) / step) + 1))


def clip_to_plot(a, b, plot):
    lo, hi = 0.0, 1.0
    delta = (b[0] - a[0], b[1] - a[1])
    for coordinate, direction, low, high in zip(
        a, delta, (plot.left, plot.top), (plot.left + plot.width, plot.top + plot.height)
    ):
        if direction == 0:
            if not low <= coordinate <= high:
                return None
            continue
        enter, leave = sorted(((low - coordinate) / direction, (high - coordinate) / direction))
        lo, hi = max(lo, enter), min(hi, leave)
        if lo > hi:
            return None
    return tuple((a[0] + t * delta[0], a[1] + t * delta[1]) for t in (lo, hi))


def height_settings(fahr_z, schreib_z, rotation, draw):
    travel, r = round(number(fahr_z), 4), round(number(rotation), 4)
    if not 10 <= travel <= 235:
        raise ValueError("Fahr-Z muss beim M1 zwischen 10 und 235 mm liegen.")
    if not draw:
        return travel, None, r
    writing = round(number(schreib_z), 4)
    if not 10 <= writing <= 235:
        raise ValueError("Schreib-Z muss beim M1 zwischen 10 und 235 mm liegen.")
    if travel - writing <= MIN_HEIGHT_DIFFERENCE:
        raise ValueError("Fahr-Z muss mehr als 0,2 mm über Schreib-Z liegen. Beide Höhen prüfen.")
    return travel, writing, r


def m1_script(path, travel_z, write_z, rotation, orientation, shape="Linie"):
    def xyzr(point, z):
        return ", ".join(f"{value:.4f}" for value in (*point, z, rotation))

    height = travel_z if write_z is None else write_z
    points = "\n".join(f"    ({xyzr(point, height)})," for point in path[1:])
    lower = raise_pen = ""
    if write_z is not None:
        lower = f'move_line(({xyzr(path[0], height)}), "Stift absenken")\n'
        raise_pen = f'move_line(({xyzr(path[-1], travel_z)}), "Stift anheben")\n'
    contour_tolerance = 0.2 if shape == "Linie" else 0.08
    contour = f"""{lower}contour = (
{points}
)
for index, point in enumerate(contour, 1):
    move_line(point, "{shape} %d/%d" % (index, len(contour)), xy_tolerance={contour_tolerance})
{raise_pen}"""
    return m1_program(path[0], travel_z, write_z, rotation, orientation, shape, contour_tolerance, contour)


def m1_svg_script(strokes, travel_z, write_z, rotation, orientation, buffered_speed=None):
    point_rows = []
    for stroke in strokes:
        points = [f"({x:.4f}, {y:.4f})" for x, y in stroke]
        rows = [", ".join(points[index:index + 6]) + "," for index in range(0, len(points), 6)]
        point_rows.append("    (\n        " + "\n        ".join(rows) + "\n    ),")
    drawing = "\n".join(point_rows)
    if buffered_speed is None:
        setup = ""
        traverse = """    for segment, point in enumerate(stroke[1:], 1):
        move_line(point + (height, rotation), label + " - Segment %d" % segment,
                  minimum_z=safe_z if write_z is None else None, xy_tolerance=0.08, verbose=False)
"""
    else:
        if not 1 <= buffered_speed <= 5 or int(buffered_speed) != buffered_speed:
            raise ValueError("MOVL-Tempo als ganze Zahl von 1 bis 5 % eingeben.")
        setup = buffered_movl_setup()
        traverse = "    move_buffered(stroke[1:], height, label)\n"
    contour = f"""strokes = (
{drawing}
)
travel_z = {travel_z:.4f}
write_z = {repr(write_z)}
rotation = {rotation:.4f}
safe_z = travel_z - 0.02

for index, stroke in enumerate(strokes, 1):
    label = "SVG-Strich %d/%d" % (index, len(strokes))
    print(label)
    first = stroke[0]
    last = stroke[-1]
    if index > 1:
        move_line(first + (travel_z, rotation), label + " - Anfahrt", True, safe_z, 0.08, False)
    if write_z is not None:
        move_line(first + (write_z, rotation), label + " - Stift absenken", xy_tolerance=0.08, verbose=False)
    height = travel_z if write_z is None else write_z
{traverse}    if write_z is not None:
        move_line(last + (travel_z, rotation), label + " - Stift anheben",
                  minimum_z=safe_z, xy_tolerance=0.08, verbose=False)
"""
    return m1_program(strokes[0][0], travel_z, write_z, rotation, orientation,
                      "SVG (MOVL)" if setup else SVG_MODE, 0.08, contour,
                      require_travel_height=True, setup=setup, velocity_ratio=int(buffered_speed or 1))


def buffered_movl_setup():
    return """from ctypes import byref, c_uint64

# Call the native queue API to handle failures without indefinite wrapper retries.
max_pending = 8
try:
    segment = dType.PTPCmd()
    segment.ptpMode = 2
    end_marker = dType.WAITCmd()
    end_marker.waitTime = 20
    for name in ("SetPTPCmd", "SetWAITCmd", "GetQueuedCmdCurrentIndex",
                 "SetQueuedCmdForceStopExec", "SetQueuedCmdClear"):
        if not callable(getattr(api, name)):
            raise AttributeError(name)
except AttributeError as error:
    raise RuntimeError("MOVL-Queue in dieser M1Studio-Installation nicht verfuegbar: " + str(error))


def queue_check(result, label):
    if result != 0:
        raise RuntimeError(label + ": Dobot-Fehlercode %s" % result)


def motion_index():
    index = c_uint64()
    queue_check(api.GetQueuedCmdCurrentIndex(byref(index)), "MOVL-Queue lesen")
    return index.value


def drawing_pose(height, label):
    pose = read_pose()
    if write_z is None and pose[2] < safe_z:
        raise RuntimeError(label + ": Z unter Fahrgrenze (Ist %.4f mm, Minimum %.4f mm)."
                           % (pose[2], safe_z))
    if abs(pose[2] - height) > 0.12:
        raise RuntimeError(label + ": Z weicht ab (Soll %.4f mm, Ist %.4f mm)."
                           % (height, pose[2]))
    if abs(pose[3] - rotation) > 0.3:
        raise RuntimeError(label + ": R weicht ab (Soll %.4f Grad, Ist %.4f Grad)."
                           % (rotation, pose[3]))
    return pose


def wait_for_queue(last, backlog, height, label):
    deadline = time.monotonic() + 60
    previous = -1
    while True:
        completed = motion_index()
        pose = drawing_pose(height, label)
        if last - completed <= backlog:
            return pose
        now = time.monotonic()
        if completed > previous:
            previous = completed
            deadline = now + 60
        elif now >= deadline:
            raise RuntimeError(label + ": MOVL-Queue macht keinen Fortschritt (Index %d / %d)."
                               % (completed, last))
        time.sleep(0.025)


def move_buffered(points, height, label):
    drawing_pose(height, label)
    try:
        last = motion_index()
        for x, y in points:
            wait_for_queue(last, max_pending - 1, height, label)
            segment.x, segment.y, segment.z, segment.rHead = x, y, height, rotation
            index = c_uint64()
            queue_check(api.SetPTPCmd(byref(segment), 1, byref(index)), label + " - MOVL-Segment")
            if index.value <= last:
                raise RuntimeError(label + ": MOVL-Segment hat keinen gueltigen Queue-Index.")
            last = index.value
        wait_for_queue(last, max_pending - 1, height, label)
        index = c_uint64()
        queue_check(api.SetWAITCmd(byref(end_marker), 1, byref(index)), label + " - Strichende vormerken")
        if index.value <= last:
            raise RuntimeError(label + ": Strichende hat keinen gueltigen Queue-Index.")
        pose = wait_for_queue(index.value, 0, height, label)
        target = points[-1] + (height, rotation)
        if not at_target(pose, target, (0.08, 0.08, 0.05, 0.2)):
            raise RuntimeError(label + ": Strichende nicht erreicht. Soll XYZR=(%.4f, %.4f, %.4f, %.4f), "
                               "Ist XYZR=(%.4f, %.4f, %.4f, %.4f)." % (target + tuple(pose[:4])))
    except BaseException:
        stop = api.SetQueuedCmdForceStopExec()
        clear = api.SetQueuedCmdClear()
        if stop != 0 or clear != 0:
            print("MOVL-Queue: Stopp/Leeren nicht bestaetigt (Fehler %s/%s)." % (stop, clear))
        raise


"""


def m1_program(first, travel_z, write_z, rotation, orientation, shape, contour_tolerance, contour,
               require_travel_height=False, setup="", velocity_ratio=1):
    start = ", ".join(f"{value:.4f}" for value in (*first, travel_z, rotation))
    min_z = "minimum_z=start[2] - 0.02, " if require_travel_height else ""
    mode = "Trockenlauf" if write_z is None else "Zeichnen"
    return f"""# Klassischer Dobot M1 / M1Studio - {mode}: {shape}
# Hardware-Not-Halt pruefen. Arbeitsbereich und Anfahrt muessen frei sein.
# Zeichenlauf erst nach erfolgreichem Trockenlauf und gepruefter Schreibhoehe.
import time

start = ({start})
orientation = {orientation}
tolerance = (0.2, 0.2, 0.05, 0.2)


def read_pose():
    pose = dType.GetPose(api)
    if pose is None or len(pose) < 8 or not all(abs(value) < 5000 for value in pose[:8]):
        raise RuntimeError("Keine plausible Pose. Zustand in M1Studio pruefen.")
    if abs(pose[4]) >= 85 or abs(pose[5]) >= 135 or not 10 <= pose[6] <= 235:
        raise RuntimeError("Gelenk an der Achsgrenze. Aktive Alarme in M1Studio pruefen.")
    if pose[5] * (1 if orientation == 1 else -1) <= 0:
        raise RuntimeError("Armorientierung passt nicht zur aktuellen Gelenkstellung.")
    return pose


def at_target(pose, target, window):
    return all(abs(pose[i] - target[i]) <= window[i] for i in range(4))


def move_line(target, label, skip_if_close=False, minimum_z=None, xy_tolerance=0.2, verbose=True):
    pose = read_pose()
    limits = (xy_tolerance, xy_tolerance, tolerance[2], tolerance[3])
    if (skip_if_close and at_target(pose, target, limits)
            and (minimum_z is None or pose[2] >= minimum_z)):
        return
    # Auch bei sehr kurzen Linien muss sich die Pose erkennbar dem Ziel naehern.
    window = tuple(min(limits[i], max(0.004, abs(pose[i] - target[i]) / 2))
                   if abs(pose[i] - target[i]) > 0.004 else limits[i]
                   for i in range(4))
    if verbose:
        print(label)
    dType.SetPTPCmd(api, 2, target[0], target[1], target[2], target[3], 1)
    confirmed = 0
    for _ in range(600):
        time.sleep(0.1)
        pose = read_pose()
        if at_target(pose, target, window) and (minimum_z is None or pose[2] >= minimum_z):
            confirmed += 1
            if confirmed == 3:
                return
        else:
            confirmed = 0
    raise RuntimeError(label + ": Ziel nicht bestaetigt. Soll XYZR=(%.4f, %.4f, %.4f, %.4f), "
                       "Ist XYZR=(%.4f, %.4f, %.4f, %.4f)." % (target + tuple(pose[:4])))


{setup}current = read_pose()
time.sleep(0.2)
resting_pose = read_pose()
if not at_target(resting_pose, current, (0.05, 0.05, 0.05, 0.05)):
    raise RuntimeError("Arm bewegt sich noch. Auftrag bei Stillstand starten.")
current = resting_pose
# Hoeheren Ausgangspunkt beibehalten. Absenken erfolgt erst direkt am Start.
approach_z = max(current[2], start[2])
dType.SetArmOrientation(api, orientation, 1)
dType.SetPTPCommonParams(api, {velocity_ratio}, 1, 1)
move_line((current[0], current[1], approach_z, current[3]), "Stift auf Anfahrhoehe anheben",
          True, start[2] - 0.02)
move_line((start[0], start[1], approach_z, start[3]), "Startpunkt anfahren", True,
          {min_z}xy_tolerance={contour_tolerance})
move_line(start, "Fahrhoehe am Start einstellen", True, {min_z}xy_tolerance={contour_tolerance})
{contour}print("Fertig")
"""


def decode_pose(packet):
    if len(packet) != 38 or packet[:5] != bytes.fromhex("AA AA 22 0A 00"):
        raise ValueError("Antwort ist kein GetPose-Paket des M1.")
    if sum(packet[3:]) % 256:
        raise ValueError("Prüfsumme der GetPose-Antwort stimmt nicht.")
    pose = struct.unpack("<8f", packet[5:-1])
    if not all(math.isfinite(value) for value in pose):
        raise ValueError("GetPose enthält ungültige Zahlen.")
    if any(abs(value) >= 5000 for value in pose):
        raise ValueError("GetPose enthält unplausible Werte. Zustand in M1Studio prüfen.")
    return pose[:4]


def read_pose(ip, remote_port, local_port):
    deadline = time.monotonic() + 1.2
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
        client.bind(("", local_port))
        client.sendto(POSE_REQUEST, (ip, remote_port))
        while (remaining := deadline - time.monotonic()) > 0:
            client.settimeout(remaining)
            try:
                packet, sender = client.recvfrom(4096)
            except socket.timeout:
                break
            if sender[0] == ip:
                return decode_pose(packet)
    raise ValueError("Keine GetPose-Antwort. IP und Ports prüfen oder XYZR manuell übernehmen.")


class CalibrationApp:
    def __init__(self, root):
        self.root = root
        self.rows = [[tk.StringVar() for _ in range(4)] for _ in CORNERS]
        self.line_rows = [[tk.StringVar() for _ in range(2)] for _ in range(2)]
        self.shape = tk.StringVar(value="Linie")
        self.svg_drawing = None
        self.svg_name = tk.StringVar(value="Keine SVG geöffnet")
        self.svg_margin = tk.StringVar(value="5")
        self.svg_scale = tk.StringVar(value="100")
        self.svg_rotation = tk.StringVar(value=SVG_ROTATIONS[0])
        self.svg_travel = tk.BooleanVar(value=False)
        self.svg_right = tk.StringVar(value="0")
        self.svg_down = tk.StringVar(value="0")
        self.svg_motion = tk.StringVar(value=SVG_POINTWISE)
        self.svg_speed = tk.StringVar(value="1")
        self.svg_placement = None
        self.svg_drag = None
        self.center = [tk.StringVar(), tk.StringVar()]
        self.size = tk.StringVar(value="20")
        self.angle = tk.StringVar(value="0")
        self.order = tk.StringVar(value="Automatisch")
        self.orientation = tk.StringVar()
        self.travel_z, self.write_z, self.rotation = (tk.StringVar() for _ in range(3))
        self.mode = tk.StringVar(value="Trockenlauf")
        self.ip = tk.StringVar(value="192.168.0.39")
        self.remote_port = tk.StringVar(value="12345")
        self.local_port = tk.StringVar(value="0")
        self.status = tk.StringVar(value="Vier Eckpunkte eintragen oder einzeln über LAN lesen.")
        self.details = tk.StringVar()
        self.path_details = tk.StringVar()
        self.read_buttons = []
        self.export_buttons = []
        self.profile_revision = 0
        self.selected_endpoint = 0
        self.drag_endpoint = None
        self.plot = None
        self.polygon = None
        self.redraw_pending = False

        root.title("Dobot M1 · Zeichenprogramm")
        root.geometry("1090x730")
        root.minsize(910, 630)
        root.configure(background="#eef3f8")
        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("TFrame", background="#eef3f8")
        style.configure("TLabel", background="#eef3f8", foreground="#172d40")
        style.configure("TLabelframe", background="#eef3f8")
        style.configure("TLabelframe.Label", background="#eef3f8", foreground="#172d40")
        style.configure("TRadiobutton", background="#eef3f8")
        style.configure("TButton", padding=(7, 4))
        style.configure("Primary.TButton", background="#d5e7fc")
        style.configure("Title.TLabel", font=("Segoe UI", 22, "bold"))
        style.configure("Status.TLabel", foreground="#235887")

        main = ttk.Frame(root, padding=(15, 10))
        main.pack(fill="both", expand=True)
        ttk.Label(main, text="Dobot M1 · Zeichenprogramm", style="Title.TLabel").pack(anchor="w")
        ttk.Label(main, text="Blatt kalibrieren, Form wählen oder SVG öffnen").pack(anchor="w", pady=(0, 9))

        body = ttk.Frame(main)
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)
        left = ttk.Frame(body)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        right = ttk.Frame(body)
        right.grid(row=0, column=1, sticky="nsew")
        self.build_inputs(left)
        self.build_plot(right)

        for variables in (*self.rows, *self.line_rows):
            for variable in variables:
                variable.trace_add("write", self.schedule_preview)
        for variable in (self.order, self.travel_z, self.write_z, self.rotation, self.orientation,
                         self.mode, self.shape, *self.center, self.size, self.angle,
                         self.svg_margin, self.svg_scale, self.svg_rotation, self.svg_travel,
                         self.svg_right, self.svg_down, self.svg_motion, self.svg_speed):
            variable.trace_add("write", self.schedule_preview)
        self.shape.trace_add("write", self.show_shape_controls)
        self.svg_motion.trace_add("write", self.show_speed_controls)
        self.schedule_preview()

    def build_inputs(self, left):
        points = ttk.Labelframe(left, text="Eckpunkte", padding=7)
        points.pack(fill="x", pady=(0, 7))
        for col, axis in enumerate(("X [mm]", "Y [mm]", "Z [mm]", "R [°]"), 1):
            ttk.Label(points, text=axis).grid(row=0, column=col, sticky="w", padx=2)
        for index, label in enumerate(CORNERS):
            row = index + 1
            ttk.Label(points, text=label).grid(row=row, column=0, sticky="w", padx=(0, 5))
            for col, var in enumerate(self.rows[index], 1):
                ttk.Entry(points, textvariable=var, width=9).grid(row=row, column=col, padx=2, pady=2)
            self.pose_button(points, "Lesen", label, self.rows[index], (0, 1, 2, 3)).grid(
                row=row, column=5, padx=(4, 0), pady=2
            )

        corner_tools = ttk.Frame(points)
        corner_tools.grid(row=5, column=0, columnspan=6, sticky="ew", pady=(5, 1))
        ttk.Label(corner_tools, text="Umriss").pack(side="left", padx=(0, 5))
        ttk.Combobox(corner_tools, textvariable=self.order, values=("Automatisch", *ORDERS),
                     state="readonly", width=12).pack(side="left")
        ttk.Button(corner_tools, text="Ecken einfügen", command=self.paste_corners).pack(side="right")
        ttk.Label(points, text="Für den Umriss zählen X und Y. Z und R werden mitgespeichert.",
                  wraplength=390).grid(row=6, column=0, columnspan=6, sticky="w", pady=(4, 0))

        lan = ttk.Labelframe(left, text="LAN · Positionsabfrage", padding=7)
        lan.pack(fill="x", pady=(0, 7))
        for column, (label, variable, width) in enumerate((
            ("M1-IP", self.ip, 17), ("Zielport", self.remote_port, 7),
            ("PC-Port (0 = auto)", self.local_port, 7),
        )):
            ttk.Label(lan, text=label).grid(row=0, column=column, sticky="w", padx=(0, 10))
            ttk.Entry(lan, textvariable=variable, width=width).grid(row=1, column=column, sticky="w")

        pen = ttk.Labelframe(left, text="Stiftpositionen", padding=7)
        pen.pack(fill="x", pady=(0, 7))
        for row, (label, variable, axis) in enumerate((
            ("Fahr-Z [mm]", self.travel_z, 2), ("Schreib-Z [mm]", self.write_z, 2),
            ("Werkzeugrotation R [°]", self.rotation, 3),
        )):
            ttk.Label(pen, text=label).grid(row=row, column=0, sticky="w", padx=(0, 9), pady=2)
            ttk.Entry(pen, textvariable=variable, width=10).grid(row=row, column=1, sticky="w", padx=(0, 6))
            self.pose_button(pen, "Lesen", label, (variable,), (axis,)).grid(row=row, column=2, sticky="w")
        ttk.Label(pen, text="Armorientierung").grid(row=3, column=0, sticky="w", pady=(5, 0))
        ttk.Combobox(pen, textvariable=self.orientation, values=tuple(ORIENTATIONS),
                     state="readonly", width=9).grid(row=3, column=1, sticky="w", pady=(5, 0))

        profile = ttk.Frame(left)
        profile.pack(fill="x")
        ttk.Button(profile, text="Profil speichern", command=self.save_profile).pack(side="left")
        ttk.Button(profile, text="Profil öffnen", command=self.open_profile).pack(side="left", padx=6)
        ttk.Label(left, textvariable=self.status, style="Status.TLabel", wraplength=392,
                  justify="left").pack(anchor="w", pady=(7, 0))

    def build_plot(self, right):
        selector = ttk.Frame(right)
        selector.pack(fill="x")
        ttk.Label(selector, text="Motiv").pack(side="left", padx=(0, 6))
        ttk.Combobox(selector, textvariable=self.shape, values=(*SHAPES, SVG_MODE), state="readonly",
                     width=12).pack(side="left")
        ttk.Button(selector, text="SVG öffnen", command=self.open_svg).pack(side="left", padx=8)
        self.shape_hint = ttk.Label(right, wraplength=470)
        self.shape_hint.pack(anchor="w", pady=(4, 5))

        control_area = ttk.Frame(right)
        control_area.pack(fill="x", pady=(0, 5))
        controls = self.line_controls = ttk.Frame(control_area)
        controls.grid(row=0, column=0, sticky="w")
        for index, label in enumerate(("Start", "Ziel")):
            row = index
            ttk.Label(controls, text=label, width=6).grid(row=row, column=0, sticky="w")
            for column, axis in enumerate(("X", "Y")):
                ttk.Label(controls, text=axis).grid(row=row, column=1 + 2 * column, padx=(0, 3))
                ttk.Entry(controls, textvariable=self.line_rows[index][column], width=10).grid(
                    row=row, column=2 + 2 * column, padx=(0, 8), pady=1
                )
            ttk.Button(controls, text=f"{label} setzen", command=lambda i=index: self.pick_endpoint(i)).grid(
                row=row, column=5, padx=2
            )
        ttk.Button(controls, text="Linie leeren", command=self.clear_line).grid(row=0, column=6, padx=3)

        forms = self.shape_controls = ttk.Frame(control_area)
        forms.grid(row=0, column=0, sticky="w")
        ttk.Label(forms, text="Mitte").grid(row=0, column=0, sticky="w", padx=(0, 5))
        for column, axis in enumerate(("X", "Y")):
            ttk.Label(forms, text=axis).grid(row=0, column=1 + 2 * column, padx=(0, 3))
            ttk.Entry(forms, textvariable=self.center[column], width=10).grid(
                row=0, column=2 + 2 * column, padx=(0, 8), pady=1
            )
        self.size_label = ttk.Label(forms)
        self.size_label.grid(row=1, column=0, columnspan=2, sticky="w", padx=(0, 4))
        ttk.Entry(forms, textvariable=self.size, width=10).grid(row=1, column=2, sticky="w")
        self.angle_label = ttk.Label(forms, text="Drehung [°]")
        self.angle_label.grid(row=1, column=3, sticky="w", padx=(0, 4))
        self.angle_input = ttk.Entry(forms, textvariable=self.angle, width=10)
        self.angle_input.grid(row=1, column=4, sticky="w", padx=(0, 8))

        svg = self.svg_controls = ttk.Frame(control_area)
        svg.grid(row=0, column=0, sticky="w")
        ttk.Label(svg, textvariable=self.svg_name, wraplength=450).grid(row=0, column=0, columnspan=6, sticky="w")
        for column, (label, variable) in enumerate((("Rand [mm]", self.svg_margin), ("Größe [%]", self.svg_scale))):
            ttk.Label(svg, text=label).grid(row=1, column=2 * column, padx=(0, 4), sticky="w")
            ttk.Entry(svg, textvariable=variable, width=6).grid(row=1, column=2 * column + 1, padx=(0, 10))
        ttk.Label(svg, text="Drehung").grid(row=1, column=4, padx=(0, 4))
        ttk.Combobox(svg, textvariable=self.svg_rotation, values=SVG_ROTATIONS, width=6,
                     state="readonly").grid(row=1, column=5)
        for column, (label, variable) in enumerate((("Rechts [mm]", self.svg_right), ("Runter [mm]", self.svg_down))):
            ttk.Label(svg, text=label).grid(row=2, column=2 * column, padx=(0, 4), sticky="w")
            ttk.Entry(svg, textvariable=variable, width=6).grid(row=2, column=2 * column + 1, padx=(0, 10))
        ttk.Button(svg, text="Zentrieren", command=self.center_svg).grid(row=2, column=4, columnspan=2, sticky="w")

        motion = ttk.Frame(svg)
        motion.grid(row=3, column=0, columnspan=6, sticky="w", pady=(3, 0))
        ttk.Label(motion, text="Fahrmodus").pack(side="left", padx=(0, 5))
        ttk.Combobox(motion, textvariable=self.svg_motion, values=(SVG_POINTWISE, SVG_BUFFERED),
                     width=13, state="readonly").pack(side="left")
        ttk.Label(motion, text="Tempo [%]").pack(side="left", padx=(8, 4))
        self.svg_speed_input = ttk.Entry(motion, textvariable=self.svg_speed, width=5)
        self.svg_speed_input.pack(side="left")
        self.show_speed_controls()
        ttk.Checkbutton(svg, text="Fahrwege anzeigen", variable=self.svg_travel).grid(
            row=4, column=0, columnspan=6, sticky="w")
        self.preview = tk.Canvas(right, bg="#fff", height=270, highlightthickness=1,
                                 highlightbackground="#bccbd9", cursor="crosshair")
        self.preview.pack(fill="both", expand=True)
        self.preview.bind("<Configure>", self.schedule_preview)
        self.preview.bind("<Button-1>", self.plot_press)
        self.preview.bind("<B1-Motion>", self.plot_drag)
        self.preview.bind("<ButtonRelease-1>", self.end_plot_drag)
        self.show_shape_controls()

        ttk.Label(right, textvariable=self.details, wraplength=460, justify="left").pack(anchor="w", pady=(5, 0))
        ttk.Label(right, textvariable=self.path_details, wraplength=460, justify="left").pack(anchor="w", pady=(3, 0))

        mode = ttk.Frame(right)
        mode.pack(fill="x", pady=(5, 3))
        for label in ("Trockenlauf", "Zeichnen"):
            ttk.Radiobutton(mode, text=label, value=label, variable=self.mode).pack(side="left", padx=(0, 10))
        actions = ttk.Frame(right)
        actions.pack(fill="x")
        for text, command in (("M1Studio-Script speichern", self.export_script), ("Script kopieren", self.copy_script)):
            button = ttk.Button(actions, text=text, command=command, style="Primary.TButton")
            button.pack(side="left", padx=(0, 7))
            self.export_buttons.append(button)

    def show_shape_controls(self, *_args):
        self.drag_endpoint = None
        self.svg_drag = None
        shape = self.shape.get()
        for group in (self.line_controls, self.shape_controls, self.svg_controls):
            group.grid_remove()
        self.preview.configure(cursor="arrow" if shape == SVG_MODE else "crosshair")
        if shape == SVG_MODE:
            self.svg_controls.grid()
            self.shape_hint.configure(text="Motiv im Blatt ziehen oder Verschiebung in Millimetern eingeben.")
            return
        if shape == "Linie":
            self.line_controls.grid()
            self.shape_hint.configure(text="Start und Ziel anklicken oder die Marker ziehen.")
            return
        self.shape_controls.grid()
        self.shape_hint.configure(text="Mitte im Diagramm anklicken oder den Mittelpunkt ziehen.")
        self.size_label.configure(text="Durchmesser [mm]" if shape == "Kreis" else "Seite [mm]")
        for widget in (self.angle_label, self.angle_input):
            if shape == "Kreis":
                widget.grid_remove()
            else:
                widget.grid()

    def show_speed_controls(self, *_args):
        self.svg_speed_input.configure(state="normal" if self.svg_motion.get() == SVG_BUFFERED else "disabled")

    def center_svg(self):
        self.svg_drag = None
        self.svg_right.set("0")
        self.svg_down.set("0")

    def open_svg(self):
        path = filedialog.askopenfilename(title="SVG-Zeichnung öffnen", filetypes=[("SVG-Datei", "*.svg")])
        if not path:
            return
        try:
            drawing = load_svg(Path(path))
        except (OSError, ValueError) as error:
            messagebox.showerror("SVG öffnen", f"Die SVG konnte nicht geöffnet werden.\n{error}")
            return
        self.svg_drawing = drawing
        self.svg_name.set(Path(path).name)
        self.center_svg()
        self.mode.set("Trockenlauf")
        self.shape.set(SVG_MODE)
        self.schedule_preview()
        self.status.set(f"SVG geladen · {len(drawing.strokes)} Stiftstriche")

    def pose_button(self, parent, title, label, variables, axes):
        button = ttk.Button(parent, text=title, command=lambda: self.capture(label, variables, axes))
        self.read_buttons.append(button)
        return button

    def schedule_preview(self, *_args):
        if not self.redraw_pending:
            self.redraw_pending = True
            self.root.after_idle(self.update_preview)

    def corner_points(self):
        points = {}
        for key, row in zip("ABCD", self.rows):
            try:
                points[key] = xy(var.get() for var in row[:2])
            except ValueError:
                pass
        return points

    def line_points(self):
        points = []
        for row in self.line_rows:
            try:
                points.append(xy(var.get() for var in row))
            except ValueError:
                points.append(None)
        return points

    def shape_center(self):
        try:
            return xy(var.get() for var in self.center)
        except ValueError:
            return None

    def selected_path(self):
        shape = self.shape.get()
        if shape == "Linie":
            start, end = self.line_points()
            if start is None or end is None:
                missing = "Start" if start is None else "Ziel"
                raise ValueError(f"{missing} im Diagramm setzen.")
            return start, end
        center = self.shape_center()
        if center is None:
            raise ValueError("Mitte im Diagramm anklicken.")
        size = number(self.size.get())
        angle = 0 if shape == "Kreis" else number(self.angle.get())
        return shape_path(shape, center, size, angle)

    def selected_svg(self, corners):
        if self.svg_drawing is None:
            raise ValueError("Eine SVG-Zeichnung öffnen.")
        return place_svg(self.svg_drawing, corners, number(self.svg_margin.get()),
                         number(self.svg_scale.get()), self.svg_rotation.get(),
                         (number(self.svg_right.get()), number(self.svg_down.get())))

    def selected_buffered_speed(self):
        if self.svg_motion.get() != SVG_BUFFERED:
            return None
        speed = number(self.svg_speed.get())
        if not 1 <= speed <= 5 or int(speed) != speed:
            raise ValueError("MOVL-Tempo als ganze Zahl von 1 bis 5 % eingeben.")
        return int(speed)

    def update_preview(self):
        self.redraw_pending = False
        corners = self.corner_points()
        path = ()
        svg = None
        self.polygon = None
        order = ""
        geometry_error = ""
        shape = self.shape.get()
        try:
            if len(corners) < 4:
                raise ValueError("Vier Ecken mit X und Y eintragen.")
            if shape == SVG_MODE:
                self.polygon, order = outline(corners, ORDERS[0])
                svg = self.selected_svg(corners)
            else:
                self.polygon, order = outline(corners, self.order.get())
                path = self.selected_path()
                try:
                    validate_path(path, self.polygon)
                except ValueError:
                    if shape == "Linie":
                        raise
                    raise ValueError("Die Kontur passt nicht in den Umriss. Mitte oder Größe ändern.") from None
        except ValueError as error:
            geometry_error = str(error)
        self.svg_placement = svg
        self.draw_plot(corners, path, svg, geometry_error)
        if geometry_error:
            self.details.set(geometry_error)
        elif svg:
            length = sum(math.dist(a, b) for stroke in svg.strokes for a, b in zip(stroke, stroke[1:]))
            self.details.set(f"SVG-Fläche {svg.width:.1f} × {svg.height:.1f} mm · "
                             f"{len(svg.strokes)} Striche · {length:.1f} mm Zeichenweg")
        else:
            length = sum(math.dist(a, b) for a, b in zip(path, path[1:]))
            self.details.set(f"Umriss {order} · Bahnlänge {length:.2f} mm")
        state = "disabled"
        self.path_details.set("")
        if not geometry_error:
            try:
                travel, writing, rotation = self.motion_settings()
                if svg:
                    self.selected_buffered_speed()
            except ValueError as error:
                self.path_details.set(str(error))
            else:
                x, y = svg.strokes[0][0] if svg else path[0]
                heights = f"Fahr-Z {travel:.4f}"
                if writing is not None:
                    heights += f"   Schreib-Z {writing:.4f}"
                self.path_details.set(
                    f"Automatische Anfahrt   X {x:.4f}   Y {y:.4f}   R {rotation:.4f}\n{heights}"
                )
                state = "normal"
        for button in self.export_buttons:
            button.configure(state=state)

    def draw_plot(self, corners, path, svg, geometry_error):
        canvas = self.preview
        canvas.delete("all")
        plot = plot_bounds(canvas.winfo_width(), canvas.winfo_height(), tuple(corners.values()))
        self.plot = plot
        left, right = plot.left, plot.left + plot.width
        top, bottom = plot.top, plot.top + plot.height
        contour = []
        if self.polygon:
            contour = [value for point in self.polygon for value in plot.to_screen(*point)]
            canvas.create_polygon(*contour, fill="#e6f1fd", outline="")
        for x in grid_ticks(plot.x_min, plot.width / plot.scale, plot.scale):
            px, _ = plot.to_screen(x, 0)
            canvas.create_line(px, top, px, bottom, fill="#e5edf4")
            canvas.create_text(px, bottom + 12, text=f"{x:g}", fill="#40566b")
        for y in grid_ticks(plot.y_min, plot.height / plot.scale, plot.scale):
            _, py = plot.to_screen(0, y)
            canvas.create_line(left, py, right, py, fill="#e5edf4")
            canvas.create_text(left - 8, py, text=f"{y:g}", anchor="e", fill="#40566b")
        canvas.create_line(left, bottom, right, bottom, fill="#506b85", arrow="last")
        canvas.create_line(left, bottom, left, top, fill="#506b85", arrow="last")
        canvas.create_text(right, bottom + 27, text="X [mm]", anchor="e", fill="#172d40")
        canvas.create_text(9, 9, text="Y [mm]", anchor="nw", fill="#172d40")

        if contour:
            canvas.create_line(*contour, *contour[:2], fill="#467aa9", width=2)
        if corners:
            cx = sum(p[0] for p in corners.values()) / len(corners)
            cy = sum(p[1] for p in corners.values()) / len(corners)
            for label, point in corners.items():
                px, py = plot.to_screen(*point)
                canvas.create_oval(px - 3, py - 3, px + 3, py + 3, fill="#285d8b", outline="")
                anchor = "w" if point[0] >= cx else "e"
                canvas.create_text(px + (7 if anchor == "w" else -7), py + (-7 if point[1] >= cy else 7),
                                   text=label, anchor=anchor, fill="#254d70")
        color = "#087966" if not geometry_error else "#a44531"
        if self.shape.get() == SVG_MODE:
            if svg:
                self.draw_svg(svg.strokes)
            return
        if self.shape.get() != "Linie":
            self.draw_shape(path, color)
            return
        start, end = self.line_points()
        shown = []
        for label, point, offset in (("Start", start, -13), ("Ziel", end, 13)):
            if point is not None:
                px, py = plot.to_screen(*point)
                if plot.contains(px, py):
                    shown.append((label, px, py, offset))
        if len(shown) == 2:
            canvas.create_line(*shown[0][1:3], *shown[1][1:3], fill=color, width=3, arrow="last")
        for label, px, py, offset in shown:
            canvas.create_oval(px - 5, py - 5, px + 5, py + 5, fill=color, outline="#fff")
            canvas.create_text(px, py + offset, text=label, fill=color)

    def draw_svg(self, strokes):
        canvas = self.preview
        if self.svg_travel.get():
            for current, following in zip(strokes, strokes[1:]):
                canvas.create_line(*self.plot.to_screen(*current[-1]), *self.plot.to_screen(*following[0]),
                                   fill="#71839b", dash=(4, 4))
        for stroke in strokes:
            screen = [value for point in stroke for value in self.plot.to_screen(*point)]
            canvas.create_line(*screen, fill="#142b3e", width=2, capstyle="round", joinstyle="round")
        x, y = self.plot.to_screen(*strokes[0][0])
        canvas.create_oval(x - 3, y - 3, x + 3, y + 3, fill="#087966", outline="#fff")

    def draw_shape(self, path, color):
        canvas = self.preview
        plot = self.plot
        if path:
            screen = [plot.to_screen(*point) for point in path]
            # Zum Diagrammrand beschneiden; auch zu große Formen bleiben in der Vorschau erkennbar.
            for a, b in zip(screen, screen[1:]):
                visible = clip_to_plot(a, b, plot)
                if visible:
                    canvas.create_line(*visible, fill=color, width=3)
            px, py = screen[0]
            if plot.contains(px, py):
                canvas.create_oval(px - 4, py - 4, px + 4, py + 4, fill=color, outline="#fff")
                canvas.create_text(px + 8, py - 9, text="Start", anchor="w", fill=color)
        center = self.shape_center()
        if center is not None:
            x, y = plot.to_screen(*center)
            if plot.contains(x, y):
                canvas.create_line(x - 5, y, x + 5, y, fill=color, width=2)
                canvas.create_line(x, y - 5, x, y + 5, fill=color, width=2)

    def pick_endpoint(self, index):
        self.selected_endpoint = index
        self.status.set(f"{('Start', 'Ziel')[index]} im Diagramm anklicken.")

    def clear_line(self):
        for row in self.line_rows:
            for var in row:
                var.set("")
        self.pick_endpoint(0)

    def place_endpoint(self, index, event):
        if not self.plot.contains(event.x, event.y):
            return False
        point = xy(self.plot.to_world(event.x, event.y))
        if not inside(point, self.polygon):
            return False
        for var, value in zip(self.line_rows[index], point):
            var.set(f"{value:.4f}")
        return True

    def plot_press(self, event):
        if not self.polygon:
            return
        if self.shape.get() == SVG_MODE:
            placement = self.svg_placement
            if placement:
                world = self.plot.to_world(event.x, event.y)
                right, down = placement.sheet_delta(world[0] - placement.center[0], world[1] - placement.center[1])
                if abs(right) <= placement.width / 2 and abs(down) <= placement.height / 2:
                    self.svg_drag = (world, number(self.svg_right.get()), number(self.svg_down.get()))
            return
        if self.shape.get() != "Linie":
            self.place_center(event)
            return
        endpoints = self.line_points()
        for index, point in enumerate(endpoints):
            if point is not None and math.dist(self.plot.to_screen(*point), (event.x, event.y)) <= 8:
                self.drag_endpoint = index
                return
        index = self.selected_endpoint
        if self.place_endpoint(index, event):
            self.selected_endpoint = 1 - index
            if endpoints[1 - index] is None:
                self.pick_endpoint(1 - index)
            else:
                self.status.set("Linie gesetzt. Marker zum Verschieben ziehen.")
        else:
            self.status.set("Punkt innerhalb des Umrisses anklicken.")

    def plot_drag(self, event):
        if not self.polygon:
            return
        if self.shape.get() == SVG_MODE:
            placement = self.svg_placement
            if self.svg_drag and placement:
                (start_x, start_y), right, down = self.svg_drag
                x, y = self.plot.to_world(event.x, event.y)
                dx, dy = placement.sheet_delta(x - start_x, y - start_y)
                right, down = clamp_svg_offset((right + dx, down + dy), placement.limits)
                self.svg_right.set(f"{right:.4f}")
                self.svg_down.set(f"{down:.4f}")
            return
        if self.shape.get() != "Linie":
            self.place_center(event)
        elif self.drag_endpoint is not None:
            self.place_endpoint(self.drag_endpoint, event)

    def end_plot_drag(self, _event):
        self.svg_drag = None
        self.drag_endpoint = None

    def place_center(self, event):
        if self.plot.contains(event.x, event.y):
            point = xy(self.plot.to_world(event.x, event.y))
            if inside(point, self.polygon):
                for var, value in zip(self.center, point):
                    var.set(f"{value:.4f}")

    def paste_corners(self):
        try:
            rows = [line.split() for line in self.root.clipboard_get().splitlines() if line.strip()]
            if len(rows) != 4 or any(len(row) not in (2, 4) for row in rows):
                raise ValueError
            for row in rows:
                for value in row:
                    number(value)
        except (tk.TclError, ValueError):
            self.status.set("Vier Zeilen für A, B, C, D kopieren. Pro Zeile X Y oder X Y Z R, durch Leerzeichen getrennt.")
            return
        self.profile_revision += 1
        for variables, row in zip(self.rows, rows):
            for variable, value in zip(variables, (*row, "", "")):
                variable.set(value)
        self.status.set("Eckpunkte A, B, C, D aus der Zwischenablage übernommen.")

    def capture(self, label, variables, axes):
        try:
            ip = str(ipaddress.IPv4Address(self.ip.get().strip()))
            remote_port, local_port = int(self.remote_port.get()), int(self.local_port.get())
            if not 1 <= remote_port <= 65535 or not 0 <= local_port <= 65535:
                raise ValueError
        except ValueError:
            self.status.set("Bitte die IPv4-Adresse aus M1Studio und gültige UDP-Ports eingeben.")
            return
        self.status.set(f"Lese {label} …")
        for button in self.read_buttons:
            button.state(["disabled"])
        before = [var.get() for var in variables]
        profile_revision = self.profile_revision
        response = queue.Queue(maxsize=1)

        def worker():
            try:
                response.put(read_pose(ip, remote_port, local_port))
            except (OSError, ValueError) as error:
                response.put(error)

        def finish():
            try:
                result = response.get_nowait()
            except queue.Empty:
                self.root.after(40, finish)
                return
            for button in self.read_buttons:
                button.state(["!disabled"])
            if isinstance(result, (OSError, ValueError)):
                self.status.set(str(result))
            elif self.profile_revision != profile_revision or [var.get() for var in variables] != before:
                self.status.set("Die Felder wurden inzwischen bearbeitet. Pose bei Bedarf erneut lesen.")
            else:
                for variable, axis in zip(variables, axes):
                    variable.set(f"{result[axis]:.4f}")
                self.status.set(f"{label} übernommen.")

        threading.Thread(target=worker, daemon=True).start()
        self.root.after(40, finish)

    def motion_settings(self):
        try:
            number(self.travel_z.get())
        except ValueError:
            raise ValueError("Fahr-Z einlernen oder eingeben.") from None
        if self.mode.get() == "Zeichnen":
            try:
                number(self.write_z.get())
            except ValueError:
                raise ValueError("Schreib-Z für den Zeichenlauf einlernen oder eingeben.") from None
        try:
            number(self.rotation.get())
        except ValueError:
            raise ValueError("Werkzeugrotation R einlernen oder eingeben.") from None
        if self.orientation.get() not in ORIENTATIONS:
            raise ValueError("Armorientierung aus M1Studio auswählen.")
        return height_settings(self.travel_z.get(), self.write_z.get(), self.rotation.get(),
                               self.mode.get() == "Zeichnen")

    def script(self):
        corners = self.corner_points()
        if len(corners) < 4:
            raise ValueError("Vier Ecken mit X und Y eintragen.")
        shape = self.shape.get()
        if shape == SVG_MODE:
            svg = self.selected_svg(corners)
            travel, writing, rotation = self.motion_settings()
            return m1_svg_script(svg.strokes, travel, writing, rotation, ORIENTATIONS[self.orientation.get()],
                                 self.selected_buffered_speed())
        polygon, _ = outline(corners, self.order.get())
        path = self.selected_path()
        validate_path(path, polygon)
        travel, writing, rotation = self.motion_settings()
        return m1_script(path, travel, writing, rotation, ORIENTATIONS[self.orientation.get()], shape)

    def save_profile(self):
        profile = {
            "version": 3,
            "corners": {key: [var.get() for var in row] for key, row in zip("ABCD", self.rows)},
            "line": [[var.get() for var in row] for row in self.line_rows],
            "order": self.order.get(),
            "orientation": self.orientation.get(),
            "travel_z": self.travel_z.get(),
            "write_z": self.write_z.get(),
            "rotation": self.rotation.get(),
            "shape": "Linie" if self.shape.get() == SVG_MODE else self.shape.get(),
            "center": [var.get() for var in self.center],
            "size": self.size.get(),
            "angle": self.angle.get(),
        }
        path = filedialog.asksaveasfilename(
            title="Blattprofil speichern", defaultextension=".json",
            initialfile="Dobot_M1_Blattecken.json", filetypes=[("JSON-Profil", "*.json")],
        )
        if path:
            self.write(path, json.dumps(profile, ensure_ascii=False, indent=2) + "\n")

    def open_profile(self):
        path = filedialog.askopenfilename(title="Blattprofil öffnen", filetypes=[("JSON-Profil", "*.json")])
        if not path:
            return
        try:
            profile = json.loads(Path(path).read_text(encoding="utf-8-sig"))
            version = profile["version"]
            rows = [profile["corners"][key] for key in "ABCD"]
            orientation = profile["orientation"]
            shape, center, size, angle = "Linie", ["", ""], "20", "0"
            if version == 1:
                line, order, heights = [["", ""], ["", ""]], "Automatisch", ("", "", "")
            elif version in (2, 3):
                line, order = profile["line"], profile["order"]
                heights = tuple(profile[key] for key in ("travel_z", "write_z", "rotation"))
                if version == 3:
                    shape, center, size, angle = (profile[key] for key in ("shape", "center", "size", "angle"))
            else:
                raise ValueError
            if (orientation not in ("", *ORIENTATIONS) or order not in ("Automatisch", *ORDERS)
                    or not all(isinstance(value, str) for value in heights)
                    or not isinstance(line, list) or len(line) != 2 or shape not in SHAPES
                    or not isinstance(size, str) or not isinstance(angle, str)):
                raise ValueError
            for group, columns in ((rows, 4), ([*line, center], 2)):
                for row in group:
                    if not isinstance(row, list) or len(row) != columns or not all(isinstance(value, str) for value in row):
                        raise ValueError
        except (OSError, ValueError, TypeError, KeyError):
            messagebox.showerror("Profil öffnen", "Dieses Blattprofil ist nicht lesbar oder ungültig.")
            return

        self.profile_revision += 1
        for variables, values in zip((*self.rows, *self.line_rows), (*rows, *line)):
            for variable, value in zip(variables, values):
                variable.set(value)
        for var, value in zip((self.travel_z, self.write_z, self.rotation), heights):
            var.set(value)
        for var, value in zip((*self.center, self.size, self.angle), (*center, size, angle)):
            var.set(value)
        self.shape.set(shape)
        self.orientation.set(orientation)
        self.order.set(order)
        self.mode.set("Trockenlauf")
        self.selected_endpoint = 0
        self.drag_endpoint = None
        suffix = " · Linie, Stifthöhen und R neu festlegen." if version == 1 else ""
        self.status.set(f"Profil geöffnet · {Path(path).name}{suffix}")

    def export_script(self):
        try:
            script = self.script()
        except ValueError as error:
            self.status.set(str(error))
            return
        mode = "Trockenlauf" if self.mode.get() == "Trockenlauf" else "Zeichnen"
        suffix = "_MOVL" if self.shape.get() == SVG_MODE and self.svg_motion.get() == SVG_BUFFERED else ""
        name = f"M1_{self.shape.get()}_{mode}{suffix}.script"
        path = filedialog.asksaveasfilename(
            title="M1Studio-Script speichern", defaultextension=".script",
            initialfile=name, filetypes=[("M1Studio-Script", "*.script")],
        )
        if path:
            self.write(path, script)

    def copy_script(self):
        try:
            script = self.script()
        except ValueError as error:
            self.status.set(str(error))
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(script)
        self.status.set("Script kopiert. In M1Studio im Reiter Script einfügen.")

    def write(self, path, content):
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=Path(path).parent,
                                             delete=False) as output:
                temporary = Path(output.name)
                output.write(content)
            os.replace(temporary, path)
        except OSError as error:
            messagebox.showerror("Speichern", f"Die Datei konnte nicht gespeichert werden.\n{error}")
        else:
            self.status.set(f"Gespeichert · {Path(path).name}")
        finally:
            if temporary:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass


if __name__ == "__main__":
    window = tk.Tk()
    CalibrationApp(window)
    window.mainloop()
