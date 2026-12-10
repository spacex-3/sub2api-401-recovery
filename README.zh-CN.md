# Sub2API 401 Recovery

English: [README.md](README.md)

> 面向 Sub2API 管理者的自托管 OAuth 401 检测与恢复服务。

Sub2API 401 Recovery 是 Sub2API 的配套恢复服务。它通过 Sub2API Admin API 同步账号状态，识别 OAuth 凭据失效，并在账号备注中存在必要登录材料时，自动执行重新授权、验证码处理、TOTP 验证和凭据回写。

它面向自行维护 Sub2API 的运营者，目标是把“发现 401、定位失败阶段、恢复账号、保留证据”变成一个可观察的工作流，而不是逐个账号手工处理。

## 项目特点

- 每 60 秒被动同步 Sub2API 的账号列表、详情、错误信息和状态变化。
- 识别 HTTP 401、`token_revoked`、`invalid_token`、`invalid_grant` 等凭据失效信号。
- 可选启用低频主动探测：从每个账号当前的 `/models` 目录动态选择文本模型，不把模型名称写死。
- 主动探测默认每 30 分钟最多检查 1 个账号，并对单账号设置冷却时间，避免每 60 秒都发起真实模型请求。
- 自动执行 Chromium OAuth 流程，处理邮箱验证码和 TOTP 验证。
- 完成 PKCE 授权码交换，把新凭据回写到原 Sub2API 账号并再次校验。
- Dashboard 展示账号、任务、阶段、重试时间和技术错误详情。
- 同步 Sub2API 账号所属分组；可按组设置是否自动重登及独立的扫描周期。
- 发布版 Dashboard 会检查新版本，并支持在线更新与健康检查失败回滚。
- 提供独立邮箱池列表，保存邮箱及邮箱密码；密码加密存储，列表默认脱敏，账号删除后仍可保留邮箱记录；IMAP 登录被拒会标记为“IMAP受限”，不据此判断网页邮箱密码错误。
- 遇到账号被停用或删除页面时保存加密截图，便于人工复核。
- 提供受保护的手动删除入口，只有在确认账号确实停用后才建议执行。

服务不会修改 Sub2API 源码，也不会默默创建替代账号。OAuth 身份发生变化时，会在恢复记录中明确显示，并按照配置的策略处理。

## 工作流程

```text
Sub2API 账号状态
        │
        ├─ 被动同步：读取账号错误和 401 状态
        │
        └─ 可选主动探测：动态发现模型，低频发送测试请求
                         │
                         ▼
                创建恢复任务和证据记录
                         │
                         ▼
       读取备注材料 → 打开 OAuth → 邮箱验证码 → TOTP
                         │
                         ▼
                 PKCE 换取新凭据并回写
                         │
                         ▼
                    恢复后再次验证
```

## 界面预览

![恢复控制台](docs/screenshots/dashboard.png)

下图来自本机真实成功恢复任务的脱敏展示，完整显示了 OAuth 浏览器流程、回调会话、凭据写回和最终状态验证。

![成功恢复](docs/screenshots/recovery-success.png)

![恢复日志](docs/screenshots/recovery-logs.png)

## 运行要求

| 项目 | 建议配置 |
| --- | --- |
| CPU | 2 核或以上 |
| 内存 | 4 GB 起步，账号较多时建议 8 GB |
| 磁盘 | 至少 10 GB 可用空间；截图和日志较多时单独挂载持久化磁盘 |
| 系统 | Linux x86_64，Docker Engine 和 Compose v2 |
| 网络 | 能访问 Sub2API、OpenAI 登录页面以及邮箱 IMAP 服务 |

主动浏览器流程会消耗额外内存。大量账号同时恢复时，应通过并发配置控制浏览器数量，不建议在资源很小的机器上无限提高并发。

## 快速开始

### 使用发布版

当前发布版为 `v0.4.19`：

```bash
git clone https://github.com/AnnaKarelovsky/sub2api-401-recovery.git
cd sub2api-401-recovery
cp .env.example .env
```

编辑 `.env`，至少填写：

```dotenv
SUB2API_BASE_URL=https://your-sub2api.example.com
SUB2API_ADMIN_KEY=your-admin-key
```

如果通过安装脚本部署，`UPDATE_AGENT_TOKEN` 会自动生成。手动 Compose 部署时，请执行 `openssl rand -hex 32`，将输出写入 `.env` 的 `UPDATE_AGENT_TOKEN` 后再启动 Compose。

