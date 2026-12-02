import json
from unittest.mock import Mock

import pytest

from jobpilot.job_answer import AnswerItem, answer
from jobpilot.jobsdb_apply import DeliveryStopped


JOB = {"title": "Engineer", "company": "Company"}
ITEMS = [
    AnswerItem("a", "Available location?", "radio", ["Hong Kong", "Singapore"]),
    AnswerItem("b", "Spoken languages?", "checkbox", ["Cantonese", "English"]),
]


def test_answer_sends_job_candidate_evidence_and_items_when_jd_is_absent():
    facts = [{"key": "experience", "rows": [{"label": "Spoken", "value": "English"}]}]
    resume = "Provided customer support in English."
    provider = Mock()
    provider.complete.return_value = '{"answers":{"a":"Hong Kong","b":["English"]}}'

    result = answer({**JOB, "extra": "Ad text"}, None, facts, ITEMS, resume_text=resume, provider=provider)

    assert result == {"a": "Hong Kong", "b": ["English"]}
    assert provider.complete.call_count == 1
    payload = json.loads(provider.complete.call_args.args[0][1]["content"])
    assert payload == {"job": JOB, "facts": facts, "resume_text": resume, "resume_truncated": False, "items": [
        {"id": "a", "label": "Available location?", "type": "radio", "options": ["Hong Kong", "Singapore"]},
        {"id": "b", "label": "Spoken languages?", "type": "checkbox", "options": ["Cantonese", "English"]},
    ]}


@pytest.mark.parametrize(("reply", "reason"), [
    ('{"answers":{"a":"Hong Kong"}}', "未知标识或缺少作答项"),
    ('{"answers":{"a":"Hong Kong","b":["English"],"c":"Yes"}}', "未知标识或缺少作答项"),
    ('{"answers":{"a":["Hong Kong"],"b":["English"]}}', "「Available location?」回答形式不符"),
    ('{"answers":{"a":"Hong Kong","b":"English"}}', "「Spoken languages?」回答形式不符"),
    ('{"answers":{"a":"Hong Kong","b":[]}}', "「Spoken languages?」回答形式不符"),
    ('{"answers":{"a":"Hong Kong","a":"Singapore","b":["English"]}}', "模型回复不是有效的 JSON"),
    ('{"escalation":{"id":"c","reason":"缺少事实"}}', "升级须提供有效的题目标识与原因"),
], ids=["missing", "unknown", "array-for-single", "scalar-for-multi", "empty-multi", "duplicate-id",
        "unknown-escalation"])
def test_answer_rejects_invalid_batch(reply, reason):
    provider = Mock()
    provider.complete.return_value = reply
    with pytest.raises(DeliveryStopped) as exc:
        answer(JOB, "合成 JD", [], ITEMS, resume_text="", provider=provider)
    assert reason in str(exc.value)


def test_answer_raises_existing_delivery_stop_with_question_and_reason():
    provider = Mock()
    provider.complete.return_value = '{"escalation":{"id":"b","reason":"缺少语言能力的事实"}}'
    with pytest.raises(DeliveryStopped) as exc:
        answer(JOB, "合成 JD", [], ITEMS, resume_text="", provider=provider)
    assert str(exc.value) == "AI 升级：「Spoken languages?」缺少语言能力的事实"


@pytest.mark.parametrize(('kind', 'options', 'expected'), [
    ('checkbox', ['Python', 'C/C++', 'None of these', 'Other'], ['None of these']),
    ('checkbox', ['Python', 'C/C++', 'Other'], ['Other']),
    ('radio', ['Python', 'C/C++', 'None'], 'None'),
    ('select-one', ['Python', 'C/C++', 'N/A'], 'N/A'),
], ids=['none-of-these', 'other', 'radio', 'dropdown'])
def test_answer_uses_none_choice_when_evidence_is_missing(kind, options, expected):
    item = AnswerItem('b', 'Which programming languages are you experienced in?', kind, options)
    provider = Mock()
    provider.complete.side_effect = [
        '{"escalation":{"id":"b","reason":"简历和公共事实均缺少实际编程经验"}}',
        '{"answers":{"a":"Hong Kong"}}',
    ]

    try:
        result = answer(JOB, None, [], [ITEMS[0], item], resume_text='Coordinated QA.', provider=provider)
    except DeliveryStopped as exc:
        result = str(exc)

    assert result == {'a': 'Hong Kong', 'b': expected}
    remaining = json.loads(provider.complete.call_args.args[0][1]['content'])['items']
    assert [item['id'] for item in remaining] == ['a']
