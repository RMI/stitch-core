from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from openai import OpenAIError
from openai.types.responses import ResponseFunctionWebSearch, ResponseOutputMessage
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

import stitch.core.llm as stitch_core_llm
from stitch.core.llm import (
    AzureResponsesError,
    LLMConfigurationError,
    LLMSettings,
    ModelOutputError,
    extract_citations,
    get_llm_client,
    get_llm_settings,
    suggest_missing_field_values,
)

if TYPE_CHECKING:
    from unittest.mock import AsyncMock, MagicMock

    from pytest_mock import MockerFixture

AZURE_ENV_VARS = (
    "STITCH_LLM_AZURE_OPENAI_BASE_URL",
    "STITCH_LLM_AZURE_OPENAI_API_KEY",
    "STITCH_LLM_AZURE_OPENAI_MODEL",
)


class Record(BaseModel):
    name: str | None = None
    basin: str | None = Field(default=None, description="The geological basin.")
    country: str | None = None


class SourceRow(BaseModel):
    source: str
    name: str | None = None


@dataclass
class Suggestable:
    data: Record
    source_data: list[SourceRow] = field(default_factory=list)
    suggestable_fields: tuple[str, ...] = ("name", "basin", "country")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch: pytest.MonkeyPatch):
    for name in AZURE_ENV_VARS:
        monkeypatch.setenv(name, "")
    get_llm_settings.cache_clear()
    get_llm_client.cache_clear()
    yield
    get_llm_settings.cache_clear()
    get_llm_client.cache_clear()


def patch_client(mocker: MockerFixture) -> MagicMock:
    return mocker.patch.object(stitch_core_llm, "get_llm_client").return_value


def patch_suggest(mocker: MockerFixture) -> AsyncMock:
    return mocker.patch.object(
        stitch_core_llm, "_suggest", side_effect=lambda **kwargs: kwargs["field"]
    )


def patch_raising_parse(mocker: MockerFixture, exc: Exception) -> AsyncMock:
    client = patch_client(mocker)
    client.responses.parse = mocker.AsyncMock(side_effect=exc)
    return client.responses.parse


def test_settings_treat_blank_values_as_unset() -> None:
    settings = LLMSettings(
        azure_openai_base_url="",
        azure_openai_api_key=" ",
        azure_openai_model="",
    )

    assert settings.azure_openai_base_url is None
    assert settings.azure_openai_api_key is None
    assert settings.azure_openai_model is None
    assert settings.azure_openai_configured is False


def test_get_llm_client_requires_azure_configuration() -> None:
    with pytest.raises(LLMConfigurationError):
        get_llm_client()


@pytest.mark.anyio
async def test_suggest_only_queries_missing_requested_suggestable_fields(
    mocker: MockerFixture,
) -> None:
    client = patch_client(mocker)
    suggest = patch_suggest(mocker)
    detail_view = Suggestable(data=Record(name="Alpha"), suggestable_fields=("name", "basin"))

    suggestions = await suggest_missing_field_values(
        resource_id=42,
        detail_view=detail_view,
        fields=["name", "basin", "country"],
    )

    assert suggestions == ["basin"]
    suggest.assert_awaited_once_with(
        client=client,
        resource_id=42,
        field="basin",
        detail_view=detail_view,
        observed_at=mocker.ANY,
        settings=get_llm_settings(),
    )


@pytest.mark.anyio
async def test_suggest_passes_shared_arguments_to_each_call(mocker: MockerFixture) -> None:
    client = patch_client(mocker)
    suggest = patch_suggest(mocker)
    detail_view = Suggestable(data=Record(name="Alpha"))

    suggestions = await suggest_missing_field_values(
        resource_id=42,
        detail_view=detail_view,
        fields=["country", "basin"],
    )

    assert suggestions == ["basin", "country"]
    shared = {
        "client": client,
        "resource_id": 42,
        "detail_view": detail_view,
        "observed_at": mocker.ANY,
        "settings": get_llm_settings(),
    }
    assert suggest.await_args_list == [
        mocker.call(field="basin", **shared),
        mocker.call(field="country", **shared),
    ]
    first, second = suggest.await_args_list
    assert first.kwargs["observed_at"] is second.kwargs["observed_at"]


@pytest.mark.anyio
async def test_suggest_returns_empty_without_calling_model_when_nothing_is_missing() -> None:
    suggestions = await suggest_missing_field_values(
        resource_id=42,
        detail_view=Suggestable(data=Record(name="Alpha", basin="B", country="C")),
        fields=["name", "basin", "country"],
    )

    assert suggestions == []


