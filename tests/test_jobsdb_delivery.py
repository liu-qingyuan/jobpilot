"""合成控件与真实 SQLite。任何未约定的点击都使测试失败。"""

from contextlib import closing, nullcontext
from hashlib import sha256
from json import dumps, loads
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from patchright.sync_api import TimeoutError as PatchrightTimeout
from playwright.sync_api import TimeoutError as BrowserTimeout

from apply_worker import FakeAI, write_ai_config
from jobpilot import create_app, jobsdb_apply_cli as cli, jobsdb_delivery as live, ledger, storage
from jobpilot.ai_provider import CodexTimeout
from jobpilot.jobsdb_apply import run_delivery

JOB = '123456'
URL = 'https://hk.jobsdb.com/job/' + JOB
CV = 'sample.pdf'
JD = ('Sample responsibilities. ' * 10).strip()
DETAIL = (f'<h1 data-automation="job-detail-title">Engineer</h1>'
          f'<span data-automation="advertiser-name">Company</span><div data-automation="jobAdDetails">{JD}</div>')
Q = 'questionnaire.q1'
LIBRARY_ID = '12345678-1234-4321-8765-123456789abc'


class Form:
    def __init__(self, *, landing=None, question=False, review_id='new', review_files=(CV,), timeout=False):
        self.url = 'about:blank'
        self.landing = landing or URL + '/apply'
        self.steps = [live.DOCUMENTS, live.PROFILE, live.REVIEW]
        if question:
            self.steps.insert(1, 'Employer questions')
        self.step = live.DOCUMENTS
        self.docs = [dict(name=CV, value='old')]
        self.selected = 'old'
        self.review_id = review_id
        self.review_files = review_files
        self.timeout = timeout
        self.inline = False
        self.answer = ''
        self.answer_writes = []
        self.actions = []
        self.payload = None

    def goto(self, url, **kwargs):
        self.url = self.landing if url == URL + '/apply' else url

    def content(self):
        return DETAIL if self.url == URL else '<main></main>'

    def move(self, step):
        self.step = step
        suffix = {live.DOCUMENTS: '', 'Employer questions': '/role-requirements',
                  live.PROFILE: '/profile', live.REVIEW: '/review'}
        self.url = URL + '/apply' + suffix[step]

    def evaluate(self, script, url):
        assert url == URL
        return [URL, DETAIL, 200, None]

    def locator(self, selector):
        loc = Mock()
        loc.count.return_value = 1
        if selector == 'a[data-automation="job-detail-apply"]:visible':
            loc.inner_text.return_value = 'Quick apply'
            loc.get_attribute.return_value = URL + '/apply'
        elif 'applied-badge' in selector or selector.startswith('main :is'):
            loc.count.return_value = 0
        elif selector == live.STEPS + ' [aria-current="step"]':
            loc.inner_text.return_value = self.step
        elif selector == live.STEPS + ' button':
            loc.all_inner_texts.return_value = self.steps
        elif selector == live.STEPS:
            loc.get_by_role.side_effect = AssertionError('进度条不可点击')
        elif selector == live.FILE:
            loc.locator.return_value.get_by_role.side_effect = self.get_by_role
        elif selector == '[data-testid$="-upload"]:visible':
            loc.all_inner_texts.return_value = list(self.review_files)
        elif selector == live.DOC:
            loc.count.return_value = 0 if self.step == live.REVIEW and self.review_id is None else len(self.docs)
            loc.evaluate_all.return_value = self.docs.copy()
        elif selector.startswith(live.DOC + '[value='):
            def check():
                value = loads(selector[len(live.DOC + '[value='):-1])
                assert self.step == live.DOCUMENTS and any(d['value'] == value for d in self.docs)
                self.selected = value
                self.actions.append('select ' + value)
            loc.check.side_effect = check
        elif selector == live.DOC + ':checked':
            loc.count.return_value = int(self.step != live.REVIEW or bool(self.review_id))
            loc.get_attribute.return_value = self.review_id if self.step == live.REVIEW else self.selected
        elif selector == live.QUESTIONS:
            loc.count.return_value = int(self.inline or self.step == 'Employer questions')
            loc.evaluate_all.return_value = [Q] if loc.count.return_value else []
        elif selector == f'[name="{Q}"]':
            loc.first.evaluate.side_effect = ['select-one', 'Work eligibility?', self.answer]
            loc.first.locator.return_value.evaluate_all.return_value = ['Yes', 'No']
            loc.select_option.side_effect = self.select_answer
        else:
            assert selector == '[data-automation="jobAdDetails"]', selector
        return loc

    def select_answer(self, label):
        self.answer_writes.append(label)
        self.answer = label

    def get_by_text(self, text, **kwargs):
        loc = Mock()
        loc.count.return_value = 0
        if hasattr(text, 'search'):
            loc.filter.return_value.all_inner_texts.return_value = [f for f in self.review_files if text.search(f)]
        loc.filter.return_value.count.return_value = self.review_files.count(text) if self.step == live.REVIEW else 0
        return loc

    def get_by_role(self, role, *, name, **kwargs):
        loc = Mock()
        if name == live.FINAL:
            loc.count.return_value = int(self.step == live.REVIEW)
            loc.click.side_effect = AssertionError('禁止提交')
        elif role == 'radio':
            loc.count.return_value = 0
        else:
            def click(**_):
                if name == 'Upload':
                    assert self.step == live.DOCUMENTS
                    self.actions.append('open chooser')
                    return
                if name.fullmatch('Back'):
                    assert self.step == 'Employer questions'
                    self.actions.append('Back')
                    target = live.DOCUMENTS
                else:
                    assert name.fullmatch('Continue') and not name.search('Submit application')
                    self.actions.append('Continue')
                    target = self.steps[self.steps.index(self.step) + 1]
                if self.step != 'Employer questions' or self.answer:
                    self.move(target)
            loc.click.side_effect = click
        return loc

    def expect_file_chooser(self):
        element = Mock()
        element.evaluate.return_value = True
        def upload(payload):
            self.actions.append('upload')
            self.payload = payload
            if not self.timeout:
                self.docs.append(dict(name=payload['name'], value='new'))
        element.set_input_files.side_effect = upload
        return nullcontext(SimpleNamespace(value=SimpleNamespace(element=element)))

    def wait_for_function(self, script, *, arg, timeout):
        assert arg == [live.DOC, ['old']]
        if self.timeout:
            raise BrowserTimeout('no change')


