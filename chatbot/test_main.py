"""Tests for the Well Circle Concierge.

The Groq and Supabase clients are replaced with lightweight fakes so the suite
runs fast, offline, and deterministically. The emphasis is on the two things
that matter most for this service: that it never invents providers
(low hallucination) and that it always degrades to a friendly reply on failure.
"""

import json
import os
import types
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

import data
import main
import memory


# --- Test doubles ----------------------------------------------------------
class FakeGroqResponse:
    def __init__(self, content):
        message = types.SimpleNamespace(content=content)
        self.choices = [types.SimpleNamespace(message=message)]


class FakeGroqClient:
    """Returns a canned JSON string, or raises, to simulate the model."""

    def __init__(self, content=None, raises=None):
        self._content = content
        self._raises = raises
        self.calls = []

        def create(**kwargs):
            self.calls.append(kwargs)
            if self._raises:
                raise self._raises
            return FakeGroqResponse(self._content)

        self.chat = types.SimpleNamespace(
            completions=types.SimpleNamespace(create=create)
        )


@pytest.fixture
def client():
    return TestClient(main.app)


def _use_fallback_providers(monkeypatch):
    """Force the local fallback dataset (no live Supabase)."""
    monkeypatch.setattr(main, "supabase_client", None)


def _set_model_reply(monkeypatch, payload=None, raises=None):
    content = json.dumps(payload) if payload is not None else None
    fake = FakeGroqClient(content=content, raises=raises)
    monkeypatch.setattr(main, "groq_client", fake)
    return fake


# --- Health ----------------------------------------------------------------
@pytest.mark.parametrize("path", ["/", "/ai/health"])
def test_health_ok(client, monkeypatch, path):
    _use_fallback_providers(monkeypatch)
    res = client.get(path)
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok"
    assert body["service"] == "well-circle-concierge"


# --- Every turn reaches the model -----------------------------------------
def test_every_message_reaches_the_model(client, monkeypatch):
    """Chat turns are never short-circuited into a welcome response."""
    _use_fallback_providers(monkeypatch)
    fake = _set_model_reply(monkeypatch, {
        "reply": "Tell me what wellness service you need.",
        "provider_id": None,
        "provider_name": None,
        "event_id": None,
        "event_name": None,
    })
    res = client.post("/ai/concierge", json={"message": "hello"})
    assert res.status_code == 200
    body = res.json()
    assert "wellness" in body["reply"].lower()
    assert "intro" not in body  # welcome copy is served only by GET /session
    assert fake.calls  # the model must be called on every real turn


# --- Low-hallucination guards ---------------------------------------------
def test_unknown_provider_id_is_dropped(client, monkeypatch):
    _use_fallback_providers(monkeypatch)
    _set_model_reply(monkeypatch, {
        "reply": "Try journaling to manage stress.",
        "provider_id": "does-not-exist-999",
        "provider_name": "Totally Made Up Studio",
    })
    res = client.post("/ai/concierge", json={"message": "I'm stressed"})
    body = res.json()
    assert body["reply"].startswith("Try journaling")
    assert body["provider_id"] is None
    assert body["provider_name"] is None


def test_provider_name_is_canonicalized_from_id(client, monkeypatch):
    _use_fallback_providers(monkeypatch)
    # Model returns a REAL id but a WRONG name — we must override the name.
    _set_model_reply(monkeypatch, {
        "reply": "A calm yoga session could help.",
        "provider_id": "fb-002",
        "provider_name": "Wrong Name The Model Invented",
    })
    res = client.post("/ai/concierge", json={"message": "yoga near Kazanchis"})
    body = res.json()
    assert body["provider_id"] == "fb-002"
    assert body["provider_name"] == "Serenity Yoga Studio"  # authoritative name


@pytest.mark.parametrize("null_value", [None, "null", "none", "", "  "])
def test_null_like_provider_ids_become_none(client, monkeypatch, null_value):
    _use_fallback_providers(monkeypatch)
    _set_model_reply(monkeypatch, {
        "reply": "Stay hydrated.",
        "provider_id": null_value,
        "provider_name": "anything",
    })
    res = client.post("/ai/concierge", json={"message": "general tip"})
    body = res.json()
    assert body["provider_id"] is None
    assert body["provider_name"] is None


