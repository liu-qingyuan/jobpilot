"""合成控件与真实 SQLite。任何未约定的点击都使测试失败。"""

from contextlib import closing, contextmanager, nullcontext
from hashlib import sha256
from json import dumps, loads
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from patchright.sync_api import Error as PatchrightError
from patchright.sync_api import TimeoutError as PatchrightTimeout
from playwright.sync_api import Error as BrowserError
from playwright.sync_api import TimeoutError as BrowserTimeout

from apply_worker import APPLY_CLAIM_STOP, FakeAI, authorize_delivery, fake_codex, stop_before_apply_claim, write_ai_config
from test_delivery_attempt import offline_dom
from jobpilot import create_app, delivery_materials, jobsdb_apply, jobsdb_apply_cli as cli, ledger, storage
from jobpilot import jobsdb_delivery as live
from jobpilot.ai_provider import CodexTimeout
from jobpilot.facts import save_fact
from jobpilot.jobsdb_apply import run_delivery

JOB = '123456'
URL = 'https://hk.jobsdb.com/job/' + JOB
CV = 'sample.txt'
JD = ('Sample responsibilities. ' * 10).strip()
DETAIL = (f'<h1 data-automation="job-detail-title">Engineer</h1>'
          f'<span data-automation="advertiser-name">Company</span><div data-automation="jobAdDetails">{JD}</div>')
Q = 'questionnaire.q1'
SHORT_TEXT = 'questionnaire.summary'
LONG_TEXT = 'questionnaire.experience'
LIBRARY_ID = '12345678-1234-4321-8765-123456789abc'
QUESTIONNAIRE_PREFLIGHT = ['Continue', 'Back', 'Continue', 'Back', 'Continue', 'Back']
CONTENT_NAVIGATION_ERROR = ('Page.content: Unable to retrieve content because the page is navigating '
                            'and changing the content.')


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
        self.select_labels = ['Yes', 'No']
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
        if selector == 'html':
            loc.evaluate.return_value = ('JobsDB', 'Choose documents')
        elif selector == 'a[data-automation="job-detail-apply"]:visible':
            loc.inner_text.return_value = 'Quick apply'
            loc.get_attribute.return_value = URL + '/apply'
        elif selector in (live.BLOCKING_PROMPT, live.VALIDATION_HINT):
            loc.count.return_value = 0
            loc.all_inner_texts.return_value = []
        elif 'applied-badge' in selector or selector.startswith('main :is'):
            loc.count.return_value = 0
        elif selector == live.STEPS + ' [aria-current="step"]':
            loc.inner_text.return_value = self.step
            loc.all_inner_texts.return_value = [self.step]
        elif selector == ':is(input,select,textarea):invalid':
            loc.evaluate_all.return_value = [0, []]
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
            loc.first.evaluate.side_effect = ['select-one', 'Work eligibility?',
                                              self.select_labels.index(self.answer) if self.answer else -1]
            loc.first.locator.return_value.evaluate_all.return_value = self.select_labels
            loc.select_option.side_effect = lambda *, index: self.select_answer(label=self.select_labels[index])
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

    def get_by_role(self, role, *, name=None, **kwargs):
        loc = Mock()
        loc.filter.return_value = loc
        loc.count.return_value = 1
        loc.is_disabled.return_value = False
        loc.is_enabled.return_value = True
        if role in ('region', 'heading'):
            loc.count.return_value = 0
            loc.or_.return_value = loc
        elif name is None:
            assert role == 'button'
            loc.evaluate_all.return_value = ['Continue']
        elif name == live.FINAL:
            loc.count.side_effect = lambda: int(self.step == live.REVIEW)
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
                if self.step != 'Employer questions' or self.questionnaire_answered():
                    self.move(target)
            loc.click.side_effect = click
        return loc

    def questionnaire_answered(self):
        return bool(self.answer)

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


class SubmittableForm(Form):
    def get_by_role(self, role, *, name=None, **kwargs):
        if role == 'button' and name != live.FINAL and hasattr(name, 'fullmatch') and name.fullmatch('Submit application'):
            return Mock(click=self.click_submit)
        return super().get_by_role(role, name=name, **kwargs)

    def click_submit(self):
        assert self.step == live.REVIEW and self.url == URL + '/apply/review'
        self.actions.append('submit')
        self.url = URL + '/apply/success'

    def locator(self, selector):
        if selector == 'body':
            assert self.url == URL + '/apply/success'
            return Mock(inner_text=Mock(return_value='Application submitted'))
        return super().locator(selector)


@pytest.fixture
def submitting_browser(monkeypatch):
    form = SubmittableForm()
    form.on = Mock()
    form.set_default_timeout = Mock()
    form.bring_to_front = Mock()
    browser = Mock(start=Mock(return_value=form))
    monkeypatch.setattr(live, 'Browser', Mock(return_value=browser))
    return browser, form


@pytest.fixture
def employer_step(tmp_path, monkeypatch):
    form = Form(question=True)
    source = live.JobsDBSource(JOB, tmp_path)
    source.page = form
    get_by_role = form.get_by_role
    button = form.get_by_role('button', name=live.CONTINUE)

    def with_employer_button(role, *, name=None, **kwargs):
        if name == live.CONTINUE:
            return button
        return get_by_role(role, name=name, **kwargs)

    monkeypatch.setattr(form, 'get_by_role', with_employer_button)
    return source, form, button


def test_observe_clicks_continue_once(employer_step, caplog):
    source, form, button = employer_step
    assert Q in source.observe().question_schema
    assert form.step == 'Employer questions'
    button.scroll_into_view_if_needed.assert_called_once_with(timeout=15000)
    button.is_enabled.assert_called_once()
    button.click.assert_called_once_with(timeout=3000, no_wait_after=True)
    button.evaluate.assert_not_called()
    assert 'DOM 级兜底点击' not in caplog.text


def test_observe_retries_content_during_application_navigation(tmp_path, monkeypatch):
    class NavigatingForm(Form):
        def __init__(self):
            super().__init__(question=True)
            self.errors = iter([PatchrightError(CONTENT_NAVIGATION_ERROR), BrowserError(
                'Page.content: Execution context was destroyed, most likely because of a navigation')])

        def content(self):
            if self.url == URL + '/apply' and (error := next(self.errors, None)):
                raise error
            return super().content()

    form = NavigatingForm()
    backoff = Mock()
    monkeypatch.setattr(jobsdb_apply, 'sleep', backoff)
    source = live.JobsDBSource(JOB, tmp_path)
    source.page = form
    try:
        observed = source.observe()
    except (PatchrightError, BrowserError, live.DeliveryStopped) as exc:
        pytest.fail(f'申请页应在导航稳定后继续读取，实际停因：{exc}', pytrace=False)
    assert observed.url == URL + '/apply/role-requirements'
    assert backoff.call_args_list == [call(0.1), call(0.2)]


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
    with pytest.raises(live.DeliveryStopped, match='申请步骤未加载') as error:
        source.observe()
    assert str(error.value) == (f'申请步骤未加载，已等待 0.0 秒，最后 URL 为 {URL}/apply，步骤为 {live.DOCUMENTS}，'
                                '页面标题=JobsDB，可见按钮=["Continue"]，首屏可见文本前 300 字=Choose documents\n'
                                '<li> intercepts pointer events')
    assert form.step == live.DOCUMENTS
    button.click.assert_called_once_with(timeout=3000, no_wait_after=True)
    button.evaluate.assert_called_once_with('el => el.click()')


def test_observe_rechecks_url_and_step_at_form_deadline(employer_step, monkeypatch):
    source, form, button = employer_step
    monkeypatch.setattr(live, 'WAIT_FORM_SECONDS', 1)
    now = 0
    reads_after_click = 0
    clicked = False
    content = form.content

    def click(**_):
        nonlocal clicked
        clicked = True

    def read():
        nonlocal now, reads_after_click
        if clicked:
            reads_after_click += 1
            now = 1
            if reads_after_click == 2:
                form.move('Employer questions')
        return content()

    button.click.side_effect = click
    monkeypatch.setattr(form, 'content', read)
    monkeypatch.setattr(live, 'monotonic', lambda: now)

    assert source.observe().url == URL + '/apply/role-requirements'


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


def deliver(tmp_path, form, answers=None, browser=None, *, existing_document=None, provider=None,
            reconcile=None, stop_at='apply_claim', resume_bytes=b'checked bytes', manual_override=False):
    write_ai_config(tmp_path)
    with live.JobsDBSource(JOB, tmp_path, browser=browser) as source:
        source.page = form
        source.reconcile = reconcile or (lambda filename, ref: dict(applied=False, material=any(
            d['name'] == filename for d in form.docs), url=URL))
        if stop_at == 'submit':
            source.submit = Mock(side_effect=live.DeliveryStopped('测试停在提交前'))
        delivery_stop = stop_before_apply_claim() if stop_at == 'apply_claim' else nullcontext()
        with closing(ledger.connect_writer(storage.initialize(tmp_path))) as db, delivery_stop:
            authorize_delivery(db)
            return run_delivery(db, platform='jobsdb', platform_job_id=JOB, source=source,
                                filename=CV, resume_bytes=resume_bytes, answers=answers or {},
                                existing_document=existing_document, ai_provider=provider or FakeAI(),
                                manual_override=manual_override)


class ProfileForm(Form):
    def __init__(self, *labels):
        super().__init__(review_id=None)
        self.labels = labels
        self.now = 0.0
        self.screen_title = 'Update Jobsdb Profile'
        self.screen_text = 'Complete your profile'
        self.profile_enabled = lambda **_: True
        self.profile_scroll = Mock()
        self.profile_scroll_bottom = Mock()
        self.profile_click = Mock(side_effect=lambda **_: self.move(live.REVIEW))

    def wait_for_timeout(self, milliseconds):
        self.now = round(self.now + milliseconds / 1000, 3)

    def locator(self, selector):
        if selector == 'html':
            def evaluate(script, **_):
                if 'scrollTo' in script:
                    return self.profile_scroll_bottom()
                return self.screen_title, self.screen_text

            return Mock(evaluate=evaluate)
        return super().locator(selector)

    def get_by_role(self, role, *, name=None, **kwargs):
        if role == 'button' and self.step == live.PROFILE and name != live.FINAL:
            labels = [label for label in self.labels if name is None or name.fullmatch(label)]
            button = Mock()
            button.filter.return_value = button
            button.count.return_value = len(labels)
            button.evaluate_all.return_value = labels
            if name == live.CONTINUE:
                button.evaluate_all.side_effect = lambda script: '' if 'aria-describedby' in script else labels
            button.is_enabled.side_effect = self.profile_enabled
            button.scroll_into_view_if_needed.side_effect = self.profile_scroll
            button.click.side_effect = self.profile_click if len(labels) == 1 else PatchrightTimeout(
                'Profile continue button has no unique match')
            return button
        return super().get_by_role(role, name=name, **kwargs)