@pytest.fixture
def employer_step(tmp_path, monkeypatch):
    form = Form(question=True)
    source = live.JobsDBSource(JOB, tmp_path)
    source.page = form
    get_by_role = form.get_by_role
    button = form.get_by_role('button', name=live.CONTINUE)

    def with_employer_button(role, *, name, **kwargs):
        if name == live.CONTINUE:
            return button
        return get_by_role(role, name=name, **kwargs)

    monkeypatch.setattr(form, 'get_by_role', with_employer_button)
    return source, form, button


def test_observe_clicks_continue_once(employer_step, caplog):
    source, form, button = employer_step
    assert Q in source.observe().question_schema
    assert form.step == 'Employer questions'
    assert button.mock_calls == [call.scroll_into_view_if_needed(), call.click(timeout=3000, no_wait_after=True)]
    button.evaluate.assert_not_called()
    assert 'DOM 级兜底点击' not in caplog.text


@pytest.mark.parametrize('timeout_error', [PatchrightTimeout, BrowserTimeout], ids=['patchright', 'playwright'])
def test_observe_uses_one_dom_click_when_continue_is_intercepted(employer_step, caplog, timeout_error):
    source, form, button = employer_step
    advance = button.click.side_effect
    button.click.side_effect = timeout_error('<li> intercepts pointer events')
    button.evaluate.side_effect = lambda script: advance()
    assert Q in source.observe().question_schema
    assert form.step == 'Employer questions'
    button.click.assert_called_once_with(timeout=3000, no_wait_after=True)
    button.evaluate.assert_called_once_with('el => el.click()')
    assert 'DOM 级兜底点击' in caplog.text


def test_observe_stops_when_dom_click_does_not_switch_steps(employer_step, monkeypatch):
    source, form, button = employer_step
    button.click.side_effect = PatchrightTimeout('<li> intercepts pointer events')
    monkeypatch.setattr(live, 'WAIT_FORM_SECONDS', 0)
    with pytest.raises(live.DeliveryStopped, match='申请步骤未加载'):
        source.observe()
    assert form.step == live.DOCUMENTS
    button.click.assert_called_once_with(timeout=3000, no_wait_after=True)
    button.evaluate.assert_called_once_with('el => el.click()')


def test_observe_skips_dom_click_if_step_changed_before_click_timeout(employer_step, caplog):
    source, form, button = employer_step
    advance = button.click.side_effect

    def advance_then_timeout(**kwargs):
        advance()
        raise PatchrightTimeout('click timed out after dispatch')

    button.click.side_effect = advance_then_timeout
    assert Q in source.observe().question_schema
    assert form.step == 'Employer questions'
    button.click.assert_called_once_with(timeout=3000, no_wait_after=True)
    button.evaluate.assert_not_called()
    assert 'DOM 级兜底点击' not in caplog.text


class Solver:
    """按需把验证页替换为正常页面；记录求解次数，不做任何页面动作。"""

    def __init__(self, form, clears=True):
        self.form = form
        self.clears = clears
        self.normal = form.content
        self.calls = 0

    def start(self):
        return self.form

    def solve(self, page):
        self.calls += 1
        if self.clears:
            self.form.content = self.normal

    def stop(self):
        pass


