"""Explain movements between two Polars snapshots."""

from importlib import import_module
from typing import TYPE_CHECKING, TypedDict, Unpack, Literal
import polars as pl
from . import analysis, report
from .explanation import Explanation
from .translations import Labels
from .core import Engine, names

if TYPE_CHECKING:
    from matplotlib.figure import Figure

__all__ = ("ChangeAttribution",)


class _ImpactOptions(TypedDict, total=False):
    """Select which individual movements to display and how to scale them."""

    basis: str
    normalized: bool
    max_points: int | None
    decimals: int | None
    unit: str
    scale: float


class _RankingOptions(TypedDict, total=False):
    """Optional limits for the contributor chart.

    Attributes
    ----------
    top_n : int
        Maximum visible rank per view, including ties at the cutoff.
    materiality : float | None
        Absolute cutoff in metric units. Smaller contributions are grouped by
        direction. Zero or None disables the cutoff.
    """

    top_n: int
    materiality: float | None


def _select_group(
    data: pl.LazyFrame,
    by: list[str],
    group: object,
) -> tuple[pl.LazyFrame, str]:
    values = group if isinstance(group, tuple) else (() if group is None else (group,))
    if len(values) != len(by):
        raise ValueError("Provide one group value per axis.")
    if by:
        data = data.filter(
            [pl.col(axis) == pl.lit(value) for axis, value in zip(by, values)]
        )
    label = " / ".join(map(str, values)) if by else "Total"
    return data, label


def _stack_levels(
    rows: list[pl.LazyFrame],
    start: int = 1,
) -> pl.LazyFrame:
    """Stack levels and fill unused dimensions with nulls.

    Parameters
    ----------
    rows : list[polars.LazyFrame]
        Queries in depth order with any level-specific axes.
    start : int, optional
        Depth assigned to the first table.

    Returns
    -------
    polars.LazyFrame
        Rows tagged with LEVEL and nulls for dimensions unused at that depth.
    """
    return pl.concat(
        [
            frame.with_columns(LEVEL=pl.lit(level))
            for level, frame in enumerate(rows, start)
        ],
        how="diagonal",
    )


