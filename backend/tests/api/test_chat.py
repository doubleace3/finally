"""Tests for the chat endpoint, the mock LLM and reply parsing."""

import json
import sys
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.chat import UNAVAILABLE_MESSAGE
from app.llm import MODEL, LlmReply, call_llm, create_llm, mock_llm

NO_ACTIONS = {"trades": [], "watchlist_changes": []}


class ScriptedLlm:
    """Answers with the given reply (or raises it) and records the prompts."""

    def __init__(self) -> None:
        self.reply: dict | Exception = {"message": "Hello."}
        self.prompts: list[list[dict]] = []

    async def __call__(self, messages: list[dict]) -> LlmReply:
        self.prompts.append(messages)
        if isinstance(self.reply, Exception):
            raise self.reply
        return LlmReply.model_validate(self.reply)


@pytest.fixture
def llm():
    return ScriptedLlm()


@pytest.fixture
def client(make_client, llm):
    with make_client(llm=llm) as client:
        yield client


@pytest.fixture
def mock_client(make_client):
    with make_client(llm=mock_llm) as client:
        yield client


def _chat(client, message: str = "Hi") -> dict:
    response = client.post("/api/chat", json={"message": message})
    assert response.status_code == 200
    return response.json()


def _stored(conn) -> list[tuple]:
    rows = conn.execute("SELECT role, content, actions FROM chat_messages ORDER BY rowid")
    return [tuple(row) for row in rows]


def test_plain_reply_is_stored(client, conn):
    assert _chat(client, "  Hi ") == {"message": "Hello.", "actions": NO_ACTIONS}
    user, assistant = _stored(conn)
    assert user == ("user", "Hi", None)
    assert assistant[:2] == ("assistant", "Hello.")
    assert json.loads(assistant[2]) == NO_ACTIONS


def test_actions_run_watchlist_first_and_independently(client, llm, conn, source):
    """PYPL can be traded only because it's added first; failures don't stop the rest."""
    llm.reply = {
        "message": "Done.",
        "trades": [
            {"ticker": "AAPL", "side": "buy", "quantity": 1000},
            {"ticker": "pypl", "side": "buy", "quantity": 2},
            {"ticker": "A B", "side": "sell", "quantity": 1},
        ],
        "watchlist_changes": [
            {"ticker": "pypl", "action": "add"},
            {"ticker": "ZZZZ", "action": "remove"},
            {"ticker": "???", "action": "add"},
            {"ticker": "V", "action": "remove"},
        ],
    }
    body = _chat(client)
    assert body["actions"] == {
        "trades": [
            {
                "ticker": "AAPL",
                "side": "buy",
                "quantity": 1000.0,
                "price": None,
                "status": "failed",
                "error": "Insufficient cash: need $100,000.00, have $10,000.00",
            },
            {
                "ticker": "PYPL",
                "side": "buy",
                "quantity": 2.0,
                "price": 100.0,
                "status": "executed",
                "error": None,
            },
            {
                "ticker": "A B",
                "side": "sell",
                "quantity": 1.0,
                "price": None,
                "status": "failed",
                "error": "Invalid ticker symbol: 'A B'",
            },
        ],
        "watchlist_changes": [
            {"ticker": "PYPL", "action": "add", "status": "executed", "error": None},
            {
                "ticker": "ZZZZ",
                "action": "remove",
                "status": "failed",
                "error": "ZZZZ is not on the watchlist",
            },
            {
                "ticker": "???",
                "action": "add",
                "status": "failed",
                "error": "Invalid ticker symbol: '???'",
            },
            {"ticker": "V", "action": "remove", "status": "executed", "error": None},
        ],
    }
    assert json.loads(_stored(conn)[1][2]) == body["actions"]
    portfolio = client.get("/api/portfolio").json()
    assert [(p["ticker"], p["quantity"]) for p in portfolio["positions"]] == [("PYPL", 2.0)]
    assert "V" not in source.tickers


def test_selling_out_stops_tracking(client, llm, trade, source):
    trade("buy", 1)
    client.delete("/api/watchlist/AAPL")
    llm.reply = {
        "message": "Sold.",
        "trades": [{"ticker": "AAPL", "side": "sell", "quantity": 1}],
    }
    _chat(client)
    assert "AAPL" not in source.tickers


