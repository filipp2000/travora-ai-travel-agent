from typing import Literal, TypedDict


class ResearchOutcome(TypedDict):
    status: Literal["success", "empty", "failed"]
    evidence: str


FLIGHT_EVIDENCE_SCOPE = (
    "Flight research covers route status only. It does not verify fares, schedules "
    "for the requested dates, or bookable availability."
)


def research_text(outcome: ResearchOutcome | str | None, label: str) -> str:
    """Render research for the existing text API and synthesis."""
    if outcome is None or outcome == "":
        return ""
    if isinstance(outcome, str):
        # Older checkpoints did not distinguish evidence from raw provider errors.
        return f"{label} research could not be verified."
    if outcome["status"] == "failed":
        return f"{label} research was unavailable."
    if outcome["status"] == "empty":
        return f"{label} research returned no results."
    return outcome["evidence"]