def test_valid_provider_passes_through(client, monkeypatch):
    _use_fallback_providers(monkeypatch)
    _set_model_reply(monkeypatch, {
        "reply": "Bole Wellness Hub has great group classes.",
        "provider_id": "fb-001",
        "provider_name": "Bole Wellness Hub",
    })
    res = client.post("/ai/concierge", json={"message": "gym in Bole"})
    body = res.json()
    assert body["provider_id"] == "fb-001"
    assert body["provider_name"] == "Bole Wellness Hub"
    assert body["data_source"] == "fallback"


def test_only_allowlisted_fields_sent_to_model(client, monkeypatch):
    """Internal/extra provider columns must not leak into the prompt."""
    extra = dict(main.FALLBACK_PROVIDERS[0], secret_owner_phone="0911000000")
    monkeypatch.setattr(main, "supabase_client", None)
    monkeypatch.setattr(main, "fetch_providers", lambda: ([extra], "fallback"))
    fake = _set_model_reply(monkeypatch, {"reply": "ok", "provider_id": None, "provider_name": None})
    client.post("/ai/concierge", json={"message": "hi"})
    system_prompt = fake.calls[0]["messages"][0]["content"]
    assert "secret_owner_phone" not in system_prompt
    assert "0911000000" not in system_prompt


# --- Graceful degradation --------------------------------------------------
def test_model_error_returns_graceful_reply(client, monkeypatch):
    _use_fallback_providers(monkeypatch)
    _set_model_reply(monkeypatch, raises=RuntimeError("groq exploded"))
    res = client.post("/ai/concierge", json={"message": "anything"})
    assert res.status_code == 200  # never surface a 500 to the user
    body = res.json()
    assert "trouble matching" in body["reply"]
    assert body["provider_id"] is None
    # Internal error text must not leak to the client.
    assert "groq exploded" not in body["reply"]


def test_non_json_model_output_returns_graceful_reply(client, monkeypatch):
    _use_fallback_providers(monkeypatch)
    fake = FakeGroqClient(content="Sorry, here is some prose, not JSON.")
    monkeypatch.setattr(main, "groq_client", fake)
    res = client.post("/ai/concierge", json={"message": "anything"})
    assert res.status_code == 200
    assert "trouble matching" in res.json()["reply"]


def test_fenced_json_model_output_is_parsed(client, monkeypatch):
    _use_fallback_providers(monkeypatch)
    payload = {
        "reply": "Sunrise HIIT is a great weekend option.",
        "provider_id": None,
        "provider_name": None,
        "event_id": "fe-001",
        "event_name": "Sunrise HIIT at Bole Wellness Hub",
    }
    fenced = f"```json\n{json.dumps(payload)}\n```"
    fake = FakeGroqClient(content=fenced)
    monkeypatch.setattr(main, "groq_client", fake)
    res = client.post("/ai/concierge", json={"message": "events this weekend"})
    body = res.json()
    assert body["event_id"] == "fe-001"
    assert body["event_name"] == "Sunrise HIIT at Bole Wellness Hub"
    assert body["event_provider_id"] == "fb-001"


def test_malformed_json_returns_graceful_reply(client, monkeypatch):
    _use_fallback_providers(monkeypatch)
    fake = FakeGroqClient(content='{"reply": "broken", "provider_id":')
    monkeypatch.setattr(main, "groq_client", fake)
    res = client.post("/ai/concierge", json={"message": "anything"})
    assert res.status_code == 200
    assert "trouble matching" in res.json()["reply"]


def test_missing_event_id_leaves_event_fields_none(client, monkeypatch):
    _use_fallback_providers(monkeypatch)
    _set_model_reply(monkeypatch, {
        "reply": "Check back soon for new events.",
        "provider_id": None,
        "provider_name": None,
    })
    res = client.post("/ai/concierge", json={"message": "any wellness events this weekend?"})
    body = res.json()
    assert body["event_id"] is None
    assert body["event_name"] is None
    assert body["event_provider_id"] is None


