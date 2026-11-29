"""Serve the real local app with deterministic dependencies for browser smoke tests."""

import logging
from unittest.mock import patch

import uvicorn
from fastapi.responses import JSONResponse
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver

from pydantic_models.travel_request import RequestIntent, TravelCapability
from pydantic_models.trip_context import TripContextUpdate, TripTurn

logger = logging.getLogger("uvicorn.error")

LOST_RESPONSE_MESSAGE = "Plan a trip to Paris."
FIXTURE_TURNS = {
    "Hi": TripTurn(intent=RequestIntent.GREETING, update=TripContextUpdate()),
    "Plan a trip to Rome.": TripTurn(
        intent=RequestIntent.TRAVEL,
        update=TripContextUpdate(
            capabilities={TravelCapability.ITINERARY}, origin="Athens", destination="Rome",
        ),
    ),
    "Three flexible days for two.": TripTurn(
        intent=RequestIntent.TRAVEL,
        update=TripContextUpdate(duration_days=3, dates_flexible=True, travelers=2),
    ),
    "Make it four days.": TripTurn(
        intent=RequestIntent.TRAVEL, update=TripContextUpdate(duration_days=4),
    ),
    "Plan a trip to London.": TripTurn(
        intent=RequestIntent.TRAVEL,
        update=TripContextUpdate(capabilities={TravelCapability.ITINERARY}, destination="London"),
    ),
    LOST_RESPONSE_MESSAGE: TripTurn(
        intent=RequestIntent.TRAVEL,
        update=TripContextUpdate(capabilities={TravelCapability.ITINERARY}, destination="Paris"),
    ),
}


def extract_fixture_turn(*, latest_message, **_):
    return FIXTURE_TURNS[latest_message]


def flight_fixture(*, departure_iata, arrival_iata):
    assert (departure_iata, arrival_iata) == ("ATH", "FCO")
    logger.info("Browser smoke: flight lookup")
    return {"status": "failed", "evidence": ""}


def hotel_fixture(query):
    assert query.startswith("Best hotels in Rome.")
    logger.info("Browser smoke: hotel lookup")
    return {"status": "success", "evidence": "Rome hotel guide."}


def synthesize_fixture(_model, messages):
    prompt = messages[-1].content
    assert '"duration_days":4' in prompt
    assert "Rome hotel guide." in prompt and "Flight research was unavailable." in prompt
    logger.info("Browser smoke: synthesis")
    return AIMessage(content=(
        "# Four days in Rome\n\n"
        "Start with a walk through the historic centre.\n\n"
        "<a href=\"javascript:void(0)\" onclick=\"void(0)\">Unsafe fixture link</a>\n\n"
        "<a href=\"https://example.test/rome\">Safe fixture link</a>"
    ))


def main():
    env = {
        "PYTHON_DOTENV_DISABLED": "1",
        "LANGSMITH_TRACING": "false",
        "DATABASE_URL": "postgresql://test:test@localhost/travora",
        "GROQ_API_KEY": "gsk_offline",
        "TAVILY_API_KEY": "tvly-offline",
    }
    with patch.dict("os.environ", env):
        from app import app
        import backend
        from workflow import nodes

        @app.middleware("http")
        async def replace_fixture_response(request, call_next):
            drop_response = False
            if request.method == "POST" and request.url.path == "/api/travel":
                try:
                    payload = await request.json()
                except ValueError:
                    payload = None
                drop_response = (
                    isinstance(payload, dict)
                    and payload.get("action") == "start"
                    and payload.get("message") == LOST_RESPONSE_MESSAGE
                )
            response = await call_next(request)
            if drop_response and response.status_code == 200:
                logger.info("Browser smoke: graph accepted request, response replaced with 503")
                return JSONResponse(status_code=503, content={
                    "success": False, "error": "The browser smoke fixture withheld the response.",
                })
            return response

        graph = backend.graph.compile(
            checkpointer=InMemorySaver(serde=backend.checkpoint_serializer)
        )
        with (
            patch.object(backend, "travel_graph", graph),
            patch.object(nodes, "extract_trip_turn", extract_fixture_turn),
            patch.object(nodes, "search_flights_by_route", flight_fixture),
            patch.object(nodes, "tavily_search", hotel_fixture),
            patch.object(type(backend.llm), "invoke", synthesize_fixture),
        ):
            uvicorn.run(app, host="127.0.0.1", port=8765, lifespan="off")


if __name__ == "__main__":
    main()
