# Design

## Process watchdog

`watchdog.py` runs every 5 minutes (launchd `com.gydd.computer-process-watchdog`). It flags single processes or process groups that use too much memory or CPU for too long, and sends NEW, STILL ONGOING and RESOLVED Telegram alerts. Thresholds are in `config.json`; alert state is in `state.json`.

`watchdog.py` 每 5 分钟运行一次（launchd `com.gydd.computer-process-watchdog`）。它找出长时间占用过多内存或 CPU 的单个进程或进程组，并发送 NEW、STILL ONGOING 和 RESOLVED 三种 Telegram 警报。阈值在 `config.json` 中，警报状态在 `state.json` 中。

## Weekly disk check

`disk_check.py` runs every Sunday at 21:00 local time (launchd `com.gydd.disk-weekly-check`; a run missed during sleep starts on wake). Each run does the following, in order.

`disk_check.py` 每周日本地时间 21:00 运行（launchd `com.gydd.disk-weekly-check`；睡眠期间错过的运行会在唤醒后执行）。每次运行按顺序做以下事情。

1. Approved automatic cleanups of regenerable data: Docker build cache older than 7 days and unused images older than 30 days (skipped when Docker is not running); `npm cache clean --force` when `~/.npm/_cacache` is over 5 GB; `pip cache purge` when the pip cache is over 2 GB; in the Playwright and Puppeteer browser caches, only the newest 2 versions of each browser are kept.
   已批准的自动清理，只针对可重新生成的数据：7 天以上的 Docker 构建缓存和 30 天以上的未用镜像（Docker 未运行时跳过）；`~/.npm/_cacache` 超过 5 GB 时运行 `npm cache clean --force`；pip 缓存超过 2 GB 时运行 `pip cache purge`；Playwright 和 Puppeteer 的浏览器缓存中，每种浏览器只保留最新 2 个版本。
2. Measures the home folder two levels deep with `du` and compares it with last week's sizes (`state/disk_sizes.json`). Any folder that grew more than 1 GB is an alert.
   用 `du` 测量主目录往下两层，并与上周的大小（`state/disk_sizes.json`）比较。任何增长超过 1 GB 的文件夹都会报警。
3. Alerts when a path on the blocklist exists again (for example the data folder of an app that was removed), when a running process's executable is in the Trash or no longer exists, when the newest `computer-backup` snapshot is missing or older than 4 days, and when a cleanup fails.
   在以下情况报警：禁止名单上的路径重新出现（例如已删除 app 的数据文件夹）；正在运行的进程的程序文件在废纸篓里或已不存在；`computer-backup` 的最新快照缺失或超过 4 天；某项清理失败。
4. Writes `disk-report/index.html` ("Home Ops Dashboard / 家庭运维看板"): free space, alerts, cleanup actions, growth, cache sizes with their limits, largest folders, the decisions still waiting for the owner, and an optional home-network fixed IP table when configured. Sends a short Telegram summary through the computer resource bot (`PROCESS_WATCHDOG_TELEGRAM_BOT_TOKEN` in `.env`, chat id from `~/.config/kma/telegram.env`).
   写出 `disk-report/index.html`（“Home Ops Dashboard / 家庭运维看板”）：可用空间、警报、清理操作、增长情况、各缓存的大小与上限、最大的文件夹、仍在等待所有者决定的事项，以及可选的家庭网络固定 IP 清单（在配置中提供时渲染）。再通过 computer resource bot 发送一条简短的 Telegram 摘要（`.env` 中的 `PROCESS_WATCHDOG_TELEGRAM_BOT_TOKEN`，chat id 来自 `~/.config/kma/telegram.env`）。

If the folder scan fails or times out, the run raises an alert and keeps last week's sizes. The Telegram text is capped below Telegram's 4096-character limit. The page shows a red banner when the report is more than 8 days old, which catches a week the Mac was off at run time. Any unexpected error is logged to `logs/disk_check.log` and sent to Telegram, and the run exits non-zero.

如果文件夹扫描失败或超时，本次运行会报警并保留上周的大小数据。Telegram 文本长度控制在 Telegram 的 4096 字符上限以内。报告超过 8 天时页面会显示红色横幅，以发现运行时间点 Mac 处于关机状态的那一周。任何意外错误都会记录到 `logs/disk_check.log` 并发送到 Telegram，运行以非零状态退出。

Thresholds, the cache list with limit notes, pending decisions, dated reminders and optional `fixed_ips` entries (home-network IP/MAC inventory) are in `disk_check_config.json`. That file, `state/` and `disk-report/` hold personal paths and LAN details, so they are git-ignored because this repository is public.

阈值、带上限说明的缓存列表、待决定事项、定时提醒以及可选的 `fixed_ips` 条目（家庭网络 IP/MAC 清单）都在 `disk_check_config.json` 中。该文件、`state/` 和 `disk-report/` 包含个人路径和局域网信息，因为本仓库是公开的，所以都被 git 忽略。

Cost: no paid services. Each run takes about 3 to 5 minutes, mostly `du`, and grows linearly with the number of files in the home folder. Only last week's sizes are kept, so nothing is recomputed from history.

成本：不使用任何付费服务。每次运行约 3 到 5 分钟，主要花在 `du` 上，耗时随主目录文件数量线性增长。只保留上周的大小数据，不会从历史数据重新计算。

## Report page

Every item is color coded: red "Act now" (alerts, free space under 50 GB, a backup older than 4 days, a cache over its `warn_gb` mark, growth over 5 GB), yellow "Decide or watch" (pending decisions, free space under 100 GB, growth of 1 to 5 GB, a cache whose size the job may not read), and green "OK". A "Where to focus" list at the top collects the red items first, then the yellow ones. launchd jobs do not have the Terminal's privacy permissions, so folders such as other apps' containers can be unreadable; their size shows as "can't read" instead of a false 0 GB, and the week-over-week growth scan undercounts them the same way every week.

每一项都有颜色：红色“立即处理”（警报、可用空间低于 50 GB、备份超过 4 天、缓存超过其 `warn_gb` 警戒线、增长超过 5 GB），黄色“待决定或关注”（待决定事项、可用空间低于 100 GB、增长 1 到 5 GB、本任务无权读取大小的缓存），绿色“正常”。页面顶部的“重点关注”列表先列红色项，再列黄色项。launchd 任务没有终端的隐私权限，所以其他 app 的容器等文件夹可能无法读取；它们的大小显示为“无法读取”，而不是错误的 0 GB，每周增长扫描对它们的少算也每周一致。

launchd `com.gydd.disk-report-server` keeps `python3 -m http.server` running on `127.0.0.1:8091`, serving only `disk-report/`. The page is at `http://localhost:8091/` and is reachable only from this Mac. It reloads itself every hour, so an open tab shows the new report after Sunday's run.

launchd `com.gydd.disk-report-server` 让 `python3 -m http.server` 一直运行在 `127.0.0.1:8091`，只提供 `disk-report/` 目录。页面地址是 `http://localhost:8091/`，只能从这台 Mac 访问。页面每小时自动刷新，所以一直开着的标签页在周日运行后会显示新报告。

## Install

```
cp com.gydd.disk-weekly-check.plist com.gydd.disk-report-server.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.gydd.disk-weekly-check.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.gydd.disk-report-server.plist
```

Tests: `python3 -m unittest test_disk_check test_watchdog`.

测试：`python3 -m unittest test_disk_check test_watchdog`。
