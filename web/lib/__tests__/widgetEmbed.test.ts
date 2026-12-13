// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import path from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

/**
 * Runs the real embeddable widget (public/widget.js) in jsdom with fetch mocked,
 * and checks that it speaks the language it is given.
 */

const SOURCE = readFileSync(path.join(__dirname, "../../public/widget.js"), "utf8");

type FetchCall = { url: string; body: Record<string, unknown> | null };

let calls: FetchCall[];
let config: Record<string, unknown>;

const win = window as any;

function loadWidget() {
  delete win.SynkoraWidget;
  (0, eval)(SOURCE);
}

function stubFetch() {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: { body?: string }) => {
      calls.push({ url: String(url), body: init?.body ? JSON.parse(init.body) : null });
      if (String(url).includes("/widgets/config")) {
        return { ok: true, json: async () => config };
      }
      return { ok: false, json: async () => ({}) };
    }),
  );
}

async function settle() {
  await new Promise((resolve) => setTimeout(resolve, 0));
  await new Promise((resolve) => setTimeout(resolve, 0));
}

function init(options: Record<string, unknown> = {}) {
  const widget = win.SynkoraWidget.init({
    widgetId: "w1",
    apiKey: "wk_test",
    apiUrl: "https://api.test/api/v1",
    ...options,
  });
  const shadow = (document.getElementById("snkr-w1") as HTMLElement).shadowRoot as ShadowRoot;
  return { widget, shadow };
}

const text = (shadow: ShadowRoot, id: string) => shadow.getElementById(id)?.textContent?.trim();
const label = (shadow: ShadowRoot, id: string) => shadow.getElementById(id)?.getAttribute("aria-label");