@pytest.mark.parametrize('labels', [
    ('CoN\u200btinue',), ('Next',), ('SAVE\ufeff and con\u2060tinue',), ('下\u200d一步',), ('繼續',),
    ('Continue', 'Next'),
])
def test_profile_continue_accepts_label_variants_and_requires_unique_match(tmp_path, labels):
    form = ProfileForm(*labels)
    result = deliver(tmp_path, form)

    if len(labels) == 1:
        assert result['reason'] == APPLY_CLAIM_STOP
        assert result['evidence']['upload']['platform_ref'] == 'new'
        form.profile_click.assert_called_once()
    else:
        assert result['reason'] == '继续按钮不唯一，候选文案=["Continue", "Next"]'
        assert result['claims'] == ['upload'] and result['evidence'] == {}
        form.profile_click.assert_not_called()


@pytest.mark.parametrize('enabled_after_scroll', [False, True], ids=['stays-disabled', 'becomes-enabled'])
def test_profile_continue_scrolls_and_waits_at_most_15_seconds_for_enabled(tmp_path, monkeypatch, enabled_after_scroll):
    form = ProfileForm('Continue')
    form.screen_text = 'Please enter your phone number. ' + '必填' * 100
    form.profile_enabled = lambda **_: enabled_after_scroll and form.profile_scroll.called and form.now >= 0.4
    advance = form.profile_click.side_effect

    def click(**kwargs):
        if not form.profile_enabled():
            raise PatchrightTimeout('button is not enabled')
        advance(**kwargs)

    form.profile_click.side_effect = click
    monkeypatch.setattr(live, 'monotonic', lambda: form.now)
    result = deliver(tmp_path, form)

    if enabled_after_scroll:
        assert result['reason'] == APPLY_CLAIM_STOP
        assert result['evidence']['upload']['platform_ref'] == 'new'
        assert form.now == 0.4
        form.profile_click.assert_called_once()
    else:
        reason = f'继续按钮保持禁用，已等待 15.0 秒，按钮文案=["Continue"]，可见提示前 200 字={form.screen_text[:200]}'
        assert result['reason'] == result['attempt']['detail']['observed']['trigger'] == reason
        assert form.now == 15 and result['claims'] == ['upload'] and result['evidence'] == {}
        form.profile_click.assert_not_called()
    form.profile_scroll.assert_called_once()


@pytest.mark.parametrize('transition', ['review-before-url', 'review-with-stale-next-step',
                                         'delayed-review-url', 'url-with-stale-nav',
                                         'unknown-route', 'no-transition'])
def test_profile_transition_can_use_review_controls_before_url_updates(tmp_path, monkeypatch, transition):
    class SubmittableProfile(ProfileForm, SubmittableForm):
        def locator(self, selector):
            if (transition == 'review-with-stale-next-step' and self.url == URL + '/apply/profile'
                    and selector == live.STEPS + ' button'):
                return Mock(all_inner_texts=Mock(return_value=[live.DOCUMENTS, live.PROFILE,
                                                               'Employer questions', live.REVIEW]))
            if selector == live.QUESTIONS + ':visible':
                return Mock(first=Mock(count=Mock(return_value=0)))
            if (transition == 'url-with-stale-nav' and self.url == URL + '/apply/review'
                    and selector == live.STEPS + ' [aria-current="step"]'):
                return Mock(count=Mock(return_value=1), inner_text=Mock(return_value=live.PROFILE),
                            all_inner_texts=Mock(return_value=[live.PROFILE]))
            return super().locator(selector)

        def wait_for_timeout(self, milliseconds):
            super().wait_for_timeout(milliseconds)
            if transition == 'delayed-review-url' and self.now >= 0.4:
                self.move(live.REVIEW)

    form = SubmittableProfile('Continue', 'Complete profile')
    form.screen_text = 'Profile page. ' + '资料' * 160
    monkeypatch.setattr(live, 'WAIT_PROFILE_SECONDS', 1)
    monkeypatch.setattr(live, 'monotonic', lambda: form.now)

    def advance(**_):
        if transition in ('review-before-url', 'review-with-stale-next-step', 'delayed-review-url'):
            form.step = live.REVIEW  # The review controls load while the address still shows /profile.
        elif transition == 'url-with-stale-nav':
            form.move(live.REVIEW)
        elif transition == 'unknown-route':
            form.step = live.REVIEW
            form.url = URL + '/apply/unrecognised'

    form.profile_click.side_effect = advance
    result = deliver(tmp_path, form, stop_at=None if transition == 'delayed-review-url' else 'apply_claim')

    if transition in ('no-transition', 'unknown-route'):
        step = live.PROFILE if transition == 'no-transition' else '未识别'
        buttons = '["Continue", "Complete profile"]' if transition == 'no-transition' else '["Continue"]'
        reason = (f'资料页点击 Continue 后未进入复核页，已等待 1.0 秒，最后 URL 为 {form.url}，步骤为 {step}，'
                  f'页面标题={form.screen_title}，可见按钮={buttons}，'
                  f'首屏可见文本前 300 字={form.screen_text[:300]}')
        assert result['reason'] == result['attempt']['detail']['observed']['trigger'] == reason
        assert result['attempt']['stage'] == 'materials' and result['evidence'] == {}
        with closing(ledger.connect_writer(storage.initialize(tmp_path))) as db:
            assert dict(db.execute('SELECT action, used_outbound FROM authorization')) == {'upload': 1, 'apply': 0}
    elif transition == 'delayed-review-url':
        assert result['status'] == 'SUBMITTED'
        assert result['evidence']['apply']['platform_ref'] == URL + '/apply/success'
        assert result['evidence']['upload']['platform_ref'] == 'new'
        assert form.now == 0.4 and form.actions.count('submit') == 1
    else:
        assert result['reason'] == APPLY_CLAIM_STOP
        assert result['evidence']['upload']['platform_ref'] == 'new'
        assert form.now == 0
    assert result['claims'] == (['apply', 'upload'] if transition == 'delayed-review-url' else ['upload'])
    form.profile_click.assert_called_once()


def test_profile_continue_retries_after_scrolling_to_bottom_and_waiting_enabled(tmp_path, monkeypatch):
    form = ProfileForm('Continue', 'Back', 'Add role')
    monkeypatch.setattr(live, 'monotonic', lambda: form.now)
    form.profile_enabled = lambda **_: (not form.profile_click.called or
                                        (form.profile_scroll_bottom.called and form.now >= 15.4))

    def advance(**_):
        if form.profile_click.call_count == 2 and form.profile_enabled():
            form.move(live.REVIEW)

    form.profile_click.side_effect = advance
    result = deliver(tmp_path, form)

    assert form.profile_click.call_count == 2
    form.profile_scroll_bottom.assert_called_once()
    assert form.now == 15.4
    assert result['evidence']['upload']['platform_ref'] == 'new'


@pytest.mark.parametrize('advance_on', [2, 3], ids=['second-click', 'third-click'])
def test_profile_lost_click_is_retried_every_five_seconds(tmp_path, monkeypatch, advance_on):
    form = ProfileForm('Continue', 'Back', 'Add role')
    monkeypatch.setattr(live, 'monotonic', lambda: form.now)

    def click(**_):
        if form.profile_click.call_count >= advance_on:
            form.move(live.REVIEW)

    form.profile_click.side_effect = click
    result = deliver(tmp_path, form)

    assert form.profile_click.call_count == advance_on
    assert form.now == 5 * (advance_on - 1)
    assert [item['click'] for item in result['attempt']['detail']['profile_transition']] == list(
        range(1, advance_on + 1))
    assert result['evidence']['upload']['platform_ref'] == 'new'
    assert result['claims'] == ['upload']


def test_profile_invalid_fields_stop_immediately_without_recording_values(tmp_path, monkeypatch, offline_dom):
    class InvalidProfile(ProfileForm):
        def locator(self, selector):
            if selector == ':is(input,select,textarea):invalid':
                return offline_dom.locator(selector)
            return super().locator(selector)

    offline_dom.set_content('')
    form = InvalidProfile('Continue')
    monkeypatch.setattr(live, 'monotonic', lambda: form.now)
    form.profile_click.side_effect = lambda **_: offline_dom.set_content(
        '<label>Email owner@example.test<input type=email value=private-invalid-value></label>'
        '<label>Phone +852 1234 5678<input required></label>'
        '<label hidden>Hidden label<input id=country required></label><label for=country>Country</label>'
        + ''.join(f'<label>Field {i}<input required></label>' for i in range(4))
    )

    result = deliver(tmp_path, form)

    assert result['reason'] == (
        '资料页有 7 个必填项未完成：Email [redacted]、Phone [redacted]、Country、Field 0、Field 1、Field 2'
    )
    form.profile_click.assert_called_once()
    assert form.now == 0 and result['claims'] == ['upload'] and result['evidence'] == {}
    diagnostic, = result['attempt']['detail']['profile_transition']
    assert diagnostic['invalid_count'] == 7
    assert diagnostic['invalid_labels'] == ['Email [redacted]', 'Phone [redacted]', 'Country',
                                             'Field 0', 'Field 1', 'Field 2']
    assert 'private-invalid-value' not in dumps(result)


def test_profile_timeout_records_every_retry_at_five_second_intervals(tmp_path, monkeypatch, offline_dom):
    hint = 'Please complete your profile. ' + 'Required ' * 30
    offline_dom.set_content(
        '<main><div>Unrelated page text</div><section hidden aria-label="Review and submit">'
        '<button>Submit application</button></section>'
        f'<footer><p>{hint}</p><button>Continue</button><button>Back</button></footer></main>'
    )

    class StationaryProfile(ProfileForm):
        def get_by_role(self, role, *, name=None, **kwargs):
            if self.step == live.PROFILE:
                if role in ('region', 'heading') or name == live.FINAL:
                    return offline_dom.get_by_role(role, name=name, **kwargs)
                if name == live.CONTINUE:
                    loc = super().get_by_role(role, name=name, **kwargs)
                    loc.evaluate_all = offline_dom.get_by_role(role, name=name).evaluate_all
                    return loc
            return super().get_by_role(role, name=name, **kwargs)

    form = StationaryProfile('Continue', 'Back', 'Add role', 'Add education')
    monkeypatch.setattr(live, 'monotonic', lambda: form.now)
    form.profile_click.side_effect = None

    result = deliver(tmp_path, form)

    assert form.now == 90 and form.profile_click.call_count == 4
    assert result['reason'].startswith('资料页点击 Continue 后未进入复核页，已等待 90.0 秒')
    detail = result['attempt']['detail']
    assert [item['click'] for item in detail['profile_transition']] == [1, 2, 3, 4]
    assert detail['profile_transition'] == [
        dict(click=click, url=URL + '/apply/profile', progress_step=live.PROFILE,
             review_panel_present=True, review_panel_visible=False,
             submit_button_present=True, submit_button_visible=False,
             invalid_count=0, invalid_labels=[], continue_hint=hint.strip()[:200])
        for click in (1, 2, 3, 4)
    ]
    assert detail['profile_transition'] == loads((Path(detail['evidence_path']) / 'result.json').read_text())[
        'profile_transition'
    ]


