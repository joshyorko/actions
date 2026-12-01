"""A minimal typed Action using RCC's UV-native package providers."""

from actions import action


@action
def echo(value: str) -> str:
    """Return the supplied text unchanged.

    Args:
        value: Text to echo.
    """
    return value
