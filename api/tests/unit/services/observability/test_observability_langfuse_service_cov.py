"""Unit tests for src/services/observability/langfuse_service.py."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.services.observability import langfuse_service as lf_mod
from src.services.observability.langfuse_service import LangfuseService

AGENT_CONFIG = {"langfuse_host": "https://lf.example", "langfuse_public_key": "pk", "langfuse_secret_key": "sk"}


@pytest.fixture
def fake_settings(monkeypatch):
    settings = SimpleNamespace(
        is_configured=True,
        langfuse_enabled=True,
        langfuse_public_key="global-pk",
        langfuse_secret_key="global-sk",
        langfuse_host="https://global.lf",
        langfuse_sample_rate=1.0,
    )
    monkeypatch.setattr(lf_mod, "settings", settings)
    return settings


@pytest.fixture
def langfuse_cls(monkeypatch):
    cls = MagicMock(name="Langfuse")
    monkeypatch.setattr(lf_mod, "Langfuse", cls)
    return cls


@pytest.fixture
def redaction(monkeypatch):
    monkeypatch.setattr(lf_mod, "redact", lambda text: f"R[{text}]")
    monkeypatch.setattr(lf_mod, "redact_messages", lambda msgs: ["redacted-messages", len(msgs)])


def _global_instance(client=None):
    """A non-singleton instance behaving like the global one (not agent specific)."""
    instance = object.__new__(LangfuseService)
    instance._initialized = True
    instance._is_agent_specific = False
    instance._client = client
    return instance


@pytest.fixture
def service(fake_settings, redaction):
    return _global_instance(MagicMock(name="client"))


def test_for_agent_with_credentials_builds_dedicated_client(langfuse_cls):
    instance = LangfuseService.for_agent(AGENT_CONFIG)
    assert instance is not lf_mod.langfuse_service
    assert instance._is_agent_specific is True
    assert instance._client is langfuse_cls.return_value
    assert instance.is_enabled is True
    langfuse_cls.assert_called_once_with(public_key="pk", secret_key="sk", host="https://lf.example")


def test_for_agent_client_failure_leaves_instance_disabled(langfuse_cls):
    langfuse_cls.side_effect = RuntimeError("bad credentials")
    instance = LangfuseService.for_agent(AGENT_CONFIG)
    assert instance._client is None
    assert instance.is_enabled is False
    assert instance.should_trace() is False


def test_for_agent_without_full_credentials_returns_singleton(langfuse_cls):
    assert LangfuseService.for_agent(None) is lf_mod.langfuse_service
    assert LangfuseService.for_agent({"langfuse_host": "https://lf.example"}) is lf_mod.langfuse_service
    langfuse_cls.assert_not_called()


def test_setup_client_when_configured(fake_settings, langfuse_cls):
    instance = _global_instance()
    instance._setup_client()
    assert instance._client is langfuse_cls.return_value
    langfuse_cls.assert_called_once_with(public_key="global-pk", secret_key="global-sk", host="https://global.lf")


def test_setup_client_handles_init_failure_and_unconfigured(fake_settings, langfuse_cls):
    langfuse_cls.side_effect = RuntimeError("boom")
    instance = _global_instance(client="stale")
    instance._setup_client()
    assert instance._client is None

    fake_settings.is_configured = False
    instance._client = "stale"
    instance._setup_client()
    assert instance._client is None
    assert langfuse_cls.call_count == 1


def test_is_enabled_requires_setting_and_client(fake_settings):
    assert _global_instance(MagicMock()).is_enabled is True
    assert _global_instance(None).is_enabled is False
    fake_settings.langfuse_enabled = False
    assert _global_instance(MagicMock()).is_enabled is False


def test_should_trace_respects_agent_flags_and_sampling(service, fake_settings, monkeypatch):
    monkeypatch.setattr(lf_mod.random, "random", lambda: 0.5)
    assert service.should_trace() is True
    assert service.should_trace({"langfuse_enabled": False}) is False
    assert service.should_trace({"sample_rate": 0.4}) is False
    assert service.should_trace({"sample_rate": 0.6}) is True
    assert service.should_trace({"langfuse_enabled": True}) is True
    fake_settings.langfuse_sample_rate = 0.1
    assert service.should_trace() is False


def test_create_trace_returns_id_and_handles_errors(service):
    service._client.trace.return_value = SimpleNamespace(id="trace-1")
    assert service.create_trace("chat", user_id="u", session_id="s") == "trace-1"
    service._client.trace.assert_called_once_with(name="chat", user_id="u", session_id="s", metadata={})

    service._client.trace.side_effect = RuntimeError("api down")
    assert service.create_trace("chat", metadata={"a": 1}) is None


def test_update_trace_forwards_and_swallows_errors(service):
    service.update_trace("trace-1", output="done", metadata={"k": "v"})
    service._client.trace.assert_called_once_with(id="trace-1", output="done", metadata={"k": "v"})
    service._client.trace.side_effect = RuntimeError("api down")
    service.update_trace("trace-1")
    assert service._client.trace.call_count == 2


def test_create_generation_redacts_string_payloads(service):
    service._client.generation.return_value = SimpleNamespace(id="gen-1")
    result = service.create_generation(
        "llm", "gpt", "my prompt", output_data="my answer", usage={"input": 1}, trace_id="t", parent_observation_id="p"
    )
    assert result == "gen-1"
    service._client.generation.assert_called_once_with(
        name="llm",
        model="gpt",
        input="R[my prompt]",
        output="R[my answer]",
        metadata={},
        usage={"input": 1},
        trace_id="t",
        parent_observation_id="p",
    )


def test_create_generation_redacts_dict_payloads_and_handles_errors(service):
    service._client.generation.return_value = SimpleNamespace(id="gen-2")
    service.create_generation(
        "llm",
        "gpt",
        {"system": "sys", "messages": [{"role": "user"}], "temperature": 0.2},
        output_data={"text": "out", "tokens": 3},
        metadata={"m": 1},
    )
    kwargs = service._client.generation.call_args.kwargs
    assert kwargs["input"] == {"system": "R[sys]", "messages": ["redacted-messages", 1], "temperature": 0.2}
    assert kwargs["output"] == {"text": "R[out]", "tokens": 3}
    assert kwargs["metadata"] == {"m": 1}

    service._client.generation.side_effect = RuntimeError("api down")
    assert service.create_generation("llm", "gpt", "x") is None


def test_update_generation_redacts_output(service):
    service.update_generation("gen-1", output_data="secret", usage={"output": 2}, metadata={"a": 1})
    service._client.generation.assert_called_with(
        id="gen-1", output="R[secret]", usage={"output": 2}, metadata={"a": 1}
    )
    service.update_generation("gen-1", output_data={"text": "secret", "n": 1})
    assert service._client.generation.call_args.kwargs["output"] == {"text": "R[secret]", "n": 1}

    service._client.generation.side_effect = RuntimeError("api down")
    service.update_generation("gen-1")
    assert service._client.generation.call_count == 3


def test_create_span_and_score_generation(service):
    service.create_span("tool", input_data={"q": 1}, output_data="res", trace_id="t", parent_observation_id="p")
    service._client.span.assert_called_once_with(
        name="tool", input={"q": 1}, output="res", metadata={}, trace_id="t", parent_observation_id="p"
    )
    service.score_generation("t", "user_feedback", 1.0, comment="great")
    service._client.score.assert_called_once_with(trace_id="t", name="user_feedback", value=1.0, comment="great")

    service._client.span.side_effect = RuntimeError("x")
    service._client.score.side_effect = RuntimeError("x")
    service.create_span("tool")
    service.score_generation("t", "quality", 0.5)
    assert service._client.span.call_count == 2
    assert service._client.score.call_count == 2


def test_disabled_service_is_a_noop(fake_settings):
    client = MagicMock()
    fake_settings.langfuse_enabled = False
    service = _global_instance(client)

    assert service.should_trace() is False
    assert service.create_trace("n") is None
    assert service.create_generation("n", "m", "i") is None
    service.update_trace("t")
    service.update_generation("g")
    service.create_span("s")
    service.score_generation("t", "n", 1.0)

    client.trace.assert_not_called()
    client.generation.assert_not_called()
    client.span.assert_not_called()
    client.score.assert_not_called()


def test_flush_and_shutdown(service):
    service.flush()
    service.shutdown()
    assert service._client.flush.call_count == 2

    service._client.flush.side_effect = RuntimeError("network")
    service.flush()
    service.shutdown()
    assert service._client.flush.call_count == 4

    no_client = _global_instance(None)
    no_client.flush()
    no_client.shutdown()
    assert no_client._client is None


def test_get_trace_url(fake_settings):
    assert LangfuseService.get_trace_url("abc") == "https://global.lf/trace/abc"
