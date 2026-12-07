import json
import re
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from infinite_bookshelf.server import app as app_module
from infinite_bookshelf.server import security
from infinite_bookshelf.server.app import create_app
from infinite_bookshelf.server.config import Settings

SECRET = "sk-test-SECRET-key-1234567890"
OUTLINE = {"Chapter 1": "Basics", "Chapter 2": {"Intro": "Why", "Deep dive": "How"}}


class FakeClient:
    """Mimics the OpenAI client: JSON outline, a title, streamed sections, a model list."""

    def __init__(self, api_key="", base_url=None, fail_with=None):
        self.api_key, self.base_url, self.fail_with = api_key, base_url, fail_with
        self.requests = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
        self.models = SimpleNamespace(list=lambda: [SimpleNamespace(id="model-b"), SimpleNamespace(id="model-a")])

    def create(self, **kwargs):
        self.requests.append(kwargs)
        if self.fail_with:
            raise self.fail_with
        system = kwargs["messages"][0]["content"]
        if kwargs.get("stream"):
            words = ["Hello ", "from ", "the ", "section."]
            chunks = [
                SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=w))], usage=None) for w in words
            ]
            usage = SimpleNamespace(prompt_tokens=10, completion_tokens=4)
            return iter(chunks + [SimpleNamespace(choices=[], usage=usage)])
        content = json.dumps(OUTLINE) if "valid JSON" in system else "A Great Title"
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
            usage=SimpleNamespace(prompt_tokens=5, completion_tokens=7),
        )


@pytest.fixture
def clients(monkeypatch):
    made = []

    def factory(api_key, base_url=None, requires_key=True, follow_redirects=True):
        client = FakeClient(api_key, base_url)
        client.follow_redirects = follow_redirects
        made.append(client)
        return client

    monkeypatch.setattr(app_module, "create_llm_client", factory)
    return made


def make_client(**settings) -> TestClient:
    # Ignore any local api/.env so tests see the secure defaults
    return TestClient(create_app(Settings(_env_file=None, **settings)))


def sse(response):
    """Parses an SSE body into [(event, data)]."""
    events = []
    for block in response.text.replace("\r\n", "\n").split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line and not line.startswith(":"))
        if "event" in lines:
            events.append((lines["event"], json.loads(lines.get("data", "{}"))))
    return events


def choice(model="m", preset="openai", **extra):
    return {"provider": {"preset": preset, "api_key": SECRET, **extra}, "model": model}


OPTIONS = {"topic": "Testing software", "section_length": "short"}


# --- Config ------------------------------------------------------------------------------------


def test_config_hides_local_providers_on_public_servers():
    ids = [p["id"] for p in make_client().get("/api/config").json()["providers"]]
    assert "openai" in ids and "ollama" not in ids


def test_config_offers_local_providers_when_private_endpoints_allowed():
    config = make_client(allow_private_endpoints=True).get("/api/config").json()
    assert "ollama" in [p["id"] for p in config["providers"]]
    assert config["section_lengths"] == {"short": 500, "medium": 1000, "long": 2000}


# --- Models ------------------------------------------------------------------------------------


def test_models_lists_sorted_ids(clients):
    response = make_client().post("/api/models", json={"provider": {"preset": "openai", "api_key": SECRET}})
    assert response.json() == {"models": ["model-a", "model-b"]}
    assert clients[0].api_key == SECRET


def test_unknown_preset_is_a_clear_error(clients):
    response = make_client().post("/api/models", json={"provider": {"preset": "nope"}})
    assert response.status_code == 400
    assert "Unknown provider" in response.json()["error"]["message"]


# --- Outline -----------------------------------------------------------------------------------


def test_outline_streams_stages_outline_and_title(clients):
    response = make_client().post(
        "/api/outline", json={"outline_model": choice(), "title_model": choice(), "options": OPTIONS}
    )
    events = sse(response)
    names = [name for name, _ in events]
    assert names == ["stage", "outline", "stage", "title", "stats", "done"]
    assert dict(events)["outline"]["structure"] == OUTLINE
    assert dict(events)["title"]["title"] == "A Great Title"


