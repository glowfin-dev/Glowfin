"""What every part of Pilotfish shares: the run context, people's roles, commands and comments."""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import Config
from .github import GitHub, GitHubError

MARKER = "<!-- pilotfish -->"
WRITE_ROLES = frozenset({"admin", "maintain", "write"})

COMMANDS = (
    "assign", "unassign", "label", "remove-label", "close", "reopen", "duplicate", "test",
    "retest", "update", "lgtm", "approve", "hold", "unhold", "merge", "backport", "release", "help",
)  # fmt: skip
ALIASES = {
    "claim": "assign", "unclaim": "unassign", "unlabel": "remove-label", "rerun": "retest",
    "ok-to-test": "test",
}  # fmt: skip
_COMMAND_RE = re.compile(r"^\s*/([a-z][a-z-]*)(?:[ \t]+(.*?))?\s*$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")


@dataclass(frozen=True)
class Command:
    name: str
    args: str  # the rest of the line, stripped


def parse_commands(body: str | None) -> list[Command]:
    """The commands in a comment: lines of their own starting with ``/``, outside code blocks
    and quotes, in order. Unknown words (``/glowfin`` included) are left to others."""
    found: list[Command] = []
    fenced = False
    for line in (body or "").splitlines():
        if _FENCE_RE.match(line):
            fenced = not fenced
            continue
        if fenced or line.lstrip().startswith(">"):
            continue
        match = _COMMAND_RE.match(line)
        if not match:
            continue
        name = ALIASES.get(match.group(1), match.group(1))
        if name in COMMANDS:
            found.append(Command(name, (match.group(2) or "").strip()))
    return found


def logins(text: str) -> list[str]:
    """``@a @b, c`` -> ``["a", "b", "c"]``."""
    return [word.lstrip("@") for word in re.split(r"[\s,]+", text) if word.lstrip("@")]


def quiet(login: str) -> str:
    """A login written so that GitHub doesn't notify it."""
    return f"`{login}`"


def shown(text: Any) -> str:
    """Text from a pull request, safe inside a code span of one of Pilotfish's own comments."""
    return " ".join(str(text).split()).replace("`", "").replace("<!--", "<! --")


@contextmanager
def carry_on(doing: str) -> Iterator[None]:
    """For work that others don't depend on: a failed request ends it with a warning."""
    try:
        yield
    except (GitHubError, OSError) as exc:  # OSError: the connection
        print(f"::warning::Couldn't {doing}: {exc}")


def is_bot(user: dict[str, Any] | None) -> bool:
    user = user or {}
    return user.get("type") == "Bot" or str(user.get("login", "")).endswith("[bot]")


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


@dataclass
class Context:
    """One run of the bot."""

    gh: GitHub
    config: Config
    bot_login: str  # the account the token posts as, such as ``pilotfish-bot[bot]``
    token_kind: str = "app"  # "app" (a GitHub App token) or "actions" (the workflow's token)
    root: Path = field(default_factory=Path.cwd)  # a checkout of the branch being acted on
    now: datetime = field(default_factory=lambda: datetime.now(UTC))
    said_at: datetime | None = None  # when the comment whose commands are run was written
    _roles: dict[str, str] = field(default_factory=dict)

    @property
    def repo_url(self) -> str:
        return f"https://github.com/{self.gh.repo}"

    def role(self, login: str) -> str:
        """``admin``, ``maintain``, ``write``, ``triage``, ``read`` or ``none``."""
        key = login.lower()
        if key not in self._roles:
            try:
                data = self.gh.get(f"{self.gh.base}/collaborators/{login}/permission")
                role = str(data.get("role_name") or data.get("permission") or "none")
            except GitHubError as exc:
                if exc.status != 404:
                    raise
                role = "none"
            if role not in WRITE_ROLES and key in {t.lower() for t in self.config.triagers}:
                role = "triage"
            self._roles[key] = role
        return self._roles[key]

    def is_maintainer(self, login: str) -> bool:
        return self.role(login) in WRITE_ROLES

    def can_triage(self, login: str) -> bool:
        return self.is_maintainer(login) or self.role(login) == "triage"

    def mine(self, comment: dict[str, Any]) -> bool:
        """Whether Pilotfish wrote this comment (markers are only trusted from its own)."""
        login = str((comment.get("user") or {}).get("login") or "")
        return login.lower() == self.bot_login.lower()

    def marked(self, comment: dict[str, Any], marker: str) -> bool:
        """Whether this is the comment Pilotfish keeps under ``marker``. It has to start with it:
        further down, a comment can quote what someone else wrote."""
        return self.mine(comment) and str(comment.get("body") or "").startswith(marker)

    def comments(self, number: int) -> list[dict[str, Any]]:
        return list(self.gh.paginate(f"{self.gh.base}/issues/{number}/comments"))

    def comment(self, number: int, body: str) -> dict[str, Any]:
        return dict(self.gh.post(f"{self.gh.base}/issues/{number}/comments", {"body": body}))

    def upsert_comment(self, number: int, marker: str, body: str, create: bool = True) -> None:
        """Edit Pilotfish's comment that carries ``marker``, or post one (when ``create``)."""
        text = f"{marker}\n{body}"
        for existing in reversed(self.comments(number)):
            if self.marked(existing, marker):
                if existing.get("body") != text:
                    self.gh.patch(
                        f"{self.gh.base}/issues/comments/{existing['id']}", {"body": text}
                    )
                return
        if create:
            self.comment(number, text)

    def react(self, comment_id: int, content: str) -> None:
        try:
            self.gh.post(
                f"{self.gh.base}/issues/comments/{comment_id}/reactions", {"content": content}
            )
        except GitHubError:
            pass  # a missing reaction is not worth failing over

    def ensure_label(self, name: str, colour: str, description: str) -> None:
        try:
            self.gh.get(f"{self.gh.base}/labels/{quote_name(name)}")
        except GitHubError as exc:
            if exc.status != 404:
                raise
            self.gh.post(
                f"{self.gh.base}/labels",
                {"name": name, "color": colour, "description": description},
            )


def quote_name(name: str) -> str:
    """A label or branch name made safe for a URL path."""
    from urllib.parse import quote

    return quote(name, safe="")


def label_path(base: str, number: int, name: str) -> str:
    return f"{base}/issues/{number}/labels/{quote_name(name)}"
