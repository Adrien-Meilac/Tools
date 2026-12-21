"""Calendar months for reporting, with inclusive ranges."""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal, Self, overload

import pendulum

__all__ = ["EndOfMonth", "EndOfMonthRange", "EOM", "EOMRange"]

_STEPS = {"M": 1, "Q": 3, "Y": 12}


def _number(value: object) -> int:
    if isinstance(value, str):
        return int(value)
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("Expected an integer or a numeric string")
    return value


def _from_parts(year: object, month: object) -> pendulum.Date:
    number = _number(month)
    if not 1 <= number <= 12:
        raise ValueError(
            f"Invalid month {number}: expected a month from 01 to 12 (YYYY-MM)."
        )
    return pendulum.date(_number(year), number, 1)


@dataclass(frozen=True, slots=True, order=True, init=False)
class EndOfMonth:
    """Immutable calendar month, ordered by year and month.

    Supply a year and month (integers or numeric strings), a YYYY-MM
    string or a Python or Pendulum date. Aware datetimes retain their
    local calendar month without conversion. The datetime property
    represents the final microsecond of that month in UTC.

    Examples
    --------
    >>> from dtc import EOM
    >>> EOM(date="2024-02") == EOM(year=2024, month=2)
    True
    >>> (EOM("2024-02") + 1).yyyymm
    '202403'
    >>> EOM("2024-02") - EOM("2023-12")
    2
    """

    year: int
    month: int

    @overload
    def __init__(self, year: int | str, month: int | str) -> None: ...

    @overload
    def __init__(self, date: str | dt.date) -> None: ...

    def __init__(self, *args: object, **kwargs: object) -> None:
        if len(args) == 1 and not kwargs:
            value = args[0]
        elif not args and kwargs.keys() == {"date"}:
            value = kwargs["date"]
        else:
            value = _from_parts(*args, **kwargs)

        if isinstance(value, str):
            if (
                len(value) == 7
                and value[4] == "-"
                and value[:4].isdigit()
                and value[5:].isdigit()
            ):
                value = _from_parts(value[:4], value[5:])
            else:
                value = pendulum.from_format(value, "YYYY-MM")
        if not isinstance(value, dt.date):
            raise TypeError("Expected a date, datetime or YYYY-MM string")
        object.__setattr__(self, "year", value.year)
        object.__setattr__(self, "month", value.month)

    @property
    def valane(self) -> str:
        """Four-digit reporting year.

        Examples
        --------
        >>> from dtc import EOM
        >>> EOM("2024-02").valane
        '2024'
        >>> EOM("2024-12").valane
        '2024'
        """
        return f"{self.year:04d}"

    @property
    def nummoi(self) -> str:
        """Two-digit reporting month.

        Examples
        --------
        >>> from dtc import EOM
        >>> EOM("2024-02").nummoi
        '02'
        >>> EOM("2024-12").nummoi
        '12'
        """
        return f"{self.month:02d}"

    @property
    def yyyymm(self) -> str:
        """Six-digit period key, e.g. '202408'.

        Examples
        --------
        >>> from dtc import EOM
        >>> EOM("2024-02").yyyymm
        '202402'
        >>> EOM("2024-12").yyyymm
        '202412'
        """
        return self.valane + self.nummoi

    @property
    def quarter(self) -> int:
        """Calendar quarter from 1 through 4.

        Examples
        --------
        >>> from dtc import EOM
        >>> EOM("2024-02").quarter
        1
        >>> EOM("2024-12").quarter
        4
        """
        return self.start_of_month.quarter

    @property
    def is_quarter_end(self) -> bool:
        """Whether this month closes a calendar quarter.

        Examples
        --------
        >>> from dtc import EOM
        >>> EOM("2024-02").is_quarter_end
        False
        >>> EOM("2024-12").is_quarter_end
        True
        """
        return self.month % 3 == 0

    @property
    def is_year_end(self) -> bool:
        """Whether this month closes the calendar year.

        Examples
        --------
        >>> from dtc import EOM
        >>> EOM("2024-02").is_year_end
        False
        >>> EOM("2024-12").is_year_end
        True
        """
        return self.month == 12

    @property
    def days_in_month(self) -> int:
        """Number of calendar days, including leap days.

        Examples
        --------
        >>> from dtc import EOM
        >>> EOM("2024-02").days_in_month
        29
        >>> EOM("2024-12").days_in_month
        31
        """
        return self.start_of_month.days_in_month

    @property
    def start_of_month(self) -> pendulum.Date:
        """First calendar day of the month.

        Examples
        --------
        >>> from dtc import EOM
        >>> EOM("2024-02").start_of_month.isoformat()
        '2024-02-01'
        >>> EOM("2024-12").start_of_month.isoformat()
        '2024-12-01'
        """
        return pendulum.date(self.year, self.month, 1)

    @property
    def date(self) -> pendulum.Date:
        """Last calendar day of the month.

        Examples
        --------
        >>> from dtc import EOM
        >>> EOM("2024-02").date.isoformat()
        '2024-02-29'
        >>> EOM("2024-12").date.isoformat()
        '2024-12-31'
        """
        return self.start_of_month.end_of("month")

    @property
    def datetime(self) -> pendulum.DateTime:
        """Final microsecond of the reporting month in UTC.

        Examples
        --------
        >>> from dtc import EOM
        >>> EOM("2024-02").datetime.isoformat()
        '2024-02-29T23:59:59.999999+00:00'
        >>> EOM("2024-12").datetime.isoformat()
        '2024-12-31T23:59:59.999999+00:00'
        """
        return pendulum.datetime(self.year, self.month, 1, tz="UTC").end_of("month")

    def __repr__(self) -> str:
        return f"<EndOfMonth({self.valane}, {self.nummoi})>"

    def __add__(self, other: int) -> Self:
        if isinstance(other, bool) or not isinstance(other, int):
            return NotImplemented
        return type(self)(self.start_of_month.add(months=other))

    @overload
    def __sub__(self, other: int) -> Self: ...

    @overload
    def __sub__(self, other: EndOfMonth) -> int: ...

    def __sub__(self, other: int | EndOfMonth) -> Self | int:
        """Shift back by a month count or compute a signed month difference."""
        if isinstance(other, EndOfMonth):
            return (self.year - other.year) * 12 + self.month - other.month
        if isinstance(other, bool) or not isinstance(other, int):
            return NotImplemented
        return self + (-other)

    @classmethod
    def current(cls) -> Self:
        """Current month according to the local system clock.

        Examples
        --------
        >>> from dtc import EOM
        >>> isinstance(EOM.current(), EOM)
        True
        """
        return cls(pendulum.now())

    @classmethod
    def previous(cls) -> Self:
        """Month preceding the current local month.

        Examples
        --------
        >>> from dtc import EOM
        >>> isinstance(EOM.previous(), EOM)
        True
        """
        return cls.current() - 1


