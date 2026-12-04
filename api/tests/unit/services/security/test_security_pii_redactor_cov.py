"""Unit tests for PIIRedactor pass-through and response-only modes."""

from src.services.security.pii_redactor import PIIRedactionConfig, PIIRedactor

TEXT = "Contact jane.doe@example.com today"


def test_unknown_pattern_names_are_ignored():
    redactor = PIIRedactor(PIIRedactionConfig(redact_for_llm=True, patterns=["no_such_pattern", "email"]))
    assert redactor.redact(TEXT) == "Contact [EMAIL_1] today"
    assert redactor.restore("Reply to [EMAIL_1]") == "Reply to jane.doe@example.com"


def test_redact_is_a_no_op_unless_enabled_for_llm():
    redactor = PIIRedactor(PIIRedactionConfig(redact_for_response=True))
    assert redactor.redact(TEXT) == TEXT


def test_tool_results_pass_through_when_redaction_is_disabled():
    redactor = PIIRedactor(PIIRedactionConfig())
    assert redactor.redact_tool_result(TEXT) == TEXT
    assert redactor.restore("[EMAIL_1]") == "[EMAIL_1]"


def test_tool_results_are_tokenised_for_response_only_mode():
    redactor = PIIRedactor(PIIRedactionConfig(redact_for_response=True))
    assert redactor.redact_tool_result(TEXT) == "Contact [EMAIL_1] today"
    assert redactor.redact_tool_result(TEXT) == "Contact [EMAIL_1] today"


def test_response_only_streaming_never_restores_tokens():
    redactor = PIIRedactor(PIIRedactionConfig(redact_for_response=True))
    redactor.redact_tool_result(TEXT)
    assert redactor.restore_streaming("Reply to [EMAIL") == "Reply to [EMAIL"
    assert redactor.restore_streaming("_1] now") == "_1] now"
    assert redactor.restore_streaming("", flush=True) == ""
    assert redactor.restore_streaming("tail [EMAIL_1]", flush=True) == "tail [EMAIL_1]"
    assert redactor._stream_buffer == ""


def test_streaming_without_known_tokens_passes_through():
    redactor = PIIRedactor(PIIRedactionConfig(redact_for_llm=True))
    assert redactor.restore_streaming("nothing to restore [EMAIL_1") == "nothing to restore [EMAIL_1"
    assert redactor._stream_buffer == ""


def test_from_agent_metadata():
    assert PIIRedactionConfig.from_agent_metadata(None).any_enabled is False
    config = PIIRedactionConfig.from_agent_metadata({"pii_redaction": {"redact_for_llm": 1, "patterns": ["email"]}})
    assert (config.redact_for_llm, config.redact_for_response, config.patterns) == (True, False, ["email"])