def test_missing_event_provider_id_is_derived_from_event_lookup(client, monkeypatch):
    _use_fallback_providers(monkeypatch)
    _set_model_reply(monkeypatch, {
        "reply": "Weekend restorative yoga is available.",
        "provider_id": None,
        "provider_name": None,
        "event_id": "fe-002",
        "event_name": "Weekend Restorative Yoga",
    })
    res = client.post("/ai/concierge", json={"message": "yoga this weekend"})
    body = res.json()
    assert body["event_id"] == "fe-002"
    assert body["event_provider_id"] == "fb-002"


def test_groq_api_error_returns_graceful_reply(client, monkeypatch):
    _use_fallback_providers(monkeypatch)

    class FakeGroqAPIError(Exception):
        pass

    FakeGroqAPIError.__module__ = "groq"
    _set_model_reply(monkeypatch, raises=FakeGroqAPIError("400 bad request"))
    res = client.post("/ai/concierge", json={"message": "anything"})
    assert res.status_code == 200
    body = res.json()
    assert "trouble matching" in body["reply"]
    assert body["provider_id"] is None


def test_groq_call_does_not_use_strict_json_response_format(client, monkeypatch):
    _use_fallback_providers(monkeypatch)
    fake = _set_model_reply(monkeypatch, {
        "reply": "Tell me your neighbourhood.",
        "provider_id": None,
        "provider_name": None,
        "event_id": None,
        "event_name": None,
    })
    client.post("/ai/concierge", json={"message": "hello"})
    assert "response_format" not in fake.calls[0]


def test_groq_model_config_is_used_in_api_call(client, monkeypatch):
    _use_fallback_providers(monkeypatch)
    monkeypatch.setattr(main, "GROQ_MODEL", "openai/gpt-oss-20b")
    fake = _set_model_reply(monkeypatch, {
        "reply": "ok",
        "provider_id": None,
        "provider_name": None,
        "event_id": None,
        "event_name": None,
    })
    client.post("/ai/concierge", json={"message": "hello"})
    assert fake.calls[0]["model"] == "openai/gpt-oss-20b"


def test_default_groq_model_is_gpt_oss_20b():
    assert main.GROQ_MODEL == "openai/gpt-oss-20b" or os.getenv("GROQ_MODEL") == main.GROQ_MODEL


@pytest.mark.parametrize(
    "raw,expected",
    [
        (
            '{"reply": "hi", "provider_id": null, "provider_name": null, "event_id": null, "event_name": null}',
            "hi",
        ),
        (
            'Here you go:\n```json\n{"reply": "fenced", "provider_id": null, "provider_name": null, "event_id": null, "event_name": null}\n```',
            "fenced",
        ),
        ("not json at all", None),
    ],
)
def test_extract_json_object(raw, expected):
    parsed = main.extract_json_object(raw)
    if expected is None:
        assert parsed is None
    else:
        assert parsed is not None
        assert parsed["reply"] == expected


def test_validate_concierge_payload_rejects_missing_reply():
    assert main.validate_concierge_payload({"provider_id": None}) is False


def test_validate_concierge_payload_accepts_valid_payload():
    assert main.validate_concierge_payload({"reply": "hello"}) is True


def test_empty_reply_is_replaced_with_fallback(client, monkeypatch):
    _use_fallback_providers(monkeypatch)
    _set_model_reply(monkeypatch, {"reply": "   ", "provider_id": None, "provider_name": None})
    res = client.post("/ai/concierge", json={"message": "anything"})
    assert "trouble matching" in res.json()["reply"]


# --- Caching / performance -------------------------------------------------
def test_providers_are_cached_between_requests(client, monkeypatch):
    calls = {"n": 0}

    def counting_fetch():
        calls["n"] += 1
        return main.FALLBACK_PROVIDERS, "fallback"

    monkeypatch.setattr(main, "fetch_providers", counting_fetch)
    _set_model_reply(monkeypatch, {"reply": "ok", "provider_id": None, "provider_name": None})

    client.post("/ai/concierge", json={"message": "one"})
    client.post("/ai/concierge", json={"message": "two"})

    # Two chat turns, but Supabase fetched only once thanks to the TTL cache.
    assert calls["n"] == 1


