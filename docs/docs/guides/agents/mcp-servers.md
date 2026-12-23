---
sidebar_position: 4
---

# Connect MCP Servers

Synkora supports MCP servers as a standard way to extend agent capabilities with external tools and resources.

## Why Use MCP

Use MCP when you want:

- a cleaner boundary between Synkora and external tools
- reusable tool ecosystems
- less custom integration glue

## Typical Flow

1. Prepare or identify an MCP server
2. Configure access and authentication
3. Connect it to the target agent
4. Test with narrow prompts first

## Good Use Cases

- file systems
- internal databases
- operational tooling
- domain-specific service layers

## Operational Advice

- isolate MCP servers from your main app runtime
- authenticate every connection
- limit exposed capabilities
- monitor latency and failure paths

## Show a Chart With a Tool Result

A tool can ask the chat to draw its figures. Add a `display` object to the JSON the tool already returns:

```json
{
  "total": 712,
  "display": {
    "title": "Trips per month",
    "summary": {
      "value": "712",
      "label": "Trips",
      "detail": "+12% on the three months before",
      "period": "1 Sep - 30 Nov 2026"
    },
    "chart": {
      "type": "bar",
      "label_title": "Month",
      "labels": ["Sep 26", "Oct 26", "Nov 26"],
      "series": [{ "name": "Trips", "values": [201, 243, 268] }],
      "suffix": "",
      "view": "chart"
    }
  }
}
```

The chat shows the headline figure, then the chart, with a switch to the same figures as a table. The figures
on screen are the tool's own: the model does not retype them. It still receives the whole result and writes
the answer around it, so say in the tool's description that the chart is shown for it.

| Field | Meaning |
|-------|---------|
| `title` | Heading above the chart. |
| `summary` | Optional headline figure: `value` and `label`, with optional `detail` and `period` lines. |
| `chart.type` | `bar` (default) or `line`. |
| `chart.labels` | One label per point, up to 366. |
| `chart.series` | Up to 4 series, each a `name` and one number per label. `null` is a gap. |
| `chart.label_title` | Heading of the label column in the table. |
| `chart.prefix`, `chart.suffix` | Text around each figure, such as `"EUR "` or `"%"`. |
| `chart.view` | `chart` (default) or `table` to open as a table, for example for a ranking. |

A `display` that does not fit these rules is dropped and the answer goes on without a chart. Figures below
zero are shown as a table only. The embeddable widget draws the chart in its own theme colours; the console
chat and Slack show it with their own chart rendering.

## Related Pages

- [Tools](/docs/concepts/tools)
- [Custom Tools](/docs/guides/agents/custom-tools)
