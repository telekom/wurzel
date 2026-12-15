# SPDX-FileCopyrightText: 2025 Deutsche Telekom AG (opensource@telekom.de)
#
# SPDX-License-Identifier: Apache-2.0

"""contains Embedding Manager."""

from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from json.decoder import JSONDecodeError
from logging import getLogger
from random import uniform
from re import Pattern as RegexPattern
from time import monotonic, sleep
from typing import Annotated, Literal

import requests
from langchain_core.embeddings import Embeddings
from pydantic import Field, validate_call
from pydantic_core import Url

from wurzel.exceptions import (
    EmbeddingAPIException,
    EmbeddingException,
    UnrecoverableFatalException,
)

log = getLogger(__name__)

_RETRYABLE_STATUS_CODES = {429, 502, 503}
_RETRY_BACKOFF = (0.25, 0.5)
_RETRY_BUDGET = 15.0

ReadTimeoutSeconds = Annotated[float, Field(gt=0, allow_inf_nan=False)]


def _retry_after_seconds(value: str | None) -> float | None:
    """Parse the server's Retry-After delay or HTTP date."""
    if value is None:
        return None
    if value.isascii() and value.isdecimal():
        return float(value)
    try:
        retry_at = parsedate_to_datetime(value)
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=UTC)
        return max(0.0, (retry_at - datetime.now(UTC)).total_seconds())
    except (ValueError, OverflowError):
        return None


@validate_call
def _url_with_path(base: Url, path: str) -> Url:
    if base.host is None:
        raise EmbeddingException(f"Invalid URL without host: {base}")
    return Url.build(
        scheme=base.scheme,
        username=base.username,
        password=base.password,
        host=base.host,
        port=base.port,
        path=path,
        query=base.query,
        fragment=base.fragment,
    )


class HuggingFaceInferenceAPIEmbeddings(Embeddings):
    """Embed texts using the HuggingFace API.

    Requires a HuggingFace interface deployed as service
    """

    _timeout: int = 10
    embedding_url: Url
    info_url: Url
    _last_model: str | None
    _on_model_change: Callable | None = None
    _normalize: bool = False

    @validate_call
    def __init__(self, url: Url, normalize: bool = False, *, read_timeout_seconds: ReadTimeoutSeconds = 60.0):
        self._normalize = normalize
        self._read_timeout = read_timeout_seconds
        self.embedding_url = _url_with_path(url, "embed")
        self.info_url = _url_with_path(url, "info")
        self._last_model = None
        self._update_model_history(self.get_info()["model_id"])

    def _update_model_history(self, model: str) -> bool:
        """Updates internal model history if model name is new.

        Args:
            model (str): string name/ path of model

        Returns:
            bool: has the model changed

        """
        model_name = model.strip("/").split("/")[-1]
        log.info(f"Model history: name={model_name}")
        if self._last_model is None or model_name != self._last_model:
            self._last_model = model_name
            return True
        return False

    @validate_call
    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """Get the embeddings for a list of texts."""
        return [self.embed_query(text) for text in texts]

    def __make_request(self, url: Url, json_body: dict | None, method: Literal["post"] | Literal["get"]) -> dict:
        """Creates a request, tries to parse json.

        Args:
            url (str)
            json_body (dict): body to send

        Raises:
            EmbeddingAPIException: after timeout
            EmbeddingAPIException: invalid json
            EmbeddingAPIException: invalid statuscode

        Returns:
            dict: parsed response

        """
        deadline = monotonic() + _RETRY_BUDGET
        connect_timeout: float = self._timeout
        backoffs = iter(_RETRY_BACKOFF)
        while True:
            cause = None
            retry_after = None
            try:
                response = requests.request(method, str(url), json=json_body, timeout=(connect_timeout, self._read_timeout))
            except requests.exceptions.ConnectTimeout as err:
                cause = err
                message = f"connection timed out after {connect_timeout} seconds"
            except requests.exceptions.Timeout as err:
                # TEI may still be processing the request when the client stops waiting.
                raise EmbeddingAPIException(f"response timed out after {self._read_timeout} seconds") from err
            except requests.ConnectionError as err:
                # Requests can wrap a response-body read timeout in ConnectionError.
                raise EmbeddingAPIException("Connection Error") from err
            else:
                if response.status_code == 200:
                    break
                message = f"failed, invalid status_code {response.status_code}"
                if response.status_code not in _RETRYABLE_STATUS_CODES:
                    raise EmbeddingAPIException(message)
                retry_after = _retry_after_seconds(response.headers.get("Retry-After"))

            backoff = next(backoffs, None)
            if backoff is None:
                raise EmbeddingAPIException(message) from cause
            delay = (retry_after or 0.0) + uniform(0, backoff)
            if delay >= deadline - monotonic():
                raise EmbeddingAPIException(message) from cause
            log.debug("Retrying embedding API %s in %.2fs (%s)", method.upper(), delay, message)
            sleep(delay)
            connect_timeout = min(self._timeout, deadline - monotonic())
            if connect_timeout <= 0:
                raise EmbeddingAPIException(message) from cause

        try:
            return response.json()
        except JSONDecodeError as err:
            raise EmbeddingAPIException(f"failed due to invalid json {response.content}") from err

    def _request_embed_query(self, text: str) -> dict:
        return self.__make_request(
            self.embedding_url,
            {"inputs": text, "normalize": self._normalize},
            method="post",
        )

    @validate_call
    def embed_query(self, text: str) -> list[float]:
        """Compute query embeddings using a HuggingFace transformer model.

        Args:
            text: The text to embed.

        Returns:
            Embeddings for the text.

        """
        response = self._request_embed_query(text)
        try:
            value = response[0]
        except (KeyError, IndexError) as err:
            raise EmbeddingException(
                f"Response invalid Structure of received dict is incorrect: {response} should contain a list with one entry"
            ) from err
        return value

    def get_info(self):
        """Returns the infos of the model, described here:
        https://huggingface.github.io/text-embeddings-inference/#/.
        """
        response_model_key = "model_id"
        resp_dict = self.__make_request(self.info_url, None, method="get")
        if response_model_key not in resp_dict:
            raise EmbeddingException(f"Response invalid format {self.info_url} {resp_dict}requires {response_model_key}")
        return resp_dict


class PrefixedAPIEmbeddings(HuggingFaceInferenceAPIEmbeddings):
    """E5 and other models need a prefix within the input."""

    prefix: str = ""
    # Mapping function that should return None if it was not found
    prefix_mapping: dict[RegexPattern, str]

    @validate_call
    def __init__(self, url: Url, prefix_mapping: dict[RegexPattern, str], *, read_timeout_seconds: ReadTimeoutSeconds = 60.0):
        super().__init__(url, read_timeout_seconds=read_timeout_seconds)
        self.prefix_mapping = prefix_mapping
        self.update_prefix()
        self._on_model_change = self.update_prefix

    @validate_call
    # overrides
    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """Get the embeddings for a list of texts."""
        texts = [f"{self.prefix}{text}" for text in texts]
        embedding_response = super().embed_documents(texts)
        return embedding_response

    def update_prefix(self):
        """Updates prompt/ embedding prefix used internally in every embedded request.

        Raises:
            UnrecoverableFatalException: no prefix-definition for a model was found

        """
        for regex, prefix in self.prefix_mapping.items():
            if regex.search(self._last_model):
                self.prefix = prefix
                log.info(f"Using prefix={prefix}")
                return
        raise UnrecoverableFatalException(
            f"Tried to get prefix for {self._last_model}:" + f"No match found in {self.prefix_mapping.keys()}"
        )
