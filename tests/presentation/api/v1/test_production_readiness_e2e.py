"""
tests/presentation/api/v1/test_production_readiness_e2e.py
----------------------------------------------------------
Comprehensive production-readiness acceptance and regression tests covering R1-R5:
  - R1/R2: Home root routing, /docs & /redoc light/dark themes + responsiveness,
           structural HTML/CSS/JS integrity across frontend/index.html & admin.html.
  - R3: Frontend CURRENCY_CONFIG parity with /api/v1/fx/rates, no double-conversion,
        end-to-end FX across payments, refunds, payouts, links, disputes, and ?currency=.
  - R4: Account settings theme persistence ("light"/"dark"), 422 on invalid theme,
        /docs and /redoc light/dark theme parity.
  - R5: Auth enforcement (401), cross-user IDOR blocking (403), duplicate registration (409),
        wrong password (401), non-ASCII admin login (401), /sqladmin decoy (404),
        full activity logging audit in hidden admin, X-Correlation-ID, CORS restriction,
        SQLite webhook processing, and SqlAlchemyPaymentRepository.lock_by_id safety.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from core.config import settings
from domain.entities.payment import PaymentAggregate, PaymentStatus
from domain.services.fx import convert_amount, get_rates_payload
from infrastructure.cache import redis as redis_mod
from infrastructure.database import session as db_session
from infrastructure.database.repositories.payment import SqlAlchemyPaymentRepository
from main import _render_custom_redoc_html, _render_custom_swagger_html, app
from presentation.api.v1 import auth as auth_mod
from presentation.middleware import idempotency as idempotency_mod

ROOT_DIR = Path(__file__).resolve().parents[4]
FRONTEND_HTML_PATH = ROOT_DIR / "frontend" / "index.html"
ADMIN_HTML_PATH = ROOT_DIR / "presentation" / "templates" / "admin.html"


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate LocalSqliteStore to a fresh per-test SQLite DB and offline Redis."""
    db_file = tmp_path / "prod_readiness_test.db"
    monkeypatch.setattr(settings, "LOCAL_DB_PATH", str(db_file))
    monkeypatch.setattr(settings, "GATEWAY_MODE", "simulated")

    async def _pg_offline(*args: Any, **kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(db_session, "is_postgres_available", _pg_offline)
    monkeypatch.setattr(auth_mod, "is_postgres_available", _pg_offline)

    for existing in list(db_session._app_stores.values()):
        try:
            asyncio.run(existing.close())
        except Exception:
            pass
    db_session._app_stores.clear()

    class _FastInMemoryRedis:
        def __init__(self) -> None:
            self._kv: dict[str, str] = {}
            self._locks: dict[str, str] = {}

        async def get(self, key: str):
            return self._kv.get(key)

        async def set(
            self,
            key: str,
            value: str,
            expire: int = 300,
            nx: bool = False,
            ex: int | None = None,
        ):
            if nx and key in self._kv:
                return False
            self._kv[key] = value
            return True

        async def incr(self, key: str) -> int:
            val = int(self._kv.get(key, "0")) + 1
            self._kv[key] = str(val)
            return val

        async def delete(self, *keys: str) -> int:
            removed = 0
            for k in keys:
                if k in self._kv:
                    del self._kv[k]
                    removed += 1
            return removed

        async def eval(self, *args: Any, **kwargs: Any) -> int:
            return 1

        async def acquire_lock(self, key: str, expire: int = 15) -> str | None:
            if key in self._locks:
                return None
            tok = str(uuid.uuid4())
            self._locks[key] = tok
            return tok

        async def release_lock(self, key: str, token: str) -> None:
            if self._locks.get(key) == token:
                del self._locks[key]

    fake_redis = _FastInMemoryRedis()
    monkeypatch.setattr(idempotency_mod, "redis_client", fake_redis)
    monkeypatch.setattr(redis_mod.redis_client, "client", fake_redis)
    app.dependency_overrides.clear()

    yield db_file

    app.dependency_overrides.clear()
    for existing in list(db_session._app_stores.values()):
        try:
            asyncio.run(existing.close())
        except Exception:
            pass
    db_session._app_stores.clear()


def _register_user(
    client: TestClient,
    *,
    name: str,
    email: str,
    password: str = "StrongPass!2026",
    phone: str = "9811122334",
    role: str = "merchant",
    bank_name: str = "HDFC Bank",
) -> dict[str, Any]:
    resp = client.post(
        "/api/v1/auth/register",
        json={
            "name": name,
            "email": email,
            "password": password,
            "phone": phone,
            "role": "consumer",
            "bank_name": bank_name,
        },
    )
    assert resp.status_code == 201, resp.text
    reg_payload = resp.json()
    if role == "merchant":
        onboard_resp = client.post(
            "/api/v1/account/merchant-onboarding",
            json={
                "business_name": f"{name} Ventures",
                "bank_name": bank_name,
                "ifsc": "HDFC0000128",
                "account_number": "50200098412351",
                "payout_rail": "IMPS",
            },
        )
        assert onboard_resp.status_code == 200, onboard_resp.text
        onboard_data = onboard_resp.json()
        return {
            **reg_payload,
            "user": onboard_data["user"],
            "dashboard": onboard_data["dashboard"],
            "access_token": onboard_data["access_token"],
        }
    return reg_payload


def _compute_hmac(body: bytes, timestamp: str, secret: str = settings.WEBHOOK_SECRET) -> str:
    payload = f"{timestamp}.{body.decode('utf-8')}".encode("utf-8")
    return hmac.new(
        key=secret.encode("utf-8"),
        msg=payload,
        digestmod=hashlib.sha256,
    ).hexdigest()


# ===========================================================================
# R1 / R2: Root Home, Docs/Redoc, Structural HTML/CSS/JS Integrity
# ===========================================================================


def _assert_balanced_delimiters(
    source: str, label: str, *, allow_line_comments: bool = False
) -> None:
    pairs = {"{": "}", "(": ")", "[": "]"}
    closing = {v: k for k, v in pairs.items()}
    stack: list[str] = []
    quote: str | None = None
    escaped = False
    i = 0
    length = len(source)
    while i < length:
        ch = source[i]
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            i += 1
            continue
        if ch == "/" and i + 1 < length and source[i + 1] == "*":
            end = source.find("*/", i + 2)
            i = length if end == -1 else end + 2
            continue
        if allow_line_comments and ch == "/" and i + 1 < length and source[i + 1] == "/":
            nl = source.find("\n", i + 2)
            i = length if nl == -1 else nl + 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            continue
        if ch in pairs:
            stack.append(ch)
        elif ch in closing:
            assert stack and stack[-1] == closing[ch], f"{label}: unexpected {ch!r}"
            stack.pop()
        i += 1
    assert quote is None, f"{label}: unterminated string literal {quote!r}"
    assert not stack, f"{label}: unclosed delimiters {stack!r}"


def test_r1_r2_root_home_and_docs_redoc_themes_and_responsiveness(isolated_env):
    client = TestClient(app)

    root = client.get("/")
    assert root.status_code == 200
    assert 'data-portal="auth"' in root.text
    assert '<section class="page active" id="page-auth-hub">' in root.text

    home = client.get("/portal/home")
    assert home.status_code == 200
    assert 'data-portal="home"' in home.text
    assert '<section class="page" id="page-home">' in home.text

    for endpoint in ("/docs", "/redoc"):
        default_resp = client.get(endpoint)
        assert default_resp.status_code == 200
        assert 'data-theme="dark"' in default_resp.text
        assert 'id="docs-theme-toggle"' in default_resp.text
        assert "@media" in default_resp.text
        assert "flex-wrap: wrap" in default_resp.text
        assert "color-scheme: dark;" in default_resp.text
        assert "color-scheme: light;" in default_resp.text
        assert "overflow-x: auto;" in default_resp.text
        assert "max-width: 100%;" in default_resp.text

        inline_scripts = re.findall(
            r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>",
            default_resp.text,
            re.IGNORECASE | re.DOTALL,
        )
        assert inline_scripts, f"{endpoint} missing inline <script> blocks"
        combined_scripts = "\n".join(inline_scripts)
        assert not re.search(r"\btry\s*:", combined_scripts), (
            f"{endpoint} contains invalid Python-style 'try:' inside inline JS"
        )
        assert combined_scripts.count("try {") >= 2, (
            f"{endpoint} theme script must contain valid JS 'try {{' blocks"
        )

        assert "{{" not in default_resp.text and "}}" not in default_resp.text, (
            f"{endpoint} contains unescaped template braces"
        )
        for idx, script_body in enumerate(inline_scripts):
            _assert_balanced_delimiters(
                script_body, f"{endpoint} <script> #{idx}", allow_line_comments=True
            )
        inline_styles = re.findall(
            r"<style\b[^>]*>(.*?)</style>",
            default_resp.text,
            re.IGNORECASE | re.DOTALL,
        )
        assert inline_styles, f"{endpoint} missing inline <style> blocks"
        for idx, style_body in enumerate(inline_styles):
            _assert_balanced_delimiters(style_body, f"{endpoint} <style> #{idx}")
        for tag in ("div", "script", "style"):
            opens = len(re.findall(rf"<\s*{tag}\b", default_resp.text, re.IGNORECASE))
            closes = len(re.findall(rf"</\s*{tag}\s*>", default_resp.text, re.IGNORECASE))
            assert opens == closes, f"{endpoint} unbalanced <{tag}> tags: {opens} != {closes}"

        if endpoint == "/docs":
            assert "#swagger-ui" in default_resp.text
            assert ".swagger-ui .opblock-section-header" in default_resp.text
            assert "var(--bg-card-solid) !important;" in default_resp.text
            assert "fill: var(--text-primary) !important;" in default_resp.text
            assert ".swagger-ui .renderedMarkdown code" in default_resp.text
            assert ".swagger-ui .model-toggle:after" in default_resp.text
            assert ".swagger-ui .btn:not(.execute):not(.authorize)" in default_resp.text
            assert re.search(
                r"\.swagger-ui\s+section\.models\s+\.model-container\s*\{[^}]*"
                r"background:\s*var\(--bg-card\)\s*!important;[^}]*"
                r"border:\s*1px\s+solid\s+var\(--border-hairline\)\s*!important;[^}]*"
                r"border-radius:\s*10px\s*!important;",
                default_resp.text,
                re.DOTALL,
            )
            assert re.search(
                r"\.swagger-ui\s+\.model-box-control,\s*\.swagger-ui\s+\.models-control,\s*"
                r"\.swagger-ui\s+\.opblock-summary-control\s*\{[^}]*"
                r"background:\s*transparent\s*!important;[^}]*"
                r"color:\s*var\(--text-primary\)\s*!important;",
                default_resp.text,
                re.DOTALL,
            )
            assert re.search(
                r"\.swagger-ui\s+\.model-box-control:hover,\s*\.swagger-ui\s+\.models-control:hover\s*\{"
                r"[^}]*background:\s*rgba\(255,\s*255,\s*255,\s*0\.04\)\s*!important;",
                default_resp.text,
                re.DOTALL,
            )
            assert re.search(
                r"\.swagger-ui\s+section\.models\s+\.model-toggle\s*\{[^}]*"
                r"opacity:\s*1\s*!important;[^}]*color:\s*var\(--text-primary\)\s*!important;",
                default_resp.text,
                re.DOTALL,
            )
            assert re.search(
                r"\.swagger-ui\s+\.btn-group\s+\.btn,\s*\.swagger-ui\s+\.expand-methods,\s*"
                r"\.swagger-ui\s+\.models-control\s+span\s*\{[^}]*"
                r"background:\s*transparent\s*!important;[^}]*"
                r"color:\s*var\(--text-primary\)\s*!important;",
                default_resp.text,
                re.DOTALL,
            )
            assert re.search(
                r"\.swagger-ui\s+section\.models\s+button,\s*"
                r"\.swagger-ui\s+\.json-schema-2020-12-accordion,\s*"
                r"\.swagger-ui\s+\.json-schema-2020-12__btn,\s*"
                r"\.swagger-ui\s+\.json-schema-2020-12-expand-deep-button\s*\{[^}]*"
                r"background:\s*transparent\s*!important;[^}]*"
                r"color:\s*var\(--text-primary\)\s*!important;",
                default_resp.text,
                re.DOTALL,
            )
            assert re.search(
                r"\.swagger-ui\s+\.json-schema-2020-12-expand-deep-button\s*\{[^}]*"
                r"border:\s*1px\s+solid\s+var\(--border-strong\)\s*!important;",
                default_resp.text,
                re.DOTALL,
            )
            assert re.search(
                r"\.swagger-ui\s+\.json-schema-2020-12\b[^}]*\.json-schema-2020-12__title[^}]*"
                r"color:\s*var\(--text-primary\)\s*!important;",
                default_resp.text,
                re.DOTALL,
            )
            assert ".swagger-ui .model-box-control .model-box" in default_resp.text
            assert '[data-theme="light"] .swagger-ui .btn.authorize' in default_resp.text
        else:
            assert "#redoc-container" in default_resp.text
            assert '[data-theme="light"] .api-content pre .token' in default_resp.text
            assert "scroll-margin-top:" in default_resp.text

        light_resp = client.get(f"{endpoint}?theme=light")
        assert light_resp.status_code == 200
        assert 'data-theme="light"' in light_resp.text
        assert 'id="docs-theme-toggle"' in light_resp.text

        dark_resp = client.get(f"{endpoint}?theme=dark")
        assert dark_resp.status_code == 200
        assert 'data-theme="dark"' in dark_resp.text

    redoc_resp = client.get("/redoc")
    assert redoc_resp.status_code == 200
    assert "cdn.redoc.ly" not in redoc_resp.text
    redoc_script_tag = re.search(
        r'<script\b[^>]*src="https://unpkg\.com/redoc@2/bundles/redoc\.standalone\.js"[^>]*>',
        redoc_resp.text,
        re.DOTALL,
    )
    assert redoc_script_tag is not None
    assert "onload=" in redoc_script_tag.group(0)
    assert "onerror=" in redoc_script_tag.group(0)
    assert 'fetch("/openapi.json")' in redoc_resp.text
    assert "Redoc.init" in redoc_resp.text
    assert "getRedocThemeOptions" in redoc_resp.text
    assert "onDppeThemeChange" in redoc_resp.text
    assert redoc_resp.text.index("window.onDppeRedocLoad") < redoc_script_tag.start()
    assert redoc_resp.text.index("window.onDppeRedocError") < redoc_script_tag.start()
    redoc_shell_match = re.search(
        r'<div id="redoc-container">(.*?)</div>\s*</main>',
        redoc_resp.text,
        re.DOTALL,
    )
    assert redoc_shell_match is not None
    assert 'id="redoc-bento-fallback"' in redoc_shell_match.group(1)
    assert 'id="redoc-native-mount"' in redoc_shell_match.group(1)
    assert "document.createElement" in redoc_resp.text
    assert "node.textContent" in redoc_resp.text
    assert "schema.anyOf || schema.oneOf || schema.allOf" in redoc_resp.text
    # Ensure innerHTML is only ever cleared to empty string, never assigned HTML
    inner_html_writes = re.findall(r"\.innerHTML\s*=\s*([^\s;]+)", redoc_resp.text)
    assert inner_html_writes and all(rhs == '""' for rhs in inner_html_writes)


def test_r2_redoc_samples_and_tabs_contrast_for_dark_and_light_themes(isolated_env):
    client = TestClient(app)

    def _matching_css_rules(css: str, *required_selector_terms: str) -> str:
        matched: list[str] = []
        for match in re.finditer(r"([^{}]+)\{([^{}]*)\}", css, re.DOTALL):
            selector, body = match.group(1), match.group(2)
            if all(term in selector for term in required_selector_terms):
                matched.append(f"{selector} {{{body}}}")
        return "\n".join(matched)

    for query_theme in ("", "?theme=light", "?theme=dark"):
        resp = client.get(f"/redoc{query_theme}")
        assert resp.status_code == 200
        assert "{{" not in resp.text and "}}" not in resp.text
        inline_styles = re.findall(r"<style\b[^>]*>(.*?)</style>", resp.text, re.IGNORECASE | re.DOTALL)
        inline_scripts = re.findall(
            r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", resp.text, re.IGNORECASE | re.DOTALL
        )
        assert inline_styles and inline_scripts
        for idx, style_body in enumerate(inline_styles):
            _assert_balanced_delimiters(style_body, f"/redoc{query_theme} <style> #{idx}")
        for idx, script_body in enumerate(inline_scripts):
            _assert_balanced_delimiters(
                script_body, f"/redoc{query_theme} <script> #{idx}", allow_line_comments=True
            )

    html = client.get("/redoc").text
    style_css = "\n".join(re.findall(r"<style\b[^>]*>(.*?)</style>", html, re.IGNORECASE | re.DOTALL))
    script_js = "\n".join(
        re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.IGNORECASE | re.DOTALL)
    )

    # 1. getRedocThemeOptions sets explicit codeBlock backgroundColor in both Light and Dark themes
    theme_fn_match = re.search(
        r"function getRedocThemeOptions\(theme\)\s*\{(.*?)\n\s{6}\}",
        script_js,
        re.DOTALL,
    )
    assert theme_fn_match is not None, "getRedocThemeOptions(theme) not found"
    theme_fn_body = theme_fn_match.group(1)
    light_branch_match = re.search(r'if\s*\(theme === "light"\)\s*\{(.*?)\n\s{8}\}', theme_fn_body, re.DOTALL)
    assert light_branch_match is not None
    light_branch = light_branch_match.group(1)
    dark_branch = theme_fn_body[light_branch_match.end() :]
    assert re.search(r"codeBlock\s*:\s*\{\s*backgroundColor\s*:\s*\"#(?:F8FAFC|FFFFFF)\"\s*\}", light_branch)
    assert re.search(r"codeBlock\s*:\s*\{\s*backgroundColor\s*:\s*\"#141418\"\s*\}", dark_branch)

    # 2. Dark Mode tab, panel, button, and .redoc-json contrast overrides
    dark_unselected = _matching_css_rules(style_css, '[data-theme="dark"]', '.redoc-wrap [role="tab"]')
    assert "#18181B" in dark_unselected and "#A1A1AA" in dark_unselected

    dark_selected = _matching_css_rules(
        style_css,
        '[data-theme="dark"]',
        '[role="tab"][aria-selected="true"]',
        ".react-tabs__tab--selected",
    )
    assert "#27272A" in dark_selected
    assert "#FAFAFA" in dark_selected
    assert "#FF551A" in dark_selected

    dark_panel = _matching_css_rules(style_css, '[data-theme="dark"]', '.redoc-wrap [role="tabpanel"]')
    assert "#141418" in dark_panel and "#FAFAFA" in dark_panel

    dark_buttons = _matching_css_rules(
        style_css, '[data-theme="dark"]', '[role="tabpanel"] button:not(.collapser)'
    )
    assert "#18181B" in dark_buttons and "#FAFAFA" in dark_buttons

    dark_json_base = _matching_css_rules(style_css, '[data-theme="dark"]', ".redoc-wrap .redoc-json")
    assert "#141418" in dark_json_base and "#E4E4E7" in dark_json_base
    assert "#FF8559" in _matching_css_rules(style_css, '[data-theme="dark"]', ".redoc-json .property")
    assert "#4ADE80" in _matching_css_rules(style_css, '[data-theme="dark"]', ".redoc-json .string")
    assert "#60A5FA" in _matching_css_rules(style_css, '[data-theme="dark"]', ".redoc-json .number")
    assert "#A1A1AA" in _matching_css_rules(style_css, '[data-theme="dark"]', ".redoc-json .collapser")

    # 3. Light Mode tab, panel, button, and .redoc-json contrast overrides (prevents black-on-black & pale green)
    light_unselected = _matching_css_rules(style_css, '[data-theme="light"]', '.redoc-wrap [role="tab"]')
    assert "#F4F4F5" in light_unselected and "#475569" in light_unselected and "#CBD5E1" in light_unselected

    light_selected = _matching_css_rules(
        style_css,
        '[data-theme="light"]',
        '[role="tab"][aria-selected="true"]',
        ".react-tabs__tab--selected",
    )
    assert "#FFFFFF" in light_selected
    assert "#0F172A" in light_selected
    assert "#CBD5E1" in light_selected
    assert "#FF551A" in light_selected

    light_panel = _matching_css_rules(style_css, '[data-theme="light"]', '.redoc-wrap [role="tabpanel"]')
    assert "#F8FAFC" in light_panel and "#0F172A" in light_panel

    light_buttons = _matching_css_rules(
        style_css, '[data-theme="light"]', '[role="tabpanel"] button:not(.collapser)'
    )
    assert "#FFFFFF" in light_buttons and "#0F172A" in light_buttons and "#CBD5E1" in light_buttons

    light_json_base = _matching_css_rules(style_css, '[data-theme="light"]', ".redoc-wrap .redoc-json")
    assert "#F8FAFC" in light_json_base and "#0F172A" in light_json_base
    assert "#C2410C" in _matching_css_rules(style_css, '[data-theme="light"]', ".redoc-json .property")
    assert "#15803D" in _matching_css_rules(style_css, '[data-theme="light"]', ".redoc-json .string")
    assert "#1D4ED8" in _matching_css_rules(style_css, '[data-theme="light"]', ".redoc-json .number")
    assert "#475569" in _matching_css_rules(style_css, '[data-theme="light"]', ".redoc-json .collapser")

    # 4. CSS cascade & specificity resolution across simulated ReDoc 2.x DOM nodes
    def _strip_at_blocks(css: str) -> str:
        out: list[str] = []
        i = 0
        n = len(css)
        while i < n:
            if css[i] == "@":
                brace = css.find("{", i)
                semi = css.find(";", i)
                if semi != -1 and (brace == -1 or semi < brace):
                    i = semi + 1
                    continue
                if brace != -1:
                    depth = 1
                    j = brace + 1
                    while j < n and depth > 0:
                        if css[j] == "{":
                            depth += 1
                        elif css[j] == "}":
                            depth -= 1
                        j += 1
                    i = j
                    continue
            out.append(css[i])
            i += 1
        return "".join(out)

    def _split_top_level(text: str, sep: str) -> list[str]:
        parts: list[str] = []
        buf: list[str] = []
        paren = 0
        bracket = 0
        quote: str | None = None
        for ch in text:
            if quote:
                buf.append(ch)
                if ch == quote:
                    quote = None
                continue
            if ch in ("'", '"'):
                quote = ch
                buf.append(ch)
            elif ch == "(":
                paren += 1
                buf.append(ch)
            elif ch == ")":
                paren -= 1
                buf.append(ch)
            elif ch == "[":
                bracket += 1
                buf.append(ch)
            elif ch == "]":
                bracket -= 1
                buf.append(ch)
            elif ch == sep and paren == 0 and bracket == 0:
                part = "".join(buf).strip()
                if part:
                    parts.append(part)
                buf = []
            else:
                buf.append(ch)
        tail = "".join(buf).strip()
        if tail:
            parts.append(tail)
        return parts

    def _tokenize_selector(sel: str) -> list[str]:
        tokens: list[str] = []
        buf: list[str] = []
        paren = 0
        bracket = 0
        quote: str | None = None
        for ch in sel.strip():
            if quote:
                buf.append(ch)
                if ch == quote:
                    quote = None
                continue
            if ch in ("'", '"'):
                quote = ch
                buf.append(ch)
            elif ch == "(":
                paren += 1
                buf.append(ch)
            elif ch == ")":
                paren -= 1
                buf.append(ch)
            elif ch == "[":
                bracket += 1
                buf.append(ch)
            elif ch == "]":
                bracket -= 1
                buf.append(ch)
            elif paren == 0 and bracket == 0 and (ch.isspace() or ch == ">"):
                if buf:
                    tokens.append("".join(buf))
                    buf = []
                if ch == ">":
                    tokens.append(">")
            else:
                buf.append(ch)
        if buf:
            tokens.append("".join(buf))
        return tokens

    def _split_compound(part: str) -> list[str]:
        atoms: list[str] = []
        i = 0
        n = len(part)
        while i < n:
            if part[i] in ("#", "."):
                j = i + 1
                while j < n and (part[j].isalnum() or part[j] in ("-", "_")):
                    j += 1
                atoms.append(part[i:j])
                i = j
            elif part[i] == "[":
                j = part.find("]", i)
                atoms.append(part[i : j + 1])
                i = j + 1
            elif part[i] == ":":
                j = i + 1
                if j < n and part[j] == ":":
                    j += 1
                while j < n and (part[j].isalnum() or part[j] in ("-", "_")):
                    j += 1
                if j < n and part[j] == "(":
                    depth = 1
                    j += 1
                    while j < n and depth > 0:
                        if part[j] == "(":
                            depth += 1
                        elif part[j] == ")":
                            depth -= 1
                        j += 1
                atoms.append(part[i:j])
                i = j
            elif part[i] == "*":
                atoms.append("*")
                i += 1
            else:
                j = i
                while j < n and (part[j].isalnum() or part[j] in ("-", "_")):
                    j += 1
                atoms.append(part[i:j])
                i = j
        return atoms

    def _match_simple(compound: str, node: dict[str, Any]) -> tuple[bool, tuple[int, int, int]]:
        atoms = _split_compound(compound)
        a = b = c = 0
        for atom in atoms:
            if atom.startswith("::"):
                return False, (0, 0, 0)
            if atom == "*":
                continue
            if atom.startswith("#"):
                if node.get("id") != atom[1:]:
                    return False, (0, 0, 0)
                a += 1
            elif atom.startswith("."):
                if atom[1:] not in node.get("classes", ()):
                    return False, (0, 0, 0)
                b += 1
            elif atom.startswith("["):
                inner = atom[1:-1]
                if "=" in inner:
                    k, v = inner.split("=", 1)
                    v = v.strip("'\"")
                    if node.get("attrs", {}).get(k) != v:
                        return False, (0, 0, 0)
                else:
                    if inner not in node.get("attrs", {}):
                        return False, (0, 0, 0)
                b += 1
            elif atom.startswith(":not("):
                inner_list = _split_top_level(atom[5:-1], ",")
                best_not = (0, 0, 0)
                for sub in inner_list:
                    ok, sub_spec = _match_simple(sub, node)
                    if ok:
                        return False, (0, 0, 0)
                    best_not = max(best_not, sub_spec)
                a += best_not[0]
                b += best_not[1]
                c += best_not[2]
            elif atom.startswith(":has("):
                inner_list = _split_top_level(atom[5:-1], ",")
                matched_any = False
                best_has = (0, 0, 0)
                for sub in inner_list:
                    sub_s = sub.strip()
                    direct = sub_s.startswith(">")
                    target_sel = sub_s[1:].strip() if direct else sub_s
                    cand_children = node.get("direct_children" if direct else "descendants", ())
                    for ch in cand_children:
                        ok, sub_spec = _match_simple(target_sel, ch)
                        if ok:
                            matched_any = True
                            best_has = max(best_has, sub_spec)
                if not matched_any:
                    return False, (0, 0, 0)
                a += best_has[0]
                b += best_has[1]
                c += best_has[2]
            elif atom.startswith(":"):
                if atom[1:] not in node.get("pseudo", ()):
                    return False, (0, 0, 0)
                b += 1
            else:
                if node.get("tag") != atom:
                    return False, (0, 0, 0)
                c += 1
        return True, (a, b, c)

    def _match_chain(tokens: list[str], chain: list[dict[str, Any]]) -> tuple[bool, tuple[int, int, int]]:
        def _rec(ti: int, ni: int) -> tuple[bool, tuple[int, int, int]]:
            if ti < 0:
                return True, (0, 0, 0)
            tok = tokens[ti]
            if tok == ">":
                if ni < 0:
                    return False, (0, 0, 0)
                ok, s1 = _match_simple(tokens[ti - 1], chain[ni])
                if not ok:
                    return False, (0, 0, 0)
                ok2, s2 = _rec(ti - 2, ni - 1)
                return (ok2, (s1[0] + s2[0], s1[1] + s2[1], s1[2] + s2[2])) if ok2 else (False, (0, 0, 0))
            for idx in range(ni, -1, -1):
                ok, s1 = _match_simple(tok, chain[idx])
                if ok:
                    ok2, s2 = _rec(ti - 1, idx - 1)
                    if ok2:
                        return True, (s1[0] + s2[0], s1[1] + s2[1], s1[2] + s2[2])
            return False, (0, 0, 0)

        ok, head_spec = _match_simple(tokens[-1], chain[-1])
        if not ok:
            return False, (0, 0, 0)
        ok_rest, rest_spec = _rec(len(tokens) - 2, len(chain) - 2)
        if not ok_rest:
            return False, (0, 0, 0)
        return True, (head_spec[0] + rest_spec[0], head_spec[1] + rest_spec[1], head_spec[2] + rest_spec[2])

    parsed_rules: list[tuple[list[str], dict[str, tuple[bool, str]], int]] = []
    clean_css = _strip_at_blocks(re.sub(r"/\*.*?\*/", "", style_css, flags=re.DOTALL))
    for order_idx, m in enumerate(re.finditer(r"([^{}]+)\{([^{}]*)\}", clean_css, re.DOTALL)):
        decls: dict[str, tuple[bool, str]] = {}
        for item in m.group(2).split(";"):
            if ":" not in item:
                continue
            prop, val = item.split(":", 1)
            prop = prop.strip().lower()
            val = val.strip()
            imp = val.lower().endswith("!important")
            if imp:
                val = val[: -len("!important")].strip()
            decls[prop] = (imp, val)
        for sel in _split_top_level(m.group(1), ","):
            toks = _tokenize_selector(sel)
            if toks:
                parsed_rules.append((toks, decls, order_idx))

    def _resolve_styles(chain: list[dict[str, Any]]) -> dict[str, str]:
        winners: dict[str, tuple[tuple[int, int, int, int, int], str]] = {}
        for toks, decls, order_idx in parsed_rules:
            ok, spec = _match_chain(toks, chain)
            if not ok:
                continue
            for prop, (imp, val) in decls.items():
                key = (1 if imp else 0, spec[0], spec[1], spec[2], order_idx)
                if prop not in winners or key > winners[prop][0]:
                    winners[prop] = (key, val)
        return {k: v for k, (_, v) in winners.items()}

    def _el(tag: str, classes: tuple[str, ...] = (), *, eid: str | None = None, attrs: dict[str, str] | None = None, pseudo: tuple[str, ...] = (), direct_children: tuple[dict[str, Any], ...] = (), descendants: tuple[dict[str, Any], ...] = ()) -> dict[str, Any]:
        return {
            "tag": tag,
            "id": eid,
            "classes": set(classes),
            "attrs": attrs or {},
            "pseudo": set(pseudo),
            "direct_children": direct_children,
            "descendants": descendants,
        }

    for theme_name, expected in (
        (
            "dark",
            {
                "sel_tab_bg": "#27272A",
                "sel_tab_fg": "#FAFAFA",
                "unsel_tab_bg": "#18181B",
                "unsel_tab_fg": "#A1A1AA",
                "panel_bg": "#141418",
                "panel_fg": "#FAFAFA",
                "btn_bg": "#18181B",
                "btn_fg": "#FAFAFA",
                "json_bg": "#141418",
                "json_li_fg": "#E4E4E7",
                "key_fg": "#FF8559",
                "str_fg": "#4ADE80",
                "num_fg": "#60A5FA",
                "collapser_fg": "#A1A1AA",
                "option_fg": "#FAFAFA",
            },
        ),
        (
            "light",
            {
                "sel_tab_bg": "#FFFFFF",
                "sel_tab_fg": "#0F172A",
                "unsel_tab_bg": "#F4F4F5",
                "unsel_tab_fg": "#475569",
                "panel_bg": "#F8FAFC",
                "panel_fg": "#0F172A",
                "btn_bg": "#FFFFFF",
                "btn_fg": "#0F172A",
                "json_bg": "#F8FAFC",
                "json_li_fg": "#0F172A",
                "key_fg": "#C2410C",
                "str_fg": "#15803D",
                "num_fg": "#1D4ED8",
                "collapser_fg": "#475569",
                "option_fg": "#0F172A",
            },
        ),
    ):
        base_chain = [
            _el("html", attrs={"data-theme": theme_name}),
            _el("div", eid="redoc-container"),
            _el("div", ("redoc-wrap",)),
            _el("div", ("api-content",)),
        ]
        tablist_chain = base_chain + [_el("ul", ("react-tabs__tab-list",), attrs={"role": "tablist"})]
        sel_tab = _el("li", ("react-tabs__tab", "react-tabs__tab--selected"), attrs={"role": "tab", "aria-selected": "true"})
        sel_tab_hover = _el("li", ("react-tabs__tab", "react-tabs__tab--selected"), attrs={"role": "tab", "aria-selected": "true"}, pseudo=("hover",))
        unsel_tab = _el("li", ("react-tabs__tab",), attrs={"role": "tab", "aria-selected": "false"})

        assert _resolve_styles(tablist_chain + [sel_tab])["background"] == expected["sel_tab_bg"]
        assert _resolve_styles(tablist_chain + [sel_tab])["color"] == expected["sel_tab_fg"]
        assert _resolve_styles(tablist_chain + [sel_tab])["border-bottom"] == "2px solid #FF551A"
        assert _resolve_styles(tablist_chain + [sel_tab_hover])["background"] == expected["sel_tab_bg"]
        assert _resolve_styles(tablist_chain + [sel_tab_hover])["color"] == expected["sel_tab_fg"]
        assert _resolve_styles(tablist_chain + [unsel_tab])["background"] == expected["unsel_tab_bg"]
        assert _resolve_styles(tablist_chain + [unsel_tab])["color"] == expected["unsel_tab_fg"]
        assert _resolve_styles(tablist_chain + [sel_tab, _el("span")])["color"] == "inherit"

        tabpanel = _el("div", ("react-tabs__tab-panel",), attrs={"role": "tabpanel"})
        panel_styles = _resolve_styles(base_chain + [tabpanel])
        assert panel_styles["background"] == expected["panel_bg"]
        assert panel_styles["color"] == expected["panel_fg"]

        copy_btn = _el("button")
        copy_wrap_span = _el("span", direct_children=(copy_btn,), descendants=(copy_btn,))
        sample_controls = _el("div", direct_children=(copy_btn, copy_wrap_span), descendants=(copy_btn, copy_wrap_span))
        copy_btn_styles = _resolve_styles(base_chain + [tabpanel, sample_controls, copy_wrap_span, copy_btn])
        assert copy_btn_styles["background"] == expected["btn_bg"]
        assert copy_btn_styles["color"] == expected["btn_fg"]
        # Tooltip wrapper <span> around <button>Copy</button> must NOT get double-bordered
        wrap_span_styles = _resolve_styles(base_chain + [tabpanel, sample_controls, copy_wrap_span])
        assert "border" not in wrap_span_styles

        # Standalone code-sample Copy button outside [role="tabpanel"] must also be styled
        pre_el = _el("pre")
        standalone_controls = _el("div", direct_children=(copy_btn,), descendants=(copy_btn,))
        standalone_wrap = _el("div", direct_children=(standalone_controls, pre_el), descendants=(standalone_controls, copy_btn, pre_el))
        standalone_btn_styles = _resolve_styles(base_chain + [standalone_wrap, standalone_controls, copy_btn])
        assert standalone_btn_styles["background"] == expected["btn_bg"]
        assert standalone_btn_styles["color"] == expected["btn_fg"]

        redoc_json = _el("div", ("redoc-json",))
        json_li = _el("li")
        json_chain = base_chain + [tabpanel, redoc_json, _el("code"), _el("ul", ("obj",)), json_li, _el("div", ("hoverable",))]
        assert _resolve_styles(base_chain + [tabpanel, redoc_json])["background"] == expected["json_bg"]
        assert _resolve_styles(base_chain + [tabpanel, redoc_json, _el("code"), _el("ul", ("obj",)), json_li])["color"] == expected["json_li_fg"]
        assert _resolve_styles(json_chain + [_el("span", ("ellipses",))])["color"] == expected["json_li_fg"]
        # Crucial ReDoc 2.x json2html bug guard: keys carry BOTH .property and .token.string
        assert _resolve_styles(json_chain + [_el("span", ("property", "token", "string"))])["color"] == expected["key_fg"]
        assert _resolve_styles(json_chain + [_el("span", ("type-string",))])["color"] == expected["str_fg"]
        assert _resolve_styles(json_chain + [_el("span", ("token", "string"))])["color"] == expected["str_fg"]
        assert _resolve_styles(json_chain + [_el("span", ("type-number",))])["color"] == expected["num_fg"]
        assert _resolve_styles(json_chain + [_el("button", ("collapser",))])["color"] == expected["collapser_fg"]
        assert _resolve_styles(json_chain + [_el("button", ("collapser",))])["border"] == "none"

        # Collapser <span> nested inside <pre> .redoc-json must still resolve to collapser color in Light Mode
        assert _resolve_styles(base_chain + [_el("pre"), redoc_json, _el("code"), _el("span", ("collapser",))])["color"] == expected["collapser_fg"]
        # Prism <pre> JSON key with .property.token.string and non-.token spans must resolve properly
        assert _resolve_styles(base_chain + [_el("pre"), _el("code"), _el("span", ("property", "token", "string"))])["color"] == expected["key_fg"]
        assert _resolve_styles(base_chain + [_el("pre"), _el("code"), _el("span", ("string",))])["color"] == expected["str_fg"]
        # Dropdown option <li> inside .api-content must resolve to option ink, not muted .api-content li
        assert _resolve_styles(base_chain + [_el("ul", attrs={"role": "listbox"}), _el("li", attrs={"role": "option"})])["color"] == expected["option_fg"]


