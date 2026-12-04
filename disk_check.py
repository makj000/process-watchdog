#!/usr/bin/env python3
"""Weekly disk check: measure usage, run the approved cache cleanups,
raise alerts, write the HTML report and send a Telegram summary."""
import html
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(SCRIPT_DIR, "disk_check_config.json")
STATE_FILE = os.path.join(SCRIPT_DIR, "state", "disk_sizes.json")
REPORT_FILE = os.path.join(SCRIPT_DIR, "disk-report", "index.html")
LOG_FILE = os.path.join(SCRIPT_DIR, "logs", "disk_check.log")
HOME = os.path.expanduser("~")
GB = 1024 ** 3
KB_PER_GB = 1024 ** 2
SNAPSHOT_RE = re.compile(r"^\d{8}T\d{6}Z$")


def log(msg):
    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    with open(LOG_FILE, "a") as f:
        f.write(f"{stamp} {msg}\n")


def load_env():
    env = {}
    for path in (os.path.join(HOME, ".config/kma/telegram.env"), os.path.join(SCRIPT_DIR, ".env")):
        try:
            with open(path) as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        env[k.strip()] = v.strip()
        except FileNotFoundError:
            continue
    return env


def send_telegram(env, text):
    token = env.get("PROCESS_WATCHDOG_TELEGRAM_BOT_TOKEN", "")
    chat_id = env.get("KMA_TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        raise RuntimeError("missing Telegram token or chat id")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode("utf-8"),
        method="POST",
    )
    urllib.request.urlopen(req, timeout=15).read()


def expand(path):
    return os.path.expanduser(path)


def short(path):
    return "~" + path[len(HOME):] if path.startswith(HOME) else path


