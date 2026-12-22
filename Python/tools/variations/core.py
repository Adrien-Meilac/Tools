"""Pair records and compute additive effects."""

from decimal import Decimal
from math import isfinite
import polars as pl

__all__ = ("Engine", "AMOUNTS", "FLOWS")

FLOWS = ["ENTRY", "EXIT", "MIG_IN", "MIG_OUT", "VOLUME_INCREASE", "VOLUME_DECREASE"]
AMOUNTS = [
    "INITIAL",
    "FINAL",
    "DELTA",
    "MIG_NET",
    "VOLUME",
    "GROSS_UP",
    "GROSS_DOWN",
    *FLOWS,
]


def names(
    columns: list[str],
    allow_empty: bool = False,
) -> None:
    """Validate column names and reject duplicates.

    Parameters
    ----------
    columns : list[str]
        Candidate column names. Each must be a nonempty string.
    allow_empty : bool, optional
        Whether the list may be empty.

    Raises
    ------
    ValueError
        The list is invalid, contains duplicates or is unexpectedly empty.
    """
    if (
        not isinstance(columns, list)
        or (not columns and not allow_empty)
        or not all(isinstance(column, str) and column for column in columns)
        or len(set(columns)) != len(columns)
    ):
        raise ValueError(f"Invalid columns: {columns}")


def amount(
    value: float | Decimal,
) -> None:
    """Check that an absolute threshold is finite and nonnegative.

    Parameters
    ----------
    value : float | Decimal
        Amount to check in the units of the metric.

    Raises
    ------
    ValueError
        The amount is negative, nonfinite or not numeric.
    """
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float, Decimal))
        or not isfinite(value)
        or value < 0
    ):
        raise ValueError(f"Invalid amount: {value}")


def validate(
    data: pl.LazyFrame,
    columns: list[str],
    keys: list[str],
    check_unique_keys: bool,
) -> None:
    """Report up to four examples of invalid observations.

    Parameters
    ----------
    data : polars.LazyFrame
        Source snapshot. Validation collects up to four offending rows.
    columns : list[str]
        Columns checked for missing and nonfinite values.
    keys : list[str]
        Stable columns that uniquely identify a record in each snapshot.
    check_unique_keys : bool
        Check for duplicate combinations of key values.

    Raises
    ------
    ValueError
        A row fails a content or uniqueness check.
    """
    schema = data.collect_schema()
    invalid = [
        pl.col(column).is_null()
        | (~pl.col(column).is_finite() if schema[column].is_float() else pl.lit(False))
        for column in columns
    ]
    if check_unique_keys:
        invalid.append(pl.struct(keys).is_duplicated())
    invalid_rows = (
        data.filter(pl.any_horizontal(invalid))
        .select(list(dict.fromkeys(keys + columns)))
        .limit(4)
        .collect()
    )
    if invalid_rows.height:
        raise ValueError(
            f"Missing/nonfinite value or duplicate key: {invalid_rows.to_dicts()}"
        )


