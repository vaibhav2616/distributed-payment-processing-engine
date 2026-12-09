"""
tests/presentation/api/v1/test_ui_compliance.py
-------------------------------------------------
Programmatic UI/CSS/JS compliance checks for frontend/index.html and
presentation/templates/admin.html covering R1 through R5 invariants.
"""
from __future__ import annotations

import html as html_lib
import re
from pathlib import Path

from fastapi.testclient import TestClient

from main import app
from presentation.api.v1.schemas import ALLOWED_PUBLIC_TELEMETRY_ACTIONS

ROOT_DIR = Path(__file__).resolve().parents[4]
FRONTEND_HTML_PATH = ROOT_DIR / "frontend" / "index.html"
ADMIN_HTML_PATH = ROOT_DIR / "presentation" / "templates" / "admin.html"


def _check_balanced_tags(html: str, tag: str) -> None:
    pattern = re.compile(rf"<\s*(/)?\s*{tag}(\s+[^>]*)?>", re.IGNORECASE)
    depth = 0
    excess_closes = 0
    for is_closing, _ in pattern.findall(html):
        if not is_closing:
            depth += 1
        elif depth == 0:
            excess_closes += 1
        else:
            depth -= 1
    assert depth == 0, f"Unclosed <{tag}> tags: {depth}"
    assert excess_closes == 0, f"Excess </{tag}> tags: {excess_closes}"


def _extract_script_blocks(html: str) -> list[str]:
    return re.findall(r"<script\b[^>]*>(.*?)</script>", html, re.IGNORECASE | re.DOTALL)


def test_r1_home_active_and_zero_soundbox_or_retail_slop():
    client = TestClient(app)
    root_resp = client.get("/")
    assert root_resp.status_code == 200
    html = root_resp.text
    assert '<body data-portal="auth"' in html
    assert '<section class="page active" id="page-auth-hub">' in html
    assert '<section class="page" id="page-home">' in html
    assert '<section class="page active" id="page-home">' not in html
    assert "Distributed Payment Processing Engine" in html

    home_resp = client.get("/portal/home")
    assert home_resp.status_code == 200
    assert '<body data-portal="home"' in home_resp.text

    forbidden_copy = (
        "Soundbox",
        "Nike Store",
        "Google One",
        "Klarna",
        "Bluedart",
        "Soundgear",
    )
    lowered = html.lower()
    for term in forbidden_copy:
        assert term.lower() not in lowered, f"Forbidden R1 retail/soundbox copy found: {term!r}"


def test_r2_matte_obsidian_bento_tokens_structure_and_responsive_css():
    frontend_html = FRONTEND_HTML_PATH.read_text(encoding="utf-8")
    admin_html = ADMIN_HTML_PATH.read_text(encoding="utf-8")

    for name, html in (("frontend/index.html", frontend_html), ("admin.html", admin_html)):
        lowered = html.lower()
        assert "#09090b" in lowered, f"{name} missing Matte Obsidian shell token #09090B"
        assert "#101013" in lowered, f"{name} missing Matte Obsidian canvas token #101013"
        assert "#ff551a" in lowered, f"{name} missing signature ember accent #FF551A"

        assert "upgrade pro" not in lowered, f"{name} contains forbidden 'Upgrade Pro' slop"
        assert not re.search(r"border-left\s*:\s*4px", lowered), f"{name} uses forbidden border-left: 4px"

        # Zero emoji codepoints in UI markup
        emoji_hits = [
            (hex(ord(ch)), ch)
            for ch in html
            if 0x1F300 <= ord(ch) <= 0x1FAFF or 0x2600 <= ord(ch) <= 0x27BF
        ]
        assert not emoji_hits, f"{name} contains emoji codepoints: {emoji_hits[:5]}"

        # Balanced <div> and <script> tags
        _check_balanced_tags(html, "div")
        _check_balanced_tags(html, "script")
        scripts = _extract_script_blocks(html)
        assert scripts, f"{name} has no <script> block"
        for idx, script_body in enumerate(scripts):
            assert script_body.strip(), f"{name} <script> block #{idx} is empty"

        # Responsive CSS & table horizontal-scroll guards
        assert "@media" in html, f"{name} missing responsive @media rules"
        assert re.search(r"\.table-wrap\s*\{[^}]*overflow-x\s*:\s*auto", html, re.DOTALL), (
            f"{name} missing .table-wrap {{ overflow-x: auto }}"
        )
        assert not re.search(r"body\s*\{[^}]*overflow\s*:\s*hidden", html, re.IGNORECASE | re.DOTALL), (
            f"{name} must not lock body with overflow: hidden"
        )

        # Every <table> must sit inside a .table-wrap container
        for m in re.finditer(r"<table\b", html, re.IGNORECASE):
            preceding = html[max(0, m.start() - 160) : m.start()]
            assert "table-wrap" in preceding, f"{name} has a <table> not wrapped in .table-wrap"


