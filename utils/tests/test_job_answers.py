import json
import logging
from unittest.mock import patch

import pytest
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.test import AsyncClient, Client, RequestFactory

from utils.job_answers import PART, JobAnswerMiddleware, public_part

SECRET = "job-secret"


@pytest.fixture(autouse=True)
def on(settings):
    settings.JOB_ANSWERS_PRIVATE = True
    settings.INTERNAL_CRON_SECRET = SECRET


@pytest.fixture
def written():
    """The kept answers, as Google reads them: one JSON line each. The activity
    log writes its own lines to the same place."""
    lines = []

    class Keep(logging.Handler):
        def emit(self, record):
            entry = json.loads(record.getMessage())
            if entry["event"] == "job_answer":
                lines.append(entry)

    logger, handler = logging.getLogger("spark.private"), Keep()
    logger.addHandler(handler)
    yield lines
    logger.removeHandler(handler)


def answered(path, response, **headers):
    request = RequestFactory().post(path, headers=headers)
    return JobAnswerMiddleware(lambda _request: response).process_response(request, response)


def test_the_caller_gets_counts_and_the_full_answer_is_kept(written):
    full = {
        "ok": True,
        "log": "Alder Market: Ana Ruiz never clocked out",
        "error": "none for ana@brand.test",
        "tenants": [3, 17, "Client Brand"],
        "findings": [{"name": "Ana Ruiz"}, {"name": "Bo Lee"}],
        "report": {"rebuilt": 4, "next_after_id": 991, "store": "Alder Market", "rows": [1]},
        "Alder Market": 2,
        "url": "https://files.test/recap.pdf",
        "spend": 12.5,
    }
    response = answered(
        "/internal/cron/some-job", JsonResponse(full), **{"X-Cloud-Trace-Context": "abc/1;o=1"}
    )

    body = json.loads(response.content)
    pointer = body.pop("log")
    assert body == {
        "ok": True,
        "tenants": [3, 17],
        "findings": 2,
        "report": {"rebuilt": 4, "next_after_id": 991},
    }
    assert "some-job" in pointer and "abc" in pointer
    assert len(written) == 1
    assert written[0]["event"] == "job_answer" and written[0]["job"] == "some-job"
    assert written[0]["status"] == 200 and written[0]["trace"] == "abc"
    assert json.loads(written[0]["answer"]) == full


@pytest.mark.parametrize("status", [200, 400, 500])
def test_an_answer_that_is_not_json_is_kept_too(written, status):
    page = HttpResponse("<h1>Ana Ruiz</h1>", status=status)
    response = answered("/internal/cron/some-job", page)
    assert response.status_code == status
    assert b"Ana" not in response.content and list(json.loads(response.content)) == ["log"]
    assert written[0]["answer"] == "<h1>Ana Ruiz</h1>" and written[0]["status"] == status


def test_a_long_answer_is_kept_in_parts(written):
    text = "é" * (PART + 10)
    answered("/internal/cron/some-job", HttpResponse(text))
    assert [e["part"] for e in written] == [1, 2]
    assert "".join(e["answer"] for e in written) == text


def test_a_streamed_answer_does_not_pass_through(written):
    response = answered("/internal/cron/some-job", StreamingHttpResponse([b"Ana Ruiz"]))
    assert b"Ana" not in response.content and written[0]["answer"] == "(streamed)"


def test_other_pages_are_left_alone(written):
    for path in ("/internal/torch-sheet-event-confirmation", "/api/checkin/lookup"):
        assert json.loads(answered(path, JsonResponse({"name": "Ana"})).content) == {"name": "Ana"}
    assert written == []


def test_a_job_still_answers_when_the_log_cannot_be_written():
    with patch("utils.private_log.logger.info", side_effect=OSError("full")):
        response = answered("/internal/cron/some-job", JsonResponse({"ok": True, "name": "Ana"}))
    assert response.status_code == 200 and b"Ana" not in response.content


def test_public_part_of_anything_else_is_empty():
    assert public_part([1, 2]) == public_part("Ana") == public_part(None) == {}


@pytest.mark.django_db
def test_the_real_addresses(written):
    path = "/internal/cron/check-cron-health"
    refused = Client().post(path, headers={"X-Cron-Secret": "wrong"})
    assert refused.status_code in (401, 403) and written == []

    done = Client().post(path, headers={"X-Cron-Secret": SECRET})
    body = json.loads(done.content)
    assert done.status_code == 200 and "Kept in our own logs" in body["log"]
    assert not any(isinstance(v, str) for k, v in body.items() if k != "log")
    assert [e["job"] for e in written] == ["check-cron-health"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_the_real_addresses_from_the_async_server(written):
    done = await AsyncClient().post(
        "/internal/cron/check-cron-health", headers={"X-Cron-Secret": SECRET}
    )
    assert done.status_code == 200 and "Kept in our own logs" in json.loads(done.content)["log"]
    assert len(written) == 1
