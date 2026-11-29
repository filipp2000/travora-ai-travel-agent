from unittest.mock import Mock

import pytest
from requests.exceptions import HTTPError, Timeout
from tavily import TavilyClient

from services.research_outcome import research_text
from tools import flight_tool, tavily_tool


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"data": []}, "empty"),
        ({"detail": "unexpected"}, "failed"),
        ({"error": {"message": "private error body"}}, "failed"),
        ({"data": {}}, "failed"),
        ({"data": [{"flight": "private malformed row"}]}, "failed"),
    ],
    ids=["no_records", "missing_data", "provider_error", "non_list", "malformed_row"],
)
def test_flight_lookup_distinguishes_empty_and_malformed_data(monkeypatch, payload, expected):
    response = Mock()
    response.json.return_value = payload
    get = Mock(return_value=response)
    monkeypatch.setattr(flight_tool, "API_KEY", "offline")
    monkeypatch.setattr(flight_tool.requests, "get", get)

    assert flight_tool.search_flights_by_route("ATH", "FCO") == {
        "status": expected, "evidence": "",
    }
    get.assert_called_once_with(
        flight_tool.BASE_URL,
        params={"access_key": "offline", "limit": 10, "dep_iata": "ATH", "arr_iata": "FCO"},
        timeout=15,
    )


@pytest.mark.parametrize(
    ("stage", "failure"),
    [("raise_for_status", HTTPError), ("json", ValueError)],
    ids=["http_error", "invalid_json"],
)
def test_flight_errors_drop_exception_details(monkeypatch, caplog, stage, failure):
    response = Mock()
    getattr(response, stage).side_effect = failure("private exception detail")
    get = Mock(return_value=response)
    monkeypatch.setattr(flight_tool, "API_KEY", "offline")
    monkeypatch.setattr(flight_tool.requests, "get", get)

    assert flight_tool.search_flights_by_route("ATH", "FCO") == {
        "status": "failed", "evidence": "",
    }
    assert "private exception detail" not in caplog.text
    get.assert_called_once()


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"results": []}, "empty"),
        ([], "failed"),
        ({"results": "unexpected"}, "failed"),
        ({"results": [{"content": 123}]}, "failed"),
    ],
    ids=["no_records", "non_object", "non_list", "malformed_row"],
)
def test_tavily_sdk_payloads_are_checked(monkeypatch, payload, expected):
    sdk = TavilyClient(api_key="tvly-offline")
    response = Mock(status_code=200)
    response.json.return_value = payload
    post = Mock(return_value=response)
    monkeypatch.setattr(sdk.session, "post", post)
    monkeypatch.setattr(tavily_tool, "client", sdk)

    assert tavily_tool.tavily_search("Hotels in Rome") == {"status": expected, "evidence": ""}
    post.assert_called_once()
    assert post.call_args.kwargs["timeout"] == 15


def test_tavily_sdk_timeout_is_redacted(monkeypatch, caplog):
    sdk = TavilyClient(api_key="tvly-offline")
    post = Mock(side_effect=Timeout("private timeout detail"))
    monkeypatch.setattr(sdk.session, "post", post)
    monkeypatch.setattr(tavily_tool, "client", sdk)

    assert tavily_tool.tavily_search("Hotels in Rome") == {"status": "failed", "evidence": ""}
    assert "private timeout detail" not in caplog.text
    assert "(timeout)" in caplog.text
    post.assert_called_once()


@pytest.mark.parametrize("status_code", [401, 429], ids=["auth_error", "quota_error"])
def test_tavily_sdk_http_errors_are_redacted_without_retries(monkeypatch, caplog, status_code):
    sdk = TavilyClient(api_key="tvly-offline")
    response = Mock(status_code=status_code)
    response.json.return_value = {"detail": {"error": "private response body"}}
    post = Mock(return_value=response)
    monkeypatch.setattr(sdk.session, "post", post)
    monkeypatch.setattr(tavily_tool, "client", sdk)

    assert tavily_tool.tavily_search("Hotels in Rome") == {"status": "failed", "evidence": ""}
    assert "private response body" not in caplog.text
    post.assert_called_once()


def test_untyped_legacy_research_is_not_exposed_as_evidence():
    assert research_text("Old provider error with private details", "Flight") == (
        "Flight research could not be verified."
    )
