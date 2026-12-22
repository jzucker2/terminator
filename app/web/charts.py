"""Display helpers for the web GUI: unit formatting, bar charts and route shapes as SVG.

Charts and routes are drawn on the server as plain SVG, so the GUI needs no chart library
and loads no map tiles from other sites.
"""

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from app.services import labels

DASH = "\u2013"  # en dash, for missing values

# Sports where pace (min/km) means more than speed.
PACE_SPORTS = frozenset({"Run", "TrailRun", "VirtualRun", "Walk", "Hike"})


METRES_PER_MILE = 1609.344
FEET_PER_METRE = 1 / 0.3048
METRIC, IMPERIAL = "metric", "imperial"  # app.models.user.Units values
H24, H12 = "24h", "12h"  # app.models.user.TimeFormat values


def distance(metres: float | None, digits: int = 2, units: str = METRIC) -> str:
    """12.34 km, or 7.67 mi."""
    if metres is None:
        return DASH
    if units == IMPERIAL:
        return f"{metres / METRES_PER_MILE:,.{digits}f} mi"
    return f"{metres / 1000:,.{digits}f} km"


def duration(seconds: float | None) -> str:
    """1:02:03, or 12:03 under an hour."""
    if seconds is None:
        return DASH
    total = round(seconds)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def hours(seconds: float | None) -> str:
    return DASH if seconds is None else f"{seconds / 3600:,.1f} h"


def temperature(celsius: float | None, units: str = METRIC) -> str:
    """18 °C, or 64 °F."""
    if celsius is None:
        return DASH
    if units == IMPERIAL:
        return f"{celsius * 9 / 5 + 32:.0f} °F"
    return f"{celsius:.0f} °C"


COMPASS = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")


def wind(mps: float | None, degrees: float | None = None, units: str = METRIC) -> str:
    """Wind speed and where it comes from: 14 km/h NW, or 9 mph NW."""
    if mps is None:
        return DASH
    speed = f"{mps * 2.236936:.0f} mph" if units == IMPERIAL else f"{mps * 3.6:.0f} km/h"
    if degrees is None or mps == 0:
        return speed
    return f"{speed} {COMPASS[round(degrees / 45) % 8]}"


def elevation(metres: float | None, units: str = METRIC) -> str:
    """Climbing: 120 m, or 394 ft."""
    if metres is None:
        return DASH
    if units == IMPERIAL:
        return f"{metres * FEET_PER_METRE:,.0f} ft"
    return f"{metres:,.0f} m"


def pace_or_speed(
    sport: str | None, distance_m: float | None, moving_s: int | None, units: str = METRIC
) -> str:
    """Pace (min/km or min/mi) for running and walking, otherwise speed (km/h or mph)."""
    if not distance_m or not moving_s:
        return DASH
    unit_m, unit = (METRES_PER_MILE, "mi") if units == IMPERIAL else (1000.0, "km")
    if sport in PACE_SPORTS:
        return f"{duration(moving_s / (distance_m / unit_m))} /{unit}"
    per_hour = distance_m / moving_s * 3600 / unit_m
    return f"{per_hour:.1f} {'mph' if units == IMPERIAL else 'km/h'}"


def when(value: datetime | None, time_format: str = H24) -> str:
    """2026-12-07 18:14, or 2026-12-07 6:14 PM with `time_format` "12h"."""
    if value is None:
        return DASH
    if time_format == H12:
        hour = value.hour % 12 or 12
        return f"{value:%Y-%m-%d} {hour}:{value:%M} {'AM' if value.hour < 12 else 'PM'}"
    return f"{value:%Y-%m-%d %H:%M}"


sport_label = labels.sport_label  # shared with GET /labels


# --- Bar charts ---------------------------------------------------------------------


@dataclass(frozen=True)
class Bar:
    x: float
    y: float
    width: float
    height: float
    label: str  # shown under the bar (only some are, so they don't overlap)
    title: str  # tooltip
    show_label: bool


@dataclass(frozen=True)
class BarChart:
    width: float
    height: float
    bars: list[Bar]
    max_label: str  # value at the top of the scale
    baseline: float  # y of the x axis
    goal_y: float | None = None  # y of the goal line, if there's a goal
    goal_label: str = ""


