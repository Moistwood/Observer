# Observer

> 多 worker 站点变更检测与告警平台：定时抓取网页 / JSON / RSS，检测内容变化、保存快照历史，并通过邮件发送变化通知与失败告警。

**技术栈**：Python · FastAPI · Jinja2 · SQLAlchemy 2.0 · Alembic · PostgreSQL / SQLite · Docker Compose · Prometheus

**核心亮点**

- **多 worker 租约调度**：基于 PostgreSQL 行锁租约（`UPDATE ... RETURNING` + `FOR UPDATE SKIP LOCKED`）认领到期站点，支持水平扩展、崩溃租约回收与失败指数退避；本地 mock 压测 500 站点 / 8 线程单轮 6.6–7.3s，单站检查 P95 24ms。
- **可靠通知投递**：outbox 状态机（`pending → sending → sent / 退避重试 / dead`），原子认领、超时回收、汇总邮件与静默期；站点检查加行锁并修复多 worker 下 `Change.seq` 并发冲突。
- **抓取安全与性能**：重定向逐跳 SSRF 校验（默认禁止内网地址）、ETag / Last-Modified 条件请求（304 跳过解析与写库）、20MB 流式截断，降低无效计算与内存占用。
- **工程化与可观测性**：FastAPI + SQLAlchemy + Alembic 分层，Docker Compose 编排 PostgreSQL / migrate / web / worker；提供 Prometheus 指标、`/healthz` `/readyz`、登录失败限流与快照保留策略。
- **测试与压测**：25 项 pytest 测试全部通过、ruff 检查通过；同机对比 SQLite，PostgreSQL 吞吐提升约 2.4×（68.5 vs 28.6 sites/s）。

