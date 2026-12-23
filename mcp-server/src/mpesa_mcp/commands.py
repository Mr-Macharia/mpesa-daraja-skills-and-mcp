"""The `mpesa` command line: set up, run, pay and look things up, for people and for scripts.

Every command that prints data takes --json, so agents and shell scripts can read it. Payments go
through the same guardrails as the MCP tools; approvals are asked in the terminal.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any

import typer
from rich.console import Console, Group
from rich.json import JSON
from rich.live import Live
from rich.markup import escape
from rich.panel import Panel
from rich.spinner import Spinner
from rich.table import Table

from . import cli, settings, ui

PACKAGE = "mpesa-daraja-mcp"
REPO = "Mr-Macharia/mpesa-daraja-skills-and-mcp"

app = typer.Typer(
    name="mpesa",
    help="[bold green]M-Pesa Daraja[/] from your terminal: set up, test callbacks, take payments, self-host.",
    invoke_without_command=True,
    rich_markup_mode="rich",
    add_completion=False,
    context_settings={"help_option_names": ["-h", "--help"]},
)
pay_app = typer.Typer(help="Move money (with guardrails). Sandbox unless you configured production.",
                      no_args_is_help=True, rich_markup_mode="rich")
skills_app = typer.Typer(help="Install the M-Pesa Agent Skills into your coding agents.",
                         no_args_is_help=True, rich_markup_mode="rich")

console = Console()
err = Console(stderr=True)

JsonOpt = Annotated[bool, typer.Option("--json", help="Machine-readable output.")]
STATUS_STYLE = {"SUCCESS": "green", "ACCEPTED": "yellow", "FAILED": "red", "UNKNOWN": "magenta"}
STATUS_NOTE = {
    "SUCCESS": "paid / completed",
    "ACCEPTED": "accepted by Safaricom, NOT paid yet",
    "FAILED": "failed",
    "UNKNOWN": "outcome unknown: check before any retry",
}


def version() -> str:
    try:
        return metadata.version(PACKAGE)
    except metadata.PackageNotFoundError:
        return "dev"


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"mpesa {version()}")
        raise typer.Exit()


@app.callback()
def _root(
    ctx: typer.Context,
    show_version: Annotated[bool, typer.Option("--version", "-V", callback=_version_callback, is_eager=True,
                                               help="Show the version.")] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Log each HTTP request to Daraja.")] = False,
) -> None:
    settings.load()
    if not verbose:
        logging.getLogger("httpx").setLevel(logging.WARNING)
    if ctx.invoked_subcommand is None:
        # No command: the launcher in a terminal, the help everywhere else (pipes, scripts, CI).
        if _interactive() and sys.stdout.isatty():
            _launch(ctx)
        else:
            console.print(ctx.get_help())
        raise typer.Exit()


def _launch(ctx: typer.Context) -> None:
    from . import launcher

    def pay() -> None:
        phone = launcher.ask_text("Phone to send the prompt to (2547XXXXXXXX or 07…):")
        amount = phone and launcher.ask_text("Amount in shillings:", "1", lambda v: v.isdigit() and int(v) > 0
                                             or "Whole shillings, 1 or more")
        if phone and amount:
            pay_stk(phone, int(amount))

    def lookup() -> None:
        if key := launcher.ask_text("Idempotency key or Daraja ID:"):
            result(key)

    def code() -> None:
        if value := launcher.ask_text("Result code (e.g. 1032):"):
            explain(value)

    launcher.run(console, {
        "init": lambda: init(),
        "status": lambda: status(),
        "stk": pay,
        "dev": lambda: dev(),
        "result": lookup,
        "explain": code,
        "skills": lambda: skills_install(),
        "help": lambda: console.print(ctx.get_help()),
    })


# --------------------------------------------------------------------------- #
# Output helpers
# --------------------------------------------------------------------------- #


def _print_json(data: Any) -> None:
    sys.stdout.write(json.dumps(data, indent=2, default=str) + "\n")


def _fail(message: str, as_json: bool = False) -> None:
    if as_json:
        _print_json({"error": message})
    else:
        err.print(f"[red]✗[/] {escape(message)}")
    raise typer.Exit(1)


def _show_outcome(out: Any, as_json: bool) -> None:
    data = out.model_dump(exclude_none=True)
    if as_json:
        _print_json(data)
        return
    style = STATUS_STYLE.get(out.status, "white")
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="dim")
    grid.add_column()
    grid.add_row("status", f"[bold {style}]{out.status}[/] ({STATUS_NOTE.get(out.status, '')})")
    if out.receipt:
        grid.add_row("receipt", f"[bold]{out.receipt}[/]")
    if out.result_code is not None:
        grid.add_row("result code", f"{out.result_code}  {out.explanation or ''}".rstrip())
    if out.idempotency_key:
        grid.add_row("key", out.idempotency_key)
    for name, value in out.ids.items():
        grid.add_row(name.replace("_", " "), value)
    if out.simulated:
        grid.add_row("note", "[bold magenta]SIMULATED[/]: local simulator, no real money moved")
    if out.duplicate:
        grid.add_row("note", "duplicate: this key was already sent, nothing new was sent")
    grid.add_row("", "")
    grid.add_row("next", out.message)
    if out.status == "FAILED" and out.idempotency_key:
        grid.add_row("retry", f"run the same command with --key {out.idempotency_key}")
    if out.status in ("ACCEPTED", "UNKNOWN") and out.idempotency_key:
        grid.add_row("check", f"mpesa result {out.idempotency_key}")
    console.print(ui.panel(grid, title="Result", style=style, width=min(console.width, 100)))


def _network_message(exc: Exception) -> str:
    """Say what could not be reached and, only when it is certain, that the request never left."""
    from . import server

    config = server.client().config
    message = f"Could not reach {config.base_url} ({exc or type(exc).__name__})."
    if getattr(exc, "request_not_sent", False):
        message += " This request was not sent, so it is safe to run the command again."
    if config.env == "simulator":
        return message + " Is the simulator running? Start it with `mpesa mock` in another terminal."
    return message + " Check your internet connection, VPN, proxy or firewall."


def _run_tool(coro, as_json: bool):
    import httpx

    from .client import DarajaError

    try:
        return asyncio.run(coro)
    except httpx.HTTPError as exc:
        _fail(_network_message(exc), as_json)
    except (PermissionError, ValueError, RuntimeError, KeyError, DarajaError) as exc:
        _fail(str(exc), as_json)


def _interactive() -> bool:
    return sys.stdin.isatty()


class TerminalApproval:
    """Plays the MCP Context role for payout approvals: asks in the terminal, never assumes yes."""

    def __init__(self) -> None:
        interactive = _interactive()
        self.request_context = SimpleNamespace(session=SimpleNamespace(check_client_capability=lambda _: interactive))

    async def elicit(self, message: str, schema):
        from mcp.server.elicitation import AcceptedElicitation

        return AcceptedElicitation(data=schema(approve=typer.confirm(message, default=False)))


# --------------------------------------------------------------------------- #
# Setup
# --------------------------------------------------------------------------- #


def setup_rail(step: int) -> str:
    """Progress through setup, e.g. ● Keys ── ● Check ── ○ Save ── ○ Agents ── ○ Done."""
    parts = []
    for i, name in enumerate(cli.SETUP_STEPS):
        if i < step:
            parts.append(f"[green]●[/] [dim]{name}[/]")
        elif i == step:
            parts.append(f"[bold {ui.ORANGE}]● {name}[/]")
        else:
            parts.append(f"[dim]○ {name}[/]")
    return " [dim]──[/] ".join(parts)


def _init_wizard(register: bool) -> int:
    """`mpesa init` in a terminal: the same steps as cli.setup, with styled prompts and a progress rail."""
    import questionary

    from .launcher import STYLE

    def answer(value: str | None) -> str:
        if value is None:  # Ctrl+C in a questionary prompt
            raise KeyboardInterrupt
        return value

    def ask(question: str) -> str:
        return answer(questionary.text(question.rstrip(": ").rstrip(), style=STYLE, qmark="›").ask())

    def ask_secret(question: str) -> str:
        return answer(questionary.password(question.rstrip(": ").rstrip(), style=STYLE, qmark="›").ask())

    def say(text: str) -> None:
        text = text.replace("✓", "[green]✓[/]").replace("✗", "[red]✗[/]")
        console.print(text, highlight=False)

    def on_step(step: int) -> None:
        console.print()
        console.print(ui.panel(setup_rail(step), title=f"Step {step + 1} of {len(cli.SETUP_STEPS)}"))

    console.print()
    console.print(ui.banner())
    return cli.setup(ask=ask, ask_secret=ask_secret, register=register, verify=cli.check_keys, say=say,
                     on_step=on_step)


@app.command(rich_help_panel="Setup")
def init(
    no_register: Annotated[bool, typer.Option("--no-register", help="Only save the keys.")] = False,
) -> None:
    """Guided setup: keys, live check, save, and add the server to your agents."""
    try:
        if _interactive() and console.is_terminal:
            raise typer.Exit(_init_wizard(register=not no_register))
        raise typer.Exit(cli.setup(register=not no_register))
    except (KeyboardInterrupt, EOFError):
        err.print("\nCancelled; nothing changed.")
        raise typer.Exit(1) from None


@app.command(rich_help_panel="Setup")
def status(as_json: JsonOpt = False) -> None:
    """Show what is configured (secrets masked) and test the keys."""
    rows = []
    for key, label, secret in cli.FIELDS:
        value = os.environ.get(key, "").strip()
        rows.append({"name": key, "label": label, "set": bool(value),
                     "value": (cli.mask(value) if secret else value) if value else None,
                     "source": settings.SOURCES.get(key) if value else None})
    key, secret = os.environ.get("DARAJA_CONSUMER_KEY", ""), os.environ.get("DARAJA_CONSUMER_SECRET", "")
    env = os.environ.get("DARAJA_ENV", "sandbox").strip().lower() or "sandbox"
    if env == "simulator":  # any keys work against `mpesa mock`
        key, secret = key or "simulator", secret or "simulator"
    if key and secret:
        with console.status("Checking keys with Daraja…") if not as_json else _nothing():
            ok, message = cli.check_keys(env, key, secret)
    else:
        ok, message = False, "not configured: run `mpesa init`"
    guards = {
        "read_only": os.environ.get("DARAJA_READ_ONLY", "") or None,
        "approval_threshold": os.environ.get("DARAJA_APPROVAL_THRESHOLD", "") or None,
        "allowed_recipients": os.environ.get("DARAJA_ALLOWED_RECIPIENTS", "") or None,
    }
    if as_json:
        _print_json({"ok": ok, "message": message, "environment": env, "config_file": str(settings.user_config_file()),
                     "settings": rows, "guardrails": guards})
        raise typer.Exit(0 if ok else 1)
    table = Table(title=f"M-Pesa Daraja · [bold]{env}[/]", title_justify="left", show_edge=False)
    table.add_column("Setting")
    table.add_column("Value")
    table.add_column("From", style="dim")
    for row in rows:
        table.add_row(row["label"], row["value"] or "[dim]-[/]", row["source"] or "")
    for name, value in guards.items():
        table.add_row(f"[cyan]{name.replace('_', ' ')}[/]", value or "[dim]off[/]", "")
    console.print(table)
    console.print(f"\n[dim]Config file:[/] {settings.user_config_file()}")
    console.print(f"{'[green]✓[/]' if ok else '[red]✗[/]'} {message}")
    raise typer.Exit(0 if ok else 1)


class _nothing:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# --------------------------------------------------------------------------- #
# Run
# --------------------------------------------------------------------------- #


@app.command(rich_help_panel="Run")
def serve(
    http: Annotated[bool, typer.Option("--http", help="Streamable HTTP for remote agents (needs DARAJA_MCP_TOKEN).")] = False,
    host: Annotated[str, typer.Option(envvar="DARAJA_MCP_HOST")] = "127.0.0.1",
    port: Annotated[int, typer.Option(envvar="DARAJA_MCP_PORT")] = 8000,
) -> None:
    """Run the MCP server: stdio for local agents, or --http for remote ones."""
    if not http:
        from .server import main

        main()
        return
    from .remote import run

    try:
        run(host, port)
    except RuntimeError as exc:
        _fail(str(exc))


@app.command(rich_help_panel="Run")
def mock(
    host: Annotated[str, typer.Option(help="Address to listen on.")] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="Port to listen on.")] = 8790,
    token_ttl: Annotated[int, typer.Option(help="Seconds each OAuth token lasts (small values test refresh).")] = 3599,
    scenarios: Annotated[Path | None, typer.Option(help='JSON scenario file: {"rules": [{"phone", "outcome", "delay"}]}.')] = None,
) -> None:
    """Run a local M-Pesa simulator: Daraja's paths and payloads, no Safaricom account."""
    from .simulator import Simulator, World, load_scenarios

    try:
        rules = load_scenarios(scenarios) if scenarios else []
    except ValueError as exc:
        _fail(str(exc))
    try:
        sim = Simulator(World(token_ttl=token_ttl, scenarios=rules), host, port)
    except OSError as exc:
        _fail(f"cannot listen on {host}:{port}: {exc}")
    loopback = host in ("127.0.0.1", "localhost")
    if not loopback:  # no auth, and it posts callbacks to any URL a request names
        console.print(f"[yellow]Warning:[/] listening on {host} lets other machines use this simulator, "
                      "including as a relay that POSTs to any URL. Use the default 127.0.0.1 unless you need this.")
    local = sim.url if loopback else f"http://127.0.0.1:{sim.port}"  # the client accepts only loopback URLs
    console.print(f"[bold magenta]SIMULATED[/] M-Pesa listening on [bold]{sim.url}[/]\n"
                  f"In another terminal: [cyan]export DARAJA_ENV=simulator DARAJA_SIMULATOR_URL={local}[/]\n"
                  "Keys, shortcode 174379 and its passkey default automatically. Callbacks may be http://localhost. Ctrl+C stops.")
    try:
        sim.serve_forever()
    except KeyboardInterrupt:
        pass


