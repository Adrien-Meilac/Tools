"""Directional statistics before display filters."""

from dataclasses import dataclass
from fractions import Fraction
import polars as pl
from .core import AMOUNTS, FLOWS, amount

__all__ = ("Policy", "causes", "concentration", "contributors", "drivers", "effects")


_N80_TARGET = Fraction("0.80")


@dataclass(frozen=True)
class Policy:
    """Display limits and numeric precision for the selected metric.

    Attributes
    ----------
    top_n : int
        Maximum visible rank per view, including ties at the cutoff.
    materiality : float | None
        Absolute cutoff in metric units. Smaller contributions are grouped by
        direction. Zero or None disables the cutoff.
    tolerance : float
        Absolute tolerance for floating-point changes.
    majority_threshold : float
        Share a unique leading cause must strictly exceed. The allowed range is
        [0.5, 1).
    """

    top_n: int
    materiality: float | None
    tolerance: float
    majority_threshold: float = 0.5


def options(
    top_n: int,
    materiality: float | None,
) -> None:
    """Validate the rank limit and materiality threshold.

    Parameters
    ----------
    top_n : int
        Maximum visible rank per view, including ties at the cutoff.
    materiality : float | None
        Absolute cutoff in metric units. Smaller contributions are grouped by
        direction. Zero or None disables the cutoff.

    Raises
    ------
    ValueError
        The rank limit or materiality cutoff is invalid.
    """
    if isinstance(top_n, bool) or not isinstance(top_n, int) or top_n < 1:
        raise ValueError(top_n)
    if materiality is not None:
        amount(materiality)


def ratio(
    numerator: pl.Expr,
    denominator: pl.Expr,
) -> pl.Expr:
    """Divide as Float64 and return null for a zero denominator.

    Parameters
    ----------
    numerator : polars.Expr
        Signed amount or count to divide.
    denominator : polars.Expr
        Reference amount or count. Zero yields a null ratio.

    Returns
    -------
    polars.Expr
        Floating-point quotient or null for a zero denominator.
    """
    return pl.when(denominator != 0).then(
        numerator.cast(pl.Float64) / denominator.cast(pl.Float64)
    )


def rank(
    expression: pl.Expr,
    group_columns: list[str],
    descending: bool = True,
) -> pl.Expr:
    """Rank within each group using competition ranks for ties.

    Parameters
    ----------
    expression : polars.Expr
        Values to rank within each partition.
    group_columns : list[str]
        Parent partition, including METRIC and every grouping axis, for example
        ["METRIC", "TYPLIM"].
    descending : bool, optional
        Assign rank one to the largest value when true.

    Returns
    -------
    polars.Expr
        Competition rank with ties sharing a rank.
    """
    return expression.rank("min", descending=descending).over(group_columns)


def weights(
    data: pl.LazyFrame,
) -> pl.LazyFrame:
    """Compute absolute, upward and downward weights from each delta.

    Parameters
    ----------
    data : polars.LazyFrame
        One row per contributor with its signed DELTA.

    Returns
    -------
    polars.LazyFrame
        Original rows with ABS, UP and DOWN weights added.
    """
    delta = pl.col("DELTA")
    return data.with_columns(
        ABS=delta.abs(), UP=delta.clip(lower_bound=0), DOWN=(-delta).clip(lower_bound=0)
    )


def ranked_weights(
    contributor_totals: pl.LazyFrame,
    group_columns: list[str],
    contributor_columns: list[str],
) -> pl.LazyFrame:
    """Sort contributors and mark cumulative weights below 80 percent.

    Parameters
    ----------
    contributor_totals : polars.LazyFrame
        One unfiltered row per parent and contributor, with DELTA equal to the
        sum of its signed changes. Aggregate records before taking absolute
        values.
    group_columns : list[str]
        Parent partition, including METRIC and every grouping axis, for example
        ["METRIC", "TYPLIM"].
    contributor_columns : list[str]
        Columns identifying distinct contributors within each parent, for
        example ["GROUP_ID"].

    Returns
    -------
    polars.LazyFrame
        Three ordered series per parent with individual weights, cumulative
        weights and an exact threshold flag.
    """
    basis_columns = group_columns + ["BASIS"]
    weight = pl.col("WEIGHT")
    total_weight = pl.col("TOTAL_WEIGHT")
    weighted_rows = weights(contributor_totals).unpivot(
        ["ABS", "UP", "DOWN"],
        index=group_columns + contributor_columns,
        variable_name="BASIS",
        value_name="WEIGHT",
    )
    weighted_rows = weighted_rows.sort(
        basis_columns + ["WEIGHT"] + contributor_columns,
        descending=[False] * len(basis_columns)
        + [True]
        + [False] * len(contributor_columns),
    ).with_columns(
        TOTAL_WEIGHT=weight.sum().over(basis_columns),
        CUMULATIVE_WEIGHT=weight.cum_sum().over(basis_columns),
    )
    # Cross-multiply to compare exact amounts without rounding the share.
    cumulative_weight = pl.col("CUMULATIVE_WEIGHT")
    below_80_percent = (
        cumulative_weight * _N80_TARGET.denominator
        < total_weight * _N80_TARGET.numerator
    )
    return weighted_rows.with_columns(BELOW_80_PERCENT=below_80_percent)


