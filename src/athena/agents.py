"""Custom agents: a named persona built from the agent builder's fields, plus the run profile snapshot.

A custom agent steers the existing supervisor, researcher and operator through their system prompts. It cannot add
tools or change the security rules. A run stores a snapshot of the chosen agent and skills, so editing or deleting
them later never changes a conversation already under way.
"""

from __future__ import annotations

import re
from typing import Any

AGENT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}")
MAX_AGENTS_PER_USER = 20
MAX_SKILLS_PER_RUN = 10
# Every LLM call of a run resends the profile (about 12k tokens at the cap). skills.MAX_SKILL_BYTES stays well
# below it, so one skill at its cap plus an agent at the builder's limits always fits.
MAX_PROFILE_CHARS = 48_000
_BULLET = re.compile(r"^(?:[-*\u2022]|\d+[.)])\s+")


def compose_instructions(name: str, role: str, rules: str, style: str) -> str:
    """The agent's instructions: who it is, its rules as bullets, its answer style. Empty parts are left out."""
    name, role, style = name.strip(), role.strip(), style.strip()
    head = " ".join(part for part in (f"You are {name}." if name else "", role) if part)
    bullets = [_BULLET.sub("", line.strip()) for line in rules.splitlines() if line.strip()]
    parts = [
        head,
        "Rules:\n" + "\n".join(f"- {rule}" for rule in bullets if rule) if any(bullets) else "",
        f"Answer style: {style}" if style else "",
    ]
    return "\n\n".join(part for part in parts if part)


def build_profile(agent: dict[str, Any] | None, skills: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The run's snapshot of the chosen agent and skills, or None when neither was chosen."""
    seen: set[str] = set()
    chosen: list[dict[str, Any]] = []
    for skill in skills:
        skill_id = str(skill["id"])
        if skill_id in seen:
            continue
        seen.add(skill_id)
        entry = {"id": skill_id, "name": skill["name"], "description": skill["description"],
                 "instructions": skill["instructions"]}
        if skill.get("source"):  # the prompt marks GitHub skills as third-party text
            entry["source"] = skill["source"]
        chosen.append(entry)
    if agent is None and not chosen:
        return None
    snapshot = ({"id": str(agent["id"]), "name": agent["name"], "instructions": agent["instructions"]}
                if agent is not None else None)
    size = sum(len(s["name"]) + len(s["description"]) + len(s["instructions"]) for s in chosen)
    if snapshot is not None:
        size += len(snapshot["name"]) + len(snapshot["instructions"])
    if size > MAX_PROFILE_CHARS:
        raise ValueError(f"The chosen agent and skills are too long together (over {MAX_PROFILE_CHARS} characters). "
                         "Choose fewer or shorter skills.")
    return {"agent": snapshot, "skills": chosen}
