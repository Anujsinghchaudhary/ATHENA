"""Skills and custom agents saved in ATHENA's memory, per user. Every query is scoped by owner."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from psycopg import Connection, errors
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from athena.agents import MAX_AGENTS_PER_USER
from athena.skills import MAX_SKILLS_PER_USER, ParsedSkill

_SKILL_META = "id, name, description, source, source_url, length(instructions) AS chars, created_at, updated_at"
_AGENT_COLS = "id, name, description, role, rules, style, instructions, skill_ids, created_at, updated_at"
_AGENT_FIELDS = ("name", "description", "role", "rules", "style", "instructions")


class DuplicateName(Exception):
    """The owner already has an agent with this name (names are compared ignoring case)."""


class LimitReached(Exception):
    """The owner already has as many skills or agents as allowed."""


def _skill_view(row: dict[str, Any]) -> dict[str, Any]:
    view = {
        "id": str(row["id"]),
        "name": row["name"],
        "description": row["description"],
        "source": row["source"],
        "source_url": row["source_url"],
        "chars": row["chars"],
        "created_at": row["created_at"].isoformat(),
        "updated_at": row["updated_at"].isoformat(),
    }
    if "instructions" in row:
        view["instructions"] = row["instructions"]
    return view


def _agent_view(row: dict[str, Any], skill_names: dict[str, str]) -> dict[str, Any]:
    # Skills deleted since the agent was saved are dropped from the view.
    kept = [str(skill_id) for skill_id in row["skill_ids"] or [] if str(skill_id) in skill_names]
    return {
        "id": str(row["id"]),
        **{field: row[field] for field in _AGENT_FIELDS},
        "skill_ids": kept,
        "skills": [{"id": skill_id, "name": skill_names[skill_id]} for skill_id in kept],
        "created_at": row["created_at"].isoformat(),
        "updated_at": row["updated_at"].isoformat(),
    }


def _lock_owner(conn: Connection[Any], kind: str, owner: str) -> None:
    """Serializes one owner's saves of one kind, so concurrent requests cannot pass the limit together."""
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"athena-{kind}:{owner}",))


