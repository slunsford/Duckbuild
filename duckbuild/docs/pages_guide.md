# Writing Pages

Hand-written pages sit beside the generated model, source and metric pages in each environment's docs. They live in the project's pages directory (`pages` unless the project sets another) and are published from the same commit as the environment's build, so a pull request's docs preview shows the pages it changes.

Write in Markdown wherever you can. Everything on this page that works in plain Markdown also renders on GitHub, so a page reads well in the repository too. Reach for HTML only for what Markdown can't say: badges, cards, columns, collapsible sections and merged table cells.

## Files and Paths

- A `.md` file is rendered from Markdown. An `.html` file is used as written, from inside its `<body>` if it has one.
- A file's path in the directory is its path in the docs: `pages/onboarding/metrics.md` is at `…/pages/onboarding/metrics/`.
- `index.md` is its folder's page. The top-level `index.md` is the Pages tab itself.
- Folders become sections of the pages list beside each page.
- Images, PDFs, CSV and text files are published at their own paths. Scripts, stylesheets and other files are not.

Front matter is optional:

```yaml
---
title: Revenue
description: Where each line of the revenue report comes from.
order: 2
---
```

- `title` is the page's title. Without it, the first `# Heading` is, and failing that the file's name.
- `description` is shown under the title.
- `order` places the page within its section. Without it, pages are in order of title.

Don't repeat the title as a `# Heading` when front matter sets it: the page's header already shows it. Start the body at `##`.

## Links

- Another page or file in the directory: a relative link to its file, such as `[Revenue](revenue.md)` or `![Flow](flow.svg)`.
- A generated page: `model:orders`, `source:raw.orders`, `seed:`, `snapshot:`, `metric:` or `macro:` followed by its name, such as `[orders](model:orders)`. It opens that page in whichever environment the reader is in.
- The same, as a wikilink: `[[orders]]`, or `[[orders|the orders model]]` to set its text. A name that several things share is the model, seed or snapshot first, then the source, metric or macro; say which with `[[metric:orders]]`. A source is `[[raw.orders]]`. GitHub shows a wikilink as plain text, brackets and all.
- A heading on the page: `#` and the heading's text in lower case, with spaces as hyphens and punctuation dropped, as on GitHub. `## How total_actual behaves` is `#how-total_actual-behaves`. A second heading with the same text gets `-1`, then `-2`.
- Somewhere a heading doesn't reach: give the element an `id`, as in `<a id="fallback"></a>` or `<details id="fallback">`.

A link that leads nowhere is listed on the run that built the docs, without failing it.

A page with three or more `##` headings gets an "On This Page" list beside it, so don't write a contents list by hand.

## Headings

Use `##` for a page's sections and `###` and `####` within them. `#####` and `######` are small uppercase labels, for naming what follows, such as "Actuals" and "Targets" above two lists.

##### A label, written as `#####`

## Callouts

Use GitHub's alert syntax for a note the reader shouldn't miss. The first line names its kind: `NOTE`, `TIP`, `IMPORTANT`, `WARNING` or `CAUTION`.

```markdown
> [!NOTE]
> The original target is the first one set, kept when it's revised.
```

> [!NOTE]
> The original target is the first one set, kept when it's revised.

> [!TIP]
> Filter by `currency` before summing amounts.

> [!IMPORTANT]
> Refunds are counted in the month they're paid, not the month of the order.

> [!WARNING]
> `discount_amount` is negative for a refund.

> [!CAUTION]
> Changing this seed rewrites every month's history.

A plain quote, without a kind, is a quiet aside:

> Comparing actuals with the original target keeps forecasts honest.

## Diagrams and Images

An image on a line of its own is shown as a framed figure. Its title, in quotes after the path, is its caption:

```markdown
![Data flow from the shop and payments sources to the revenue mart](revenue-flow.svg "How revenue reaches the mart")
```

Give every image alt text that says what it shows. Keep diagrams as separate `.svg` files: an inline `<svg>` is removed. SVGs are shown on white in both themes, so draw them for a light background.

## Tables

Markdown tables are styled like the app's. A wide one scrolls sideways rather than squeezing its columns. For merged cells, write the table in HTML with `colspan` or `rowspan`, and use `<th scope="row">` for a row's label.

| Line | Ordered | Paid | Refunded |
| --- | --- | --- | --- |
| Gross revenue | `orders.amount` | `payments.amount` | 0 |
| Discounts | `orders.discount` | `payments.discount` | `refunds.discount` |

## Collapsible Sections

Use `<details>` for detail most readers can skip, and `open` for one that should start open. Leave a blank line after `<summary>` and before `</details>` so the Markdown between them is rendered.

```html
<details id="gross-revenue" open>
<summary>Gross revenue <span class="badge success">revenue</span></summary>

Markdown here, including lists, tables and callouts.

</details>
```

<details open>
<summary>Gross revenue <span class="badge success">revenue</span></summary>

What customers paid, before discounts and refunds.

- `shop.orders.amount`
- `int_orders_joined_to_payments.amount`

</details>

## Badges

A badge is a short label: a line's kind, a source system, a status. `<span class="badge">` is grey; add `success`, `warning`, `danger`, `info` or `accent` for a tone.

```html
<span class="badge success">revenue</span> <span class="badge danger">expense</span>
```

<span class="badge">derived</span> <span class="badge success">revenue</span> <span class="badge warning">fallback</span> <span class="badge danger">expense</span> <span class="badge info">Payments</span> <span class="badge accent">dbt metric</span>

Use the same tone for the same meaning throughout a page. When a tone has to match something outside the docs, such as a system's brand color, set `style="color: …; background-color: …"` on the badge.

## Cards and Columns

`<div class="cards">` lays out `<div class="card">`s in a grid, as many to a row as fit. A card takes the same tones as a badge, shown as a stripe across its top. `<div class="columns">` puts its `<div>`s side by side. Both fall to one column on a phone.

```html
<div class="cards">
<div class="card info">

#### Shop

Orders, customers and products.

</div>
<div class="card warning">

#### Payments

Charges and refunds.

</div>
</div>
```

<div class="cards">
<div class="card info">

#### Shop

Orders, customers and products.

</div>
<div class="card warning">

#### Payments

Charges and refunds.

</div>
<div class="card">

#### Seeds

Currency rates kept in the repository.

</div>
</div>

<div class="columns">
<div>

##### Actuals

- `payments.charges.amount`
- `int_payments_by_order.amount`

</div>
<div>

##### Targets

- `targets.monthly_revenue`
- `int_targets_by_month.revenue_target`

</div>
</div>

Leave a blank line inside each `<div>`, as with `<details>`, so its Markdown is rendered.

## Other Markup

- `<p class="lead">` for a page's opening paragraph, set a little larger.
- `<kbd>` for a key: <kbd>/</kbd> focuses a model page's filter.
- `<mark>` to <mark>highlight</mark> a phrase.
- `<dl>`, `<dt>` and `<dd>` for a list of terms.
- Code blocks with three backticks, inline code with one.

## What's Removed

Pages are shown to people signed in to Duckbuild, so anything that could run is removed when the docs are built: scripts, `<style>` elements, event handlers such as `onclick`, `javascript:` links, forms, frames, embedded objects and inline `<svg>`. Inline `style` attributes keep only colors, spacing, borders, sizes and simple grid or flex layout.

Use the classes on this page rather than inline styles, so pages match the app and its dark theme.
