# 部署账号服务

[English](deploy.md) · [本地开发](development.zh-CN.md)

## 选择 HTTPS 入口

在服务器上安装 Docker Engine、Compose v2 或更新版本、Git、Python 3、OpenSSL
和 curl。设置 Docker 开机启动，并给部署操作员访问本机 Docker 套接字的权限。
Ubuntu 可用 `free -m` 查看剩余内存。把评审过的源码版本放到服务器上，从仓库根目录
运行以下命令。

每个应用有自己的 Compose 项目、数据卷和网络。可以同机运行，也可以分别部署。
账号服务使用各 app 的公开 HTTPS 地址发送变更通知。先部署账号服务，启动时无需等待
其他应用上线。

### 独占服务器时用 Caddy

1. 将 `accounts.example.com` 的 DNS 地址记录指向服务器。服务器能接受 IPv6 流量
   时再配置 IPv6 记录。允许 TCP 80 和 443 入站，并允许证书签发和应用请求所需的出站流量。
2. 运行 `scripts/init_env.sh --profile caddy --domain accounts.example.com`。
3. 按下文配置至少一个 app，再启动项目。Caddy 自动申请和续签公开证书，只转发
   `/health`、`/v1/*` 和 `/internal/v1/*`，请求体限制为 128 KB。
   账号服务仍会对 POST 应用已有的 64 KiB 限制。

### 共用服务器时用 Cloudflare Tunnel

1. 在 Cloudflare 配置域名并为账号服务创建独立的远程管理隧道。新增公开主机名
   `accounts.example.com`，HTTP 源站设为 `http://api:8002`。允许账号服务的客户端
   和 app 后端通过这条路由发送请求。
2. 运行 `scripts/init_env.sh --profile tunnel --domain accounts.example.com`。
   通过密码管理器把令牌放入私有 `.env` 的 `TUNNEL_TOKEN` 字段，仅通过环境变量
   传递令牌。这个入口不占用宿主机端口，需要能出站连接 Cloudflare。
3. 按下文配置至少一个 app，再启动项目。隧道入口不应用 Caddy 的路径过滤。
   账号服务沿用 API 的认证规则，生产 Compose 明确关掉接口文档页面。

无需对外访问时设置 `COMPOSE_PROFILES=`。更换入口前，使用其配置档停止并移除旧入口。
Caddy 使用 `docker compose -f docker-compose.prod.yml --profile caddy rm -sf caddy`，
隧道使用对应的 `--profile tunnel rm -sf tunnel`。同时更新 `.env` 中的
`COMPOSE_PROFILES` 和 `TRUSTED_PROXY_IP_HEADER`。Caddy 用 `X-Real-IP`，
隧道用 `CF-Connecting-IP`，无入口时将该请求头配置留空。Caddy 会用实际对端地址
覆盖客户端提供的 `X-Real-IP`。重新应用 Compose 以重建配置有变化的容器。

## 配对三个服务

按下面的表填入匹配的值。每个 app 的服务调用密钥和通知密钥互相独立。
账号服务端的 `*_SERVICE_KEYS` 可以在轮换期间填写两个密钥，每个 app 调用端选择其中
一个有效密钥。app 的 `ACCOUNT_NOTIFY_KEYS` 同样可以在轮换期间接收两个密钥。

| 来源 | 目标配置 | 值 |
| --- | --- | --- |
| 账号服务公开 HTTPS 地址 | 两个 app 的 `ACCOUNT_SERVICE_URL` | `https://accounts.example.com` |
| 账号服务 `SERVICE_ID` | 两个 app 的 `ACCOUNT_SERVICE_ID` | 当前账号服务实例的 UUID |
| 账号服务 `PET_MANAGER_SERVICE_KEYS` | Pet Manager `ACCOUNT_SERVICE_KEY` | Pet Manager 的调用密钥 |
| 账号服务 `PET_MANAGER_NOTIFY_KEY` | Pet Manager `ACCOUNT_NOTIFY_KEYS` | Pet Manager 的入站通知密钥 |
| Pet Manager 公开 HTTPS 地址 | 账号服务 `PET_MANAGER_NOTIFY_URL` | `https://pets.example.com` |
| 账号服务 `STOCK_MANAGER_SERVICE_KEYS` | Stock Manager `ACCOUNT_SERVICE_KEY` | Stock Manager 的调用密钥 |
| 账号服务 `STOCK_MANAGER_NOTIFY_KEY` | Stock Manager `ACCOUNT_NOTIFY_KEYS` | Stock Manager 的入站通知密钥 |
| Stock Manager 公开 HTTPS 地址 | 账号服务 `STOCK_MANAGER_NOTIFY_URL` | `https://stock.example.com` |
| Stock Manager `PET_MANAGER_SERVICE_KEYS` | Pet Manager `STOCK_MANAGER_SERVICE_KEY` | 导入家庭的专用调用密钥 |
| Stock Manager 公开 HTTPS 地址 | Pet Manager `STOCK_MANAGER_URL` | `https://stock.example.com` |