beforeEach(() => {
  calls = [];
  config = { agent_name: "Muse", theme: {}, suggestion_prompts: [] };
  document.body.innerHTML = "";
  document.documentElement.lang = "";
  localStorage.clear();
  stubFetch();
  loadWidget();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("embedded widget language", () => {
  it("speaks English by default", async () => {
    const { shadow } = init();
    await settle();

    expect(label(shadow, "snkr-toggle")).toBe("Open chat");
    expect(text(shadow, "snkr-start-btn")).toBe("Send us a message");
    expect(text(shadow, "snkr-newchat-btn")).toBe("New chat");
    expect(label(shadow, "snkr-send")).toBe("Send");
  });

  it("speaks German when locale is de", async () => {
    const { shadow } = init({ locale: "de" });
    await settle();

    expect(label(shadow, "snkr-toggle")).toBe("Chat öffnen");
    expect(text(shadow, "snkr-start-btn")).toBe("Schreiben Sie uns");
    expect(text(shadow, "snkr-newchat-btn")).toBe("Neuer Chat");
    expect(text(shadow, "snkr-endchat-btn")).toBe("Chat beenden");
    expect(label(shadow, "snkr-send")).toBe("Senden");
    expect(label(shadow, "snkr-close")).toBe("Schließen");
    expect(text(shadow, "snkr-hdr-status")).toBe("Online");
  });

  it("falls back to <html lang> when no locale is given", async () => {
    document.documentElement.lang = "de-AT";
    const { shadow } = init();
    await settle();

    expect(text(shadow, "snkr-newchat-btn")).toBe("Neuer Chat");
    expect(calls.find((c) => c.url.includes("/widgets/config"))?.url).toContain("lang=de-AT");
  });

  it("ignores a locale that is not a language code", async () => {
    const { shadow } = init({ locale: "de; drop table" });
    await settle();

    expect(text(shadow, "snkr-newchat-btn")).toBe("New chat");
    expect(calls.find((c) => c.url.includes("/widgets/config"))?.url).not.toContain("drop");
  });

  it("uses English for a language it does not have", async () => {
    const { shadow } = init({ locale: "fr" });
    await settle();

    expect(text(shadow, "snkr-newchat-btn")).toBe("New chat");
  });

  it("lets the host add a language and reword text; the rest stays English", async () => {
    const { shadow } = init({
      locale: "fr",
      strings: { fr: { send: "Envoyer", new_chat: "Nouvelle discussion" } },
    });
    await settle();

    expect(label(shadow, "snkr-send")).toBe("Envoyer");
    expect(text(shadow, "snkr-newchat-btn")).toBe("Nouvelle discussion");
    expect(text(shadow, "snkr-endchat-btn")).toBe("End chat");
  });

  it("lets the host reword a built-in language", async () => {
    const { shadow } = init({ locale: "de", strings: { de: { send: "Abschicken" } } });
    await settle();

    expect(label(shadow, "snkr-send")).toBe("Abschicken");
    expect(text(shadow, "snkr-newchat-btn")).toBe("Neuer Chat");
  });
});

describe("embedded widget and the API", () => {
  it("asks the server for text in its language", async () => {
    init({ locale: "de" });
    await settle();

    const call = calls.find((c) => c.url.includes("/widgets/config"));
    expect(call?.url).toBe("https://api.test/api/v1/widgets/config?lang=de");
  });

  it("shows the server's translated welcome message and placeholder", async () => {
    config = {
      agent_name: "Muse",
      theme: { welcome_message: "Willkommen!\nWomit können wir helfen?", placeholder: "Frage stellen" },
      suggestion_prompts: [],
    };
    const { shadow } = init({ locale: "de" });
    await settle();

    expect(text(shadow, "snkr-home-greeting")).toContain("Willkommen!");
    expect((shadow.getElementById("snkr-input") as HTMLTextAreaElement).placeholder).toBe("Frage stellen");
  });

  it("falls back to its own German text when the server sends none", async () => {
    const { shadow } = init({ locale: "de" });
    await settle();

    expect(text(shadow, "snkr-home-greeting")).toContain("Hallo");
    expect(text(shadow, "snkr-home-greeting")).toContain("Wie können wir helfen?");
    expect((shadow.getElementById("snkr-input") as HTMLTextAreaElement).placeholder).toBe("Nachricht …");
  });

  it("sends the language with each message", async () => {
    const { widget } = init({ locale: "de" });
    await settle();

    widget._input.value = "Hallo";
    widget._send();
    await settle();

    const chat = calls.find((c) => c.url.endsWith("/widgets/chat"));
    expect(chat?.body?.language).toBe("de");
    expect(chat?.body?.message).toBe("Hallo");
  });

  it("localizes the 'Powered by' link", async () => {
    config = { agent_name: "Muse", theme: { branding_url: "https://example.com" }, suggestion_prompts: [] };
    const { shadow } = init({ locale: "de" });
    await settle();

    const branding = shadow.getElementById("snkr-branding");
    expect(branding?.textContent).toBe("Bereitgestellt von KI");
    expect(branding?.querySelector("a")?.getAttribute("href")).toBe("https://example.com");
  });

  it("keeps an admin-set branding text as written", async () => {
    config = { agent_name: "Muse", theme: { branding_text: "Powered by Acme" }, suggestion_prompts: [] };
    const { shadow } = init({ locale: "de" });
    await settle();

    expect(text(shadow, "snkr-branding")).toBe("Powered by Acme");
  });

  it("shows German error text when sending fails", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (String(url).includes("/widgets/config")) return { ok: true, json: async () => config };
        throw new Error("offline");
      }),
    );
    const { widget, shadow } = init({ locale: "de" });
    await settle();

    widget._input.value = "Hallo";
    widget._send();
    await settle();

    expect(shadow.getElementById("snkr-messages")?.textContent).toContain("Entschuldigung, etwas ist schiefgelaufen");
  });
});