def run(cmd, timeout=1800):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode == 0, (p.stdout + p.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, repr(e)


def du_kb(path):
    if not os.path.exists(path):
        return 0
    ok, out = run(["du", "-sk", "-x", path])
    first = out.splitlines()[-1] if out else ""
    try:
        return int(first.split("\t", 1)[0])
    except ValueError:
        return 0


def parse_du(output):
    sizes = {}
    for line in output.splitlines():
        parts = line.split("\t", 1)
        if len(parts) == 2 and parts[0].isdigit():
            sizes[parts[1]] = int(parts[0])
    return sizes


def du_tree(root, depth):
    # du exits non-zero on unreadable folders; the readable sizes are still valid.
    # An empty result or a missing root line means du timed out or failed.
    _, out = run(["du", "-d", str(depth), "-k", "-x", root], timeout=3600)
    sizes = parse_du(out)
    if root not in sizes:
        raise RuntimeError(f"du of {root} returned no result: {out[-300:]}")
    return sizes


def growth(prev, cur, threshold_kb, skip=()):
    """Folders that grew more than the threshold. A parent is dropped when one
    of its listed children already shows the growth."""
    rows = []
    for path, kb in cur.items():
        delta = kb - prev.get(path, 0)
        if path not in skip and delta > threshold_kb:
            rows.append((path, delta, kb))
    paths = [r[0] for r in rows]
    rows = [r for r in rows if not any(p.startswith(r[0] + "/") for p in paths)]
    return sorted(rows, key=lambda r: -r[1])


def blocked_present(paths):
    return [p for p in paths if os.path.exists(expand(p))]


def orphan_processes(ps_output):
    """Processes whose executable was deleted or moved to the Trash."""
    found = []
    for line in ps_output.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2 or not parts[0].isdigit():
            continue
        pid, exe = parts
        if not exe.startswith("/"):
            continue
        if "/.Trash/" in exe or not os.path.exists(exe):
            found.append((int(pid), exe))
    return found


def version_key(text):
    return tuple(int(n) for n in re.findall(r"\d+", text))


def prune_versions(parent, keep):
    """In `parent`, group children named <name>-<version> and keep the newest `keep` per name."""
    if keep < 1:
        raise ValueError("keep must be at least 1")
    removed, errors = [], []
    if not os.path.isdir(parent):
        return removed, errors
    groups = {}
    for entry in os.listdir(parent):
        full = os.path.join(parent, entry)
        m = re.match(r"^(.+)-(\d[\d.]*)$", entry)
        if m and os.path.isdir(full) and not os.path.islink(full):
            groups.setdefault(m.group(1), []).append((version_key(m.group(2)), full))
    for items in groups.values():
        items.sort(reverse=True)
        for _, full in items[keep:]:
            kb = du_kb(full)
            try:
                shutil.rmtree(full)
                removed.append((full, kb))
            except OSError as e:
                errors.append(f"{full}: {e!r}")
    return removed, errors


def newest_backup_age_days(backup_dir, now):
    if not os.path.isdir(backup_dir):
        return None
    stamps = [d for d in os.listdir(backup_dir) if SNAPSHOT_RE.match(d)]
    if not stamps:
        return None
    newest = datetime.strptime(max(stamps), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    return (now - newest).total_seconds() / 86400


def cleanups(cfg):
    """Approved automatic cleanups. Returns (actions, failures)."""
    actions, failures = [], []

    if run(["docker", "info"], timeout=60)[0]:
        for cmd in (
            ["docker", "builder", "prune", "-f", "--filter", f"until={cfg['docker_build_cache_keep_hours']}h"],
            ["docker", "image", "prune", "-a", "-f", "--filter", f"until={cfg['docker_image_keep_hours']}h"],
        ):
            ok, out = run(cmd)
            (actions if ok else failures).append(f"{' '.join(cmd[:3])}: {out.splitlines()[-1] if out else ''}")
    else:
        actions.append("docker: not running, skipped")

    npm_cache = expand("~/.npm/_cacache")
    if du_kb(npm_cache) > cfg["npm_clean_above_gb"] * KB_PER_GB:
        ok, out = run(["npm", "cache", "clean", "--force"])
        (actions if ok else failures).append("npm cache clean" + ("" if ok else f": {out}"))

    if du_kb(expand("~/Library/Caches/pip")) > cfg["pip_clean_above_gb"] * KB_PER_GB:
        ok, out = run(["python3", "-m", "pip", "cache", "purge"])
        (actions if ok else failures).append("pip cache purge" + ("" if ok else f": {out}"))

    keep = cfg["keep_browser_versions"]
    parents = [expand("~/Library/Caches/ms-playwright")]
    pup = expand("~/.cache/puppeteer")
    if os.path.isdir(pup):
        parents += [os.path.join(pup, d) for d in os.listdir(pup) if os.path.isdir(os.path.join(pup, d))]
    for parent in parents:
        removed, errors = prune_versions(parent, keep)
        for path, kb in removed:
            actions.append(f"removed old browser {short(path)} ({kb / KB_PER_GB:.1f} GB)")
        failures += [f"browser prune {short(e)}" for e in errors]
    return actions, failures


def telegram_text(lines, link, limit=3500):
    """Telegram rejects messages over 4096 characters."""
    out = []
    for i, line in enumerate(lines):
        if len("\n".join(out + [line, link])) > limit:
            out.append(f"+{len(lines) - i} more, see the report / 其余 {len(lines) - i} 条见报告")
            break
        out.append(line)
    return "\n".join(out + [link])


def gb(kb):
    return f"{kb / KB_PER_GB:.1f} GB"


def render_html(r):
    e = html.escape
    palette = ["--pair-a", "--pair-b", "--pair-c"]

    def pair(i, en, zh):
        return (f'<div class="pair" style="background:var({palette[i % 3]})">'
                f'<p>{e(en)}</p><p lang="zh-Hans">{e(zh)}</p></div>')

    def cell(en, zh):
        return f"{e(en)}<br><span lang=\"zh-Hans\">{e(zh)}</span>"

    alerts = "".join(pair(i, a[0], a[1]) for i, a in enumerate(r["alerts"])) or pair(0, "No alerts.", "没有警报。")
    actions = "".join(f"<li>{e(a)}</li>" for a in r["actions"]) or "<li>Nothing to clean. 无需清理。</li>"
    failures = "".join(f"<li>{e(a)}</li>" for a in r["failures"])
    growth_rows = "".join(
        f"<tr><td>{e(short(p))}</td><td class=num>+{gb(d)}</td><td class=num>{gb(kb)}</td></tr>"
        for p, d, kb in r["growth"]) or "<tr><td colspan=3>None. 无。</td></tr>"
    cache_rows = "".join(
        f"<tr><td>{e(c['name'])}</td><td class=num>{gb(c['kb'])}</td><td>{cell(c['limit_en'], c['limit_zh'])}</td></tr>"
        for c in r["caches"])
    top_rows = "".join(
        f"<tr><td>{e(short(p))}</td><td class=num>{gb(kb)}</td></tr>" for p, kb in r["top"])
    pending = "".join(pair(i, p["en"], p["zh"]) for i, p in enumerate(r["pending"]))

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="3600">
<title>Disk Space Monitor</title>
<style>
:root {{ --bg:#f7f7f5; --fg:#1d1d1f; --muted:#6e6e73; --card:#fff; --line:#e3e3e0;
  --pair-a:#eef4fb; --pair-b:#f3f0fa; --pair-c:#eef7f0; --bad:#c62828; --good:#2e7d32; }}
@media (prefers-color-scheme: dark) {{ :root:not([data-theme="light"]) {{ --bg:#161617; --fg:#f2f2f2; --muted:#a1a1a6;
  --card:#1f1f21; --line:#333; --pair-a:#1c2633; --pair-b:#241f30; --pair-c:#1c2a20; --bad:#ef6b6b; --good:#6fcf7a; }} }}
:root[data-theme="dark"] {{ --bg:#161617; --fg:#f2f2f2; --muted:#a1a1a6; --card:#1f1f21; --line:#333;
  --pair-a:#1c2633; --pair-b:#241f30; --pair-c:#1c2a20; --bad:#ef6b6b; --good:#6fcf7a; }}
body {{ margin:0; background:var(--bg); color:var(--fg); font:15px/1.5 -apple-system, "Hiragino Sans GB", sans-serif; }}
main {{ max-width:980px; margin:0 auto; padding:24px 16px 48px; }}
h1 {{ font-size:24px; margin:0 0 4px; }} h2 {{ font-size:18px; margin:28px 0 8px; }}
.meta {{ color:var(--muted); }}
.stats {{ display:flex; gap:12px; flex-wrap:wrap; margin:16px 0; }}
.stat {{ background:var(--card); border:1px solid var(--line); border-radius:10px; padding:12px 16px; min-width:150px; }}
.stat b {{ display:block; font-size:22px; }}
.pair {{ border-radius:8px; padding:8px 12px; margin:6px 0; }} .pair p {{ margin:2px 0; }}
.bad {{ color:var(--bad); }} .good {{ color:var(--good); }}
.wrap {{ overflow-x:auto; }}
table {{ width:100%; border-collapse:collapse; background:var(--card); border:1px solid var(--line); border-radius:10px; }}
td, th {{ text-align:left; padding:8px 10px; border-bottom:1px solid var(--line); vertical-align:top; }}
th {{ font-size:13px; color:var(--muted); }} .num {{ text-align:right; white-space:nowrap; font-variant-numeric:tabular-nums; }}
</style></head><body><main>
<h1>Disk Space Monitor / 磁盘空间监控</h1>
<p class="meta">Last run 上次运行: {e(r['generated'])} · Next run 下次运行: Sunday 21:00 PT 周日 21:00 · The page reloads every hour. 页面每小时自动刷新。</p>
<div class="stats">
<div class="stat">Free 可用<b>{r['free_gb']:.0f} GB</b></div>
<div class="stat">Used 已用<b>{r['used_pct']:.0f}%</b></div>
<div class="stat">Freed this run 本次释放<b>{r['freed_gb']:.1f} GB</b></div>
<div class="stat">computer-backup age 备份距今<b>{e(r['backup_age'])}</b></div>
</div>
<div id="stale" class="pair bad" hidden style="border:1px solid var(--bad)"><p>This report is more than 8 days old: the weekly check did not run.</p><p lang="zh-Hans">本报告已超过 8 天：每周检查没有运行。</p></div>
<script>if (Date.now() - Date.parse("{e(r['generated_iso'])}") > 8 * 864e5) document.getElementById("stale").hidden = false;</script>
<h2>Alerts / 警报</h2>{alerts}
<h2>Automatic cleanup / 自动清理</h2><ul>{actions}</ul>
{f'<p class="bad">Failed 失败:</p><ul class="bad">{failures}</ul>' if failures else ''}
<h2>Folders that grew more than {r['growth_gb']:.0f} GB this week / 本周增长超过 {r['growth_gb']:.0f} GB 的文件夹</h2>
<div class="wrap"><table><tr><th>Folder 文件夹</th><th class=num>Growth 增长</th><th class=num>Size 大小</th></tr>{growth_rows}</table></div>
<h2>Caches and limits / 缓存与上限</h2>
<div class="wrap"><table><tr><th>Cache 缓存</th><th class=num>Size 大小</th><th>Limit 上限</th></tr>{cache_rows}</table></div>
<h2>Largest folders / 最大的文件夹</h2>
<div class="wrap"><table><tr><th>Folder 文件夹</th><th class=num>Size 大小</th></tr>{top_rows}</table></div>
<h2>Waiting for your decision / 等待你决定</h2>{pending}
</main></body></html>
"""


def write_atomic(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def main():
    with open(CONFIG_FILE) as f:
        cfg = json.load(f)
    now = datetime.now(timezone.utc)
    volume = cfg["data_volume"]
    free_before = shutil.disk_usage(volume).free

    actions, failures = cleanups(cfg)

    alerts = []
    try:
        cur = du_tree(HOME, cfg["growth_scan_depth"])
    except RuntimeError as e:
        cur = {}
        alerts.append((f"Folder scan failed, growth not checked: {e}", f"文件夹扫描失败，本周未检查增长：{e}"))
    try:
        with open(STATE_FILE) as f:
            prev = json.load(f)
    except FileNotFoundError:
        prev = None
    grown = growth(prev, cur, cfg["growth_alert_gb"] * KB_PER_GB, skip=(HOME,)) if prev is not None and cur else []

    for p in blocked_present(cfg["blocked_paths"]):
        alerts.append((f"Deleted folder came back: {p}", f"已删除的文件夹又出现了：{p}"))
    ok, ps_out = run(["ps", "-axo", "pid=,comm="], timeout=60)
    for pid, exe in orphan_processes(ps_out):
        alerts.append((f"Process {pid} runs from a deleted or trashed app: {exe}",
                       f"进程 {pid} 的程序已被删除或在废纸篓里，仍在运行：{exe}"))
    age = newest_backup_age_days(expand(cfg["backup_dir"]), now)
    if age is None or age > cfg["backup_max_age_days"]:
        shown = "none" if age is None else f"{age:.0f} days old"
        alerts.append((f"computer-backup: newest snapshot is {shown}.", f"computer-backup：最新快照{'不存在' if age is None else f'已有 {age:.0f} 天'}。"))
    for p, d, _ in grown:
        alerts.append((f"{short(p)} grew {gb(d)} this week.", f"{short(p)} 本周增长 {gb(d)}。"))
    for fail in failures:
        alerts.append((f"Cleanup failed: {fail}", f"清理失败：{fail}"))

    today = date.today().isoformat()
    pending = list(cfg["pending"]) + [r for r in cfg["reminders"] if today >= r["from"]]

    usage = shutil.disk_usage(volume)
    freed = max(0, usage.free - free_before)
    top = sorted(((p, kb) for p, kb in cur.items() if p != HOME), key=lambda x: -x[1])[:20]
    report = {
        "generated": datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z"),
        "generated_iso": now.isoformat(),
        "free_gb": usage.free / GB,
        "used_pct": 100 * (usage.total - usage.free) / usage.total,
        "freed_gb": freed / GB,
        "backup_age": "none 无" if age is None else f"{age:.1f} d 天",
        "alerts": alerts, "actions": actions, "failures": failures,
        "growth": grown, "growth_gb": cfg["growth_alert_gb"],
        "caches": [dict(c, kb=sum(du_kb(expand(p)) for p in c["paths"])) for c in cfg["caches"]],
        "top": top, "pending": pending,
    }
    write_atomic(REPORT_FILE, render_html(report))
    if cur:
        write_atomic(STATE_FILE, json.dumps(cur))

    lines = [f"Disk weekly check / 磁盘周检: free {report['free_gb']:.0f} GB, freed {report['freed_gb']:.1f} GB",
             f"可用 {report['free_gb']:.0f} GB，本次释放 {report['freed_gb']:.1f} GB"]
    lines += [f"! {en}\n  {zh}" for en, zh in alerts] or ["No alerts. 没有警报。"]
    send_telegram(load_env(), telegram_text(lines, "http://localhost:8091/"))
    log(f"event=done free_gb={report['free_gb']:.1f} freed_gb={report['freed_gb']:.1f} alerts={len(alerts)} failures={len(failures)}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"event=error error={e!r}")
        try:
            send_telegram(load_env(), f"Disk weekly check FAILED / 磁盘周检失败: {e!r}")
        except Exception as e2:
            log(f"event=telegram_error error={e2!r}")
        sys.exit(1)