def test_fallback_dataset_used_when_supabase_unavailable(client, monkeypatch):
    _use_fallback_providers(monkeypatch)
    _set_model_reply(monkeypatch, {"reply": "ok", "provider_id": None, "provider_name": None})
    res = client.post("/ai/concierge", json={"message": "anything"})
    assert res.json()["data_source"] == "fallback"


# --- Upcoming events -------------------------------------------------------
def test_events_are_included_in_the_system_prompt(client, monkeypatch):
    """Fallback events are packed into the prompt so the model can recommend them."""
    _use_fallback_providers(monkeypatch)
    fake = _set_model_reply(monkeypatch, {
        "reply": "There's a sunrise HIIT class this week.",
        "provider_id": None,
        "provider_name": None,
        "event_id": "fe-001",
        "event_name": "Sunrise HIIT at Bole Wellness Hub",
    })
    res = client.post("/ai/concierge", json={"message": "any wellness events coming up?"})
    body = res.json()
    assert body["event_id"] == "fe-001"
    assert body["event_name"] == "Sunrise HIIT at Bole Wellness Hub"
    assert body["event_provider_id"] == "fb-001"

    system_prompt = fake.calls[0]["messages"][0]["content"]
    assert "Available Upcoming Events" in system_prompt
    assert "fe-001" in system_prompt
    assert "Sunrise HIIT at Bole Wellness Hub" in system_prompt
    assert "staff_user_id" not in system_prompt


def test_unknown_event_id_is_dropped(client, monkeypatch):
    _use_fallback_providers(monkeypatch)
    _set_model_reply(monkeypatch, {
        "reply": "Something is happening this weekend.",
        "provider_id": None,
        "provider_name": None,
        "event_id": "does-not-exist-event",
        "event_name": "Invented Workshop",
    })
    res = client.post("/ai/concierge", json={"message": "events this weekend"})
    body = res.json()
    assert body["event_id"] is None
    assert body["event_name"] is None
    assert body["event_provider_id"] is None


def test_event_name_is_canonicalized_from_id(client, monkeypatch):
    _use_fallback_providers(monkeypatch)
    _set_model_reply(monkeypatch, {
        "reply": "Try the restorative yoga session.",
        "provider_id": None,
        "provider_name": None,
        "event_id": "fe-002",
        "event_name": "Name The Model Invented",
    })
    res = client.post("/ai/concierge", json={"message": "yoga this weekend"})
    body = res.json()
    assert body["event_id"] == "fe-002"
    assert body["event_name"] == "Weekend Restorative Yoga"
    assert body["event_provider_id"] == "fb-002"


def test_fetch_events_swallows_supabase_errors(monkeypatch):
    class Boom:
        def table(self, _name):
            raise RuntimeError("events exploded")

    monkeypatch.setattr(main, "supabase_client", Boom())
    data, source = main.fetch_events()
    assert data == []
    assert source == "unavailable"


def test_event_fetch_failure_does_not_break_providers(client, monkeypatch):
    _use_fallback_providers(monkeypatch)
    monkeypatch.setattr(main, "get_events", lambda: ([], "unavailable"))
    _set_model_reply(monkeypatch, {
        "reply": "Bole Wellness Hub has great group classes.",
        "provider_id": "fb-001",
        "provider_name": "Bole Wellness Hub",
        "event_id": None,
        "event_name": None,
    })
    res = client.post("/ai/concierge", json={"message": "gym in Bole"})
    assert res.status_code == 200
    body = res.json()
    assert body["provider_id"] == "fb-001"
    assert body["event_id"] is None


def test_invented_provider_price_is_rewritten_before_response(client, monkeypatch):
    _use_fallback_providers(monkeypatch)
    _set_model_reply(monkeypatch, {
        "reply": "Bole Wellness Hub costs only 100 ETB. Want details?",
        "provider_id": "fb-001",
        "provider_name": "Bole Wellness Hub",
        "event_id": None,
        "event_name": None,
    })
    res = client.post("/ai/concierge", json={"message": "gym in Bole"})
    body = res.json()
    assert body["provider_id"] == "fb-001"
    assert "ETB 800-2500" in body["reply"]
    assert "100 ETB" not in body["reply"]