describe("assistant layout", () => {
  const assistantConfig = () => ({
    agent_name: "Muse",
    theme: {
      layout: "assistant",
      assistant_name: "Ask AI",
      badge: "Preview",
      greeting: "Hi {name}, how can I help?",
      disclaimer: "Answers may be wrong.",
      categories: [
        { id: "setup", label: "Set up", icon: "settings" },
        { id: "find", label: "Find", icon: "search" },
      ],
    },
    suggestion_prompts: [
      { title: "How do I add vehicles?", prompt: "How do I add vehicles?", icon: "car", category: "setup" },
      { title: "How do I find a rider?", prompt: "How do I find a rider?", icon: "user", category: "find" },
    ],
  });

  const starters = (shadow: ShadowRoot) =>
    Array.from(shadow.querySelectorAll(".snkr-ai-starter")).map((b) => b.textContent?.trim());

  function answer(widget: any, markdown: string) {
    widget._evt(JSON.stringify({ type: "chunk", content: markdown }));
    widget._finish();
  }

  it("stays classic unless the widget asks for the assistant layout", async () => {
    const { shadow } = init();
    await settle();

    expect(shadow.getElementById("snkr-panel")?.classList.contains("snkr-assistant")).toBe(false);
    expect(shadow.getElementById("snkr-ai-welcome")).toBeNull();
  });

  it("greets the user by first name and lists the starters of the first category", async () => {
    config = assistantConfig();
    const { shadow } = init({ user: { id: "u1", name: "Maya Lindqvist" } });
    await settle();

    expect(shadow.getElementById("snkr-panel")?.classList.contains("snkr-assistant")).toBe(true);
    expect(text(shadow, "snkr-hdr-name")).toBe("Ask AI");
    expect(text(shadow, "snkr-hdr-status")).toBe("Preview");
    expect(shadow.querySelector(".snkr-ai-greet")?.textContent).toBe("Hi Maya, how can I help?");
    expect(text(shadow, "snkr-ai-disclaimer")).toBe("Answers may be wrong.");
    expect(starters(shadow)).toEqual(["How do I add vehicles?"]);
  });

  it("uses the plain greeting when there is no name to fill in", async () => {
    config = assistantConfig();
    const { shadow } = init();
    await settle();

    expect(shadow.querySelector(".snkr-ai-greet")?.textContent).toBe("How can I help?");
  });

  it("switches starters with the category chips", async () => {
    config = assistantConfig();
    const { shadow } = init();
    await settle();

    const find = Array.from(shadow.querySelectorAll<HTMLButtonElement>(".snkr-ai-cat")).find(
      (b) => b.textContent?.trim() === "Find",
    );
    find?.click();

    expect(starters(shadow)).toEqual(["How do I find a rider?"]);
  });

  it("asks a starter question when it is pressed", async () => {
    config = assistantConfig();
    const { shadow } = init();
    await settle();

    shadow.querySelector<HTMLButtonElement>(".snkr-ai-starter")?.click();
    await settle();

    const chat = calls.find((c) => c.url.endsWith("/widgets/chat"));
    expect(chat?.body?.message).toBe("How do I add vehicles?");
    expect((shadow.getElementById("snkr-ai-welcome") as HTMLElement).hidden).toBe(true);
  });

  it("turns links on their own line into action buttons and suggested questions", async () => {
    config = assistantConfig();
    const onNavigate = vi.fn();
    const { widget, shadow } = init({ onNavigate });
    await settle();

    answer(
      widget,
      "A **fleet** is a location.\n\n1. Open `Fleets`.\n2. Press `Add`.\n\n[Open Fleets](/fleets)\n\n- [How do I add vehicles?](#ask)",
    );

    const bubble = shadow.querySelector(".snkr-row.agent .snkr-bubble") as HTMLElement;
    expect(bubble.querySelectorAll("ol > li")).toHaveLength(2);
    expect(bubble.querySelector("code")?.textContent).toBe("Fleets");
    const action = bubble.querySelector<HTMLAnchorElement>(".snkr-ai-action");
    expect(action?.textContent?.trim()).toBe("Open Fleets");
    expect(bubble.querySelector("p a")).toBeNull();

    action?.click();
    expect(onNavigate).toHaveBeenCalledWith("/fleets");

    bubble.querySelector<HTMLButtonElement>(".snkr-ai-q")?.click();
    await settle();
    const chat = calls.find((c) => c.url.endsWith("/widgets/chat"));
    expect(chat?.body?.message).toBe("How do I add vehicles?");
  });

  it("shows what the agent is doing until the answer arrives", async () => {
    config = assistantConfig();
    const { widget, shadow } = init();
    await settle();

    widget._input.value = "Where are my vehicles?";
    widget._send();
    widget._evt(JSON.stringify({ type: "status", content: "📚 Searching knowledge bases..." }));
    widget._evt(JSON.stringify({ type: "tool_status", tool_name: "live_map", status: "started", description: "Checking the live map" }));

    const steps = () => Array.from(shadow.querySelectorAll(".snkr-ai-step"));
    expect(steps().map((s) => s.textContent)).toEqual(["Searching knowledge bases…", "Checking the live map"]);
    expect(steps()[0].classList.contains("done")).toBe(true);
    expect(steps()[1].classList.contains("done")).toBe(false);

    widget._evt(JSON.stringify({ type: "tool_status", tool_name: "live_map", status: "error" }));
    expect(steps()[1].classList.contains("failed")).toBe(true);

    answer(widget, "Your vehicles are on the **Live Map**.");
    // they stay, finished, folded above the answer
    const list = shadow.querySelector(".snkr-ai-col > .snkr-ai-steps") as HTMLElement;
    expect(list.nextElementSibling?.classList.contains("snkr-bubble")).toBe(true);
    expect(steps()[0].classList.contains("done")).toBe(true);
    expect(steps()[1].classList.contains("failed")).toBe(true);
    const toggle = list.querySelector<HTMLButtonElement>(".snkr-ai-steps-toggle");
    expect(toggle?.textContent).toBe("2 steps");
    toggle?.click();
    expect(list.classList.contains("open")).toBe(true);
    expect(toggle?.getAttribute("aria-expanded")).toBe("true");
  });

  it("keeps the steps on screen while the answer streams, and adds later ones to the same list", async () => {
    config = assistantConfig();
    const { widget, shadow } = init();
    await settle();

    widget._input.value = "Which riders failed to pay?";
    widget._send();
    widget._evt(JSON.stringify({ type: "tool_status", tool_name: "find_riders", status: "started", description: "Finding riders with failed payments" }));
    widget._evt(JSON.stringify({ type: "tool_status", tool_name: "find_riders", status: "completed" }));
    widget._evt(JSON.stringify({ type: "chunk", content: "Found 3 riders. " }));

    const steps = () => Array.from(shadow.querySelectorAll(".snkr-ai-step")).map((s) => s.textContent);
    expect(steps()).toEqual(["Finding riders with failed payments"]);
    expect(shadow.querySelector(".snkr-ai-col > .snkr-ai-steps + .snkr-bubble")).not.toBeNull();

    widget._evt(JSON.stringify({ type: "tool_status", tool_name: "trips", status: "started", description: "Checking their last trips" }));
    expect(steps()).toEqual(["Finding riders with failed payments", "Checking their last trips"]);
    expect(shadow.querySelectorAll(".snkr-ai-steps")).toHaveLength(1);

    widget._finish();
    // the next question gets its own list; this one stays above its answer
    widget._input.value = "And yesterday?";
    widget._send();
    widget._evt(JSON.stringify({ type: "tool_status", tool_name: "find_riders", status: "started", description: "Finding yesterday's riders" }));
    expect(shadow.querySelectorAll(".snkr-ai-steps")).toHaveLength(2);
  });

  it("shows a single step as it is, without a fold", async () => {
    config = assistantConfig();
    const { widget, shadow } = init();
    await settle();

    widget._input.value = "How do I assign a pricing plan?";
    widget._send();
    widget._evt(JSON.stringify({ type: "tool_status", tool_name: "internal_load_context_file", status: "started", description: "Reading the dashboard guide" }));
    widget._evt(JSON.stringify({ type: "tool_status", tool_name: "internal_load_context_file", status: "completed" }));
    answer(widget, "Open **Pricing**, then pick the fleet.");

    const step = shadow.querySelector(".snkr-ai-col .snkr-ai-step");
    expect(step?.textContent).toBe("Reading the dashboard guide");
    expect(step?.classList.contains("done")).toBe(true);
    expect(shadow.querySelector(".snkr-ai-steps-toggle")).toBeNull();
  });

  it("shows the same step once when it happens twice in a row", async () => {
    config = assistantConfig();
    const { widget, shadow } = init();
    await settle();

    widget._input.value = "How do I add vehicles?";
    widget._send();
    for (const tool of ["internal_search_available_tools", "internal_list_tool_categories"]) {
      widget._evt(JSON.stringify({ type: "tool_status", tool_name: tool, status: "started", description: "Finding the right tool" }));
      widget._evt(JSON.stringify({ type: "tool_status", tool_name: tool, status: "completed" }));
    }

    const steps = Array.from(shadow.querySelectorAll(".snkr-ai-step"));
    expect(steps.map((s) => s.textContent)).toEqual(["Finding the right tool"]);
    expect(steps[0].classList.contains("done")).toBe(true);
  });

  describe("asking before a change", () => {
    const plan = {
      type: "confirmation_required",
      title: "Block 20 riders",
      steps: ["Set 20 riders to `Blocked`, with the reason `Fraud hold`.", "Add a review flag to each rider."],
      confirm_label: "Block 20 riders",
    };

    async function proposed() {
      config = assistantConfig();
      const { widget, shadow } = init();
      await settle();
      widget._input.value = "Block all 20 and flag for review";
      widget._send();
      widget._evt(JSON.stringify({ type: "chunk", content: "This changes **20 rider accounts**. Check it before I go ahead:" }));
      widget._evt(JSON.stringify(plan));
      widget._finish();
      calls = [];
      return { widget, shadow, card: shadow.querySelector(".snkr-ai-plan") as HTMLElement };
    }

    it("shows the agent's title, steps and confirm label on a card", async () => {
      const { card } = await proposed();

      expect(card.querySelector("strong")?.textContent).toBe("Block 20 riders");
      expect(Array.from(card.querySelectorAll(".snkr-ai-plan-text")).map((s) => s.textContent)).toEqual([
        "Set 20 riders to Blocked, with the reason Fraud hold.",
        "Add a review flag to each rider.",
      ]);
      expect(card.querySelectorAll(".snkr-ai-plan-text code")).toHaveLength(2);
      expect(card.querySelector(".snkr-ai-plan-yes")?.textContent).toBe("Block 20 riders");
      expect(card.querySelector(".snkr-ai-plan-no")?.textContent).toBe("Cancel");
    });

    it("confirms without a chat bubble and ticks each step off as it is done", async () => {
      const { widget, shadow, card } = await proposed();
      const userRows = shadow.querySelectorAll(".snkr-row.user").length;

      card.querySelector<HTMLButtonElement>(".snkr-ai-plan-yes")?.click();
      const tracker = widget._plan;
      await settle();

      expect(calls.find((c) => c.url.endsWith("/widgets/chat"))?.body?.message).toBe("Confirmed: Block 20 riders");
      expect(shadow.querySelectorAll(".snkr-row.user")).toHaveLength(userRows);
      expect(card.querySelector(".snkr-ai-plan-foot")?.textContent).toBe("Confirmed");
      expect(card.querySelector(".snkr-ai-plan-actions")).toBeNull();

      // the run that carries out the plan (the mocked request ended at once, so replay it as a live run)
      widget._busy(true);
      widget._plan = tracker;
      const steps = card.querySelectorAll(".snkr-ai-plan-step");
      widget._evt(JSON.stringify({ type: "tool_status", tool_name: "block_riders", status: "started", description: "Set 20 riders to Blocked, with the reason Fraud hold" }));
      expect(steps[0].classList.contains("running")).toBe(true);
      widget._evt(JSON.stringify({ type: "tool_status", tool_name: "block_riders", status: "completed" }));
      expect(steps[0].classList.contains("done")).toBe(true);
      expect(steps[0].querySelector(".snkr-ai-plan-state")?.textContent).toBe("Done");
      expect(steps[1].classList.contains("done")).toBe(false);

      // the agent numbers the call by plan step, in its own words
      widget._evt(JSON.stringify({ type: "tool_status", tool_name: "flag_riders", status: "started", description: "2. Flagging them for review" }));
      widget._evt(JSON.stringify({ type: "tool_status", tool_name: "flag_riders", status: "completed" }));
      expect(steps[1].classList.contains("done")).toBe(true);
      expect(card.querySelector<HTMLElement>(".snkr-ai-plan-bar i")?.style.transform).toBe("scaleX(1)");
    });

    it("cancels without making the change", async () => {
      const { shadow, card } = await proposed();

      card.querySelector<HTMLButtonElement>(".snkr-ai-plan-no")?.click();
      await settle();

      expect(calls.find((c) => c.url.endsWith("/widgets/chat"))?.body?.message).toBe("Cancelled: Block 20 riders");
      expect(card.classList.contains("is-cancelled")).toBe(true);
      expect(card.querySelector(".snkr-ai-plan-foot")?.textContent).toBe("Cancelled");
      expect(shadow.querySelector(".snkr-ai-plan-bar")?.hasAttribute("hidden")).toBe(true);
    });
  });

  describe("history", () => {
    const sessions = [
      { id: "c2", first_message: "How do I top up?", last_activity_at: new Date().toISOString(), status: "active" },
      { id: "c1", first_message: "I was charged twice", last_activity_at: new Date(Date.now() - 2 * 86400000).toISOString(), status: "closed" },
    ];
    const urls: string[] = [];

    beforeEach(() => {
      urls.length = 0;
      vi.stubGlobal(
        "fetch",
        vi.fn(async (url: string) => {
          const u = String(url);
          urls.push(u);
          if (u.includes("/widgets/config")) return { ok: true, json: async () => config };
          if (u.includes("/widgets/sessions")) return { ok: true, json: async () => ({ success: true, data: { sessions } }) };
          if (u.includes("conversation_id=c1")) {
            return {
              ok: true,
              json: async () => ({
                data: {
                  conversation_id: "c1",
                  messages: [
                    { role: "USER", content: "I was charged twice" },
                    { role: "ASSISTANT", content: "Open the trip and tap **Contact support**." },
                  ],
                },
              }),
            };
          }
          return { ok: true, json: async () => ({ data: { messages: [] } }) };
        }),
      );
    });

    it("has no history button for a visitor who is not signed in", async () => {
      config = assistantConfig();
      const { shadow } = init();
      await settle();

      expect(shadow.getElementById("snkr-ai-hist")).toBeNull();
    });

    it("lists the user's past chats and opens the one picked", async () => {
      config = assistantConfig();
      const { widget, shadow } = init({ user: { id: "u1", name: "Maya" } });
      await settle();
      widget.conversationId = "c2";

      (shadow.getElementById("snkr-ai-hist") as HTMLElement).click();
      await settle();

      expect(shadow.getElementById("snkr-hist-overlay")?.classList.contains("open")).toBe(true);
      const items = Array.from(shadow.querySelectorAll("#snkr-hist-overlay-body .snkr-hist-ol-item"));
      expect(items.map((i) => i.querySelector(".snkr-hist-ol-preview")?.textContent)).toEqual([
        "How do I top up?",
        "I was charged twice",
      ]);
      expect(items[0].classList.contains("is-current")).toBe(true);
      expect(items[1].querySelector(".snkr-hist-ol-time")?.textContent).toBe("2d ago");

      (items[1] as HTMLElement).click();
      await settle();

      expect(shadow.getElementById("snkr-hist-overlay")?.classList.contains("open")).toBe(false);
      expect(urls.some((u) => u.includes("conversation_id=c1") && u.includes("external_user_id=u1"))).toBe(true);
      expect(widget.conversationId).toBe("c1");
      expect(shadow.querySelector(".snkr-row.user .snkr-bubble")?.textContent).toBe("I was charged twice");
      expect(shadow.querySelector(".snkr-row.agent .snkr-bubble strong")?.textContent).toBe("Contact support");
    });
  });

  it("keeps a link inside a sentence as a link", async () => {
    config = assistantConfig();
    const { widget, shadow } = init();
    await settle();

    answer(widget, "See [the guide](https://example.com/guide) for more.");

    const bubble = shadow.querySelector(".snkr-row.agent .snkr-bubble") as HTMLElement;
    expect(bubble.querySelector(".snkr-ai-action")).toBeNull();
    expect(bubble.querySelector("p a")?.getAttribute("href")).toBe("https://example.com/guide");
  });
});