def deliver(tmp_path, form, answers=None, browser=None, *, existing_document=None, allow_submit=False,
            provider=None, reconcile=None):
    write_ai_config(tmp_path)
    with live.JobsDBSource(JOB, tmp_path, browser=browser, allow_submit=allow_submit) as source:
        source.page = form
        source.reconcile = reconcile or (lambda filename, ref: dict(applied=False, material=any(
            d['name'] == filename for d in form.docs), url=URL))
        source.submit = Mock(side_effect=live.DeliveryStopped('测试停在提交前'))
        with closing(ledger.connect_writer(storage.initialize(tmp_path))) as db:
            for step in ('upload', 'apply'):
                ledger.set_authorization(db, platform='jobsdb', action=step, max_outbound=1, expires_at=4102444800)
            return run_delivery(db, platform='jobsdb', platform_job_id=JOB, source=source,
                                filename=CV, resume_bytes=b'checked bytes', answers=answers or {},
                                existing_document=existing_document, ai_provider=provider or FakeAI())


class OptionsForm(Form):
    def __init__(self):
        super().__init__(question=True)
        self.groups = {}
        for name, kind, title, labels in (
            ('questionnaire.q2', 'radio', 'Available location?', ['Hong Kong', 'Singapore']),
            ('questionnaire.q3', 'checkbox', 'Spoken languages?', ['Cantonese', 'English', 'Mandarin']),
        ):
            group = Mock()
            group.first.evaluate.side_effect = lambda script, k=kind, t=title: k if script == 'e => e.type' else t
            group.all.return_value = []
            for label in labels:
                control = Mock()
                control.get_attribute.return_value = kind
                control.evaluate.return_value = label
                control.is_checked.return_value = label == 'Mandarin'
                control.set_checked.side_effect = lambda value, c=control: setattr(c.is_checked, 'return_value', value)
                group.all.return_value.append(control)
            self.groups[name] = group

    def content(self):
        return super().content() + '<aside>Unrelated recommended job and advertising</aside>'

    def locator(self, selector):
        if selector.startswith('[name="'):
            name = loads(selector.removeprefix('[name=')[:-1])
            if name in self.groups:
                return self.groups[name]
        loc = super().locator(selector)
        if selector == live.QUESTIONS and loc.count.return_value:
            loc.evaluate_all.return_value = [Q, *self.groups]
        return loc


def questionnaire_provider(response):
    provider = Mock()
    reply = response if isinstance(response, Exception) else dumps(response, ensure_ascii=False)
    provider.complete.side_effect = [FakeAI().response, reply]
    return provider


def test_ai_answers_select_radio_and_checkbox_in_one_page_batch(tmp_path):
    form = OptionsForm()
    provider = questionnaire_provider({'answers': {'1': 'Yes', '2': 'Hong Kong', '3': ['English', 'Cantonese']}})

    result = deliver(tmp_path, form, provider=provider)

    assert result['reason'] == '已到复核页，等待提交批准'
    assert result['claims'] == ['upload'] and form.step == live.REVIEW
    assert form.answer == 'Yes'
    selected = [[c.evaluate.return_value for c in group.all.return_value if c.is_checked()]
                for group in form.groups.values()]
    assert selected == [['Hong Kong'], ['Cantonese', 'English']]
    assert provider.complete.call_count == 2  # One gate review and one questionnaire batch.
    payload = loads(provider.complete.call_args.args[0][1]['content'])
    facts = loads(provider.complete.call_args_list[0].args[0][1]['content'])['facts']
    assert len(facts) == 6 and all(not group['rows'] for group in facts)
    assert payload == dict(job={'title': 'Engineer', 'company': 'Company'}, jd=JD, facts=facts, items=[
        dict(id='1', label='Work eligibility?', type='select-one', options=['Yes', 'No']),
        dict(id='2', label='Available location?', type='radio', options=['Hong Kong', 'Singapore']),
        dict(id='3', label='Spoken languages?', type='checkbox', options=['Cantonese', 'English', 'Mandarin']),
    ])


def test_configured_answers_take_priority_over_ai(tmp_path):
    form = OptionsForm()
    provider = questionnaire_provider({'answers': {'1': 'Hong Kong', '2': ['Cantonese']}})

    result = deliver(tmp_path, form, {Q: 'No'}, provider=provider)

    assert result['reason'] == '已到复核页，等待提交批准'
    assert form.answer == 'No' and form.answer_writes == ['No']
    assert provider.complete.call_count == 2
    payload = loads(provider.complete.call_args.args[0][1]['content'])
    assert [item['label'] for item in payload['items']] == ['Available location?', 'Spoken languages?']


