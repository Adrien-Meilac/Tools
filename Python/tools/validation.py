"""Validation of scalar inputs."""


def validate_int(
    value: int, *, lower: int | None = None, upper: int | None = None, name: str = "value"
) -> int:
    """Return a strict integer within optional inclusive bounds.

    Parameters
    ----------
    value
        Integer to check. Booleans are rejected.
    lower
        Inclusive lower bound.
    upper
        Inclusive upper bound.
    name
        Argument name to use in error messages.

    Examples
    --------
    >>> from dtc.tools import validate_int
    >>> validate_int(12, lower=1, upper=12)
    12
    >>> validate_int(0, lower=0)
    0
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    for label, bound in (("lower", lower), ("upper", upper)):
        if bound is not None and (isinstance(bound, bool) or not isinstance(bound, int)):
            raise TypeError(f"{label} must be an integer")
    if lower is not None and upper is not None and lower > upper:
        raise ValueError("lower cannot exceed upper")
    if lower is not None and value < lower:
        raise ValueError(f"{name} must be >= {lower}, got {value}")
    if upper is not None and value > upper:
        raise ValueError(f"{name} must be <= {upper}, got {value}")
    return value