def test_visible_review_panel_on_profile_verifies_material_but_cannot_submit(tmp_path, monkeypatch, offline_dom):
    class PanelProfile(ProfileForm, SubmittableForm):
        def get_by_role(self, role, *, name=None, **kwargs):
            if self.url == URL + '/apply/profile' and (role in ('region', 'heading') or name == live.FINAL):
                return offline_dom.get_by_role(role, name=name, **kwargs)
            return super().get_by_role(role, name=name, **kwargs)

    offline_dom.set_content('')
    form = PanelProfile('Continue')
    monkeypatch.setattr(live, 'monotonic', lambda: form.now)
    monkeypatch.setattr(live, 'WAIT_FORM_SECONDS', 1)

    def show_review(**_):
        form.step = live.REVIEW
        offline_dom.set_content('<main><section aria-label="Review and submit">Documents included</section></main>')

    form.profile_click.side_effect = show_review
    result = deliver(tmp_path, form, stop_at=None)

    assert result['evidence']['upload']['platform_ref'] == 'new'
    assert result['reason'].startswith('复核区已出现，但 URL 未进入同岗 /apply/review，已停止提交')
    assert form.url == URL + '/apply/profile' and 'submit' not in form.actions
    diagnostic, = result['attempt']['detail']['profile_transition']
    assert diagnostic['reason'] == '复核区已出现' and diagnostic['review_panel_visible']
    assert not diagnostic['submit_button_visible']
    form.profile_click.assert_called_once()


@pytest.mark.parametrize('obstruction', ['already-open', 'appears-after-click', 'unmarked-overlay'])
def test_profile_stops_on_blocking_prompt_without_dismissing_it(tmp_path, monkeypatch, offline_dom, obstruction):
    class BlockedProfile(ProfileForm):
        def locator(self, selector):
            if selector == live.BLOCKING_PROMPT and self.step == live.PROFILE:
                return offline_dom.locator(selector)
            return super().locator(selector)

    prompt = 'Complete your profile before continuing.'
    form = BlockedProfile('Continue', 'Complete your profile', 'Cancel')
    form.screen_text = prompt
    dialog = f'<section role="alertdialog" aria-modal="true">{prompt}<button>Cancel</button></section>'
    offline_dom.set_content(dialog if obstruction == 'already-open' else '')
    raw_error = 'dialog intercepts pointer events'
    form.profile_click.side_effect = PatchrightTimeout(raw_error)
    if obstruction == 'appears-after-click':
        form.profile_click.side_effect = lambda **_: offline_dom.set_content(dialog)
    monkeypatch.setattr(live, 'WAIT_FORM_SECONDS', 1)
    monkeypatch.setattr(live, 'monotonic', lambda: form.now)

    result = deliver(tmp_path, form)

    if obstruction == 'unmarked-overlay':
        reason = (f'继续按钮点击超时，已等待 0.0 秒，最后 URL 为 {URL}/apply/profile，步骤为 {live.PROFILE}，'
                  f'页面标题={form.screen_title}，可见按钮=["Continue", "Complete your profile", "Cancel"]，'
                  f'首屏可见文本前 300 字={prompt}\n{raw_error}')
    else:
        reason = f'申请页面出现遮挡提示，URL={URL}/apply/profile，可见提示前 200 字={prompt}Cancel'
    assert result['reason'] == result['attempt']['detail']['observed']['trigger'] == reason
    assert result['claims'] == ['upload'] and result['evidence'] == {} and form.now == 0
    assert form.profile_click.call_count == (0 if obstruction == 'already-open' else 1)
    assert form.step == live.PROFILE
    assert offline_dom.locator('button').count() == int(obstruction != 'unmarked-overlay')


def test_unstable_page_content_stops_after_three_reads_with_original_error(tmp_path, monkeypatch):
    form = Form()
    content = form.content
    errors = Mock(side_effect=[PatchrightError(CONTENT_NAVIGATION_ERROR), *[
        BrowserError('Page.content: Cannot find context with specified id') for _ in range(2)
    ]])
    form.content = lambda: errors() if form.url == URL + '/apply' else content()
    backoff = Mock()
    monkeypatch.setattr(jobsdb_apply, 'sleep', backoff)
    reconcile = Mock()

    result = deliver(tmp_path, form, reconcile=reconcile)

    assert result['status'] == 'STOPPED' and result['reason'] == CONTENT_NAVIGATION_ERROR
    assert result['claims'] == [] and result['evidence'] == {} and form.actions == []
    assert errors.call_count == 3 and backoff.call_args_list == [call(0.1), call(0.2)]
    reconcile.assert_not_called()


@pytest.mark.parametrize('receipt_appears', [True, False], ids=['delayed-receipt', 'read-only-reconcile'])
def test_submit_rechecks_delayed_receipt_and_records_final_page(tmp_path, monkeypatch, receipt_appears):
    class DelayedReceipt(SubmittableForm):
        now = 0.0

        def __init__(self):
            super().__init__()
            self.waits = []
            self.reads = []

        def click_submit(self):
            assert self.url == URL + '/apply/review'
            self.actions.append('submit')

        def get_by_text(self, text, **kwargs):
            if self.actions[-1:] == ['submit'] and hasattr(text, 'fullmatch') and text.fullmatch('Application submitted'):
                receipt = Mock()
                receipt.filter.return_value.first.wait_for.side_effect = self.wait_for_receipt
                return receipt
            return super().get_by_text(text, **kwargs)

        def wait_for_receipt(self, *, state, timeout):
            assert state == 'visible'
            self.waits.append(timeout)
            if len(self.waits) == 2 and receipt_appears:
                self.now += 2
                self.url = URL + '/apply/success'
                return
            self.now += timeout / 1000
            raise PatchrightTimeout('receipt still pending')

        def locator(self, selector):
            if selector == 'body':
                self.reads.append(self.url)
                text = 'Application submitted' if self.url.endswith('/success') else 'Review and submit'
                return Mock(inner_text=Mock(return_value=text))
            return super().locator(selector)

    form = DelayedReceipt()
    monkeypatch.setattr(live, 'monotonic', lambda: form.now)
    reconcile = Mock(return_value=dict(applied=True, source='job_detail', url=URL, marker='You applied on 3 Dec 2026'))

    result = deliver(tmp_path, form, stop_at=None, reconcile=reconcile)

    final_url = URL + ('/apply/success' if receipt_appears else '/apply/review')
    evidence = dict(platform_ref=final_url) if receipt_appears else None
    assert result['submit'] == dict(url=final_url, judge_submit=evidence,
                                    reason='' if receipt_appears else '没有成功文案行',
                                    visible_text='Application submitted' if receipt_appears else 'Review and submit')
    assert result['status'] == 'SUBMITTED' and result['evidence'].get('apply') == evidence
    assert form.waits == [3000, 7000] and form.reads == [URL + '/apply/review', final_url]
    assert form.actions.count('submit') == 1
    if receipt_appears:
        reconcile.assert_not_called()
        assert result['attempt']['detail']['submit'] == result['submit']
    else:
        reconcile.assert_called_once_with(CV, 'new')
        assert result['attempt']['detail']['observed']['submit'] == result['submit']


@pytest.fixture
def repair_upload(tmp_path, monkeypatch, capsys):
    resume, answers = tmp_path / CV, tmp_path / 'answers.json'
    resume.write_bytes(b'checked bytes')
    answers.write_text('{}')
    (tmp_path / 'delivery.json').write_text(dumps(dict(document=LIBRARY_ID)))
    write_ai_config(tmp_path)
    fake_codex(monkeypatch)
    argv = ['--data-dir', str(tmp_path), '--job', JOB]

    def run(form, *, reconcile_attempt=None, reconcile_error=None, mode='--repair-uploads'):
        source = live.JobsDBSource(JOB, tmp_path)
        source.page = form
        source.reconcile = Mock(return_value=dict(applied=False, material=True, url=URL), side_effect=reconcile_error)
        monkeypatch.setattr(cli, 'JobsDBSource', lambda *_: source)
        args = (['--reconcile-only', str(reconcile_attempt)] if reconcile_attempt is not None
                else ['--resume', str(resume), '--answers', str(answers), mode])
        code = cli.main(argv + args)
        return code, loads(capsys.readouterr().out), source

    def pending(*, configured=True):
        failed_form = ProfileForm('Continue', 'Next')
        if configured:
            failed_form.docs = [dict(name=CV, value=LIBRARY_ID)]
        else:
            (tmp_path / 'delivery.json').unlink()
        failed = deliver(tmp_path, failed_form, existing_document=LIBRARY_ID if configured else None, stop_at=None)
        assert failed['claims'] == ['upload'] and failed['evidence'] == {}
        original_id = failed['attempt']['id']
        code, result, source = run(Form(), reconcile_attempt=original_id)
        assert code == 1 and result['attempt']['detail']['observed']['platform']['applied'] is False
        assert source.page.actions == [] and result['evidence'] == {}
        return original_id, result['attempt']['id']

    with closing(ledger.connect_writer(storage.initialize(tmp_path))) as db:
        yield db, run, pending


def test_repair_upload_confirms_original_claim_then_submits(repair_upload, monkeypatch):
    db, run, pending = repair_upload
    original_id, reconcile_id = pending()
    # The pending claim and read-only reconciliation can predate acquisition diagnostics.
    db.execute("UPDATE delivery_attempt SET detail_json=json_remove(detail_json, '$.acquired_claims')")
    key = dict(platform='jobsdb', platform_job_id=JOB)
    original_claim = db.execute('SELECT claimed_at FROM claim WHERE step="upload"').fetchone()[0]
    claim_step = ledger.claim_step

    def claim_after_evidence(conn, **kwargs):
        assert kwargs['step'] == 'apply'
        assert ledger.status(conn, **key)['evidence']['upload']['platform_ref'] == LIBRARY_ID
        return claim_step(conn, **kwargs)

    monkeypatch.setattr(ledger, 'claim_step', claim_after_evidence)
    form = SubmittableForm(review_id=LIBRARY_ID)
    form.docs = [dict(name=CV, value=LIBRARY_ID)]
    code, result, source = run(form)

    assert (code, result['status']) == (0, 'SUBMITTED'), result['reason']
    assert form.actions == ['select ' + LIBRARY_ID, 'Continue', 'Continue', 'submit']
    assert result['evidence']['apply']['platform_ref'] == URL + '/apply/success'
    assert dict(db.execute('SELECT action, used_outbound FROM authorization')) == {'upload': 1, 'apply': 1}
    assert db.execute('SELECT claimed_at FROM claim WHERE step="upload"').fetchone()[0] == original_claim
    assert result['attempt']['detail']['upload_repair'] == dict(
        message='补证路径', claim_attempt_id=original_id, reconcile_attempt_id=reconcile_id,
        platform_ref=LIBRARY_ID,
    )
    source.reconcile.assert_not_called()


