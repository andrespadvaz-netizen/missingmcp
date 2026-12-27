from __future__ import annotations
import asyncio
import hmac
import contextlib
import json
import os
import re
import urllib.parse
from pathlib import Path
from starlette.applications import Starlette
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route
from starlette.middleware.base import BaseHTTPMiddleware
from . import backup, report, store, oauth, pages, proxy, security, telemetry
from .config import load_config, Config
from .workers import WorkerManager, purge_garmin_token_files
from .adapters import build_adapters, RETIRED_ADAPTERS
from .adapters.base import is_remote, is_local, is_upstream_oauth
from .log import log
from .metis.transport import LensContextBridgeError
from .metis.asana_dispatch_oauth import AsanaDispatchOAuth, DispatchAuthError
from .metis.asana_agents import AsanaAgents, AsanaError
from .metis.asana_dot_events import DotEvents, DotEventError
from .health_os.persistence import HealthOSRepository
from datetime import datetime, timezone

_TPL = Path(__file__).parent / "templates"
_STATIC = Path(__file__).parent / "static"


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, headers: dict[str, str] | None = None):
        super().__init__(app)
        self._headers = headers or security.security_headers()

    async def dispatch(self, request, call_next):
        resp = await call_next(request)
        for k, v in self._headers.items():
            resp.headers.setdefault(k, v)
        return resp


def _run_data_cleanup(conn, orphan_ttl: int, retired_adapters, data_dir: str | None = None) -> None:
    """One pass of data-hygiene cleanup, driven from the lifespan loop: fully
    purge any retired adapter's rows, then sweep abandoned OAuth clients (0 tokens,
    older than orphan_ttl). Purge runs first so a retired adapter's clients are
    reported under the purge, not double-counted as orphans. Logs only when it
    actually deleted something — the loop runs every 60s and is usually a no-op."""
    for name in retired_adapters:
        counts = store.purge_adapter(conn, name)
        if any(counts.values()):
            log("cleanup-dead-adapter", adapter=name, **counts)
    # Garmin's worker also left plaintext token files on the volume.
    if data_dir and "garmin" in retired_adapters:
        files = purge_garmin_token_files(data_dir)
        if files:
            log("cleanup-dead-adapter-files", adapter="garmin", files=files)
    n = store.cleanup_orphan_clients(conn, orphan_ttl)
    if n:
        log("cleanup-orphan-clients", count=n)