describe("an expired visitor session", () => {
  it("is dropped and the message sent again as a new conversation", async () => {
    const sent: Record<string, unknown>[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: { body?: string }) => {
        if (String(url).includes("/widgets/config")) return { ok: true, json: async () => config };
        const body = JSON.parse(init?.body || "{}");
        sent.push(body);
        if (body.session_token) return { ok: false, status: 403, text: async () => "Invalid anonymous session" };
        return { ok: false, status: 500, text: async () => "" };
      }),
    );
    localStorage.setItem("snkr_session_token_w1", "expired-token");
    const { widget } = init();
    await settle();
    widget.conversationId = "old-conversation";

    widget._input.value = "Hello again";
    widget._send();
    await settle();
    await settle();

    expect(sent).toHaveLength(2);
    expect(sent[0]).toMatchObject({ session_token: "expired-token", conversation_id: "old-conversation" });
    expect(sent[1].session_token).toBeUndefined();
    expect(sent[1].conversation_id).toBeUndefined();
    expect(localStorage.getItem("snkr_session_token_w1")).toBeNull();
  });
});

describe("first paint", () => {
  it("draws neither layout until the widget's settings arrive", async () => {
    let answer: (value: unknown) => void = () => {};
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) =>
        String(url).includes("/widgets/config")
          ? new Promise((resolve) => { answer = resolve; })
          : Promise.resolve({ ok: false, json: async () => ({}) }),
      ),
    );
    const { shadow } = init();
    const host = document.getElementById("snkr-w1") as HTMLElement;

    expect(host.classList.contains("snkr-pending")).toBe(true);

    answer({ ok: true, json: async () => ({ agent_name: "Muse", theme: { layout: "assistant" }, suggestion_prompts: [] }) });
    await settle();
    await settle();

    expect(host.classList.contains("snkr-pending")).toBe(false);
    expect(shadow.getElementById("snkr-panel")?.classList.contains("snkr-assistant")).toBe(true);
  });

  it("draws the default layout when the settings cannot be loaded", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => { throw new Error("offline"); }));
    init();
    await settle();

    expect((document.getElementById("snkr-w1") as HTMLElement).classList.contains("snkr-pending")).toBe(false);
  });
});