def test_prompt_contains_portfolio_and_action_results(client, llm, trade):
    trade("buy", 10)
    llm.reply = {
        "message": "Selling.",
        "trades": [{"ticker": "V", "side": "sell", "quantity": 1}],
    }
    _chat(client, "Sell V")
    _chat(client, "Did it work?")

    first, second = llm.prompts
    assert [m["role"] for m in first] == ["system", "system", "user"]
    context = json.loads(first[1]["content"].split(": ", 1)[1])
    assert context["portfolio"]["cash_balance"] == 9000.0
    assert context["portfolio"]["positions"][0]["ticker"] == "AAPL"
    assert context["watchlist"][0]["price"] == 100.0

    assert [m["role"] for m in second] == [
        "system",
        "user",
        "assistant",
        "system",
        "system",
        "user",
    ]
    assert "Insufficient shares" in second[3]["content"]
    assert second[-1]["content"] == "Did it work?"


def test_history_is_limited_to_20_messages(client, llm):
    for i in range(12):
        _chat(client, f"Message {i}")
    history = [m["content"] for m in llm.prompts[-1] if m["role"] != "system"][:-1]
    assert len(history) == 20
    assert history[0] == "Message 1"
    assert history[-2:] == ["Message 10", "Hello."]


@pytest.mark.parametrize("error", [TimeoutError(), ConnectionError("down"), ValueError("bad JSON")])
def test_llm_failure_executes_nothing(client, llm, conn, error):
    llm.reply = error
    assert _chat(client) == {"message": UNAVAILABLE_MESSAGE, "actions": NO_ACTIONS}
    assert [row[0] for row in _stored(conn)] == ["user", "assistant"]


def test_rejected_messages(client, conn, llm):
    for message in ("", "   ", "x" * 4001):
        assert client.post("/api/chat", json={"message": message}).status_code == 400
    assert client.post("/api/chat", json={}).status_code == 422
    assert _stored(conn) == []
    assert llm.prompts == []


def test_mock_rules(mock_client):
    """The rules in PLAN.md section 9, executed for real."""
    body = _chat(mock_client, "Please BUY something, don't sell")
    assert body["message"] == "Mock: buying 1 share of AAPL."
    assert body["actions"]["trades"][0]["status"] == "executed"

    body = _chat(mock_client, "sell it")
    assert body["message"] == "Mock: selling 1 share of AAPL."
    assert body["actions"]["trades"][0]["status"] == "executed"
    assert _chat(mock_client, "sell it")["actions"]["trades"][0]["status"] == "failed"

    body = _chat(mock_client, "Watch PYPL")
    assert body["message"] == "Mock: adding PYPL to your watchlist."
    assert body["actions"]["watchlist_changes"][0]["ticker"] == "PYPL"

    body = _chat(mock_client, "How am I doing?")
    assert body == {"message": "Mock: your portfolio looks fine.", "actions": NO_ACTIONS}


@pytest.mark.parametrize(
    ("value", "expected"),
    [("true", mock_llm), (" TRUE ", mock_llm), ("false", call_llm), ("", call_llm)],
)
def test_llm_selection(monkeypatch, value, expected):
    monkeypatch.setenv("LLM_MOCK", value)
    assert create_llm() is expected


def _fake_litellm(monkeypatch, content: str | None) -> dict:
    """Replace the litellm module; returns the arguments it is called with."""
    call = {}

    def completion(**kwargs):
        call.update(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

    monkeypatch.setitem(sys.modules, "litellm", SimpleNamespace(completion=completion))
    return call


async def test_call_llm(monkeypatch):
    call = _fake_litellm(monkeypatch, '{"message": "Hi", "trades": null}')
    messages = [{"role": "user", "content": "Hi"}]
    assert await call_llm(messages) == LlmReply(message="Hi")
    assert call["model"] == MODEL
    assert call["messages"] == messages
    assert call["response_format"] is LlmReply
    assert call["extra_body"] == {"provider": {"order": ["cerebras"]}}


@pytest.mark.parametrize(
    "content",
    [
        None,
        "",
        "not JSON",
        '{"trades": []}',
        '{"message": "x", "trades": [{"ticker": "AAPL", "side": "short", "quantity": 1}]}',
        '{"message": "x", "trades": [{"ticker": "AAPL", "side": "buy", "quantity": NaN}]}',
        '{"message": "x", "watchlist_changes": [{"ticker": "AAPL"}]}',
    ],
)
async def test_malformed_replies_are_rejected(monkeypatch, content):
    _fake_litellm(monkeypatch, content)
    with pytest.raises(ValidationError):
        await call_llm([{"role": "user", "content": "Hi"}])
