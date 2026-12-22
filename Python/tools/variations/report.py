"""Presentation and reconciliation."""

from typing import Literal
import polars as pl
from .translations import Labels
from .core import FLOWS, AMOUNTS, Engine
from .analysis import ratio, Policy

__all__ = ("assert_checks", "checks", "diagnosis", "waterfall")


def waterfall(
    summary: pl.LazyFrame,
    group_columns: list[str],
    *,
    simplified: bool = False,
) -> pl.LazyFrame:
    """Build a detailed or net waterfall from signed flow columns.

    Parameters
    ----------
    summary : polars.LazyFrame
        One row per group and metric with opening and closing stocks and signed
        flows.
    group_columns : list[str]
        Parent partition, including METRIC and every grouping axis, for example
        ["METRIC", "TYPLIM"].
    simplified : bool, optional
        Pair signed flows into net entries, net migration and net volume instead
        of showing six separate flows.

    Returns
    -------
    polars.LazyFrame
        Five or eight ordered rows per group. Stocks start at zero and each flow
        starts at the preceding cumulative balance.
    """
    labels = ["INITIAL", *FLOWS, "FINAL"]
    if simplified:
        summary = summary.with_columns(
            ENTRY_EXIT_NET=pl.col("ENTRY") + pl.col("EXIT"),
            MIG_NET=pl.col("MIG_IN") + pl.col("MIG_OUT"),
            VOLUME=pl.col("VOLUME_INCREASE") + pl.col("VOLUME_DECREASE"),
        )
        labels = ["INITIAL", "ENTRY_EXIT_NET", "MIG_NET", "VOLUME", "FINAL"]
    steps = (
        summary.unpivot(
            labels, index=group_columns, variable_name="LABEL", value_name="AMOUNT"
        )
        .with_columns(
            STEP=pl.col("LABEL").replace_strict(
                dict(zip(labels, range(len(labels)))), return_dtype=pl.Int8
            )
        )
        .sort(group_columns + ["STEP"])
    )
    is_stock = pl.col("STEP").is_in([0, len(labels) - 1])
    return steps.with_columns(
        KIND=pl.when(is_stock).then(pl.lit("TOTAL")).otherwise(pl.lit("FLOW")),
        START=pl.when(is_stock)
        .then(0)
        .otherwise(pl.col("AMOUNT").cum_sum().shift(1).over(group_columns)),
    ).with_columns(END=pl.col("START") + pl.col("AMOUNT"))


def checks(
    engine: Engine,
    summary: pl.LazyFrame,
    axes: list[str],
    metric: str,
    detail: pl.LazyFrame | None,
) -> pl.LazyFrame:
    """Reconcile stocks and flows against the source amounts.

    Parameters
    ----------
    engine : Engine
        Engine holding both validated source snapshots.
    summary : polars.LazyFrame
        One row per group and metric with opening and closing stocks and signed
        flows.
    axes : list[str]
        Columns defining the current aggregation level.
    metric : str
        Declared additive measure to analyze.
    detail : polars.LazyFrame | None
        Record legs with signed flows, grouping axes and identifiers. For
        checks, None skips the detail reconciliation.

    Returns
    -------
    polars.LazyFrame
        Expected and observed amounts, signed gap and tolerance flag for each
        check.
    """
    group_columns = ["METRIC", *axes]
    tests = {
        "EFFECTS": (pl.col("DELTA"), pl.sum_horizontal(FLOWS)),
        "GROSS": (
            pl.col("FINAL"),
            pl.col("INITIAL") + pl.col("GROSS_UP") - pl.col("GROSS_DOWN"),
        ),
        "STOCK": (pl.col("DELTA"), pl.col("FINAL") - pl.col("INITIAL")),
        "MIGRATION": (pl.lit(0), pl.col("MIG_NET").sum().over("METRIC")),
    }
    for source, stock_column in zip(engine.sources, ["INITIAL", "FINAL"]):
        source_totals = (
            source.with_columns(METRIC=pl.lit(metric))
            .group_by(group_columns)
            .agg(
                pl.col(metric)
                .cast(engine.types[metric])
                .sum()
                .alias("_" + stock_column)
            )
        )
        summary = summary.join(
            source_totals, on=group_columns, how="full", coalesce=True
        )
        tests[stock_column] = (
            pl.col("_" + stock_column).fill_null(0),
            pl.col(stock_column),
        )
    if detail is not None:
        for simplified, check in [(False, "WATERFALL"), (True, "WATERFALL_NET")]:
            bridge = (
                waterfall(
                    summary.select(*group_columns, *AMOUNTS),
                    group_columns,
                    simplified=simplified,
                )
                .filter(pl.col("KIND") == "FLOW")
                .group_by(group_columns)
                .agg(pl.col("END").sort_by("STEP").last().alias(check))
            )
            summary = summary.join(bridge, on=group_columns, how="left")
            tests[check] = (pl.col("FINAL"), pl.col(check))
        summary = summary.join(
            detail.group_by(group_columns).agg(
                [pl.col(column).sum().alias("_ref" + column) for column in AMOUNTS]
            ),
            on=group_columns,
            how="full",
            coalesce=True,
        )
        tests.update(
            {
                "DETAIL_" + column: (pl.col(column), pl.col("_ref" + column))
                for column in AMOUNTS
            }
        )
    return (
        summary.select(
            *group_columns,
            pl.lit(list(tests)).alias("CHECK"),
            pl.concat_list([expected for expected, _ in tests.values()]).alias(
                "EXPECTED"
            ),
            pl.concat_list([observed for _, observed in tests.values()]).alias(
                "OBSERVED"
            ),
        )
        .explode(["CHECK", "EXPECTED", "OBSERVED"])
        .with_columns(GAP=pl.col("OBSERVED") - pl.col("EXPECTED"))
        .with_columns(
            OK=(pl.col("GAP").abs() <= engine.tolerances.get(metric, 0)).fill_null(
                False
            )
        )
    )