def test_r2_docs_and_redoc_escape_dynamic_title_and_openapi_url():
    swagger_html = _render_custom_swagger_html('/api/v1/openapi.json?v="1"', 'Pay<Engine>"One', "dark")
    assert "<title>Pay&lt;Engine&gt;&quot;One — API Reference</title>" in swagger_html
    assert 'url: "/api/v1/openapi.json?v=\\"1\\""' in swagger_html

    redoc_html = _render_custom_redoc_html('/api/v1/openapi.json?v="1"', 'Pay<Engine>"One', "light")
    assert 'data-theme="light"' in redoc_html
    assert "<title>Pay&lt;Engine&gt;&quot;One — ReDoc</title>" in redoc_html
    assert 'fetch("/api/v1/openapi.json?v=\\"1\\"")' in redoc_html
    assert 'var APP_TITLE = "Pay<Engine>\\"One";' in redoc_html


def test_r2_frontend_and_admin_structural_html_css_js_integrity():
    frontend_html = FRONTEND_HTML_PATH.read_text(encoding="utf-8")
    admin_html = ADMIN_HTML_PATH.read_text(encoding="utf-8")

    # 1. Zero duplicate IDs, valid getElementById targets, valid inline handlers
    for name, text in (("frontend/index.html", frontend_html), ("admin.html", admin_html)):
        html_part = re.sub(r"<script\b[^>]*>.*?</script>", "", text, flags=re.IGNORECASE | re.DOTALL)
        static_ids = re.findall(r"""\bid=["']([^"']+)["']""", html_part)
        dup_ids = {i for i in static_ids if static_ids.count(i) > 1}
        assert not dup_ids, f"{name} has duplicate HTML IDs: {sorted(dup_ids)}"

        all_defined_ids = set(re.findall(r"""\bid=["']([^"']+)["']""", text))
        scripts = "\n".join(
            re.findall(r"<script\b[^>]*>(.*?)</script>", text, flags=re.IGNORECASE | re.DOTALL)
        )
        gebi_targets = set(re.findall(r"""document\.getElementById\(\s*["']([^"']+)["']\s*\)""", scripts))
        missing_targets = gebi_targets - all_defined_ids
        assert not missing_targets, f"{name} references missing element IDs: {sorted(missing_targets)}"

        inline_fns = set(
            re.findall(r"""\bon(?:click|submit|change|input)=["']([a-zA-Z0-9_]+)\(""", html_part)
        )
        defined_fns = set(re.findall(r"(?:async\s+)?function\s+([a-zA-Z0-9_]+)\s*\(", scripts))
        missing_fns = inline_fns - defined_fns
        assert not missing_fns, f"{name} inline handlers call undefined functions: {sorted(missing_fns)}"

        # Theme color-scheme & anti-slop checks
        lowered = text.lower()
        assert "color-scheme: dark;" in lowered, f"{name} missing color-scheme: dark"
        assert "color-scheme: light;" in lowered, f"{name} missing color-scheme: light"
        assert "upgrade pro" not in lowered, f"{name} contains forbidden 'Upgrade Pro' copy"
        assert not re.search(r"border-left\s*:\s*4px", lowered), f"{name} uses border-left: 4px"
        emoji_hits = [
            (hex(ord(ch)), ch)
            for ch in text
            if 0x1F300 <= ord(ch) <= 0x1FAFF or 0x2600 <= ord(ch) <= 0x27BF
        ]
        assert not emoji_hits, f"{name} contains emoji codepoints: {emoji_hits[:5]}"

    # 2. Frontend-specific layout, responsive <=480px rules, and anti-hardcoded-INR-copy checks
    app_layout_block = re.search(r"#app-layout\s*\{([^}]*)\}", frontend_html, re.DOTALL)
    assert app_layout_block is not None
    assert "overflow-x: clip" in app_layout_block.group(1)
    assert "overflow-x: hidden" not in app_layout_block.group(1)

    mobile_480_blocks = re.findall(
        r"@media\s*\(\s*max-width\s*:\s*480px\s*\)\s*\{(.*?)\n\}",
        frontend_html,
        re.DOTALL,
    )
    assert mobile_480_blocks, "frontend/index.html missing @media (max-width: 480px)"
    mobile_css = "\n".join(mobile_480_blocks)
    assert ".breadcrumb-root" in mobile_css and "display: none" in mobile_css
    assert "#topbar" in mobile_css

    assert "(INR Base)" not in frontend_html
    assert "₹0.00" not in frontend_html


