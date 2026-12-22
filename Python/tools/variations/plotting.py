"""Optional Matplotlib rendering for Polars analytical tables."""

from math import isfinite
from typing import Literal
from matplotlib.axes import Axes
from matplotlib.figure import Figure
from matplotlib.colors import LinearSegmentedColormap
from matplotlib.ticker import MaxNLocator, PercentFormatter
import polars as pl
from .analysis import ranked_weights, ratio
from .formatting import ChartLabels
from .core import AMOUNTS, FLOWS, names

__all__ = (
    "plot_waterfall",
    "plot_contributors",
    "plot_migration_matrix",
    "plot_concentration",
    "plot_marginal_impacts",
)

_NAVY, _TEAL, _CORAL = "#183654", "#00796E", "#BC442E"


def _scaled(
    data: pl.DataFrame,
    columns: list[str],
    scale: float,
) -> pl.DataFrame:
    """Divide selected amounts after aggregation, preserving unscaled types."""
    if isinstance(scale, bool) or not isfinite(scale) or scale <= 0:
        raise ValueError("scale must be finite and strictly positive.")
    if scale == 1 or not columns:
        return data
    return data.with_columns(pl.col(columns).cast(pl.Float64) / float(scale))


def _steps(
    data: pl.DataFrame | pl.LazyFrame,
) -> pl.DataFrame:
    required = {"STEP", "LABEL", "AMOUNT", "START", "END", "METRIC", "KIND"}
    if missing := required.difference(data.collect_schema().names()):
        raise ValueError(f"Missing waterfall columns: {sorted(missing)}")
    steps = data.lazy().limit(9).collect().sort("STEP")
    formats = (
        ["INITIAL", *FLOWS, "FINAL"],
        ["INITIAL", "ENTRY_EXIT_NET", "MIG_NET", "VOLUME", "FINAL"],
    )
    if (
        steps["LABEL"].to_list() not in formats
        or steps["STEP"].to_list() != list(range(steps.height))
        or steps["METRIC"].n_unique() != 1
    ):
        raise ValueError(
            "Select exactly one complete waterfall for one group and metric."
        )
    return steps


def _draw_steps(
    figure: Figure,
    steps: pl.DataFrame,
    text: ChartLabels,
) -> None:
    axes = figure.add_subplot()
    last_step = steps.height - 1
    labels = [text[key] for key in steps["LABEL"]]
    for step_index, start, end, amount, kind in steps.select(
        "STEP", "START", "END", "AMOUNT", "KIND"
    ).iter_rows():
        is_total = kind == "TOTAL"
        color = _NAVY if is_total else (_TEAL if amount > 0 else _CORAL)
        axes.bar(
            step_index, abs(amount), bottom=min(start, end), width=0.68, color=color
        )
        if not amount:
            axes.hlines(
                end, step_index - 0.34, step_index + 0.34, color="#8195A6", lw=2
            )
        if step_index < last_step:
            axes.hlines(
                end,
                step_index + 0.34,
                step_index + 0.66,
                color="#8195A6",
                linestyles="dashed",
            )
        axes.annotate(
            text.amount(amount, signed=bool(amount) and not is_total, compact=True),
            (step_index, max(start, end)),
            xytext=(0, 6),
            textcoords="offset points",
            ha="center",
            weight="bold",
            color=color if amount else "#647687",
        )
    axes.set_xticks(range(steps.height), labels, fontsize=9)
    axes.set_axisbelow(True)
    axes.grid(axis="y", color="#E0E9EF")
    axes.spines[:].set_visible(False)
    axes.tick_params(length=0, pad=7)
    axes.margins(y=0.16, x=0.02)


