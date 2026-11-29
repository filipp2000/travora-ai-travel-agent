import asyncio
import importlib
import json
from datetime import date
from threading import Event
from unittest.mock import Mock

import pytest
from httpx import ASGITransport, AsyncClient
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import ValidationError
from requests.exceptions import Timeout

from pydantic_models.api_response import ResponseType, TravelResponse
from pydantic_models.travel_request import RequestIntent, TravelCapability
from pydantic_models.trip_context import BudgetScope, TripContextUpdate, TripTurn
from services.research_outcome import FLIGHT_EVIDENCE_SCOPE


THREAD_ID = "trip_" + "a" * 32
BRIEF_REVISION = "a" * 32


@pytest.mark.parametrize(
    ("status", "response_type", "brief"),
    [
        ("completed", "clarification", None),
        ("requires_input", "message", None),
        ("requires_confirmation", "trip_brief", None),
        ("completed", "message", {"destination": "Rome"}),
        ("cancelled", "travel_result", None),
        ("completed", None, None),
    ],
    ids=[
        "terminal_clarification",
        "pending_message",
        "missing_brief",
        "unexpected_brief",
        "cancelled_result",
        "missing_semantic_type",
    ],
)
def test_invalid_response_combinations(status, response_type, brief):
    with pytest.raises(ValidationError):
        TravelResponse(
            status=status,
            response_type=response_type,
            thread_id=THREAD_ID,
            answer="Reply",
            brief=brief,
        )


@pytest.fixture
def offline_app(monkeypatch):
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    monkeypatch.setenv("DATABASE_URL", "postgresql://test:test@localhost/travora")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_offline")
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-offline")
    app_module = importlib.import_module("app")
    backend = importlib.import_module("backend")

    graph = backend.graph.compile(
        checkpointer=InMemorySaver(serde=backend.checkpoint_serializer)
    )
    monkeypatch.setattr(backend, "travel_graph", graph)
    # Verify HTTP transport without running the PostgreSQL startup lifespan.
    client = TestClient(app_module.app)
    try:
        yield client, backend, graph
    finally:
        client.close()


def test_travel_api_classifies_scope_interrupts_and_generated_result(
    offline_app, monkeypatch
):
    client, backend, graph = offline_app
    extract = Mock(
        side_effect=[
            TripTurn(intent=RequestIntent.OUT_OF_SCOPE, update=TripContextUpdate()),
            TripTurn(
                intent=RequestIntent.TRAVEL,
                update=TripContextUpdate(
                    capabilities={TravelCapability.ITINERARY},
                    destination="Rome",
                ),
            ),
            TripTurn(
                intent=RequestIntent.TRAVEL,
                update=TripContextUpdate(
                    duration_days=3,
                    dates_flexible=True,
                    travelers=2,
                ),
            ),
        ]
    )
    synthesize = Mock(return_value=AIMessage(content="A three-day Rome itinerary."))
    flights = Mock(side_effect=AssertionError("Flights were not requested."))
    search = Mock(side_effect=AssertionError("Web research was not requested."))
    monkeypatch.setattr("workflow.nodes.extract_trip_turn", extract)
    monkeypatch.setattr("workflow.nodes.search_flights_by_route", flights)
    monkeypatch.setattr("workflow.nodes.tavily_search", search)
    monkeypatch.setattr(type(backend.llm), "invoke", synthesize)

    scope_response = client.post(
        "/api/travel", json={"action": "start", "message": "Who invented Python?"}
    )
    assert scope_response.status_code == 200
    scope = scope_response.json()
    assert (scope["status"], scope["response_type"]) == ("completed", "message")
    assert scope["answer"].startswith("Travora specializes")
    assert scope["brief"] is None

    details_response = client.post(
        "/api/travel", json={"action": "start", "message": "Plan a trip to Rome."}
    )
    assert details_response.status_code == 200
    details = details_response.json()
    assert (details["status"], details["response_type"]) == (
        "requires_input", "clarification",
    )
    thread_id = details["thread_id"]
    assert thread_id != scope["thread_id"]

    wrong_phase = client.post(
        "/api/travel", json={
            "action": "build", "thread_id": thread_id, "brief_revision": BRIEF_REVISION,
        }
    )
    assert wrong_phase.status_code == 409
    assert wrong_phase.json() == {
        "success": False,
        "error": "This trip is waiting for a different action.",
    }

    malformed = client.post(
        "/api/travel", json={"action": "build", "message": "yes", "thread_id": thread_id}
    )
    assert malformed.status_code == 422
    assert "detail" in malformed.json()
    assert extract.call_count == 2
    synthesize.assert_not_called()

    brief_response = client.post(
        "/api/travel",
        json={
            "action": "reply",
            "thread_id": thread_id,
            "message": "Three flexible days for two.",
        },
    )
    assert brief_response.status_code == 200
    brief = brief_response.json()
    assert (brief["status"], brief["response_type"]) == (
        "requires_confirmation", "trip_brief",
    )
    assert brief["thread_id"] == thread_id
    assert brief["brief"]["destination"] == "Rome"
    synthesize.assert_not_called()

    result_response = client.post(
        "/api/travel", json={
            "action": "build", "thread_id": thread_id, "brief_revision": brief["brief_revision"],
        }
    )
    assert result_response.status_code == 200
    assert result_response.json() == {
        "success": True,
        "status": "completed",
        "response_type": "travel_result",
        "thread_id": thread_id,
        "answer": "A three-day Rome itinerary.",
        "flight_results": "",
        "hotel_results": "",
        "activity_results": "",
        "itinerary": "",
        "brief": None,
        "brief_revision": None,
    }
    snapshot = graph.get_state({"configurable": {"thread_id": thread_id}})
    assert snapshot.values["terminal_response_type"] is ResponseType.TRAVEL_RESULT
    assert extract.call_count == 3
    synthesize.assert_called_once()
    flights.assert_not_called()
    search.assert_not_called()


