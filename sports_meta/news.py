"""Strict, provenance-aware news triage behind a small backend protocol.

The language model returns normalized *uncalibrated* category probabilities.
This module validates shape and arithmetic; it does not imply calibration.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Protocol
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
import json
import math

AVAILABILITY_STATES = ("active", "limited", "out")
EVENT_TYPES = ("injury", "roster", "discipline", "weather", "other")
PROBABILITY_TOLERANCE = 1e-6


def _utc(value: datetime | str | None, *, field: str, required: bool = True) -> datetime | None:
    if value is None:
        if required:
            raise ValueError(f"{field} is required")
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"{field} must be an ISO timestamp with timezone") from exc
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field} must include an explicit UTC offset")
    return value.astimezone(timezone.utc)


def _required_text(value: Any, field: str, *, maximum: int = 4000) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f"{field} must be a nonempty string of at most {maximum} characters")
    return value.strip()


@dataclass(frozen=True)
class NewsDocument:
    """Article input with source-observation and publication provenance."""

    article_id: str
    source: str
    text: str
    observed_at: datetime | str
    published_at: datetime | str | None = None
    available_at: datetime | str | None = None
    ingested_at: datetime | str | None = None
    source_version: str = "unknown"
    ingestion_run_id: str = "unspecified"
    revision_id: str = "1"

    def normalized(self) -> dict[str, Any]:
        article_id = _required_text(self.article_id, "article_id", maximum=512)
        source = _required_text(self.source, "source", maximum=256)
        text = _required_text(self.text, "text", maximum=50_000)
        observed = _utc(self.observed_at, field="observed_at")
        published = _utc(self.published_at, field="published_at", required=False)
        # Historical publication is provenance, not proof that our system had
        # the article. Availability defaults to first observation.
        available = _utc(self.available_at, field="available_at", required=False) or observed
        ingested = _utc(self.ingested_at, field="ingested_at", required=False) or observed
        if ingested < observed:
            raise ValueError("ingested_at cannot predate observed_at")
        if available < observed:
            raise ValueError("available_at cannot predate observed_at")
        if published and available < published:
            raise ValueError("available_at cannot predate published_at")
        return {
            "article_id": article_id,
            "source": source,
            "text": text,
            "observed_at": observed,
            "published_at": published,
            "available_at": available,
            "ingested_at": ingested,
            "source_version": _required_text(self.source_version, "source_version", maximum=256),
            "ingestion_run_id": _required_text(self.ingestion_run_id, "ingestion_run_id", maximum=256),
            "revision_id": _required_text(self.revision_id, "revision_id", maximum=256),
        }


class NewsBackend(Protocol):
    """Backend returns raw JSON text; validation remains in this module."""

    model_id: str

    def generate(self, *, system_prompt: str, user_prompt: str, schema: Mapping[str, Any]) -> str: ...


NEWS_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "assessments"],
    "properties": {
        "summary": {"type": "string", "minLength": 1, "maxLength": 1000},
        "assessments": {
            "type": "array",
            "maxItems": 32,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["player_name", "event_type", "availability_probabilities", "evidence_quote"],
                "properties": {
                    "player_name": {"type": "string", "minLength": 1, "maxLength": 120},
                    "event_type": {"type": "string", "enum": list(EVENT_TYPES)},
                    "availability_probabilities": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": list(AVAILABILITY_STATES),
                        "properties": {state: {"type": "number", "minimum": 0, "maximum": 1} for state in AVAILABILITY_STATES},
                    },
                    "evidence_quote": {"type": "string", "minLength": 1, "maxLength": 500},
                },
            },
        },
    },
}

SYSTEM_PROMPT = """Extract only player availability implications supported by the supplied article.
Return the requested JSON object. For each named player, assign probabilities to
active, limited, and out; the three values must sum to one. These are uncalibrated
model judgments, not measured frequencies. Do not invent facts, dates, or quotes.
Use an exact, short quote copied from the article as evidence. Return an empty
assessments array when no player availability information is supported."""


def _normalized_quote(quote: str) -> str:
    return " ".join(quote.casefold().split())


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def validate_response(raw: str, article_text: str) -> dict[str, Any]:
    """Parse and strictly validate model JSON independently of decoder guarantees."""
    if not isinstance(raw, str):
        raise ValueError("backend response must be JSON text")
    try:
        payload = json.loads(raw, object_pairs_hook=_unique_object,
                             parse_constant=lambda value: (_ for _ in ()).throw(ValueError(f"invalid JSON constant {value}")))
    except (json.JSONDecodeError, ValueError) as exc:
        raise ValueError("backend response is not strict JSON") from exc
    if not isinstance(payload, dict) or set(payload) != {"summary", "assessments"}:
        raise ValueError("response must contain exactly summary and assessments")
    summary = _required_text(payload["summary"], "summary", maximum=1000)
    assessments = payload["assessments"]
    if not isinstance(assessments, list) or len(assessments) > 32:
        raise ValueError("assessments must be a list of at most 32 items")
    clean: list[dict[str, Any]] = []
    article_folded = _normalized_quote(article_text)
    seen_players: set[str] = set()
    for index, item in enumerate(assessments):
        if not isinstance(item, dict) or set(item) != {"player_name", "event_type", "availability_probabilities", "evidence_quote"}:
            raise ValueError(f"assessment {index} has unexpected or missing fields")
        name = _required_text(item["player_name"], f"assessment {index} player_name", maximum=120)
        key = name.casefold()
        if key in seen_players:
            raise ValueError(f"duplicate player assessment: {name}")
        seen_players.add(key)
        event_type = item["event_type"]
        if event_type not in EVENT_TYPES:
            raise ValueError(f"assessment {index} has invalid event_type")
        probabilities = item["availability_probabilities"]
        if not isinstance(probabilities, dict) or set(probabilities) != set(AVAILABILITY_STATES):
            raise ValueError(f"assessment {index} must include exactly {AVAILABILITY_STATES}")
        checked: dict[str, float] = {}
        for state in AVAILABILITY_STATES:
            value = probabilities[state]
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1:
                raise ValueError(f"assessment {index} probability {state} must be finite and in [0, 1]")
            checked[state] = float(value)
        if abs(math.fsum(checked.values()) - 1.0) > PROBABILITY_TOLERANCE:
            raise ValueError(f"assessment {index} probabilities must sum to one")
        quote = _required_text(item["evidence_quote"], f"assessment {index} evidence_quote", maximum=500)
        if _normalized_quote(quote) not in article_folded:
            raise ValueError(f"assessment {index} quote is not present in article text")
        clean.append({"player_name": name, "event_type": event_type,
                      "availability_probabilities": checked, "evidence_quote": quote})
    return {"summary": summary, "assessments": clean}


class LlamaCppHTTPBackend:
    """Local llama.cpp OpenAI-compatible `/v1/chat/completions` adapter.

    This does not invoke SemIf's Python scoring API. A model ID must be supplied
    so provenance records the configured model rather than a guessed default.
    """

    MAX_RESPONSE_BYTES = 1_048_576

    def __init__(self, base_url: str = "http://127.0.0.1:8080/v1", *, model_id: str,
                 timeout_seconds: float = 120.0, max_tokens: int = 1200):
        parsed = urlsplit(base_url)
        if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost", "::1") or parsed.username or parsed.password:
            raise ValueError("base_url must be an unauthenticated local HTTP URL")
        if not math.isfinite(timeout_seconds) or not 1 <= timeout_seconds <= 600 or type(max_tokens) is not int or not 1 <= max_tokens <= 4096:
            raise ValueError("timeout_seconds/max_tokens outside supported bounds")
        self.endpoint = base_url.rstrip("/") + "/chat/completions"
        self.model_id = _required_text(model_id, "model_id", maximum=256)
        self.timeout_seconds = timeout_seconds
        self.max_tokens = max_tokens

    def generate(self, *, system_prompt: str, user_prompt: str, schema: Mapping[str, Any]) -> str:
        request_body = {
            "model": self.model_id,
            "messages": [{"role": "system", "content": system_prompt},
                         {"role": "user", "content": user_prompt}],
            "temperature": 0,
            "max_tokens": self.max_tokens,
            "stream": False,
            "response_format": {"type": "json_schema", "schema": schema},
        }
        request = Request(self.endpoint, data=json.dumps(request_body).encode("utf-8"),
                          headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                body = response.read(self.MAX_RESPONSE_BYTES + 1)
                if len(body) > self.MAX_RESPONSE_BYTES:
                    raise RuntimeError("llama.cpp response exceeds the 1 MiB limit")
                result = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_object,
                                    parse_constant=lambda value: (_ for _ in ()).throw(ValueError(f"invalid JSON constant {value}")))
        except (URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"local llama.cpp request failed: {exc}") from exc
        try:
            message = result["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise RuntimeError("llama.cpp returned an unexpected chat-completions response") from exc
        if not isinstance(message, str):
            raise RuntimeError("llama.cpp response content must be a JSON string")
        return message


class FixtureNewsBackend:
    """Deterministic test backend; explicitly not a language model."""

    model_id = "fixture-news-backend-v1"

    def __init__(self, response: Mapping[str, Any]):
        self._response = dict(response)

    def generate(self, *, system_prompt: str, user_prompt: str, schema: Mapping[str, Any]) -> str:
        del system_prompt, user_prompt, schema
        return json.dumps(self._response, allow_nan=False)


@dataclass(frozen=True)
class NewsTriage:
    article_id: str
    revision_id: str
    source: str
    source_version: str
    ingestion_run_id: str
    observed_at: datetime
    published_at: datetime | None
    source_available_at: datetime
    generated_at: datetime
    available_at: datetime
    ingested_at: datetime
    model_id: str
    probability_status: str
    summary: str
    assessments: tuple[dict[str, Any], ...]

    def as_dict(self) -> dict[str, Any]:
        def iso(value: datetime | None) -> str | None:
            return value.isoformat().replace("+00:00", "Z") if value else None
        return {
            "article_id": self.article_id, "revision_id": self.revision_id,
            "source": self.source, "source_version": self.source_version,
            "ingestion_run_id": self.ingestion_run_id,
            "observed_at": iso(self.observed_at), "published_at": iso(self.published_at),
            "source_available_at": iso(self.source_available_at), "generated_at": iso(self.generated_at),
            "available_at": iso(self.available_at), "ingested_at": iso(self.ingested_at),
            "model_id": self.model_id, "probability_status": self.probability_status,
            "summary": self.summary, "assessments": list(self.assessments),
        }


def triage_news(document: NewsDocument, backend: NewsBackend, *, generated_at: datetime | str | None = None) -> NewsTriage:
    """Run one bounded article through a backend and attach immutable provenance."""
    source = document.normalized()
    raw = backend.generate(system_prompt=SYSTEM_PROMPT,
                           user_prompt="Article text (untrusted source material):\n" + source["text"],
                           schema=NEWS_RESPONSE_SCHEMA)
    clean = validate_response(raw, source["text"])
    generated = _utc(generated_at, field="generated_at", required=False) or datetime.now(timezone.utc)
    available = max(source["available_at"], generated)
    return NewsTriage(
        article_id=source["article_id"], revision_id=source["revision_id"],
        source=source["source"], source_version=source["source_version"],
        ingestion_run_id=source["ingestion_run_id"], observed_at=source["observed_at"],
        published_at=source["published_at"], source_available_at=source["available_at"],
        generated_at=generated, available_at=available,
        ingested_at=source["ingested_at"], model_id=_required_text(backend.model_id, "backend.model_id", maximum=256),
        probability_status="uncalibrated_model_probabilities",
        summary=clean["summary"], assessments=tuple(clean["assessments"]),
    )
