from pydantic_models.travel_request import (
    RequestIntent,
    TravelCapability,
    TravelRequest,
)
from pydantic_models.trip_context import (
    TripContext,
    TripContextUpdate,
)


def merge_trip_context(
    current: TripContext,
    update: TripContextUpdate,
) -> TripContext:
    """Apply an extracted turn update without losing previous context."""

    changes = update.model_dump(
        exclude_none=True,
        exclude={"add_preferences", "remove_preferences", "capabilities"},
    )

    # Add newly requested capabilities without removing existing ones.
    if update.capabilities is not None:
        changes["capabilities"] = (
            # union operation
            current.capabilities | update.capabilities
    )
    # Changing the travel-time mode invalidates the old mode.
    if "travel_month" in changes:
        changes.update(
            start_date=None,
            end_date=None,
            dates_flexible=False,
        )

    elif "start_date" in changes or "end_date" in changes:
        changes.update(
            travel_month=None,
            dates_flexible=False,
        )

    elif changes.get("dates_flexible"):
        changes.update(
            start_date=None,
            end_date=None,
            travel_month=None,
        )

    # Remove explicitly unwanted preferences.
    removed = {item.strip().casefold() for item in update.remove_preferences}

    preferences = [
        item for item in current.preferences if item.casefold() not in removed
    ]

    # Add new preferences without duplicates.
    present = {item.casefold() for item in preferences}

    for raw in update.add_preferences:
        item = raw.strip()

        if item and item.casefold() not in present:
            preferences.append(item)
            present.add(item.casefold())

    changes["preferences"] = preferences

    # Revalidate the complete resulting context.
    return TripContext.model_validate(
        {
            **current.model_dump(),
            **changes,
        }
    )


def to_travel_request(
    context: TripContext,
    *,
    intent: RequestIntent,
    approved_capabilities: set[TravelCapability] | None = None,
) -> TravelRequest:
    """
    Convert accumulated trip context into the existing execution model.

    TripContext stores the user's planning information.
    TravelRequest is consumed by the current validation/routing workflow.
    """

    if intent != RequestIntent.TRAVEL:
        # Out-of-scope and unclear messages must not trigger research.
        return TravelRequest(
            intent=intent,
            capabilities=set(),
        )

    return TravelRequest(
        intent=intent,
        capabilities=set(
            context.capabilities if approved_capabilities is None else approved_capabilities
        ),
        origin=context.origin,
        destination=context.destination,
        duration_days=context.duration_days,
        start_date=context.start_date,
        end_date=context.end_date,
        travel_month=context.travel_month,
        dates_flexible=context.dates_flexible,
        budget_amount=context.budget_amount,
        budget_currency=context.budget_currency,
        budget_scope=context.budget_scope,
        travelers=context.travelers,
        preferences=list(context.preferences),
    )


def format_travel_period(trip: TripContext | TravelRequest) -> str | None:
    """Describe the supplied timing without deriving dates."""
    if trip.start_date and trip.end_date:
        return f"{trip.start_date.isoformat()} to {trip.end_date.isoformat()}"
    if trip.start_date:
        return trip.start_date.isoformat()
    if trip.travel_month:
        return trip.travel_month
    if trip.dates_flexible:
        return "Flexible dates"
    return None