class Engine:
    """Match records and construct the individual effects.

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

    def __init__(
        self,
        previous: pl.DataFrame | pl.LazyFrame,
        current: pl.DataFrame | pl.LazyFrame,
        keys: list[str],
        metrics: list[str],
    ):
        names(keys)
        names(metrics)
        names(keys + metrics)
        self.keys, self.metrics = keys.copy(), metrics.copy()
        self.sources = previous.lazy(), current.lazy()
        self.schemas = [source.collect_schema() for source in self.sources]
        self.tolerances: dict[str, float] = {}
        self.types: dict[str, type[pl.DataType] | pl.DataType] = {}
        for schema in self.schemas:
            if missing := set(keys + metrics) - set(schema):
                raise ValueError(f"Missing columns {missing}")
        for key in keys:
            if self.schemas[0][key] != self.schemas[1][key]:
                raise ValueError(key)
        for metric in metrics:
            metric_types = [schema[metric] for schema in self.schemas]
            if not all(dtype.is_numeric() for dtype in metric_types):
                raise ValueError(metric)
            if any(dtype.is_float() for dtype in metric_types):
                if any(dtype.is_decimal() for dtype in metric_types):
                    raise ValueError(metric)
                self.types[metric] = pl.Float64
                self.tolerances[metric] = 1e-9
            elif any(dtype.is_decimal() for dtype in metric_types):
                self.types[metric] = pl.Decimal(
                    38, max(getattr(dtype, "scale", 0) for dtype in metric_types)
                )
            else:
                self.types[metric] = pl.Int64
        sides = []
        for source, schema, suffix in zip(self.sources, self.schemas, ["PREV", "CURR"]):
            validate(source, keys + metrics, keys, True)
            sides.append(
                source.select(
                    *keys,
                    pl.lit(True).alias("HAS_" + suffix),
                    *[
                        pl.col(column).alias(column + "_" + suffix)
                        for column in schema
                        if column not in keys
                    ],
                )
            )
        self.pairs = (
            sides[0]
            .join(sides[1], on=keys, how="full", coalesce=True)
            .with_columns(pl.col("HAS_PREV", "HAS_CURR").fill_null(False))
        )

    def set_tolerance(
        self,
        metric: str,
        absolute: float,
    ) -> None:
        """Set the absolute tolerance for a floating-point metric.

        Parameters
        ----------
        metric : str
            Declared additive measure to analyze.
        absolute : float
            Nonnegative absolute tolerance in the units of the selected metric.

        Raises
        ------
        ValueError
            The metric is not floating-point or the tolerance is invalid.
        """
        amount(absolute)
        if metric not in self.tolerances:
            raise ValueError(metric)
        self.tolerances[metric] = absolute

    def _axes(
        self,
        axes: list[str],
        metric: str,
    ) -> None:
        names(axes, True)
        if metric not in self.metrics:
            raise ValueError(metric)
        previous_schema, current_schema = self.schemas
        for axis in axes:
            if (
                axis not in previous_schema
                or axis not in current_schema
                or previous_schema[axis] != current_schema[axis]
                or axis in self.metrics
            ):
                raise ValueError(axis)
        if non_key_axes := [axis for axis in axes if axis not in self.keys]:
            for source in self.sources:
                validate(source, non_key_axes, self.keys, False)

    def details(
        self,
        columns: list[str] | None = None,
    ) -> pl.LazyFrame:
        """Return matched records with their previous and current attributes.

        Parameters
        ----------
        columns : list[str] | None, optional
            Source attributes to retain alongside keys, presence flags and metrics.
            None keeps all attributes.

        Returns
        -------
        polars.LazyFrame
            One row per matched or unmatched key with source columns suffixed _PREV
            and _CURR.

        Raises
        ------
        ValueError
            A requested column is absent from both snapshots or repeated.
        """
        if columns is None:
            return self.pairs
        names(columns, True)
        if set(columns) - set(self.schemas[0]) - set(self.schemas[1]):
            raise ValueError(columns)
        return self.pairs.select(
            *self.keys,
            "HAS_PREV",
            "HAS_CURR",
            *[
                column + "_" + suffix
                for column in dict.fromkeys(self.metrics + columns)
                if column not in self.keys
                for schema, suffix in zip(self.schemas, ["PREV", "CURR"])
                if column in schema
            ],
        )

    def _side(
        self,
        column: str,
        suffix: str,
    ) -> pl.Expr:
        return pl.col(column if column in self.keys else column + "_" + suffix)

    def _move(
        self,
        by: list[str],
    ) -> pl.Expr:
        return (
            pl.col("HAS_PREV")
            & pl.col("HAS_CURR")
            & (
                pl.any_horizontal(
                    [
                        self._side(column, "PREV") != self._side(column, "CURR")
                        for column in by
                    ]
                )
                if by
                else pl.lit(False)
            )
        )

    def _detail(
        self,
        by: list[str],
        metric: str,
        extra_columns: list[str],
    ) -> pl.LazyFrame:
        attributes = list(dict.fromkeys(by + extra_columns))
        base = self.pairs.select(
            *self.keys,
            "HAS_PREV",
            "HAS_CURR",
            *[
                column + "_" + suffix
                for column in [metric, *attributes]
                if column not in self.keys
                for suffix in ["PREV", "CURR"]
            ],
        )
        is_migration = self._move(by)
        has_previous, has_current = pl.col("HAS_PREV"), pl.col("HAS_CURR")
        previous_amount, current_amount = [
            pl.col(metric + "_" + suffix).cast(self.types[metric])
            for suffix in ("PREV", "CURR")
        ]
        zero = pl.lit(0).cast(self.types[metric])
        # Each pair has one primary leg and at most one departure.
        legs = (
            base.with_columns(
                _out=pl.concat_list(~has_current, pl.when(is_migration).then(True))
            )
            .explode("_out")
            .filter(pl.col("_out").is_not_null())
        )
        is_departure = pl.col("_out")

        def take(
            condition: pl.Expr,
            value: pl.Expr,
        ) -> pl.Expr:
            return pl.when(condition).then(value).otherwise(zero)

        legs = legs.with_columns(
            *[
                pl.when(is_departure)
                .then(self._side(axis, "PREV"))
                .otherwise(self._side(axis, "CURR"))
                .alias(axis)
                for axis in attributes
                if axis not in self.keys
            ],
            METRIC=pl.lit(metric),
            INITIAL=take(
                has_previous & (~is_migration | is_departure), previous_amount
            ),
            FINAL=take(~is_departure, current_amount),
            ENTRY=take(~has_previous, current_amount),
            EXIT=take(~has_current, -previous_amount),
            MIG_IN=take(is_migration & ~is_departure, previous_amount),
            MIG_OUT=take(is_migration & is_departure, -previous_amount),
            VOLUME=take(has_previous & ~is_departure, current_amount - previous_amount),
        )
        return self._gross(legs)

    @staticmethod
    def _gross(
        legs: pl.LazyFrame,
    ) -> pl.LazyFrame:
        volume = pl.col("VOLUME")
        return (
            legs.drop("_out")
            .with_columns(
                DELTA=pl.col("FINAL") - pl.col("INITIAL"),
                MIG_NET=pl.col("MIG_IN") + pl.col("MIG_OUT"),
                VOLUME_INCREASE=volume.clip(lower_bound=0),
                VOLUME_DECREASE=volume.clip(upper_bound=0),
            )
            .with_columns(
                GROSS_UP=pl.sum_horizontal(
                    [pl.col(flow).clip(lower_bound=0) for flow in FLOWS]
                ),
                GROSS_DOWN=pl.sum_horizontal(
                    [(-pl.col(flow)).clip(lower_bound=0) for flow in FLOWS]
                ),
            )
        )

    def _summary(
        self,
        by: list[str],
        metric: str,
    ) -> pl.LazyFrame:
        return (
            self._detail(by, metric, [])
            .group_by("METRIC", *by)
            .agg(pl.col(AMOUNTS).sum())
        )

    def decompose(
        self,
        by: list[str],
        metric: str | None = None,
    ) -> pl.LazyFrame:
        """Aggregate stocks and effects by metric and group. Use an empty list for the total.

        Parameters
        ----------
        by : list[str]
            Parent grouping columns. An empty list selects the portfolio total.
        metric : str | None, optional
            Declared measure to aggregate. None returns every declared metric in
            long format.

        Returns
        -------
        polars.LazyFrame
            One row per group and metric with stocks, signed effects, DELTA and
            gross directional amounts.

        Raises
        ------
        ValueError
            The metric or grouping columns are invalid.
        """
        selected_metrics = self.metrics if metric is None else [metric]
        self._axes(by, selected_metrics[0])
        return pl.concat(
            [
                self._summary(by, selected_metric)
                for selected_metric in selected_metrics
            ],
            how="vertical_relaxed",
        )

    def _matrix(
        self,
        by: list[str],
        metric: str,
        *,
        include_diagonal: bool = False,
    ) -> pl.LazyFrame:
        route = [axis + "_" + suffix for suffix in ["PREV", "CURR"] for axis in by]
        return (
            self.pairs.filter(
                (pl.col("HAS_PREV") & pl.col("HAS_CURR"))
                if include_diagonal
                else self._move(by)
            )
            .with_columns(
                *[
                    pl.col(axis).alias(axis + "_" + suffix)
                    for axis in by
                    if axis in self.keys
                    for suffix in ["PREV", "CURR"]
                ],
                METRIC=pl.lit(metric),
            )
            .group_by("METRIC", *route)
            .agg(
                N_KEYS=pl.len(),
                INITIAL=pl.col(metric + "_PREV").cast(self.types[metric]).sum(),
            )
        )

    def migration_matrix(
        self,
        by: list[str],
        metric: str,
        *,
        include_diagonal: bool = True,
        complete: bool = True,
        max_cells: int = 1_000_000,
    ) -> pl.LazyFrame:
        """Return initial amounts and matched key counts for each transition.

        Parameters
        ----------
        by : list[str]
            Nonempty list of axes defining both ends of each route.
        metric : str
            Declared additive measure to analyze.
        include_diagonal : bool, optional
            Include records that remain in the same group.
        complete : bool, optional
            Cross the union of observed group tuples and fill missing routes with
            zeros. Disable for high cardinality.
        max_cells : int, optional
            Limit the full grid before diagonal filtering. Complete mode collects
            distinct groups up front. Sparse mode skips this check.

        Returns
        -------
        polars.LazyFrame
            Opening amount and matched key count per route. Entries and exits do not
            count as transfers.

        Raises
        ------
        ValueError
            The axes are empty or the requested columns are invalid.
        """
        names(by)
        self._axes(by, metric)
        observed = self._matrix(by, metric, include_diagonal=include_diagonal)
        origin = [axis + "_PREV" for axis in by]
        destination = [axis + "_CURR" for axis in by]
        route = origin + destination
        if not complete:
            return observed.sort(route)
        groups = pl.concat([source.select(by) for source in self.sources]).unique()
        if (
            isinstance(max_cells, bool)
            or not isinstance(max_cells, int)
            or max_cells < 1
        ):
            raise ValueError("max_cells must be a positive integer.")
        distinct = groups.collect()
        if distinct.height**2 > max_cells:
            raise ValueError(
                f"Grid needs {distinct.height**2} cells, exceeding max_cells={max_cells}. "
                "Use complete=False or fewer groups."
            )
        groups = distinct.lazy()
        grid = groups.rename(dict(zip(by, origin))).join(
            groups.rename(dict(zip(by, destination))), how="cross"
        )
        if not include_diagonal:
            grid = grid.filter(
                pl.any_horizontal(
                    [
                        pl.col(left) != pl.col(right)
                        for left, right in zip(origin, destination)
                    ]
                )
            )
        return (
            grid.join(observed, on=route, how="left")
            .select(
                pl.lit(metric).alias("METRIC"),
                *route,
                pl.col("N_KEYS", "INITIAL").fill_null(0),
            )
            .sort(route)
        )
