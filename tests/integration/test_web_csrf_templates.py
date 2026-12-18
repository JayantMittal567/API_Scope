"""Integration coverage for session CSRF in dashboard HTML and JavaScript."""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from apiscope.web.app import DashboardConfig, create_web_app
from apiscope.web.auth import token_hash
from apiscope.web.security import verify_session_csrf_token
from apiscope.web.templates import create_jinja_environment
from tests.conftest import TEST_CSRF_SECRET, AuthenticatedTestClient


class _HtmlInventory(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[dict[str, object]] = []
        self.current: dict[str, object] | None = None
        self.meta_token: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "meta" and attributes.get("name") == "csrf-token":
            self.meta_token = attributes.get("content")
        elif tag == "form":
            self.current = {
                "method": (attributes.get("method") or "GET").upper(),
                "action": attributes.get("action") or "",
                "fields": {},
            }
            self.forms.append(self.current)
        elif (
            tag == "input"
            and self.current is not None
            and attributes.get("type", "").lower() == "hidden"
        ):
            fields = self.current["fields"]
            assert isinstance(fields, dict)
            fields[attributes.get("name", "")] = attributes.get("value", "")

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self.current = None


def _inventory(html: str) -> _HtmlInventory:
    parser = _HtmlInventory()
    parser.feed(html)
    return parser


def _app(tmp_path: Path, *, proposed_plan: bool = False):
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    if proposed_plan:
        (output_dir / "test_plan.json").write_text(
            json.dumps(
                {
                    "summary": {
                        "total_scenarios": 1,
                        "scenarios_by_origin": {"DETERMINISTIC": 1},
                        "approval_summary": {"approved": 0, "proposed": 1},
                    },
                    "scenarios": [
                        {
                            "scenario_id": "scenario-1",
                            "title": "Review",
                            "origin": "AI_PROPOSED",
                            "approval_status": "PROPOSED",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
    return create_web_app(
        DashboardConfig(
            db_path=tmp_path / "csrf-templates.db",
            base_dir=tmp_path,
            output_dir=output_dir,
        )
    )


def test_all_authenticated_html_routes_render_session_bound_tokens_and_no_store(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)
    routes = (
        "/",
        "/guided",
        "/intelligence",
        "/planning",
        "/execution",
        "/trust",
        "/runs",
        "/health",
        "/zombies",
        "/runs/missing-run",
    )
    with AuthenticatedTestClient(app, follow_redirects=False) as client:
        client.get("/")
        session_hash = token_hash(client.cookies["apiscope_session"])
        token = ""
        for path in routes:
            response = client.get(path)
            assert response.status_code == (404 if path == "/runs/missing-run" else 200)
            assert response.headers["cache-control"] == "no-store"
            assert "csrf_token=" not in str(response.url)
            parsed = _inventory(response.text)
            assert parsed.meta_token
            token = parsed.meta_token
            assert verify_session_csrf_token(
                token, TEST_CSRF_SECRET, session_hash, 28800
            )

        with AuthenticatedTestClient(app, follow_redirects=False) as other:
            other.get("/")
            assert not verify_session_csrf_token(
                token,
                TEST_CSRF_SECRET,
                token_hash(other.cookies["apiscope_session"]),
                28800,
            )


def test_login_is_isolated_from_authenticated_session_csrf(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app, follow_redirects=False) as client:
        response = client.get("/login")
        parsed = _inventory(response.text)
        assert response.headers["cache-control"] == "no-store"
        assert parsed.meta_token is None
        login_form = next(form for form in parsed.forms if form["action"] == "/login")
        fields = login_form["fields"]
        assert isinstance(fields, dict)
        login_token = fields["csrf_token"]
        assert login_token
        assert not verify_session_csrf_token(
            str(login_token), TEST_CSRF_SECRET, "0" * 64, 28800
        )


def test_csrf_token_is_not_reflected_in_errors_or_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    app = _app(tmp_path)
    with AuthenticatedTestClient(app, follow_redirects=False) as client:
        client.get("/")
        raw = TestClient(app, follow_redirects=False)
        raw.cookies.update(client.cookies)
        submitted = "unique-CSRF-secret-marker"
        with caplog.at_level(logging.DEBUG):
            response = raw.post(
                "/api/planning/approve",
                headers={"X-CSRF-Token": submitted},
                json={},
            )
        assert response.status_code == 403
        assert submitted not in response.text
        assert submitted not in caplog.text


def test_state_changing_forms_have_tokens_and_extracted_tokens_work(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path, proposed_plan=True)
    with AuthenticatedTestClient(app, follow_redirects=False) as client:
        client.get("/")
        raw = TestClient(app, follow_redirects=False)
        raw.cookies.update(client.cookies)

        forms: list[dict[str, object]] = []
        for path in ("/guided", "/planning", "/runs"):
            forms.extend(_inventory(client.get(path).text).forms)
        mutating = [form for form in forms if form["method"] not in {"GET", "HEAD"}]
        assert {form["action"] for form in mutating} >= {
            "/logout",
            "/api/guided/run",
            "/api/planning/approve",
        }
        for form in mutating:
            fields = form["fields"]
            assert isinstance(fields, dict) and fields.get("csrf_token")
        assert all(
            not form["fields"].get("csrf_token")
            for form in forms
            if form["method"] in {"GET", "HEAD"}
        )

        guided = next(form for form in mutating if form["action"] == "/api/guided/run")
        guided_token = guided["fields"]["csrf_token"]
        denied = raw.post("/api/guided/run", data={"spec_path": ""})
        accepted = raw.post(
            "/api/guided/run",
            data={"csrf_token": guided_token, "spec_path": ""},
        )
        assert denied.status_code == 403
        assert accepted.status_code == 400
        assert str(guided_token) not in accepted.text

        approval = next(
            form for form in mutating if form["action"] == "/api/planning/approve"
        )
        approval_token = approval["fields"]["csrf_token"]
        approved = raw.post(
            "/api/planning/approve",
            data={
                **approval["fields"],
                "csrf_token": approval_token,
            },
            headers={"accept": "text/html"},
            follow_redirects=False,
        )
        assert approved.status_code == 303

        logout = next(form for form in mutating if form["action"] == "/logout")
        logout_token = logout["fields"]["csrf_token"]
        response = raw.post("/logout", data={"csrf_token": logout_token})
        assert response.status_code == 303


def test_shared_layout_fetch_helper_enforces_csrf_and_preserves_options() -> None:
    env = create_jinja_environment()
    html = env.get_template("base.html").render(csrf_token="test-token", active_tab="")
    assert "async function apiscopeFetch" in html
    assert "apiscopeFetch('/api/runs'" in env.get_template("runs.html").render(
        csrf_token="test-token"
    )
    assert re.search(r"\bfetch\s*\(", html)
    template_sources = "\n".join(env.loader.mapping.values())
    assert len(re.findall(r"\bfetch\s*\(", template_sources)) == 1
    assert "return fetch(url, requestOptions)" in template_sources
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for runtime JavaScript contract checks")
    helper = re.search(r"async function apiscopeFetch\(.*?\n    }\n", html, re.S)
    assert helper
    script = (
        "const sent = [];\n"
        'async function fakeFetch(url, options) { sent.push({url, options}); return "response"; }\n'
        "const context = {\n"
        "  URL, Headers, FormData, fetch: fakeFetch,\n"
        '  window: {location: {href: "https://dashboard.example/runs", origin: "https://dashboard.example"}},\n'
        '  document: {querySelector: () => ({content: "test-token"})}\n'
        "};\n"
        'const vm = require("node:vm");\n'
        "vm.createContext(context);\n"
        "vm.runInContext(process.argv[1], context);\n"
        "(async () => {\n"
        '  await context.apiscopeFetch("/read", {method: "get"});\n'
        '  await context.apiscopeFetch("/write", {\n'
        '    method: "pOsT", headers: {"Content-Type": "application/json", "X-Existing": "kept"},\n'
        '    body: "{\\"ok\\":true}", credentials: "include"\n'
        "  });\n"
        '  const formBody = new FormData(); formBody.append("file", "payload");\n'
        '  await context.apiscopeFetch("/form", {method: "POST", body: formBody});\n'
        "  context.document.querySelector = () => null;\n"
        "  let missing = false;\n"
        '  try { await context.apiscopeFetch("/missing", {method: "DELETE"}); }\n'
        '  catch (error) { missing = error.message.includes("token is missing"); }\n'
        '  context.document.querySelector = () => ({content: "secret-token"});\n'
        "  let crossOrigin = false;\n"
        '  try { await context.apiscopeFetch("https://evil.example/write", {method: "PUT"}); }\n'
        '  catch (error) { crossOrigin = error.message.includes("cross-origin"); }\n'
        "  const result = {\n"
        "    count: sent.length,\n"
        '    safeHasToken: new Headers(sent[0].options.headers || {}).has("X-CSRF-Token"),\n'
        "    method: sent[1].options.method,\n"
        '    token: new Headers(sent[1].options.headers).get("X-CSRF-Token"),\n'
        '    contentType: new Headers(sent[1].options.headers).get("Content-Type"),\n'
        '    existing: new Headers(sent[1].options.headers).get("X-Existing"),\n'
        "    body: sent[1].options.body,\n"
        "    credentials: sent[1].options.credentials,\n"
        "    formBodyPreserved: sent[2].options.body === formBody,\n"
        '    formContentType: new Headers(sent[2].options.headers).get("Content-Type"),\n'
        "    missing, crossOrigin\n"
        "  };\n"
        "  process.stdout.write(JSON.stringify(result));\n"
        "})().catch(error => { process.stderr.write(String(error)); process.exit(1); });\n"
    )
    result = subprocess.run(
        [node, "-e", script, helper.group(0)],
        capture_output=True,
        text=True,
        check=True,
    )
    observed = json.loads(result.stdout)
    assert observed == {
        "count": 3,
        "safeHasToken": False,
        "method": "POST",
        "token": "test-token",
        "contentType": "application/json",
        "existing": "kept",
        "body": '{"ok":true}',
        "credentials": "include",
        "formBodyPreserved": True,
        "formContentType": None,
        "missing": True,
        "crossOrigin": True,
    }


def test_builtin_tojson_keeps_script_elements_intact_and_round_trips_special_values() -> (
    None
):
    value = {
        "closing": "</script>",
        "opening": "<script>",
        "ampersand": "a&b",
        "quotes": "single ' and double \"",
        "slashes": r"back\\slash",
        "unicode": "雪と café",
    }
    rendered = (
        create_jinja_environment()
        .from_string(
            '<script type="application/json" id="payload">{{ value|tojson }}</script>'
        )
        .render(value=value)
    )
    script_json = rendered.split(">", 1)[1].rsplit("</script>", 1)[0]
    assert "</script>" not in script_json

    class _ScriptContent(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.in_script = False
            self.content = ""

        def handle_starttag(
            self, tag: str, _attrs: list[tuple[str, str | None]]
        ) -> None:
            self.in_script = tag == "script"

        def handle_data(self, data: str) -> None:
            if self.in_script:
                self.content += data

        def handle_endtag(self, tag: str) -> None:
            if tag == "script":
                self.in_script = False

    parser = _ScriptContent()
    parser.feed(rendered)
    assert json.loads(parser.content) == value
