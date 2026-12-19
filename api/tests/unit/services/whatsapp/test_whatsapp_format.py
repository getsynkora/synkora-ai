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


class TestLocationRequest:
    def test_request_location_sends_the_send_location_button(self):
        messages, options = fmt.plan_reply("Please share your location to unlock the scooter.<request_location/>")
        assert options == []
        assert len(messages) == 1
        assert messages[0]["type"] == "interactive"
        assert messages[0]["interactive"] == {
            "type": "location_request_message",
            "body": {"text": "Please share your location to unlock the scooter."},
            "action": {"name": "send_location"},
        }
        assert fmt.LOCATION_HINT in messages[0]["fallback"]
        assert "request_location" not in messages[0]["fallback"]

    def test_tag_spellings_are_all_understood(self):
        for tag in ("<request_location>", "<REQUEST_LOCATION />", "<request_location></request_location>"):
            messages, _ = fmt.plan_reply(f"Where are you?{tag}")
            assert messages[0]["interactive"]["type"] == "location_request_message"
            assert messages[0]["interactive"]["body"]["text"] == "Where are you?"

    def test_tag_alone_gets_a_default_prompt(self):
        messages, _ = fmt.plan_reply("<request_location/>")
        assert messages[0]["interactive"]["body"]["text"] == fmt.LOCATION_PROMPT

    def test_markdown_is_converted_in_the_location_prompt(self):
        messages, _ = fmt.plan_reply("Type the **code** and share your location.<request_location/>")
        assert messages[0]["interactive"]["body"]["text"] == "Type the *code* and share your location."

    def test_options_alongside_come_after_the_location_button(self):
        messages, options = fmt.plan_reply("Share your location.<request_location/><options>Cancel|Menu</options>")
        assert options == ["Cancel", "Menu"]
        assert [m["interactive"]["type"] for m in messages] == ["location_request_message", "button"]

    def test_long_text_goes_first_and_the_button_keeps_a_short_prompt(self):
        messages, _ = fmt.plan_reply("Line\n" * 400 + "<request_location/>")
        assert messages[-1]["interactive"]["body"]["text"] == fmt.LOCATION_PROMPT
        assert all(m["type"] == "text" for m in messages[:-1])

    def test_replies_without_the_tag_are_unchanged(self):
        messages, _ = fmt.plan_reply("Hello")
        assert messages == [{"type": "text", "text": "Hello"}]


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


class TestToWhatsapp:
    """Agents write Markdown; WhatsApp shows its own formatting, and raw symbols otherwise."""

    def test_markdown_bold_becomes_whatsapp_bold(self):
        # "**Vehicles**" showed on WhatsApp as a bold "*Vehicles*" with the asterisks visible.
        assert fmt.to_whatsapp("**Vehicles**\n- Find a vehicle") == "*Vehicles*\n- Find a vehicle"
        assert fmt.to_whatsapp("a __b__ c") == "a *b* c"

    def test_italic_strikethrough_and_bold_italic(self):
        assert fmt.to_whatsapp("a *quick* note") == "a _quick_ note"
        assert fmt.to_whatsapp("~~old~~ price") == "~old~ price"
        assert fmt.to_whatsapp("***both***") == "*_both_*"

    def test_headings_become_bold_lines(self):
        assert fmt.to_whatsapp("## Your **trips**\nText") == "*Your trips*\nText"

    def test_star_bullets_become_dash_bullets(self):
        assert fmt.to_whatsapp("* one\n  + two") == "- one\n  - two"

    def test_links_show_label_and_address(self):
        assert fmt.to_whatsapp("See [help](https://x.co/help).") == "See help (https://x.co/help)."
        assert fmt.to_whatsapp("[https://x.co](https://x.co)") == "https://x.co"
        assert fmt.to_whatsapp("![map](https://x.co/m.png)") == "https://x.co/m.png"

    def test_a_table_becomes_one_line_per_row(self):
        table = (
            "Fees:\n\n| Vehicle | Minimum | Per min |\n|---|---|---|\n| Scooter | 30 BDT | 2 BDT |\n| **Bike** | 20 | |"
        )
        assert fmt.to_whatsapp(table) == (
            "Fees:\n\n- *Scooter* — Minimum: 30 BDT, Per min: 2 BDT\n- *Bike* — Minimum: 20"
        )

    def test_horizontal_rules_are_dropped(self):
        assert fmt.to_whatsapp("One\n\n---\n\nTwo") == "One\n\nTwo"

    def test_code_is_left_alone(self):
        assert fmt.to_whatsapp("Run `a**b**` now") == "Run `a**b**` now"
        assert fmt.to_whatsapp("```python\nx = a**b**\n```") == "```\nx = a**b**\n```"

    def test_plain_text_and_lone_symbols_are_unchanged(self):
        text = "2 * 3 * 4 = 24, snake_case_name, and a price of 5*"
        assert fmt.to_whatsapp(text) == text
        assert fmt.to_whatsapp("Hey there! 👋") == "Hey there! 👋"

    def test_replies_are_converted_before_sending(self):
        messages, _ = fmt.plan_reply("**Wallet**: 120 BDT")
        assert messages == [{"type": "text", "text": "*Wallet*: 120 BDT"}]

    def test_option_bodies_are_converted_and_titles_are_plain(self):
        messages, options = fmt.plan_reply("Pick **one**:<options>**Trips**|`Wallet`</options>")
        assert options == ["Trips", "Wallet"]
        assert messages[0]["interactive"]["body"]["text"] == "Pick *one*:"