def test_grounded_reply_is_what_gets_persisted(client, monkeypatch):
    _use_fallback_providers(monkeypatch)
    saved = _capture_append(monkeypatch)
    _set_model_reply(monkeypatch, {
        "reply": "Bole Wellness Hub costs only 100 ETB. Want details?",
        "provider_id": "fb-001",
        "provider_name": "Bole Wellness Hub",
        "event_id": None,
        "event_name": None,
    })
    res = client.post("/ai/concierge", json={"message": "gym in Bole"})
    assert res.status_code == 200
    assert "ETB 800-2500" in saved["assistant_content"]
    assert "100 ETB" not in saved["assistant_content"]


def test_correct_event_price_and_availability_are_preserved(client, monkeypatch):
    _use_fallback_providers(monkeypatch)
    expected = "Sunrise HIIT is 250 ETB with 8 spots remaining."
    _set_model_reply(monkeypatch, {
        "reply": expected,
        "provider_id": None,
        "provider_name": None,
        "event_id": "fe-001",
        "event_name": "Sunrise HIIT at Bole Wellness Hub",
    })
    res = client.post("/ai/concierge", json={"message": "events this weekend"})
    body = res.json()
    assert body["event_id"] == "fe-001"
    assert body["reply"] == expected


def test_invented_event_availability_is_rewritten(client, monkeypatch):
    _use_fallback_providers(monkeypatch)
    _set_model_reply(monkeypatch, {
        "reply": "Sunrise HIIT has only 2 spots left.",
        "provider_id": None,
        "provider_name": None,
        "event_id": "fe-001",
        "event_name": "Sunrise HIIT at Bole Wellness Hub",
    })
    res = client.post("/ai/concierge", json={"message": "events this weekend"})
    body = res.json()
    assert body["event_id"] == "fe-001"
    assert "8 spots remaining" in body["reply"]
    assert "only 2 spots" not in body["reply"]


def test_provider_fetch_exception_uses_local_fallback(client, monkeypatch):
    _use_fallback_providers(monkeypatch)

    def boom():
        raise RuntimeError("provider query exploded")

    monkeypatch.setattr(main, "get_providers", boom)
    _set_model_reply(monkeypatch, {
        "reply": "Bole Wellness Hub has great group classes.",
        "provider_id": "fb-001",
        "provider_name": "Bole Wellness Hub",
        "event_id": None,
        "event_name": None,
    })
    res = client.post("/ai/concierge", json={"message": "gym in Bole"})
    assert res.status_code == 200
    body = res.json()
    assert body["data_source"] == "fallback"
    assert body["provider_id"] == "fb-001"


def test_event_fetch_exception_does_not_break_chat(client, monkeypatch):
    _use_fallback_providers(monkeypatch)

    def boom():
        raise RuntimeError("event query exploded")

    monkeypatch.setattr(main, "get_events", boom)
    _set_model_reply(monkeypatch, {
        "reply": "Bole Wellness Hub has great group classes.",
        "provider_id": "fb-001",
        "provider_name": "Bole Wellness Hub",
        "event_id": None,
        "event_name": None,
    })
    res = client.post("/ai/concierge", json={"message": "gym in Bole"})
    assert res.status_code == 200
    body = res.json()
    assert body["provider_id"] == "fb-001"
    assert body["event_id"] is None


@pytest.mark.parametrize(
    "fixed_now",
    [
        datetime(2026, 10, 28, 12, 0, tzinfo=timezone.utc),
        datetime(2026, 10, 31, 6, 29, tzinfo=timezone.utc),
        datetime(2026, 10, 31, 6, 30, tzinfo=timezone.utc),
        datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc),
    ],
)
def test_fallback_events_are_shifted_to_the_future(fixed_now):
    events = data.build_fallback_events(now=fixed_now)
    assert [event["id"] for event in events] == ["fe-001", "fe-002"]
    assert [event["service_name"] for event in events] == [
        "Sunrise HIIT at Bole Wellness Hub",
        "Weekend Restorative Yoga",
    ]
    for event in events:
        assert datetime.fromisoformat(event["starts_at"]) > fixed_now
        assert datetime.fromisoformat(event["ends_at"]) > datetime.fromisoformat(
            event["starts_at"]
        )


