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

## Webhook URL and Verify Token

Every bot has its own callback URL, which contains the bot's ID:

```
https://<your-synkora-host>/api/v1/whatsapp-bots/<bot_id>/webhook
```

Synkora shows it, with a copy button, on the bot's page right after you create the bot. The verify token is
generated for you (or click **Generate** for a new one). In your Meta app, open WhatsApp → Configuration → Webhook,
paste the callback URL and the verify token, click **Verify and save**, then subscribe to the `messages` field.
A wrong verify token is answered with HTTP 403.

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

**Asking for a location.** An agent that needs the user's location ends its reply with `<request_location/>`:

```text
Please share your location so I can find the nearest store.
<request_location/>
```

The reply is sent with WhatsApp's **Send location** button; one tap opens the location picker on the user's phone.
An options block in the same reply follows as its own message. If Meta refuses the button, the text is sent with
how to share a location instead ("tap 📎 (or +) → Location → Send your current location").

Inbound locations reach the agent as `[Shared location: latitude …, longitude …]`. Audio, video, documents and
stickers get a short "I can only read text, photos and locations" reply.

**Photos.** The bot downloads a photo from Meta (only Meta's media hosts, images only, at most 10 MB), stores it in
the tenant's file storage, and the agent reads its caption plus a link valid for 15 minutes:
`[Photo received. To give it to a tool that needs the photo, pass this link (valid for 15 minutes): https://…]`.
The agent passes that link to an MCP tool that needs the photo (for example a delivery or damage check); the model
never needs the image itself. Without file storage the agent is told the image is not available. An MCP server
that accepts these links should only download them from your storage's host.

## Signed-in Senders (MCP tools acting as the user)

This works like a chat widget with identity verification, where your app hands Synkora a signed identity token
and Synkora gives the agent's MCP servers a short-lived user token. On WhatsApp there is no app session, so the bot
gets the identity token from your server itself, for the sender's number as Meta reported it:

1. Create a chat widget for your app with an **identity secret** (or use the one your app already uses).
2. On your server, add an endpoint that takes `POST {"phone": "<sender number>"}` and answers:
   - `{"registered": true, "user_id": "...", "identity_token": "<JWT>"}`, where the JWT is HS256-signed with the
     widget's identity secret and carries `sub` (the user id), `aud` = `synkora-widget:<widget id>`,
     `organization_id`, `iat` and `exp` (at most 7 days); or
   - `{"registered": false}` when no account has that number; or
   - `{"registered": false, "user_id": "...", "identity_token": "<JWT>"}`: a provisional identity for the number
     itself, so that your tools can act for that number before it has an account (for example a sign-up tool).
     The agent then gets the MCP token too, with `signed_in: false, verified_number: true`. Provisional identities
     are asked for again after a minute, so a sender who just signed up is recognised quickly.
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