describe("launcher and embedding", () => {
  const toggleShown = (shadow: ShadowRoot) => (shadow.getElementById("snkr-toggle") as HTMLElement).style.display !== "none";
  const panelOpen = (shadow: ShadowRoot) => shadow.getElementById("snkr-panel")?.classList.contains("open");

  it("shows the bubble by default", async () => {
    const { shadow } = init();
    await settle();

    expect(toggleShown(shadow)).toBe(true);
  });

  it("hides the bubble when the widget's launcher is none, and the host opens it", async () => {
    config = { agent_name: "Muse", theme: { launcher: "none" }, suggestion_prompts: [] };
    const { shadow } = init();
    await settle();

    expect(toggleShown(shadow)).toBe(false);
    win.SynkoraWidget.toggle("w1");
    expect(panelOpen(shadow)).toBe(true);
    expect(win.SynkoraWidget.isOpen("w1")).toBe(true);

    // a click elsewhere on the page (e.g. the host's own button) does not close it
    document.body.click();
    expect(panelOpen(shadow)).toBe(true);
  });

  it("lets the page override the server's launcher", async () => {
    config = { agent_name: "Muse", theme: { launcher: "none" }, suggestion_prompts: [] };
    const { shadow } = init({ launcher: "bubble" });
    await settle();

    expect(toggleShown(shadow)).toBe(true);
  });

  it("draws the panel inside the host's element and reports closing", async () => {
    const box = document.createElement("div");
    box.id = "ask-ai-box";
    document.body.appendChild(box);
    const onOpenChange = vi.fn();
    win.SynkoraWidget.init({
      widgetId: "w1",
      apiKey: "wk_test",
      apiUrl: "https://api.test/api/v1",
      container: "ask-ai-box",
      onOpenChange,
    });
    await settle();

    const host = box.querySelector("#snkr-w1") as HTMLElement;
    const shadow = host.shadowRoot as ShadowRoot;
    expect(shadow.getElementById("snkr-panel")?.classList.contains("snkr-embedded")).toBe(true);
    expect(toggleShown(shadow)).toBe(false);
    expect(panelOpen(shadow)).toBe(true);

    (shadow.getElementById("snkr-close") as HTMLButtonElement).click();
    expect(onOpenChange).toHaveBeenLastCalledWith(false);
  });
});