class ChangeAttribution(Engine):
    """Compare two snapshots using stable keys and additive metrics.

    Parameters
    ----------
    previous : polars.DataFrame | polars.LazyFrame
        Opening snapshot with at most one row per key.
    current : polars.DataFrame | polars.LazyFrame
        Closing snapshot with at most one row per key.
    keys : list[str]
        Stable columns that uniquely identify a record in each snapshot.
    metrics : list[str]
        Numeric additive columns in comparable units across snapshots.

    Raises
    ------
    ValueError
        Keys are missing or duplicated, schemas are incompatible or a measure is
        missing or nonfinite. Validation may scan lazy inputs.
    """

    def _children(
        self,
        by: list[str],
        drivers: list[str],
        metric: str,
    ) -> pl.LazyFrame:
        names(by, True)
        names(drivers)
        self._axes(by + drivers, metric)
        return self._summary(by + drivers, metric)

    def contributors(
        self,
        by: list[str],
        drivers: list[str],
        metric: str,
        top_n: int = 10,
        materiality: float | None = None,
    ) -> pl.LazyFrame:
        """Rank subgroup changes in the ABS, UP and DOWN views.

        Parameters
        ----------
        by : list[str]
            Parent grouping columns. An empty list selects the portfolio total.
        drivers : list[str]
            Columns that jointly identify one contributor within each parent group.
        metric : str
            Declared additive measure to analyze.
        top_n : int, optional
            Maximum visible rank per view, including ties at the cutoff.
        materiality : float | None, optional
            Absolute cutoff in metric units. Smaller contributions are grouped by
            direction. Zero or None disables the cutoff.

        Returns
        -------
        polars.LazyFrame
            Rows for three ranking views (ABS, UP, DOWN). Select one view before
            summing. OTHER and REST preserve signed totals.

        Raises
        ------
        ValueError
            The axes overlap or the display parameters are invalid.
        """
        analysis.options(top_n, materiality)
        return analysis.contributors(
            self._children(by, drivers, metric),
            ["METRIC", *by],
            drivers,
            analysis.Policy(top_n, materiality, self.tolerances.get(metric, 0)),
        )

    def concentration(
        self,
        by: list[str],
        drivers: list[str],
        metric: str,
    ) -> pl.LazyFrame:
        """Measure the concentration of individual changes before filtering.

        Parameters
        ----------
        by : list[str]
            Parent grouping columns. An empty list selects the portfolio total.
        drivers : list[str]
            Columns that jointly identify one contributor within each parent group.
        metric : str
            Declared additive measure to analyze.

        Returns
        -------
        polars.LazyFrame
            One row per parent and basis (ABS, UP, DOWN). N_80 is the smallest count
            reaching 80 percent. N_80_SHARE and ACTIVE_SHARE divide by N_TOTAL,
            including zero weights. With no active weight, N_80 and HHI are null.

        Raises
        ------
        ValueError
            The contributor columns are empty, invalid or overlap the parent axes.
        """
        return analysis.concentration(
            self._children(by, drivers, metric), ["METRIC", *by], drivers
        )

    def waterfall(
        self,
        by: list[str],
        metric: str,
        *,
        simplified: bool = False,
    ) -> pl.LazyFrame:
        """Show opening and closing stocks with six gross flows or three net effects.

        Parameters
        ----------
        by : list[str]
            Parent grouping columns. An empty list selects the portfolio total.
        metric : str
            Declared additive measure to analyze.
        simplified : bool, optional
            Pair signed flows into net entries, net migration and net volume instead
            of showing six separate flows.

        Returns
        -------
        polars.LazyFrame
            Five or eight ordered rows per group. Stocks start at zero and each flow
            starts at the preceding cumulative balance.
        """
        return report.waterfall(
            self.decompose(by, metric), ["METRIC", *by], simplified=simplified
        )

    # Keep public display options and the grid safety limit discoverable.
    def plot_migration_matrix(  # pylint: disable=too-many-arguments
        self,
        by: list[str],
        metric: str,
        *,
        unit: str = "",
        scale: float = 1,
        decimals: int | None = None,
        max_cells: int = 2_500,
        language: Literal["fr", "en"] = "fr",
    ) -> "Figure":
        """Render opening amounts and matched record counts for every route.

        Parameters
        ----------
        by : list[str]
            Ordered group axes used to build the complete matrix.
        metric : str
            Declared additive measure to analyze.
        unit : str, optional
            Display label for monetary amounts.
        scale : float, optional
            Positive finite display divisor (default 1). Use 1_000_000 for millions.
        decimals : int or None, optional
            Fixed annotation precision from 0 to 15. None keeps default formatting.
        max_cells : int, optional
            Maximum grid size before drawing a complete matrix.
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
        renderer = import_module(".plotting", __package__)
        return renderer.plot_migration_matrix(
            self.migration_matrix(by, metric, max_cells=max_cells),
            by,
            max_cells=max_cells,
            unit=unit,
            scale=scale,
            decimals=decimals,
            language=language,
        )

    # Preserve existing public parameters and expose language for API discovery.
    def plot_concentration(  # pylint: disable=too-many-arguments
        self,
        by: list[str],
        drivers: list[str],
        metric: str,
        *,
        group: object = None,
        basis: str = "ABS",
        decimals: int | None = None,
        max_points: int | None = 2_000,
        language: Literal["fr", "en"] = "fr",
    ) -> "Figure":
        """Show cumulative shares before applying any reporting thresholds.

        Parameters
        ----------
        by : list[str]
            Parent grouping columns. An empty list selects the portfolio total.
        drivers : list[str]
            Columns that jointly identify one contributor within each parent group.
        metric : str
            Declared additive measure to analyze.
        group : object, optional
            Scalar for one axis or a tuple in axis order. Omit for the portfolio
            total.
        basis : str, optional
            Weight of each net delta. ABS uses its magnitude, UP its positive part
            and DOWN the magnitude of its negative part.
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
        totals, label = _select_group(self._children(by, drivers, metric), by, group)
        renderer = import_module(".plotting", __package__)
        return renderer.plot_concentration(
            totals,
            drivers,
            basis=basis,
            decimals=decimals,
            max_points=max_points,
            language=language,
            title=f"{metric} · {label}",
        )

    def plot_marginal_impacts(
        self,
        by: list[str],
        drivers: list[str],
        metric: str,
        *,
        group: object = None,
        language: Literal["fr", "en"] = "fr",
        **display_options: Unpack[_ImpactOptions],
    ) -> "Figure":
        """Rank active contributors by individual impact in units or shares.

        Parameters
        ----------
        by : list[str]
            Parent grouping columns. An empty list selects the portfolio total.
        drivers : list[str]
            Columns that jointly identify one contributor within each parent group.
        metric : str
            Declared additive measure to analyze.
        group : object, optional
            Scalar for one axis or a tuple in axis order. Omit for the portfolio
            total.
        decimals : int or None, optional
            Fixed annotation precision from 0 to 15. None keeps default formatting.
        max_points : int or None, optional
            Display at most this many points (minimum 4), or all with None.
        language : {"fr", "en"}, optional
            Language for this call only. Defaults to French.

        Other Parameters
        ----------------
        basis : str, optional
            Weight of each net delta. ABS uses its magnitude, UP its positive part
            and DOWN the magnitude of its negative part.
        unit : str, optional
            Amount label, ignored for normalized shares.
        scale : float, optional
            Positive finite display divisor (default 1). Shares remain unchanged.
        normalized : bool, optional
            Divide each active weight by the sum of all weights in the chosen basis.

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
        totals, label = _select_group(self._children(by, drivers, metric), by, group)
        renderer = import_module(".plotting", __package__)
        return renderer.plot_marginal_impacts(
            totals,
            drivers,
            **display_options,
            language=language,
            title=f"{metric} · {label}",
        )

    # Preserve existing public parameters and expose language for API discovery.
    def plot_waterfall(  # pylint: disable=too-many-arguments
        self,
        by: list[str],
        metric: str,
        *,
        group: object = None,
        simplified: bool = False,
        unit: str = "",
        scale: float = 1,
        decimals: int | None = None,
        language: Literal["fr", "en"] = "fr",
    ) -> "Figure":
        """Render a group or the portfolio with the optional Matplotlib dependency.

        Parameters
        ----------
        by : list[str]
            Parent grouping columns. An empty list selects the portfolio total.
        metric : str
            Declared additive measure to analyze.
        group : object, optional
            Scalar for one axis or a tuple in axis order. Omit for the portfolio
            total.
        simplified : bool, optional
            Pair signed flows into net entries, net migration and net volume instead
            of showing six separate flows.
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
        data, label = _select_group(
            self.waterfall(by, metric, simplified=simplified), by, group
        )
        mode = Labels(language)["net" if simplified else "detailed"]
        renderer = import_module(".plotting", __package__)
        return renderer.plot_waterfall(
            data,
            title=f"{metric} · {label} · {mode}",
            unit=unit,
            scale=scale,
            decimals=decimals,
            language=language,
        )

    # Preserve existing public parameters and expose language for API discovery.
    def plot_contributors(  # pylint: disable=too-many-arguments
        self,
        by: list[str],
        drivers: list[str],
        metric: str,
        *,
        group: object = None,
        unit: str = "",
        scale: float = 1,
        decimals: int | None = None,
        language: Literal["fr", "en"] = "fr",
        **ranking: Unpack[_RankingOptions],
    ) -> "Figure":
        """Plot signed deltas in the absolute ranking for one group.

        Parameters
        ----------
        by : list[str]
            Parent grouping columns. An empty list selects the portfolio total.
        drivers : list[str]
            Columns that jointly identify one contributor within each parent group.
        metric : str
            Declared additive measure to analyze.
        group : object, optional
            Scalar for one axis or a tuple in axis order. Omit for the portfolio
            total.
        unit : str, optional
            Display label for monetary amounts.
        scale : float, optional
            Positive finite display divisor (default 1). Use 1_000_000 for millions.
        decimals : int or None, optional
            Fixed annotation precision from 0 to 15. None keeps default formatting.
        language : {"fr", "en"}, optional
            Language for this call only. Defaults to French.

        Other Parameters
        ----------------
        top_n : int, optional
            Maximum visible rank per view, including ties at the cutoff.
        materiality : float, optional
            Absolute cutoff in metric units. Smaller contributions are grouped by
            direction. Zero or None disables the cutoff.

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
        data, label = _select_group(
            self.contributors(by, drivers, metric, **ranking), by, group
        )
        renderer = import_module(".plotting", __package__)
        return renderer.plot_contributors(
            data.filter(pl.col("VIEW") == "ABS"),
            drivers,
            title=f"{metric} · {label} · {Labels(language)['contributors']}",
            language=language,
            unit=unit,
            scale=scale,
            decimals=decimals,
        )

    def presence(
        self,
        columns: list[str],
    ) -> pl.LazyFrame:
        """Check distinct membership across the entire portfolio.

        Parameters
        ----------
        columns : list[str]
            Columns that jointly identify an entity across the entire portfolio.

        Returns
        -------
        polars.LazyFrame
            Distinct entities with HAS_PREV and HAS_CURR flags.

        Raises
        ------
        ValueError
            The requested columns are invalid or missing.
        """
        names(columns)
        self._axes(columns, self.metrics[0])
        previous_groups, current_groups = [
            source.select(columns)
            .unique()
            .with_columns(pl.lit(True).alias(presence_flag))
            for source, presence_flag in zip(self.sources, ["HAS_PREV", "HAS_CURR"])
        ]
        return previous_groups.join(
            current_groups, on=columns, how="full", coalesce=True
        ).with_columns(pl.col("HAS_PREV", "HAS_CURR").fill_null(False))

    # Keep the six existing positional parameters and the per-call language option.
    def explain(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        by: list[str],
        drilldown: list[str],
        metric: str,
        majority_threshold: float = 0.5,
        top_n: int = 10,
        materiality: float | None = None,
        *,
        language: Literal["fr", "en"] = "fr",
    ) -> Explanation:
        """Reconcile stocks, attribute effects and diagnose each group.

        Parameters
        ----------
        by : list[str]
            Parent grouping columns. An empty list selects the portfolio total.
        drilldown : list[str]
            Ordered descendant axes. Remaining key columns form the final level
            together.
        metric : str
            Declared additive measure to analyze.
        majority_threshold : float, optional
            Share a unique leading cause must strictly exceed. The allowed range is
            [0.5, 1).
        top_n : int, optional
            Maximum visible rank per view, including ties at the cutoff.
        materiality : float | None, optional
            Absolute cutoff in metric units. Smaller contributions are grouped by
            direction. Zero or None disables the cutoff.
        language : {"fr", "en"}, optional
            Language for this call only. Defaults to French.

        Returns
        -------
        Explanation
            Nine lazy tables. Call collect on the report to run the queries and
            enforce reconciliation.

        Raises
        ------
        ValueError
            The majority threshold, selected axes, metric or display limits are
            invalid.

        Notes
        -----
        Each diagnosis row describes one parent group and metric. For each
        signed record effect e, add max(e, 0) to GROSS_UP and max(-e, 0) to
        GROSS_DOWN before netting. Amounts use the metric's original unit.

        * ``DELTA = FINAL - INITIAL = GROSS_UP - GROSS_DOWN``.
        * ``TOP_DIRECTIONAL_AMOUNT`` is the maximum cause UP for an increase
          or the maximum cause DOWN for a decrease. ``TOP_DIRECTIONAL_CAUSES``
          lists all causes attaining that amount.
        * ``TOP_DIRECTIONAL_SHARE = TOP_DIRECTIONAL_AMOUNT / max(GROSS_UP, GROSS_DOWN)``.
        * ``COMPENSATION_RATE = min(GROSS_UP, GROSS_DOWN) / max(GROSS_UP, GROSS_DOWN)``.
        * ``TOP_NET_CAUSES`` lists all causes with the largest NET for an
          increase or the smallest NET for a decrease, where ``NET = UP - DOWN``.

        A zero denominator yields null. If DELTA is zero within tolerance,
        both leader lists, the leading amount and its share are null.
        MAJORITY_CAUSE requires a unique directional leader with a share
        strictly above majority_threshold. Display limits do not affect it.

        Examples
        --------
        >>> from example import attribution
        >>> report = attribution.explain(["TYPLIM"], ["GROUP_ID"], "EXPOSURE")
        >>> diagnosis = report.diagnosis.filter(pl.col("TYPLIM") == "A").collect()
        >>> diagnosis.select("GROSS_UP", "GROSS_DOWN", "DELTA").row(0)
        (120, 20, 100)
        >>> diagnosis["TOP_DIRECTIONAL_SHARE"].item() == 80 / 120
        True
        >>> diagnosis["COMPENSATION_RATE"].item() == 20 / 120
        True
        """
        analysis.options(top_n, materiality)
        if (
            not isinstance(majority_threshold, (int, float))
            or not 0.5 <= majority_threshold < 1
        ):
            raise ValueError(majority_threshold)
        names(by, True)
        names(drilldown, True)
        self._axes(by + drilldown, metric)
        policy = analysis.Policy(
            top_n, materiality, self.tolerances.get(metric, 0), majority_threshold
        )
        return self._build(by, drilldown, metric, policy, language)

    def _build(
        self,
        by: list[str],
        drilldown: list[str],
        metric: str,
        policy: analysis.Policy,
        language: Literal["fr", "en"],
    ) -> Explanation:
        group_columns = ["METRIC", *by]
        remaining_keys = [key for key in self.keys if key not in by + drilldown]
        levels = [[axis] for axis in drilldown] + (
            [remaining_keys] if remaining_keys else []
        )
        contributor_columns = drilldown + remaining_keys
        detail = self._detail(by, metric, contributor_columns)
        events = analysis.effects(detail, group_columns, contributor_columns)
        causes = analysis.causes(events, group_columns)
        parent_summary = self._summary(by, metric)
        levels_data = self._levels(
            (by, metric, levels), policy, parent_summary, detail, events
        )
        return Explanation(
            detail,
            levels_data["summary"],
            causes,
            levels_data["drivers"],
            levels_data["contributors"],
            levels_data["stats"],
            report.diagnosis(
                (parent_summary, causes, events, levels_data["stats"]),
                group_columns,
                contributor_columns,
                levels[0] if levels else [],
                policy,
                language=language,
            ),
            self._matrix(by, metric),
            levels_data["checks"],
        )

    def _levels(
        self,
        axes: tuple[list[str], str, list[list[str]]],
        policy: analysis.Policy,
        parent_summary: pl.LazyFrame,
        detail: pl.LazyFrame,
        events: pl.LazyFrame,
    ) -> dict[str, pl.LazyFrame]:
        by, metric, levels = axes
        group_columns = ["METRIC", *by]
        rows: dict[str, list[pl.LazyFrame]] = {
            "drivers": [],
            "contributors": [],
            "stats": [],
            "summary": [parent_summary],
            "checks": [report.checks(self, parent_summary, by, metric, detail)],
        }
        level_columns: list[str] = []
        for next_columns in levels or [[]]:
            rows["drivers"].append(
                analysis.drivers(
                    events, group_columns, level_columns, next_columns, policy
                )
            )
            level_columns = level_columns + next_columns
            child_summary = self._summary(by + level_columns, metric)
            if next_columns:
                rows["summary"].append(child_summary)
                rows["checks"].append(
                    report.checks(self, child_summary, by + level_columns, metric, None)
                )
            rows["contributors"].append(
                analysis.contributors(
                    child_summary, group_columns, level_columns, policy
                )
            )
            rows["stats"].append(
                analysis.concentration(child_summary, group_columns, level_columns)
            )
        return {
            key: (
                _stack_levels(values, 0)
                if key in ("summary", "checks")
                else _stack_levels(values) if levels else _stack_levels(values).limit(0)
            )
            for key, values in rows.items()
        }