def test_fallback_events_refresh_on_each_fetch(monkeypatch):
    monkeypatch.setattr(main, "supabase_client", None)
    before = datetime.now(timezone.utc)
    events, source = main.fetch_events()
    assert source == "fallback"
    assert events
    for event in events:
        assert datetime.fromisoformat(event["starts_at"]) > before


def test_events_are_cached_between_requests(client, monkeypatch):
    calls = {"n": 0}

    def counting_fetch():
        calls["n"] += 1
        return main.FALLBACK_EVENTS, "fallback"

    monkeypatch.setattr(main, "supabase_client", None)
    monkeypatch.setattr(main, "fetch_events", counting_fetch)
    _set_model_reply(monkeypatch, {"reply": "ok", "provider_id": None, "provider_name": None})

    client.post("/ai/concierge", json={"message": "one"})
    client.post("/ai/concierge", json={"message": "two"})

    assert calls["n"] == 1


def test_event_extra_fields_are_not_sent_to_the_model(client, monkeypatch):
    extra = dict(main.FALLBACK_EVENTS[0], staff_user_id="user-should-not-leak")
    monkeypatch.setattr(main, "supabase_client", None)
    monkeypatch.setattr(main, "fetch_events", lambda: ([extra], "fallback"))
    fake = _set_model_reply(monkeypatch, {
        "reply": "ok",
        "provider_id": None,
        "provider_name": None,
        "event_id": None,
        "event_name": None,
    })
    client.post("/ai/concierge", json={"message": "events"})
    system_prompt = fake.calls[0]["messages"][0]["content"]
    assert "staff_user_id" not in system_prompt
    assert "user-should-not-leak" not in system_prompt


# --- Conversation memory / expiry -----------------------------------------
def _memory_state(messages=None, status="active", updated_at=None):
    return types.SimpleNamespace(
        messages=messages or [],
        updated_at=updated_at,
        status=status,
    )


def _capture_append(
    monkeypatch,
    *,
    persisted=True,
    stale_turn=False,
    reset_applied=False,
):
    saved = {}

    def capture(
        session_id,
        user_content,
        assistant_content,
        *,
        owner_type,
        owner_id,
        expected_updated_at=None,
    ):
        saved.update(
            session_id=session_id,
            user_content=user_content,
            assistant_content=assistant_content,
            owner_type=owner_type,
            owner_id=owner_id,
            expected_updated_at=expected_updated_at,
        )
        return types.SimpleNamespace(
            persisted=persisted,
            messages=[],
            updated_at=None,
            reset_applied=reset_applied,
            stale_turn=stale_turn,
        )

    monkeypatch.setattr(main, "append_session_turn", capture)
    return saved


def test_tests_are_isolated_from_live_supabase():
    assert main.supabase_client is None
    assert memory._get_supabase_client() is None


def test_active_server_history_is_sent_to_model(client, monkeypatch):
    _use_fallback_providers(monkeypatch)
    history = [
        {"role": "user", "content": "I prefer yoga in Bole"},
        {"role": "assistant", "content": "Try Serenity Yoga Studio."},
    ]
    read_timestamp = object()
    monkeypatch.setattr(
        main,
        "get_session_state",
        lambda _session_id, **_kwargs: _memory_state(
            history, status="active", updated_at=read_timestamp
        ),
    )
    saved = _capture_append(monkeypatch)
    fake = _set_model_reply(monkeypatch, {
        "reply": "Here is another yoga option.",
        "provider_id": None,
        "provider_name": None,
    })

    res = client.post(
        "/ai/concierge",
        json={"message": "Show me another one", "session_id": "active-session"},
    )

    assert res.status_code == 200
    sent = fake.calls[0]["messages"][1:]
    assert history[0] in sent
    assert history[1] in sent
    assert {"role": "user", "content": "Show me another one"} in sent

    assert saved["session_id"] == "active-session"
    assert saved["user_content"] == "Show me another one"
    assert saved["assistant_content"] == "Here is another yoga option."
    assert saved["expected_updated_at"] is read_timestamp


