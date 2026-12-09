"""
main.py
--------
FastAPI application factory.

Middleware registration order (outermost → innermost):
  CORSMiddleware
  TraceIdMiddleware       ← sets X-Correlation-ID / trace context first
  IdempotencyMiddleware   ← restricted strictly to /api/v1/payments* POSTs
"""
from __future__ import annotations

import asyncio
import html
import json
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from application.services.seed import seed_synthetic_accounts_postgres
from application.workers.outbox_relay import poll_outbox_events
from core.config import settings
from core.logging import configure_logging
from infrastructure.database import session as db_session
from infrastructure.messaging.kafka_producer import kafka_producer
from infrastructure.telemetry.context import TraceIdMiddleware
from presentation.api.v1.account import activity_router as activity_v1_router
from presentation.api.v1.account import router as account_v1_router
from presentation.api.v1.admin_hidden import create_admin_hidden_router
from presentation.api.v1.auth import fx_router as fx_v1_router
from presentation.api.v1.auth import router as auth_v1_router
from presentation.api.v1.payments import router as payments_v1_router
from presentation.api.v1.refunds import router as refunds_v1_router
from presentation.api.v1.webhooks import router as webhooks_v1_router
from presentation.middleware import (
    IdempotencyMiddleware,
    register_exception_handlers,
)

_DECOY_ADMIN_ROUTES: tuple[str, ...] = (
    "/admin",
    "/administrator",
    "/console",
    "/admin-console",
    "/portal/admin",
    "/sqladmin",
    "/dev",
    "/developer",
    "/ops",
    "/sre",
)

_DOCS_THEME_CSS = """
    :root,
    [data-theme="dark"] {
      --bg-shell: #09090B;
      --bg-canvas: #101013;
      --bg-card: #18181B;
      --bg-card-solid: #151518;
      --bg-topbar: rgba(16, 16, 19, 0.92);
      --border-hairline: rgba(255, 255, 255, 0.08);
      --border-strong: rgba(255, 255, 255, 0.2);
      --text-primary: #FAFAFA;
      --text-secondary: #A1A1AA;
      --accent: #FF551A;
      --accent-hover: #FF6B2C;
      --pill-bg: rgba(255, 85, 26, 0.14);
      --pill-border: rgba(255, 85, 26, 0.34);
      --pill-text: #FF7A47;
      color-scheme: dark;
    }
    [data-theme="light"] {
      --bg-shell: #F4F4F5;
      --bg-canvas: #FAFAFA;
      --bg-card: #FFFFFF;
      --bg-card-solid: #FFFFFF;
      --bg-topbar: rgba(250, 250, 250, 0.94);
      --border-hairline: #E4E4E7;
      --border-strong: #CBD5E1;
      --text-primary: #0F172A;
      --text-secondary: #475569;
      --accent: #FF551A;
      --accent-hover: #FF6B2C;
      --pill-bg: rgba(255, 85, 26, 0.10);
      --pill-border: rgba(255, 85, 26, 0.28);
      --pill-text: #D93808;
      color-scheme: light;
    }
    * { box-sizing: border-box; }
    html, body {
      margin: 0;
      padding: 0;
      min-height: 100vh;
      background: var(--bg-shell);
      color: var(--text-primary);
      font-family: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    }
    .bento-topbar {
      position: sticky;
      top: 0;
      z-index: 50;
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 12px 16px;
      padding: 12px 24px;
      background: var(--bg-topbar);
      backdrop-filter: blur(12px);
      border-bottom: 1px solid var(--border-hairline);
    }
    .bento-brand {
      display: flex;
      align-items: center;
      gap: 12px;
      font-weight: 700;
      font-size: 15px;
      letter-spacing: -0.02em;
      color: var(--text-primary);
    }
    .bento-mark {
      width: 32px;
      height: 32px;
      border-radius: 9px;
      background: linear-gradient(135deg, #FF6B2C 0%, #FF551A 45%, #D93808 100%);
      display: inline-flex;
      align-items: center;
      justify-content: center;
      color: #FFFFFF;
      font-weight: 800;
      font-size: 14px;
    }
    .bento-pill {
      padding: 3px 10px;
      border-radius: 999px;
      background: var(--pill-bg);
      border: 1px solid var(--pill-border);
      color: var(--pill-text);
      font-size: 11px;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.04em;
    }
    .bento-nav {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 10px;
    }
    .bento-link {
      display: inline-flex;
      align-items: center;
      height: 34px;
      padding: 0 14px;
      border-radius: 9px;
      font-size: 13px;
      font-weight: 600;
      text-decoration: none;
      color: var(--text-primary);
      background: var(--bg-card);
      border: 1px solid var(--border-hairline);
      cursor: pointer;
      font-family: inherit;
    }
    .bento-link:hover { border-color: var(--border-strong); }
    .bento-cta {
      background: var(--accent);
      border-color: transparent;
      color: #FFFFFF;
    }
    .bento-cta:hover { background: var(--accent-hover); border-color: transparent; }
    .bento-container {
      max-width: 1280px;
      margin: 24px auto;
      padding: 16px;
      background: var(--bg-canvas);
      border: 1px solid var(--border-hairline);
      border-radius: 18px;
    }
    @media (max-width: 640px) {
      .bento-topbar { padding: 12px 16px; }
      .bento-container { margin: 12px; padding: 10px; border-radius: 14px; max-width: calc(100% - 24px); }
    }
    #swagger-ui,
    #redoc-container {
      overflow-x: auto;
      max-width: 100%;
    }
"""

_DOCS_THEME_SCRIPT = """
  <script>
    (function () {
      function resolveInitialTheme() {
        try {
          var params = new URLSearchParams(window.location.search);
          var q = params.get("theme");
          if (q === "light" || q === "dark") return q;
          var saved = localStorage.getItem("dppe_theme") || localStorage.getItem("paymentengine_theme");
          if (saved === "light" || saved === "dark") return saved;
        } catch (e) {}
        return document.documentElement.getAttribute("data-theme") || "dark";
      }
      function applyTheme(theme) {
        var normalized = theme === "light" ? "light" : "dark";
        document.documentElement.setAttribute("data-theme", normalized);
        var btn = document.getElementById("docs-theme-toggle");
        if (btn) {
          btn.textContent = normalized === "dark" ? "Light Theme" : "Dark Theme";
          btn.setAttribute("aria-label", "Switch to " + (normalized === "dark" ? "light" : "dark") + " theme");
        }
        try {
          localStorage.setItem("dppe_theme", normalized);
          localStorage.setItem("paymentengine_theme", normalized);
        } catch (e) {}
        if (typeof window.onDppeThemeChange === "function") {
          window.onDppeThemeChange(normalized);
        }
      }
      applyTheme(resolveInitialTheme());
      window.toggleDocsTheme = function () {
        var current = document.documentElement.getAttribute("data-theme") === "light" ? "light" : "dark";
        applyTheme(current === "dark" ? "light" : "dark");
      };
    })();
  </script>
"""


def _normalize_docs_theme(theme: str | None) -> str:
    if theme and theme.strip().lower() == "light":
        return "light"
    return "dark"


