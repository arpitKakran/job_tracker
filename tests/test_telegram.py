"""Tests for outreach/telegram.py: formatting and sending (no real network calls)."""
import httpx
import pytest

from core.models import Decision, Job
from outreach import telegram
from outreach.telegram import MAX_MESSAGE_LENGTH, TelegramNotifier
from storage.job_repo import top_matches


def make_job(role="Software Engineer Intern", company="Elip", score=55, **kw):
    defaults = dict(
        source="linkedin",
        job_url="https://www.linkedin.com/jobs/view/123",
        location="Gurugram, Haryana, India",
    )
    defaults.update(kw)
    job = Job(company=company, role=role, **defaults)
    job.score = score
    job.decision = kw.get("decision", Decision.APPLY_LATER)
    job.reason = "Role matches 'software engineer'; Location: Gurugram"
    return job


class FakeResponse:
    def __init__(self, status_code=200, data=None):
        self.status_code = status_code
        self._data = {"ok": True, "result": {}} if data is None else data
        self.content = b"{}"
        self.text = str(self._data)

    def json(self):
        return self._data


# ---------------------------------------------------------------- format_matches

def test_format_includes_role_company_score_reason_and_link():
    text = TelegramNotifier.format_matches([make_job()])
    assert "Your top 3 jobs today" in text
    assert "Software Engineer Intern" in text
    assert "Elip" in text
    assert "score 55" in text
    assert "Role matches &#x27;software engineer&#x27;" in text
    assert 'href="https://www.linkedin.com/jobs/view/123"' in text


def test_format_numbers_each_job():
    jobs = [make_job(role=f"Role {i}") for i in range(3)]
    text = TelegramNotifier.format_matches(jobs)
    assert "1. <b>Role 0</b>" in text
    assert "2. <b>Role 1</b>" in text
    assert "3. <b>Role 2</b>" in text


def test_format_escapes_html_in_company_and_role():
    text = TelegramNotifier.format_matches([make_job(role="C++ <Dev> & Ops", company="A&B <Labs>")])
    assert "A&amp;B &lt;Labs&gt;" in text
    assert "C++ &lt;Dev&gt; &amp; Ops" in text
    assert "<Labs>" not in text and "<Dev>" not in text


def test_format_escapes_quotes_in_url():
    text = TelegramNotifier.format_matches([make_job(job_url='https://x.com/a"onclick="b')])
    assert 'href="https://x.com/a&quot;onclick=&quot;b"' in text


def test_format_with_no_jobs():
    assert "No new matches" in TelegramNotifier.format_matches([])


def test_long_list_is_cut_to_telegram_limit():
    jobs = [make_job(role=f"Software Engineer {i} " + "x" * 200) for i in range(100)]
    text = TelegramNotifier.format_matches(jobs)
    assert len(text) <= MAX_MESSAGE_LENGTH
    assert text.endswith("(message shortened)")
    # cut on a line boundary, so no half-written tag is left open
    assert text.count("<b>") == text.count("</b>")
    assert text.count("<a ") == text.count("</a>")


# ---------------------------------------------------------------- send

def test_is_configured_needs_both_values():
    assert TelegramNotifier(token="t", chat_id="1").is_configured()
    assert not TelegramNotifier(token="", chat_id="1").is_configured()
    assert not TelegramNotifier(token="t", chat_id="").is_configured()


def test_send_without_token_returns_false_and_makes_no_request(monkeypatch):
    def boom(*a, **kw):
        raise AssertionError("network call made")

    monkeypatch.setattr(telegram.httpx, "post", boom)
    assert TelegramNotifier(token="", chat_id="123").send("hi") is False


def test_send_posts_expected_url_and_payload(monkeypatch):
    calls = {}

    def fake_post(url, json=None, timeout=None):
        calls.update(url=url, json=json, timeout=timeout)
        return FakeResponse()

    monkeypatch.setattr(telegram.httpx, "post", fake_post)
    assert TelegramNotifier(token="123:ABC", chat_id="42").send("<b>hi</b>") is True
    assert calls["url"] == "https://api.telegram.org/bot123:ABC/sendMessage"
    assert calls["json"] == {
        "chat_id": "42",
        "text": "<b>hi</b>",
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    assert calls["timeout"]


def test_send_returns_false_when_telegram_rejects(monkeypatch):
    monkeypatch.setattr(
        telegram.httpx, "post",
        lambda *a, **kw: FakeResponse(400, {"ok": False, "description": "Bad Request: chat not found"}),
    )
    assert TelegramNotifier(token="t", chat_id="1").send("hi") is False


def test_send_never_raises_on_network_error_and_hides_token(monkeypatch, caplog):
    def fail(url, **kw):
        raise httpx.ConnectError(f"cannot reach {url}")

    monkeypatch.setattr(telegram.httpx, "post", fail)
    assert TelegramNotifier(token="SECRET123", chat_id="1").send("hi") is False
    assert "SECRET123" not in caplog.text


# ---------------------------------------------------------------- top_matches

def test_top_matches_skips_zero_and_skip_and_sorts():
    jobs = [
        make_job(role="a", score=0),
        make_job(role="b", score=40, decision=Decision.SKIP),
        make_job(role="c", score=45),
        make_job(role="d", score=70),
        make_job(role="e", score=55),
        make_job(role="f", score=50),
    ]
    assert [j.role for j in top_matches(jobs)] == ["d", "e", "f"]


def test_top_matches_excludes_handled_jobs():
    a, b = make_job(role="a", score=70), make_job(role="b", score=60)
    assert top_matches([a, b], exclude_ids={a.job_id}) == [b]
