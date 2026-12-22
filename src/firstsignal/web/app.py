"""FastAPI app: JSON API under /api + static dashboard at /.

Open-source edition: single-user. Every request is the local operator (see accounts.py); there are no
accounts, sessions or plans. Protect a reachable server with FS_AUTH_USER / FS_AUTH_PASS (basic auth)
or a proxy of your own. The chat panel additionally needs FS_CHAT_TOKEN.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles


class HomeMarketJSONResponse(JSONResponse):
    """The site calls the reader's market 国内. Stored text (model verdicts, briefs, source titles) and whatever
    a model writes next may still say 中国大陆, so the wording is settled once, where data leaves the API."""

    def render(self, content: Any) -> bytes:
        return super().render(content).replace("中国大陆".encode(), "国内".encode())

from .. import chat as chatmod
from .. import custom_boards as cb
from .. import follows as fl
from .. import launch as lp
from .. import source_config as srccfg
from ..accounts import Accounts, AuthError, RateGate, public_user
from ..cards import REVIEW_DAYS
from ..config import Config, load_config
from ..eventstore import EventStore
from ..markets import BOARDS
from ..redact import redact_obj
from ..storage import Store
from . import queries
from .auth import BasicAuthMiddleware, auth_credentials
from .runner import RunManager

STATIC = Path(__file__).parent / "static"
COOKIE = "fs_session"
log = logging.getLogger("firstsignal.web")


def create_app(config_path: str | Path | None = None, interval: float | None = None,
               config: Config | None = None, chat_service: "chatmod.ChatService | None" = None) -> FastAPI:
    """`interval` (seconds) starts a background scheduler running the pipeline periodically."""
    cfg = config or load_config(config_path)
    runner = RunManager(config_path)

    chat = chat_service
    if chat is None:
        try:
            chat = chatmod.ChatService(Path(cfg.db).parent)
        except Exception as e:  # chat is optional; never block the dashboard
            chat = None
            log.warning("chat disabled: %s", e)

    st0 = Store(cfg.db)
    try:
        EventStore(st0).mark_interrupted()  # schema + migrations; clear runs killed by the last restart
        Accounts(st0).bootstrap_admin()
        srccfg.SourceOverrides(st0).all()  # schema; saved credentials become known to the redactor
    finally:
        st0.close()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        follow_stop = threading.Event()
        if interval:
            runner.start_scheduler(interval)
            fl.start_loop(cfg.db, follow_stop, float(os.environ.get("FS_FOLLOW_LOOP_SECONDS", "120")))
        yield
        follow_stop.set()
        runner.stop()
        if chat is not None and hasattr(chat.engine, "close"):
            chat.engine.close()

    # No public /docs, /redoc, /openapi.json: don't hand out an API map.
    app = FastAPI(title="FirstSignal", version="0.2.0", lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None,
                  default_response_class=HomeMarketJSONResponse)
    app.state.config, app.state.runner = cfg, runner
    suggest_gate = RateGate(int(os.environ.get("FS_SUGGEST_PER_HOUR", "20")), 3600)
    brief_gate = RateGate(int(os.environ.get("FS_BRIEFS_PER_HOUR", "20")), 3600)   # on-demand briefs = one model call each
    tool_gate = RateGate(int(os.environ.get("FS_TOOLS_PER_HOUR", "20")), 3600)

    @contextmanager
    def session() -> Iterator[tuple[Store, EventStore]]:
        """One SQLite connection per request, opened and closed in the handler's thread."""
        store = Store(cfg.db)
        try:
            yield store, EventStore(store)
        finally:
            store.close()

    def client_ip(request: Request) -> str:
        return request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (request.client.host if request.client else "?")

    @app.middleware("http")
    async def access(request: Request, call_next):
        path = request.url.path
        request.state.user, request.state.users_mode = None, False
        if path.startswith("/api/") and not path.startswith("/api/auth/"):
            st = Store(cfg.db)
            try:
                acc = Accounts(st)
                if acc.users_mode():
                    request.state.users_mode = True
                    u = acc.session_user(request.cookies.get(COOKIE))
                    if u is None:
                        return JSONResponse({"detail": "请先登录", "login_required": True}, status_code=401)
                    request.state.user = u
            finally:
                st.close()
        resp = await call_next(request)
        if path in ("/", "/welcome") or path.startswith("/static/"):
            # Deploys change the SPA in place: make browsers revalidate (ETag) instead of reusing stale JS.
            resp.headers["Cache-Control"] = "no-cache"
        return resp

    creds = auth_credentials()
    if creds:
        app.add_middleware(BasicAuthMiddleware, user=creds[0], password=creds[1])

    @app.exception_handler(AuthError)
    async def auth_error(_request: Request, exc: AuthError):
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    @app.exception_handler(lp.LaunchError)
    async def launch_error(_request: Request, exc: lp.LaunchError):
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    @app.exception_handler(srccfg.SourceConfigError)
    async def source_config_error(_request: Request, exc: srccfg.SourceConfigError):
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    # ── access helpers ──
    def user_of(request: Request) -> dict[str, Any] | None:
        return getattr(request.state, "user", None)

    def is_admin(request: Request) -> bool:
        u = user_of(request)
        return not getattr(request.state, "users_mode", False) or (u is not None and u.get("role") == "admin")

    def require_admin(request: Request) -> None:
        if not is_admin(request):
            raise HTTPException(403, "需要管理员权限")

    def allowed(request: Request, store: Store) -> set[str]:
        return Accounts(store).allowed_boards(user_of(request) if request.state.users_mode else None)

    def check_board(request: Request, store: Store, board: str) -> None:
        if board not in allowed(request, store):
            raise HTTPException(403, "没有权限查看这个板块" if board in BOARDS else "板块不存在")

    @app.get("/healthz", include_in_schema=False)
    def healthz():
        return {"ok": True}

    # ── auth ──
    BOARD_FIELDS = ("id", "board", "name", "description", "keywords_en", "keywords_zh", "sources", "last_run_at",
                    "last_status", "last_count", "last_new", "auto_keywords", "user_id", "owner", "pinned")

    def board_view(x: dict[str, Any], admin: bool) -> dict[str, Any]:
        """A custom board as the SPA gets it. `can_edit`: 常驻板块 are changed by admins only; everyone else
        reads them and, as with the built-in boards' runs, is not shown the collection status line."""
        d = {k: x.get(k) for k in BOARD_FIELDS} | {"running": cb.is_running(x["id"]), "can_edit": admin or not x["pinned"]}
        if not d["can_edit"]:
            d["last_status"] = None
        return d

    def me_payload(store: Store, u: dict[str, Any] | None, users_mode: bool) -> dict[str, Any]:
        acc = Accounts(store)
        boards_allowed = acc.allowed_boards(u if users_mode else None)
        admin = (not users_mode) or bool(u and u.get("role") == "admin")
        bs = cb.Boards(acc)
        custom = [x for x in bs.list(u if users_mode else None, all_users=admin) if not x["pinned"]]
        ent = acc.entitlements(u if users_mode else None)
        models = chatmod.models()
        if ent.get("models") != "*":
            models = [m for m in models if m["id"] in ent["models"]]
        return {
            "users_mode": users_mode, "user": public_user(u, acc) if users_mode else None,
            "is_admin": admin,
            "boards": [{"id": b, "label": BOARDS[b]} for b in BOARDS if b in boards_allowed],
            "custom_boards": [board_view(x, admin) for x in custom],
            # 常驻板块: listed for every user after the built-in boards; not part of anyone's custom_limit
            "pinned_boards": [board_view(x, admin) for x in bs.pinned()],
            "custom_limit": ent["custom_boards"], "chat_models": [{k: m.get(k) for k in ("id", "label", "note")} for m in models],
            "searchers": cb.SEARCHERS, "custom_interval_hours": float(os.environ.get("FS_CUSTOM_INTERVAL_HOURS", cb.INTERVAL_HOURS)),
        }

    @app.get("/api/auth/me")
    def auth_me(request: Request):
        with session() as (store, _):
            return me_payload(store, None, False)  # always the single local user

    async def body_of(request: Request) -> dict[str, Any]:
        try:
            b = await request.json()
        except ValueError:
            b = None
        if not isinstance(b, dict):
            raise HTTPException(400, "请求内容必须是 JSON 对象")
        return b


    # ── 信源配置 (admin): switches, params and credentials layered on firstsignal.yaml ──
    async def json_object(request: Request) -> dict[str, Any]:
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise HTTPException(400, "请求内容必须是 JSON 对象")
        return body

    def source_state(store: Store, name: str | None = None) -> list[dict[str, Any]]:
        """Never contains credential values: only whether each one is set and where it comes from."""
        return redact_obj(srccfg.state(cfg, srccfg.SourceOverrides(store).all(), name))

    @app.get("/api/admin/sources")
    def admin_sources(request: Request):
        require_admin(request)
        with session() as (store, _):
            return {"sources": source_state(store)}

    @app.patch("/api/admin/sources/{name}")
    async def admin_source_update(name: str, request: Request):
        require_admin(request)
        b = await json_object(request)
        changes = {k: b[k] for k in ("enabled", "params") if k in b}
        if not changes:
            raise HTTPException(400, "没有要修改的内容")
        with session() as (store, _):
            srccfg.SourceOverrides(store).update(name, **changes)
            log.info("source %s: admin changed %s", name, "/".join(changes))
            return {"source": source_state(store, name)[0]}

    @app.put("/api/admin/sources/{name}/credentials/{cred}")
    async def admin_source_set_credential(name: str, cred: str, request: Request):
        require_admin(request)
        b = await json_object(request)
        with session() as (store, _):
            srccfg.SourceOverrides(store).set_secret(name, cred, b.get("value"))
            log.info("source %s: admin saved credential %s", name, cred)
            return {"source": source_state(store, name)[0]}

    @app.delete("/api/admin/sources/{name}/credentials/{cred}")
    def admin_source_delete_credential(name: str, cred: str, request: Request):
        require_admin(request)
        with session() as (store, _):
            removed = srccfg.SourceOverrides(store).delete_secret(name, cred)
            if removed:
                log.info("source %s: admin removed credential %s", name, cred)
            return {"removed": removed, "source": source_state(store, name)[0]}

    # ── 常驻板块 (admin): custom boards every user sees next to the built-in ones ──
    @app.post("/api/admin/boards")
    async def admin_create_pinned_board(request: Request):
        require_admin(request)
        b = await body_of(request)
        with session() as (store, _):
            bd, created = cb.Boards(Accounts(store)).create_pinned(b.get("name", ""), b.get("description", ""),
                                                                   b.get("keywords_en"), b.get("keywords_zh"), b.get("sources"))
        if not created:
            raise HTTPException(409, f"已有同名的常驻板块 #{bd['id']}「{bd['name']}」")
        log.info("pinned board #%s created", bd["id"])
        cb.run_async(bd["id"], cfg.db)
        return bd

    @app.post("/api/admin/boards/{bid}/pin")
    def admin_pin_board(bid: int, request: Request):
        require_admin(request)
        with session() as (store, _):
            bd = cb.Boards(Accounts(store)).pin(bid)
        log.info("board #%s pinned", bid)
        return bd

    @app.post("/api/admin/boards/{bid}/unpin")
    def admin_unpin_board(bid: int, request: Request):
        """The board becomes an ordinary custom board of the admin who unpins it (ownerless in open mode)."""
        require_admin(request)
        with session() as (store, _):
            bd = cb.Boards(Accounts(store)).unpin(bid, user_of(request))
        log.info("board #%s unpinned", bid)
        return bd

    # ── custom boards ──
    @app.get("/api/boards")
    def boards_list(request: Request):
        with session() as (store, _):
            u = user_of(request)
            bs = cb.Boards(Accounts(store))
            admin = is_admin(request)
            return {"boards": [x for x in bs.list(u, all_users=admin and u is None) if not x["pinned"]],
                    "pinned": [x if admin else {**x, "last_status": None} for x in bs.pinned()]}

    @app.post("/api/boards/suggest")
    async def boards_suggest(request: Request):
        u = user_of(request)
        if not suggest_gate.hit(f"u{u['id']}" if u else client_ip(request)):
            raise HTTPException(429, "联想太频繁，稍后再试")
        b = await request.json()
        if not (b.get("name") or "").strip():
            raise HTTPException(400, "先填板块名称")
        return cb.suggest_keywords(b["name"].strip()[:30], (b.get("description") or "")[:500])

    @app.post("/api/boards")
    async def boards_create(request: Request):
        b = await request.json()
        with session() as (store, _):
            bd = cb.Boards(Accounts(store)).create(user_of(request), b.get("name", ""), b.get("description", ""),
                                                   b.get("keywords_en"), b.get("keywords_zh"), b.get("sources"))
        cb.run_async(bd["id"], cfg.db)
        return bd

    @app.patch("/api/boards/{bid}")
    async def boards_update(bid: int, request: Request):
        b = await request.json()
        with session() as (store, _):
            return cb.Boards(Accounts(store)).update(bid, user_of(request), **b)

    @app.delete("/api/boards/{bid}")
    def boards_delete(bid: int, request: Request):
        with session() as (store, _):
            cb.Boards(Accounts(store)).delete(bid, user_of(request))
        return {"ok": True}

    @app.post("/api/boards/{bid}/run", status_code=202)
    def boards_run(bid: int, request: Request):
        with session() as (store, _):
            bd = cb.Boards(Accounts(store)).owned(bid, user_of(request))
        if bd.get("last_run_at") and not is_admin(request):
            last = datetime.fromisoformat(bd["last_run_at"])
            if datetime.now(timezone.utc) - last < timedelta(hours=1):
                raise HTTPException(429, "每个板块 1 小时内只能手动刷新一次")
        return {"started": cb.run_async(bid, cfg.db)}

    # ── 博主跟踪 ──
    @app.get("/api/follows")
    def follows_list(request: Request):
        u = user_of(request)
        with session() as (store, _):
            f = fl.Follows(store)
            accs = f.list(u)
            for a in accs:
                a["running"] = a["id"] in fl._running
            return {"accounts": accs, "limits": f.limits(u), "platforms": fl.PLATFORMS,
                    "x_enabled": bool(os.environ.get("X_BEARER_TOKEN"))}

    @app.post("/api/follows")
    async def follows_add(request: Request):
        b = await request.json()
        with session() as (store, _):
            acc = fl.Follows(store).add(user_of(request), str(b.get("target") or "")[:300], b.get("platform") or None)
        fl.refresh_async(acc["id"], cfg.db)
        return acc

    @app.delete("/api/follows/{aid}")
    def follows_remove(aid: int, request: Request):
        with session() as (store, _):
            fl.Follows(store).remove(user_of(request), aid)
        return {"ok": True}

    @app.post("/api/follows/{aid}/refresh", status_code=202)
    def follows_refresh(aid: int, request: Request):
        u = user_of(request)
        with session() as (store, _):
            f = fl.Follows(store)
            if not f.follows(u, aid):
                raise HTTPException(404, "没有跟踪这个账号")
            a = f.account(aid)
        if a.get("last_fetch_at") and not is_admin(request):
            if datetime.now(timezone.utc) - datetime.fromisoformat(a["last_fetch_at"]) < timedelta(minutes=5):
                raise HTTPException(429, "刚刚更新过，5 分钟后再试")
        return {"started": fl.refresh_async(aid, cfg.db)}

    @app.get("/api/follows/posts")
    def follows_posts(request: Request, account: Optional[int] = None, min_importance: int = 0,
                      limit: int = 60, before: Optional[str] = None):
        with session() as (store, _):
            return {"posts": fl.Follows(store).posts(user_of(request), account, min_importance, limit, before)}

    # ── intel ──
    @app.get("/api/stats")
    def get_stats(request: Request, board: Optional[str] = "tech"):
        board = board or "tech"
        with session() as (store, es):
            check_board(request, store, board)
            out = queries.stats(cfg, es, store, board=board)
        if not is_admin(request):
            out["boards"] = {board: out["boards"].get(board, 0)}  # not how much other boards (private, closed) hold
            out["sources"] = [{k: s.get(k) for k in ("name", "board", "enabled")} for s in out.get("sources", [])]
            lr = out.get("last_run") or {}
            out["last_run"] = {k: lr.get(k) for k in ("id", "status", "started_at", "finished_at")} if lr else None
        out["running_run_id"] = runner.active
        return out

    @app.get("/api/events")
    def list_events(request: Request, min_score: Optional[float] = None, barrier_type: Optional[str] = None,
                    source: Optional[str] = None, q: Optional[str] = None,
                    limit: int = Query(200, ge=1, le=1000), board: Optional[str] = "tech",
                    sort: str = Query("hot", pattern="^(hot|score|new)$")):
        # sort: hot = stored score with per-board time decay (default), score = stored score, new = first_seen.
        # The cut to `limit` happens after sorting (inside list_events); `score` in the payload is never decayed.
        board = board or "tech"
        with session() as (store, es):
            if board == "all":
                ok = allowed(request, store)
                events = [e for e in es.list_events(min_score=min_score, barrier_type=barrier_type or None,
                                                    source=source or None, q=q or None, limit=limit * 3, sort=sort)
                          if (e.get("board") or "tech") in ok][:limit]
            else:
                check_board(request, store, board)
                events = es.list_events(min_score=min_score, barrier_type=barrier_type or None,
                                        source=source or None, q=q or None, limit=limit, board=board, sort=sort)
            lp.annotate(lp.Launch(store), events, user_of(request))  # stage + fit on tech leads
            queries.annotate_folds(store, events)  # same-vendor topic cards stack in the feed
        return {"count": len(events), "min_score_default": cfg.thresholds.min_score, "sort": sort, "events": events}

    @app.get("/api/events/{event_id}")
    def get_event(event_id: str, request: Request):
        with session() as (store, es):
            ev = es.get_event(event_id)
            if ev is None:
                raise HTTPException(404, f"event {event_id} not found")
            check_board(request, store, ev.get("board") or "tech")
            card = store.conn.execute(
                "SELECT markdown, created_at, review_due, reviewed FROM cards "
                "WHERE event_id=? ORDER BY created_at DESC LIMIT 1", (event_id,)).fetchone()
            card = dict(card) if card else None
            lp.annotate(lp.Launch(store), [ev], user_of(request))
            from .. import lookup
            ev["trend"] = lookup.get_trend(store, event_id)  # overseas search interest (Google Trends via SerpApi)
        ev["card"] = card
        if card:
            ev["review_due"] = card["review_due"]
        else:
            base = datetime.fromisoformat(ev["updated_at"]).astimezone(timezone.utc)
            ev["review_due"] = (base + timedelta(days=REVIEW_DAYS)).isoformat()
        ev["min_score"] = cfg.thresholds.min_score
        return ev

    @app.get("/api/cards")
    def list_cards(request: Request, limit: int = Query(100, ge=1, le=1000)):
        require_admin(request)
        with session() as (store, _):
            cards = queries.cards(store, limit)
        return {"count": len(cards), "cards": cards}

    # ── launch: briefs, fit, projects, reviews, tools (tech board only) ──
    def lead_event(request: Request, store: Store, es: EventStore, event_id: str) -> dict[str, Any]:
        ev = es.get_event(event_id)
        if ev is None:
            raise HTTPException(404, "找不到这条线索，可能已被重新归并")
        check_board(request, store, ev.get("board") or "tech")
        return ev

    def gate_key(request: Request) -> str:
        u = user_of(request)
        return f"u{u['id']}" if u else client_ip(request)

    @app.get("/api/launch/profile")
    def launch_profile(request: Request):
        with session() as (store, _):
            prof = lp.Launch(store).profile(user_of(request))
        return {"profile": prof, "skill_options": [{"id": k, "label": v} for k, v in lp.SKILLS.items()]}

    @app.put("/api/launch/profile")
    def launch_profile_save(request: Request, b: dict = Body(...)):
        with session() as (store, _):
            prof = lp.Launch(store).save_profile(user_of(request), b.get("skills") or [], b.get("hours_per_week"),
                                                 b.get("budget_cny"))
        return {"profile": prof, "skill_options": [{"id": k, "label": v} for k, v in lp.SKILLS.items()]}

    @app.get("/api/launch/picks")
    def launch_picks(request: Request, days: int = Query(7, ge=1, le=30), limit: int = Query(3, ge=1, le=10)):
        with session() as (store, es):
            check_board(request, store, "tech")
            got = lp.picks(lp.Launch(store), es, user_of(request), days=days, limit=limit,
                           min_score=cfg.thresholds.candidate_score)
        return {"days": days, "picks": got}

    @app.get("/api/launch/track")
    def launch_track(request: Request, limit: int = Query(50, ge=1, le=200)):
        with session() as (store, es):
            check_board(request, store, "tech")
            return lp.track(lp.Launch(store), es, limit=limit)

    @app.get("/api/launch/leads/{event_id}")
    def launch_lead(event_id: str, request: Request):
        with session() as (store, es):
            ev = lead_event(request, store, es, event_id)
            return lp.lead(lp.Launch(store), es, ev, user_of(request))

    @app.post("/api/launch/leads/{event_id}/brief")
    def launch_brief(event_id: str, request: Request):
        with session() as (store, es):
            ev = lead_event(request, store, es, event_id)
            lx = lp.Launch(store)
            # Only a brief that has to be written costs a model call; cached ones are free.
            if lx.brief(event_id) is None and not brief_gate.hit(gate_key(request)):
                raise HTTPException(429, "生成太频繁，过一会儿再试")
            return {"brief": lp.for_user(lx.ensure_brief(ev), lx.profile(user_of(request)))}

    @app.post("/api/launch/leads/{event_id}/tools")
    def launch_tool(event_id: str, request: Request, b: dict = Body(...)):
        with session() as (store, es):
            ev = lead_event(request, store, es, event_id)
            lx = lp.Launch(store)
            if lx.tools_today(user_of(request)) >= int(os.environ.get("FS_TOOLS_DAILY", "30")):
                raise HTTPException(429, "今天生成的次数用完了，明天再来")
            if not tool_gate.hit(gate_key(request)):
                raise HTTPException(429, "生成太频繁，过一会儿再试")
            return lx.make_tool(user_of(request), ev, str(b.get("kind") or ""))

    @app.get("/api/projects")
    def projects_list(request: Request):
        with session() as (store, es):
            return {"projects": lp.Launch(store).projects(user_of(request), es),
                    "statuses": [{"id": k, "label": v} for k, v in lp.STATUSES.items()]}

    @app.post("/api/projects")
    def projects_add(request: Request, b: dict = Body(...)):
        with session() as (store, es):
            ev = lead_event(request, store, es, str(b.get("event_id") or ""))
            return lp.Launch(store).add_project(user_of(request), ev, es)

    @app.patch("/api/projects/{pid}")
    def projects_update(pid: int, request: Request, b: dict = Body(...)):
        fields = {k: b[k] for k in ("status", "note", "income_cny") if k in b}
        with session() as (store, es):
            return lp.Launch(store).update_project(user_of(request), pid, es, **fields)

    @app.delete("/api/projects/{pid}")
    def projects_remove(pid: int, request: Request):
        with session() as (store, _):
            if not lp.Launch(store).remove_project(user_of(request), pid):
                raise HTTPException(404, "项目不存在")
        return {"ok": True}

    @app.get("/api/policy")
    def get_policy(request: Request):
        # Operator view (snapshots, raw diffs, reader verdicts). Users get real changes as feed events.
        require_admin(request)
        with session() as (store, _):
            pages = queries.policy(cfg, store)
            enabled = any(s.name == "policy_watch" and s.enabled for s in queries.effective_sources(cfg, store))
        return {"enabled": enabled, "pages": pages}

    @app.get("/api/sources")
    def get_sources(request: Request):
        require_admin(request)
        with session() as (store, es):
            return {"sources": redact_obj(queries.sources_status(cfg, es, store))}

    @app.post("/api/run", status_code=202)
    def post_run(request: Request):
        require_admin(request)
        rid, started = runner.trigger("manual")
        return {"run_id": rid, "started": started, "status": "running"}

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str, request: Request):
        rec = runner.get(run_id)
        if rec is None:
            with session() as (_, es):
                rec = es.get_run(run_id)
        if rec is None:
            raise HTTPException(404, "run not found")
        rec = redact_obj(rec)
        if not is_admin(request):  # progress polling only; per-source errors/stats are admin-only
            rec = {k: rec.get(k) for k in ("id", "status", "started_at", "finished_at")}
        return rec

    # ── 问问 AI ──
    def chat_guard(request: Request) -> dict[str, Any] | None:
        """Users mode: session + plan quota. Open mode: FS_CHAT_TOKEN header. Returns the user (or None)."""
        if chat is None:
            raise HTTPException(503, "对话功能未启用")
        if request.state.users_mode:
            u = user_of(request)
        else:
            want, got = chat.token(), request.headers.get("x-chat-token", "")
            if not want:
                raise HTTPException(503, "服务器未配置 FS_CHAT_TOKEN")
            if not got or not secrets.compare_digest(got, want):
                raise HTTPException(401, "对话口令不正确")
            u = None
        if not chat.limiter.allow(client_ip(request)):
            raise HTTPException(429, "说得太快了，稍等几分钟再问")
        return u

    @app.get("/api/chat/models")
    def chat_models(request: Request):
        if chat is None:
            return {"enabled": False, "models": [], "reason": "对话功能未启用"}
        info = chat.info()
        if request.state.users_mode:
            with session() as (store, _):
                acc = Accounts(store)
                u = user_of(request)
                ent = acc.entitlements(u)
                if ent.get("models") != "*":
                    info["models"] = [m for m in info["models"] if m["id"] in ent["models"]]
                info.update(enabled=bool(info["models"]), needs_token=False, reason=None if info["models"] else "未配置模型",
                            quota={"daily": ent["chat_daily"], "used": acc.chat_used(u["id"])} if u.get("role") != "admin" else None,
                            logged=True)  # transcripts are stored (admin console): the panel says so
        return info

    @app.post("/api/chat/verify")
    def chat_verify(request: Request):
        chat_guard(request)
        return {"ok": True}

    @app.post("/api/chat")
    async def chat_send(request: Request):
        u = chat_guard(request)
        body = await request.json()
        message = str(body.get("message") or "").strip()
        if not message:
            raise HTTPException(400, "消息为空")
        if len(message) > chatmod.MAX_MESSAGE:
            raise HTTPException(413, f"消息太长（上限 {chatmod.MAX_MESSAGE} 字）")
        with session() as (store, es):
            ok_boards = allowed(request, store)
            model = body.get("model")
            if u is not None:
                acc = Accounts(store)
                ent = acc.entitlements(u)
                if ent.get("models") != "*" and model not in ent["models"]:
                    # first allowed model that is actually configured — never fall back to a model outside the list
                    model = next((m["id"] for m in chatmod.models() if m["id"] in ent["models"]), None)
                    if model is None:
                        raise HTTPException(503, "暂时没有可用的对话模型")
                acc.chat_consume(u)  # raises 429 over quota
            cx = body.get("context") if isinstance(body.get("context"), dict) else {}
            if cx.get("kind") == "follow":
                f = fl.Follows(store)
                aid = int(cx["account"]) if str(cx.get("account") or "").isdigit() else None
                a = f.account(aid) if aid and f.follows(u, aid) else None
                label, ctx_text = fl.chat_context(f.posts(u, a["id"] if a else None, limit=30),
                                                  (a.get("display_name") or a["handle"]) if a else "")
            else:
                label, ctx_text = chatmod.build_context(es, body.get("context"), ok_boards)

        # How the answer ended: "aborted" until the stream reaches its end.
        outcome: dict[str, Any] = {"model": model, "status": "aborted", "error": "客户端断开连接", "text": []}

        async def stream():
            def sse(ev: str, data) -> str:
                return f"event: {ev}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
            yield sse("status", {"state": "thinking", "context": label})
            try:
                parts: dict[str, list[str]] = {"reasoning": [], "text": outcome["text"]}
                async for kind, payload in chat.astream(body.get("conversation_id"), model, message, label, ctx_text):
                    if kind in ("reasoning", "text"):
                        parts[kind].append(payload)
                        yield sse(kind, {"d": payload})
                    else:
                        if kind == "start":
                            outcome["model"] = payload.get("model") or outcome["model"]
                        yield sse(kind, payload)
                        if kind == "final":  # legacy whole-message event for tabs still running the pre-stream UI
                            yield sse("message", {**payload, "text": "".join(parts["text"]),
                                                  "reasoning": "".join(parts["reasoning"])})
                outcome.update(status="ok", error=None)
            except chatmod.ChatError as e:
                outcome.update(status="error", error=str(e))
                yield sse("error", {"error": str(e)})
            except Exception as e:  # never leak a stack trace to the browser
                outcome.update(status="error", error=f"{type(e).__name__}: {e}")
                yield sse("error", {"error": f"内部错误：{type(e).__name__}"})
            yield "event: done\ndata: {}\n\n"

        body_stream = stream()
        return StreamingResponse(body_stream, media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/api/chat/reset")
    async def chat_reset(request: Request):
        chat_guard(request)
        body = await request.json()
        if body.get("conversation_id"):
            chat.convs.drop(str(body["conversation_id"]))
        return {"ok": True}

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/welcome", include_in_schema=False)
    def welcome():
        return RedirectResponse("/")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