def test_repair_upload_stops_on_review_filename_mismatch(repair_upload, monkeypatch):
    db, run, pending = repair_upload
    original_id, _ = pending()
    claim_step = Mock(wraps=ledger.claim_step)
    record_evidence = Mock(wraps=ledger.record_evidence)
    monkeypatch.setattr(ledger, 'claim_step', claim_step)
    monkeypatch.setattr(ledger, 'record_evidence', record_evidence)
    form = SubmittableForm(review_id=LIBRARY_ID, review_files=('wrong.txt',))
    form.docs = [dict(name=CV, value=LIBRARY_ID)]
    code, result, _ = run(form)

    assert (code, result['status'], result['reason']) == (1, 'STOPPED', '复核页文件不匹配')
    assert form.actions == ['select ' + LIBRARY_ID, 'Continue', 'Continue']
    assert result['review']['filename_count'] == 0 and result['review']['other_filenames'] == ['wrong.txt']
    assert result['attempt']['detail']['upload_repair']['claim_attempt_id'] == original_id
    assert result['claims'] == ['upload'] and result['evidence'] == {}
    assert dict(db.execute('SELECT action, used_outbound FROM authorization')) == {'upload': 1, 'apply': 0}
    claim_step.assert_not_called()
    record_evidence.assert_not_called()


def test_repair_upload_mode_does_nothing_without_pending_claim(repair_upload):
    db, run, _ = repair_upload
    authorize_delivery(db)
    form = SubmittableForm(review_id=LIBRARY_ID)
    form.docs = [dict(name=CV, value=LIBRARY_ID)]
    code, result, source = run(form)

    assert (code, result['status'], result['claims'], result['evidence']) == (1, 'STOPPED', [], {})
    assert result['reason'] == '没有可补证的未取证 upload 占位'
    assert result['attempt'] is None and not ledger.attempt_history(db, platform='jobsdb', platform_job_id=JOB)
    assert form.url == 'about:blank' and form.actions == []
    assert dict(db.execute('SELECT action, used_outbound FROM authorization')) == {'upload': 0, 'apply': 0}
    source.reconcile.assert_not_called()


def test_repair_upload_reuses_recorded_document_without_config(repair_upload):
    db, run, pending = repair_upload
    original_id, _ = pending(configured=False)
    form = SubmittableForm(review_id='new')
    form.docs = [dict(name=CV, value='new')]
    code, result, _ = run(form)

    assert (code, result['status']) == (0, 'SUBMITTED'), result['reason']
    assert form.actions == ['select new', 'Continue', 'Continue', 'submit']
    assert result['evidence']['upload']['platform_ref'] == 'new'
    assert result['attempt']['detail']['upload_repair']['claim_attempt_id'] == original_id
    assert dict(db.execute('SELECT action, used_outbound FROM authorization')) == {'upload': 1, 'apply': 1}


def test_repair_upload_does_not_use_confirmation_before_failed_reconciliation(repair_upload):
    db, run, pending = repair_upload
    original_id, _ = pending()
    code, result, _ = run(Form(), reconcile_attempt=original_id, reconcile_error=RuntimeError('登录不可用'))
    assert (code, result['status']) == (1, 'UNKNOWN')
    form = SubmittableForm(review_id=LIBRARY_ID)
    form.docs = [dict(name=CV, value=LIBRARY_ID)]
    code, result, source = run(form)

    assert (code, result['status'], result['reason']) == (1, 'STOPPED', '已有未取证占位')
    assert form.url == 'about:blank' and form.actions == []
    assert result['claims'] == ['upload'] and result['evidence'] == {}
    assert dict(db.execute('SELECT action, used_outbound FROM authorization')) == {'upload': 1, 'apply': 0}
    source.reconcile.assert_called_once()


class QuestionnaireForm(Form):
    def __init__(self, dom):
        super().__init__(question=True)
        self.dom = dom

    def questionnaire_answered(self):
        return self.dom.locator('input:checked, select option:checked:not([value=""])').count() > 0

    def locator(self, selector):
        if self.step == 'Employer questions' and (
            selector == live.QUESTIONS or selector.startswith(('[name=', 'main :is'))
        ):
            return self.dom.locator(selector)
        return super().locator(selector)


class OptionsForm(Form):
    def __init__(self, *, checkbox=('Spoken languages?', ('Cantonese', 'English', 'Mandarin'))):
        super().__init__(question=True)
        self.groups = {}
        for name, kind, title, labels in (
            ('questionnaire.q2', 'radio', 'Available location?', ['Hong Kong', 'Singapore']),
            ('questionnaire.q3', 'checkbox', *checkbox),
        ):
            group = Mock()
            group.first.evaluate.side_effect = (
                lambda script, arg=None, k=kind, t=title: k if script == 'e => e.type' else t
            )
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


class TextForm(Form):
    def __init__(self, *, inline=False):
        super().__init__(question=not inline)
        self.inline = inline
        self.question_names = [Q, SHORT_TEXT, LONG_TEXT]
        self.short_kind = 'text'
        self.text_values = {SHORT_TEXT: '旧', LONG_TEXT: 'Previous\nanswer'}
        self.text_writes = []

    def fill_text(self, name, value):
        self.text_writes.append((name, value))
        self.text_values[name] = value

    def locator(self, selector):
        if selector in (f'[name="{SHORT_TEXT}"]', f'[name="{LONG_TEXT}"]'):
            name = loads(selector.removeprefix('[name=')[:-1])
            group = Mock()
            group.count.return_value = 1
            kind, label, max_length = (
                (self.short_kind, 'Summary?', 3) if name == SHORT_TEXT else ('textarea', 'Experience?', -1)
            )

            def evaluate(script, arg=None):
                if script == 'e => e.type':
                    return kind
                if script == 'e => e.maxLength':
                    return max_length
                assert 'e.labels' in script and arg is True
                return label

            group.first.evaluate.side_effect = evaluate
            group.first.input_value.side_effect = lambda: self.text_values[name]
            group.fill.side_effect = lambda value: self.fill_text(name, value)
            return group
        loc = super().locator(selector)
        if selector == live.QUESTIONS and loc.count.return_value:
            loc.evaluate_all.return_value = self.question_names
        return loc


def questionnaire_provider(response):
    provider = Mock()
    reply = response if isinstance(response, Exception) else dumps(response, ensure_ascii=False)
    provider.complete.side_effect = [FakeAI().response, reply]
    return provider


def test_questionnaire_keeps_first_duplicate_and_ignores_empty_labels(tmp_path, caplog):
    form = OptionsForm()
    name = 'questionnaire.q3'
    controls = form.groups[name].all.return_value
    for label in ('', 'Cantonese'):
        control = Mock()
        control.evaluate.return_value = label
        control.get_attribute.return_value = 'checkbox'
        control.is_checked.return_value = False
        controls.append(control)
    source = live.JobsDBSource(JOB, tmp_path)
    source.page = form

    assert source.observe().questions[name] == ['Cantonese', 'English', 'Mandarin']
    assert name in caplog.text and '重复选项' in caplog.text
    answers = {Q: 'Yes', 'questionnaire.q2': 'Hong Kong', name: ['Cantonese']}
    with pytest.raises(live.DeliveryStopped, match='问卷选项不匹配'):
        source.answer({name: [''], Q: 'Yes', 'questionnaire.q2': 'Hong Kong'})
    assert source.answer(answers) == answers
    assert controls[0].is_checked()
    for ignored in controls[-2:]:
        ignored.set_checked.assert_not_called()


def test_questionnaire_select_picks_first_usable_option_index(tmp_path, monkeypatch):
    form = Form(question=True)
    form.select_labels = ['', '', 'Yes', 'Yes', 'No']
    locate = form.locator
    selected = []

    def controls(selector):
        loc = locate(selector)
        if selector == f'[name="{Q}"]':
            choose = loc.select_option.side_effect

            def record(*, index):
                selected.append(index)
                choose(index=index)

            loc.select_option.side_effect = record
        return loc

    monkeypatch.setattr(form, 'locator', controls)
    source = live.JobsDBSource(JOB, tmp_path)
    source.page = form
    assert source.observe().questions == {Q: ['Yes', 'No']}
    assert source.answer({Q: 'Yes'}) == {Q: 'Yes'}
    assert selected == [2]


def test_ai_answers_select_radio_and_checkbox_in_one_page_batch(tmp_path):
    form = OptionsForm()
    provider = questionnaire_provider({'answers': {'1': 'Yes', '2': 'Hong Kong', '3': ['English', 'Cantonese']}})

    result = deliver(tmp_path, form, provider=provider)

    assert result['reason'] == APPLY_CLAIM_STOP
    assert result['claims'] == ['upload'] and form.step == live.REVIEW
    assert form.answer == 'Yes'
    selected = [[c.evaluate.return_value for c in group.all.return_value if c.is_checked()]
                for group in form.groups.values()]
    assert selected == [['Hong Kong'], ['Cantonese', 'English']]
    assert provider.complete.call_count == 2  # One gate review and one questionnaire batch.
    payload = loads(provider.complete.call_args.args[0][1]['content'])
    facts = loads(provider.complete.call_args_list[0].args[0][1]['content'])['facts']
    assert len(facts) == 6 and all(not group['rows'] for group in facts)
    assert payload == dict(job={'title': 'Engineer', 'company': 'Company'}, jd=JD, facts=facts,
                          resume_text='checked bytes', resume_truncated=False, items=[
        dict(id='1', label='Work eligibility?', type='select-one', options=['Yes', 'No']),
        dict(id='2', label='Available location?', type='radio', options=['Hong Kong', 'Singapore']),
        dict(id='3', label='Spoken languages?', type='checkbox', options=['Cantonese', 'English', 'Mandarin']),
    ])


@pytest.mark.parametrize('manual_override', [False, True], ids=['gate', 'manual-override'])
def test_ai_selects_only_programming_languages_supported_by_resume(tmp_path, monkeypatch, manual_override):
    question = 'Which of the following programming languages are you experienced in?'
    options = ['Python', 'Java', 'C/C++', 'None of these']
    form = OptionsForm(checkbox=(question, options))
    evidence = 'Built a reconciliation tool using Python.'
    body = evidence + '\n' + '歷' * 12_000 + '\nJava project outside the provided text.'
    extract = Mock(wraps=jobsdb_apply.extract_resume_text)
    monkeypatch.setattr(jobsdb_apply, 'extract_resume_text', extract)
    provider = Mock()

    def complete(messages):
        if not manual_override and provider.complete.call_count == 1:
            return FakeAI().response
        payload = loads(messages[1]['content'])
        if (evidence in payload.get('resume_text', '')
                and '公共简历事实优先' in messages[0]['content']
                and '有明确证据支持的选项必须选择' in messages[0]['content']
                and '不得猜测未获证实的语言、证书或年限' in messages[0]['content']):
            return dumps({'answers': {'1': ['Python']}})
        return dumps({'escalation': {'id': '1', 'reason': '缺少选项中任一编程语言的实际使用经历'}})

    provider.complete.side_effect = complete
    result = deliver(tmp_path, form, {Q: 'Yes', 'questionnaire.q2': 'Hong Kong'},
                     provider=provider, resume_bytes=body.encode(), manual_override=manual_override)

    assert provider.complete.call_count == (1 if manual_override else 2)
    answer = loads(provider.complete.call_args.args[0][1]['content'])
    assert answer.get('resume_text', '').splitlines()[:1] == [evidence]
    assert answer['resume_text'] == body[:12_000] and answer['resume_truncated'] is True
    if not manual_override:
        gate = loads(provider.complete.call_args_list[0].args[0][1]['content'])
        for key in ('resume_text', 'resume_truncated', 'facts'):
            assert answer[key] == gate[key]
    assert answer['items'] == [dict(id='1', label=question, type='checkbox', options=options)]
    extract.assert_called_once_with(CV, body.encode())
    assert result['reason'] == APPLY_CLAIM_STOP
    controls = form.groups['questionnaire.q3'].all.return_value
    assert [control.evaluate.return_value for control in controls if control.is_checked()] == ['Python']


