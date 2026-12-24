"""The assistant layout and launcher settings a widget sends to the web and Flutter clients."""

import pytest

from tests.unit.controllers.test_widget_localization import _config

ASSISTANT_THEME = {
    "layout": "assistant",
    "launcher": "none",
    "assistant_name": "Ask AI",
    "badge": "Preview",
    "greeting": "Hi {name}, how can I help?",
    "subtitle": "Ask how to do something.",
    "disclaimer": "Answers may be wrong.",
    "accent_colors": ["#2ea8ff", "#6D6BF6", "red", "#fff", "#123456;background:url(x)"],
    "categories": [
        {"id": "setup", "label": "Set up", "icon": "settings"},
        {"id": "", "label": "No id"},
        "not a category",
        {"id": "find", "label": "Find"},
    ],
    "translations": {
        "de": {
            "assistant_name": "KI fragen",
            "categories": [{"id": "setup", "label": "Einrichten", "icon": "settings"}],
        }
    },
}


@pytest.mark.unit
async def test_a_widget_without_settings_stays_classic_with_a_bubble():
    theme = (await _config(theme={}))["theme"]

    assert theme["layout"] == "classic"
    assert theme["launcher"] == "bubble"
    assert theme["categories"] == []
    assert theme["accent_colors"] == []


@pytest.mark.unit
async def test_assistant_settings_reach_the_client():
    theme = (await _config(theme=ASSISTANT_THEME))["theme"]

    assert theme["layout"] == "assistant"
    assert theme["launcher"] == "none"
    assert theme["assistant_name"] == "Ask AI"
    assert theme["badge"] == "Preview"
    assert theme["greeting"] == "Hi {name}, how can I help?"
    assert theme["disclaimer"] == "Answers may be wrong."
    assert [c["id"] for c in theme["categories"]] == ["setup", "find"]


@pytest.mark.unit
async def test_only_plain_hex_colors_are_passed_on():
    theme = (await _config(theme=ASSISTANT_THEME))["theme"]

    assert theme["accent_colors"] == ["#2ea8ff", "#6D6BF6"]


@pytest.mark.unit
async def test_unknown_values_fall_back_to_the_defaults():
    theme = (await _config(theme={"layout": "fancy", "launcher": "sideways"}))["theme"]

    assert theme["layout"] == "classic"
    assert theme["launcher"] == "bubble"


@pytest.mark.unit
async def test_assistant_text_and_categories_are_translated():
    theme = (await _config(lang="de", theme=ASSISTANT_THEME))["theme"]

    assert theme["assistant_name"] == "KI fragen"
    assert theme["badge"] == "Preview"
    assert [c["label"] for c in theme["categories"]] == ["Einrichten"]


@pytest.mark.unit
def test_only_in_app_pages_with_a_title_are_kept():
    from src.controllers.widgets import _site_pages

    pages = _site_pages(
        [
            {"path": "/fleets", "title": "  Fleets ", "description": "Operating\nlocations"},
            {"path": "https://evil.example/x", "title": "Elsewhere"},
            {"path": "//evil.example", "title": "Protocol-relative"},
            {"path": "/no-title"},
            {"path": "/a b", "title": "Space in path"},
            {"path": "/x)[y](z", "title": "Markdown breakout"},
            "not a page",
            {"path": "/riders", "title": "Riders"},
        ]
    )

    assert pages == [
        {"path": "/fleets", "title": "Fleets", "description": "Operating locations"},
        {"path": "/riders", "title": "Riders", "description": ""},
    ]


@pytest.mark.unit
def test_at_most_a_hundred_pages_are_kept():
    from src.controllers.widgets import _site_pages

    assert len(_site_pages([{"path": f"/p{i}", "title": f"P{i}"} for i in range(150)])) == 100


@pytest.mark.unit
def test_a_page_of_one_record_is_kept_only_with_a_whole_segment_placeholder():
    from src.controllers.widgets import _site_pages

    pages = _site_pages(
        [
            {"path": "/trips/{id}", "title": "Trip"},
            {"path": "/riders/{id}/profile", "title": "Rider"},
            {"path": "/trips/{id}x", "title": "Placeholder is part of a segment"},
            {"path": "/trips/{ID}", "title": "Capital letters"},
            {"path": "/trips/{}", "title": "No name"},
            {"path": "/trips?search={id}", "title": "Placeholder in the query"},
            {"path": "/trips/}{", "title": "Loose braces"},
        ]
    )

    assert [page["path"] for page in pages] == ["/trips/{id}", "/riders/{id}/profile"]


@pytest.mark.unit
def test_the_agent_is_told_how_to_link_to_one_record_only_when_such_a_page_exists():
    from src.services.agents.chat_stream_service import _format_site_pages

    lists_only = _format_site_pages([{"path": "/trips", "title": "Trips", "description": ""}])
    with_record = _format_site_pages(
        [
            {"path": "/trips", "title": "Trips", "description": ""},
            {"path": "/trips/{id}", "title": "Trip", "description": "id is the trip_id"},
        ]
    )

    assert "braces" not in lists_only
    assert "never guess or shorten an id" in with_record
    assert "- `/trips/{id}` Trip: id is the trip_id" in with_record


@pytest.mark.unit
async def test_pictures_are_off_until_the_widget_turns_them_on():
    off = (await _config(theme={"layout": "assistant"}))["attachments"]
    on = (await _config(theme={"layout": "assistant", "allow_pictures": True}))["attachments"]

    assert off == {"enabled": False, "max_bytes": 2 * 1024 * 1024, "max_count": 3}
    assert on == {"enabled": True, "max_bytes": 2 * 1024 * 1024, "max_count": 3}
