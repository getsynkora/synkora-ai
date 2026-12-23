// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import path from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

/**
 * Runs the real embeddable widget (public/widget.js) in jsdom and checks the charts it draws
 * under an answer: from the stream, from a saved conversation and from this browser's history.
 */

const SOURCE = readFileSync(path.join(__dirname, "../../public/widget.js"), "utf8");
const win = window as any;

let config: Record<string, unknown>;
let history: Record<string, unknown>[];

const MONTHS = ["Dec 25", "Jan 26", "Feb 26"];

function chart(extra: Record<string, unknown> = {}) {
  return {
    type: "chart",
    chart: {
      title: "Activation rate by month",
      chart_type: "bar",
      label_title: "Month",
      suffix: "%",
      data: { labels: MONTHS, datasets: [{ label: "Activation rate", data: [60.7, 58.2, 50] }] },
      summary: { value: "57.0%", label: "Activation rate", detail: "31,841 of 55,906", period: "Dec – Feb" },
      ...extra,
    },
  };
}

async function settle() {
  await new Promise((resolve) => setTimeout(resolve, 0));
  await new Promise((resolve) => setTimeout(resolve, 0));
}

async function open(options: Record<string, unknown> = {}) {
  const widget = win.SynkoraWidget.init({ widgetId: "w1", apiKey: "wk_test", apiUrl: "https://api.test/api/v1", ...options });
  const shadow = (document.getElementById("snkr-w1") as HTMLElement).shadowRoot as ShadowRoot;
  await settle();
  return { widget, shadow };
}

/** One answer: its text, then the given events, as the stream delivers them. */
async function answer(events: unknown[], text = "Here are the figures.", options: Record<string, unknown> = {}) {
  const { widget, shadow } = await open(options);
  widget._input.value = "show me";
  widget._send();
  events.forEach((event) => widget._evt(JSON.stringify(event)));
  if (text) widget._evt(JSON.stringify({ type: "chunk", content: text }));
  widget._finish();
  return { widget, shadow, block: shadow.querySelector(".snkr-chart") as HTMLElement };
}

/** A second widget in one test starts from an empty page, as a reload would. */
function reload() {
  document.body.innerHTML = "";
  delete win.SynkoraWidget;
  (0, eval)(SOURCE);
}

// Dates come with narrow and non-breaking spaces; compared here as ordinary ones
const texts = (root: ParentNode, selector: string) =>
  Array.from(root.querySelectorAll(selector)).map((node) => (node.textContent || "").replace(/\s/g, " "));