@pytest.mark.parametrize('inline', [False, True], ids=['separate', 'inline'])
def test_ai_fills_single_line_and_multiline_text_in_one_batch(tmp_path, inline):
    form = TextForm(inline=inline)
    short = '一😀'
    long = '  Northstar Ltd., 2029-04-08\n42 releases.  '
    provider = questionnaire_provider({'answers': {'1': 'Yes', '2': short, '3': long}})

    result = deliver(tmp_path, form, provider=provider)

    assert result['reason'] == APPLY_CLAIM_STOP
    assert result['claims'] == ['upload'] and form.step == live.REVIEW
    assert form.answer == 'Yes'
    assert form.text_writes == [(SHORT_TEXT, short), (LONG_TEXT, long)]
    assert form.text_values == {SHORT_TEXT: short, LONG_TEXT: long}
    assert provider.complete.call_count == 2
    payload = loads(provider.complete.call_args.args[0][1]['content'])
    assert payload['items'] == [
        dict(id='1', label='Work eligibility?', type='select-one', options=['Yes', 'No']),
        dict(id='2', label='Summary?', type='text', options=[], current_value='旧', max_length=3),
        dict(id='3', label='Experience?', type='text', options=[],
             current_value='Previous\nanswer', max_length=2000),
    ]


def test_configured_answers_take_priority_over_ai(tmp_path):
    form = OptionsForm()
    provider = questionnaire_provider({'answers': {'1': 'Hong Kong', '2': ['Cantonese']}})

    result = deliver(tmp_path, form, {Q: 'No'}, provider=provider)

    assert result['reason'] == APPLY_CLAIM_STOP
    assert form.answer == 'No' and form.answer_writes == ['No']
    assert provider.complete.call_count == 2
    payload = loads(provider.complete.call_args.args[0][1]['content'])
    assert [item['label'] for item in payload['items']] == ['Available location?', 'Spoken languages?']


def test_delivery_json_text_answer_takes_priority_over_ai(tmp_path):
    form = TextForm()
    resume = tmp_path / CV
    resume.write_bytes(b'checked bytes')
    (tmp_path / 'delivery.json').write_text(dumps({'resume': str(resume), 'answers': {SHORT_TEXT: '配置'}}))
    _, answers, _ = delivery_materials(tmp_path)
    provider = questionnaire_provider({'answers': {'1': 'Yes', '2': 'Generated\nanswer'}})

    result = deliver(tmp_path, form, answers, provider=provider)

    assert result['reason'] == APPLY_CLAIM_STOP
    assert form.text_writes == [(SHORT_TEXT, '配置'), (LONG_TEXT, 'Generated\nanswer')]
    payload = loads(provider.complete.call_args.args[0][1]['content'])
    assert [item['label'] for item in payload['items']] == ['Work eligibility?', 'Experience?']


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


def assert_questionnaire_stopped(tmp_path, form, result, reconcile, *, trace, expected_writes=0):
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
    ) + len(getattr(form, 'text_writes', ()))
    assert writes == expected_writes
    reconcile.assert_not_called()
    print(f"{trace}: claim_count={claims}, used_outbound={used}, state={stored['state']}, "
          f"stage={stored['stage']}, reason={stored['reason']}, control_writes={writes}, "
          f"reconcile_reads={reconcile.call_count}, page_reads={[c.args[0] for c in form.goto.call_args_list]}")
    return stored


@pytest.mark.parametrize('item_id, value, reason, trace', [
    ('2', '', '「Summary?」答案为空', '空值停手'),
    ('2', ' \t\n', '「Summary?」答案为空', '纯空白停手'),
    ('2', '一一😀', '「Summary?」答案超过 3 个 UTF-16 代码单元', '超长停手'),
    ('3', 'a' * 2001, '「Experience?」答案超过 2000 个 UTF-16 代码单元', '超过默认上限停手'),
    ('3', ['No'], '「Experience?」回答形式不符', '非字符串停手'),
], ids=['empty', 'whitespace', 'too-long', 'over-default', 'not-text'])
def test_invalid_ai_text_stops_without_writing_any_control(tmp_path, item_id, value, reason, trace):
    form = TextForm()
    form.goto = Mock(wraps=form.goto)
    reconcile = Mock(return_value=dict(applied=False, material=True, url=URL))
    answers = {'1': 'Yes', '2': '新', '3': 'New answer'}
    answers[item_id] = value
    provider = questionnaire_provider({'answers': answers})

    result = deliver(tmp_path, form, provider=provider, reconcile=reconcile)

    assert result['reason'] == f'问卷文本无效：{reason}'
    assert_questionnaire_stopped(tmp_path, form, result, reconcile, trace=trace)


def test_ai_text_readback_mismatch_stops_remaining_writes_before_claim(tmp_path):
    form = TextForm()
    form.answer = 'Yes'
    form.goto = Mock(wraps=form.goto)
    fill = form.fill_text
    form.fill_text = Mock(side_effect=lambda name, value: fill(name, '改写'))
    reconcile = Mock(return_value=dict(applied=False, material=True, url=URL))
    provider = questionnaire_provider({'answers': {'1': '新', '2': 'New answer'}})

    result = deliver(tmp_path, form, {Q: 'Yes'}, provider=provider, reconcile=reconcile)

    form.fill_text.assert_called_once_with(SHORT_TEXT, '新')
    assert form.text_values == {SHORT_TEXT: '改写', LONG_TEXT: 'Previous\nanswer'}
    assert result['reason'] == '答题后问卷或选值已变化'
    stored = assert_questionnaire_stopped(tmp_path, form, result, reconcile,
                                           trace='回读不一致停手', expected_writes=1)
    assert stored['detail']['questions'][SHORT_TEXT] == dict(
        label='Summary?', type='text', options=[], control_type='text', max_length=3,
    )
    inbox = create_app(tmp_path).test_client().get('/inbox').get_data(as_text=True)
    assert 'Summary?' in inbox and 'Experience?' in inbox and '<li>Yes</li>' in inbox
    assert '<li>max_length</li>' not in inbox


@pytest.mark.parametrize('preselected', [False, True], ids=['filled', 'preselected'])
def test_later_control_change_to_verified_text_stops_the_batch(tmp_path, preselected):
    form = TextForm()
    form.question_names = [SHORT_TEXT, Q, LONG_TEXT]
    form.goto = Mock(wraps=form.goto)
    summary = '旧' if preselected else '新'
    select, fill = form.select_answer, form.fill_text

    def select_option(label):
        select(label)
        form.text_values[SHORT_TEXT] = '改写'

    def fill_text(name, value):
        fill(name, value)
        if name == LONG_TEXT:
            form.text_values[SHORT_TEXT] = summary

    form.select_answer, form.fill_text = select_option, fill_text
    reconcile = Mock(return_value=dict(applied=False, material=True, url=URL))
    provider = questionnaire_provider({'answers': {'1': summary, '2': 'Yes', '3': 'New answer'}})

    result = deliver(tmp_path, form, provider=provider, reconcile=reconcile)

    assert form.text_writes == ([] if preselected else [(SHORT_TEXT, summary)])
    assert form.text_values[SHORT_TEXT] == '改写'
    assert result['reason'] == '答题后问卷或选值已变化'
    assert_questionnaire_stopped(tmp_path, form, result, reconcile,
                                 trace='已确认文本变化停手', expected_writes=1 if preselected else 2)


def test_text_control_type_change_stops_before_writing(tmp_path):
    form = TextForm()
    with live.JobsDBSource(JOB, tmp_path) as source:
        source.page = form
        assert source.observe().question_schema[SHORT_TEXT]['type'] == 'text'
        form.short_kind = 'textarea'

        with pytest.raises(live.DeliveryStopped, match='答题前问卷或选值已变化'):
            source.answer({Q: 'Yes', SHORT_TEXT: '新', LONG_TEXT: 'New answer'})

    assert form.answer_writes == [] and form.text_writes == []


def test_ai_out_of_range_stops_without_writing_any_control(tmp_path):
    form = OptionsForm()
    form.select_labels = ['', 'Yes', 'No', 'Yes']
    form.goto = Mock(wraps=form.goto)
    reconcile = Mock(return_value=dict(applied=True, url=URL))
    provider = questionnaire_provider({'answers': {'1': 'Yes', '2': 'Hong Kong', '3': ['Korean']}})

    result = deliver(tmp_path, form, provider=provider, reconcile=reconcile)

    assert result['reason'] == 'AI 作答无效：「Spoken languages?」选值不在允许集合'
    stored = assert_questionnaire_stopped(tmp_path, form, result, reconcile, trace='值不在允许集合')
    assert stored['detail']['questionnaire_warnings'] == [f"问卷控件 {Q} 含重复选项 'Yes'，保留首项"]
    payload = loads(provider.complete.call_args.args[0][1]['content'])
    assert payload['items'][0]['options'] == ['Yes', 'No']


def test_adjacent_question_title_reaches_ai_and_inbox(tmp_path, offline_dom):
    name = 'questionnaire.HK_Q_3034_V_2'
    title = 'Do you have the right to work in Hong Kong?'
    offline_dom.set_content(f'''<main><fieldset><legend> </legend>
        <p>{title}</p><p hidden>Hidden copy</p><div>
        <label><input type="radio" name="{name}" value="yes">Yes</label>
        <label><input type="radio" name="{name}" value="no">No</label>
        </div></fieldset></main>''')

    form = QuestionnaireForm(offline_dom)
    form.goto = Mock(wraps=form.goto)
    provider = questionnaire_provider({'answers': {'1': 'Maybe'}})
    reconcile = Mock(return_value=dict(applied=True, url=URL))

    result = deliver(tmp_path, form, provider=provider, reconcile=reconcile)

    assert result['reason'] == f'AI 作答无效：「{title}」选值不在允许集合'
    stored = assert_questionnaire_stopped(tmp_path, form, result, reconcile, trace='回退题面与选值校验')
    expected = dict(label=title, type='radio', options=['Yes', 'No'])
    assert stored['detail']['questions'] == {name: expected}
    assert loads(provider.complete.call_args.args[0][1]['content'])['items'] == [dict(id='1', **expected)]
    assert offline_dom.locator('input:checked').count() == 0
    inbox = create_app(tmp_path).test_client().get('/inbox').get_data(as_text=True)
    assert title in inbox and '<li>Yes</li>' in inbox and '<li>No</li>' in inbox


