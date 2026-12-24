"""Agent Skills: parse a SKILL.md file, read one from an upload, or fetch one from GitHub.

A skill is a SKILL.md file: a ``---`` frontmatter block with ``name`` and ``description``, then Markdown
instructions. ATHENA keeps only that text and adds it to the agents' system prompts; nothing in a skill is ever
executed, and scripts or other files that come with it are ignored.

GitHub addresses are turned into one fixed form, ``https://raw.githubusercontent.com/<owner>/<repo>/<ref>/<path>``,
so the server only ever calls that host. Fetch errors are short fixed messages; response bodies are never echoed.
"""

from __future__ import annotations

import io
import posixpath
import re
import zipfile
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx2

MAX_SKILL_BYTES = 32_000  # kept well under agents.MAX_PROFILE_CHARS, so any skill that installs fits in a run
MAX_DESCRIPTION_CHARS = 1024
MAX_SKILLS_PER_USER = 50
# Agent Skills naming: lowercase letters, digits and hyphens.
SKILL_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")

RAW_HOST = "raw.githubusercontent.com"
_GITHUB_HOSTS = {"github.com", "www.github.com"}
_SEGMENT = re.compile(r"[A-Za-z0-9._-]+")
_KEY_LINE = re.compile(r"([A-Za-z][A-Za-z0-9_-]*)\s*:\s?(.*)")
# Control characters except tab and newline.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_TOO_BIG = f"The SKILL.md file is larger than {MAX_SKILL_BYTES // 1000} KB."


@dataclass(frozen=True)
class ParsedSkill:
    name: str
    description: str
    instructions: str


class InvalidSkill(ValueError):
    """The text is not a usable SKILL.md. The message is short and safe to show to the user."""


class SkillFetchError(Exception):
    """GitHub could not be reached or refused the request. The message is fixed and safe to show."""


def _clean(text: str) -> str:
    return _CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1].strip()
    return value


def _frontmatter(lines: list[str]) -> tuple[dict[str, str], int]:
    """The simple ``key: value`` pairs of the frontmatter and the index of the first body line."""
    if not lines or lines[0].strip() != "---":
        raise InvalidSkill("SKILL.md must start with a '---' frontmatter block that has a name and a description.")
    for end in range(1, len(lines)):
        if lines[end].strip() == "---":
            break
    else:
        raise InvalidSkill("The frontmatter block is not closed with '---'.")
    fields: dict[str, str] = {}
    key: str | None = None
    for line in lines[1:end]:
        match = _KEY_LINE.fullmatch(line)
        if match:
            key, value = match.group(1).lower(), match.group(2).strip()
            # A folded or literal block (``description: >``) continues on the indented lines below.
            fields[key] = "" if value in (">", "|", ">-", "|-", ">+", "|+") else _unquote(value)
        elif key and line[:1] in (" ", "\t") and line.strip():
            fields[key] = f"{fields[key]} {line.strip()}".strip()
        else:
            key = None
    return fields, end + 1


def parse_skill_md(text: str) -> ParsedSkill:
    if len(text.encode("utf-8", "surrogatepass")) > MAX_SKILL_BYTES:
        raise InvalidSkill(_TOO_BIG)
    lines = _clean(text.lstrip("\ufeff")).lstrip("\n").split("\n")
    fields, body_start = _frontmatter(lines)
    name = re.sub(r"[\s_]+", "-", fields.get("name", "").strip().lower())
    if not name:
        raise InvalidSkill("The frontmatter has no name.")
    if not SKILL_NAME.fullmatch(name):
        raise InvalidSkill("The skill name may use only letters, digits and hyphens (at most 64), "
                           "starting with a letter or digit.")
    description = fields.get("description", "").strip()
    if not description:
        raise InvalidSkill("The frontmatter has no description.")
    if len(description) > MAX_DESCRIPTION_CHARS:
        raise InvalidSkill(f"The description is longer than {MAX_DESCRIPTION_CHARS} characters.")
    instructions = "\n".join(lines[body_start:]).strip()
    if not instructions:
        raise InvalidSkill("The skill has no instructions after the frontmatter.")
    return ParsedSkill(name=name, description=description, instructions=instructions)


def _decode(data: bytes) -> str:
    if len(data) > MAX_SKILL_BYTES + 3:  # 3: a UTF-8 byte-order mark
        raise InvalidSkill(_TOO_BIG)
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise InvalidSkill("SKILL.md must be UTF-8 text.") from exc
    if len(text.encode("utf-8")) > MAX_SKILL_BYTES:
        raise InvalidSkill(_TOO_BIG)
    return text


def _from_zip(data: bytes) -> str:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise InvalidSkill("The file is not a valid .zip archive.") from exc
    with archive:
        found = [info for info in archive.infolist()
                 if not info.is_dir() and posixpath.basename(info.filename).lower() == "skill.md"]
        if not found:
            raise InvalidSkill("The archive has no SKILL.md file.")
        member = min(found, key=lambda info: (len(info.filename), info.filename))
        # The declared size is checked first and the read is capped, so a zip bomb cannot inflate in memory.
        if member.file_size > MAX_SKILL_BYTES:
            raise InvalidSkill(_TOO_BIG)
        try:
            with archive.open(member) as handle:
                content = handle.read(MAX_SKILL_BYTES + 4)
        except (zipfile.BadZipFile, NotImplementedError, RuntimeError, OSError) as exc:
            raise InvalidSkill("The SKILL.md file in the archive cannot be read.") from exc
    return _decode(content)


