"""Zeichenprogramm 2.5 für den klassischen Dobot M1. Python 3.8+ mit Tkinter.

Windows: Dobot_M1_Zeichenprogramm.py (bis v2.4 hieß die Datei Dobot_M1_Blattkalibrierung.py; alte Versionen über git tag)

Erster Trockenlauf:
1. Unter Einrichtung das Blattprofil laden. Armorientierung, Referenz und
   eine über dem gesamten Blatt freie Fahrhöhe am eigenen Aufbau prüfen.
2. Unter Bearbeiten die SVG importieren. Am Motiv ziehen, mit einer Ecke
   proportional skalieren. Die orange Simulation läuft nur auf dem Bildschirm.
3. Trockenlauf wählen und das M1Studio-Script speichern. Der Trockenlauf am
   Roboter ist eine reale Bewegung. Nur mit wirksamem Not-Halt und freiem
   Arbeitsbereich in M1Studio starten. Die App selbst sendet nur GetPose.
4. Zuerst MOVL mit 1 % testen. CP mit einem zentrischen, rotationssymmetrischen
   Stift separat auf Fahrhöhe prüfen. CP erlaubt keine Vorgabe von R im Strich.
   Beim Öffnen eines Projekts ist der vorbereitete Auftrag immer ein Trockenlauf.

CP setzt die klassische M1-API, CP-fähige Firmware und die passenden ctypes-
Strukturen in M1Studio voraus. Die App nutzt keine zusätzliche Roboter-DLL.
MOVL puffert Einzelbefehle. CP plant aufeinanderfolgende CP-Ziele voraus.
Bei einer belegten UDP-Adresse, einer ausbleibenden oder ungültigen Antwort
veraltet die Anzeige. Bei Konflikten mit M1Studio die Liveabfrage ausschalten.

Quellen (klassischer M1):
https://download.dobot.cc/development-protocol/dobot-m1/pdf/en/Dobot-M1-API-Description.pdf
https://download.dobot.cc/development-protocol/dobot-m1/pdf/en/Dobot-M1-Communication-Protocol-V1.1.pdf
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
from textwrap import indent
import time
import tkinter as tk
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from bisect import bisect_left
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from Dobot_M1_SVG_Optimierung import MERGE_MM as SVG_MERGE_MM, MIN_STROKE_MM, SIMPLIFY_MM as SVG_SIMPLIFY_MM, optimize_strokes


CORNERS = ("A · oben links", "B · oben rechts", "C · unten links", "D · unten rechts")
ORDERS = ("A–B–D–C", "A–B–C–D", "A–C–B–D")
ORIENTATIONS = {"Links": 0, "Rechts": 1}
POSE_REQUEST = bytes.fromhex("AA AA 02 0A 00 F6")
EPS = 1e-7
MIN_HEIGHT_DIFFERENCE = 0.2
SHAPES = ("Linie", "Kreis", "Quadrat", "Dreieck")
CIRCLE_MAX_DEVIATION_MM = 0.03
SVG_MODE = "SVG"
VERSION = "2.5"
VERSION_SUFFIX = "v" + VERSION.replace(".", "_")
CP_ENDPOINT_XY_MM = 0.12
CP_ENDPOINT_STABILITY_MM = 0.02
CP_ENDPOINT_CORRECTION_MAX_MM = 0.5
SVG_CP = "CP · freie Drehung"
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
    sheet_u: tuple
    sheet_v: tuple

    def sheet_delta(self, dx, dy):
        return self.sheet_u[0] * dx + self.sheet_u[1] * dy, self.sheet_v[0] * dx + self.sheet_v[1] * dy

    def object_delta(self, dx, dy):
        return self.u[0] * dx + self.u[1] * dy, self.v[0] * dx + self.v[1] * dy


def svg_offset_fits(offset, limits, tolerance=0.0001):
    x, y = offset
    return all(nx * x + ny * y <= bound + tolerance for nx, ny, bound in limits)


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
    return parse_svg(data)


def parse_svg(data):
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
    style_attributes = {"id", "fill", "stroke", "stroke-width", "stroke-linecap", "stroke-linejoin"}
    path_attributes = style_attributes | {"d"}

    def pen_paths(parent, fill, stroke, depth=0):
        # Gruppen (<g>) dürfen fill/stroke an ihre Pfade vererben, aber nichts verschieben oder skalieren.
        for element in parent:
            if element.tag in (namespace + "title", namespace + "desc"):
                continue
            if element.tag == namespace + "g" and depth < 10:
                if set(element.attrib) - style_attributes:
                    raise ValueError("SVG-Gruppen dürfen nur Stiftangaben enthalten, kein transform. "
                                     "Bitte den Mittellinien-Export nutzen.")
                yield from pen_paths(element, element.get("fill", fill), element.get("stroke", stroke), depth + 1)
                continue
            if (element.tag != namespace + "path" or len(element)
                    or set(element.attrib) - path_attributes
                    or element.get("fill", fill) != "none"
                    or element.get("stroke", stroke).lower() not in ("#000000", "#000", "black")):
                raise ValueError("Erwartet werden schwarze Mittellinien-Pfade mit fill=\"none\" "
                                 "(direkt oder in einer Gruppe <g>).")
            yield element

    for element in pen_paths(root, None, ""):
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


def corners_need_swap(corners):
    """True, wenn C und D vertauscht eingelernt wurden (A, B, C, D reihum statt C unten links).

    Dann kreuzt sich der Umriss A–B–D–C, A–B–C–D dagegen nicht.
    """
    a, b, c, d = (corners[key] for key in "ABCD")
    abdc_crosses = segment_crosses(a, b, d, c) or segment_crosses(b, d, c, a)
    abcd_crosses = segment_crosses(a, b, c, d) or segment_crosses(b, c, d, a)
    return abdc_crosses and not abcd_crosses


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


def sheet_axes(frame):
    turns = [cross(start, end, frame[(index + 2) % 4])
             for index, (start, end) in enumerate(edges(frame))]
    if not (min(turns) > EPS or max(turns) < -EPS):
        raise ValueError("Für SVG die Ecken A oben links, B oben rechts, C unten links und D unten rechts einlernen.")

    direction = 1 if turns[0] > 0 else -1
    center = tuple(sum(point[axis] for point in frame) / 4 for axis in (0, 1))
    a, b = frame[:2]
    top_length = math.dist(a, b)
    ux, uy = (b[0] - a[0]) / top_length, (b[1] - a[1]) / top_length
    vx, vy = -direction * uy, direction * ux
    return center, (ux, uy), (vx, vy)


def svg_percentage(value):
    try:
        result = float(str(value).strip().replace(",", "."))
    except ValueError:
        raise ValueError("Eine positive SVG-Größe in Prozent eingeben.") from None
    if not math.isfinite(result) or result <= 0:
        raise ValueError("Eine positive SVG-Größe in Prozent eingeben.")
    return result


def svg_degrees(value):
    try:
        text = str(value).strip()
        if text.endswith("°"):
            text = text[:-1]
        angle = float(text.strip().replace(",", "."))
    except ValueError:
        raise ValueError("Drehwinkel in Grad eingeben, z. B. 32,5.") from None
    if not math.isfinite(angle):
        raise ValueError("Einen endlichen Drehwinkel eingeben.")
    return angle % 360


def svg_frame(drawing, corners, margin, rotation, inset=0.0):
    if not math.isfinite(margin) or margin < 0:
        raise ValueError("SVG-Rand ab 0 mm eingeben.")
    frame = tuple(corners[key] for key in "ABDC")
    center, sheet_u, sheet_v = sheet_axes(frame)
    direction = 1 if cross(*frame[:3]) > 0 else -1
    radians = math.radians(svg_degrees(rotation))
    cosine, sine = math.cos(radians), math.sin(radians)
    u = tuple(cosine * sheet_u[i] + sine * sheet_v[i] for i in (0, 1))
    v = tuple(-sine * sheet_u[i] + cosine * sheet_v[i] for i in (0, 1))
    width, height = drawing.view_box[2:]
    sides = []
    for start, end in edges(frame):
        length = math.dist(start, end)
        nx = direction * (end[1] - start[1]) / length
        ny = -direction * (end[0] - start[0]) / length
        available = direction * cross(start, end, center) / length - margin - inset
        right = nx * sheet_u[0] + ny * sheet_u[1]
        down = nx * sheet_v[0] + ny * sheet_v[1]
        extent = width / 2 * abs(nx * u[0] + ny * u[1]) + height / 2 * abs(nx * v[0] + ny * v[1])
        sides.append((right, down, available, extent))
    if min(side[2] for side in sides) <= 0:
        raise ValueError("Der eingestellte Rand lässt keinen Platz für das Motiv.")
    return center, sheet_u, sheet_v, u, v, sides


def svg_fit_scale(drawing, corners, margin, rotation, inset=0.0):
    sides = svg_frame(drawing, corners, margin, rotation, inset)[-1]
    return min(available / extent for _, _, available, extent in sides if extent > 0)


def place_svg(drawing, corners, margin, percentage, rotation, offset=(0.0, 0.0), preview=False):
    percentage = svg_percentage(percentage)
    center, sheet_u, sheet_v, u, v, sides = svg_frame(drawing, corners, margin, rotation)
    # A fixed scale reference keeps physical dimensions unchanged while rotating.
    scale = svg_fit_scale(drawing, corners, margin, 0) * percentage / 100
    width, height = (size * scale for size in drawing.view_box[2:])
    if not all(math.isfinite(size) and size > 0 for size in (width, height)):
        raise ValueError("SVG-Größe kann nicht dargestellt werden.")
    limits = tuple((nx, ny, available - extent * scale) for nx, ny, available, extent in sides)
    if not preview and not svg_offset_fits(offset, limits):
        raise ValueError("Motiv überschreitet den Blattrand. Rand auf 0 setzen oder Außenbereich freigeben.")
    center = tuple(center[i] + offset[0] * sheet_u[i] + offset[1] * sheet_v[i] for i in (0, 1))
    left, top, source_width, source_height = drawing.view_box
    x_mid, y_mid = left + source_width / 2, top + source_height / 2

    def mapped(x, y):
        x, y = (x - x_mid) * scale, (y - y_mid) * scale
        result = tuple(center[i] + x * u[i] + y * v[i] for i in (0, 1))
        if not all(math.isfinite(value) and abs(value) < 1e9 for value in result):
            raise ValueError("Motivkoordinaten sind für die Vorschau zu groß.")
        return tuple(round(value, 4) for value in result)

    strokes = []
    for index, stroke in enumerate(drawing.strokes, 1):
        points = tuple(mapped(*point) for point in stroke)
        if any(start == end for start, end in zip(points, points[1:])):
            raise ValueError(f"SVG-Strich {index} hat ein Segment unter der Koordinatenauflösung. Motiv größer einstellen.")
        strokes.append(points)
    return SvgPlacement(tuple(strokes), width, height, center, u, v, limits, sheet_u, sheet_v)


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


def m1_svg_script(strokes, travel_z, write_z, rotation, orientation, buffered_speed=None,
                  acceleration=1, cp=False, point_speed=1, start_stroke=1):
    if type(start_stroke) is not int or not 1 <= start_stroke <= len(strokes):
        raise ValueError(f"Startstrich als ganze Zahl von 1 bis {len(strokes)} eingeben.")
    total_strokes = len(strokes)
    remaining_strokes = strokes[start_stroke - 1:]
    if buffered_speed is None and (cp or not 1 <= point_speed <= 5 or not 1 <= acceleration <= 5):
        raise ValueError("Ungültige Parameter für den punktweisen MOVL-Modus.")
    point_rows = []
    for stroke in remaining_strokes:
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
        if not cp and not 1 <= buffered_speed <= 5:
            raise ValueError("MOVL-Tempo von 1 bis 5 % eingeben.")
        if not (1 <= acceleration <= (60 if cp else 5)) or cp and not 1 <= buffered_speed <= 20:
            raise ValueError("Bewegungsparameter außerhalb des Bereichs.")
        setup = buffered_setup(cp, buffered_speed, acceleration)
    header = f"""strokes = (
{drawing}
)
travel_z = {travel_z:.4f}
write_z = {repr(write_z)}
rotation = {rotation:.4f}
safe_z = travel_z - 0.02

