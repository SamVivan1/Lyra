"""A busy server is asked again; any other error is not.

MusicBrainz answers 503 with ``Retry-After: 1`` whenever it is busy, however
slowly it is asked, and an unanswered lookup drops a recommendation.
"""

import pytest
import requests

from lyra.api.base import APIError, BaseAPIClient


def _response(status, headers=None):
    response = requests.Response()
    response.status_code = status
    response.headers.update(headers or {})
    response._content = b'{"ok": true}'
    return response


@pytest.fixture
def ask(monkeypatch):
    """GET against scripted responses; return (result or status, requests sent, waits)."""

    def run(*responses):
        queue, waits = list(responses), []
        monkeypatch.setattr("lyra.api.base.requests.get", lambda *a, **k: queue.pop(0))
        monkeypatch.setattr("lyra.api.base.time.sleep", waits.append)
        try:
            result = BaseAPIClient("http://api", rate_limit_delay=0)._get("/x")
        except APIError as e:
            result = e.status
        return result, len(responses) - len(queue), waits

    return run


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_a_busy_server_is_asked_again_after_the_wait_it_names(ask, status):
    assert ask(_response(status, {"Retry-After": "3"}), _response(200)) == ({"ok": True}, 2, [3])


def test_a_server_that_stays_busy_is_given_up(ask):
    result, sent, _ = ask(*[_response(503)] * 5)

    assert (result, sent) == (503, 4)


def test_a_long_or_unreadable_wait_is_bounded(ask):
    _, _, waits = ask(
        _response(503, {"Retry-After": "86400"}),
        _response(503, {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}),
        _response(200),
    )

    assert waits == [30, 2]


def test_an_answer_without_content_is_no_error(ask):
    assert ask(_response(204)) == (None, 1, [])


def test_an_unreachable_server_is_an_error_and_not_an_empty_answer(monkeypatch):
    def refuse(*args, **kwargs):
        raise requests.exceptions.ConnectionError("refused")

    monkeypatch.setattr("lyra.api.base.requests.get", refuse)
    monkeypatch.setattr("lyra.api.base.requests.post", refuse)
    client = BaseAPIClient("http://api", rate_limit_delay=0)

    with pytest.raises(APIError):
        client._get("/x")
    with pytest.raises(APIError):
        client._post("/x", {})


def test_another_error_is_not_retried(ask):
    assert ask(_response(404), _response(200)) == (404, 1, [])
