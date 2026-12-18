"""Command-line interface: `firstsignal run|sources|cards|review|serve`."""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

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


if __name__ == "__main__":
    app()
