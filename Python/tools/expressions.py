"""Reusable Polars expressions."""

import polars as pl


def yes_no_flag(
    test: pl.Expr,
    yes: str = "O",
    no: str = "N",
    null: str = "X",
) -> pl.Expr:
    """Convert a nullable Boolean expression into a coded flag.

    Parameters
    ----------
    test : pl.Expr
        Boolean expression to evaluate.
    yes : str
        Value for true.
    no : str
        Value for false.
    null : str
        Value for a missing result.

    Returns
    -------
    pl.Expr
        Expression evaluating to one of the three codes.

    Examples
    --------
    >>> import polars as pl
    >>> from dtc.tools import yes_no_flag
    >>> frame = pl.DataFrame({"id": [1, 2, None]})
    >>> frame.select(yes_no_flag(pl.col("id") == 1)).to_series().to_list()
    ['O', 'N', 'X']
    >>> frame.select(yes_no_flag(pl.col("id") == 1, "Y", "N", "?")).rows()
    [('Y',), ('N',), ('?',)]
    """
    return pl.when(test.is_null()).then(pl.lit(null)).when(test).then(pl.lit(yes)).otherwise(pl.lit(no))


def invalid_length(column: str, length: int, *others: str) -> pl.Expr:
    """Flag any identifier whose character count differs from length."""
    return pl.any_horizontal(pl.col(name).str.len_chars() != length for name in (column, *others))


def invalid_values(column: str, allowed: tuple[str, ...]) -> pl.Expr:
    """Flag a value outside the supplied code list."""
    return ~pl.col(column).is_in(allowed)


def invalid_interval(start: str, end: str) -> pl.Expr:
    """Flag reversed bounds, allowing equal dates."""
    return pl.col(start) > pl.col(end)


def invalid_pair(combined: str, left: str, right: str) -> pl.Expr:
    """Flag a key that is neither concatenation of the two identifiers."""
    a, b = pl.col(left), pl.col(right)
    return (pl.col(combined) != a + b) & (pl.col(combined) != b + a)
