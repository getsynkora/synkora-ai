---
sidebar_position: 5
---

# Deploy a WhatsApp Bot

WhatsApp is useful when the agent needs to meet users in a customer-facing or mobile-first messaging environment.

## Common Use Cases

- customer support
- lead qualification
- order or account assistance
- appointment and follow-up workflows

## Setup Flow

1. Create the target agent
2. Configure WhatsApp Business credentials
3. Add the bot in Synkora
4. Attach it to the agent
5. Validate behavior carefully on real conversation flows

## Webhook Signature

Save the **Meta App Secret** (your Meta app's Basic settings) on the bot. Synkora then refuses any webhook call that
does not carry Meta's `X-Hub-Signature-256` signature, so only Meta can send messages to the bot. Without it, a
warning is logged on every call.

The webhook answers Meta at once and works on the message in the background. A message Meta delivers twice is
answered once, and one sender's messages are answered in order.

## Buttons, Lists and Numbered Options

An agent offers choices by ending its reply with an options block:

```text
What would you like to do?
<options>My Account|New Order|Order History|Support</options>
```

The block is taken out of the text and shown as WhatsApp users expect:

| Options | Shown as |
| --- | --- |
| Up to 3, each up to 20 characters | Reply buttons |
| Up to 10 | A list, opened with **Choose** |
| More than 10, or Meta refuses the message | A numbered list ending "(Reply with the number to select an option)" |

The user can tap an option, or type its number (`2`, `#2`, `option 2`, `٢`, `2️⃣`) or its name. The agent receives
the option's own text (`Order History`), never the bare number. The last reply's options are remembered for 24 hours;
a reply without options clears them. Replies longer than one WhatsApp message are split into several.

Inbound locations reach the agent as `[Shared location: latitude …, longitude …]`. A photo reaches it as its
caption plus a note that the image itself is not available. Audio, video, documents and stickers get a short
"I can only read text, photos and locations" reply.

## Signed-in Senders (MCP tools acting as the user)

This works like a chat widget with identity verification, where your app hands Synkora a signed identity token
and Synkora gives the agent's MCP servers a short-lived user token. On WhatsApp there is no app session, so the bot
gets the identity token from your server itself, for the sender's number as Meta reported it:

1. Create a chat widget for your app with an **identity secret** (or use the one your app already uses).
2. On your server, add an endpoint that takes `POST {"phone": "<sender number>"}` and answers:
   - `{"registered": true, "user_id": "...", "identity_token": "<JWT>"}`, where the JWT is HS256-signed with the
     widget's identity secret and carries `sub` (the user id), `aud` = `synkora-widget:<widget id>`,
     `organization_id`, `iat` and `exp` (at most 7 days); or
   - `{"registered": false}` when no account has that number.
3. On the WhatsApp bot, set the **Identity widget**, the **Identity endpoint** and the header your endpoint expects
   (for example `X-Api-Key`).

For every message, the bot verifies the identity token exactly as for the widget and passes the user's MCP token
to the agent's MCP servers. It caches the identity until shortly before it expires (an unregistered number for one
minute), and tells the agent whether the sender is signed in as host context: `{"channel": "whatsapp",
"signed_in": true}`. The endpoint is called with the same network rules as MCP servers.

## Advice

- keep the first release extremely narrow
- test failure and escalation behavior early
- treat customer-facing automation as a product surface, not just a transport
