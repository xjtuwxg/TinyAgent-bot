# Email summaries

[中文](email.zh-CN.md)

tinyagent can watch a mailbox and post a short summary of every new email to one chat,
creating reminders for the deadlines and events it finds. The typical use: school emails
for two parents, delivered to a family WhatsApp group.

## How it is meant to be set up

Give the agent **its own mailbox** and forward to it. The agent never touches your personal
inbox, several people can forward to the same place, and the same email forwarded twice is
posted once.

```
school ──▶ your inbox ──(forwarding filter)──▶ agent's mailbox ──(IMAP, outbound)──▶ tinyagent ──▶ group
```

## Steps (Gmail)

1. **Create a Gmail account for the agent.** Turn on 2-Step Verification, then create an
   *app password* at <https://myaccount.google.com/apppasswords>.
2. **Forward school mail to it.** In each parent's Gmail: Settings → *Forwarding and POP/IMAP*
   → *Add a forwarding address* (Gmail emails a confirmation code to the agent's mailbox).
   Then Settings → *Filters* → *Create a new filter*, `From: @yourschool.org`, action
   *Forward it to* the agent's address.
3. **Configure tinyagent.** Add to `~/.tinyagent/config.toml`, then `chmod 600` the file:

   ```toml
   [mail]
   enabled = true
   user = "the-agent@gmail.com"
   password = "the app password"
   language = "Chinese"          # optional; default is the email's language
   senders = []                  # optional, e.g. ["@yourschool.org"]
   ```

4. **Check it:** `tinyagent mail` logs in and lists the newest subjects without posting anything.
5. **Pick the chat.** In the WhatsApp group, send `/enable` once, then `/mail here`.
6. **Restart:** `systemctl --user restart tinyagent`.

Only mail arriving after the first check is posted; the existing mailbox is not replayed.
`/mail off` stops posting, `/mail` shows the state.

## What is posted

```
📧 3rd Grade Field Trip - Permission Slip Due
From: Lincoln Elementary <office@lincoln.example.org>

Grade 3 visits the Field Museum on Thu Dec 31, buses 8:45–2:30.
Signed slip and $12 due Tue Dec 29. Sack lunch, red class T-shirt.
📎 permission_slip.pdf

⏰ Reminder set for 2026-12-28 18:00: slip and $12 due tomorrow
```

Reminders are ordinary scheduled tasks: `/tasks` lists them, `/cancel <id>` removes one.
Set `reminders = false` to get summaries only.

## Safety

Anyone can send mail to a mailbox, so email is treated as untrusted:

- the model reading an email has no tools, no web access and no network;
- it only proposes reminders — tinyagent validates and creates them;
- only the summary is added to the conversation, never the raw email.

A summary can still be wrong, and a reminder can be missed or misdated. For anything that
matters, read the original.
