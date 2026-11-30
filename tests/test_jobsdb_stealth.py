import os
from unittest.mock import Mock

import pytest

from jobpilot import jobsdb_stealth
from jobpilot.jobsdb_apply import DeliveryStopped
from jobpilot.jobsdb_live import CHALLENGE


class Session:
    def __init__(self, **options):
        self.options = options
        self.context = Mock()
        self.context.new_page.return_value = "page"
        self.closed = False

    def __enter__(self):
        return self

    def close(self):
        self.closed = True


def test_launch_uses_real_chrome_profile_and_proxy(tmp_path, monkeypatch):
    session = Session()
    captured = {}

    def open_session(**options):
        captured.update(options)
        return session

    monkeypatch.setattr(jobsdb_stealth, "_session", open_session)
    monkeypatch.setattr(jobsdb_stealth, "_profile_owner", lambda profile: None)
    monkeypatch.setattr(jobsdb_stealth.jobsdb_chrome, "proxy",
                        lambda: {"server": "http://127.0.0.1:7897",
                                 "bypass": jobsdb_stealth.jobsdb_chrome.BYPASS_DOMAINS})
    browser = jobsdb_stealth.Browser(tmp_path)
    assert browser.start() == "page"
    assert captured == {
        "headless": False, "real_chrome": True, "google_search": False,
        "user_data_dir": str(tmp_path / "profile" / "chrome"), "timeout": 60000, "retries": 1,
        "additional_args": {"proxy": {"server": "http://127.0.0.1:7897",
                                      "bypass": jobsdb_stealth.jobsdb_chrome.BYPASS_DOMAINS}},
    }
    browser.stop()
    assert session.closed and browser.page is None


def test_busy_profile_is_reported_before_launch(tmp_path, monkeypatch):
    monkeypatch.setattr(jobsdb_stealth, "_profile_owner", lambda profile: 314)
    monkeypatch.setattr(jobsdb_stealth, "_session", Mock(side_effect=AssertionError))
    with pytest.raises(RuntimeError, match="资料正被占用"):
        jobsdb_stealth.Browser(tmp_path).start()


def test_profile_owner_reads_live_pid_only(tmp_path):
    profile = tmp_path / "chrome"
    profile.mkdir()
    (profile / "SingletonLock").symlink_to(f"localhost-{os.getpid()}")
    assert jobsdb_stealth._profile_owner(profile) == os.getpid()
    (profile / "SingletonLock").unlink()
    (profile / "SingletonLock").symlink_to("localhost-4194304")
    assert jobsdb_stealth._profile_owner(profile) is None


def test_solver_failure_keeps_challenge_reason(tmp_path):
    browser = jobsdb_stealth.Browser(tmp_path)
    browser._session = Mock()
    browser._session._cloudflare_solver.side_effect = RuntimeError("solver unavailable")
    with pytest.raises(DeliveryStopped, match=CHALLENGE):
        browser.solve(Mock())