def assert_checks(
    check_results: pl.DataFrame,
) -> pl.DataFrame:
    """Raise an error with the first discrepancies outside tolerance.

    Parameters
    ----------
    check_results : polars.DataFrame
        Collected reconciliation rows with an OK flag for each comparison.

    Returns
    -------
    polars.DataFrame
        Original table if every comparison passes.

    Raises
    ------
    ArithmeticError
        A reconciliation gap exceeds the metric tolerance.
    """
    if (failed_checks := check_results.filter(~pl.col("OK")).head(3)).height:
        raise ArithmeticError(str(failed_checks.to_dicts()))
    return check_results


def _leaders(
    ranked: pl.LazyFrame,
    group_columns: list[str],
) -> pl.LazyFrame:
    """Select all tied leaders using the direction of the group change.

    Parameters
    ----------
    ranked : polars.LazyFrame
        One row per cause and parent. The gross score counts flows in the
        direction of the group delta. The net score offsets opposite flows
        within the same cause before applying the direction of the delta.
    group_columns : list[str]
        Metric and parent axes used to compare causes.

    Returns
    -------
    polars.LazyFrame
        TOP_DIRECTIONAL_CAUSES and TOP_NET_CAUSES list all gross and net leaders, respectively.
        TOP_DIRECTIONAL_AMOUNT is the largest directional gross amount.
    """
    cause = pl.col("CAUSE")

    def leaders(
        ranking_column: str,
    ) -> pl.Expr:
        return cause.filter(
            pl.col(ranking_column) == pl.col(ranking_column).max()
        ).sort()

    leaders_table = ranked.group_by(group_columns).agg(
        TOP_DIRECTIONAL_CAUSES=leaders("_gross"),
        TOP_NET_CAUSES=leaders("_net"),
        TOP_DIRECTIONAL_AMOUNT=pl.col("_gross").max(),
    )
    return leaders_table