# ===========================================================================
# R3: Frontend CURRENCY_CONFIG Parity, No Double-Conversion & Backend FX E2E
# ===========================================================================


def test_r3_frontend_currency_config_matches_backend_and_avoids_double_conversion(isolated_env):
    client = TestClient(app)
    backend_rates = get_rates_payload()["rates"]
    api_rates = client.get("/api/v1/fx/rates").json()["rates"]
    assert api_rates == backend_rates

    frontend_html = FRONTEND_HTML_PATH.read_text(encoding="utf-8")
    cfg_match = re.search(r"const CURRENCY_CONFIG\s*=\s*\{(.*?)\};", frontend_html, re.DOTALL)
    assert cfg_match is not None, "CURRENCY_CONFIG not found in frontend/index.html"
    cfg_body = cfg_match.group(1)

    parsed_rates: dict[str, Decimal] = {}
    for code, rate_str in re.findall(
        r"([A-Z]{3})\s*:\s*\{[^}]*rate\s*:\s*([0-9]+(?:\.[0-9]+)?)",
        cfg_body,
    ):
        parsed_rates[code] = Decimal(rate_str)

    assert set(parsed_rates.keys()) == set(backend_rates.keys())
    for code, expected_rate in backend_rates.items():
        assert parsed_rates[code] == Decimal(expected_rate), (
            f"Frontend rate for {code} ({parsed_rates[code]}) != backend ({expected_rate})"
        )

    # Verify frontend reads canonical INR (base_wallet_balance / normalizeRecordBaseInr / getItemInrAmount)
    # so dash.wallet_balance is NOT double-converted when state.currency != 'INR'.
    assert "dash.base_wallet_balance" in frontend_html
    assert "function normalizeRecordBaseInr" in frontend_html
    assert "function getItemInrAmount" in frontend_html
    assert "toCanonicalInr(dash.wallet_balance" in frontend_html
    assert "formatCurrency(getItemInrAmount(" in frontend_html
    assert "roundHalfUp2" in frontend_html