# Preserve named public parameters and expose chart precision explicitly.
def plot_waterfall(  # pylint: disable=too-many-arguments
    data: pl.DataFrame | pl.LazyFrame,
    *,
    title: str | None = None,
    unit: str = "",
    scale: float = 1,
    decimals: int | None = None,
    language: Literal["fr", "en"] = "fr",
) -> Figure:
    """Render a single detailed or simplified waterfall and return a Matplotlib figure.

    Parameters
    ----------
    data : polars.DataFrame | polars.LazyFrame
        One complete ordered waterfall with five or eight steps for a single
        group and metric.
    title : str | None, optional
        Chart heading. Defaults to the metric name.
    unit : str, optional
        Display label for monetary amounts.
    scale : float, optional
        Positive finite display divisor (default 1). Use 1_000_000 for millions.
    decimals : int or None, optional
        Fixed annotation precision from 0 to 15. None keeps default formatting.
    language : {"fr", "en"}, optional
        Language for this call only. Defaults to French.

    Returns
    -------
    matplotlib.figure.Figure
        Waterfall with opening and closing stocks anchored at zero.

    Raises
    ------
    ValueError
        The selected data or grouping does not match the chart requirements.

    Notes
    -----
    Rendering collects the selected data and requires Matplotlib.
    """
    text = ChartLabels(language, decimals)
    steps = _steps(data)
    delta = steps["END"][-1] - steps["END"][0]
    steps = _scaled(steps, ["START", "END", "AMOUNT"], scale)
    if scale != 1:
        delta = float(delta) / float(scale)
    figure = Figure(figsize=(10 if steps.height == 8 else 8, 4), layout="constrained")
    _draw_steps(figure, steps, text)
    heading = title or steps["METRIC"][0]
    change = text.amount(delta, signed=True, compact=True)
    figure.gca().set_title(
        f"{heading}   |   {text['change']} {change} {unit}".rstrip(),
        loc="left",
        color=_NAVY,
        weight="bold",
        pad=14,
    )
    return figure


def _contributors(
    data: pl.DataFrame | pl.LazyFrame,
    drivers: list[str],
) -> pl.DataFrame:
    names(drivers)
    required = {"METRIC", "VIEW", "DELTA", "ROW_KIND", "N_ITEMS", "DIRECTION", *drivers}
    columns = data.collect_schema().names()
    if missing := required.difference(columns):
        raise ValueError(f"Missing contributor columns: {sorted(missing)}")
    dimensions = columns[: columns.index("VIEW")]
    if "LEVEL" in columns:
        dimensions.append("LEVEL")
    rows = (
        data.lazy()
        .select(list(dict.fromkeys([*dimensions, *sorted(required)])))
        .collect()
    )
    if rows.is_empty() or rows.select(*dimensions, "VIEW").unique().height != 1:
        raise ValueError("Select exactly one group, level and ranking view.")
    return rows.sort(
        ["DELTA", *drivers], descending=[True] + [False] * len(drivers), nulls_last=True
    )


def _contributor_labels(
    rows: pl.DataFrame,
    drivers: list[str],
    text: ChartLabels,
) -> list[str]:
    item = pl.concat_str(
        [pl.col(key).cast(pl.String) for key in drivers], separator=" / "
    )
    bucket = pl.concat_str(
        [
            pl.col("ROW_KIND").replace({"OTHER": text["OTHER"], "REST": text["REST"]}),
            pl.col("DIRECTION").replace(
                {"UP": text["UP"], "DOWN": text["DOWN"], "ZERO": text["ZERO"]}
            ),
            pl.format("({})", pl.col("N_ITEMS")),
        ],
        separator=" ",
    )
    return (
        rows.select(pl.when(pl.col("ROW_KIND") == "ITEM").then(item).otherwise(bucket))
        .to_series()
        .to_list()
    )


