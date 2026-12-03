"""可见 Chrome 的单岗申请表。只在当前岗位的已识别步骤上操作。"""

import hashlib
import json
import logging
import math
import mimetypes
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic
from unicodedata import category
from urllib.parse import urljoin, urlsplit

from patchright.sync_api import Error as PatchrightError, TimeoutError as PatchrightTimeout
from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout

from .delivery_errors import ExternalATS, FileChooserTimedOut, ResumeLibraryFull
from .job_answer import DEFAULT_TEXT_MAX_LENGTH, AnswerItem, validate_text_answer
from .jobsdb_apply import (
    SUBMIT_SUCCESS_LINE, DeliveryStopped, Facts, Review, first_screen, job_id, judge_submit, read_page_content, read_resume,
    wait_for_job_details,
)
from .jobsdb_live import CHALLENGE, LOGIN, Job, Page, _redact
from .jobsdb_stealth import MAX_SOLVES, Browser
from .jobsdb_url import application_href

logger = logging.getLogger(__name__)

WAIT_FORM_SECONDS = 60
WAIT_PROFILE_SECONDS = 90
WAIT_CONTINUE_SECONDS = 15
# 资料页刚渲染完成时页面尚未就绪，第一次 Continue 常被吞掉；每 5 秒重按，最多再按 3 次。
PROFILE_RETRY_SECONDS = 5
PROFILE_RETRIES = 3
CONTROL_WAIT_MS = 10000
DOC = 'input[type="radio"]:is([name="document-select"],[name^="document-select-"])'
FILE = 'input[type="file"]#resume-fileFile'
RESUME_LIMIT = re.compile(
    r'\b(?:maximum (?:number of )?(?:\d+ )?(?:resumes?|documents?)|'
    r'(?:resume|document)(?: upload| storage)? limit (?:has been )?reached|'
    r'(?:you can (?:only )?(?:have|upload|store)|up to)\s+(?:up to\s+)?(?:a maximum of\s+)?\d+\s+(?:resumes?|documents?))\b'
    r'|(?:简历|簡歷|履歷|履历|文檔|文档|文件)(?:庫|库)?(?:數量|数量)?.{0,20}(?:上限|已滿|已满)'
    r'|(?:最多|上限為|上限为).{0,15}(?:简历|簡歷|履歷|履历|文檔|文档|文件)', re.I,
)
QUESTIONS = '[name^="questionnaire."]'
UNKNOWN_QUESTION_CONTROLS = 'main :is(input:not([type=hidden]),select,textarea):visible:not([name^="questionnaire."])'
BLOCKING_PROMPT = ':is(dialog[open], [role="dialog"], [role="alertdialog"], [aria-modal="true"]):visible'
VALIDATION_HINT = ':is([role="alert"], [role="status"], [aria-live="assertive"], [aria-live="polite"]):visible'
TEXT_CONTROLS = ('text', 'search', 'tel', 'url', 'email', 'textarea')
STEPS = 'nav[aria-label="Progress bar"]'
FINAL = re.compile(r'^(?:submit(?: application)?|apply(?: now)?|提交(?:申请|申請)?|确认申请|確認申請)[\s\u2060]*$', re.I)
_ZERO_WIDTH = '\u00ad\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff'
_CONTINUE_LABELS = ('Continue', 'Next', 'Save and continue', '下一步', '繼續')
CONTINUE = re.compile(
    rf'^[\s{_ZERO_WIDTH}]*(?:'
    + '|'.join(rf'[{_ZERO_WIDTH}]*'.join(r'\s+' if c == ' ' else c for c in label) for label in _CONTINUE_LABELS)
    + rf')[\s{_ZERO_WIDTH}]*$', re.I,
)
BACK = re.compile(r'^Back[\s\u2060]*$', re.I)
DOCUMENTS = 'Choose documents'
PROFILE = 'Update Jobsdb Profile'
PROFILE_INVALID = ':is(input,select,textarea):invalid'
PROFILE_CONTACT = re.compile(r'[^\s<>@]+@[^\s<>@]+\.[^\s<>@]+|(?<!\w)\+?\d(?:[ ().-]*\d){6,14}(?!\w)')
REVIEW = 'Review and submit'
EMPLOYER = re.compile(r'^(?:Employer questions|Answer employer questions|Role requirements)$', re.I)
FORM_STEPS = {'': DOCUMENTS, '/profile': PROFILE, '/role-requirements': 'Role requirements', '/review': REVIEW}
UNPARSED_QUESTION = '未识别题面：'


class QuestionnaireChanged(DeliveryStopped):
    pass


class ControlWaitTimedOut(DeliveryStopped):
    pass


def _profile_text(text):
    return ' '.join(PROFILE_CONTACT.sub('[redacted]', _redact(text)).split())


def _label(control):
    return control.evaluate("(e) => e.labels?.[0]?.innerText.trim() || ''")


def _button_labels(buttons):
    return buttons.evaluate_all("""buttons => buttons.map(e => {
        const ids = (e.getAttribute('aria-labelledby') || '').trim().split(/\\s+/);
        const labelled = ids.map(id => document.getElementById(id)?.textContent?.trim()).filter(Boolean).join(' ');
        return labelled || e.getAttribute('aria-label')?.trim() || e.innerText?.trim() ||
            e.value || e.title || '（无文案）';
    })""")


def _select_labels(control):
    return control.locator('option').evaluate_all('(os) => os.map(o => o.value ? o.label.trim() : "")')