beforeEach(() => {
  config = { agent_name: "Muse", theme: { layout: "assistant" }, suggestion_prompts: [] };
  history = [];
  document.documentElement.lang = "";
  localStorage.clear();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (String(url).includes("/widgets/config")) return { ok: true, json: async () => config };
      if (String(url).includes("/widgets/chat/history")) {
        return { ok: true, json: async () => ({ data: { conversation_id: "c1", messages: history } }) };
      }
      return { ok: false, json: async () => ({}) };
    }),
  );
  reload();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("a chart under an answer", () => {
  it("shows the headline figure, the bars and a switch to the table", async () => {
    const { block } = await answer([chart()]);

    expect(texts(block, ".snkr-chart-stat > div")).toEqual(["57.0%", "Activation rate", "31,841 of 55,906", "Dec – Feb"]);
    expect(block.querySelector(".snkr-chart-title")?.textContent).toBe("Activation rate by month");
    const bars = Array.from(block.querySelectorAll<HTMLElement>(".snkr-chart-bar"));
    // the axis tops out at 80, the next round step above 60.7
    expect(bars.map((bar) => bar.style.height)).toEqual(["75.875%", "72.75%", "62.5%"]);
    expect(texts(block, ".snkr-chart-y span")).toEqual(["80%", "60%", "40%", "20%", "0%"]);
    expect(texts(block, ".snkr-chart-xl span")).toEqual(MONTHS);
    expect(block.querySelector(".snkr-chart-toggle")?.textContent).toBe("Show as table");
    expect((block.querySelector(".snkr-chart-plot") as HTMLElement).hidden).toBe(false);
    expect((block.querySelector(".snkr-chart-table") as HTMLElement).hidden).toBe(true);
  });

  it("switches to the same figures as a table and back", async () => {
    const { block } = await answer([chart()]);
    const toggle = block.querySelector(".snkr-chart-toggle") as HTMLButtonElement;

    toggle.click();

    expect((block.querySelector(".snkr-chart-plot") as HTMLElement).hidden).toBe(true);
    expect((block.querySelector(".snkr-chart-table") as HTMLElement).hidden).toBe(false);
    expect(texts(block, "th")).toEqual(["Month", "Activation rate"]);
    expect(texts(block, "tbody tr:first-child td")).toEqual(["Dec 25", "60.7%"]);
    expect(toggle.textContent).toBe("Show as chart");

    toggle.click();

    expect((block.querySelector(".snkr-chart-plot") as HTMLElement).hidden).toBe(false);
  });

  it("opens as a table when asked to, with the long tail folded away", async () => {
    const names = Array.from({ length: 27 }, (_, i) => `Operator ${i + 1}`);
    const { block } = await answer([
      chart({ view: "table", suffix: "", label_title: "Operator", data: { labels: names, datasets: [{ label: "Tasks", data: names.map((_, i) => 5000 - i * 100) }] } }),
    ]);
    const table = block.querySelector(".snkr-chart-table") as HTMLElement;
    const more = table.querySelector(".snkr-chart-rows") as HTMLButtonElement;

    expect(table.hidden).toBe(false);
    expect(table.querySelectorAll("tbody tr").length).toBe(27);
    expect(table.querySelectorAll("tbody tr.snkr-chart-more").length).toBe(19);
    expect(texts(table, "tbody tr:first-child td")).toEqual(["Operator 1", "5,000"]);
    expect(more.textContent).toBe("Show all 27 rows");

    more.click();

    expect(table.classList.contains("all")).toBe(true);
    expect(more.textContent).toBe("Show fewer rows");
  });

  it("names what the pointer is on", async () => {
    const { block } = await answer([
      chart({ prefix: "EUR ", suffix: "", data: { labels: MONTHS, datasets: [{ label: "Card", data: [1200, 900, 40] }, { label: "Wallet", data: [300, null, 10] }] } }),
    ]);
    const tip = block.querySelector(".snkr-chart-tip") as HTMLElement;

    expect(texts(block, ".snkr-chart-key")).toEqual(["Card", "Wallet"]);
    expect(tip.hidden).toBe(true);

    block.querySelectorAll(".snkr-chart-col")[1].dispatchEvent(new Event("mouseenter"));

    expect(tip.hidden).toBe(false);
    expect(tip.querySelector(".snkr-chart-tip-label")?.textContent).toBe("Jan 26");
    expect(texts(tip, ".snkr-chart-tip-row")).toEqual(["Card: EUR 900", "Wallet: –"]);
  });

  it("draws a line for a line chart", async () => {
    const { block } = await answer([chart({ chart_type: "line" })]);

    expect(block.querySelectorAll(".snkr-chart-stroke").length).toBe(1);
    expect(block.querySelectorAll(".snkr-chart-bar").length).toBe(0);
  });

  it("shows figures below zero as a table only", async () => {
    const { block } = await answer([chart({ data: { labels: MONTHS, datasets: [{ label: "Change", data: [4.1, -2.5, 1.2] }] } })]);

    expect(block.querySelector(".snkr-chart-plot")).toBeNull();
    expect(block.querySelector(".snkr-chart-toggle")).toBeNull();
    expect(texts(block, "tbody td.snkr-tb-right")).toEqual(["4.1%", "-2.5%", "1.2%"]);
  });

  it("draws the built-in chart tool's event too", async () => {
    const { block } = await answer([
      { type: "chart", chart_id: "c1", chart_type: "bar", chart_config: {}, chart_data: { labels: ["Scooter", "Moped"], datasets: [{ label: "Vehicles", data: [120, 9] }] } },
    ]);

    expect(block.querySelector(".snkr-chart-stat")).toBeNull();
    expect(block.querySelectorAll(".snkr-chart-bar").length).toBe(2);
  });

  it("takes its colours from the assistant's accents", async () => {
    config = { agent_name: "Muse", theme: { layout: "assistant", accent_colors: ["#111111", "#222222", "#333333"] }, suggestion_prompts: [] };
    await answer([chart()]);
    const host = document.getElementById("snkr-w1") as HTMLElement;

    expect(host.style.getPropertyValue("--snkr-chart-b1")).toBe("linear-gradient(180deg,#222222,#111111)");
    expect(host.style.getPropertyValue("--snkr-chart-c1")).toBe("#222222");
  });

  it("speaks German when the widget does", async () => {
    const { block } = await answer([chart()], "Hier sind die Zahlen.", { locale: "de" });

    expect(block.querySelector(".snkr-chart-toggle")?.textContent).toBe("Als Tabelle anzeigen");
    expect(texts(block, "tbody tr:first-child td")).toEqual(["Dec 25", "60,7%"]);
  });

  it("speaks French when the widget does", async () => {
    const ranking = chart({ view: "table", data: { labels: ["A", "B", "C", "D", "E", "F", "G", "H", "I", "J"], datasets: [{ label: "Trips", data: [9, 8, 7, 6, 5, 4, 3, 2, 1, 0] }] } });
    const { block } = await answer([ranking], "Voici les chiffres.", { locale: "fr" });

    expect(block.querySelector(".snkr-chart-toggle")?.textContent).toBe("Afficher en graphique");
    expect(block.querySelector(".snkr-chart-rows")?.textContent).toBe("Afficher les 10 lignes");
  });

  it("writes a figure, days and a period in the reader's own format", async () => {
    const dated = {
      title: "Umsatz pro Tag",
      label_title: "Tag",
      label_format: "day",
      prefix: "€",
      data: { labels: ["2026-11-29", "2026-11-30", "2026-12-01"], datasets: [{ label: "Umsatz", data: [1200.5, 90, 0] }] },
      summary: { value: 12340.5, label: "Umsatz", period: "2026-11-29/2026-12-01" },
    };

    const english = (await answer([{ type: "chart", chart: dated }])).block;
    reload();
    const german = (await answer([{ type: "chart", chart: dated }], "Hier.", { locale: "de" })).block;

    expect(texts(english, ".snkr-chart-stat > div")).toEqual(["€12,340.5", "Umsatz", "Nov 29 – Dec 1, 2026"]);
    expect(texts(english, ".snkr-chart-xl span")).toEqual(["Nov 29", "Nov 30", "Dec 1"]);
    expect(texts(english, "tbody tr:first-child td")).toEqual(["Nov 29, 2026", "€1,200.5"]);
    expect(texts(german, ".snkr-chart-stat > div")).toEqual(["€12.340,5", "Umsatz", "29. Nov. – 1. Dez. 2026"]);
    expect(texts(german, ".snkr-chart-xl span")).toEqual(["29. Nov.", "30. Nov.", "1. Dez."]);
    expect(texts(german, "tbody tr:first-child td")).toEqual(["29. Nov. 2026", "€1.200,5"]);
  });

  it("writes months with their year, and the year on days that cross one", async () => {
    const months = (await answer([chart({ label_format: "month", data: { labels: ["2025-12", "2026-01"], datasets: [{ label: "Trips", data: [3, 5] }] } })])).block;
    reload();
    const days = (await answer([chart({ label_format: "day", data: { labels: ["2025-12-31", "2026-01-01"], datasets: [{ label: "Trips", data: [3, 5] }] } })])).block;

    expect(texts(months, ".snkr-chart-xl span")).toEqual(["Dec 25", "Jan 26"]);
    expect(texts(months, "tbody td.snkr-tb-first")).toEqual(["December 2025", "January 2026"]);
    expect(texts(days, ".snkr-chart-xl span")).toEqual(["Dec 31, 25", "Jan 1, 26"]);
  });

  it("leaves labels alone that are not the days they are said to be", async () => {
    const { block } = await answer([chart({ label_format: "day", data: { labels: ["2026-11-01", "soon"], datasets: [{ label: "Trips", data: [3, 5] }] } })]);

    expect(texts(block, ".snkr-chart-xl span")).toEqual(["2026-11-01", "soon"]);
  });

  it("gives an answer that is a chart only its own bubble", async () => {
    const { shadow } = await answer([chart()], "");

    expect(shadow.querySelectorAll(".snkr-row.agent .snkr-chart").length).toBe(1);
  });

  it("ignores what is not labels with numbers", async () => {
    const { shadow } = await answer([
      { type: "chart", chart: { title: "x", data: { labels: [], datasets: [] } } },
      { type: "chart", chart: { title: "x", data: { labels: ["a"], datasets: [{ label: "s", data: ["<b>1</b>"] }] } } },
      { type: "chart", chart: { library: "plotly", data: [{ type: "box", y: [1, 2] }] } },
    ]);

    expect(shadow.querySelector(".snkr-chart")).toBeNull();
  });

  it("shows text from a tool as text, never as markup", async () => {
    const { block } = await answer([
      chart({ title: "<img src=x onerror=alert(1)>", data: { labels: ["<b>Jan</b>"], datasets: [{ label: "<i>Rate</i>", data: [5] }] } }),
    ]);

    expect(block.querySelector("img, b, i")).toBeNull();
    expect(block.querySelector(".snkr-chart-title")?.textContent).toBe("<img src=x onerror=alert(1)>");
    expect(texts(block, ".snkr-chart-xl span")).toEqual(["<b>Jan</b>"]);
  });
});