describe("host pages", () => {
  const pages = [
    { path: "/fleets", title: "Fleets", description: "Operating locations" },
    { path: "https://evil.example", title: "Not a page" },
  ];

  function assistant() {
    config = { agent_name: "Muse", theme: { layout: "assistant" }, suggestion_prompts: [] };
  }

  it("sends the valid pages with each message", async () => {
    assistant();
    const { widget } = init({ pages });
    await settle();

    widget._ask("Where are my fleets?");
    await settle();

    const chat = calls.find((c) => c.url.endsWith("/widgets/chat"));
    expect(chat?.body?.pages).toEqual([{ path: "/fleets", title: "Fleets", description: "Operating locations" }]);
  });

  it("makes buttons only for listed pages", async () => {
    assistant();
    const { widget, shadow } = init({ pages });
    await settle();

    widget._evt(JSON.stringify({ type: "chunk", content: "Open it here.\n\n[Open Fleets](/fleets)\n\n[Open Secret](/admin/secret)\n\nOr see [billing](/billing) first." }));
    widget._finish();

    const bubble = shadow.querySelector(".snkr-row.agent .snkr-bubble") as HTMLElement;
    expect(Array.from(bubble.querySelectorAll(".snkr-ai-action")).map((a) => a.textContent?.trim())).toEqual(["Open Fleets"]);
    expect(bubble.textContent).not.toContain("Open Secret");
    expect(bubble.querySelector('a[href="/billing"]')).toBeNull();
    expect(bubble.textContent).toContain("Or see billing first.");
  });

  it("lets the host replace the pages", async () => {
    assistant();
    const { widget } = init({ pages });
    await settle();

    win.SynkoraWidget.setPages("w1", [{ path: "/riders", title: "Riders" }]);
    widget._ask("Find a rider");
    await settle();

    const chat = calls.find((c) => c.url.endsWith("/widgets/chat"));
    expect(chat?.body?.pages).toEqual([{ path: "/riders", title: "Riders", description: "" }]);
  });

  it("keeps every in-app link when the host gives no pages", async () => {
    assistant();
    const { widget, shadow } = init();
    await settle();

    widget._evt(JSON.stringify({ type: "chunk", content: "[Open Fleets](/fleets)" }));
    widget._finish();

    expect(shadow.querySelector(".snkr-ai-action")?.textContent?.trim()).toBe("Open Fleets");
  });
});
