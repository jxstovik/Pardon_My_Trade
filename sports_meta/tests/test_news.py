import json
from datetime import datetime, timezone

import pytest

from sports_meta import news


ARTICLE = "Practice report: Jordan Example was limited on Wednesday with a hamstring injury."
GOOD = {
    "summary": "Jordan Example was limited in Wednesday practice.",
    "assessments": [{
        "player_name": "Jordan Example",
        "event_type": "injury",
        "availability_probabilities": {"active": 0.2, "limited": 0.7, "out": 0.1},
        "evidence_quote": "Jordan Example was limited on Wednesday",
    }],
}


def document(**kwargs):
    base = dict(article_id="article-1", source="fixture", text=ARTICLE,
                observed_at="2026-11-17T12:00:00Z", published_at="2026-11-17T11:00:00Z",
                source_version="fixture-v1", ingestion_run_id="test-run")
    base.update(kwargs)
    return news.NewsDocument(**base)


def test_fixture_backend_yields_provenance_and_uncalibrated_status():
    result = news.triage_news(document(), news.FixtureNewsBackend(GOOD),
                              generated_at="2026-11-17T12:05:00Z").as_dict()
    assert result["source_available_at"] == "2026-11-17T12:00:00Z"
    assert result["generated_at"] == result["available_at"] == "2026-11-17T12:05:00Z"
    assert result["ingested_at"] == "2026-11-17T12:00:00Z"
    assert result["published_at"] == "2026-11-17T11:00:00Z"
    assert result["model_id"] == "fixture-news-backend-v1"
    assert result["probability_status"] == "uncalibrated_model_probabilities"
    assert result["assessments"][0]["availability_probabilities"]["limited"] == 0.7


def test_empty_assessments_valid_for_non_player_item():
    output = {"summary": "No player availability detail.", "assessments": []}
    result = news.triage_news(document(), news.FixtureNewsBackend(output))
    assert result.assessments == ()


@pytest.mark.parametrize("probabilities", [
    {"active": 0.2, "limited": 0.2, "out": 0.2},
    {"active": -0.1, "limited": 1.0, "out": 0.1},
    {"active": 0.5, "limited": float("nan"), "out": 0.5},
    {"active": True, "limited": 0, "out": 0},
    {"active": 0.5, "limited": 0.5},
])
def test_bad_probability_vector_rejected(probabilities):
    payload = json.loads(json.dumps(GOOD))
    payload["assessments"][0]["availability_probabilities"] = probabilities
    with pytest.raises((ValueError, TypeError)):
        news.validate_response(json.dumps(payload, allow_nan=True), ARTICLE)


def test_extra_keys_invalid_event_and_nonverbatim_evidence_rejected():
    payload = json.loads(json.dumps(GOOD))
    payload["unexpected"] = "ignored by nothing"
    with pytest.raises(ValueError, match="exactly"):
        news.validate_response(json.dumps(payload), ARTICLE)
    payload = json.loads(json.dumps(GOOD))
    payload["assessments"][0]["event_type"] = "trade"
    with pytest.raises(ValueError, match="event_type"):
        news.validate_response(json.dumps(payload), ARTICLE)
    payload = json.loads(json.dumps(GOOD))
    payload["assessments"][0]["evidence_quote"] = "He will definitely play"
    with pytest.raises(ValueError, match="not present"):
        news.validate_response(json.dumps(payload), ARTICLE)


def test_strict_json_rejects_nan_and_trailing_text():
    with pytest.raises(ValueError, match="strict JSON"):
        news.validate_response('{"summary":"x","assessments":[]} trailing', ARTICLE)
    with pytest.raises(ValueError, match="strict JSON"):
        news.validate_response('{"summary":"x","assessments":[],"x":NaN}', ARTICLE)
    with pytest.raises(ValueError, match="strict JSON"):
        news.validate_response('{"summary":"first","summary":"second","assessments":[]}', ARTICLE)


