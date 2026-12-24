# ATHENA console: UI design

The console follows the layout of ChatGPT. Each run is a conversation: you write a task, the agents answer with
their work, and when they need a decision you reply by approving or rejecting.

![Home](screenshots/home.png)

## Layout

| Area | Contents |
| --- | --- |
| Sidebar | New run, a Skills & Agents entry under it, search, runs waiting for review, run history grouped by day (Today, Yesterday, Previous 7 days, Previous 30 days, Older), and an account menu at the bottom. Admins also get a Mine / Everyone switch under New run (default Mine). The account menu holds Settings and Your API keys; guests also find Sign in with Google (when configured) and a collapsed Use an access token form, everyone else Sign out |
| Run page reply | When a run you started has finished, a Reply to ATHENA box at the bottom continues the conversation; your reply shows as your message and the agents answer below it. On a model with vision the box also attaches images (see [Images](#images)) |
| Home (new run) | A greeting, the composer, a model picker (built-in models and every model of your verified API connections; each row has the company logo, green for free and blue for paid, a Free or Paid pill, and an Auto row at the top that uses the most efficient free model, and only quota-free ones once today's free runs are used; with more than 8 models a search box filters the rows, at most 50 shown; the built-in default is marked "(default)"), a reasoning effort dropdown (the chosen model's efforts, or a disabled Not available), an Agent dropdown right beside it (ATHENA (default) or one of your saved custom agents, a checkbox for every installed skill with the agent's own skills ticked and greyed out, and Install skills / Build an agent shortcuts to the Skills & Agents page), a step-budget popover, an Add API button, a Replay or Live badge for the selected model, the free runs left today (guests and Google users), a "waiting for your review" shortcut for your own paused runs, and a suggestion that starts the recorded task. Guests see a banner that their runs last as long as the tab, with Sign in with Google when it is configured |
| Run | A header (status, Details popover with provider, model, the custom agent and skills when the run has them, progress and tool ledger, Refresh, and an Agent map button that shows or hides the [agent map](#agent-map)), then the conversation and, when the run is paused, a review bar with Approve / Reject. When the agents' replies hold code, a [live preview](#live-preview) panel opens beside the conversation |
| Settings | A dialog from the account menu with four tabs: API connections, Preferences, Account, System |
| Skills & Agents | A page from the sidebar (`/skills`) with two tabs, saved in ATHENA's memory for your account (a guest's for the tab's session). Skills: Install from GitHub (a repository, folder, file, raw.githubusercontent.com link or `owner/repo/path`), Upload a skill (`SKILL.md` or a `.zip` of the skill folder; a skill with the name of one you have replaces it, and the confirmation says Updated), and a card per installed skill with its source badge, a Source link for GitHub skills, View (the instructions as code) and Remove. Agents: the Build an agent from scratch form (name, what it is for, role and goal, rules one per line, answer style, skills) with a live preview of what ATHENA will be told and Save to memory, then a card per saved agent with Use in a new run, Edit and Delete. Skill and agent text is shown as plain text or code, never as Markdown |

## How a run reads as a conversation

| Turn | Shows |
| --- | --- |
| Your message | The task, right-aligned in a bubble, with who started it and when, and thumbnails of the images attached to it |
| ATHENA (helmeted Athena avatar) | A collapsed "Worked through N steps · M tool calls" panel with every step, the specialist's report, and, when a review is needed, the reason and one card per proposed action listing every argument |
| Reviewer (gavel avatar) | Approved or Rejected, the reviewer's name and comment |
| ATHENA, final | The final answer, or why the run stopped or failed |

`athena.ui.format.conversation` turns the run's audit events into these turns and is unit-tested.

## Agent map

![The agent map of a run paused for review](screenshots/agent-map.png)

As soon as you send a task from the composer, the console opens the run page. Its header has an **Agent map**
button (key `agent-map`); it shows the map between the header and the conversation and then reads **Hide agent
map**. The map is closed by default.

The map is a mind map of the run with the task at the root, then Supervisor, which branches to Researcher, Operator,
Human review and Finalize. Researcher and Operator branch to Tools. Every node shows its name, its state in words
(Working, ✓ Done, Waiting, Stopped, and Proposed or Not run for tool calls) and up to two lines of what it is doing:

| Node | Its task while it works |
| --- | --- |
| Supervisor | The run's task |
| Researcher, Operator | The supervisor's delegate instructions |
| Tools | The labels of the tools being called (an unknown tool reads "Unknown tool") |
| Human review | The fixed label of the escalation kind, never the model's reason |
| Finalize | Writing the final answer (Wrote the final answer once the run completes) |

The node that is working now glows: a halo behind it pulses, its label pulses, and a dash moves along the edge
into it. While the run waits for a reviewer the Human review node and its edge are orange. Finished nodes are
marked done; when a run is rejected or fails, the node that was working is marked stopped. Tools is marked done
only once a tool result arrives: actions waiting for approval are marked Proposed and, if the run is rejected or
fails before they run, Not run. With
`prefers-reduced-motion` the animation stops and a static halo remains. Under the map a plain-text line says who
is working on what (for example "Researcher is working: ..." or "Waiting for Human review: Actions need
approval"), so the state is never shown by color alone.

**Estimated time of completion.** The caption under the map gives an estimate, for example "About 40 s left · done
around 14:32". It is a heuristic, not a promise:

1. Pace is the run's average seconds per LLM call over working time, from `run_started` to the last `llm_call`,
   without the time spent waiting for a review. Before the first LLM call the pace is 8 s
   (`DEFAULT_SECONDS_PER_STEP`).
2. Remaining calls are the 7 calls of the recorded scenario (`TYPICAL_LLM_CALLS`) minus the calls made so far, at
   least 1, and never more than the steps left in the current approval window (`max_steps`). The steps used are
   the larger of the run's `step_count` and its `llm_call` events, because the worker writes `step_count` only
   when the run pauses or finishes.
3. The estimate is remaining calls times pace, less the time since the last event (at most one call's worth), and
   at least 1 s. The caption also shows how many calls are done and the pace so far ("3 of about 7 LLM calls
   done", or "9 LLM calls done" once a run goes past 7).

A paused run reads "Paused for review" with the calls expected after approval, a completed run "Finished in" its
duration, and a rejected or failed run "Stopped" or "Failed".

**Live updates.** While the run is queued or running, the map refreshes itself every 2 seconds
(`st.fragment(run_every=2)`), independent of the auto-refresh preference, and stops once the run pauses or
ends. If a refresh fails, the last map stays with a short note ("the API is unreachable", or the HTTP status). An
expired session (401), lost access (403) or a removed run (404) stops the polling instead: the whole page reloads
and shows the error, and a 401 signs you out.

**Limit.** `GET /runs/{id}` returns the first 200 audit events of a run. A very long run (roughly 60 or more LLM
steps across several reviews) goes past that, and from then on the map's active node and pace stop advancing
while the status still reads running. The conversation view has the same limit.

**How it is drawn.** `mindmap.build_map` derives the map from `GET /runs/{id}` (status, audit events, pending
escalation, step count and budget); no API change was needed. `mindmap.render_svg` draws a self-contained SVG.
The task and the delegate instructions are untrusted, so all text in the SVG is HTML-escaped, and the SVG holds no
script, `foreignObject` or SMIL animation. The console shows it with `st.image`, because `st.html` strips inline
SVG. Page CSS does not reach an SVG shown as an image, so the glow styles in `assets/mindmap.css` are embedded in
the SVG, in light or dark colors to match the theme.

## Live preview

When the agents' replies on a run page contain fenced code, a **Live preview** panel opens beside the chat (the
page widens and the conversation takes the left 3/5; on a narrow screen the panel stacks under it). The panel
stays in view while the conversation scrolls, and it follows the run: each time new events arrive the page
reruns and the panel shows the latest artifact. With several artifacts a dropdown lists them ("HTML · reply 2");
the newest is selected whenever one arrives, otherwise your choice stays. Runs without code keep the
single-column chat, and the reply bar stays at the bottom either way.

| Code in a reply | Preview tab | Code tab |
| --- | --- | --- |
| `html` (or an untagged block starting with `<!doctype html>` or `<html>`) | The page, running. The reply's `css` and `js` blocks are merged in (CSS at the end of the head, JavaScript at the end of the body) | The page as it runs, and Download .html |
| `svg` | The image, centered in a minimal page | Same |
| `css` or `js` without HTML | Both in one minimal page | Same |
| Any other language (Python, shell, ...) | "Live preview is not available for this language. Running generated code requires a sandbox." It never runs | The code |

Only the model's replies count (specialist reports, earlier answers, the final answer), never your task or your
messages. A block whose closing fence has not arrived is skipped, and pages over 200,000 characters are not run
(they can still be downloaded). **Reload** runs the page again from the start. A downloaded page opened in your
browser runs outside the sandbox, so open it only if you trust it.

The page runs in a sandbox: an `<iframe sandbox="allow-scripts">` inside Streamlit's component frame, under a
policy that blocks every network request. Scripts, inline styles and `data:` images work; external scripts,
stylesheets, fonts, images, `fetch`, WebSockets, form posts, popups, navigation of the console and navigation of
the frame to another site do not. Generated pages must therefore be self-contained, which is what the supervisor
is told to produce (see [threat-model.md](threat-model.md#llm10-improper-output-handling-2025-llm05)).

## Images

The composer on the home page and the Reply to ATHENA box accept images when the chosen model can view them (the
`vision` flag of `GET /models`, or `image_input.vision` of the run for a reply): the paperclip of `st.chat_input`
(`accept_file="multiple"`) takes PNG, JPG, JPEG, WEBP and GIF files, up to `ATHENA_IMAGE_MAX_PER_MESSAGE` at
`ATHENA_IMAGE_MAX_BYTES` each. A caption under the composer says that images go to the model's provider. On a
model without vision the paperclip is not offered and the caption says the model cannot view images; while a run
waits for your review, typing in the box rejects the step, so that path takes text only.

What is sent (`athena.ui.attachments.build_submission`, unit-tested): text only; images only, with the text
"Please analyse the attached image(s)."; or both. Too many files, an empty file or one over the size limit shows
a warning and sends nothing. The API checks everything again.

On the run page each message with images shows thumbnails (220 px wide) under its text; Streamlit's fullscreen
button on a thumbnail shows the image at full size. The bytes come from
`GET /runs/{id}/attachments/{attachment_id}` and are cached per user (the username is part of the cache key).
File names are sanitized (`athena.images.safe_filename`) and rendered with `st.text`, never as Markdown or HTML.

## Principles

1. **Show exactly what will run.** Each proposed action appears with every argument above the Approve button.
2. **Status is never color alone.** Each status has a label and an icon.
3. **Untrusted text is plain text.** Tasks, model output, tool arguments and results use `st.text`, `st.code` or
   `st.json`. Sidebar titles must be button labels, which render a Markdown subset, so they pass through
   `format.safe_label`, which keeps only letters, digits and plain punctuation. The one exception is the
   [live preview](#live-preview), which runs model-written pages only inside its sandbox.
4. **Settings follow the user.** Preferences are stored per user by the API.

## Settings

| Tab | Setting | Options | Default |
| --- | --- | --- | --- |
| API connections | Built-in providers, saved connections, Add a provider | see below | |
| Preferences | Auto-refresh while a run is active | Off, 5 s, 15 s, 30 s | 15 s |
| Preferences | Times | Relative, Absolute (your time zone) | Relative |
| Preferences | History length | 30, 60, 150 runs | 60 |
| Preferences | Built-in model preselected for new runs | Server default, OpenAI, Anthropic | Server default |
| Preferences | Confirm before approving or rejecting | on, off | on |
| Account | Who you are, your access (Admin, Signed in with Google, Guest, or Access token with its role), today's free runs on shared models, and how long your history lasts | read-only | |
| System | LLM mode, models, whether each key is set (never the key), limits, links to traces and the API reference | read-only | |

Only the Preferences tab has a Save button, so it is clear what Save applies to. The dialog opens on Preferences
from the account menu's Settings, and on API connections from the account menu's Your API keys and from Add API
on the home screen. Closing the dialog refreshes the page, so a new connection's models are in the model picker at once.

## API connections

![A verified connection](screenshots/connection-verified.png)

The tab has three parts:

1. **Built in**: OpenAI and Anthropic as configured by the server's environment, each with a Connected or Not
   connected badge, and a Replay or Live badge for the LLM mode.
2. **Your API keys** (and, for admins, **Shared with everyone** above it): one card per connection with its status
   badge, the last Verify message, the base URL, the key's last four characters, when it was last verified, its
   models in an expander, and Verify (checks the stored key again) and Remove. Only the owner sees a private
   connection; everyone else sees shared connections only as models in the dropdown, marked "(shared)".
3. **Add a provider**: a row of provider tiles. Picking one opens a form with the provider's description, a link
   to its key page, and Name, Base URL (Ollama and Other only) and API key fields. Kiro, Ollama and Other take a
   custom URL, so only admins get those tiles. Admins also get a **Share with everyone as a free model** toggle.

The form's fields and its Verify button sit in one `st.form`, so Verify sends all three values together. (With
separate inputs, each field commits on blur with its own rerun, and a Verify click right after typing the key
could reach the server before the key did.) The result shows under the form: a green **Connected** badge with
the model count and the first models, or a red **Not connected** badge with the reason. **Save connection** stays
disabled until Verify succeeded for the same provider, URL and key (`connections_ui._fingerprint`); the API
probes the provider again on save. A Save that fails, for example because the name is taken, shows the reason
under the button and keeps the form.

The Kiro tile shows a note before the form: Kiro's API does not accept function tools, so a Kiro Crew gateway
can be verified and its agents listed, but its connection is marked as unable to run tasks and is left out of the
model dropdown.

| Model dropdown | Kiro note, dark theme |
| --- | --- |
| ![The home screen's model dropdown with a connection's models](screenshots/model-dropdown.png) | ![The Kiro tile and its note](screenshots/connections-kiro-dark.png) |

Theme: light and dark follow the OS setting (switch in the ⋮ menu). Streamlit's own widgets (primary buttons,
links, sliders) use the indigo `primaryColor` set in `.streamlit/config.toml` (#4C5BD4 light, #5B67E8 dark).
The stylesheet's own indigo in `src/athena/ui/assets/chat.css` starts from #4C5BD4 and mixes in the text color
(see the design system below), so it lands near #4552BB on light pages and #626FD8 on dark ones.

## Design system

`src/athena/ui/assets/chat.css` is the console's only styling layer (no JavaScript, no build step). `app.py`
injects it as a static `<style>` block. It is organized in numbered sections: foundations, rhythm, sidebar,
sign-in, composer, conversation, run page. Rules hook onto Streamlit's `data-testid` attributes and the
`st-key-<key>` classes that keyed containers and widgets get.

**Colors in both themes.** Streamlit 1.69 exposes no `--st-*` CSS variables for the theme and sets no theme
attribute, so the stylesheet cannot ask which theme is active. Instead the `--athena-*` tokens in section 1 derive
from `currentColor`, the theme's text color (dark on the light page, light on the dark page), with `color-mix`:

| Token | Value | Used for |
| --- | --- | --- |
| `--athena-surface`, `--athena-surface-strong` | 5 % and 9 % of the text color | Bubbles, chips, hover backgrounds |
| `--athena-border` | 14 % of the text color | Hairlines and card borders |
| `--athena-primary` | Indigo mixed 86 % with the text color | Action card edge, focus ring, active row, Working dot (fills and edges) |
| `--athena-primary-text` | Indigo mixed 60 % with the text color | Small indigo text: New run label, Working caption |
| `--athena-amber-text` | Deeper amber (#D97706) mixed 62 % with the text color | NEEDS REVIEW label |
| `--athena-shadow-sm`, `--athena-shadow-md` | Neutral black rgba | Raised composer, cards, sign-in card |

Small text colors are chosen for at least 4.5:1 contrast on both page and sidebar colors. Sidebar group labels use
the full text color at 72 % opacity rather than Streamlit's already faded caption color.
Browsers without `color-mix` get the plain rgba fallbacks, which read on both page colors.

**Components.**

| Component | Treatment |
| --- | --- |
| Composer (`home-hero`) | Rounded pill (1.75 rem radius), hairline border, layered shadow; an indigo ring and border while the field has focus |
| Composer row (`composer-bar`) and suggestions (`home-suggest`) | Model select, step budget and Add API as a row of rounded chips; suggestions are fully rounded chips that lift on hover |
| Sidebar | Highlighted New run button, pill search field, small uppercase group labels with letter spacing, rounded rows with a 150 ms hover, the open run as a tinted pill, status icons colored by `format.history_label` (icon plus label text, never color alone), hairline above the account menu |
| Conversation | 50 rem reading column, 1.6 line height; the user bubble has an asymmetric radius and a soft shadow, the reviewer's decision bubble a violet gavel accent; ATHENA's turns stay on the page background |
| Action cards | 1 rem radius, hairline border, soft shadow, 3 px indigo leading edge |
| Run header (`run-header`) | Title bar with a bottom hairline; a pulsing dot and the word **Working** (`run-pulse`) while the run is queued or running |
| Review card (`review-bar`) | Amber tint, orange leading edge, 1.25 rem radius, soft shadow |
| Sign-in (`sign-in-card`) | Centered card with border and shadow |
| Chrome | Thin scrollbars, indigo `:focus-visible` outlines, 160 ms color and background transitions |

**Motion.** Chat messages fade and slide in (`athena-fade-in-up`, about 250 ms); the Working dot pulses
(`athena-pulse`). A `@media (prefers-reduced-motion: reduce)` block turns off every animation and transition.

## Implementation

| Part | File |
| --- | --- |
| Entry point, navigation, session start (guest or Google) | `src/athena/ui/app.py`, `src/athena/ui/sign_in.py` |
| Launcher: writes Streamlit's `[auth]` secrets from the Google settings | `src/athena/ui/launch.py` |
| Pages | `src/athena/ui/views/home.py`, `src/athena/ui/views/run.py` |
| Sidebar, conversation turns, settings dialog | `src/athena/ui/chat.py` |
| API connections tab | `src/athena/ui/connections_ui.py` |
| Agent map: who works now, ETA, SVG (no Streamlit) | `src/athena/ui/mindmap.py`, styles in `src/athena/ui/assets/mindmap.css` |
| Agent map panel and its 2-second refresh | `src/athena/ui/mindmap_ui.py` |
| Live preview: artifacts and the sandbox document (no Streamlit), and the panel | `src/athena/ui/preview.py`, `src/athena/ui/preview_panel.py` |
| Labels, history groups, conversation turns, time formatting (no Streamlit) | `src/athena/ui/format.py` |
| Session (guest, Google or token session, preferences, notifications), API client | `src/athena/ui/session.py`, `src/athena/ui/client.py` |
| API used only by the console | `POST /auth/guest`, `POST /auth/google`, `DELETE /auth/session`, `GET /config`, `PUT /me/preferences`, `GET /me` (with preferences and quota), `GET /models`, `GET /providers`, the `/connections` endpoints, `max_steps` and `model_ref` on `POST /runs` |

## Screenshots

| Review | Completed run, dark theme |
| --- | --- |
| ![Review](screenshots/review.png) | ![Completed run in the dark theme](screenshots/completed-dark.png) |
| **Settings** | |
| ![Settings](screenshots/settings.png) | |

Screenshots were taken before the guest access model: they show a reviewer's console, without the guest banner.
