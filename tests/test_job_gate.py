import json

import pytest

from apply_worker import FakeAI
from jobpilot.job_gate import GateEscalation, review


class PromptSensitiveAI(FakeAI):
    """Replay the legacy reply until the system message carries the required rules."""

    def __init__(self, *rules, legacy, corrected):
        super().__init__(**corrected)
        self.rules = rules
        self.legacy_response = FakeAI(**legacy).response

    def complete(self, messages):
        corrected_response = super().complete(messages)
        if all(rule in messages[0]["content"] for rule in self.rules):
            return corrected_response
        return self.legacy_response


def test_review_uses_lowest_eligible_tier_for_parallel_roles():
    jd = "Maintain internal tools. 2 years for Analyst, 4 years for Senior."
    provider = PromptSensitiveAI(
        "并列职级、二选一资格或范围式要求合为一条硬约束",
        "采用候选人可满足的最低档",
        "X or equivalent",
        "1–3 years",
        "在该条 evidence 中写明采用哪一档",
        legacy=dict(score=62, constraints=[
            dict(name="Analyst 年限", status="satisfied", evidence="2 years for Analyst"),
            dict(name="Senior 年限", status="unsatisfied", evidence="4 years for Senior"),
        ]),
        corrected=dict(score=78, constraints=[
            dict(name="相关经验年限", status="satisfied",
                 evidence="2 years for Analyst, 4 years for Senior。采用 Analyst 档，候选人维护内网工具两年。"),
        ]),
    )

    result = review({"title": "Analyst Programmer / Senior Analyst Programmer"}, jd, [],
                    resume_text="维护内网工具两年。", provider=provider)

    assert result.score >= 70
    assert result.escalation is None
    constraint, = result.constraints
    assert constraint.status == "satisfied"
    assert "2 years for Analyst, 4 years for Senior" in constraint.evidence
    assert "采用 Analyst 档" in constraint.evidence


def test_review_limits_language_constraint_to_explicit_jd_text():
    language_requirement = "proficiency in spoken and written English and Chinese"
    provider = PromptSensitiveAI(
        "硬约束只来自 JD 原文明确写出的强制要求",
        "不得根据岗位类型、公司所在地区或行业惯例推断语言、执照、签证或年限等要求",
        "按 JD 写出的语言和熟练度判断",
        "每条硬约束的 evidence 必须引用对应的 JD 原文短语",
        legacy=dict(score=42, constraints=[
            dict(name="粤语及繁体中文", status="unsatisfied", evidence="只记录了普通话和简体中文"),
        ]),
        corrected=dict(score=80, constraints=[
            dict(name="中英文听说读写", status="satisfied",
                 evidence=f"{language_requirement}。日常用中英文沟通并撰写报告。"),
        ]),
    )

    result = review({"title": "Operations Analyst", "company": "Example HK"},
                    f"Write operations reports. Requirements: {language_requirement}.", [],
                    resume_text="日常用英语和普通话沟通，用英文和简体中文撰写运营报告。", provider=provider)

    assert result.score >= 70
    assert result.escalation is None
    constraint, = result.constraints
    assert constraint.status == "satisfied"
    assert language_requirement in constraint.evidence


def test_review_scores_duties_without_escalating_when_jd_has_no_requirements():
    jd = "Prepare weekly sales reports and automate spreadsheet imports."
    provider = PromptSensitiveAI(
        "若 JD 没有明确资格要求，constraints 返回空数组",
        "只按 JD 职责与候选人经历的相关性评分",
        "不得因缺少明确资格要求而升级",
        legacy=dict(score=60, escalation="JD 没有明确资格要求，无法给出结论"),
        corrected=dict(score=82, evidence=["曾编制每周销售报告并自动化表格导入。"]),
    )

    result = review({"title": "Reporting Analyst"}, jd, [],
                    resume_text="曾编制每周销售报告并自动化表格导入。", provider=provider)

    assert result.escalation is None
    assert result.constraints == []
    assert result.score >= 70


