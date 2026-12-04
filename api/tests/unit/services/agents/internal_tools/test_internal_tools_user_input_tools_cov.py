"""Unit tests for interactive user input form tools."""

import pytest

from src.services.agents.internal_tools import user_input_tools as mod


class TestHelpers:
    def test_slugify(self):
        assert mod._slugify("  Hello, World! ", "fb") == "hello_world"
        assert mod._slugify("!!!", "fb") == "fb"

    def test_normalize_option_string(self):
        assert mod._normalize_option("Very Good", 0) == {"label": "Very Good", "value": "very_good"}
        assert mod._normalize_option("???", 2) == {"label": "???", "value": "option_3"}

    def test_normalize_option_dict(self):
        assert mod._normalize_option({"label": " A ", "value": " a "}, 0) == {"label": "A", "value": "a"}
        assert mod._normalize_option({"value": "only"}, 0) == {"label": "only", "value": "only"}
        assert mod._normalize_option({"label": "Only"}, 0) == {"label": "Only", "value": "Only"}

    def test_normalize_option_invalid(self):
        with pytest.raises(ValueError, match="Option #2 must be a string or object"):
            mod._normalize_option(5, 1)
        with pytest.raises(ValueError, match="Option #1 must include a label and value"):
            mod._normalize_option({}, 0)

    def test_coerce_number(self):
        assert mod._coerce_number(None, "x") is None
        assert mod._coerce_number("", "x") is None
        assert mod._coerce_number(3, "x") == 3
        assert mod._coerce_number(2.5, "x") == 2.5
        assert mod._coerce_number("4", "x") == 4
        assert isinstance(mod._coerce_number("4.0", "x"), int)
        assert mod._coerce_number("1.5", "x") == 1.5

    def test_coerce_number_invalid(self):
        with pytest.raises(ValueError, match="x must be a number"):
            mod._coerce_number(True, "x")
        with pytest.raises(ValueError, match="max_length must be a number"):
            mod._coerce_number("abc", "max_length")


class TestNormalizeField:
    def test_not_a_dict(self):
        with pytest.raises(ValueError, match="Field #1 must be an object"):
            mod._normalize_field("nope", 0)

    def test_unsupported_type(self):
        with pytest.raises(ValueError, match="Field #2 has unsupported type 'slider'"):
            mod._normalize_field({"type": "slider", "label": "x"}, 1)

    def test_missing_label(self):
        with pytest.raises(ValueError, match="Field #1 is missing a label"):
            mod._normalize_field({"type": "text", "label": "  "}, 0)

    def test_text_field_with_optional_strings_alias_and_max_length(self):
        field = mod._normalize_field(
            {
                "type": "Short_Text",
                "label": "Your Name",
                "required": 1,
                "description": " desc ",
                "placeholder": "  ",
                "help_text": "help",
                "max_length": "50",
                "default_value": "Bob",
            },
            0,
        )
        assert field == {
            "id": "your_name",
            "type": "text",
            "label": "Your Name",
            "required": True,
            "description": "desc",
            "help_text": "help",
            "max_length": 50,
            "default_value": "Bob",
        }

    def test_textarea_without_max_length_and_explicit_id(self):
        field = mod._normalize_field({"type": "long_text", "label": "Notes", "id": " notes_id "}, 0)
        assert field == {"id": "notes_id", "type": "textarea", "label": "Notes", "required": False}

    def test_fallback_id_when_label_has_no_slug_chars(self):
        assert mod._normalize_field({"type": "boolean", "label": "???"}, 3)["id"] == "field_4"

    def test_option_fields(self):
        field = mod._normalize_field(
            {"type": "dropdown", "label": "Pick", "options": ["One", {"label": "Two", "value": "2"}]}, 0
        )
        assert field["type"] == "select"
        assert field["options"] == [{"label": "One", "value": "one"}, {"label": "Two", "value": "2"}]

    @pytest.mark.parametrize("options", [None, [], "a,b"])
    def test_option_fields_require_options(self, options):
        with pytest.raises(ValueError, match="Field 'pick' requires a non-empty options array"):
            mod._normalize_field({"type": "radio", "label": "Pick", "options": options}, 0)

    def test_number_field(self):
        field = mod._normalize_field({"type": "number", "label": "Age", "min": "0", "max": 120, "step": ""}, 0)
        assert field["min"] == 0
        assert field["max"] == 120
        assert "step" not in field

    def test_scale_defaults(self):
        field = mod._normalize_field({"type": "scale", "label": "Rate"}, 0)
        assert (field["min"], field["max"], field["step"]) == (1, 5, 1)
        assert "min_label" not in field
        assert "max_label" not in field

    def test_scale_custom_with_labels(self):
        field = mod._normalize_field(
            {
                "type": "scale",
                "label": "Rate",
                "min": 0,
                "max": "10",
                "step": 2,
                "min_label": " Bad ",
                "max_label": "Good",
            },
            0,
        )
        assert (field["min"], field["max"], field["step"]) == (0, 10, 2)
        assert field["min_label"] == "Bad"
        assert field["max_label"] == "Good"

    def test_scale_invalid_range(self):
        with pytest.raises(ValueError, match="Field 'rate' must have max greater than min"):
            mod._normalize_field({"type": "scale", "label": "Rate", "min": 5, "max": 5}, 0)

    def test_scale_invalid_step(self):
        with pytest.raises(ValueError, match="Field 'rate' must have a positive step"):
            mod._normalize_field({"type": "scale", "label": "Rate", "step": -1}, 0)

    def test_image_upload(self):
        field = mod._normalize_field({"type": "image_upload", "label": "Photo", "max_files": 0, "accept": ["x"]}, 0)
        assert field["max_files"] == 1
        assert field["accept"] == ["image/*"]

    def test_file_upload_accept_list(self):
        field = mod._normalize_field(
            {"type": "file_upload", "label": "Docs", "max_files": "3", "accept": [" .pdf ", "", ".docx"]}, 0
        )
        assert field["max_files"] == 3
        assert field["accept"] == [".pdf", ".docx"]

    def test_file_upload_without_accept(self):
        field = mod._normalize_field({"type": "file_upload", "label": "Docs"}, 0)
        assert field["max_files"] == 1
        assert "accept" not in field