@pytest.mark.parametrize('legend, aria, label, adjacent, expected', [
    ('Legend title', 'Aria title', 'Label title', 'Nearby title', 'Legend title'),
    (' ', 'Aria title', 'Label title', 'Nearby title', 'Aria title'),
    ('', ' ', 'Label title', 'Nearby title', 'Label title'),
    ('', '', ' ', 'Nearby title', 'Nearby title'),
    ('', '', '', ' ', f'未识别题面：{Q}'),
])
def test_question_title_fallback_order(tmp_path, offline_dom, legend, aria, label, adjacent, expected):
    offline_dom.set_content(f'''<main><fieldset><legend>{legend}</legend>
        <p id="title" hidden>{aria}</p><p>{adjacent}</p><div role="group">
        <label>{label}<select name="{Q}" aria-labelledby="missing title">
        <option value="yes">Yes</option><option value="no">No</option>
        </select></label></div></fieldset></main>''')
    source = live.JobsDBSource(JOB, tmp_path)
    source.page = QuestionnaireForm(offline_dom)

    assert source.observe().question_schema == {Q: dict(label=expected, type='select-one', options=['Yes', 'No'])}


def test_titleless_visa_question_uses_options_and_public_facts(tmp_path, offline_dom):
    name = 'questionnaire.HK_Q_3217_V_4'
    options = [
        'I am a Hong Kong SAR citizen',
        'I am a Hong Kong SAR permanent resident',
        'I have a temporary visa (eg. QMAS, TTPS, IANG)',
        'I have a temporary visa with restrictions on industry (eg. TechTAS)',
        'I require sponsorship to work for a new employer (e.g. GEP ...)',
    ]
    offline_dom.set_content('<main>' + ''.join(
        f'<label><input type="radio" name="{name}" value="{i}">{option}</label>'
        for i, option in enumerate(options)
    ) + '</main>')
    with closing(ledger.connect_writer(storage.initialize(tmp_path))) as db:
        save_fact(db, group='residency', original_label=None, label='签证', value='持有效 IANG 签证')
    provider = questionnaire_provider({'answers': {'1': options[2]}})

    result = deliver(tmp_path, QuestionnaireForm(offline_dom), provider=provider)

    assert result['reason'] == APPLY_CLAIM_STOP
    assert result['claims'] == ['upload']
    assert offline_dom.locator('input:checked').input_value() == '2'
    system, user = provider.complete.call_args.args[0]
    assert '题面缺失，请仅依据选项语义与候选人事实作答；无法依据事实判断时返回该项升级' in system['content']
    payload = loads(user['content'])
    assert payload['items'] == [dict(id='1', label='', control_name=name, type='radio', options=options)]
    assert {'key': 'residency', 'title': '居留与到岗',
            'rows': [{'label': '签证', 'value': '持有效 IANG 签证'}]} in payload['facts']


@pytest.mark.parametrize('described, preceding, expected', [
    ('Are you available immediately?', 'Intro. Can you start next week?', 'Are you available immediately?'),
    ('', 'Intro. Is this the right role? Can you start next week? Please choose.', 'Can you start next week?'),
    ('', '', f'未识别题面：questionnaire.HK_Q_3131_V_1'),
], ids=['aria-describedby', 'preceding-text', 'unparsed'])
def test_question_title_fallback_preserves_ai_option_validation(tmp_path, offline_dom, described, preceding, expected):
    name = 'questionnaire.HK_Q_3131_V_1'
    offline_dom.set_content(f'''<main><div>
        <p id="description" hidden>{described}</p>
        {preceding}<select name="{name}" aria-describedby="missing description">
            <option value="yes">Yes</option><option value="no">No</option>
        </select></div></main>''')
    form = QuestionnaireForm(offline_dom)
    form.goto = Mock(wraps=form.goto)
    provider = questionnaire_provider({'answers': {'1': 'Maybe'}})
    reconcile = Mock()

    result = deliver(tmp_path, form, provider=provider, reconcile=reconcile)

    assert result['reason'] == f'AI 作答无效：「{expected}」选值不在允许集合'
    stored = assert_questionnaire_stopped(tmp_path, form, result, reconcile, trace='题面回退')
    item, = loads(provider.complete.call_args.args[0][1]['content'])['items']
    if expected.startswith('未识别题面：'):
        assert item == dict(id='1', label='', control_name=name, type='select-one', options=['Yes', 'No'])
    else:
        assert item == dict(id='1', label=expected, type='select-one', options=['Yes', 'No'])
    assert stored['detail']['questions'][name]['label'] == expected


@pytest.mark.parametrize('has_options', [True, False], ids=['escalation', 'unreadable-options'])
def test_titleless_question_stops_on_escalation_or_no_readable_options(tmp_path, offline_dom, has_options):
    options = '<option value="visa">Temporary visa</option><option value="none">None</option>' if has_options else ''
    offline_dom.set_content(f'<main><select name="{Q}"><option value=""> </option>{options}</select></main>')
    form = QuestionnaireForm(offline_dom)
    form.goto = Mock(wraps=form.goto)
    provider = questionnaire_provider({'escalation': {'id': '1', 'reason': '缺少签证事实'}})
    reconcile = Mock()

    result = deliver(tmp_path, form, provider=provider, reconcile=reconcile)

    if has_options:
        assert result['reason'] == (f'AI 升级：题面缺失且事实不足，控件名={Q}，控件类型=select-one，'
                                    '选项=["Temporary visa", "None"]。缺少签证事实')
    else:
        assert result['reason'] == f'问卷题面未解析：控件名={Q}，控件类型=select-one，选项=[]'
    assert provider.complete.call_count == (2 if has_options else 1)
    assert_questionnaire_stopped(tmp_path, form, result, reconcile, trace='未识别题面停手')


def test_titleless_unnamed_question_stops_with_control_diagnostics(tmp_path, offline_dom):
    offline_dom.set_content('''<main><select>
        <option value="yes">Yes</option><option value="no">No</option>
        </select></main>''')
    form = QuestionnaireForm(offline_dom)
    provider = questionnaire_provider({'answers': {}})
    reconcile = Mock()

    result = deliver(tmp_path, form, provider=provider, reconcile=reconcile)

    assert result['status'] == 'STOPPED' and result['claims'] == []
    assert result['reason'] == '问卷题面未解析：控件名=（空），控件类型=select-one，选项=["Yes", "No"]'
    assert provider.complete.call_count == 1 and form.actions == ['Continue']
    reconcile.assert_not_called()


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


def test_ai_escalates_with_specific_gap_when_both_sources_lack_language_experience(tmp_path):
    question = 'Which of the following programming languages are you experienced in?'
    form = OptionsForm(checkbox=(question, ['Python', 'Java', 'C/C++']))
    form.goto = Mock(wraps=form.goto)
    reconcile = Mock()
    body = 'Coordinated QA for a web application.'
    fact = '仅记录 AI 辅助使用，未确认实际经验。'
    with closing(ledger.connect_writer(storage.initialize(tmp_path))) as db:
        save_fact(db, group='skills', original_label=None, label='C/C++', value=fact)
    provider = Mock()
    gap = '缺少 Python、Java 或 C/C++ 的实际使用经历'

    def complete(messages):
        if provider.complete.call_count == 1:
            return FakeAI().response
        prompt, request = messages
        payload = loads(request['content'])
        skills = next(group['rows'] for group in payload['facts'] if group['key'] == 'skills')
        assert skills == [dict(label='C/C++', value=fact)]
        if (payload.get('resume_text') == body
                and '只有公共简历事实和简历正文都无法为该题提供足够依据时才升级' in prompt['content']
                and '具体说明缺少什么信息' in prompt['content']):
            return dumps({'escalation': {'id': '1', 'reason': gap}})
        return dumps({'escalation': {'id': '1', 'reason': '资料不足'}})

    provider.complete.side_effect = complete
    result = deliver(tmp_path, form, {Q: 'Yes', 'questionnaire.q2': 'Hong Kong'},
                     provider=provider, reconcile=reconcile, resume_bytes=body.encode())

    assert result['reason'] == f'AI 升级：「{question}」{gap}'
    assert_questionnaire_stopped(tmp_path, form, result, reconcile, trace='缺少语言经验证据')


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


@pytest.mark.parametrize('label,href,count,stop', [
    ('Ap\u2060ply', f'/job/{JOB}/apply', 1, None),
    (' APPLY NOW ', URL + '/apply?from=detail', 1, None),
    ('Quick Apply', URL + '/apply/', 1, None),
    ('Easy\u200b apply', URL + '/apply', 1, None),
    ('Apply', URL + '/apply', 2, '未识别唯一申请入口'),
    ('Apply', f'https://example.org/job/{JOB}/apply', 1, '外部 ATS'),
    ('Apply', '/job/999999/apply', 1, '未识别同岗 Quick apply 链接'),
    ('Apply', URL + '/apply/review', 1, '未识别同岗 Quick apply 链接'),
    ('Continue', URL + '/apply', 1, '未识别同岗 Quick apply 链接'),
])
def test_observe_accepts_same_job_apply_link(tmp_path, monkeypatch, label, href, count, stop):
    form = Form()
    link = form.locator('a[data-automation="job-detail-apply"]:visible')
    link.inner_text.return_value = label
    link.get_attribute.return_value = href
    link.count.return_value = count
    locate = form.locator
    monkeypatch.setattr(form, 'locator', lambda selector: (
        link if selector == 'a[data-automation="job-detail-apply"]:visible' else locate(selector)))
    source = live.JobsDBSource(JOB, tmp_path)
    source.page = form

    if stop:
        with pytest.raises(live.DeliveryStopped, match=stop):
            source.observe()
        assert form.url == URL
    else:
        assert source.observe().url == live.urljoin(URL, href)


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
        assert result['reason'] == APPLY_CLAIM_STOP
        assert result['claims'] == ['upload']
        assert result['evidence']['upload']['platform_ref'] == LIBRARY_ID
        assert form.actions == QUESTIONNAIRE_PREFLIGHT + ['select ' + LIBRARY_ID, 'Continue', 'Continue', 'Continue']
        assert form.answer == 'Yes' and form.url == URL + '/apply/review'


@pytest.mark.parametrize('reuse_evidence', [False, True], ids=['at-review', 'at-documents'])
def test_apply_claim_verifies_questionnaire_without_reopening_it(tmp_path, reuse_evidence):
    if reuse_evidence:
        initial_form = Form(question=True, review_id=None)
        initial_form.docs.append(dict(name=CV, value=LIBRARY_ID))
        initial = deliver(tmp_path, initial_form, {Q: 'Yes'}, existing_document=LIBRARY_ID)
        assert initial['reason'] == APPLY_CLAIM_STOP
    form = Form(question=True, review_id=None)
    form.docs.append(dict(name=CV, value=LIBRARY_ID))
    result = deliver(tmp_path, form, {Q: 'Yes'}, existing_document=LIBRARY_ID, stop_at='submit')
    assert result['status'] == 'STOPPED' and result['reason'] == '测试停在提交前'
    assert set(result['claims']) == {'upload', 'apply'}
    assert result['evidence'] == {'upload': {
        'platform_ref': LIBRARY_ID, 'filename': CV, 'source': 'platform_library'}}
    assert form.actions == QUESTIONNAIRE_PREFLIGHT + ['select ' + LIBRARY_ID, 'Continue', 'Continue', 'Continue']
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
    assert form.actions == QUESTIONNAIRE_PREFLIGHT + ['select old', 'Continue']