def _question_title(control, kind):
    title = control.evaluate("""(e, isText) => {
        const fieldset = e.closest('fieldset');
        const legend = fieldset?.querySelector(':scope > legend')?.innerText.trim();
        if (legend) return legend;

        const referencedText = attr => (e.getAttribute(attr) || '').trim().split(/\\s+/)
            .map(id => document.getElementById(id)?.innerText?.trim()).filter(Boolean).join(' ');
        const labelled = referencedText('aria-labelledby');
        if (labelled) return labelled;

        const labels = [...(e.labels || [])];
        // The first label on a radio or checkbox names the option (see _label).
        if (e.type === 'radio' || e.type === 'checkbox') labels.shift();
        for (const associated of labels) {
            const label = associated.cloneNode(true);
            label.querySelectorAll('select, textarea').forEach(control => control.remove());
            const text = label.textContent.trim();
            if (text) return text;
        }
        const ariaLabel = isText && e.getAttribute('aria-label')?.trim();
        if (ariaLabel) return ariaLabel;

        const boundary = e.closest('form, main') || document.body;
        const controls = 'input, select, textarea, button';
        const visibility = {visibilityProperty: true, opacityProperty: true, contentVisibilityAuto: true};
        let precedingQuestion = '';
        for (let node = e; node && node !== boundary; node = node.parentElement) {
            for (let sibling = node.previousSibling; sibling; sibling = sibling.previousSibling) {
                if (!precedingQuestion && sibling.nodeType === Node.TEXT_NODE &&
                    node.parentElement?.checkVisibility(visibility)) {
                    const sentences = sibling.textContent.trim().split(/(?<=[.!?])\\s+|(?<=[。！？])\\s*/);
                    precedingQuestion = sentences.reverse().find(text => /[?？]/.test(text))?.trim() || '';
                }
                if (!(sibling instanceof HTMLElement) || !sibling.checkVisibility(visibility)) continue;
                if (sibling.matches(controls + ', legend, label[for], fieldset, a, nav') ||
                    sibling.querySelector(controls)) break;
                if (sibling.innerText.trim()) return sibling.innerText.trim();
            }
        }
        return referencedText('aria-describedby') || precedingQuestion;
    }""", kind in TEXT_CONTROLS)
    return title or UNPARSED_QUESTION + (control.get_attribute('name') or '').strip()


def _missing_question_title(name, kind, labels):
    options = [label for label in labels if label]
    return DeliveryStopped(f'问卷题面未解析：控件名={name or "（空）"}，控件类型={kind}，'
                           f'选项={json.dumps(options, ensure_ascii=False)}')


def _schema(page, warnings):
    """Return questionnaire structure and current control values."""
    schema, selections = {}, {}
    controls = page.locator(QUESTIONS)
    names = controls.evaluate_all('(es) => [...new Set(es.map(e => e.name))]')
    for name in names:
        group = page.locator('[name=' + json.dumps(name) + ']')
        first = group.first
        kind = first.evaluate("e => e.type")
        is_text = kind in TEXT_CONTROLS
        title = _question_title(first, kind)
        if is_text and group.count() == 1:
            limit = first.evaluate("e => e.maxLength")
            schema[name] = dict(label=title, type='text', options=[], control_type=kind,
                                max_length=limit if limit >= 0 else DEFAULT_TEXT_MAX_LENGTH)
            if value := first.input_value():
                selections[name] = value
            continue
        if kind == 'select-one' and group.count() == 1:
            labels = _select_labels(first)
            index = first.evaluate('e => e.selectedIndex')
            checked = [index] if index >= 0 else []
        elif kind in ('checkbox', 'radio'):
            choices = group.all()
            if any(c.get_attribute('type') != kind for c in choices):
                raise DeliveryStopped('问卷控件类型不一致')
            labels = [_label(c) for c in choices]
            checked = [index for index, control in enumerate(choices) if control.is_checked()]
        else:
            if title.startswith(UNPARSED_QUESTION):
                raise _missing_question_title(name, kind, [])
            raise DeliveryStopped('问卷含未支持的控件：' + name)
        first_indices = {}
        for index, label in enumerate(labels):
            if not label:
                continue
            if label in first_indices:
                warning = f'问卷控件 {name} 含重复选项 {label!r}，保留首项'
                if warning not in warnings:
                    warnings.append(warning)
                    logger.warning('%s', warning)
            else:
                first_indices[label] = index
        if not first_indices and not title.startswith(UNPARSED_QUESTION):
            raise DeliveryStopped('问卷筛选后没有可用选项：' + name)
        schema[name] = dict(label=title, type=kind, options=list(first_indices))
        # Mark checked but ignored choices so they cannot satisfy answer readback.
        canonical = {index: label for label, index in first_indices.items()}
        checked_labels = [canonical.get(index, '') for index in checked]
        selected = checked_labels if kind == 'checkbox' else next(iter(checked_labels), '')
        if selected:
            selections[name] = selected
    return schema, selections


def plan_questionnaire(facts, answers, resolve):
    """Map one batch of missing answers back to its JobsDB controls."""
    planned, missing = {}, []
    for name, choices in facts.questions.items():
        question = facts.question_schema.get(name, {})
        kind = question.get("type")
        missing_title = question.get("label", "").startswith(UNPARSED_QUESTION)
        if missing_title and not choices:
            raise _missing_question_title(name, question.get("control_type", kind), choices)
        if name in answers:
            value = answers[name]
            if kind == "text":
                planned[name] = validate_text_answer(value, question["label"], question["max_length"])
                continue
            multi = isinstance(value, list)
            labels = value if multi else [value]
            if (not labels or any(label not in choices for label in labels)
                    or (kind and multi != (kind == "checkbox"))):
                raise DeliveryStopped("缺少可用的问卷选值")
            planned[name] = [label for label in choices if label in labels] if kind == "checkbox" else value
        else:
            if kind not in ("select-one", "radio", "checkbox", "text"):
                raise DeliveryStopped("缺少可用的问卷选值")
            item_id = str(len(missing) + 1)
            if kind == "text":
                item = AnswerItem(item_id, question["label"], kind, choices,
                                  current_value=facts.selected_answers.get(name, ""),
                                  max_length=question["max_length"])
            else:
                item = AnswerItem(item_id, question["label"], kind, choices,
                                  control_name=name if missing_title else None)
            missing.append((name, item))
    if missing:
        resolved = resolve([item for _, item in missing])
        planned.update((name, resolved[item.id]) for name, item in missing)
    return {name: planned[name] for name in facts.questions}