@pytest.mark.parametrize("kwargs, message", [
    ({"observed_at": "2026-11-17T12:00:00"}, "explicit UTC offset"),
    ({"available_at": "2026-11-17T11:59:00Z"}, "cannot predate observed"),
    ({"available_at": "2026-11-17T10:59:00Z"}, "cannot predate observed"),
    ({"ingested_at": "2026-11-17T11:59:00Z"}, "ingested_at cannot predate observed"),
])
def test_observation_availability_time_validation(kwargs, message):
    with pytest.raises(ValueError, match=message):
        document(**kwargs).normalized()


def test_probability_sum_tolerance_and_duplicate_players():
    payload = json.loads(json.dumps(GOOD))
    payload["assessments"][0]["availability_probabilities"] = {
        "active": 0.2, "limited": 0.7000002, "out": 0.0999998}
    assert len(news.validate_response(json.dumps(payload), ARTICLE)["assessments"]) == 1
    payload["assessments"].append(payload["assessments"][0])
    with pytest.raises(ValueError, match="duplicate"):
        news.validate_response(json.dumps(payload), ARTICLE)


def test_local_backend_enforces_loopback_and_uses_llamacpp_chat_schema(monkeypatch):
    with pytest.raises(ValueError, match="local HTTP"):
        news.LlamaCppHTTPBackend("https://example.invalid/v1", model_id="qwen")
    captured = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self, size):
            assert size == news.LlamaCppHTTPBackend.MAX_RESPONSE_BYTES + 1
            return json.dumps({"choices": [{"message": {"content": json.dumps(GOOD)}}]}).encode()

    def fake_urlopen(request, timeout):
        captured["request"] = request
        captured["timeout"] = timeout
        return Response()

    monkeypatch.setattr(news, "urlopen", fake_urlopen)
    backend = news.LlamaCppHTTPBackend(model_id="bartowski/Qwen_Qwen3.5-4B-GGUF:Q4_K_M")
    response = backend.generate(system_prompt="system", user_prompt="article", schema=news.NEWS_RESPONSE_SCHEMA)
    assert json.loads(response) == GOOD
    body = json.loads(captured["request"].data)
    assert captured["request"].full_url == "http://127.0.0.1:8080/v1/chat/completions"
    assert body["response_format"] == {"type": "json_schema", "schema": news.NEWS_RESPONSE_SCHEMA}
    assert body["temperature"] == 0
    assert captured["timeout"] == 120


def test_local_backend_rejects_oversized_http_response(monkeypatch):
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self, size):
            assert size == news.LlamaCppHTTPBackend.MAX_RESPONSE_BYTES + 1
            return b" " * size

    monkeypatch.setattr(news, "urlopen", lambda *args, **kwargs: Response())
    backend = news.LlamaCppHTTPBackend(model_id="fixture")
    with pytest.raises(RuntimeError, match="1 MiB"):
        backend.generate(system_prompt="s", user_prompt="u", schema=news.NEWS_RESPONSE_SCHEMA)


def test_all_times_normalized_to_utc_and_explicit_availability_can_be_later():
    normalized = document(
        observed_at="2026-11-17T07:00:00-05:00",
        published_at="2026-11-17T10:00:00Z",
        available_at="2026-11-17T12:30:00Z",
        ingested_at="2026-11-17T12:31:00Z",
    ).normalized()
    assert normalized["observed_at"] == datetime(2026, 11, 17, 12, tzinfo=timezone.utc)
    assert normalized["available_at"] == datetime(2026, 11, 17, 12, 30, tzinfo=timezone.utc)


def test_derived_availability_cannot_predate_triage_generation():
    triage = news.triage_news(document(), news.FixtureNewsBackend(GOOD),
                              generated_at="2026-11-17T12:07:00Z")
    assert triage.available_at == datetime(2026, 11, 17, 12, 7, tzinfo=timezone.utc)
    assert triage.available_at >= triage.source_available_at
