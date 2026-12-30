# Rubric design: Calibration

Rubric is a self-hosted judging platform for hackathons. Organizers run events, judges score projects, participants submit and see standings. Its distinctive job is evening out harsh and generous judges and showing how each rank was reached.

The interface should feel calm, exact and open about its working. Public pages may have presence. Judge and organizer pages stay quiet and fast to scan.

Reference render: `docs/design/reference.html`. It shows the look, not markup to copy. Its demo button does not exist yet.

## Colour

Set `color-scheme: light dark` on `:root` and define every colour once with `light-dark()`. No hex values anywhere else.

| Token | Light | Dark | Use |
|---|---|---|---|
| `--bg` | #f3f5f7 | #14181d | page |
| `--surface` | #ffffff | #1c2228 | tables, forms, menu |
| `--ink` | #1c2329 | #e8ecf0 | text, primary button |
| `--muted` | #566270 | #9ba7b4 | secondary text |
| `--line` | #d3dae1 | #303942 | dividers |
| `--control` | #7a8591 | #6b7884 | input and secondary button borders |
| `--accent` | #a81f64 | #f27ab3 | adjusted scores, flag counts, focus ring |
| `--ok` | #176b45 | #5ccb95 | success |
| `--warn` | #8a5300 | #e8b04c | warning |
| `--danger` | #b3261e | #ff8a80 | errors, destructive actions |

The accent marks what Rubric calculated or what needs attention. It is not decoration. The primary button is `--ink` background with `--bg` text. Status is never shown by colour alone.

Exception: on `/how-scoring-works`, the app name **Rubric** uses bold accent to distinguish it from the everyday word **rubric** (dotted underline), explained by a one-line key under the title.

## Type

Figtree variable, self-hosted from `src/static/fonts/` with its OFL licence, `font-display: swap`, fallback `system-ui, sans-serif`. No external requests.

- Body 16px/1.5. Small 14px. Section heading 18px/700. Page title 30px/800.
- Landing headline only: `clamp(2.5rem, 6vw, 3.9rem)`, weight 800, letter-spacing -0.025em.
- Scores, counts, ranks and dates use `font-variant-numeric: tabular-nums`.
- Sentence case everywhere. No all-caps labels.

## Layout

- Spacing steps: 4, 8, 12, 16, 24, 32, 48px. Content width 1120px, forms and reading 640px.
- Separate with space and 1px lines. No gradients or shadows, and do not put every block in a card.
- Corner radius 6px.
- Every page works at 390px wide. Wide tables scroll inside their own container, never the page.

## Components

Build these as plain CSS classes. No inline `style` attributes.

1. Page header: title, one line of context, at most one primary action.
2. Button: primary, secondary, quiet, danger. At least 44px tall on touch screens.
3. Badge: text status (Closed, Submitted, Duplicate).
4. Table: header row, row lines, right-aligned numbers, scroll wrapper.
5. Stat: large number and plain label.
6. Flag row: large accent count, one sentence, optional action.
7. Form field: visible label, help text, error text linked with `aria-describedby`.
8. Notice and empty state: what happened and what to do next.

### Signature: score shift

One row per project: rank and name, a track, the adjusted score. A hollow ring marks the raw average, a filled accent dot the adjusted score, and a line joins them. When the two nearly match, draw the ring around the dot. All rows on a page share one scale fitted to their values. Every row states both numbers in text or an accessible label. CSS only.

## Navigation

One list of links for all widths. Below 60rem it opens from a Menu button using the `popover` attribute, with no JavaScript. Above that, override the popover styles so the same list sits inline. Mark the current page with `aria-current="page"`.

Show only what the person can use. People with several roles see the combined set.

| Who | Links |
|---|---|
| Visitor | Projects, Standings (when published), Sign in |
| Participant | Projects, My submissions, Team, Standings |
| Judge | My queue, Projects |
| Organizer | Dashboard, Judges, Assignments, Scoring rubric, Normalization, Events, Audit log, Projects |

Vote appears only while voting is open, and community results only after it closes. Account name and Log out sit at the end alongside a theme switch (System, Light, Dark) saved in a cookie and rendered server-side as `data-theme` on `<html>` to prevent flash.

## Words

Plain, specific, and about what the person can do. Never show internal codes, planning notes, raw field names, Python values or square-bracket button labels.

## Accessibility

WCAG AA contrast, a visible 2px accent focus ring, a skip link, keyboard access to everything, and `prefers-reduced-motion` respected. No animation is required.
