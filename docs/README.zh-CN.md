# tinyagent

[English](../README.md)

一个很小的私人 agent：你在手机上用 **WhatsApp、Telegram 或微信** 跟它说话，它在你自己的机器上，
用你已有的 **Claude / Codex 订阅**（通过官方 CLI 的登录态，不需要 API key）来回答。

- 问答、联网搜索、看图
- **长期记忆**：“记住我对花生过敏” → 以后每次对话都带着
- **定时任务**：“每天早上 8 点给我发天气”“20 分钟后提醒我关火”
- **每日简报**：每天早上一条消息，汇总清单上已过期、今天和未来一周的事、今天的提醒、快到期的资料、昨天的邮件。时间、发到哪个聊天、包含什么都可以在设置页面选，还能加一句固定要求（“顺便报一下天气”）
- **语音消息**：直接说话，不用打字。在你自己的机器上转成文字（可选组件：`pip install "tinyagent-bot[voice]"`），不经过任何语音服务
- **把文件发回给你**：“把保单原件发给我”“那张照片再发一次”，它会把资料库里的原件、你之前发过的文件或它自己生成的文件发到聊天里。只能发它自己几个文件夹里的东西，机器上别的文件发不出去
- **资料库**：把保单、合同的 PDF 或照片发给它并说“存起来”（也可以在设置页面上传）；以后问“我的保险能报销配眼镜吗”“这张账单对不对”，它按文件原文回答。只在你指定的聊天里开放
- **事项清单**：带日期的活动和待办，所有聊天共用一份——“这周有什么事”“回执交了”；邮件摘要里带日期的事情会自动加进来，设置页面里也能查看和勾选
- **共享会话**：两个人（或一个群）共用同一份对话记录、记忆和任务，谁说了什么都记着
- **邮件**：监控多个邮箱，按规则分发到不同聊天——学校通知逐封总结并建提醒，本地新闻每天汇总一次（[设置方法](email.zh-CN.md)）
- **设置页面**：在浏览器里扫码关联、选择聊天、设置权限和邮件，可通过本机、SSH 或 Tailscale 访问
- **不需要公网 IP**：所有聊天软件都是出站连接，机器躲在 Tailscale / NAT 后面即可
- 所有状态在一个目录里，拷走就能迁移

约 4000 行 Python，依赖只有 `neonize`（WhatsApp 协议）和 `croniter`；Telegram、微信、网页和邮件都只用标准库。

## 工作方式

```
WhatsApp ─┐                                   ┌─ 设置页面（本机 / SSH / Tailscale）
Telegram ─┼─(各自的服务器)─▶  tinyagent  ◀────┤
微信     ─┘    只有出站连接       │           └─ 邮箱（IMAP）
                                  │  SQLite：对话 / 记忆 / 任务
                                  ├─▶ claude -p …     每条回复起一次 CLI
                                  └─▶ codex exec …    工具通过 MCP 回写 SQLite
```

每次回复是一次无状态的 CLI 调用：tinyagent 自己保存对话，把最近的记录、记忆和任务列表
拼进提示词。所以同一个会话可以随时在 claude 和 codex 之间切换，一个失败了会自动换另一个。

## 让 agent 帮你装

已经在用 Claude Code 或 Codex？把下面这段话粘贴给它：

```text
帮我在这台机器上安装并配置 tinyagent（PyPI 包名 tinyagent-bot）。
先运行 `uvx tinyagent-bot guide`（没有 uv 就先安装），然后严格按它打印的指南一步步做。
凡是需要我本人操作的地方（登录账号、WhatsApp 配对码、输入密码），停下来告诉我。
```

