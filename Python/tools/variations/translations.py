"""Bilingual labels and display formatting scoped to one call."""

from typing import Literal
import polars as pl

__all__ = ("Labels",)

_TEXT = {
    "INITIAL": ("Initial", "Opening"),
    "FINAL": ("Final", "Closing"),
    "ENTRY": ("Entrées", "Entries"),
    "EXIT": ("Sorties", "Exits"),
    "MIG_IN": ("Migration\nentrante", "Inbound\nmigration"),
    "MIG_OUT": ("Migration\nsortante", "Outbound\nmigration"),
    "VOLUME_INCREASE": ("Volume\nen hausse", "Volume\nincrease"),
    "VOLUME_DECREASE": ("Volume\nen baisse", "Volume\ndecrease"),
    "ENTRY_EXIT_NET": ("Entrées et sorties\nnettes", "Net entries\nand exits"),
    "MIG_NET": ("Migration nette", "Net migration"),
    "VOLUME": ("Volume net", "Net volume"),
    "net": ("Effets nets", "Net effects"),
    "detailed": ("Flux détaillés", "Detailed flows"),
    "change": ("Variation de", "Change of"),
    "contributors": ("Variation par contributeur", "Change by contributor"),
    "OTHER": ("Sous le seuil", "Below threshold"),
    "REST": ("Hors top", "Outside top ranks"),
    "UP": ("hausses", "increases"),
    "DOWN": ("baisses", "decreases"),
    "ZERO": ("stables", "unchanged"),
    "origin": ("Origine", "Origin"),
    "opening": ("Montants initiaux", "Opening amounts"),
    "row": ("ligne", "record"),
    "rows": ("lignes", "records"),
    "ABS": ("Variations absolues", "Absolute changes"),
    "empty": ("Aucun contributeur actif", "No active contributors"),
    "inactive": ("Poids nul", "Zero weight"),
    "threshold": ("Seuil de 80 %", "80% threshold"),
    "of": ("sur", "of"),
    "count": ("Nombre de contributeurs", "Number of contributors"),
    "cumulative": ("Part cumulée", "Cumulative share"),
    "impacts": ("Impacts individuels", "Individual impacts"),
    "rank": ("Rang du contributeur", "Contributor rank"),
    "share": ("Part individuelle", "Individual share"),
    "impact": ("Impact individuel", "Individual impact"),
    "all": ("ensemble", "all records"),
    "hidden": ("masqué", "hidden"),
    "mechanism": (" % du mécanisme)", "% of mechanism)"),
    "entry": ("Entrée", "Entry"),
    "exit": ("Sortie", "Exit"),
    "increase": ("en hausse", "increase"),
    "decrease": ("en baisse", "decrease"),
    "coverage": (
        "Nombre de contributeurs pour atteindre 80 % des mouvements individuels",
        "Contributors needed to reach 80% of individual changes",
    ),
    "offset": ("mouvements compensés", "offsetting movements"),
    "majority": ("majorité stricte ", "strict majority for "),
    "mixed": ("causes mixtes, en tête ", "mixed causes, led by "),
    "net_leader": (" %). En net, ", "%). Net leader(s): "),
    "delta": (" varie de ", " changed by "),
    "gross_up": (". Hausses brutes ", ". Gross increases "),
    "gross_down": (", baisses brutes ", ", gross decreases "),
}


class Labels:
    """Resolve labels without changing process or instance defaults.

    Parameters
    ----------
    language : {"fr", "en"}
        Language for this rendering only.

    Raises
    ------
    ValueError
        The language is unsupported.
    """

    def __init__(
        self,
        language: Literal["fr", "en"],
    ) -> None:
        if language not in ("fr", "en"):
            raise ValueError("language must be 'fr' or 'en'")
        self.language = language

    def __getitem__(
        self,
        key: str,
    ) -> str:
        return _TEXT[key][0 if self.language == "fr" else 1]

    def number(
        self,
        formatted: str,
    ) -> str:
        """Localize the decimal mark of a formatted numeric label."""
        return formatted.replace(".", ",") if self.language == "fr" else formatted

    def expression(
        self,
        value: pl.Expr,
    ) -> pl.Expr:
        """Localize only the numeric expression, leaving identifiers intact."""
        rendered = value.cast(pl.String)
        if self.language == "fr":
            return rendered.str.replace(".", ",", literal=True)
        return rendered
