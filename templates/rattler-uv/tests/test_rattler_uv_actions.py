from rattler_uv_actions import echo


def test_echo_returns_the_typed_input() -> None:
    assert echo(value="provider plan") == "provider plan"