然后启动：

```bash
docker compose -f docker-compose.release.yml up -d
docker compose -f docker-compose.release.yml logs -f recovery-worker
```

发布版安装脚本也会创建 `data`、`backups` 和 `evidence` 目录：

```bash
RECOVERY_VERSION=v0.4.19 bash install-release.sh
```

发布版登录后会定期检查 GitHub Releases；有新版本时，左侧版本号旁会显示提示。点击版本号可查看发行说明并开始更新。
更新器先备份 SQLite，再拉取指定版本的 GHCR 镜像，重建 API 和 worker 并等待健康检查；检查失败时会恢复原版本。
更新期间 Dashboard 会短暂断开，完成后自动刷新。此功能要求部署机能访问 GitHub Releases API 和 GHCR，只支持本项目官方镜像；源码部署继续使用 `update.sh`。

发布版会启动一个不映射宿主端口的内部更新代理。只有更新代理挂载 Docker socket；Dashboard API 通过随机生成的
`UPDATE_AGENT_TOKEN` 调用固定更新接口。Docker socket 权限很高，请保护 `.env` 并只在可信的单机 Docker 主机启用。

已安装的旧版发布部署需要先用包含 `recovery-update-agent` 服务的新 `docker-compose.release.yml` 做一次配置升级，
并运行新版安装脚本生成 `UPDATE_AGENT_TOKEN`。安装脚本不会覆盖已有 Compose 文件，以免丢失本地修改；确认并合并新配置后，
后续更新即可从 Dashboard 发起。

### 从源码运行

```bash
cp .env.example .env
docker compose up -d --build
```

Compose 默认发布主机的 `1455` 端口；如果通过反向代理或局域网访问，请自行配置访问控制和 TLS，不要直接把管理面板暴露到公网。

### Linux 主机后台运行与内网访问

将服务部署在与 Sub2API 同一台 Linux 主机或同一内网的稳定主机上。Compose 中的 API 与 worker 都使用
`restart: unless-stopped`，主机重启后会继续在后台运行；worker 通过内网访问 Sub2API，避免把日常监控依赖在不稳定的外网链路上。

部署后只需在内网访问 `http://<服务器内网 IP>:1455/`。建议用防火墙或反向代理将端口仅限内网网段，并在需要跨网访问时配置 HTTPS。

## 必要配置

### Sub2API

```dotenv
SUB2API_BASE_URL=https://your-sub2api.example.com
SUB2API_ADMIN_KEY=your-admin-key
SUB2API_TIMEOUT_SECONDS=30
```

### 自动恢复

```dotenv
RECOVERY_ENABLED=true
SCAN_INTERVAL_SECONDS=900
MAX_CONCURRENT_RECOVERIES=1
```

### 按分组扫描和自动重登

Dashboard 的“分组策略”会自动读取 Sub2API 账号的 `groups`。新发现的分组默认关闭自动重登，避免首次部署对全部账号发起登录。
对需要维护的分组，启用“自动重登”并选择扫描周期；到期后，属于该组且已被 Sub2API 标记为 OAuth 认证失效的账号才会进入恢复队列。分组周期只控制全局账号同步轮次中的恢复资格，不会额外发起模型请求或上游探测。
关闭的组仍会同步并显示账号状态，但不会自动重新登录；手动恢复不受该设置限制。一个账号属于多个组时，只要其中任一已启用组到期，就会按该策略处理。

### 邮箱池

控制台的“邮箱池”页面用于维护可复用邮箱。已有账号备注中的邮箱材料会在服务启动时迁移，之后从账号页面编辑材料或在邮箱池中新增、编辑的邮箱都会独立保存。邮箱密码默认只显示掩码，点击“显示”或“复制”才会通过受保护接口读取明文；Outlook 邮箱通过 IMAP 读取时若登录被拒，系统会自动尝试 Outlook Web。网页邮箱需要微软安全信息时标记为“需网页验证”；可在运行配置选择邮箱池内的 163 或 Outlook 备用验证邮箱，并将对应网页登录密码保存到邮箱池。163 邮箱通过网页端搜索，Outlook 邮箱通过 Outlook Web 搜索新到的 Microsoft 安全码；遇到 CAPTCHA、人机验证或其他安全挑战会停止。备用邮箱登录失败只会更新备用邮箱自身状态，不会误改待验证 Outlook 账号状态。只有 IMAP 或网页邮箱成功读取后才标记“邮件可读”；网络超时等临时错误不会误标；删除 Sub2API 账号不会自动删除邮箱池记录。