class TestRequestUserInput:
    async def test_title_required(self):
        result = await mod.internal_request_user_input("  ", [{"type": "text", "label": "x"}])
        assert result == {"success": False, "error": "Form title is required."}

    @pytest.mark.parametrize("fields", [[], None, "x"])
    async def test_fields_required(self, fields):
        result = await mod.internal_request_user_input("T", fields)
        assert result == {"success": False, "error": "At least one form field is required."}

    async def test_too_many_fields(self):
        fields = [{"type": "text", "label": f"f{i}"} for i in range(13)]
        result = await mod.internal_request_user_input("T", fields)
        assert result == {"success": False, "error": "Forms are limited to 12 fields for usability."}

    async def test_invalid_field_error_is_returned(self):
        result = await mod.internal_request_user_input("T", [{"type": "text"}])
        assert result == {"success": False, "error": "Field #1 is missing a label."}

    async def test_duplicate_ids(self):
        fields = [{"type": "text", "label": "Name"}, {"type": "textarea", "label": "name"}]
        result = await mod.internal_request_user_input("T", fields)
        assert result == {"success": False, "error": "Duplicate field id 'name'."}

    async def test_success_with_generated_form_id(self):
        result = await mod.internal_request_user_input(
            " Survey ", [{"type": "true_false", "label": "Agree?"}], submit_label="  ", config={"x": 1}
        )
        assert result["success"] is True
        assert result["message"] == "Interactive form prepared for inline user input."
        form = result["form"]
        assert form["form_id"].startswith("form_")
        assert len(form["form_id"]) == len("form_") + 10
        assert form["title"] == "Survey"
        assert form["description"] == ""
        assert form["submit_label"] == "Continue"
        assert form["status"] == "pending"
        assert form["fields"] == [{"id": "agree", "type": "boolean", "label": "Agree?", "required": False}]

    async def test_success_with_explicit_values(self):
        result = await mod.internal_request_user_input(
            "Survey",
            [{"type": "text", "label": "Name"}],
            description=" Tell us ",
            submit_label="Send",
            form_id=" my_form ",
        )
        form = result["form"]
        assert form["form_id"] == "my_form"
        assert form["description"] == "Tell us"
        assert form["submit_label"] == "Send"
