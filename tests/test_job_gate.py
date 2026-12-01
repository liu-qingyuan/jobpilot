import json

import pytest

from apply_worker import FakeAI
from jobpilot.job_gate import review


def test_review_uses_arbitrary_fact_labels_and_returns_structured_assessment():
    facts = [{"key": "skills", "title": "技能与经历",
              "rows": [{"label": "随手记", "value": "持有岗位要求的叉车执照"}]}]
    provider = FakeAI(constraints=[dict(name="叉车执照", status="satisfied", evidence="随手记")])

    result = review({"title": "仓库主管", "company": "某公司"}, "必须持有叉车执照", facts, provider=provider)

    assert len(provider.messages) == 1
    assert json.loads(provider.messages[0][-1]["content"]) == {
        "job": {"title": "仓库主管", "company": "某公司"}, "jd": "必须持有叉车执照",
        "jd_truncated": False, "facts": facts,
    }
    assert result.score == 85 and result.escalation is None
    assert [(item.name, item.status, item.evidence) for item in result.constraints] == [
        ("叉车执照", "satisfied", "随手记")]


def test_review_truncates_jd_at_12000_characters_and_marks_assessment():
    provider = FakeAI()
    jd = "職" * 12_000 + "extra"

    result = review({"title": "岗位", "company": "雇主"}, jd, [], provider=provider)

    payload = json.loads(provider.messages[0][-1]["content"])
    assert payload["jd"] == "職" * 12_000
    assert payload["jd_truncated"] is result.jd_truncated is True


@pytest.mark.parametrize("raw", [
    "{",
    "[]",
    '{"score":80}',
    '{"score":80,"score":90,"constraints":[],"gaps":[],"evidence":[],"advice":[],"escalation":null}',
    None,
])
def test_review_rejects_invalid_json_or_incomplete_fields(raw):
    provider = FakeAI()
    provider.response = raw
    with pytest.raises(ValueError, match="评审"):
        review({}, "JD", [], provider=provider)


@pytest.mark.parametrize("fields", [
    {"score": True}, {"score": "85"}, {"score": 101}, {"score": -1}, {"score": float("nan")},
    {"constraints": {}}, {"constraints": [{"name": "资格", "status": "unknown", "evidence": "未知"}]},
    {"constraints": [{"name": "资格", "status": "satisfied", "evidence": []}]},
    {"constraints": [{"name": "资格", "status": "satisfied"}]},
    {"gaps": [42]}, {"evidence": "原文"}, {"advice": None}, {"escalation": False},
])
def test_review_rejects_wrong_types_status_and_score_range(fields):
    with pytest.raises(ValueError, match="评审"):
        review({}, "JD", [], provider=FakeAI(**fields))
