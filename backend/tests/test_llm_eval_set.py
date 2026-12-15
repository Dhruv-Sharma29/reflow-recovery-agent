"""Replay the frozen eval set of model replies through the real parsers.

tests/fixtures/llm_eval_set.json is hand-written (no live model was used);
it pins how each kind of reply is handled so a parser change that starts
accepting a bad reply fails CI.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.reasoning.engine import _build_user_prompt, _parse_nim_response
from app.recommendation.engine import _parse_response
from tests.test_reasoning_fields import _classification, _event, _policy

EVAL_SET = json.loads(
    (Path(__file__).parent / "fixtures" / "llm_eval_set.json").read_text()
)


def _body(case: dict) -> dict:
    if "raw" in case:
        text = case["raw"]
    else:
        text = json.dumps(case["content"])
        if case.get("fenced"):
            text = f"```json\n{text}\n```"
    return {"choices": [{"message": {"content": text}}]}


@pytest.mark.parametrize("case", EVAL_SET["explainer"], ids=lambda c: c["name"])
def test_explainer_reply(case):
    policy = _policy()
    prompt = _build_user_prompt(_event(), _classification(), policy)
    result = _parse_nim_response(
        _body(case), policy, "m", classification=_classification(),
        user_prompt=prompt, allowed_actions={policy.action},
    )
    assert result.is_fallback is (case["expect"] == "fallback"), result.error
    assert result.policy_action_allowed == policy.automatic_recovery_allowed


@pytest.mark.parametrize("case", EVAL_SET["advisor"], ids=lambda c: c["name"])
def test_advisor_reply(case):
    if case["expect"] == "accept":
        assert _parse_response(_body(case), "m", 1).success is True
    else:
        with pytest.raises(ValueError):
            _parse_response(_body(case), "m", 1)