class JobsDBSource:
    def __init__(self, platform_job_id, data_dir, *, browser=None, wait_form_seconds=None):
        if wait_form_seconds is not None and (not math.isfinite(wait_form_seconds) or wait_form_seconds <= 0):
            raise ValueError('申请步骤等待秒数必须是有限正数')
        self.number = platform_job_id
        self.detail = f'https://hk.jobsdb.com/job/{platform_job_id}'
        self.data_dir = Path(data_dir)
        self._browser = browser
        self._wait_form_seconds = wait_form_seconds
        self.page = None
        self._clicked = False
        self._response = None
        self._schema = {}
        self._answers = {}
        self.questionnaire_warnings = []
        self._inline = False
        self._separate_questions_observed = False
        self._observed_documents = []
        self._document_selection = ''
        self._jd = ''
        self._solves = 0
        self._profile_transition = None
        self.profile_transition_diagnostics = []
        self._apply_href = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if self._browser:
            self._browser.stop()  # 关闭本次启动的可见窗口，账本与证据已落盘。

    def _open(self):
        if self._browser is None:
            self._browser = Browser(self.data_dir)
        self.page = self._browser.start()
        self.page.on("response", self._navigation_response)
        self.page.set_default_timeout(CONTROL_WAIT_MS)
        self.page.bring_to_front()

    def _navigation_response(self, response):
        req = response.request
        if req.is_navigation_request() and req.frame == self.page.main_frame:
            self._response = response

    def _try_solve_challenge(self):
        if not self._browser or self._solves >= MAX_SOLVES:
            return False
        self._solves += 1
        self._response = None  # 求解后以当前 DOM 为准，旧的 403 响应不再代表页面。
        print(f"遇到 JobsDB 安全验证，自动处理第 {self._solves} 次。", flush=True)
        self._browser.solve(self.page)
        return True

    def _guard(self, *, application=True):
        while True:
            html = read_page_content(self.page)
            url = self.page.url
            parts = urlsplit(url)
            if parts.hostname in {'login.seek.com', 'auth.seek.com', 'id.seek.com'}:
                raise DeliveryStopped(LOGIN)
            if parts.hostname != 'hk.jobsdb.com':
                raise ExternalATS(parts.hostname, self._apply_href)
            response = self._response
            page = Page(url, html, response.status if response else 200,
                        challenge=bool(response and response.headers.get("cf-mitigated") == "challenge"))
            reason = page.stop_reason()
            if reason == CHALLENGE and not self._clicked and self._try_solve_challenge():
                continue
            if reason:
                raise DeliveryStopped(reason)
            if job_id(url) != self.number:
                raise DeliveryStopped('页面不属于该岗位')
            applied = self.page.get_by_text(re.compile(r"^(?:Already applied|You have already applied(?: for this job)?)[.!]?$", re.I))
            if self.page.locator('[data-automation="applied-badge"]:visible').count() or applied.count():
                raise DeliveryStopped('岗位已申请')
            if application and not re.fullmatch(r'/job/' + self.number + r'/apply(?:/[^/]+)?/?', parts.path):
                raise DeliveryStopped('未进入同岗申请页')
            return page

    def _final(self):
        return self.page.get_by_role('button', name=FINAL)

    def _editable(self):
        self._guard()
        if self._final().count():
            raise DeliveryStopped('页面已出现提交按钮，只观察')

    def read_job(self) -> Job:
        if not re.fullmatch('[0-9]+', self.number):
            raise DeliveryStopped('需要 JobsDB 数字岗位编号')
        if self.page is None:
            self._open()
        elif job_id(self.page.url) == self.number:
            self._guard(application=False)
            if self._final().count():
                raise DeliveryStopped('页面已出现提交按钮，只观察')
        self.page.goto(self.detail, wait_until='domcontentloaded')
        self._guard(application=False)
        wait_for_job_details(self.page)
        detail = self._guard(application=False).job(self.number)
        if not detail:
            raise DeliveryStopped('岗位详情不完整或 JD 已截断')
        return detail

    def _start(self):
        self._jd = self.read_job().jd
        link = self.page.locator('a[data-automation="job-detail-apply"]:visible')
        if link.count() != 1:
            raise DeliveryStopped('未识别唯一申请入口')
        href = link.get_attribute('href')
        target = urljoin(self.detail, href or '')
        parts = urlsplit(target)
        self._apply_href = application_href(target)
        if parts.hostname != 'hk.jobsdb.com':
            raise ExternalATS(parts.hostname, self._apply_href)
        label = ''.join(char for char in link.inner_text() if category(char) != 'Cf')
        label = ' '.join(label.casefold().split())
        if (label not in {'apply', 'apply now', 'quick apply', 'easy apply'}
                or job_id(target) != self.number
                or not re.fullmatch(r'/job/' + self.number + r'/apply/?', parts.path)):
            raise DeliveryStopped('未识别同岗 Quick apply 链接')
        self.page.goto(target, wait_until='domcontentloaded')
        # 即使先回到 /apply，SPA 也可能随即转至登录。等到表单或人工断点。
        self._wait_form()

    def _refresh_jd(self):
        # 在原标签读取同岗详情；保持表单和用户的当前选择。重定向与验证均停下。
        data = self.page.evaluate("""async url => {
            const r = await fetch(url, {redirect: 'error', cache: 'no-store',
                                       signal: AbortSignal.timeout(10000)});
            return [r.url, await r.text(), r.status, r.headers.get('cf-mitigated')];
        }""", self.detail)
        detail = Page(*data[:3], challenge=data[3] == 'challenge')
        reason = detail.stop_reason()
        job = detail.job(self.number)
        if reason or not job:
            raise DeliveryStopped(reason or '无法复读同岗完整 JD')
        self._jd = job.jd

    def _form_step_from_url(self, url):
        parts = urlsplit(url)
        path = parts.path.rstrip('/')
        prefix = f'/job/{self.number}/apply'
        if parts.hostname != 'hk.jobsdb.com' or not path.startswith(prefix):
            return ''
        return FORM_STEPS.get(path[len(prefix):], '')

    def _form_diagnostics(self):
        title, text = first_screen(self.page, 300)
        try:
            buttons = _button_labels(self.page.get_by_role('button').filter(visible=True))
        except (PatchrightError, BrowserError):
            buttons = '（无法读取）'
        return (f'页面标题={title}，可见按钮={json.dumps(buttons, ensure_ascii=False)}，'
                f'首屏可见文本前 300 字={text}')

    def _visible_hint(self, locator):
        text = ' '.join(' '.join(locator.all_inner_texts()).split())
        return text[:200] or first_screen(self.page, 200)[1]

    def _check_blocking_prompt(self):
        prompt = self.page.locator(BLOCKING_PROMPT)
        if prompt.count():
            raise DeliveryStopped(f'申请页面出现遮挡提示，URL={self.page.url}，可见提示前 200 字={self._visible_hint(prompt)}')

    def _form_timeout(self, reason, started, step):
        elapsed = monotonic() - started
        return (f'{reason}，已等待 {elapsed:.1f} 秒，最后 URL 为 {self.page.url}，'
                f'步骤为 {step or "未识别"}，{self._form_diagnostics()}')

    def _wait_form(self, previous=None, *, confirmed_review=False, click_error=None):
        timeout = WAIT_FORM_SECONDS if self._wait_form_seconds is None else self._wait_form_seconds
        started = monotonic()
        final_read = False
        previous_url, previous_step = previous or (None, None)
        previous_route = self._form_step_from_url(previous_url) if previous_url else ''
        while True:
            self._guard()
            url = self.page.url
            step = self._step(url)
            route = self._form_step_from_url(url)
            if previous or confirmed_review:
                self._check_blocking_prompt()
            if confirmed_review:
                if route == REVIEW:
                    return REVIEW
            else:
                if step and step != previous_step:
                    return step
                if previous_url and url != previous_url and route and route != previous_route:
                    return route
            if not step and 'document-limit' in url.casefold():
                raise ResumeLibraryFull()
            elapsed = monotonic() - started
            if final_read:
                if confirmed_review:
                    raise DeliveryStopped('复核区已出现，但 URL 未进入同岗 /apply/review，已停止提交')
                reason = self._form_timeout('申请步骤未加载', started, step)
                if click_error is not None:
                    raise DeliveryStopped(f'{reason}\n{click_error}') from click_error
                raise DeliveryStopped(reason)
            final_read = elapsed >= timeout
            if not final_read:
                self.page.wait_for_timeout(min(200, (timeout - elapsed) * 1000))

    def _step(self, url=None):
        url = self.page.url if url is None else url
        route = self._form_step_from_url(url)
        if self._profile_transition:
            target, marker = self._profile_transition
            if route == PROFILE and marker.count() == 1:
                return target
            self._profile_transition = None
        # 更新个人资料步骤的导航仍标着上一步，优先使用已知地址。
        if route != DOCUMENTS:
            return route
        current = self.page.locator(STEPS + ' [aria-current="step"]')
        step = current.inner_text().strip() if current.count() == 1 else ''
        return step if step in FORM_STEPS.values() or EMPLOYER.fullmatch(step) else ''

    def _profile_question_marker(self):
        steps = self.page.locator(STEPS + ' button').all_inner_texts()
        if steps.count(PROFILE) == 1:
            following = steps[steps.index(PROFILE) + 1:]
            if following and EMPLOYER.fullmatch(following[0]):
                questions = self.page.locator(QUESTIONS + ':visible').first
                if not questions.count():
                    return following[0], questions

    def _profile_next_marker(self, panel, submit, questions):
        if panel.count():
            return REVIEW, panel.first
        if submit.count() == 1:
            return REVIEW, submit
        if questions and questions[1].count():
            return questions

    def _profile_invalid_fields(self):
        count, labels = self.page.locator(PROFILE_INVALID).evaluate_all(r"""fields => [
            fields.length,
            fields.slice(0, 6).map(field => {
                const references = (field.getAttribute('aria-labelledby') || '').trim().split(/\s+/)
                    .map(id => document.getElementById(id)).filter(Boolean);
                return [...(field.labels || []), ...references]
                    .filter(label => label.checkVisibility({visibilityProperty: true}))
                    .map(label => label.innerText.trim()).filter(Boolean).join(' ');
            })
        ]""")
        return count, [_profile_text(label)[:100] or '（未标注字段）' for label in labels]

    def _profile_continue_hint(self, button):
        text = button.evaluate_all(r"""buttons => {
            if (buttons.length !== 1) return '';
            const control = buttons[0];
            const hints = new Set();
            const visibleText = el => el?.checkVisibility({visibilityProperty: true}) ? el.innerText.trim() : '';
            for (const id of (control.getAttribute('aria-describedby') || '').trim().split(/\s+/)) {
                const text = visibleText(document.getElementById(id));
                if (text) hints.add(text);
            }
            const live = '[role="alert"],[role="status"],[aria-live]';
            const validation = /\b(?:please|required|missing|must|invalid)\b|必填|請填|请填/i;
            let parent = control.parentElement;
            for (let depth = 0; depth < 3 && parent && parent !== document.body; depth++, parent = parent.parentElement) {
                for (const el of parent.querySelectorAll(`${live},p,small,span,div`)) {
                    if (el.contains(control) || el.querySelector('button,input,select,textarea')) continue;
                    const text = visibleText(el);
                    if (text && (el.matches(live) || validation.test(text))) hints.add(text);
                }
                if (hints.size) break;
            }
            return [...hints].join(' ');
        }""")
        return _profile_text(text)[:200]

    def _wait_profile(self, button, questions, started, click_error):
        deadline = started + min(self._wait_form_seconds or WAIT_PROFILE_SECONDS, WAIT_PROFILE_SECONDS)
        retry_at = started + PROFILE_RETRY_SECONDS
        panel = self.page.get_by_role('heading', name=REVIEW, exact=True, include_hidden=True).or_(
            self.page.get_by_role('region', name=REVIEW, exact=True, include_hidden=True))
        submit = self.page.get_by_role('button', name=FINAL, include_hidden=True)
        visible_panel, visible_submit = panel.filter(visible=True), submit.filter(visible=True)
        scrolled = False
        observation = dict(click=1)
        self.profile_transition_diagnostics.append(observation)
        while True:
            self._guard()
            url = self.page.url
            route = self._form_step_from_url(url)
            progress = self.page.locator(STEPS + ' [aria-current="step"]').all_inner_texts()
            invalid_count, invalid_labels = self._profile_invalid_fields()
            observation.update(url=_redact(url), progress_step=_profile_text(progress[0]) if len(progress) == 1 else None,
                               review_panel_present=bool(panel.count()), review_panel_visible=bool(visible_panel.count()),
                               submit_button_present=bool(submit.count()), submit_button_visible=bool(visible_submit.count()),
                               invalid_count=invalid_count, invalid_labels=invalid_labels,
                               continue_hint=self._profile_continue_hint(button) if route == PROFILE else '')
            self._check_blocking_prompt()
            if route and route != PROFILE:
                if route == REVIEW and (observation['review_panel_visible'] or observation['submit_button_visible']):
                    observation['reason'] = '复核区已出现'
                return
            if route == PROFILE:
                marker = self._profile_next_marker(visible_panel, visible_submit, questions)
                if marker:
                    self._profile_transition = marker
                    if marker[0] == REVIEW:
                        observation['reason'] = '复核区已出现'
                    return
                if invalid_count:
                    names = '、'.join(invalid_labels)
                    raise DeliveryStopped(f'资料页有 {invalid_count} 个必填项未完成：{names}')
            now = monotonic()
            if now >= deadline:
                reason = self._form_timeout('资料页点击 Continue 后未进入复核页', started, route)
                if click_error is not None:
                    raise DeliveryStopped(f'{reason}\n{click_error}') from click_error
                raise DeliveryStopped(reason)
            if route == PROFILE and observation['click'] <= PROFILE_RETRIES and now >= retry_at:
                remaining_ms = max(1, int((deadline - now) * 1000))
                if not scrolled:
                    self.page.locator('html').evaluate(
                        'el => window.scrollTo(0, el.scrollHeight)', timeout=min(CONTROL_WAIT_MS, remaining_ms))
                    scrolled = True
                    continue
                if button.count() == 1 and button.is_enabled(timeout=min(1000, remaining_ms)):
                    remaining_ms = int((deadline - monotonic()) * 1000)
                    if remaining_ms > 0 and self.page.url == url and not visible_panel.count() and not visible_submit.count():
                        observation = dict(click=observation['click'] + 1)
                        self.profile_transition_diagnostics.append(observation)
                        click_error = self._click_continue(button, PROFILE, url, started, dom_fallback=False,
                                                           timeout=min(3000, remaining_ms)) or click_error
                        retry_at = monotonic() + PROFILE_RETRY_SECONDS
                        continue
            remaining_ms = (deadline - monotonic()) * 1000
            if remaining_ms > 0:
                self.page.wait_for_timeout(min(200, remaining_ms))

    def _require_unique_continue(self, button):
        count = button.count()
        if not count:
            raise DeliveryStopped('未找到继续按钮')
        if count != 1:
            labels = json.dumps(_button_labels(button), ensure_ascii=False)
            raise DeliveryStopped(f'继续按钮不唯一，候选文案={labels}')

    def _continue_button(self, step):
        started = monotonic()
        button = self.page.get_by_role('button', name=CONTINUE).filter(visible=True)
        self._check_blocking_prompt()
        self._require_unique_continue(button)
        try:
            button.scroll_into_view_if_needed(timeout=WAIT_CONTINUE_SECONDS * 1000)
        except (PatchrightTimeout, BrowserTimeout) as exc:
            self._check_blocking_prompt()
            reason = self._form_timeout('继续按钮滚动超时', started, step)
            raise DeliveryStopped(f'{reason}\n{exc}') from exc
        while True:
            self._check_blocking_prompt()
            self._require_unique_continue(button)
            elapsed = monotonic() - started
            remaining = WAIT_CONTINUE_SECONDS - elapsed
            try:
                if button.is_enabled(timeout=max(1, remaining * 1000)):
                    return button
            except (PatchrightTimeout, BrowserTimeout) as exc:
                self._check_blocking_prompt()
                self._require_unique_continue(button)
                reason = self._form_timeout('继续按钮状态读取超时', started, step)
                raise DeliveryStopped(f'{reason}\n{exc}') from exc
            if remaining <= 0:
                labels = json.dumps(_button_labels(button), ensure_ascii=False)
                text = self._visible_hint(self.page.locator(VALIDATION_HINT))
                raise DeliveryStopped(f'继续按钮保持禁用，已等待 {elapsed:.1f} 秒，按钮文案={labels}，'
                                      f'可见提示前 200 字={text}')
            self.page.wait_for_timeout(min(200, remaining * 1000))

    def _switch(self, button=None, *, dom_fallback=True):
        self._editable()
        url = self.page.url
        step = self._step()
        click_error = None
        if button is not None:  # Back in the questionnaire.
            button.click()
        else:
            button = self._continue_button(step)
            self._editable()
            if self.page.url != url or self._step() != step:
                raise DeliveryStopped('点击前申请步骤已变化')
            self._check_blocking_prompt()
            self._require_unique_continue(button)
            questions = self._profile_question_marker() if step == PROFILE else None
            started = monotonic()
            click_error = self._click_continue(button, step, url, started, dom_fallback=dom_fallback)
            if step == PROFILE:
                return self._wait_profile(button, questions, started, click_error)
        self._wait_form(previous=(url, step), click_error=click_error)

    def _click_continue(self, button, step, url, started, *, dom_fallback, timeout=3000):
        try:
            button.click(timeout=timeout, no_wait_after=True)
        except (PatchrightTimeout, BrowserTimeout) as exc:
            self._guard()
            self._check_blocking_prompt()
            if self.page.url == url and self._step() == step and 'intercepts pointer events' in str(exc):
                if not dom_fallback or step == PROFILE:
                    reason = self._form_timeout('继续按钮点击超时', started, step)
                    raise DeliveryStopped(f'{reason}\n{exc}') from exc
                self._editable()
                self._check_blocking_prompt()
                self._require_unique_continue(button)
                if button.is_enabled(timeout=1000):
                    logger.warning('JobsDB 岗位 %s 从 %s 切换步骤时使用 DOM 级兜底点击', self.number, step)
                    button.evaluate('el => el.click()')
            return exc

    def _wait_for_control(self, locator, selector, step, *, state='attached'):
        try:
            locator.wait_for(state=state, timeout=CONTROL_WAIT_MS)
            return
        except (PatchrightTimeout, BrowserTimeout):
            pass
        try:
            locator.wait_for(state=state, timeout=CONTROL_WAIT_MS)
        except (PatchrightTimeout, BrowserTimeout) as exc:
            url = self.page.url
            title, visible = first_screen(self.page, 200)
            raise ControlWaitTimedOut(f'{step}：控件等待超时（已重试一次），URL={url}，选择器={selector}，'
                                      f'页面标题={title}，首屏可见文本前 200 字={visible}\n{exc}') from exc

    def _question_facts(self):
        step = self._step()
        if step != DOCUMENTS and not EMPLOYER.fullmatch(step):
            raise DeliveryStopped('未进入同岗问卷步骤')
        controls = self.page.locator(QUESTIONS)
        if step == DOCUMENTS:
            self._wait_for_control(controls.first, QUESTIONS, step)
        else:
            unknown = self.page.locator(UNKNOWN_QUESTION_CONTROLS)
            self._wait_for_control(controls.or_(unknown).first, f'{QUESTIONS} 或 {UNKNOWN_QUESTION_CONTROLS}', step)
            if unknown.count():
                first = unknown.first
                kind = first.evaluate('e => e.type')
                if _question_title(first, kind).startswith(UNPARSED_QUESTION):
                    if kind in ('select-one', 'select-multiple'):
                        labels = _select_labels(first)
                    else:
                        labels = [_label(first)] if kind in ('radio', 'checkbox') else []
                    raise _missing_question_title(first.get_attribute('name'), kind, labels)
                raise DeliveryStopped('问卷含无法识别的控件')
        return _schema(self.page, self.questionnaire_warnings)

    def _documents(self):
        return self.page.locator(DOC).evaluate_all("""es => es.map(e => ({
            name: e.labels?.[0]?.innerText.trim() || '', value: e.value
        }))""")

    def observe(self):
        return self._observe(refresh_questions=False)

    def refresh_questionnaire(self):
        """Recheck an observed questionnaire in the DOM before document actions."""
        return self._observe(refresh_questions=True)

    def _observe(self, *, refresh_questions):
        if not re.fullmatch('[0-9]+', self.number):
            raise DeliveryStopped('需要 JobsDB 数字岗位编号')
        if self.page is None:
            self._open()
        if not self._jd:
            self._start()
        elif not refresh_questions:
            self._guard()
            self._refresh_jd()
        self._guard()
        step = self._step()
        steps = self.page.locator(STEPS + ' button').all_inner_texts()
        if (not {DOCUMENTS, REVIEW} <= set(steps) or
                any(s not in (DOCUMENTS, PROFILE, REVIEW) and not EMPLOYER.fullmatch(s) for s in steps)):
            raise DeliveryStopped('未识别申请步骤')
        if refresh_questions:
            if self._separate_questions_observed:
                if step == DOCUMENTS:
                    self._check_document_questions()
                    self._switch()
                    if not EMPLOYER.fullmatch(self._step()):
                        raise DeliveryStopped('未进入同岗问卷步骤')
                self._to_documents()
            else:
                self._require_documents()
                self._check_document_questions()
            self._observed_documents = self._documents()
        else:
            if step == DOCUMENTS:
                self._wait_for_resume_input()
                self._observed_documents = self._documents()
                self._inline = bool(self.page.locator(QUESTIONS).count())
                if any(EMPLOYER.fullmatch(s) for s in steps):
                    if self._inline:
                        raise DeliveryStopped('雇主问卷分布在多个步骤，无法核对完整问卷')
                    if not self._separate_questions_observed:
                        self._switch()
                        step = self._step()
                        if not EMPLOYER.fullmatch(step):
                            raise DeliveryStopped('未进入同岗问卷步骤')
                else:
                    self._separate_questions_observed = False
                    self._schema, self._answers = self._question_facts() if self._inline else ({}, {})
            if EMPLOYER.fullmatch(step):
                if not self._separate_questions_observed:
                    self._schema, self._answers = self._question_facts()
                    self._separate_questions_observed = True
            elif step not in (DOCUMENTS, REVIEW):
                raise DeliveryStopped('未进入选文档或问卷步骤')
        return Facts(self.page.url, self._jd, {k: q['options'] for k, q in self._schema.items()},
                     self._answers, self._observed_documents, question_schema=self._schema)

    def _check_document_questions(self):
        steps = self.page.locator(STEPS + ' button').all_inner_texts()
        separate = any(EMPLOYER.fullmatch(s) for s in steps)
        present = bool(self.page.locator(QUESTIONS).count())
        if separate != self._separate_questions_observed or present != self._inline:
            raise QuestionnaireChanged('问卷或选值已变化')
        if present:
            self._check_answers()

    def _check_answers(self):
        try:
            observed = self._question_facts()
        except ControlWaitTimedOut as exc:
            raise QuestionnaireChanged(str(exc)) from exc
        except (DeliveryStopped, PatchrightTimeout, BrowserTimeout) as exc:
            raise QuestionnaireChanged('问卷或选值已变化') from exc
        if observed != (self._schema, self._answers):
            raise QuestionnaireChanged('问卷或选值已变化')

    def _require_documents(self):
        if self._step() != DOCUMENTS:
            raise DeliveryStopped('未进入选文档步骤')
        self._wait_for_resume_input()
        self._editable()

    def _wait_for_resume_input(self):
        resume = self.page.locator(FILE)
        if not resume.count():
            self._check_resume_limit()
        self._wait_for_control(resume, FILE, DOCUMENTS)

    def _to_documents(self):
        self._editable()
        if not EMPLOYER.fullmatch(self._step()):
            self._require_documents()
            return

        self._check_answers()
        # Reopen after the first two returns. The final return keeps the document
        # controls usable and checks the questionnaire state visible on that page.
        for reopen in (True, True, False):
            self._switch(self.page.get_by_role('button', name=BACK), dom_fallback=False)
            self._require_documents()
            self._check_document_questions()
            if reopen:
                self._switch()
                self._check_answers()

    def _upload_button(self):
        return self.page.locator(FILE).locator('..').get_by_role('button', name='Upload', exact=True)

    def check_upload_available(self):
        """Read the upload controls on the current document step before claiming."""
        self._editable()
        self._check_resume_limit()

    def _check_resume_limit(self):
        if ('document-limit' in self.page.url.casefold()
                or self.page.get_by_text(RESUME_LIMIT).filter(visible=True).count()):
            raise ResumeLibraryFull()
        upload = self._upload_button()
        if not upload.count():
            upload = self.page.get_by_role('button', name='Upload', exact=True)
        if upload.count() == 1 and upload.is_disabled(timeout=1000):
            raise ResumeLibraryFull()

    def upload(self, filename, content):
        self._to_documents()
        if not filename or Path(filename).name != filename or filename in ('.', '..'):
            raise ValueError('简历文件名无效')
        digest = hashlib.sha256(content).hexdigest()
        directory = self.data_dir / 'upload'
        directory.mkdir(mode=0o700, exist_ok=True)
        path = directory / f'{digest[:16]}-{filename}'
        with NamedTemporaryFile(dir=directory, delete=False) as tmp:
            tmp.write(content)
        Path(tmp.name).replace(path)
        verified = read_resume(path)
        if hashlib.sha256(verified).hexdigest() != digest:
            raise DeliveryStopped('上传副本 SHA-256 不符')
        self._editable()
        # FilePayload 取自已复读的落盘文件，浏览器展示原名，不泄露哈希前缀。
        upload = self._upload_button()
        try:
            with self.page.expect_file_chooser() as chooser:
                upload.click()
            element = chooser.value.element
        except (PatchrightTimeout, BrowserTimeout) as exc:
            url = self.page.url
            _, text = first_screen(self.page, 200)
            raise FileChooserTimedOut(f'简历文件选择器等待超时：URL={url}，可见文本前 200 字={text}\n{exc}') from exc
        if not element.evaluate('(e, selector) => e.matches(selector)', FILE):
            raise DeliveryStopped('文件选择器不属于简历上传控件')
        self._editable()
        self._check_document_questions()
        if self._documents() != self._observed_documents:
            raise DeliveryStopped('上传前文档选项已变化')
        before = [d['value'] for d in self._observed_documents]
        element.set_input_files(dict(name=filename, buffer=verified,
                                     mimeType=mimetypes.guess_type(filename)[0] or 'application/octet-stream'))
        try:
            self.page.wait_for_function("""([selector, before]) => Array.from(
            document.querySelectorAll(selector)).some(e => !before.includes(e.value))""",
                arg=[DOC, before], timeout=30000)
        except BrowserTimeout:
            # 调用方复读实际选项并判定。此处不可重传。
            self._guard()

    def _checked(self):
        checked = self.page.locator(DOC + ':checked')
        return checked.get_attribute('value') if checked.count() == 1 else ''

    def select_document(self, value):
        self._to_documents()
        self.page.locator(DOC + '[value=' + json.dumps(value) + ']').check()
        return self._checked()

    def answer(self, answers):
        self._editable()
        if self._schema.keys() != answers.keys():
            raise DeliveryStopped('问卷问题与答案不匹配')
        if not self.page.locator(QUESTIONS).count():
            raise DeliveryStopped('答题前问卷或选值已变化')
        schema, selected = self._question_facts()
        if (schema, selected) != (self._schema, self._answers):
            raise DeliveryStopped('答题前问卷或选值已变化')
        text_to_verify = set()
        for name, value in answers.items():
            item = schema[name]
            if item['type'] == 'text':
                validate_text_answer(value, item['label'], item['max_length'])
                if selected.get(name) == value:
                    text_to_verify.add(name)
        for name, value in answers.items():
            item = schema[name]
            kind = item['type']
            if kind == 'text':
                text_to_verify.add(name)
            else:
                multi = kind == 'checkbox'
                labels = value if isinstance(value, list) else [value]
                if multi != isinstance(value, list) or not labels or not set(labels) <= set(item['options']):
                    raise DeliveryStopped('问卷选项不匹配：' + name)
            if selected.get(name) == value:
                continue
            group = self.page.locator('[name=' + json.dumps(name) + ']')
            self._editable()
            if kind == 'text':
                group.fill(value)
            elif kind == 'select-one':
                group.select_option(index=_select_labels(group.first).index(value))
            else:
                remaining = set(labels)
                for control in group.all():
                    label = _label(control)
                    wanted = label in remaining
                    remaining.discard(label)
                    if wanted or (multi and control.is_checked()):
                        self._editable()
                        control.set_checked(wanted)
            schema, selected = self._question_facts()
            if schema != self._schema or any(selected.get(key) != answers[key] for key in text_to_verify):
                raise DeliveryStopped('答题后问卷或选值已变化')
        self._schema, self._answers = schema, selected
        return selected

    def _review_documents(self, filename):
        count = self.page.get_by_text(filename, exact=True).filter(visible=True).count()
        # 上传摘要直接给出文件名；同时检查可见文本里单列的其他简历文件。
        uploads = self.page.locator('[data-testid$="-upload"]:visible').all_inner_texts()
        file_labels = self.page.get_by_text(re.compile(r'\.(?:pdf|docx?|rtf|txt)$', re.I))
        visible_names = uploads + file_labels.filter(visible=True).all_inner_texts()
        other_files = tuple(sorted({name.strip() for name in visible_names if name.strip() != filename}))
        if self.page.locator(DOC).count():
            return Review(count, self._checked(), 'review_radio', other_files)
        return Review(count, self._document_selection, 'choose_documents', other_files)

    def review(self, filename):
        for _ in range(5):
            step = self._wait_form()
            if step == REVIEW:
                provisional = self._form_step_from_url(self.page.url) == PROFILE
                if not provisional:
                    self._wait_for_control(self._final(), f'button[可访问名称匹配 /{FINAL.pattern}/i]', REVIEW,
                                           state='visible')
                self._guard()
                if self._step() != REVIEW:
                    raise DeliveryStopped('提交按钮出现在未识别的步骤')
                if provisional or self._final().count():
                    return self._review_documents(filename)
            elif self._final().count():
                raise DeliveryStopped('提交按钮出现在未识别的步骤')
            if step == DOCUMENTS:
                self._check_document_questions()
                cover = self.page.get_by_role('radio', name="Don't include a cover letter", exact=True)
                if cover.count() == 1:
                    self._editable()
                    cover.check()
                self._document_selection = self._checked()
            elif EMPLOYER.fullmatch(step):
                self._check_answers()
            elif step != PROFILE:
                raise DeliveryStopped('未识别可继续的申请步骤')
            self._switch(dom_fallback=False)
        raise DeliveryStopped('未到达复核页')

    def submit(self):
        if self._clicked:
            raise DeliveryStopped('最终提交已执行')
        self._guard()
        if self._profile_transition and self._step() == REVIEW:
            self._wait_form(confirmed_review=True)
            self._guard()
        if self._step() != REVIEW or self._form_step_from_url(self.page.url) != REVIEW:
            raise DeliveryStopped('未到达复核页')
        self._clicked = True
        self.page.get_by_role('button', name=re.compile(r'^Submit application[\s\u2060]*$', re.I)).click()

    def success_page(self):
        started = monotonic()
        deadline = started + 10
        receipt = self.page.get_by_text(SUBMIT_SUCCESS_LINE).filter(visible=True).first
        for read_by in (started + 3, deadline):
            wait_ms = int((read_by - monotonic()) * 1000)
            if wait_ms > 0:
                try:
                    receipt.wait_for(state='visible', timeout=wait_ms)
                except (PatchrightTimeout, BrowserTimeout):
                    pass  # Read once at each deadline even if the receipt locator never matched.
            self._guard()
            text = self.page.locator('body').inner_text(timeout=max(1, int((deadline - monotonic()) * 1000)))
            url = self.page.url
            if judge_submit(url, self.number, text)[0] or monotonic() >= deadline:
                break
        return url, text