def test_cancel_returns_message_and_closes_pending_session(offline_app, monkeypatch):
    client, _, _ = offline_app
    extract = Mock(
        return_value=TripTurn(
            intent=RequestIntent.TRAVEL,
            update=TripContextUpdate(capabilities={TravelCapability.ITINERARY}),
        )
    )
    monkeypatch.setattr("workflow.nodes.extract_trip_turn", extract)
    pending = client.post(
        "/api/travel", json={"action": "start", "message": "Help me plan a trip."}
    )
    assert pending.status_code == 200
    thread_id = pending.json()["thread_id"]

    cancelled = client.post(
        "/api/travel", json={"action": "cancel", "thread_id": thread_id}
    )
    assert cancelled.status_code == 200
    assert cancelled.json() == {
        "success": True,
        "status": "cancelled",
        "response_type": "message",
        "thread_id": thread_id,
        "answer": "Trip planning cancelled.",
        "flight_results": "",
        "hotel_results": "",
        "activity_results": "",
        "itinerary": "",
        "brief": None,
        "brief_revision": None,
    }
    reply = client.post(
        "/api/travel", json={"action": "reply", "thread_id": thread_id, "message": "Rome"}
    )
    assert reply.status_code == 409
    extract.assert_called_once()


def test_greeting_is_chat_only_and_mixed_travel_uses_a_fresh_thread(
    offline_app, monkeypatch
):
    client, backend, graph = offline_app
    structured = Mock()
    structured.invoke.side_effect = [
        TripTurn(
            intent=RequestIntent.GREETING,
            update=TripContextUpdate(
                capabilities={TravelCapability.ITINERARY}, destination="Rome",
            ),
        ),
        TripTurn(
            intent=RequestIntent.TRAVEL,
            update=TripContextUpdate(
                capabilities={TravelCapability.ITINERARY}, destination="London",
            ),
        ),
    ]
    with_structured_output = Mock(return_value=structured)
    synthesize = Mock()
    flights = Mock()
    search = Mock()
    monkeypatch.setattr(type(backend.llm), "with_structured_output", with_structured_output)
    monkeypatch.setattr(type(backend.llm), "invoke", synthesize)
    monkeypatch.setattr("workflow.nodes.search_flights_by_route", flights)
    monkeypatch.setattr("workflow.nodes.tavily_search", search)

    response = client.post("/api/travel", json={"action": "start", "message": "Hi"})
    assert response.status_code == 200
    greeting = response.json()
    assert (greeting["status"], greeting["response_type"]) == ("completed", "message")
    assert greeting["answer"] == "Hi! I can help you plan a trip. Where would you like to go?"
    assert greeting["brief"] is None
    greeting_config = {"configurable": {"thread_id": greeting["thread_id"]}}
    greeting_state = graph.get_state(greeting_config).values
    assert greeting_state["parsed_request"].intent is RequestIntent.GREETING
    assert not greeting_state["parsed_request"].capabilities
    assert greeting_state["trip_context"].destination is None
    structured.invoke.assert_called_once()

    response = client.post(
        "/api/travel",
        json={"action": "start", "message": "Hi, plan a trip to London."},
    )
    assert response.status_code == 200
    travel = response.json()
    assert (travel["status"], travel["response_type"]) == (
        "requires_input", "clarification",
    )
    assert travel["thread_id"] != greeting["thread_id"]
    travel_config = {"configurable": {"thread_id": travel["thread_id"]}}
    assert graph.get_state(travel_config).values["trip_context"].destination == "London"
    assert structured.invoke.call_count == 2
    assert with_structured_output.call_count == 2
    synthesize.assert_not_called()
    flights.assert_not_called()
    search.assert_not_called()


