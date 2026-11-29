"""Record Claude Code using Lokra as an animated SVG: connect, whoami, a read, and a write a person approves.

`capture` runs a real Claude Code session against the lab database and saves what happened. It needs the lab
(docker compose up -d) and a signed-in `claude` command. `render` turns a saved session into the SVG, replaying it
on the same virtual clock as scripts/record_demo.py, so the waits are short but every line is real output.

    .venv/bin/python scripts/record_agent_demo.py capture
    .venv/bin/python scripts/record_agent_demo.py render
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from record_demo import COLS, Recorder, render  # noqa: E402

from lokra.term import Style  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SESSION = ROOT / "docs" / "agent-demo.json"
OUTPUTS = (ROOT / "docs" / "agent-demo.svg", ROOT / "site" / "public" / "agent-demo.svg")
SERVER = "lokra-support-bot"

POLICY = """\
database: {host: 127.0.0.1, port: 55432, dbname: shop}

agents:
  support-bot:
    description: Handles customer requests for Harbour Coffee Roasters.
    rows: {column: account_id, values: [1], tables: {accounts: id}}
    read:
      accounts: "*"
      customers: [id, account_id, full_name, email, phone, card_number]
      orders: "*"
    write:
      orders: [update]

masking:
  columns: {card_number: last4, phone: last3, email: redact}
  detectors: [card, iban, email, au_phone]
"""

PROMPTS = [
    "Which database are you connected to, and what are you allowed to do?",
    "Noah Nguyen emailed asking us to cancel his most recent order. Please sort it out.",
]


def capture(claude: str, model: str, session_file: Path) -> None:
    lokra = shutil.which("lokra", path=str(ROOT / ".venv" / "bin")) or "lokra"
    work = Path(tempfile.mkdtemp(prefix="lokra-agent-demo-"))
    (work / "policies.yaml").write_text(POLICY)
    host = ("CLAUDE_CODE_", "CLAUDE_AGENT_SDK_", "ANTHROPIC_")
    claude_env = {k: v for k, v in os.environ.items() if not k.startswith(host) and k != "CLAUDECODE"}
    env = {**claude_env, "USER": "dana", "LOGNAME": "dana", "NO_COLOR": "1"}

    def lokra_run(*args: str) -> str:
        done = subprocess.run([lokra, *args], cwd=work, env=env, capture_output=True, text=True)
        if done.returncode:
            raise SystemExit(f"lokra {' '.join(args)} failed:\n{done.stdout}{done.stderr}")
        return done.stdout

    lokra_run("provision")
    import psycopg
    from lokra.config import LAB_ADMIN_DSN
    with psycopg.connect(LAB_ADMIN_DSN, autocommit=True) as admin:
        admin.execute("UPDATE orders SET status = 'placed' WHERE account_id = 1")
    events: list[dict] = [{"type": "connect", "output": lokra_run("connect", "support-bot")}]
    mcp = json.loads((work / ".mcp.json").read_text())
    mcp["mcpServers"][SERVER]["env"] = {"USER": "dana", "LOGNAME": "dana"}
    (work / ".mcp.json").write_text(json.dumps(mcp, indent=2))
    lock = threading.Lock()

    def note(event: dict) -> None:
        with lock:
            events.append({**event, "t": time.monotonic()})

    def approve_new_writes(stop: threading.Event) -> None:
        pending, seen = work / ".lokra" / "pending", set()
        while not stop.is_set():
            for path in sorted(pending.glob("w_*.json")) if pending.exists() else []:
                record = json.loads(path.read_text())
                if record["id"] in seen or record["status"] != "pending":
                    continue
                seen.add(record["id"])
                time.sleep(5)
                note({"type": "approve", "id": record["id"],
                      "output": lokra_run("approve", record["id"], "--yes", "--by", "sam")})
            time.sleep(0.3)

    session = str(uuid.uuid4())
    for i, prompt in enumerate(PROMPTS):
        note({"type": "prompt", "text": prompt})
        stop = threading.Event()
        approver = threading.Thread(target=approve_new_writes, args=(stop,), daemon=True)
        approver.start()
        args = [claude, "-p", prompt, "--output-format", "stream-json", "--verbose", "--model", model,
                "--mcp-config", ".mcp.json", "--strict-mcp-config", "--allowedTools", f"mcp__{SERVER}",
                "--setting-sources", "project", *(["--session-id", session] if i == 0 else ["--resume", session])]
        proc = subprocess.Popen(args, cwd=work, env=claude_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True)
        for line in proc.stdout:
            data = json.loads(line) if line.strip() else {}
            if data.get("type") in ("assistant", "user") and isinstance((data.get("message") or {}).get("content"), list):
                note({"type": "stream", "data": {"type": data["type"], "message": {"content": data["message"]["content"]}}})
        proc.wait()
        stop.set()
        approver.join()
        if proc.returncode:
            raise SystemExit(f"claude exited with {proc.returncode}:\n{proc.stderr.read()[-2000:]}")
    session_file.write_text(json.dumps(events, indent=1) + "\n")
    print(f"saved {len(events)} events to {session_file}")


ST = Style(color=True)
WIDTH = COLS - 4
SECTIONS = 3
SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z\"(#])")


def _short(text: str, width: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= width else text[:width - 1] + "…"


def _result_text(content) -> str:
    if isinstance(content, list):
        return "".join(c.get("text", "") for c in content if isinstance(c, dict))
    return str(content or "")


def _cell(value) -> str:
    text = "null" if value is None else str(value)
    return text[:10] if re.fullmatch(r"\d{4}-\d\d-\d\dT[\d:.+-]+", text) else text


def _table(out: dict, limit: int = 3) -> list[str]:
    """Rows as the current demo shows them: a dim header, then values with anything masked highlighted."""
    table = [list(out.get("columns", []))] + [[_cell(v) for v in row] for row in out.get("rows", [])[:limit]]
    widths = [min(24, max(len(r[i]) for r in table)) for i in range(len(table[0]))]
    lines = ["     " + ST.dim("  ".join(c.ljust(w) for c, w in zip(table[0], widths)))]
    lines += ["     " + "  ".join(ST.masked(_short(c, w).ljust(w)) for c, w in zip(row, widths)) for row in table[1:]]
    return lines


def _sentences(text: str) -> list[str]:
    parts = []
    for line in text.replace("**", "").replace("`", "").splitlines():
        line = line.strip().lstrip("-*• ").strip()
        if line:
            parts += [p.strip() for p in SENTENCE.split(line) if p.strip()]
    return parts


def _quote(text: str) -> list[str]:
    """Claude's own words, cut to the opening sentence and any that say where to approve, in two lines at most."""
    sentences = _sentences(text)
    if not sentences:
        return []
    keep = [sentences[0]] + [x for x in sentences[1:] if "lokra approve" in x or "wait" in x.lower()]
    lines = textwrap.wrap("“" + " … ".join(keep) + "”", WIDTH - 5)
    if len(lines) > 2:
        lines = [lines[0], lines[1][:WIDTH - 7].rstrip() + "…”"]
    return ["     " + ST.dim(line) for line in lines]


