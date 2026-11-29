"""WhatsApp reply formatting: buttons, list and numbered options, and reading taps and numbers."""

from src.services.whatsapp import whatsapp_format as fmt


class TestSplitOptions:
    def test_options_block_is_taken_out_of_the_text(self):
        text, options = fmt.split_options("What next?\n<options>My Account|New Order|Support</options>")
        assert text == "What next?"
        assert options == ["My Account", "New Order", "Support"]

    def test_one_option_per_line_with_numbers_or_bullets(self):
        _, options = fmt.split_options("Pick:\n<options>\n1. Sign Up\n2) Sign In\n- Support\n</options>")
        assert options == ["Sign Up", "Sign In", "Support"]

    def test_duplicates_and_empties_are_dropped_and_the_last_block_wins(self):
        text, options = fmt.split_options("<options>Old</options>Hi<OPTIONS>Yes| yes |No||</OPTIONS>")
        assert text == "Hi"
        assert options == ["Yes", "No"]

    def test_reply_without_options(self):
        assert fmt.split_options("Just text") == ("Just text", [])


class TestPlanReply:
    def test_up_to_three_short_options_are_reply_buttons(self):
        messages, options = fmt.plan_reply("Order placed.<options>Track Order|Change Order|Cancel Order</options>")
        assert options == ["Track Order", "Change Order", "Cancel Order"]
        assert len(messages) == 1
        interactive = messages[0]["interactive"]
        assert interactive["type"] == "button"
        assert interactive["body"]["text"] == "Order placed."
        assert [b["reply"] for b in interactive["action"]["buttons"]] == [
            {"id": "opt_0", "title": "Track Order"},
            {"id": "opt_1", "title": "Change Order"},
            {"id": "opt_2", "title": "Cancel Order"},
        ]
        assert messages[0]["fallback"].endswith(fmt.NUMBER_HINT)

    def test_up_to_ten_options_are_a_list(self):
        menu = "My Account|New Order|Order History|Payments|Support|Report Issue"
        messages, options = fmt.plan_reply(f"Welcome back!<options>{menu}</options>")
        interactive = messages[0]["interactive"]
        assert interactive["type"] == "list"
        assert interactive["action"]["button"] == "Choose"
        assert [r["title"] for r in interactive["action"]["sections"][0]["rows"]] == menu.split("|")

    def test_long_option_titles_use_a_list_with_descriptions(self):
        long = "Report a damaged item or a missing delivery"
        messages, _ = fmt.plan_reply(f"Help<options>{long}|Other</options>")
        row = messages[0]["interactive"]["action"]["sections"][0]["rows"][0]
        assert messages[0]["interactive"]["type"] == "list"
        assert len(row["title"]) <= fmt.ROW_TITLE
        assert row["description"] == long

    def test_more_than_ten_options_are_a_numbered_list(self):
        many = "|".join(f"Option {n}" for n in range(1, 13))
        messages, options = fmt.plan_reply(f"Pick one<options>{many}</options>")
        assert len(options) == 12
        assert [m["type"] for m in messages] == ["text"]
        assert messages[0]["text"].startswith("Pick one\n\n1. Option 1\n2. Option 2")
        assert messages[0]["text"].endswith("(Reply with the number to select an option)")

    def test_body_too_long_for_buttons_goes_first_as_text(self):
        body = "Receipt line\n" * 120
        messages, _ = fmt.plan_reply(body + "<options>Rate order|Menu</options>")
        assert [m["type"] for m in messages] == ["text", "interactive"]
        assert messages[1]["interactive"]["body"]["text"] == fmt.CHOOSE_PROMPT

    def test_long_reply_without_options_is_split_under_the_limit(self):
        text = ("word " * 900 + "\n\n") * 3
        messages, options = fmt.plan_reply(text)
        assert options == []
        assert len(messages) > 1
        assert all(len(m["text"]) <= fmt.TEXT_LIMIT for m in messages)
        assert " ".join(m["text"] for m in messages).split() == text.split()


class TestChoices:
    OPTIONS = ["My Account", "New Order", "Order History"]

    def test_numbers_in_every_form_riders_type_them(self):
        for typed in ("2", " 2 ", "2.", "2)", "#2", "option 2", "Number 2", "٢", "۲", "2️⃣"):
            assert fmt.choice_index(typed, self.OPTIONS) == 1, typed

    def test_option_name(self):
        assert fmt.choice_index("new order!", self.OPTIONS) == 1

    def test_not_a_choice(self):
        assert fmt.choice_index("4", self.OPTIONS) is None
        assert fmt.choice_index("0", self.OPTIONS) is None
        assert fmt.choice_index("my order is late", self.OPTIONS) is None
        assert fmt.choice_index("2", []) is None

    def test_tapped_button_id(self):
        assert fmt.option_from_reply_id("opt_2", self.OPTIONS) == "Order History"
        assert fmt.option_from_reply_id("opt_9", self.OPTIONS) is None
        assert fmt.option_from_reply_id("something", self.OPTIONS) is None


class TestInboundText:
    def test_text(self):
        assert fmt.inbound_text({"type": "text", "text": {"body": "hi"}}) == ("hi", {"message_type": "text"})

    def test_button_and_list_replies_keep_their_id(self):
        text, meta = fmt.inbound_text(
            {"type": "interactive", "interactive": {"button_reply": {"id": "opt_1", "title": "New Order"}}}
        )
        assert (text, meta["reply_id"]) == ("New Order", "opt_1")
        text, meta = fmt.inbound_text(
            {"type": "interactive", "interactive": {"list_reply": {"id": "opt_4", "title": "Support"}}}
        )
        assert (text, meta["reply_id"]) == ("Support", "opt_4")

    def test_location_becomes_coordinates(self):
        text, meta = fmt.inbound_text(
            {"type": "location", "location": {"latitude": 23.81, "longitude": 90.41, "name": "Gulshan 1"}}
        )
        assert text == "[Shared location: latitude 23.81, longitude 90.41 (Gulshan 1)]"
        assert meta["location"] == {"latitude": 23.81, "longitude": 90.41}

    def test_photo_keeps_its_caption_and_says_the_image_is_not_readable(self):
        text, meta = fmt.inbound_text({"type": "image", "image": {"id": "media-1", "caption": "QR code"}})
        assert text.startswith("QR code\n[Photo received.")
        assert meta["media_id"] == "media-1"

    def test_unreadable_types(self):
        for message in ({"type": "audio", "audio": {}}, {"type": "sticker"}, {"type": "location", "location": {}}):
            assert fmt.inbound_text(message)[0] == ""
