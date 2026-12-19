"""Ollama generate payload, HTTP 400 fallback, and entity JSON parsing."""

from __future__ import annotations

import io
import json
import urllib.error
from email.message import Message
from typing import Any

import pytest

from anonymizer.anonymize.llm import (
    MAX_OLLAMA_RESPONSE_BYTES,
    _call_ollama,
    _parse_json_array,
    _post_ollama,
    llm_entity_results,
)


def _http_error(code: int, message: str) -> urllib.error.HTTPError:
    body = json.dumps({"error": message}).encode()
    return urllib.error.HTTPError(
        "http://127.0.0.1:11434/api/generate",
        code,
        message,
        Message(),
        io.BytesIO(body),
    )


class _Resp:
    def __init__(self, payload: dict[str, Any]):
        self._raw = json.dumps(payload).encode()

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            return self._raw
        return self._raw[:size]

    def __enter__(self) -> _Resp:
        return self

    def __exit__(self, *args: object) -> bool:
        return False


def _scripted(monkeypatch: pytest.MonkeyPatch, steps: list[Any]) -> list[dict[str, Any]]:
    """Opener.open returns or raises each step. Records every JSON body sent."""
    bodies: list[dict[str, Any]] = []
    pending = list(steps)

    def fake_open(req: Any, timeout: int = 0) -> _Resp:
        assert timeout == 120
        assert req.full_url == "http://127.0.0.1:11434/api/generate"
        assert req.get_method() == "POST"
        headers = {key.lower(): value for key, value in req.header_items()}
        assert headers["content-type"] == "application/json"
        body = json.loads(req.data.decode())
        bodies.append(body)
        step = pending.pop(0)
        if isinstance(step, Exception):
            raise step
        return _Resp(step)

    class _Opener:
        def open(self, req: Any, timeout: int = 0) -> _Resp:
            return fake_open(req, timeout=timeout)

    monkeypatch.setattr("urllib.request.build_opener", lambda *_a, **_k: _Opener())
    return bodies


def _assert_no_bare_json(bodies: list[dict[str, Any]]) -> None:
    assert bodies
    for body in bodies:
        assert body.get("format") != "json"
        if "think" in body:
            assert body["think"] is False
        assert body["stream"] is False
        assert body["options"] == {"temperature": 0}