def _render_custom_swagger_html(openapi_url: str, title: str, theme: str = "dark") -> str:
    initial_theme = _normalize_docs_theme(theme)
    safe_title = html.escape(title)
    openapi_url_js = json.dumps(openapi_url)
    return f"""<!DOCTYPE html>
<html lang="en" data-theme="{initial_theme}">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{safe_title} — API Reference</title>
  <link rel="stylesheet" href="https://unpkg.com/swagger-ui-dist@5/swagger-ui.css" />
  <style>
{_DOCS_THEME_CSS}
    .swagger-ui, .swagger-ui .info .title, .swagger-ui .opblock-tag,
    .swagger-ui .opblock .opblock-summary-description,
    .swagger-ui .opblock .opblock-summary-path,
    .swagger-ui .parameter__name, .swagger-ui .response-col_status,
    .swagger-ui table thead tr th, .swagger-ui .model-title,
    .swagger-ui .opblock-description-wrapper p,
    .swagger-ui .responses-inner h4, .swagger-ui .responses-inner h5 {{
      color: var(--text-primary) !important;
    }}
    .swagger-ui .info p, .swagger-ui .parameter__type, .swagger-ui .response-col_description,
    .swagger-ui .opblock-tag small {{
      color: var(--text-secondary) !important;
    }}
    .swagger-ui .scheme-container {{
      background: var(--bg-card-solid) !important;
      box-shadow: none !important;
      border-bottom: 1px solid var(--border-hairline);
    }}
    .swagger-ui .opblock {{
      background: var(--bg-card-solid) !important;
      border-color: var(--border-hairline) !important;
      border-radius: 12px !important;
    }}
    .swagger-ui input, .swagger-ui select, .swagger-ui textarea {{
      background: var(--bg-card) !important;
      color: var(--text-primary) !important;
      border-color: var(--border-hairline) !important;
    }}
    .swagger-ui .btn.execute {{
      background-color: var(--accent) !important;
      border-color: var(--accent) !important;
      color: #FFFFFF !important;
    }}
    .swagger-ui .opblock-section-header {{
      background: var(--bg-card-solid) !important;
      box-shadow: none !important;
      border-bottom: 1px solid var(--border-hairline);
    }}
    .swagger-ui .opblock-section-header h4,
    .swagger-ui .opblock-section-header label {{
      color: var(--text-primary) !important;
    }}
    .swagger-ui .renderedMarkdown p,
    .swagger-ui .opblock-description-wrapper,
    .swagger-ui .responses-table td,
    .swagger-ui table tbody tr td,
    .swagger-ui .response-col_description__inner p,
    .swagger-ui .response-col_links,
    .swagger-ui .parameters-col_description,
    .swagger-ui .tab li button.tablinks,
    .swagger-ui .parameter__in,
    .swagger-ui .parameter__deprecated {{
      color: var(--text-secondary) !important;
      background: transparent !important;
    }}
    .swagger-ui .tab li.active button.tablinks {{
      color: var(--text-primary) !important;
    }}
    .swagger-ui svg.arrow,
    .swagger-ui .expand-operation svg,
    .swagger-ui .opblock-control-arrow svg,
    .swagger-ui .copy-to-clipboard button svg,
    .swagger-ui .authorization__btn svg {{
      fill: var(--text-primary) !important;
    }}
    .swagger-ui .model-box,
    .swagger-ui section.models,
    .swagger-ui .highlight-code pre,
    .swagger-ui .microlight,
    .swagger-ui .responses-wrapper {{
      background: var(--bg-card-solid) !important;
      color: var(--text-primary) !important;
      border-color: var(--border-hairline) !important;
    }}
    .swagger-ui .model,
    .swagger-ui section.models h4,
    .swagger-ui section.models h5,
    .swagger-ui .prop-name,
    .swagger-ui .dialog-ux .modal-ux-header h3,
    .swagger-ui .dialog-ux .modal-ux-content p,
    .swagger-ui .dialog-ux .modal-ux-content label,
    .swagger-ui .dialog-ux .modal-ux-content h4 {{
      color: var(--text-primary) !important;
    }}
    .swagger-ui .prop-type,
    .swagger-ui .prop-format {{
      color: var(--text-secondary) !important;
    }}
    .swagger-ui .try-out__btn,
    .swagger-ui .btn.cancel {{
      color: var(--text-primary) !important;
      border-color: var(--border-strong) !important;
    }}
    .swagger-ui .btn:not(.execute):not(.authorize) {{
      background: transparent !important;
      color: var(--text-primary) !important;
      border-color: var(--border-strong) !important;
    }}
    [data-theme="light"] .swagger-ui .btn.authorize {{
      color: #15803D !important;
      border-color: #15803D !important;
    }}
    .swagger-ui .renderedMarkdown code,
    .swagger-ui .markdown code {{
      background: var(--bg-card) !important;
      color: var(--pill-text) !important;
      border: 1px solid var(--border-hairline);
    }}
    .swagger-ui .expand-methods svg {{
      fill: var(--text-primary) !important;
    }}
    [data-theme="dark"] .swagger-ui .model-toggle:after {{
      filter: invert(0.9);
    }}
    .swagger-ui section.models .model-container {{
      background: var(--bg-card) !important;
      border: 1px solid var(--border-hairline) !important;
      border-radius: 10px !important;
    }}
    .swagger-ui section.models h4 {{
      border-bottom-color: var(--border-hairline) !important;
    }}
    .swagger-ui section.models button,
    .swagger-ui .json-schema-2020-12-accordion,
    .swagger-ui .json-schema-2020-12__btn,
    .swagger-ui .json-schema-2020-12-expand-deep-button {{
      background: transparent !important;
      color: var(--text-primary) !important;
    }}
    .swagger-ui .json-schema-2020-12-expand-deep-button {{
      border: 1px solid var(--border-strong) !important;
      border-radius: 6px !important;
    }}
    .swagger-ui .model-box-control,
    .swagger-ui .models-control,
    .swagger-ui .opblock-summary-control {{
      background: transparent !important;
      color: var(--text-primary) !important;
    }}
    .swagger-ui .model-box-control:hover,
    .swagger-ui .models-control:hover {{
      background: rgba(255, 255, 255, 0.04) !important;
    }}
    .swagger-ui section.models button:hover,
    .swagger-ui .json-schema-2020-12-accordion:hover,
    .swagger-ui .json-schema-2020-12__btn:hover,
    .swagger-ui .json-schema-2020-12-expand-deep-button:hover {{
      background: rgba(255, 255, 255, 0.04) !important;
    }}
    [data-theme="light"] .swagger-ui .model-box-control:hover,
    [data-theme="light"] .swagger-ui .models-control:hover,
    [data-theme="light"] .swagger-ui section.models button:hover,
    [data-theme="light"] .swagger-ui .json-schema-2020-12-accordion:hover,
    [data-theme="light"] .swagger-ui .json-schema-2020-12__btn:hover,
    [data-theme="light"] .swagger-ui .json-schema-2020-12-expand-deep-button:hover {{
      background: rgba(15, 23, 42, 0.04) !important;
    }}
    .swagger-ui section.models .model-toggle {{
      opacity: 1 !important;
      color: var(--text-primary) !important;
    }}
    .swagger-ui .btn-group .btn,
    .swagger-ui .expand-methods,
    .swagger-ui .models-control span {{
      background: transparent !important;
      color: var(--text-primary) !important;
    }}
    .swagger-ui .model-title__text,
    .swagger-ui .model-box-control .pointer,
    .swagger-ui .model-box-control .model-box,
    .swagger-ui .model-box-control span:not(.model-hint),
    .swagger-ui .brace-open,
    .swagger-ui .brace-close,
    .swagger-ui .expand-operation {{
      background: transparent !important;
      color: var(--text-primary) !important;
    }}
    .swagger-ui .json-schema-2020-12,
    .swagger-ui .json-schema-2020-12-head,
    .swagger-ui .json-schema-2020-12-body,
    .swagger-ui .json-schema-2020-12-accordion__children,
    .swagger-ui .json-schema-2020-12__title,
    .swagger-ui .json-schema-2020-12-property,
    .swagger-ui .json-schema-2020-12-keyword__name,
    .swagger-ui .json-schema-2020-12-json-viewer__name {{
      background: transparent !important;
      color: var(--text-primary) !important;
    }}
    .swagger-ui .json-schema-2020-12__attribute,
    .swagger-ui .json-schema-2020-12-keyword__value,
    .swagger-ui .json-schema-2020-12-core-keyword__value,
    .swagger-ui .json-schema-2020-12-description,
    .swagger-ui .json-schema-2020-12-json-viewer__value {{
      color: var(--text-secondary) !important;
    }}
    .swagger-ui .json-schema-2020-12-accordion__icon {{
      color: var(--text-primary) !important;
      opacity: 1 !important;
    }}
    .swagger-ui .json-schema-2020-12-accordion__icon svg,
    .swagger-ui .json-schema-2020-12 svg {{
      fill: var(--text-primary) !important;
    }}
    .swagger-ui .model-hint {{
      background: var(--bg-card-solid) !important;
      color: var(--text-secondary) !important;
      border: 1px solid var(--border-hairline) !important;
    }}
    .swagger-ui .dialog-ux .modal-ux {{
      background: var(--bg-card-solid) !important;
      color: var(--text-primary) !important;
      border-color: var(--border-hairline) !important;
    }}
  </style>
</head>
<body>
  <header class="bento-topbar">
    <div class="bento-brand">
      <span class="bento-mark">PE</span>
      <span>PaymentEngine</span>
      <span class="bento-pill">OpenAPI v1</span>
    </div>
    <nav class="bento-nav">
      <button type="button" id="docs-theme-toggle" class="bento-link" onclick="window.toggleDocsTheme()">Light Theme</button>
      <a href="/redoc" class="bento-link">ReDoc</a>
      <a href="/openapi.json" class="bento-link">OpenAPI JSON</a>
      <a href="/" class="bento-link bento-cta">Back to Home</a>
    </nav>
  </header>
  <main class="bento-container">
    <div id="swagger-ui"></div>
  </main>
{_DOCS_THEME_SCRIPT}
  <script src="https://unpkg.com/swagger-ui-dist@5/swagger-ui-bundle.js"></script>
  <script>
    window.ui = SwaggerUIBundle({{
      url: {openapi_url_js},
      dom_id: "#swagger-ui",
      deepLinking: true,
      presets: [SwaggerUIBundle.presets.apis, SwaggerUIBundle.SwaggerUIStandalonePreset],
      layout: "BaseLayout"
    }});
  </script>
</body>
</html>"""