# --- Sections ----------------------------------------------------------------------------------


def section_body(**overrides):
    body = {
        "model": choice(),
        "options": OPTIONS,
        "book": {
            "title": "Book",
            "structure": OUTLINE,
            "written": [{"path": ["Chapter 1"], "text": "First chapter text."}],
        },
        "path": ["Chapter 2", "Intro"],
    }
    body.update(overrides)
    return body


def test_section_streams_deltas_with_book_context(clients):
    events = sse(make_client().post("/api/sections/stream", json=section_body()))
    names = [name for name, _ in events]
    assert names[0] == "start" and names[-1] == "done" and "stats" in names
    assert "".join(data["text"] for name, data in events if name == "delta") == "Hello from the section."

    sent = clients[0].requests[0]
    user_message = sent["messages"][1]["content"]
    assert "<-- THIS SECTION" in user_message
    assert "First chapter text." in user_message  # Earlier section used as context
    assert "about 500 words" in sent["messages"][0]["content"]
    assert "max_tokens" not in sent and "max_completion_tokens" not in sent


@pytest.mark.parametrize("finish_reason", ["stop", "length"])
def test_medium_section_streams_past_old_token_cap(monkeypatch, finish_reason):
    text = "Word " * 6500 + "end."

    class LongSectionClient(FakeClient):
        def create(self, **kwargs):
            self.requests.append(kwargs)
            choice = SimpleNamespace(delta=SimpleNamespace(content=text), finish_reason=finish_reason)
            usage = SimpleNamespace(prompt_tokens=10, completion_tokens=6502)
            return iter([SimpleNamespace(choices=[choice], usage=None), SimpleNamespace(choices=[], usage=usage)])

    client = LongSectionClient()
    monkeypatch.setattr(app_module, "create_llm_client", lambda *a, **k: client)
    body = section_body(model=choice("o4-mini"), options={**OPTIONS, "section_length": "medium"})
    events = sse(make_client().post("/api/sections/stream", json=body))

    sent = client.requests[0]
    assert "about 1000 words" in sent["messages"][0]["content"]
    assert "max_tokens" not in sent and "max_completion_tokens" not in sent
    assert "".join(data["text"] for name, data in events if name == "delta") == text
    if finish_reason == "stop":
        assert events[-1][0] == "done"
    else:
        assert events[-1][0] == "error"
        assert events[-1][1]["code"] == "output_limit"


def test_section_summary_is_sent_as_its_own_event_and_used_as_context(monkeypatch):
    class SummarizingClient(FakeClient):
        def create(self, **kwargs):
            self.requests.append(kwargs)
            words = ["The section.\n\n<section_", "summary>What it ", "covered.</section_summary>"]
            chunks = [
                SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=w))], usage=None) for w in words
            ]
            return iter(chunks)

    client = SummarizingClient()
    monkeypatch.setattr(app_module, "create_llm_client", lambda *a, **k: client)
    body = section_body(path=["Chapter 2", "Deep dive"])
    body["book"]["written"] = [
        {"path": ["Chapter 1"], "text": "First chapter text.", "summary": "Chapter one's gist."},
        {"path": ["Chapter 2", "Intro"], "text": "Intro text."},
    ]
    events = sse(make_client().post("/api/sections/stream", json=body))

    assert "".join(data["text"] for name, data in events if name == "delta") == "The section.\n\n"
    assert ("summary", {"text": "What it covered."}) in events
    assert [name for name, _ in events][-2:] == ["stats", "done"]
    sent = client.requests[0]["messages"]
    assert "<section_summary>" in sent[0]["content"]  # Asked for
    assert "- Chapter 1: Chapter one's gist." in sent[1]["content"]  # And used


def test_section_rewrite_sends_note_and_previous_text(clients):
    body = section_body(revision={"note": "Add an example", "previous": "Old version"})
    sse(make_client().post("/api/sections/stream", json=body))
    sent = clients[0].requests[0]
    assert "max_tokens" not in sent and "max_completion_tokens" not in sent
    user_message = sent["messages"][1]["content"]
    assert "Requested changes: Add an example" in user_message and "Old version" in user_message