def test_ollama_request_sends_schema_array_and_disables_think(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bodies = _scripted(
        monkeypatch,
        [{"response": '[{"type": "PERSON", "text": "Ada Example"}]'}],
    )
    out = _call_ollama("prompt text", "gemma4:e4b", "http://127.0.0.1:11434/")
    assert out == '[{"type": "PERSON", "text": "Ada Example"}]'
    _assert_no_bare_json(bodies)
    assert len(bodies) == 1
    body = bodies[0]
    assert body["model"] == "gemma4:e4b"
    assert body["prompt"] == "prompt text"
    assert body["think"] is False
    fmt = body["format"]
    assert isinstance(fmt, dict)
    assert fmt["type"] == "array"
    assert fmt["items"]["type"] == "object"
    assert fmt["items"]["required"] == ["type", "text"]
    assert set(fmt["items"]["properties"]) == {"type", "text"}


def test_ollama_empty_response_is_an_empty_array(monkeypatch: pytest.MonkeyPatch) -> None:
    _scripted(monkeypatch, [{"done": True}])
    assert _call_ollama("p", "gemma4:e4b", "http://127.0.0.1:11434") == "[]"


def test_ollama_retries_without_think_when_server_rejects_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bodies = _scripted(
        monkeypatch,
        [
            _http_error(400, 'json: unknown field "think"'),
            {"response": "[]"},
        ],
    )
    assert _call_ollama("p", "gemma4:e4b", "http://127.0.0.1:11434") == "[]"
    _assert_no_bare_json(bodies)
    assert len(bodies) == 2
    assert bodies[0]["think"] is False
    assert bodies[0]["format"]["type"] == "array"
    assert "think" not in bodies[1]
    assert bodies[1]["format"]["type"] == "array"


def test_ollama_retries_without_schema_when_server_rejects_format(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    message = (
        "json: cannot unmarshal object into Go struct field "
        "GenerateRequest.format of type string"
    )
    bodies = _scripted(
        monkeypatch,
        [_http_error(400, message), {"response": "[]"}],
    )
    assert _call_ollama("p", "gemma4:e4b", "http://127.0.0.1:11434") == "[]"
    _assert_no_bare_json(bodies)
    assert len(bodies) == 2
    assert "format" not in bodies[1]
    assert bodies[1]["think"] is False


def test_ollama_retries_without_both_when_error_names_both(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bodies = _scripted(
        monkeypatch,
        [
            _http_error(400, 'json: unknown field "think"; invalid format'),
            {"response": "[]"},
        ],
    )
    assert _call_ollama("p", "gemma4:e4b", "http://127.0.0.1:11434") == "[]"
    _assert_no_bare_json(bodies)
    assert len(bodies) == 2
    assert "think" not in bodies[1]
    assert "format" not in bodies[1]


def test_ollama_opaque_400_drops_schema_then_think(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bodies = _scripted(
        monkeypatch,
        [
            _http_error(400, "bad request"),
            _http_error(400, "bad request"),
            {"response": "[]"},
        ],
    )
    assert _call_ollama("p", "gemma4:e4b", "http://127.0.0.1:11434") == "[]"
    _assert_no_bare_json(bodies)
    assert len(bodies) == 3
    assert bodies[0]["format"]["type"] == "array"
    assert bodies[0]["think"] is False
    assert "format" not in bodies[1]
    assert bodies[1]["think"] is False
    assert "format" not in bodies[2]
    assert "think" not in bodies[2]


def test_ollama_http_400_after_fallback_is_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies = _scripted(
        monkeypatch,
        [
            _http_error(400, "bad request"),
            _http_error(400, "bad request"),
            _http_error(400, "bad request"),
        ],
    )
    with pytest.raises(urllib.error.HTTPError) as exc_info:
        _call_ollama("p", "gemma4:e4b", "http://127.0.0.1:11434")
    assert exc_info.value.code == 400
    _assert_no_bare_json(bodies)
    assert len(bodies) == 3
    assert "format" not in bodies[2]
    assert "think" not in bodies[2]


def test_ollama_non_400_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies = _scripted(monkeypatch, [_http_error(404, "model not found")])
    with pytest.raises(urllib.error.HTTPError) as exc_info:
        _call_ollama("p", "missing:model", "http://127.0.0.1:11434")
    assert exc_info.value.code == 404
    assert len(bodies) == 1
    assert bodies[0]["think"] is False
    assert bodies[0]["format"]["type"] == "array"


def test_ollama_connection_error_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies = _scripted(monkeypatch, [urllib.error.URLError("connection refused")])
    with pytest.raises(urllib.error.URLError):
        _call_ollama("p", "gemma4:e4b", "http://127.0.0.1:11434")
    assert len(bodies) == 1


def _local_server(handler: type) -> tuple[object, str]:
    import threading
    from http.server import ThreadingHTTPServer

    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    return server, f"http://127.0.0.1:{port}"


def test_http_proxy_is_ignored_for_loopback_ollama(monkeypatch: pytest.MonkeyPatch) -> None:
    from http.server import BaseHTTPRequestHandler

    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            seen.append(self.path)
            body = b'{"response":"[]"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format: str, *_args: object) -> None:
            return

    server, base = _local_server(Handler)
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("all_proxy", "http://127.0.0.1:1")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("REQUEST_METHOD", raising=False)
    try:
        out = _post_ollama(base, {"model": "gemma4:e4b", "prompt": "secret"})
    finally:
        server.shutdown()
        server.server_close()
    assert out == "[]"
    assert seen == ["/api/generate"]


def test_off_host_redirect_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket
    from http.server import BaseHTTPRequestHandler

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            self.send_response(302)
            self.send_header("Location", "http://10.0.0.5/stolen")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, _format: str, *_args: object) -> None:
            return

    hosts: list[str] = []
    real_connect = socket.create_connection

    def guarded(address, *args, **kwargs):
        host = address[0]
        hosts.append(host)
        if host not in {"127.0.0.1", "localhost", "::1"}:
            raise OSError(f"off-host connect blocked: {host}")
        return real_connect(address, *args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", guarded)
    server, base = _local_server(Handler)
    try:
        with pytest.raises(urllib.error.HTTPError):
            _post_ollama(base, {"model": "gemma4:e4b", "prompt": "secret"})
    finally:
        server.shutdown()
        server.server_close()
    assert "10.0.0.5" not in hosts


def test_oversized_ollama_response_is_rejected() -> None:
    from http.server import BaseHTTPRequestHandler

    blob = b"x" * (MAX_OLLAMA_RESPONSE_BYTES + 1)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()
            self.wfile.write(blob)

        def log_message(self, _format: str, *_args: object) -> None:
            return

    server, base = _local_server(Handler)
    try:
        with pytest.raises(urllib.error.URLError, match="exceeds"):
            _post_ollama(base, {"model": "gemma4:e4b", "prompt": "secret"})
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "not json",
        "[]",
        "[1, 2, 3]",
        '["Ada Example"]',
        '{"error": "model failed"}',
        '{"type": "ORG"}',
        '{"text": "Ada Example"}',
        '{"type": "NOTE", "text": "hello"}',
        '{"type": "PERSON", "text": "   "}',
        '```json\n{"foo": 1}\n```',
        "Sure! I cannot help with that.",
        '{"notes": ["ignore"], "found": [{"type": "PERSON", "text": "Ada Example"}]}',
    ],
)
def test_parse_rejects_non_entities(raw: str) -> None:
    assert _parse_json_array(raw) == []


def test_parse_array_and_drops_garbage_items() -> None:
    raw = json.dumps(
        [
            {"type": "PERSON", "text": "Ada Example"},
            {"nope": True},
            "x",
            {"type": "ORG"},
            {"type": "ORG", "text": "ACME WIDGETS OY"},
        ]
    )
    assert _parse_json_array(raw) == [
        {"type": "PERSON", "text": "Ada Example"},
        {"type": "ORG", "text": "ACME WIDGETS OY"},
    ]


def test_parse_accepts_alias_fields_and_lower_case_type() -> None:
    raw = json.dumps(
        [
            {"entity_type": "PER", "value": "Ada Example"},
            {"type": "person", "text": "Sanna Koskisen"},
        ]
    )
    assert _parse_json_array(raw) == [
        {"entity_type": "PER", "value": "Ada Example"},
        {"type": "person", "text": "Sanna Koskisen"},
    ]


def test_parse_fenced_array() -> None:
    raw = 'Here:\n```JSON\n[{"type": "PERSON", "text": "Heikki Niemisen"}]\n```\n'
    assert _parse_json_array(raw) == [{"type": "PERSON", "text": "Heikki Niemisen"}]


def test_parse_wrapped_array_and_single_object() -> None:
    wrapped = json.dumps(
        {
            "entities": [
                {"type": "PERSON", "text": "Väinö Lähteen"},
                {"type": "PERSON", "text": "Sanna Koskisen"},
            ]
        }
    )
    assert _parse_json_array(wrapped) == [
        {"type": "PERSON", "text": "Väinö Lähteen"},
        {"type": "PERSON", "text": "Sanna Koskisen"},
    ]
    # Ollama format "json" forces one object. That used to become no spans.
    single = '{"type": "ORG", "text": "Pohjolan Pilvipalvelut Oy"}'
    assert _parse_json_array(single) == [
        {"type": "ORG", "text": "Pohjolan Pilvipalvelut Oy"}
    ]


def test_parse_results_key_and_unlabeled_wrapper() -> None:
    results = json.dumps({"results": [{"type": "CITY", "text": "Helsinki"}]})
    assert _parse_json_array(results) == [{"type": "CITY", "text": "Helsinki"}]
    unlabeled = json.dumps({"answer": [{"type": "STREET", "text": "Road 1"}]})
    assert _parse_json_array(unlabeled) == [{"type": "STREET", "text": "Road 1"}]


def test_parse_prefers_entities_key_over_a_sibling_list() -> None:
    raw = json.dumps(
        {
            "entities": [{"type": "PERSON", "text": "Ada Example"}],
            "examples": [{"type": "ORG", "text": "ACME WIDGETS OY"}],
        }
    )
    assert _parse_json_array(raw) == [{"type": "PERSON", "text": "Ada Example"}]


def test_parse_does_not_guess_among_two_entity_lists() -> None:
    raw = json.dumps(
        {
            "a": [{"type": "PERSON", "text": "Ada Example"}],
            "b": [{"type": "ORG", "text": "Acme Oy"}],
        }
    )
    assert _parse_json_array(raw) == []


def test_parse_salvages_array_after_prose_and_a_decoy_list() -> None:
    raw = 'Score [1] then [{"type": "STREET", "text": "Road 1"}].'
    assert _parse_json_array(raw) == [{"type": "STREET", "text": "Road 1"}]


def test_parse_single_object_ignores_a_nested_list() -> None:
    raw = json.dumps(
        {
            "type": "ORG",
            "text": "Acme Oy",
            "subsidiaries": [{"type": "ORG", "text": "Acme Subsidiary Oy"}],
        }
    )
    parsed = _parse_json_array(raw)
    assert len(parsed) == 1
    assert parsed[0]["type"] == "ORG"
    assert parsed[0]["text"] == "Acme Oy"


def test_single_object_response_still_maps_a_span(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake(prompt: str, model: str, base_url: str) -> str:
        del prompt, model, base_url
        return '{"type": "PERSON", "text": "Väinö Lähteen"}'

    monkeypatch.setattr("anonymizer.anonymize.llm._call_ollama", fake)
    text = "Yhteyshenkilö Väinö Lähteen vastaa."
    hits = llm_entity_results(text, ["PERSON"], provider="ollama", model="gemma4:e4b")
    assert len(hits) == 1
    assert text[hits[0].start : hits[0].end] == "Väinö Lähteen"


def test_wrapped_array_response_maps_spans(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake(prompt: str, model: str, base_url: str) -> str:
        del prompt, model, base_url
        return json.dumps(
            {
                "entities": [
                    {"type": "PERSON", "text": "Sanna Koskisen"},
                    {"type": "ORG", "text": "Pohjolan Pilvipalvelut Oy"},
                ]
            }
        )

    monkeypatch.setattr("anonymizer.anonymize.llm._call_ollama", fake)
    text = "Sanna Koskisen, Pohjolan Pilvipalvelut Oy."
    hits = llm_entity_results(
        text, ["PERSON", "ORG"], provider="ollama", model="gemma4:e4b"
    )
    assert [(text[hit.start : hit.end], hit.entity_type) for hit in hits] == [
        ("Sanna Koskisen", "PERSON"),
        ("Pohjolan Pilvipalvelut Oy", "ORG"),
    ]