def test_r3_india_first_banks_and_zero_foreign_personas():
    frontend_html = FRONTEND_HTML_PATH.read_text(encoding="utf-8")
    admin_html = ADMIN_HTML_PATH.read_text(encoding="utf-8")

    for bank in (
        "HDFC Bank",
        "ICICI Bank",
        "State Bank of India",
        "Axis Bank",
        "Kotak Mahindra Bank",
    ):
        assert bank in frontend_html, f"Expected India-first bank {bank!r} in frontend/index.html"

    forbidden_foreign = (
        "Chase",
        "Alex Morgan",
        "Alice Smith",
        "Lucas Bennett",
        "US-EIN",
        "acme-corp",
        "paris-tech",
        "T+2 rolling ACH",
    )
    combined = f"{frontend_html}\n{admin_html}".lower()
    for term in forbidden_foreign:
        assert term.lower() not in combined, f"Forbidden foreign bank/persona found: {term!r}"


def test_r4_strictly_light_and_dark_themes_no_copper_or_mismatch_styles():
    frontend_html = FRONTEND_HTML_PATH.read_text(encoding="utf-8")
    admin_html = ADMIN_HTML_PATH.read_text(encoding="utf-8")

    for name, html in (("frontend/index.html", frontend_html), ("admin.html", admin_html)):
        lowered = html.lower()
        assert '[data-theme="dark"]' in lowered or 'data-theme="dark"' in lowered
        assert '[data-theme="light"]' in lowered
        assert "copper" not in lowered, f"{name} references forbidden 'copper' theme"
        assert "#faebe3" not in lowered, f"{name} contains theme-mismatch color #faebe3"
        assert "#07080a" not in lowered, f"{name} contains theme-mismatch color #07080a"
        assert not re.search(r"background\s*:\s*#f3f4f6", lowered), (
            f"{name} contains hardcoded light-only inline background:#f3f4f6"
        )


def test_r5_auth_gate_and_empty_state_without_mock_fallback():
    html = FRONTEND_HTML_PATH.read_text(encoding="utf-8")
    assert 'id="page-auth-hub"' in html
    assert "PROTECTED_PAGES" in html
    assert "if (PROTECTED_PAGES.has(pageId) && !isAuthenticated())" in html
    assert "pageId = 'page-auth-hub';" in html
    assert "resetWorkspaceArrays()" in html
    assert "No transactions yet" in html


