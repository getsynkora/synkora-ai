"""Where the cache marks go in an Anthropic request: after the unchanging part of the system prompt, and on the
last block of the conversation so each model call can reuse what the previous one stored."""

from src.services.agents.function_calling import _cached_system_blocks, _with_cache_mark_on_last_message

MARK = {"type": "ephemeral"}


def test_the_unchanging_part_of_the_system_prompt_is_its_own_cached_block():
    stable = "You are a support agent."
    blocks = _cached_system_blocks(stable + "\n\n# Retrieved context\nrefund policy…", stable)

    assert blocks == [
        {"type": "text", "text": stable, "cache_control": MARK},
        {"type": "text", "text": "\n\n# Retrieved context\nrefund policy…"},
    ]
    # Nothing is added, dropped or reordered: the model reads the same prompt
    assert "".join(b["text"] for b in blocks) == stable + "\n\n# Retrieved context\nrefund policy…"


def test_a_prompt_with_no_changing_part_is_one_cached_block():
    prompt = "You are a support agent."
    whole = [{"type": "text", "text": prompt, "cache_control": MARK}]
    assert _cached_system_blocks(prompt, prompt) == whole
    assert _cached_system_blocks(prompt, None) == whole
    assert _cached_system_blocks(prompt, "") == whole


def test_a_prefix_that_is_not_the_start_of_the_prompt_is_ignored():
    prompt = "Note: redact personal data.\n\nYou are a support agent."
    assert _cached_system_blocks(prompt, "You are a support agent.") == [
        {"type": "text", "text": prompt, "cache_control": MARK}
    ]


def test_the_mark_goes_on_a_plain_text_last_message():
    messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
        {"role": "user", "content": "trip?"},
    ]
    marked = _with_cache_mark_on_last_message(messages)

    assert marked[-1] == {"role": "user", "content": [{"type": "text", "text": "trip?", "cache_control": MARK}]}
    assert marked[:-1] == messages[:-1]
    assert messages[-1] == {"role": "user", "content": "trip?"}  # the caller's history is not touched


def test_inside_a_tool_loop_the_mark_goes_on_the_last_tool_result():
    results = [
        {"type": "tool_result", "tool_use_id": "a", "content": "trip 1"},
        {"type": "tool_result", "tool_use_id": "b", "content": "trip 2"},
    ]
    messages = [
        {"role": "user", "content": "my trips?"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "a", "name": "get_trip", "input": {}}]},
        {"role": "user", "content": results},
    ]
    marked = _with_cache_mark_on_last_message(messages)

    assert marked[-1]["content"][0] == results[0]
    assert marked[-1]["content"][1] == {**results[1], "cache_control": MARK}
    assert "cache_control" not in results[1]


def test_a_last_block_that_cannot_be_marked_leaves_the_request_as_it_is():
    for content in ("", [], [{"type": "text", "text": ""}], [{"type": "thinking", "thinking": "…"}], ["plain"]):
        messages = [{"role": "user", "content": content}]
        assert _with_cache_mark_on_last_message(messages) is messages
    assert _with_cache_mark_on_last_message([]) == []
