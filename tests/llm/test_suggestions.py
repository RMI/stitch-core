from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from openai import OpenAIError
from openai.types.responses import ResponseFunctionWebSearch, ResponseOutputMessage
from pydantic import BaseModel, Field, ValidationError

import stitch.core.llm as stitch_core_llm
from stitch.core.llm import (
    AzureResponsesError,
    Citation,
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


class ConstrainedRecord(Record):
    well_count: int | None = Field(default=None, gt=0, le=10)
    region_code: str | None = Field(default=None, max_length=3)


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


def client_with_parsed_suggestion(
    mocker: MockerFixture, *, value: str | int | None, citation: Citation, observed_url: str
) -> MagicMock:
    response = mocker.Mock(
        output_parsed=mocker.Mock(value=value, rationale="Model rationale", citations=[citation]),
        output=[web_search(search(observed_url))],
        model="test-model",
        model_dump=mocker.Mock(return_value={}),
    )
    client = mocker.MagicMock()
    client.responses.parse = mocker.AsyncMock(return_value=response)
    return client


async def suggest_basin(client: MagicMock) -> stitch_core_llm.FieldSuggestion:
    return await stitch_core_llm._suggest(  # noqa: SLF001
        client=client,
        resource_id=42,
        field="basin",
        detail_view=Suggestable(data=Record(name="Alpha")),
        observed_at=datetime.now(UTC),
        settings=LLMSettings(azure_openai_model="test-model"),
    )


@pytest.mark.anyio
async def test_suggest_returns_cited_value(mocker: MockerFixture) -> None:
    citation = Citation(url="https://source.test", title="Basin report")
    client = client_with_parsed_suggestion(
        mocker, value="Permian", citation=citation, observed_url=citation.url
    )

    suggestion = await suggest_basin(client)

    client.responses.parse.assert_awaited_once()
    assert suggestion.field == "basin"
    assert suggestion.value == "Permian"
    assert suggestion.citations == [citation]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("field_name", "valid_value", "invalid_values", "expected_schema"),
    [
        pytest.param("basin", "Permian", [42], {"type": "string"}, id="plain-field"),
        pytest.param(
            "well_count",
            10,
            [0, 11],
            {"type": "integer", "exclusiveMinimum": 0, "maximum": 10},
            id="numeric-bounds",
        ),
        pytest.param(
            "region_code",
            "ABC",
            ["ABCD"],
            {"type": "string", "maxLength": 3},
            id="string-length",
        ),
    ],
)
async def test_suggest_passes_field_schema_as_text_format(
    mocker: MockerFixture,
    field_name: str,
    valid_value: str | int,
    invalid_values: list[str | int],
    expected_schema: dict[str, str | int],
) -> None:
    citation = Citation(url="https://source.test")
    client = client_with_parsed_suggestion(
        mocker, value=valid_value, citation=citation, observed_url=citation.url
    )

    await stitch_core_llm._suggest(  # noqa: SLF001
        client=client,
        resource_id=42,
        field=field_name,
        detail_view=Suggestable(data=ConstrainedRecord(), suggestable_fields=(field_name,)),
        observed_at=datetime.now(UTC),
        settings=LLMSettings(azure_openai_model="test-model"),
    )

    client.responses.parse.assert_awaited_once()
    text_format = client.responses.parse.await_args.kwargs["text_format"]
    assert issubclass(text_format, BaseModel)
    properties = text_format.model_json_schema()["properties"]
    assert set(properties) == {"value", "rationale", "citations"}
    assert any(
        all(branch.get(key) == expected for key, expected in expected_schema.items())
        for branch in properties["value"]["anyOf"]
    )

    payload = {"rationale": "Model rationale", "citations": []}
    assert text_format.model_validate(dict(payload, value=valid_value)).value == valid_value
    assert text_format.model_validate(dict(payload, value=None)).value is None
    for invalid_value in invalid_values:
        with pytest.raises(ValidationError):
            text_format.model_validate(dict(payload, value=invalid_value))


@pytest.mark.anyio
async def test_suggest_nulls_value_without_matching_citation(mocker: MockerFixture) -> None:
    client = client_with_parsed_suggestion(
        mocker,
        value="Permian",
        citation=Citation(url="https://unobserved.test"),
        observed_url="https://source.test",
    )

    suggestion = await suggest_basin(client)

    assert suggestion.value is None
    assert suggestion.citations == []


@pytest.mark.anyio
async def test_suggest_drops_citations_for_null_value(mocker: MockerFixture) -> None:
    citation = Citation(url="https://source.test")
    client = client_with_parsed_suggestion(
        mocker, value=None, citation=citation, observed_url=citation.url
    )

    suggestion = await suggest_basin(client)

    assert suggestion.value is None
    assert suggestion.citations == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("parse_error", "expected_error"),
    [
        pytest.param(OpenAIError("Request failed"), AzureResponsesError, id="request-error"),
        pytest.param(
            ValidationError.from_exception_data(
                "Suggested value",
                [{"type": "string_type", "loc": ("value",), "input": 42}],
            ),
            ModelOutputError,
            id="validation-error",
        ),
    ],
)
async def test_suggest_wraps_parse_errors(
    mocker: MockerFixture, parse_error: Exception, expected_error: type[Exception]
) -> None:
    client = mocker.MagicMock()
    client.responses.parse = mocker.AsyncMock(side_effect=parse_error)

    with pytest.raises(expected_error) as exc_info:
        await suggest_basin(client)

    client.responses.parse.assert_awaited_once()
    assert exc_info.value.__cause__ is parse_error


def test_extract_citations_keeps_observed_claims_in_model_order() -> None:
    found = Citation(url="https://find.test", title="Find result")
    searched = Citation(url="https://search.test", title="Search result")
    opened = Citation(url="https://open.test", title="Opened page")
    annotation_url = "https://annotation.test"
    output = [
        web_search(search(searched.url, "https://unclaimed.test", f"{annotation_url}/")),
        web_search({"type": "open_page", "url": opened.url}),
        web_search({"type": "find_in_page", "url": found.url, "pattern": "x"}),
        message(output_text(url_citation(annotation_url))),
    ]
    claimed = [
        found,
        searched,
        Citation(url=annotation_url),
        opened,
        Citation(url=found.url, title="Duplicate"),
    ]

    assert extract_citations(output, claimed) == [found, searched, opened]


@pytest.mark.parametrize(
    "output",
    [
        pytest.param([], id="empty"),
        pytest.param(
            [web_search({"type": "search", "sources": None})],
            id="search-without-sources",
        ),
        pytest.param(
            [web_search({"type": "open_page", "url": None})],
            id="open-page-without-url",
        ),
    ],
)
def test_extract_citations_ignores_missing_urls(output: list[ResponseFunctionWebSearch]) -> None:
    assert extract_citations(output, [Citation(url="https://a.test")]) == []
