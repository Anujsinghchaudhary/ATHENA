# ATHENA console: UI design

The console follows the layout of ChatGPT. Each run is a conversation: you write a task, the agents answer with
their work, and when they need a decision you reply by approving or rejecting.

![Home](screenshots/home.png)

## Layout

| Area | Contents |
| --- | --- |
| Sidebar | New run, search, runs waiting for review, run history grouped by day (Today, Yesterday, Previous 7 days, Previous 30 days, Older), and an account menu at the bottom with Settings and Sign out |
| Home (new run) | A greeting, the composer, a provider switch, a step-budget popover, a "waiting for your review" shortcut for reviewers, and a suggestion that starts the recorded task |
| Run | A header (status, Details popover with provider, progress and tool ledger, Refresh), then the conversation and, when the run is paused, a review bar with Approve / Reject |
| Settings | A dialog from the account menu with four tabs: General, Runs and reviews, Account, System |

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
| General | Auto-refresh while a run is active | Off, 5 s, 15 s, 30 s | 15 s |
| General | Times | Relative, Absolute (your time zone) | Relative |
| General | History length | 30, 60, 150 runs | 60 |
| Runs and reviews | Provider for new runs | Server default, OpenAI, Anthropic | Server default |
| Runs and reviews | Confirm before approving or rejecting | on, off | on |
| Account | Name, role, how the token is kept | read-only | |
| System | LLM mode, models, whether each key is set (never the key), limits, links to traces and the API reference | read-only | |

Theme: light and dark follow the OS setting (switch in the ⋮ menu), indigo accent, set in `.streamlit/config.toml`;
layout refinements (reading width, compact history, user bubbles) in `src/athena/ui/assets/chat.css`.

## Implementation

| Part | File |
| --- | --- |
| Entry point, navigation, sign-in gate | `src/athena/ui/app.py`, `src/athena/ui/sign_in.py` |
| Pages | `src/athena/ui/views/home.py`, `src/athena/ui/views/run.py` |
| Sidebar, conversation turns, settings dialog | `src/athena/ui/chat.py` |
| Labels, history groups, conversation turns, time formatting (no Streamlit) | `src/athena/ui/format.py` |
| Session (token, preferences, notifications), API client | `src/athena/ui/session.py`, `src/athena/ui/client.py` |
| API used only by the console | `GET /config`, `PUT /me/preferences`, `GET /me` (with preferences), `max_steps` on `POST /runs` |

## Screenshots

| Review | Completed run, dark theme |
| --- | --- |
| ![Review](screenshots/review.png) | ![Completed run in the dark theme](screenshots/completed-dark.png) |
| **Settings** | **Sign-in** |
| ![Settings](screenshots/settings.png) | ![Sign-in](screenshots/sign-in.png) |
