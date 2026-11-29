
from pydantic_models.travel_request import TravelRequest
from pydantic_models.trip_context import TripContext
from services.trip_context_service import format_travel_period


def build_trip_brief(
    context: TripContext,
    request: TravelRequest,
) -> dict:
    """
    Build a user-facing summary from validated trip context.

    No LLM calls, database queries or external APIs.
    """

    # Budget amount, currency and scope stay together.
    # Never reinterpret a total-trip budget as per-night.
    budget = None

    if context.budget_amount is not None:
        budget = {
            "amount": context.budget_amount,
            "currency": context.budget_currency,
            "scope": (
                context.budget_scope.value
                if context.budget_scope
                else None
            ),
        }

    return {
        "origin": context.origin,
        "destination": context.destination,
        "duration_days": context.duration_days,
        "travel_period": format_travel_period(context),
        "dates_flexible": context.dates_flexible,
        "travelers": context.travelers,
        "budget": budget,
        "preferences": list(context.preferences),

        # Show what the EXECUTION policy will actually run,
        # not only the capabilities originally extracted by the LLM.
        "capabilities": sorted(
            capability.value
            for capability in request.capabilities
        ),
    }
