# SPDX-FileCopyrightText: 2025 Deutsche Telekom AG (opensource@telekom.de)
#
# SPDX-License-Identifier: Apache-2.0

import re
from unittest.mock import Mock, call

import pytest
import requests
import requests_mock
from pydantic_core import Url

from wurzel.utils import HAS_LANGCHAIN_CORE, HAS_REQUESTS

if not HAS_LANGCHAIN_CORE or not HAS_REQUESTS:
    pytest.skip("Embedding dependencies (langchain-core, requests) are not available", allow_module_level=True)

from tests.steps.embedding.conftest import (
    GET_RESULT_INFO_DICT,
    GET_RESULT_INFO_STR,
    POST_RESULT_EMBEDDING_STR,
    embedding_service_mock,  # noqa: F401
)
from wurzel.exceptions import (
    EmbeddingAPIException,
)
from wurzel.steps.embedding import (
    HuggingFaceInferenceAPIEmbeddings,
    PrefixedAPIEmbeddings,
    huggingface,
)

GenericEmbedding = HuggingFaceInferenceAPIEmbeddings


@pytest.fixture
def retry_wait(monkeypatch):
    sleep = Mock()
    monkeypatch.setattr(huggingface, "sleep", sleep)
    monkeypatch.setattr(huggingface, "uniform", lambda low, high: high / 2)
    return sleep


FOR_EACH_EMBEDDING_CLASS = pytest.mark.parametrize(
    "EmbeddingClass,ConstKwargs",
    [
        (
            PrefixedAPIEmbeddings,
            {
                "url": "https://example.localhost.de",
                "prefix_mapping": {re.compile(r"."): ""},
            },
        ),
        (
            HuggingFaceInferenceAPIEmbeddings,
            {
                "url": "https://example.localhost.de",
            },
        ),
    ],
)


def validate_embedding(embedding):
    assert isinstance(embedding, list)
    assert len(embedding) > 1
    assert isinstance(embedding[0], float)


@FOR_EACH_EMBEDDING_CLASS
def init_test(EmbeddingClass: type[HuggingFaceInferenceAPIEmbeddings], ConstKwargs):
    _ = EmbeddingClass(**ConstKwargs)


@FOR_EACH_EMBEDDING_CLASS
def test_documents_for_each(
    EmbeddingClass: type[GenericEmbedding],
    ConstKwargs,
    embedding_service_mock,  # noqa: F811
):
    e = EmbeddingClass(**ConstKwargs)
    b = e.embed_documents(["aa", "bb"])
    assert len(b) == 2
    for emb in b:
        validate_embedding(emb)


@FOR_EACH_EMBEDDING_CLASS
def test_embedd_query_for_each(
    EmbeddingClass: type[GenericEmbedding],
    ConstKwargs,
    embedding_service_mock,  # noqa: F811
):
    e = EmbeddingClass(**ConstKwargs)
    a = e.embed_query("aa")
    validate_embedding(a)


@FOR_EACH_EMBEDDING_CLASS
def test_not_existent_embedding_service(EmbeddingClass: type[GenericEmbedding], ConstKwargs):
    class PrefixedAPIEmbeddingsMocked(EmbeddingClass):
        _timeout = 0.2

        def get_info(self):
            return GET_RESULT_INFO_DICT

    with pytest.raises(EmbeddingAPIException):
        embedding = PrefixedAPIEmbeddingsMocked(**ConstKwargs)
        embedding.embed_query("This has to be emebedded")


@FOR_EACH_EMBEDDING_CLASS
def test_invalid_embedding_contructor(EmbeddingClass: type[GenericEmbedding], ConstKwargs):
    with requests_mock.Mocker() as m:
        m.get("/info", text="invalid")
        m.post("/embed", text="invalid")
        with pytest.raises(EmbeddingAPIException):
            EmbeddingClass(**ConstKwargs)


@FOR_EACH_EMBEDDING_CLASS
def test_invalid_embedding_request(EmbeddingClass: type[GenericEmbedding], ConstKwargs):
    with requests_mock.Mocker() as m:
        m.get("/info", text=GET_RESULT_INFO_STR % "test")
        m.post("/embed", text=POST_RESULT_EMBEDDING_STR)
        em = EmbeddingClass(**ConstKwargs)
        m.get("/info", text='{"msg":"invalid"')
        embed = m.post("/embed", text='{"msg":"invalid"')
        with pytest.raises(EmbeddingAPIException):
            em.embed_query("nope")
        assert embed.call_count == 1


@FOR_EACH_EMBEDDING_CLASS
def test_service_status_code_failure(EmbeddingClass: type[GenericEmbedding], ConstKwargs):
    with requests_mock.Mocker() as m:
        m.get("/info", text=GET_RESULT_INFO_STR % "e5")
        m.post("/embed", text=POST_RESULT_EMBEDDING_STR, status_code=500)
        em = EmbeddingClass(**ConstKwargs)
        with pytest.raises(EmbeddingAPIException):
            em.embed_documents(["asd"])