# Keep the existing public keywords and expose the display divisor explicitly.
def plot_contributors(  # pylint: disable=too-many-arguments
    data: pl.DataFrame | pl.LazyFrame,
    drivers: list[str],
    *,
    title: str | None = None,
    unit: str = "",
    scale: float = 1,
    decimals: int | None = None,
    language: Literal["fr", "en"] = "fr",
) -> Figure:
    """Collect and render signed changes from one group, level and ranking view.

    Parameters
    ----------
    data : polars.DataFrame | polars.LazyFrame
        Rows for a single metric, parent, level and ranking view, including
        DELTA and ROW_KIND.
    drivers : list[str]
        Columns that jointly identify one contributor within each parent group.
    title : str | None, optional
        Chart heading. Defaults to the metric name.
    unit : str, optional
        Display label for monetary amounts.
    scale : float, optional
        Positive finite display divisor (default 1). Use 1_000_000 for millions.
    decimals : int or None, optional
        Fixed annotation precision from 0 to 15. None keeps default formatting.
    language : {"fr", "en"}, optional
        Language for this call only. Defaults to French.

    Returns
    -------
    matplotlib.figure.Figure
        Signed horizontal bars for the selected ranking, including grouped
        amounts.

    Raises
    ------
    ValueError
        The selected data or grouping does not match the chart requirements.

    Notes
    -----
    Rendering collects the selected data and requires Matplotlib.
    """
    text = ChartLabels(language, decimals)
    ranked = _scaled(_contributors(data, drivers), ["DELTA"], scale)
    changes = ranked["DELTA"].to_list()
    figure = Figure(
        figsize=(8, max(2.8, 1.3 + 0.46 * len(changes))), layout="constrained"
    )
    axes = figure.add_subplot()
    bars = axes.barh(
        range(len(changes)),
        changes,
        height=0.56,
        color=[_TEAL if value >= 0 else _CORAL for value in changes],
    )
    axes.set_yticks(range(len(changes)), _contributor_labels(ranked, drivers, text))
    axes.invert_yaxis()
    axes.axvline(0, color=_NAVY, lw=1)
    axes.bar_label(
        bars,
        labels=[text.amount(change, signed=True, compact=True) for change in changes],
        padding=5,
        weight="bold",
        color=_NAVY,
    )
    axes.margins(x=0.15)
    axes.spines[:].set_visible(False)
    axes.tick_params(length=0, pad=6)
    axes.set_axisbelow(True)
    axes.grid(axis="x", color="#E0E9EF")
    heading = title or ranked["METRIC"][0]
    axes.set_title(
        heading + (f" ({unit})" if unit else ""),
        loc="left",
        color=_NAVY,
        weight="bold",
        pad=14,
    )
    return figure


def _matrix_cells(
    data: pl.DataFrame | pl.LazyFrame,
    by: list[str],
    max_cells: int,
) -> tuple[pl.DataFrame, list[str]]:
    names(by)
    origin = [axis + "_PREV" for axis in by]
    destination = [axis + "_CURR" for axis in by]
    route = origin + destination
    required = {"N_KEYS", "METRIC", "INITIAL", *route}
    if missing := required.difference(data.collect_schema().names()):
        raise ValueError(f"Missing transition columns: {sorted(missing)}")
    if isinstance(max_cells, bool) or not isinstance(max_cells, int) or max_cells < 1:
        raise ValueError("max_cells must be a positive integer.")
    cells = data.lazy().limit(max_cells + 1).collect()
    if cells.height > max_cells:
        raise ValueError("Matrix exceeds max_cells. Reduce the number of groups.")
    cells = cells.sort(route)
    groups = cells.select(origin).unique(maintain_order=True)
    targets = cells.select(destination).unique(maintain_order=True)
    if (
        cells.is_empty()
        or cells["METRIC"].n_unique() != 1
        or cells.height != groups.height**2
        or cells.select(route).is_duplicated().any()
        or groups.rows() != targets.rows()
    ):
        raise ValueError(
            "Select one complete transition matrix including its diagonal."
        )
    return cells, [" / ".join(map(str, group)) for group in groups.iter_rows()]


# Preserve named public parameters and expose chart precision explicitly.
def plot_migration_matrix(  # pylint: disable=too-many-arguments
    data: pl.DataFrame | pl.LazyFrame,
    by: list[str],
    *,
    max_cells: int = 2_500,
    unit: str = "",
    scale: float = 1,
    decimals: int | None = None,
    language: Literal["fr", "en"] = "fr",
) -> Figure:
    """Plot opening amounts by route with matched record counts.

    Parameters
    ----------
    data : polars.DataFrame | polars.LazyFrame
        Complete matrix for one metric, with one row per origin and destination
        tuple, INITIAL and N_KEYS.
    by : list[str]
        Ordered group axes used to build the complete matrix.
    max_cells : int, optional
        Maximum number of cells to draw.
    unit : str, optional
        Display label for monetary amounts.
    scale : float, optional
        Positive finite display divisor (default 1). Use 1_000_000 for millions.
    decimals : int or None, optional
        Fixed annotation precision from 0 to 15. None keeps default formatting.
    language : {"fr", "en"}, optional
        Language for this call only. Defaults to French.

    Returns
    -------
    matplotlib.figure.Figure
        Heatmap with previous groups as rows and current groups as columns.

    Raises
    ------
    ValueError
        The selected data or grouping does not match the chart requirements.

    Notes
    -----
    Rendering collects the selected data and requires Matplotlib.
    """
    text = ChartLabels(language, decimals)
    cells, labels = _matrix_cells(data, by, max_cells)
    cells = _scaled(cells, ["INITIAL"], scale)
    size = len(labels)
    amounts = cells["INITIAL"].cast(pl.Float64).to_numpy().reshape(size, size)
    figure = Figure(figsize=(max(6, 1.35 * size), max(3.6, size)), layout="constrained")
    axes = figure.add_subplot()
    color_limit = max(abs(amounts.min()), abs(amounts.max())) or 1
    axes.imshow(
        amounts,
        cmap=LinearSegmentedColormap.from_list(
            "amounts",
            (
                [_CORAL, "#F5F7FA", _NAVY]
                if amounts.min() < 0
                else ["#EDF4F7", "#277E99", _NAVY]
            ),
        ),
        aspect="auto",
        vmin=-color_limit if amounts.min() < 0 else 0,
        vmax=color_limit,
    )
    axes.set_xticks(range(size), labels, rotation=35 if size > 4 else 0)
    axes.set_yticks(range(size), labels)
    axes.set(xlabel="Destination", ylabel=text["origin"])
    axes.set_title(
        f"{cells['METRIC'][0]} · {text['opening']}",
        loc="left",
        color=_NAVY,
        weight="bold",
        pad=12,
    )
    axes.spines[:].set_visible(False)
    _annotate_matrix(axes, cells, text, color_limit, unit)
    return figure