@pytest.mark.parametrize("final_action", ["build", "cancel"], ids=["reapprove", "cancel"])
def test_technical_location_correction_requires_fresh_approval(
    offline_app, monkeypatch, final_action,
):
    client, backend, graph = offline_app
    nodes = importlib.import_module("workflow.nodes")
    reassess = Mock(wraps=nodes.assess_trip_readiness)
    extract = Mock(return_value=TripTurn(
        intent=RequestIntent.TRAVEL,
        update=TripContextUpdate(
            capabilities={TravelCapability.FLIGHTS},
            origin="Unknown departure",
            destination="Rome",
            travel_month="2099-06",
            travelers=2,
            budget_amount=4000,
            budget_currency="EUR",
            budget_scope=BudgetScope.TOTAL_TRIP,
        ),
    ))
    flights = Mock(return_value={"status": "success", "evidence": "Route information."})
    search = Mock(side_effect=AssertionError("Web research was not requested."))
    synthesize = Mock(return_value=AIMessage(content="Flight information for Rome."))
    monkeypatch.setattr("workflow.nodes.extract_trip_turn", extract)
    monkeypatch.setattr(nodes, "assess_trip_readiness", reassess)
    monkeypatch.setattr("workflow.nodes.search_flights_by_route", flights)
    monkeypatch.setattr("workflow.nodes.tavily_search", search)
    monkeypatch.setattr(type(backend.llm), "invoke", synthesize)

    started = client.post(
        "/api/travel", json={"action": "start", "message": "Find flights to Rome."}
    )
    assert started.status_code == 200
    initial = started.json()
    assert initial["response_type"] == "trip_brief"
    assert initial["brief"]["origin"] == "Unknown departure"
    thread_id = initial["thread_id"]

    def act(action, **fields):
        if action == "build":
            fields.setdefault("brief_revision", initial["brief_revision"])
        return client.post(
            "/api/travel", json={"action": action, "thread_id": thread_id, **fields}
        )

    first_build = act("build")
    assert first_build.status_code == 200
    assert first_build.json()["response_type"] == "clarification"
    assert "departing from" in first_build.json()["answer"]
    assert act("build").status_code == 409

    unresolved = act("reply", message="Still unknown")
    assert unresolved.status_code == 200
    assert unresolved.json()["response_type"] == "clarification"
    assert unresolved.json()["answer"] == first_build.json()["answer"]
    assert act("build").status_code == 409
    flights.assert_not_called()
    synthesize.assert_not_called()

    corrected = act("reply", message="Athens")
    assert corrected.status_code == 200
    flights.assert_not_called()
    search.assert_not_called()
    synthesize.assert_not_called()
    updated = corrected.json()
    assert (updated["status"], updated["response_type"]) == (
        "requires_confirmation", "trip_brief",
    )
    assert updated["thread_id"] == thread_id
    assert updated["brief"] == {**initial["brief"], "origin": "Athens"}
    state = graph.get_state({"configurable": {"thread_id": thread_id}}).values
    assert state["brief_decision"] is None
    assert state["trip_readiness"].ready
    assert state["trip_context"].origin == state["parsed_request"].origin == "Athens"
    assert [call.args[0].origin for call in reassess.call_args_list] == [
        "Unknown departure", "Athens",
    ]
    assert act("reply", message="Yes").status_code == 409
    extract.assert_called_once()

    assert updated["brief_revision"] != initial["brief_revision"]
    assert act("build").status_code == 409
    flights.assert_not_called()
    synthesize.assert_not_called()
    approval = {"brief_revision": updated["brief_revision"]} if final_action == "build" else {}
    finished = act(final_action, **approval)
    assert finished.status_code == 200
    if final_action == "build":
        assert finished.json()["response_type"] == "travel_result"
        flights.assert_called_once_with(departure_iata="ATH", arrival_iata="FCO")
        synthesize.assert_called_once()
        prompt = synthesize.call_args.args[0][-1].content
        assert "Latest accepted trip input:\nAthens" in prompt
        request = json.loads(prompt.split("Structured request:\n", 1)[1].split("\n\n", 1)[0])
        assert request["origin"] == "Athens"
        assert request["travel_month"] == updated["brief"]["travel_period"] == "2099-06"
        assert request["budget_scope"] == updated["brief"]["budget"]["scope"] == "total_trip"
    else:
        assert finished.json()["status"] == "cancelled"
        assert act("build").status_code == 409
        flights.assert_not_called()
        synthesize.assert_not_called()
    search.assert_not_called()