def _diagnosis(
    summary: pl.LazyFrame,
    causes: pl.LazyFrame,
    group_columns: list[str],
    policy: Policy,
) -> pl.LazyFrame:
    delta, gross_up, gross_down = (
        pl.col("DELTA"),
        pl.col("GROSS_UP"),
        pl.col("GROSS_DOWN"),
    )
    is_increase = delta > policy.tolerance
    is_unchanged = delta.abs() <= policy.tolerance
    totals = summary.select(*group_columns, "DELTA", "GROSS_UP", "GROSS_DOWN")
    ranked = causes.join(totals, on=group_columns).with_columns(
        _gross=pl.when(is_increase).then(pl.col("UP")).otherwise(pl.col("DOWN")),
        _net=pl.when(is_increase).then(pl.col("NET")).otherwise(-pl.col("NET")),
    )
    leaders_table = _leaders(ranked, group_columns)
    data = totals.join(leaders_table, on=group_columns).with_columns(
        TOP_DIRECTIONAL_SHARE=pl.when(~is_unchanged).then(
            ratio(
                pl.col("TOP_DIRECTIONAL_AMOUNT"),
                pl.max_horizontal(gross_up, gross_down),
            )
        ),
        COMPENSATION_RATE=ratio(
            pl.min_horizontal(gross_up, gross_down),
            pl.max_horizontal(gross_up, gross_down),
        ),
    )
    majority = (pl.col("TOP_DIRECTIONAL_SHARE") > policy.majority_threshold) & (
        pl.col("TOP_DIRECTIONAL_CAUSES").list.len() == 1
    )
    data = data.with_columns(
        STATUS=pl.when(is_unchanged)
        .then(
            pl.when(pl.max_horizontal(gross_up, gross_down) <= policy.tolerance)
            .then(pl.lit("STABLE"))
            .otherwise(pl.lit("COMPENSATED"))
        )
        .when(majority)
        .then(pl.lit("MAJORITY"))
        .otherwise(pl.lit("MIXED")),
        MAJORITY_CAUSE=pl.when(majority).then(
            pl.col("TOP_DIRECTIONAL_CAUSES").list.first()
        ),
        **{
            column: pl.when(~is_unchanged).then(pl.col(column))
            for column in [
                "TOP_DIRECTIONAL_CAUSES",
                "TOP_NET_CAUSES",
                "TOP_DIRECTIONAL_AMOUNT",
            ]
        },
    )
    return data


def _paths(
    events: pl.LazyFrame,
    group_columns: list[str],
    contributor_columns: list[str],
    materiality: float | None,
    labels: Labels,
) -> pl.LazyFrame:
    cause = pl.col("CAUSE")
    path = (
        pl.concat_str(
            [pl.col(column).cast(pl.String) for column in contributor_columns],
            separator=" / ",
        )
        if contributor_columns
        else pl.lit(labels["all"])
    )
    keys = group_columns + ["CAUSE", "DIRECTION"]
    effect_amount = pl.col("AMOUNT")
    top = (
        events.filter(effect_amount > 0)
        .group_by(keys + contributor_columns)
        .agg(effect_amount.sum())
        .with_columns(_share=ratio(effect_amount, effect_amount.sum().over(keys)))
        .filter(effect_amount == effect_amount.max().over(keys))
    )
    label = pl.concat_str(
        [
            pl.when(effect_amount < (materiality or 0))
            .then(pl.lit(labels["hidden"]))
            .otherwise(path),
            pl.lit(" ("),
            labels.expression(effect_amount),
            pl.lit(", "),
            labels.expression((100 * pl.col("_share")).round(2)),
            pl.lit(labels["mechanism"]),
        ]
    )
    top = (
        top.group_by(keys)
        .agg(_names=label.sort().str.join(", "))
        .group_by(group_columns)
        .agg(
            CONTRIBUTORS=pl.concat_str(
                [
                    cause.replace(
                        {
                            "VOLUME": "Volume",
                            "MIGRATION": "Migration",
                            "ENTRY": labels["entry"],
                            "EXIT": labels["exit"],
                        }
                    ),
                    pl.col("DIRECTION").replace(
                        {"UP": labels["increase"], "DOWN": labels["decrease"]}
                    ),
                    "_names",
                ],
                separator=" ",
            )
            .sort()
            .str.join(" · ")
        )
    )
    return top