def test_section_without_text_is_an_error_event(monkeypatch):
    # A reasoning model can spend its whole budget thinking and stream no text at all
    class SilentClient(FakeClient):
        def create(self, **kwargs):
            usage = SimpleNamespace(prompt_tokens=10, completion_tokens=6000)
            empty = SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=None))], usage=None)
            return iter([empty, SimpleNamespace(choices=[], usage=usage)])

    monkeypatch.setattr(app_module, "create_llm_client", lambda *a, **k: SilentClient())
    events = sse(make_client().post("/api/sections/stream", json=section_body()))
    names = [name for name, _ in events]
    assert names == ["start", "error"]  # Never "done", so the browser doesn't save an empty section
    assert events[-1][1]["code"] == "empty_response"


def test_section_for_a_heading_is_an_error_event(clients):
    events = sse(make_client().post("/api/sections/stream", json=section_body(path=["Chapter 2"])))
    assert events[-1][0] == "error" and "No section" in events[-1][1]["message"]


def test_health_answers_while_streams_wait_on_slow_models(monkeypatch):
    # Streams wait on the model in their own threads, so they can't use up the threads other requests need
    import threading

    from anyio import to_thread

    from infinite_bookshelf.server import streaming

    release = threading.Event()

    class SlowClient(FakeClient):
        def create(self, **kwargs):
            def chunks():
                release.wait(10)
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="Text."))], usage=None)

            return chunks()

    monkeypatch.setattr(app_module, "create_llm_client", lambda *a, **k: SlowClient())
    with make_client() as client:
        default_threads = client.portal.call(lambda: to_thread.current_default_thread_limiter().total_tokens)
        streams = default_threads + 5
        monkeypatch.setattr(streaming, "STREAM_THREADS", streams + 5)
        workers = [
            threading.Thread(target=client.post, args=("/api/sections/stream",), kwargs={"json": section_body()})
            for _ in range(streams)
        ]
        for w in workers:
            w.start()
        try:
            # Wait until every stream is waiting on its model
            for _ in range(200):
                busy = client.portal.call(lambda: streaming.stream_limiter().borrowed_tokens)
                if busy >= streams:
                    break
                threading.Event().wait(0.05)
            assert busy >= streams
            assert client.portal.call(lambda: to_thread.current_default_thread_limiter().borrowed_tokens) == 0
            assert client.get("/api/health").json()["status"] == "ok"
            assert client.post("/api/export/pdf", json={"title": "T", "markdown": "# Hi"}).status_code == 200
        finally:
            release.set()
            for w in workers:
                w.join(15)


# --- Keys never leak ---------------------------------------------------------------------------


def test_provider_errors_are_scrubbed_of_the_key(monkeypatch):
    def failing(api_key, base_url=None, requires_key=True, **options):
        return FakeClient(fail_with=RuntimeError(f"401 Incorrect API key provided: {api_key}"))

    monkeypatch.setattr(app_module, "create_llm_client", failing)
    events = sse(make_client().post("/api/sections/stream", json=section_body()))
    name, payload = events[-1]
    assert name == "error" and payload["code"] == "auth"
    assert SECRET not in json.dumps(payload) and "[redacted]" in payload["message"]


@pytest.mark.parametrize(
    ("preset", "start", "port"), [("ollama", "ollama serve", 11434), ("lmstudio", "start its server", 1234)]
)
def test_a_local_model_server_that_isnt_running_gets_a_clear_hint(monkeypatch, preset, start, port):
    import httpx2 as httpx
    import openai

    down = openai.APIConnectionError(request=httpx.Request("POST", "http://localhost/v1/chat/completions"))
    monkeypatch.setattr(app_module, "create_llm_client", lambda *a, **k: FakeClient(fail_with=down))
    body = section_body(model={"provider": {"preset": preset}, "model": "qwen3"})
    _, error = sse(make_client(allow_private_endpoints=True).post("/api/sections/stream", json=body))[-1]

    assert error["code"] == "connection"
    assert error["title"].endswith("isn't answering")
    assert start in error["hint"]
    assert f"http://host.docker.internal:{port}/v1" in error["hint"]