def _render_custom_redoc_html(openapi_url: str, title: str, theme: str = "dark") -> str:
    initial_theme = _normalize_docs_theme(theme)
    safe_title = html.escape(title)
    title_js = json.dumps(title)
    openapi_url_js = json.dumps(openapi_url)
    return f"""<!DOCTYPE html>
<html lang="en" data-theme="{initial_theme}">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{safe_title} — ReDoc</title>
  <style>
{_DOCS_THEME_CSS}
    [data-theme="dark"] #redoc-container,
    [data-theme="dark"] .redoc-wrap,
    [data-theme="dark"] .menu-content,
    [data-theme="dark"] .api-content {{
      background: var(--bg-canvas) !important;
      color: var(--text-primary) !important;
    }}
    [data-theme="dark"] .menu-content {{
      background: #101013 !important;
      border-right: 1px solid var(--border-hairline);
    }}
    [data-theme="dark"] .api-content h1,
    [data-theme="dark"] .api-content h2,
    [data-theme="dark"] .api-content h3,
    [data-theme="dark"] .api-content h4,
    [data-theme="dark"] .api-content h5 {{
      color: #FAFAFA !important;
    }}
    [data-theme="dark"] .api-content h5 > span,
    [data-theme="dark"] .api-content h5 span,
    [data-theme="dark"] .redoc-wrap h5 > span,
    [data-theme="dark"] .redoc-wrap h5 div > span {{
      background: #18181B !important;
      color: #F4F4F5 !important;
    }}
    [data-theme="dark"] .redoc-wrap .api-content button:not(.collapser):not([role="tab"]) {{
      color: #FAFAFA !important;
    }}
    [data-theme="dark"] .redoc-wrap .api-content h5 button:not(.collapser):not([role="tab"]),
    [data-theme="dark"] .redoc-wrap h5 button:not(.collapser):not([role="tab"]),
    [data-theme="dark"] .redoc-wrap .api-content h5 [role="button"],
    [data-theme="dark"] .redoc-wrap .api-content h5 select {{
      background: #18181B !important;
      color: #F4F4F5 !important;
      border: 1px solid rgba(255, 255, 255, 0.16) !important;
    }}
    [data-theme="dark"] .redoc-wrap .api-content h5 button:not(.collapser):not([role="tab"]) span,
    [data-theme="dark"] .redoc-wrap h5 button:not(.collapser):not([role="tab"]) span {{
      background: transparent !important;
      color: inherit !important;
    }}
    [data-theme="dark"] .redoc-wrap .api-content h5 button:not(.collapser):not([role="tab"]) svg,
    [data-theme="dark"] .redoc-wrap h5 button:not(.collapser):not([role="tab"]) svg {{
      fill: currentColor !important;
      color: #F4F4F5 !important;
    }}
    [data-theme="dark"] .api-content p,
    [data-theme="dark"] .api-content li:not([role="tab"]):not(.react-tabs__tab),
    [data-theme="dark"] .menu-content label {{
      color: #A1A1AA !important;
    }}
    [data-theme="dark"] .api-content table,
    [data-theme="dark"] .api-content th,
    [data-theme="dark"] .api-content td {{
      color: var(--text-primary) !important;
    }}
    [data-theme="dark"] .api-content code {{
      background: #18181B !important;
      color: #FAFAFA !important;
      border: 1px solid var(--border-hairline);
    }}
    [data-theme="dark"] .api-content pre,
    [data-theme="dark"] .redoc-wrap pre {{
      background: #141418 !important;
      color: #FAFAFA !important;
      border: 1px solid rgba(255, 255, 255, 0.12) !important;
    }}
    [data-theme="dark"] .redoc-wrap pre code,
    [data-theme="dark"] .api-content pre code,
    [data-theme="dark"] .redoc-wrap .redoc-json code {{
      background: transparent !important;
      color: inherit !important;
      border: none !important;
    }}
    [data-theme="dark"] .redoc-wrap .api-content pre span,
    [data-theme="dark"] .redoc-wrap .api-content pre .token {{
      color: #E4E4E7 !important;
    }}
    [data-theme="dark"] .redoc-wrap [role="tablist"],
    [data-theme="dark"] .redoc-wrap .react-tabs__tab-list {{
      background: transparent !important;
      border-bottom: 1px solid rgba(255, 255, 255, 0.12) !important;
    }}
    [data-theme="dark"] #redoc-container .redoc-wrap [role="tablist"] [role="tab"],
    [data-theme="dark"] #redoc-container .redoc-wrap .react-tabs__tab-list .react-tabs__tab,
    [data-theme="dark"] .redoc-wrap [role="tab"],
    [data-theme="dark"] .redoc-wrap .react-tabs__tab {{
      background: #18181B !important;
      color: #A1A1AA !important;
      border: 1px solid rgba(255, 255, 255, 0.12) !important;
      border-color: rgba(255, 255, 255, 0.12) !important;
    }}
    [data-theme="dark"] #redoc-container .redoc-wrap [role="tablist"] [role="tab"]:hover,
    [data-theme="dark"] #redoc-container .redoc-wrap .react-tabs__tab-list .react-tabs__tab:hover,
    [data-theme="dark"] .redoc-wrap [role="tab"]:hover,
    [data-theme="dark"] .redoc-wrap .react-tabs__tab:hover {{
      background: #27272A !important;
      color: #FAFAFA !important;
    }}
    [data-theme="dark"] #redoc-container .redoc-wrap [role="tablist"] [role="tab"][aria-selected="true"],
    [data-theme="dark"] #redoc-container .redoc-wrap [role="tablist"] [role="tab"][aria-selected="true"]:hover,
    [data-theme="dark"] .redoc-wrap [role="tablist"] [role="tab"][aria-selected="true"],
    [data-theme="dark"] .redoc-wrap [role="tab"][aria-selected="true"],
    [data-theme="dark"] .redoc-wrap [role="tab"][aria-selected="true"]:hover,
    [data-theme="dark"] .redoc-wrap .react-tabs__tab.react-tabs__tab--selected,
    [data-theme="dark"] .redoc-wrap .react-tabs__tab.react-tabs__tab--selected:hover,
    [data-theme="dark"] .redoc-wrap .react-tabs__tab--selected,
    [data-theme="dark"] .redoc-wrap .react-tabs__tab--selected:hover {{
      background: #27272A !important;
      color: #FAFAFA !important;
      border: 1px solid rgba(255, 255, 255, 0.2) !important;
      border-bottom: 2px solid #FF551A !important;
      font-weight: 700 !important;
    }}
    [data-theme="dark"] .redoc-wrap [role="tab"] *,
    [data-theme="dark"] .redoc-wrap .react-tabs__tab * {{
      color: inherit !important;
      background: transparent !important;
    }}
    [data-theme="dark"] .redoc-wrap [role="tabpanel"],
    [data-theme="dark"] .redoc-wrap .react-tabs__tab-panel {{
      background: #141418 !important;
      color: #FAFAFA !important;
      border: 1px solid rgba(255, 255, 255, 0.12) !important;
    }}
    [data-theme="dark"] .redoc-wrap [role="tabpanel"] button:not(.collapser),
    [data-theme="dark"] .redoc-wrap .react-tabs__tab-panel button:not(.collapser),
    [data-theme="dark"] .redoc-wrap [role="tabpanel"] [role="button"]:not(.collapser),
    [data-theme="dark"] .redoc-wrap .react-tabs__tab-panel [role="button"]:not(.collapser),
    [data-theme="dark"] .redoc-wrap .api-content [role="tabpanel"] button:not(.collapser),
    [data-theme="dark"] .redoc-wrap div:has(> pre, > .redoc-json) > div:not(.redoc-json) button:not(.collapser) {{
      background: #18181B !important;
      color: #FAFAFA !important;
      border: 1px solid rgba(255, 255, 255, 0.16) !important;
    }}
    [data-theme="dark"] .redoc-wrap [role="tabpanel"] div:has(> button):not(.redoc-json) > span:not(:has(button)):not(:has([role="button"])):not([role="tooltip"]) {{
      background: #18181B !important;
      color: #FAFAFA !important;
      border: 1px solid rgba(255, 255, 255, 0.16) !important;
    }}
    [data-theme="dark"] .redoc-wrap [role="tabpanel"] button:not(.collapser):hover,
    [data-theme="dark"] .redoc-wrap .react-tabs__tab-panel button:not(.collapser):hover,
    [data-theme="dark"] .redoc-wrap [role="tabpanel"] [role="button"]:not(.collapser):hover,
    [data-theme="dark"] .redoc-wrap .react-tabs__tab-panel [role="button"]:not(.collapser):hover,
    [data-theme="dark"] .redoc-wrap div:has(> pre, > .redoc-json) > div:not(.redoc-json) button:not(.collapser):hover {{
      background: #27272A !important;
      color: #FAFAFA !important;
      border-color: rgba(255, 255, 255, 0.28) !important;
    }}
    [data-theme="dark"] .redoc-wrap [role="tabpanel"] button:not(.collapser) svg,
    [data-theme="dark"] .redoc-wrap .react-tabs__tab-panel button:not(.collapser) svg,
    [data-theme="dark"] .redoc-wrap div:has(> pre, > .redoc-json) > div:not(.redoc-json) button:not(.collapser) svg {{
      fill: currentColor !important;
      color: #FAFAFA !important;
    }}
    [data-theme="dark"] #redoc-container .redoc-wrap [role="option"],
    [data-theme="dark"] .redoc-wrap [role="tabpanel"] select,
    [data-theme="dark"] .redoc-wrap .api-content select,
    [data-theme="dark"] .redoc-wrap [role="combobox"],
    [data-theme="dark"] .redoc-wrap [aria-haspopup="listbox"],
    [data-theme="dark"] .redoc-wrap [role="listbox"],
    [data-theme="dark"] .redoc-wrap [role="option"] {{
      background: #18181B !important;
      color: #FAFAFA !important;
      border-color: rgba(255, 255, 255, 0.16) !important;
    }}
    [data-theme="dark"] .redoc-wrap [role="combobox"] span,
    [data-theme="dark"] .redoc-wrap [role="combobox"] label,
    [data-theme="dark"] .redoc-wrap [aria-haspopup="listbox"] span,
    [data-theme="dark"] .redoc-wrap [aria-haspopup="listbox"] label {{
      background: transparent !important;
      color: #F4F4F5 !important;
    }}
    [data-theme="dark"] .redoc-wrap [role="combobox"] svg,
    [data-theme="dark"] .redoc-wrap [aria-haspopup="listbox"] svg {{
      fill: currentColor !important;
      color: #F4F4F5 !important;
    }}
    [data-theme="dark"] #redoc-container .redoc-wrap [role="option"]:hover,
    [data-theme="dark"] #redoc-container .redoc-wrap [role="option"][aria-selected="true"],
    [data-theme="dark"] .redoc-wrap [role="option"]:hover,
    [data-theme="dark"] .redoc-wrap [role="option"][aria-selected="true"] {{
      background: #27272A !important;
      color: #FAFAFA !important;
    }}
    [data-theme="dark"] .redoc-wrap .redoc-json {{
      background: #141418 !important;
      color: #E4E4E7 !important;
    }}
    [data-theme="dark"] #redoc-container .redoc-wrap .redoc-json ul,
    [data-theme="dark"] #redoc-container .redoc-wrap .redoc-json li,
    [data-theme="dark"] .redoc-wrap .redoc-json ul,
    [data-theme="dark"] .redoc-wrap .redoc-json li,
    [data-theme="dark"] .redoc-wrap .redoc-json .hoverable,
    [data-theme="dark"] .redoc-wrap .redoc-json .ellipsis,
    [data-theme="dark"] .redoc-wrap .redoc-json .ellipses,
    [data-theme="dark"] .redoc-wrap .redoc-json .punctuation,
    [data-theme="dark"] .redoc-wrap .redoc-json .token.punctuation,
    [data-theme="dark"] .redoc-wrap .api-content pre .token.punctuation,
    [data-theme="dark"] .redoc-wrap .api-content pre .token.operator {{
      background: transparent !important;
      color: #E4E4E7 !important;
    }}
    [data-theme="dark"] .redoc-wrap .redoc-json .hoverable:hover,
    [data-theme="dark"] .redoc-wrap .redoc-json .hovered {{
      background: rgba(255, 255, 255, 0.06) !important;
    }}
    [data-theme="dark"] .redoc-wrap .redoc-json .string:not(.property):not(.attr-name),
    [data-theme="dark"] .redoc-wrap .redoc-json .type-string,
    [data-theme="dark"] .redoc-wrap .redoc-json .token.string:not(.property):not(.attr-name),
    [data-theme="dark"] .redoc-wrap .api-content pre .string:not(.property):not(.attr-name),
    [data-theme="dark"] .redoc-wrap .api-content pre .type-string,
    [data-theme="dark"] .redoc-wrap .api-content pre .token.string:not(.property):not(.attr-name),
    [data-theme="dark"] .redoc-wrap .api-content pre .token.attr-value,
    [data-theme="dark"] .redoc-wrap .api-content pre .token.char {{
      color: #4ADE80 !important;
    }}
    [data-theme="dark"] .redoc-wrap .redoc-json .property,
    [data-theme="dark"] .redoc-wrap .redoc-json .attr-name,
    [data-theme="dark"] .redoc-wrap .redoc-json .property .string,
    [data-theme="dark"] .redoc-wrap .redoc-json .property .token.string,
    [data-theme="dark"] .redoc-wrap .redoc-json .property.token.string,
    [data-theme="dark"] .redoc-wrap .redoc-json .token.property,
    [data-theme="dark"] .redoc-wrap .redoc-json .token.attr-name,
    [data-theme="dark"] .redoc-wrap .api-content pre .property,
    [data-theme="dark"] .redoc-wrap .api-content pre .property .token.string,
    [data-theme="dark"] .redoc-wrap .api-content pre .property.token.string,
    [data-theme="dark"] .redoc-wrap .api-content pre .token.property,
    [data-theme="dark"] .redoc-wrap .api-content pre .token.attr-name {{
      color: #FF8559 !important;
    }}
    [data-theme="dark"] .redoc-wrap .redoc-json .number,
    [data-theme="dark"] .redoc-wrap .redoc-json .boolean,
    [data-theme="dark"] .redoc-wrap .redoc-json .null,
    [data-theme="dark"] .redoc-wrap .redoc-json .type-number,
    [data-theme="dark"] .redoc-wrap .redoc-json .type-boolean,
    [data-theme="dark"] .redoc-wrap .redoc-json .type-null,
    [data-theme="dark"] .redoc-wrap .redoc-json .token.number,
    [data-theme="dark"] .redoc-wrap .redoc-json .token.boolean,
    [data-theme="dark"] .redoc-wrap .redoc-json .token.null,
    [data-theme="dark"] .redoc-wrap .redoc-json .token.keyword,
    [data-theme="dark"] .redoc-wrap .api-content pre .number,
    [data-theme="dark"] .redoc-wrap .api-content pre .boolean,
    [data-theme="dark"] .redoc-wrap .api-content pre .null,
    [data-theme="dark"] .redoc-wrap .api-content pre .type-number,
    [data-theme="dark"] .redoc-wrap .api-content pre .type-boolean,
    [data-theme="dark"] .redoc-wrap .api-content pre .type-null,
    [data-theme="dark"] .redoc-wrap .api-content pre .token.number,
    [data-theme="dark"] .redoc-wrap .api-content pre .token.boolean,
    [data-theme="dark"] .redoc-wrap .api-content pre .token.constant,
    [data-theme="dark"] .redoc-wrap .api-content pre .token.keyword {{
      color: #60A5FA !important;
    }}
    [data-theme="dark"] .redoc-wrap .api-content .redoc-json .collapser,
    [data-theme="dark"] .redoc-wrap .redoc-json .collapser {{
      background: transparent !important;
      border: none !important;
      color: #A1A1AA !important;
    }}
    [data-theme="dark"] .redoc-wrap .redoc-json .collapser::before,
    [data-theme="dark"] .redoc-wrap .redoc-json .collapser::after {{
      color: #A1A1AA !important;
    }}
    [data-theme="dark"] .redoc-wrap .api-content .redoc-json .collapser:hover,
    [data-theme="dark"] .redoc-wrap .redoc-json .collapser:hover,
    [data-theme="dark"] .redoc-wrap .redoc-json .collapser:hover::before,
    [data-theme="dark"] .redoc-wrap .redoc-json .collapser:hover::after {{
      color: #FAFAFA !important;
    }}
    [data-theme="dark"] .redoc-wrap .redoc-json .collapser svg {{
      fill: currentColor !important;
    }}
    [data-theme="light"] #redoc-container,
    [data-theme="light"] .redoc-wrap,
    [data-theme="light"] .menu-content,
    [data-theme="light"] .api-content {{
      background: #FAFAFA !important;
      color: #09090B !important;
    }}
    [data-theme="light"] .menu-content {{
      background: #FFFFFF !important;
      border-right: 1px solid var(--border-hairline);
    }}
    [data-theme="light"] .api-content code {{
      background: #FFFFFF !important;
      color: #09090B !important;
      border: 1px solid var(--border-hairline);
    }}
    [data-theme="light"] .api-content pre,
    [data-theme="light"] .redoc-wrap pre {{
      background: #F8FAFC !important;
      color: #0F172A !important;
      border: 1px solid #CBD5E1 !important;
    }}
    [data-theme="light"] .redoc-wrap pre code,
    [data-theme="light"] .api-content pre code,
    [data-theme="light"] .redoc-wrap .redoc-json code {{
      background: transparent !important;
      color: inherit !important;
      border: none !important;
    }}
    [data-theme="light"] .api-content pre span,
    [data-theme="light"] .api-content pre .token {{
      color: #0F172A !important;
    }}
    [data-theme="light"] .redoc-wrap [role="tablist"],
    [data-theme="light"] .redoc-wrap .react-tabs__tab-list {{
      background: transparent !important;
      border-bottom: 1px solid #CBD5E1 !important;
    }}
    [data-theme="light"] #redoc-container .redoc-wrap [role="tablist"] [role="tab"],
    [data-theme="light"] #redoc-container .redoc-wrap .react-tabs__tab-list .react-tabs__tab,
    [data-theme="light"] .redoc-wrap [role="tab"],
    [data-theme="light"] .redoc-wrap .react-tabs__tab {{
      background: #F4F4F5 !important;
      color: #475569 !important;
      border: 1px solid #CBD5E1 !important;
      border-color: #CBD5E1 !important;
    }}
    [data-theme="light"] #redoc-container .redoc-wrap [role="tablist"] [role="tab"]:hover,
    [data-theme="light"] #redoc-container .redoc-wrap .react-tabs__tab-list .react-tabs__tab:hover,
    [data-theme="light"] .redoc-wrap [role="tab"]:hover,
    [data-theme="light"] .redoc-wrap .react-tabs__tab:hover {{
      background: #FFFFFF !important;
      color: #0F172A !important;
    }}
    [data-theme="light"] #redoc-container .redoc-wrap [role="tablist"] [role="tab"][aria-selected="true"],
    [data-theme="light"] #redoc-container .redoc-wrap [role="tablist"] [role="tab"][aria-selected="true"]:hover,
    [data-theme="light"] .redoc-wrap [role="tablist"] [role="tab"][aria-selected="true"],
    [data-theme="light"] .redoc-wrap [role="tab"][aria-selected="true"],
    [data-theme="light"] .redoc-wrap [role="tab"][aria-selected="true"]:hover,
    [data-theme="light"] .redoc-wrap .react-tabs__tab.react-tabs__tab--selected,
    [data-theme="light"] .redoc-wrap .react-tabs__tab.react-tabs__tab--selected:hover,
    [data-theme="light"] .redoc-wrap .react-tabs__tab--selected,
    [data-theme="light"] .redoc-wrap .react-tabs__tab--selected:hover {{
      background: #FFFFFF !important;
      color: #0F172A !important;
      border: 1px solid #CBD5E1 !important;
      border-bottom: 2px solid #FF551A !important;
      font-weight: 700 !important;
    }}
    [data-theme="light"] .redoc-wrap [role="tab"] *,
    [data-theme="light"] .redoc-wrap .react-tabs__tab * {{
      color: inherit !important;
      background: transparent !important;
    }}
    [data-theme="light"] .redoc-wrap [role="tabpanel"],
    [data-theme="light"] .redoc-wrap .react-tabs__tab-panel {{
      background: #F8FAFC !important;
      color: #0F172A !important;
      border: 1px solid #CBD5E1 !important;
    }}
    [data-theme="light"] .redoc-wrap [role="tabpanel"] button:not(.collapser),
    [data-theme="light"] .redoc-wrap .react-tabs__tab-panel button:not(.collapser),
    [data-theme="light"] .redoc-wrap [role="tabpanel"] [role="button"]:not(.collapser),
    [data-theme="light"] .redoc-wrap .react-tabs__tab-panel [role="button"]:not(.collapser),
    [data-theme="light"] .redoc-wrap .api-content [role="tabpanel"] button:not(.collapser),
    [data-theme="light"] .redoc-wrap div:has(> pre, > .redoc-json) > div:not(.redoc-json) button:not(.collapser) {{
      background: #FFFFFF !important;
      color: #0F172A !important;
      border: 1px solid #CBD5E1 !important;
    }}
    [data-theme="light"] .redoc-wrap [role="tabpanel"] div:has(> button):not(.redoc-json) > span:not(:has(button)):not(:has([role="button"])):not([role="tooltip"]) {{
      background: #FFFFFF !important;
      color: #0F172A !important;
      border: 1px solid #CBD5E1 !important;
    }}
    [data-theme="light"] .redoc-wrap [role="tabpanel"] button:not(.collapser):hover,
    [data-theme="light"] .redoc-wrap .react-tabs__tab-panel button:not(.collapser):hover,
    [data-theme="light"] .redoc-wrap [role="tabpanel"] [role="button"]:not(.collapser):hover,
    [data-theme="light"] .redoc-wrap .react-tabs__tab-panel [role="button"]:not(.collapser):hover,
    [data-theme="light"] .redoc-wrap div:has(> pre, > .redoc-json) > div:not(.redoc-json) button:not(.collapser):hover {{
      background: #E2E8F0 !important;
      color: #0F172A !important;
      border-color: #94A3B8 !important;
    }}
    [data-theme="light"] .redoc-wrap [role="tabpanel"] button:not(.collapser) svg,
    [data-theme="light"] .redoc-wrap .react-tabs__tab-panel button:not(.collapser) svg,
    [data-theme="light"] .redoc-wrap div:has(> pre, > .redoc-json) > div:not(.redoc-json) button:not(.collapser) svg {{
      fill: currentColor !important;
      color: #0F172A !important;
    }}
    [data-theme="light"] #redoc-container .redoc-wrap [role="option"],
    [data-theme="light"] .redoc-wrap [role="tabpanel"] select,
    [data-theme="light"] .redoc-wrap .api-content select,
    [data-theme="light"] .redoc-wrap [role="combobox"],
    [data-theme="light"] .redoc-wrap [aria-haspopup="listbox"],
    [data-theme="light"] .redoc-wrap [role="listbox"],
    [data-theme="light"] .redoc-wrap [role="option"] {{
      background: #FFFFFF !important;
      color: #0F172A !important;
      border-color: #CBD5E1 !important;
    }}
    [data-theme="light"] #redoc-container .redoc-wrap [role="option"]:hover,
    [data-theme="light"] #redoc-container .redoc-wrap [role="option"][aria-selected="true"],
    [data-theme="light"] .redoc-wrap [role="option"]:hover,
    [data-theme="light"] .redoc-wrap [role="option"][aria-selected="true"] {{
      background: #E2E8F0 !important;
      color: #0F172A !important;
    }}
    [data-theme="light"] .redoc-wrap .redoc-json {{
      background: #F8FAFC !important;
      color: #0F172A !important;
    }}
    [data-theme="light"] #redoc-container .redoc-wrap .redoc-json ul,
    [data-theme="light"] #redoc-container .redoc-wrap .redoc-json li,
    [data-theme="light"] .redoc-wrap .redoc-json ul,
    [data-theme="light"] .redoc-wrap .redoc-json li,
    [data-theme="light"] .redoc-wrap .redoc-json .hoverable,
    [data-theme="light"] .redoc-wrap .redoc-json .ellipsis,
    [data-theme="light"] .redoc-wrap .redoc-json .ellipses,
    [data-theme="light"] .redoc-wrap .redoc-json .punctuation,
    [data-theme="light"] .redoc-wrap .redoc-json .token.punctuation,
    [data-theme="light"] .redoc-wrap .api-content pre .token.punctuation,
    [data-theme="light"] .redoc-wrap .api-content pre .token.operator {{
      background: transparent !important;
      color: #0F172A !important;
    }}
    [data-theme="light"] .redoc-wrap .redoc-json .hoverable:hover,
    [data-theme="light"] .redoc-wrap .redoc-json .hovered {{
      background: rgba(15, 23, 42, 0.05) !important;
    }}
    [data-theme="light"] .redoc-wrap .redoc-json .string:not(.property):not(.attr-name),
    [data-theme="light"] .redoc-wrap .redoc-json .type-string,
    [data-theme="light"] .redoc-wrap .redoc-json .token.string:not(.property):not(.attr-name),
    [data-theme="light"] .redoc-wrap .api-content pre .string:not(.property):not(.attr-name),
    [data-theme="light"] .redoc-wrap .api-content pre .type-string,
    [data-theme="light"] .redoc-wrap .api-content pre .token.string:not(.property):not(.attr-name),
    [data-theme="light"] .redoc-wrap .api-content pre .token.attr-value,
    [data-theme="light"] .redoc-wrap .api-content pre .token.char {{
      color: #15803D !important;
    }}
    [data-theme="light"] .redoc-wrap .redoc-json .property,
    [data-theme="light"] .redoc-wrap .redoc-json .attr-name,
    [data-theme="light"] .redoc-wrap .redoc-json .property .string,
    [data-theme="light"] .redoc-wrap .redoc-json .property .token.string,
    [data-theme="light"] .redoc-wrap .redoc-json .property.token.string,
    [data-theme="light"] .redoc-wrap .redoc-json .token.property,
    [data-theme="light"] .redoc-wrap .redoc-json .token.attr-name,
    [data-theme="light"] .redoc-wrap .api-content pre .property,
    [data-theme="light"] .redoc-wrap .api-content pre .property .token.string,
    [data-theme="light"] .redoc-wrap .api-content pre .property.token.string,
    [data-theme="light"] .redoc-wrap .api-content pre .token.property,
    [data-theme="light"] .redoc-wrap .api-content pre .token.attr-name {{
      color: #C2410C !important;
    }}
    [data-theme="light"] .redoc-wrap .redoc-json .number,
    [data-theme="light"] .redoc-wrap .redoc-json .boolean,
    [data-theme="light"] .redoc-wrap .redoc-json .null,
    [data-theme="light"] .redoc-wrap .redoc-json .type-number,
    [data-theme="light"] .redoc-wrap .redoc-json .type-boolean,
    [data-theme="light"] .redoc-wrap .redoc-json .type-null,
    [data-theme="light"] .redoc-wrap .redoc-json .token.number,
    [data-theme="light"] .redoc-wrap .redoc-json .token.boolean,
    [data-theme="light"] .redoc-wrap .redoc-json .token.null,
    [data-theme="light"] .redoc-wrap .redoc-json .token.keyword,
    [data-theme="light"] .redoc-wrap .api-content pre .number,
    [data-theme="light"] .redoc-wrap .api-content pre .boolean,
    [data-theme="light"] .redoc-wrap .api-content pre .null,
    [data-theme="light"] .redoc-wrap .api-content pre .type-number,
    [data-theme="light"] .redoc-wrap .api-content pre .type-boolean,
    [data-theme="light"] .redoc-wrap .api-content pre .type-null,
    [data-theme="light"] .redoc-wrap .api-content pre .token.number,
    [data-theme="light"] .redoc-wrap .api-content pre .token.boolean,
    [data-theme="light"] .redoc-wrap .api-content pre .token.constant,
    [data-theme="light"] .redoc-wrap .api-content pre .token.keyword {{
      color: #1D4ED8 !important;
    }}
    [data-theme="light"] .redoc-wrap .api-content .redoc-json .collapser,
    [data-theme="light"] .redoc-wrap .api-content pre .collapser,
    [data-theme="light"] .redoc-wrap .redoc-json .collapser {{
      background: transparent !important;
      border: none !important;
      color: #475569 !important;
    }}
    [data-theme="light"] .redoc-wrap .api-content .redoc-json .collapser::before,
    [data-theme="light"] .redoc-wrap .api-content .redoc-json .collapser::after,
    [data-theme="light"] .redoc-wrap .redoc-json .collapser::before,
    [data-theme="light"] .redoc-wrap .redoc-json .collapser::after {{
      color: #475569 !important;
    }}
    [data-theme="light"] .redoc-wrap .api-content .redoc-json .collapser:hover,
    [data-theme="light"] .redoc-wrap .api-content pre .collapser:hover,
    [data-theme="light"] .redoc-wrap .redoc-json .collapser:hover,
    [data-theme="light"] .redoc-wrap .redoc-json .collapser:hover::before,
    [data-theme="light"] .redoc-wrap .redoc-json .collapser:hover::after {{
      color: #0F172A !important;
    }}
    [data-theme="light"] .redoc-wrap .redoc-json .collapser svg {{
      fill: currentColor !important;
    }}
    .bento-spec-shell {{
      display: flex;
      flex-direction: column;
      gap: 16px;
      color: var(--text-primary);
    }}
    .bento-spec-hero {{
      background: var(--bg-card);
      border: 1px solid var(--border-hairline);
      border-radius: 14px;
      padding: 18px 20px;
    }}
    .bento-spec-hero-top {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 10px 14px;
    }}
    .bento-spec-title-wrap {{
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 8px 10px;
    }}
    .bento-spec-title {{
      margin: 0;
      font-size: 20px;
      font-weight: 700;
      letter-spacing: -0.02em;
      color: var(--text-primary);
    }}
    .bento-spec-meta {{
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 8px;
      font-size: 12px;
      color: var(--text-secondary);
    }}
    .bento-spec-desc {{
      margin: 10px 0 0;
      font-size: 13px;
      line-height: 1.55;
      color: var(--text-secondary);
    }}
    .bento-spec-controls {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 10px;
      margin-top: 14px;
    }}
    .bento-spec-search {{
      flex: 1 1 240px;
      min-width: 0;
      height: 36px;
      padding: 0 12px;
      border-radius: 9px;
      border: 1px solid var(--border-hairline);
      background: var(--bg-canvas);
      color: var(--text-primary);
      font-family: inherit;
      font-size: 13px;
    }}
    .bento-spec-search:focus {{
      outline: 2px solid var(--accent);
      outline-offset: 1px;
    }}
    .bento-spec-tags {{
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      margin-top: 12px;
    }}
    .bento-spec-tag-pill {{
      padding: 5px 12px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 600;
      border: 1px solid var(--border-hairline);
      background: var(--bg-canvas);
      color: var(--text-secondary);
      cursor: pointer;
      font-family: inherit;
    }}
    .bento-spec-tag-pill:hover {{
      border-color: var(--border-strong);
      color: var(--text-primary);
    }}
    .bento-spec-tag-pill.is-active {{
      background: var(--pill-bg);
      border-color: var(--pill-border);
      color: var(--pill-text);
    }}
    .bento-spec-body {{
      display: flex;
      flex-direction: column;
      gap: 18px;
    }}
    .bento-spec-section {{
      display: flex;
      flex-direction: column;
      gap: 10px;
    }}
    .bento-spec-section-head {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 8px;
      padding: 2px 4px;
    }}
    .bento-spec-section-title {{
      margin: 0;
      font-size: 15px;
      font-weight: 700;
      letter-spacing: -0.01em;
      color: var(--text-primary);
    }}
    .bento-spec-count {{
      font-size: 12px;
      color: var(--text-secondary);
    }}
    .bento-spec-op-card,
    .bento-spec-schema-card {{
      background: var(--bg-card);
      border: 1px solid var(--border-hairline);
      border-radius: 12px;
      overflow: hidden;
      scroll-margin-top: 76px;
    }}
    .bento-spec-op-toggle,
    .bento-spec-schema-toggle {{
      width: 100%;
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 8px 12px;
      padding: 12px 16px;
      background: transparent;
      border: none;
      color: var(--text-primary);
      text-align: left;
      cursor: pointer;
      font-family: inherit;
      font-size: 14px;
    }}
    .bento-spec-op-toggle:hover,
    .bento-spec-schema-toggle:hover {{
      background: rgba(255, 255, 255, 0.04);
    }}
    [data-theme="light"] .bento-spec-op-toggle:hover,
    [data-theme="light"] .bento-spec-schema-toggle:hover {{
      background: rgba(15, 23, 42, 0.04);
    }}
    .bento-method-badge {{
      display: inline-flex;
      align-items: center;
      justify-content: center;
      min-width: 64px;
      padding: 3px 10px;
      border-radius: 7px;
      font-size: 11px;
      font-weight: 700;
      letter-spacing: 0.04em;
      text-transform: uppercase;
      border: 1px solid transparent;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    }}
    [data-theme="dark"] .bento-method-get {{
      background: rgba(34, 197, 94, 0.16);
      border-color: rgba(34, 197, 94, 0.36);
      color: #4ADE80;
    }}
    [data-theme="dark"] .bento-method-post {{
      background: rgba(255, 85, 26, 0.18);
      border-color: rgba(255, 85, 26, 0.42);
      color: #FF8559;
    }}
    [data-theme="dark"] .bento-method-patch {{
      background: rgba(245, 158, 11, 0.16);
      border-color: rgba(245, 158, 11, 0.36);
      color: #FBBF24;
    }}
    [data-theme="dark"] .bento-method-put {{
      background: rgba(59, 130, 246, 0.18);
      border-color: rgba(59, 130, 246, 0.38);
      color: #60A5FA;
    }}
    [data-theme="dark"] .bento-method-delete {{
      background: rgba(239, 68, 68, 0.18);
      border-color: rgba(239, 68, 68, 0.38);
      color: #F87171;
    }}
    [data-theme="dark"] .bento-method-other {{
      background: rgba(161, 161, 170, 0.14);
      border-color: rgba(161, 161, 170, 0.30);
      color: #E4E4E7;
    }}
    [data-theme="light"] .bento-method-get {{
      background: rgba(22, 163, 74, 0.10);
      border-color: rgba(22, 163, 74, 0.30);
      color: #15803D;
    }}
    [data-theme="light"] .bento-method-post {{
      background: rgba(255, 85, 26, 0.10);
      border-color: rgba(255, 85, 26, 0.30);
      color: #C2410C;
    }}
    [data-theme="light"] .bento-method-patch {{
      background: rgba(217, 119, 6, 0.10);
      border-color: rgba(217, 119, 6, 0.30);
      color: #B45309;
    }}
    [data-theme="light"] .bento-method-put {{
      background: rgba(37, 99, 235, 0.10);
      border-color: rgba(37, 99, 235, 0.30);
      color: #1D4ED8;
    }}
    [data-theme="light"] .bento-method-delete {{
      background: rgba(220, 38, 38, 0.10);
      border-color: rgba(220, 38, 38, 0.30);
      color: #B91C1C;
    }}
    [data-theme="light"] .bento-method-other {{
      background: rgba(71, 85, 105, 0.10);
      border-color: rgba(71, 85, 105, 0.28);
      color: #334155;
    }}
    .bento-spec-path {{
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 13px;
      font-weight: 600;
      color: var(--text-primary);
      word-break: break-word;
    }}
    .bento-spec-summary {{
      color: var(--text-secondary);
      font-size: 13px;
      flex: 1 1 200px;
    }}
    .bento-spec-chevron {{
      margin-left: auto;
      font-size: 13px;
      font-weight: 700;
      color: var(--text-secondary);
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    }}
    .bento-spec-op-body,
    .bento-spec-schema-body {{
      padding: 14px 16px 16px;
      border-top: 1px solid var(--border-hairline);
      display: flex;
      flex-direction: column;
      gap: 12px;
      font-size: 13px;
      color: var(--text-secondary);
    }}
    .bento-spec-subhead {{
      margin: 0 0 6px;
      font-size: 12px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      color: var(--text-primary);
    }}
    .bento-spec-op-desc {{
      margin: 0;
      line-height: 1.55;
      white-space: pre-wrap;
      color: var(--text-secondary);
    }}
    .bento-spec-table-wrap {{
      width: 100%;
      overflow-x: auto;
      border: 1px solid var(--border-hairline);
      border-radius: 9px;
    }}
    .bento-spec-table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 12px;
    }}
    .bento-spec-table th {{
      text-align: left;
      padding: 8px 10px;
      color: var(--text-primary);
      background: var(--bg-canvas);
      border-bottom: 1px solid var(--border-hairline);
      font-weight: 600;
    }}
    .bento-spec-table td {{
      padding: 8px 10px;
      color: var(--text-secondary);
      border-bottom: 1px solid var(--border-hairline);
      vertical-align: top;
    }}
    .bento-spec-table tr:last-child td {{
      border-bottom: none;
    }}
    .bento-spec-code {{
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 12px;
      color: var(--text-primary);
    }}
    .bento-schema-ref-btn {{
      background: var(--pill-bg);
      border: 1px solid var(--pill-border);
      color: var(--pill-text);
      border-radius: 6px;
      padding: 2px 8px;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    }}
    .bento-req-badge {{
      display: inline-block;
      padding: 2px 6px;
      border-radius: 5px;
      font-size: 11px;
      font-weight: 600;
      background: var(--pill-bg);
      border: 1px solid var(--pill-border);
      color: var(--pill-text);
    }}
    .bento-spec-empty {{
      padding: 20px;
      text-align: center;
      background: var(--bg-card);
      border: 1px solid var(--border-hairline);
      border-radius: 12px;
      color: var(--text-secondary);
      font-size: 13px;
    }}
  </style>
</head>
<body>
  <header class="bento-topbar">
    <div class="bento-brand">
      <span class="bento-mark">PE</span>
      <span>PaymentEngine</span>
      <span class="bento-pill">ReDoc</span>
    </div>
    <nav class="bento-nav">
      <button type="button" id="docs-theme-toggle" class="bento-link" onclick="window.toggleDocsTheme()">Light Theme</button>
      <a href="/docs" class="bento-link">Swagger UI</a>
      <a href="/openapi.json" class="bento-link">OpenAPI JSON</a>
      <a href="/" class="bento-link bento-cta">Back to Home</a>
    </nav>
  </header>
  <main class="bento-container">
    <div id="redoc-container">
      <div id="redoc-bento-fallback" class="bento-spec-shell"></div>
      <div id="redoc-native-mount" class="bento-redoc-mount" style="display:none;"></div>
    </div>
  </main>
{_DOCS_THEME_SCRIPT}
  <script>
    (function () {{
      var OPENAPI_URL = {openapi_url_js};
      var APP_TITLE = {title_js};
      var HTTP_METHODS = ["get", "post", "put", "patch", "delete", "options", "head"];
      var cachedSpec = null;
      var specFetchPromise = null;
      var redocScriptLoaded = false;
      var redocFailed = false;
      var redocActive = false;
      var redocRenderSeq = 0;
      var currentTheme = document.documentElement.getAttribute("data-theme") === "light" ? "light" : "dark";
      var activeTagFilter = "ALL";
      var activeSearchQuery = "";
      var expandAllDefault = false;

      function getRedocThemeOptions(theme) {{
        if (theme === "light") {{
          return {{
            colors: {{
              primary: {{ main: "#FF551A" }},
              text: {{ primary: "#09090B", secondary: "#475569" }},
              border: {{ dark: "#CBD5E1", light: "#E4E4E7" }}
            }},
            typography: {{
              fontFamily: '"Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif',
              headings: {{ fontFamily: '"Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif' }},
              code: {{ fontFamily: '"JetBrains Mono", ui-monospace, monospace', color: "#D93808", backgroundColor: "#FFFFFF" }}
            }},
            sidebar: {{
              backgroundColor: "#FFFFFF",
              textColor: "#09090B",
              activeTextColor: "#FF551A"
            }},
            rightPanel: {{
              backgroundColor: "#FAFAFA",
              textColor: "#09090B"
            }},
            codeBlock: {{
              backgroundColor: "#F8FAFC"
            }}
          }};
        }}
        return {{
          colors: {{
            primary: {{ main: "#FF551A" }},
            text: {{ primary: "#FAFAFA", secondary: "#A1A1AA" }},
            http: {{ get: "#22C55E", post: "#FF551A", put: "#3B82F6", delete: "#EF4444", patch: "#F59E0B" }},
            border: {{ dark: "rgba(255, 255, 255, 0.12)", light: "rgba(255, 255, 255, 0.08)" }},
            responses: {{
              success: {{ color: "#22C55E", backgroundColor: "rgba(34, 197, 94, 0.12)" }},
              error: {{ color: "#EF4444", backgroundColor: "rgba(239, 68, 68, 0.12)" }}
            }}
          }},
          typography: {{
            fontFamily: '"Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif',
            headings: {{ fontFamily: '"Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif' }},
            code: {{ fontFamily: '"JetBrains Mono", ui-monospace, monospace', color: "#FF7A47", backgroundColor: "#18181B" }}
          }},
          sidebar: {{
            backgroundColor: "#101013",
            textColor: "#FAFAFA",
            activeTextColor: "#FF551A"
          }},
          rightPanel: {{
            backgroundColor: "#18181B",
            textColor: "#FAFAFA"
          }},
          codeBlock: {{
            backgroundColor: "#141418"
          }},
          schema: {{
            nestedBackground: "#18181B"
          }}
        }};
      }}

      function el(tag, className, text) {{
        var node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined && text !== null) node.textContent = String(text);
        return node;
      }}

      function ensureContainers() {{
        var container = document.getElementById("redoc-container");
        if (!container) return null;
        var fallback = document.getElementById("redoc-bento-fallback");
        if (!fallback) {{
          fallback = el("div", "bento-spec-shell");
          fallback.id = "redoc-bento-fallback";
          container.appendChild(fallback);
        }}
        var mount = document.getElementById("redoc-native-mount");
        if (!mount) {{
          mount = el("div", "bento-redoc-mount");
          mount.id = "redoc-native-mount";
          mount.style.display = "none";
          container.appendChild(mount);
        }}
        return {{ container: container, fallback: fallback, mount: mount }};
      }}

      function extractSchemaRefName(schema) {{
        if (!schema || typeof schema !== "object") return null;
        if (typeof schema.$ref === "string") {{
          return schema.$ref.split("/").pop();
        }}
        if (schema.items) {{
          var itemRef = extractSchemaRefName(schema.items);
          if (itemRef) return itemRef;
        }}
        var branches = schema.anyOf || schema.oneOf || schema.allOf;
        if (Array.isArray(branches)) {{
          for (var i = 0; i < branches.length; i++) {{
            var branchRef = extractSchemaRefName(branches[i]);
            if (branchRef) return branchRef;
          }}
        }}
        return null;
      }}

      function resolveSchemaType(schema) {{
        if (!schema || typeof schema !== "object") return "any";
        if (typeof schema.$ref === "string") return schema.$ref.split("/").pop();
        if (Array.isArray(schema.anyOf)) {{
          return schema.anyOf.map(resolveSchemaType).join(" | ");
        }}
        if (Array.isArray(schema.oneOf)) {{
          return schema.oneOf.map(resolveSchemaType).join(" | ");
        }}
        if (Array.isArray(schema.allOf)) {{
          return schema.allOf.map(resolveSchemaType).join(" & ");
        }}
        if (schema.type === "array") {{
          return "array<" + resolveSchemaType(schema.items) + ">";
        }}
        var base = Array.isArray(schema.type) ? schema.type.join(" | ") : (schema.type || "object");
        if (schema.format) base += " (" + schema.format + ")";
        if (Array.isArray(schema.enum) && schema.enum.length > 0) {{
          base += " [" + schema.enum.join(", ") + "]";
        }}
        return base;
      }}

      function createTogglePair(toggleBtn, bodyEl, initiallyOpen) {{
        var chevron = el("span", "bento-spec-chevron", initiallyOpen ? "-" : "+");
        toggleBtn.appendChild(chevron);
        toggleBtn.setAttribute("aria-expanded", initiallyOpen ? "true" : "false");
        bodyEl.style.display = initiallyOpen ? "flex" : "none";
        toggleBtn.addEventListener("click", function () {{
          var isOpen = toggleBtn.getAttribute("aria-expanded") === "true";
          var nextOpen = !isOpen;
          toggleBtn.setAttribute("aria-expanded", nextOpen ? "true" : "false");
          bodyEl.style.display = nextOpen ? "flex" : "none";
          chevron.textContent = nextOpen ? "-" : "+";
        }});
      }}

      function scrollToSchema(schemaName) {{
        if (!schemaName) return;
        var card = document.getElementById("bento-schema-card-" + schemaName);
        if (!card) {{
          activeTagFilter = "ALL";
          activeSearchQuery = "";
          var searchEl = document.getElementById("bento-spec-search");
          if (searchEl) searchEl.value = "";
          var pills = document.querySelectorAll(".bento-spec-tag-pill");
          Array.prototype.forEach.call(pills, function (p) {{
            if (p.getAttribute("data-tag") === "ALL") {{
              p.classList.add("is-active");
            }} else {{
              p.classList.remove("is-active");
            }}
          }});
          if (cachedSpec) renderSpecBody(cachedSpec);
          card = document.getElementById("bento-schema-card-" + schemaName);
        }}
        if (!card) return;
        var btn = card.querySelector(".bento-spec-schema-toggle");
        var body = card.querySelector(".bento-spec-schema-body");
        var chev = card.querySelector(".bento-spec-chevron");
        if (btn && body) {{
          btn.setAttribute("aria-expanded", "true");
          body.style.display = "flex";
          if (chev) chev.textContent = "-";
        }}
        try {{
          card.scrollIntoView({{ behavior: "smooth", block: "nearest" }});
        }} catch (e) {{
          card.scrollIntoView();
        }}
      }}

      function collectOperations(spec) {{
        var paths = (spec && spec.paths) || {{}};
        var ops = [];
        Object.keys(paths).forEach(function (pathStr) {{
          var pathItem = paths[pathStr] || {{}};
          var pathParams = Array.isArray(pathItem.parameters) ? pathItem.parameters : [];
          HTTP_METHODS.forEach(function (method) {{
            var op = pathItem[method];
            if (!op || typeof op !== "object") return;
            var tag = (Array.isArray(op.tags) && op.tags.length > 0) ? String(op.tags[0]) : "General";
            var paramMap = {{}};
            var mergedParams = [];
            pathParams.concat(Array.isArray(op.parameters) ? op.parameters : []).forEach(function (p) {{
              if (!p || !p.name) return;
              var key = String(p.in || "query") + ":" + String(p.name);
              paramMap[key] = p;
            }});
            Object.keys(paramMap).forEach(function (k) {{
              mergedParams.push(paramMap[k]);
            }});
            ops.push({{
              method: method,
              path: pathStr,
              tag: tag,
              summary: op.summary || op.operationId || "",
              description: op.description || "",
              parameters: mergedParams,
              requestBody: op.requestBody || null,
              responses: op.responses || {{}}
            }});
          }});
        }});
        return ops;
      }}

      function renderOperationCard(item) {{
        var card = el("article", "bento-spec-op-card");
        var toggle = el("button", "bento-spec-op-toggle");
        toggle.type = "button";

        var methodClass = ["get", "post", "patch", "put", "delete"].indexOf(item.method) !== -1
          ? "bento-method-" + item.method
          : "bento-method-other";
        toggle.appendChild(el("span", "bento-method-badge " + methodClass, item.method.toUpperCase()));
        toggle.appendChild(el("span", "bento-spec-path", item.path));
        if (item.summary) {{
          toggle.appendChild(el("span", "bento-spec-summary", item.summary));
        }}

        var body = el("div", "bento-spec-op-body");
        if (item.description) {{
          body.appendChild(el("p", "bento-spec-op-desc", item.description));
        }}

        if (item.parameters.length > 0) {{
          var paramWrap = el("div");
          paramWrap.appendChild(el("h4", "bento-spec-subhead", "Parameters"));
          var tableWrap = el("div", "bento-spec-table-wrap");
          var table = el("table", "bento-spec-table");
          var thead = el("thead");
          var headRow = el("tr");
          ["Name", "In", "Type", "Required", "Description"].forEach(function (h) {{
            headRow.appendChild(el("th", null, h));
          }});
          thead.appendChild(headRow);
          table.appendChild(thead);
          var tbody = el("tbody");
          item.parameters.forEach(function (p) {{
            var tr = el("tr");
            tr.appendChild(el("td", "bento-spec-code", p.name || ""));
            tr.appendChild(el("td", null, p.in || ""));
            tr.appendChild(el("td", "bento-spec-code", resolveSchemaType(p.schema)));
            tr.appendChild(el("td", null, p.required ? "Yes" : "No"));
            tr.appendChild(el("td", null, p.description || (p.schema && p.schema.description) || ""));
            tbody.appendChild(tr);
          }});
          table.appendChild(tbody);
          tableWrap.appendChild(table);
          paramWrap.appendChild(tableWrap);
          body.appendChild(paramWrap);
        }}

        if (item.requestBody && item.requestBody.content) {{
          var reqWrap = el("div");
          reqWrap.appendChild(el("h4", "bento-spec-subhead", "Request Body"));
          var contentObj = item.requestBody.content;
          Object.keys(contentObj).forEach(function (mediaType) {{
            var row = el("div", "bento-spec-meta");
            row.appendChild(el("span", "bento-spec-code", mediaType));
            if (item.requestBody.required) {{
              row.appendChild(el("span", "bento-req-badge", "required"));
            }}
            var mediaSchema = contentObj[mediaType] && contentObj[mediaType].schema;
            var refName = extractSchemaRefName(mediaSchema);
            if (refName) {{
              var refBtn = el("button", "bento-schema-ref-btn", refName);
              refBtn.type = "button";
              refBtn.addEventListener("click", function () {{
                scrollToSchema(refName);
              }});
              row.appendChild(refBtn);
            }} else if (mediaSchema) {{
              row.appendChild(el("span", "bento-spec-code", resolveSchemaType(mediaSchema)));
            }}
            reqWrap.appendChild(row);
          }});
          body.appendChild(reqWrap);
        }}

        var respCodes = Object.keys(item.responses || {{}});
        if (respCodes.length > 0) {{
          var respWrap = el("div");
          respWrap.appendChild(el("h4", "bento-spec-subhead", "Responses"));
          var rTableWrap = el("div", "bento-spec-table-wrap");
          var rTable = el("table", "bento-spec-table");
          var rHead = el("thead");
          var rHeadRow = el("tr");
          ["Status", "Description", "Schema"].forEach(function (h) {{
            rHeadRow.appendChild(el("th", null, h));
          }});
          rHead.appendChild(rHeadRow);
          rTable.appendChild(rHead);
          var rBody = el("tbody");
          respCodes.forEach(function (code) {{
            var rInfo = item.responses[code] || {{}};
            var tr = el("tr");
            tr.appendChild(el("td", "bento-spec-code", code));
            tr.appendChild(el("td", null, rInfo.description || ""));
            var schemaTd = el("td");
            var rSchema = null;
            var rMediaType = null;
            if (rInfo.content) {{
              var firstType = Object.keys(rInfo.content)[0];
              if (firstType && rInfo.content[firstType]) {{
                rMediaType = firstType;
                rSchema = rInfo.content[firstType].schema || null;
              }}
            }}
            var rRef = extractSchemaRefName(rSchema);
            if (rRef) {{
              var rRefBtn = el("button", "bento-schema-ref-btn", rRef);
              rRefBtn.type = "button";
              rRefBtn.addEventListener("click", function () {{
                scrollToSchema(rRef);
              }});
              schemaTd.appendChild(rRefBtn);
            }} else {{
              schemaTd.appendChild(el("span", "bento-spec-code", rSchema ? resolveSchemaType(rSchema) : (rMediaType || "-")));
            }}
            tr.appendChild(schemaTd);
            rBody.appendChild(tr);
          }});
          rTable.appendChild(rBody);
          rTableWrap.appendChild(rTable);
          respWrap.appendChild(rTableWrap);
          body.appendChild(respWrap);
        }}

        createTogglePair(toggle, body, expandAllDefault);
        card.appendChild(toggle);
        card.appendChild(body);
        return card;
      }}

      function renderSchemaCard(name, schema) {{
        var card = el("article", "bento-spec-schema-card");
        card.id = "bento-schema-card-" + name;
        var toggle = el("button", "bento-spec-schema-toggle");
        toggle.type = "button";
        toggle.appendChild(el("span", "bento-spec-path", name));
        var props = (schema && schema.properties) || {{}};
        var propNames = Object.keys(props);
        toggle.appendChild(el("span", "bento-spec-summary", propNames.length + " fields"));

        var body = el("div", "bento-spec-schema-body");
        if (schema && schema.description) {{
          body.appendChild(el("p", "bento-spec-op-desc", schema.description));
        }}

        if (propNames.length > 0) {{
          var requiredSet = {{}};
          (Array.isArray(schema.required) ? schema.required : []).forEach(function (reqName) {{
            requiredSet[reqName] = true;
          }});
          var tableWrap = el("div", "bento-spec-table-wrap");
          var table = el("table", "bento-spec-table");
          var thead = el("thead");
          var hRow = el("tr");
          ["Property", "Type", "Required", "Description"].forEach(function (h) {{
            hRow.appendChild(el("th", null, h));
          }});
          thead.appendChild(hRow);
          table.appendChild(thead);
          var tbody = el("tbody");
          propNames.forEach(function (propName) {{
            var prop = props[propName] || {{}};
            var tr = el("tr");
            tr.appendChild(el("td", "bento-spec-code", propName));
            var typeTd = el("td", "bento-spec-code");
            var propRef = extractSchemaRefName(prop);
            if (propRef) {{
              var typeLabel = resolveSchemaType(prop);
              if (typeLabel !== propRef) {{
                typeTd.appendChild(el("span", null, typeLabel + " "));
              }}
              var propRefBtn = el("button", "bento-schema-ref-btn", propRef);
              propRefBtn.type = "button";
              propRefBtn.addEventListener("click", function () {{
                scrollToSchema(propRef);
              }});
              typeTd.appendChild(propRefBtn);
            }} else {{
              typeTd.textContent = resolveSchemaType(prop);
            }}
            tr.appendChild(typeTd);
            tr.appendChild(el("td", null, requiredSet[propName] ? "Yes" : "No"));
            var details = prop.description || "";
            if (prop.default !== undefined) {{
              details += (details ? " " : "") + "[default: " + JSON.stringify(prop.default) + "]";
            }}
            if (Array.isArray(prop.examples) && prop.examples.length > 0) {{
              details += (details ? " " : "") + "[e.g. " + prop.examples.map(function (v) {{ return JSON.stringify(v); }}).join(", ") + "]";
            }}
            tr.appendChild(el("td", null, details));
            tbody.appendChild(tr);
          }});
          table.appendChild(tbody);
          tableWrap.appendChild(table);
          body.appendChild(tableWrap);
        }}

        createTogglePair(toggle, body, expandAllDefault);
        card.appendChild(toggle);
        card.appendChild(body);
        return card;
      }}

      function renderSpecBody(spec) {{
        var bodyHost = document.getElementById("bento-spec-body");
        if (!bodyHost) return;
        bodyHost.innerHTML = "";

        var query = activeSearchQuery.trim().toLowerCase();
        var ops = collectOperations(spec);
        var grouped = {{}};
        var tagOrder = [];
        ops.forEach(function (op) {{
          if (activeTagFilter !== "ALL" && op.tag !== activeTagFilter) return;
          if (query) {{
            var hay = (op.method + " " + op.path + " " + op.summary + " " + op.description + " " + op.tag).toLowerCase();
            if (hay.indexOf(query) === -1) return;
          }}
          if (!grouped[op.tag]) {{
            grouped[op.tag] = [];
            tagOrder.push(op.tag);
          }}
          grouped[op.tag].push(op);
        }});

        if (tagOrder.length === 0) {{
          bodyHost.appendChild(el("div", "bento-spec-empty", "No matching endpoints for the current filter."));
        }} else {{
          tagOrder.forEach(function (tagName) {{
            var section = el("section", "bento-spec-section");
            var head = el("div", "bento-spec-section-head");
            head.appendChild(el("h3", "bento-spec-section-title", tagName));
            head.appendChild(el("span", "bento-spec-count", grouped[tagName].length + " endpoints"));
            section.appendChild(head);
            grouped[tagName].forEach(function (op) {{
              section.appendChild(renderOperationCard(op));
            }});
            bodyHost.appendChild(section);
          }});
        }}

        var schemas = (spec && spec.components && spec.components.schemas) || {{}};
        var schemaNames = Object.keys(schemas).sort().filter(function (name) {{
          if (!query) return true;
          var s = schemas[name] || {{}};
          var propKeys = s.properties ? Object.keys(s.properties).join(" ") : "";
          var hay = (name + " " + (s.description || "") + " " + propKeys).toLowerCase();
          return hay.indexOf(query) !== -1;
        }});

        if (schemaNames.length > 0) {{
          var schemaSection = el("section", "bento-spec-section");
          var sHead = el("div", "bento-spec-section-head");
          sHead.appendChild(el("h3", "bento-spec-section-title", "Schemas"));
          sHead.appendChild(el("span", "bento-spec-count", schemaNames.length + " models"));
          schemaSection.appendChild(sHead);
          schemaNames.forEach(function (name) {{
            schemaSection.appendChild(renderSchemaCard(name, schemas[name]));
          }});
          bodyHost.appendChild(schemaSection);
        }}
      }}

      function renderBentoSpec(spec) {{
        var els = ensureContainers();
        if (!els || !els.fallback) return;
        var fallback = els.fallback;
        fallback.setAttribute("data-spec-theme", currentTheme);
        fallback.innerHTML = "";

        var ops = collectOperations(spec);
        var schemas = (spec && spec.components && spec.components.schemas) || {{}};
        var schemaCount = Object.keys(schemas).length;
        var tags = [];
        var seenTags = {{}};
        ops.forEach(function (op) {{
          if (!seenTags[op.tag]) {{
            seenTags[op.tag] = true;
            tags.push(op.tag);
          }}
        }});

        var hero = el("section", "bento-spec-hero");
        var heroTop = el("div", "bento-spec-hero-top");
        var titleWrap = el("div", "bento-spec-title-wrap");
        var info = (spec && spec.info) || {{}};
        titleWrap.appendChild(el("h2", "bento-spec-title", info.title || APP_TITLE));
        if (info.version) {{
          titleWrap.appendChild(el("span", "bento-pill", "v" + info.version));
        }}
        if (spec && spec.openapi) {{
          titleWrap.appendChild(el("span", "bento-pill", "OpenAPI " + spec.openapi));
        }}
        heroTop.appendChild(titleWrap);

        var meta = el("div", "bento-spec-meta");
        meta.appendChild(el("span", null, ops.length + " Endpoints"));
        meta.appendChild(el("span", null, schemaCount + " Schemas"));
        heroTop.appendChild(meta);
        hero.appendChild(heroTop);

        if (info.description) {{
          hero.appendChild(el("p", "bento-spec-desc", info.description));
        }}

        var controls = el("div", "bento-spec-controls");
        var searchInput = el("input", "bento-spec-search");
        searchInput.id = "bento-spec-search";
        searchInput.type = "search";
        searchInput.placeholder = "Filter endpoints, paths, or schemas...";
        searchInput.value = activeSearchQuery;
        searchInput.setAttribute("aria-label", "Filter API specification");
        searchInput.addEventListener("input", function (e) {{
          activeSearchQuery = e.target.value || "";
          renderSpecBody(spec);
        }});
        controls.appendChild(searchInput);

        var expandBtn = el("button", "bento-link", "Expand all");
        expandBtn.type = "button";
        expandBtn.addEventListener("click", function () {{
          expandAllDefault = true;
          renderSpecBody(spec);
        }});
        controls.appendChild(expandBtn);

        var collapseBtn = el("button", "bento-link", "Collapse all");
        collapseBtn.type = "button";
        collapseBtn.addEventListener("click", function () {{
          expandAllDefault = false;
          renderSpecBody(spec);
        }});
        controls.appendChild(collapseBtn);
        hero.appendChild(controls);

        var tagsWrap = el("div", "bento-spec-tags");
        var allTags = ["ALL"].concat(tags);
        allTags.forEach(function (t) {{
          var pill = el("button", "bento-spec-tag-pill" + (activeTagFilter === t ? " is-active" : ""), t === "ALL" ? "All Tags" : t);
          pill.type = "button";
          pill.setAttribute("data-tag", t);
          pill.addEventListener("click", function () {{
            activeTagFilter = t;
            Array.prototype.forEach.call(tagsWrap.querySelectorAll(".bento-spec-tag-pill"), function (btn) {{
              btn.classList.remove("is-active");
            }});
            pill.classList.add("is-active");
            renderSpecBody(spec);
          }});
          tagsWrap.appendChild(pill);
        }});
        hero.appendChild(tagsWrap);
        fallback.appendChild(hero);

        var bodyHost = el("div", "bento-spec-body");
        bodyHost.id = "bento-spec-body";
        fallback.appendChild(bodyHost);
        renderSpecBody(spec);
      }}

      function renderFallbackError(err) {{
        var els = ensureContainers();
        if (!els || !els.fallback) return;
        els.fallback.innerHTML = "";
        var card = el("div", "bento-spec-empty", "Unable to load OpenAPI specification (" + (err && err.message ? err.message : "network error") + ").");
        els.fallback.appendChild(card);
      }}

      function loadAndRenderFallback() {{
        var els = ensureContainers();
        if (!els || !els.fallback) return;
        if (cachedSpec) {{
          renderBentoSpec(cachedSpec);
          return;
        }}
        if (els.fallback.childElementCount === 0) {{
          els.fallback.appendChild(el("div", "bento-spec-empty", "Loading OpenAPI specification..."));
        }}
        if (!specFetchPromise) {{
          specFetchPromise = fetch({openapi_url_js})
            .then(function (resp) {{
              if (!resp.ok) throw new Error("HTTP " + resp.status);
              return resp.json();
            }})
            .then(function (spec) {{
              cachedSpec = spec;
              renderBentoSpec(spec);
              return spec;
            }})
            .catch(function (err) {{
              specFetchPromise = null;
              renderFallbackError(err);
            }});
        }}
      }}

      function showFallbackOnly() {{
        var els = ensureContainers();
        if (!els) return;
        els.fallback.style.display = "";
        els.mount.style.display = "none";
        if (!cachedSpec) {{
          loadAndRenderFallback();
        }}
      }}

      function renderRedoc(theme) {{
        var normalized = theme === "light" ? "light" : "dark";
        var els = ensureContainers();
        if (!els) return;
        if (!window.Redoc || typeof window.Redoc.init !== "function" || redocFailed) {{
          showFallbackOnly();
          return;
        }}

        var seq = ++redocRenderSeq;
        Array.prototype.forEach.call(
          els.container.querySelectorAll(".bento-redoc-mount"),
          function (node) {{
            if (node.id !== "redoc-native-mount" && node.parentNode) {{
              node.parentNode.removeChild(node);
            }}
          }}
        );
        var nextMount = el("div", "bento-redoc-mount");
        nextMount.style.height = "0";
        nextMount.style.overflow = "hidden";
        nextMount.style.visibility = "hidden";
        els.container.appendChild(nextMount);

        try {{
          window.Redoc.init(OPENAPI_URL, {{
            scrollYOffset: 60,
            theme: getRedocThemeOptions(normalized)
          }}, nextMount, function (err) {{
            if (seq !== redocRenderSeq) {{
              if (nextMount.parentNode) nextMount.parentNode.removeChild(nextMount);
              return;
            }}
            var hasDom = !err && !!nextMount.querySelector(".redoc-wrap") && nextMount.textContent.trim().length > 0;
            if (!hasDom) {{
              redocFailed = true;
              redocActive = false;
              if (nextMount.parentNode) nextMount.parentNode.removeChild(nextMount);
              showFallbackOnly();
              return;
            }}
            nextMount.style.height = "";
            nextMount.style.overflow = "";
            nextMount.style.visibility = "";
            nextMount.style.display = "";
            var measuredHeight = nextMount.getBoundingClientRect().height;
            if (measuredHeight < 80) {{
              redocFailed = true;
              redocActive = false;
              if (nextMount.parentNode) nextMount.parentNode.removeChild(nextMount);
              showFallbackOnly();
              return;
            }}
            var oldMount = document.getElementById("redoc-native-mount");
            if (oldMount && oldMount !== nextMount && oldMount.parentNode) {{
              oldMount.parentNode.removeChild(oldMount);
            }}
            nextMount.id = "redoc-native-mount";
            redocActive = true;
            els.fallback.style.display = "none";
            try {{
              window.dispatchEvent(new Event("resize"));
            }} catch (e) {{}}
          }});
        }} catch (e) {{
          redocFailed = true;
          redocActive = false;
          if (nextMount.parentNode) nextMount.parentNode.removeChild(nextMount);
          showFallbackOnly();
        }}
      }}

      window.onDppeRedocLoad = function () {{
        redocScriptLoaded = true;
        if (window.Redoc && typeof window.Redoc.init === "function") {{
          renderRedoc(currentTheme);
        }} else {{
          redocFailed = true;
          showFallbackOnly();
        }}
      }};

      window.onDppeRedocError = function () {{
        redocFailed = true;
        redocActive = false;
        showFallbackOnly();
      }};

      window.onDppeThemeChange = function (theme) {{
        currentTheme = theme === "light" ? "light" : "dark";
        var els = ensureContainers();
        if (els && els.fallback) {{
          els.fallback.setAttribute("data-spec-theme", currentTheme);
        }}
        if (redocScriptLoaded && !redocFailed && window.Redoc && typeof window.Redoc.init === "function") {{
          renderRedoc(currentTheme);
        }} else {{
          showFallbackOnly();
        }}
      }};

      loadAndRenderFallback();
      if (window.Redoc && typeof window.Redoc.init === "function") {{
        window.onDppeRedocLoad();
      }}
    }})();
  </script>
  <script
    id="redoc-standalone-script"
    src="https://unpkg.com/redoc@2/bundles/redoc.standalone.js"
    async
    onload="window.onDppeRedocLoad && window.onDppeRedocLoad()"
    onerror="window.onDppeRedocError && window.onDppeRedocError()"
  ></script>
</body>
</html>"""