@dataclass(frozen=True, slots=True, init=False)
class EndOfMonthRange:
    """Reusable range including the stop month when reached exactly.

    M, Q and Y advance by 1, 3 and 12 months from the start month.
    Use a negative integer for descending ranges.

    Examples
    --------
    >>> from dtc import EOMRange
    >>> [p.yyyymm for p in EOMRange("2024-01", "2024-08", "Q")]
    ['202401', '202404', '202407']
    """

    start: EndOfMonth
    stop: EndOfMonth
    step: int

    def __init__(
        self,
        start: str | dt.date | EndOfMonth,
        stop: str | dt.date | EndOfMonth,
        step: int | Literal["M", "Q", "Y"] = 1,
    ) -> None:
        start = start if isinstance(start, EndOfMonth) else EndOfMonth(start)
        stop = stop if isinstance(stop, EndOfMonth) else EndOfMonth(stop)
        if isinstance(step, str):
            if step not in _STEPS:
                raise ValueError("Expected M, Q or Y")
            step = _STEPS[step]
        if isinstance(step, bool) or not isinstance(step, int):
            raise TypeError("Expected an integer step or M, Q, Y")
        if step == 0 or (stop - start) * step < 0:
            raise ValueError("Step must be nonzero and lead towards stop")
        object.__setattr__(self, "start", start)
        object.__setattr__(self, "stop", stop)
        object.__setattr__(self, "step", step)

    def __iter__(self) -> Iterator[EndOfMonth]:
        count = (self.stop - self.start) // self.step + 1
        for index in range(count):
            yield self.start + index * self.step


EOM = EndOfMonth
EOMRange = EndOfMonthRange