describe("a chart in a reopened conversation", () => {
  it("comes back with a conversation the server saved", async () => {
    history = [
      { role: "USER", content: "rate by month" },
      { role: "ASSISTANT", content: "Here it is.", charts: [chart().chart] },
    ];
    const { widget, shadow } = await open({ user: { id: "u1", name: "Ada" }, userHash: "h" });
    widget._openServerConversation("c1");
    await settle();

    const block = shadow.querySelector(".snkr-row.agent .snkr-chart") as HTMLElement;
    expect(block.querySelector(".snkr-chart-stat-value")?.textContent).toBe("57.0%");
    expect(block.querySelectorAll(".snkr-chart-bar").length).toBe(3);
  });

  it("comes back from this browser's own history, through the same checks", async () => {
    const { widget, shadow } = await answer([chart()]);
    widget._saveToHistory();
    const saved = JSON.parse(localStorage.getItem(widget._historyKey) as string);
    // anything on the host page can write here
    saved[0].messages.push({ role: "agent", text: "tampered", fmt: "md", charts: [{ title: "<script>", data: { labels: ["a"], datasets: [{ data: ["x"] }] } }] });

    widget._resumeConversation(saved[0]);

    const blocks = shadow.querySelectorAll(".snkr-chart");
    expect(blocks.length).toBe(1);
    expect(blocks[0].querySelector(".snkr-chart-stat-value")?.textContent).toBe("57.0%");
    expect(texts(blocks[0], ".snkr-chart-xl span")).toEqual(MONTHS);
  });

  it("keeps a number and days as they are in this browser's history", async () => {
    const dated = chart({ label_format: "day", suffix: "", data: { labels: ["2026-11-29", "2026-11-30"], datasets: [{ label: "Trips", data: [3, 5] }] }, summary: { value: 4210, label: "Trips" } });
    const { widget, shadow } = await answer([dated]);
    widget._saveToHistory();
    const saved = JSON.parse(localStorage.getItem(widget._historyKey) as string);

    widget._resumeConversation(saved[0]);

    const block = shadow.querySelector(".snkr-chart") as HTMLElement;
    expect(saved[0].messages[1].charts[0].summary.value).toBe(4210);
    expect(block.querySelector(".snkr-chart-stat-value")?.textContent).toBe("4,210");
    expect(texts(block, ".snkr-chart-xl span")).toEqual(["Nov 29", "Nov 30"]);
  });
});
