# burst-guard

`burst-guard` 是一个独立运行的 Telegram userbot。默认按群组和指定用户维护最近 `X` 条消息，视频候选达到 `Y` 条时随机保留 1 条并删除其余候选。也可开启逐条掷骰判定。服务不下载媒体、不读取链接页面，也不扫描历史消息。

首个版本只支持单实例运行，并且必须使用专门注册的 Telegram 用户账号。不要使用个人日常账号；userbot 的使用还必须符合 Telegram 平台规则和适用法律。

## 掷骰判定

在 `.env` 中启用掷骰模式，沿用受管群、目标用户和视频域名配置。以下示例先试运行。

```dotenv
BURST_GUARD_ENABLED=true
BURST_GUARD_DRY_RUN=true
BURST_GUARD_DICE_ENABLED=true
BURST_GUARD_DICE_TIMEOUT_SECONDS=30
BURST_GUARD_CHAT_IDS=-1001234567890
BURST_GUARD_TARGETS=123456789,@example_user
BURST_GUARD_VIDEO_DOMAINS=youtube.com,youtu.be,bilibili.com,douyin.com,b23.tv
BURST_GUARD_PARSER_SENDER_IDS=7947627028
BURST_GUARD_DICE_STRICT_TARGETS=
```

- `BURST_GUARD_DICE_ENABLED` 默认关闭。开启后只对目标用户的原消息发起挑战，每条候选单独判定，停用滚动窗口抽样和制裁计数。解析机器人上传的视频跟随原消息的判定，不单独发起挑战。
- `video`、`video_note`、MIME 为 `video/*` 的文档和视频链接都触发判定。链接匹配正文、说明文字、URL 实体和隐藏链接等位置，沿用下方域名、BV 号、动画与贴纸规则。
- 如配置 `BURST_GUARD_DICE_STRICT_TARGETS`（逗号分隔的用户 ID 或用户名），对这些严格目标还会额外触发以下两类场景：
  - 发送图片（`photo` 或非贴纸/非 GIF 的 `image/*` 文档）触发掷骰；静态/动态/视频贴纸、GIF 动画、语音消息、普通文件（非图片/非视频文档）以及骰子、网页预览不会触发。
  - 群内机器人或 `BURST_GUARD_PARSER_SENDER_IDS` 账号回复该严格目标尚未登记挑战的消息时，自动追查被回复消息发送者并触发掷骰（若原消息已被删除，会回退查询群组 Admin Log 删除记录）；该机器人消息及后续同源视频会一并关联，判删或超时时共同删除。
- 服务回复原消息并 @ 发送者。提示发出后默认有 30 秒投掷 🎲，可用 `BURST_GUARD_DICE_TIMEOUT_SECONDS` 设置为 1 到 86400 秒。只接受同一用户在同一群组、同一话题内新掷出的 Telegram 骰子。转发、其他表情和纯文本无效。连续发多条视频时分别计时，每次投掷按顺序结算一条。
- 收到有效骰子后，服务立即回掷 🎲。用户点数严格大于服务点数才保留视频，平局、落败或超时均删除。超时删除成功后会回复提示。提示发送失败或服务无法掷骰时保留视频。退出时取消未完成的判定，重启后不追溯。
- 试运行仍会发送掷骰提示和真实骰子，只记录删除计划。确认效果后将 `BURST_GUARD_DRY_RUN` 改为 `false` 才会实际删除。

### 掷骰模式下的解析视频

服务在发出提示前记住来源。即使发送者抢先删除原链接，挑战仍继续，判删时会清理已关联的所有解析视频。若 Telegram 因原消息已失效而拒绝回复，服务会在原群或话题内直接 @ 发送者。若批量删除遇到无效消息 ID，服务会拆分该批，继续删除有效消息。

