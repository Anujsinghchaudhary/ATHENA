"""The live preview panel beside the chat: what the agents built, running in a sandbox, and its code.

Web artifacts (HTML, SVG, CSS, JavaScript) run through ``components.html`` inside the sandbox document from
``preview.build_sandbox_document``; nothing else on the console renders model output as HTML. Other languages are
shown as code and never run. The run page reruns when new events arrive, so the panel follows the run live.
"""

from __future__ import annotations

from collections.abc import Sequence

import streamlit as st
import streamlit.components.v1 as components

from athena.ui import format as fmt
from athena.ui.preview import MAX_PREVIEW_CHARS, PreviewArtifact, build_sandbox_document

PREVIEW_HEIGHT = 560
CHOICE_KEY = "preview_artifact"
_SEEN = "preview_seen"  # (scope, labels) last shown, so a new artifact is selected when it arrives
_RELOAD = "preview_reload"
NOT_RUNNABLE = "Live preview is not available for this language. Running generated code requires a sandbox."
TOO_LARGE = (f"This page is too large to preview live (over {MAX_PREVIEW_CHARS:,} characters). Download it from "
             "the Code tab to open it in your browser.")


def labels(artifacts: Sequence[PreviewArtifact]) -> list[str]:
    """'HTML · reply 2' for each artifact; a repeat in the same reply gets ' (2)', ' (3)', ... so labels are unique.
    Titles come from fixed tables (``preview``, ``fmt.code_language``), never from model text."""
    result: list[str] = []
    for artifact in artifacts:
        base = f"{artifact.title} · reply {artifact.message_index + 1}"
        label, number = base, 1
        while label in result:
            number += 1
            label = f"{base} ({number})"
        result.append(label)
    return result


def _reload() -> None:
    st.session_state[_RELOAD] = st.session_state.get(_RELOAD, 0) + 1


def _choose(artifacts: Sequence[PreviewArtifact], scope: str) -> PreviewArtifact:
    """The latest artifact, unless the reader picked another and nothing new has arrived since."""
    names = labels(artifacts)
    if len(artifacts) == 1:
        return artifacts[0]
    seen = (scope, tuple(names))
    if st.session_state.get(_SEEN) != seen or st.session_state.get(CHOICE_KEY) not in names:
        st.session_state[CHOICE_KEY] = names[-1]
    st.session_state[_SEEN] = seen
    choice = st.selectbox("Artifact", names, key=CHOICE_KEY, label_visibility="collapsed")
    return artifacts[names.index(choice)]


def render_preview_panel(artifacts: Sequence[PreviewArtifact], *, scope: str = "") -> None:
    """``artifacts``: from ``preview.collect_artifacts``, not empty. ``scope``: the run id, so a choice made on one
    run does not carry over to another."""
    if not artifacts:
        return
    with st.container(key="preview-panel", gap="small"):
        with st.container(horizontal=True, vertical_alignment="center", key="preview-bar"):
            st.markdown("**:material/preview: Live preview**", width="content")
            st.space("stretch")
            st.button("Reload", key="preview-reload", icon=":material/refresh:", type="tertiary", on_click=_reload,
                      help="Run the page again from the start.")
        artifact = _choose(artifacts, scope)
        if len(artifacts) == 1:
            st.text(labels(artifacts)[0])
        preview_tab, code_tab = st.tabs(["Preview", "Code"])
        with preview_tab:
            if artifact.kind != "web":
                st.info(NOT_RUNNABLE, icon=":material/code_off:")
            elif artifact.too_large:
                st.info(TOO_LARGE, icon=":material/data_alert:")
            else:
                with st.container(key="preview-frame"):
                    components.html(build_sandbox_document(artifact, reload=st.session_state.get(_RELOAD, 0)),
                                    height=PREVIEW_HEIGHT, scrolling=False)
        with code_tab:
            highlight = "html" if artifact.kind == "web" else fmt.code_language(artifact.language)[2]
            st.code(artifact.source, language=highlight)
            if artifact.kind == "web":
                st.download_button("Download .html", artifact.source, file_name="athena-preview.html",
                                   mime="text/html", key="preview-download", icon=":material/download:")