### 主动 401 探测

被动同步是主要检测方式；主动探测会向 Sub2API 发起真实的短模型请求，因此默认关闭或低频运行：

```dotenv
UPSTREAM_PROBE_ENABLED=true
UPSTREAM_PROBE_INTERVAL_SECONDS=1800
UPSTREAM_PROBE_MAX_PER_SCAN=1
```

主动探测不应设置为每 60 秒扫描全部账号。它只作为被动错误信息不完整时的补充，并且仍可能受到上游限流、账号策略或网络出口影响。

### 代理和证据目录

如果服务器访问 OpenAI 或邮箱服务需要代理：

```dotenv
HTTP_PROXY=http://127.0.0.1:7890
HTTPS_PROXY=http://127.0.0.1:7890
ALL_PROXY=http://127.0.0.1:7890
```

截图、日志和恢复证据通过 `EVIDENCE_DIR` 保存。生产环境建议把它映射到独立持久化磁盘：

```dotenv
EVIDENCE_DIR=/evidence
EVIDENCE_HOST_DIR=/path/to/persistent/evidence
EVIDENCE_MOUNT_REQUIRED=true
```

证据目录包含账号登录相关的敏感信息，应限制文件权限，不要提交到 Git，也不要放在可公开访问的静态目录下。

## 备注材料格式

自动恢复只会使用账号备注中明确存在的材料。支持中文标签、英文标签和 JSON 格式，例如：

```text
邮箱：user@example.com
邮箱密码：mail-password
OpenAI密码：openai-password
2FA密钥：BASE32SECRET
```

或：

```json
{
  "email": "user@example.com",
  "email_password": "mail-password",
  "openai_password": "openai-password",
  "totp_secret": "BASE32SECRET"
}
```

四项不一定必须全部存在。系统会根据实际登录页面和可用材料选择路径，并在 Dashboard 中显示材料完整度以及缺少的项目。常见情况包括：

- 只需要邮箱和邮箱验证码的账号，不需要 OpenAI 密码或 TOTP。
- 需要 OpenAI 密码的账号，备注必须包含可用的 OpenAI 密码。
- 出现 TOTP 页面时，必须有有效的 TOTP 密钥。
- 邮箱验证码无法读取、凭据过期、触发额外安全挑战或页面结构变化时，任务会失败并记录具体阶段。

备注中不应放无关文本，也不要把真实密码写入 README、截图或工单。建议在 Sub2API 管理端完成备注编辑，并在恢复控制台确认材料状态。

### 批量导入已有账号材料

恢复控制台的“批量导入”支持选择本地 `.txt` 文件。每个非空行使用下面的格式：

```text
账号----密码----2FA
user-a@example.com----openai-password-a----JBSWY3DPEHPK3PXP
user-b@example.com----openai-password-b----
```

其中“账号”为 OpenAI 登录邮箱，“密码”为 OpenAI 密码，第三列为可选的 TOTP 密钥。导入不会创建 Sub2API
账号：已存在的同邮箱账号会立即更新；尚未存在的邮箱会将材料加密暂存，后续扫描发现账号时自动匹配。同一邮箱对应多个账号 ID 时，会将相同材料更新到所有匹配 ID。原始 TXT 不会保存在服务器，批量结果只显示行号和账号 ID，不回显密码或 2FA。账号是否自动恢复仍由各自所属分组的策略决定。
单次最多导入 5000 个非空账号行，文本总大小不超过 2 MB。

### 新账号检查频率

账号列表和状态默认每 15 分钟同步一次。新账号首次被发现后，只在所属分组的自动重登策略到期时读取必要材料；已经检查过的账号不会在每轮扫描中重复读取备注。默认关闭正常账号检查、上游账号探测和每日备注同步。

每天 00:00（默认 `Asia/Shanghai`）还会执行一次全量备注同步，用来发现账号备注后续发生的变化。材料检查只读取备注，不会发送模型请求。

## 恢复边界

服务可以自动处理标准 OAuth 登录、邮箱验证码、TOTP、PKCE 回调和凭据回写，但不能绕过：