def concentration(
    contributor_totals: pl.LazyFrame,
    group_columns: list[str],
    contributor_columns: list[str],
) -> pl.LazyFrame:
    """Measure concentration before filtering individual changes.

    Parameters
    ----------
    contributor_totals : polars.LazyFrame
        One unfiltered row per parent and contributor, with DELTA equal to the
        sum of its signed changes. Aggregate records before taking absolute
        values.
    group_columns : list[str]
        Parent partition, including METRIC and every grouping axis, for example
        ["METRIC", "TYPLIM"].
    contributor_columns : list[str]
        Columns identifying distinct contributors within each parent, for
        example ["GROUP_ID"].

    Returns
    -------
    polars.LazyFrame
        One row per parent and basis (ABS, UP, DOWN). N_80 is the smallest count
        reaching 80 percent. N_80_SHARE and ACTIVE_SHARE divide by N_TOTAL,
        including zero weights. With no active weight, N_80 and HHI are null.

    Examples
    --------
    >>> from example import attribution
    >>> totals = attribution.decompose(["TYPLIM", "GROUP_ID"], "EXPOSURE")
    >>> result = concentration(totals, ["METRIC", "TYPLIM"], ["GROUP_ID"])
    >>> increases = result.filter(pl.col("TYPLIM") == "A", pl.col("BASIS") == "UP")
    >>> increases.collect()["N_80"].item()
    2
    """
    weighted_rows = ranked_weights(
        contributor_totals, group_columns, contributor_columns
    )
    basis_columns = group_columns + ["BASIS"]
    weight = pl.col("WEIGHT")
    total_weight = pl.col("TOTAL_WEIGHT")
    below_80_percent = pl.col("BELOW_80_PERCENT")
    # Include the first contributor who reaches or exceeds the target.
    contributors_to_80_percent = below_80_percent.sum() + 1
    return (
        weighted_rows.group_by(basis_columns)
        .agg(
            total_weight.first(),
            N_TOTAL=pl.len(),
            N_ACTIVE=(weight > 0).sum(),
            **{
                f"TOP{top_count}_SHARE": ratio(
                    weight.head(top_count).sum(), total_weight.first()
                )
                for top_count in [1, 5, 10]
            },
            N_80=pl.when(total_weight.first() > 0).then(contributors_to_80_percent),
            HHI=pl.when(total_weight.first() > 0).then(
                ratio(weight, total_weight).pow(2).sum()
            ),
        )
        .with_columns(
            ACTIVE_SHARE=ratio(pl.col("N_ACTIVE"), pl.col("N_TOTAL")),
            N_80_SHARE=ratio(pl.col("N_80"), pl.col("N_TOTAL")),
        )
    )


def bucket(
    weight: pl.Expr,
    position: pl.Expr,
    top_n: int,
    materiality: float | None,
) -> pl.Expr:
    """Classify each row as ITEM, OTHER or REST.

    Parameters
    ----------
    weight : polars.Expr
        Nonnegative magnitude used for materiality.
    position : polars.Expr
        Rank assigned before display filters.
    top_n : int
        Maximum visible rank per view, including ties at the cutoff.
    materiality : float | None
        Absolute cutoff in metric units. Smaller contributions are grouped by
        direction. Zero or None disables the cutoff.

    Returns
    -------
    polars.Expr
        ITEM for visible rows, OTHER below materiality and REST beyond the rank
        limit.
    """
    return (
        pl.when(weight < (materiality or 0))
        .then(pl.lit("OTHER"))
        .when(position > top_n)
        .then(pl.lit("REST"))
        .otherwise(pl.lit("ITEM"))
    )


