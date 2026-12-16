# Observer

站点变更检测工具：定时抓取网页 / JSON 接口 / RSS，比较内容变化，保存快照历史，并通过邮件通知。

当前版本已从「单文件 SQLite + pywebview 桌面窗口」升级为传统后端项目：

- Web：FastAPI + Jinja2 服务端渲染 + Session 登录（单管理员）
- 存储：SQLAlchemy + Alembic 迁移，默认 SQLite，生产可切 PostgreSQL
- 调度：数据库租约认领到期站点（`UPDATE ... RETURNING`，PostgreSQL 下结合 `FOR UPDATE SKIP LOCKED`），多 worker 可水平扩展，崩溃后租约过期自动回收；抓取失败按指数退避
- 通知：发件箱状态机 + 汇总邮件（静默期、失败告警、恢复通知；失败退避重试、超过上限进入死信）
- 部署：Docker Compose（PostgreSQL + migrate + web + worker）

## 目录结构

```
observer/
  config.py        环境变量配置（.env）
  db.py            引擎 / 会话
  models.py        ORM 模型
  migrate.py       程序内执行 Alembic 迁移
  security.py      密码哈希、初始管理员
  timeutil.py      时间戳与展示时区
  main.py          FastAPI 入口（lifespan：迁移、管理员、调度器）
  worker.py        独立调度进程
  cli.py           命令行工具
  services/        抓取 fetcher / 比对 diff / 检查 monitor / 通知 notifications / 调度 scheduler / ETL / 统计
  web/             页面路由、登录、CSRF、模板渲染
  templates/       页面模板
migrations/        Alembic 迁移脚本
scripts/           import_sqlite.py（旧库导入）、backup.sh（备份）
tests/             pytest 测试
deploy/            nginx / Caddy 反向代理示例
run.py             本地启动入口
```

## 本地运行（Windows）

1. 准备虚拟环境（已有 `.venv` 可跳过）：

   ```bat
   py -3.12 -m venv .venv
   .venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

2. 复制配置：

   ```bat
   copy env.example .env
   ```

   编辑 `.env`，至少修改 `ADMIN_PASSWORD`、`SECRET_KEY`，按需填 SMTP 发信配置。

3. 启动：

   ```bat
   .venv\Scripts\python.exe run.py
   ```

   或双击 `启动.bat`（没有 `.env` 时会先生成一份并提示编辑）。

4. 打开 <http://127.0.0.1:8001>，用 `.env` 中的管理员账号登录。

> 默认端口是 8001：8000 端口经常被 Docker Desktop / WSL 占用。要换端口，改 `.env` 里的 `PORT`（或启动前设置环境变量 `PORT`）。

> 未设置 `ADMIN_PASSWORD` 时，首次启动会随机生成密码并打印在日志里。

## 配置说明

所有配置来自环境变量或项目根目录 `.env`，示例见 `env.example`，常用项：

| 变量 | 说明 |
| --- | --- |
| `DATABASE_URL` | 默认 `sqlite:///./data/observer.db`；PostgreSQL 示例 `postgresql+psycopg://observer:密码@db:5432/observer` |
| `SECRET_KEY` | Session 签名密钥，生产必须改成随机长字符串 |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | 首次启动创建的管理员 |
| `SMTP_HOST/PORT/SECURITY` | 默认 `smtp.qq.com` / `465` / `ssl`，也支持 `starttls`、`none` |
| `SMTP_SENDER` / `SMTP_AUTH_CODE` / `SMTP_RECEIVER` | 发件人邮箱、授权码（不是登录密码）、收件邮箱 |
| `SCHEDULER_ENABLED` | 当前进程是否运行定时调度（web 单进程部署时可 true；docker-compose 中由 worker 负责） |
| `FAIL_ALERT_THRESHOLD` | 连续失败多少次发一次失败告警（默认 3） |
| `DEFAULT_INTERVAL_MIN` | 新站点默认检查间隔（分钟） |
| `WORKER_ID` | worker 标识，留空自动生成；多实例时建议显式设置 |
| `SITE_LEASE_SECONDS` | 站点认领租约时长（秒，默认 300），worker 崩溃后过期可重新认领 |
| `CHECK_BATCH_SIZE` | 每轮 tick 一次认领的站点数上限（默认 20） |
| `FAILURE_BACKOFF_MAX_MIN` | 抓取失败退避上限（分钟，默认 360） |
| `NOTIFY_MAX_ATTEMPTS` / `NOTIFY_RETRY_BASE_SECONDS` / `NOTIFY_RETRY_MAX_SECONDS` | 通知最大尝试次数、退避基数与上限（默认 5 次 / 60 秒 / 3600 秒） |
| `NOTIFY_CLAIM_SECONDS` | 通知认领超时（秒，默认 300），worker 崩溃后遗留的 sending 可被回收 |
| `ALLOW_PRIVATE_URLS` | 是否允许抓内网/本机地址，默认 `false` |
| `DISPLAY_TZ` | 页面展示时区，默认 `Asia/Shanghai`（数据库统一存 UTC） |
| `SESSION_HTTPS_ONLY` | 站点启用 HTTPS 后设为 `true` |

旧版 `mail.conf` 不再读取；`.gitignore` 已忽略 `.env` 与 `mail.conf`。

## 功能

