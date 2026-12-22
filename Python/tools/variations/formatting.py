"""Localized chart annotations without process-wide locale changes."""

from typing import Literal
from .translations import Labels

__all__ = ("ChartLabels",)


class ChartLabels(Labels):
    """Format numbers with optional fixed precision for one chart."""

    def __init__(
        self,
        language: Literal["fr", "en"],
        decimals: int | None,
    ) -> None:
        super().__init__(language)
        if decimals is not None and (
            isinstance(decimals, bool)
            or not isinstance(decimals, int)
            or not 0 <= decimals <= 15
        ):
            raise ValueError("decimals must be an integer from 0 to 15.")
        self.decimals = decimals

    def amount(
        self,
        value,
        *,
        signed: bool = False,
        compact: bool = False,
    ) -> str:
        """Localize an amount, keeping the original precision by default."""
        sign = "+" if signed else ""
        if self.decimals is None:
            return self.number(format(value, sign + ("g" if compact else "")))
        rendered = format(value, f"{sign},.{self.decimals}f")
        if self.language == "fr":
            return rendered.replace(",", " ").replace(".", ",")
        return rendered

    def percent(
        self,
        share: float,
        precision: int = 2,
    ) -> str:
        """Render a fraction as a percentage."""
        digits = precision if self.decimals is None else self.decimals
        rendered = self.number(f"{share:.{digits}%}")
        return rendered.replace("%", " %") if self.language == "fr" else rendered