def test_expired_history_and_client_history_never_reach_model(client, monkeypatch):
    _use_fallback_providers(monkeypatch)
    expired_server_history = [
        {"role": "user", "content": "EXPIRED_SERVER_CONTEXT"},
        {"role": "assistant", "content": "EXPIRED_ASSISTANT_CONTEXT"},
    ]
    # Deliberately return non-empty messages with an expired status to verify
    # main.py itself refuses to forward them, independent of memory.py.
    monkeypatch.setattr(
        main,
        "get_session_state",
        lambda _session_id, **_kwargs: _memory_state(expired_server_history, status="expired"),
    )
    saved = _capture_append(monkeypatch)
    fake = _set_model_reply(monkeypatch, {
        "reply": "Fresh reply.",
        "provider_id": None,
        "provider_name": None,
    })

    res = client.post(
        "/ai/concierge",
        json={
            "message": "fresh request",
            "session_id": "expired-session",
            "is_first_message": False,
            "history": [
                {"role": "user", "content": "CLIENT_SUPPLIED_EXPIRED_CONTEXT"},
                {"role": "assistant", "content": "CLIENT_SUPPLIED_ASSISTANT_CONTEXT"},
            ],
        },
    )

    assert res.status_code == 200
    sent = fake.calls[0]["messages"]
    sent_text = json.dumps(sent)
    assert "EXPIRED_SERVER_CONTEXT" not in sent_text
    assert "EXPIRED_ASSISTANT_CONTEXT" not in sent_text
    assert "CLIENT_SUPPLIED_EXPIRED_CONTEXT" not in sent_text
    assert "CLIENT_SUPPLIED_ASSISTANT_CONTEXT" not in sent_text
    assert saved["session_id"] == "expired-session"
    assert saved["user_content"] == "fresh request"
    assert saved["assistant_content"] == "Fresh reply."
    assert saved["expected_updated_at"] is None


def test_client_supplied_session_with_no_row_ignores_history(client, monkeypatch):
    _use_fallback_providers(monkeypatch)
    monkeypatch.setattr(
        main,
        "get_session_state",
        lambda _session_id, **_kwargs: _memory_state([], status="new"),
    )
    _capture_append(monkeypatch)
    fake = _set_model_reply(monkeypatch, {
        "reply": "ok",
        "provider_id": None,
        "provider_name": None,
    })

    client.post(
        "/ai/concierge",
        json={
            "message": "hello",
            "session_id": "unknown-client-id",
            "history": [{"role": "user", "content": "POSSIBLE_RESURRECTION"}],
        },
    )

    assert "POSSIBLE_RESURRECTION" not in json.dumps(fake.calls[0]["messages"])


def test_brand_new_session_ignores_client_history(client, monkeypatch):
    _use_fallback_providers(monkeypatch)
    monkeypatch.setattr(
        main,
        "get_session_state",
        lambda _session_id, **_kwargs: _memory_state([], status="new"),
    )
    saved = _capture_append(monkeypatch)
    fake = _set_model_reply(monkeypatch, {
        "reply": "ok",
        "provider_id": None,
        "provider_name": None,
    })

    client.post(
        "/ai/concierge",
        json={
            "message": "continue",
            "history": [{"role": "user", "content": "LEGACY_FIRST_TURN"}],
        },
    )

    assert "LEGACY_FIRST_TURN" not in json.dumps(fake.calls[0]["messages"])
    assert saved["user_content"] == "continue"
    assert saved["assistant_content"] == "ok"