def test_invalid_backend_response_keeps_generic_http_error(offline_app, monkeypatch):
    client, _, _ = offline_app
    result = {
        "status": "completed",
        "response_type": "clarification",
        "thread_id": THREAD_ID,
        "answer": "Invalid internal response.",
    }
    monkeypatch.setattr("app.run_travel_agent", Mock(return_value=result))

    response = client.post(
        "/api/travel", json={"action": "start", "message": "Plan a trip to Rome."}
    )

    assert response.status_code == 500
    assert response.json() == {
        "success": False,
        "error": "An unexpected error occurred. Please try again.",
    }


@pytest.mark.parametrize(
    ("message", "intent"),
    [("Who invented Python?", RequestIntent.OUT_OF_SCOPE), ("Hi", RequestIntent.GREETING)],
    ids=["out_of_scope", "greeting"],
)
def test_unrelated_reply_repeats_the_question_without_reassessing_readiness(
    offline_app, monkeypatch, message, intent
):
    client, backend, graph = offline_app
    extract = Mock(
        side_effect=[
            TripTurn(
                intent=RequestIntent.TRAVEL,
                update=TripContextUpdate(
                    capabilities={TravelCapability.ITINERARY},
                    destination="Rome",
                ),
            ),
            TripTurn(
                intent=intent,
                update=TripContextUpdate(destination="Paris"),
            ),
        ]
    )
    synthesize = Mock()
    flights = Mock()
    search = Mock()
    monkeypatch.setattr("workflow.nodes.extract_trip_turn", extract)
    monkeypatch.setattr(type(backend.llm), "invoke", synthesize)
    monkeypatch.setattr("workflow.nodes.search_flights_by_route", flights)
    monkeypatch.setattr("workflow.nodes.tavily_search", search)
    start = client.post(
        "/api/travel", json={"action": "start", "message": "Plan a trip to Rome."}
    ).json()
    thread_id = start["thread_id"]
    config = {"configurable": {"thread_id": thread_id}}
    before = graph.get_state(config).values
    reassess = Mock(side_effect=AssertionError("Readiness must remain unchanged."))
    monkeypatch.setattr("workflow.nodes.assess_trip_readiness", reassess)

    response = client.post(
        "/api/travel",
        json={"action": "reply", "thread_id": thread_id, "message": message},
    )

    assert response.status_code == 200
    reply = response.json()
    assert (reply["status"], reply["response_type"]) == (
        "requires_input", "clarification",
    )
    assert reply["thread_id"] == thread_id
    assert reply["answer"].endswith(start["answer"])
    assert reply["answer"] != start["answer"]
    assert reply["brief"] is None
    after = graph.get_state(config).values
    for field in ("trip_context", "parsed_request", "trip_readiness", "user_query"):
        assert after[field] == before[field]
    assert after["messages"][-1].content == message
    assert extract.call_count == 2
    assert extract.call_args.kwargs["pending_question"] == start["answer"]
    reassess.assert_not_called()
    synthesize.assert_not_called()
    flights.assert_not_called()
    search.assert_not_called()


