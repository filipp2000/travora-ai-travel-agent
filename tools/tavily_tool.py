import logging
import os

from dotenv import load_dotenv
from requests.exceptions import RequestException
from tavily import TavilyClient
from tavily.errors import (
    BadRequestError,
    ForbiddenError,
    InvalidAPIKeyError,
    UsageLimitExceededError,
)
from tavily.errors import TimeoutError as TavilyTimeoutError

from services.research_outcome import ResearchOutcome

logger = logging.getLogger(__name__)
TAVILY_TIMEOUT_SECONDS = 15

load_dotenv()
api_key = os.getenv("TAVILY_API_KEY")
client = TavilyClient(api_key=api_key) if api_key else None


def _failed_web_search(reason: str) -> ResearchOutcome:
    logger.warning("Tavily search failed (%s)", reason)
    return {"status": "failed", "evidence": ""}


def tavily_search(query: str) -> ResearchOutcome:
    if client is None:
        return _failed_web_search("missing configuration")
    try:
        response = client.search(query=query, max_results=5, timeout=TAVILY_TIMEOUT_SECONDS)
    except TavilyTimeoutError:
        return _failed_web_search("timeout")
    except (ValueError, AttributeError):
        # The SDK decodes JSON and calls setdefault() on the decoded object.
        return _failed_web_search("malformed payload")
    except (
        RequestException,
        BadRequestError,
        ForbiddenError,
        InvalidAPIKeyError,
        UsageLimitExceededError,
    ):
        return _failed_web_search("request error")

    if not isinstance(response, dict) or "error" in response or "detail" in response:
        return _failed_web_search("malformed or error payload")
    results = response.get("results")
    if not isinstance(results, list):
        return _failed_web_search("malformed results")
    if not results:
        return {"status": "empty", "evidence": ""}

    formatted_results = []
    for index, result in enumerate(results[:5], start=1):
        if not isinstance(result, dict):
            return _failed_web_search("malformed result")
        title, url, content = (result.get(key) for key in ("title", "url", "content"))
        fields = (title, url, content)
        if not any(fields) or any(
            value is not None and not isinstance(value, str) for value in fields
        ):
            return _failed_web_search("malformed result fields")
        snippet = (content or "").strip()
        if len(snippet) > 300:
            snippet = snippet[:300].rsplit(" ", 1)[0] + "..."
        formatted_results.append(f"{index}. **{title or 'Unknown'}**\n   {url or ''}\n   {snippet}")

    return {"status": "success", "evidence": "\n\n".join(formatted_results)}