# Preserve existing public parameters and expose language for API discovery.
def diagnosis(  # pylint: disable=too-many-arguments
    tables: tuple[pl.LazyFrame, pl.LazyFrame, pl.LazyFrame, pl.LazyFrame],
    group_columns: list[str],
    contributor_columns: list[str],
    first_level: list[str],
    policy: Policy,
    *,
    language: Literal["fr", "en"] = "fr",
) -> pl.LazyFrame:
    """Combine cause rankings and leading contributor paths in a localized summary.

    Parameters
    ----------
    tables : tuple[polars.LazyFrame, polars.LazyFrame, polars.LazyFrame, polars.LazyFrame]
        Parent summary, mechanism totals, individual events and concentration by
        level, in that order.
    group_columns : list[str]
        Parent partition, including METRIC and every grouping axis, for example
        ["METRIC", "TYPLIM"].
    contributor_columns : list[str]
        Columns identifying distinct contributors within each parent, for
        example ["GROUP_ID"].
    first_level : list[str]
        First set of contributor columns used in the concentration comment.
    policy : Policy
        Display thresholds, absolute tolerance and majority cutoff.
    language : {"fr", "en"}, optional
        Language for this call only. Defaults to French.

    Returns
    -------
    polars.LazyFrame
        One row per parent with status, leaders, directional shares and a localized
        comment.

    Notes
    -----
    DELTA is GROSS_UP minus GROSS_DOWN. TOP_DIRECTIONAL_AMOUNT is the
    largest cause total in the direction of DELTA. Divide this amount by
    max(GROSS_UP, GROSS_DOWN) for TOP_DIRECTIONAL_SHARE. Divide the smaller
    gross total by the same denominator for COMPENSATION_RATE. Zero
    denominators yield null. See ChangeAttribution.explain for ties and tolerance.
    """
    labels = Labels(language)
    summary, causes, events, concentration = tables
    data = _diagnosis(summary, causes, group_columns, policy).join(
        _paths(events, group_columns, contributor_columns, policy.materiality, labels),
        on=group_columns,
        how="left",
    )
    if first_level:
        info = (
            concentration.filter((pl.col("LEVEL") == 1) & (pl.col("BASIS") != "ABS"))
            .group_by(group_columns)
            .agg(
                _stats=pl.concat_str(
                    [
                        pl.col("BASIS").replace(
                            {"UP": labels["UP"], "DOWN": labels["DOWN"]}
                        ),
                        pl.lit(" "),
                        pl.col("N_80").cast(pl.String).fill_null("–"),
                    ]
                )
                .sort()
                .str.join(", ")
            )
        )
        data = data.join(info, on=group_columns).with_columns(
            _stats=pl.concat_str(
                [
                    pl.lit(
                        ". " + labels["coverage"] + " (" + "/".join(first_level) + ") "
                    ),
                    "_stats",
                ]
            )
        )
    else:
        data = data.with_columns(_stats=pl.lit(""))
    return _comment(data, labels, group_columns)


def _comment(
    data: pl.LazyFrame,
    labels: Labels,
    group_columns: list[str],
) -> pl.LazyFrame:
    delta, gross_up, gross_down = (
        pl.col("DELTA"),
        pl.col("GROSS_UP"),
        pl.col("GROSS_DOWN"),
    )
    is_unchanged = pl.col("STATUS").is_in(["STABLE", "COMPENSATED"])
    majority = pl.col("STATUS") == "MAJORITY"
    group = pl.concat_str(group_columns, separator=" / ")
    reason = (
        pl.when(is_unchanged)
        .then(
            pl.when(pl.col("STATUS") == "STABLE")
            .then(pl.lit("stable"))
            .otherwise(pl.lit(labels["offset"]))
        )
        .otherwise(
            pl.concat_str(
                [
                    pl.when(majority)
                    .then(pl.lit(labels["majority"]))
                    .otherwise(pl.lit(labels["mixed"])),
                    pl.col("TOP_DIRECTIONAL_CAUSES").list.join(", "),
                    pl.lit(" ("),
                    labels.expression(pl.col("TOP_DIRECTIONAL_AMOUNT")),
                    pl.lit(" " + labels["of"] + " "),
                    labels.expression(pl.max_horizontal(gross_up, gross_down)),
                    pl.lit(", "),
                    labels.expression((100 * pl.col("TOP_DIRECTIONAL_SHARE")).round(2)),
                    pl.lit(labels["net_leader"]),
                    pl.col("TOP_NET_CAUSES").list.join(", "),
                ]
            )
        )
    )
    return data.with_columns(
        COMMENT=pl.concat_str(
            [
                group,
                pl.lit(labels["delta"]),
                labels.expression(delta),
                pl.lit(" — "),
                reason,
                pl.lit(labels["gross_up"]),
                labels.expression(gross_up),
                pl.lit(labels["gross_down"]),
                labels.expression(gross_down),
                pl.lit(". "),
                pl.col("CONTRIBUTORS").fill_null(""),
                "_stats",
            ]
        )
    ).drop("_stats")