def _annotate_matrix(
    axes: Axes,
    cells: pl.DataFrame,
    text: ChartLabels,
    scale: float,
    unit: str,
) -> None:
    size = len(axes.get_xticks())
    for position, (value, count) in enumerate(
        cells.select("INITIAL", "N_KEYS").iter_rows()
    ):
        row, column = divmod(position, size)
        text_color = "white" if abs(float(value)) > scale * 0.55 else _NAVY
        axes.text(
            column,
            row - 0.1,
            f"{text.amount(value)} {unit}".rstrip(),
            ha="center",
            va="center",
            color=text_color,
            weight="bold",
        )
        axes.text(
            column,
            row + 0.14,
            f"{count} " + text["row" if count == 1 else "rows"],
            ha="center",
            va="center",
            color=text_color,
            fontsize=9,
        )


def _curve_points(
    contributor_totals: pl.DataFrame | pl.LazyFrame,
    contributor_columns: list[str],
    basis: str,
) -> tuple[str, int, pl.DataFrame]:
    names(contributor_columns)
    if basis not in ("ABS", "UP", "DOWN"):
        raise ValueError("Choose ABS, UP or DOWN.")
    columns = contributor_totals.collect_schema().names()
    if missing := {"METRIC", "DELTA", *contributor_columns}.difference(columns):
        raise ValueError(f"Missing contributor columns: {sorted(missing)}")
    if "VIEW" in columns or "ROW_KIND" in columns:
        raise ValueError(
            "Use unfiltered decomposition totals, not a displayed ranking."
        )
    parent_columns = [
        column for column in columns if column not in contributor_columns + AMOUNTS
    ]
    totals = contributor_totals.lazy().collect()
    if (
        totals.select(parent_columns).unique().height != 1
        or totals.select(contributor_columns).is_duplicated().any()
    ):
        raise ValueError("Select one parent group with one row per contributor.")
    return (
        totals["METRIC"][0],
        totals.height,
        (
            ranked_weights(totals.lazy(), ["METRIC"], contributor_columns)
            .filter((pl.col("BASIS") == basis) & (pl.col("WEIGHT") > 0))
            .select(
                "METRIC",
                "BELOW_80_PERCENT",
                "WEIGHT",
                ratio(pl.col("WEIGHT"), pl.col("TOTAL_WEIGHT")).alias(
                    "INDIVIDUAL_SHARE"
                ),
                ratio(pl.col("CUMULATIVE_WEIGHT"), pl.col("TOTAL_WEIGHT")).alias(
                    "SHARE"
                ),
            )
            .collect()
        ),
    )


def _sample(
    points: pl.DataFrame,
    max_points: int | None,
) -> pl.DataFrame:
    """Keep true ranks, both endpoints and the exact Pareto crossing."""
    if max_points is not None and (not isinstance(max_points, int) or max_points < 4):
        raise ValueError("max_points must be an integer >= 4 or None.")
    ranked = points.with_row_index("RANK", offset=1)
    if max_points is None or points.height < max_points:
        return ranked
    intervals = max_points - 3
    indices = {
        index * (points.height - 1) // intervals for index in range(intervals + 1)
    }
    indices.add(int(points["BELOW_80_PERCENT"].sum()))
    return ranked[sorted(indices)]


