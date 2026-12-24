"""Ordinary log lines keep addresses, keys and links out."""

import logging
import threading
import time

import pytest
from django.conf import settings
from django.core import signing
from django.test import RequestFactory
from django.urls import resolve

from utils import log_cleanup, security_log
from utils.log_cleanup import MAX_REQUEST_TEXT, MAX_TEXT, CleanFormatter, clean
from utils.security_log import ref


def line(message, *args, name="tenants", **more):
    record = logging.LogRecord(name, logging.INFO, __file__, 1, message, args, more.pop("exc", None))
    record.__dict__.update(more)
    return CleanFormatter("%(name)s %(message)s").format(record)


@pytest.mark.parametrize(
    "secret",
    [
        "jordan.sample+test@example.test",
        signing.dumps({"u": 1}, salt="sample"),
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJlLWhlcmU",
    ],
)
def test_values_are_replaced(secret):
    text = line("could not send to %s now", secret)
    assert secret not in text and text.endswith("now")


def test_keys_in_web_addresses():
    text = line("GET https://maps.example.test/api?address=1+Sample+Street&key=abc-123&limit=1")
    assert "Sample" not in text and "abc-123" not in text and "limit=1" in text


def test_tracebacks_too():
    import sys

    try:
        raise ValueError("no mailbox for jordan@example.test")
    except ValueError:
        text = line("send failed", exc=sys.exc_info())
    assert "ValueError" in text and "jordan" not in text


def test_a_check_in_link_has_the_same_code_as_in_the_activity_log():
    assert line("check-in failed code=%s", "SB-TEST77").endswith(f"link_ref={ref('SB-TEST77')}")


def test_a_refused_page_names_its_route():
    request = RequestFactory().get("/api/public/program/the-link-itself")
    request.resolver_match = resolve(request.path)
    text = line("Not Found: %s", request.path, name="django.request", request=request)
    assert text == "django.request Not Found: /api/public/program/<str:token>"


def test_ordinary_lines_stay_as_they_are():
    for text in ("recap 12 saved for tenant=3 in 0.31s", "GET /api/version 200", "a=b, c:d:e"):
        assert line(text) == f"tenants {text}"


def test_settings_use_it():
    assert settings.LOGGING["formatters"]["verbose"]["()"].endswith("CleanFormatter")
    for name in ("httpx", "httpcore"):
        assert settings.LOGGING["loggers"][name]["level"] == "WARNING"


@pytest.mark.parametrize(
    ("text", "private", "kept"),
    [
        ("bad input {'password': 'Sample-Word-77', 'first': 5}", "Sample-Word", "'first': 5"),
        ('{"password1": "a \\"b\\" Sample7", "ok": true}', "Sample7", '"ok": true'),
        ('body "{\\"password\\": \\"Sample-Word-77\\"}" sent', "Sample-Word", "sent"),
        ("retry with token=abc123 now", "abc123", "now"),
        ("Authorization: Bearer abc.def rest", "abc.def", "rest"),
        ("sent Bearer abc123def456 twice", "abc123def456", "twice"),
        ("reset code: 482913 used", "482913", "used"),
        ("{'code': '482913', 'id': 12}", "482913", "'id': 12"),
        ("{'firstName': 'Jordan', 'last_name': \"O'Sample\"} saved", "Sample", "saved"),
        ("last_name=Sample Jordan-Lee, id=4", "Sample", "id=4"),
        ("call (312) 555-0100 back", "555-0100", "back"),
        ("text +13125550100 back", "3125550100", "back"),
        ("{'mobile_number': '5550100'} kept", "5550100", "kept"),
        ("number 078-05-1120 given", "078-05-1120", "given"),
    ],
)
def test_private_values_are_hidden(text, private, kept):
    cleaned = line(text)
    assert private not in cleaned and kept in cleaned


@pytest.mark.parametrize(
    "text",
    [
        "max_tokens=1500 took 3.2s",
        "provider answered error_code=30007 status=failed",
        "redirect with code=not-found",
        "started 2026-12-22T10:11:12.345678+00:00 from 203.0.113.9",
        "record 6f1f7f0e-9b1c-4d7e-8a51-0c9f2b3a4d5e saved",
        "token: expired",
        'duplicate key: Key (tenant_id, user_id)=(4, 12) already exists.',
    ],
)
def test_useful_values_stay(text):
    assert line(text) == f"tenants {text}"