@pytest.mark.parametrize(
    ("message", "intent", "update"),
    [
        (
            "Who invented Python?",
            RequestIntent.OUT_OF_SCOPE,
            TripContextUpdate(destination="Paris"),
        ),
        ("Hi", RequestIntent.GREETING, TripContextUpdate()),
        ("yes", RequestIntent.UNCLEAR, TripContextUpdate()),
        ("yes", RequestIntent.TRAVEL, TripContextUpdate()),
        ("Keep Rome.", RequestIntent.TRAVEL, TripContextUpdate(destination="Rome")),
    ],
    ids=["out_of_scope", "greeting", "unclear_yes", "travel_yes", "same_trip_fact"],
)
def test_unchanged_edit_preserves_the_reviewed_request_for_explicit_build(
    offline_app, monkeypatch, message, intent, update
):
    client, backend, graph = offline_app
    original = "Plan three flexible days in Rome from Athens for two."
    extract = Mock(
        side_effect=[
            TripTurn(
                intent=RequestIntent.TRAVEL,
                update=TripContextUpdate(
                    capabilities={TravelCapability.ITINERARY},
                    origin="Athens",
                    destination="Rome",
                    duration_days=3,
                    dates_flexible=True,
                    travelers=2,
                ),
            ),
            TripTurn(intent=intent, update=update),
        ]
    )
    synthesize = Mock(return_value=AIMessage(content="A three-day Rome itinerary."))
    flights = Mock(return_value={"status": "success", "evidence": "Flight research for Rome"})
    search = Mock(return_value={"status": "success", "evidence": "Hotel research for Rome"})
    monkeypatch.setattr("workflow.nodes.extract_trip_turn", extract)
    monkeypatch.setattr(type(backend.llm), "invoke", synthesize)
    monkeypatch.setattr("workflow.nodes.search_flights_by_route", flights)
    monkeypatch.setattr("workflow.nodes.tavily_search", search)
    initial = client.post("/api/travel", json={"action": "start", "message": original})
    assert initial.status_code == 200
    start = initial.json()
    assert start["response_type"] == "trip_brief"
    thread_id = start["thread_id"]
    config = {"configurable": {"thread_id": thread_id}}
    before = graph.get_state(config).values

    response = client.post(
        "/api/travel", json={"action": "edit", "thread_id": thread_id, "message": message}
    )

    assert response.status_code == 200
    repeated = response.json()
    assert (repeated["status"], repeated["response_type"]) == (
        "requires_confirmation", "trip_brief",
    )
    assert repeated["thread_id"] == thread_id
    assert repeated["brief"] == start["brief"]
    assert "unchanged" in repeated["answer"]
    after = graph.get_state(config).values
    for field in ("trip_context", "parsed_request", "trip_readiness", "user_query"):
        assert after[field] == before[field]
    assert after["messages"][-1].content == message
    synthesize.assert_not_called()
    flights.assert_not_called()
    search.assert_not_called()

    built = client.post("/api/travel", json={
        "action": "build", "thread_id": thread_id, "brief_revision": repeated["brief_revision"],
    })
    assert built.status_code == 200
    assert built.json()["response_type"] == "travel_result"
    assert extract.call_count == 2
    flights.assert_called_once_with(departure_iata="ATH", arrival_iata="FCO")
    search.assert_called_once_with(
        "Best hotels in Rome. travel period: Flexible dates. for 2 travelers"
    )
    synthesize.assert_called_once()
    prompt = synthesize.call_args.args[0][-1].content
    assert f"Latest accepted trip input:\n{original}" in prompt
    assert f"\n{message}\n" not in prompt
    assert before["parsed_request"].model_dump_json(exclude_none=True) in prompt


def test_material_edit_can_reopen_details_and_require_a_new_brief(
    offline_app, monkeypatch
):
    client, backend, _ = offline_app
    extract = Mock(
        side_effect=[
            TripTurn(
                intent=RequestIntent.TRAVEL,
                update=TripContextUpdate(
                    capabilities={TravelCapability.ITINERARY},
                    destination="Rome",
                    duration_days=3,
                    dates_flexible=True,
                    travelers=2,
                ),
            ),
            TripTurn(
                intent=RequestIntent.UNCLEAR,
                update=TripContextUpdate(),
            ),
            TripTurn(
                intent=RequestIntent.TRAVEL,
                update=TripContextUpdate(end_date=date(2099, 5, 3)),
            ),
            TripTurn(
                intent=RequestIntent.TRAVEL,
                update=TripContextUpdate(start_date=date(2099, 5, 1)),
            ),
        ]
    )
    synthesize = Mock()
    monkeypatch.setattr("workflow.nodes.extract_trip_turn", extract)
    monkeypatch.setattr(type(backend.llm), "invoke", synthesize)
    start = client.post(
        "/api/travel", json={"action": "start", "message": "Three flexible days in Rome for two."}
    )
    assert start.status_code == 200
    original_brief = start.json()["brief"]
    thread_id = start.json()["thread_id"]

    unchanged = client.post(
        "/api/travel",
        json={"action": "edit", "thread_id": thread_id, "message": "What?"},
    )
    assert unchanged.status_code == 200
    assert unchanged.json()["brief"] == original_brief

    edited = client.post(
        "/api/travel",
        json={"action": "edit", "thread_id": thread_id, "message": "Finish May 3, 2099."},
    )
    assert edited.status_code == 200
    assert edited.json()["response_type"] == "clarification"
    assert "start date" in edited.json()["answer"]
    assert client.post(
        "/api/travel", json={
            "action": "build", "thread_id": thread_id, "brief_revision": BRIEF_REVISION,
        }
    ).status_code == 409

    reply = client.post(
        "/api/travel",
        json={"action": "reply", "thread_id": thread_id, "message": "Start May 1, 2099."},
    )
    assert reply.status_code == 200
    assert reply.json()["thread_id"] == thread_id
    assert reply.json()["response_type"] == "trip_brief"
    assert reply.json()["brief"]["travel_period"] != original_brief["travel_period"]
    assert reply.json()["brief"]["destination"] == "Rome"
    synthesize.assert_not_called()


