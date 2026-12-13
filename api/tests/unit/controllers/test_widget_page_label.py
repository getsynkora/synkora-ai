"""The page a widget question was asked on, shown in the user's recent chats and on restored questions."""

from types import SimpleNamespace

import pytest

from src.controllers.widgets import _page_label

pytestmark = pytest.mark.unit


def _msg(metadata):
    return SimpleNamespace(message_metadata=metadata)


def test_the_label_the_widget_sent_is_used():
    assert _page_label(_msg({"page_context": {"label": "Trips | Trip 4411", "url": "x"}})) == "Trips | Trip 4411"


@pytest.mark.parametrize(
    "metadata",
    [None, {}, {"page_context": None}, {"page_context": {"url": "x"}}, {"page_context": {"label": "  "}}, "bad"],
)
def test_no_label_gives_none(metadata):
    assert _page_label(_msg(metadata)) is None


def test_a_long_label_is_cut():
    assert len(_page_label(_msg({"page_context": {"label": "a" * 500}}))) == 120