CHART_HEIGHT = 220.0
LABEL_SPACE = 24.0
MIN_WIDTH = 640.0
LABEL_EVERY_PX = 70.0  # roughly how far apart the period labels under the bars are


def bar_chart(
    points: Sequence[tuple[date, float | None]],
    period: str,
    fmt: Callable[[float], str],
    bar_width: float = 18.0,
    goal: float | None = None,
) -> BarChart | None:
    """Bars for (period start, value) points, oldest first (`period` "day" for days), with a
    line at `goal` if given (the scale reaches it). A None value leaves its place empty
    (nothing was recorded), unlike 0."""
    if not points:
        return None
    top = max(max((v for _, v in points if v is not None), default=0.0), goal or 0.0) or 1.0
    gap = bar_width * 0.25
    width = max(MIN_WIDTH, len(points) * (bar_width + gap) + gap)
    baseline = CHART_HEIGHT - LABEL_SPACE
    every = max(1, math.ceil(LABEL_EVERY_PX / (bar_width + gap)))  # bars between labels
    bars = []
    for i, (start, value) in enumerate(points):
        h = ((value or 0.0) / top) * (baseline - 8)
        label = _period_label(start, period)
        bars.append(
            Bar(
                x=gap + i * (bar_width + gap),
                y=baseline - h,
                width=bar_width,
                height=h,
                label=label,
                title=f"{label}: {fmt(value) if value is not None else 'nothing recorded'}",
                show_label=i % every == 0,
            )
        )
    return BarChart(
        width=width,
        height=CHART_HEIGHT,
        bars=bars,
        max_label=fmt(top),
        baseline=baseline,
        goal_y=baseline - (goal / top) * (baseline - 8) if goal else None,
        goal_label=f"Goal {fmt(goal)}" if goal else "",
    )


# Stacked bars: one colour per sport, from the categorical palette in app.css (--series-1 ...
# --series-5, validated for colour-blind readers on the light and dark card), then "Other".
SERIES_SLOTS = 5
OTHER = "Other"
GAP = 2.0  # surface-coloured gap between the segments of a bar
RADIUS = 4.0  # rounded top of a bar; square at the baseline


@dataclass(frozen=True)
class Segment:
    path: str  # SVG path
    css: str  # class choosing its colour: s1 ... s5, or s-other
    title: str  # tooltip


@dataclass(frozen=True)
class StackedBar:
    x: float
    width: float
    label: str
    title: str  # tooltip for the whole bar: its total
    show_label: bool
    segments: list[Segment]


@dataclass(frozen=True)
class StackedChart:
    width: float
    height: float
    bars: list[StackedBar]
    max_label: str
    baseline: float


def series_class(index: int, count: int) -> str:
    """The colour class of series `index` of `count`. The last is always the overflow ("Other",
    grey), told by its place, never its name: a sport or preset may well be called "Other"."""
    return "s-other" if index == count - 1 else f"s{index + 1}"


def _bar_path(x: float, top: float, width: float, bottom: float, rounded: bool) -> str:
    """A bar from `bottom` up to `top`, with rounded top corners if `rounded`."""
    r = min(RADIUS, (bottom - top), width / 2) if rounded else 0.0
    if r <= 0:
        return f"M{x:.1f},{bottom:.1f}V{top:.1f}H{x + width:.1f}V{bottom:.1f}Z"
    return (
        f"M{x:.1f},{bottom:.1f}V{top + r:.1f}Q{x:.1f},{top:.1f} {x + r:.1f},{top:.1f}"
        f"H{x + width - r:.1f}Q{x + width:.1f},{top:.1f} {x + width:.1f},{top + r:.1f}"
        f"V{bottom:.1f}Z"
    )