def test_ai_answer_readback_mismatch_stops_before_upload(tmp_path):
    form = Form(question=True)
    select_answer = form.select_answer
    form.select_answer = Mock(side_effect=lambda label: select_answer('No'))
    reconcile = Mock(return_value=dict(applied=True, url=URL))
    provider = questionnaire_provider({'answers': {'1': 'Yes'}})

    result = deliver(tmp_path, form, provider=provider, reconcile=reconcile)

    form.select_answer.assert_called_once_with(label='Yes')
    assert form.answer == 'No' and form.actions == ['Continue'] and form.step == 'Employer questions'
    assert result['reason'] == '问卷或选值已变化' and result['claims'] == []
    assert result['attempt']['detail']['source'] == 'job_answer'
    reconcile.assert_not_called()


@pytest.mark.parametrize('inline', [False, True], ids=['separate', 'inline'])
def test_ai_answer_matching_snapshot_stops_when_selection_changed(tmp_path, inline):
    form = Form(question=not inline)
    form.inline = inline
    form.answer = 'Yes'
    reconcile = Mock(return_value=dict(applied=True, url=URL))
    provider = Mock()

    def complete(_messages):
        if provider.complete.call_count == 1:
            return FakeAI().response
        assert form.answer == 'Yes'
        assert form.step == (live.DOCUMENTS if inline else 'Employer questions')
        form.answer = 'No'
        return dumps({'answers': {'1': 'Yes'}})

    provider.complete.side_effect = complete
    result = deliver(tmp_path, form, provider=provider, reconcile=reconcile)

    with closing(ledger.connect_writer(storage.initialize(tmp_path))) as db:
        stored = ledger.status(db, platform='jobsdb', platform_job_id=JOB)['latest_attempt']
        claims = db.execute('SELECT count(*) FROM claim').fetchone()[0]
        used = dict(db.execute("SELECT action, used_outbound FROM authorization WHERE platform='jobsdb'"))
    assert (claims, used, stored['state'], stored['stage']) == (0, {'apply': 0, 'upload': 0}, 'failed', 'materials')
    assert result['status'] == 'STOPPED' and result['claims'] == [] and result['evidence'] == {}
    assert stored['reason'] == result['reason']
    assert '问卷或选值已变化' in stored['reason']
    assert stored['detail']['source'] == 'job_answer'
    assert form.answer == 'No' and form.answer_writes == [] and form.payload is None
    assert form.actions == ([] if inline else ['Continue'])
    reconcile.assert_not_called()


def assert_questionnaire_stopped(tmp_path, form, result, reconcile, *, trace):
    with closing(ledger.connect_writer(storage.initialize(tmp_path))) as db:
        stored = ledger.status(db, platform='jobsdb', platform_job_id=JOB)['latest_attempt']
        claims = db.execute('SELECT count(*) FROM claim').fetchone()[0]
        used = dict(db.execute("SELECT action, used_outbound FROM authorization WHERE platform='jobsdb'"))
    assert (result['status'], stored['state'], stored['stage']) == ('STOPPED', 'failed', 'materials')
    assert stored['reason'] == result['reason'] and stored['detail']['source'] == 'job_answer'
    assert result['claims'] == [] and result['evidence'] == {} and claims == 0
    assert used == {'apply': 0, 'upload': 0}
    assert form.step == 'Employer questions' and form.actions == ['Continue']
    assert form.goto.call_args_list == [
        call(URL, wait_until='domcontentloaded'), call(URL, wait_until='domcontentloaded'),
        call(URL + '/apply', wait_until='domcontentloaded'),
    ]
    writes = len(form.answer_writes) + sum(
        control.set_checked.call_count
        for group in getattr(form, 'groups', {}).values() for control in group.all.return_value
    )
    assert writes == 0
    reconcile.assert_not_called()
    print(f"{trace}: claim_count={claims}, used_outbound={used}, state={stored['state']}, "
          f"stage={stored['stage']}, reason={stored['reason']}, control_writes={writes}, "
          f"reconcile_reads={reconcile.call_count}, page_reads={[c.args[0] for c in form.goto.call_args_list]}")
    return stored


def test_ai_out_of_range_stops_without_writing_any_control(tmp_path):
    form = OptionsForm()
    form.goto = Mock(wraps=form.goto)
    reconcile = Mock(return_value=dict(applied=True, url=URL))
    provider = questionnaire_provider({'answers': {'1': 'Yes', '2': 'Hong Kong', '3': ['Korean']}})

    result = deliver(tmp_path, form, provider=provider, reconcile=reconcile)

    assert result['reason'] == 'AI 作答无效：「Spoken languages?」选值不在允许集合'
    assert_questionnaire_stopped(tmp_path, form, result, reconcile, trace='值不在允许集合')