class LibraryStore:
    def __init__(self, pool: ConnectionPool) -> None:
        self.pool = pool

    # --- skills -------------------------------------------------------------------------------------------------

    def list_skills(self, owner: str) -> list[dict[str, Any]]:
        """The owner's skills without their instructions."""
        with self.pool.connection() as conn:
            rows = conn.execute(f"SELECT {_SKILL_META} FROM skills WHERE owner = %s ORDER BY lower(name)",
                                (owner,)).fetchall()
        return [_skill_view(row) for row in rows]

    def get_skill(self, skill_id: str, owner: str) -> dict[str, Any] | None:
        found = self.get_skills([skill_id], owner)
        return found[0] if found else None

    def get_skills(self, skill_ids: Sequence[str | uuid.UUID], owner: str) -> list[dict[str, Any]]:
        """The owner's skills among ``skill_ids``, with instructions, in the given order. Others are left out."""
        ids = [str(skill_id) for skill_id in skill_ids]
        if not ids:
            return []
        with self.pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {_SKILL_META}, instructions FROM skills WHERE owner = %s AND id = ANY(%s::uuid[])",
                (owner, ids),
            ).fetchall()
        by_id = {str(row["id"]): _skill_view(row) for row in rows}
        return [by_id[skill_id] for skill_id in dict.fromkeys(ids) if skill_id in by_id]

    def save_skill(self, owner: str, parsed: ParsedSkill, source: str,
                   source_url: str | None) -> tuple[dict[str, Any], bool]:
        """Install a skill, or update the owner's skill of the same name. Returns (skill, created)."""
        with self.pool.connection() as conn, conn.transaction():
            _lock_owner(conn, "skills", owner)
            others = conn.execute(
                "SELECT count(*) AS n FROM skills WHERE owner = %s AND lower(name) <> lower(%s)",
                (owner, parsed.name),
            ).fetchone()["n"]
            if others >= MAX_SKILLS_PER_USER:
                raise LimitReached("skills")
            row = conn.execute(
                f"""
                INSERT INTO skills (id, owner, name, description, instructions, source, source_url)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (owner, lower(name)) DO UPDATE
                SET name = EXCLUDED.name, description = EXCLUDED.description,
                    instructions = EXCLUDED.instructions, source = EXCLUDED.source,
                    source_url = EXCLUDED.source_url, updated_at = now()
                RETURNING {_SKILL_META}, instructions, (xmax = 0) AS inserted
                """,
                (str(uuid.uuid4()), owner, parsed.name, parsed.description, parsed.instructions, source,
                 source_url),
            ).fetchone()
        return _skill_view(row), bool(row["inserted"])

    def delete_skill(self, skill_id: str, owner: str) -> bool:
        """Remove the skill and take it out of the owner's agents. Runs keep their own snapshot."""
        with self.pool.connection() as conn, conn.transaction():
            deleted = conn.execute("DELETE FROM skills WHERE id = %s AND owner = %s",
                                   (skill_id, owner)).rowcount
            if deleted:
                conn.execute(
                    "UPDATE custom_agents SET skill_ids = skill_ids - %s, updated_at = now() "
                    "WHERE owner = %s AND skill_ids ? %s",
                    (str(skill_id), owner, str(skill_id)),
                )
        return bool(deleted)

    # --- agents -------------------------------------------------------------------------------------------------

    def _skill_names(self, conn: Connection[Any], owner: str) -> dict[str, str]:
        rows = conn.execute("SELECT id, name FROM skills WHERE owner = %s", (owner,)).fetchall()
        return {str(row["id"]): row["name"] for row in rows}

    def list_agents(self, owner: str) -> list[dict[str, Any]]:
        with self.pool.connection() as conn:
            rows = conn.execute(f"SELECT {_AGENT_COLS} FROM custom_agents WHERE owner = %s ORDER BY lower(name)",
                                (owner,)).fetchall()
            names = self._skill_names(conn, owner)
        return [_agent_view(row, names) for row in rows]

    def get_agent(self, agent_id: str, owner: str) -> dict[str, Any] | None:
        with self.pool.connection() as conn:
            row = conn.execute(f"SELECT {_AGENT_COLS} FROM custom_agents WHERE id = %s AND owner = %s",
                               (agent_id, owner)).fetchone()
            names = self._skill_names(conn, owner) if row else {}
        return _agent_view(row, names) if row else None

    def create_agent(self, owner: str, fields: dict[str, Any]) -> dict[str, Any]:
        """Save a new agent. ``fields`` has the builder's fields, the composed instructions and skill_ids."""
        try:
            with self.pool.connection() as conn, conn.transaction():
                _lock_owner(conn, "agents", owner)
                count = conn.execute("SELECT count(*) AS n FROM custom_agents WHERE owner = %s",
                                     (owner,)).fetchone()["n"]
                if count >= MAX_AGENTS_PER_USER:
                    raise LimitReached("agents")
                row = conn.execute(
                    f"""
                    INSERT INTO custom_agents (id, owner, name, description, role, rules, style, instructions,
                        skill_ids)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING {_AGENT_COLS}
                    """,
                    (str(uuid.uuid4()), owner, *(fields[name] for name in _AGENT_FIELDS),
                     Jsonb([str(skill_id) for skill_id in fields["skill_ids"]])),
                ).fetchone()
                names = self._skill_names(conn, owner)
        except errors.UniqueViolation as exc:
            raise DuplicateName(fields["name"]) from exc
        return _agent_view(row, names)

    def update_agent(self, agent_id: str, owner: str, fields: dict[str, Any]) -> dict[str, Any] | None:
        try:
            with self.pool.connection() as conn, conn.transaction():
                row = conn.execute(
                    f"""
                    UPDATE custom_agents
                    SET name = %s, description = %s, role = %s, rules = %s, style = %s, instructions = %s,
                        skill_ids = %s, updated_at = now()
                    WHERE id = %s AND owner = %s
                    RETURNING {_AGENT_COLS}
                    """,
                    (*(fields[name] for name in _AGENT_FIELDS),
                     Jsonb([str(skill_id) for skill_id in fields["skill_ids"]]), agent_id, owner),
                ).fetchone()
                names = self._skill_names(conn, owner) if row else {}
        except errors.UniqueViolation as exc:
            raise DuplicateName(fields["name"]) from exc
        return _agent_view(row, names) if row else None

    def delete_agent(self, agent_id: str, owner: str) -> bool:
        with self.pool.connection() as conn:
            return bool(conn.execute("DELETE FROM custom_agents WHERE id = %s AND owner = %s",
                                     (agent_id, owner)).rowcount)