def test_values_the_database_repeats():
    failing = (
        'null value in column "x" violates not-null constraint\n'
        "DETAIL:  Failing row contains (7, Jordan Sample, 1 Sample St (rear),\n note, null)."
    )
    assert "Sample" not in line(failing) and "not-null constraint" in line(failing)
    taken = "duplicate key value\nDETAIL:  Key (lower(name))=(Jordan (Sample)) already exists."
    assert "Sample" not in line(taken) and line(taken).endswith("already exists.")
    for text in (
        'invalid input syntax for type integer: "Jordan Sample"',
        "invalid literal for int() with base 10: 'Jordan Sample'",
        "Field 'id' expected a number but got 'Jordan Sample'.",
        "Field 'id' expected a number but got ['Jordan Sample'].",
        "ValidationError: ['“Jordan “J” Sample” is not a valid UUID.']",
        "“Jordan Sample” value has an invalid date format.",
        "syntax error\nLINE 1: SELECT 'Jordan Sample'",
    ):
        assert "Sample" not in line(text)


@pytest.mark.parametrize("code", ["SB-TEST77", "sb-test77", "Sb-Test77"])
def test_a_check_in_code_in_any_letters(code):
    assert line("rate-limited code=%s", code).endswith(f"link_ref={ref('SB-TEST77')}")