def test_r6_responsive_topbar_and_ux_polish_invariants():
    html = FRONTEND_HTML_PATH.read_text(encoding="utf-8")

    # 1. Role mode switcher uses .is-visible class without inline style override conflict
    assert not re.search(r'<div[^>]*id="role-mode-switcher"[^>]*style=', html)
    assert "modeSwitcher.style.display" not in html
    assert "modeSwitcher.classList.add('is-visible')" in html
    assert "modeSwitcher.classList.remove('is-visible')" in html
    assert re.search(
        r"\.mode-context-switcher\s*\{[^}]*display\s*:\s*none", html, re.DOTALL
    )
    assert re.search(
        r"\.mode-context-switcher\.is-visible\s*\{[^}]*display\s*:\s*inline-flex",
        html,
        re.DOTALL,
    )

    # 2. Responsive topbar media queries for <=1120px, <=900px, and <=480px
    media_1120 = re.findall(
        r"@media\s*\(\s*max-width\s*:\s*1120px\s*\)\s*\{(.*?)\n\}", html, re.DOTALL
    )
    assert media_1120
    css_1120 = "\n".join(media_1120)
    assert ".breadcrumb-root" in css_1120
    assert ".breadcrumb-sep" in css_1120
    assert "display: none" in css_1120
    assert ".breadcrumb-current" in css_1120
    assert "text-overflow: ellipsis" in css_1120

    media_900 = re.findall(
        r"@media\s*\(\s*max-width\s*:\s*900px\s*\)\s*\{(.*?)\n\}", html, re.DOTALL
    )
    media_900_css = "\n".join(media_900)
    assert ".mode-context-switcher.is-visible" in media_900_css
    assert "display: none !important" in media_900_css

    media_480 = re.findall(
        r"@media\s*\(\s*max-width\s*:\s*480px\s*\)\s*\{(.*?)\n\}", html, re.DOTALL
    )
    assert media_480
    css_480 = "\n".join(media_480)
    assert "#mobile-menu-btn { width: 32px; height: 32px; }" in css_480
    assert ".topbar-right-wrap { gap: 4px; }" in css_480
    assert ".btn-topbar-action { width: 28px; height: 28px;" in css_480
    assert ".user-profile-badge { height: 28px;" in css_480
    assert ".cta-full { display: none; }" in css_480
    assert ".cta-short { display: inline; }" in css_480
    assert ".notifications-popover" in css_480
    assert ".user-dropdown-popover" in css_480

    media_640 = re.findall(
        r"@media\s*\(\s*max-width\s*:\s*640px\s*\)\s*\{(.*?)\n\}", html, re.DOTALL
    )
    assert media_640
    css_640 = "\n".join(media_640)
    assert ".notifications-popover" in css_640
    assert "position: fixed;" in css_640

    media_1240 = re.findall(
        r"@media\s*\(\s*max-width\s*:\s*1240px\s*\)\s*\{(.*?)\n\}", html, re.DOTALL
    )
    assert media_1240

    # 3. Escape key closes modals, popovers, drawer, and mobile sidebar
    keydown_match = re.search(
        r"document\.addEventListener\(\s*'keydown'\s*,\s*\(e\)\s*=>\s*\{(.*?)\n\}\);",
        html,
        re.DOTALL,
    )
    assert keydown_match is not None
    keydown_body = keydown_match.group(1)
    assert "e.key === 'Escape'" in keydown_body
    assert ".modal-overlay.active" in keydown_body
    assert "notifications-popover" in keydown_body
    assert "closeUserProfileDropdown()" in keydown_body
    assert "closeDrawer()" in keydown_body
    assert "toggleMobileMenu(false)" in keydown_body

    # 4. Clickable dispute tracker rows and safe openDisputeDrawer implementation
    tracker_match = re.search(
        r"function renderRefundTracker\(\)\s*\{(.*?)\n\}", html, re.DOTALL
    )
    assert tracker_match is not None
    assert "openDisputeDrawer(" in tracker_match.group(1)
    assert "'disp_' + idx" in tracker_match.group(1)

    dispute_drawer_match = re.search(
        r"function openDisputeDrawer\(disputeId\)\s*\{(.*?)\n\}", html, re.DOTALL
    )
    assert dispute_drawer_match is not None
    dispute_drawer_body = dispute_drawer_match.group(1)
    assert "formatCurrency(getItemInrAmount(d))" in dispute_drawer_body
    assert "Arbitration Lifecycle" in dispute_drawer_body
    assert "renderDisputeArbitrationSummary(d)" in dispute_drawer_body
    assert "escapeAttr(rawId) === disputeId" in dispute_drawer_body
    assert "escapeHtml(" in html.split("function renderDisputeArbitrationSummary(d)")[1].split("\n}")[0]

    close_drawer_body = html.split("function closeDrawer()")[1].split("\n}")[0]
    assert "state.selectedPayment = null;" in close_drawer_body
    assert "state.selectedDispute = null;" in close_drawer_body

    # 5. Sidebar search hides empty .nav-section-label and .nav-group-items groups
    search_match = re.search(
        r"function handleSidebarSearch\(q\)\s*\{(.*?)\n\}", html, re.DOTALL
    )
    assert search_match is not None
    search_body = search_match.group(1)
    assert ".nav-section-label" in search_body
    assert "nav-group-items" in search_body
    assert ".nav-item[data-page]" in search_body
    assert "label.style.display" in search_body
    assert "group.style.display" in search_body


def test_stage2_ui_navigation_validation_onboarding_and_demo_gating():
    frontend_html = FRONTEND_HTML_PATH.read_text(encoding="utf-8")
    admin_html = ADMIN_HTML_PATH.read_text(encoding="utf-8")

    # 1. Industry sidebar tab labels inside <nav id="sidebar">
    sidebar_match = re.search(
        r'<nav\b[^>]*id="sidebar"[^>]*>(.*?)</nav>',
        frontend_html,
        re.IGNORECASE | re.DOTALL,
    )
    assert sidebar_match is not None, "Missing <nav id='sidebar'> in frontend/index.html"
    raw_labels = re.findall(
        r'<span\s+class="nav-item-label"[^>]*>(.*?)</span>',
        sidebar_match.group(1),
        re.IGNORECASE | re.DOTALL,
    )
    sidebar_labels = {html_lib.unescape(lbl).strip() for lbl in raw_labels}
    expected_sidebar_labels = {
        "Overview",
        "Transactions",
        "Payment Links",
        "Settlements",
        "Virtual Terminal",
        "Payment Methods",
        "Checkout",
        "Disputes & Refunds",
        "Become a Merchant",
        "Ledger & Audit",
        "Gateway Health",
        "Developers",
        "API Reference",
    }
    missing_labels = expected_sidebar_labels - sidebar_labels
    assert not missing_labels, f"Missing industry sidebar labels: {missing_labels}"

    # 2. Matte Obsidian + Brushed Ember palette colors
    frontend_lower = frontend_html.lower()
    admin_lower = admin_html.lower()
    for token in ("#0a0a0c", "#0f0f12", "#ff5b1b", "#eb430d"):
        assert token in frontend_lower, f"frontend/index.html missing palette token {token.upper()}"
    for token in ("#09090b", "#101013", "#ff551a", "#ff5b1b", "#eb430d"):
        assert token in admin_lower, f"admin.html missing palette token {token.upper()}"

    # 3. Consumer-first onboarding, password validation UI, demo gating, and zero hardcoded synthetic literals
    assert "reg-is-merchant" not in frontend_html
    assert 'id="reg-password-checklist"' in frontend_html
    assert 'id="demo-request-form"' in frontend_html
    assert 'id="page-merchant-onboarding"' in frontend_html
    assert ".merchant-only-el" in frontend_html
    assert ".consumer-only-el" in frontend_html
    for synthetic_literal in (
        "usr_merchant_bharat",
        "usr_consumer_aarav",
        "aarav.sharma@okhdfcbank",
    ):
        assert synthetic_literal not in frontend_html, (
            f"Hardcoded synthetic literal {synthetic_literal!r} leaked into frontend/index.html"
        )

    # 4. Admin demo access management panel & KPI tile
    assert 'id="demo-requests-section"' in admin_html
    assert 'id="metric-pending-demo-requests"' in admin_html