"""
    if setup:
        # Anheben, Leerfahrt und Absenken laufen als eine Folge durch die Befehlsqueue.
        # Geprüft wird laufend, dass der Stift abseits von Strichende und -anfang oben ist.
        contour = header + f"""for position, stroke in enumerate(strokes):
    index = position + {start_stroke}
    label = "SVG-Strich %d/%d" % (index, {total_strokes})
    phase = label
    print(label)
    if position == 0 and write_z is not None:
        move_line(stroke[0] + (write_z, rotation), label + " - Stift absenken", xy_tolerance=0.08, verbose=False)
    height = travel_z if write_z is None else write_z
    end_pose = move_buffered(stroke[1:], height, label)
    last_completed_stroke = index
    print(label + " vollstaendig abgeschlossen")
    following = strokes[position + 1][0] if position + 1 < len(strokes) else None
    transit(end_pose, following, label)
"""
        return m1_program(remaining_strokes[0][0], travel_z, write_z, rotation, orientation,
                          "SVG (CP)" if cp else "SVG (MOVL)", 0.08, contour,
                          require_travel_height=True, setup=setup, velocity_ratio=1 if cp else buffered_speed,
                          acceleration_ratio=1 if cp else acceleration)
    lift_target = "last + (travel_z, rotation)"
    contour = header + f"""for index, stroke in enumerate(strokes, {start_stroke}):
    label = "SVG-Strich %d/%d" % (index, {total_strokes})
    phase = label
    print(label)
    first = stroke[0]
    last = stroke[-1]
    if index > {start_stroke}:
        move_line(first + (travel_z, rotation), label + " - Anfahrt", True, safe_z, 0.08, False)
    if write_z is not None:
        move_line(first + (write_z, rotation), label + " - Stift absenken", xy_tolerance=0.08, verbose=False)
    height = travel_z if write_z is None else write_z
{traverse}    if write_z is not None:
        move_line({lift_target}, label + " - Stift anheben",
                  minimum_z=safe_z, xy_tolerance=0.08, verbose=False)
    last_completed_stroke = index
    print(label + " vollstaendig abgeschlossen")
"""
    return m1_program(remaining_strokes[0][0], travel_z, write_z, rotation, orientation,
                      SVG_MODE, 0.08, contour, require_travel_height=True,
                      velocity_ratio=point_speed, acceleration_ratio=acceleration)


def buffered_setup(cp, speed, acceleration):
    settings_code = (f"continuous = {cp!r}\nfeed = {speed!r}\naccel = {acceleration!r}\n"
                     f"cp_xy_limit = {CP_ENDPOINT_XY_MM}\ncp_stability = {CP_ENDPOINT_STABILITY_MM}\n"
                     f"cp_correction_limit = {CP_ENDPOINT_CORRECTION_MAX_MM}\n")
    return settings_code + """from ctypes import byref, c_uint64

from math import hypot

# Call the native queue API to handle failures without indefinite wrapper retries.
max_pending = 8
try:
    if continuous:
        segment = dType.CPCmd()
        check_fields(segment, ("cpMode", "x", "y", "z", "velocity"))
        segment.cpMode = 1
        segment.velocity = 0
        settings = dType.CPParams()
        velocity_field = "juncitionVel" if hasattr(settings, "juncitionVel") else "junctionVel"
        check_fields(settings, ("planAcc", "acc", velocity_field, "realTimeTrack"))
        settings.planAcc = settings.acc = accel
        setattr(settings, velocity_field, feed)
        settings.realTimeTrack = 0
        for name in ("SetCPCmd", "SetCPParams", "SetQueuedCmdStopExec", "SetQueuedCmdStartExec"):
            if not callable(getattr(api, name)):
                raise AttributeError(name)
        send_segment = api.SetCPCmd
    else:
        segment = dType.PTPCmd()
        check_fields(segment, ("ptpMode", "x", "y", "z", "rHead"))
        segment.ptpMode = 2
        send_segment = api.SetPTPCmd
    end_marker = dType.WAITCmd()
    check_fields(end_marker, ("waitTime",))
    end_marker.waitTime = 20
    for name in ("SetPTPCmd", "SetWAITCmd", "GetQueuedCmdCurrentIndex",
                 "SetQueuedCmdForceStopExec", "SetQueuedCmdClear"):
        if not callable(getattr(api, name)):
            raise AttributeError(name)
except AttributeError as error:
    raise RuntimeError("Befehlsqueue in dieser M1Studio-Installation nicht verfuegbar: " + str(error))


def queue_check(result, label):
    if result != 0:
        raise RuntimeError(label + ": Dobot-Fehlercode %s" % result)


def motion_index():
    index = c_uint64()
    global last_queued_index
    read_checked(api.GetQueuedCmdCurrentIndex, (byref(index),), "Befehlsqueue lesen")
    last_queued_index = index.value
    return index.value


def drawing_pose(height, label):
    pose = read_pose()
    if write_z is None and pose[2] < safe_z:
        raise RuntimeError(label + ": Z unter Fahrgrenze (Ist %.4f mm, Minimum %.4f mm)."
                           % (pose[2], safe_z))
    if abs(pose[2] - height) > 0.12:
        raise RuntimeError(label + ": Z weicht ab (Soll %.4f mm, Ist %.4f mm)."
                           % (height, pose[2]))
    if not continuous and angle_distance(pose[3], rotation) > 0.3:
        raise RuntimeError(label + ": R weicht ab (Soll %.4f Grad, Ist %.4f Grad)."
                           % (rotation, pose[3]))
    return pose


def wait_for_queue(last, backlog, height, label):
    deadline = time.monotonic() + 60
    previous = -1
    previous_xy = None
    absolute_deadline = time.monotonic() + 900
    while True:
        completed = motion_index()
        pose = drawing_pose(height, label)
        if last - completed <= backlog:
            return pose
        now = time.monotonic()
        if now >= absolute_deadline:
            raise RuntimeError(label + ": Keine Freigabe innerhalb von 15 Minuten.")
        if completed > previous or previous_xy is None or max(abs(pose[i] - previous_xy[i]) for i in (0, 1)) > 0.03:
            previous = completed
            previous_xy = pose[:2]
            deadline = now + 60
        elif now >= deadline:
            raise RuntimeError(label + ": Befehlsqueue macht keinen Fortschritt (Index %d / %d)."
                               % (completed, last))
        time.sleep(0.025)


