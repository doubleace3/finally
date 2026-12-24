"""Tests for ticker normalization."""

import pytest

from app.market import InvalidTickerError, normalize_ticker


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("AAPL", "AAPL"), (" aapl ", "AAPL"), ("brk.b", "BRK.B"), ("BF-B", "BF-B"), ("V", "V")],
)
def test_valid(raw, expected):
    assert normalize_ticker(raw) == expected


@pytest.mark.parametrize("raw", ["", "   ", None, "A B", "TOOLONGTICKER", "1ABC", "AAPL;", "ÄÖ"])
def test_invalid(raw):
    with pytest.raises(InvalidTickerError):
        normalize_ticker(raw)
