"""Comparable quality metrics with independent, optionally lazy evidence."""

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, Self
from uuid import uuid4

import polars as pl

from .eom import EOM
from .frames import Frame, row_count
from .quality_rule import QualityRule, evaluate
from .frame_diff import FrameDiff
from .validation import validate_int

Details = Literal["none", "sample", "full"]
_SCHEMA = {
    "domain": pl.String,
    "poc": pl.Date,
    "run_id": pl.String,
    "test_id": pl.String,
    "description": pl.String,
    "unit": pl.String,
    "observations": pl.Int64,
    "errors": pl.Int64,
    "error_rate": pl.Float64,
    "threshold": pl.Float64,
    "threshold_type": pl.String,
    "status": pl.String,
    "executed_at": pl.Datetime("us", "UTC"),
    "has_details": pl.Boolean,
}


def _identifier(value: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", value) or re.fullmatch(
        r"(?i:con|prn|aux|nul|com[0-9]|lpt[0-9])", value
    ):
        raise ValueError(f"Invalid identifier: {value!r}")


def _count(value: int | Frame) -> int:
    if isinstance(value, (pl.DataFrame, pl.LazyFrame)):
        return row_count(value)
    return validate_int(value, lower=0, name="count")


@dataclass(frozen=True, slots=True, eq=False)
class QualityResult:  # pylint: disable=too-many-instance-attributes
    """One metric. Explicit error counts take precedence over evidence row counts."""

    test_id: str
    description: str
    observations: int | Frame | None = field(default=None, kw_only=True)
    errors: int | None = field(default=None, kw_only=True)
    anomalies: Frame | None = field(default=None, kw_only=True, repr=False)
    unit: str = field(default="row", kw_only=True)
    threshold: float = field(default=0, kw_only=True)
    threshold_type: Literal["count", "rate"] = field(default="count", kw_only=True)
    executed_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc), init=False)

    def __post_init__(self) -> None:
        _identifier(self.test_id)
        if self.anomalies is not None and not isinstance(self.anomalies, (pl.DataFrame, pl.LazyFrame)):
            raise TypeError("Expected a Polars frame for anomalies")
        value = self.errors if self.errors is not None else self.anomalies
        if value is None:
            raise ValueError("Supply errors or anomalies")
        total = None if self.observations is None else _count(self.observations)
        errors = _count(value)
        if total is not None and errors > total:
            raise ValueError("Errors exceed observations. Check the counting unit.")
        if self.threshold_type == "rate":
            if total is None or not 0 <= self.threshold <= 1:
                raise ValueError("Rate thresholds require observations and a fraction in [0, 1]")
        elif self.threshold_type != "count" or not isinstance(self.threshold, int) or self.threshold < 0:
            raise ValueError("Expected a non-negative integer count threshold")
        object.__setattr__(self, "observations", total)
        object.__setattr__(self, "errors", errors)

    @classmethod
    def from_expr(cls, frame: Frame, test_id: str, description: str, *, error: pl.Expr, **options) -> Self:
        """Evaluate one row rule using the same conventions as QualityReport.check.

        Parameters
        ----------
        frame
            Polars frame to check.
        test_id
            Identifier unique within the report.
        description
            Human-readable description of the check.
        error
            Boolean expression identifying failing rows.
        options
            Additional arguments passed to QualityResult.

        Examples
        --------
        >>> import polars as pl
        >>> from dtc import EOM, QualityReport, QualityResult
        >>> loans = pl.DataFrame({"amount": [10, -5, 20]})
        >>> check = QualityResult.from_expr(loans, "NEG", "Negative amount", error=pl.col("amount") < 0)
        >>> check.errors
        1
        >>> check.status
        'FAILURE'
        """
        rule = QualityRule(test_id, description, error, **options)
        return cls.from_rules(frame, [rule])[0]

    @classmethod
    def from_rules(cls, frame: Frame, rules: Iterable[QualityRule]) -> list[Self]:
        """Evaluate row rules together without collecting their details.

        Examples
        --------
        >>> import polars as pl
        >>> from dtc import QualityRule
        >>> loans = pl.DataFrame({"amount": [10, -5]})
        >>> rule = QualityRule("NEG", "Negative balance", pl.col("amount") < 0)
        >>> from dtc import QualityResult
        >>> result, = QualityResult.from_rules(loans, [rule])
        >>> result.errors
        1
        """
        batch = list(rules)
        return [
            cls(
                rule.test_id,
                rule.description,
                observations=total,
                errors=errors,
                anomalies=details,
                unit=rule.unit,
                threshold=rule.threshold,
                threshold_type=rule.threshold_type,
            )
            for rule, (total, errors, details) in zip(batch, evaluate(frame, batch), strict=True)
        ]

    @classmethod
    def from_diff(
        cls,
        diff: FrameDiff,
        test_id: str,
        description: str,
        *,
        matched_only: bool = False,
        unit: str = "pair",
    ) -> Self:
        """Count changed pairs and optionally rows present on only one side.

        Examples
        --------
        >>> import polars as pl
        >>> from dtc import FrameDiff, QualityResult
        >>> actual = pl.DataFrame({"id": [1, 2], "amount": [10, 20]})
        >>> base = pl.DataFrame({"id": [1], "amount": [15]})
        >>> diff = FrameDiff(actual, base, on="id")
        >>> QualityResult.from_diff(diff, "BAL", "Balance differences").errors
        2
        >>> QualityResult.from_diff(diff, "BAL", "Balance differences", matched_only=True).errors
        1
        """
        if matched_only:
            counts = diff.counts.collect(engine="streaming")
            total, errors = counts["len"].item(), counts["nbr_err"].item()
            details = diff.changed
        else:
            counts = diff.summary().row(0, named=True)
            unpaired = counts["added"] + counts["removed"]
            total, errors = counts["matched"] + unpaired, counts["changed"] + unpaired
            details = diff.discrepancies
        return cls(test_id, description, observations=total, errors=errors, anomalies=details, unit=unit)

    @property
    def error_rate(self) -> float | None:
        """Fraction of affected units, undefined without a positive population.

        Examples
        --------
        >>> import polars as pl
        >>> from dtc import EOM, QualityReport, QualityResult
        >>> loans = pl.DataFrame({"amount": [10, -5, 20]})
        >>> check = QualityResult.from_expr(loans, "NEG", "Negative amount", error=pl.col("amount") < 0)
        >>> round(check.error_rate, 3)
        0.333
        """
        if isinstance(self.observations, int) and self.observations and self.errors is not None:
            return self.errors / self.observations
        return None

    @property
    def status(self) -> str:
        """Equality with the threshold is accepted.

        Examples
        --------
        >>> import polars as pl
        >>> from dtc import EOM, QualityReport, QualityResult
        >>> loans = pl.DataFrame({"amount": [10, -5, 20]})
        >>> check = QualityResult.from_expr(loans, "NEG", "Negative amount", error=pl.col("amount") < 0)
        >>> check.status
        'FAILURE'
        >>> QualityResult("A", "Empty", observations=0, errors=0).status
        'EMPTY'
        """
        if isinstance(self.observations, int) and self.observations == 0:
            return "EMPTY"
        metric = self.errors if self.threshold_type == "count" else self.error_rate
        return "FAILURE" if metric is not None and metric > self.threshold else "SUCCESS"

    def sample(self, limit: int = 100) -> pl.DataFrame:
        """Collect at most the first limit evidence rows.

        Parameters
        ----------
        limit
            Maximum number of evidence rows per check.

        Examples
        --------
        >>> import polars as pl
        >>> from dtc import EOM, QualityReport, QualityResult
        >>> loans = pl.DataFrame({"amount": [10, -5, 20]})
        >>> check = QualityResult.from_expr(loans, "NEG", "Negative amount", error=pl.col("amount") < 0)
        >>> check.sample()["amount"].to_list()
        [-5]
        >>> check.sample(limit=0).height
        0
        """
        if self.anomalies is None:
            raise ValueError("No detail available")
        return self.anomalies.lazy().head(_count(limit)).collect(engine="streaming")