class TestCards:
    REPLY = (
        "Scooters near you:\n"
        "<cards>\n"
        '<card image="https://cdn.example.com/s1.jpg" button="Start AB12">**Scooter AB12**\n🔋 82% · 120 m</card>\n'
        '<card button="Start CD34">Scooter CD34\n🔋 64% · 300 m</card>\n'
        "</cards>\n"
        "<options>Menu</options>"
    )

    def test_each_card_is_one_message_with_its_picture_text_and_button(self):
        messages, options = fmt.plan_reply(self.REPLY)

        assert options == ["Start AB12", "Start CD34", "Menu"]
        assert messages[0] == {"type": "text", "text": "Scooters near you:"}
        first, second, menu = (m["interactive"] for m in messages[1:])
        assert first == {
            "type": "button",
            "header": {"type": "image", "image": {"link": "https://cdn.example.com/s1.jpg"}},
            "body": {"text": "*Scooter AB12*\n🔋 82% · 120 m"},
            "action": {"buttons": [{"type": "reply", "reply": {"id": "opt_0", "title": "Start AB12"}}]},
        }
        assert "header" not in second
        assert second["action"]["buttons"][0]["reply"] == {"id": "opt_1", "title": "Start CD34"}
        # The other options carry on after the cards, so a tap or a typed number means the same option
        assert menu["action"]["buttons"][0]["reply"] == {"id": "opt_2", "title": "Menu"}
        assert fmt.option_from_reply_id("opt_1", options) == "Start CD34"
        assert fmt.choice_index("2", options) == 1

    def test_a_refused_card_is_sent_as_numbered_text(self):
        messages, _ = fmt.plan_reply(self.REPLY)
        assert messages[2]["fallback"].startswith("Scooter CD34\n🔋 64% · 300 m\n\n2. Start CD34")
        assert messages[3]["fallback"].startswith(f"{fmt.CHOOSE_PROMPT}\n\n3. Menu")

    def test_only_https_pictures_are_passed_on(self):
        for link in ("http://cdn.example.com/a.jpg", "javascript:alert(1)", "https://cdn.example.com/a b.jpg", ""):
            messages, _ = fmt.plan_reply(f'<cards><card image="{link}" button="Pick">One</card></cards>')
            assert "header" not in messages[0]["interactive"]

    def test_a_card_without_a_button_stays_in_the_text(self):
        messages, options = fmt.plan_reply("Nearby:<cards><card>**Scooter AB12** is 20 m away</card></cards>")
        assert options == []
        assert messages == [{"type": "text", "text": "Nearby:\n\n*Scooter AB12* is 20 m away"}]

    def test_no_more_than_five_cards_and_no_repeated_buttons(self):
        cards = "".join(f'<card button="Start {n}">Scooter {n}</card>' for n in (1, 2, 2, 3, 4, 5, 6))
        messages, options = fmt.plan_reply(f"<cards>{cards}</cards>")
        assert options == ["Start 1", "Start 2", "Start 3", "Start 4", "Start 5"]
        assert [m["type"] for m in messages] == ["text"] + ["interactive"] * 5  # the left-out cards' text is kept

    def test_a_long_button_is_shortened_but_the_agent_gets_it_whole(self):
        messages, options = fmt.plan_reply('<cards><card button="Start the scooter AB12 now">One</card></cards>')
        title = messages[0]["interactive"]["action"]["buttons"][0]["reply"]["title"]
        assert len(title) <= fmt.BUTTON_TITLE
        assert options == ["Start the scooter AB12 now"]

    def test_with_a_location_request_the_cards_are_text(self):
        messages, options = fmt.plan_reply('Pick:<cards><card button="A">One</card></cards><request_location/>')
        assert options == []
        assert messages[-1]["interactive"]["type"] == "location_request_message"
        assert "One" in messages[-1]["interactive"]["body"]["text"]

    def test_replies_without_cards_are_unchanged(self):
        messages, options = fmt.plan_reply("Order placed.<options>Track Order|Cancel Order</options>")
        assert options == ["Track Order", "Cancel Order"]
        assert [b["reply"]["id"] for b in messages[0]["interactive"]["action"]["buttons"]] == ["opt_0", "opt_1"]