@pytest.mark.parametrize(
    ("period_update", "period", "scope", "hotel_budget"),
    [
        (
            {"start_date": date(2099, 5, 1), "end_date": date(2099, 5, 3)},
            "2099-05-01 to 2099-05-03",
            BudgetScope.TOTAL_TRIP,
            "budget-friendly options within an overall trip budget of 4000.0 EUR",
        ),
        (
            {"travel_month": "2099-06"},
            "2099-06",
            BudgetScope.PER_NIGHT,
            "under 180.0 EUR per night",
        ),
        (
            {"dates_flexible": True},
            "Flexible dates",
            None,
            None,
        ),
    ],
    ids=["exact_total", "month_nightly", "flexible_no_budget"],
)
def test_edited_brief_context_reaches_research_and_synthesis(
    offline_app, monkeypatch, period_update, period, scope, hotel_budget,
):
    client, backend, _ = offline_app
    amount = {BudgetScope.TOTAL_TRIP: 4000, BudgetScope.PER_NIGHT: 180}.get(scope)
    currency = "EUR" if scope else None
    extract = Mock(side_effect=[
        TripTurn(
            intent=RequestIntent.TRAVEL,
            update=TripContextUpdate(
                capabilities={TravelCapability.HOTELS, TravelCapability.ACTIVITIES},
                destination="Paris",
                travel_month="2099-04",
                add_preferences=["Nightlife"],
            ),
        ),
        TripTurn(
            intent=RequestIntent.TRAVEL,
            update=TripContextUpdate(
                destination="Rome",
                travelers=2,
                budget_amount=amount,
                budget_currency=currency,
                budget_scope=scope,
                add_preferences=["Museums"],
                remove_preferences=["Nightlife"],
                **period_update,
            ),
        ),
    ])
    flights = Mock(side_effect=AssertionError("Flights were not approved."))
    search = Mock(return_value={"status": "success", "evidence": "Web research."})
    synthesize = Mock(return_value=AIMessage(content="Travel recommendations."))
    monkeypatch.setattr("workflow.nodes.extract_trip_turn", extract)
    monkeypatch.setattr("workflow.nodes.search_flights_by_route", flights)
    monkeypatch.setattr("workflow.nodes.tavily_search", search)
    monkeypatch.setattr(type(backend.llm), "invoke", synthesize)

    started = client.post("/api/travel", json={
        "action": "start", "message": "Find hotels and activities in Paris.",
    })
    assert started.status_code == 200
    thread_id = started.json()["thread_id"]
    edited = client.post("/api/travel", json={
        "action": "edit", "thread_id": thread_id, "message": "Update the trip to Rome.",
    })
    assert edited.status_code == 200
    assert edited.json()["response_type"] == "trip_brief"
    brief = edited.json()["brief"]
    assert brief["destination"] == "Rome"
    assert brief["travel_period"] == period
    assert brief["preferences"] == ["Museums"]
    assert brief["capabilities"] == ["activities", "hotels"]
    assert brief["budget"] == (
        {"amount": amount, "currency": currency, "scope": scope.value} if scope else None
    )
    search.assert_not_called()
    synthesize.assert_not_called()

    built = client.post("/api/travel", json={
        "action": "build", "thread_id": thread_id, "brief_revision": edited.json()["brief_revision"],
    })
    assert built.status_code == 200
    assert built.json()["response_type"] == "travel_result"
    flights.assert_not_called()
    queries = [call.args[0] for call in search.call_args_list]
    assert len(queries) == 2
    for query in queries:
        assert "Rome" in query and period in query
        assert "2 travelers" in query and "Museums" in query
        assert "Paris" not in query and "2099-04" not in query and "Nightlife" not in query
    hotel_query = next(query for query in queries if query.startswith("Best hotels"))
    activity_query = next(query for query in queries if query.startswith("Best attractions"))
    if scope is not None:
        assert hotel_budget in hotel_query
        assert "EUR" not in activity_query
    else:
        assert "budget" not in hotel_query
    if scope is BudgetScope.TOTAL_TRIP:
        assert "per night" not in hotel_query

    synthesize.assert_called_once()
    prompt = synthesize.call_args.args[0][-1].content
    request = json.loads(prompt.split("Structured request:\n", 1)[1].split("\n\n", 1)[0])
    assert request["destination"] == brief["destination"]
    assert request["travelers"] == brief["travelers"]
    assert request["preferences"] == brief["preferences"]
    assert sorted(request["capabilities"]) == brief["capabilities"]
    assert request["dates_flexible"] == brief["dates_flexible"]
    for field in ("start_date", "end_date", "travel_month"):
        value = period_update.get(field)
        assert request.get(field) == (value.isoformat() if isinstance(value, date) else value)
    assert request.get("budget_amount") == amount
    assert request.get("budget_currency") == currency
    assert request.get("budget_scope") == scope