class QualityReport:
    """Group distinct checks for a single reporting month and execution."""

    def __init__(self, domain: str, poc: EOM):
        _identifier(domain)
        self.domain = domain
        self.poc = poc
        self.run_id = uuid4().hex
        self._results: dict[str, QualityResult] = {}

    def add(self, results: QualityResult | Iterable[QualityResult]) -> Self:
        """Register an entire batch or reject it on duplicate identifiers.

        Parameters
        ----------
        results
            A single check result or an iterable of results.

        Examples
        --------
        >>> import polars as pl
        >>> from dtc import EOM, QualityReport, QualityResult
        >>> loans = pl.DataFrame({"amount": [10, -5, 20]})
        >>> check = QualityResult.from_expr(loans, "NEG", "Negative amount", error=pl.col("amount") < 0)
        >>> report = QualityReport("CREDIT", EOM("2025-01")).add(check)
        >>> report["NEG"].status
        'FAILURE'
        """
        batch = [results] if isinstance(results, QualityResult) else list(results)
        indexed = {r.test_id: r for r in batch}
        names = [name.lower() for name in (*self._results, *indexed)]
        if len(set(names)) != len(batch) + len(self._results):
            raise ValueError("Duplicate test_id")
        self._results.update(indexed)
        return self

    def check(self, frame: Frame, rules: QualityRule | Iterable[QualityRule]) -> Self:
        """Evaluate and register a batch atomically, rejecting duplicate IDs before execution.

        Examples
        --------
        >>> import polars as pl
        >>> from dtc import QualityRule
        >>> loans = pl.DataFrame({"amount": [10, -5]})
        >>> rule = QualityRule("NEG", "Negative balance", pl.col("amount") < 0)
        >>> from dtc import EOM, QualityReport
        >>> report = QualityReport("CREDIT", EOM("2025-12")).check(loans, rule)
        >>> report["NEG"].errors
        1
        """
        batch = [rules] if isinstance(rules, QualityRule) else list(rules)
        seen = {name.lower() for name in self._results}
        for rule in batch:
            _identifier(rule.test_id)
            if rule.test_id.lower() in seen:
                raise ValueError(f"Duplicate test_id: {rule.test_id}")
            seen.add(rule.test_id.lower())
        return self.add(QualityResult.from_rules(frame, batch))

    def __getitem__(self, test_id: str) -> QualityResult:
        return self._results[test_id]

    def summary(self) -> pl.DataFrame:
        """Return one typed row per metric without collecting evidence.

        Examples
        --------
        >>> import polars as pl
        >>> from dtc import EOM, QualityReport, QualityResult
        >>> loans = pl.DataFrame({"amount": [10, -5, 20]})
        >>> check = QualityResult.from_expr(loans, "NEG", "Negative amount", error=pl.col("amount") < 0)
        >>> report = QualityReport("CREDIT", EOM("2025-01")).add(check)
        >>> report.summary().select("test_id", "errors", "status").rows()
        [('NEG', 1, 'FAILURE')]
        """
        return pl.DataFrame(
            [
                (
                    self.domain,
                    self.poc.date,
                    self.run_id,
                    r.test_id,
                    r.description,
                    r.unit,
                    r.observations,
                    r.errors,
                    r.error_rate,
                    r.threshold,
                    r.threshold_type,
                    r.status,
                    r.executed_at,
                    r.anomalies is not None,
                )
                for r in self._results.values()
            ],
            schema=_SCHEMA,
            orient="row",
        )

    def failures(self) -> pl.DataFrame:
        """Return failed checks with their metrics.

        Examples
        --------
        >>> import polars as pl
        >>> from dtc import EOM, QualityReport, QualityResult
        >>> loans = pl.DataFrame({"amount": [10, -5, 20]})
        >>> check = QualityResult.from_expr(loans, "NEG", "Negative amount", error=pl.col("amount") < 0)
        >>> report = QualityReport("CREDIT", EOM("2025-01")).add(check)
        >>> report.failures()["test_id"].to_list()
        ['NEG']
        """
        return self.summary().filter(pl.col("status") == "FAILURE")

    def save(self, root: str | Path, *, details: Details = "none", limit: int = 1000) -> Path:
        """Publish a complete run directory once. Full evidence uses Polars sinks.

        Parameters
        ----------
        root
            Parent directory for the domain, reporting month and run identifier.
        details
            Evidence to export. Use none or sample. Parquet also accepts full.
        limit
            Maximum number of evidence rows per check.

        Examples
        --------
        >>> import polars as pl
        >>> from dtc import EOM, QualityReport, QualityResult
        >>> loans = pl.DataFrame({"amount": [10, -5, 20]})
        >>> check = QualityResult.from_expr(loans, "NEG", "Negative amount", error=pl.col("amount") < 0)
        >>> report = QualityReport("CREDIT", EOM("2025-01")).add(check)
        >>> from pathlib import Path
        >>> from tempfile import TemporaryDirectory
        >>> folder = TemporaryDirectory()
        >>> run = report.save(folder.name, details="full")
        >>> (run / "results.parquet").is_file()
        True
        >>> (run / "anomalies" / "NEG.parquet").is_file()
        True
        >>> folder.cleanup()
        """
        if details not in ("none", "sample", "full"):
            raise ValueError("Unknown details mode")
        _count(limit)
        parent = Path(root) / self.domain / self.poc.date.strftime("%Y-%m")
        parent.mkdir(parents=True, exist_ok=True)
        target = parent / self.run_id
        if target.exists():
            raise FileExistsError(target)
        with TemporaryDirectory(dir=parent) as tmp:
            staging = Path(tmp) / "run"
            staging.mkdir()
            self.summary().with_columns(
                details_mode=pl.lit(details),
                detail_limit=pl.lit(limit if details == "sample" else None, dtype=pl.Int64),
            ).write_parquet(staging / "results.parquet")
            for result in self._results.values():
                if details == "none" or result.anomalies is None:
                    continue
                folder = staging / "anomalies"
                folder.mkdir(exist_ok=True)
                plan = result.anomalies.lazy()
                if details == "sample":
                    plan = plan.head(limit)
                plan.sink_parquet(folder / f"{result.test_id}.parquet")
            staging.rename(target)
        return target

    def to_excel(
        self, path: str | Path, *, details: Literal["none", "sample"] = "none", limit: int = 1000
    ) -> None:
        """Write a status overview, metrics and optional bounded detail sheets.

        Parameters
        ----------
        path
            Destination workbook path.
        details
            Evidence to export. Use none or sample. Parquet also accepts full.
        limit
            Maximum number of evidence rows per check.

        Examples
        --------
        >>> import polars as pl
        >>> from dtc import EOM, QualityReport, QualityResult
        >>> loans = pl.DataFrame({"amount": [10, -5, 20]})
        >>> check = QualityResult.from_expr(loans, "NEG", "Negative amount", error=pl.col("amount") < 0)
        >>> report = QualityReport("CREDIT", EOM("2025-01")).add(check)
        >>> from pathlib import Path
        >>> from tempfile import TemporaryDirectory
        >>> folder = TemporaryDirectory()
        >>> report.to_excel(Path(folder.name) / "checks.xlsx", details="sample")
        >>> (Path(folder.name) / "checks.xlsx").is_file()
        True
        >>> folder.cleanup()
        """
        from xlsxwriter import Workbook  # pylint: disable=import-outside-toplevel

        if details not in ("none", "sample") or _count(limit) > 1048575:
            raise ValueError("Use none or sample within Excel row limits")
        summary = self.summary().with_columns(pl.col("executed_at").dt.replace_time_zone(None))
        with Workbook(
            str(path), {"strings_to_formulas": False, "strings_to_urls": False, "remove_timezone": True}
        ) as book:
            summary.group_by("status", maintain_order=True).len().write_excel(
                book, worksheet="Synthèse", autofit=True
            )
            summary.write_excel(
                book,
                worksheet="Résultats",
                autofit=True,
                freeze_panes="A2",
                column_formats={"error_rate": "0.00%"},
            )
            if details == "sample":
                for index, result in enumerate(self._results.values(), 1):
                    if result.anomalies is not None and limit:
                        sample = result.sample(limit)
                        if sample.height:
                            sample.write_excel(book, worksheet=f"{index}_{result.test_id}"[:31], autofit=True)