- 同群、同话题内，Telegram 机器人或 `BURST_GUARD_PARSER_SENDER_IDS` 中的账号发出视频时，优先按直接回复的消息 ID 关联，其次匹配说明文字、隐藏链接等位置的原链接或 BV 号。明确回复其他消息时不会改用队列。链接同时指向胜出和判删的消息时，单凭链接不会删除。
- 对没有可匹配原链接的解析视频，只有配置过的解析账号可按链接发送顺序匹配。请将示例 ID 换成群内解析账号的实际数字 ID。比如 `v.douyin.com` 短链与 `www.iesdouyin.com/share/video/…` 展开链不同，可通过直接回复或上述队列关联。其他用户的链接也在队列中占位，其解析结果受到保护。队列依赖解析服务按顺序返回，乱序或跳过链接时应优先让解析服务直接回复原消息。
- 挑战期间到达的解析视频会等候判定。超时、落败或平局时一起删除，胜出时全部保留。判定后继续记住结果 `BURST_GUARD_IDEMPOTENCY_TTL_SECONDS` 秒（默认 3600 秒），其间晚到的同源视频按相同结果立即补删或保留。试运行只记录原消息和关联视频的删除计划。

## 默认滚动窗口行为

- 指定用户发送的 `video`、`video_note`、MIME 为 `video/*` 的文档，以及包含配置视频域名 URL 的消息都是候选并计入 `Y`；Telegram GIF 动画、动态贴纸和视频贴纸不按视频媒体计入。
- 启用 `bilibili.com` 后，`BV1vN7G6uE2Q` 这类裸 Bilibili BV 号也按视频候选处理，并能与同 BV 号的完整链接或视频输出关联。
- 目标用户普通文本占用该用户窗口位置；其他用户、匿名管理员和机器人消息不进入该目标用户窗口。
- 窗口始终只保留该目标用户最新的 `X` 条消息。候选达到 `Y` 条时立即随机保留 1 条，后续消息继续滚动窗口。
- 阈值清理至少成功删除一条消息后，服务在群内发送“检测到 @用户名 正在发送垃圾视频，已制裁，今日共制裁 x 次”；次数按群组和目标用户分别统计，并在 UTC 日期变化时归零。
- 在受管群内被有效 `@` 或收到对 userbot 消息的直接回复时，服务只回复“本机器人仅治理 @Dunai_233 滥发视频现象，无其他任何功能”；同一群组默认 60 秒内最多回复一次。
- 机器人和 Telegram 服务消息不会触发窗口更新。解析视频优先按回复消息、`Source` 原链接关联；来自 `BURST_GUARD_PARSER_SENDER_IDS`、没有可识别原链接且未回复源消息的视频，则按发送顺序关联目标用户尚未匹配的链接消息。
- 不同群组的状态完全隔离，进程重启后不恢复状态。

## 准备账号

1. 在 <https://my.telegram.org> 创建应用并取得 API ID 和 API Hash。
2. 准备一个启用两步验证的专用 Telegram 用户账号。
3. 将专用账号加入每个受管群，并授予管理员和删除消息权限。
4. 复制配置模板：`cp .env.example .env`，填写凭据、专用账号数字 ID、群组 ID 和目标用户。
5. 确保数据目录仅对服务账户开放。容器内进程 UID/GID 为 `10001:10001`。

API Hash、`.env` 和会话文件都不得提交到仓库或写入日志。会话文件等同于账号登录权限。

## 本地运行

安装依赖并创建会话：

```bash
uv sync --frozen
uv run python -m burst_guard.login
chmod 600 /path/to/burst-guard.session
uv run python -m burst_guard
```

常驻服务不会交互式询问手机号、验证码或两步验证密码。会话缺失、账号不匹配或任一群权限不足时，启动检查会立即失败。

配置默认 `BURST_GUARD_ENABLED=false` 且 `BURST_GUARD_DRY_RUN=true`。首次部署应先启用功能但保持试运行：

```dotenv
BURST_GUARD_ENABLED=true
BURST_GUARD_DRY_RUN=true
```

## Docker Compose

先创建只允许服务 UID 访问的数据目录，再执行独立登录命令：

```bash
mkdir -p data
sudo chown 10001:10001 data
chmod 700 data
docker compose --profile login run --rm login
docker compose up -d burst-guard
```

不要同时运行 `login` 与常驻服务。容器以非 root 用户、只读根文件系统、无 Linux capabilities 运行；只有 `/app/data` 和临时目录可写。