def build_app(config: Config) -> Starlette:
    conn = store.init_db(config.db_path)
    telemetry.init(config)   # no-op without POSTHOG_API_KEY
    adapters = build_adapters(config)
    if "metis-asana" in adapters:
        store.provision_static_client(
            conn, config.asana_mcp_client_id,
            store.hash_token(config.asana_mcp_client_secret),
            "https://app.asana.com/-/integrations/oauth/callback", "metis-asana")
    # One WorkerManager per worker-based adapter; remote and local adapters need none.
    # NOTE: managers share one port range, one DATA_DIR/users/<key> namespace and
    # one workers.json snapshot — safe while garmin is the only worker-based
    # adapter; scope those per adapter before ever adding a second one.
    managers = {a.name: WorkerManager(config, a.forward)
                for a in adapters.values()
                if not is_remote(a.forward) and not is_local(a.forward)}
    # 30 min CSRF TTL: people hunt for passwords / wait on MFA mails longer than
    # 10 min; tokens are one-time-consume, so the longer life costs nothing.
    auth_state = oauth.AuthState(security.CsrfStore(ttl=1800))
    rate = security.RateLimiter()
    bk = backup.Backup(config)
    dr = report.DailyReport(config)
    health_os = HealthOSRepository(conn, config.gateway_secret, config.health_os_timezone) if config.health_os_ingest_key else None
    asana_dispatch = (AsanaDispatchOAuth(config)
                      if config.asana_dispatch_client_id else None)
    # Explicitly disabled until an operator supplies the Metis-only policy.
    dot_policy_raw = os.environ.get("ASANA_METIS_DOT_POLICY_JSON", "")
    agent_profiles_raw = os.environ.get("ASANA_AGENT_PROFILES_JSON", "")
    dot_events_enabled = bool(dot_policy_raw and agent_profiles_raw)

    async def asana_dot_event(request):
        if not dot_events_enabled or not asana_dispatch or not config.metis_operator_key:
            return JSONResponse({"status": "UNAVAILABLE"}, status_code=404)
        supplied = request.headers.get("authorization", "")
        if not hmac.compare_digest(supplied, "Bearer " + config.metis_operator_key):
            return JSONResponse({"status": "UNAUTHORIZED"}, status_code=401)
        raw = await security.read_body_limited(request, max_bytes=12_000)
        if raw is None:
            return JSONResponse({"status": "INVALID"}, status_code=413)
        dot_events = None
        client = None
        try:
            dot_events = DotEvents(config.db_path)
            body = json.loads(raw)
            from .metis.asana_dot_policy import load_dot_policy, select_scope
            _, _, scopes, profiles = load_dot_policy(
                dot_policy_raw, agent_profiles_raw,
                os.environ.get("ASANA_AGENT_PROJECTS_JSON", ""))
            if not isinstance(body, dict):
                raise ValueError("invalid_event")
            event_type = body.get("type")
            if event_type == "task.create":
                brief = body.get("brief")
                project_gid = brief.get("project_gid") if isinstance(brief, dict) else None
            elif event_type == "task.source_reconcile":
                project_gid = dot_events.source_project(
                    idempotency_key=body.get("idempotency_key"))
            else:
                project_gid = dot_events.source_project(task_gid=body.get("task_gid"))
            if project_gid is None and len(scopes) == 1:
                # Legacy ledger entries predate the project_gid column.
                project_gid = next(iter(scopes))
            policy = select_scope(scopes, project_gid)
            project = policy["project_gid"]
            client = AsanaAgents(
                await asana_dispatch.access_token(), policy["workspace_gid"],
                {project: policy["context"]},
                allowed_agent_gids={project: policy["agent_gids"]}
                if policy["agent_gids"] else {},
                expected_project_owner_gids=({project: policy["project_owner_gid"]}
                                             if policy.get("project_owner_gid") else {}),
                expected_project_privacies={project: policy.get("privacy_setting", "private")},
                ledger_path=config.db_path, handoff_ledger_path=config.db_path)
            if body.get("type") == "task.create":
                task = await dot_events.create_source(client, body, policy)
                decision = await dot_events.created(
                    client, {"type": "task.created", "task_gid": str(task["gid"]),
                             "brief": body.get("brief")}, policy, profiles, dispatch=True)
                result = {"source_task_gid": str(task["gid"]), "evaluation": decision}
            elif body.get("type") == "task.source_reconcile":
                task = await dot_events.reconcile_source(
                    client, body["idempotency_key"], policy)
                result = {"source_task_gid": str(task["gid"]), "state": "CREATED"}
            elif body.get("type") == "task.created":
                result = await dot_events.created(client, body, policy, profiles,
                                                  dispatch=True)
            elif body.get("type") == "task.review":
                result = await dot_events.review(
                    client, body["task_gid"], body["story_gid"],
                    policy["owner_gid"])
            elif body.get("type") == "task.proposal":
                result = await dot_events.propose(
                    client, body["task_gid"], body.get("story_gid"),
                    subtask_gid=body.get("subtask_gid"),
                    owner_gid=policy["owner_gid"])
            elif body.get("type") == "task.reconcile":
                result = await dot_events.reconcile(
                    client, body["task_gid"], project, policy["context"])
            else:
                return JSONResponse({"status": "INVALID"}, status_code=400)
            return JSONResponse(result, headers={"Cache-Control": "no-store"})
        except (ValueError, KeyError, TypeError, AsanaError, DotEventError,
                DispatchAuthError, json.JSONDecodeError) as exc:
            # Codes only; no event body, token, source text or upstream response.
            return JSONResponse({"status": "BLOCKED", "reason": str(exc)[:80]},
                                status_code=409)
        finally:
            if client is not None:
                if client.ledger is not None:
                    client.ledger.close()
                if client.handoffs is not None:
                    client.handoffs.close()
            if dot_events is not None:
                dot_events.db.close()

    async def asana_dispatch_setup(request):
        if asana_dispatch is None:
            return PlainTextResponse("Not found", status_code=404)
        return HTMLResponse(
            '<!doctype html><html lang="es"><meta charset="utf-8">'
            '<title>Conectar despacho Asana</title><body>'
            '<h1>Conectar despacho Asana</h1>'
            '<form method="post" action="/asana-dispatch/oauth/start">'
            '<label>Clave de configuración <input type="password" name="setup_key" required></label>'
            '<button type="submit">Conectar con Asana</button></form></body></html>',
            headers={"Cache-Control": "no-store"})

    async def asana_dispatch_start(request):
        if asana_dispatch is None:
            return PlainTextResponse("Not found", status_code=404)
        ip = request.client.host if request.client else "unknown"
        if not rate.check(f"asana-dispatch-start:{ip}", 5, 3600):
            return PlainTextResponse("Too many attempts", status_code=429)
        raw = await security.read_body_limited(request, max_bytes=2048)
        if raw is None:
            return PlainTextResponse("Too large", status_code=413)
        form = urllib.parse.parse_qs(raw.decode("utf-8", "replace"))
        try:
            url = asana_dispatch.begin(form.get("setup_key", [""])[0])
        except DispatchAuthError:
            return PlainTextResponse("Unauthorized", status_code=403)
        response = RedirectResponse(url, status_code=303,
                                    headers={"Cache-Control": "no-store"})
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["state"][0]
        response.set_cookie("asana_dispatch_state", store.hash_token(state),
                            max_age=600, httponly=True, secure=True, samesite="lax")
        return response

    async def asana_dispatch_callback(request):
        if asana_dispatch is None:
            return PlainTextResponse("Not found", status_code=404)
        if request.query_params.get("error"):
            return PlainTextResponse("Asana authorization was declined", status_code=400)
        state = request.query_params.get("state", "")
        cookie = request.cookies.get("asana_dispatch_state", "")
        if (not cookie or not hmac.compare_digest(cookie, store.hash_token(state))):
            return PlainTextResponse("Asana authorization failed", status_code=400,
                                     headers={"Cache-Control": "no-store"})
        try:
            await asana_dispatch.complete(state,
                                          request.query_params.get("code", ""))
        except DispatchAuthError:
            return PlainTextResponse("Asana authorization failed", status_code=400,
                                     headers={"Cache-Control": "no-store"})
        response = PlainTextResponse("Asana dispatch connected for Andrés.",
                                     headers={"Cache-Control": "no-store"})
        response.delete_cookie("asana_dispatch_state", secure=True, samesite="lax")
        return response

    def _health_os_authorized(request):
        return health_os is not None and hmac.compare_digest(request.headers.get("authorization", ""), "Bearer " + config.health_os_ingest_key)

    async def health_os_ingest(request):
        if not _health_os_authorized(request):
            return JSONResponse({"status": "UNAUTHORIZED"}, status_code=401)
        raw = await security.read_body_limited(request, max_bytes=256_000)
        if raw is None:
            return JSONResponse({"status": "TOO_LARGE"}, status_code=413)
        try:
            body = json.loads(raw.decode("utf-8"))
            source = body["source"]
            observations = body.get("observations", [])
            workouts = body.get("workouts", [])
            if not isinstance(source, str) or not isinstance(observations, list) or not isinstance(workouts, list):
                raise ValueError("invalid payload shape")
            result = health_os.ingest(source, observations, workouts)
        except (ValueError, TypeError, UnicodeError, json.JSONDecodeError) as exc:
            return JSONResponse({"status": "INVALID_REQUEST", "error": str(exc)}, status_code=400)
        return JSONResponse({"status": "OK", **result}, headers={"Cache-Control": "no-store"})

    async def health_os_quality(request):
        if not _health_os_authorized(request):
            return JSONResponse({"status": "UNAUTHORIZED"}, status_code=401)
        return JSONResponse({"status": "OK", "quality": health_os.quality(datetime.now(timezone.utc))}, headers={"Cache-Control": "no-store"})

    async def health_os_transition(request):
        if not _health_os_authorized(request):
            return JSONResponse({"status": "UNAUTHORIZED"}, status_code=401)
        raw = await security.read_body_limited(request, max_bytes=8_000)
        if raw is None:
            return JSONResponse({"status": "TOO_LARGE"}, status_code=413)
        try:
            body = json.loads(raw.decode("utf-8"))
            started_at = datetime.fromisoformat(body["started_at"])
            health_os.set_apple_transition(started_at)
        except (KeyError, ValueError, TypeError, UnicodeError, json.JSONDecodeError) as exc:
            return JSONResponse({"status": "INVALID_REQUEST", "error": str(exc)}, status_code=400)
        return JSONResponse({"status": "OK", "baseline_era": health_os._load_health(started_at).baseline_era(started_at).value}, headers={"Cache-Control": "no-store"})

    async def health_os_brief(request):
        if not _health_os_authorized(request):
            return JSONResponse({"status": "UNAUTHORIZED"}, status_code=401)
        raw = await security.read_body_limited(request, max_bytes=8_000)
        if raw is None:
            return JSONResponse({"status": "TOO_LARGE"}, status_code=413)
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
            flags = body.get("subjective_flags", [])
            if not isinstance(flags, list) or not all(isinstance(flag, str) for flag in flags):
                raise ValueError("subjective_flags must be a string list")
        except (ValueError, TypeError, UnicodeError, json.JSONDecodeError) as exc:
            return JSONResponse({"status": "INVALID_REQUEST", "error": str(exc)}, status_code=400)
        return JSONResponse({"status": "OK", "brief": health_os.brief(datetime.now(timezone.utc), tuple(flags))}, headers={"Cache-Control": "no-store"})

    def _render(name: str, title: str, desc: str | None = None,
                path: str = "/", extra_head: str = "") -> str:
        ph = telemetry.web_head(config)
        if ph:
            extra_head = f"{extra_head}\n{ph}" if extra_head else ph
        return pages.render_page(
            name, title, desc, public_url=config.public_url, path=path,
            extra_head=extra_head,
        ).replace(
            "{PUBLIC_URL}", config.public_url
        ).replace("{OPERATOR}", pages.operator_html(config)).replace(
            "{OPERATOR_EMAIL}", f" ({config.operator_email})" if config.operator_email else ""
        )

    def _json_ld(data: dict) -> str:
        # ld+json is a data block, never executed — CSP script-src doesn't apply
        return ('<script type="application/ld+json">'
                + json.dumps({"@context": "https://schema.org", **data})
                + "</script>")

    home_page = _render(
        "home.html", "MissingMCP — Your data, in Claude · Garmin MCP Server",
        "Give Claude your Garmin and health data, then just ask — did I eat "
        "enough for today's ride, how did I sleep this week? A hosted Garmin "
        "MCP server: connect in two minutes. Free and open source.",
        extra_head=_json_ld({"@type": "WebSite", "name": "MissingMCP",
                             "url": config.public_url}))

    async def home(request):
        return HTMLResponse(home_page)

    privacy_page = _render(
        "privacy.html", "Privacy — MissingMCP",
        "What MissingMCP stores, what it never stores, and how to revoke "
        "access or delete your data.")

    async def privacy(request):
        return HTMLResponse(privacy_page)

    async def subscribe(request):
        ip = request.client.host if request.client else "unknown"
        if not rate.check(f"subscribe:{ip}", 5, 60):
            return JSONResponse({"ok": False, "error": "rate_limited"}, status_code=429)
        raw = await security.read_body_limited(request, max_bytes=64_000)
        if raw is None:
            return JSONResponse({"ok": False, "error": "too_large"}, status_code=413)
        form = urllib.parse.parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True)
        if (form.get("website", [""])[0] or "").strip():   # honeypot: bots fill it
            return JSONResponse({"ok": True})               # look successful, store nothing
        email = (form.get("email", [""])[0] or "").strip().lower()
        if not security.valid_email(email):
            return JSONResponse({"ok": False, "error": "invalid_email"}, status_code=400)
        store.add_subscriber(conn, email)
        log("subscribe")                                # never log the address itself
        # anonymous conversion event — the email stays local (egress rule)
        telemetry.capture("subscribe", anonymous=True,
                          distinct_id=telemetry.anon_id_from_cookie(request.cookies))
        return JSONResponse({"ok": True})

    async def suggest(request):
        ip = request.client.host if request.client else "unknown"
        if not rate.check(f"suggest:{ip}", 5, 60):
            return JSONResponse({"ok": False, "error": "rate_limited"}, status_code=429)
        raw = await security.read_body_limited(request, max_bytes=64_000)
        if raw is None:
            return JSONResponse({"ok": False, "error": "too_large"}, status_code=413)
        form = urllib.parse.parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True)
        if (form.get("website", [""])[0] or "").strip():
            return JSONResponse({"ok": True})
        email = (form.get("email", [""])[0] or "").strip().lower()
        if not security.valid_email(email):
            return JSONResponse({"ok": False, "error": "invalid_email"}, status_code=400)
        description = (form.get("description", [""])[0] or "").strip()[:2000]
        wants = (form.get("wants_updates", [""])[0] or "").lower() in ("1", "true", "on", "yes")
        store.add_suggestion(conn, email, description, wants)
        log("suggest", wants_updates=wants)
        # anonymous conversion event — email and suggestion text stay local
        telemetry.capture("suggest", anonymous=True,
                          distinct_id=telemetry.anon_id_from_cookie(request.cookies))
        return JSONResponse({"ok": True})

    async def notfound(request):
        # Catch-all for unknown GET paths: humans get the MissingMCP home
        # (with links to every connector) but with a 404 status so
        # API/discovery clients still read it as "not here".
        return HTMLResponse(home_page, status_code=404)

    # Brand assets (the MissingMCP logo mark). Read once at startup and served
    # from memory — same-origin, so CSP `default-src 'self'` covers them
    # without an img-src rule.
    _assets = {n: (_STATIC / n).read_bytes()
               for n in ("icon.png", "favicon-32.png", "apple-touch-icon.png")}
    site_js = (_STATIC / "site.js").read_text()

    async def healthz(request):
        return PlainTextResponse("ok")

    async def metis_lens_context(request):
        """Private retrieval capsule for Metis Lens: read-only and model-free."""
        if not config.metis_lens_context_key or "metis" not in adapters:
            return JSONResponse({"status": "UNAVAILABLE"}, status_code=404)
        expected = "Bearer " + config.metis_lens_context_key
        supplied = request.headers.get("authorization", "")
        if not hmac.compare_digest(supplied, expected):
            return JSONResponse({"status": "UNAUTHORIZED"}, status_code=401)

        raw = await security.read_body_limited(request, max_bytes=6_000)
        if raw is None:
            return JSONResponse({"status": "INVALID_REQUEST"}, status_code=413)
        try:
            body = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError):
            return JSONResponse({"status": "INVALID_REQUEST"}, status_code=400)
        text = body.get("request") if isinstance(body, dict) else None
        if not isinstance(text, str) or not text.strip() or len(text.encode("utf-8")) > 3_500:
            return JSONResponse({"status": "INVALID_REQUEST"}, status_code=400)
        lens_session_id = request.headers.get("x-metis-lens-session")
        if lens_session_id is not None and not re.fullmatch(r"[a-f0-9]{64}", lens_session_id):
            return JSONResponse({"status": "INVALID_REQUEST"}, status_code=400)

        try:
            result = await adapters["metis"].worker.bridge.call_lens_context(text, lens_session_id)
        except LensContextBridgeError as exc:
            return JSONResponse({"status": "UNAVAILABLE", "failure_stage": str(exc)}, status_code=502)
        except Exception:
            # The response intentionally carries no upstream diagnostic or source content.
            return JSONResponse({"status": "UNAVAILABLE"}, status_code=502)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    async def favicon(request):
        # Browsers auto-request /favicon.ico regardless of the <head> link; serve
        # the same 32px PNG mark the pages link, so the tab icon is always the
        # brand rather than a stale second design.
        return Response(_assets["favicon-32.png"], media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})

    # --- crawler & AI-assistant surface, generated from the adapter registry
    base = config.public_url
    robots_txt = ("User-agent: *\nAllow: /\n"
                  + "".join(f"Disallow: /{a.name}/oauth/\n" for a in adapters.values())
                  + f"Sitemap: {base}/sitemap.xml\n")
    sitemap_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "".join(f"  <url><loc>{base}{path}</loc></url>\n"
                  for path in ["/"] + [f"/{a.name}" for a in adapters.values()])
        + "</urlset>\n")
    llms_txt = (
        "# MissingMCP\n\n"
        "> Hosted MCP connectors for Claude and other MCP clients. Users sign in once with "
        "their own account; the gateway handles OAuth 2.1 (PKCE, dynamic client "
        "registration) and forwards MCP traffic to a per-user upstream.\n\n"
        "## Connectors\n"
        + "".join(
            f"- [{a.display_name}]({base}/{a.name}): hosted {a.display_name} MCP "
            f"server. MCP endpoint: {base}/{a.name}/mcp (Streamable HTTP, OAuth 2.1 "
            f"— sign in with your own {a.display_name} account).\n"
            for a in adapters.values())
        + "\n## How to connect\n"
        "- In Claude: Settings → Connectors → Add custom connector → paste the "
        "MCP endpoint URL above.\n\n"
        "## Source\n"
        "- Gateway: https://github.com/VelkyVenik/missingmcp\n")
    # Glama connector-directory ownership proof (glama.ai/mcp/connectors):
    # the email must match the operator's Glama account email.
    glama_json = ('{"$schema": "https://glama.ai/mcp/schemas/server.json",\n'
                  ' "maintainers": ["vaclav@slajs.eu"]}\n')

    # MCP server cards (SEP-2127): pre-connection discovery for scanners that
    # can't get past the OAuth wall (e.g. Smithery). "tools": "dynamic" defers
    # the tool list to a real authorized session.
    def _server_card(a):
        return json.dumps({
            "$schema": "https://static.modelcontextprotocol.io/schemas/mcp-server-card/v1.json",
            "version": "1.0",
            "protocolVersion": "2025-06-18",
            "serverInfo": {"name": f"missingmcp-{a.name}",
                           "title": f"{a.display_name} — MissingMCP",
                           "version": "1.0.0"},
            "description": f"Hosted {a.display_name} MCP server — your "
                           f"{a.display_name} data in Claude and other MCP "
                           "clients. Free and open source.",
            "iconUrl": f"{base}/static/icon.png",
            "documentationUrl": f"{base}/{a.name}",
            "transport": {"type": "streamable-http", "endpoint": f"/{a.name}/mcp"},
            "capabilities": {"tools": {}},
            "authentication": {"required": True, "schemes": ["oauth2"]},
            "tools": "dynamic",
        }, indent=1)

    def _text(body: str, media_type: str):
        async def handler(request):
            return Response(body, media_type=media_type,
                            headers={"Cache-Control": "public, max-age=3600"})
        return handler

    def static_png(name):
        body = _assets[name]

        async def handler(request):
            return Response(body, media_type="image/png",
                            headers={"Cache-Control": "public, max-age=86400"})
        return handler

    def adapter_routes(adapter):
        p = adapter.name
        manager = managers.get(p)          # None for remote-forward adapters
        # SEO pattern scales per adapter: "<Name> MCP Server" is the query
        # people actually search for ("garmin mcp", "whoop mcp", ...).
        landing_desc = (f"Hosted {adapter.display_name} MCP server: connect your "
                        f"{adapter.display_name} account to Claude in two minutes. "
                        "Sign in once, add a URL, start asking. Free and open source.")
        landing_page = _render(
            adapter.landing_template,
            f"{adapter.display_name} MCP Server — Connect {adapter.display_name} "
            "to Claude | MissingMCP",
            landing_desc, path=f"/{p}",
            extra_head=_json_ld({
                "@type": "SoftwareApplication",
                "name": f"{adapter.display_name} MCP Server (MissingMCP)",
                "url": f"{config.public_url}/{p}",
                "applicationCategory": "UtilitiesApplication",
                "operatingSystem": "Web",
                "description": landing_desc,
                "offers": {"@type": "Offer", "price": "0"},
            }))

        async def landing(request):
            return HTMLResponse(landing_page)

        async def meta(request):
            return JSONResponse(oauth.metadata(config, adapter))

        async def prmeta(request):
            return JSONResponse(oauth.protected_resource_metadata(config, adapter))

        async def register(request):
            if not rate.check(f"oauth:{request.client.host}", 20, 60):
                return JSONResponse({"error": "rate_limited"}, status_code=429)
            return await oauth.register_client(request, conn, adapter)

        async def authz_get(request):
            # Throttle per IP like register/token: authz_get mutates process-local
            # state (csrf.issue / put_mfa) on every call. Shares the oauth: bucket.
            if not rate.check(f"oauth:{request.client.host}", 20, 60):
                return HTMLResponse("Too many attempts, wait a minute.", status_code=429)
            return await oauth.authorize_get(request, adapter, auth_state, conn, config)

        async def authz_post(request):
            if not rate.check(f"login:{request.client.host}", 5, 60):
                return HTMLResponse("Too many attempts, wait a minute.", status_code=429)
            return await oauth.authorize_post(request, adapter, auth_state, conn, config)

        async def callback(request):
            if not rate.check(f"login:{request.client.host}", 5, 60):
                return HTMLResponse("Too many attempts, wait a minute.", status_code=429)
            return await oauth.authorize_callback(request, adapter, auth_state, conn, config)

        async def token(request):
            if not rate.check(f"oauth:{request.client.host}", 20, 60):
                return JSONResponse({"error": "rate_limited"}, status_code=429)
            return await oauth.token_exchange(request, conn, config)

        def mcp(method):
            async def handler(request):
                return await proxy.handle_mcp(request, method, adapter, conn, manager,
                                              config, config.gateway_secret, rate)
            return handler

        routes = [
            Route(f"/{p}", landing, methods=["GET"]),
            Route(f"/.well-known/oauth-authorization-server/{p}", meta, methods=["GET"]),
            Route(f"/.well-known/oauth-protected-resource/{p}/mcp", prmeta, methods=["GET"]),
            Route(f"/{p}/oauth/register", register, methods=["POST"]),
            Route(f"/{p}/oauth/authorize", authz_get, methods=["GET"]),
        ]
        if is_upstream_oauth(adapter):
            # login happens at the provider: callback instead of a form POST
            routes.append(Route(f"/{p}/oauth/callback", callback, methods=["GET"]))
        else:
            routes.append(Route(f"/{p}/oauth/authorize", authz_post, methods=["POST"]))
        routes += [
            Route(f"/{p}/oauth/token", token, methods=["POST"]),
            Route(f"/{p}/mcp", mcp("POST"), methods=["POST"]),
            Route(f"/{p}/mcp", mcp("GET"), methods=["GET"]),
            Route(f"/{p}/mcp", mcp("DELETE"), methods=["DELETE"]),
        ]
        return routes

    @contextlib.asynccontextmanager
    async def lifespan(app):
        stop = asyncio.Event()

        async def loop():
            last_stats = None
            while not stop.is_set():
                if bk.enabled and bk.due():
                    # bk.run never raises; to_thread keeps the loop responsive
                    await asyncio.to_thread(bk.run)
                if dr.enabled and dr.due():
                    # dr.run never raises; opens its own read-only DB connection
                    await asyncio.to_thread(dr.run)
                with contextlib.suppress(Exception):
                    for manager in managers.values():
                        await manager.reap_idle()
                    store.cleanup_expired_codes(conn)
                    store.cleanup_expired_tokens(conn)
                    _run_data_cleanup(conn, config.orphan_client_ttl, RETIRED_ADAPTERS,
                                      config.data_dir)
                    rate.gc()
                    for manager in managers.values():
                        manager.write_snapshot()  # refresh idle_seconds periodically
                    stats = {**store.stats_counts(conn),
                             "active_workers": sum(m.active_count()
                                                   for m in managers.values())}
                    if stats != last_stats:  # log only when something changed
                        log("stats", **stats)
                        last_stats = stats
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=60)

        task = asyncio.create_task(loop())
        metis_task = (asyncio.create_task(adapters["metis"].worker.run(stop))
                      if "metis" in adapters else None)
        log("gateway-started", port=config.port)
        try:
            yield
        finally:
            stop.set()
            task.cancel()
            if metis_task:
                metis_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await metis_task
                adapters["metis"].queue.close()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            for manager in managers.values():
                manager.shutdown()
            # blocking queue flush (SDK + OTLP) — keep it off the event loop
            await asyncio.to_thread(telemetry.shutdown)

    routes = [
        Route("/", home, methods=["GET"]),
        Route("/privacy", privacy, methods=["GET"]),
        Route("/subscribe", subscribe, methods=["POST"]),
        Route("/suggest", suggest, methods=["POST"]),
        Route("/healthz", healthz, methods=["GET"]),
        Route("/asana-dispatch/oauth/setup", asana_dispatch_setup, methods=["GET"]),
        Route("/asana-dispatch/oauth/start", asana_dispatch_start, methods=["POST"]),
        Route("/asana-dispatch/oauth/callback", asana_dispatch_callback, methods=["GET"]),
        Route("/asana-dot/event", asana_dot_event, methods=["POST"]),
        Route("/metis/lens-context", metis_lens_context, methods=["POST"]),
        Route("/health-os/ingest", health_os_ingest, methods=["POST"]),
        Route("/health-os/quality", health_os_quality, methods=["GET"]),
        Route("/health-os/transition", health_os_transition, methods=["POST"]),
        Route("/health-os/brief", health_os_brief, methods=["POST"]),
        Route("/favicon.ico", favicon, methods=["GET"]),
        Route("/robots.txt", _text(robots_txt, "text/plain"), methods=["GET"]),
        Route("/sitemap.xml", _text(sitemap_xml, "application/xml"), methods=["GET"]),
        Route("/llms.txt", _text(llms_txt, "text/plain"), methods=["GET"]),
        Route("/.well-known/glama.json", _text(glama_json, "application/json"), methods=["GET"]),
        Route("/static/site.js", _text(site_js, "application/javascript"), methods=["GET"]),
        # posthog-js bootstrap (CSP forbids inline scripts, so it's a same-origin
        # file); registered unconditionally, empty JS when telemetry is off.
        Route("/static/ph.js",
              _text(telemetry.web_bootstrap_js(config) if telemetry.enabled() else "",
                    "application/javascript"), methods=["GET"]),
        Route("/static/icon.png", static_png("icon.png"), methods=["GET"]),
        Route("/static/favicon-32.png", static_png("favicon-32.png"), methods=["GET"]),
        Route("/static/apple-touch-icon.png", static_png("apple-touch-icon.png"), methods=["GET"]),
    ]
    for a in adapters.values():
        routes.extend(adapter_routes(a))
        # Server card under every path convention scanners are known to probe:
        # endpoint-relative and the SEP-2127 multi-server sub-path.
        card = _text(_server_card(a), "application/json")
        routes.append(Route(f"/{a.name}/mcp/.well-known/mcp/server-card.json", card, methods=["GET"]))
        routes.append(Route(f"/.well-known/mcp-server-card/{a.name}", card, methods=["GET"]))
    # Origin-root card (single-card convention): the first registered public
    # adapter. The private Metis adapters are never promoted to the root card.
    public = next((a for a in adapters.values() if not a.name.startswith("metis")), None)
    if public is not None:
        routes.append(Route("/.well-known/mcp/server-card.json",
                            _text(_server_card(public), "application/json"),
                            methods=["GET"]))
    # Catch-all (must stay last): unknown GET paths get the home page.
    routes.append(Route("/{path:path}", notfound, methods=["GET"]))
    app = Starlette(routes=routes, lifespan=lifespan)
    if telemetry.enabled():
        # widen CSP for posthog-js: scripts load via the web host (the managed
        # reverse proxy in production), events post back to the same host
        ph_hosts = {config.posthog_web_host, telemetry.asset_host(config.posthog_web_host)}
        sec_headers = security.security_headers(
            script_hosts=tuple(sorted(ph_hosts)), connect_hosts=tuple(sorted(ph_hosts)))
    else:
        sec_headers = security.security_headers()
    app.add_middleware(SecurityHeadersMiddleware, headers=sec_headers)
    return app


