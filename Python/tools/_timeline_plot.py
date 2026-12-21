"""Render bounded timeline selections. Matplotlib is optional."""

from collections.abc import Mapping
from datetime import date, timedelta
from itertools import groupby, pairwise
from typing import TYPE_CHECKING, cast

import polars as pl

if TYPE_CHECKING:
    from matplotlib.axes import Axes
    from matplotlib.figure import Figure

# pylint: disable=import-outside-toplevel,too-many-locals,too-many-statements
_BLUE = "#176884"
_RED = "#BC4626"
_GOLD = "#F5D383"
_INK = "#183548"
_DAY = timedelta(days=1)


def _bounds(rows: pl.DataFrame, start: date | None, end: date | None) -> tuple[date, date]:
    first = start or cast(date, rows["_start"].min())
    last = max(first, cast(date, rows["_start"].max()), cast(date, rows["_end"].max() or first))
    padding = 7 if rows["_end"].null_count() else 1
    stop = (
        end + _DAY if end and end != date.max else last + timedelta(days=min(padding, (date.max - last).days))
    )
    if stop <= first:
        raise ValueError("Invalid display window")
    return first, stop


def _layout(
    rows: pl.DataFrame, keys: tuple[str, ...], start: date | None, end: date | None
) -> tuple[date, date, list[tuple[str, date, date, bool]], list[tuple[date, date, list[int], int, int]]]:
    """Sweep only the bounded chart rows, keeping each key on its own lanes."""
    first, stop = _bounds(rows, start, end)
    lanes = []
    marks = []
    for key, items in groupby(rows.iter_rows(named=True), key=lambda r: tuple(r[k] for k in keys)):
        offset = len(lanes)
        prefix = " / ".join(map(str, key))
        for row in items:
            left = max(first, row["_start"])
            right = min(stop, row["_end"] or stop)
            caption = row["_label"] or f"#{len(lanes)+1}"
            lanes.append((f"{prefix}   {caption}".strip(), left, right, row["_end"] is None))
        selected = lanes[offset:]
        points = sorted({d for _, a, b, _ in selected for d in (a, b)})
        for left, right in pairwise(points):
            active = [i for i, (_, a, b, _) in enumerate(selected, offset) if a <= left < b]
            if len(active) != 1:
                marks.append((left, right, active, offset, len(selected)))
    return first, stop, lanes, marks


