"""Declarative row checks sharing a single Polars aggregation."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal

import polars as pl

from .frames import Frame, require_columns


@dataclass(frozen=True, slots=True, eq=False)
class QualityRule:  # pylint: disable=too-many-instance-attributes
    """A true predicate flags an eligible row. Null eligibility always excludes the row."""

    test_id: str
    description: str
    error: pl.Expr
    where: pl.Expr | None = None
    null_policy: Literal["ignore", "error", "exclude"] = "ignore"
    diagnostics: Mapping[str, pl.Expr] = field(default_factory=dict)
    unit: str = "row"
    threshold: float = 0
    threshold_type: Literal["count", "rate"] = "count"

    def __post_init__(self) -> None:
        if self.null_policy not in ("ignore", "error", "exclude"):
            raise ValueError("Unknown null_policy")
        object.__setattr__(self, "diagnostics", MappingProxyType(dict(self.diagnostics)))

    def masks(self) -> tuple[pl.Expr, pl.Expr]:
        """Return non-null eligibility and failure masks evaluated on the original rows."""
        eligible = pl.lit(True) if self.where is None else self.where.fill_null(False)
        if self.null_policy == "exclude":
            eligible = eligible & self.error.is_not_null()
        return eligible, eligible & self.error.fill_null(self.null_policy == "error")


def evaluate(frame: Frame, rules: Sequence[QualityRule]) -> list[tuple[int, int, pl.LazyFrame]]:
    """Compute all counts in one query, retaining each detail plan independently."""
    if not rules:
        return []
    source = frame.lazy()
    schema = source.collect_schema()
    validation = pl.LazyFrame(schema=schema)
    masks = []
    details = []
    for rule in rules:
        _validate_rule(rule, schema, validation)
        eligible, failed = rule.masks()
        masks.extend((eligible, failed))
        # Diagnostic windows must see the same population as the error predicate.
        plan = source.with_columns(**rule.diagnostics) if rule.diagnostics else source
        if rule.diagnostics:
            validation.with_columns(**rule.diagnostics).collect_schema()
        details.append(plan.filter(failed))

    # with_columns broadcasts scalar expressions even on empty sources.
    names = [f"__quality_{i}" for i in range(len(masks))]
    totals = (
        source.with_columns(**dict(zip(names, masks, strict=True)))
        .select(pl.col(names).cast(pl.UInt64).sum())
        .collect(engine="streaming")
        .row(0)
    )
    return [(totals[2 * i], totals[2 * i + 1], plan) for i, plan in enumerate(details)]


def _validate_rule(rule: QualityRule, schema: pl.Schema, validation: pl.LazyFrame) -> None:
    """Validate predicates without resolving the source plan again."""
    exprs = [rule.error, *rule.diagnostics.values()]
    if rule.where is not None:
        exprs.append(rule.where)
    require_columns(schema, {name for expr in exprs for name in expr.meta.root_names()})
    collision = schema.keys() & rule.diagnostics.keys()
    if collision:
        raise ValueError(f"{rule.test_id}: diagnostic columns already exist: {sorted(collision)}")
    for predicate in (rule.error, rule.where):
        if (
            predicate is not None
            and validation.select(predicate.alias("flag")).collect_schema()["flag"] != pl.Boolean
        ):
            raise TypeError(f"{rule.test_id}: expected a boolean expression")