def test_ai_escalation_leaves_questionnaire_for_inbox(tmp_path):
    form = Form(question=True)
    form.goto = Mock(wraps=form.goto)
    reconcile = Mock(return_value=dict(applied=True, url=URL))
    provider = questionnaire_provider({'escalation': {'id': '1', 'reason': '缺少工作许可能力的事实'}})

    result = deliver(tmp_path, form, provider=provider, reconcile=reconcile)

    assert result['reason'] == 'AI 升级：「Work eligibility?」缺少工作许可能力的事实'
    stored = assert_questionnaire_stopped(tmp_path, form, result, reconcile, trace='AI 升级')
    assert stored['detail']['questions'] == {
        Q: dict(label='Work eligibility?', type='select-one', options=['Yes', 'No']),
    }
    inbox = create_app(tmp_path).test_client().get('/inbox').get_data(as_text=True)
    assert result['reason'] in inbox and '<li>Yes</li>' in inbox and '<li>No</li>' in inbox


def test_ai_provider_timeout_after_gate_uses_independent_stop(tmp_path):
    form = Form(question=True)
    form.goto = Mock(wraps=form.goto)
    reconcile = Mock(return_value=dict(applied=True, url=URL))
    provider = questionnaire_provider(CodexTimeout('合成补全超时'))

    result = deliver(tmp_path, form, provider=provider, reconcile=reconcile)

    assert result['reason'] == 'AI 作答不可用：合成补全超时'
    assert_questionnaire_stopped(tmp_path, form, result, reconcile, trace='AI 作答超时')


def test_reconcile_only_preserves_questionnaire_stop(tmp_path, monkeypatch, capsys):
    form = Form(question=True)
    provider = questionnaire_provider({'escalation': {'id': '1', 'reason': '缺少事实'}})
    result = deliver(tmp_path, form, provider=provider)
    source = Mock(return_value=nullcontext(SimpleNamespace()))
    monkeypatch.setattr(cli, 'JobsDBSource', source)

    code = cli.main(['--data-dir', str(tmp_path), '--job', JOB,
                     '--reconcile-only', str(result['attempt']['id'])])

    assert code == 1
    reply = loads(capsys.readouterr().out)
    assert reply['status'] == 'ERROR' and reply['reason'] == '问卷停手记录不能对账'
    source.assert_not_called()
    inbox = create_app(tmp_path).test_client().get('/inbox').get_data(as_text=True)
    assert result['reason'] in inbox and '<li>Yes</li>' in inbox


def test_observe_reads_documents_and_questions_and_stays_on_questionnaire(tmp_path):
    form = Form(question=True)
    source = live.JobsDBSource(JOB, tmp_path)
    source.page = form
    questions = Mock(wraps=source._question_facts)
    source._question_facts = questions

    first = source.observe()
    assert first.url == URL + '/apply/role-requirements'
    assert first.options == form.docs
    assert first.questions == {Q: ['Yes', 'No']}
    assert first.selected_answers == {}
    assert source.observe() == first
    questions.assert_called_once_with()
    assert form.actions == ['Continue']

    assert source.answer({Q: 'No'}) == {Q: 'No'}
    questions.reset_mock()
    assert source.observe().selected_answers == {Q: 'No'}
    assert source.observe().selected_answers == {Q: 'No'}
    questions.assert_not_called()
    assert form.actions == ['Continue']


@pytest.mark.parametrize('button,error', [
    ('Continue', '未进入同岗问卷步骤'),
    ('Back', '未进入选文档步骤'),
])
def test_rejects_unexpected_questionnaire_navigation(tmp_path, monkeypatch, button, error):
    form = Form(question=True)
    source = live.JobsDBSource(JOB, tmp_path)
    source.page = form
    if button == 'Back':
        source.observe()
        source.answer({Q: 'Yes'})
        action = lambda: source.select_document('old')
    else:
        action = source.observe
    move = form.move
    monkeypatch.setattr(form, 'move', lambda step: move(live.PROFILE))

    with pytest.raises(live.DeliveryStopped, match=error):
        action()
    assert form.actions[-1] == button
    assert form.step == live.PROFILE


@pytest.mark.parametrize('answers', [{}, {Q: 'Yes'}], ids=['missing', 'complete'])
def test_delivery_uses_continue_with_noninteractive_progress_bar(tmp_path, answers):
    form = Form(question=True, review_id=None)
    form.docs.append(dict(name=CV, value=LIBRARY_ID))
    provider = questionnaire_provider({'escalation': {'id': '1', 'reason': '缺少事实'}})
    result = deliver(tmp_path, form, answers, existing_document=LIBRARY_ID, provider=provider)

    assert result['status'] == 'STOPPED' and form.payload is None
    if not answers:
        assert result['reason'] == 'AI 升级：「Work eligibility?」缺少事实'
        assert result['claims'] == []
        assert form.actions == ['Continue']
        assert form.step == 'Employer questions'
    else:
        assert provider.complete.call_count == 1
        assert result['reason'] == '已到复核页，等待提交批准'
        assert result['claims'] == ['upload']
        assert result['evidence']['upload']['platform_ref'] == LIBRARY_ID
        assert form.actions == ['Continue', 'Back', 'select ' + LIBRARY_ID,
                                'Continue', 'Continue', 'Continue']
        assert form.answer == 'Yes' and form.url == URL + '/apply/review'