def assert_questionnaire_change_before_claim(tmp_path, result, form, reconcile):
    with closing(ledger.connect_writer(storage.initialize(tmp_path))) as db:
        attempt = ledger.status(db, platform='jobsdb', platform_job_id=JOB)['latest_attempt']
        claims = db.execute('SELECT count(*) FROM claim').fetchone()[0]
        used = dict(db.execute("SELECT action, used_outbound FROM authorization WHERE platform='jobsdb'"))
    assert (claims, used, attempt['state'], attempt['stage'], reconcile.call_count) == (
        0, {'apply': 0, 'upload': 0}, 'failed', 'materials', 0)
    assert attempt['reason'] == result['reason'] == '问卷或选值已变化'
    assert result['claims'] == [] and result['evidence'] == {} and form.payload is None


def test_separate_text_changed_during_jd_refresh_stops_before_claim(tmp_path):
    form = TextForm()
    evaluate = form.evaluate

    def refresh_jd(script, url):
        if form.text_values[SHORT_TEXT] == '新':
            form.text_values[SHORT_TEXT] = '改写'
        return evaluate(script, url)

    form.evaluate = refresh_jd
    reconcile = Mock(return_value=dict(applied=False, material=True, url=URL))

    result = deliver(tmp_path, form, {Q: 'Yes', SHORT_TEXT: '新', LONG_TEXT: 'Previous\nanswer'}, reconcile=reconcile)

    assert form.text_writes == [(SHORT_TEXT, '新')] and form.text_values[SHORT_TEXT] == '改写'
    assert_questionnaire_change_before_claim(tmp_path, result, form, reconcile)


def test_separate_text_cleared_on_back_stops_before_claim(tmp_path):
    form = TextForm()
    move = form.move

    def move_and_clear_on_back(step):
        if form.step == 'Employer questions' and step == live.DOCUMENTS:
            form.text_values[SHORT_TEXT] = ''
        move(step)

    form.move = move_and_clear_on_back
    reconcile = Mock(return_value=dict(applied=False, material=True, url=URL))

    result = deliver(tmp_path, form, {Q: 'Yes', SHORT_TEXT: '新', LONG_TEXT: 'Previous\nanswer'}, reconcile=reconcile)

    assert form.text_writes == [(SHORT_TEXT, '新')] and form.text_values[SHORT_TEXT] == ''
    assert_questionnaire_change_before_claim(tmp_path, result, form, reconcile)


def test_separate_text_cleared_on_second_back_stops_before_claim(tmp_path):
    form = TextForm()
    move = form.move

    def move_and_clear_on_second_back(step):
        if step == live.DOCUMENTS and form.actions.count('Back') == 2:
            form.text_values[SHORT_TEXT] = ''
        move(step)

    form.move = move_and_clear_on_second_back
    reconcile = Mock(return_value=dict(applied=False, material=True, url=URL))
    answers = {Q: 'Yes', SHORT_TEXT: '新', LONG_TEXT: 'Previous\nanswer'}

    result = deliver(tmp_path, form, answers, reconcile=reconcile)

    assert form.actions.count('Back') == 2 and form.text_values[SHORT_TEXT] == ''
    assert_questionnaire_change_before_claim(tmp_path, result, form, reconcile)


def test_questionnaire_step_removed_on_last_back_stops_before_claim(tmp_path):
    form = TextForm()
    move = form.move

    def move_and_remove_questionnaire(step):
        if step == live.DOCUMENTS and form.actions.count('Back') == 3:
            form.steps.remove('Employer questions')
        move(step)

    form.move = move_and_remove_questionnaire
    reconcile = Mock()
    answers = {Q: 'Yes', SHORT_TEXT: '新', LONG_TEXT: 'Previous\nanswer'}

    result = deliver(tmp_path, form, answers, reconcile=reconcile)

    assert form.actions == QUESTIONNAIRE_PREFLIGHT
    assert_questionnaire_change_before_claim(tmp_path, result, form, reconcile)


def test_inline_text_changed_after_last_readback_stops_before_claim(tmp_path):
    form = TextForm(inline=True)
    evaluate, locator = form.evaluate, form.locator
    after_jd_refresh = False

    def refresh_jd(script, url):
        nonlocal after_jd_refresh
        after_jd_refresh = form.text_values[SHORT_TEXT] == '新'
        return evaluate(script, url)

    def locate(selector):
        control = locator(selector)
        if after_jd_refresh and selector == f'[name="{LONG_TEXT}"]':
            # The ordinary read has already captured SHORT_TEXT when it reaches this control.
            form.text_values[SHORT_TEXT] = '改写'
        return control

    form.evaluate = refresh_jd
    form.locator = locate
    reconcile = Mock()
    answers = {Q: 'Yes', SHORT_TEXT: '新', LONG_TEXT: 'Previous\nanswer'}

    result = deliver(tmp_path, form, answers, reconcile=reconcile)

    assert form.text_values[SHORT_TEXT] == '改写' and form.actions == []
    assert_questionnaire_change_before_claim(tmp_path, result, form, reconcile)


@pytest.mark.parametrize('change_on', ['jd-refresh', 'second-back', 'after-document-selection'])
def test_upload_evidence_rerun_stops_before_new_claim_if_text_changes(tmp_path, change_on):
    answers = {Q: 'Yes', SHORT_TEXT: '新', LONG_TEXT: 'Previous\nanswer'}
    initial = deliver(tmp_path, TextForm(), answers)
    assert initial['reason'] == APPLY_CLAIM_STOP and initial['claims'] == ['upload']

    form = TextForm()
    form.docs.append(dict(name=CV, value='new'))
    evaluate, move = form.evaluate, form.move

    def refresh_jd(script, url):
        if change_on == 'jd-refresh' and form.text_values[SHORT_TEXT] == '新':
            form.text_values[SHORT_TEXT] = '改写'
        return evaluate(script, url)

    def move_and_clear_on_reentry(step):
        if ((change_on == 'second-back' and step == live.DOCUMENTS and form.actions.count('Back') == 2)
                or (change_on == 'after-document-selection' and step == 'Employer questions'
                    and form.selected == 'new')):
            form.text_values[SHORT_TEXT] = ''
        move(step)

    form.evaluate = refresh_jd
    form.move = move_and_clear_on_reentry
    reconcile = Mock()

    result = deliver(tmp_path, form, answers, reconcile=reconcile)

    with closing(ledger.connect_writer(storage.initialize(tmp_path))) as db:
        attempt = ledger.status(db, platform='jobsdb', platform_job_id=JOB)['latest_attempt']
        claims = db.execute('SELECT count(*) FROM claim').fetchone()[0]
        used = dict(db.execute("SELECT action, used_outbound FROM authorization WHERE platform='jobsdb'"))
    assert (claims, used, attempt['state'], attempt['stage'], reconcile.call_count) == (
        1, {'apply': 0, 'upload': 1}, 'failed', 'materials', 0)
    assert attempt['reason'] == result['reason'] == '问卷或选值已变化'
    assert result['claims'] == ['upload'] and result['evidence'] == initial['evidence'] and form.payload is None


@pytest.mark.parametrize(('inline', 'reuse_evidence'), [(False, False), (True, False), (False, True)],
                         ids=['separate', 'inline', 'reuse-upload'])
def test_unchanged_text_questionnaire_reaches_review_and_submits(tmp_path, inline, reuse_evidence, monkeypatch):
    class SubmittableTextForm(TextForm, SubmittableForm):
        pass

    form = SubmittableTextForm(inline=inline)
    answers = {Q: 'Yes', SHORT_TEXT: '新', LONG_TEXT: 'Previous\nanswer'}
    reconcile = Mock()
    claim = ledger.claim_step
    if reuse_evidence:
        initial = deliver(tmp_path, TextForm(), answers)
        assert initial['claims'] == ['upload'] and initial['evidence']['upload']['platform_ref'] == 'new'
        form.docs.append(dict(name=CV, value='new'))

    claimed = []

    def claim_on_expected_page(conn, *, step, **kwargs):
        claimed.append(step)
        if step == 'upload':
            assert form.step == live.DOCUMENTS
            assert form.actions == ([] if inline else QUESTIONNAIRE_PREFLIGHT)
        else:
            assert form.step == live.REVIEW
        return claim(conn, step=step, **kwargs)

    monkeypatch.setattr(ledger, 'claim_step', claim_on_expected_page)

    result = deliver(tmp_path, form, answers, reconcile=reconcile, stop_at=None)

    assert result['status'] == 'SUBMITTED' and result['attempt']['state'] == 'delivered'
    assert set(result['claims']) == set(result['evidence']) == {'upload', 'apply'}
    assert claimed == (['apply'] if reuse_evidence else ['upload', 'apply'])
    assert form.actions.count('Back') == (0 if inline else 3)
    assert (form.payload is None) == reuse_evidence
    assert form.actions[-1] == 'submit' and form.actions.count('submit') == 1
    assert form.url == URL + '/apply/success' and form.text_values[SHORT_TEXT] == '新'
    assert reconcile.call_count == 0


@pytest.mark.parametrize('landing,reason', [
    ('https://login.seek.com/login', '需要登录'), ('https://ats.example/job/123456', '外部 ATS'),
    (URL.replace(JOB, '222') + '/apply', '不属于该岗位'),
])
def test_redirect_stops_before_claim(tmp_path, landing, reason):
    form = Form(landing=landing)
    result = deliver(tmp_path, form)
    assert result['status'] == 'STOPPED' and reason in result['reason']
    assert result['claims'] == [] and not form.actions
    if reason == '外部 ATS':
        assert result['attempt']['detail']['external_ats'] == {'host': 'ats.example', 'url': URL + '/apply'}


@pytest.mark.parametrize('reason,html', [
    ('安全验证', '<h1>Just a moment...</h1>'), ('登录', '<input type="password">'),
    ('截断', DETAIL.replace(JD, JD + '…')),
])
def test_detail_access_stops_before_claim(tmp_path, reason, html):
    form = Form()
    form.content = lambda: html
    result = deliver(tmp_path, form)
    assert result['status'] == 'STOPPED' and reason in result['reason'] and not result['claims']


