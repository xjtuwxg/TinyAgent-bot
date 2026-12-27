# 邮件摘要

[English](email.md)

tinyagent 可以盯着一个邮箱，把每封新邮件总结成几行发到指定的聊天里，
并为其中的截止日期和活动自动建提醒。典型用法：学校邮件发到家庭群。

## 推荐的搭法

给 agent 一个**专用邮箱**，把邮件转发给它。这样 agent 碰不到你的私人邮箱，
几个人可以转发到同一处，同一封邮件被转发两次也只发一条。

```
学校 ──▶ 你的邮箱 ──(转发规则)──▶ agent 的邮箱 ──(IMAP，出站连接)──▶ tinyagent ──▶ 群
```

## 步骤（Gmail）

1. **给 agent 注册一个 Gmail。** 开启两步验证，然后在
   <https://myaccount.google.com/apppasswords> 创建一个“应用专用密码”。
   它是一串 16 位字母，只显示一次，**不是邮箱的登录密码**——用登录密码会报
   `AUTHENTICATIONFAILED`。打不开这个页面通常是两步验证还没开。
2. **把学校邮件转发过去。** 在父母各自的 Gmail 里操作（需要电脑浏览器，手机 App 里没有这些设置）：
   - 设置 → “转发和 POP/IMAP” → “添加转发地址”，填 agent 的邮箱。Gmail 会往 agent 的邮箱
     发一封确认邮件，登录那个邮箱点确认链接。
   - 这一页保持选中“停用转发”——“转发收到的邮件副本”是转发全部邮件，不要选。
   - 搜索框右侧点“显示搜索选项”，发件人填 `@学校域名`（多个用 `OR` 连接），点“创建过滤器”，
     勾选“转发给”并选 agent 的地址。

   规则只对新邮件生效。个别邮件也可以手动转发到 agent 的邮箱，此时摘要里的发件人会显示为你自己。
3. **配置 tinyagent。** 在 `~/.tinyagent/config.toml` 里加上下面这段，并对该文件执行 `chmod 600`：

   ```toml
   [mail]
   enabled = true
   user = "agent 的邮箱@gmail.com"
   password = "应用专用密码"
   language = "Chinese"          # 可选；默认用邮件本身的语言
   senders = []                  # 可选，例如 ["@yourschool.org"]
   ```

4. **检查：** `tinyagent mail` 会登录并列出最新的几封邮件标题，不会发任何东西。
5. **指定聊天。** 在 WhatsApp 群里先发一次 `/enable`，再发 `/mail here`。
6. **重启：** `systemctl --user restart tinyagent`。

只有首次检查之后到达的邮件才会被发送，邮箱里已有的不会补发。之后可以往 agent 的邮箱
发一封带日期的测试邮件，两三分钟内群里应出现摘要。收信进度记在数据库里，重启服务不会漏发或重发。
`/mail off` 停止发送，`/mail` 查看状态。

## 发出来的样子

```
📧 3rd Grade Field Trip - Permission Slip Due
From: Lincoln Elementary <office@lincoln.example.org>

三年级 12月31日（周四）参观 Field Museum，校车 8:45 出发，14:30 前返回。
12月29日（周二）前交签字同意书和 $12。自带午餐，穿红色班级 T 恤。
📎 permission_slip.pdf

⏰ Reminder set for 2026-12-28 18:00: 明天截止：交同意书和 $12
```

提醒就是普通的定时任务：`/tasks` 查看，`/cancel <编号>` 取消。
只想要摘要的话设 `reminders = false`。

## 安全

任何人都能往一个邮箱发信，所以邮件被当作不可信内容：

- 读邮件的模型没有任何工具，不能联网；
- 它只能“提议”提醒，由 tinyagent 校验后创建；
- 进入对话记录的只有摘要，原始邮件不会进去。

摘要仍可能出错，提醒也可能漏掉或日期不对。重要的事请看原邮件。