def test_stage_c_auth_entry_demo_drawer_and_telemetry_wiring():
    frontend_html = FRONTEND_HTML_PATH.read_text(encoding="utf-8")

    # 1. Auth portal isolation CSS hides workspace chrome on initial auth screen
    assert '[data-portal="auth"] #sidebar' in frontend_html
    assert '[data-portal="auth"] #topbar' in frontend_html

    # 2. Redesigned Login/Signup section holds banner, expandable drawer, theme toggle, and strength bar
    auth_hub_match = re.search(
        r'<section\s+class="page active"\s+id="page-auth-hub">(.*?)</section>',
        frontend_html,
        re.IGNORECASE | re.DOTALL,
    )
    assert auth_hub_match is not None, "Missing active #page-auth-hub section in frontend/index.html"
    auth_hub_html = auth_hub_match.group(1)

    assert 'id="demo-access-banner"' in auth_hub_html
    assert 'id="btn-open-demo-banner"' in auth_hub_html
    assert 'aria-controls="demo-notification-drawer"' in auth_hub_html
    assert "toggleDemoRequestDrawer('request')" in auth_hub_html
    assert 'id="demo-notification-drawer"' in auth_hub_html
    assert 'id="demo-request-form"' in auth_hub_html
    assert 'id="demo-status-panel"' in auth_hub_html
    assert 'id="auth-theme-toggle-btn"' in auth_hub_html
    assert 'onclick="toggleTheme()"' in auth_hub_html
    assert 'id="reg-pw-strength-bar"' in auth_hub_html

    # 3. JS controllers wire the auth screen controls cleanly
    assert "document.getElementById('auth-theme-toggle-btn')" in frontend_html
    assert "document.getElementById('reg-pw-strength-bar')" in frontend_html
    assert "document.getElementById('btn-open-demo-banner')" in frontend_html
    assert "document.getElementById('demo-notification-drawer')" in frontend_html
    assert "document.getElementById('demo-access-banner')" in frontend_html

    # 4. Pre-auth telemetry wiring & cross-layer action allowlist parity with schemas.py
    log_activity_match = re.search(
        r"function logActivity\(action, extraMeta = \{\}\)\s*\{(.*?)\n\}",
        frontend_html,
        re.DOTALL,
    )
    assert log_activity_match is not None, "Missing logActivity() helper in frontend/index.html"
    log_activity_body = log_activity_match.group(1)
    assert "/api/v1/telemetry/event" in log_activity_body
    assert "method: 'POST'" in log_activity_body
    assert "ALLOWED_PUBLIC_TELEMETRY_ACTIONS.has(safeAction)" in log_activity_body

    js_actions_match = re.search(
        r"const ALLOWED_PUBLIC_TELEMETRY_ACTIONS\s*=\s*new Set\(\[(.*?)\]\);",
        frontend_html,
        re.DOTALL,
    )
    assert js_actions_match is not None, "Missing ALLOWED_PUBLIC_TELEMETRY_ACTIONS in frontend/index.html"
    frontend_actions = set(re.findall(r"'([^']+)'", js_actions_match.group(1)))
    assert frontend_actions == ALLOWED_PUBLIC_TELEMETRY_ACTIONS

    for preauth_call in (
        "logActivity('auth_view_loaded'",
        "logActivity('auth_tab_switched'",
        "logActivity('demo_banner_clicked'",
        "logActivity('demo_request_opened'",
        "logActivity('demo_status_polled'",
    ):
        assert preauth_call in frontend_html, f"Missing pre-auth telemetry call: {preauth_call}"