@pytest.mark.anyio
async def test_suggest_wraps_request_failures(mocker: MockerFixture) -> None:
    parse = patch_raising_parse(mocker, OpenAIError("boom"))

    with pytest.raises(AzureResponsesError):
        await suggest_missing_field_values(
            resource_id=42,
            detail_view=Suggestable(data=Record(name="Alpha")),
            fields=["basin"],
        )
    parse.assert_awaited_once()


@pytest.mark.anyio
async def test_suggest_rejects_output_that_does_not_match_schema(mocker: MockerFixture) -> None:
    with pytest.raises(ValidationError) as validation_error:
        TypeAdapter(int).validate_python("not an int")
    parse = patch_raising_parse(mocker, validation_error.value)

    with pytest.raises(ModelOutputError):
        await suggest_missing_field_values(
            resource_id=42,
            detail_view=Suggestable(data=Record(name="Alpha")),
            fields=["basin"],
        )
    parse.assert_awaited_once()


def url_citation(url: str) -> dict[str, Any]:
    return {"type": "url_citation", "url": url, "title": "T", "start_index": 0, "end_index": 0}


def message(*parts: dict[str, Any]) -> ResponseOutputMessage:
    return ResponseOutputMessage.model_validate(
        {
            "type": "message",
            "id": "msg",
            "role": "assistant",
            "status": "completed",
            "content": list(parts),
        }
    )


def output_text(*annotations: dict[str, Any]) -> dict[str, Any]:
    return {"type": "output_text", "text": "", "annotations": list(annotations)}


def web_search(action: dict[str, Any]) -> ResponseFunctionWebSearch:
    return ResponseFunctionWebSearch.model_validate(
        {"type": "web_search_call", "id": "ws", "status": "completed", "action": action}
    )


def search(*urls: str) -> dict[str, Any]:
    return {"type": "search", "sources": [{"type": "url", "url": u} for u in urls]}


@pytest.mark.anyio
async def test_suggest_returns_cited_value(mocker: MockerFixture) -> None:
    url = "https://a.test"
    response = mocker.Mock(
        output_parsed=mocker.Mock(value="Permian", rationale="The source names the basin."),
        output=[web_search(search(url))],
        model="test-model",
        model_dump=mocker.Mock(return_value={}),
    )
    client = mocker.Mock()
    client.responses.parse = mocker.AsyncMock(return_value=response)

    suggestion = await stitch_core_llm._suggest(  # noqa: SLF001
        client=client,
        resource_id=42,
        field="basin",
        detail_view=Suggestable(data=Record(name="Alpha")),
        observed_at=datetime.now(UTC),
        settings=LLMSettings(azure_openai_model="test-model"),
    )

    client.responses.parse.assert_awaited_once()
    assert suggestion.field == "basin"
    assert suggestion.value == "Permian"
    assert [citation.url for citation in suggestion.citations] == [url]


@pytest.mark.parametrize(
    ("output", "expected_urls"),
    [
        pytest.param([], set(), id="empty"),
        pytest.param(
            [message(output_text(url_citation("https://a.test")))],
            {"https://a.test"},
            id="message-url-citation",
        ),
        pytest.param(
            [
                message(
                    output_text(
                        {"type": "file_citation", "file_id": "f", "filename": "f", "index": 0}
                    ),
                    {"type": "refusal", "refusal": "no"},
                )
            ],
            set(),
            id="message-ignores-non-url-parts",
        ),
        pytest.param(
            [web_search(search("https://a.test", "https://b.test"))],
            {"https://a.test", "https://b.test"},
            id="search-sources",
        ),
        pytest.param(
            [web_search({"type": "search", "sources": None})],
            set(),
            id="search-without-sources",
        ),
        pytest.param(
            [web_search({"type": "find_in_page", "url": "https://a.test", "pattern": "x"})],
            {"https://a.test"},
            id="find-in-page",
        ),
        pytest.param(
            [web_search({"type": "open_page", "url": "https://a.test"})],
            {"https://a.test"},
            id="open-page",
        ),
        pytest.param(
            [web_search({"type": "open_page", "url": None})],
            set(),
            id="open-page-without-url",
        ),
        pytest.param(
            [
                message(output_text(url_citation("https://a.test"))),
                web_search(search("https://a.test")),
            ],
            {"https://a.test"},
            id="dedupes-across-items",
        ),
    ],
)
def test_extract_citations(output: list[Any], expected_urls: set[str]) -> None:
    citations = extract_citations(output)

    assert {c.url for c in citations} == expected_urls
    assert len(citations) == len(expected_urls)
    assert all(c.title is None for c in citations)
