---
sidebar_position: 1
---

# Embed the Web Widget

The Synkora widget is the fastest way to put an agent on a website or customer portal.

## What You Need

- a running Synkora instance
- a configured widget in the dashboard
- the widget ID and widget API key

## Basic Embed

```html
<script src="https://your-instance.com/widget.js"></script>
<script>
  SynkoraWidget.init({
    widgetId: "your-widget-id",
    apiKey: "swk_...",
  });
</script>
```

## With Identified User

```html
<script src="https://your-instance.com/widget.js"></script>
<script>
  SynkoraWidget.init({
    widgetId: "your-widget-id",
    apiKey: "swk_...",
    user: {
      id: "usr_123",
      name: "Alice",
      email: "alice@example.com",
      orgId: "acme",
    },
  });
</script>
```

## With Identity Verification

If identity verification is enabled on the widget, your server must compute `userHash` and pass it to the browser. Do not compute it in frontend code.

```html
<script src="https://your-instance.com/widget.js"></script>
<script>
  SynkoraWidget.init({
    widgetId: "your-widget-id",
    apiKey: "swk_...",
    user: { id: "usr_123", orgId: "acme" },
    userHash: "{{ server_computed_hash }}",
  });
</script>
```

## Page Context Awareness

Tell the agent what the visitor is currently looking at, so questions like "is
this overdue?" or "what's this user's plan?" don't need to be spelled out.
`page_context` is free-form — use whatever shape fits your domain.

```html
<script>
  SynkoraWidget.init({ widgetId: "your-widget-id", apiKey: "swk_..." });

  SynkoraWidget.setContext("your-widget-id", {
    entity_type: "invoice",
    invoice_id: "INV-88213",
    customer_name: "Acme Rockets",
    amount_due: "$4,250.00",
    status: "overdue",
  });
</script>
```

- Call `setContext` again whenever the visitor navigates to a new record or page —
  it **replaces** the previous value, it does not merge.
- On single-page apps, the widget automatically resets context back to a
  `{url, title}` baseline whenever it detects client-side navigation
  (`pushState`/`replaceState`/`popstate`/`hashchange`), so stale context never
  leaks onto an unrelated page even if you forget to clear it.
- Call `SynkoraWidget.clearContext("your-widget-id")` to explicitly reset back to
  the baseline (e.g. when leaving a record page for a generic one).
- Context is capped at ~500 bytes serialized; oversized payloads are silently
  dropped for that message rather than failing the request.
- This is purely situational awareness for the agent's answers — it does not let
  the widget take actions on your app. Actions still go through your own MCP
  server/tool integration, which the agent already connects to separately.

## Language

English, German and French are built in. By default the widget follows the page's
`<html lang="...">`, then the visitor's browser language. Set it explicitly with
`locale`:

```html
<script>
  SynkoraWidget.init({ widgetId: "your-widget-id", apiKey: "swk_...", locale: "de" });
</script>
```

The language does three things:

- **Fixed text** (buttons, menus, errors, time labels) switches to it.
- **Widget text** (title, welcome message, placeholder, agent description,
  suggested prompts, privacy text) is loaded in that language. Add it in the
  dashboard under the widget's **Translations**. Anything you leave blank uses
  the default text.
- **Agent replies** default to that language. If the visitor writes in another
  one, the agent follows them.

For another language, or to reword some text, pass `strings`. Anything you leave
out is English:

```js
SynkoraWidget.init({
  widgetId: "your-widget-id",
  apiKey: "swk_...",
  locale: "es",
  strings: { es: { send: "Enviar", new_chat: "Nueva conversación" } },
});
```

The keys are the English table at the top of `widget.js` (`STRINGS.en`). The
language is read when the widget starts. To switch it afterwards, reload the
widget with the new `locale`. Right-to-left layout (Arabic, Hebrew) is not
supported yet.

## Agent Routing

Widgets can route different organizations to different agents when:

- agent routing is enabled on the widget
- a `user.orgId` is provided
- routes are configured in Synkora

## Plan Usage For Account Owners

People who chat through a widget are told nothing about your workspace's plan: when it is used up they only see that the assistant cannot reply right now.

You can let some of them see it, for example the owner of a customer account who pays for the assistant. This works in the assistant layout.

1. On your server, add the claim `"view_usage": true` to that user's identity token (the JWT you sign with the widget's identity secret, next to `sub`, `aud`, `iat` and `exp`). Leave it out for everyone else.
2. Pass `onUpgrade` if you have a page where they can change the plan.

```html
<script>
  SynkoraWidget.init({
    widgetId: "your-widget-id",
    apiKey: "swk_...",
    user: { id: "usr_123", orgId: "acme" },
    identityToken: "{{ server_signed_token }}",
    onUpgrade: () => router.push("/billing"),
  });
</script>
```

A user with the claim gets:

- a ring under the message box with the share of the plan that is used
- the details on a press: questions remaining, and when the allowance renews
- a message in the conversation when the plan is used up, in place of the neutral one
- an **Upgrade** button on both, when `onUpgrade` is given

The numbers are those of the allowance the widget's agent draws on: its message pool when the plan has pools, otherwise the credit balance divided by the price of one chat. The server checks the claim on every request, so a user without it cannot read the numbers by calling the API directly.

## Operational Advice

- start anonymous if you only need public website chat
- enable identity verification for customer or account-specific use cases
- use org-based routing when one widget must serve many customer workspaces