def skill_text_from_upload(filename: str, data: bytes) -> str:
    """The SKILL.md text of an uploaded ``.md`` file or ``.zip`` skill folder."""
    lowered = filename.lower()
    if lowered.endswith(".md"):
        return _decode(data)
    if lowered.endswith(".zip"):
        return _from_zip(data)
    raise InvalidSkill("Upload a SKILL.md file or a .zip of the skill folder.")


def _segments(path: str) -> list[str]:
    parts = [part for part in path.split("/") if part]
    for part in parts:
        if not _SEGMENT.fullmatch(part) or set(part) == {"."}:
            raise InvalidSkill("The GitHub address has characters ATHENA does not accept.")
    return parts


def _skill_path(parts: list[str]) -> str:
    """A path to a .md file is used as is; anything else is a folder holding SKILL.md."""
    if parts and parts[-1].lower().endswith(".md"):
        return "/".join(parts)
    return "/".join([*parts, "SKILL.md"])


_FORMS = ("Use https://github.com/<owner>/<repo> (https:// may be left out), a /tree/ or /blob/ address inside it, "
          "a raw.githubusercontent.com address, or <owner>/<repo>/<folder>.")


def github_address(url: str) -> str:
    """The address as typed, with ``https://`` added when it starts with a GitHub host but has no scheme."""
    url = url.strip()
    if ":" not in url and url.split("/", 1)[0].lower() in (*_GITHUB_HOSTS, RAW_HOST):
        return f"https://{url}"
    return url


def github_raw_url(url: str) -> str:
    """The raw.githubusercontent.com address of the SKILL.md the user pointed at."""
    url = github_address(url)
    if not url:
        raise InvalidSkill(f"Enter a GitHub address. {_FORMS}")
    if ":" in url or url.startswith("/"):
        parts_url = urlsplit(url)
        if parts_url.scheme != "https":
            raise InvalidSkill(f"Only https GitHub addresses are accepted. {_FORMS}")
        host = parts_url.netloc.lower()
        # netloc equal to a known host rules out user-info and ports.
        if host not in _GITHUB_HOSTS and host != RAW_HOST:
            raise InvalidSkill(f"Only github.com and raw.githubusercontent.com addresses are accepted. {_FORMS}")
        if parts_url.query:
            raise InvalidSkill("Remove the query string (the part after '?') from the address.")
        parts = _segments(parts_url.path)
        if host == RAW_HOST:
            if len(parts) < 3:
                raise InvalidSkill(f"That raw address has no branch. {_FORMS}")
            owner, repo, ref, rest = parts[0], parts[1], parts[2], parts[3:]
        else:
            if len(parts) < 2:
                raise InvalidSkill(f"That address has no repository. {_FORMS}")
            owner, repo, rest = parts[0], parts[1], parts[2:]
            if not rest:
                ref = "HEAD"
            elif rest[0] in ("tree", "blob") and len(rest) >= 2:
                ref, rest = rest[1], rest[2:]
                if parts[2] == "blob" and not rest:
                    raise InvalidSkill(f"That /blob/ address names no file. {_FORMS}")
            else:
                raise InvalidSkill(f"That GitHub page is not a skill folder or file. {_FORMS}")
    else:
        parts = _segments(url)
        # GitHub owners never contain a dot, so a dotted first segment is some other host typed without https://.
        if parts and "." in parts[0]:
            raise InvalidSkill(f"Only github.com and raw.githubusercontent.com addresses are accepted. {_FORMS}")
        if len(parts) < 2:
            raise InvalidSkill(f"That address has no repository. {_FORMS}")
        owner, repo, ref, rest = parts[0], parts[1], "HEAD", parts[2:]
    if repo.lower().endswith(".git") and len(repo) > 4:
        repo = repo[:-4]
    return f"https://{RAW_HOST}/{owner}/{repo}/{ref}/{_skill_path(rest)}"


def fetch_github_skill(url: str, *, timeout_s: float, transport: httpx2.BaseTransport | None = None) -> str:
    """The text of the SKILL.md at a GitHub address. Raises InvalidSkill or SkillFetchError."""
    raw = github_raw_url(url)
    try:
        with (httpx2.Client(timeout=timeout_s, follow_redirects=False, transport=transport) as client,
              client.stream("GET", raw, headers={"Accept": "text/plain"}) as response):
            if response.status_code == 404:
                raise InvalidSkill("No SKILL.md at that GitHub address. Check the owner, repository, branch "
                                   "and folder, and that the repository is public.")
            if response.is_redirect:
                raise SkillFetchError("GitHub redirected the request. Use the address of the skill folder itself.")
            if response.status_code >= 400:
                raise SkillFetchError(f"GitHub refused the request (HTTP {response.status_code}). Try again later.")
            body = bytearray()
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) > MAX_SKILL_BYTES + 3:
                    raise InvalidSkill(_TOO_BIG)
    except httpx2.TimeoutException as exc:
        raise SkillFetchError(f"GitHub did not answer within {timeout_s:.0f} s. Try again later.") from exc
    except httpx2.HTTPError as exc:
        raise SkillFetchError(f"Cannot reach GitHub ({type(exc).__name__}). Try again later.") from exc
    return _decode(bytes(body))