def start_tunnel(port: int, timeout: float = 30) -> tuple[subprocess.Popen, str]:
    """Open a public HTTPS tunnel to localhost:port with cloudflared or ngrok. Returns (process, url)."""
    if shutil.which("cloudflared"):
        cmd = ["cloudflared", "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"]
        pattern = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
    elif shutil.which("ngrok"):
        cmd = ["ngrok", "http", str(port), "--log", "stdout", "--log-format", "json"]
        pattern = re.compile(r'"url":"(https://[^"]+)"')
    else:
        raise RuntimeError("No tunnel tool found. Install cloudflared or ngrok, or pass --url with your own HTTPS URL.")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    found: list[str] = []

    def read() -> None:
        for line in proc.stdout:  # type: ignore[union-attr]
            match = pattern.search(line)
            if match and not found:
                found.append(match.group(match.lastindex or 0))

    threading.Thread(target=read, daemon=True).start()
    deadline = time.monotonic() + timeout
    while not found and time.monotonic() < deadline and proc.poll() is None:
        time.sleep(0.2)
    if not found:
        proc.terminate()
        raise RuntimeError(f"{cmd[0]} did not report a public URL within {timeout:.0f}s")
    return proc, found[0]


def _describe(parsed: dict[str, Any]) -> str:
    bits = [parsed.get("kind", "callback")]
    for field in ("amount", "receipt", "transaction_id", "phone"):
        if parsed.get(field):
            bits.append(str(parsed[field]))
    if parsed.get("explanation"):
        bits.append(f"[dim]{parsed['explanation']}[/]")
    return " · ".join(bits)


