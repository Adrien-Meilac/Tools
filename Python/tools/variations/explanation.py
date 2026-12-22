"""Collect and reconcile the lazy tables of an attribution."""

from dataclasses import dataclass, fields

import polars as pl

from . import report

__all__ = ("Explanation",)


@dataclass(frozen=True)
# The V1 public API requires all nine outputs.
class Explanation:  # pylint: disable=too-many-instance-attributes
    """Nine lazy queries for a single attribution.

    Attributes
    ----------
    detail : polars.LazyFrame
        Individual record legs, including origin and destination.
    summary : polars.LazyFrame
        Group balances and signed flows at each depth.
    causes : polars.LazyFrame
        Gross increases and decreases by mechanism.
    drivers : polars.LazyFrame
        Allocation of parent effects down the hierarchy.
    contributors : polars.LazyFrame
        Net changes recomputed by contributor and view.
    concentration : polars.LazyFrame
        Participation and concentration by basis and depth.
    diagnosis : polars.LazyFrame
        Status, leading causes and comment for each parent.
    migrations : polars.LazyFrame
        Observed off-diagonal transfers at opening amounts.
    checks : polars.LazyFrame
        Reconciliation results for each group and depth.
    """

    detail: pl.LazyFrame
    summary: pl.LazyFrame
    causes: pl.LazyFrame
    drivers: pl.LazyFrame
    contributors: pl.LazyFrame
    concentration: pl.LazyFrame
    diagnosis: pl.LazyFrame
    migrations: pl.LazyFrame
    checks: pl.LazyFrame

    def collect(
        self,
        *,
        include: list[str] | None = None,
    ) -> dict[str, pl.DataFrame]:
        """Collect selected tables and always check reconciliation.

        Parameters
        ----------
        include : list[str] or None, optional
            Unique table names in output order. None requests all nine tables.

        Returns
        -------
        dict[str, polars.DataFrame]
            Tables keyed by report attribute name after all reconciliation checks
            pass.

        Raises
        ------
        ValueError
            The selection is empty, duplicated or unknown.
        ArithmeticError
            A reconciliation gap exceeds the metric tolerance.
        """
        table_names = [field.name for field in fields(self)]
        selected = table_names if include is None else include
        if (
            not isinstance(selected, list)
            or not selected
            or any(name not in table_names for name in selected)
            or len(set(selected)) != len(selected)
        ):
            raise ValueError(f"Select distinct table names from {table_names}.")
        table_names = list(dict.fromkeys([*selected, "checks"]))
        result = dict(
            zip(
                table_names,
                pl.collect_all(
                    [getattr(self, table_name) for table_name in table_names]
                ),
            )
        )
        report.assert_checks(result["checks"])
        return {name: result[name] for name in selected}
