# SPDX-FileCopyrightText: 2025 Deutsche Telekom AG (opensource@telekom.de)
#
# SPDX-License-Identifier: Apache-2.0
import importlib.util

import pytest

if importlib.util.find_spec("tiktoken") is None:
    pytest.skip("tiktoken is not available", allow_module_level=True)

from wurzel.utils.splitters.markdown_table_splitter import MarkdownTableSplitterUtil
from wurzel.utils.tokenizers import Tokenizer

TOKEN_LIMIT = 60
HEADER = "| " + " | ".join(f"col{i}" for i in range(6)) + " |\n"
SEP = "|" + "---|" * 6 + "\n"
WIDE_ROW = "| " + " | ".join(f"value{i} " + "word " * 14 for i in range(6)) + " |\n"
SMALL_ROW = "| a | b | c | d | e | f |\n"


@pytest.fixture(scope="module")
def tokenizer():
    return Tokenizer.from_name("cl100k_base")


def _table_lines(chunk: str) -> list[str]:
    return [line for line in chunk.splitlines() if line.startswith("|")]


@pytest.mark.parametrize(
    "md",
    [
        pytest.param(HEADER + SEP + WIDE_ROW, id="wide row only"),
        pytest.param("intro\n\n" + HEADER + SEP + SMALL_ROW + WIDE_ROW + SMALL_ROW + "\nafter\n", id="wide row between small rows"),
    ],
)
def test_sliced_row_chunks_have_matching_headers_and_respect_limit(md, tokenizer):
    splitter = MarkdownTableSplitterUtil(token_limit=TOKEN_LIMIT, tokenizer=tokenizer)
    chunks, token_lens = splitter.split(md)

    for chunk, token_len in zip(chunks, token_lens):
        assert len(tokenizer.encode(chunk)) <= TOKEN_LIMIT
        assert token_len <= TOKEN_LIMIT
        lines = _table_lines(chunk)
        if lines:
            # every chunk with table rows starts with exactly one header + separator
            assert lines[0].startswith(("| col", "|col"))
            assert sum(line.replace(" ", "").startswith("|---") for line in lines) == 1

    # each slice of the wide row is labelled with the header cells of its own columns
    sliced = [c for c in chunks if "value" in c]
    assert len(sliced) > 1
    for chunk in sliced:
        header, _, row = _table_lines(chunk)
        header_cells = [c.strip() for c in header.strip("|").split("|")]
        row_cells = [c.strip() for c in row.strip("|").split("|")]
        assert [h.removeprefix("col") for h in header_cells] == [c.split()[0].removeprefix("value") for c in row_cells]

    # every column of the wide row ends up in exactly one slice
    sliced_values = [cell.split()[0] for chunk in sliced for cell in _table_lines(chunk)[2].strip("|").split("|")]
    assert sliced_values == [f"value{i}" for i in range(6)]


def test_small_rows_after_sliced_row_get_header(tokenizer):
    md = HEADER + SEP + WIDE_ROW + SMALL_ROW
    splitter = MarkdownTableSplitterUtil(token_limit=TOKEN_LIMIT, tokenizer=tokenizer)
    chunks, _ = splitter.split(md)

    assert chunks[-1] == HEADER + SEP + SMALL_ROW
    # no chunk consists only of a header and separator
    assert all(len(_table_lines(c)) > 2 for c in chunks)