@pytest.mark.parametrize("flight_times_out", [True, False], ids=["timeout", "route_status"])
def test_provider_research_isolated_and_grounded_in_real_graph(
    offline_app, monkeypatch, caplog, flight_times_out,
):
    client, backend, graph = offline_app
    secret = "offline-sentinel-provider-detail"
    extract = Mock(return_value=TripTurn(
        intent=RequestIntent.TRAVEL,
        update=TripContextUpdate(
            capabilities={TravelCapability.ITINERARY, TravelCapability.ACTIVITIES},
            origin="Athens",
            destination="Rome",
            duration_days=3,
            travelers=2,
            start_date=date(2099, 5, 1),
            end_date=date(2099, 5, 3),
        ),
    ))
    synthesize = Mock(return_value=AIMessage(content="Three days in Rome."))
    flight_response = Mock()
    flight_response.json.return_value = {
        "data": [{
            "flight": {"iata": "EX100"},
            "departure": {"scheduled": "2098-01-01T06:00:00+00:00"},
        }],
    }
    flights = Mock(return_value=flight_response)
    if flight_times_out:
        flights.side_effect = Timeout(f"AviationStack transport failed: {secret}")

    def web_response(*, query, **_):
        if query.startswith("Best hotels"):
            return {"results": [{"title": "Rome hotel guide", "content": "Hotel context."}]}
        assert query.startswith("Best attractions")
        return {"results": []} if flight_times_out else {"results": [{"content": [secret]}]}

    search = Mock(side_effect=web_response)
    monkeypatch.setattr("workflow.nodes.extract_trip_turn", extract)
    monkeypatch.setattr(type(backend.llm), "invoke", synthesize)
    monkeypatch.setattr("tools.flight_tool.API_KEY", "offline")
    monkeypatch.setattr("tools.flight_tool.requests.get", flights)
    monkeypatch.setattr("tools.tavily_tool.client", Mock(search=search))

    started = client.post("/api/travel", json={"action": "start", "message": "Plan Rome."})
    assert started.status_code == 200
    thread_id = started.json()["thread_id"]
    assert started.json()["response_type"] == "trip_brief"
    flights.assert_not_called()
    search.assert_not_called()
    synthesize.assert_not_called()

    built = client.post("/api/travel", json={
        "action": "build", "thread_id": thread_id, "brief_revision": started.json()["brief_revision"],
    })
    assert built.status_code == 200
    result = built.json()
    assert result["response_type"] == "travel_result"
    assert "Rome hotel guide" in result["hotel_results"]
    assert FLIGHT_EVIDENCE_SCOPE in result["answer"]
    activity_message = (
        "Activity research returned no results."
        if flight_times_out else "Activity research was unavailable."
    )
    assert result["activity_results"] == activity_message
    assert activity_message in result["answer"]
    assert secret not in built.text
    assert secret not in caplog.text
    flights.assert_called_once()
    assert search.call_count == 2
    synthesize.assert_called_once()
    prompt = synthesize.call_args.args[0][-1].content
    assert "Rome hotel guide" in prompt and activity_message in prompt
    assert "Flight lookup data is unfiltered route status" in prompt
    assert secret not in prompt
    if flight_times_out:
        assert result["flight_results"] == "Flight research was unavailable."
        assert result["flight_results"] in prompt and result["flight_results"] in result["answer"]
    else:
        assert FLIGHT_EVIDENCE_SCOPE in result["flight_results"]
        assert "EX100" in result["flight_results"] and "EX100" in prompt
    snapshot = graph.get_state({"configurable": {"thread_id": thread_id}})
    assert snapshot.values["hotel_results"]["status"] == "success"
    assert snapshot.values["flight_results"]["status"] == ("failed" if flight_times_out else "success")
    assert snapshot.values["activity_results"]["status"] == ("empty" if flight_times_out else "failed")