它会安装软件、检查模型、用一个你在手机上输入的配对码关联 WhatsApp，并配好后台服务。
它遵循的指南是
[`src/tinyagent/guide.md`](https://github.com/xjtuwxg/TinyAgent-bot/blob/main/src/tinyagent/guide.md)。

## 手动安装

需要 Python ≥ 3.11，以及至少一个已登录的 CLI：

```bash
npm i -g @anthropic-ai/claude-code && claude      # 登录 Claude 订阅
npm i -g @openai/codex && codex login             # 登录 ChatGPT 订阅
```

然后（推荐用 uv，它会自带合适的 Python）：

```bash
uv tool install tinyagent-bot      # 或 pipx install tinyagent-bot
tinyagent init                    # 建 ~/.tinyagent 和 config.toml，并检查环境
tinyagent login --phone 13125550123   # 手机上输入配对码；不加 --phone 则扫二维码
tinyagent run
```

常驻运行：

```bash
tinyagent service --install
systemctl --user daemon-reload && systemctl --user enable --now tinyagent
sudo loginctl enable-linger $USER
```

不想碰 WhatsApp 时，可以在终端里直接聊（同一个大脑、同一份数据）：

```bash
tinyagent chat
tinyagent chat -m "记住我的车牌是 ABC123"
```

## 支持的聊天软件

在设置页面里打开其中任意一个，也可以同时开几个。它们共用同一套记忆、提醒和命令，
`/share` 加 `/join` 甚至可以把不同软件里的聊天合并成一个会话。

| | 怎么关联 | 群聊 | 需要知道的 |
| --- | --- | --- | --- |
| **WhatsApp** | 作为“已关联设备”扫码 | 支持 | 使用非官方的客户端库，见“安全边界” |
| **Telegram** | 找 @BotFather 创建机器人，粘贴 token，点一个链接认领 | 支持 | 官方 Bot API。群里的机器人默认只能看到提到它的消息，除非在 @BotFather 里关闭 Group Privacy |
| **微信**（实验性） | 用微信扫码 | 不支持 | 尚未用真实账号验证，且看起来需要中国大陆注册的微信账号（海外版 WeChat 账号会被拒绝）。腾讯官方的机器人服务。机器人只能“回复”：在你最近一条消息后的一天内最多约十条，所以提醒要等你最近发过消息才会送达。仍在逐步开放：扫码后若提示账号不支持该功能，说明尚未对你开放 |

三者都是出站连接，都不需要公网 IP。

## 设置页面

tinyagent 运行时自带一个网页：扫码关联 WhatsApp、开关各个聊天、设置模型权限、配置邮件、
查看它记住了什么，都在这里点，不用改配置文件，也不用记聊天命令。

打开先看到总览：哪些在正常工作一目了然，需要你处理的问题排在最上面，并带一个直达对应页面的按钮；
聊天、邮件、渠道、模型、会话与记忆各有一页。中英文可切换，手机上也能用。

```bash
tinyagent web        # 打印访问地址，其中带有私密的访问口令
```

页面默认只在本机可访问。agent 装在远程机器上时，可以用 SSH 转发
（`ssh -L 8787:127.0.0.1:8787 机器名`），或者只开放给你自己的 Tailscale 设备：

```bash
tinyagent web --listen tailscale
```

每个请求都需要链接里的口令：这个页面能看到对话内容、能放开权限，所以请像对待密码一样对待这个链接。

## 一台机器，多个人用

共用一个 agent 是最简单的：把它放进家庭群，或者让对方给你的 Telegram 机器人发消息后由你打开。
如果某个人需要**自己的** agent——自己的 WhatsApp 或 Telegram、对话、记忆和设置——就添加一个独立的：

```bash
tinyagent instance add ann      # 或在设置页面上点“添加一个 agent”
```

它会启动第二个服务，有自己的数据目录（`~/.tinyagent-ann`）和设置页面，并打印那个页面的链接。
只共用这台机器的模型订阅。`tinyagent instance list` 查看全部；`tinyagent -i ann <命令>` 操作其中一个。

## Docker

```bash
docker compose build
mkdir -p state
# 把宿主机已有的登录态带进去（二选一或都做）：
cp -r ~/.codex state/.codex                       # Codex
echo "CLAUDE_CODE_OAUTH_TOKEN=$(claude setup-token)" >> .env   # Claude，一年有效的订阅 token
docker compose run --rm tinyagent login --phone 13125550123
docker compose up -d
```

所有状态都在 `./state`，迁移时停掉容器、把这个目录拷到新机器即可（各聊天软件的关联也在里面）。

设置页面发布在宿主机自己的 `127.0.0.1:8787`，链接用 `docker compose exec tinyagent tinyagent web` 获取。
同一个容器里不支持多实例（`tinyagent instance add`），需要的话再起一个容器，用另一个 `state` 目录。

## 怎么用

下面以 WhatsApp 为例；Telegram 和微信的命令完全相同，关联方式见上面的“支持的聊天软件”。
这些开关也都可以在设置页面上点，不必发命令。

**用你自己的号码（最简单）**：关联后，打开 WhatsApp 里“给自己发消息”的那个对话，直接说话就行。
回复带 `🤖` 前缀。

**两个人共享**，两种方式：

1. 建一个群，把对方拉进来，你在群里发 `/enable`。之后群里所有消息都被记录，
   带 `@ai` 的消息才会得到回答（`/enable always` 则每条都答）。
2. 各自私聊 agent：一方发 `/share` 得到一个码，另一方发 `/join 码`，两个私聊就共用同一个会话。

如果同一个 WhatsApp 聊天里两个人各自有 agent，每个 agent 只回答自己主人的消息：
它在这个聊天里见过对方的 agent 发言之后，就把对方的消息留给对方的 agent 回答。

**给 agent 一个独立号码**（可选，体验更像加了一个联系人）：用那个号码关联，在 `config.toml`
里写 `owners = ["你的号码"]`。别人第一次来时发 `/start`，你会收到通知，回 `/allow …` 放行。

| 命令 | 作用 |
| --- | --- |
| `/help` `/status` | 帮助、当前状态 |
| `/backend claude\|codex\|auto` | 切换本会话的模型后端 |
| `/memories` `/forget <id>` | 查看、删除记忆 |
| `/tasks` `/cancel <id>` | 查看、取消定时任务 |
| `/new` | 清空上下文（记忆和任务保留） |
| `/topic <名字>` `/topic off` `/topics` | 命名话题，每个话题有独立的上下文 |
| `/share` `/join <码>` `/leave` | 共享会话 |
| `/enable [always]` `/disable` `/allow <id>` `/chats` | 仅主人：在哪些对话里工作 |
| `/docs [on\|off]` | 仅主人：这个对话能不能使用资料库 |

记忆和任务平时不用命令，直接用自然语言说就行。

**一个窗口聊多个话题**：`/topic kvcache` 开启一个有独立上下文的话题，`/topic off` 回到主聊天。
离开话题时会自动生成总结，回来时带上总结和该话题最近的消息，所以昨天的讨论可以接着聊。
记忆和定时任务在所有话题间共享。沉默超过设定时间后会自动回到主聊天，话题本身保留。

**在后台查看**：在主机上运行 `tinyagent sessions` 列出所有会话及其中的聊天；
`tinyagent show <编号>` 查看某个会话的记忆、定时任务和最近的消息。
沉默超过 6 小时后，下一条消息会自动开启新上下文（`config.toml` 里的 `auto_new_hours`，设为 0 关闭）。

## 安全边界

- 只在**你启用过的对话**里工作：你的“给自己发消息”、你发过 `/enable` 的对话、你 `/allow` 的人。
  其余聊天既不回复也不记录。
- 默认给模型的权限很小：Claude 只有联网搜索、抓网页、读文件加上 tinyagent 自己的记忆/任务工具；
  Codex 跑在 `read-only` 沙箱里。要让它能改文件、跑命令，改 `config.toml` 里的
  `[claude] allowed_tools` / `[codex] sandbox`——注意群里的人也能驱使它。
- 资料库里的文件不加密，存在 `~/.tinyagent/docs`；回答问题时用到的内容会像普通消息一样发给模型。
  资料库默认只在你自己的私聊里开放，在别处要你打开（`/docs on`，或设置页面的“资料库”）——
  打开后那个聊天里的每个人都能查。这个开关管的是 agent 自己的资料库工具，不是一堵墙：
  Codex 在任何沙箱模式下都能读这个账户能读的所有文件，所以用 Codex 时，其他已启用聊天里的人
  仍可能让它直接打开这些文件。只在你信得过的人所在的聊天里启用 agent。
- WhatsApp 这一侧用的是非官方的 Web 协议库。个人低频使用一般没事，但它不受 WhatsApp 官方支持，
  理论上有被限制账号的风险；介意的话给 agent 一个单独的号码。

## 配置

`~/.tinyagent/config.toml`（或 `$TINYAGENT_HOME/config.toml`），`tinyagent init` 会生成带注释的默认文件。
常用项：`timezone`、`backend`、`trigger`、`reply_prefix`、`owners`。

## 开发

```bash
uv venv && uv pip install -e '.[dev]' && .venv/bin/pytest
```