@pytest.mark.parametrize('reuse_evidence', [False, True], ids=['at-review', 'at-documents'])
def test_apply_claim_verifies_questionnaire_without_reopening_it(tmp_path, reuse_evidence):
    if reuse_evidence:
        dry_run = Form(question=True, review_id=None)
        dry_run.docs.append(dict(name=CV, value=LIBRARY_ID))
        assert deliver(tmp_path, dry_run, {Q: 'Yes'}, existing_document=LIBRARY_ID)['reason'] == (
            '已到复核页，等待提交批准')
    form = Form(question=True, review_id=None)
    form.docs.append(dict(name=CV, value=LIBRARY_ID))
    result = deliver(tmp_path, form, {Q: 'Yes'}, existing_document=LIBRARY_ID, allow_submit=True)
    assert result['status'] == 'STOPPED' and result['reason'] == '测试停在提交前'
    assert set(result['claims']) == {'upload', 'apply'}
    assert result['evidence'] == {'upload': {
        'platform_ref': LIBRARY_ID, 'filename': CV, 'source': 'platform_library'}}
    assert form.actions == ['Continue', 'Back', 'select ' + LIBRARY_ID,
                            'Continue', 'Continue', 'Continue']
    assert form.payload is None and form.url == URL + '/apply/review'


def test_review_stops_if_answer_is_lost_after_back(tmp_path):
    form = Form(question=True)
    source = live.JobsDBSource(JOB, tmp_path)
    source.page = form

    source.observe()
    source.answer({Q: 'Yes'})
    assert source.select_document('old') == 'old'
    form.answer = ''

    with pytest.raises(live.DeliveryStopped, match='问卷或选值已变化'):
        source.review(CV)
    assert form.step == 'Employer questions'
    assert form.actions == ['Continue', 'Back', 'select old', 'Continue']


@pytest.mark.parametrize('landing,reason', [
    ('https://login.seek.com/login', '需要登录'), ('https://ats.example/job/123456', '外部 ATS'),
    (URL.replace(JOB, '222') + '/apply', '不属于该岗位'),
])
def test_redirect_stops_before_claim(tmp_path, landing, reason):
    form = Form(landing=landing)
    result = deliver(tmp_path, form)
    assert result['status'] == 'STOPPED' and reason in result['reason']
    assert result['claims'] == [] and not form.actions


@pytest.mark.parametrize('reason,html', [
    ('安全验证', '<h1>Just a moment...</h1>'), ('登录', '<input type="password">'),
    ('截断', DETAIL.replace(JD, JD + '…')),
])
def test_detail_access_stops_before_claim(tmp_path, reason, html):
    form = Form()
    form.content = lambda: html
    result = deliver(tmp_path, form)
    assert result['status'] == 'STOPPED' and reason in result['reason'] and not result['claims']


@pytest.mark.parametrize('review_id', ['old', 'new', ''])
def test_verified_bytes_new_document_and_review(tmp_path, review_id):
    form = Form(question=True, review_id=review_id)
    result = deliver(tmp_path, form, {Q: 'No'})
    staged = tmp_path / 'upload' / (sha256(b'checked bytes').hexdigest()[:16] + '-' + CV)
    assert form.payload == dict(name=CV, buffer=staged.read_bytes(), mimeType='application/pdf')
    assert form.payload['buffer'] == b'checked bytes' and form.answer == 'No'
    assert result['review']['review_source'] == 'review_radio'
    assert result['review']['review_selected'] == review_id
    assert result['review']['filename_count'] == 1
    assert result['claims'] == ['upload']
    if review_id == 'new':
        assert result['status'] == 'STOPPED'
        assert result['evidence']['upload']['platform_ref'] == 'new'
    else:
        assert result['status'] == 'STOPPED' and result['evidence'] == {}
    assert form.actions == ['Continue', 'Back', 'open chooser', 'upload', 'select new',
                            'Continue', 'Continue', 'Continue']
    assert form.url == URL + '/apply/review'


