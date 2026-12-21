"""Color conversions for charts and reports."""

from .validation import validate_int


def rgb_to_hex(r: int, g: int, b: int) -> str:
    """Convert RGB channels in [0, 255] to a lowercase #rrggbb string.

    Parameters
    ----------
    r
        Red component from 0 to 255.
    g
        Green component from 0 to 255.
    b
        Blue component from 0 to 255.

    Examples
    --------
    >>> from dtc.tools import rgb_to_hex
    >>> rgb_to_hex(31, 78, 121)
    '#1f4e79'
    >>> rgb_to_hex(255, 255, 255)
    '#ffffff'
    """
    for name, value in (("r", r), ("g", g), ("b", b)):
        validate_int(value, lower=0, upper=255, name=name)
    return f"#{r:02x}{g:02x}{b:02x}"