# Preserve named public parameters and expose chart precision explicitly.
def plot_concentration(  # pylint: disable=too-many-arguments
    contributor_totals: pl.DataFrame | pl.LazyFrame,
    contributor_columns: list[str],
    *,
    basis: str = "ABS",
    title: str | None = None,
    decimals: int | None = None,
    max_points: int | None = 2_000,
    language: Literal["fr", "en"] = "fr",
) -> Figure:
    """Plot cumulative shares of ranked individual movements for one group.

    Parameters
    ----------
    contributor_totals : polars.DataFrame | polars.LazyFrame
        Unfiltered decomposition for a single parent and metric, one row per
        contributor with DELTA.
    contributor_columns : list[str]
        Columns identifying distinct contributors within each parent, for
        example ["GROUP_ID"].
    basis : str, optional
        Weight of each net delta. ABS uses its magnitude, UP its positive part
        and DOWN the magnitude of its negative part.
    title : str | None, optional
        Chart heading. Defaults to the metric name.
    decimals : int or None, optional
        Fixed annotation precision from 0 to 15. None keeps default formatting.
    max_points : int or None, optional
        Display at most this many points (minimum 4), or all with None.
    language : {"fr", "en"}, optional
        Language for this call only. Defaults to French.

    Returns
    -------
    matplotlib.figure.Figure
        Cumulative weight by rank with the first rank reaching 80 percent. No
        crossing is drawn if all weights are zero.

    Raises
    ------
    ValueError
        The selected data or grouping does not match the chart requirements.

    Notes
    -----
    Rendering collects the selected data and requires Matplotlib.
    """
    text = ChartLabels(language, decimals)
    metric, population_size, points = _curve_points(
        contributor_totals, contributor_columns, basis
    )
    figure = Figure(figsize=(8, 3.8), layout="constrained")
    axes = figure.add_subplot()
    axes.set_title(
        f"{title or metric} · {text[basis].capitalize()} ({basis})",
        loc="left",
        color=_NAVY,
        weight="bold",
        pad=14,
    )
    points = _sample(points, max_points)
    if points.is_empty():
        axes.text(0.5, 0.5, text["empty"], ha="center", va="center", color=_NAVY)
        axes.set_axis_off()
        return figure
    _draw_cumulative(axes, points, population_size, text)
    axes.set(
        xlim=(0, population_size * 1.08),
        ylim=(0, 1.16),
        xlabel=text["count"],
        ylabel=text["cumulative"],
    )
    axes.xaxis.set_major_locator(MaxNLocator(integer=True))
    axes.yaxis.set_major_formatter(PercentFormatter(1))
    axes.spines[:].set_visible(False)
    axes.legend(loc="lower right", frameon=False)
    return figure


# Preserve existing public parameters and expose language for API discovery.
def plot_marginal_impacts(  # pylint: disable=too-many-arguments
    contributor_totals: pl.DataFrame | pl.LazyFrame,
    contributor_columns: list[str],
    *,
    basis: str = "ABS",
    normalized: bool = False,
    unit: str = "",
    scale: float = 1,
    title: str | None = None,
    decimals: int | None = None,
    max_points: int | None = 2_000,
    language: Literal["fr", "en"] = "fr",
) -> Figure:
    """Plot individual weights by decreasing rank without cumulating them.

    Parameters
    ----------
    contributor_totals : polars.DataFrame | polars.LazyFrame
        Unfiltered decomposition for a single parent and metric, one row per
        contributor with DELTA.
    contributor_columns : list[str]
        Columns identifying distinct contributors within each parent, for
        example ["GROUP_ID"].
    basis : str, optional
        Weight of each net delta. ABS uses its magnitude, UP its positive part
        and DOWN the magnitude of its negative part.
    unit : str, optional
        Amount label, ignored for normalized shares.
    scale : float, optional
        Positive finite display divisor (default 1). Shares remain unchanged.
    normalized : bool, optional
        Divide each active weight by the sum of all weights in the chosen basis.
    title : str | None, optional
        Chart heading. Defaults to the metric name.
    decimals : int or None, optional
        Fixed annotation precision from 0 to 15. None keeps default formatting.
    max_points : int or None, optional
        Display at most this many points (minimum 4), or all with None.
    language : {"fr", "en"}, optional
        Language for this call only. Defaults to French.

    Returns
    -------
    matplotlib.figure.Figure
        Descending individual weights or shares. Contributors with zero weight
        are excluded.

    Raises
    ------
    ValueError
        The selected data or grouping does not match the chart requirements.

    Notes
    -----
    Rendering collects the selected data and requires Matplotlib.
    """
    text = ChartLabels(language, decimals)
    metric, _, points = _curve_points(contributor_totals, contributor_columns, basis)
    points = _scaled(points, [] if normalized else ["WEIGHT"], scale)
    figure = Figure(figsize=(8, 3.8), layout="constrained")
    axes = figure.add_subplot()
    axes.set_title(
        f"{title or metric} · {text['impacts']} ({basis})",
        loc="left",
        color=_NAVY,
        weight="bold",
        pad=14,
    )
    points = _sample(points, max_points)
    if points.is_empty():
        axes.text(0.5, 0.5, text["empty"], ha="center", va="center", color=_NAVY)
        axes.set_axis_off()
        return figure
    _draw_impacts(axes, points, text, normalized, unit)
    return figure