健康检查默认只绑定宿主机 `127.0.0.1`：

```text
GET /health/live
GET /health/ready
```

`ready` 仅在配置有效、启动检查通过、MTProto 已连接且更新监听运行时返回 HTTP 200。

## 配置

完整键名和安全默认值见 [`.env.example`](.env.example)。主要规则如下：

- `BURST_GUARD_CHAT_IDS` 是至少一个逗号分隔的群组 ID。
- `BURST_GUARD_TARGETS` 接受正整数用户 ID 或用户名。生产环境优先使用稳定的数字 ID。
- `BURST_GUARD_WINDOW_SIZE` 是每个目标用户的滚动消息窗口大小 `X`；旧配置名 `BURST_GUARD_GROUP_SIZE` 仍兼容。
- `BURST_GUARD_THRESHOLD` 是触发随机保留的视频候选消息数 `Y`。
- `BURST_GUARD_INFO_REPLY_ENABLED` 控制固定说明回应，`BURST_GUARD_INFO_REPLY_COOLDOWN_SECONDS` 设置群组冷却时间（10 到 86400 秒）。
- `X`、`Y` 都必须为正整数，且 `X >= Y`。
- `BURST_GUARD_VIDEO_DOMAINS` 仅填写域名，不填写 scheme 或路径；子域名自动匹配，短链接域名（如 `b23.tv`、`v.douyin.com`）必须显式列出。
- `BURST_GUARD_DICE_STRICT_TARGETS` 可选，接受正整数用户 ID 或用户名；仅在掷骰模式下生效，用于启用图片触发及机器人回复追查（含 Admin Log 回退）。
- `BURST_GUARD_PARSER_SENDER_IDS` 是解析服务发送者的数字 ID，多个 ID 用逗号分隔；示例配置为 `7947627028`。
- `BURST_GUARD_DELETE_BATCH_SIZE` 范围为 1 到 100。
- `TELEGRAM_SESSION_PATH` 在容器部署中应位于 `/app/data`。

日志为单行 JSON，只记录 ID、计数、状态和错误类型，不记录消息正文、完整 URL、API Hash 或会话内容。

默认滚动窗口模式下，解析输出不依赖 Telegram `bot` 标志。关联优先级依次为回复消息 ID、视频说明文字或 `Source` 隐藏链接等位置提取出的原链接、配置解析发送者的下一条视频 FIFO。链接源消息即使被发送者立即删除，已经登记的内存关联仍保留到 `BURST_GUARD_IDEMPOTENCY_TTL_SECONDS`。只有实际含视频媒体且能关联到候选的解析消息才可能删除，普通消息仍被忽略。同一原链接同时属于保留项和淘汰项时不会按链接删除，以避免误伤保留视频。解析输出的后续补删不会重复发送制裁通知或增加次数，进程重启后当日计数从零开始。

## 验收

先保持 `BURST_GUARD_DRY_RUN=true`，运行真实群验收监听：

```bash
uv run python scripts/verify_live.py --duration 180 --minimum-candidates 3 --minimum-planned 2
```

在测试群依次验证目标用户最新 `X` 条消息窗口、达到 `Y` 条立即结算、目标用户普通文本占位、其他用户和机器人不占位及非白名单群。脚本只汇总进程内计数，不输出消息内容。试运行通过后才将 `BURST_GUARD_DRY_RUN=false`，并用 `--allow-real-delete` 明确允许验收脚本执行真实删除。

掷骰模式下可用同一命令发送三条候选消息，分别验证胜出、未胜和超时。脚本按实际对决结果和超时统计计划删除数，可用 `--minimum-planned` 调整验收下限。

## 开发检查

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy src
uv run pytest
uv run pip-audit --skip-editable
docker compose config --quiet
docker build -t burst-guard:test .
```

核心业务模型位于 `src/burst_guard`：分类器是纯函数；状态服务按群组加锁并在锁内完成抽样状态推进；处理器取得清理请求后才在锁外调用 Telegram API。删除按批处理，`FloodWaitError` 按服务端秒数有限重试，单批失败不会中止后续批次。
