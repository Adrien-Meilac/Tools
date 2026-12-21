"""Event-based interval counts and exposure balances for Polars frames."""

from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from typing import TYPE_CHECKING, Generic, Literal

import polars as pl

from . import _timeline_plot as charts
from .eom import EOM, EOMRange
from .frames import FrameT as Frame, match_frame_type, require_columns

if TYPE_CHECKING:
    from matplotlib.figure import Figure

Field = str | pl.Expr


def _expr(field: Field) -> pl.Expr:
    return pl.col(field) if isinstance(field, str) else field


class Timeline(Generic[Frame]):
    """Track active intervals by calendar day, optionally grouped and weighted.

    Start is inclusive. End is exclusive unless end_inclusive=True. Null ends
    and 9999-12-31 mean open-ended. Missing starts and reversed intervals
    appear in invalid_intervals and are excluded from all calculations.
    Equal exclusive bounds describe an empty interval.

    Each row contributes one unit, even if its weight is zero or missing.
    Weight is constant over the interval. A null or nonfinite active weight makes the
    total amount unknown. DataFrame inputs yield DataFrames and LazyFrame
    inputs yield lazy queries.
    """

    # pylint: disable=too-many-arguments
    def __init__(
        self,
        df: Frame,
        start: Field,
        end: Field,
        *,
        by: str | Sequence[str] | None = None,
        weight: Field | None = None,
        end_inclusive: bool = False,
    ) -> None:
        self._input = df
        self._by = (by,) if isinstance(by, str) else tuple(by or ())
        reserved = {
            "date",
            "entries",
            "exits",
            "delta",
            "active",
            "active_amount",
            "start",
            "end",
            "_start",
            "_end",
            "_weight",
            "_target",
            "_amount",
            "_missing",
            "days",
            "gap_start",
            "gap_end",
            "gap_days",
            "previous_end",
            "current_start",
            "delta_days",
            "issue",
            "open_count",
            "_previous",
            "_label",
            "_lane",
            "_phase",
        }
        if reserved.intersection(self._by):
            raise ValueError("Rename grouping columns that conflict with timeline fields")
        schema = df.collect_schema()
        require_columns(schema, [*self._by, *(key for key in (start, end, weight) if isinstance(key, str))])
        if {"_start", "_end", "_weight"}.intersection(schema):
            raise ValueError("Reserved interval fields in source")
        self._weighted = weight is not None
        self._inclusive = end_inclusive
        first = _expr(start).cast(pl.Date)
        last = _expr(end).cast(pl.Date).replace(date.max, None)
        invalid = first.is_null() | (last < first).fill_null(False)
        self._invalid = df.lazy().filter(invalid)
        self._empty = df.lazy().filter((first == last) & pl.lit(not end_inclusive))
        if end_inclusive:
            last = last.dt.offset_by("1d")
        fields = [first.alias("_start"), last.alias("_end")]
        if weight is not None:
            amount = _expr(weight)
            dtype = df.lazy().select(amount).collect_schema().dtypes()[0]
            if dtype.is_integer():
                amount = amount.cast(pl.Int128)
            elif not dtype.is_numeric() and dtype != pl.Null:
                raise TypeError("Weight must be numeric")
            elif dtype == pl.Null or dtype.is_float():
                amount = amount.cast(pl.Float64)
                amount = pl.when(amount.is_finite()).then(amount)
            fields.append(amount.alias("_weight"))
        # Evaluate window expressions on the original rows before discarding empty intervals.
        self._source = (
            df.lazy()
            .with_columns(*fields)
            .filter(
                pl.col("_start").is_not_null(),
                pl.col("_end").is_null() | (pl.col("_end") > pl.col("_start")),
            )
        )

    def _output(self, plan: pl.LazyFrame) -> Frame:
        return match_frame_type(plan, like=self._input)

    @property
    def invalid_intervals(self) -> Frame:
        """Original rows with missing starts or an end before the start.

        Examples
        --------
        >>> from datetime import date
        >>> import polars as pl
        >>> from dtc import Timeline
        >>> jan = lambda day: date(2025, 1, day)
        >>> rows = pl.DataFrame({"id": ["A", "B", "C"],
        ...                      "begin": [jan(1), jan(3), jan(7)],
        ...                      "stop": [jan(4), jan(5), jan(6)]})
        >>> periods = Timeline(rows, "begin", "stop")
        >>> periods.invalid_intervals["id"].to_list()
        ['C']
        """
        return self._output(self._invalid)

    def empty_intervals(self) -> Frame:
        """Original rows with equal exclusive bounds. Inclusive single days are valid.

        Examples
        --------
        >>> from datetime import date
        >>> import polars as pl
        >>> from dtc import Timeline
        >>> jan = lambda day: date(2025, 1, day)
        >>> rows = pl.DataFrame({"id": ["A", "B", "C"],
        ...                      "begin": [jan(1), jan(3), jan(7)],
        ...                      "stop": [jan(4), jan(5), jan(7)]})
        >>> periods = Timeline(rows, "begin", "stop")
        >>> periods.empty_intervals()["id"].to_list()
        ['C']
        """
        return self._output(self._empty)

    def _duplicates(self) -> pl.LazyFrame:
        keys = [*self._by, "_start", "_end"]
        fields = ["_start", "_end"] + (["_weight"] if self._weighted else [])
        return self._source.filter(pl.struct(keys).is_duplicated()).drop(fields)

    def duplicates(self) -> Frame:
        """All original rows sharing valid normalized bounds within a key, including first copies.

        Examples
        --------
        >>> from datetime import date
        >>> import polars as pl
        >>> from dtc import Timeline
        >>> jan = lambda day: date(2025, 1, day)
        >>> rows = pl.DataFrame({"id": ["A", "B", "C"],
        ...                      "begin": [jan(1), jan(3), jan(7)],
        ...                      "stop": [jan(4), jan(5), jan(8)]})
        >>> periods = Timeline(pl.concat([rows, rows.head(1)]), "begin", "stop")
        >>> periods.duplicates().height
        2
        """
        return self._output(self._duplicates())

    def _open_groups(self) -> pl.LazyFrame:
        opened = self._source.filter(pl.col("_end").is_null())
        count = pl.len().alias("open_count")
        counts = opened.group_by(self._by).agg(count) if self._by else opened.select(count)
        return counts.filter(pl.col("open_count") > 1)

    def multiple_open_intervals(self) -> Frame:
        """One row per key with two or more valid open intervals.

        Examples
        --------
        >>> from datetime import date
        >>> import polars as pl
        >>> from dtc import Timeline
        >>> jan = lambda day: date(2025, 1, day)
        >>> rows = pl.DataFrame({"id": ["A", "B", "C"],
        ...                      "begin": [jan(1), jan(3), jan(7)],
        ...                      "stop": [jan(4), None, None]})
        >>> periods = Timeline(rows, "begin", "stop")
        >>> periods.multiple_open_intervals().height
        1
        """
        return self._output(self._open_groups())

    def _previous_end(self, coverage: bool) -> pl.Expr:
        # A value beyond every representable end keeps an open interval dominant.
        finish = pl.col("_end").cast(pl.Int64).fill_null(2**32)
        previous = finish.cum_max() if coverage else finish
        return self._window(previous.shift(1))

    def _ordered(self) -> pl.LazyFrame:
        return self._source.sort([*self._by, "_start", "_end"], nulls_last=True)

    def _components(self, contiguous: bool, name: str) -> pl.LazyFrame:
        # With exclusive ends, equality is adjacency, not overlap.
        start = pl.col("_start").cast(pl.Int64)
        previous = self._previous_end(coverage=True)
        new = start > previous if contiguous else start >= previous
        return (
            self._ordered()
            .with_columns(new.fill_null(True).alias(name))
            .with_columns(self._window(pl.col(name).cast(pl.Int64).cum_sum()).alias(name))
        )

    def components(
        self, *, contiguous: bool = False, id_col: str | None = None, component_col: str = "component_id"
    ) -> Frame:
        """Return valid, nonempty source rows in key and date order, including isolated rows.

        Connected intervals share an ordinal starting at 1 within each key.
        With id_col, use the minimum source ID instead. Supply unique, non-null
        IDs within each key. Set contiguous to include immediately adjacent intervals.

        Parameters
        ----------
        contiguous
            Combine adjacent intervals as well as overlaps.
        id_col
            Unique, non-null row identifier. Its minimum labels each component.
        component_col
            New column that holds the component identifier.

        Examples
        --------
        >>> from datetime import date
        >>> import polars as pl
        >>> from dtc import Timeline
        >>> jan = lambda day: date(2025, 1, day)
        >>> rows = pl.DataFrame({"id": ["A", "B", "C"],
        ...                      "begin": [jan(1), jan(3), jan(7)],
        ...                      "stop": [jan(4), jan(5), jan(8)]})
        >>> periods = Timeline(rows, "begin", "stop")
        >>> periods.components()["component_id"].to_list()
        [1, 1, 2]
        >>> periods.components(id_col="id", component_col="chain")["chain"].to_list()
        ['A', 'A', 'C']
        """
        internal = {"_start", "_end", "_weight"}
        columns = [name for name in self._source.collect_schema() if name not in internal]
        if component_col in columns or component_col in internal:
            raise ValueError(f"Component column already in use: {component_col}")
        grouped = self._components(contiguous, component_col)
        if id_col is not None:
            if id_col not in columns:
                raise ValueError(f"Unknown identifier: {id_col}")
            grouped = grouped.with_columns(
                pl.col(id_col).min().over([*self._by, component_col]).alias(component_col)
            )
        return self._output(grouped.select(*columns, component_col))

    def merge(self, *, contiguous: bool = False) -> Frame:
        """Return one start/end pair per component and key, in chronological order.

        Ends use the input convention. An open component ends at null, including
        when the source used 9999-12-31. Amounts are not aggregated.

        Parameters
        ----------
        contiguous
            Combine adjacent intervals as well as overlaps.

        Examples
        --------
        >>> from datetime import date
        >>> import polars as pl
        >>> from dtc import Timeline
        >>> jan = lambda day: date(2025, 1, day)
        >>> rows = pl.DataFrame({"id": ["A", "B", "C"],
        ...                      "begin": [jan(1), jan(3), jan(5)],
        ...                      "stop": [jan(4), jan(5), jan(8)]})
        >>> periods = Timeline(rows, "begin", "stop")
        >>> periods.merge().height
        2
        >>> periods.merge(contiguous=True).height
        1
        """
        finish = pl.when(pl.col("_end").is_not_null().all()).then(pl.col("_end").max())
        if self._inclusive:
            finish = finish.dt.offset_by("-1d")
        merged = (
            self._components(contiguous, "_previous")
            .group_by([*self._by, "_previous"], maintain_order=True)
            .agg(start=pl.col("_start").min(), end=finish)
            .drop("_previous")
        )
        return self._output(merged)

    def _boundaries(self, coverage: bool) -> pl.LazyFrame:
        return (
            self._ordered()
            .select(*self._by, "_start", "_end")
            .with_columns(_previous=self._previous_end(coverage))
            .with_columns(delta_days=pl.col("_start").cast(pl.Int64) - pl.col("_previous"))
        )

    def _gaps(self) -> pl.LazyFrame:
        return (
            self._boundaries(True)
            .filter(pl.col("delta_days") > 0)
            .select(
                *self._by,
                gap_start=pl.col("_previous").cast(pl.Date),
                gap_end=pl.col("_start"),
                gap_days=pl.col("delta_days"),
            )
        )

    def gaps(self) -> Frame:
        """Internal breaks in union coverage [gap_start, gap_end), in calendar days.

        Examples
        --------
        >>> from datetime import date
        >>> import polars as pl
        >>> from dtc import Timeline
        >>> jan = lambda day: date(2025, 1, day)
        >>> rows = pl.DataFrame({"id": ["A", "B", "C"],
        ...                      "begin": [jan(1), jan(3), jan(7)],
        ...                      "stop": [jan(4), jan(5), jan(8)]})
        >>> periods = Timeline(rows, "begin", "stop")
        >>> periods.gaps().rows()
        [(datetime.date(2025, 1, 5), datetime.date(2025, 1, 7), 2)]
        """
        return self._output(self._gaps())

    def _discontinuities(self) -> pl.LazyFrame:
        finite = pl.col("_previous") < 2**32
        return (
            self._boundaries(False)
            .filter(pl.col("delta_days") != 0)
            .select(
                *self._by,
                previous_end=pl.when(finite).then(pl.col("_previous") - int(self._inclusive)).cast(pl.Date),
                current_start=pl.col("_start"),
                delta_days=pl.when(finite).then(pl.col("delta_days")),
                issue=pl.when(pl.col("delta_days") > 0).then(pl.lit("GAP")).otherwise(pl.lit("OVERLAP")),
            )
        )

    def discontinuities(self) -> Frame:
        """Nonadjacent consecutive pairs sorted by start then end (open last).

        previous_end follows the input convention. Positive distances are gaps
        from the preceding row only. An open predecessor gives a null distance.

        Examples
        --------
        >>> from datetime import date
        >>> import polars as pl
        >>> from dtc import Timeline
        >>> jan = lambda day: date(2025, 1, day)
        >>> rows = pl.DataFrame({"id": ["A", "B", "C"],
        ...                      "begin": [jan(1), jan(3), jan(7)],
        ...                      "stop": [jan(4), jan(5), jan(8)]})
        >>> periods = Timeline(rows, "begin", "stop")
        >>> periods.discontinuities().select("issue", "delta_days").rows()
        [('OVERLAP', -1), ('GAP', 2)]
        """
        return self._output(self._discontinuities())

    def quality_summary(self, checks: Sequence[str] | None = None) -> Frame:
        """Count selected observations, spans, adjacent pairs or groups independently.

        Parameters
        ----------
        checks
            Names of checks to run. Omit to run all checks.

        Examples
        --------
        >>> from datetime import date
        >>> import polars as pl
        >>> from dtc import Timeline
        >>> jan = lambda day: date(2025, 1, day)
        >>> rows = pl.DataFrame({"id": ["A", "B", "C"],
        ...                      "begin": [jan(1), jan(3), jan(7)],
        ...                      "stop": [jan(4), jan(5), jan(8)]})
        >>> periods = Timeline(rows, "begin", "stop")
        >>> periods.quality_summary(checks=["gaps"]).rows()
        [('gaps', 1, 'spans')]
        >>> periods.quality_summary().height
        7
        """
        plans = {
            "invalid_intervals": ("rows", lambda: self._invalid),
            "empty_intervals": ("rows", lambda: self._empty),
            "duplicates": ("rows", self._duplicates),
            "overlaps": ("spans", self._overlaps),
            "gaps": ("spans", self._gaps),
            "discontinuities": ("pairs", self._discontinuities),
            "multiple_open_intervals": ("groups", self._open_groups),
        }
        selected = list(plans) if checks is None else list(checks)
        if not selected or set(selected).difference(plans):
            raise ValueError(f"Choose checks from {list(plans)}")
        rows = []
        for name in selected:
            unit, plan = plans[name]
            rows.append(plan().select(check=pl.lit(name), anomalies=pl.len(), unit=pl.lit(unit)))
        return self._output(pl.concat(rows, parallel=False))

    def _flows(self, source: pl.LazyFrame, entering: bool) -> pl.LazyFrame:
        source = source if entering else source.filter(pl.col("_end").is_not_null())
        day = "_start" if entering else "_end"
        fields = [
            pl.col(day).alias("date"),
            pl.lit(int(entering), dtype=pl.Int64).alias("entries"),
            pl.lit(int(not entering), dtype=pl.Int64).alias("exits"),
        ]
        if self._weighted:
            amount = pl.col("_weight")
            missing = amount.is_null().cast(pl.Int64)
            fields.extend(
                [
                    (amount if entering else 0 - amount).alias("_amount"),
                    (missing if entering else -missing).alias("_missing"),
                ]
            )
        return source.select(*self._by, *fields)

    def _window(self, expr: pl.Expr) -> pl.Expr:
        return expr.over(self._by) if self._by else expr

    def _timeline(
        self, dates: pl.Series | None = None, *, monthly: bool = False, source: pl.LazyFrame | None = None
    ) -> pl.LazyFrame:
        keys = [*self._by, "date"]
        source = self._source if source is None else source
        changes = pl.concat([self._flows(source, True), self._flows(source, False)])
        if monthly:
            changes = changes.with_columns(pl.col("date").dt.month_end())
        aggregations = [pl.col("entries", "exits").sum()]
        if self._weighted:
            aggregations.append(pl.col("_amount", "_missing").sum())
        if dates is not None:
            # Add only the requested calendar points. Earlier events seed the opening stock.
            grid = dates.to_frame().lazy()
            if self._by:
                grid = source.select(self._by).unique().join(grid, how="cross")
            changes = pl.concat([changes, grid.with_columns(_target=pl.lit(True))], how="diagonal")
            aggregations.append(pl.col("_target").any())

        result = (
            changes.group_by(keys)
            .agg(aggregations)
            .sort(keys)
            .with_columns(delta=pl.col("entries") - pl.col("exits"))
            .with_columns(active=self._window(pl.col("delta").cum_sum()))
        )
        if self._weighted:
            known = self._window(pl.col("_missing").cum_sum()) == 0
            balance = self._window(pl.col("_amount").cum_sum())
            result = result.with_columns(active_amount=pl.when(known).then(balance)).drop(
                "_missing",
                "_amount",
            )
        if dates is not None:
            result = result.filter(pl.col("_target")).drop("_target")
        return result

    @property
    def events(self) -> Frame:
        """Entries, exits, net changes and closing balances on event days.

        Examples
        --------
        >>> from datetime import date
        >>> import polars as pl
        >>> from dtc import Timeline
        >>> jan = lambda day: date(2025, 1, day)
        >>> rows = pl.DataFrame({"id": ["A", "B", "C"],
        ...                      "begin": [jan(1), jan(3), jan(7)],
        ...                      "stop": [jan(4), jan(5), jan(8)]})
        >>> periods = Timeline(rows, "begin", "stop")
        >>> periods.events.select("entries","exits","active").rows()
        [(1, 0, 1), (1, 0, 2), (0, 1, 1), (0, 1, 0), (1, 0, 1), (0, 1, 0)]
        """
        return self._output(self._timeline())

    def overlaps(self, limit: int = 1) -> Frame:
        """Return half-open spans above limit, split at each event.

        Group by person to detect simultaneous events. A null end means that
        the final excess persists indefinitely.

        Parameters
        ----------
        limit
            Active count above which a period is flagged.

        Examples
        --------
        >>> from datetime import date
        >>> import polars as pl
        >>> from dtc import Timeline
        >>> jan = lambda day: date(2025, 1, day)
        >>> rows = pl.DataFrame({"id": ["A", "B", "C"],
        ...                      "begin": [jan(1), jan(3), jan(7)],
        ...                      "stop": [jan(4), jan(5), jan(8)]})
        >>> periods = Timeline(rows, "begin", "stop")
        >>> periods.overlaps().select("active", "days").rows()
        [(2, 1)]
        >>> periods.overlaps(limit=2).height
        0
        """
        return self._output(self._overlaps(limit))

    def _overlaps(self, limit: int = 1) -> pl.LazyFrame:
        if limit < 0:
            raise ValueError("limit must be nonnegative")
        spans = self._timeline().with_columns(end=self._window(pl.col("date").shift(-1)))
        return (
            spans.filter(pl.col("active") > limit)
            .rename({"date": "start"})
            .with_columns(days=(pl.col("end") - pl.col("start")).dt.total_days())
        )

    def daily(self, start: date, end: date) -> Frame:
        """Daily stocks and flows, including quiet days and both calendar bounds.

        Parameters
        ----------
        start
            First date or reporting month to include.
        end
            Last date or reporting month to include.

        Examples
        --------
        >>> from datetime import date
        >>> import polars as pl
        >>> from dtc import Timeline
        >>> jan = lambda day: date(2025, 1, day)
        >>> rows = pl.DataFrame({"id": ["A", "B", "C"],
        ...                      "begin": [jan(1), jan(3), jan(7)],
        ...                      "stop": [jan(4), jan(5), jan(8)]})
        >>> periods = Timeline(rows, "begin", "stop")
        >>> periods.daily(jan(1), jan(5))["active"].to_list()
        [1, 1, 2, 1, 0]
        >>> periods.daily(jan(3), jan(4))["delta"].to_list()
        [1, -1]
        """
        if start > end:
            raise ValueError("start must precede or equal end")
        days = pl.date_range(start, end, eager=True).rename("date")
        return self._output(self._timeline(days))

    def monthly(self, start: str | EOM, end: str | EOM) -> Frame:
        """Month-end stocks and flows aggregated over each full calendar month.

        Parameters
        ----------
        start
            First date or reporting month to include.
        end
            Last date or reporting month to include.

        Examples
        --------
        >>> from datetime import date
        >>> import polars as pl
        >>> from dtc import Timeline
        >>> jan = lambda day: date(2025, 1, day)
        >>> rows = pl.DataFrame({"id": ["A", "B", "C"],
        ...                      "begin": [jan(1), jan(3), jan(7)],
        ...                      "stop": [jan(4), jan(5), jan(8)]})
        >>> periods = Timeline(rows, "begin", "stop")
        >>> periods.monthly("2025-01", "2025-02")["active"].to_list()
        [0, 0]
        """
        days = pl.Series("date", [month.date for month in EOMRange(start, end)], dtype=pl.Date)
        return self._output(self._timeline(days, monthly=True))

    def at(self, dates: Iterable[date | EOM]) -> Frame:
        """Closing balances at distinct dates or reporting months in chronological order.

        Parameters
        ----------
        dates
            Observation dates or reporting months.

        Examples
        --------
        >>> from datetime import date
        >>> import polars as pl
        >>> from dtc import Timeline
        >>> jan = lambda day: date(2025, 1, day)
        >>> rows = pl.DataFrame({"id": ["A", "B", "C"],
        ...                      "begin": [jan(1), jan(3), jan(7)],
        ...                      "stop": [jan(4), jan(5), jan(8)]})
        >>> periods = Timeline(rows, "begin", "stop")
        >>> periods.at([jan(2), jan(3), jan(5)])["active"].to_list()
        [1, 2, 0]
        """
        days = pl.Series("date", [d.date if isinstance(d, EOM) else d for d in dates], dtype=pl.Date)
        stocks = self._timeline(days).drop("entries", "exits", "delta")
        return self._output(stocks)

    # pylint: disable=too-many-arguments,too-many-locals
    def _display_rows(
        self,
        *,
        where: pl.Expr | None,
        start: date | None,
        end: date | None,
        label: Field | None,
        max_rows: int,
        lane: str | None,
        phase: Field | None,
    ) -> tuple[pl.DataFrame, tuple[str, ...]]:
        if max_rows < 1:
            raise ValueError("max_rows must be positive")
        plan = self._source
        if where is not None:
            plan = plan.filter(where)
        if start is not None:
            plan = plan.filter(pl.col("_end").is_null() | (pl.col("_end") > start))
        if end is not None:
            plan = plan.filter(pl.col("_start") <= end)
        caption = _expr(label).cast(pl.String) if label is not None else pl.lit("")
        fields = [pl.col(name) for name in self._by]
        keys = self._by
        if lane is not None and lane not in keys:
            fields.append(pl.col(lane).alias("_lane"))
            keys = (*keys, "_lane")
        if phase is not None:
            fields.append(_expr(phase).cast(pl.String).alias("_phase"))
        order = [*keys, "_start", "_end", "_label"]
        if phase is not None:
            order.append("_phase")
        rows = (
            plan.select(*fields, "_start", "_end", caption.alias("_label"))
            .sort(order, nulls_last=True)
            .head(max_rows + 1)
            .collect(engine="streaming")
        )
        if rows.is_empty() or rows.height > max_rows:
            raise ValueError(f"Select between 1 and {max_rows} intervals with where or date bounds")
        return rows, keys

    # pylint: disable=too-many-arguments
    def render_intervals(
        self,
        *,
        where: pl.Expr | None = None,
        start: date | None = None,
        end: date | None = None,
        label: Field | None = None,
        lane: str | None = None,
        max_rows: int = 30,
        width: int = 90,
    ) -> str:
        """Unicode chart, ordered by key, lane, dates and label. Marks are local to each lane.

        Parameters
        ----------
        where
            Polars predicate applied before rendering.
        start
            First date or reporting month to include.
        end
            Last date or reporting month to include.
        label
            Field or expression used to label each interval.
        lane
            Field used to group observations into horizontal bands.
        max_rows
            Maximum number of source rows to display.
        width
            Target width of the text chart in characters.

        Examples
        --------
        >>> from datetime import date
        >>> import polars as pl
        >>> from dtc import Timeline
        >>> jan = lambda day: date(2025, 1, day)
        >>> rows = pl.DataFrame({"id": ["A", "B", "C"],
        ...                      "begin": [jan(1), jan(3), jan(7)],
        ...                      "stop": [jan(4), jan(5), jan(8)]})
        >>> periods = Timeline(rows, "begin", "stop")
        >>> "A" in periods.render_intervals(label="id", width=60)
        True
        """
        rows, keys = self._display_rows(
            where=where, start=start, end=end, label=label, max_rows=max_rows, lane=lane, phase=None
        )
        return charts.render(rows, keys, start, end, width)

    # pylint: disable=too-many-arguments
    def plot_intervals(
        self,
        *,
        where: pl.Expr | None = None,
        start: date | None = None,
        end: date | None = None,
        label: Field | None = None,
        lane: str | None = None,
        phase: Field | None = None,
        colors: Mapping[str, str] | None = None,
        highlight: bool | None = None,
        max_rows: int = 30,
    ) -> "Figure":
        """One row per observation. Both display bounds are inclusive.

        Lane adds a visual subgroup only. Phase supplies category labels for colors.
        Gap and overlap highlights default to off when either field is specified.
        Set highlight=True to inspect overlaps within each displayed subgroup.

        Parameters
        ----------
        where
            Polars predicate applied before rendering.
        start
            First date or reporting month to include.
        end
            Last date or reporting month to include.
        label
            Field or expression used to label each interval.
        lane
            Field used to group observations into horizontal bands.
        phase
            Field or expression that determines the colour of an interval.
        colors
            Mapping from phase labels to display colours.
        highlight
            Highlight intersections in the selected intervals.
        max_rows
            Maximum number of source rows to display.

        Examples
        --------
        >>> import matplotlib.pyplot as plt
        >>> from datetime import date
        >>> import polars as pl
        >>> from dtc import Timeline
        >>> jan = lambda day: date(2025, 1, day)
        >>> rows = pl.DataFrame({"id": ["A", "B", "C"],
        ...                      "begin": [jan(1), jan(3), jan(7)],
        ...                      "stop": [jan(4), jan(5), jan(8)]})
        >>> periods = Timeline(rows, "begin", "stop")
        >>> len(periods.plot_intervals(label="id").axes)
        1
        >>> plt.close("all")
        """
        rows, keys = self._display_rows(
            where=where, start=start, end=end, label=label, max_rows=max_rows, lane=lane, phase=phase
        )
        if highlight is None:
            highlight = lane is None and phase is None
        return charts.intervals(rows, keys, start, end, colors=colors, highlight=highlight)

    # pylint: disable=too-many-arguments
    def plot_lanes(
        self,
        lane: str,
        *,
        where: pl.Expr | None = None,
        start: date | None = None,
        end: date | None = None,
        phase: Field | None = None,
        colors: Mapping[str, str] | None = None,
        consolidated: bool = False,
        max_rows: int = 200,
    ) -> "Figure":
        """One band per lane within each key, optionally followed by the union of selected lanes.

        Simultaneous phases share the height of the band. The source row limit
        is checked before consolidation. A missing lane is retained.

        Parameters
        ----------
        lane
            Field used to group observations into horizontal bands.
        where
            Polars predicate applied before rendering.
        start
            First date or reporting month to include.
        end
            Last date or reporting month to include.
        phase
            Field or expression that determines the colour of an interval.
        colors
            Mapping from phase labels to display colours.
        consolidated
            Include the union of the selected lanes.
        max_rows
            Maximum number of source rows to display.

        Examples
        --------
        >>> import matplotlib.pyplot as plt
        >>> from datetime import date
        >>> import polars as pl
        >>> from dtc import Timeline
        >>> jan = lambda day: date(2025, 1, day)
        >>> rows = pl.DataFrame({"id": ["A", "B", "C"],
        ...                      "begin": [jan(1), jan(3), jan(7)],
        ...                      "stop": [jan(4), jan(5), jan(8)]})
        >>> periods = Timeline(rows, "begin", "stop")
        >>> len(periods.plot_lanes("id", consolidated=True).axes)
        1
        >>> plt.close("all")
        """
        rows, keys = self._display_rows(
            where=where, start=start, end=end, label=None, max_rows=max_rows, lane=lane, phase=phase
        )
        group = tuple(k for k in self._by if k != lane)
        if lane in self._by:
            keys = (*group, lane)
            rows = rows.sort([*keys, "_start", "_end"], nulls_last=True)
        union = None
        if consolidated:
            source = rows.select(*group, start="_start", end="_end")
            union = Timeline(source, "start", "end", by=group).merge(contiguous=True)
        return charts.lane_chart(rows, keys, start, end, colors=colors, union=union)

    # pylint: disable=too-many-arguments
    def plot_activity(
        self,
        start: date,
        end: date,
        *,
        metric: Literal["active", "active_amount", "entries", "exits", "delta"] = "active",
        frequency: Literal["daily", "monthly"] = "daily",
        where: pl.Expr | None = None,
        rolling: int | None = None,
        threshold: float | None = None,
    ) -> "Figure":
        """Plot daily values or whole calendar months, one series per selected key.

        Rolling windows count periods. Mark absolute changes from the previous
        plotted value at or above threshold. Filter keys before building the grid.

        Parameters
        ----------
        start
            First date or reporting month to include.
        end
            Last date or reporting month to include.
        metric
            Series to plot, such as active, entries, exits, delta or active_amount.
        frequency
            Use daily or monthly calendar points.
        where
            Polars predicate applied before rendering.
        rolling
            Number of periods in the moving average.
        threshold
            Mark absolute changes that reach this value.

        Examples
        --------
        >>> import matplotlib.pyplot as plt
        >>> from datetime import date
        >>> import polars as pl
        >>> from dtc import Timeline
        >>> jan = lambda day: date(2025, 1, day)
        >>> rows = pl.DataFrame({"id": ["A", "B", "C"],
        ...                      "begin": [jan(1), jan(3), jan(7)],
        ...                      "stop": [jan(4), jan(5), jan(8)]})
        >>> periods = Timeline(rows, "begin", "stop")
        >>> len(periods.plot_activity(jan(1), jan(8), rolling=3).axes)
        1
        >>> plt.close("all")
        """
        if start > end or frequency not in ("daily", "monthly"):
            raise ValueError("Choose ordered dates and daily or monthly frequency")
        if metric == "active_amount" and not self._weighted:
            raise ValueError("active_amount requires a weight")
        if (rolling is not None and rolling < 1) or (threshold is not None and threshold < 0):
            raise ValueError("Expected a positive window and a nonnegative threshold")
        monthly = frequency == "monthly"
        days = (
            pl.Series("date", [month.date for month in EOMRange(start, end)], dtype=pl.Date)
            if monthly
            else pl.date_range(start, end, eager=True).rename("date")
        )
        source = self._source if where is None else self._source.filter(where)
        # Retain exits on the first day and every interval contributing to opening stock.
        lower = start.replace(day=1) if monthly else start
        source = source.filter(
            pl.col("_start") <= days[-1], pl.col("_end").is_null() | (pl.col("_end") >= lower)
        )
        if self._by and source.select(self._by).unique().head(13).collect(engine="streaming").height > 12:
            raise ValueError("Use where to select at most 12 groups")
        data = self._timeline(days, monthly=monthly, source=source).select(*self._by, "date", metric)
        if rolling is not None:
            data = data.with_columns(_smooth=self._window(pl.col(metric).rolling_mean(rolling)))
        if threshold is not None:
            data = data.with_columns(_jump=self._window(pl.col(metric).diff()).abs() >= threshold)
        return charts.activity(data.collect(engine="streaming"), self._by, metric, rolling, threshold)