def test_other_providers_keep_the_usual_connection_hint(monkeypatch):
    import httpx2 as httpx
    import openai

    down = openai.APIConnectionError(request=httpx.Request("POST", "https://api.openai.com/v1/chat/completions"))
    monkeypatch.setattr(app_module, "create_llm_client", lambda *a, **k: FakeClient(fail_with=down))
    _, error = sse(make_client().post("/api/sections/stream", json=section_body()))[-1]
    assert error["title"] == "Couldn't reach the provider" and "docker" not in error["hint"]


def test_validation_errors_never_echo_the_request():
    body = section_body()
    del body["model"]["model"]  # Invalid: the error would normally include the input (with the key)
    response = make_client().post("/api/sections/stream", json=body)
    assert response.status_code == 422
    assert SECRET not in response.text


# --- Endpoint rules (SSRF) ---------------------------------------------------------------------


@pytest.fixture
def public_dns(monkeypatch):
    monkeypatch.setattr(
        security.socket, "getaddrinfo", lambda host, *a, **k: [(None, None, None, "", ("93.184.216.34", 443))]
    )


@pytest.mark.parametrize(
    "url, reason",
    [
        ("http://localhost:11434/v1", "https://"),
        ("https://127.0.0.1/v1", "Private and local"),
        ("https://10.0.0.5/v1", "Private and local"),
        ("https://[::1]/v1", "Private and local"),
        ("https://169.254.169.254/latest", "Private and local"),
        ("ftp://example.com", "look like"),
        ("https://user:pass@example.com/v1", "credentials"),
    ],
)
def test_private_and_malformed_endpoints_are_refused(clients, url, reason):
    response = make_client().post("/api/models", json={"provider": {"base_url": url}})
    assert response.status_code == 400
    assert reason in response.json()["error"]["message"]
    assert clients == []  # No request was made


def test_public_https_endpoints_are_allowed(clients, public_dns):
    response = make_client().post("/api/models", json={"provider": {"base_url": "https://llm.example.com/v1"}})
    assert response.status_code == 200
    assert clients[0].base_url == "https://llm.example.com/v1"


def test_self_hosters_can_reach_local_servers(clients):
    client = make_client(allow_private_endpoints=True)
    assert client.post("/api/models", json={"provider": {"base_url": "http://localhost:1234/v1"}}).status_code == 200
    ollama = client.post(
        "/api/models", json={"provider": {"preset": "ollama", "base_url": "http://192.168.1.20:11434/v1"}}
    )
    assert ollama.status_code == 200 and clients[-1].base_url == "http://192.168.1.20:11434/v1"


def test_custom_endpoints_dont_follow_redirects_on_public_servers(clients, public_dns):
    # Only the base URL is checked, so a redirect could lead to a private address
    make_client().post("/api/models", json={"provider": {"base_url": "https://llm.example.com/v1"}})
    make_client().post("/api/models", json={"provider": {"preset": "openai", "api_key": SECRET}})
    make_client(allow_private_endpoints=True).post(
        "/api/models", json={"provider": {"base_url": "https://llm.example.com/v1"}}
    )
    assert [c.follow_redirects for c in clients] == [False, True, True]


def test_local_preset_is_blocked_on_public_servers(clients):
    response = make_client().post("/api/models", json={"provider": {"preset": "ollama"}})
    assert response.status_code == 400


def test_local_preset_cant_reach_other_addresses_on_public_servers(clients, public_dns):
    # Its base URL must not become a way round IB_ALLOW_CUSTOM_ENDPOINTS=false
    response = make_client(allow_custom_endpoints=False).post(
        "/api/models", json={"provider": {"preset": "ollama", "base_url": "https://llm.example.com/v1"}}
    )
    assert response.status_code == 400 and response.json()["error"]["code"] == "endpoint_not_allowed"
    assert clients == []


