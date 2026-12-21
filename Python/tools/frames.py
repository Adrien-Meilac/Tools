"""Shared Polars frame operations."""

from collections.abc import Iterable
from typing import TypeVar, cast

import polars as pl

Frame = pl.DataFrame | pl.LazyFrame
FrameT = TypeVar("FrameT", bound=Frame)


def collect_if_lazy(df: Frame) -> pl.DataFrame:
    """Materialize a query, leaving eager frames untouched.

    Parameters
    ----------
    df
        Input frame or schema where supported.

    Examples
    --------
    >>> import polars as pl
    >>> from dtc.tools import collect_if_lazy
    >>> frame = pl.DataFrame({"id": [1, 2, None]})
    >>> collect_if_lazy(frame.lazy()).rows()
    [(1,), (2,), (None,)]
    >>> collect_if_lazy(frame) is frame
    True
    """
    if isinstance(df, pl.DataFrame):
        return df
    return df.collect(engine="streaming")


def match_frame_type(result: Frame, *, like: FrameT) -> FrameT:
    """Return a result in the mode of the primary input.

    Parameters
    ----------
    result
        Computed table or lazy query.
    like
        Primary input whose execution mode the output should preserve.

    Examples
    --------
    >>> import polars as pl
    >>> from dtc.tools import match_frame_type
    >>> frame = pl.DataFrame({"id": [1, 2, None]})
    >>> isinstance(match_frame_type(frame, like=frame.lazy()), pl.LazyFrame)
    True
    >>> match_frame_type(frame.lazy(), like=frame).height
    3
    """
    if isinstance(like, pl.LazyFrame):
        return cast(FrameT, result.lazy())
    return cast(FrameT, collect_if_lazy(result))


def missing_columns(df: Frame | pl.Schema, columns: str | Iterable[str]) -> set[str]:
    """Resolve only the schema, treating a single name as one column.

    Parameters
    ----------
    df
        Input frame or schema where supported.
    columns
        Required column name or collection of names.

    Examples
    --------
    >>> import polars as pl
    >>> from dtc.tools import missing_columns
    >>> frame = pl.DataFrame({"id": [1, 2, None]})
    >>> missing_columns(frame, ["id", "amount"])
    {'amount'}
    >>> missing_columns(frame.lazy(), "id")
    set()
    """
    required = {columns} if isinstance(columns, str) else set(columns)
    schema = df if isinstance(df, pl.Schema) else df.collect_schema()
    return required.difference(schema)


def require_columns(df: Frame | pl.Schema, columns: str | Iterable[str]) -> None:
    """Raise one deterministic error listing all missing names.

    Parameters
    ----------
    df
        Input frame or schema where supported.
    columns
        Required column name or collection of names.

    Examples
    --------
    >>> import polars as pl
    >>> from dtc.tools import require_columns
    >>> frame = pl.DataFrame({"id": [1, 2, None]})
    >>> require_columns(frame, "id")
    >>> require_columns(frame.lazy(), ["id"])
    """
    if missing := missing_columns(df, columns):
        raise ValueError(f"Colonnes manquantes : {', '.join(sorted(missing))}")


def row_count(df: Frame) -> int:
    """Collect just the count for a query, or use the height of an eager frame.

    Parameters
    ----------
    df
        Input frame or schema where supported.

    Examples
    --------
    >>> import polars as pl
    >>> from dtc.tools import row_count
    >>> frame = pl.DataFrame({"id": [1, 2, None]})
    >>> row_count(frame)
    3
    >>> row_count(frame.lazy().filter(pl.col("id") > 1))
    1
    """
    return (
        df.height if isinstance(df, pl.DataFrame) else df.select(pl.len()).collect(engine="streaming").item()
    )