**目录**：[功能特性](#功能) · [本地运行](#本地运行windows) · [Docker 部署](#docker-部署) · [压测](#压测) · [测试](#测试)

项目从我自己先实现的早期「单文件 SQLite + pywebview 桌面 MVP」继续迭代为多实例后端服务，支持 Web 页面（单管理员 Session 登录，含 CSRF 防护）、站点与快照管理、变化 diff、统计页、命令行工具与旧库导入。

## 目录结构

```
observer/
  config.py        环境变量配置（.env）
  db.py            引擎 / 会话
  models.py        ORM 模型
  migrate.py       程序内执行 Alembic 迁移
  security.py      密码哈希、初始管理员
  metrics.py       轻量 Prometheus 指标（无第三方依赖）
  timeutil.py      时间戳与展示时区
  main.py          FastAPI 入口（lifespan：迁移、管理员、调度器；HTTP 指标中间件）
  worker.py        独立调度进程
  cli.py           命令行工具
  services/        抓取 fetcher / 比对 diff / 检查 monitor / 通知 notifications / 调度 scheduler / ETL / 统计
  web/             页面路由、登录、CSRF、模板渲染
  templates/       页面模板
migrations/        Alembic 迁移脚本
scripts/           import_sqlite.py（旧库导入）、backup.sh（备份）、benchmark.py（本地压测）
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
| `SNAPSHOT_RETENTION_PER_SITE` | 每个站点保留的快照条数，`0`（默认）表示全部保留；调小后 ETL 只能重算保留窗口内的变化 |
| `LOGIN_MAX_FAILURES` / `LOGIN_WINDOW_SECONDS` | 登录失败限流：同一（IP + 用户名）在窗口内失败达到上限后暂时锁定（默认 5 次 / 300 秒） |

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

### 可观测性与健壮性

- **指标**：`GET /metrics` 返回 Prometheus 文本格式。HTTP 中间件按路由模板（如 `/sites/{site_id}`，避免路径参数导致标签爆炸）统计请求数与耗时直方图；站点检查记录 `observer_checks_total{result}`（`changed` / `ok` / `failed` / `error`）与耗时；通知记录 `observer_notifications_total{result}`；抓取时查询数据库得到当前 pending / dead 通知数和到期站点数 gauge。指标只包含聚合计数，不含站点 URL，该端点默认不要求登录（若暴露公网请在反向代理限制）。
- **探针**：`/healthz` 存活探针（检查数据库连通性）；`/readyz` 就绪探针，数据库异常时返回 503。
- **抓取资源保护**：`fetcher._get` 使用 `stream=True` 分块读取，先检查 `Content-Length`，累计读取超过 20MB 立即抛出 `FetchError` 并关闭连接，不再先把完整响应读入内存；同时保留重定向逐跳 SSRF 校验和条件请求（ETag / Last-Modified → 304）。
- **登录限流**：失败记录写入 `login_attempts` 表（迁移 0003），多 worker 共享同一计数；成功登录会清除该（IP + 用户名）的失败记录。
- **快照保留**：默认保留全部快照；如需控制磁盘，可设置 `SNAPSHOT_RETENTION_PER_SITE=N`，每次产生新快照后只保留最近 N 条（注意 `etl` 重算历史变化依赖快照，调小后更早的变化记录会在重算时丢失）。

### 压测

`scripts/benchmark.py` 在本地启动一个可控 mock HTTP 服务（带 ETag、2KB 页面），通过真实 `runner.check_all` 链路跑三轮：首次抓取（全部 changed）、条件请求（全部 304）、内容变化（全部 changed），并输出耗时、吞吐、`Run.cost` 分位数与行数。

```bat
:: 临时 SQLite
.venv\Scripts\python.exe scripts\benchmark.py --sites 100 --workers 4

:: 指向已迁移的 PostgreSQL（示例）
.venv\Scripts\python.exe scripts\benchmark.py --sites 500 --workers 8 --batch-size 50 ^
  --database-url postgresql+psycopg://observer:密码@127.0.0.1:5432/observer
```

本机（Windows 11 + Python 3.12，PostgreSQL 16 容器，mock 服务同机；仅反映平台自身调度/抓取/写入开销，不代表公网延迟）实测：

| 场景 | 首次抓取 | 条件请求(304) | 内容变化 |
| --- | --- | --- | --- |
| 100 站点 / 4 线程 / 批次 20（PostgreSQL 16） | 1.46s（68.3 sites/s） | 1.23s（81.3 sites/s） | 1.33s（75.2 sites/s） |
| 500 站点 / 8 线程 / 批次 50（PostgreSQL 16） | 7.30s（68.5 sites/s） | 7.02s（71.2 sites/s） | 6.57s（76.0 sites/s） |

- 500 站点场景下单站检查耗时（`Run.cost`，含 HTTP 抓取与数据库写入前的处理）：avg 15.7ms，p50 15.0ms，p95 24.3ms，p99 29.1ms。
- 对比：同一台机器上 SQLite 跑 100 站点 / 4 线程，首次抓取 3.50s（28.6 sites/s），条件请求 3.13s（31.9 sites/s）——SQLite 写锁串行化是瓶颈，生产建议使用 PostgreSQL（与 docker-compose 一致）。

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
.venv\Scripts\python.exe -m ruff check .
```

当前共 25 个测试，覆盖登录/CSRF、增删改查、通知 outbox 重试与死信、站点租约认领与失败退避、流式抓取超限中断、快照保留、指标渲染与 `/metrics`、`/readyz`、登录限流。

## 备份

- SQLite：`bash scripts/backup.sh`（或手动复制 `data/observer.db`），备份在 `backups/`。
- PostgreSQL：`pg_dump "$DATABASE_URL" | gzip > backups/observer-$(date +%Y%m%d).sql.gz`。

## 安全提示

- 如果旧项目 `mail.conf` 里填过真实邮箱授权码：**请立即到邮箱后台更换授权码**，旧文件虽然已被 `.gitignore` 忽略，但可能已随历史提交或备份泄露。
- 生产环境请使用 HTTPS，并把 `SECRET_KEY` 换成随机值。
- 默认禁止抓取内网地址；仅在你完全信任运行环境时才考虑 `ALLOW_PRIVATE_URLS=true`。

## 早期 MVP 代码说明

早期 MVP 的单文件/桌面实现（`app.py`、`web.py`、`db.py` 等，均由我自己实现）已从仓库移除，需要参考时可查看提交 `aff1df3` 及之前的 git 历史。新后端不依赖旧代码；旧版 SQLite 数据通过上面的 `scripts/import_sqlite.py` 导入。