def _dev_screen(info: tuple[str, int, bool], events: list[tuple[str, str, str, dict[str, Any]]]) -> Group:
    """`mpesa dev`: where callbacks go, a live log of them, and the latest one in full."""
    public, port, changed = info
    head = Table.grid(padding=(0, 2))
    head.add_column(style="dim")
    head.add_column()
    head.add_row("public URL", f"[bold]{public}[/]")
    head.add_row("receiver", f"http://127.0.0.1:{port}/cb/<token>/…")
    head.add_row("saved to", str(settings.user_config_file()))
    if changed:
        head.add_row("", "[yellow]The URL changed: restart your agent so its M-Pesa server uses it.[/]")
    counts = {s: sum(1 for e in events if e[1] == s) for s in ("SUCCESS", "FAILED", "UNKNOWN")}
    tally = "  ".join(f"[{ui.STATUS_STYLE[s]}]{n} {s.lower()}[/]" for s, n in counts.items())
    log = Table(box=None, padding=(0, 2), show_header=bool(events), header_style="dim")
    for col in ("time", "status", "id", "what"):
        log.add_column(col)
    for stamp, status_, corr, parsed in events[-12:]:
        style = STATUS_STYLE.get(status_, "white")
        log.add_row(f"[dim]{stamp}[/]", f"[{style}]{status_}[/]", corr, _describe(parsed))
    parts: list[Any] = [ui.panel(head, title="mpesa dev", subtitle="Ctrl+C to stop"),
                        ui.panel(log if events else "[dim]Waiting for callbacks… send a test payment from another "
                                 "terminal: mpesa pay stk 2547XXXXXXXX 1[/]",
                                 title=f"Callbacks · {len(events)}", subtitle=tally if events else "")]
    if events:
        latest = JSON(json.dumps(events[-1][3], default=str))
        parts.append(ui.panel(latest, title=f"Latest · {events[-1][2]}", style="dim"))
    return Group(*parts)


@app.command(rich_help_panel="Run")
def dev(
    port: Annotated[int, typer.Option(help="Local port for the callback receiver.")] = 8787,
    url: Annotated[str | None, typer.Option(help="Your own public HTTPS URL instead of a tunnel.")] = None,
) -> None:
    """Receive callbacks locally: receiver + tunnel + a live log of every callback."""
    from . import server
    from .receiver import CallbackReceiver

    current = settings.parse_env_file(settings.user_config_file())
    token = os.environ.get("DARAJA_CALLBACK_TOKEN") or current.get("DARAJA_CALLBACK_TOKEN") or secrets.token_urlsafe(24)
    store = server.state()
    try:
        receiver = CallbackReceiver(store, token, "127.0.0.1", port).start()
    except OSError as exc:
        _fail(f"Port {port} is busy ({exc}). Pass --port, or stop the other receiver.")
    tunnel = None
    try:
        if url:
            public = url.rstrip("/")
        else:
            with console.status("Opening a tunnel…"):
                tunnel, public = start_tunnel(port)
        changed = current.get("DARAJA_CALLBACK_BASE_URL") != public
        settings.write_user_config({"DARAJA_CALLBACK_BASE_URL": public, "DARAJA_CALLBACK_TOKEN": token})
        last = (store.results_after(0, 10_000) or [(0,)])[-1][0]
        events: list[tuple[str, str, str, dict[str, Any]]] = []
        info = (public, port, changed)
        with Live(_dev_screen(info, events), console=console, refresh_per_second=4) as live:
            while True:
                shown: list[dict[str, Any]] = []
                for rowid, corr, status_, parsed in store.results_after(last):
                    last = rowid
                    if parsed in shown:  # one callback is stored once per correlation ID
                        continue
                    shown.append(parsed)
                    events.append((time.strftime("%H:%M:%S"), status_, corr, parsed))
                live.update(_dev_screen(info, events))
                time.sleep(0.5)
    except RuntimeError as exc:
        _fail(str(exc))
    except KeyboardInterrupt:
        console.print("\nStopped.")
    finally:
        receiver.stop()
        if tunnel:
            tunnel.terminate()


