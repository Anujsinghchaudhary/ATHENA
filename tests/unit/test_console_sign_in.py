"""The sign-in card keeps its own error message (AppTest, no stack needed)."""

from __future__ import annotations

from streamlit.testing.v1 import AppTest
from streamlit.testing.v1.element_tree import Block


def _sign_in_page() -> None:
    from athena.ui import session, sign_in

    original = session.sign_in
    session.sign_in = lambda token: "That token was not accepted."  # no API call
    try:
        sign_in.render()
    finally:
        session.sign_in = original


def _keyed_block(node: Block, key: str) -> Block | None:
    if str(getattr(node.proto, "id", "")).endswith(f"-{key}"):
        return node
    for child in node.children.values():
        if isinstance(child, Block) and (found := _keyed_block(child, key)):
            return found
    return None


def test_a_rejected_token_is_reported_inside_the_sign_in_card():
    at = AppTest.from_function(_sign_in_page).run()
    at.text_input(key="sign_in_token").input("not-a-real-token")
    at.button(key="sign-in").click().run()
    assert not at.exception, at.exception
    assert [e.value for e in at.error] == ["That token was not accepted."]
    card = _keyed_block(at.main, "sign-in-card")
    assert card is not None
    assert [e.value for e in card.error] == ["That token was not accepted."]