def create_app() -> FastAPI:
    configure_logging(log_level=settings.LOG_LEVEL, log_format=settings.LOG_FORMAT)

    import structlog
    logger = structlog.get_logger(__name__)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        outbox_task: asyncio.Task[None] | None = None
        try:
            if await db_session.is_postgres_available(timeout_seconds=1.0):
                await seed_synthetic_accounts_postgres()
        except Exception as exc:
            logger.warning("postgres_seed_warning", error=str(exc))
        try:
            await kafka_producer.start()
            if os.getenv("RUN_OUTBOX_IN_PROCESS", "false").lower() == "true":
                outbox_task = asyncio.create_task(poll_outbox_events())
            logger.info("application_started", service="PaymentEngine")
        except Exception as exc:
            logger.warning("infrastructure_startup_warning", error=str(exc))
        yield
        if outbox_task is not None:
            outbox_task.cancel()
            try:
                await outbox_task
            except asyncio.CancelledError:
                pass
        try:
            await kafka_producer.stop()
        except Exception as exc:
            logger.warning("infrastructure_shutdown_warning", error=str(exc))
        logger.info("application_stopped", service="PaymentEngine")

    app = FastAPI(
        title="PaymentEngine",
        version="1.0.0",
        docs_url=None,
        redoc_url=None,
        responses={422: {"description": "Validation Error"}},
        lifespan=lifespan,
    )

    register_exception_handlers(app)

    # Middleware registration order (outermost → innermost):
    # CORSMiddleware -> TraceIdMiddleware -> IdempotencyMiddleware
    app.add_middleware(IdempotencyMiddleware)
    app.add_middleware(TraceIdMiddleware)
    safe_origins = [o for o in settings.CORS_ALLOWED_ORIGINS if o and o != "*"]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=safe_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["*"],
    )

    # Public API v1 routers
    app.include_router(payments_v1_router, prefix="/api/v1")
    app.include_router(webhooks_v1_router, prefix="/api/v1")
    app.include_router(refunds_v1_router, prefix="/api/v1")
    app.include_router(auth_v1_router, prefix="/api/v1")
    app.include_router(fx_v1_router, prefix="/api/v1")
    app.include_router(account_v1_router, prefix="/api/v1")
    app.include_router(activity_v1_router, prefix="/api/v1")

    # Hidden operations console router (excluded from OpenAPI schema)
    app.include_router(create_admin_hidden_router())

    # Custom Matte Obsidian / Light Bento API docs
    @app.get("/docs", include_in_schema=False, response_class=HTMLResponse)
    async def custom_swagger_ui(theme: str | None = Query(None)) -> HTMLResponse:
        return HTMLResponse(
            content=_render_custom_swagger_html(
                app.openapi_url or "/openapi.json",
                "PaymentEngine",
                theme=theme or "dark",
            )
        )

    @app.get("/redoc", include_in_schema=False, response_class=HTMLResponse)
    async def custom_redoc_ui(theme: str | None = Query(None)) -> HTMLResponse:
        return HTMLResponse(
            content=_render_custom_redoc_html(
                app.openapi_url or "/openapi.json",
                "PaymentEngine",
                theme=theme or "dark",
            )
        )

    # Explicit 404 on decoy/legacy admin & developer paths (never expose hidden admin path)
    async def _not_found_decoy(path: str = "") -> None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")

    for decoy_prefix in _DECOY_ADMIN_ROUTES:
        app.add_api_route(
            decoy_prefix,
            _not_found_decoy,
            methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
            include_in_schema=False,
        )
        app.add_api_route(
            f"{decoy_prefix}/{{path:path}}",
            _not_found_decoy,
            methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
            include_in_schema=False,
        )

    # Serve the PaymentEngine portal frontend (NEVER inject any admin path)
    frontend_dir = Path(__file__).resolve().parent / "frontend"
    frontend_index = frontend_dir / "index.html"

    if frontend_index.is_file():
        app.mount("/static", StaticFiles(directory=str(frontend_dir)), name="static")

        def _get_portal_html(portal: str) -> str:
            content = frontend_index.read_text(encoding="utf-8")
            if 'data-portal="default"' in content:
                return content.replace('data-portal="default"', f'data-portal="{portal}"', 1)
            return re.sub(
                r'(<body\b[^>]*\bdata-portal=")[^"]*(")',
                rf'\g<1>{portal}\g<2>',
                content,
                count=1,
            )

        @app.get("/portal/customer", include_in_schema=False, response_class=HTMLResponse)
        @app.get("/checkout", include_in_schema=False, response_class=HTMLResponse)
        @app.get("/checkout/{session_id}", include_in_schema=False, response_class=HTMLResponse)
        async def serve_customer_portal(session_id: str | None = None) -> HTMLResponse:
            return HTMLResponse(content=_get_portal_html("customer"))

        @app.get("/portal/home", include_in_schema=False, response_class=HTMLResponse)
        async def serve_home_portal() -> HTMLResponse:
            return HTMLResponse(content=_get_portal_html("home"))

        @app.get("/portal/merchant", include_in_schema=False, response_class=HTMLResponse)
        @app.get("/dashboard", include_in_schema=False, response_class=HTMLResponse)
        async def serve_merchant_portal() -> HTMLResponse:
            return HTMLResponse(content=_get_portal_html("merchant"))

        @app.get("/", include_in_schema=False, response_class=HTMLResponse)
        @app.get("/login", include_in_schema=False, response_class=HTMLResponse)
        @app.get("/auth", include_in_schema=False, response_class=HTMLResponse)
        async def serve_auth_portal() -> HTMLResponse:
            return HTMLResponse(content=_get_portal_html("auth"))

    @app.get("/health", tags=["Health"], include_in_schema=False)
    async def health_check() -> dict:
        return {"status": "healthy", "service": "PaymentEngine"}

    return app


app = create_app()