def test_custom_endpoints_can_be_disabled(clients, public_dns):
    response = make_client(allow_custom_endpoints=False).post(
        "/api/models", json={"provider": {"base_url": "https://llm.example.com/v1"}}
    )
    assert "only allows the built-in providers" in response.json()["error"]["message"]


# --- Limits & headers --------------------------------------------------------------------------


def test_rate_limit(clients):
    client = make_client(rate_limit_per_minute=2)
    statuses = [
        client.post("/api/models", json={"provider": {"preset": "openai", "api_key": "k"}}).status_code
        for _ in range(3)
    ]
    assert statuses == [200, 200, 429]
    assert client.get("/api/health").status_code == 200  # Only generation endpoints are limited


def test_oversized_requests_are_refused(clients):
    response = make_client(max_request_bytes=1000).post("/api/export/pdf", json={"title": "T", "markdown": "x" * 5000})
    assert response.status_code == 413


def test_security_headers_are_set():
    headers = make_client().get("/api/health").headers
    assert "script-src 'self'" in headers["content-security-policy"]
    assert headers["x-content-type-options"] == "nosniff"


# --- PDF ---------------------------------------------------------------------------------------


def test_pdf_export(clients):
    response = make_client().post("/api/export/pdf", json={"title": "T", "markdown": "# Title\n\nSome **text**."})
    assert response.status_code == 200
    assert response.content.startswith(b"%PDF-")


# --- Serving the web app -----------------------------------------------------------------------


def test_serves_the_web_app_with_client_side_routing(tmp_path):
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text("<html>app</html>")
    (tmp_path / "assets" / "app.js").write_text("console.log(1)")
    (tmp_path.parent / "secret.txt").write_text("nope")
    client = make_client(web_dist=tmp_path)

    assert client.get("/").text == "<html>app</html>"
    assert client.get("/books/123").text == "<html>app</html>"  # Client-side route
    assert client.get("/assets/app.js").text == "console.log(1)"
    assert "nope" not in client.get("/..%2Fsecret.txt").text
    assert client.get("/api/missing").status_code == 404
    assert "Swagger" not in client.get("/").text
    assert "swagger-ui" in client.get("/api/docs").text  # Docs still win over the app's catch-all
    assert client.get("/api").json()["name"] == "Infinite Bookshelf API"  # /api still describes the API


PREVIEW_PAGE = """<head>
<link rel="canonical" href="/" />
<meta property="og:url" content="/" />
<meta property="og:image" content="/og-image.png" />
<meta name="twitter:image" content="/og-image.png" />
<link rel="icon" href="/icon.svg" />
</head>"""


def test_link_previews_get_absolute_urls_on_the_address_requested(tmp_path):
    (tmp_path / "index.html").write_text(PREVIEW_PAGE)
    client = make_client(web_dist=tmp_path)
    for path in ("/", "/books/123", "/index.html"):
        page = client.get(path, headers={"host": "books.example.com"}).text
        assert 'property="og:image" content="http://books.example.com/og-image.png"' in page
        assert 'name="twitter:image" content="http://books.example.com/og-image.png"' in page
        assert 'property="og:url" content="http://books.example.com/"' in page
        assert 'rel="canonical" href="http://books.example.com/"' in page
        assert 'rel="icon" href="/icon.svg"' in page  # Other links stay relative


def test_link_previews_follow_https_from_a_trusted_proxy(tmp_path):
    (tmp_path / "index.html").write_text(PREVIEW_PAGE)
    client = make_client(web_dist=tmp_path, trusted_proxies="testclient")
    page = client.get("/", headers={"host": "books.example.com", "x-forwarded-proto": "https"}).text
    assert 'content="https://books.example.com/og-image.png"' in page


def test_link_previews_never_take_markup_from_the_host_header(tmp_path):
    (tmp_path / "index.html").write_text(PREVIEW_PAGE)
    page = make_client(web_dist=tmp_path).get("/", headers={"host": 'evil"><script>x</script>'}).text
    assert "<script>" not in page