COMPOSE = """\
# Written by `mpesa up`. MCP at /mcp and Daraja callbacks at /cb/<token>/ on port 8000.
services:
  mpesa:
    image: python:3.13-slim
    command: sh -c "pip install --no-cache-dir --quiet '{spec}' && exec mpesa serve --http"
    env_file: .env
    environment:
      DARAJA_STATE_DB: /data/state.db
      DARAJA_OUTPUT_DIR: /data/qr
      DARAJA_MCP_HOST: 0.0.0.0
    restart: unless-stopped
    ports:
      - "127.0.0.1:8000:8000"
    volumes:
      - mpesa-data:/data
{caddy}
volumes:
  mpesa-data:
  caddy-data:
"""

CADDY = """\
  caddy:
    image: caddy:2
    restart: unless-stopped
    command: caddy reverse-proxy --from {domain} --to mpesa:8000
    ports:
      - "80:80"
      - "443:443"
    volumes:
      - caddy-data:/data
    depends_on: [mpesa]
"""


@app.command(rich_help_panel="Run")
def up(
    directory: Annotated[Path, typer.Option("--dir", help="Where to write docker-compose.yml and .env.")] = Path("mpesa-server"),
    domain: Annotated[str | None, typer.Option(help="Your domain, for automatic HTTPS with Caddy.")] = None,
    start: Annotated[bool, typer.Option(help="Run `docker compose up -d` after writing the files.")] = True,
) -> None:
    """Self-host with Docker: writes a compose file and .env from your config, then starts it."""
    directory.mkdir(parents=True, exist_ok=True)
    env_file = directory / ".env"
    if not env_file.exists():
        values = settings.parse_env_file(settings.user_config_file())
        values = {k: v for k, v in values.items() if k not in ("DARAJA_CALLBACK_LISTEN",)}
        values.setdefault("DARAJA_MCP_TOKEN", secrets.token_urlsafe(32))
        values.setdefault("DARAJA_CALLBACK_TOKEN", secrets.token_urlsafe(24))
        if domain:
            values["DARAJA_CALLBACK_BASE_URL"] = f"https://{domain}"
        body = "# Written by `mpesa up`. Keep it private. Hosted mode is read-only until DARAJA_READ_ONLY=false.\n"
        body += "".join(f'{k}="{v}"\n' for k, v in values.items())
        fd = os.open(env_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
    spec = f"{PACKAGE}=={version()}" if version() != "dev" else PACKAGE
    caddy = CADDY.format(domain=domain) if domain else ""
    (directory / "docker-compose.yml").write_text(COMPOSE.format(spec=spec, caddy=caddy), encoding="utf-8")
    console.print(f"[green]✓[/] Wrote {directory / 'docker-compose.yml'} and {env_file}")
    token = settings.parse_env_file(env_file).get("DARAJA_MCP_TOKEN", "")
    endpoint = f"https://{domain}/mcp" if domain else "http://127.0.0.1:8000/mcp"
    if start:
        if not shutil.which("docker"):
            _fail("Docker is not installed. Install it, then run `docker compose up -d` in " + str(directory))
        res = subprocess.run(["docker", "compose", "up", "-d"], cwd=directory)
        if res.returncode:
            _fail("`docker compose up -d` failed; see the output above.")
    console.print(Panel(f"MCP endpoint  {endpoint}\nAuthorization Bearer {cli.mask(token)}  (full token in {env_file})\n"
                        f"Health        {endpoint.removesuffix('/mcp')}/healthz",
                        title="[bold green]mpesa up[/]", expand=False))


# --------------------------------------------------------------------------- #
# Payments
# --------------------------------------------------------------------------- #


STK_STAGES = ("Sent to Safaricom", "Accepted by Daraja", "Customer enters PIN", "Result")


def _stk_screen(stage: int, elapsed: float, out: Any = None, phone: str = "", amount: int = 0) -> Panel:
    """The STK Push as four stages that light up as they happen. Stage 1 (accepted) is not paid."""

    from . import server

    grid = Table.grid(padding=(0, 2))
    grid.add_column(width=2)
    grid.add_column()
    grid.add_column(style="dim")
    for i, label in enumerate(STK_STAGES):
        note = ""
        if i == 2 and stage == 3 and out is not None and out.status != "SUCCESS":
            # Only a success proves the customer finished; otherwise say what is known about the PIN step.
            mark, note = ("[red]✗[/]", "") if out.status == "FAILED" else ("[magenta]?[/]", "no answer in time")
        elif i < stage:
            mark: Any = "[green]✓[/]"
            note = "accepted is not paid" if i == 1 else ""
        elif i == stage and out is None:
            mark = Spinner("dots", style=ui.ORANGE)
            note = f"{int(elapsed)}s of up to {server.STK_WAIT_DEFAULT_S}s" if i == 2 else ""
        elif i == stage:
            style = ui.STATUS_STYLE.get(out.status, "white")
            mark = {"SUCCESS": "[green]✓[/]", "FAILED": "[red]✗[/]"}.get(out.status, f"[{style}]?[/]")
            label = f"[bold {style}]{STATUS_NOTE.get(out.status, out.status).capitalize()}[/]"
            note = out.receipt or out.explanation or ""
        else:
            mark, label = "[dim]○[/]", f"[dim]{label}[/]"
        grid.add_row(mark, label, note)
    return ui.panel(grid, title=f"STK Push · KES {amount:,} → {phone}", subtitle="Ctrl+C stops waiting, not the payment")


async def _stk_live(phone: str, amount: int, reference: str, key: str):
    from . import server

    started = time.monotonic()
    task = asyncio.create_task(server.stk_push_and_wait(phone, amount, reference, idempotency_key=key))
    with Live(_stk_screen(0, 0, phone=phone, amount=amount), console=console, refresh_per_second=10) as live:
        while not task.done():
            rec = server.state().get_request(key)
            stage = 2 if rec and rec.status == "ACCEPTED" else 0
            live.update(_stk_screen(stage, time.monotonic() - started, phone=phone, amount=amount))
            await asyncio.sleep(0.1)
        out = task.result()
        accepted = bool(out.ids.get("checkout_request_id"))  # Daraja took it; otherwise it stopped at stage 1
        live.update(_stk_screen(3 if accepted else 1, time.monotonic() - started, out, phone=phone, amount=amount))
    return out


@pay_app.command("stk")
def pay_stk(
    phone: Annotated[str, typer.Argument(help="Customer phone, e.g. 0712345678.")],
    amount: Annotated[int, typer.Argument(help="Whole shillings.")],
    reference: Annotated[str, typer.Option("--ref", help="Account reference, e.g. the order ID.")] = "Payment",
    key: Annotated[str | None, typer.Option(help="Idempotency key (reuse it when retrying).")] = None,
    wait: Annotated[bool, typer.Option(help="Wait for the customer to finish.")] = True,
    as_json: JsonOpt = False,
) -> None:
    """Send an STK Push PIN prompt to a customer's phone."""
    from . import server

    if wait and not as_json and console.is_terminal:
        key = key or f"cli-stk-{secrets.token_hex(4)}"  # so the screen can follow the request in the store
        out = _run_tool(_stk_live(phone, amount, reference, key), as_json)
    elif wait:
        out = _run_tool(server.stk_push_and_wait(phone, amount, reference, idempotency_key=key), as_json)
    else:
        out = _run_tool(server.stk_push(phone, amount, reference, idempotency_key=key), as_json)
    _show_outcome(out, as_json)


WaitOpt = Annotated[bool, typer.Option("--wait", help="Wait for the final result (needs the callback receiver).")]
TimeoutOpt = Annotated[int, typer.Option("--timeout", help="Seconds to wait, 10-300.")]


async def _wait_live(coro, title: str, timeout: int):
    """Spinner while a wait=True tool call runs; Ctrl+C stops waiting, never the request."""
    started = time.monotonic()
    task = asyncio.create_task(coro)
    with Live(console=console, refresh_per_second=10) as live:
        while not task.done():
            grid = Table.grid(padding=(0, 2))
            grid.add_row(Spinner("dots", style=ui.ORANGE), "Waiting for the result callback",
                         f"[dim]{int(time.monotonic() - started)}s of up to {timeout}s[/]")
            live.update(ui.panel(grid, title=title, subtitle="Ctrl+C stops waiting, not the request"))
            await asyncio.sleep(0.1)
        live.update("")
    return task.result()


def _run_waiting(coro, title: str, wait: bool, timeout: int, as_json: bool):
    if wait and not as_json and console.is_terminal:
        return _run_tool(_wait_live(coro, title, timeout), as_json)
    return _run_tool(coro, as_json)


@pay_app.command("b2c")
def pay_b2c(
    phone: Annotated[str, typer.Argument(help="Recipient phone.")],
    amount: Annotated[int, typer.Argument(help="Whole shillings (10 or more).")],
    key: Annotated[str, typer.Option(help="Idempotency key, e.g. refund-order-1042. Required.")],
    remarks: Annotated[str, typer.Option()] = "Payment",
    refund_of: Annotated[str | None, typer.Option(help="Original M-Pesa receipt, for a refund.")] = None,
    command: Annotated[str, typer.Option(help="BusinessPayment, SalaryPayment, PromotionPayment or BusinessPayToPochi.")] = "BusinessPayment",
    wait: WaitOpt = False,
    timeout: TimeoutOpt = 90,
    as_json: JsonOpt = False,
) -> None:
    """Pay a customer's M-Pesa wallet (B2C)."""
    from . import server

    out = _run_waiting(server.b2c_payment(phone, amount, remarks, key, command=command, refund_of=refund_of,
                                          wait=wait, timeout_s=timeout, ctx=TerminalApproval()),
                       f"B2C · KES {amount:,} → {phone}", wait, timeout, as_json)
    _show_outcome(out, as_json)


@pay_app.command("b2b")
def pay_b2b(
    shortcode: Annotated[str, typer.Argument(help="Receiving Paybill or Till.")],
    amount: Annotated[int, typer.Argument(help="Whole shillings.")],
    account: Annotated[str, typer.Option(help="Account reference at the receiver.")],
    key: Annotated[str, typer.Option(help="Idempotency key, e.g. supplier-inv-778. Required.")],
    command: Annotated[str, typer.Option(help="BusinessPayBill or BusinessBuyGoods.")] = "BusinessPayBill",
    wait: WaitOpt = False,
    timeout: TimeoutOpt = 90,
    as_json: JsonOpt = False,
) -> None:
    """Pay another business (B2B)."""
    from . import server

    out = _run_waiting(server.b2b_payment(shortcode, amount, account, command=command, idempotency_key=key,
                                          wait=wait, timeout_s=timeout, ctx=TerminalApproval()),
                       f"B2B · KES {amount:,} → {shortcode}", wait, timeout, as_json)
    _show_outcome(out, as_json)


@pay_app.command("reverse")
def pay_reverse(
    transaction_id: Annotated[str, typer.Argument(help="Original M-Pesa receipt, e.g. NLJ7RT61SV.")],
    amount: Annotated[int, typer.Argument(help="Whole shillings.")],
    reason: Annotated[str, typer.Option(help="Why it is being reversed.")],
    wait: WaitOpt = False,
    timeout: TimeoutOpt = 90,
    as_json: JsonOpt = False,
) -> None:
    """Reverse a payment received on your shortcode."""
    from . import server

    out = _run_waiting(server.reverse_transaction(transaction_id, amount, reason, wait=wait, timeout_s=timeout,
                                                  ctx=TerminalApproval()),
                       f"Reversal · {transaction_id}", wait, timeout, as_json)
    _show_outcome(out, as_json)


# --------------------------------------------------------------------------- #
# Look up
# --------------------------------------------------------------------------- #


@app.command(rich_help_panel="Look up")
def result(
    id: Annotated[str, typer.Argument(help="Idempotency key or any Daraja ID.")],
    as_json: JsonOpt = False,
) -> None:
    """The latest known outcome of a request."""
    from . import server

    _show_outcome(_run_tool(server.get_result(id), as_json), as_json)


APPROVALS_CSV = ("id", "created_at", "key", "client", "decision", "summary")
HISTORY_CSV = ("key", "kind", "status", "created_at", "updated_at", "phone", "amount", "receipt", "result_code", "client")


def _csv_cell(value: Any) -> str:
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text  # no spreadsheet formulas


@app.command(rich_help_panel="Look up")
def history(
    status_: Annotated[str | None, typer.Option("--status", help="ACCEPTED, SUCCESS, FAILED or UNKNOWN.")] = None,
    kind: Annotated[str | None, typer.Option(help="Request kind, e.g. stk, b2c, b2b, reversal.")] = None,
    since: Annotated[str | None, typer.Option(help="today, 7d or a date (YYYY-MM-DD).")] = None,
    limit: Annotated[int, typer.Option(help="At most this many rows (1-1000).")] = 100,
    full: Annotated[bool, typer.Option("--full", help="Show phone numbers in full.")] = False,
    as_csv: Annotated[bool, typer.Option("--csv", help="CSV on stdout.")] = False,
    approvals: Annotated[bool, typer.Option("--approvals", help="The payout approval log instead.")] = False,
    as_json: JsonOpt = False,
) -> None:
    """Requests sent from this machine, newest first, with their latest result."""
    import csv
    from datetime import datetime

    from . import helpers, server

    if as_csv and as_json:
        _fail("Choose one of --json and --csv.")
    if approvals:
        if status_ or kind:
            _fail("--status and --kind don't apply to --approvals.", as_json)
        try:
            entries = server.approvals(since, limit=limit, full=full)
        except ValueError as exc:
            _fail(str(exc), as_json)
        for e in entries:
            e["created_at"] = datetime.fromtimestamp(e["created_at"], helpers.EAT).isoformat(timespec="seconds")
        if as_json:
            _print_json(entries)
        elif as_csv:
            out = csv.writer(sys.stdout)
            out.writerow(APPROVALS_CSV)
            for e in entries:
                out.writerow([_csv_cell(e.get(k)) for k in APPROVALS_CSV])
        elif not entries:
            console.print("No approval decisions yet. Each payout adds one.")
        else:
            table = Table(header_style="bold")
            for col in ("time (EAT)", "key", "client", "decision", "summary"):
                table.add_column(col)
            for e in entries:
                table.add_row(e["created_at"].replace("T", " "), escape(e["key"]), escape(e["client"] or ""),
                              e["decision"], escape(e["summary"]))
            console.print(table)
        return
    try:
        rows = server.history(status_, kind, since, limit=limit, full=full)
    except ValueError as exc:
        _fail(str(exc), as_json)
    for row in rows:
        for field in ("created_at", "updated_at"):
            row[field] = datetime.fromtimestamp(row[field], helpers.EAT).isoformat(timespec="seconds")
    if as_json:
        _print_json(rows)
        return
    if as_csv:
        out = csv.writer(sys.stdout)
        out.writerow(HISTORY_CSV)
        for row in rows:
            flat = {**row, **{k: (row["result"] or {}).get(k) for k in ("receipt", "result_code")}}
            out.writerow([_csv_cell(flat.get(k)) for k in HISTORY_CSV])
        return
    if not rows:
        console.print("No requests yet. They appear here after `mpesa pay` or an MCP tool sends one.")
        return
    table = Table(header_style="bold")
    for col in ("created (EAT)", "key", "kind", "status", "amount", "phone", "receipt"):
        table.add_column(col)
    for row in rows:
        res = row["result"] or {}
        table.add_row(row["created_at"].replace("T", " ")[:19], escape(row["key"]), escape(row["kind"]),
                      f"[{STATUS_STYLE.get(row['status'], 'white')}]{row['status']}[/]",
                      "" if row["amount"] is None else str(row["amount"]), escape(row["phone"] or ""),
                      escape(res.get("receipt") or ""))
    console.print(table)


@app.command(rich_help_panel="Look up")
def spend(
    since: Annotated[str | None, typer.Option(help="today, 7d or a date (YYYY-MM-DD).")] = None,
    until: Annotated[str | None, typer.Option(help="End (exclusive), same formats as --since.")] = None,
    kind: Annotated[str | None, typer.Option(help="b2c, b2b or tax.")] = None,
    as_csv: Annotated[bool, typer.Option("--csv", help="Daily totals as CSV on stdout.")] = False,
    as_json: JsonOpt = False,
) -> None:
    """Money paid out from this machine (B2C, B2B, tax) per EAT day, and what is left of the budgets."""
    import csv

    from . import server

    if as_csv and as_json:
        _fail("Choose one of --json and --csv.")
    try:
        out = server.spend_totals(since, until, kind)
    except ValueError as exc:
        _fail(str(exc), as_json)
    if as_json:
        _print_json(out)
        return
    cols = ("date", "amount", "fee", "count", "unknown_fee_count")
    if as_csv:
        w = csv.writer(sys.stdout)
        w.writerow(cols)
        for row in out["days"]:
            w.writerow([row[c] for c in cols])
        return
    if not out["days"]:
        console.print("No payouts yet. B2C, B2B and tax payouts appear here once sent.")
    else:
        table = Table(header_style="bold")
        for col in ("day (EAT)", "paid (KES)", "known fees", "payouts", "fee unknown"):
            table.add_column(col)
        for row in out["days"]:
            table.add_row(*(f"{row[c]:,}" if isinstance(row[c], int) else row[c] for c in cols))
        console.print(table)
    for period, b in out["budgets"].items():
        console.print(f"{period.capitalize()} budget: KES {b['spent']:,} of {b['limit']:,} spent, "
                      f"KES {b['remaining']:,} left.")


RECONCILE_CSV = ("list", "receipt", "pull_amount", "recorded_amount", "time", "check")


@app.command(rich_help_panel="Look up")
def reconcile(
    since: Annotated[str, typer.Option(help="Start: today, 7d or a date (YYYY-MM-DD), EAT.")],
    until: Annotated[str | None, typer.Option(help="End (exclusive), same formats. Default: now.")] = None,
    shortcode: Annotated[str | None, typer.Option(help="Shortcode to pull. Default: DARAJA_SHORTCODE.")] = None,
    full: Annotated[bool, typer.Option("--full", help="Show phone numbers in full.")] = False,
    as_csv: Annotated[bool, typer.Option("--csv", help="CSV on stdout.")] = False,
    as_json: JsonOpt = False,
) -> None:
    """Match Pull Transactions to recorded C2B and STK payments. Reports only; never changes a record."""
    import csv

    from . import server

    if as_csv and as_json:
        _fail("Choose one of --json and --csv.")
    out = _run_tool(server.reconcile_pull(since, until, shortcode, full=full), as_json)
    rows = ([("missing", r["receipt"], r["amount"], None, r.get("time"), r["check"]) for r in out["missing"]]
            + [("unconfirmed", r["receipt"], None, r["amount"], None, r["check"]) for r in out["unconfirmed"]]
            + [("amount_mismatch", r["receipt"], r["pull_amount"], r["recorded_amount"], None, r["check"])
               for r in out["amount_mismatch"]])
    if as_json:
        _print_json(out)
        return
    if as_csv:
        w = csv.writer(sys.stdout)
        w.writerow(RECONCILE_CSV)
        for row in rows:
            w.writerow([_csv_cell(v) for v in row])
        return
    console.print(f"Shortcode {escape(str(out['shortcode']))}, {out['since']} to {out['until']} EAT: "
                  f"{out['pulled']} in Pull, {out['recorded']} recorded.")
    if not rows:
        console.print("No mismatches.")
    else:
        table = Table(header_style="bold")
        for col in ("mismatch", "receipt", "Pull (KES)", "recorded (KES)", "time", "next step"):
            table.add_column(col)
        for row in rows:
            table.add_row(*(escape("" if v is None else str(v)) for v in row))
        console.print(table)
    if out["skipped"]:
        console.print(f"[yellow]{len(out['skipped'])} Pull row(s) skipped[/] (no receipt, a part-shilling "
                      "amount, or a receipt repeated with a different amount); see --json for their positions.")
    console.print("[dim]Nothing was changed.[/]")


@app.command(rich_help_panel="Look up")
def balance(wait: WaitOpt = False, timeout: TimeoutOpt = 90, as_json: JsonOpt = False) -> None:
    """Ask for your shortcode balances (they arrive by callback: use --wait, or read them with `mpesa result`)."""
    from . import server

    _show_outcome(_run_waiting(server.account_balance(wait=wait, timeout_s=timeout), "Account balance",
                               wait, timeout, as_json), as_json)


RECEIPT = re.compile(r"[A-Z0-9]{10}")


def check_target(id: str) -> dict[str, str]:
    """transaction_status arguments for a local key, an M-Pesa receipt or an OriginatorConversationID."""
    from . import server

    rec = server.state().get_request(id)
    ocid = rec and (rec.response.get("_ids") or {}).get("originator_conversation_id")
    if ocid:
        return {"original_conversation_id": ocid}
    if RECEIPT.fullmatch(id):
        return {"transaction_id": id}
    return {"original_conversation_id": id}


@app.command(rich_help_panel="Look up")
def check(
    id: Annotated[str, typer.Argument(help="M-Pesa receipt, OriginatorConversationID or local idempotency key.")],
    wait: WaitOpt = False,
    timeout: TimeoutOpt = 90,
    as_json: JsonOpt = False,
) -> None:
    """Ask M-Pesa for a transaction's final state (Transaction Status)."""
    from . import server

    out = _run_waiting(server.transaction_status(**check_target(id), wait=wait, timeout_s=timeout),
                       f"Transaction status · {id}", wait, timeout, as_json)
    _show_outcome(out, as_json)


@app.command(rich_help_panel="Look up")
def explain(
    code: Annotated[str, typer.Argument(help="A Daraja result or error code, e.g. 1032 or 500.001.1001.")],
    as_json: JsonOpt = False,
) -> None:
    """What a Daraja result code means and what to do about it."""
    from . import helpers

    info = {"code": code, "meaning": helpers.explain_code(code)}
    if as_json:
        _print_json(info)
        return
    console.print(Panel(info["meaning"], title=f"[bold]code {code}[/]", title_align="left", expand=False))


# --------------------------------------------------------------------------- #
# Tools: skills, upgrade
# --------------------------------------------------------------------------- #

# agent -> (global skills folder, project skills folder), as in docs/clients.md
SKILL_DIRS = {
    "claude": (Path.home() / ".claude" / "skills", Path(".claude") / "skills"),
    "codex": (Path.home() / ".agents" / "skills", Path(".agents") / "skills"),
    "cursor": (Path.home() / ".cursor" / "skills", Path(".agents") / "skills"),
    "copilot": (Path.home() / ".copilot" / "skills", Path(".agents") / "skills"),
    "gemini": (Path.home() / ".gemini" / "skills", Path(".agents") / "skills"),
    "windsurf": (Path.home() / ".codeium" / "windsurf" / "skills", Path(".windsurf") / "skills"),
    "antigravity": (Path.home() / ".gemini" / "config" / "skills", Path(".agents") / "skills"),
}
DETECT = {"claude": Path.home() / ".claude", "codex": Path.home() / ".codex", "cursor": Path.home() / ".cursor",
          "copilot": Path.home() / ".copilot", "gemini": Path.home() / ".gemini",
          "windsurf": Path.home() / ".codeium" / "windsurf", "antigravity": Path.home() / ".gemini" / "config"}


def _download_skills(dest: Path) -> Path:
    """Fetch the skills/ folder for this version (falling back to main) from GitHub."""
    refs = ([f"refs/tags/v{version()}"] if version() != "dev" else []) + ["refs/heads/main"]
    for ref in refs:
        url = f"https://github.com/{REPO}/archive/{ref}.tar.gz"
        try:
            with urllib.request.urlopen(url, timeout=60) as resp:
                archive = dest / "skills.tar.gz"
                archive.write_bytes(resp.read())
        except OSError:
            continue
        with tarfile.open(archive) as tar:
            members = [m for m in tar.getmembers() if "/skills/" in m.name and (m.isfile() or m.isdir())]
            tar.extractall(dest, members=members, filter="data")
        found = next(dest.glob("*/skills"), None)
        if found:
            return found
    raise RuntimeError(f"Could not download the skills from github.com/{REPO}. Pass --source <path to skills/>.")


@skills_app.command("install")
def skills_install(
    agent: Annotated[list[str] | None, typer.Option("--agent", "-a", help=f"One of {', '.join(SKILL_DIRS)}. Repeatable. Default: every agent found.")] = None,
    project: Annotated[bool, typer.Option("--project", help="Install into this project instead of your home folder.")] = False,
    source: Annotated[Path | None, typer.Option(help="A local skills/ folder instead of downloading.")] = None,
    as_json: JsonOpt = False,
) -> None:
    """Copy the skills into Claude Code, Codex, Cursor, Copilot, Gemini, Windsurf or Antigravity."""
    chosen = agent or [name for name, path in DETECT.items() if path.exists()]
    unknown = [a for a in chosen if a not in SKILL_DIRS]
    if unknown:
        _fail(f"Unknown agent {', '.join(unknown)}; choose from {', '.join(SKILL_DIRS)}", as_json)
    if not chosen:
        _fail("No supported agent found. Pass --agent, e.g. `mpesa skills install -a claude`.", as_json)
    with tempfile.TemporaryDirectory() as tmp:
        try:
            src = source or _download_skills(Path(tmp))
        except RuntimeError as exc:
            _fail(str(exc), as_json)
        names = sorted(p.name for p in src.iterdir() if (p / "SKILL.md").exists())
        if not names:
            _fail(f"No skills found in {src}", as_json)
        done: dict[str, str] = {}
        for name in dict.fromkeys(chosen):
            target = SKILL_DIRS[name][1 if project else 0]
            for skill in names:
                shutil.copytree(src / skill, target / skill, dirs_exist_ok=True)
            done[name] = str(target)
    if as_json:
        _print_json({"skills": names, "installed": done})
        return
    for name, target in done.items():
        console.print(f"[green]✓[/] {name}: {len(names)} skills → {target}")
    console.print("[dim]Restart the agent, then ask it to “take an M-Pesa payment”.[/]")


@skills_app.command("export")
def skills_export(
    skill: Annotated[str, typer.Argument(help="The skill to export, e.g. daraja-tutor.")],
    zip_: Annotated[bool, typer.Option("--zip", help="Write <skill>.zip, for upload to the Gemini app or Claude.ai.")] = False,
    out: Annotated[Path, typer.Option(help="Folder to write into.")] = Path("."),
    source: Annotated[Path | None, typer.Option(help="A local skills/ folder instead of downloading.")] = None,
    as_json: JsonOpt = False,
) -> None:
    """Write one skill's files to a folder or a zip, for chat apps that take uploaded skills."""
    with tempfile.TemporaryDirectory() as tmp:
        try:
            src = source or _download_skills(Path(tmp))
        except RuntimeError as exc:
            _fail(str(exc), as_json)
        if not (src / skill / "SKILL.md").exists():
            names = sorted(p.name for p in src.iterdir() if (p / "SKILL.md").exists())
            _fail(f"Unknown skill {skill}; choose from {', '.join(names)}", as_json)
        out.mkdir(parents=True, exist_ok=True)
        if zip_:
            # The zip's top-level entry is the skill folder, as the upload dialogs expect.
            path = Path(shutil.make_archive(str(out / skill), "zip", root_dir=src, base_dir=skill))
        else:
            path = out / skill
            shutil.copytree(src / skill, path, dirs_exist_ok=True)
    if as_json:
        _print_json({"skill": skill, "path": str(path)})
        return
    console.print(f"[green]✓[/] {skill} → {path}")


def upgrade_command(prefix: Path | None = None) -> list[str]:
    prefix = Path(sys.prefix) if prefix is None else prefix
    parts = prefix.parts
    if "uv" in parts and "tools" in parts:
        return ["uv", "tool", "upgrade", PACKAGE]
    if "pipx" in parts:
        return ["pipx", "upgrade", PACKAGE]
    return [sys.executable, "-m", "pip", "install", "--upgrade", PACKAGE]


@app.command(rich_help_panel="Tools")
def upgrade() -> None:
    """Upgrade to the latest release, the same way it was installed."""
    if cli._is_ephemeral(Path(sys.prefix)):
        console.print("You're running through uvx, which always uses the latest release. Nothing to do.")
        return
    cmd = upgrade_command()
    console.print(f"[dim]$ {' '.join(cmd)}[/]")
    raise typer.Exit(subprocess.run(cmd).returncode)


learn_app = typer.Typer(help="Check your own code against a lesson (daraja-teach-me).", no_args_is_help=True)


@learn_app.command("check")
def learn_check(
    lesson: Annotated[str, typer.Argument(help="Lesson: C1, K3, P2 or C3.")],
    url: Annotated[str, typer.Option(help="Your receiver's base URL on http://localhost.")],
    wait: Annotated[float, typer.Option(help="P2: seconds to watch for a resent payout.")] = 3.0,
) -> None:
    """Post simulated callbacks to your receiver and check what it recorded. Exit 0 pass, 1 fail, 2 error."""
    from . import exercises
    from .simulator import Simulator

    sim = None
    if lesson.upper() == "P2":
        sim = Simulator(port=0).start()
        console.print(f"Simulator for this check: {sim.url} (point your app's Daraja base URL here)")
    try:
        results = exercises.run_check(lesson, url, wait, **({"sim": sim} if sim else {}))
    except ValueError as exc:
        err.print(f"[red]✗[/] {escape(str(exc))}")
        raise typer.Exit(2) from None
    except exercises.Unreachable:
        err.print(f"[red]✗[/] Could not reach your receiver at {escape(url)}. Is it running?")
        raise typer.Exit(2) from None
    finally:
        if sim:
            sim.stop()
    for r in results:
        console.print(f"[green]✓[/] {r.name}" if r.passed else f"[red]✗[/] {r.name}\n  [dim]Hint:[/] {escape(r.hint)}")
    raise typer.Exit(0 if all(r.passed for r in results) else 1)


app.add_typer(pay_app, name="pay", rich_help_panel="Payments")
app.add_typer(learn_app, name="learn", rich_help_panel="Tools")
app.add_typer(skills_app, name="skills", rich_help_panel="Tools")


def main() -> None:
    app()