def stacked_bar_chart(
    points: Sequence[tuple[date, Sequence[float]]],
    series: Sequence[str],
    period: str,
    fmt: Callable[[float], str],
    bar_width: float = 18.0,
) -> StackedChart | None:
    """Bars for (period start, one value per series) points, oldest first, each split into
    segments stacked in `series` order from the baseline up. The last series is the overflow
    ("Other")."""
    if not points:
        return None
    top = max(sum(values) for _, values in points) or 1.0
    gap = bar_width * 0.25
    width = max(MIN_WIDTH, len(points) * (bar_width + gap) + gap)
    baseline = CHART_HEIGHT - LABEL_SPACE
    scale = (baseline - 8) / top
    every = max(1, math.ceil(LABEL_EVERY_PX / (bar_width + gap)))
    bars = []
    for i, (start, values) in enumerate(points):
        x = gap + i * (bar_width + gap)
        label = _period_label(start, period)
        shown = [(n, name, v) for n, (name, v) in enumerate(zip(series, values, strict=True)) if v]
        segments = []
        bottom = baseline
        for k, (n, name, value) in enumerate(shown):
            height = value * scale
            is_top = k == len(shown) - 1
            # A gap above every segment but the top one, so neighbours read apart.
            drawn = height if is_top else height - GAP
            if drawn > 0.5:
                segments.append(
                    Segment(
                        path=_bar_path(x, bottom - drawn, bar_width, bottom, rounded=is_top),
                        css=series_class(n, len(series)),
                        title=f"{label}, {name}: {fmt(value)}",
                    )
                )
            bottom -= height
        bars.append(
            StackedBar(
                x=x,
                width=bar_width,
                label=label,
                title=f"{label}: {fmt(sum(values))}",
                show_label=i % every == 0,
                segments=segments,
            )
        )
    return StackedChart(
        width=width, height=CHART_HEIGHT, bars=bars, max_label=fmt(top), baseline=baseline
    )


def period_start(day: date, period: str, week_start: int = 0) -> date:
    """The first day of `day`'s period. Weeks start on `week_start` (0 Monday ... 6 Sunday);
    the default, Monday, is what Postgres's date_trunc gives."""
    if period == "year":
        return date(day.year, 1, 1)
    if period == "month":
        return date(day.year, day.month, 1)
    back = (day.weekday() - week_start) % 7
    return date.fromordinal(max(day.toordinal() - back, 1))  # the first day there is


def next_period(start: date, period: str) -> date:
    if period == "year":
        return date(start.year + 1, 1, 1)
    if period == "month":
        return date(start.year + (start.month == 12), start.month % 12 + 1, 1)
    return start + timedelta(weeks=1)


def fill_periods(
    values: dict[date, float], period: str, first: date, last: date, week_start: int = 0
) -> list[tuple[date, float]]:
    """Every period from `first`'s to `last`'s, oldest first, with 0 where there's no value
    (the database only returns periods that have activities). Weeks start on `week_start`
    (0 Monday ... 6 Sunday), as the values' do."""
    points = []
    current = period_start(first, period, week_start)
    end = period_start(last, period, week_start)
    while current <= end:
        points.append((current, values.get(current, 0.0)))
        # (The first week there is may be a short one.)
        current = period_start(next_period(current, period), period, week_start)
    return points


def _period_label(start: date, period: str) -> str:
    if period == "year":
        return f"{start:%Y}"
    if period == "month":
        return f"{start:%b %Y}"
    return f"{start:%d %b %Y}"


# --- Routes -------------------------------------------------------------------------


def decode_polyline(encoded: str) -> list[tuple[float, float]]:
    """Decode Google's encoded polyline format (what Strava's summary_polyline uses) into
    (latitude, longitude) pairs."""
    points: list[tuple[float, float]] = []
    index = lat = lng = 0
    while index < len(encoded):
        deltas = []
        for _ in range(2):
            shift = result = 0
            while True:
                if index >= len(encoded):
                    return points  # truncated input: keep what decoded cleanly
                byte = ord(encoded[index]) - 63
                index += 1
                result |= (byte & 0x1F) << shift
                shift += 5
                if byte < 0x20:
                    break
            deltas.append(~(result >> 1) if result & 1 else result >> 1)
        lat += deltas[0]
        lng += deltas[1]
        points.append((lat / 1e5, lng / 1e5))
    return points


@dataclass(frozen=True)
class RouteShape:
    width: float
    height: float
    path: str  # SVG path data
    start: tuple[float, float]
    end: tuple[float, float]