@pytest.mark.parametrize(
    ("first_action", "second_action"),
    [("build", "build"), ("edit", "build"), ("cancel", "reply")],
    ids=["duplicate_build", "edit_then_build", "cancel_then_reply"],
)
def test_concurrent_actions_are_isolated_by_thread(
    offline_app, monkeypatch, first_action, second_action,
):
    client, backend, graph = offline_app
    entered, release = Event(), Event()
    update_state = graph.update_state

    def pause_action():
        entered.set()
        if not release.wait(timeout=10):
            raise AssertionError("Concurrent test did not release the winning action.")

    def extract_turn(*, latest_message, **_):
        if latest_message == "Change destination to Paris.":
            pause_action()
            update = TripContextUpdate(destination="Paris")
        elif latest_message == "Three flexible days for two.":
            update = TripContextUpdate(duration_days=3, dates_flexible=True, travelers=2)
        elif latest_message == "Plan Rome from Athens.":
            update = TripContextUpdate(
                capabilities={TravelCapability.ITINERARY},
                destination="Rome", origin="Athens",
                duration_days=3, dates_flexible=True, travelers=2,
            )
        else:
            update = TripContextUpdate(
                capabilities={TravelCapability.ITINERARY}, destination="London",
            )
        return TripTurn(intent=RequestIntent.TRAVEL, update=update)

    def flight_lookup(**_):
        pause_action()
        return {"status": "empty", "evidence": ""}

    def cancel_update(*args, **kwargs):
        pause_action()
        return update_state(*args, **kwargs)

    flights = Mock(side_effect=flight_lookup)
    search = Mock(return_value={"status": "empty", "evidence": ""})
    synthesize = Mock(return_value=AIMessage(content="A Rome itinerary."))
    monkeypatch.setattr("workflow.nodes.extract_trip_turn", extract_turn)
    monkeypatch.setattr("workflow.nodes.search_flights_by_route", flights)
    monkeypatch.setattr("workflow.nodes.tavily_search", search)
    monkeypatch.setattr(type(backend.llm), "invoke", synthesize)
    if first_action == "cancel":
        monkeypatch.setattr(graph, "update_state", cancel_update)

    async def run_scenario():
        async with AsyncClient(
            transport=ASGITransport(app=client.app), base_url="http://testserver"
        ) as api:
            async def start(message):
                result = await api.post("/api/travel", json={"action": "start", "message": message})
                assert result.status_code == 200
                return result.json()

            trip = await start("Plan London." if first_action == "cancel" else "Plan Rome from Athens.")
            other_trip = await start("Plan London.")
            thread = trip["thread_id"]
            revision = trip["brief_revision"]
            build = {"action": "build", "thread_id": thread, "brief_revision": revision}
            reply = {"action": "reply", "thread_id": thread, "message": "Three flexible days for two."}
            first = {
                "build": build,
                "edit": {"action": "edit", "thread_id": thread, "message": "Change destination to Paris."},
                "cancel": {"action": "cancel", "thread_id": thread},
            }[first_action]
            competing = build if second_action == "build" else reply
            winner = asyncio.create_task(api.post("/api/travel", json=first))
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                assert (await asyncio.wait_for(api.get("/health"), timeout=3)).status_code == 200
                conflict = await asyncio.wait_for(api.post("/api/travel", json=competing), timeout=3)
                assert conflict.status_code == 409
                assert "already in progress" in conflict.json()["error"]
                independent = await asyncio.wait_for(api.post(
                    "/api/travel", json={**reply, "thread_id": other_trip["thread_id"]},
                ), timeout=3)
                assert independent.status_code == 200
                assert independent.json()["brief"]["destination"] == "London"
                assert independent.json()["thread_id"] == other_trip["thread_id"]
            finally:
                release.set()
                finished = await winner

            assert finished.status_code == 200
            follow_up = await api.post("/api/travel", json=competing)
            assert follow_up.status_code == 409
            if first_action == "build":
                assert finished.json()["response_type"] == "travel_result"
                flights.assert_called_once()
                search.assert_called_once()
                synthesize.assert_called_once()
            elif first_action == "edit":
                assert finished.json()["brief"]["destination"] == "Paris"
                assert finished.json()["brief_revision"] != revision
                assert "brief changed" in follow_up.json()["error"]
            else:
                assert finished.json()["status"] == "cancelled"
                snapshot = graph.get_state({"configurable": {"thread_id": thread}})
                assert snapshot.values["session_cancelled"] is True
            if first_action != "build":
                flights.assert_not_called()
                search.assert_not_called()
                synthesize.assert_not_called()

    asyncio.run(run_scenario())