def test_failed_llm_response_does_not_append_turn(client, monkeypatch):
    _use_fallback_providers(monkeypatch)
    monkeypatch.setattr(
        main,
        "get_session_state",
        lambda _session_id, **_kwargs: _memory_state([], status="active"),
    )
    saved = _capture_append(monkeypatch)
    _set_model_reply(monkeypatch, raises=RuntimeError("groq exploded"))

    res = client.post(
        "/ai/concierge",
        json={"message": "anything", "session_id": "failing-session"},
    )

    assert res.status_code == 200
    assert "trouble matching" in res.json()["reply"]
    assert saved == {}


def test_successful_validated_turn_appends_only_current_turn(client, monkeypatch):
    _use_fallback_providers(monkeypatch)
    monkeypatch.setattr(
        main,
        "get_session_state",
        lambda _session_id, **_kwargs: _memory_state(
            [{"role": "user", "content": "earlier"}],
            status="active",
        ),
    )
    saved = _capture_append(monkeypatch)
    _set_model_reply(monkeypatch, {
        "reply": "validated reply",
        "provider_id": None,
        "provider_name": None,
    })

    res = client.post(
        "/ai/concierge",
        json={"message": "new turn", "session_id": "successful-session"},
    )

    assert res.status_code == 200
    assert res.json()["reply"] == "validated reply"
    assert saved["session_id"] == "successful-session"
    assert saved["user_content"] == "new turn"
    assert saved["assistant_content"] == "validated reply"


def test_memory_unavailable_skips_persistence_to_avoid_overwriting_unknown_state(
    client, monkeypatch
):
    _use_fallback_providers(monkeypatch)
    monkeypatch.setattr(
        main,
        "get_session_state",
        lambda _session_id, **_kwargs: _memory_state([], status="unavailable"),
    )
    saved = _capture_append(monkeypatch)
    _set_model_reply(monkeypatch, {
        "reply": "still answered",
        "provider_id": None,
        "provider_name": None,
    })

    res = client.post(
        "/ai/concierge",
        json={"message": "hello", "session_id": "unavailable-session"},
    )

    assert res.status_code == 200
    assert res.json()["reply"] == "still answered"
    assert saved == {}


def test_persistence_failure_still_returns_the_validated_reply(client, monkeypatch):
    _use_fallback_providers(monkeypatch)
    monkeypatch.setattr(
        main,
        "get_session_state",
        lambda _session_id, **_kwargs: _memory_state([], status="active"),
    )
    saved = _capture_append(monkeypatch, persisted=False)
    _set_model_reply(monkeypatch, {
        "reply": "answered without memory",
        "provider_id": None,
        "provider_name": None,
    })

    res = client.post(
        "/ai/concierge",
        json={"message": "hello", "session_id": "write-failure"},
    )

    assert res.status_code == 200
    assert res.json()["reply"] == "answered without memory"
    assert saved["user_content"] == "hello"


def test_stale_turn_does_not_break_the_response(client, monkeypatch):
    _use_fallback_providers(monkeypatch)
    monkeypatch.setattr(
        main,
        "get_session_state",
        lambda _session_id, **_kwargs: _memory_state([], status="active"),
    )
    _capture_append(monkeypatch, stale_turn=True)
    _set_model_reply(monkeypatch, {
        "reply": "still useful",
        "provider_id": None,
        "provider_name": None,
    })

    res = client.post(
        "/ai/concierge",
        json={"message": "hello", "session_id": "stale-session"},
    )

    assert res.status_code == 200
    assert res.json()["reply"] == "still useful"


def test_unexpected_memory_exception_does_not_replace_validated_reply(
    client, monkeypatch
):
    _use_fallback_providers(monkeypatch)
    monkeypatch.setattr(
        main,
        "get_session_state",
        lambda _session_id, **_kwargs: _memory_state([], status="active"),
    )

    def explode(*_args, **_kwargs):
        raise RuntimeError("memory bug")

    monkeypatch.setattr(main, "append_session_turn", explode)
    _set_model_reply(monkeypatch, {
        "reply": "validated reply survives",
        "provider_id": None,
        "provider_name": None,
    })

    res = client.post(
        "/ai/concierge",
        json={"message": "hello", "session_id": "exploding-memory"},
    )

    assert res.status_code == 200
    assert res.json()["reply"] == "validated reply survives"