def test_r3_fx_across_payments_refunds_payouts_links_disputes_and_query_overrides(isolated_env):
    client = TestClient(app)
    _register_user(client, name="Karan Deshmukh", email="karan@bharatnodes.in")

    # 1. Invalid preferred_currency in settings returns 422
    bad_pref = client.patch("/api/v1/account/settings", json={"preferred_currency": "JPY"})
    assert bad_pref.status_code == 422

    # 2. Switch preferred currency to USD
    assert (
        client.patch("/api/v1/account/settings", json={"preferred_currency": "USD"}).status_code
        == 200
    )

    # 3. Create payment in USD (100.00 USD -> 8333.33 INR canonical)
    expected_inr = convert_amount(Decimal("100.00"), "USD", "INR")
    assert expected_inr == Decimal("8333.33")

    pay_resp = client.post(
        "/api/v1/payments/",
        headers={"Idempotency-Key": f"idem-fx-usd-{uuid.uuid4().hex[:8]}"},
        json={
            "amount": "100.00",
            "currency": "USD",
            "source_token": "tok_rupay_7711",
            "reference_id": f"ord_usd_{uuid.uuid4().hex[:8]}",
        },
    )
    assert pay_resp.status_code == 201, pay_resp.text
    pay_data = pay_resp.json()
    payment_id = pay_data["id"]
    assert pay_data["base_currency"] == "INR"
    assert Decimal(str(pay_data["base_amount"])) == expected_inr
    assert pay_data["currency"] == "USD"
    assert Decimal(str(pay_data["amount"])) == convert_amount(expected_inr, "INR", "USD")

    # Dashboard shows INR canonical wallet + USD converted display
    dash_after_pay = client.get("/api/v1/account/dashboard").json()
    assert Decimal(str(dash_after_pay["base_wallet_balance"])) == expected_inr
    assert dash_after_pay["currency"] == "USD"
    assert Decimal(str(dash_after_pay["wallet_balance"])) == convert_amount(
        expected_inr, "INR", "USD"
    )

    # 4. Partial refund in USD (25.00 USD -> 2083.33 INR)
    ref_usd_inr = convert_amount(Decimal("25.00"), "USD", "INR")
    ref_usd = client.post(
        f"/api/v1/payments/{payment_id}/refunds",
        headers={"Idempotency-Key": f"idem-ref-usd-{uuid.uuid4().hex[:8]}"},
        json={"amount": "25.00", "currency": "USD", "reason": "requested_by_customer"},
    )
    assert ref_usd.status_code == 201, ref_usd.text
    ref_usd_data = ref_usd.json()
    assert ref_usd_data["status"] == "PARTIALLY_REFUNDED"
    assert ref_usd_data["currency"] == "USD"
    assert ref_usd_data["base_currency"] == "INR"
    assert Decimal(str(ref_usd_data["base_amount_refunded"])) == ref_usd_inr

    # Partial refund in INR (500.00 INR) while user's preferred currency is USD
    ref_inr = client.post(
        f"/api/v1/payments/{payment_id}/refunds",
        headers={"Idempotency-Key": f"idem-ref-inr-{uuid.uuid4().hex[:8]}"},
        json={"amount": "500.00", "currency": "INR", "reason": "partial_adjustment"},
    )
    assert ref_inr.status_code == 201, ref_inr.text
    ref_inr_data = ref_inr.json()
    expected_total_ref_inr = ref_usd_inr + Decimal("500.00")
    assert Decimal(str(ref_inr_data["base_amount_refunded"])) == expected_total_ref_inr
    assert ref_inr_data["currency"] == "INR"
    assert Decimal(str(ref_inr_data["amount_refunded"])) == expected_total_ref_inr

    # Remaining wallet INR = expected_inr - expected_total_ref_inr
    expected_wallet_inr = expected_inr - expected_total_ref_inr
    dash_after_ref = client.get("/api/v1/account/dashboard").json()
    assert Decimal(str(dash_after_ref["base_wallet_balance"])) == expected_wallet_inr

    # 5. Payout in USD (10.00 USD -> 833.33 INR) + insufficient balance 422
    payout_inr = convert_amount(Decimal("10.00"), "USD", "INR")
    po_resp = client.post(
        "/api/v1/account/payouts",
        json={"amount": "10.00", "currency": "USD", "rail": "IMPS"},
    )
    assert po_resp.status_code == 201, po_resp.text
    po_data = po_resp.json()["payout"]
    assert po_data["currency"] == "USD"
    assert Decimal(str(po_data["amount"])) == convert_amount(payout_inr, "INR", "USD")
    assert Decimal(str(po_data["base_amount"])) == payout_inr

    expected_wallet_inr -= payout_inr
    assert (
        Decimal(str(po_resp.json()["dashboard"]["base_wallet_balance"])) == expected_wallet_inr
    )

    # Insufficient balance payout -> 422
    too_big_po = client.post(
        "/api/v1/account/payouts",
        json={"amount": "999999.00", "currency": "INR", "rail": "IMPS"},
    )
    assert too_big_po.status_code == 422

    # 6. Payment link & dispute in EUR -> stored in INR canonical & converted to user's USD display
    link_resp = client.post(
        "/api/v1/account/links",
        json={"amount": "22.00", "currency": "EUR", "title": "EUR Invoice"},
    )
    assert link_resp.status_code == 201, link_resp.text
    link_inr = convert_amount(Decimal("22.00"), "EUR", "INR")
    assert link_inr == Decimal("2000.00")
    link_obj = link_resp.json()["link"]
    assert link_obj["currency"] == "USD"
    assert Decimal(str(link_obj["base_amount"])) == link_inr
    assert Decimal(str(link_obj["amount"])) == convert_amount(link_inr, "INR", "USD")

    disp_resp = client.post(
        "/api/v1/account/disputes",
        json={
            "payment_id": payment_id,
            "amount": "11.00",
            "currency": "EUR",
            "reason": "FX settlement check",
        },
    )
    assert disp_resp.status_code == 201, disp_resp.text
    disp_inr = convert_amount(Decimal("11.00"), "EUR", "INR")
    assert disp_inr == Decimal("1000.00")
    disp_obj = disp_resp.json()["dispute"]
    assert disp_obj["currency"] == "USD"
    assert Decimal(str(disp_obj["base_amount"])) == disp_inr
    assert Decimal(str(disp_obj["amount"])) == convert_amount(disp_inr, "INR", "USD")

    # 7. ?currency= query overrides across dashboard, list, detail, ledger; invalid -> 400
    dash_gbp = client.get("/api/v1/account/dashboard", params={"currency": "GBP"}).json()
    assert dash_gbp["currency"] == "GBP"
    assert Decimal(str(dash_gbp["wallet_balance"])) == convert_amount(
        expected_wallet_inr, "INR", "GBP"
    )
    assert Decimal(str(dash_gbp["payment_links"][0]["amount"])) == convert_amount(
        link_inr, "INR", "GBP"
    )
    assert Decimal(str(dash_gbp["disputes"][0]["amount"])) == convert_amount(
        disp_inr, "INR", "GBP"
    )

    list_sgd = client.get("/api/v1/payments", params={"currency": "SGD"}).json()
    assert list_sgd["payments"][0]["currency"] == "SGD"
    assert Decimal(str(list_sgd["payments"][0]["amount"])) == convert_amount(
        expected_inr, "INR", "SGD"
    )

    detail_aed = client.get(f"/api/v1/payments/{payment_id}", params={"currency": "AED"}).json()
    assert detail_aed["currency"] == "AED"
    assert Decimal(str(detail_aed["amount"])) == convert_amount(expected_inr, "INR", "AED")

    ledger_eur = client.get(
        f"/api/v1/payments/{payment_id}/ledger", params={"currency": "EUR"}
    ).json()
    assert all(e["currency"] == "EUR" for e in ledger_eur["entries"])
    assert Decimal(str(ledger_eur["total"])) == Decimal("0.00")

    for bad_url in (
        "/api/v1/account/dashboard?currency=XYZ",
        "/api/v1/payments?currency=XYZ",
        f"/api/v1/payments/{payment_id}?currency=XYZ",
        f"/api/v1/payments/{payment_id}/ledger?currency=XYZ",
    ):
        assert client.get(bad_url).status_code == 400