def render(
    rows: pl.DataFrame, keys: tuple[str, ...], start: date | None, end: date | None, width: int
) -> str:
    """Fixed-width Unicode output with proportional day positions."""
    if width < 48:
        raise ValueError("width must be at least 48")
    first, stop, lanes, marks = _layout(rows, keys, start, end)
    pad = min(width // 3, max(len(lane[0]) for lane in lanes) + 1)
    size = width - pad

    def pos(day):
        return round((day - first).days * size / (stop - first).days)

    canvas = [[" "] * size for _ in lanes]

    def paint(i, a, b, char):
        x = min(size - 1, pos(a))
        for j in range(x, max(x + 1, pos(b))):
            canvas[i][j] = char

    for i, (_, a, b, _) in enumerate(lanes):
        paint(i, a, b, "█")
    for a, b, active, offset, count in marks:
        for i in active or range(offset, offset + count):
            paint(i, a, b, "▓" if active else "·")
    lines = [" " * pad + str(first) + str(stop - _DAY).rjust(size - 10)]
    for i, (label, _, _, opened) in enumerate(lanes):
        if opened:
            canvas[i][-1] = "→"
        lines.append(label[: pad - 1].ljust(pad) + "".join(canvas[i]).rstrip())
    lines.append("█ actif   ▓ cumul   · trou   → ouvert")
    return "\n".join(lines)


def _axes(title: str, height: float) -> tuple["Figure", "Axes"]:
    from matplotlib.figure import Figure
    from matplotlib.dates import AutoDateLocator, DateFormatter

    fig = Figure(figsize=(10, height), layout="constrained", dpi=120)
    ax = fig.add_subplot(111)
    ax.set_title(title, loc="left", pad=16, color=_INK, fontsize=15, fontweight="bold")
    ax.spines[:].set_visible(False)
    ax.tick_params(length=0, pad=8, colors=_INK)
    ax.set_axisbelow(True)
    ax.grid(color="#E2E9EC", linewidth=0.7)
    ax.xaxis.set_major_locator(AutoDateLocator(minticks=3, maxticks=8, interval_multiples=False))
    ax.xaxis.set_major_formatter(DateFormatter("%d/%m/%y"))
    return fig, ax


def _palette(rows: pl.DataFrame, colors: Mapping[str, str] | None) -> dict[str | None, str]:
    if "_phase" not in rows.columns:
        return {None: _BLUE}
    shades = [_BLUE, "#76A9AC", "#B5683B", "#636589", "#667B52"]
    names = sorted(rows["_phase"].drop_nulls().unique().to_list())
    palette: dict[str | None, str] = {
        name: (colors or {}).get(name, shades[i % len(shades)]) for i, name in enumerate(names)
    }
    if rows["_phase"].null_count():
        palette[None] = "#909BA6"
    return palette


# pylint: disable=too-many-arguments
def _finish(
    ax: "Axes",
    labels: list[str],
    first: date,
    stop: date,
    palette: dict[str | None, str],
    *,
    highlight: bool = False,
    total: bool = False,
) -> None:
    from matplotlib.dates import date2num
    from matplotlib.patches import Patch
    from matplotlib.lines import Line2D

    ax.set_yticks(range(len(labels)), labels)
    ax.set_ylim(len(labels) - 0.5, -0.5)
    ax.set_xlim(float(date2num(first)), float(date2num(stop)))
    handles = [
        Patch(color=color, label=name if name is not None else ("Actif" if color == _BLUE else "Sans phase"))
        for name, color in palette.items()
    ]
    if highlight:
        handles.extend(
            [
                Patch(facecolor=_RED, hatch="///", edgecolor="white", label="Chevauchement"),
                Patch(color=_GOLD, label="Trou"),
            ]
        )
    if total:
        handles.append(Patch(color=_INK, label="Couverture consolidée"))
    ax.legend(
        handles=[*handles, Line2D([], [], marker=">", ls="", color=_INK, label="Fin ouverte")],
        loc="upper left",
        bbox_to_anchor=(0, -0.15),
        ncols=3 if len(handles) > 4 else len(handles) + 1,
        frameon=False,
    )


def intervals(
    rows: pl.DataFrame,
    keys: tuple[str, ...],
    start: date | None,
    end: date | None,
    *,
    colors: Mapping[str, str] | None,
    highlight: bool,
) -> "Figure":
    """Show one row per interval, optionally marking gaps and intersections."""
    from matplotlib.dates import date2num

    first, stop, bars, marks = _layout(rows, keys, start, end)
    palette = _palette(rows, colors)
    phases = rows["_phase"].to_list() if "_phase" in rows.columns else [None] * len(bars)
    fig, ax = _axes("Couverture des intervalles", max(3.2, len(bars) * 0.48 + 1.6))
    for i, (_, left, right, opened) in enumerate(bars):
        ax.barh(i, (right - left).days, left=float(date2num(left)), height=0.52, color=palette[phases[i]])
        if opened:
            ax.plot(float(date2num(right)), i, marker=">", color=_INK, ms=9, clip_on=False, zorder=5)
    for left, right, active, offset, count in marks if highlight else []:
        if active:
            for i in active:
                ax.barh(
                    i,
                    (right - left).days,
                    left=float(date2num(left)),
                    height=0.52,
                    color=_RED,
                    hatch="///",
                    edgecolor="#FFF4E8",
                    lw=0,
                )
        else:
            ax.barh(
                offset + (count - 1) / 2,
                (right - left).days,
                left=float(date2num(left)),
                height=count - 0.18,
                color=_GOLD,
            )
    _finish(ax, [item[0] for item in bars], first, stop, palette, highlight=highlight)
    return fig


def _band(
    ax: "Axes", y: int, records: list[dict], bounds: tuple[date, date], palette: dict[str | None, str]
) -> None:
    """Split simultaneous phases vertically instead of hiding one behind another."""
    from matplotlib.dates import date2num

    first, stop = bounds
    spans = [(max(first, r["_start"]), min(stop, r["_end"] or stop), r.get("_phase")) for r in records]
    points = sorted({d for a, b, _ in spans for d in (a, b)})
    for left, right in pairwise(points):
        phases = {phase for a, b, phase in spans if a <= left < b}
        for j, phase in enumerate(name for name in palette if name in phases):
            height = 0.54 / len(phases)
            ax.barh(
                y - 0.27 + (j + 0.5) * height,
                (right - left).days,
                left=float(date2num(left)),
                height=height,
                color=palette[phase],
            )
    if any(r["_end"] is None for r in records):
        ax.plot(float(date2num(stop)), y, marker=">", color=_INK, ms=9, clip_on=False, zorder=5)


def lane_chart(
    rows: pl.DataFrame,
    keys: tuple[str, ...],
    start: date | None,
    end: date | None,
    *,
    colors: Mapping[str, str] | None,
    union: pl.DataFrame | None,
) -> "Figure":
    """Render bounded groups with a shared date axis and optional union bands."""
    first, stop = _bounds(rows, start, end)
    palette = _palette(rows, colors)
    groups = keys[:-1]
    totals: dict[tuple, list[dict]] = {}
    if union is not None:
        for record in union.iter_rows(named=True):
            group = tuple(record[k] for k in groups)
            totals.setdefault(group, []).append({"_start": record["start"], "_end": record["end"]})
    labels = []
    size = rows.select(keys).unique().height + len(totals)
    fig, ax = _axes("Couverture par groupe", max(3.3, size * 0.54 + 1.7))
    for group, items in groupby(rows.iter_rows(named=True), key=lambda r: tuple(r[k] for k in groups)):
        prefix = " / ".join(map(str, group))
        for name, records in groupby(items, key=lambda r: r[keys[-1]]):
            _band(ax, len(labels), list(records), (first, stop), palette)
            caption = name if name is not None else "Non renseigné"
            labels.append(f"{prefix}   {caption}".strip())
        if union is not None:
            _band(ax, len(labels), totals[group], (first, stop), {None: _INK})
            labels.append(f"{prefix}   Ensemble".strip())
    _finish(ax, labels, first, stop, palette, total=union is not None)
    return fig


def activity(
    data: pl.DataFrame, keys: tuple[str, ...], metric: str, rolling: int | None, threshold: float | None
) -> "Figure":
    """Draw already aggregated series without importing pyplot or displaying them."""
    names = {
        "active": "Intervalles actifs",
        "active_amount": "Montant actif",
        "entries": "Entrées",
        "exits": "Sorties",
        "delta": "Variation nette",
    }
    fig, ax = _axes(names[metric], 4.3)
    groups = data.partition_by(list(keys)) if keys else [data]
    colors = [_BLUE, "#79519C", "#248464", "#BC782C", "#3953A2", "#985674"]
    for i, group in enumerate(groups):
        label = " / ".join(str(group[k][0]) for k in keys) or names[metric]
        color = colors[i % len(colors)]
        x = group["date"].to_list()
        y = group[metric].cast(pl.Float64).to_numpy()
        ax.plot(
            x,
            y,
            label=label,
            color=color,
            lw=2,
            ls="-" if i < len(colors) else "-.",
            marker="o" if len(x) < 15 else None,
        )
        if rolling:
            ax.plot(
                x,
                group["_smooth"].to_numpy(),
                color=color,
                ls="--",
                lw=1.6,
                label=f"Moyenne mobile ({rolling})" if not i else None,
            )
        if threshold is not None:
            jumps = group.filter(pl.col("_jump"))
            ax.scatter(
                jumps["date"].to_list(),
                jumps[metric].to_list(),
                s=55,
                marker="D",
                color=_RED,
                edgecolors="white",
                zorder=5,
                label=f"|Variation| ≥ {threshold:g}" if not i else None,
            )
    ax.margins(x=0.025, y=0.18)
    ax.legend(loc="upper left", bbox_to_anchor=(0, -0.11), ncols=3, frameon=False)
    return fig
