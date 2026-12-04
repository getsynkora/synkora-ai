"""Coverage tests for GhostwriterAgent prompt/style helpers."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.agent import Agent
from src.models.writing_style_profile import WritingStyleProfile
from src.services.agents.config import AgentConfig, ModelConfig
from src.services.agents.implementations.ghostwriter_agent import GhostwriterAgent


@pytest.fixture
def agent():
    agent_model = MagicMock(spec=Agent)
    agent_model.id = "agent-id"
    agent_model.tenant_id = "tenant-id"
    agent_model.knowledge_bases = []
    config = AgentConfig(
        name="Ghostwriter",
        description="Ghostwriter Agent",
        llm_config=ModelConfig(provider="google", model_name="gemini-pro", api_key="test-key"),
    )
    with (
        patch("src.services.agents.implementations.ghostwriter_agent.RAGService"),
        patch("src.services.agents.implementations.ghostwriter_agent.WritingStyleAnalyzer"),
    ):
        instance = GhostwriterAgent(
            config=config,
            agent_model=agent_model,
            db_session=AsyncMock(spec=AsyncSession),
            google_client=MagicMock(),
        )
    instance.llm_client = AsyncMock()
    instance.llm_client.generate_content = AsyncMock(return_value="  Drafted text  ")
    instance.rag_service.augment_prompt_with_context = AsyncMock()
    return instance


def _profile(**overrides) -> MagicMock:
    profile = MagicMock(spec=WritingStyleProfile)
    profile.tone_characteristics = overrides.get("tone", {})
    profile.vocabulary_patterns = overrides.get("vocab", {})
    profile.sentence_metrics = overrides.get("sentence", {})
    profile.communication_patterns = overrides.get("comm", {})
    return profile


async def test_retrieve_context_without_knowledge_bases_skips_rag(agent):
    result = await agent._retrieve_context("Roadmap", "a@example.com")

    assert result == {"context": "", "sources": [], "num_sources": 0}
    agent.rag_service.augment_prompt_with_context.assert_not_awaited()


async def test_generate_draft_includes_additional_context_and_purpose(agent):
    draft = await agent._generate_draft(
        person_identifier="a@example.com",
        style_profile=_profile(),
        topic="Q3 plan",
        content_type="email",
        purpose="persuade the board",
        additional_context="Budget is frozen",
        retrieved_context="",
        tone_adjustment=None,
        temperature=0.4,
        max_tokens=321,
    )

    assert draft == "Drafted text"
    kwargs = agent.llm_client.generate_content.await_args.kwargs
    assert kwargs["temperature"] == 0.4
    assert kwargs["max_tokens"] == 321
    prompt = kwargs["prompt"]
    assert "ADDITIONAL CONTEXT:\nBudget is frozen" in prompt
    assert "PURPOSE: persuade the board" in prompt
    assert "TOPIC: Q3 plan" in prompt
    assert "RELEVANT CONTEXT:" not in prompt


def test_build_style_instructions_lists_bullets_greetings_and_closings(agent):
    profile = _profile(
        vocab={
            "common_phrases": ["p1", "p2", "p3", "p4", "p5", "p6"],
            "greeting_patterns": ["Hi team", "Hello all", "Hey"],
            "closing_patterns": ["Cheers", "Best", "Thanks"],
        },
        sentence={"avg_sentence_length": 12, "paragraph_style": "short", "bullet_point_usage": 0.5},
        comm={"opening_style": "warm", "closing_style": "formal"},
    )

    lines = agent._build_style_instructions(profile, None).split("\n")

    assert "- Common phrases: p1, p2, p3, p4, p5" in lines
    assert "- Sentence length: Average 12 words, short paragraphs" in lines
    assert "- Frequently uses bullet points and lists" in lines
    assert "- Opening style: warm" in lines
    assert "- Closing style: formal" in lines
    assert "- Typical greetings: Hi team, Hello all" in lines
    assert "- Typical closings: Cheers, Best" in lines


def test_describe_tone_more_formal_raises_formal_and_professional(agent):
    tone = {"formal_score": 0.5, "professional_score": 0.6, "friendly_score": 0.1, "enthusiasm_level": 0.1}

    assert agent._describe_tone(tone, None) == "balanced"
    assert agent._describe_tone(tone, "more_formal") == "formal, professional"


def test_describe_tone_more_casual_lowers_formal_and_raises_friendly(agent):
    tone = {"formal_score": 0.5, "professional_score": 0.1, "friendly_score": 0.5, "enthusiasm_level": 0.9}

    assert agent._describe_tone(tone, "more_casual") == "casual, friendly, enthusiastic"
    assert agent._describe_tone(tone, None) == "enthusiastic"
