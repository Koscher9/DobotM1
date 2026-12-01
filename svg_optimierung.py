"""Bahnoptimierung für platzierte SVG-Striche (Koordinaten in mm).

Reihenfolge der Schritte:
1. Punkte ausdünnen (Douglas-Peucker), Endpunkte bleiben erhalten.
2. Mini-Striche unter einer Mindestlänge weglassen.
3. Reihenfolge und Richtung der Striche so wählen, dass die Leerfahrten kurz
   werden (nächster Nachbar, geschlossene Konturen mit bestem Einstiegspunkt,
   danach 2-opt).
4. Aufeinanderfolgende Striche zusammenfassen, wenn das Ende des einen fast
   genau am Anfang des nächsten liegt. Dort bleibt der Stift unten.

Alle Funktionen sind reine Rechenfunktionen ohne Roboterzugriff.
"""

import math
import time
from dataclasses import dataclass

SIMPLIFY_MM = 0.05
MERGE_MM = 0.1
MIN_STROKE_MM = 0.3
CLOSED_MM = 1e-6
ROUND_DIGITS = 4


@dataclass(frozen=True)
class OptimizeStats:
    strokes_before: int
    strokes_after: int
    points_before: int
    points_after: int
    travel_before: float
    travel_after: float
    removed_short: int
    merged: int


def stroke_length(stroke):
    return sum(math.dist(a, b) for a, b in zip(stroke, stroke[1:]))


def travel_length(strokes):
    return sum(math.dist(a[-1], b[0]) for a, b in zip(strokes, strokes[1:]))


def _segment_distance(point, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    length_squared = dx * dx + dy * dy
    if length_squared == 0:
        return math.dist(point, a)
    t = max(0.0, min(1.0, ((point[0] - a[0]) * dx + (point[1] - a[1]) * dy) / length_squared))
    return math.dist(point, (a[0] + t * dx, a[1] + t * dy))


def simplify(stroke, tolerance):
    """Douglas-Peucker ohne Rekursion. Erster und letzter Punkt bleiben."""
    if tolerance <= 0 or len(stroke) <= 2:
        return tuple(stroke)
    if math.dist(stroke[0], stroke[-1]) <= CLOSED_MM:
        # Geschlossene Kontur: am entferntesten Punkt teilen, sonst kollabiert sie.
        far = max(range(1, len(stroke) - 1), key=lambda i: math.dist(stroke[0], stroke[i]))
        first = simplify(stroke[:far + 1], tolerance)
        return first[:-1] + simplify(stroke[far:], tolerance)
    keep = [False] * len(stroke)
    keep[0] = keep[-1] = True
    pending = [(0, len(stroke) - 1)]
    while pending:
        start, end = pending.pop()
        best, best_index = -1.0, None
        for index in range(start + 1, end):
            distance = _segment_distance(stroke[index], stroke[start], stroke[end])
            if distance > best:
                best, best_index = distance, index
        if best_index is not None and best > tolerance:
            keep[best_index] = True
            pending.append((start, best_index))
            pending.append((best_index, end))
    return tuple(point for point, kept in zip(stroke, keep) if kept)


def _is_closed(stroke):
    return len(stroke) > 3 and math.dist(stroke[0], stroke[-1]) <= CLOSED_MM


def _rotate_closed(stroke, index):
    """Geschlossene Kontur ab Punkt index beginnen lassen."""
    body = stroke[:-1]
    rotated = body[index:] + body[:index]
    return rotated + (rotated[0],)


def _greedy_order(strokes, start):
    remaining = set(range(len(strokes)))
    ordered = []
    position = start
    while remaining:
        best = None
        for index in remaining:
            stroke = strokes[index]
            if _is_closed(stroke):
                entry = min(range(len(stroke) - 1), key=lambda i: math.dist(position, stroke[i]))
                candidate = (math.dist(position, stroke[entry]), index, "rotate", entry)
            else:
                forward = math.dist(position, stroke[0])
                backward = math.dist(position, stroke[-1])
                candidate = ((forward, index, "forward", 0) if forward <= backward
                             else (backward, index, "reverse", 0))
            if best is None or candidate[:2] < best[:2]:
                best = candidate
        _, index, how, entry = best
        stroke = strokes[index]
        if how == "reverse":
            stroke = stroke[::-1]
        elif how == "rotate" and entry:
            stroke = _rotate_closed(stroke, entry)
        ordered.append(stroke)
        position = stroke[-1]
        remaining.remove(index)
    return ordered


def _two_opt(strokes, start, time_limit):
    """Teilfolgen umdrehen (inklusive Strichrichtung), solange die Leerfahrt sinkt."""
    route = list(strokes)
    count = len(route)
    deadline = time.monotonic() + time_limit
    improved = True
    while improved and time.monotonic() < deadline:
        improved = False
        for i in range(count - 1):
            before = route[i - 1][-1] if i else start
            for j in range(i + 1, count):
                after = route[j + 1][0] if j + 1 < count else None
                old = math.dist(before, route[i][0])
                new = math.dist(before, route[j][-1])
                if after is not None:
                    old += math.dist(route[j][-1], after)
                    new += math.dist(route[i][0], after)
                if new < old - 1e-9:
                    route[i:j + 1] = [stroke[::-1] for stroke in reversed(route[i:j + 1])]
                    improved = True
            if time.monotonic() >= deadline:
                break
    return route


def _clean(stroke):
    points = []
    for x, y in stroke:
        point = (round(x, ROUND_DIGITS), round(y, ROUND_DIGITS))
        if not points or point != points[-1]:
            points.append(point)
    return tuple(points)


def optimize_strokes(strokes, simplify_mm=SIMPLIFY_MM, merge_mm=MERGE_MM,
                     min_stroke_mm=MIN_STROKE_MM, start=None, time_limit=1.5):
    """Gibt (optimierte Striche, OptimizeStats) zurück. Eingabe in mm."""
    strokes = [tuple(map(tuple, stroke)) for stroke in strokes]
    if not strokes:
        raise ValueError("Keine Striche zum Optimieren.")
    stats_before = (len(strokes), sum(map(len, strokes)), travel_length(strokes))
    start = tuple(start) if start is not None else strokes[0][0]

    simplified = [_clean(simplify(stroke, simplify_mm)) for stroke in strokes]
    kept = [stroke for stroke in simplified
            if len(stroke) >= 2 and stroke_length(stroke) >= min_stroke_mm]
    removed = len(strokes) - len(kept)
    if not kept:
        raise ValueError("Nach dem Weglassen der Mini-Striche bleibt nichts übrig. "
                         "Mindestlänge verkleinern.")

    route = _two_opt(_greedy_order(kept, start), start, time_limit)
    original = _two_opt(kept, start, time_limit / 2)
    if (math.dist(start, original[0][0]) + travel_length(original)
            < math.dist(start, route[0][0]) + travel_length(route)):
        route = original

    merged_route = [route[0]]
    merged = 0
    for stroke in route[1:]:
        previous = merged_route[-1]
        if math.dist(previous[-1], stroke[0]) <= merge_mm:
            joined = previous + (stroke[1:] if previous[-1] == stroke[0] else stroke)
            merged_route[-1] = _clean(joined)
            merged += 1
        else:
            merged_route.append(stroke)

    result = tuple(merged_route)
    if any(len(stroke) < 2 for stroke in result):
        raise ValueError("Ein Strich ist nach der Optimierung zu kurz.")
    stats = OptimizeStats(stats_before[0], len(result), stats_before[1], sum(map(len, result)),
                          stats_before[2], travel_length(result), removed, merged)
    return result, stats
