# Email

[中文](email.zh-CN.md)

tinyagent can watch one or more mailboxes and send what matters to your chats. A **rule**
says which mail it wants, where it goes and how:

| | Example: school | Example: local news |
| --- | --- | --- |
| From mailbox | the family's shared box | your own Gmail |
| Sender / subject contains | `@school.org` | subject `Riverside` |
| Send to | the family group | your own chat |
| How | each email, as it arrives | one digest a day, at 07:30 |
| Written as | what needs doing, with reminders | a news briefing |

Mail that no rule asks for is looked at by its headers only: it is never downloaded in full
and never shown to a model.

## Setting it up

Everything is on the settings page (`tinyagent web`), in the **Email** card.

1. **Add a mailbox.** For Gmail, turn on 2-Step Verification and create an *app password* at
   <https://myaccount.google.com/apppasswords>. It is a 16-letter code shown once, **not the
   account's login password** — the login password fails with `AUTHENTICATION FAILED`. Enter
   the address and the app password, then *Test sign-in*.
2. **Add a rule.** Pick the mailbox (or any), name the senders or subject words, choose the
   chat, and choose *each email* or *one digest a day*. The chat has to be switched on first.
3. **Switch Email on** with the toggle at the top of the card.

Only mail arriving after a mailbox is first checked is handled; the existing mail is not
replayed. Progress is stored, so restarts neither lose nor repeat mail. `tinyagent mail` on the
machine signs in to every mailbox and shows which rule its newest messages would go to.

In a chat, `/mail` shows where mail goes, `/mail here <rule>` points a rule at that chat and
`/mail off <rule>` stops it.

## Your own mailbox, or a separate one?

- **A separate mailbox you forward to** is the careful choice for anything shared: the agent
  never touches a personal inbox, several people can forward to the same place, and the same
  email forwarded twice is posted once. In Gmail: Settings → *Forwarding and POP/IMAP* → *Add a
  forwarding address*, then a filter (*Show search options* → *From* → *Create filter* →
  *Forward it to*). Leave *Disable forwarding* selected, or everything is forwarded.
- **Your own mailbox directly** is simpler when the mail is only for you. Give its rules
  senders or subject words: a rule with an empty filter takes *every* email in that mailbox.

## How rules are matched

The first rule in the list that matches takes the email. Inside one rule:

- the email has to be in the rule's mailbox, unless the rule says any mailbox;
- several words in one box are alternatives: `Riverside, Brookfield` means either;
- when both the sender box and the subject box are filled in, the rule says whether **both**
  must match or **either** is enough; a box left empty asks for nothing;
- *but not if the subject contains* always wins: an email with one of those words is skipped
  by this rule, whatever else matches.

Matching ignores upper and lower case. For anything these cannot express, use two rules that
point at the same chat.

## What is posted

Each email:

```
📧 3rd Grade Field Trip - Permission Slip Due
From: Lincoln Elementary <office@lincoln.example.org>

Grade 3 visits the Field Museum on Thu Dec 31, buses 8:45–2:30.
Signed slip and $12 due Tue Dec 29. Sack lunch, red class T-shirt.
📎 permission_slip.pdf

⏰ Reminder set for 2026-12-28 18:00: slip and $12 due tomorrow
```

A daily digest groups what belongs together and merges emails that report the same thing:

```
📰 Riverside — 5 emails

*Library* The board approved the $2.1M renovation 5–1; the youth area closes for ten weeks from March.
*Parking* The overnight snow ban applies at 2 inches or more; cars may be ticketed $50.
…
```

A digest goes out once a day at its time, if anything arrived. *Send digest now* on the rule
posts whatever is waiting. Reminders are created only by *each email* rules written as
*what needs doing*; `/tasks` lists them and `/cancel <id>` removes one.

## Safety

Anyone can send mail to a mailbox, so email is treated as untrusted:

- the model reading email has no tools, no web access and no network;
- it only proposes reminders — tinyagent validates and creates them;
- only the summary is added to the conversation, never the raw email.

A summary can still be wrong, and a reminder can be missed or misdated. For anything that
matters, read the original. Mailbox passwords are kept in `mail.json` in the data directory,
readable only by you.