只部署 Pet Manager 时填它的账号服务配置，并把账号服务中的三个 `STOCK_MANAGER_*`
字段留空。Pet Manager 的 `STOCK_MANAGER_URL` 和 `STOCK_MANAGER_SERVICE_KEY`
也留空。Pet Manager 自有家庭可正常使用。补齐两个导入配置后才可从 Stock Manager 导入家庭。

### 生成和传递配置值

从账号服务仓库根目录执行 [英文版的生成命令](deploy.md#generate-and-copy-values-without-printing-them)，
为 Pet Manager 准备私有交接文件。生成 Stock Manager 的配置时，将命令中的
`PET_MANAGER` 和 `https://pets.example.com` 换成 `STOCK_MANAGER` 和
`https://stock.example.com`。命令适用于首次配置，已有密钥时会拒绝覆盖，生成值不写到终端。

- **同一台服务器**。账号服务启动且 app 的 `.env` 初始化后，从 app 仓库根目录运行
  [英文版的导入命令](deploy.md#generate-and-copy-values-without-printing-them)，
  将 `handoff` 指向生成的私有文件，命令会写入 app 的 `.env` 并删除交接文件。
- **不同服务器**。用已有的管理 SSH 通道复制私有文件。例如执行
  `scp -p "$handoff_dir/account-pairing.env" deploy@pets.example.com:./account-pairing.env`。
  app 服务器初始化 `.env` 后，从 app 仓库根目录将 `handoff` 设为接收文件的路径并
  运行导入命令。确认成功后删除源服务器上的交接文件。

开启家庭导入时，按表格单独传递 Stock Manager 的导入密钥。可以通过共享的密码管理器条目，
也可以用上述私有文件和加密传输方式。各服务的数据库密码、私有应用密钥和隧道令牌
留在所属服务器及密码管理器中。

## 启动并检查

```sh
docker compose -f docker-compose.prod.yml config --quiet
docker compose -f docker-compose.prod.yml build api
docker compose -f docker-compose.prod.yml up -d --wait mysql
docker compose -f docker-compose.prod.yml run --rm --no-deps api alembic upgrade head
docker compose -f docker-compose.prod.yml up -d --wait
curl --fail --silent --show-error https://accounts.example.com/health
curl --fail --silent --show-error https://accounts.example.com/v1/config
```

`config --quiet` 验证配置且不打印展开后的环境变量。入口启动失败时可查
`docker compose -f docker-compose.prod.yml ps`，并查看对应入口的 `logs caddy`
或 `logs tunnel`。Caddy 缺域名或隧道缺令牌时，对应入口会启动失败。API 容器的
健康检查使用自己的 `/health`。

### 邮件发送

使用任意支持 SMTP 的服务。设置 `EMAIL_DELIVERY=smtp`、发件地址 `EMAIL_FROM`、
`SMTP_HOST` 和对应的 `SMTP_PORT`。如需认证，同时填写 `SMTP_USER` 和
`SMTP_PASSWORD`。使用 STARTTLS 时设置 `SMTP_STARTTLS=true`。使用隐式 TLS 时
设置端口 465 和 `SMTP_STARTTLS=false`。按邮件服务说明为发件域配置 SPF、DKIM 和
DMARC。更新配置并重启 API 后，从 app 向测试邮箱请求注册验证码。检查收件箱、
垃圾邮件和邮件头中的 SPF、DKIM、DMARC 验证结果，然后验证能否用该验证码完成注册。

设置 `EMAIL_DELIVERY=disabled` 后，注册不验证邮箱。邮箱验证码、自助密码找回、
修改邮箱和邮件提醒不可用。需要找回密码时，使用[本地管理命令](development.zh-CN.md)。
在一次性 API 容器中运行
`docker compose -f docker-compose.prod.yml run --rm --no-deps api python -m
account_service.admin reset-password --email user@accounts.example.com`。

## 备份、恢复、升级和回退

- 用部署用户的本机计划任务运行 `scripts/backup_prod.sh`。核验后会将备份目录发布到
  `~/account-service-backups`，保留 14 份。如果需要更换备份路径，用 `PROD_BACKUP_DIR`
  指定绝对路径，备份、恢复和升级都会使用该目录。把整个目录通过加密连接复制到另一台电脑。
  例如 `scp -pr "$backup_dir" deploy@backup.example.com:./account-backups/`。
  清单和压缩 SQL 必须一起保存。限制备份访问权限，将生产 `.env` 单独存入密码管理器。
- 保留原 `SERVICE_ID` 才能保持已有 app 账号和身份服务的关联。保存 `AUTH_SECRET`
  以维持邮件验证码验证和预登录模拟盐值的一致性。已有账号通过数据库中保存的盐值及
  由密码派生的哈希验证密码，更换 `AUTH_SECRET` 后仍可登录。恢复后必做的
  `after-restore` 会删除未使用的验证码和授权票据，并提高会话版本号。
- 在新服务器上恢复时，先用 600 权限放回原 `.env`，并保留原有 `SERVICE_ID`。
  运行 `docker compose -f docker-compose.prod.yml up -d --wait mysql` 启动数据库。
  加载或构建与备份 Alembic 迁移版本匹配的 API 镜像，标记为 `account-service-prod:current`。
  完成恢复和 `after-restore` 前，保持 API 停止。若公开地址有变化，在恢复访问前更新
  两个 app 的 `ACCOUNT_SERVICE_URL`。
- 运行 `scripts/restore_prod.sh "$backup_dir"`，核验并暂存备份。脚本会显示备份时间，
  要求输入数据库名，再停止 API 并给当前数据库做保护性备份。查看 `after-restore`
  预览结果后确认执行。如果备份时间之后有删除账号，可加
  `--deleted-ids "$deleted_ids_file"` 重新应用这些删除。每行一个账号 UUID，限制文件
  访问权限。恢复脚本会让 API 保持停止。等 `after-restore` 成功后，再用
  `docker compose -f docker-compose.prod.yml up -d --wait --no-build api` 启动。
- 如果跳过或中断了 `after-restore`，保持 API 停止。用
  `docker compose -f docker-compose.prod.yml run --rm --no-deps api python -m
  account_service.admin after-restore` 重新预览，确认后在命令末尾加 `--apply`。
  如需删除名单，在两条命令的服务名之前加
  `-v "$deleted_ids_file:/run/deleted-ids:ro"`，并在 `after-restore` 后加
  `--deleted-ids /run/deleted-ids`。
- 将评审过的新源码版本放到服务器上，运行 `scripts/upgrade_prod.sh --dry-run` 查看
  操作顺序，再运行 `scripts/upgrade_prod.sh`。脚本先给正在运行的 API 镜像打
  `account-service-prod:previous` 标签，再构建新版、备份、停止 API、迁移数据库，
  最后启动 API 并等待健康。
- 若升级在停止 API 后失败，记录脚本打印的升级前备份路径。使用
  `docker image tag account-service-prod:previous account-service-prod:current`
  恢复原镜像标签。使用该镜像版本恢复升级前备份，完成 `after-restore`，再用
  `--no-build` 启动。核对源码版本后再执行新的构建。回退恢复到升级前备份的快照时点，
  快照之后的写入不会保留。如果需要保留全部写入，请安排无写入的维护时段。

## 外部监控和部署核验

从服务器以外监控 HTTPS。账号服务和 Pet Manager 检查 `/health`，Stock Manager
检查 `/api/health`。分别检查每个 app 的 `/api/health/account-sync`，以发现同步
故障。容器健康检查只用于本机进程就绪，同步检查与容器重启分开。

本机 Docker 测试使用 Caddy 和测试证书，验证了 Tunnel 的 Compose 配置及缺少令牌时的检查。
固定版本的 cloudflared 镜像构建和 Cloudflare 实际连通仍待验证。Caddy 公开证书申请、
公开 DNS 和 SMTP 邮箱投递也待验证。本次本机部署检查未运行托管 CI 工作流。
