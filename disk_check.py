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
    """Size in KB, or None when macOS privacy rules block reading part of it."""
    if not os.path.exists(path):
        return 0
    ok, out = run(["du", "-sk", "-x", path])
    if "Operation not permitted" in out:
        return None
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
            kb = du_kb(full) or 0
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
    if (du_kb(npm_cache) or 0) > cfg["npm_clean_above_gb"] * KB_PER_GB:
        ok, out = run(["npm", "cache", "clean", "--force"])
        (actions if ok else failures).append("npm cache clean" + ("" if ok else f": {out}"))

    if (du_kb(expand("~/Library/Caches/pip")) or 0) > cfg["pip_clean_above_gb"] * KB_PER_GB:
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
    return "can't read 无法读取" if kb is None else f"{kb / KB_PER_GB:.1f} GB"


RED, YELLOW, GREEN = "red", "yellow", "green"
BADGE = {RED: ("Act now", "立即处理"), YELLOW: ("Decide or watch", "待决定或关注"), GREEN: ("OK", "正常")}


def free_level(free_gb, alert_gb, warn_gb):
    return RED if free_gb < alert_gb else YELLOW if free_gb < warn_gb else GREEN


def backup_level(age_days, max_age_days):
    if age_days is None or age_days > max_age_days:
        return RED
    return YELLOW if age_days > max_age_days - 1 else GREEN


def cache_level(kb, warn_gb):
    if kb is None:
        return YELLOW
    return RED if kb > warn_gb * KB_PER_GB else GREEN


def growth_level(delta_kb):
    return RED if delta_kb > 5 * KB_PER_GB else YELLOW