@pytest.mark.parametrize('files,verified', [
    ((CV,), True), (('other.docx',), False), ((CV, CV), False), ((CV, 'other.pdf'), False),
    ((CV, 'another-attachment'), False),
])
def test_review_without_radios_uses_document_selection(tmp_path, files, verified):
    form = Form(review_id=None, review_files=files)
    result = deliver(tmp_path, form)
    review = result['review']
    assert review['review_source'] == 'choose_documents'
    assert review['review_selected'] == review['new_document'] == 'new'
    assert review['filename_count'] == files.count(CV)
    assert result['claims'] == ['upload'] and form.url == URL + '/apply/review'
    if verified:
        assert result['reason'] == '已到复核页，等待提交批准'
        assert result['status'] == 'STOPPED'
        assert review['judge_upload'] == result['evidence']['upload'] == {
            'platform_ref': 'new', 'filename': CV}
    else:
        assert result['status'] == 'STOPPED' and result['evidence'] == {}
        assert review['judge_upload'] is None and review['reason'] == '复核页文件不匹配'


def test_timeout_reports_no_new_document_and_never_retries(tmp_path):
    form = Form(timeout=True)
    result = deliver(tmp_path, form)
    assert result['status'] == 'STOPPED' and result['reason'] == '没有新增选项'
    assert result['claims'] == ['upload'] and result['review']['judge_upload'] is None
    assert form.actions == ['open chooser', 'upload']
    assert deliver(tmp_path, form)['status'] == 'STOPPED'
    assert form.actions == ['open chooser', 'upload']

def test_inline_question_blocks_upload_on_empty_answers(tmp_path):
    form = Form()
    form.inline = True
    provider = questionnaire_provider({'escalation': {'id': '1', 'reason': '缺少事实'}})
    result = deliver(tmp_path, form, provider=provider)
    assert result['reason'] == 'AI 升级：「Work eligibility?」缺少事实'
    assert result['questions'][Q]['options'] == ['Yes', 'No']
    assert not result['claims'] and not form.actions


def test_challenged_existing_tab_is_left_in_place(tmp_path):
    form = Form()
    form.url = URL + '/apply'
    form.content = lambda: '<h1>Just a moment...</h1>'
    form.goto = Mock(side_effect=AssertionError('禁止离开验证页面'))
    result = deliver(tmp_path, form)
    assert result['status'] == 'STOPPED' and '安全验证' in result['reason']
    form.goto.assert_not_called()


def test_already_applied_never_enters_flow(tmp_path):
    form = Form()
    locator = form.locator
    def controls(selector):
        loc = locator(selector)
        if 'applied-badge' in selector:
            loc.count.return_value = 1
        return loc
    form.locator = controls
    result = deliver(tmp_path, form)
    assert result['reason'] == '门控不可用：岗位已申请' and not result['claims'] and not form.actions


@pytest.mark.parametrize('kind,answer', [('radio', 'One year'), ('checkbox', ['One year', 'Five years'])])
def test_answer_matches_whole_option_labels_and_reads_controls(tmp_path, kind, answer):
    form = Form(question=True)
    controls = []
    for label in ('One year', 'One year or less', 'Five years'):
        control = Mock()
        control.get_attribute.return_value = kind
        control.evaluate.return_value = label
        control.is_checked.return_value = label == 'One year or less' and kind == 'checkbox'
        control.set_checked.side_effect = lambda value, c=control: setattr(c.is_checked, 'return_value', value)
        controls.append(control)
    group = Mock()
    group.first.evaluate.side_effect = [kind, 'Experience?'] * 3
    group.all.return_value = controls
    locator = form.locator
    form.locator = lambda selector: group if selector == f'[name="{Q}"]' else locator(selector)
    with live.JobsDBSource(JOB, tmp_path) as source:
        source.page = form
        assert source.observe().question_schema[Q]['label'] == 'Experience?'
        assert source.answer({Q: answer}) == {Q: answer}
    assert not controls[1].is_checked()

def test_changed_question_before_answer_leaves_controls_untouched(tmp_path):
    form = Form(question=True)
    with live.JobsDBSource(JOB, tmp_path) as source:
        source.page = form
        assert source.observe().question_schema[Q]['label'] == 'Work eligibility?'
        locator = form.locator
        def changed(selector):
            loc = locator(selector)
            if selector == f'[name="{Q}"]':
                loc.first.evaluate.side_effect = ['select-one', 'Sponsorship required?', form.answer]
            return loc
        form.locator = changed
        with pytest.raises(live.DeliveryStopped, match='答题前问卷或选值已变化'):
            source.answer({Q: 'Yes'})
    assert not form.answer and form.actions == ['Continue']


def test_review_for_selected_library_radio_without_upload(tmp_path):
    form = Form(review_id=None)
    form.docs.append({"name": CV, "value": LIBRARY_ID})
    result = deliver(tmp_path, form, existing_document=LIBRARY_ID)
    assert result["review"]["review_source"] == "choose_documents"
    assert result["review"]["review_selected"] == LIBRARY_ID
    assert result["evidence"]["upload"] == {"platform_ref": LIBRARY_ID, "filename": CV, "source": "platform_library"}
    assert form.actions == ["select " + LIBRARY_ID, "Continue", "Continue"] and form.payload is None