def collapse(
    data: pl.LazyFrame,
    group_columns: list[str],
    contributor_columns: list[str],
    columns: tuple[list[str], list[str], list[str]],
) -> pl.LazyFrame:
    """Sum hidden amounts without assigning ranks to synthetic rows.

    Parameters
    ----------
    data : polars.LazyFrame
        Ranked rows with ROW_KIND and original denominators.
    group_columns : list[str]
        Parent partition, including METRIC and every grouping axis, for example
        ["METRIC", "TYPLIM"].
    contributor_columns : list[str]
        Columns identifying distinct contributors within each parent, for
        example ["GROUP_ID"].
    columns : tuple[list[str], list[str], list[str]]
        Amount columns to sum, denominator columns to retain and ranks to clear
        on synthetic rows.

    Returns
    -------
    polars.LazyFrame
        Visible contributors and separate aggregates for each hidden category.
    """
    values, denominator_columns, ranks = columns
    is_item = pl.col("ROW_KIND") == "ITEM"
    return (
        data.with_columns(
            [
                pl.when(is_item).then(pl.col(column)).alias(column)
                for column in contributor_columns
            ]
        )
        .group_by(*group_columns, "ROW_KIND", *contributor_columns)
        .agg(
            pl.len().alias("N_ITEMS"),
            pl.col(values).sum(),
            pl.col(denominator_columns).first(),
            *[
                pl.when(is_item.first()).then(pl.col(column).first()).alias(column)
                for column in ranks
            ],
        )
    )


def contributors(
    contributor_totals: pl.LazyFrame,
    group_columns: list[str],
    contributor_columns: list[str],
    policy: Policy,
) -> pl.LazyFrame:
    """Rank subgroup changes by magnitude, increase and decrease.

    Parameters
    ----------
    contributor_totals : polars.LazyFrame
        One unfiltered row per parent and contributor, with DELTA equal to the
        sum of its signed changes. Aggregate records before taking absolute
        values.
    group_columns : list[str]
        Parent partition, including METRIC and every grouping axis, for example
        ["METRIC", "TYPLIM"].
    contributor_columns : list[str]
        Columns identifying distinct contributors within each parent, for
        example ["GROUP_ID"].
    policy : Policy
        Display thresholds, absolute tolerance and majority cutoff.

    Returns
    -------
    polars.LazyFrame
        Rows for three ranking views (ABS, UP, DOWN). Select one view before
        summing. OTHER and REST preserve signed totals.
    """
    delta = pl.col("DELTA")
    bases = ["ABS", "UP", "DOWN"]
    ranks = ["RANK_" + basis for basis in bases]
    totals = ["_T" + basis for basis in bases + ["DELTA"]]
    contributor_totals = weights(contributor_totals).with_columns(
        RANK_ABS=rank(delta.abs(), group_columns),
        RANK_UP=rank(delta, group_columns),
        RANK_DOWN=rank(delta, group_columns, False),
        DIRECTION=pl.when(delta > 0)
        .then(pl.lit("UP"))
        .when(delta < 0)
        .then(pl.lit("DOWN"))
        .otherwise(pl.lit("ZERO")),
        **{
            "_T" + basis: pl.col(basis).sum().over(group_columns)
            for basis in bases + ["DELTA"]
        },
    )
    # Keep all three ranks on the individual rows.
    views = contributor_totals.with_columns(
        pl.concat_list(ranks).alias("RANK"), pl.lit(bases).alias("VIEW")
    ).explode(["VIEW", "RANK"])
    views = views.with_columns(
        ROW_KIND=bucket(delta.abs(), pl.col("RANK"), policy.top_n, policy.materiality)
    )
    result = collapse(
        views,
        group_columns + ["VIEW", "DIRECTION"],
        contributor_columns,
        (AMOUNTS + bases, totals, ranks + ["RANK"]),
    )
    return (
        result.with_columns(
            NET_SHARE=pl.when(pl.col("_TDELTA").abs() > policy.tolerance).then(
                ratio(delta, pl.col("_TDELTA"))
            ),
            **{
                basis + "_SHARE": ratio(pl.col(basis), pl.col("_T" + basis))
                for basis in bases
            },
        )
        .drop(*totals, *bases)
        .sort(
            group_columns
            + ["VIEW", "RANK"]
            + contributor_columns
            + ["ROW_KIND", "DIRECTION"],
            nulls_last=True,
        )
    )


def effects(
    detail: pl.LazyFrame,
    group_columns: list[str],
    contributor_columns: list[str],
) -> pl.LazyFrame:
    """Unpivot the six signed flows into individual events.

    Parameters
    ----------
    detail : polars.LazyFrame
        Record legs with signed flows, grouping axes and identifiers. For
        checks, None skips the detail reconciliation.
    group_columns : list[str]
        Parent partition, including METRIC and every grouping axis, for example
        ["METRIC", "TYPLIM"].
    contributor_columns : list[str]
        Columns identifying distinct contributors within each parent, for
        example ["GROUP_ID"].

    Returns
    -------
    polars.LazyFrame
        Six mechanism rows per input leg with signed EFFECT and absolute AMOUNT.
    """
    signed_effect = pl.col("EFFECT")
    return detail.unpivot(
        FLOWS,
        index=group_columns + contributor_columns,
        variable_name="FLOW",
        value_name="EFFECT",
    ).with_columns(
        CAUSE=pl.col("FLOW").replace(
            {
                "MIG_IN": "MIGRATION",
                "MIG_OUT": "MIGRATION",
                "VOLUME_INCREASE": "VOLUME",
                "VOLUME_DECREASE": "VOLUME",
            }
        ),
        DIRECTION=pl.when(signed_effect > 0)
        .then(pl.lit("UP"))
        .otherwise(pl.lit("DOWN")),
        AMOUNT=signed_effect.abs(),
    )


