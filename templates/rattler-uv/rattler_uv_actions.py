"""A typed Action using RCC Rattler and UV package layers."""

from actions import action


@action
def echo(value: str) -> str:
    """Return the supplied text unchanged.

    Args:
        value: Text to echo.
    """
    return value