@pytest.mark.parametrize(
    "failure",
    [
        {"status_code": 429},
        {"status_code": 502},
        {"status_code": 503},
        {"exc": requests.exceptions.ConnectTimeout},
    ],
)
def test_embed_retries_transient_failure(retry_wait, failure):
    with requests_mock.Mocker() as m:
        m.get("/info", json={"model_id": "e5"})
        embed = m.post("/embed", [failure, {"json": [[1.0, 2.0]]}])
        client = GenericEmbedding("https://embeddings.example")

        assert client.embed_query("text") == [1.0, 2.0]

    assert [request.json() for request in embed.request_history] == [{"inputs": "text", "normalize": False}] * 2
    assert embed.last_request.timeout[1] == 60.0
    retry_wait.assert_called_once_with(0.125)


@pytest.mark.parametrize(("status", "attempts"), [(400, 1), (401, 1), (422, 1), (500, 1), (503, 3), (504, 1)])
def test_embed_retry_limit(retry_wait, status, attempts):
    with requests_mock.Mocker() as m:
        m.get("/info", json={"model_id": "e5"})
        embed = m.post("/embed", status_code=status)
        client = GenericEmbedding("https://embeddings.example")

        with pytest.raises(EmbeddingAPIException, match=str(status)):
            client.embed_query("text")

    assert embed.call_count == attempts
    assert retry_wait.call_args_list == [call(0.125), call(0.25)][: attempts - 1]


@pytest.mark.parametrize(
    ("retry_after", "delay"),
    [("2", 2.125), ("invalid", 0.125), ("120", None), ("Thu, 01 Jan 2099 00:00:00 GMT", None)],
)
def test_embed_retry_after(retry_wait, retry_after, delay):
    with requests_mock.Mocker() as m:
        m.get("/info", json={"model_id": "e5"})
        embed = m.post(
            "/embed",
            [{"status_code": 429, "headers": {"Retry-After": retry_after}}, {"json": [[1.0, 2.0]]}],
        )
        client = GenericEmbedding("https://embeddings.example")

        if delay is None:
            with pytest.raises(EmbeddingAPIException, match="429"):
                client.embed_query("text")
            assert embed.call_count == 1
            retry_wait.assert_not_called()
        else:
            assert client.embed_query("text") == [1.0, 2.0]
            assert embed.call_count == 2
            retry_wait.assert_called_once_with(delay)


def test_model_info_retries_transient_failure(retry_wait):
    with requests_mock.Mocker() as m:
        info = m.get("/info", [{"status_code": 503}, {"json": {"model_id": "e5"}}])

        GenericEmbedding("https://embeddings.example")

    assert info.call_count == 2
    retry_wait.assert_called_once_with(0.125)


def test_embed_stops_when_retry_budget_expires(monkeypatch, retry_wait):
    with requests_mock.Mocker() as m:
        m.get("/info", json={"model_id": "e5"})
        embed = m.post("/embed", exc=requests.exceptions.ConnectTimeout)
        client = GenericEmbedding("https://embeddings.example")
        monkeypatch.setattr(huggingface, "monotonic", Mock(side_effect=[0.0, 10.0, 10.125, 15.0]))

        with pytest.raises(EmbeddingAPIException, match="timed out after 4.875"):
            client.embed_query("text")

    assert embed.call_count == 2
    retry_wait.assert_called_once_with(0.125)


def test_embed_read_timeout_does_not_retry(retry_wait):
    with requests_mock.Mocker() as m:
        m.get("/info", json={"model_id": "e5"})
        embed = m.post("/embed", exc=requests.exceptions.ReadTimeout)
        client = PrefixedAPIEmbeddings("https://embeddings.example", {re.compile("e5"): ""}, read_timeout_seconds=120.0)

        with pytest.raises(EmbeddingAPIException, match="response timed out after 120.0 seconds"):
            client.embed_query("text")

    assert embed.call_count == 1
    assert embed.last_request.timeout == (10, 120.0)
    retry_wait.assert_not_called()


def test_embed_response_body_timeout_wrapped_as_connection_error_does_not_retry(retry_wait):
    failure = requests.exceptions.ConnectionError("Read timed out while receiving the response body")
    with requests_mock.Mocker() as m:
        m.get("/info", json={"model_id": "e5"})
        embed = m.post("/embed", exc=failure)
        client = GenericEmbedding("https://embeddings.example")

        with pytest.raises(EmbeddingAPIException, match="Connection Error") as exc_info:
            client.embed_query("text")

    assert exc_info.value.__cause__ is failure
    assert embed.call_count == 1
    retry_wait.assert_not_called()


@pytest.mark.parametrize("port", [None, 1234])
@pytest.mark.parametrize("scheme", ["http", "https"])
def test_url_schema(scheme: str, port):
    url_str = f"{scheme}://example.com.local"
    if port:
        url_str += f":{port}"
    url = Url(url_str)
    with requests_mock.Mocker() as m:
        m.get("/info", text=GET_RESULT_INFO_STR % "e5")
        m.post("/embed", text=POST_RESULT_EMBEDDING_STR, status_code=500)
        assert str(url) == f"{url_str}/"
        hgf = HuggingFaceInferenceAPIEmbeddings(str(url))
    assert hgf.info_url.port == port if port else {"http": 80, "https": 443}.get(scheme)
    assert str(hgf.info_url) == f"{url_str}/info"