def test_challenge_is_solved_before_documents(tmp_path):
    form = Form()
    solver = Solver(form)
    form.content = lambda: '<h1>Just a moment...</h1>'
    result = deliver(tmp_path, form, browser=solver)
    assert result['status'] == 'STOPPED' and result['reason'] == '已到复核页，等待提交批准'
    assert result['evidence']['upload']['platform_ref'] == 'new' and solver.calls == 1


def test_unresolved_challenge_stops_before_claim(tmp_path):
    form = Form()
    solver = Solver(form, clears=False)
    form.content = lambda: '<h1>Just a moment...</h1>'
    result = deliver(tmp_path, form, browser=solver)
    assert result['status'] == 'STOPPED' and live.CHALLENGE in result['reason']
    assert result['claims'] == [] and solver.calls == live.MAX_SOLVES


def test_challenge_after_submit_click_is_not_solved(tmp_path):
    form = Form()
    solver = Solver(form)
    form.content = lambda: '<h1>Just a moment...</h1>'
    with live.JobsDBSource(JOB, tmp_path, browser=solver) as source:
        source.page = form
        form.url = URL + '/apply'
        source._clicked = True
        with pytest.raises(live.DeliveryStopped, match='安全验证'):
            source._guard()
    assert solver.calls == 0


@pytest.mark.parametrize('suffix,expected', [
    ('/profile', live.PROFILE),
    ('/review', live.REVIEW),
    ('/role-requirements', 'Role requirements'),
])
def test_step_uses_application_url_when_nav_is_stale(tmp_path, suffix, expected):
    form = Form()
    form.url = URL + '/apply' + suffix
    form.step = live.DOCUMENTS
    with live.JobsDBSource(JOB, tmp_path) as source:
        source.page = form
        assert source._step() == expected


def test_gate_for_unseen_job_visits_only_detail_and_appears_in_inbox(tmp_path):
    form = Form()
    form.goto = Mock(wraps=form.goto)
    provider = FakeAI(score=50, advice=["补充项目经历"])
    write_ai_config(tmp_path)
    with closing(ledger.connect_writer(storage.initialize(tmp_path))) as db:
        with live.JobsDBSource(JOB, tmp_path) as source:
            source.page = form
            source.reconcile = Mock(side_effect=AssertionError("门控停手进入对账"))
            result = run_delivery(db, platform="jobsdb", platform_job_id=JOB, source=source,
                                  filename=CV, resume_bytes=b"sample", answers={}, ai_provider=provider)
            source.reconcile.assert_not_called()

    assert form.goto.call_args_list == [call(URL, wait_until="domcontentloaded")]
    assert form.actions == [] and result["claims"] == []
    assert result["attempt"]["stage"] == "materials" and result["reason"].startswith("门控未通过：")
    payload = loads(provider.messages[0][-1]["content"])
    assert payload["job"] == {"title": "Engineer", "company": "Company"} and payload["jd"] == JD
    client = create_app(tmp_path).test_client()
    inbox = client.get("/inbox").get_data(as_text=True)
    assert "门控未通过：50 分" in inbox and "补充项目经历" in inbox
    assert f'href="/vacancies/jobsdb-{JOB}"' in inbox
    detail = client.get(f"/vacancies/jobsdb-{JOB}").get_data(as_text=True)
    assert "50 / 100" in detail and "补充项目经历" in detail


def test_gate_keeps_bound_tab_on_review_when_final_button_is_present(tmp_path):
    form = Form()
    form.move(live.REVIEW)
    form.goto = Mock(side_effect=AssertionError("禁止离开提交复核页"))

    result = deliver(tmp_path, form)

    assert result["status"] == "STOPPED" and result["reason"] == "门控不可用：页面已出现提交按钮，只观察"
    assert result["claims"] == [] and form.actions == []
    form.goto.assert_not_called()


def test_gate_for_unseen_job_shows_missing_config_in_inbox_without_browser(tmp_path):
    with closing(ledger.connect_writer(storage.initialize(tmp_path))) as db:
        with live.JobsDBSource(JOB, tmp_path) as source:
            source._open = Mock(side_effect=AssertionError("缺少 AI 配置时不得启动浏览器"))
            result = run_delivery(db, platform="jobsdb", platform_job_id=JOB, source=source,
                                  filename=CV, resume_bytes=b"sample", answers={})
            source._open.assert_not_called()
    assert result["attempt"]["stage"] == "materials" and result["claims"] == []

    inbox = create_app(tmp_path).test_client().get("/inbox").get_data(as_text=True)
    assert f"岗位 {JOB}" in inbox
    assert "门控不可用：数据目录缺少 ai.json" in inbox