def _annotate_impacts(
    axes: Axes,
    ranks: list[int],
    impacts: list,
    normalized: bool,
    text: ChartLabels,
) -> None:
    """Label individual points on short series."""
    if ranks[-1] <= 10:
        for rank, impact in zip(ranks, impacts):
            axes.annotate(
                text.percent(impact) if normalized else text.amount(impact),
                (rank, impact),
                xytext=(0, 8),
                ha="center",
                textcoords="offset points",
                color=_NAVY,
            )


def _draw_cumulative(
    axes: Axes,
    points: pl.DataFrame,
    population_size: int,
    text: ChartLabels,
) -> None:
    """Draw sampled cumulative shares at their original ranks."""
    shares = [0.0, *points["SHARE"].to_list()]
    ranks = [0, *points["RANK"].to_list()]
    crossing_index = int(points["BELOW_80_PERCENT"].sum()) + 1
    crossing = ranks[crossing_index]
    axes.plot(
        ranks,
        shares,
        color=_TEAL,
        lw=2.5,
        marker="o" if ranks[-1] <= 20 else None,
    )
    if population_size > ranks[-1]:
        axes.plot(
            [ranks[-1], population_size],
            [1, 1],
            color="#8195A6",
            ls=":",
            label=text["inactive"],
        )
    axes.fill_between(ranks, shares, color=_TEAL, alpha=0.08)
    axes.axhline(0.8, color=_CORAL, ls="--", label=text["threshold"])
    axes.vlines(crossing, 0, shares[crossing_index], color=_NAVY, linestyles="dotted")
    percentage = text.percent(crossing / population_size, 1)
    axes.scatter(
        [crossing],
        [shares[crossing_index]],
        color=_NAVY,
        zorder=4,
        label=f"{crossing} {text['of']} {population_size} ({percentage})",
    )
    if ranks[-1] <= 8:
        for position, share in zip(ranks[1:], shares[1:]):
            axes.annotate(
                text.percent(share),
                (position, share),
                xytext=(0, 8),
                textcoords="offset points",
                ha="center",
                color=_NAVY,
            )


def _draw_impacts(
    axes: Axes,
    points: pl.DataFrame,
    text: ChartLabels,
    normalized: bool,
    unit: str,
) -> None:
    """Plot sampled impacts at their true positions."""
    ranks = points["RANK"].to_list()
    impacts = points["INDIVIDUAL_SHARE" if normalized else "WEIGHT"].to_list()
    axes.plot(
        ranks, impacts, marker="o" if len(ranks) <= 30 else None, lw=2.5, color=_TEAL
    )
    _annotate_impacts(axes, ranks, impacts, normalized, text)
    if normalized:
        axes.yaxis.set_major_formatter(PercentFormatter(1))
    axes.set(
        xlabel=text["rank"],
        ylabel=(
            text["share"]
            if normalized
            else text["impact"] + (f" ({unit})" if unit else "")
        ),
        xlim=(0.8, max(ranks) + 0.2),
        ylim=(0, float(impacts[0]) * 1.18),
    )
    axes.xaxis.set_major_locator(MaxNLocator(integer=True))
    axes.grid(axis="y", color="#E0E9EF")
    axes.spines[:].set_visible(False)