def causes(
    events: pl.LazyFrame,
    group_columns: list[str],
) -> pl.LazyFrame:
    """Rank mechanisms by gross increases and decreases.

    Parameters
    ----------
    events : polars.LazyFrame
        One row per signed flow and record leg with CAUSE, DIRECTION and AMOUNT.
    group_columns : list[str]
        Parent partition, including METRIC and every grouping axis, for example
        ["METRIC", "TYPLIM"].

    Returns
    -------
    polars.LazyFrame
        One row per group and mechanism with totals and ranks for both
        directions.
    """
    signed_effect = pl.col("EFFECT")
    cause_totals = events.group_by(*group_columns, "CAUSE").agg(
        UP=signed_effect.clip(lower_bound=0).sum(),
        DOWN=(-signed_effect).clip(lower_bound=0).sum(),
        NET=signed_effect.sum(),
        MIG_IN=signed_effect.filter(pl.col("FLOW") == "MIG_IN").sum(),
        MIG_OUT=signed_effect.filter(pl.col("FLOW") == "MIG_OUT").sum(),
    )
    return cause_totals.with_columns(
        **{
            direction
            + "_SHARE": ratio(
                pl.col(direction), pl.col(direction).sum().over(group_columns)
            )
            for direction in ["UP", "DOWN"]
        },
        RANK_UP=rank(pl.col("UP"), group_columns),
        RANK_DOWN=rank(pl.col("DOWN"), group_columns),
    ).sort(group_columns + ["CAUSE"])


def drivers(
    events: pl.LazyFrame,
    group_columns: list[str],
    parent_columns: list[str],
    contributor_columns: list[str],
    policy: Policy,
) -> pl.LazyFrame:
    """Allocate parent effects by branch and direction.

    Parameters
    ----------
    events : polars.LazyFrame
        One row per signed flow and record leg with CAUSE, DIRECTION and AMOUNT.
    group_columns : list[str]
        Parent partition, including METRIC and every grouping axis, for example
        ["METRIC", "TYPLIM"].
    parent_columns : list[str]
        Previously visited levels identifying the immediate parent branch.
    contributor_columns : list[str]
        Columns identifying distinct contributors within each parent, for
        example ["GROUP_ID"].
    policy : Policy
        Display thresholds, absolute tolerance and majority cutoff.

    Returns
    -------
    polars.LazyFrame
        Branch contributions with shares relative to the immediate branch and
        the original directional total.
    """
    direction_columns = group_columns + ["DIRECTION"]
    branch_columns = direction_columns + ["CAUSE"] + parent_columns
    effect_amount = pl.col("AMOUNT")
    attributions = (
        events.filter(effect_amount > 0)
        .group_by(branch_columns + contributor_columns)
        .agg(effect_amount.sum())
        .with_columns(
            _local=effect_amount.sum().over(branch_columns),
            _global=effect_amount.sum().over(direction_columns),
            RANK=rank(effect_amount, branch_columns),
        )
    )
    attributions = collapse(
        attributions.with_columns(
            ROW_KIND=bucket(
                effect_amount, pl.col("RANK"), policy.top_n, policy.materiality
            )
        ),
        branch_columns,
        contributor_columns,
        (["AMOUNT"], ["_local", "_global"], ["RANK"]),
    )
    return (
        attributions.with_columns(
            LOCAL_SHARE=ratio(effect_amount, pl.col("_local")),
            GLOBAL_SHARE=ratio(effect_amount, pl.col("_global")),
        )
        .with_columns(
            MAJORITY=(pl.col("ROW_KIND") == "ITEM")
            & (pl.col("LOCAL_SHARE") > policy.majority_threshold),
            GLOBAL_MAJORITY=(pl.col("ROW_KIND") == "ITEM")
            & (pl.col("GLOBAL_SHARE") > policy.majority_threshold),
        )
        .drop("_local", "_global")
        .sort(branch_columns + ["RANK"] + contributor_columns, nulls_last=True)
    )