@pytest.mark.parametrize('step', ['resume', 'inline-question', 'employer-question'])
@pytest.mark.parametrize('recovers', [True, False], ids=['retry-recovers', 'retry-times-out'])
def test_materials_selector_retries_once_and_records_page(tmp_path, step, recovers):
    form = SubmittableForm(question=step == 'employer-question')
    form.inline = step == 'inline-question'
    locate = form.locator
    selector = live.FILE if step == 'resume' else live.QUESTIONS
    waiting_step = 'Employer questions' if step == 'employer-question' else live.DOCUMENTS
    reported_step = 'Role requirements' if step == 'employer-question' else waiting_step
    landing = URL + ('/apply/role-requirements' if step == 'employer-question' else '/apply')
    raw_error = 'Locator.wait_for: Timeout 10000ms exceeded.\nCall log:\n  - waiting for ' + selector
    wait = Mock(side_effect=[PatchrightTimeout(raw_error), None if recovers else BrowserTimeout(raw_error)])

    # Later preflight readbacks use the normal fake.
    def locator(value):
        control = locate(value)
        if value == 'html':
            control.evaluate.return_value = ('Application variant | JobsDB', 'A different application layout')
        if value == selector and form.step == waiting_step and wait.call_count < 2:
            if step == 'resume':
                control.wait_for = wait
            elif step == 'inline-question':
                control.first.wait_for = wait
            else:
                control.or_.return_value.first.wait_for = wait
        return control

    form.locator = locator
    reconcile = Mock()
    result = deliver(tmp_path, form, {Q: 'No'} if step != 'resume' else {},
                     reconcile=reconcile, stop_at=None)
    assert wait.call_args_list == [call(state='attached', timeout=10000)] * 2
    reconcile.assert_not_called()
    if recovers:
        assert result['status'] == 'SUBMITTED'
        assert form.actions.count('upload') == form.actions.count('submit') == 1
    else:
        assert (result['status'], result['attempt']['stage'], result['claims']) == ('STOPPED', 'materials', [])
        assert form.payload is None and 'submit' not in form.actions
        detail = result['attempt']['detail']
        recorded = loads((Path(detail['evidence_path']) / 'result.json').read_text())
        for message in (result['reason'], recorded['observed']['trigger'], result['attempt']['reason']):
            for content in (reported_step, f'URL={landing}', selector, 'Application variant | JobsDB',
                            'A different application layout', raw_error):
                assert content in message


@pytest.mark.parametrize('recovers', [True, False], ids=['retry-recovers', 'retry-times-out'])
def test_review_button_retries_before_using_submit_authorization(tmp_path, recovers):
    previous = deliver(tmp_path, Form())
    assert previous['evidence']['upload']['platform_ref'] == 'new'
    form = SubmittableForm()
    form.docs.append(dict(name=CV, value='new'))
    get_by_role = form.get_by_role
    raw_error = 'Locator.wait_for: Timeout 10000ms exceeded.'
    wait = Mock(side_effect=[PatchrightTimeout(raw_error), None if recovers else BrowserTimeout(raw_error)])

    def role(role_name, *, name=None, **kwargs):
        control = get_by_role(role_name, name=name, **kwargs)
        if name == live.FINAL and form.step == live.REVIEW and wait.call_count < 2:
            control.wait_for = wait
        return control

    form.get_by_role = role
    result = deliver(tmp_path, form, stop_at=None)
    assert wait.call_args_list == [call(state='visible', timeout=10000)] * 2
    assert form.payload is None
    if recovers:
        assert result['status'] == 'SUBMITTED'
        assert form.actions.count('submit') == 1
    else:
        assert (result['status'], result['attempt']['stage'], result['claims']) == ('STOPPED', 'materials', ['upload'])
        assert result['attempt']['detail']['acquired_claims'] == []
        assert 'submit' not in form.actions
        for content in (live.REVIEW, f'URL={URL}/apply/review', live.FINAL.pattern, '页面标题=JobsDB', raw_error):
            assert content in result['reason']


@pytest.mark.parametrize('recovers', [True, False], ids=['retry-recovers', 'retry-times-out'])
def test_job_detail_selector_retries_once_and_diagnoses_timeout(tmp_path, offline_dom, recovers):
    form = Form()
    form.goto = Mock(wraps=form.goto)
    title = 'SmarTone | JobsDB'
    visible = '正在加载职位。' * 35
    offline_dom.set_content(f'''<title>{title}</title><p hidden>Hidden text</p>
        <p style="position:absolute;top:200vh">Below the first screen</p><p>{visible}</p>''')
    raw_error = ('Locator.wait_for: Timeout 15000ms exceeded.\nCall log:\n'
                 '  - waiting for locator("[data-automation=\\"jobAdDetails\\"]") to be visible')
    last_url = URL + '?layout=compact'

    detail = Mock()
    locator = form.locator

    def wait_for(**kwargs):
        if detail.wait_for.call_count == 1:
            raise PatchrightTimeout('Locator.wait_for: Timeout 10000ms exceeded.')
        if not recovers:
            form.url = last_url
            raise BrowserTimeout(raw_error)

    def locate(selector):
        if selector == '[data-automation="jobAdDetails"]':
            return detail
        if selector == 'html':
            return offline_dom.locator(selector)
        return locator(selector)

    detail.wait_for.side_effect = wait_for
    form.locator = locate

    if recovers:
        with live.JobsDBSource(JOB, tmp_path) as source:
            source.page = form
            try:
                job = source.read_job()
            except (PatchrightTimeout, BrowserTimeout) as exc:
                pytest.fail(f'详情应在第二次等待后返回，实际错误：{exc}', pytrace=False)
        assert job.jd == JD
    else:
        provider, reconcile = Mock(), Mock()
        result = deliver(tmp_path, form, provider=provider, reconcile=reconcile)
        assert result['reason'] == (f'门控不可用：岗位详情选择器等待超时：URL={last_url}，页面标题={title}，'
                                    f'首屏文本前 200 字={visible[:200]}\n{raw_error}')
        assert result['status'] == 'STOPPED' and result['claims'] == [] and result['evidence'] == {}
        provider.complete.assert_not_called()
        reconcile.assert_not_called()
    assert detail.wait_for.call_args_list == [call(state='visible', timeout=10000),
                                             call(state='visible', timeout=15000)]
    form.goto.assert_called_once_with(URL, wait_until='domcontentloaded')


@pytest.mark.parametrize('review_id', ['old', 'new', ''])
def test_verified_bytes_new_document_and_review(tmp_path, review_id):
    form = Form(question=True, review_id=review_id)
    result = deliver(tmp_path, form, {Q: 'No'})
    staged = tmp_path / 'upload' / (sha256(b'checked bytes').hexdigest()[:16] + '-' + CV)
    assert form.payload == dict(name=CV, buffer=staged.read_bytes(), mimeType='text/plain')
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
    assert form.actions == QUESTIONNAIRE_PREFLIGHT + ['open chooser', 'upload', 'select new',
                                                    'Continue', 'Continue', 'Continue']
    assert form.url == URL + '/apply/review'


@pytest.mark.parametrize('signal', ['url', 'notice', 'disabled', 'url-without-input'])
def test_resume_limit_stops_before_upload_claim(tmp_path, signal):
    class FullLibrary(Form):
        def locator(self, selector):
            loc = super().locator(selector)
            if selector == live.FILE and signal == 'url-without-input':
                loc.count.return_value = 0
                loc.wait_for.side_effect = PatchrightTimeout('resume input is absent')
            return loc

        def get_by_text(self, text, **kwargs):
            loc = super().get_by_text(text, **kwargs)
            notice = 'You have reached the maximum number of resumes.'
            if signal == 'notice' and hasattr(text, 'search') and text.search(notice):
                loc.filter.return_value.count.return_value = 1
            return loc

        def get_by_role(self, role, *, name, **kwargs):
            loc = super().get_by_role(role, name=name, **kwargs)
            if name == 'Upload':
                loc.count.return_value = 1
                loc.is_disabled.return_value = signal == 'disabled'
            return loc

    landing = URL + '/apply' + ('#document-limit-resume' if signal.startswith('url') else '')
    form = FullLibrary(landing=landing)
    reconcile = Mock(return_value=dict(applied=False, material=False, url=URL))

    result = deliver(tmp_path, form, reconcile=reconcile)

    with closing(ledger.connect_writer(storage.initialize(tmp_path))) as db:
        used = dict(db.execute('SELECT action, used_outbound FROM authorization'))
    assert (result['claims'], used) == ([], {'upload': 0, 'apply': 0})
    assert result['status'] == 'STOPPED'
    assert result['reason'] == result['attempt']['reason'] == 'JobsDB 简历库已达上限，需先删除或替换平台简历'
    assert (result['attempt']['state'], result['attempt']['stage']) == ('failed', 'materials')
    assert form.actions == []
    reconcile.assert_not_called()


def test_filechooser_timeout_reports_current_url_and_visible_text(tmp_path, offline_dom):
    text = 'The upload service is temporarily unavailable. ' + '请稍候' * 70
    current_url = URL + '/apply#upload-error'
    raw_error = 'Timeout 10000ms exceeded while waiting for event "filechooser"'
    offline_dom.set_content(f'<p hidden>Hidden diagnostic</p><p>{text}</p>')

    class MissingChooser(Form):
        def locator(self, selector):
            if selector == 'html':
                return offline_dom.locator(selector)
            return super().locator(selector)

        @contextmanager
        def expect_file_chooser(self):
            yield
            self.url = current_url
            raise PatchrightTimeout(raw_error)

    form = MissingChooser()
    reconcile = Mock(side_effect=RuntimeError('网络断开'))
    result = deliver(tmp_path, form, reconcile=reconcile)

    expected = f'简历文件选择器等待超时：URL={current_url}，可见文本前 200 字={text[:200]}\n{raw_error}'
    assert result['attempt']['detail']['observed']['trigger'] == expected
    assert expected in result['reason'] and expected in result['attempt']['reason']
    assert result['attempt']['stage'] == 'reconcile' and result['claims'] == ['upload']
    with closing(ledger.connect_writer(storage.initialize(tmp_path))) as db:
        assert dict(db.execute('SELECT action, used_outbound FROM authorization')) == {'upload': 1, 'apply': 0}
    assert form.actions == ['open chooser']
    reconcile.assert_called_once()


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
        assert result['reason'] == APPLY_CLAIM_STOP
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
                loc.first.evaluate.side_effect = ['select-one', 'Sponsorship required?', -1]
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
    assert result['status'] == 'STOPPED' and result['reason'] == APPLY_CLAIM_STOP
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
        authorize_delivery(db)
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


@pytest.mark.parametrize("have_authorization,reason", [
    (True, "门控不可用：数据目录缺少 ai.json"),
    (False, "upload 授权不可用"),
])
def test_early_stop_for_unseen_job_shows_reason_in_inbox_without_browser(tmp_path, have_authorization, reason):
    with closing(ledger.connect_writer(storage.initialize(tmp_path))) as db:
        if have_authorization:
            authorize_delivery(db)
        with live.JobsDBSource(JOB, tmp_path) as source:
            source._open = Mock(side_effect=AssertionError("启动了浏览器"))
            result = run_delivery(db, platform="jobsdb", platform_job_id=JOB, source=source,
                                  filename=CV, resume_bytes=b"sample", answers={})
            source._open.assert_not_called()
    assert result["attempt"]["stage"] == "materials" and result["claims"] == []

    inbox = create_app(tmp_path).test_client().get("/inbox").get_data(as_text=True)
    assert f"岗位 {JOB}" in inbox
    assert reason in inbox
