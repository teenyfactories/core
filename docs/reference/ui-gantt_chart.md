# ui-gantt_chart

## Purpose

Display existing project-plan, schedule, or sprint date spans as a bounded, read-only Gantt timeline. Each row is one item and each valid span is a labeled bar.

The timeline uses the same date header and footer styles as `table`. The body uses vertical date guides without horizontal row dividers. The `title` names the chart for assistive technology; use the surrounding layout for a visible heading.

## Example

```yaml
component: gantt_chart
title: Delivery plan
data:
  collection: project_tasks
  state: planned
config:
  label_field: name
  start_field: start_date
  end_field: end_date
  major_interval: month
  minor_interval: week
  show_minor_ticks: true
on_item_click:
  open: task_detail
```

Sprint views use the same leaf and map `start_field` and `end_field` to the existing full-sprint boundary fields:

```yaml
component: gantt_chart
title: Sprint schedule
data:
  collection: sprints
config:
  label_field: name
  start_field: sprint_start
  end_field: sprint_end
  major_interval: week
```

The component does not define a sprint model or infer sprint bounds.

## Config

| Key | Type | Required | Meaning |
|---|---|---:|---|
| `label_field` | string | Yes | Dot-path to the displayed item name. Missing labels fall back to the row key or “Untitled item”. |
| `start_field` | string | Yes | Dot-path to the span start. |
| `end_field` | string | Yes | Dot-path to the span end. |
| `swimlane_field` | string | No | Dot-path or `$:` JSONata expression for the lane label. The expression reads each bound row as `data`. Blank or non-scalar results go into **Unassigned**. |
| `major_interval` | `day`, `week`, `month`, `quarter`, `year` | No | Calendar scale and major labels; defaults to `month`. |
| `minor_interval` | same enum | No | Secondary calendar tick interval; defaults to `day`. |
| `show_minor_ticks` | boolean | No | Draw minor ticks. Turning this off does not change bar positions or precision. Defaults to `false`. |

## Date semantics and limits

Swimlanes use the same bound rows as the bars. Each lane has a plain text heading with a horizontal rule above it. Named lanes sort by the earliest start date among their bars, then by their latest bar end date, both earliest first. Exact ties keep the order in which lanes first appear in the bound data. The fallback Unassigned lane always appears last. Row order within a lane stays unchanged.

Date-only values must be strict `YYYY-MM-DD` calendar dates. Their end date is inclusive, so a one-day item occupies that calendar day. Timestamps must be ISO-like values with seconds optional and an explicit `Z` or numeric UTC offset; they represent instants and their end is exclusive. Records without a valid date span appear by name and reason under the collapsed **records not shown** section below the timeline.

Rows are capped at 500 rendered items; bound-data truncation and omitted rows are reported. The chart fits its container width, reduces tick density when space is limited, and grows with its rows. The time axis pins to the top edge of the containing scroll area, above the normal content inset. Cards, modals, tab panels, and the factory viewport can supply that scroll area. The chart has no internal scroll or pagination. Bars remain proportional to the full date range.

The component is display-only. `on_item_click` uses the standard detail action contract and receives the original row identity. It does not edit dates, schedule items, drag or resize bars, infer dependencies or progress, or create milestones.