def test_root_and_api_describe_the_service_when_no_web_app_is_bundled():
    client = make_client()
    info = client.get("/api").json()
    assert info == client.get("/").json()
    assert info["name"] == "Infinite Bookshelf API"
    assert info["docs"] == "/api/docs"
    assert info["health"] == "/api/health"


# --- API docs ----------------------------------------------------------------------------------


def test_docs_are_served_locally_under_the_strict_csp():
    client = make_client()
    page = client.get("/api/docs")
    assert page.status_code == 200
    assert "script-src 'self'" in page.headers["content-security-policy"]
    assert "<script>" not in page.text  # No inline scripts
    # Scripts, styles, and fonts all come from this server, never a CDN
    for url in re.findall(r'<(?:script|link)[^>]+(?:src|href)="([^"]+)"', page.text):
        assert url.startswith("/api/docs/"), url
    for asset in (
        "vendor/swagger-ui-bundle.js",
        "vendor/swagger-ui.css",
        "static/docs.js",
        "static/docs.css",
        "static/fonts/geist-latin-wght-normal.woff2",
    ):
        assert client.get(f"/api/docs/{asset}").status_code == 200


def test_openapi_documents_the_event_streams():
    schema = make_client().get("/api/openapi.json").json()
    stream = schema["paths"]["/api/sections/stream"]["post"]
    assert "text/event-stream" in stream["responses"]["200"]["content"]
    assert {t["name"] for t in schema["tags"]} == {"Service", "Providers", "Generation", "Export"}


def test_docs_can_be_disabled():
    client = make_client(docs_enabled=False)
    assert client.get("/api/docs").status_code == 404
    assert client.get("/api/openapi.json").status_code == 404
    assert client.get("/").json()["docs"] is None
    assert client.get("/api").json()["openapi"] is None


def test_docs_examples_are_valid_requests():
    from infinite_bookshelf.server import openapi, schemas

    for examples, model in [
        (openapi.MODELS_EXAMPLES, schemas.ModelsRequest),
        (openapi.OUTLINE_EXAMPLES, schemas.OutlineRequest),
        (openapi.SECTION_EXAMPLES, schemas.SectionRequest),
        (openapi.PDF_EXAMPLES, schemas.PdfRequest),
    ]:
        for example in examples.values():
            model.model_validate(example["value"])


def test_docs_link_to_the_web_app_only_when_it_is_bundled(tmp_path):
    assert "Open app" not in make_client().get("/api/docs").text
    (tmp_path / "index.html").write_text("<html>app</html>")
    assert "Open app" in make_client(web_dist=tmp_path).get("/api/docs").text


def _models(client, ip=None):
    headers = {"X-Forwarded-For": ip} if ip else {}
    return client.post(
        "/api/models", json={"provider": {"preset": "openai", "api_key": "k"}}, headers=headers
    ).status_code


def test_rate_limit_ignores_forwarded_ip_from_untrusted_clients(clients):
    # The test client isn't a trusted proxy, so a faked X-Forwarded-For can't dodge the limit
    client = make_client(rate_limit_per_minute=1)
    assert [_models(client, "203.0.113.1"), _models(client, "203.0.113.2")] == [200, 429]


def test_rate_limit_counts_each_visitor_behind_a_trusted_proxy(clients):
    client = make_client(rate_limit_per_minute=1, trusted_proxies="testclient")
    assert _models(client, "203.0.113.1") == 200
    assert _models(client, "203.0.113.2") == 200  # another visitor, their own allowance
    assert _models(client, "203.0.113.1") == 429


def test_rate_limiter_forgets_idle_visitors(monkeypatch):
    from infinite_bookshelf.server import security

    now = [1000.0]
    monkeypatch.setattr(security.time, "monotonic", lambda: now[0])
    limiter = security.RateLimiter(per_minute=5)
    for i in range(50):
        limiter.allow(f"10.0.0.{i}")
    now[0] += 61
    limiter.allow("10.0.1.1")
    assert set(limiter._hits) == {"10.0.1.1"}