- CAPTCHA 或需要人工确认的安全挑战。
- 邮箱服务不可用、验证码读取失败或验证码已经过期。
- OpenAI 账号已被停用、删除或处于需要人工申诉的状态。
- 代理出口被上游拒绝、网络不稳定或浏览器无法加载登录页面。
- 备注材料错误、缺失或与实际账号不匹配。

这些情况会显示为明确的失败阶段，并在账号详情中保留技术日志和可用截图。系统不会因为一次失败就删除 Sub2API 账号。

## 证据和删除策略

账号停用或删除页面会保存截图和错误码，方便区分“账号确实被停用”和“网络、验证码、代理或页面流程失败”。如果关联邮箱密码已配置，系统会先通过 IMAP 登录邮箱；Outlook 的 IMAP 被拒时会改用 Outlook Web，并在最近页面内容中核验 OpenAI 封号/停用通知。找到后会把脱敏邮件摘要渲染成独立的加密证据截图并附加到任务日志；若微软要求添加安全邮箱或其他安全验证，任务会记录“需网页验证”，不会把它当成密码错误。邮件证据也不会替代 OpenAI 停用页面截图作为人工删除账号的条件。恢复日志默认保留，删除账号前应先人工确认证据。

项目提供单独的批量删除入口，但删除属于不可逆操作。建议只选择已确认停用、已完成证据复核且不再需要历史记录的账号，并在删除前导出必要日志。

## 日常运维

```bash
docker compose ps
docker compose logs --tail=100 recovery-api recovery-worker
docker compose restart recovery-worker
docker compose pull
docker compose up -d
```

Dashboard 主要页面：

- 恢复控制台：查看账号队列、当前阶段和手动启动恢复。
- 账号：查看同步到的 Sub2API 账号、材料完整度和账号状态。
- 恢复日志：按任务查看完整过程、错误码和证据截图。
- 运行配置：查看和修改运行参数，敏感值只显示配置状态。

## 开发与测试

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pytest -q
ruff check .
```

不要在测试或日志中使用真实账号密码、邮箱密码、TOTP 密钥、Admin Key 或 OAuth token。提交前请检查 Git 状态，确认敏感文件和本地证据目录没有被加入版本库。

## 目录结构

```text
app/                    API、worker、数据库和前端资源
docs/screenshots/       README 使用的脱敏界面截图
docker-compose.yml      源码运行配置
docker-compose.release.yml 发布版运行配置
install-release.sh      发布版安装脚本
.env.example            配置模板
```

## 许可证与责任说明

本项目采用 [Apache License 2.0](LICENSE)。你可以使用、修改、商用和再分发本项目，但需要遵守许可证中的版权、专利、免责声明和修改说明要求。

本项目只适用于你有权管理的 Sub2API 实例和账号。请遵守 OpenAI、邮箱服务商、代理服务商及所在地区的条款。自动化登录涉及敏感凭据，部署前应配置访问控制、备份和最小权限。

### 降智账号封号归档（可选）

独立降智服务支持管理员只读接口 `GET /api/admin/account-probes/origins/{id}` 后，可在 recovery 私有环境文件中配置：

- `DEGRADATION_MONITOR_URL`：降智服务的 HTTPS 根地址。
- `DEGRADATION_MONITOR_TOKEN`：该服务的管理员口令，不得提交到仓库。
- `DEGRADATION_GROUP_IDS`：需要按历史来源归档的降智分组 ID，JSON 数组格式。
- `DISABLED_PLUS_TARGET_GROUP_ID`：已确认停用的 Plus 账号统一归档目标，`0` 表示不启用此覆盖规则。

仅对已确认停用的账号执行封号移组，普通 OAuth 401 不构成封号判定。降智组中的账号优先读取降智服务的已确认迁移记录，无记录时沿用该服务已启用的管理员历史归属清单。历史来源组必须在 recovery 中开启封号移组并配置目标。Plus 套餐优先使用专用目标；其他套餐按历史来源策略归档。已启用普通封号移组的来源组同样适用 Plus 优先规则。

两项降智连接配置和降智分组列表均为空时保持原行为。连接失败、未确认迁移、手工变更造成的记录冲突、无可信来源、未配置目标或写入前分组/套餐变化，都会停止自动归档并记录原因。保留无关分组。方案不增加数据库表或字段，两个服务仍独立运行；应先更新降智服务的只读接口，再更新并配置 recovery。