def move_buffered(points, height, label):
    global phase
    phase = label + " - Zeichnen"
    report(phase)
    drawing_pose(height, label)
    last = motion_index()
    completed = last
    if continuous:
        queue_check(api.SetQueuedCmdStopExec(), label + " - CP vorbereiten")
    for i, (x, y) in enumerate(points):
        if (not continuous or i >= max_pending) and last - completed >= max_pending:
            wait_for_queue(last, max_pending // 2, height, label)
            completed = motion_index()
        segment.x, segment.y, segment.z = x, y, height
        if not continuous:
            segment.rHead = rotation
        index = c_uint64()
        queue_check(send_segment(byref(segment), 1, byref(index)), label + " - Bahnsegment")
        if index.value <= last:
            raise RuntimeError(label + ": Bahnsegment hat keinen gueltigen Queue-Index.")
        last = index.value
        if continuous and i + 1 == min(len(points), max_pending):
            queue_check(api.SetQueuedCmdStartExec(), label + " - CP starten")
    wait_for_queue(last, max_pending - 1, height, label)
    index = c_uint64()
    queue_check(api.SetWAITCmd(byref(end_marker), 1, byref(index)), label + " - Strichende vormerken")
    if index.value <= last:
        raise RuntimeError(label + ": Strichende hat keinen gueltigen Queue-Index.")
    pose = wait_for_queue(index.value, 0, height, label)
    if continuous:
        return finish_cp_endpoint(points[-1], height, label)
    deadline = time.monotonic() + 2
    confirmed = 0
    target = points[-1] + (height, rotation)
    while time.monotonic() < deadline:
        confirmed = confirmed + 1 if at_target(pose, target, (0.08, 0.08, 0.05, 0.2)) else 0
        if confirmed >= 3:
            return pose
        time.sleep(0.04)
        pose = drawing_pose(height, label)
    raise RuntimeError(label + ": MOVL-Strichende nicht erreicht. Soll XYZR=(%.4f, %.4f, %.4f, %.4f), "
                       "Ist XYZR=(%.4f, %.4f, %.4f, %.4f)." % (target + tuple(pose[:4])))


def settled_endpoint(target, height, label, seconds, rotation_target=None):
    deadline = time.monotonic() + seconds
    stable_pose = None
    stable_since = time.monotonic()
    while time.monotonic() < deadline:
        pose = drawing_pose(height, label)
        if (stable_pose is None
                or hypot(pose[0] - stable_pose[0], pose[1] - stable_pose[1]) > cp_stability
                or abs(pose[2] - stable_pose[2]) > 0.01
                or angle_distance(pose[3], stable_pose[3]) > 0.1):
            stable_pose = pose
            stable_since = time.monotonic()
        stable = time.monotonic() - stable_since >= 0.3
        accurate = (hypot(pose[0] - target[0], pose[1] - target[1]) <= cp_xy_limit
                    and abs(pose[2] - height) <= 0.05
                    and (rotation_target is None or angle_distance(pose[3], rotation_target) <= 0.2))
        if stable and accurate:
            return pose, True
        time.sleep(0.05)
    # A bounded correction requires a settled tool, including Z and R.
    if time.monotonic() - stable_since < 0.3:
        raise RuntimeError(label + ": Endpunkt instabil. XYZR=(%.4f, %.4f, %.4f, %.4f)." % tuple(pose[:4]))
    return pose, False


def finish_cp_endpoint(target, height, label):
    pose, reached = settled_endpoint(target, height, label, 5)
    if reached:
        return pose
    error = hypot(pose[0] - target[0], pose[1] - target[1])
    if error > cp_correction_limit or abs(pose[2] - height) > 0.05:
        raise RuntimeError(label + ": CP-Endpunkt ausserhalb Korrekturbereich. "
                           "Soll XYZ=(%.4f, %.4f, %.4f), Ist XYZR=(%.4f, %.4f, %.4f, %.4f), "
                           "XY-Abstand %.4f mm, Maximum %.2f mm."
                           % (target + (height,) + tuple(pose[:4]) + (error, cp_correction_limit)))
    # Exactly one short MOVL at the end of this stroke, after CP has settled.
    # Preserve measured R and drawing Z. The target is the original SVG endpoint.
    print(label + ": Endpunkt einmalig mit MOVL abschliessen (%.4f mm)." % error)
    correction = dType.PTPCmd()
    correction.ptpMode = 2
    correction.x, correction.y = target
    correction.z, correction.rHead = height, pose[3]
    correction_r = pose[3]
    index = c_uint64()
    previous = motion_index()
    queue_check(api.SetPTPCmd(byref(correction), 1, byref(index)), label + " - Endpunktkorrektur")
    if index.value <= previous:
        raise RuntimeError(label + ": Ungueltiger Index der Endpunktkorrektur.")
    correction_index = index.value
    index = c_uint64()
    queue_check(api.SetWAITCmd(byref(end_marker), 1, byref(index)), label + " - Korrekturabschluss")
    if index.value <= correction_index:
        raise RuntimeError(label + ": Ungueltiger Index des Korrekturabschlusses.")
    wait_for_queue(index.value, 0, height, label)
    pose, reached = settled_endpoint(target, height, label, 5, correction_r)
    if not reached:
        raise RuntimeError(label + ": Endpunktkorrektur erfolglos. "
                           "Soll XYZ=(%.4f, %.4f, %.4f), Ist XYZR=(%.4f, %.4f, %.4f, %.4f)."
                           % (target + (height,) + tuple(pose[:4])))
    return pose


# Radius um Strichende und Strichanfang, in dem der Stift unter Fahrhoehe sein darf.
transit_radius = 0.5


def transit(end_pose, following, label):
    # Anheben, Leerfahrt und Absenken ohne Zwischenstopps als eine Queue-Folge.
    global phase, last_target
    phase = label + " - Stiftwechsel"
    moves = []
    if write_z is not None:
        lift_r = end_pose[3] if continuous else rotation
        moves.append(((end_pose[0], end_pose[1], travel_z, lift_r), "Stift anheben"))
    if following is not None:
        moves.append((following + (travel_z, rotation), "Anfahrt"))
        if write_z is not None:
            moves.append((following + (write_z, rotation), "Stift absenken"))
    if not moves:
        return
    previous = motion_index()
    for target, name in moves:
        last_target = target
        ptp.x, ptp.y, ptp.z, ptp.rHead = target
        index = c_uint64()
        queue_check(api.SetPTPCmd(byref(ptp), 1, byref(index)), label + " - " + name)
        if index.value <= previous:
            raise RuntimeError(label + " - " + name + ": Ungueltiger Queue-Index.")
        previous = index.value
    marker = c_uint64()
    queue_check(api.SetWAITCmd(byref(end_marker), 1, byref(marker)), label + " - Stiftwechsel vormerken")
    if marker.value <= previous:
        raise RuntimeError(label + ": Stiftwechsel hat keinen gueltigen Queue-Index.")
    pen_zones = [end_pose[:2]] + ([following] if following is not None else [])
    deadline = time.monotonic() + 60
    absolute_deadline = time.monotonic() + 900
    previous_index = -1
    previous_xy = None
    while True:
        completed = motion_index()
        pose = read_pose()
        if pose[2] < safe_z and all(hypot(pose[0] - p[0], pose[1] - p[1]) > transit_radius for p in pen_zones):
            raise RuntimeError(label + ": Stift waehrend der Leerfahrt unter Fahrhoehe "
                               "(Z %.4f mm bei X %.4f, Y %.4f)." % (pose[2], pose[0], pose[1]))
        if completed >= marker.value:
            break
        now = time.monotonic()
        if now >= absolute_deadline:
            raise RuntimeError(label + ": Stiftwechsel nicht innerhalb von 15 Minuten beendet.")
        if (completed > previous_index or previous_xy is None
                or max(abs(pose[i] - previous_xy[i]) for i in (0, 1, 2)) > 0.03):
            previous_index = completed
            previous_xy = pose[:3]
            deadline = now + 60
        elif now >= deadline:
            raise RuntimeError(label + ": Befehlsqueue macht beim Stiftwechsel keinen Fortschritt "
                               "(Index %d / %d)." % (completed, marker.value))
        time.sleep(0.025)
    target = moves[-1][0]
    confirmed = 0
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        confirmed = confirmed + 1 if at_target(pose, target, (0.08, 0.08, 0.05, 0.2)) else 0
        if confirmed >= 3:
            return
        time.sleep(0.04)
        pose = read_pose()
    raise RuntimeError(label + ": Stiftwechsel nicht bestaetigt. Soll XYZR=(%.4f, %.4f, %.4f, %.4f), "
                       "Ist XYZR=(%.4f, %.4f, %.4f, %.4f)." % (tuple(target) + tuple(pose[:4])))



"""


def script_runtime():
    """Helpers embedded in M1Studio scripts (compatible with Python 3.5)."""
    return r'''
import builtins
import os
import tempfile
import traceback
from datetime import datetime

log_file = None
log_path = None
last_pose = None
last_target = None
last_queued_index = None
phase = "Vorbereitung"
last_completed_stroke = 0
job_started = False


def report(*items):
    global log_file
    message = " ".join(str(item) for item in items)
    builtins.print(message)
    if log_file is not None:
        try:
            log_file.write(datetime.now().isoformat() + " " + message + "\n")
            log_file.flush()
        except (OSError, ValueError) as error:
            builtins.print("Protokolldatei nicht mehr beschreibbar: " + str(error))
            try:
                log_file.close()
            except OSError:
                pass
            log_file = None


try:
    directory = os.path.join(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir(),
                             "Dobot_M1", "Protokolle")
    os.makedirs(directory, exist_ok=True)
    log_path = os.path.join(directory, "M1_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f")
                            + "_" + str(os.getpid()) + ".log")
    log_file = open(log_path, "x", encoding="utf-8")
except OSError as error:
    report("Protokolldatei konnte nicht erstellt werden: " + str(error))
if log_file is not None:
    report("Protokoll: " + log_path)


def read_checked(function, arguments, operation):
    # Only repeat read requests. A lost write acknowledgement may refer
    # to an already queued movement and must not be resent automatically.
    for attempt in range(3):
        code = function(*arguments)
        if code == 0:
            if attempt:
                report(operation + ": Antwort nach Wiederholung erhalten.")
            return
        if attempt < 2:
            report(operation + ": Lesefehler %s, Wiederholung %d/2." % (code, attempt + 1))
            time.sleep(0.1)
    raise RuntimeError(operation + ": Keine Antwort nach 3 Leseversuchen, DLL-Fehlercode %s." % code)


def report_alarms():
    function = getattr(api, "GetAlarmsState", None)
    if not callable(function):
        report("Alarmdiagnose in dieser DLL nicht verfuegbar.")
        return
    try:
        from ctypes import c_ubyte, c_uint32
        state = (c_ubyte * 32)()
        length = c_uint32()
        code = function(state, byref(length), len(state))
        if code != 0:
            report("Alarmdiagnose: DLL-Fehlercode %s." % code)
            return
        if length.value > len(state):
            report("Alarmdiagnose: Unerwartete Laenge %s." % length.value)
            return
        ids = [i * 8 + bit for i in range(length.value)
               for bit in range(8) if state[i] & (1 << bit)]
        report("Controller-Alarme (IDs): " + repr(ids))
    except Exception as error:
        report("Alarmdiagnose fehlgeschlagen: " + str(error))
'''


def m1_program(first, travel_z, write_z, rotation, orientation, shape, contour_tolerance, contour,
               require_travel_height=False, setup="", velocity_ratio=1, acceleration_ratio=1):
    start = ", ".join(f"{value:.4f}" for value in (*first, travel_z, rotation))
    min_z = "minimum_z=start[2] - 0.02, " if require_travel_height else ""
    mode = "Trockenlauf" if write_z is None else "Zeichnen"
    cp_configuration = ('checked(api.SetCPParams(byref(settings), 0, byref(c_uint64())), "CP-Parameter")\n'
                        if shape == "SVG (CP)" else "")
    program = f"""# Dobot Zeichenprogramm v{VERSION} / Klassischer Dobot M1 / M1Studio - {mode}: {shape}
# Hardware-Not-Halt pruefen. Arbeitsbereich und Anfahrt muessen frei sein.
# Zeichenlauf erst nach erfolgreichem Trockenlauf und gepruefter Schreibhoehe.
import time
import struct
from ctypes import byref, c_uint64, sizeof, string_at
{script_runtime()}
report("Dobot M1 Zeichenauftrag v{VERSION}")

start = ({start})
orientation = {orientation}
tolerance = (0.2, 0.2, 0.05, 0.2)


def checked(code, operation):
    if code != 0:
        raise RuntimeError(operation + ": DLL-Fehlercode %s" % code)


def check_fields(obj, fields):
    for field in fields:
        if not hasattr(type(obj), field):
            raise RuntimeError("M1Studio-DLL: Feld fehlt: " + field)


def angle_distance(a, b):
    return abs((a - b + 180) % 360 - 180)


def read_pose():
    global last_pose
    data = dType.Pose()
    if sizeof(data) != 32:
        raise RuntimeError("Unerwartetes Pose-Format. Klassische M1-DLL pruefen.")
    read_checked(api.GetPose, (byref(data),), "GetPose")
    pose = struct.unpack("<8f", string_at(byref(data), 32))
    last_pose = pose
    if not all(abs(value) < 5000 for value in pose):
        raise RuntimeError("Keine plausible Pose. Zustand in M1Studio pruefen.")
    if abs(pose[4]) >= 85 or abs(pose[5]) >= 135 or not 10 <= pose[6] <= 235:
        raise RuntimeError("Gelenk an der Achsgrenze. Aktive Alarme in M1Studio pruefen.")
    if pose[5] * (1 if orientation == 1 else -1) <= 0:
        raise RuntimeError("Armorientierung passt nicht zur aktuellen Gelenkstellung.")
    return pose


def at_target(pose, target, window):
    return all(abs(pose[i] - target[i]) <= window[i] for i in range(3)) and angle_distance(pose[3], target[3]) <= window[3]


def move_line(target, label, skip_if_close=False, minimum_z=None, xy_tolerance=0.2, verbose=True):
    global phase, last_target, last_queued_index
    phase, last_target = label, target
    pose = read_pose()
    limits = (xy_tolerance, xy_tolerance, tolerance[2], tolerance[3])
    if (skip_if_close and at_target(pose, target, limits)
            and (minimum_z is None or pose[2] >= minimum_z)):
        return
    # Keep the documented application tolerance for short residual moves.
    # Queue completion and three actual pose samples still confirm the target.
    report(label + ": Soll XYZR=(%.4f, %.4f, %.4f, %.4f)." % target)
    ptp.x, ptp.y, ptp.z, ptp.rHead = target
    index = c_uint64()
    checked(api.SetPTPCmd(byref(ptp), 1, byref(index)), label)
    previous_index = last_queued_index
    if index.value == 0 or (previous_index is not None and index.value <= previous_index):
        raise RuntimeError(label + ": Ungueltiger Bewegungsindex.")
    observed_index = previous_index
    last_queued_index = index.value
    confirmed = 0
    deadline = time.monotonic() + 60
    previous_pose = pose
    absolute_deadline = time.monotonic() + 900
    while time.monotonic() < min(deadline, absolute_deadline):
        time.sleep(0.05)
        pose = read_pose()
        if not at_target(pose, previous_pose, (0.03, 0.03, 0.03, 0.1)):
            previous_pose = pose
            deadline = time.monotonic() + 60
        current_index = c_uint64()
        read_checked(api.GetQueuedCmdCurrentIndex, (byref(current_index),), label + " - Queue lesen")
        if observed_index is not None and current_index.value < observed_index:
            raise RuntimeError(label + ": Befehlsqueue wurde zurueckgesetzt.")
        observed_index = current_index.value
        if current_index.value >= index.value and at_target(pose, target, limits) and (minimum_z is None or pose[2] >= minimum_z):
            confirmed += 1
            if confirmed == 3:
                return
        else:
            confirmed = 0
    raise RuntimeError(label + ": Ziel nicht bestaetigt. Soll XYZR=(%.4f, %.4f, %.4f, %.4f), "
                       "Ist XYZR=(%.4f, %.4f, %.4f, %.4f)." % (target + tuple(pose[:4])))


"""
    preflight = f"""{setup}# Resolve all symbols and validate structure members before the first motion.
for name in ("GetPose", "SetArmOrientation", "SetPTPCommonParams", "SetPTPCmd",
             "GetQueuedCmdCurrentIndex", "SetQueuedCmdForceStopExec", "SetQueuedCmdClear"):
    if not callable(getattr(api, name, None)):
        raise RuntimeError("M1Studio-DLL: Funktion fehlt: " + name)
ptp = dType.PTPCmd()
check_fields(ptp, ("ptpMode", "x", "y", "z", "rHead"))
ptp.ptpMode = 2
common = dType.PTPCommonParams()
check_fields(common, ("velocityRatio", "accelerationRatio"))
common.velocityRatio, common.accelerationRatio = {velocity_ratio}, {acceleration_ratio}
current = read_pose()
time.sleep(0.2)
resting_pose = read_pose()
if not at_target(resting_pose, current, (0.05, 0.05, 0.05, 0.05)):
    raise RuntimeError("Arm bewegt sich noch. Auftrag bei Stillstand starten.")
current = resting_pose
# Hoeheren Ausgangspunkt beibehalten. Absenken erfolgt erst direkt am Start.
approach_z = max(current[2], start[2])
"""
    motion = f"""job_started = True
{cp_configuration}checked(api.SetArmOrientation(orientation, 1, byref(c_uint64())), "Armorientierung")
parameter_index = c_uint64()
checked(api.SetPTPCommonParams(byref(common), 1, byref(parameter_index)), "MOVL-Parameter")
if not parameter_index.value:
    raise RuntimeError("Kein bestaetigter Index fuer die Bewegungsparameter.")
deadline = time.monotonic() + 8
while True:
    current_index = c_uint64()
    read_checked(api.GetQueuedCmdCurrentIndex, (byref(current_index),), "Parameterfreigabe lesen")
    if current_index.value == parameter_index.value:
        break
    if current_index.value > parameter_index.value or time.monotonic() >= deadline:
        raise RuntimeError("Parameter nicht freigegeben. Queue und weitere Auftraege in M1Studio pruefen.")
    time.sleep(0.04)
move_line((current[0], current[1], approach_z, current[3]), "Stift auf Anfahrhoehe anheben",
          True, start[2] - 0.02)
move_line((start[0], start[1], approach_z, start[3]), "Startpunkt anfahren", True,
          {min_z}xy_tolerance={contour_tolerance})
move_line(start, "Fahrhoehe am Start einstellen", True, {min_z}xy_tolerance={contour_tolerance})
{contour}print("Fertig")
"""


    # Existing script messages also go to the flushed diagnostic log.
    preflight = preflight.replace("print(", "report(")
    motion = motion.replace("print(", "report(")
    return program + "try:\n" + indent(preflight + motion, "    ") + """except BaseException as error:
    report("AUFTRAG ABGEBROCHEN: " + type(error).__name__ + ": " + str(error))
    report("Phase: " + phase)
    report("Letzter vollstaendiger SVG-Strich in diesem Lauf: " + str(last_completed_stroke))
    report("Letzte Istpose: " + repr(last_pose))
    report("Letztes MOVL-Ziel: " + repr(last_target))
    report("Letzter bekannter Queue-Index: " + repr(last_queued_index))
    report(traceback.format_exc())
    if job_started:
        for name in ("SetQueuedCmdForceStopExec", "SetQueuedCmdClear"):
            try:
                result = getattr(api, name)()
                report(name + ": DLL-Code " + str(result))
            except Exception as stop_error:
                report(name + ": " + str(stop_error))
        report_alarms()
    raise
finally:
    if log_file is not None:
        try:
            log_file.close()
        except OSError as close_error:
            builtins.print("Protokoll konnte nicht geschlossen werden: " + str(close_error))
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
            if sender == (ip, remote_port):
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
        self.svg_margin = tk.StringVar(value="0")
        self.svg_outside = tk.BooleanVar(value=False)
        self.svg_scale = tk.StringVar(value="100")
        self.svg_rotation = tk.StringVar(value=SVG_ROTATIONS[0])
        self.svg_travel = tk.BooleanVar(value=False)
        self.svg_right = tk.StringVar(value="0")
        self.svg_down = tk.StringVar(value="0")
        self.svg_motion = tk.StringVar(value=SVG_BUFFERED)
        self.svg_speed = tk.StringVar(value="1")
        self.svg_placement = None
        self.svg_drag = None
        self.svg_optimize = tk.BooleanVar(value=True)
        self.svg_min_stroke = tk.StringVar(value=f"{MIN_STROKE_MM:g}")
        self.svg_optimized_key = self.svg_optimized = self.svg_opt_stats = None
        self.center = [tk.StringVar(), tk.StringVar()]
        self.size = tk.StringVar(value="20")
        self.angle = tk.StringVar(value="0")
        self.order = tk.StringVar(value="Automatisch")
        self.orientation = tk.StringVar()
        self.travel_z, self.write_z, self.rotation = (tk.StringVar() for _ in range(3))
        self.mode = tk.StringVar(value="Trockenlauf")
        self.svg_start_stroke = tk.StringVar(value="1")
        self.ip = tk.StringVar(value="192.168.0.39")
        self.remote_port = tk.StringVar(value="12345")
        self.local_port = tk.StringVar(value="0")
        self.status = tk.StringVar(value="Vier Eckpunkte eintragen oder einzeln über LAN lesen.")
        self.details = tk.StringVar()
        self.path_details = tk.StringVar()
        self.export_buttons = []
        self.profile_revision = 0
        self.selected_endpoint = 0
        self.drag_endpoint = None
        self.plot = None
        self.polygon = None
        self.corners_swapped = False
        self.redraw_pending = False

        self.init_editor()
        root.title(f"Dobot M1 · Zeichenprogramm {VERSION}")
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
        ttk.Label(main, textvariable=self.status, style="Status.TLabel", anchor="w").pack(side="bottom", fill="x")
        tabs = ttk.Notebook(main)
        tabs.pack(fill="both", expand=True)
        edit, live, setup = (ttk.Frame(tabs, padding=8) for _ in range(3))
        for frame, title in ((edit, "Bearbeiten"), (live, "Liveansicht"), (setup, "Einrichtung")):
            tabs.add(frame, text=title)
        left, settings = ttk.Frame(setup), ttk.Frame(setup)
        left.pack(side="left", anchor="n", padx=6)
        settings.pack(side="left", anchor="n", padx=12)
        self.build_inputs(left)
        self.build_settings(settings)
        self.build_live(live)
        self.build_toolbar(edit)
        self.build_plot(edit)
        self.bind_view()
        self.root.after(100, self.live_tick)

        for variables in (*self.rows, *self.line_rows):
            for variable in variables:
                variable.trace_add("write", self.schedule_preview)
        for variable in (self.order, self.travel_z, self.write_z, self.rotation, self.orientation,
                         self.mode, self.svg_start_stroke, self.shape, *self.center, self.size, self.angle,
                         self.svg_margin, self.svg_scale, self.svg_rotation, self.svg_travel,
                         self.svg_right, self.svg_down, self.svg_motion, self.svg_speed, self.svg_outside,
                         self.svg_optimize, self.svg_min_stroke):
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

    def build_plot(self, right):
        # Reserve controls before giving the remaining height to the preview.
        footer = ttk.Frame(right)
        footer.pack(side="bottom", fill="x", pady=(5, 0))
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
        ttk.Label(svg, text="Drehung [°]").grid(row=1, column=4, padx=(0, 4))
        ttk.Combobox(svg, textvariable=self.svg_rotation, values=SVG_ROTATIONS, width=9,
                     state="normal").grid(row=1, column=5)
        for column, (label, variable) in enumerate((("Rechts [mm]", self.svg_right), ("Runter [mm]", self.svg_down))):
            ttk.Label(svg, text=label).grid(row=2, column=2 * column, padx=(0, 4), sticky="w")
            ttk.Entry(svg, textvariable=variable, width=6).grid(row=2, column=2 * column + 1, padx=(0, 10))
        ttk.Button(svg, text="Zentrieren", command=self.center_svg).grid(row=2, column=4, columnspan=2, sticky="w")

        self.build_dimensions(svg)
        ttk.Checkbutton(svg, text="Zeichnen außerhalb des Blatts erlauben", variable=self.svg_outside).grid(
            row=6, column=0, columnspan=8, sticky="w")
        ttk.Checkbutton(svg, text="Fahrwege anzeigen", variable=self.svg_travel).grid(
            row=4, column=0, columnspan=6, sticky="w")
        optimize = ttk.Frame(svg)
        optimize.grid(row=7, column=0, columnspan=8, sticky="w")
        ttk.Checkbutton(optimize, text="Bahn optimieren (Reihenfolge, Ausdünnen, Zusammenfassen)",
                        variable=self.svg_optimize).pack(side="left")
        ttk.Label(optimize, text="Mini-Striche unter [mm] weglassen").pack(side="left", padx=(10, 4))
        ttk.Entry(optimize, textvariable=self.svg_min_stroke, width=5).pack(side="left")
        self.preview = tk.Canvas(right, bg="#fff", height=100, highlightthickness=1,
                                 highlightbackground="#bccbd9", cursor="crosshair")
        self.preview.pack(fill="both", expand=True)
        self.preview.bind("<Configure>", self.schedule_preview)
        self.preview.bind("<Button-1>", self.plot_press)
        self.preview.bind("<B1-Motion>", self.plot_drag)
        self.preview.bind("<ButtonRelease-1>", self.end_plot_drag)
        ttk.Label(footer, textvariable=self.details, wraplength=850, justify="left").pack(anchor="w", pady=(5, 0))
        ttk.Label(footer, textvariable=self.path_details, wraplength=850, justify="left").pack(anchor="w", pady=(3, 0))

        mode = ttk.Frame(footer)
        mode.pack(fill="x", pady=(5, 3))
        for label in ("Trockenlauf", "Zeichnen"):
            ttk.Radiobutton(mode, text=label, value=label, variable=self.mode).pack(side="left", padx=(0, 10))
        self.resume_controls = ttk.Frame(mode)
        ttk.Label(self.resume_controls, text="SVG-Export ab Strich").pack(side="left", padx=(12, 4))
        ttk.Entry(self.resume_controls, textvariable=self.svg_start_stroke, width=5).pack(side="left")
        actions = ttk.Frame(footer)
        actions.pack(fill="x")
        for text, command in (("M1Studio-Script speichern", self.export_script), ("Script kopieren", self.copy_script)):
            button = ttk.Button(actions, text=text, command=command, style="Primary.TButton")
            button.pack(side="left", padx=(0, 7))
            self.export_buttons.append(button)
        self.show_shape_controls()

    def show_shape_controls(self, *_args):
        self.drag_endpoint = None
        self.svg_drag = None
        shape = self.shape.get()
        for group in (self.line_controls, self.shape_controls, self.svg_controls):
            group.grid_remove()
        self.preview.configure(cursor="arrow" if shape == SVG_MODE else "crosshair")
        self.resume_controls.pack_forget()
        if shape == SVG_MODE:
            self.resume_controls.pack(side="left")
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
        mode = self.svg_motion.get()
        if self.last_motion != mode:
            self.motion_presets[self.last_motion] = (self.svg_speed.get(), self.acc.get())
            self.last_motion = mode
            speed, acceleration = self.motion_presets[mode]
            self.svg_speed.set(speed)
            self.acc.set(acceleration)
        cp = mode == SVG_CP
        self.motion_units.set("CP · Übergang 1–20 mm/s · Beschl. 1–60 mm/s²" if cp else
                              "MOVL · Tempo und Beschleunigung je 1–5 %")
        self.schedule_preview()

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
        self.history.clear()
        self.future.clear()
        self.svg_cache_key = None
        self.svg_optimized_key = None
        self.svg_drawing = drawing
        self.svg_name.set(Path(path).name)
        self.fit_object(True)
        self.mode.set("Trockenlauf")
        self.svg_start_stroke.set("1")
        self.shape.set(SVG_MODE)
        self.last_transform = self.transform()
        self.schedule_preview()
        self.status.set(f"SVG geladen · {len(drawing.strokes)} Stiftstriche")

    def pose_button(self, parent, title, label, variables, axes):
        button = ttk.Button(parent, text=title, command=lambda: self.capture(label, variables, axes))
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
        self.corners_swapped = False
        if len(points) == 4 and corners_need_swap(points):
            points["C"], points["D"] = points["D"], points["C"]
            self.corners_swapped = True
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

    def selected_svg(self, corners, preview=False):
        if self.svg_drawing is None:
            raise ValueError("Eine SVG-Zeichnung öffnen.")
        key = (id(self.svg_drawing), tuple(corners.items()), self.transform(), preview, self.svg_outside.get(),
               self.svg_optimize.get(), self.svg_min_stroke.get())
        if self.svg_cache_key != key:
            value = place_svg(self.optimized_drawing(corners), corners, number(self.svg_margin.get()),
                              svg_percentage(self.svg_scale.get()), self.svg_rotation.get(),
                              (number(self.svg_right.get()), number(self.svg_down.get())), preview or self.svg_outside.get())
            self.svg_cache_key, self.svg_cache_value = key, value
        return self.svg_cache_value

    def optimized_drawing(self, corners):
        """Optimiert die SVG in ihren eigenen Einheiten; die mm-Toleranzen werden umgerechnet.

        Verschieben und Drehen ändern das Ergebnis nicht, daher hängt der Cache nur
        vom Maßstab ab und das Ziehen in der Vorschau bleibt flüssig.
        """
        drawing = self.svg_drawing
        if not self.svg_optimize.get():
            return drawing
        minimum = number(self.svg_min_stroke.get())
        if not 0 <= minimum <= 5:
            raise ValueError("Mindestlänge für Mini-Striche von 0 bis 5 mm eingeben.")
        scale = (svg_fit_scale(drawing, corners, number(self.svg_margin.get()), 0)
                 * svg_percentage(self.svg_scale.get()) / 100)
        if not math.isfinite(scale) or scale <= 0:
            raise ValueError("SVG-Größe kann nicht dargestellt werden.")
        key = (id(drawing), scale, minimum)
        if self.svg_optimized_key != key:
            strokes, stats = optimize_strokes(
                drawing.strokes, simplify_mm=SVG_SIMPLIFY_MM / scale, merge_mm=SVG_MERGE_MM / scale,
                min_stroke_mm=minimum / scale)
            self.svg_optimized_key = key
            self.svg_optimized = SvgDrawing(drawing.view_box, strokes)
            self.svg_opt_stats = (stats, scale)
        return self.svg_optimized

    def optimization_summary(self):
        if not self.svg_optimize.get() or not self.svg_opt_stats:
            return " · Bahnoptimierung aus"
        stats, scale = self.svg_opt_stats
        text = (f" · optimiert: {stats.strokes_before}→{stats.strokes_after} Striche, "
                f"{stats.points_before}→{stats.points_after} Punkte, Leerfahrt "
                f"{stats.travel_before * scale:.0f}→{stats.travel_after * scale:.0f} mm")
        if stats.merged:
            text += f", {stats.merged}× ohne Absetzen verbunden"
        if stats.removed_short:
            text += f", {stats.removed_short} Mini-Striche weggelassen"
        return text

    def selected_buffered_speed(self):
        cp = self.svg_motion.get() == SVG_CP
        speed = number(self.svg_speed.get())
        acc = number(self.acc.get())
        if not 1 <= speed <= (20 if cp else 5) or not 1 <= acc <= (60 if cp else 5):
            raise ValueError(self.motion_units.get())
        return None if self.svg_motion.get() == SVG_POINTWISE else speed

    def selected_start_stroke(self, strokes):
        try:
            index = int(self.svg_start_stroke.get())
        except ValueError:
            index = 0
        if not 1 <= index <= len(strokes):
            raise ValueError(f"Startstrich als ganze Zahl von 1 bis {len(strokes)} eingeben.")
        return index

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
                svg = self.selected_svg(corners, preview=True)
                if not self.svg_outside.get() and not svg_offset_fits((number(self.svg_right.get()), number(self.svg_down.get())), svg.limits):
                    raise ValueError("Motiv außerhalb des Zeichenbereichs · Export gesperrt")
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
        self.outside_sheet = bool(svg and not svg_offset_fits(
            (number(self.svg_right.get()), number(self.svg_down.get())), svg.limits))
        self.svg_placement = svg
        self.paths = svg.strokes if svg else ((path,) if path else ())
        self.invalid = bool(geometry_error)
        self.draw_plot(corners, path, svg, geometry_error)
        self.draw_live()
        if svg:
            for var, value in zip(self.dimensions, (svg.width, svg.height)):
                if self.root.focus_get() not in self.dim_entries:
                    var.set(f"{value:.3f}")
        if geometry_error:
            self.details.set(geometry_error)
        elif svg:
            length = sum(math.dist(a, b) for stroke in svg.strokes for a, b in zip(stroke, stroke[1:]))
            self.details.set(f"SVG-Fläche {svg.width:.1f} × {svg.height:.1f} mm · "
                             f"{len(svg.strokes)} Striche · {sum(map(len, svg.strokes))} Punkte · {length:.1f} mm Zeichenweg · "
                             f"{sum(math.dist(a[-1], b[0]) for a,b in zip(svg.strokes,svg.strokes[1:])):.1f} mm Leerfahrt"
                             + self.optimization_summary())
        else:
            length = sum(math.dist(a, b) for a, b in zip(path, path[1:]))
            self.details.set(f"Umriss {order} · Bahnlänge {length:.2f} mm")
        if self.corners_swapped:
            self.details.set(self.details.get() + " · Ecken C und D waren vertauscht und wurden automatisch getauscht")
        state = "disabled"
        self.path_details.set("")
        if not geometry_error:
            start_stroke = 1
            try:
                travel, writing, rotation = self.motion_settings()
                if svg:
                    self.selected_buffered_speed()
                    start_stroke = self.selected_start_stroke(svg.strokes)
            except ValueError as error:
                self.path_details.set(str(error))
            else:
                x, y = svg.strokes[start_stroke - 1][0] if svg else path[0]
                if start_stroke > 1:
                    self.details.set(self.details.get() + f" · Export ab Strich {start_stroke}")
                heights = f"Fahr-Z {travel:.4f}"
                if writing is not None:
                    heights += f"   Schreib-Z {writing:.4f}"
                self.path_details.set(
                    f"Automatische Anfahrt   X {x:.4f}   Y {y:.4f}   R {rotation:.4f}\n{heights}"
                )
                state = "normal"
        if self.outside_sheet and self.svg_outside.get():
            self.details.set(self.details.get() + " · Außenbereich freigegeben")
        for button in self.export_buttons:
            button.configure(state=state)

    def draw_plot(self, corners, path, svg, geometry_error):
        canvas = self.preview
        canvas.delete("all")
        plot = plot_bounds(canvas.winfo_width(), canvas.winfo_height(), tuple(corners.values()))
        plot = self.view_plot(plot)
        self.plot = plot
        left, right = plot.left, plot.left + plot.width
        top, bottom = plot.top, plot.top + plot.height
        contour = []
        if self.polygon:
            contour = [value for point in self.polygon for value in plot.to_screen(*point)]
            canvas.create_polygon(*contour, fill="#e6f1fd", outline="")
        for x in grid_ticks(plot.x_min, plot.width / plot.scale, plot.scale):
            px, _ = plot.to_screen(x, 0)
            if self.grid_on.get():
                canvas.create_line(px, top, px, bottom, fill="#e5edf4")
            canvas.create_text(px, bottom + 12, text=f"{x:g}", fill="#40566b")
        for y in grid_ticks(plot.y_min, plot.height / plot.scale, plot.scale):
            _, py = plot.to_screen(0, y)
            if self.grid_on.get():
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
                self.draw_handles(svg, geometry_error or self.outside_sheet)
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
        self.before_drag = self.transform()
        handle = self.hit_handle(event)
        if handle is not None:
            self.resize_drag = (handle, self.svg_placement, self.transform())
            return
        if not self.polygon:
            return
        if self.shape.get() == SVG_MODE:
            placement = self.svg_placement
            if placement:
                world = self.plot.to_world(event.x, event.y)
                right, down = placement.object_delta(world[0] - placement.center[0], world[1] - placement.center[1])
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
        if self.resize_drag:
            self.resize_to(event)
            return
        if not self.polygon:
            return
        if self.shape.get() == SVG_MODE:
            placement = self.svg_placement
            if self.svg_drag and placement:
                (start_x, start_y), right, down = self.svg_drag
                x, y = self.plot.to_world(event.x, event.y)
                dx, dy = placement.sheet_delta(x - start_x, y - start_y)
                right, down = right + dx, down + dy
                self.svg_right.set(f"{right:.4f}")
                self.svg_down.set(f"{down:.4f}")
            return
        if self.shape.get() != "Linie":
            self.place_center(event)
        elif self.drag_endpoint is not None:
            self.place_endpoint(self.drag_endpoint, event)

    def end_plot_drag(self, _event):
        if self.before_drag is not None:
            self.remember(self.before_drag)
        self.before_drag = self.resize_drag = None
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

    def init_editor(self):
        self.zoom = 1.0
        self.pan = (0., 0.)
        self.pan_origin = self.resize_drag = self.before_drag = None
        self.history, self.future = [], []
        self.grid_on = tk.BooleanVar(value=True)
        self.sequence = tk.BooleanVar(value=False)
        self.dimensions = [tk.StringVar(), tk.StringVar()]
        self.dim_entries = []
        self.acc = tk.StringVar(value="1")
        self.motion_units = tk.StringVar()
        self.last_motion = self.svg_motion.get()
        self.motion_presets = {mode: ("1", "1") for mode in (SVG_CP, SVG_BUFFERED, SVG_POINTWISE)}
        self.interval = tk.StringVar(value="1")
        self.live_enabled = tk.BooleanVar(value=False)
        self.live_state = tk.StringVar(value="Ausgeschaltet")
        self.live_values = tk.StringVar(value="X —     Y —     Z —     R —")
        self.sheet_position = tk.StringVar()
        self.live_stamp = tk.StringVar(value="Letzte Messung —")
        self.measurement = self.measured_at = None
        self.fresh = self.busy = False
        self.generation = 0
        self.next_read = 0
        self.response = queue.Queue()
        self.capture_request = None
        self.svg_cache_key = self.svg_cache_value = None
        self.paths = ()
        self.invalid = True
        self.sim_rate = tk.DoubleVar(value=1)
        self.sim_running = False
        self.sim_segments = []
        self.sim_lengths = []
        self.sim_position = 0
        self.sim_geometry = None
        self.sim_clock = 0
        self.last_transform = self.transform()
        self.history_timer = None

    def build_settings(self, parent):
        group = ttk.LabelFrame(parent, text="SVG-Bewegung", padding=10)
        group.pack(fill="x")
        ttk.Combobox(group, textvariable=self.svg_motion, values=(SVG_BUFFERED, SVG_CP, SVG_POINTWISE),
                     state="readonly", width=22).grid(row=0, column=0, columnspan=2, sticky="w")
        for i, (label, var) in enumerate((("Geschwindigkeit", self.svg_speed), ("Beschleunigung", self.acc)), 1):
            ttk.Label(group, text=label).grid(row=i, column=0, sticky="w")
            ttk.Entry(group, textvariable=var, width=7).grid(row=i, column=1, sticky="w")
        ttk.Label(group, textvariable=self.motion_units).grid(row=3, column=0, columnspan=2)
        ttk.Label(group, text="CP nur für einen zentrischen, rotationssymmetrischen Stift. Die Drehung R kann sich im Strich ändern.",
                  wraplength=310).grid(row=4, column=0, columnspan=2, sticky="w")
        self.show_speed_controls()
        self.acc.trace_add("write", self.schedule_preview)
        ttk.Button(parent, text="Auftragsprotokolle öffnen", command=self.open_job_logs).pack(anchor="w", pady=(10, 0))
        ttk.Label(parent, text="Live-Abstand [s] · 0,25 bis 5").pack(anchor="w", pady=(10,0))
        ttk.Entry(parent, textvariable=self.interval, width=8).pack(anchor="w")
        ttk.Label(parent, text="PC-Port 0 wählt einen freien lokalen UDP-Port. Bei Konflikten mit M1Studio die Liveabfrage ausschalten.",
                  wraplength=320).pack(anchor="w")

    def open_job_logs(self):
        folder = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / "Dobot_M1" / "Protokolle"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            os.startfile(str(folder))
        except OSError as error:
            messagebox.showerror("Protokolle öffnen", str(error))

    def build_toolbar(self, parent):
        bar = ttk.Frame(parent)
        bar.pack(fill="x")
        for label, cmd in (("Projekt öffnen", self.open_project), ("Projekt speichern", self.save_project),
                           ("Rückgängig", lambda: self.undo(False)), ("Wiederholen", lambda: self.undo(True)),
                           ("Gesamtes Blatt anzeigen", self.fit_view)):
            ttk.Button(bar, text=label, command=cmd).pack(side="left", padx=2)
        for label, var in (("mm-Raster", self.grid_on), ("Reihenfolge", self.sequence)):
            ttk.Checkbutton(bar, text=label, variable=var, command=self.schedule_preview).pack(side="left")

        bar = ttk.Frame(parent)
        bar.pack(fill="x", pady=3)
        ttk.Button(bar, text="Simulation starten", command=self.sim_start).pack(side="left")
        ttk.Button(bar, text="Simulation pausieren", command=lambda: setattr(self,"sim_running",False)).pack(side="left")
        ttk.Label(bar, text="Simulationstempo").pack(side="left", padx=5)
        ttk.Scale(bar, from_=0.25, to=8, variable=self.sim_rate).pack(side="left")
        ttk.Label(bar, text="Mausrad: Zoom   ·   Rechte Maustaste: Ansicht verschieben").pack(side="right")

    def build_dimensions(self, parent):
        bar = ttk.Frame(parent)
        bar.grid(row=3, column=0, columnspan=8, sticky="w")
        for i, title in enumerate(("Breite [mm]", "Höhe [mm]")):
            ttk.Label(bar, text=title).pack(side="left")
            e = ttk.Entry(bar, textvariable=self.dimensions[i], width=9)
            e.pack(side="left", padx=(2,8))
            self.dim_entries.append(e)
            e.bind("<Return>", lambda ev, axis=i: self.set_dimension(axis))
        for label, reset in (("Auf Blatt einpassen",False),("Transformation zurücksetzen",True)):
            ttk.Button(bar, text=label, command=lambda r=reset: self.fit_object(r)).pack(side="left")
        ttk.Label(parent, text="Maße mit Eingabe übernehmen · Versatz relativ zur Blattmitte").grid(row=5,column=0,columnspan=8,sticky="w")

    def transform(self):
        return tuple(v.get() for v in (self.svg_scale,self.svg_right,self.svg_down,self.svg_rotation,self.svg_margin))

    def set_transform(self, values):
        for var, value in zip((self.svg_scale,self.svg_right,self.svg_down,self.svg_rotation,self.svg_margin),values):
            var.set(value)

    def remember(self, before=None):
        if self.history_timer:
            self.root.after_cancel(self.history_timer)
            self.history_timer = None
        current = self.transform()
        before = self.last_transform if before is None else before
        if current != before and self.svg_drawing:
            self.history.append(before)
            self.history = self.history[-100:]
            self.future.clear()
        self.last_transform = current

    def transform_changed(self, *_):
        if self.history_timer:
            self.root.after_cancel(self.history_timer)
        self.history_timer = None if self.before_drag is not None else self.root.after(450,self.remember)

    def undo(self, redo):
        self.remember()
        source, target = (self.future,self.history) if redo else (self.history,self.future)
        if source:
            target.append(self.transform())
            self.set_transform(source.pop())
            self.last_transform = self.transform()

    def fit_object(self, reset):
        self.center_svg()
        if reset:
            self.svg_rotation.set("0°")
            self.svg_margin.set("0")
            self.svg_outside.set(False)
        self.svg_scale.set("100")
        if self.svg_drawing is not None:
            try:
                corners = self.corner_points()
                margin = number(self.svg_margin.get())
                fit = svg_fit_scale(self.svg_drawing, corners, margin, self.svg_rotation.get())
                reference = svg_fit_scale(self.svg_drawing, corners, margin, 0)
                self.svg_scale.set(f"{100 * fit / reference:.12g}")
            except (ValueError, KeyError) as error:
                self.status.set(str(error))

    def set_dimension(self, axis):
        try:
            p = self.selected_svg(self.corner_points(), preview=True)
            value = number(self.dimensions[axis].get())
            if value <= 0:
                raise ValueError("Positives Maß eingeben.")
            self.svg_scale.set("%.8f" % (svg_percentage(self.svg_scale.get()) * value / (p.width,p.height)[axis]))
            self.preview.focus_set()
        except (ValueError, KeyError) as error:
            self.status.set(str(error))

    def bind_view(self):
        c = self.preview
        c.bind("<MouseWheel>", lambda e: self.zoom_at(e,1.2 if e.delta>0 else 1/1.2))
        c.bind("<Button-4>", lambda e: self.zoom_at(e,1.2))
        c.bind("<Button-5>", lambda e: self.zoom_at(e,1/1.2))
        c.bind("<ButtonPress-3>", lambda e: setattr(self,"pan_origin",(e.x,e.y,*self.pan)))
        c.bind("<B3-Motion>", self.pan_view)
        c.bind("<Motion>", self.hover)
        for v in (self.svg_scale,self.svg_right,self.svg_down,self.svg_rotation,self.svg_margin):
            v.trace_add("write",self.transform_changed)
        for v in (self.ip,self.remote_port,self.local_port):
            v.trace_add("write",self.connection_changed)

    def view_plot(self, base):
        s = base.scale*self.zoom
        return Plot(base.left,base.top,base.width,base.height,
                    base.x_min+base.width/2*(1/base.scale-1/s)+self.pan[0],
                    base.y_min+base.height/2*(1/base.scale-1/s)+self.pan[1],s)

    def fit_view(self):
        self.zoom, self.pan = 1., (0.,0.)
        self.schedule_preview()

    def zoom_at(self, e, factor):
        if not self.plot:
            return
        before = self.plot.to_world(e.x,e.y)
        self.zoom = min(30,max(0.2,self.zoom*factor))
        c = self.preview
        base = plot_bounds(c.winfo_width(),c.winfo_height(),tuple(self.corner_points().values()))
        after = self.view_plot(base).to_world(e.x,e.y)
        self.pan = tuple(p+a-b for p,a,b in zip(self.pan,before,after))
        self.schedule_preview()

    def pan_view(self,e):
        if self.pan_origin and self.plot:
            x,y,px,py = self.pan_origin
            self.pan = px-(e.x-x)/self.plot.scale, py+(e.y-y)/self.plot.scale
            self.schedule_preview()

    def handles(self,p):
        return [tuple(p.center[i]+a*p.u[i]*p.width/2+b*p.v[i]*p.height/2 for i in (0,1))
                for a,b in ((-1,-1),(1,-1),(1,1),(-1,1))]

    def hit_handle(self,e):
        if self.svg_placement and self.plot:
            for i, point in enumerate(self.handles(self.svg_placement)):
                if math.dist(self.plot.to_screen(*point),(e.x,e.y)) <= 9:
                    return i
        return None

    def hover(self,e):
        if self.svg_placement:
            i = self.hit_handle(e)
            p = self.svg_placement
            x,y = self.plot.to_world(e.x,e.y)
            u,v = p.object_delta(x-p.center[0],y-p.center[1])
            cursor = "fleur" if abs(u)<=p.width/2 and abs(v)<=p.height/2 else "arrow"
            if i is not None:
                x,y = self.plot.to_screen(*self.handles(p)[i])
                cx,cy = self.plot.to_screen(*p.center)
                diagonal = (x - cx) * (y - cy) >= 0
                if self.root.tk.call("tk", "windowingsystem") == "win32":
                    cursor = "size_nw_se" if diagonal else "size_ne_sw"
                else:
                    cursor = "top_left_corner" if diagonal else "top_right_corner"
            self.preview.configure(cursor=cursor)

    def draw_handles(self,p,error):
        points = [self.plot.to_screen(*q) for q in self.handles(p)]
        color = "#b42c2c" if error else "#206eab"
        self.preview.create_polygon(*points,fill="",outline=color,dash=(5,3))
        for i,(x,y) in enumerate(points):
            self.preview.create_rectangle(x-4,y-4,x+4,y+4,outline=color,
                                          fill=color if self.resize_drag and self.resize_drag[0]==i else "white", activefill=color)
        if self.sequence.get():
            for i,stroke in enumerate(p.strokes,1):
                self.preview.create_text(*self.plot.to_screen(*stroke[0]),text=str(i),anchor="sw",fill="#943f00")

    def resize_to(self,e):
        i,p,initial = self.resize_drag
        corners = self.handles(p)
        anchor = corners[(i+2)%4]
        vector = tuple(a-b for a,b in zip(corners[i],anchor))
        mouse = self.plot.to_world(e.x,e.y)
        ratio = sum((x-y)*d for x,y,d in zip(mouse,anchor,vector))/sum(d*d for d in vector)
        ratio = max(1e-6, ratio)
        dx,dy = p.sheet_delta(*(d*(ratio-1)/2 for d in vector))
        self.svg_scale.set(f"{svg_percentage(initial[0])*ratio:.8f}")
        self.svg_right.set(f"{number(initial[1])+dx:.8f}")
        self.svg_down.set(f"{number(initial[2])+dy:.8f}")

    def sim_start(self):
        if self.invalid or not self.paths:
            self.status.set("Für die Simulation zuerst ein gültiges Motiv platzieren.")
            return
        if self.sim_geometry != self.paths or not self.sim_lengths or self.sim_position >= self.sim_lengths[-1]:
            self.sim_geometry = self.paths
            self.sim_lengths, self.sim_segments = [], []
            total = 0.
            prev = None
            for stroke in self.paths:
                for i,point in enumerate(stroke):
                    if prev is not None and point != prev:
                        total += math.dist(prev,point)
                        self.sim_lengths.append(total)
                        self.sim_segments.append((prev,point,i==0))
                    prev = point
            self.sim_position = 0.
        self.sim_clock = time.monotonic()
        self.sim_running = bool(self.sim_lengths)

    def sim_tick(self):
        c = self.preview
        c.delete("sim")
        if self.sim_geometry != self.paths or self.invalid:
            self.sim_running = False
            self.sim_geometry = None
            return
        if not self.sim_lengths or self.plot is None:
            return
        now = time.monotonic()
        if self.sim_running:
            self.sim_position = min(self.sim_lengths[-1],self.sim_position+(now-self.sim_clock)*25*self.sim_rate.get())
            self.sim_running = self.sim_position < self.sim_lengths[-1]
        self.sim_clock = now
        i = bisect_left(self.sim_lengths,self.sim_position)
        a,b,travel = self.sim_segments[i]
        fraction = 1-(self.sim_lengths[i]-self.sim_position)/math.dist(a,b)
        x,y = self.plot.to_screen(*(v+(w-v)*fraction for v,w in zip(a,b)))
        c.create_oval(x-4,y-4,x+4,y+4,fill="#dd7800",tags="sim")
        c.create_text(x+8,y,text="Simulation · "+("Fahrt" if travel else "Strich"),anchor="w",tags="sim",fill="#934900")

    def build_live(self,parent):
        ttk.Checkbutton(parent,text="Echte Position über LAN lesen",variable=self.live_enabled,
                        command=self.connection_changed).pack(anchor="w")
        self.pose_label = ttk.Label(parent, textvariable=self.live_values, font=("TkDefaultFont", 16, "bold"))
        self.pose_label.pack(anchor="w")
        ttk.Label(parent, textvariable=self.sheet_position).pack(anchor="w")
        ttk.Label(parent,textvariable=self.live_state).pack(anchor="w")
        ttk.Label(parent,textvariable=self.live_stamp).pack(anchor="w")
        self.live_canvas = tk.Canvas(parent,bg="white",height=350)
        self.live_canvas.pack(fill="both",expand=True)
        self.live_canvas.bind("<Configure>",lambda _:self.draw_live())

    def connection_changed(self,*_):
        self.generation += 1
        self.fresh = False
        self.next_read = 0
        self.live_state.set("Warte auf Messung" if self.live_enabled.get() else "Abfrage aus")
        if self.measurement:
            self.live_state.set(self.live_state.get()+" · letzte Messung veraltet")

    def live_period(self):
        period = number(self.interval.get())
        if not 0.25 <= period <= 5:
            raise ValueError("Abfrageabstand zwischen 0,25 und 5 Sekunden einstellen.")
        return period

    def capture(self,label,variables,axes):
        if self.capture_request:
            self.status.set("Eine Positionsübernahme läuft bereits.")
            return
        self.status.set(label + " · Position wird gelesen …")
        self.capture_request = (label,variables,axes,self.profile_revision,tuple(v.get() for v in variables),self.generation)
        self.next_read = 0
        self.start_read()

    def start_read(self):
        if self.busy:
            return
        try:
            ip = str(ipaddress.IPv4Address(self.ip.get().strip()))
            remote,local = int(self.remote_port.get()),int(self.local_port.get())
            if not 1<=remote<=65535 or not 0<=local<=65535:
                raise ValueError("Ungültige UDP-Ports.")
            period = self.live_period() if self.live_enabled.get() else 1
        except ValueError as error:
            self.live_error(str(error))
            self.capture_request = None
            self.next_read = time.monotonic()+1
            return
        generation = self.generation
        self.busy = True
        self.next_read = time.monotonic()+period
        def worker():
            try:
                result = read_pose(ip,remote,local)
            except (OSError,ValueError) as error:
                result = error
            self.response.put((generation,result,time.monotonic(),datetime.now()))
        threading.Thread(target=worker,daemon=True).start()

    def live_error(self,msg):
        self.fresh = False
        self.live_state.set(("Veraltet · " if self.measurement else "Keine Messung · ")+msg)
        if self.capture_request:
            self.status.set(msg)

    def live_tick(self):
        try:
            generation,result,stamp,wall = self.response.get_nowait()
        except queue.Empty:
            pass
        else:
            self.busy = False
            if generation==self.generation:
                if isinstance(result,Exception):
                    self.live_error(str(result))
                else:
                    self.measurement,self.measured_at,self.fresh = result,stamp,True
                    self.live_state.set("Messung empfangen")
                    self.live_values.set("X %.3f mm     Y %.3f mm     Z %.3f mm     R %.3f°" % result)
                    self.live_stamp.set("Letzte erfolgreiche Messung "+wall.strftime("%H:%M:%S"))
                    if self.capture_request:
                        label,variables,axes,rev,before,gen = self.capture_request
                        if gen==generation and rev==self.profile_revision and before==tuple(v.get() for v in variables):
                            for var,axis in zip(variables,axes):
                                var.set(f"{result[axis]:.4f}")
                            self.status.set(label+" übernommen.")
                        else:
                            self.status.set("Eingaben wurden geändert. Position bei Bedarf erneut lesen.")
                self.capture_request = None
            elif self.capture_request and self.capture_request[-1]!=self.generation:
                self.capture_request = None
        now = time.monotonic()
        if self.fresh:
            try:
                age_limit = self.live_period()+1.4
            except ValueError:
                age_limit = 1.4
            if now-self.measured_at>age_limit:
                self.live_error("Kein aktueller Messwert")
        if (self.live_enabled.get() or self.capture_request) and now>=self.next_read:
            self.start_read()
        self.pose_label.configure(foreground="#006853" if self.fresh else "#757575")
        self.update_sheet_position()
        self.draw_marker(self.preview,self.plot)
        self.draw_marker(self.live_canvas,getattr(self,"live_plot",None))
        self.sim_tick()
        self.root.after(80,self.live_tick)

    def update_sheet_position(self):
        corners = self.corner_points()
        text = ""
        if self.measurement and len(corners) == 4:
            try:
                center, u, v = sheet_axes(tuple(corners[k] for k in "ABDC"))
            except ValueError:
                pass
            else:
                dx, dy = (self.measurement[i] - center[i] for i in (0, 1))
                right = dx * u[0] + dy * u[1]
                down = dx * v[0] + dy * v[1]
                text = f"Relativ zur Blattmitte · rechts {right:.2f} mm · unten {down:.2f} mm"
                if not self.fresh:
                    text += " · veraltet"
        self.sheet_position.set(text)

    def draw_marker(self,c,plot):
        c.delete("measured")
        if not self.measurement or not plot:
            return
        pt = self.measurement[:2]
        x,y = plot.to_screen(*pt)
        outside = self.polygon and not inside(pt,self.polygon)
        x = max(plot.left,min(x,plot.left+plot.width))
        y = max(plot.top,min(y,plot.top+plot.height))
        color = "#006853" if self.fresh else "#797979"
        label = "Werkzeug" if self.fresh else "Veraltet"
        if outside:
            label += " · außerhalb des Blatts"
        elif not plot.contains(*plot.to_screen(*pt)):
            label += " · außerhalb der Ansicht"
        c.create_line(x-8,y,x+8,y,fill=color,width=2,tags="measured")
        c.create_line(x,y-8,x,y+8,fill=color,width=2,tags="measured")
        left = x > c.winfo_width()/2
        c.create_text(x+(-10 if left else 10),y,text=label,anchor="e" if left else "w",fill=color,tags="measured")

    def draw_live(self):
        c = self.live_canvas
        c.delete("all")
        self.live_plot = p = plot_bounds(c.winfo_width(),c.winfo_height(),tuple(self.corner_points().values()))
        if self.polygon:
            c.create_polygon(*[p.to_screen(*q) for q in self.polygon],fill="#e6f1fd",outline="#467aa9")
        for stroke in self.paths:
            c.create_line(*[p.to_screen(*q) for q in stroke],fill="#17394a" if not self.invalid else "#b42c2c")
        self.draw_marker(c,p)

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
            for stroke in svg.strokes:
                for point in stroke:
                    for coordinate in point:
                        number(coordinate)
            return m1_svg_script(svg.strokes, travel, writing, rotation, ORIENTATIONS[self.orientation.get()],
                                 self.selected_buffered_speed(), number(self.acc.get()),
                                 self.svg_motion.get() == SVG_CP, number(self.svg_speed.get()),
                                 self.selected_start_stroke(svg.strokes))
        polygon, _ = outline(corners, self.order.get())
        path = self.selected_path()
        validate_path(path, polygon)
        travel, writing, rotation = self.motion_settings()
        return m1_script(path, travel, writing, rotation, ORIENTATIONS[self.orientation.get()], shape)

    def project_variables(self):
        return {name:getattr(self,name) for name in (
            "svg_scale","svg_right","svg_down","svg_rotation","svg_margin","svg_motion",
            "svg_speed","acc","ip","local_port","remote_port","interval","svg_name","shape")}

    def save_project(self):
        target = filedialog.asksaveasfilename(title="Zeichenprojekt speichern", defaultextension=".json",
                    initialfile=f"Dobot_M1_Projekt_{VERSION_SUFFIX}.json",filetypes=[("Zeichenprojekt","*.json")])
        if not target:
            return
        drawing = self.svg_drawing
        project = {"application":"Dobot M1 Zeichenprogramm","version":VERSION,"profile":self.profile_data(),
                   "settings":{k:v.get() for k,v in self.project_variables().items()},
                   "view":{"zoom":self.zoom,"pan":self.pan,"grid":self.grid_on.get(),
                           "sequence":self.sequence.get(),"travel":self.svg_travel.get(),"simulation_speed":self.sim_rate.get(),"allow_outside":self.svg_outside.get(),
                           "optimize":self.svg_optimize.get(),"min_stroke":self.svg_min_stroke.get()},
                   "drawing":None if drawing is None else {"viewBox":drawing.view_box,"strokes":drawing.strokes}}
        self.write(target,json.dumps(project, ensure_ascii=False, allow_nan=False))

    def open_project(self):
        source = filedialog.askopenfilename(title="Zeichenprojekt öffnen",filetypes=[("Zeichenprojekt","*.json")])
        if not source:
            return
        try:
            if Path(source).stat().st_size>8_000_000:
                raise ValueError("Projekt ist zu groß.")
            project = json.loads(Path(source).read_text(encoding="utf-8-sig"))
            if project["application"]!="Dobot M1 Zeichenprogramm" or project["version"] not in ("2.0", "2.1", "2.2", "2.3", "2.4", VERSION):
                raise ValueError("Unbekanntes Projektformat.")
            state, view = project["settings"], project["view"]
            variables = self.project_variables()
            if not all(isinstance(state[k],str) for k in variables):
                raise ValueError("Ungültige Einstellungen.")
            svg_degrees(state["svg_rotation"])
            if (state["shape"] not in (*SHAPES,SVG_MODE)
                    or state["svg_motion"] not in (SVG_POINTWISE,SVG_BUFFERED,SVG_CP)):
                raise ValueError("Unbekannter Modus oder Drehwinkel.")
            zoom, pan = float(view["zoom"]), tuple(map(float,view["pan"]))
            if len(pan)!=2 or not all(math.isfinite(v) and abs(v)<1e9 for v in pan) or not 0.2<=zoom<=30 or not all(type(view[k]) is bool for k in ("grid","travel","sequence")):
                raise ValueError("Ungültige Ansicht.")
            sim_speed = number(view.get("simulation_speed", 1))
            if not 0.25 <= sim_speed <= 8:
                raise ValueError("Ungültiges Simulationstempo.")
            allow_outside = view.get("allow_outside", False)
            if type(allow_outside) is not bool:
                raise ValueError("Ungültige Freigabe des Außenbereichs.")
            # Projekte vor 2.5 kennen keine Bahnoptimierung: dort exakt wie gespeichert zeichnen.
            optimize = view.get("optimize", False)
            min_stroke = view.get("min_stroke", f"{MIN_STROKE_MM:g}")
            if type(optimize) is not bool or not isinstance(min_stroke, str):
                raise ValueError("Ungültige Einstellungen der Bahnoptimierung.")
            geometry = project["drawing"]
            drawing = None
            if geometry is not None:
                box = svg_numbers(geometry["viewBox"])
                if len(box)!=4 or min(box[2:])<=0:
                    raise ValueError("Ungültige SVG-Fläche.")
                strokes = []
                count = 0
                for raw in geometry["strokes"]:
                    points = tuple(svg_numbers(pair) for pair in raw)
                    count += len(points)
                    if (len(points)<2 or count>SVG_MAX_POINTS or any(len(p)!=2 or
                        not box[0]<=p[0]<=box[0]+box[2] or not box[1]<=p[1]<=box[1]+box[3] for p in points)):
                        raise ValueError("Ungültige Pfadgeometrie.")
                    strokes.append(points)
                if not strokes:
                    raise ValueError("Leere Zeichnung.")
                drawing = SvgDrawing(box,tuple(strokes))
            if project["version"] in ("2.0", "2.1", "2.2") and drawing is not None:
                # Preserve physical geometry of all pre-2.3 placements.
                old_corners = {key: tuple(number(value) for value in project["profile"]["corners"][key][:2])
                               for key in "ABCD"}
                margin = number(state["svg_margin"])
                old_scale = svg_fit_scale(drawing, old_corners, margin, state["svg_rotation"], inset=0.001)
                new_reference = svg_fit_scale(drawing, old_corners, margin, 0)
                state["svg_scale"] = f"{svg_percentage(state['svg_scale']) * old_scale / new_reference:.14g}"
            self.apply_profile(project["profile"])
        except (OSError,ValueError,KeyError,TypeError,OverflowError) as error:
            messagebox.showerror("Projekt öffnen",str(error))
            return
        self.live_enabled.set(False)
        self.connection_changed()
        self.svg_cache_key = None
        self.svg_optimized_key = None
        self.svg_drawing = drawing
        for k,var in variables.items():
            var.set(state[k])
        self.zoom,self.pan = zoom,pan
        self.svg_outside.set(allow_outside)
        self.svg_optimize.set(optimize)
        self.svg_min_stroke.set(min_stroke)
        self.sim_rate.set(sim_speed)
        self.grid_on.set(view["grid"])
        self.svg_travel.set(view["travel"])
        self.sequence.set(view["sequence"])
        self.history.clear()
        self.future.clear()
        self.last_transform = self.transform()
        self.sim_geometry = None
        self.sim_running = False
        self.mode.set("Trockenlauf")
        self.svg_start_stroke.set("1")
        self.schedule_preview()
        self.status.set("Projekt geöffnet · "+Path(source).name)

    def profile_data(self):
        presets = dict(self.motion_presets)
        presets[self.svg_motion.get()] = (self.svg_speed.get(), self.acc.get())
        return {
            "movement": {"mode": self.svg_motion.get(), "presets": presets},
            "connection": [var.get() for var in (self.ip, self.remote_port, self.local_port, self.interval)],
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

    def save_profile(self):
        profile = self.profile_data()
        path = filedialog.asksaveasfilename(
            title="Blattprofil speichern", defaultextension=".json",
            initialfile=f"Dobot_M1_Blattprofil_{VERSION_SUFFIX}.json", filetypes=[("JSON-Profil", "*.json")],
        )
        if path:
            self.write(path, json.dumps(profile, ensure_ascii=False, indent=2) + "\n")

    def open_profile(self):
        path = filedialog.askopenfilename(title="Blattprofil öffnen", filetypes=[("JSON-Profil", "*.json")])
        if not path:
            return
        try:
            profile = json.loads(Path(path).read_text(encoding="utf-8-sig"))
            self.apply_profile(profile)
        except (OSError, ValueError, TypeError, KeyError):
            messagebox.showerror("Profil öffnen", "Ungültiges Blattprofil.")
            return
        self.status.set(f"Profil geöffnet · {Path(path).name}")

    def apply_profile(self, profile):
        try:
            version = profile["version"]
            rows = [profile["corners"][key] for key in "ABCD"]
            orientation = profile["orientation"]
            shape, center, size, angle = "Linie", ["", ""], "20", "0"
            movement = profile.get("movement")
            connection = profile.get("connection")
            if movement is not None:
                modes = (SVG_BUFFERED, SVG_CP, SVG_POINTWISE)
                if movement["mode"] not in modes or set(movement["presets"]) != set(modes):
                    raise ValueError
                for values in movement["presets"].values():
                    if not isinstance(values, (list, tuple)) or len(values) != 2 or not all(isinstance(v, str) for v in values):
                        raise ValueError
            if connection is not None and (not isinstance(connection, list) or len(connection) != 4
                                           or not all(isinstance(v, str) for v in connection)):
                raise ValueError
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
            raise ValueError("Ungültiges Blattprofil.") from None

        if movement is not None:
            self.svg_motion.set(movement["mode"])
            self.motion_presets = dict(movement["presets"])
            speed, acceleration = self.motion_presets[movement["mode"]]
            self.svg_speed.set(speed)
            self.acc.set(acceleration)
        if connection is not None:
            for var, value in zip((self.ip, self.remote_port, self.local_port, self.interval), connection):
                var.set(value)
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
        self.svg_start_stroke.set("1")
        self.selected_endpoint = 0
        self.drag_endpoint = None

    def export_script(self):
        try:
            script = self.script()
        except ValueError as error:
            self.status.set(str(error))
            return
        mode = "Trockenlauf" if self.mode.get() == "Trockenlauf" else "Zeichnen"
        suffix = "_MOVL" if self.shape.get() == SVG_MODE and self.svg_motion.get() == SVG_BUFFERED else ""
        if self.shape.get() == SVG_MODE and self.svg_motion.get() == SVG_CP:
            suffix = "_CP"
        if self.shape.get() == SVG_MODE and self.svg_motion.get() == SVG_POINTWISE:
            suffix = "_MOVL_Punktweise"
        if self.shape.get() == SVG_MODE and int(self.svg_start_stroke.get()) > 1:
            suffix += f"_ab{int(self.svg_start_stroke.get())}"
        name = f"Dobot_M1_{self.shape.get()}_{mode}{suffix}_{VERSION_SUFFIX}.script"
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