- 添加站点：URL 必填；可选 CSS 选择器、JSON 字段名、静默期（分钟）、检查间隔（分钟）。
- 首页：每个站点的最近变化摘要、上次抓取结果、连续失败次数；支持「立即检查全部」。
- 站点详情：快照时间线（字符数增减、行数、新增/删除行数、diff）、最近抓取记录。
- 统计：最近 N 天汇总、失败次数 Top、内容长度分布。
- 设置：只读展示当前配置与 SMTP 是否就绪、发送测试邮件、修改管理员密码。
- 通知：站点变化、连续失败告警、恢复通知；变化通知受站点静默期约束。通知走 outbox 状态机，发送失败按指数退避重试，超过 `NOTIFY_MAX_ATTEMPTS` 标记为 `dead`。

### 调度与通知可靠性

- **站点租约**：worker 用一条 `UPDATE ... RETURNING` 原子认领到期站点并写入 `leased_by` / `leased_until`；PostgreSQL 内层子查询带 `FOR UPDATE SKIP LOCKED`，多个 worker 不会认领同一站点也不会互相阻塞。检查结束后释放租约并更新 `next_check_at`；失败时 `next_check_at = now + interval * 2^(fail_streak-1)`（封顶 `FAILURE_BACKOFF_MAX_MIN`）。手动单站检查同样需要先拿到租约。
- **变更并发安全**：检查前对站点行加 `FOR UPDATE` 行锁并刷新站点状态，避免并发检查同一站点时 `Change.seq = max + 1` 撞主键。
- **通知发件箱**：`pending → sending → sent | pending（退避重试）| dead`，也可被标记为 `skipped`（静默期内或站点已删除）。认领通知时原子更新为 `sending` 并递增 `attempts`；若 worker 崩溃，`claimed_at` 超过 `NOTIFY_CLAIM_SECONDS` 的记录会被重新认领。

## 旧版数据迁移

旧版数据保存在 `~/.sitewatch.db`（单文件 SQLite）。新项目启动时会创建新库，导入脚本：

```bat
.venv\Scripts\python.exe scripts\import_sqlite.py --source %USERPROFILE%\.sitewatch.db
```

- 目标库必须为空（没有站点），否则拒绝导入；可通过 `--database-url` 指定临时目标库验证。
- 站点名、快照、抓取记录、通知状态、每日汇总会一并迁移，旧库本地时间按 `DISPLAY_TZ` 转为 UTC 存储。
- 旧库中 `ok=1 且 notified=0` 的记录会作为待发变化通知导入。
- 导入后会自动重算 `changes` 与最近 90 天的 `daily_stats`。

## Docker 部署

```bash
cp env.example .env
# 编辑 .env：SECRET_KEY、ADMIN_PASSWORD、SMTP 配置
# 可选：在 shell 或 .env 中设置 POSTGRES_PASSWORD（compose 会用同名变量）
docker compose up -d --build
docker compose ps
```

- `db`：PostgreSQL 16，数据在 `pgdata` 卷。
- `migrate`：一次性执行 `alembic upgrade head`，web/worker 等它成功后启动。
- `web`：FastAPI，监听宿主机 `127.0.0.1:8001`（容器内 8000，供宿主机反向代理）。
- `worker`：定时抓取与发信进程。

反向代理：参考 `deploy/nginx.conf.example` 或 `deploy/Caddyfile.example`。启用 HTTPS 后把 `SESSION_HTTPS_ONLY` 设为 `true`。

## 命令行

```bat
.venv\Scripts\python.exe -m observer.cli list
.venv\Scripts\python.exe -m observer.cli add "站点名" "https://example.com" --selector "ul.news li" --quiet-min 0 --interval-min 30
.venv\Scripts\python.exe -m observer.cli check            :: 检查到期的站点
.venv\Scripts\python.exe -m observer.cli check --notify   :: 检查并发送通知
.venv\Scripts\python.exe -m observer.cli check --all      :: 忽略间隔全部检查
.venv\Scripts\python.exe -m observer.cli history "站点名"
.venv\Scripts\python.exe -m observer.cli preview "站点名"
.venv\Scripts\python.exe -m observer.cli delete "站点名"
.venv\Scripts\python.exe -m observer.cli etl
```

## 测试

```bat
.venv\Scripts\python.exe -m pytest -q
```

## 备份

- SQLite：`bash scripts/backup.sh`（或手动复制 `data/observer.db`），备份在 `backups/`。
- PostgreSQL：`pg_dump "$DATABASE_URL" | gzip > backups/observer-$(date +%Y%m%d).sql.gz`。

## 安全提示

- 如果旧项目 `mail.conf` 里填过真实邮箱授权码：**请立即到邮箱后台更换授权码**，旧文件虽然已被 `.gitignore` 忽略，但可能已随历史提交或备份泄露。
- 生产环境请使用 HTTPS，并把 `SECRET_KEY` 换成随机值。
- 默认禁止抓取内网地址；仅在你完全信任运行环境时才考虑 `ALLOW_PRIVATE_URLS=true`。

## 旧版代码说明

旧版单文件/桌面实现（`app.py`、`web.py`、`db.py` 等）已从仓库移除，需要参考时可查看提交 `aff1df3` 及之前的 git 历史。新后端不依赖旧代码；旧版 SQLite 数据通过上面的 `scripts/import_sqlite.py` 导入。
