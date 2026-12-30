# 本地开发

[English](development.md) · 简体中文 · [生产部署](deploy.zh-CN.md)

## 从空数据库启动

在仓库根目录创建 Python 3.11 虚拟环境，安装锁定的运行和测试依赖。

```sh
python3.11 -m venv .venv
. .venv/bin/activate
python -m pip install -r tests/requirements.lock -c requirements.lock
python -m pip check
```

在当前终端配置一次性 SQLite 开发参数。复用数据库时保留相同的 `SERVICE_ID` 和 `AUTH_SECRET`。app 后端要使用对应的服务密钥。

```sh
export DATABASE_URL=sqlite:///account_service.db
export SERVICE_ID="$(python -c 'from uuid import uuid4; print(uuid4())')"
export AUTH_SECRET="$(python -c 'from secrets import token_urlsafe; print(token_urlsafe(32))')"
export STOCK_MANAGER_SERVICE_KEYS="$(python -c 'from secrets import token_urlsafe; print(token_urlsafe(32))')"
export EMAIL_DELIVERY=disabled
python -m alembic upgrade head
python -m uvicorn account_service.api.main:create_app --factory --host 127.0.0.1 --port 8002 --workers 1
```

在另一个终端检查 API 和数据库。

```sh
curl --fail --silent --show-error http://localhost:8002/health
```

## 配置

API 优先读取环境变量，未设置时读取仓库根目录的 `.env`。完整列表见 [.env.example](../.env.example)。

- 显式设置 `DATABASE_URL`。本地 MySQL 8.4 开发实例使用 `mysql+pymysql` URL 和 3309 端口。连接使用 UTC 和 `READ COMMITTED`。SQLite 强制检查外键。
- 为 `SERVICE_ID` 设置 UUID，为 `AUTH_SECRET` 设置至少 32 个 UTF-8 字节。`AUTH_CLIENT_ITERATIONS` 默认是 600000。请在注册第一个账号前定好这个值。之后调高时，已有账号仍使用原来的迭代次数，取盐值接口返回的次数会暴露哪些邮箱已注册。
- 用 `*_SERVICE_KEYS` 至少启用一个 app。对每个接收账号变化通知的 app，同时设置 `*_NOTIFY_URL` 基础地址和 `*_NOTIFY_KEY`。认证、服务和通知密钥必须互不相同。
- 将 `EMAIL_DELIVERY` 设为 `smtp`、`log` 或 `disabled`。`smtp` 模式需要发件人和 SMTP 配置。需要认证的 SMTP 应保持 STARTTLS 开启，使用 465 端口的隐式 TLS 时除外。`log` 会记录验证码，只用于本机开发。`disabled` 模式允许不验证邮箱直接注册，忘记密码时使用管理命令重设。
- 仅在可信代理会覆盖该请求头时设置 `TRUSTED_PROXY_IP_HEADER`。设置 `API_DOCS_ENABLED=true` 可启用接口文档页面。
- 限流状态保存在内存中，API 只用一个工作进程。启动 API 前执行 Alembic 迁移。Docker 镜像也使用 8002 端口。

## 运行测试

```sh
python -m ruff check .
python -m pytest -q --cov --cov-report=term-missing
python -m openapi_spec_validator docs/api/account-service.yaml docs/api/app-integration.yaml
```

测试默认使用 SQLite。测试 MySQL 时，启动一个一次性 MySQL 8.4 实例，随机选择 3307–3309 以外的本机端口。将 `TEST_DATABASE_URL` 设为该连接 URL，数据库名须以 `_test` 结尾。测试会创建及删除自己的表，遇到已有账号服务数据的库会拒绝运行。

```sh
python -m pytest -q
```

## 新增迁移

修改模型，先把一次性数据库迁移到当前版本，再生成迁移并检查生成的操作。在仓库根目录验证升级、回退和再次升级。

```sh
python -m alembic upgrade head
python -m alembic revision --autogenerate -m "Describe schema change"
python -m alembic upgrade head
python -m alembic check
python -m alembic downgrade -1
python -m alembic upgrade head
```

## 更新锁文件

修改 `pyproject.toml` 后，用 `uv` 重新生成两份锁文件，并按前文重新安装依赖。

```sh
uv pip compile pyproject.toml --universal --python-version 3.11 --no-annotate --no-header -o requirements.lock
uv pip compile pyproject.toml --extra dev --universal --python-version 3.11 --no-annotate --no-header -c requirements.lock -o tests/requirements.lock
```

## 管理命令

使用与账号服务相同的 `DATABASE_URL`，并确保数据库已迁移到当前版本。两次密码输入都需要终端，且输入时不回显。管理员重设密码后，app 后端会在下一次状态轮询时发现变化。

```sh
python -m account_service.admin reset-password --email user@example.test
```

恢复备份后，在启动 API 前先预览更新，再执行。如果有已知注销的账号，在两条命令中都加上 `--deleted-ids deleted-ids.txt`，文件中每行填一个 UUID。

```sh
python -m account_service.admin after-restore
python -m account_service.admin after-restore --apply
```

## 更换服务密钥

1. 在该 app 的 `*_SERVICE_KEYS` 中填写当前密钥和新密钥，用逗号分隔，然后重启账号服务。
2. 将 app 后端切换到新密钥，确认需要认证的调用成功。
3. 从账号服务中移除旧密钥，然后重启账号服务。