def route_shape(encoded: str | None, size: float = 480.0, pad: float = 12.0) -> RouteShape | None:
    """The route as an SVG path, north up, keeping its proportions."""
    if not encoded:
        return None
    points = decode_polyline(encoded)
    if len(points) < 2:
        return None
    mid_lat = math.radians(sum(p[0] for p in points) / len(points))
    # Equirectangular projection: fine at the scale of one activity.
    xy = [(lng * math.cos(mid_lat), -lat) for lat, lng in points]
    min_x, max_x = min(x for x, _ in xy), max(x for x, _ in xy)
    min_y, max_y = min(y for _, y in xy), max(y for _, y in xy)
    span = max(max_x - min_x, max_y - min_y) or 1e-9
    scale = (size - 2 * pad) / span
    width = (max_x - min_x) * scale + 2 * pad
    height = (max_y - min_y) * scale + 2 * pad
    coords = [((x - min_x) * scale + pad, (y - min_y) * scale + pad) for x, y in xy]
    path = "M" + " L".join(f"{x:.1f},{y:.1f}" for x, y in coords)
    return RouteShape(width=width, height=height, path=path, start=coords[0], end=coords[-1])


# --- Body measurements (app.models.apple_health) ---------------------------------------


def measurement_unit(quantity: str, units: str = METRIC) -> str:
    """The unit a quantity is shown (and typed) in, for the user's `units`: one of
    app.models.apple_health.UNITS."""
    if quantity == "mass":
        return "lb" if units == IMPERIAL else "kg"
    if quantity == "length":
        return "in" if units == IMPERIAL else "cm"
    if quantity == "fraction":
        return "%"
    return "count"


def measurement(value: float | None, quantity: str, factor: float, units: str = METRIC) -> str:
    """A stored measurement as shown: 72.5 kg, 159.8 lb, 81.0 cm, 18.5%, 23.4. `factor`
    turns the shown unit into the stored one (UNITS[quantity][unit])."""
    if value is None:
        return DASH
    shown = value / factor
    unit = measurement_unit(quantity, units)
    if unit == "%":
        return f"{shown:.1f}%"
    if unit == "count":
        return f"{shown:.1f}"
    return f"{shown:,.1f} {unit}"


KG_PER_LB = 0.45359237


def load(weight_kg: float | None, units: str = METRIC, digits: int = 2) -> str:
    """A lifted weight in the user's unit, without it, as it's shown and typed: 62.5, 135."""
    if weight_kg is None:
        return ""
    shown = f"{weight_kg / (KG_PER_LB if units == IMPERIAL else 1):.{digits}f}"
    return shown.rstrip("0").rstrip(".") if digits else shown


def stored_load(typed: float, units: str = METRIC) -> float:
    """A typed weight in kg."""
    return typed * KG_PER_LB if units == IMPERIAL else typed


def volume(kg: float, units: str = METRIC) -> str:
    """Reps by weight, added up: 12,450 kg."""
    shown = kg / (KG_PER_LB if units == IMPERIAL else 1)
    return f"{shown:,.0f} {measurement_unit('mass', units)}"


def measurement_change(
    amount: float, percent: float | None, quantity: str, factor: float, units: str = METRIC
) -> str:
    """A change since the measurement before, as shown: "▼ 0.4 kg · 0.5%", "▲ 1.2 pts ·
    6.1%" (body fat: percentage points, then the share of the one before), "No change"."""
    shown = abs(amount) / factor
    unit = measurement_unit(quantity, units)
    if round(shown, 1) == 0:
        return "No change"
    arrow = "▲" if amount > 0 else "▼"
    if unit == "%":
        text = f"{shown:.1f} pts"
    elif unit == "count":
        text = f"{shown:.1f}"
    else:
        text = f"{shown:,.1f} {unit}"
    if percent is not None:
        text += f" · {abs(percent):.1f}%"
    return f"{arrow} {text}"


# --- Week against week (Home) ------------------------------------------------------------


def versus(
    this: float,
    before: float,
    before_count: int,
    measure: str,
    before_label: str,
    units: str = METRIC,
) -> str:
    """A week's `measure` (`distance`, metres, or `time`, seconds) against the week before's,
    in words: "▲ 4.2 km vs last week", "▼ 15:00 vs last week", "Same as last week", or "None
    last week" when the week before had no activities (`before_count`); a week before with
    activities but none of the measure (a run without a distance) is compared as zero."""
    if not before_count:
        return f"None {before_label}"
    delta = this - before
    shown = distance(abs(delta), 1, units) if measure == "distance" else duration(abs(delta))
    if shown in (distance(0, 1, units), duration(0)):
        return f"Same as {before_label}"
    return f"{'▲' if delta > 0 else '▼'} {shown} vs {before_label}"