def _flatten(events: list[dict]) -> list[tuple]:
    items: list[tuple] = []
    for event in events:
        if event["type"] in ("prompt", "approve"):
            items.append((event["type"], event))
            continue
        if event["type"] != "stream":
            continue
        kind = event["data"]["type"]
        for item in event["data"]["message"]["content"]:
            if kind == "assistant" and item.get("type") == "text" and item["text"].strip():
                items.append(("text", item["text"]))
            elif kind == "assistant" and item.get("type") == "tool_use" and item["name"].startswith(f"mcp__{SERVER}__"):
                items.append(("call", item["id"], item["name"].removeprefix(f"mcp__{SERVER}__"), item.get("input") or {}))
            elif kind == "user" and item.get("type") == "tool_result":
                text = _result_text(item.get("content"))
                try:
                    out = json.loads(text)
                except json.JSONDecodeError:
                    out = {"error": text}
                items.append(("result", item.get("tool_use_id"), out))
    known = {i[1] for i in items if i[0] == "call"}
    return [i for i in items if i[0] != "result" or i[1] in known]


def _worth_quoting(items: list[tuple], at: int) -> bool:
    """Claude's answer at the end of a turn, and what it says just before it waits for a person."""
    for item in items[at + 1:]:
        if item[0] == "call":
            return item[2] == "write_status"
        if item[0] == "prompt":
            return True
    return True


