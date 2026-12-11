import asyncio
import json
from collections.abc import Collection, Sequence
from datetime import UTC, datetime
from functools import lru_cache
from typing import Annotated

from openai import AsyncOpenAI, OpenAIError
from openai.types.responses import ParsedResponseOutputItem, ResponseFunctionWebSearch
from openai.types.responses.response_function_web_search import (
    ActionFind,
    ActionOpenPage,
    ActionSearch,
)
from pydantic import ValidationError

from ._internal.llm import (
    AzureResponsesError,
    Citation,
    FieldSuggestion,
    LLMConfigurationError,
    LLMServiceError,
    LLMSettings,
    ModelOutputError,
    SuggestedValue,
)
from ._internal.typings.llm import AISuggestable

__all__ = [
    "AISuggestable",
    "AzureResponsesError",
    "Citation",
    "FieldSuggestion",
    "LLMConfigurationError",
    "LLMServiceError",
    "LLMSettings",
    "ModelOutputError",
    "get_llm_client",
    "get_llm_settings",
    "suggest_missing_field_values",
]


@lru_cache
def get_llm_settings() -> LLMSettings:
    return LLMSettings()


@lru_cache
def get_llm_client() -> AsyncOpenAI:
    settings = get_llm_settings()
    if not settings.azure_openai_configured:
        raise LLMConfigurationError("Azure OpenAI settings are not configured.")
    assert settings.azure_openai_base_url is not None
    assert settings.azure_openai_api_key is not None
    return AsyncOpenAI(
        base_url=str(settings.azure_openai_base_url),
        api_key=settings.azure_openai_api_key.get_secret_value(),
        timeout=settings.azure_openai_timeout_seconds,
        max_retries=0,
    )


async def suggest_missing_field_values(
    *,
    resource_id: int,
    detail_view: AISuggestable,
    fields: Collection[str],
) -> list[FieldSuggestion]:

    requested = set(fields)
    targets = [
        field
        for field in detail_view.suggestable_fields
        if field in requested and getattr(detail_view.data, field) is None
    ]
    if not targets:
        return []

    client = get_llm_client()
    observed_at = datetime.now(UTC)
    calls = [
        _suggest(
            client=client,
            resource_id=resource_id,
            field=field,
            detail_view=detail_view,
            observed_at=observed_at,
            settings=get_llm_settings(),
        )
        for field in targets
    ]
    return list(await asyncio.gather(*calls))


async def _suggest(
    *,
    client: AsyncOpenAI,
    resource_id: int,
    field: str,
    detail_view: AISuggestable,
    observed_at: datetime,
    settings: LLMSettings,
) -> FieldSuggestion:
    field_info = type(detail_view.data).model_fields[field]
    description = field_info.description or field
    coalesced = json.dumps(detail_view.data.model_dump(mode="json"))
    sources = json.dumps([source.model_dump(mode="json") for source in detail_view.source_data])

    class _SuggestedValue(SuggestedValue[field_info.annotation]):
        value: Annotated[field_info.annotation, field_info]

    try:
        response = await client.responses.parse(
            model=settings.azure_openai_model or "",
            instructions=(
                f"You infer the `{field}` value for one oil and gas field. That field "
                f"means: {description} Search the public web for evidence. In citations, "
                "list only pages that directly support the value, using the exact URLs "
                "returned by web search. If no such page supports the value, return a "
                f"null value and an empty citations list. Infer no field other than `{field}`."
            ),
            input=(
                f"Coalesced Stitch record:\n{coalesced}\n\nSource records behind it:\n{sources}"
            ),
            tools=[{"type": "web_search"}],
            text_format=_SuggestedValue,
            store=False,
            include=["web_search_call.action.sources"],
        )
    except OpenAIError as exc:
        raise AzureResponsesError("Azure Responses request failed.") from exc
    except ValidationError as exc:
        raise ModelOutputError("Model output did not match the field schema.") from exc

    parsed = response.output_parsed
    if parsed is None:
        raise ModelOutputError("Model returned no parsed output.")

    cites = extract_citations(response.output, parsed.citations) if parsed.value is not None else []

    return FieldSuggestion(
        resource_id=resource_id,
        field=field,
        value=parsed.value if cites else None,
        citations=cites,
        model=response.model,
        rationale=parsed.rationale,
        observed_at=observed_at,
        foundry_response=response.model_dump(mode="json"),
    )


def extract_citations(
    response_output: Sequence[ParsedResponseOutputItem],
    claimed_citations: Sequence[Citation],
) -> list[Citation]:
    """Keep model citations whose exact URLs were observed by the web-search tool."""
    observed_urls: set[str] = set()
    for item in response_output:
        match item:
            case ResponseFunctionWebSearch(action=ActionSearch(sources=sources_)):
                observed_urls.update(s.url for s in sources_ or ())
            case ResponseFunctionWebSearch(
                action=ActionFind(url=str(url_)) | ActionOpenPage(url=str(url_))
            ):
                observed_urls.add(url_)

    citations: dict[str, Citation] = {}
    for citation in claimed_citations:
        if citation.url in observed_urls:
            citations.setdefault(citation.url, citation)
    return list(citations.values())