# ===========================================================================
# R4: Theme Persistence & Validation
# ===========================================================================


def test_r4_account_settings_theme_persistence_and_validation(isolated_env):
    client = TestClient(app)
    _register_user(client, name="Meera Krishnan", email="meera@chennaipay.in")

    # Default is dark
    initial = client.get("/api/v1/account/settings").json()
    assert initial["settings"]["theme"] == "dark"

    # Switch to light and verify persistence on settings + dashboard
    res_light = client.patch("/api/v1/account/settings", json={"theme": "light"})
    assert res_light.status_code == 200
    assert res_light.json()["settings"]["theme"] == "light"
    assert client.get("/api/v1/account/settings").json()["settings"]["theme"] == "light"
    assert client.get("/api/v1/account/dashboard").json()["user"]["theme"] == "light"

    # Switch back to dark
    res_dark = client.patch("/api/v1/account/settings", json={"theme": "dark"})
    assert res_dark.status_code == 200
    assert res_dark.json()["settings"]["theme"] == "dark"

    # Invalid theme rejected with 422
    res_bad = client.patch("/api/v1/account/settings", json={"theme": "copper"})
    assert res_bad.status_code == 422


# ===========================================================================
# R5: Auth, Cross-User IDOR, Admin Security, Activity Logs, Middleware & DB
# ===========================================================================


