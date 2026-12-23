# ATHENA console: UI design

The console follows the layout of ChatGPT. Each run is a conversation: you write a task, the agents answer with
their work, and when they need a decision you reply by approving or rejecting.

![Home](screenshots/home.png)

## Layout

| Area | Contents |
| --- | --- |
| Sidebar | New run, search, runs waiting for review, run history grouped by day (Today, Yesterday, Previous 7 days, Previous 30 days, Older), and an account menu at the bottom with Settings, API connections and Sign out (hidden when the console signed you in automatically) |
| Home (new run) | A greeting, the composer, a model dropdown (built-in models and every model of your verified API connections), a step-budget popover, an Add API button, a Replay or Live badge for the selected model, a "waiting for your review" shortcut for reviewers, and a suggestion that starts the recorded task |
| Run | A header (status, Details popover with provider, model, progress and tool ledger, Refresh), then the conversation and, when the run is paused, a review bar with Approve / Reject |
| Settings | A dialog from the account menu with four tabs: API connections, Preferences, Account, System |

## How a run reads as a conversation

| Turn | Shows |
| --- | --- |
| Your message | The task, right-aligned in a bubble, with who started it and when |
| ATHENA (owl avatar) | A collapsed "Worked through N steps · M tool calls" panel with every step, the specialist's report, and, when a review is needed, the reason and one card per proposed action listing every argument |
| Reviewer (gavel avatar) | Approved or Rejected, the reviewer's name and comment |
| ATHENA, final | The final answer, or why the run stopped or failed |

`athena.ui.format.conversation` turns the run's audit events into these turns and is unit-tested.

## Principles

1. **Show exactly what will run.** Each proposed action appears with every argument above the Approve button.
2. **Status is never color alone.** Each status has a label and an icon.
3. **Untrusted text is plain text.** Tasks, model output, tool arguments and results use `st.text`, `st.code` or
   `st.json`. Sidebar titles must be button labels, which render a Markdown subset, so they pass through
   `format.safe_label`, which keeps only letters, digits and plain punctuation.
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
| Account | Name, role, how you are signed in (automatically by the console, or with a pasted token) | read-only | |
| System | LLM mode, models, whether each key is set (never the key), limits, links to traces and the API reference | read-only | |

Only the Preferences tab has a Save button, so it is clear what Save applies to. The dialog opens on Preferences
from the account menu's Settings, and on API connections from the account menu's API connections and from Add API
on the home screen. Closing the dialog refreshes the page, so a new connection's models are in the dropdown at once.

## API connections

![A verified connection](screenshots/connection-verified.png)

The tab has three parts:

1. **Built in**: OpenAI and Anthropic as configured by the server's environment, each with a Connected or Not
   connected badge, and a Replay or Live badge for the LLM mode.
2. **Your connections**: one card per saved connection with its status badge, the last Verify message, the base
   URL, the key's last four characters, when it was last verified, and its models in an expander. Reviewers get
   Verify (checks the stored key again) and Remove on each card.
3. **Add a provider** (reviewers only): a row of provider tiles. Picking one opens a form with the provider's
   description, a link to its key page, and Name, Base URL (Ollama and Other only) and API key fields.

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

Theme: light and dark follow the OS setting (switch in the ⋮ menu), indigo accent, set in `.streamlit/config.toml`;
layout refinements (reading width, compact history, user bubbles) in `src/athena/ui/assets/chat.css`.

## Implementation

| Part | File |
| --- | --- |
| Entry point, navigation, sign-in gate | `src/athena/ui/app.py`, `src/athena/ui/sign_in.py` |
| Pages | `src/athena/ui/views/home.py`, `src/athena/ui/views/run.py` |
| Sidebar, conversation turns, settings dialog | `src/athena/ui/chat.py` |
| API connections tab | `src/athena/ui/connections_ui.py` |
| Labels, history groups, conversation turns, time formatting (no Streamlit) | `src/athena/ui/format.py` |
| Session (token, preferences, notifications), API client | `src/athena/ui/session.py`, `src/athena/ui/client.py` |
| API used only by the console | `GET /config`, `PUT /me/preferences`, `GET /me` (with preferences), `GET /models`, `GET /providers`, the `/connections` endpoints, `max_steps` and `model_ref` on `POST /runs` |

## Screenshots

| Review | Completed run, dark theme |
| --- | --- |
| ![Review](screenshots/review.png) | ![Completed run in the dark theme](screenshots/completed-dark.png) |
| **Settings** | **Sign-in** |
| ![Settings](screenshots/settings.png) | ![Sign-in](screenshots/sign-in.png) |
