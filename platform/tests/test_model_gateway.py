"""Guardrail: the mock gateway (used whenever no API key is configured) must
still return schema-valid, typed responses — the pipeline should never
silently pass through free-form text. Also covers complete_structured's
fail-closed contract for a real (non-mock) provider whose call itself fails
— not just one that returns invalid JSON."""

import pytest
from pydantic import BaseModel

from reo_common.model_gateway import GatewayError, ModelGateway, MockModelGateway, RawCallResult


class _Finding(BaseModel):
    finding: str
    severity: str
    confidence: float


class _AgentEnvelope(BaseModel):
    status: str
    findings: list[_Finding]
    pii_detected: bool


def test_mock_gateway_returns_schema_valid_envelope():
    gateway = MockModelGateway()
    result, record = gateway.complete_structured(
        agent="test-agent",
        tenant_id="tenant-1",
        correlation_id="cyc-1",
        system_prompt="You are a test agent.",
        user_content="Evaluate the situation.",
        response_model=_AgentEnvelope,
    )
    assert isinstance(result, _AgentEnvelope)
    assert record.schema_valid is True
    assert record.provider == "mock"


class _ExplodingGateway(ModelGateway):
    """A gateway whose _raw_call always raises a plain provider-level
    exception — standing in for what an unhandled openai.APIStatusError
    (billing/rate-limit/auth/network) actually looks like from
    complete_structured's point of view: some exception type that is not
    ValidationError/JSONDecodeError/ValueError."""

    provider_name = "exploding"

    def __init__(self):
        self.calls = 0

    def _raw_call(self, **kwargs) -> RawCallResult:
        self.calls += 1
        raise RuntimeError("simulated provider failure (e.g. HTTP 402/429/5xx)")


def test_provider_level_failure_fails_closed_not_uncaught():
    """Regression test: a raw provider-call exception (not a schema/parsing
    failure) must surface as GatewayError, the same as a schema-invalid
    response does — never escape complete_structured uncaught. Before this
    fix, a real OpenRouter 402 (insufficient credits) propagated straight
    through as openai.APIStatusError, which agent/worker.py's per-agent
    `except GatewayError` never catches — crashing the entire decision's
    agent pass before Decision.reasoning was ever committed, which is
    exactly why Operator Explanation/Agent Findings stayed empty."""
    gateway = _ExplodingGateway()
    with pytest.raises(GatewayError):
        gateway.complete_structured(
            agent="test-agent",
            tenant_id="tenant-1",
            correlation_id="cyc-1",
            system_prompt="You are a test agent.",
            user_content="Evaluate the situation.",
            response_model=_AgentEnvelope,
        )
    # retries once (2 attempts total) before failing closed, same as a
    # schema-invalid response would.
    assert gateway.calls == 2


def test_gemini_gateway_initialization(monkeypatch):
    from reo_common.model_gateway import GeminiModelGateway
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    gateway = GeminiModelGateway()
    assert gateway.provider_name == "gemini"
    assert gateway.model_name == "gemini-2.5-flash"
    assert "generativelanguage.googleapis.com" in str(gateway._client.base_url)
    assert gateway._client.api_key == "test-gemini-key"


def test_gemini_gateway_google_api_key_fallback(monkeypatch):
    from reo_common.model_gateway import GeminiModelGateway
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "test-google-key")
    gateway = GeminiModelGateway()
    assert gateway.provider_name == "gemini"
    assert gateway._client.api_key == "test-google-key"


def test_get_model_gateway_gemini_selection(monkeypatch):
    from reo_common.config import get_settings
    from reo_common.model_gateway import get_model_gateway, GeminiModelGateway, MockModelGateway

    settings = get_settings()
    monkeypatch.setattr(settings, "model_provider", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")

    gateway = get_model_gateway()
    assert isinstance(gateway, GeminiModelGateway)
    assert gateway.provider_name == "gemini"

    # When no key is available, should log a warning and fall back to MockModelGateway
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setattr(settings, "gemini_api_key", None)
    fallback_gateway = get_model_gateway()
    assert isinstance(fallback_gateway, MockModelGateway)