def test_r5_unauthenticated_and_cross_user_idor_protection(isolated_env):
    client_a = TestClient(app)
    client_b = TestClient(app)
    anon = TestClient(app)

    _register_user(client_a, name="User A", email="user.a@pay.in")
    _register_user(client_b, name="User B", email="user.b@pay.in")

    # User B creates a captured payment
    pay_b = client_b.post(
        "/api/v1/payments/",
        headers={"Idempotency-Key": f"idem-idor-{uuid.uuid4().hex[:8]}"},
        json={
            "amount": "1200.00",
            "currency": "INR",
            "source_token": "tok_rupay_3322",
            "reference_id": f"ord_b_{uuid.uuid4().hex[:8]}",
        },
    )
    assert pay_b.status_code == 201
    b_payment_id = pay_b.json()["id"]

    # Unauthenticated access to payments (POST & GET), detail, ledger, and refunds -> 401
    assert (
        anon.post(
            "/api/v1/payments/",
            headers={"Idempotency-Key": f"idem-anon-pay-{uuid.uuid4().hex[:8]}"},
            json={
                "amount": "100.00",
                "currency": "INR",
                "source_token": "tok_rupay_1111",
                "reference_id": f"ord_anon_{uuid.uuid4().hex[:8]}",
            },
        ).status_code
        == 401
    )
    assert anon.get("/api/v1/payments").status_code == 401
    assert anon.get(f"/api/v1/payments/{b_payment_id}").status_code == 401
    assert anon.get(f"/api/v1/payments/{b_payment_id}/ledger").status_code == 401
    assert (
        anon.post(
            f"/api/v1/payments/{b_payment_id}/refunds",
            headers={"Idempotency-Key": f"idem-anon-ref-{uuid.uuid4().hex[:8]}"},
            json={"amount": "100.00"},
        ).status_code
        == 401
    )

    # Cross-user IDOR: User A accessing/refunding User B's payment -> 403
    assert client_a.get(f"/api/v1/payments/{b_payment_id}").status_code == 403
    assert client_a.get(f"/api/v1/payments/{b_payment_id}/ledger").status_code == 403
    assert (
        client_a.post(
            f"/api/v1/payments/{b_payment_id}/refunds",
            headers={"Idempotency-Key": f"idem-idor-ref-{uuid.uuid4().hex[:8]}"},
            json={"amount": "100.00"},
        ).status_code
        == 403
    )

    # User A's payment list does not include User B's payment
    assert client_a.get("/api/v1/payments").json()["payments"] == []