def test_review_keeps_behavioral_requirements_in_gaps_and_advice():
    jd = "Automate reports. Must communicate clearly, show initiative, work independently and manage time."
    gap = "资料未举例说明沟通、主动性、独立工作和时间管理"
    advice = "补充主动协调同事并按时交付的实例"
    provider = PromptSensitiveAI(
        "行为与软素质缺口仅写入 gaps 和 advice",
        "即使 JD 使用强制措辞，也不得列入 constraints 或触发 escalation",
        "escalation 仅用于证据不足、无法判断的资格性硬约束",
        "不要编造事实或把资料未提及视为未满足",
        legacy=dict(score=86, escalation=gap),
        corrected=dict(score=86, gaps=[gap], advice=[advice]),
    )

    result = review({"title": "Reporting Analyst"}, jd, [],
                    resume_text="曾自动化每周报表。", provider=provider)

    assert result.score == 86
    assert result.constraints == [] and result.escalation is None
    assert result.gaps == [gap] and result.advice == [advice]


def test_review_uses_arbitrary_fact_labels_and_returns_structured_assessment():
    facts = [{"key": "skills", "title": "技能与经历",
              "rows": [{"label": "随手记", "value": "持有岗位要求的叉车执照"}]}]
    provider = FakeAI(constraints=[dict(name="叉车执照", status="satisfied", evidence="随手记")])

    result = review({"title": "仓库主管", "company": "某公司"}, "必须持有叉车执照", facts,
                    resume_text="负责仓库调度", provider=provider)

    assert len(provider.messages) == 1
    assert json.loads(provider.messages[0][-1]["content"]) == {
        "job": {"title": "仓库主管", "company": "某公司"}, "jd": "必须持有叉车执照",
        "jd_truncated": False, "facts": facts, "resume_text": "负责仓库调度", "resume_truncated": False,
    }
    assert result.score == 85 and result.escalation is None
    assert [(item.name, item.status, item.evidence) for item in result.constraints] == [
        ("叉车执照", "satisfied", "随手记")]


def test_review_truncates_jd_and_resume_at_12000_characters_and_marks_assessment():
    provider = FakeAI()
    jd = "職" * 12_000 + "extra"
    resume = "歷" * 12_000 + "extra"

    result = review({"title": "岗位", "company": "雇主"}, jd, [], resume_text=resume, provider=provider)

    payload = json.loads(provider.messages[0][-1]["content"])
    assert payload["jd"] == "職" * 12_000
    assert payload["jd_truncated"] is result.jd_truncated is True
    assert payload["resume_text"] == "歷" * 12_000
    assert payload["resume_truncated"] is result.resume_truncated is True


def test_review_accepts_valid_model_output_on_retry():
    class CorrectingAI(FakeAI):
        def complete(self, messages):
            valid = super().complete(messages)
            return "{" if len(self.messages) == 1 else valid

    provider = CorrectingAI(score=90)

    result = review({}, "JD", [], resume_text="工作经历", provider=provider)

    assert result.score == 90 and result.escalation is None
    first, second = provider.messages
    assert first[-1] == second[-1]
    assert "模型回复不是有效的 JSON" in second[0]["content"]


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
    with pytest.raises(GateEscalation, match="重试一次后仍失败"):
        review({}, "JD", [], resume_text="工作经历", provider=provider)


@pytest.mark.parametrize("fields", [
    {"score": True}, {"score": "85"}, {"score": 101}, {"score": -1}, {"score": float("nan")},
    {"constraints": {}}, {"constraints": [{"name": "资格", "status": "unknown", "evidence": "未知"}]},
    {"constraints": [{"name": "资格", "status": "satisfied", "evidence": []}]},
    {"constraints": [{"name": "资格", "status": "satisfied"}]},
    {"gaps": [42]}, {"evidence": "原文"}, {"advice": None}, {"escalation": False},
])
def test_review_rejects_wrong_types_status_and_score_range(fields):
    with pytest.raises(GateEscalation, match="重试一次后仍失败"):
        review({}, "JD", [], resume_text="工作经历", provider=FakeAI(**fields))
