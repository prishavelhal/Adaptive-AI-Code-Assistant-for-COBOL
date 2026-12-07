"""Tests for our style profile and prompts adapting to the profile

NONE OF THESE CALL THE MODEL! Whether Granite actually follows
the instructions is going to be done with evaluation, not unit tests.
"""

import pytest
from fastapi.testclient import TestClient

from coboltutor_backend.main import app, get_llm
from coboltutor_backend.prompts import (
    STYLE_DIMENSIONS,
    SYSTEM_PROMPT,
    build_style_instructions,
    build_system_prompt,
)
from coboltutor_backend.schemas import StyleProfile

ALL_LOW = StyleProfile(
    learning_style=1, self_efficacy=1, risk_attitude=1, motivations=1, information_processing=1
)
ALL_HIGH = StyleProfile(
    learning_style=5, self_efficacy=5, risk_attitude=5, motivations=5, information_processing=5
)


# --- Test prompt adaptation to style profiles ---------------------------------


def test_missing_profile_uses_base_prompt() -> None:
    assert build_system_prompt(None) == SYSTEM_PROMPT


def test_neutral_profile_uses_base_prompt() -> None:
    assert build_system_prompt(StyleProfile()) == SYSTEM_PROMPT


def test_opposite_profiles_build_different_prompts() -> None:
    low = build_system_prompt(ALL_LOW)
    high = build_system_prompt(ALL_HIGH)
    for dim in STYLE_DIMENSIONS:
        assert dim.low.guidance in low and dim.low.guidance not in high
        assert dim.high.guidance in high and dim.high.guidance not in low


@pytest.mark.parametrize(
    ("value", "strength"), [(1, "strongly"), (2, "somewhat"), (4, "somewhat"), (5, "strongly")]
)
def test_slider_value_sets_strength(value: int, strength: str) -> None:
    text = build_style_instructions(StyleProfile(information_processing=value))
    assert f"Information processing style: {strength} " in text


def test_only_non_neutral_sliders_are_included() -> None:
    text = build_style_instructions(StyleProfile(learning_style=2))
    assert "Learning style" in text
    assert "Motivations" not in text


# --- the profile arrives through the API -------------------------------


class RecordingLLM:
    """Fake model: remembers what it was sent and answers "ok"."""

    def __init__(self) -> None:
        self.received: list[dict[str, str]] = []

    async def stream_chat(self, messages: list[dict[str, str]]):  # type: ignore[no-untyped-def]
        self.received = messages
        yield "ok"

    async def check_health(self) -> bool:
        return True


@pytest.fixture
def client():  # type: ignore[no-untyped-def]
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_profile_reaches_the_model(client: TestClient) -> None:
    llm = RecordingLLM()
    app.dependency_overrides[get_llm] = lambda: llm
    res = client.post(
        "/api/chat",
        json={"messages": [{"role": "user", "content": "hi"}], "profile": {"learning_style": 1}},
    )
    assert res.status_code == 200
    assert STYLE_DIMENSIONS[0].low.guidance in llm.received[0]["content"]


@pytest.mark.parametrize("bad_value", [0, 6, "high"])
def test_invalid_profile_value_returns_422(client: TestClient, bad_value: object) -> None:
    app.dependency_overrides[get_llm] = RecordingLLM
    res = client.post(
        "/api/chat",
        json={
            "messages": [{"role": "user", "content": "hi"}],
            "profile": {"self_efficacy": bad_value},
        },
    )
    assert res.status_code == 422