def test_r5_auth_edge_cases_decoy_sqladmin_and_full_activity_audit(isolated_env):
    user_client = TestClient(app)
    admin_client = TestClient(app)

    # Duplicate email registration -> 409
    _register_user(user_client, name="Siddharth Rao", email="sid@raopay.in", password="Password!123")
    dup_resp = user_client.post(
        "/api/v1/auth/register",
        json={
            "name": "Siddharth Clone",
            "email": "sid@raopay.in",
            "password": "Password!123",
            "phone": "9811122334",
            "role": "consumer",
        },
    )
    assert dup_resp.status_code == 409

    # Wrong password -> 401
    wrong_pw = user_client.post(
        "/api/v1/auth/login",
        json={"email": "sid@raopay.in", "password": "WrongPassword!"},
    )
    assert wrong_pw.status_code == 401

    # Non-ASCII admin passkey/username -> 401 (never 500)
    non_ascii_admin = admin_client.post(
        f"{settings.ADMIN_SECRET_PATH}/login",
        json={"username": "admin_अजय", "passkey": "गुप्त_पासकी_2026"},
    )
    assert non_ascii_admin.status_code == 401

    # /sqladmin decoy -> 404
    assert user_client.get("/sqladmin").status_code == 404
    assert user_client.get("/sqladmin/users").status_code == 404

    # Authenticate admin cleanly
    assert (
        admin_client.post(
            f"{settings.ADMIN_SECRET_PATH}/login",
            json={"username": settings.ADMIN_USERNAME, "passkey": settings.ADMIN_PASSKEY},
        ).status_code
        == 200
    )

    # Exercise all remaining tracked user activities
    pay_resp = user_client.post(
        "/api/v1/payments/",
        headers={"Idempotency-Key": f"idem-act-{uuid.uuid4().hex[:8]}"},
        json={
            "amount": "2000.00",
            "currency": "INR",
            "source_token": "tok_rupay_5544",
            "reference_id": f"ord_act_{uuid.uuid4().hex[:8]}",
        },
    )
    assert pay_resp.status_code == 201
    payment_id = pay_resp.json()["id"]

    # Refund
    assert (
        user_client.post(
            f"/api/v1/payments/{payment_id}/refunds",
            headers={"Idempotency-Key": f"idem-act-ref-{uuid.uuid4().hex[:8]}"},
            json={"amount": "150.00", "reason": "partial_refund"},
        ).status_code
        == 201
    )

    # Card add, toggle-lock, delete
    card_resp = user_client.post(
        "/api/v1/account/cards",
        json={"network": "RuPay", "last4": "4242", "expiry": "11/29", "bank": "HDFC Bank"},
    )
    assert card_resp.status_code == 201
    card_id = card_resp.json()["card"]["id"]
    assert user_client.post(f"/api/v1/account/cards/{card_id}/toggle-lock").status_code == 200
    assert user_client.delete(f"/api/v1/account/cards/{card_id}").status_code == 200

    # VPA link
    assert (
        user_client.post(
            "/api/v1/account/vpas",
            json={"vpa": "siddharth@okhdfcbank", "bank": "HDFC Bank", "primary": True},
        ).status_code
        == 201
    )

    # Payment link
    assert (
        user_client.post(
            "/api/v1/account/links",
            json={"amount": "450.00", "currency": "INR", "title": "Consult Fee"},
        ).status_code
        == 201
    )

    # Dispute
    assert (
        user_client.post(
            "/api/v1/account/disputes",
            json={
                "payment_id": payment_id,
                "amount": "100.00",
                "currency": "INR",
                "reason": "Duplicate charge check",
            },
        ).status_code
        == 201
    )

    # Settings theme + profile update
    assert (
        user_client.patch(
            "/api/v1/account/settings",
            json={"theme": "light", "timezone": "Asia/Kolkata"},
        ).status_code
        == 200
    )

    overview = admin_client.get(f"{settings.ADMIN_SECRET_PATH}/api/overview", params={"limit": 200}).json()
    recorded_actions = {a["action"] for a in overview["activities"]}
    expected_actions = {
        "USER_REGISTERED",
        "MERCHANT_ONBOARDING_COMPLETED",
        "PAYMENT_CREATED",
        "REFUND_ISSUED",
        "CARD_ADDED",
        "CARD_LOCK_TOGGLED",
        "CARD_REMOVED",
        "VPA_LINKED",
        "PAYMENT_LINK_CREATED",
        "DISPUTE_RAISED",
        "SETTINGS_THEME_UPDATED",
        "SETTINGS_UPDATED",
    }
    assert expected_actions.issubset(recorded_actions), (
        f"Missing recorded actions: {expected_actions - recorded_actions}"
    )


