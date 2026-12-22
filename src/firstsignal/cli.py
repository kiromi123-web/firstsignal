"""Command-line interface: `firstsignal run|sources|cards|review|serve|boards`."""

from __future__ import annotations

import json
import logging
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

import typer

from .cards import BJT
from .config import load_config, load_dotenv, parse_since
from .sources import REGISTRY
from .storage import Store

app = typer.Typer(add_completion=False, no_args_is_help=True,
                  help="FirstSignal — who said it first, how far has it spread, and can you bridge the gap?")

ConfigOpt = typer.Option(None, "--config", "-c", help="Path to firstsignal.yaml")


@app.callback()
def _main() -> None:
    load_dotenv()


def _config_path(config: Optional[Path]) -> Optional[Path]:
    if config is not None:
        return config
    default = Path(os.environ.get("FS_CONFIG", "firstsignal.yaml"))
    return default if default.exists() else None


@app.command()
def run(config: Optional[Path] = ConfigOpt,
        since: str = typer.Option("48h", help="Look-back window, e.g. 30m, 48h, 7d"),
        dry_run: bool = typer.Option(False, "--dry-run", help="Print cards to stdout only; save nothing"),
        verbose: bool = typer.Option(False, "--verbose", "-v")) -> None:
    """Fetch sources, score events and emit cards."""
    from .pipeline import run as run_pipeline

    logging.basicConfig(level=logging.INFO if verbose else logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")
    try:
        window = parse_since(since)
    except ValueError as e:
        raise typer.BadParameter(str(e)) from e
    stats = run_pipeline(load_config(_config_path(config)), since=window, dry_run=dry_run)
    typer.echo(json.dumps(stats, ensure_ascii=False, indent=2))


@app.command()
def sources(config: Optional[Path] = ConfigOpt) -> None:
    """List available source plugins and whether the config (plus web-console overrides) enables them."""
    cfg = load_config(_config_path(config))
    active = cfg.sources
    if Path(cfg.db).exists():  # switches saved from the web console's 信源 page
        from . import source_config

        store = Store(cfg.db)
        try:
            active = source_config.effective_sources(cfg, source_config.SourceOverrides(store).all())
        finally:
            store.close()
    enabled = {s.name for s in active if s.enabled}
    for name, cls in sorted(REGISTRY.items()):
        doc = (cls.__doc__ or "").strip().splitlines()
        mark = "on " if name in enabled else "off"
        typer.echo(f"[{mark}] {name:<14} layer={cls.layer:<10} {doc[0] if doc else ''}")


@app.command()
def cards(today: bool = typer.Option(False, "--today", help="Print today's cards (Beijing date)"),
          directory: Path = typer.Option(Path("data/cards"), "--dir", help="MarkdownDirSink directory")) -> None:
    """List saved Markdown cards (or print today's)."""
    if today:
        day = directory / datetime.now(timezone.utc).astimezone(BJT).strftime("%Y-%m-%d")
        files = sorted(day.glob("*.md"), reverse=True) if day.is_dir() else []
        if not files:
            typer.echo(f"no cards in {day}")
            return
        for f in files:
            typer.echo(f.read_text(encoding="utf-8"))
            typer.echo("-" * 60)
        return
    days = sorted((d for d in directory.glob("*") if d.is_dir()), reverse=True) if directory.is_dir() else []
    if not days:
        typer.echo(f"no cards in {directory}")
    for d in days:
        typer.echo(f"{d.name}: {len(list(d.glob('*.md')))} cards")


@app.command()
def review(config: Optional[Path] = ConfigOpt,
           mark: Optional[str] = typer.Option(None, "--mark", help="Event id to mark as reviewed"),
           show: bool = typer.Option(False, "--show", help="Print full card markdown")) -> None:
    """Show cards whose 30-day review date has arrived."""
    cfg = load_config(_config_path(config))
    if not Path(cfg.db).exists():
        typer.echo(f"no database at {cfg.db}")
        return
    store = Store(cfg.db)
    try:
        if mark:
            store.mark_reviewed(mark, cfg.lens)
            typer.echo(f"marked {mark} reviewed")
            return
        due = store.due_cards()
        if not due:
            typer.echo("no cards due for review")
        for c in due:
            title = c.markdown.splitlines()[0] if c.markdown else ""
            typer.echo(f"{c.event_id}  score={c.score:.0f}  due={c.review_due:%Y-%m-%d}  {title}")
            if show:
                typer.echo(c.markdown)
    finally:
        store.close()


@app.command()
def rescore(config: Optional[Path] = ConfigOpt,
            days: int = typer.Option(30, help="Judged tech leads first seen in the last N days"),
            min_score: float = typer.Option(0.0, help="Only leads whose current score is at least this"),
            limit: int = typer.Option(100000, help="At most this many leads (highest score first)"),
            no_judge: bool = typer.Option(False, "--no-judge",
                                          help="No model calls: recompute scores from the facts the current verdicts hold"),
            board: str = typer.Option("tech", help="tech, or a market board (cn / stocks / crypto)")) -> None:
    """Judge every stored lead of a board again by its current prompt and rebuild its score (after a scoring change)."""
    from . import llm, markets, pipeline

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if board != "tech":
        if board not in markets.MARKET_BOARDS:
            raise typer.BadParameter(f"unknown board {board!r}")
        if no_judge and board == "cn":  # the cn rubric from stored facts
            store = Store(load_config(_config_path(config)).db)
            try:
                typer.echo(json.dumps(markets.reblend_stored(store, board, days=days), ensure_ascii=False))
            finally:
                store.close()
            return
        # stocks: halt notices and quotes are settled by rule and ceiling, quote-only cards join their announcement's
        # card; `due` = the calls a full run makes
        if no_judge and board == "stocks":
            store = Store(load_config(_config_path(config)).db)
            try:
                stats = markets.rejudge_stored(store, board, days=days, limit=limit, use_llm=False)
            finally:
                store.close()
            typer.echo(json.dumps(stats, ensure_ascii=False))
            return
        if no_judge or not llm.configured():
            raise typer.BadParameter("stocks / crypto are rescored by judging again: set FS_LLM_* and drop --no-judge")
        store = Store(load_config(_config_path(config)).db)
        try:
            stats = markets.rejudge_stored(store, board, days=days, limit=limit)
        finally:
            store.close()
        stats["model_requests"] = llm.REQUESTS[0]
        typer.echo(json.dumps(stats, ensure_ascii=False))
        return
    if no_judge:
        store = Store(load_config(_config_path(config)).db)
        try:
            typer.echo(json.dumps(pipeline.reblend_stored(store, days=days), ensure_ascii=False))
        finally:
            store.close()
        return
    if not llm.configured():
        raise typer.BadParameter("FS_LLM_BASE_URL / FS_LLM_API_KEY / FS_LLM_MODEL are not set")
    cfg = load_config(_config_path(config))
    store = Store(cfg.db)
    try:
        now = datetime.now(timezone.utc)
        stats = pipeline.rejudge_outdated(store, min_score, before=now, limit=limit, now=now, days=days)
    finally:
        store.close()
    stats["model_requests"] = llm.REQUESTS[0]
    typer.echo(json.dumps(stats, ensure_ascii=False))


@app.command("split-topics")
def split_topics(config: Optional[Path] = ConfigOpt,
                 days: int = typer.Option(7, help="Tech topic cards updated in the last N days"),
                 classify_only: bool = typer.Option(False, "--classify-only",
                                                    help="Only classify the posts (cached); change no event")) -> None:
    """Take posts about a third-party product (or something else of the same name) out of stored topic cards:
    each becomes an event of its own, judged as a lead; the cards are judged again on what they keep."""
    from . import llm, subjects
    from .eventstore import EventStore
    from .lens import Lens

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if not llm.configured():
        raise typer.BadParameter("FS_LLM_BASE_URL / FS_LLM_API_KEY / FS_LLM_MODEL are not set")
    cfg = load_config(_config_path(config))
    store = Store(cfg.db)
    try:
        now = datetime.now(timezone.utc)
        if classify_only:
            stats = subjects.classify_stored(store, now, days=days)
        else:
            stats = subjects.split_stored(store, EventStore(store), Lens.load(cfg.lens_path()), now, days=days,
                                          min_score=cfg.thresholds.min_score)
            stats["split"] = len(stats["split"])
    finally:
        store.close()
    stats["model_requests"] = llm.REQUESTS[0]
    typer.echo(json.dumps(stats, ensure_ascii=False))


@app.command()
def serve(config: Optional[Path] = ConfigOpt,
          host: str = typer.Option("127.0.0.1", help="Bind address (0.0.0.0 for LAN/Docker)"),
          port: int = typer.Option(8000, help="HTTP port"),
          interval: Optional[float] = typer.Option(
              None, help="Run the pipeline every N seconds (default: FS_INTERVAL env; unset = manual only)")) -> None:
    """Start the web dashboard + JSON API."""
    import uvicorn

    from .web import create_app

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if interval is None and os.environ.get("FS_INTERVAL"):
        interval = float(os.environ["FS_INTERVAL"])
    path = _config_path(config)
    typer.echo(f"FirstSignal web on http://{host}:{port}  config={path or 'defaults'}  "
               f"interval={interval or 'manual'}")
    uvicorn.run(create_app(path, interval=interval), host=host, port=port, log_level="info")


# ── boards: 自建板块 / 常驻板块 from the shell ──
# Safe next to a running web process: every command is one short write transaction on the WAL database.

boards_app = typer.Typer(add_completion=False, no_args_is_help=True,
                         help="Custom boards: list them, pin one for every user (常驻板块), unpin, add a pinned board.")
app.add_typer(boards_app, name="boards")

DbOpt = typer.Option(None, "--db", help="SQLite database path (instead of the one in the config)")


@contextmanager
def _boards(config: Optional[Path], db: Optional[Path]) -> Iterator[tuple[Store, Any]]:
    """(store, Boards) on the configured database; AuthError → message on stderr, exit code 1."""
    from .accounts import Accounts, AuthError
    from .custom_boards import Boards

    path = Path(db) if db else Path(load_config(_config_path(config)).db)
    if not path.exists():  # a wrong path must not quietly create an empty database
        typer.echo(f"no database at {path}", err=True)
        raise typer.Exit(1)
    store = Store(path)
    try:
        yield store, Boards(Accounts(store))
    except AuthError as e:
        typer.echo(f"failed: {e}", err=True)
        raise typer.Exit(1) from e
    finally:
        store.close()


def _board_events(store: Store, board: str) -> int:
    if store.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone() is None:
        return 0
    return store.conn.execute("SELECT COUNT(*) FROM events WHERE board=?", (board,)).fetchone()[0]


@boards_app.command("list")
def boards_list(config: Optional[Path] = ConfigOpt, db: Optional[Path] = DbOpt) -> None:
    """Every custom board: id, pinned or whose it is, stored events, last collection, name and keywords."""
    with _boards(config, db) as (store, bs):
        rows = bs.list(None, all_users=True)
        if not rows:
            typer.echo("no custom boards")
        for b in rows:
            who = "pinned" if b["pinned"] else (b.get("owner") or f"user#{b['user_id']}")
            kws = ", ".join(b["keywords_zh"] + b["keywords_en"])
            typer.echo(f"#{b['id']:<4} {who:<28} events={_board_events(store, b['board']):<6} "
                       f"last_run={b['last_run_at'] or 'never':<26} {b['name']}  [{kws}]")


@boards_app.command("pin")
def boards_pin(board_id: int = typer.Argument(..., help="Board id (see `boards list`)"),
               config: Optional[Path] = ConfigOpt, db: Optional[Path] = DbOpt) -> None:
    """Make a board 常驻: every user sees it; it leaves its creator and their quota. Its events are kept."""
    with _boards(config, db) as (store, bs):
        was = bs.get(board_id)
        b = bs.pin(board_id)
        typer.echo(f"board #{b['id']} {b['name']} {'was already pinned' if was['pinned'] else 'is now pinned'} "
                   f"({_board_events(store, b['board'])} events under {b['board']})")


@boards_app.command("unpin")
def boards_unpin(board_id: int = typer.Argument(..., help="Board id (see `boards list`)"),
                 owner: Optional[str] = typer.Option(None, "--owner", help="E-mail of the account the board goes to "
                                                     "(needed when accounts exist; it counts toward that account's quota)"),
                 config: Optional[Path] = ConfigOpt, db: Optional[Path] = DbOpt) -> None:
    """Turn a pinned board back into an ordinary custom board of --owner. Its events are kept."""
    with _boards(config, db) as (_, bs):
        user = None
        if owner:
            user = bs.acc.user_by_email(owner)
            if user is None:
                typer.echo(f"failed: no account {owner}", err=True)
                raise typer.Exit(1)
        was = bs.get(board_id)
        b = bs.unpin(board_id, user)
        if was and not was["pinned"]:
            typer.echo(f"board #{b['id']} {b['name']} is not pinned (nothing changed)")
        else:
            typer.echo(f"board #{b['id']} {b['name']} is no longer pinned; owner: {user['email'] if user else 'none'}")


@boards_app.command("add")
def boards_add(name: str = typer.Option(..., "--name", help="Board name (up to 30 characters)"),
               pinned: bool = typer.Option(False, "--pinned", help="Create it as a 常驻板块 (the only kind this command creates)"),
               zh: str = typer.Option("", "--zh", help="Chinese keywords, comma separated (up to 8)"),
               en: str = typer.Option("", "--en", help="English keywords, comma separated (up to 8)"),
               description: str = typer.Option("", "--description", help="What the board tracks; the AI judge reads it"),
               config: Optional[Path] = ConfigOpt, db: Optional[Path] = DbOpt) -> None:
    """Create a pinned board. Running it again with the same --name changes nothing and creates no second board."""
    if not pinned:
        raise typer.BadParameter("only pinned boards are created from the shell: add --pinned "
                                 "(users create their own boards in the web UI)")
    with _boards(config, db) as (_, bs):
        b, created = bs.create_pinned(name, description, en, zh)
        kws = ", ".join(b["keywords_zh"] + b["keywords_en"])
        if created:
            typer.echo(f"created pinned board #{b['id']} {b['name']}  [{kws}]  (first collection on the next scan)")
            same = [x for x in bs.list(None, all_users=True) if not x["pinned"] and x["name"].lower() == b["name"].lower()]
            for x in same:
                typer.echo(f"note: board #{x['id']} of {x.get('owner') or 'nobody'} has the same name and is not pinned; "
                           f"it was left as it is", err=True)
        else:
            typer.echo(f"pinned board #{b['id']} {b['name']} already exists, left unchanged  [{kws}]")


if __name__ == "__main__":
    app()