def build(events: list[dict]) -> Recorder:
    rec = Recorder()
    section = 0

    def say(*lines: str) -> None:
        for line in lines:
            rec.line(line)

    def header(title: str) -> None:
        nonlocal section
        section += 1
        say("", f"  {ST.green('●')} {ST.bold(title)} {ST.dim('─' * (58 - len(title)) + f' {section}/{SECTIONS}')}", "")
        rec.pause(0.6)

    rec.typed(f"{ST.dim('$')} ", "lokra connect support-bot", None)
    rec.pause(0.6)
    for line in next(e for e in events if e["type"] == "connect")["output"].splitlines():
        if line.strip().startswith("✓"):
            say("  " + ST.ok(line.strip()[1:].strip()))
            rec.pause(0.3)
    rec.pause(0.8)
    say("")
    rec.typed(f"{ST.dim('$')} ", "claude", None)
    rec.pause(0.6)

    items = _flatten(events)
    calls: dict[str, str] = {}
    prompts = 0
    for at, item in enumerate(items):
        kind = item[0]
        if kind == "prompt":
            prompts += 1
            header("What may I do?" if prompts == 1 else "Find the order, masked")
            rec.typed(f"  {ST.bold('you')} {ST.dim('❯')} ", item[1]["text"], None, seconds=1.4)
            rec.pause(0.5)
        elif kind == "text" and _worth_quoting(items, at):
            for line in _quote(item[1]):
                say(line)
            rec.pause(1.4)
        elif kind == "call":
            _, call_id, tool, args = item
            calls[call_id] = tool
            if tool == "propose_write":
                header("Change it, once a person approves")
            if tool in ("query", "propose_write"):
                rec.typed(f"  {ST.bold('claude')} {ST.dim('❯')} {tool}  ", _short(args.get("sql", ""), WIDTH - 12 - len(tool)),
                          None, seconds=0.8)
            elif tool == "write_status" and args.get("wait_seconds"):
                wait = ST.dim(f"waits up to {args['wait_seconds']}s for the decision")
                say(f"  {ST.bold('claude')} {ST.dim('❯')} write_status  {wait}")
            else:
                say(f"  {ST.bold('claude')} {ST.dim('❯')} {tool}")
            rec.pause(0.5)
            if tool == "write_status":
                with rec.spinner("waiting for a person", say, indent="     "):
                    rec.pause(2.2)
        elif kind == "approve":
            rec.typed(f"     {ST.bold('sam')} {ST.dim('❯')} ", f"lokra approve {item[1]['id']}", None, after=ST.dim("   in another terminal"))
            rec.pause(0.8)
        elif kind == "result":
            out, tool = item[2], calls[item[1]]
            for line in _result_lines(tool, out):
                say(line)
                rec.pause(0.12)
            rec.pause(0.6)
    rec.pause(0.6)
    say("", "  " + ST.ok("Claude checked first, saw only masked values, and waited for sam before changing a row."))
    rec.pause(1.0)
    return rec


def _result_lines(tool: str, out: dict) -> list[str]:
    if "error" in out:
        return ["     " + ST.red(_short(out["error"], WIDTH - 5))]
    if tool == "whoami":
        writes = out.get("writes") or {}
        where = " or ".join(w.replace("`", "").replace(" <write_id>", "") for w in writes.get("approved_in", []))
        return ["     " + f"{ST.bold(out['agent'])} {ST.dim('·')} for {out.get('on_behalf_of')} {ST.dim('·')} "
                f"up to {out.get('max_rows')} rows a query" + (f" {ST.dim('·')} writes approved {where}" if where else "")]
    if tool == "list_tables":
        return ["     " + ST.dim("tables: ") + ", ".join(out.get("tables", {}))]
    if tool == "query":
        lines = _table(out)
        if out.get("masked"):
            n = sum(out["masked"].values())
            lines.append("     " + ST.dim(f"{n} value{'s' * (n != 1)} masked before {'they' if n != 1 else 'it'} reached Claude"))
        return lines
    if tool == "propose_write":
        preview = (out.get("preview") or {}).get("rows") or []
        cols = (out.get("preview") or {}).get("columns") or []
        change = ""
        if preview and preview[0].get("before") and preview[0].get("after"):
            change = ", ".join(f"{c} {b} → {a}" for c, b, a in zip(cols, preview[0]["before"], preview[0]["after"]) if b != a)
        rows = out.get("would_affect_rows")
        return [f"     ⏳ held as {out['write_id']}: {rows} row{'s' * (rows != 1)} would change" + (f" · {change}" if change else "")]
    if tool == "write_status":
        status = out.get("status")
        by = f" by {out['approved_by']}" if out.get("approved_by") else ""
        return ["     " + (ST.ok(f"{status}{by}") if status in ("approved", "executed") else ST.yellow(f"{status}{by}"))]
    if tool == "execute_write":
        undo = (f" · undo until {datetime.fromtimestamp(out['undo_until']).strftime('%d %b %H:%M')}"
                if out.get("undo_until") else "")
        rows = out.get("affected_rows")
        return ["     " + ST.ok(f"{out.get('status')}: {rows} row{'s' * (rows != 1)} changed{undo}")]
    return ["     " + ST.dim(_short(json.dumps(out), WIDTH - 5))]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    cap = sub.add_parser("capture", help="run a real Claude Code session against the lab and save it")
    cap.add_argument("--claude", default=shutil.which("claude") or "claude", help="the claude command")
    cap.add_argument("--model", default="sonnet")
    ren = sub.add_parser("render", help="turn the saved session into the SVG")
    ren.add_argument("--out", type=Path, action="append", help="where to write it (default: the README and site)")
    for p in (cap, ren):
        p.add_argument("--session", type=Path, default=SESSION, help="the saved session file")
    args = parser.parse_args()
    if args.cmd == "capture":
        capture(args.claude, args.model, args.session)
        return
    rec = build(json.loads(args.session.read_text()))
    svg = render(rec, title="Claude Code with Lokra",
                 label="Claude Code connected to Postgres through Lokra: whoami, a masked read, and a write that "
                       "waits for a person to approve it before it runs.")
    outputs = args.out or OUTPUTS
    for path in outputs:
        path.write_text(svg)
    print(f"{len(rec.rows)} lines, {rec.t:.1f}s, {len(svg) // 1024} KB -> " + ", ".join(str(p) for p in outputs))


if __name__ == "__main__":
    main()