def test_r5_correlation_id_and_cors_rejects_untrusted_origin(isolated_env):
    client = TestClient(app)

    # X-Correlation-ID generated automatically and echoed when provided
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.headers.get("X-Correlation-ID")

    custom_cid = "corr-e2e-trace-9911"
    resp_echo = client.get("/health", headers={"X-Correlation-ID": custom_cid})
    assert resp_echo.headers.get("X-Correlation-ID") == custom_cid

    # CORS rejects untrusted origin https://evil.example
    evil_preflight = client.options(
        "/api/v1/payments/",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "Content-Type",
        },
    )
    assert evil_preflight.headers.get("access-control-allow-origin") != "https://evil.example"

    evil_get = client.get("/api/v1/fx/rates", headers={"Origin": "https://evil.example"})
    assert evil_get.status_code == 200
    assert evil_get.headers.get("access-control-allow-origin") != "https://evil.example"


def test_r5_webhook_gateway_succeeds_in_sqlite_fallback_mode(isolated_env):
    client = TestClient(app)
    _register_user(client, name="Webhook Merchant", email="wh.merchant@pay.in")

    # Insert a PENDING payment directly via SQLite UoW so webhook transitions it to CAPTURED
    async def _seed_pending_payment() -> tuple[str, str]:
        uow_factory = await db_session.resolve_uow_factory()
        pid = str(uuid.uuid4())
        tx_id = f"ord_wh_sqlite_{uuid.uuid4().hex[:8]}"
        now = datetime.now(timezone.utc)
        agg = PaymentAggregate(
            payment_id=pid,
            transaction_id=tx_id,
            idempotency_key=f"idem_wh_{uuid.uuid4().hex[:8]}",
            amount=Decimal("500.00"),
            currency="INR",
            status=PaymentStatus.PENDING,
            gateway_ref=f"gw_wh_{uuid.uuid4().hex[:8]}",
            created_at=now,
            updated_at=now,
        )
        async with uow_factory() as uow:
            await uow.payments.add(agg)
            await uow.commit()
        return pid, tx_id

    payment_id, tx_id = asyncio.run(_seed_pending_payment())

    body_dict = {"reference_id": tx_id, "status": "CAPTURED"}
    raw_body = json.dumps(body_dict).encode("utf-8")
    ts = str(int(time.time()))
    sig = _compute_hmac(raw_body, ts)

    wh_resp = client.post(
        "/api/v1/webhooks/gateway",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-Gateway-Timestamp": ts,
            "X-Gateway-Signature": sig,
        },
    )
    assert wh_resp.status_code == 200, wh_resp.text
    wh_data = wh_resp.json()
    assert wh_data["status"] == "ok"
    assert wh_data["payment_id"] == payment_id
    assert wh_data["already_resolved"] is False

    # Replay webhook -> 200 with already_resolved=True
    replay_resp = client.post(
        "/api/v1/webhooks/gateway",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-Gateway-Timestamp": ts,
            "X-Gateway-Signature": sig,
        },
    )
    assert replay_resp.status_code == 200
    assert replay_resp.json()["already_resolved"] is True


@pytest.mark.asyncio
async def test_sqlalchemy_payment_repository_lock_by_id_handles_non_uuid_safely():
    mock_session = AsyncMock()
    repo = SqlAlchemyPaymentRepository(mock_session)

    # Non-UUID reference must return None immediately without issuing DB query
    assert hasattr(repo, "lock_by_id")
    res_non_uuid = await repo.lock_by_id("not-a-valid-uuid-reference")
    assert res_non_uuid is None
    mock_session.execute.assert_not_called()

    # Valid UUID executes query and returns None if not found
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = None
    mock_session.execute.return_value = mock_result
    res_missing = await repo.lock_by_id(str(uuid.uuid4()))
    assert res_missing is None
    mock_session.execute.assert_called_once()