def render_html(r):
    e = html.escape
    palette = ["--pair-a", "--pair-b", "--pair-c"]

    def badge(level):
        en, zh = BADGE[level]
        return f'<span class="badge {level}">{en} {zh}</span>'

    def pair(i, en, zh, level=None):
        lv = f" lv-{level}" if level else ""
        b = badge(level) if level else ""
        return (f'<div class="pair{lv}" style="background:var({palette[i % 3]})">'
                f'<p>{b}{e(en)}</p><p lang="zh-Hans">{e(zh)}</p></div>')

    def cell(en, zh):
        return f"{e(en)}<br><span lang=\"zh-Hans\">{e(zh)}</span>"

    focus = []
    for en, zh in r["alerts"]:
        focus.append((RED, en, zh))
    if r["free_level"] != GREEN:
        focus.append((r["free_level"], f"Only {r['free_gb']:.0f} GB free.", f"只剩 {r['free_gb']:.0f} GB 可用空间。"))
    for c in r["caches"]:
        if c["kb"] is None:
            focus.append((YELLOW, f"{c['name']}: this job is not allowed to read its size (macOS privacy). {c['limit_en']}",
                          f"{c['name']}：本任务没有权限读取大小（macOS 隐私限制）。{c['limit_zh']}"))
        elif c["level"] == RED:
            focus.append((RED, f"{c['name']} is {gb(c['kb'])}, over its {c['warn_gb']} GB mark. {c['limit_en']}",
                          f"{c['name']} 为 {gb(c['kb'])}，超过 {c['warn_gb']} GB 警戒线。{c['limit_zh']}"))
    for p in r["pending"]:
        focus.append((YELLOW, p["en"], p["zh"]))
    focus.sort(key=lambda f: f[0] != RED)
    n_red = sum(1 for f in focus if f[0] == RED)
    n_yellow = len(focus) - n_red
    focus_html = "".join(pair(i, en, zh, lv) for i, (lv, en, zh) in enumerate(focus)) or pair(0, "Nothing needs attention.", "没有需要处理的事项。", GREEN)

    alerts = "".join(pair(i, a[0], a[1], RED) for i, a in enumerate(r["alerts"])) or pair(0, "No alerts.", "没有警报。", GREEN)
    actions = "".join(f"<li>{e(a)}</li>" for a in r["actions"]) or "<li>Nothing to clean. 无需清理。</li>"
    failures = "".join(f"<li>{e(a)}</li>" for a in r["failures"])
    growth_rows = "".join(
        f'<tr class="lv-{growth_level(d)}"><td>{badge(growth_level(d))}</td><td>{e(short(p))}</td>'
        f"<td class=num>+{gb(d)}</td><td class=num>{gb(kb)}</td></tr>"
        for p, d, kb in r["growth"]) or '<tr class="lv-green"><td>' + badge(GREEN) + "</td><td colspan=3>None. 无。</td></tr>"
    order = {RED: 0, YELLOW: 1, GREEN: 2}
    caches = sorted(r["caches"], key=lambda c: (order[c["level"]], -(c["kb"] or 0)))
    cache_rows = "".join(
        f'<tr class="lv-{c["level"]}"><td>{badge(c["level"])}</td><td>{e(c["name"])}</td><td class=num>{gb(c["kb"])}</td>'
        f'<td class=num>{c["warn_gb"]} GB</td><td>{cell(c["limit_en"], c["limit_zh"])}</td></tr>'
        for c in caches)
    top_rows = "".join(
        f"<tr><td>{e(short(p))}</td><td class=num>{gb(kb)}</td></tr>" for p, kb in r["top"])
    fixed_ips = r.get("fixed_ips") or []
    fixed_ip_section = ""
    if fixed_ips:
        ip_rows = "".join(
            f"<tr><td class=mono>{e(d['ip'])}</td><td>{cell(d['device_en'], d['device_zh'])}</td>"
            f"<td class=mono>{e(d.get('mac', '—'))}</td><td>{cell(d['purpose_en'], d['purpose_zh'])}</td></tr>"
            for d in fixed_ips)
        fixed_ip_section = (
            "\n<h2>Home network fixed IPs / 家庭网络固定 IP</h2>\n"
            '<div class="wrap"><table><tr><th>IP</th><th>Device 设备</th><th>MAC</th><th>Purpose 用途</th></tr>'
            f"{ip_rows}</table></div>"
        )

    def stat(label, value, level):
        return f'<div class="stat lv-{level}">{label}<b>{value}</b>{badge(level)}</div>'

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="3600">
<title>Home Ops Dashboard</title>
<style>
:root {{ --bg:#f7f7f5; --fg:#1d1d1f; --muted:#6e6e73; --card:#fff; --line:#e3e3e0;
  --pair-a:#eef4fb; --pair-b:#f3f0fa; --pair-c:#eef7f0;
  --red:#c62828; --red-bg:#fdecea; --yellow:#a15c00; --yellow-bg:#fff4dc; --green:#2e7d32; --green-bg:#e8f5e9; }}
@media (prefers-color-scheme: dark) {{ :root:not([data-theme="light"]) {{ --bg:#161617; --fg:#f2f2f2; --muted:#a1a1a6;
  --card:#1f1f21; --line:#333; --pair-a:#1c2633; --pair-b:#241f30; --pair-c:#1c2a20;
  --red:#ff7b72; --red-bg:#3a1d1d; --yellow:#f2b84b; --yellow-bg:#3a2e14; --green:#6fcf7a; --green-bg:#1b3320; }} }}
:root[data-theme="dark"] {{ --bg:#161617; --fg:#f2f2f2; --muted:#a1a1a6; --card:#1f1f21; --line:#333;
  --pair-a:#1c2633; --pair-b:#241f30; --pair-c:#1c2a20;
  --red:#ff7b72; --red-bg:#3a1d1d; --yellow:#f2b84b; --yellow-bg:#3a2e14; --green:#6fcf7a; --green-bg:#1b3320; }}
body {{ margin:0; background:var(--bg); color:var(--fg); font:15px/1.5 -apple-system, "Hiragino Sans GB", sans-serif; }}
main {{ max-width:1040px; margin:0 auto; padding:24px 16px 48px; }}
h1 {{ font-size:24px; margin:0 0 4px; }} h2 {{ font-size:18px; margin:28px 0 8px; }}
.meta {{ color:var(--muted); }}
.stats {{ display:flex; gap:12px; flex-wrap:wrap; margin:16px 0; }}
.stat {{ background:var(--card); border:1px solid var(--line); border-radius:10px; padding:12px 16px; min-width:150px; }}
.stat b {{ display:block; font-size:22px; }}
.pair {{ border-radius:8px; padding:8px 12px; margin:6px 0; }} .pair p {{ margin:2px 0; }}
.lv-red {{ border-left:5px solid var(--red); }} .lv-yellow {{ border-left:5px solid var(--yellow); }} .lv-green {{ border-left:5px solid var(--green); }}
.badge {{ display:inline-block; font-size:12px; font-weight:600; border-radius:999px; padding:1px 8px; margin-right:8px; white-space:nowrap; }}
.badge.red {{ color:var(--red); background:var(--red-bg); }} .badge.yellow {{ color:var(--yellow); background:var(--yellow-bg); }}
.badge.green {{ color:var(--green); background:var(--green-bg); }}
.stat .badge {{ margin-top:4px; }}
.bad {{ color:var(--red); }}
.legend {{ display:flex; gap:8px; flex-wrap:wrap; margin:8px 0 0; }}
.wrap {{ overflow-x:auto; }}
table {{ width:100%; border-collapse:collapse; background:var(--card); border:1px solid var(--line); border-radius:10px; }}
td, th {{ text-align:left; padding:8px 10px; border-bottom:1px solid var(--line); vertical-align:top; }}
th {{ font-size:13px; color:var(--muted); }} .num {{ text-align:right; white-space:nowrap; font-variant-numeric:tabular-nums; }}
.mono {{ font-family:ui-monospace, SFMono-Regular, Menlo, monospace; white-space:nowrap; }}
</style></head><body><main>
<h1>Home Ops Dashboard / 家庭运维看板</h1>
<p class="meta">Last run 上次运行: {e(r['generated'])} · Next run 下次运行: Sunday 21:00 PT 周日 21:00 · The page reloads every hour. 页面每小时自动刷新。</p>
<div class="legend">{badge(RED)}{badge(YELLOW)}{badge(GREEN)}</div>
<div id="stale" class="pair lv-red" hidden style="background:var(--red-bg)"><p>{badge(RED)}This report is more than 8 days old: the weekly check did not run.</p><p lang="zh-Hans">本报告已超过 8 天：每周检查没有运行。</p></div>
<script>if (Date.now() - Date.parse("{e(r['generated_iso'])}") > 8 * 864e5) document.getElementById("stale").hidden = false;</script>
<div class="stats">
{stat("Free 可用", f"{r['free_gb']:.0f} GB", r['free_level'])}
{stat("Used 已用", f"{r['used_pct']:.0f}%", r['free_level'])}
{stat("Freed this run 本次释放", f"{r['freed_gb']:.1f} GB", GREEN)}
{stat("computer-backup age 备份距今", e(r['backup_age']), r['backup_level'])}
</div>
<h2>Where to focus / 重点关注 <span class="badge red">{n_red}</span><span class="badge yellow">{n_yellow}</span></h2>{focus_html}
<h2>Alerts / 警报</h2>{alerts}
<h2>Automatic cleanup / 自动清理</h2><ul>{actions}</ul>
{f'<p class="bad">Failed 失败:</p><ul class="bad">{failures}</ul>' if failures else ''}
<h2>Folders that grew more than {r['growth_gb']:.0f} GB this week / 本周增长超过 {r['growth_gb']:.0f} GB 的文件夹</h2>
<div class="wrap"><table><tr><th>Status 状态</th><th>Folder 文件夹</th><th class=num>Growth 增长</th><th class=num>Size 大小</th></tr>{growth_rows}</table></div>
<h2>Caches and limits / 缓存与上限</h2>
<div class="wrap"><table><tr><th>Status 状态</th><th>Cache 缓存</th><th class=num>Size 大小</th><th class=num>Warn at 警戒线</th><th>Limit 上限</th></tr>{cache_rows}</table></div>
<h2>Largest folders / 最大的文件夹</h2>
<div class="wrap"><table><tr><th>Folder 文件夹</th><th class=num>Size 大小</th></tr>{top_rows}</table></div>{fixed_ip_section}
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
    caches = []
    for c in cfg["caches"]:
        sizes = [du_kb(expand(p)) for p in c["paths"]]
        kb = None if None in sizes else sum(sizes)
        caches.append(dict(c, kb=kb, level=cache_level(kb, c["warn_gb"])))
    report = {
        "free_level": free_level(usage.free / GB, cfg["free_alert_gb"], cfg["free_warn_gb"]),
        "backup_level": backup_level(age, cfg["backup_max_age_days"]),
        "generated": datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z"),
        "generated_iso": now.isoformat(),
        "free_gb": usage.free / GB,
        "used_pct": 100 * (usage.total - usage.free) / usage.total,
        "freed_gb": freed / GB,
        "backup_age": "none 无" if age is None else f"{age:.1f} d 天",
        "alerts": alerts, "actions": actions, "failures": failures,
        "growth": grown, "growth_gb": cfg["growth_alert_gb"],
        "caches": caches,
        "top": top, "pending": pending,
        "fixed_ips": cfg.get("fixed_ips", []),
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
