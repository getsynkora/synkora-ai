"""WhatsApp reply formatting: the less common shapes of tables, option lists, long text and inbound messages."""

from src.services.whatsapp import whatsapp_format as fmt


def test_table_rows_with_no_content_are_dropped():
    lines = fmt._table_lines("| Item | Price |", ["|  |  |", "| **Tea** | 3 |"])
    assert lines == ["- *Tea* — Price: 3"]


def test_numbered_text_without_options_is_just_the_body():
    assert fmt.numbered_text("Hello", []) == "Hello"
    assert fmt.numbered_text(None, []) == ""


def test_interactive_payload_refuses_a_body_that_is_too_long():
    assert fmt.interactive_payload("x" * (fmt.BODY_LIMIT + 1), ["Yes", "No"]) is None


def test_interactive_payload_refuses_list_rows_with_the_same_shortened_title():
    shared = "A very long option title that is cut"
    options = [f"{shared} one", f"{shared} two", "Third", "Fourth"]
    assert fmt.interactive_payload("Pick", options) is None


def test_chunk_text_cuts_hard_when_there_is_no_break():
    assert fmt.chunk_text("a" * 25, limit=10) == ["a" * 10, "a" * 10, "a" * 5]


def test_plan_reply_location_with_options_that_cannot_be_buttons():
    options = [f"Option {n}" for n in range(1, fmt.MAX_ROWS + 2)]
    reply = f"Where are you?<request_location/><options>{'|'.join(options)}</options>"

    messages, offered = fmt.plan_reply(reply)

    assert offered == options
    assert messages[-1] == {"type": "text", "text": fmt.numbered_text(fmt.CHOOSE_PROMPT, options)}
    assert len(messages) >= 2


def test_inbound_template_button_uses_its_text_then_its_payload():
    text, meta = fmt.inbound_text({"type": "button", "button": {"text": "Track order", "payload": "track"}})
    assert (text, meta) == ("Track order", {"message_type": "button", "reply_id": "track"})

    text, meta = fmt.inbound_text({"type": "button", "button": {"payload": "track"}})
    assert (text, meta["reply_id"]) == ("track", "track")

    assert fmt.inbound_text({"type": "button"}) == ("", {"message_type": "button", "reply_id": None})