@pytest.mark.parametrize(
    "part",
    ["a", "a.", "a@", "name ", "code", "code=", "password", "'password': '", "token=a", "x:y:", "pin:",
     "Key (", "Failing row contains (", "+1 312 ", "eyJ", "\\\"", "Bearer a", "?key=", "LINE 1: "],
)  # fmt: skip
def test_long_lines_take_little_time(part):
    text = (part * (MAX_TEXT // len(part) + 1))[:MAX_TEXT]
    began = time.perf_counter()
    clean(text)
    assert time.perf_counter() - began < 0.5  # a few thousandths of a second


@pytest.mark.parametrize(
    "part",
    ["Key (", '"Key (', "Key (K", "Key (((", "Key (lower(", "Key (a)=(", "Failing row contains (",
     "\n\nThe above ", "code=", "password: '", "a@b", "x\n"],
)  # fmt: skip
def test_very_long_lines_take_no_longer(part):
    text = (part * (15_000_000 // len(part) + 1))[:15_000_000]
    began = time.perf_counter()
    assert len(clean(text)) <= MAX_TEXT + 100
    assert time.perf_counter() - began < 1  # the pattern for "Key (" took eight seconds


LONG = "Sample words " * 20_000  # more than is kept of a line
TAKEN = "duplicate key value\nDETAIL:  Key (lower(name), tenant_id)=("
FAILING = "null value\nDETAIL:  Failing row contains ("
NEXT = "\nTraceback (most recent call last):\nValueError: kept"


@pytest.mark.parametrize(
    "text",
    [
        f"{TAKEN}Jordan {LONG}\nJordan, 4) already exists.{NEXT}",
        f"{FAILING}7, Jordan {LONG}\nJordan, null).{NEXT}",
        # The value starts in the part that is left out.
        f"{'line of a file ' * 6_000}{TAKEN}Jordan {LONG}\nJordan, 4) already exists.{NEXT}",
        f"{'line of a file ' * 6_000}{FAILING}7, Jordan {LONG}\nJordan, null).{NEXT}",
        f"{'line of a file ' * 6_000}{FAILING}7, Jordan {LONG}\nJordan, null).",
    ],
)
def test_a_database_value_that_is_cut(text):
    cleaned = clean(text)
    assert "Jordan" not in cleaned and len(cleaned) < MAX_TEXT
    assert cleaned.endswith("ValueError: kept") == text.endswith("ValueError: kept")


@pytest.mark.parametrize("words", [TAKEN, FAILING])
def test_a_database_value_that_starts_where_the_line_is_cut(words):
    at = MAX_TEXT * 2 // 3
    for back in range(0, len(words) + 20, 3):
        before = ("words " * at)[: at - back]
        cleaned = clean(f"{before}\n{words}Jordan, {'1, ' * MAX_TEXT}\nJordan, 4){NEXT}")
        assert "Jordan" not in cleaned and cleaned.endswith("ValueError: kept")


def test_a_long_line_without_a_database_value_keeps_its_end():
    text = f"started\n{'line of a file ' * 9_000}\nlast words"
    assert clean(text).startswith("started\nline") and clean(text).endswith("[cut] last words")


@pytest.mark.parametrize("part", ["code=a,", "code= ", "pin:"])
def test_a_long_line_of_a_check_in_page_is_cut_first(part):
    began = time.process_time()
    text = line("sent %s", part * (5_000_000 // len(part)), name="events.checkin_views")
    assert len(text) < 3 * MAX_TEXT
    assert time.process_time() - began < 0.3


@pytest.fixture
def request_to():
    """Start a request the way the middleware does, and end it."""
    tokens = []

    def start(path):
        tokens.append(security_log.begin(RequestFactory().post(path)))

    yield start
    for token in reversed(tokens):
        security_log.end(token)


def test_one_request_that_writes_thousands_of_lines(request_to):
    request_to("/api/public/checkin/SB-TEST77/recap")
    began = time.process_time()
    texts = [line("refused file %s", "pin:" * 250) for _ in range(14_000)]
    assert time.process_time() - began < 1.5
    assert sum("pin:" in text for text in texts) < 2 * MAX_REQUEST_TEXT / 1000
    # Our own words stay, so the line still says what happened.
    assert texts[-1].startswith("tenants refused file %s [values left out")


def in_a_thread(work):
    thread = threading.Thread(target=work)
    thread.start()
    thread.join()


def test_threads_that_do_not_know_their_request_share_a_limit(monkeypatch):
    monkeypatch.setitem(log_cleanup._background, "since", 0.0)
    texts: list[str] = []
    began = time.process_time()
    for _ in range(3_000):
        in_a_thread(lambda: texts.append(line("photo %s", "pin:" * 250)))
    assert time.process_time() - began < 1.5
    assert sum("pin:" in text for text in texts) < 2 * MAX_REQUEST_TEXT / 1000
    # A while later there is room again.
    monkeypatch.setitem(log_cleanup._background, "since", -log_cleanup.BACKGROUND_SECONDS)
    in_a_thread(lambda: texts.append(line("photo %s", "a.jpg")))
    assert texts[-1].endswith("photo a.jpg")


def test_a_command_may_write_as_much_as_it_needs():
    texts = [line("recap %s done %s", n, "x" * 5_000) for n in range(100)]
    assert not any("left out" in text for text in texts)


def test_a_later_line_keeps_nothing_that_was_sent(request_to):
    request_to("/api/public/checkin/SB-TEST77/recap")
    while "left out" not in line("refused file %s", "x" * 9_000):
        pass
    try:
        raise ValueError("no mailbox for jordan@example.test")
    except ValueError:
        import sys

        text = line("save failed for %s", "Jordan Sample", exc=sys.exc_info())
    assert "save failed for %s" in text and "ordan" not in text
    # Text without values to fill in may be made of what somebody sent.
    assert "Jordan" not in line("save failed for Jordan Sample")


def test_a_new_request_starts_over(request_to):
    request_to("/api/public/checkin/SB-TEST77/recap")
    while "left out" not in line("refused file %s", "x" * 9_000):
        pass
    request_to("/api/public/checkin/SB-TEST77/recap")
    assert line("refused file %s", "a.jpg").endswith("refused file a.jpg")


@pytest.mark.parametrize("path", ["/internal/cron/sample", "/api/tasks/sample"])
def test_a_scheduled_job_may_write_as_much_as_it_needs(request_to, path):
    request_to(path)
    texts = [line("recap %s done %s", n, "x" * 5_000) for n in range(100)]
    assert not any("left out" in text for text in texts)
