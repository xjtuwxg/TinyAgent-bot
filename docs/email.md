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
   *app password* at <https://myaccount.google.com/apppasswords>. It is a 16-letter code shown
   once, **not the account's login password** — the login password fails with
   `AUTHENTICATIONFAILED`. If the page is unavailable, 2-Step Verification is usually still off.
2. **Forward school mail to it.** In each parent's Gmail, in a desktop browser (the phone app
   has no such settings):
   - Settings → *Forwarding and POP/IMAP* → *Add a forwarding address*, enter the agent's
     address. Gmail emails a confirmation to the agent's mailbox; sign in there and confirm.
   - Leave *Disable forwarding* selected on that page — *Forward a copy of incoming mail*
     forwards everything.
   - Click *Show search options* in the search box, put `@yourschool.org` in *From* (join
     several with `OR`), *Create filter*, tick *Forward it to* and choose the agent's address.

   Filters apply to new mail only. You can also forward a single email by hand; the summary
   then shows you as the sender.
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
To try it, send the agent's mailbox a test email with a date in it: a summary should reach the
chat within a few minutes. Progress is stored in the database, so restarts neither lose nor
repeat mail.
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