def _load_dotenv(path: str = ".env") -> None:
    """Minimal .env loader for running outside Docker (compose uses env_file).
    Real environment variables take precedence over .env values."""
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.readlines()
    except FileNotFoundError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        os.environ.setdefault(key, val)


def main() -> None:
    import uvicorn
    from .log import setup_logging, resolve_log_level
    _load_dotenv()
    setup_logging()
    config = load_config()
    # access_log off: we emit our own structured mcp-request events; uvicorn's
    # per-request "POST /mcp 200" lines would just duplicate them.
    # log_config=None: don't let uvicorn install its own STDERR handlers — its
    # records propagate to the root logger, where log.py's _StructuredHandler
    # turns them into JSON on stdout (Railway reads plain stderr as error).
    # proxy_headers + forwarded_allow_ips: the container is only reachable via
    # the TLS edge (Railway), so without trusting X-Forwarded-For every request's
    # client.host is the shared edge IP and all per-IP rate limits collapse into
    # one global bucket. Default "*" makes uvicorn take the LEFTMOST X-Forwarded-For
    # entry — which on Railway is the real client IP and is NOT client-spoofable:
    # Railway's edge controls that leftmost position ("clients can send a spoofed
    # X-Forwarded-For, but the real client IP will always be the leftmost entry
    # since our edge proxy appends to the chain" — Railway support). SELF-HOST
    # CAVEAT: behind a proxy that appends to (rather than controls) a client's
    # X-Forwarded-For, "*" + leftmost is spoofable — set FORWARDED_ALLOW_IPS to
    # your proxy's IP(s) so uvicorn walks the trusted hops from the right instead.
    uvicorn.run(build_app(config), host="0.0.0.0", port=config.port,
                log_level=resolve_log_level(), access_log=False, log_config=None,
                proxy_headers=True,
                forwarded_allow_ips=os.environ.get("FORWARDED_ALLOW_IPS", "*"))
