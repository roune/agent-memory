# Review page UI plan

Status: drafted on 4 December 2026. The same day:

- Miguel chose a vendored Pico CSS over plain CSS (see [Options considered](#options-considered)).
- An independent design critique of the first Pico concept found its bugs and reshaped the design.
- Miguel chose to keep Pico with the critique's changes.

The plan as a whole is not approved yet; merging its PR approves it. That PR is the plan; the work is the PRs below. The plan (#52) and R1 to R4 (#53, #54, #56 and #58) are merged (4 December 2026), and v0.4.0 ships them.

The review page is where a person decides what becomes a memory. Today it looks like a browser's defaults with a little colour, and it reads as a form to fill in. This plan restyles it on Pico CSS and reorders it as a queue to sort, with the note first and the filing details folded away.

## What is wrong today

Seen by rendering `render_page` with two sample bundles (a land bundle with a PR, and a Claude Code session with no commit):

- **The note comes last.** The text Approve keeps sits under up to 16 other fields, at the bottom of each bundle.
- **Every field has the same weight.** The seven linked-record fields (Record, Subject, Alarm, Look at, Supersedes, Superseded by, Updates) are rarely filled in, and they still take as much room as Kind.
- **Approve and Reject look the same.** Both are grey browser buttons, on separate lines, because Reject is a second form under the first.
- **Raw values.** ISO timestamps, full session UUIDs, and the absolute local path as each bundle's heading.
- **Banners stack up.** The done message, the connection, each other server, and the outbox are separate boxes before the first bundle.
- **Text that doesn't apply.** "A change stores the context of its commits" shows on every bundle, learnings included.
- **No dark mode, no focus styles, narrow inputs, and the assistant's last message is set in monospace.**

All of it lived in one 21-line `<style>` of 19 rules inside the `PAGE` string (`scripts/agent_memory/review_ui/render.py:16`), and markup built with f-strings in `render_page` (`render.py:300`).

## What stays locked

- **No Python dependency.** `pyproject.toml` keeps `dependencies = []`.
- **One vendored stylesheet, nothing else.** AGENTS.md rules out a dependency for capture or review until section 1 of [research.md](research.md) is answered. PR 0 adds one exception: Pico CSS, as one pinned, hashed file. No other CSS or JS library, no icon font, no web font, and no build step.
- **Server-rendered by `ReviewHandler`** (`review_ui/server.py:21`) on 127.0.0.1, with its Host and Origin checks, form POSTs and 303 redirects. No JSON API.
- **Works without JavaScript.** The page script only adds to the page. Every control is a native form control first, and a closed `<details>` still posts the inputs inside it.
- **Opens offline.** The page has to load when the server is down, so nothing comes from the network: no CDN, no web fonts. Pico uses the system font stack, and the icons are inline SVG.
- **What Approve and Reject send doesn't change.** The same field names reach `approve()` and `reject_bundle()`, including the hidden `session_id`, `tool` and `commit`.

## Options considered

| Option | What it is | Dependency | Build step | Without JS | Verdict |
|---|---|---|---|---|---|
| Classless framework | Pico CSS, Simple.css, Water.css, MVP.css: style semantic HTML | Vendored file | None | Yes | **Chosen: Pico CSS** |
| Plain CSS | A small design system in modern CSS, written here | None | None | Yes | Recommended in the first draft; not chosen |
| Utility CSS | Tailwind CSS v4 standalone CLI, maybe daisyUI on top | Build tool | Yes | Yes | No: a toolchain for one page |
| Web components | Web Awesome (formerly Shoelace) | Vendored JS | No | No | No |
| Single-page app | React and shadcn/ui, Svelte or Vue, with Vite | npm and a JSON API | Yes | No | No |
| Behaviour library | htmx or Alpine.js | Vendored JS | No | Partly | No: what we'd use it for is 20 lines of plain JS |

**Why Pico among the classless frameworks.** It styles the elements the page already uses (`article` with `header` and `footer`, `fieldset`, `details`, `small` under an input, buttons) without classes, so the markup stays plain HTML. It does dark mode by itself, has no JavaScript, and is MIT. The 2.1.1 file has no `@font-face`, `@import` or remote `url()`, so it loads nothing from the network. Simple.css, Water.css and MVP.css are smaller, but they're made for documents and landing pages. Pico has more for forms: grouped inputs, button variants, a busy state and tooltips.

**Which file.** Pico 2.1.1, the latest release (15 March 2025), file `css/pico.jade.min.css`, 83,318 bytes:

- **The class version, not the classless one** (`pico.classless.jade.min.css`, 71,039 bytes). The 12 KB more buy `.container`, the button variants, `aria-busy` and `data-tooltip`.
- **The jade theme.** Its primary colour, `#007a50`, is the colour of Approve and focus.
- **Pinned by hash.** jsDelivr lists the file's SHA-256 as `dc3885c4785f04e3bd458469eec0d18bc071c2b1f1d2fd735e83d00dfe9571b3`. A copy read from jsDelivr while drafting matched it, at 83,318 bytes. R1 takes the file from npm's tarball for `@picocss/pico` 2.1.1, checks the tarball against npm's `sha512-kIDugA7P…KfXnMg==` integrity, and checks the file against that SHA-256. Two sources agree, or R1 stops.

**Upstream is quiet.** 2.1.1 is 21 months old. That suits a vendored copy: we own it, it never changes under us, and a dead upstream costs nothing. A Pico upgrade is a PR of its own that replaces the file, its licence and the pin, edits AGENTS.md's exception, which names the version, and shows screenshots.

## How Pico is used

Pico is the reset, the form normalisation, dark mode, `aria-busy` and tooltips. `review.css` owns the look: type scale, colour, surfaces and layout. The critique's verdict was that Pico used as a theme held the page back, and that Pico used this way works.

- **Pico is never edited.** Overrides go in `review.css`, which has no `!important`.
- **Pico is beaten by scope, not by force.** These are the collisions the concepts and the plan's review hit, and what to do about each:

  | Pico rule | What it broke | What `review.css` does |
  |---|---|---|
  | `[data-tooltip]::before` and `::after` draw the tooltip | A status dot drawn with `.chip::before` sat at opacity 0, and its hover drew a green blob | Dots are child `<span>`s. Nothing with `data-tooltip` uses its own `::before` or `::after` |
  | `[data-tooltip]:not(a,button,input,[role=button])`, at (0,2,0), gets a dotted underline | Chips, times and ids looked like links | `.status .chip`, at (0,2,0), ties it and comes later, on chips, and `.bundle > header [data-tooltip]` on times and ids |
  | `[type=radio]~label:not(:last-of-type)` adds `margin-inline-end: 1em` | Segmented options were off-centre: 74px wide in an 89px cell | `.seg [type=radio] ~ label:not(:last-of-type) { margin: 0 }` |
  | `input:not([type=submit],[type=button],[type=reset])[disabled]`, at (0,2,1), sets opacity through `--pico-form-element-disabled-opacity` | The hidden radio of a disabled option showed through | The rule that hides the radios names `:disabled` too |
  | `.outline` on `:hover`, `:active`, `:focus` and `[aria-current]`, at (0,4,0) | A red Reject turned green on hover, and a fix for `:hover` and `:focus-visible` alone still flashed jade when pressed | `:is(button, [type=submit]).outline.reject` sets the neutral look at (0,3,0). A second rule adds `:is([aria-current], :hover, :active, :focus)`, ties Pico at (0,4,0), and wins by coming later |
  | Pico's theme block sets `--pico-card-box-shadow` | Setting it on `:root` didn't remove the seven-layer shadow | `article.bundle { box-shadow: none }` |
  | Pico's theme blocks set every `--pico-*` colour, such as `--pico-muted-color`, at (0,2,0) (`:root:not([data-theme])`) | A `:root` override of the dark muted grey lost, and the side column stayed at 4.34:1 | `:root:root`, after Pico, at (0,2,0), for any `--pico-*` colour we change |
  | Pico's root font size grows to 131.25% on wide screens | The page grew on a big monitor | `--pico-font-size: 87.5%`, later in the cascade, holds 14px at every width |
  | `.container` has no side padding from 576px, relying on its own narrower widths | With our wider max-width, cards touched the window's edges between 576 and about 1155px | `main.container` sets `padding-inline: 1.25rem` |
  | Pico sets no textarea height | The note shrank to two lines | `textarea { min-height: 7rem }`, as the old page had |
  | A tooltip is one centred line, at (0,2,1), and (0,3,1) on hover | A chip's long detail ran off the window's right edge, and below 700px, where the chips move left, off its left edge | `.status .chip[data-tooltip]::before` wraps it and hangs it from the chip's right edge, and repeats Pico's hover transform at (0,4,1). Below 700px it hangs from the left edge of the row of chips, and the caret goes |
  | `details summary::after` floats the chevron right, after the summary's content | Filed under's chevron sat under its list | `.side details summary::after` is absolute, top right |
  | `article > header` and `article > footer` bleed with negative margins and a tinted background | The bundle's header and footer stuck out of the card | `.bundle > header` and `.bundle > footer`, at (0,1,1), set margin 0 and their own background |
  | `button[type=submit]` is full width, at (0,1,1) | Approve and Reject filled the footer | `.bundle > footer button` sets `width: auto` |
  | `body>header` gets `padding-block: var(--pico-block-spacing-vertical)`, at (0,0,2) | The sticky bar was 24px taller, and the jump to a bundle would have hidden its header under it | `.bar { padding-block: 0 }`; each bundle's `scroll-margin-top` clears the bar, and the done line when there is one |
  | `code` is `inline-block`, at (0,0,1) | A long "Files as" id vanished whole behind an ellipsis | `.note .files code { display: inline }` |
  | `fieldset` has `margin-bottom: var(--pico-spacing)` | Kind's reason sat twice as far below it as Domain sat below Kind | `.seg { margin: 0 }`, at (0,1,0); the side column's gap spaces the controls |
  | `--pico-primary-focus` is jade at half opacity | A focused segment's ring was 1.68:1 on the light track, and a bundle `j` focused 1.72:1 on the canvas, under WCAG 1.4.11's 3:1 | Both rings use `--pico-primary` |
  | `nav` is a flex row of inline-block, padded `li`, with negative margins on its first and last list and a zero-width space in `li::before`, at up to (0,1,2) | The long queue's index laid its rows out side by side | `nav.index` and its `ol`, `li` and `li::before` tie those and come later: block, no margins, no `content` |
  | `li` has a bottom margin, at (0,0,1) | Each failed item kept Pico's gap under its own padding and rule | `.failed .items > li` sets margin 0 and spaces them with padding and a rule |
  | `h2` is 1.75rem with a top margin after a `p`, at (0,0,1) | The empty, failed and index headings were 1.75rem, a page heading's size | `:is(.empty, .failed, .index) h2` sets the type scale's size and its own margins |
  | `code` is a padded `inline-block`, at (0,0,1) | A command in a notice or the failed panel sat in a padded box that couldn't wrap | `:is(.notice, .failed, .empty, .problem, .dest) code` is a light inline chip that wraps anywhere |
  | A tooltip is one centred line (the badge's too), and Pico's hover animation ends on `translate(-50%, …)` | The hidden badge's reason ran off the window; below 700px, with a mouse, the animation pulled it back off the left edge | `.bundle > header .badge[data-tooltip]::before` wraps it; below 700px it hangs from the header's left edge, and a `(hover: hover) and (pointer: fine)` rule sets `--pico-tooltip-slide-to`, as the chip's does |

  Chrome also doesn't lay out a `<details>` element's children as grid items, so fields inside one sit in a `div`.

## Design direction

Three concept pages were built while drafting, with the same sample data. None is committed:

1. **Plain CSS.**
2. **Pico 2.1.1 jade**, checked against the pinned hash.
3. **The critique's revision of the Pico concept.**

This section describes the third. [What the concepts showed](#what-the-concepts-showed) has the measurements.

- **Identity.** The bar names the product: "agent-memory" in muted mono, then "Review". Today "Review" is the page's only name.
- **Type.**
  - **One scale.** A 14px base, then four sizes and three weights:

    | Size | Use |
    |---|---|
    | 12px | Labels, meta, ids |
    | 13px | Secondary text, controls |
    | 14px | Body, inputs |
    | 15px | The note, titles |

    Weights: 400, 500 and 600. Nothing sits between the sizes. The first Pico concept used 9 sizes in three families.
  - **Mono only for SHAs, ids and commands,** at 12px. Times use tabular figures.
  - **The note is set in the page's sans, at 15px/1.6.** It stands out through its own bordered surface and its label, not a second typeface. The shipped page was never serif; the earlier drafts were. Going back to the drafts' serif is one rule if Miguel wants it.
- **A colour budget.** Each colour has one job:
  - **Neutrals** for everything else: a grey canvas, white surfaces, a lightly sunken side column, 1px lines.
  - **Jade** only for Approve, focus and the current tab.
  - **Red** only for Reject on hover, and for errors.
  - **Amber** for queued and offline.
  - **The kind hues** only as a 7px dot beside each Kind option.
  - **SHAs** in neutral mono, not blue, so they don't look like links.
  - **The done message** is one line with a check icon, not a full-width green box.
- **Tokens.** They are written with `light-dark()`, which follows the `color-scheme` Pico sets, for `prefers-color-scheme` and `data-theme` alike.

  | Token | Light | Dark | Use |
  |---|---|---|---|
  | canvas | `#f5f6f8` | `#0f1219` | Page |
  | surface | `#ffffff` | `#181c25` | Bundles, the note, inputs |
  | sunken | `#f8f9fb` | `#1b2029` | The side column |
  | line | `#e3e6eb` | `#272d3a` | Borders |
  | track | `#eef0f3` | `#11151d` | Segmented controls, tabs |
  | muted | Pico's `#646b79` | `#8b94a5`, not Pico's `#7b8495` | Secondary text |
  | faint | `#9aa1ad` | `#5d6574` | Disabled options only |
  | change, learning, decision | `#3b5bdb`, `#0f766e`, `#7c3aed` | `#8ea6ff`, `#2db3a6`, `#c4a1ff` | Kind dots |
  | drop | `#b42318` | `#f0786c` | Reject on hover, errors |
  | warn | `#a35600` | `#f2c46b` | Queued, offline, long note, a value not set |
  | ok | `#12915f` | `#2fcf8f` | Connected dot, done icon |

  **Contrast, measured.** Muted text is at least 4.95:1 on every light surface but the track of the tabs and segment labels, where it is 4.69:1. Pico's dark muted is only 4.34:1 on the sunken column, below WCAG AA's 4.5:1, so dark muted becomes `#8b94a5`, at least 5.35:1 on our surfaces and 5.28:1 on Pico's dark input background, where Pico uses it for placeholders. It has to be set at (0,2,0) to beat Pico's theme block (see the table above); the critique's concept never set it, so its dark side column still shows Pico's grey. White on jade is 5.39:1. Light warn is at least 4.73:1, the track included; the concepts' `#b25e00` was 4.44:1 on the sunken column, where "Not set" shows. Drop is at least 5.76:1: 6.18:1 on surfaces, 5.92:1 on the dark sunken column, 6.08:1 on the light canvas, 5.76:1 on the light track. White on Pico's dark Approve hover, `#00895a`, is 4.44:1, below AA, so both themes use its light hover, `#006d46`, at 6.41:1. Faint is 2.3:1 on the light track and 3.1:1 on the dark, so it is used only for disabled options, which AA exempts. The critique also used it for the commit count, which moves to muted.
- **Surfaces.** Cards have a 1px border, a 10px radius and no shadow. Controls have a 6px radius.
- **Icons.** Five inline SVG symbols in the page, for a commit, a pull request, an agent session, a note and a check. No icon font.
- **Layout.**

  ```
  agent-memory Review   [Queue 2 | All inbox]                  ● home 127.0.0.1:8765   ● 2 queued, oldest 3 h
  ✓ Approved and sent to the server.
  ┌ roune/agent-memory  ~/projects/agent-memory  [⌁ git] [⇅ #51]                    Yesterday, 17:42 ┐
  │ Commits 2                                     │ Kind    [● Change | ● Learning | ● Decision]     │
  │  7b2764da  Load the review page …             │ Domain  [Code | Architecture | Operations]       │
  │ The memory stores the commits, not the diff:  │ ▸ Filed under                                    │
  │   git show --stat 7b2764da eaf99c4b           │     Org roune   Team core   Person dev           │
  │ ┌ What this change was for ─ Files as … ───┐  │     Repo github.com/roune/…   When 3 Dec, 17:42  │
  │ │ The note, 15px, full width               │  │ ▸ Linked record                                  │
  │ └──────────────────────────────────────────┘  │                                                  │
  ├───────────────────────────────────────────────┴──────────────────────────────────────────────────┤
  │ Sends to home 127.0.0.1:8765                                              [Reject]  [Approve]    │  <- sticky
  └──────────────────────────────────────────────────────────────────────────────────────────────────┘
  ```

  Below 860px the side column drops under the note. Below 700px only the done line sticks: the whole bar would take an eighth of a phone screen.
- **Restraint.** No gradients and no motion beyond what Pico does for focus and `details`. The one strong element is the note.

## What the concepts showed

All three were checked in Chrome at 1280 and 600 pixels wide, in light and dark.

| | Plain CSS | First Pico concept | Critique's revision |
|---|---|---|---|
| Our CSS | 112 lines, all of it | 46 rules, about 6 KB | 95 rules, about 12 KB, about a quarter of Pico's 390 |
| `!important` | 2 | 3 | none |
| Height of the land bundle's card | 631px | 641px | 433px |
| Font sizes on the page | 6 | 9 | 4 |
| Visible bugs | not reviewed | 4, all Pico collisions | none found |

- **The critique's revision posts the same fields** as the concepts before it: Send to moved into the footer with `form="approve-…"`, and is still sent.
- **The page script did what it should.** The note's label and "Files as" both followed Kind, and Approve showed Pico's spinner and disabled both buttons. About 20 lines.
- **Not yet designed in any concept:** the empty, failed, offline and long-note states, a long queue, and a session bundle with several candidate commits. R2 and R4 design them.
- **Not confirmed on screen:** keyboard focus rings on the segmented controls, and what a screen reader announces. R3's review checks both.

## Target shape

- **The files.** In `scripts/agent_memory_assets/`, as package data like `compose.yaml`:
  - `pico.jade.min.css`, byte for byte as published. It keeps the header comment that names its version and licence.
  - `pico.LICENSE.md`, Pico's MIT licence, which has to ship with the copy.
  - `review.css`, ours.
  - `review.js`, the page script moved out of the `PAGE` string.

  `agent_memory_assets/__init__.py` holds `PICO_VERSION = "2.1.1"` and `PICO_SHA256`, next to the compose image's name and pin pattern. NOTICE gains a third-party paragraph naming Pico, its version, its licence and the licence file. NOTICE is PolyForm's file of `Required Notice:` lines, so that paragraph doesn't start with those words.
  **Licence metadata.** The wheel and the sdist now carry MIT code, so `pyproject.toml`'s `license` becomes `PolyForm-Noncommercial-1.0.0 AND MIT` and `license-files` adds `pico.LICENSE.md`. The Homebrew formula's `license` becomes `all_of: ["PolyForm-Noncommercial-1.0.0", "MIT"]`, and the image's OCI licence label follows, since the image copies `agent_memory_assets`.
  `pyproject.toml`'s `package-data` names all four (it lists files by name, `pyproject.toml:76`), and CI's wheel and sdist checks list them too (`.github/workflows/test.yml:42-44`), since Homebrew builds from the sdist.
- **Served from the review server.** `ReviewHandler.do_GET` answers `/assets/<name>` for those four names only, read with `importlib.resources`. Any other name is a 404, and no part of the URL becomes a filesystem path.
  - **Headers.** The answers get the same Host check, a `text/css` or `text/javascript` type, and `Cache-Control: max-age=31536000, immutable`. `_send` sets no caching header today, so without one the browser would fetch Pico's 83 KB on every load.
  - **Cache busting.** The page links each file with `?v=` and the first 12 characters of the file's own SHA-256, not the CLI version. An edit to `review.css` in a clone then reaches the browser at once, though the version doesn't change. A request with another `?v=`, or none, gets the file with `Cache-Control: no-store`: a page an older or newer CLI served would otherwise keep this file for a year under its own version.
  - **`HEAD` gets http.server's 501.** The page never sends one, and nothing else asks this server.
  - The page stays small, and everything is local, so it still opens offline.
- **`render_page` splits** into small functions: the bar, the bundle header, the source, the note, the side column, and the footer. Still f-strings and `html.escape`; no template engine. The page's functions stay in `review_ui/render.py`, and the bundle card's go in a new `review_ui/bundle.py`, so neither passes the 800 lines `test_architecture.py` allows a module.
- **The bar:**
  - The product name.
  - **Queue (n)** and **All inbox (n)** as tabs: links to `/` and `/?all=1`, the current one marked with `aria-current`. They replace the lead sentence and the "Show the hidden sessions" link at the bottom (`render.py:421`). Each tab's `title` says what it holds.
  - **All inbox says why a bundle is hidden.** A bundle the queue hides (not pinned, and nothing on its default branch since the session started touches its files) gets a "Not on main yet" badge, named after its default branch. Its source shows `agent-memory keep <id>`, which pins it into the queue. Marking them takes the same `landed` check the queue already runs, once per unpinned bundle; pinned bundles still cost no git.
  - A chip for the home server, one for each other server, and one for the outbox. Each has a dot `<span>`, its detail in `data-tooltip`, and `tabindex="0"` so the tooltip reaches the keyboard. Not an `aria-label`: ARIA doesn't allow one on a plain `<span>`. Chrome reads a tooltip's text, which Pico draws with `content: attr(data-tooltip)`, as part of the chip; R3's review checks what a screen reader says.
  - **A problem is a line too.** No server, or a server that didn't answer, also gets a line above the bundles with the full message and its commands, as the banner gave it. A tooltip is cut off at the window's edge and needs a hover, and these need a person.
- **The done message** is one line in the bar, with a check icon and `role="status"`, so it stays in view when the page opens at the next bundle. Failed items stay a bordered panel, because they carry commands to run.
- **The bundle header:**
  - The remote id's `owner/name`, with the local path beside it in muted mono.
  - The source as a badge with its icon: the tool's name, such as "Claude Code", or "git" for a land or hook bundle.
  - The PR as a badge too, linked to the pull request when the remote is on github.com.
  - The time as "Today, 09:15" in local time, with the ISO value in `datetime` and in a tooltip.
- **The source:**
  - A land or hook bundle lists its commits, with their count, and the command to read them: `git show --stat …`, plus `gh pr view …` when there is a PR.
  - A session bundle with several candidate commits uses the same list with a radio per row, posting `commit` as today.
  - A session's last message is labelled "Last agent message", in sans, as a quote.
- **The note:**
  - A real `<label for>` that follows Kind: "What this change was for", "What was learned", or "What was decided, and why".
  - "Files as" shows the id Approve will write, `<person>-<kind>-<session_id>`. When the token sets person and the page doesn't know it yet, it shows `‹person›`.
  - The page script updates both when Kind changes.
- **Kind and Domain** become segmented controls: a `<fieldset>` with a `<legend>` and one radio per choice, on a neutral track, the chosen one raised on the surface colour.
  - Each Kind option has its dot. Domain spells out "Operations".
  - Without commits, Change is disabled, and the reason shows as text under the control, tied to it with `aria-describedby`. Today the select leaves Change out.
  - The page script listens to the radios instead of `select[name=kind]`.
- **Filed under** is a `<details>`:
  - **Closed,** its summary shows Org, Team, Person, Repo and When as a key-value list.
  - **Open,** it shows the inputs. With a token they are the allowed-orgs and allowed-teams selects, and person read-only, as today.
  - **It opens by itself** when a value needs attention: a blank organization, team or person when auth is off, or a blank remote repo id.
  - **With Send to,** each server has its own identity fieldset, as `send_to_fields` renders them today. Filed under holds all of them, the summary shows the chosen server's, and "opens by itself" judges home's, the one sent without JS. When the select changes, the page script switches the summary and opens Filed under if the chosen server's values need attention.
  - The page script refreshes the summary when an input changes. Without JS the summary shows the values the page loaded with, as the long-text note does today.
- **Linked record** is a second `<details>`, closed: no draft fills its fields, so it never has a value to show. Its fields sit in a `div` so they pair up.
- **The footer** sticks to the bottom of the window while its bundle is in view, so Approve stays in reach on a long card or a phone:
  - It says where the note goes: "Sends to home 127.0.0.1:8765".
  - Where there is a choice, it shows the Send to select instead, joined to the Approve form with `form="approve-…"`. That works without JS.
  - Reject is a neutral outline button that turns red on hover, and Approve is Pico's primary button.
  - The Reject form stays separate and empty but for its hidden fields, and its button uses `form="reject-…"`, so a Reject never sends the Approve fields.
- **Enter never approves.** Each Approve form's first submit button is a disabled, hidden one: Enter in a text field clicks the form's default button, and a disabled one does nothing. For a radio Chrome passes over a disabled button and clicks Approve in the footer, so the page script stops Enter on a Kind or Domain segment.
- **Submitting shows it.** On submit the page script sets `aria-busy="true"` on the button, which Pico draws as a spinner, and disables both buttons, so a double click can't approve twice.
- **After Approve or Reject, the page opens at the next bundle,** through a fragment on the 303's `Location`, instead of at the top:
  - **The page names the next bundle.** Each form's action carries `next=<anchor>`, the id of the bundle after it, written when the page renders. Working it out on the server would mean another `offered()` per POST, and so git for every unpinned bundle, the cost PR #51 removed.
  - **The handler checks it.** `next` must match `[A-Za-z0-9_-]+` before it goes into `Location`, because http.server doesn't check header values. Anything else is dropped, and the page opens at the top.
  - **The anchor clears the bar.** Each bundle's `scroll-margin-top` is the sticky bar's height, and the done line's with it when there is one. Below 700px only the done line sticks, so the margin is that line's.
  - **The done message stays in view.** It sits in the sticky bar, not above the first bundle, so a jump to the next bundle can't scroll "queued: the server didn't answer" away.
  - **And a screen reader hears it.** A page load doesn't announce `role="status"`, and the page opens past the bar, so the title leads with it: "Approved and queued for team – Review – agent-memory".
- **And it stays on the tab it came from.** Today the redirect is `/?done=…` (`server.py:124`) and every error page's Back link is `/`, so an Approve from All inbox lands on Queue. On All inbox, the forms post to `/approve?all=1&next=…` and `/reject?all=1&next=…`. The handler already routes on the path alone, so the posted fields don't change. The redirect and the Back links keep `all=1`.
- **States:**
  - **Empty:** what fills the inbox, with the commands. A hook files sessions, and `agent-memory land <repo>` files default-branch commits.
  - **Offline:** the server's chip turns amber, and each footer says the note will queue.
  - **Not configured:** there is no home server, so no home chip. A red chip says no server is set up and names the command that sets one, and each footer says Approve and Reject need a server, as the banner does today (`render.py:192`).
  - **Failed:** a bordered panel, each item with its error and each command in its own block.
  - **Long note:** an amber line under the note, which keeps `aria-live`.
- **A long queue.** Over five bundles, an index sits above them: one row per bundle, with repo, kind dot and time, linking to it. `j` and `k` move between bundles, and no key approves or rejects. They do nothing while focus is in an input, a textarea, a select or anything editable, or while a modifier key is held, so typing "j" in the note never jumps away. They only move, so a stray press does no harm. WCAG 2.1.4 asks more of single-key shortcuts, a way to turn them off or remap them, or keys that work only while a component has focus; this page doesn't claim it.
- **Error pages** (the 400 and 409 answers) link the same stylesheets and keep their Back link.
- **Accessibility.** Real `<label>`s, visible focus on every control including the segmented ones, AA contrast in both themes as measured above, and `prefers-reduced-motion` respected.

## Review of every PR

As in the earlier plans: after each PR is opened, an independent read-only Opus agent reviews it, with the PR, its section below, AGENTS.md "Do not" and [context.md](context.md) as its brief. Blocking and should-fix findings are fixed on the same PR, and nits go in `review-ui-<pr>-review-findings.md` in the side-session notes folder, never committed. Each PR's reviewer also gets before and after screenshots, in light and dark, of the page rendered with sample data. They're kept next to the findings file and not committed.

## PRs, in order

### PR 0: This plan, and the exception

- This file, linked from AGENTS.md's "Working here".
- **AGENTS.md "Do not":** the dependency line gains its one exception: the review page's stylesheet, Pico CSS, vendored as one pinned and hashed file in `agent_memory_assets`, with its licence file next to it. No other CSS or JS library, no Python package and no build step.
- **`pyproject.toml`:** the comment on `dependencies = []` names the vendored stylesheet. The list stays empty.

### PR R1: Pico, the asset route and the tokens

- Vendor `pico.jade.min.css` and its licence as above, checked against both hashes. Add the NOTICE paragraph and the licence metadata.
- `do_GET` routes by path: `/` is the page, `/assets/<name>` a file, and anything else a 404. Today `/favicon.ico` builds the whole page, whoami included.
- Add `review.css` with the tokens, the type scale, the surfaces and the Pico fixes from [How Pico is used](#how-pico-is-used), and move the page script to `review.js`.
- Add the `/assets/<name>` route.
- The page links Pico and `review.css`, and drops the old inline styles. The markup barely changes, so this PR mostly restyles.
- **Tests:**
  - The vendored file's SHA-256 matches `PICO_SHA256`, so nobody edits Pico by hand.
  - `review.css` has no `!important`.
  - None of the served CSS has `@import`, `@font-face` or a remote `url()`, so the page never reaches the network.
  - `pyproject.toml`'s `package-data` names all four files, and CI's wheel and sdist checks (`.github/workflows/test.yml:42-44`) look for each of them. `test_packaging.py` builds no wheel, so the check lives there.
  - The route serves each of them with its type and `Cache-Control`, refuses any other name with a 404 (`../`, encoded slashes, `/assets/` alone), and keeps the Host check.
  - The page links both stylesheets and the script, each with its own content hash in `?v=`.
  - The page tests that assert on the inline script (`test_capture_review_fixes.py:303-304`) assert on `review.js` instead. The other page tests pass unchanged.
- **`scripts/release-check`:** fails when the Pico file doesn't match its pin.

### PR R2: The bar and the bundle sheet

- The bar with the product name, the Queue and All inbox tabs, and the chips. The done line.
- The bundle header with its badges and icons, readable times, and the `owner/name` heading.
- The source, including the commit list with radios for a session bundle with several candidates.
- The note with its label, the side column with Filed under and Linked record folded, and the sticky footer with Send to.
- **Tests:**
  - The Approve form, with the footer's Send to, still posts every field it posts today. A small `html.parser` helper in the tests collects the controls a form submits: its own, plus those joined to it with `form=`, skipping disabled controls and those in a disabled fieldset.
  - The exact-markup asserts in `test_cutover.py` move with the markup; what they check stays.
  - The Reject button belongs to the Reject form, and that form holds only `session_id` and `tool`.
  - Filed under opens when a value needs attention, and Linked record starts closed.
  - A time renders with its ISO value in `datetime`.
  - The tabs link `/` and `/?all=1`, and the current one has `aria-current`.
  - On All inbox, a bundle the queue hides has the "Not on main yet" badge and its `keep` command, and a pinned or landed one has neither.
  - The PR badge links only for a github.com remote.
  - The tests in `test_cutover.py` that post to `/approve` and `/reject` pass unchanged.

### PR R3: The controls and the flow

- Kind and Domain as segmented controls, with the disabled reason tied by `aria-describedby`.
- The page script for the note's label, "Files as", the Filed under summary and Send to.
- The busy state on submit, the fragment after Approve or Reject, and keeping the All inbox tab through the redirect.
- **Tests:**
  - A bundle without commits shows Change disabled, with its reason.
  - The checked radio matches today's default kind and domain.
  - The redirect names the next bundle from the form's `next`, and a `next` that isn't `[A-Za-z0-9_-]+` is dropped.
  - No POST runs `offered()`.
  - An Approve, a Reject and an error page from All inbox all lead back to `/?all=1`, and from Queue to `/`.
  - The title leads with what the last Approve or Reject did, and Enter in the Approve form never approves.

### PR R4: States and long queues

- The empty, offline, failed and long-note states, and styled error pages.
- The index over five bundles, and `j` and `k`.
- **Tests:**
  - Each state renders from its status: no bundles, no server configured, an unreachable server, a failed item, a long note.
  - The index appears at six bundles and not at five.
  - An error page links the stylesheets, names what didn't go through, and keeps Back.
  - All inbox runs the same git as Queue, and the plain `:root` check reads rules inside `@media` and in selector lists.
- **Each footer says where its note goes:** home, home that didn't answer (it queues), no server, or no route, with the `route set` command.
- **Docs:** the review page in the README, and a screenshot in `docs/images/` if Miguel wants one there.

## Out of this plan

- Any CSS or JS library besides Pico, a single-page app, a JSON API, a build step or npm.
- Web fonts, vendored or fetched. The critique noted that a vendored Inter (OFL) would give the same metrics on every system, and rated it low priority, since the system font already serves macOS well. It would need its own exception.
- Keys that approve or reject. An approve by a stray key press is hard to undo. `j` and `k` only move.
- Any change to what Approve stores or where it sends it.
- A page on the server.

## Risks to watch

- **Fighting Pico.** The critique's revision needed 95 rules, about a quarter of Pico's. If `review.css` reaches about half, plain CSS was the better choice, and that PR's review should say so. A rule that needs a long selector to beat Pico is the early sign. A new collision goes in the table in [How Pico is used](#how-pico-is-used).
  After R4, `review.css` has 174 rule blocks to Pico's 384, about 45%: R3 had 120. R4's review says so. Most of R4's rules style what Pico has no part in (the index grid, the failed panel, commands, `kbd`), and its five collisions are in the table. Pico still does the reset, forms, dark mode, the busy state and tooltips.
- **`light-dark()` needs a 2024 browser:** Chrome 123, Safari 17.5 or Firefox 120. In an older one every declaration that uses a token is dropped: cards and banners lose their borders and backgrounds, and muted text takes the body colour, because the `:root:root` override still replaces Pico's. Plainer, still usable.
- **Pico's element selectors.** Pico styles bare elements, so the `pre` blocks in the Failed panel and the `code` in commands may change. The R1 and R4 screenshots cover the Failed panel.
- **A stale summary.** Without JS, Filed under's summary keeps its load-time values after an edit. The inputs are what posts, and they are right.
- **The vendored file in reviews.** 83 KB of minified CSS in a diff hides nothing a reviewer can read. The hash test and the two-source check are what review it.

## Questions for Miguel

1. Is the note in sans, as the critique proposed, fine, or should it go back to the drafts' serif?
2. Are `j` and `k` for moving between bundles welcome? The earlier drafts had no keys at all. They only move, and only when you aren't typing.