MINI_BAR = 12.0  # a small chart's bar width
MINI_GAP = 4.0  # and the gap between bars
MINI_HEIGHT = 36.0


@dataclass(frozen=True)
class MiniBar:
    x: float
    y: float
    width: float
    height: float
    title: str  # tooltip: the week and its value
    shown: bool  # the week the page shows (emphasised)


@dataclass(frozen=True)
class MiniBars:
    """A small bar chart, one bar a week, no axes: Home's last weeks for one sport."""

    width: float
    height: float
    bars: list[MiniBar]


def mini_bars(values: list[float], titles: list[str], shown: int) -> MiniBars:
    """Bars for `values` (one a week, oldest first), scaled to the largest; `shown` is the
    index of the week the page shows. A week with none has no bar (the baseline shows)."""
    top = max(values, default=0) or 1.0
    bars = []
    for i, (value, title) in enumerate(zip(values, titles, strict=True)):
        height = max(value / top * MINI_HEIGHT, 2.0) if value > 0 else 0.0
        bars.append(
            MiniBar(
                x=i * (MINI_BAR + MINI_GAP),
                y=MINI_HEIGHT - height,
                width=MINI_BAR,
                height=height,
                title=title,
                shown=i == shown,
            )
        )
    width = len(values) * (MINI_BAR + MINI_GAP) - MINI_GAP
    return MiniBars(width=max(width, 0.0), height=MINI_HEIGHT, bars=bars)


# A line chart's drawing width. CSS stretches it to the card's width (svg.line-chart), from a
# minimum that scrolls on a phone, so text stays readable at both.
LINE_WIDTH = 800.0


@dataclass(frozen=True)
class Dot:
    x: float
    y: float
    title: str  # tooltip


@dataclass(frozen=True)
class LineChart:
    width: float
    height: float
    path: str  # SVG path data through the dots, oldest first
    dots: list[Dot]
    top: float  # y of the highest value's grid line
    baseline: float  # y of the lowest value's grid line (the same as top when all are equal)
    max_label: str  # the highest value recorded
    min_label: str  # the lowest
    start_label: str  # under the left end
    end_label: str  # under the right end; "" when it's the same as start_label


def line_chart(
    points: Sequence[tuple[datetime, float]],
    fmt: Callable[[float], str],
    when: Callable[[datetime], str],
) -> LineChart | None:
    """A line through (time, value) points, oldest first, spaced by time; `fmt` formats a
    value and `when` a time, for the labels and tooltips."""
    if not points:
        return None
    width, height, pad = LINE_WIDTH, CHART_HEIGHT, 12.0
    top, bottom = 28.0, height - LABEL_SPACE
    lowest, highest = min(v for _, v in points), max(v for _, v in points)
    # All equal: a flat line across the middle (the scale is widened only to draw it).
    span = (highest - lowest) or abs(highest) * 0.1 or 1.0
    low, high = (lowest, highest) if highest > lowest else (lowest - span, highest + span)
    start, end = points[0][0], points[-1][0]
    seconds = (end - start).total_seconds()

    def x(t: datetime) -> float:
        if seconds <= 0:
            return width / 2
        return pad + (t - start).total_seconds() / seconds * (width - 2 * pad)

    def y(v: float) -> float:
        return bottom - (v - low) / (high - low) * (bottom - top)

    dots = [Dot(x(t), y(v), f"{when(t)}: {fmt(v)}") for t, v in points]
    path = "M" + " L".join(f"{d.x:.1f},{d.y:.1f}" for d in dots)
    return LineChart(
        width=width,
        height=height,
        path=path,
        dots=dots,
        top=y(highest),
        baseline=y(lowest),
        max_label=fmt(highest),
        min_label=fmt(lowest),
        start_label=when(start),
        end_label=when(end) if when(end) != when(start) else "",
    )
