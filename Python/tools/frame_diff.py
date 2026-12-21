"""Keyed Polars comparisons. Only reports and top-n samples are collected."""

from collections.abc import Iterator, Mapping, Sequence
from copy import copy
from dataclasses import dataclass
from decimal import Decimal
from math import isfinite
from types import MappingProxyType
from typing import Literal

import polars as pl

from .frames import Frame, row_count

Validation = Literal["1:1", "m:1", "1:m", "m:m"]


def _names(names: str | Sequence[str]) -> tuple[str, ...]:
    result = (names,) if isinstance(names, str) else tuple(names)
    if not result or len(set(result)) != len(result):
        raise ValueError("Expected distinct, nonempty column names")
    return result


@dataclass(frozen=True, slots=True, init=False, eq=False)
class FrameDiff:  # pylint: disable=too-many-instance-attributes
    """Compare actual and reference rows by key without collecting either frame.

    Integer codes use equality unless a threshold is supplied (zero is valid).
    Floats and decimals report numeric deltas even without a tolerance.
    Null keys remain unmatched unless nulls_equal=True. Paired null values agree.

    Use summary(batches=8) or collect_differences("MNT", batches=8) for large
    stable inputs. Each hash partition rescans the inputs independently. Peak
    join memory depends on the largest partition and the upstream query.

    Examples
    --------
    >>> import polars as pl
    >>> from dtc import FrameDiff
    >>> actual = pl.DataFrame({"id": [1, 2, 3], "amount": [10.0, 25.0, 30.0]})
    >>> base = pl.DataFrame({"id": [1, 2, 4], "amount": [10.0, 20.0, 40.0]})
    >>> actual
    shape: (3, 2)
    ┌─────┬────────┐
    │ id  ┆ amount │
    │ --- ┆ ---    │
    │ i64 ┆ f64    │
    ╞═════╪════════╡
    │ 1   ┆ 10.0   │
    │ 2   ┆ 25.0   │
    │ 3   ┆ 30.0   │
    └─────┴────────┘
    >>> base
    shape: (3, 2)
    ┌─────┬────────┐
    │ id  ┆ amount │
    │ --- ┆ ---    │
    │ i64 ┆ f64    │
    ╞═════╪════════╡
    │ 1   ┆ 10.0   │
    │ 2   ┆ 20.0   │
    │ 4   ┆ 40.0   │
    └─────┴────────┘
    >>> diff = FrameDiff(actual, base, on="id")
    >>> diff.counts.collect()
    shape: (1, 3)
    ┌─────┬─────────┬────────┐
    │ len ┆ nbr_err ┆ amount │
    │ --- ┆ ---     ┆ ---    │
    │ u32 ┆ u32     ┆ u32    │
    ╞═════╪═════════╪════════╡
    │ 2   ┆ 1       ┆ 1      │
    └─────┴─────────┴────────┘
    """

    actual: pl.LazyFrame
    reference: pl.LazyFrame
    on: tuple[str, ...]
    columns: tuple[str, ...]
    thresholds: Mapping[str, float]
    validate: Validation
    suffix: str
    nulls_equal: bool
    _left: pl.Schema
    _right: pl.Schema

    # pylint: disable=too-many-arguments
    def __init__(
        self,
        actual: Frame,
        reference: Frame,
        on: str | Sequence[str],
        *,
        columns: str | Sequence[str] | None = None,
        thresholds: Mapping[str, float] | None = None,
        validate: Validation = "1:1",
        suffix: str = "_REF",
        nulls_equal: bool = False,
    ) -> None:
        object.__setattr__(self, "actual", actual.lazy())
        object.__setattr__(self, "reference", reference.lazy())
        object.__setattr__(self, "on", _names(on))
        object.__setattr__(self, "thresholds", MappingProxyType(dict(thresholds or {})))
        object.__setattr__(self, "validate", validate)
        object.__setattr__(self, "suffix", suffix)
        object.__setattr__(self, "nulls_equal", nulls_equal)
        object.__setattr__(self, "_left", self.actual.collect_schema())
        object.__setattr__(self, "_right", self.reference.collect_schema())
        common = self._left.keys() & self._right.keys()
        if not common.issuperset(self.on):
            raise ValueError(f"Missing keys: {set(self.on) - common}")
        comparable = common.difference(self.on)
        object.__setattr__(
            self,
            "columns",
            tuple(name for name in self._left if name in comparable) if columns is None else _names(columns),
        )
        if not self.columns or not comparable.issuperset(self.columns):
            raise ValueError(f"Expected shared non-key columns. Available: {sorted(comparable)}")
        selected = {*self.on, *self.columns}
        if any(name + suffix in selected for name in self.columns):
            raise ValueError("Reference suffix collides with selected columns")
        for name, threshold in self.thresholds.items():
            if not isfinite(threshold) or threshold < 0:
                raise ValueError(f"Invalid threshold for {name}")
            if name in self.columns and not self._numeric(name):
                raise TypeError(f"Threshold requires a numeric field: {name}")

    @property
    def actual_only_columns(self) -> tuple[str, ...]:
        """Fields absent from the reference.

        Examples
        --------
        >>> import polars as pl
        >>> from dtc import FrameDiff
        >>> actual = pl.DataFrame({"id": [1, 2, 3], "amount": [10.0, 25.0, 30.0]})
        >>> base = pl.DataFrame({"id": [1, 2, 4], "amount": [10.0, 20.0, 40.0]})
        >>> diff = FrameDiff(actual.with_columns(new=1), base.with_columns(old=1), on="id")
        >>> diff.actual_only_columns
        ('new',)
        """
        return tuple(name for name in self._left if name not in self._right)

    @property
    def reference_only_columns(self) -> tuple[str, ...]:
        """Fields absent from the actual data.

        Examples
        --------
        >>> import polars as pl
        >>> from dtc import FrameDiff
        >>> actual = pl.DataFrame({"id": [1, 2, 3], "amount": [10.0, 25.0, 30.0]})
        >>> base = pl.DataFrame({"id": [1, 2, 4], "amount": [10.0, 20.0, 40.0]})
        >>> diff = FrameDiff(actual.with_columns(new=1), base.with_columns(old=1), on="id")
        >>> diff.reference_only_columns
        ('old',)
        """
        return tuple(name for name in self._right if name not in self._left)

    def schema_diff(self) -> pl.DataFrame:
        """List missing columns and type changes, including keys.

        Examples
        --------
        >>> import polars as pl
        >>> from dtc import FrameDiff
        >>> actual = pl.DataFrame({"id": [1, 2, 3], "amount": [10.0, 25.0, 30.0]})
        >>> base = pl.DataFrame({"id": [1, 2, 4], "amount": [10.0, 20.0, 40.0]})
        >>> diff = FrameDiff(actual.with_columns(new=1), base.with_columns(old=1), on="id")
        >>> diff.schema_diff().sort("column")
        shape: (2, 3)
        ┌────────┬──────────────┬────────────┐
        │ column ┆ dtype_actual ┆ dtype_base │
        │ ---    ┆ ---          ┆ ---        │
        │ str    ┆ str          ┆ str        │
        ╞════════╪══════════════╪════════════╡
        │ new    ┆ Int32        ┆ null       │
        │ old    ┆ null         ┆ Int32      │
        └────────┴──────────────┴────────────┘
        """
        return pl.DataFrame(
            [
                (
                    name,
                    str(self._left[name]) if name in self._left else None,
                    str(self._right[name]) if name in self._right else None,
                )
                for name in dict.fromkeys([*self._left, *self._right])
                if self._left.get(name) != self._right.get(name)
            ],
            schema={"column": pl.String, "dtype_actual": pl.String, "dtype_base": pl.String},
            orient="row",
        )

    @property
    def added(self) -> pl.LazyFrame:
        """Actual rows with no reference key.

        Examples
        --------
        >>> import polars as pl
        >>> from dtc import FrameDiff
        >>> actual = pl.DataFrame({"id": [1, 2, 3], "amount": [10.0, 25.0, 30.0]})
        >>> base = pl.DataFrame({"id": [1, 2, 4], "amount": [10.0, 20.0, 40.0]})
        >>> diff = FrameDiff(actual, base, on="id")
        >>> diff.added.collect().sort("id", nulls_last=True)
        shape: (1, 2)
        ┌─────┬────────┐
        │ id  ┆ amount │
        │ --- ┆ ---    │
        │ i64 ┆ f64    │
        ╞═════╪════════╡
        │ 3   ┆ 30.0   │
        └─────┴────────┘
        """
        return self.actual.join(
            self.reference.select(self.on), how="anti", on=self.on, nulls_equal=self.nulls_equal
        )

    @property
    def removed(self) -> pl.LazyFrame:
        """Reference rows with no actual key.

        Examples
        --------
        >>> import polars as pl
        >>> from dtc import FrameDiff
        >>> actual = pl.DataFrame({"id": [1, 2, 3], "amount": [10.0, 25.0, 30.0]})
        >>> base = pl.DataFrame({"id": [1, 2, 4], "amount": [10.0, 20.0, 40.0]})
        >>> diff = FrameDiff(actual, base, on="id")
        >>> diff.removed.collect().sort("id", nulls_last=True)
        shape: (1, 2)
        ┌─────┬────────┐
        │ id  ┆ amount │
        │ --- ┆ ---    │
        │ i64 ┆ f64    │
        ╞═════╪════════╡
        │ 4   ┆ 40.0   │
        └─────┴────────┘
        """
        return self.reference.join(
            self.actual.select(self.on), how="anti", on=self.on, nulls_equal=self.nulls_equal
        )

    def _pairs(self, columns: Sequence[str]) -> pl.LazyFrame:
        fields = [*self.on, *columns]
        return (
            self.actual.select(fields)
            .join(
                self.reference.select(fields),
                how="inner",
                on=self.on,
                validate=self.validate,
                suffix=self.suffix,
                nulls_equal=self.nulls_equal,
            )
            .select(*self.on, *(field for name in columns for field in (name, name + self.suffix)))
        )

    @property
    def matched(self) -> pl.LazyFrame:
        """Pairs of rows sharing the same key.

        Examples
        --------
        >>> import polars as pl
        >>> from dtc import FrameDiff
        >>> actual = pl.DataFrame({"id": [1, 2, 3], "amount": [10.0, 25.0, 30.0]})
        >>> base = pl.DataFrame({"id": [1, 2, 4], "amount": [10.0, 20.0, 40.0]})
        >>> diff = FrameDiff(actual, base, on="id")
        >>> diff.matched.collect().sort("id", nulls_last=True)
        shape: (2, 3)
        ┌─────┬────────┬────────────┐
        │ id  ┆ amount ┆ amount_REF │
        │ --- ┆ ---    ┆ ---        │
        │ i64 ┆ f64    ┆ f64        │
        ╞═════╪════════╪════════════╡
        │ 1   ┆ 10.0   ┆ 10.0       │
        │ 2   ┆ 25.0   ┆ 20.0       │
        └─────┴────────┴────────────┘
        """
        return self._pairs(self.columns)

    @property
    def discrepancies(self) -> pl.LazyFrame:
        """Full rows for changed or unpaired keys, retaining both key columns.

        Examples
        --------
        >>> import polars as pl
        >>> from dtc import FrameDiff
        >>> actual = pl.DataFrame({"id": [1, 2, 3], "amount": [10.0, 25.0, 30.0]})
        >>> base = pl.DataFrame({"id": [1, 2, 4], "amount": [10.0, 20.0, 40.0]})
        >>> diff = FrameDiff(actual, base, on="id")
        >>> diff.discrepancies.collect().sort("id", nulls_last=True)
        shape: (3, 4)
        ┌──────┬────────┬────────┬────────────┐
        │ id   ┆ amount ┆ id_REF ┆ amount_REF │
        │ ---  ┆ ---    ┆ ---    ┆ ---        │
        │ i64  ┆ f64    ┆ i64    ┆ f64        │
        ╞══════╪════════╪════════╪════════════╡
        │ 2    ┆ 25.0   ┆ 2      ┆ 20.0       │
        │ 3    ┆ 30.0   ┆ null   ┆ null       │
        │ null ┆ null   ┆ 4      ┆ 40.0       │
        └──────┴────────┴────────┴────────────┘
        """
        left = self.actual.with_columns(pl.lit(True).alias("__diff_left"))
        right = self.reference.with_columns(pl.lit(True).alias("__diff_right"))
        if {"__diff_left", "__diff_right"}.intersection(self._left.keys() | self._right.keys()):
            raise ValueError("Reserved comparison marker in input")
        pairs = left.join(
            right,
            on=self.on,
            how="full",
            coalesce=False,
            suffix=self.suffix,
            validate=self.validate,
            nulls_equal=self.nulls_equal,
        )
        return pairs.filter(
            pl.col("__diff_left").is_null() | pl.col("__diff_right").is_null() | self._changed()
        ).drop("__diff_left", "__diff_right")

    def _numeric(self, name: str) -> bool:
        types = [t for t in (self._left[name], self._right[name]) if t != pl.Null]
        return all(t.is_numeric() for t in types) and (
            name in self.thresholds or any(t.is_float() or t.is_decimal() for t in types)
        )

    def _delta(self, name: str) -> pl.Expr:
        left, right = pl.col(name), pl.col(name + self.suffix)
        if not self._numeric(name):
            return left.ne_missing(right)
        if all(t.is_integer() or t == pl.Null for t in (self._left[name], self._right[name])):
            return left.cast(pl.Int128) - right.cast(pl.Int128)
        if any(t.is_float() for t in (self._left[name], self._right[name])):
            return (left.cast(pl.Float64) - right.cast(pl.Float64)).fill_nan(None)
        return left - right

    def _mismatch(self, name: str) -> pl.Expr:
        left, right = pl.col(name), pl.col(name + self.suffix)
        different = left.ne_missing(right)
        tolerance = self.thresholds.get(name, 0)
        if not tolerance:
            return different
        types = self._left[name], self._right[name]
        if any(t.is_float() for t in types):
            # Compare inclusive bounds too: 1.01 - 1.00 can slightly exceed 0.01.
            a, b = left.cast(pl.Float64), right.cast(pl.Float64)
            outside = ((a > b + tolerance) | (a < b - tolerance)) & (
                (b > a + tolerance) | (b < a - tolerance)
            )
        elif any(t.is_decimal() for t in types):
            outside = self._delta(name).abs() > Decimal(str(tolerance))
        else:
            outside = self._delta(name).abs() > int(tolerance)
        return different & outside.fill_null(True)

    def _changed(self) -> pl.Expr:
        return pl.any_horizontal([self._mismatch(name) for name in self.columns])

    @property
    def changed(self) -> pl.LazyFrame:
        """Matched pairs differing in at least one selected field.

        Examples
        --------
        >>> import polars as pl
        >>> from dtc import FrameDiff
        >>> actual = pl.DataFrame({"id": [1, 2, 3], "amount": [10.0, 25.0, 30.0]})
        >>> base = pl.DataFrame({"id": [1, 2, 4], "amount": [10.0, 20.0, 40.0]})
        >>> diff = FrameDiff(actual, base, on="id")
        >>> diff.changed.collect().sort("id", nulls_last=True)
        shape: (1, 3)
        ┌─────┬────────┬────────────┐
        │ id  ┆ amount ┆ amount_REF │
        │ --- ┆ ---    ┆ ---        │
        │ i64 ┆ f64    ┆ f64        │
        ╞═════╪════════╪════════════╡
        │ 2   ┆ 25.0   ┆ 20.0       │
        └─────┴────────┴────────────┘
        """
        return self.matched.filter(self._changed())

    @property
    def unchanged(self) -> pl.LazyFrame:
        """Matched pairs within all tolerances.

        Examples
        --------
        >>> import polars as pl
        >>> from dtc import FrameDiff
        >>> actual = pl.DataFrame({"id": [1, 2, 3], "amount": [10.0, 25.0, 30.0]})
        >>> base = pl.DataFrame({"id": [1, 2, 4], "amount": [10.0, 20.0, 40.0]})
        >>> diff = FrameDiff(actual, base, on="id")
        >>> diff.unchanged.collect().sort("id", nulls_last=True)
        shape: (1, 3)
        ┌─────┬────────┬────────────┐
        │ id  ┆ amount ┆ amount_REF │
        │ --- ┆ ---    ┆ ---        │
        │ i64 ┆ f64    ┆ f64        │
        ╞═════╪════════╪════════════╡
        │ 1   ┆ 10.0   ┆ 10.0       │
        └─────┴────────┴────────────┘
        """
        return self.matched.filter(~self._changed())

    @property
    def counts(self) -> pl.LazyFrame:
        """Count mismatches among paired rows in a single lazy row.

        Returns
        -------
        polars.LazyFrame
            len: number of matched pairs; nbr_err: pairs with at least one
            mismatch; each compared field: pairs differing in that field.
            Added and removed rows are reported in summary(), not here.

        Examples
        --------
        >>> import polars as pl
        >>> from dtc import FrameDiff
        >>> actual = pl.DataFrame({"id": [1, 2, 3], "amount": [10.0, 25.0, 30.0]})
        >>> base = pl.DataFrame({"id": [1, 2, 4], "amount": [10.0, 20.0, 40.0]})
        >>> diff = FrameDiff(actual, base, on="id")
        >>> diff.counts.collect()
        shape: (1, 3)
        ┌─────┬─────────┬────────┐
        │ len ┆ nbr_err ┆ amount │
        │ --- ┆ ---     ┆ ---    │
        │ u32 ┆ u32     ┆ u32    │
        ╞═════╪═════════╪════════╡
        │ 2   ┆ 1       ┆ 1      │
        └─────┴─────────┴────────┘
        """
        return self.matched.select(
            pl.len(),
            self._changed().sum().alias("nbr_err"),
            *(self._mismatch(name).sum().alias(name) for name in self.columns),
        )

    def _parts(self, batches: int) -> Iterator["FrameDiff"]:
        if batches < 1:
            raise ValueError("batches must be positive")
        if batches == 1:
            yield self
            return
        if any(self._left[k] != self._right[k] for k in self.on):
            raise TypeError("Align key types before partitioning")
        bucket = pl.struct(self.on).hash() % batches
        for index in range(batches):
            part = copy(self)
            object.__setattr__(part, "actual", self.actual.filter(bucket == index))
            object.__setattr__(part, "reference", self.reference.filter(bucket == index))
            yield part

    def _totals(self, batches: int) -> pl.DataFrame:
        rows = []
        for part in self._parts(batches):
            plan = part.matched.select(pl.len(), self._changed().sum().alias("nbr_err"))
            paired = plan.collect(engine="streaming")
            added = part.added.select(pl.len().alias("actual_only")).collect(engine="streaming")
            removed = part.removed.select(pl.len().alias("reference_only")).collect(engine="streaming")
            rows.append(paired.hstack(added).hstack(removed))
        return pl.concat(rows).cast(pl.UInt64).sum()

    def summary(self, *, batches: int = 1) -> pl.DataFrame:
        """Global pair counts and schema warnings. Counts are pairs for nonunique joins.

        Parameters
        ----------
        batches
            Number of hash partitions. Each partition reads both sources again.

        Examples
        --------
        >>> import polars as pl
        >>> from dtc import FrameDiff
        >>> actual = pl.DataFrame({"id": [1, 2, 3], "amount": [10.0, 25.0, 30.0]})
        >>> base = pl.DataFrame({"id": [1, 2, 4], "amount": [10.0, 20.0, 40.0]})
        >>> diff = FrameDiff(actual, base, on="id")
        >>> diff.summary().select("changed", "added", "removed")
        shape: (1, 3)
        ┌─────────┬───────┬─────────┐
        │ changed ┆ added ┆ removed │
        │ ---     ┆ ---   ┆ ---     │
        │ u64     ┆ u64   ┆ u64     │
        ╞═════════╪═══════╪═════════╡
        │ 1       ┆ 1     ┆ 1       │
        └─────────┴───────┴─────────┘
        >>> diff.summary(batches=2).equals(diff.summary())
        True
        """
        totals = self._totals(batches)
        if self.validate == "1:1":
            actual = totals["len"].item() + totals["actual_only"].item()
            reference = totals["len"].item() + totals["reference_only"].item()
        else:
            actual = row_count(self.actual)
            reference = row_count(self.reference)
        return totals.select(
            actual=pl.lit(actual),
            reference=pl.lit(reference),
            matched=pl.col("len"),
            changed=pl.col("nbr_err"),
            unchanged=pl.col("len") - pl.col("nbr_err"),
            added=pl.col("actual_only"),
            removed=pl.col("reference_only"),
            compared_columns=pl.lit(len(self.columns)),
            schema_differences=pl.lit(self.schema_diff().height),
        )

    def is_equal(self, *, batches: int = 1) -> bool:
        """Require equal schemas, identical key sets and no selected mismatches.

        Parameters
        ----------
        batches
            Number of hash partitions. Each partition reads both sources again.

        Examples
        --------
        >>> import polars as pl
        >>> from dtc import FrameDiff
        >>> actual = pl.DataFrame({"id": [1, 2, 3], "amount": [10.0, 25.0, 30.0]})
        >>> base = pl.DataFrame({"id": [1, 2, 4], "amount": [10.0, 20.0, 40.0]})
        >>> diff = FrameDiff(actual, base, on="id")
        >>> diff.is_equal()
        False
        >>> FrameDiff(actual, actual.lazy(), on="id").is_equal(batches=2)
        True
        """
        result = self.summary(batches=batches)
        return not any(result.select("changed", "added", "removed", "schema_differences").row(0))

    def column_summary(self, *, batches: int = 1) -> pl.DataFrame:
        """One row per selected field. Rates are fractions of matched pairs.

        Parameters
        ----------
        batches
            Number of hash partitions. Each partition reads both sources again.

        Examples
        --------
        >>> import polars as pl
        >>> from dtc import FrameDiff
        >>> actual = pl.DataFrame({"id": [1, 2, 3], "amount": [10.0, 25.0, 30.0]})
        >>> base = pl.DataFrame({"id": [1, 2, 4], "amount": [10.0, 20.0, 40.0]})
        >>> diff = FrameDiff(actual, base, on="id")
        >>> diff.column_summary().select("column", "mismatches", "mismatch_rate")
        shape: (1, 3)
        ┌────────┬────────────┬───────────────┐
        │ column ┆ mismatches ┆ mismatch_rate │
        │ ---    ┆ ---        ┆ ---           │
        │ str    ┆ i64        ┆ f64           │
        ╞════════╪════════════╪═══════════════╡
        │ amount ┆ 1          ┆ 0.5           │
        └────────┴────────────┴───────────────┘
        >>> diff.column_summary(batches=2).equals(diff.column_summary())
        True
        """
        rows = []
        for part in self._parts(batches):
            expressions = [pl.len()]
            for i, name in enumerate(self.columns):
                expressions.append(self._mismatch(name).sum().alias(f"count{i}"))
                if self._numeric(name):
                    expressions.append(self._delta(name).abs().max().alias(f"max{i}"))
            rows.append(part.matched.select(expressions).collect(engine="streaming"))
        stats = pl.concat(rows)
        size = sum(stats["len"])
        counts = [sum(stats[f"count{i}"]) for i in range(len(self.columns))]
        return pl.DataFrame(
            {
                "column": list(self.columns),
                "dtype": [str(self._left[name]) for name in self.columns],
                "mismatches": counts,
                "mismatch_rate": [count / size if size else None for count in counts],
                "threshold": [self.thresholds.get(name) for name in self.columns],
                "max_abs_delta": [
                    stats[f"max{i}"].max() if self._numeric(name) else None
                    for i, name in enumerate(self.columns)
                ],
            },
            schema_overrides={
                "threshold": pl.Float64,
                "mismatch_rate": pl.Float64,
                "max_abs_delta": pl.Float64,
            },
        )

    def differences(self, on: str, n: int = 5, unsigned: bool = True) -> pl.LazyFrame:
        """Top mismatches by magnitude, keeping only keys, values and DELTA.

        Parameters
        ----------
        on
            Compared numeric field used to rank discrepancies.
        n
            Maximum number of mismatches to return.
        unsigned
            Show absolute deltas. Set to False for actual minus reference.

        Notes
        -----
        Rows are ranked by absolute delta even when the displayed delta is signed.

        Examples
        --------
        >>> import polars as pl
        >>> from dtc import FrameDiff
        >>> actual = pl.DataFrame({"id": [1, 2, 3], "amount": [10.0, 15.0, 30.0]})
        >>> base = pl.DataFrame({"id": [1, 2, 4], "amount": [10.0, 20.0, 40.0]})
        >>> diff = FrameDiff(actual, base, on="id")
        >>> diff.differences("amount").collect()
        shape: (1, 4)
        ┌─────┬────────┬────────────┬───────┐
        │ id  ┆ amount ┆ amount_REF ┆ DELTA │
        │ --- ┆ ---    ┆ ---        ┆ ---   │
        │ i64 ┆ f64    ┆ f64        ┆ f64   │
        ╞═════╪════════╪════════════╪═══════╡
        │ 2   ┆ 15.0   ┆ 20.0       ┆ 5.0   │
        └─────┴────────┴────────────┴───────┘
        >>> diff.differences("amount", unsigned=False, n=1).collect()
        shape: (1, 4)
        ┌─────┬────────┬────────────┬───────┐
        │ id  ┆ amount ┆ amount_REF ┆ DELTA │
        │ --- ┆ ---    ┆ ---        ┆ ---   │
        │ i64 ┆ f64    ┆ f64        ┆ f64   │
        ╞═════╪════════╪════════════╪═══════╡
        │ 2   ┆ 15.0   ┆ 20.0       ┆ -5.0  │
        └─────┴────────┴────────────┴───────┘
        """
        if on not in self.columns or n < 0:
            raise ValueError("Expected a comparable column and nonnegative n")
        if "DELTA" in (*self.on, on, on + self.suffix):
            raise ValueError("DELTA is reserved for the difference")
        delta = self._delta(on)
        pairs = self._pairs([on]).filter(self._mismatch(on))
        if not self._numeric(on):
            return pairs.with_columns(delta.alias("DELTA")).head(n)
        result = pairs.with_columns((delta.abs() if unsigned else delta).alias("DELTA"))
        return result.sort(pl.col("DELTA").abs(), descending=True, nulls_last=True).head(n)

    def collect_differences(
        self, on: str, n: int = 5, unsigned: bool = True, *, batches: int = 1
    ) -> pl.DataFrame:
        """Merge top-n samples incrementally, retaining at most two samples at a time.

        Parameters
        ----------
        on
            Compared numeric field used to rank discrepancies.
        n
            Maximum number of mismatches to return.
        unsigned
            Show absolute deltas. Set to False for actual minus reference.
        batches
            Number of hash partitions. Each partition reads both sources again.

        Notes
        -----
        Rows are ranked by absolute delta even when the displayed delta is signed.

        Examples
        --------
        >>> import polars as pl
        >>> from dtc import FrameDiff
        >>> actual = pl.DataFrame({"id": [1, 2, 3], "amount": [10.0, 15.0, 30.0]})
        >>> base = pl.DataFrame({"id": [1, 2, 4], "amount": [10.0, 20.0, 40.0]})
        >>> diff = FrameDiff(actual, base, on="id")
        >>> diff.collect_differences("amount")
        shape: (1, 4)
        ┌─────┬────────┬────────────┬───────┐
        │ id  ┆ amount ┆ amount_REF ┆ DELTA │
        │ --- ┆ ---    ┆ ---        ┆ ---   │
        │ i64 ┆ f64    ┆ f64        ┆ f64   │
        ╞═════╪════════╪════════════╪═══════╡
        │ 2   ┆ 15.0   ┆ 20.0       ┆ 5.0   │
        └─────┴────────┴────────────┴───────┘
        >>> diff.collect_differences("amount", unsigned=False, n=1)
        shape: (1, 4)
        ┌─────┬────────┬────────────┬───────┐
        │ id  ┆ amount ┆ amount_REF ┆ DELTA │
        │ --- ┆ ---    ┆ ---        ┆ ---   │
        │ i64 ┆ f64    ┆ f64        ┆ f64   │
        ╞═════╪════════╪════════════╪═══════╡
        │ 2   ┆ 15.0   ┆ 20.0       ┆ -5.0  │
        └─────┴────────┴────────────┴───────┘
        >>> diff.collect_differences("amount", batches=2).height
        1
        """
        best = None
        for part in self._parts(batches):
            sample = part.differences(on, n, unsigned).collect(engine="streaming")
            if best is None:
                best = sample
            else:
                combined = pl.concat([best, sample])
                if self._numeric(on):
                    combined = combined.sort(pl.col("DELTA").abs(), descending=True, nulls_last=True)
                best = combined.head(n)
        assert best is not None
        return best
