#!/usr/bin/env python3
"""Periodic resource-hog detector.

Snapshots every running process (not just node — any command) and flags:
  - a single process over a memory or (sustained) CPU ceiling
  - many instances of the *same* command whose combined memory or count is
    high, even if no single instance looks alarming on its own

That second rule exists because of a real incident: 71 concurrent `node
build.js` processes, none individually huge, together exhausted memory and
forced a hard reset. A single-process check alone would have missed it.

Run periodically by launchd (see com.gydd.computer-process-watchdog.plist), not
continuously — this is a cheap snapshot-and-compare, not a live monitor.
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(SCRIPT_DIR, "config.json")
STATE_FILE = os.path.join(SCRIPT_DIR, "state.json")
LOG_FILE = os.path.join(SCRIPT_DIR, "logs", "watchdog.log")

# Interpreters whose `comm` alone ("node", "python3") is too generic to
# group by — grouping every node process together would blur a runaway
# script's 71 copies together with one lone MCP server. Refine the group
# key using the invoked script's basename when we can find one.
INTERPRETER_COMMS = {
    "node", "npx", "python", "python3", "python2", "ruby", "perl", "php", "java", "deno", "bun",
}
SCRIPT_PATH_RE = re.compile(r"(\S+\.(?:js|mjs|cjs|ts|py|rb|pl|php|jar))\b")


def log(msg):
    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
    ts = datetime.now().astimezone().isoformat(timespec="seconds")
    with open(LOG_FILE, "a") as f:
        f.write(f"{ts} {msg}\n")


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, STATE_FILE)


def load_env():
    """Global telegram.env first, then this project's own .env — matching
    the shared-chat-id / per-project-bot-token convention used elsewhere."""
    env = {}
    for path in (
        os.path.expanduser("~/.config/kma/telegram.env"),
        os.path.join(SCRIPT_DIR, ".env"),
    ):
        try:
            with open(path) as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip()
        except FileNotFoundError:
            continue
    return env


def send_telegram(env, text):
    token = env.get("PROCESS_WATCHDOG_TELEGRAM_BOT_TOKEN", "")
    chat_id = env.get("KMA_TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        log("event=telegram_skipped reason=missing_token_or_chat_id")
        return
    try:
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode("utf-8"),
            method="POST",
        )
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as e:
        log(f"event=telegram_error error={e!r}")


def ps_snapshot():
    """Returns list of {pid, rss_mb, pcpu, comm}."""
    out = subprocess.run(
        ["ps", "-axo", "pid=,rss=,pcpu=,comm="],
        capture_output=True, text=True, check=True,
    ).stdout
    procs = []
    for line in out.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 4:
            continue
        pid, rss_kb, pcpu, comm = parts
        try:
            procs.append({
                "pid": int(pid),
                "rss_mb": int(rss_kb) / 1024,
                "pcpu": float(pcpu),
                # macOS `ps comm=` prints the full executable path, not a
                # short name — basename it so ignore-list matching and
                # grouping/display work on something readable.
                "comm": os.path.basename(comm),
            })
        except ValueError:
            continue
    return procs


def ps_commands():
    """pid -> full command line, used only to refine interpreter grouping."""
    out = subprocess.run(
        ["ps", "-axo", "pid=,command="],
        capture_output=True, text=True, check=True,
    ).stdout
    cmds = {}
    for line in out.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) < 2:
            continue
        try:
            cmds[int(parts[0])] = parts[1]
        except ValueError:
            continue
    return cmds


def group_key(proc, commands):
    comm = proc["comm"]
    if comm not in INTERPRETER_COMMS:
        return comm
    cmdline = commands.get(proc["pid"], "")
    m = SCRIPT_PATH_RE.search(cmdline)
    if m:
        return f"{comm} {os.path.basename(m.group(1))}"
    return comm


def format_duration(seconds):
    seconds = int(seconds)
    if seconds < 3600:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h{(seconds % 3600) // 60}m"


def reconcile_issues(state, tripped, cooldown_seconds):
    """Diffs currently-tripped issue keys against state["active_issues"] to
    produce NEW / STILL ONGOING / RESOLVED lines, so a Telegram message can
    say when a problem started and when it went away — not just that it's
    over threshold again this run."""
    active = state.setdefault("active_issues", {})
    now = datetime.now(timezone.utc)
    lines = []

    for key, message in tripped.items():
        entry = active.get(key)
        if entry is None:
            active[key] = {
                "first_seen": now.isoformat(),
                "last_notified": now.isoformat(),
                "message": message,
            }
            lines.append(f"NEW: {message}")
            continue

        entry["message"] = message
        elapsed_since_notified = now.timestamp() - datetime.fromisoformat(entry["last_notified"]).timestamp()
        if elapsed_since_notified >= cooldown_seconds:
            since_first_seen = now.timestamp() - datetime.fromisoformat(entry["first_seen"]).timestamp()
            lines.append(f"STILL ONGOING ({format_duration(since_first_seen)}): {message}")
            entry["last_notified"] = now.isoformat()

    for key in list(active):
        if key not in tripped:
            entry = active.pop(key)
            duration = now.timestamp() - datetime.fromisoformat(entry["first_seen"]).timestamp()
            lines.append(f"RESOLVED (after {format_duration(duration)}): {entry['message']}")

    return lines


def main():
    config = load_json(CONFIG_FILE, {})
    state = load_json(STATE_FILE, {})
    env = load_env()

    ignore = set(config.get("ignore_commands", []))
    procs = [p for p in ps_snapshot() if p["comm"] not in ignore]
    commands = ps_commands()

    tripped = {}

    # --- Rule 1: single process over memory or sustained-CPU ceiling ---
    single_rss_mb = config.get("single_proc_rss_mb", 2048)
    single_cpu_pct = config.get("single_proc_cpu_pct", 90)
    sustained_seconds = config.get("cpu_sustained_seconds", 600)
    pending_cpu = state.setdefault("pending_cpu", {})
    still_pending = {}

    for p in procs:
        gkey = group_key(p, commands)
        if p["rss_mb"] >= single_rss_mb:
            tripped[f"single_rss:{gkey}:{p['pid']}"] = (
                f"High memory: {gkey} (pid {p['pid']}) using {p['rss_mb']:.0f} MB"
            )

        if p["pcpu"] >= single_cpu_pct:
            cpu_key = f"{gkey}:{p['pid']}"
            first_seen = pending_cpu.get(cpu_key)
            if not first_seen:
                still_pending[cpu_key] = datetime.now(timezone.utc).isoformat()
            else:
                still_pending[cpu_key] = first_seen
                elapsed = time.time() - datetime.fromisoformat(first_seen).timestamp()
                if elapsed >= sustained_seconds:
                    tripped[f"single_cpu:{cpu_key}"] = (
                        f"Sustained high CPU: {gkey} (pid {p['pid']}) at {p['pcpu']:.0f}% "
                        f"for over {int(elapsed // 60)} min"
                    )
    state["pending_cpu"] = still_pending

    # --- Rule 2: many instances of the same command, combined ---
    group_total_rss_mb = config.get("group_total_rss_mb", 3000)
    group_count_threshold = config.get("group_count", 20)
    group_count_sustained_seconds = config.get("group_count_sustained_seconds", 900)
    pending_groups = state.setdefault("pending_groups", {})
    still_pending_groups = {}
    # A count trip also requires this much combined memory to be at stake —
    # otherwise normal multi-worker macOS daemons (distnoted, audio sandbox
    # helpers, etc.) with 20+ tiny instances and a few MB total trip the
    # count rule for no reason.
    group_count_min_rss_mb = config.get("group_count_min_rss_mb", 300)
    groups = {}
    for p in procs:
        gkey = group_key(p, commands)
        g = groups.setdefault(gkey, {"count": 0, "rss_mb": 0.0})
        g["count"] += 1
        g["rss_mb"] += p["rss_mb"]

    for gkey, g in groups.items():
        count_trip = g["count"] >= group_count_threshold and g["rss_mb"] >= group_count_min_rss_mb
        if g["rss_mb"] >= group_total_rss_mb:
            tripped[f"group:{gkey}"] = (
                f"Many instances: {g['count']}x {gkey} using {g['rss_mb']:.0f} MB combined"
            )
        elif count_trip:
            first_seen = pending_groups.get(gkey)
            if not first_seen:
                still_pending_groups[gkey] = datetime.now(timezone.utc).isoformat()
            else:
                still_pending_groups[gkey] = first_seen
                elapsed = time.time() - datetime.fromisoformat(first_seen).timestamp()
                if elapsed >= group_count_sustained_seconds:
                    tripped[f"group:{gkey}"] = (
                        f"Many instances: {g['count']}x {gkey} using {g['rss_mb']:.0f} MB combined"
                    )
    state["pending_groups"] = still_pending_groups

    lines = reconcile_issues(state, tripped, config.get("ongoing_reminder_seconds", 1800))

    if lines:
        text = "Process watchdog:\n" + "\n".join(f"- {l}" for l in lines)
        log(f"event=alert count={len(lines)} detail={' | '.join(lines)}")
        send_telegram(env, text)
    else:
        log(f"event=ok procs_checked={len(procs)}")

    save_state(state)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"event=fatal_error error={e!r}")
        sys.exit(1)
