"""Known issues of a run: outcomes that are reported as an issue and do not fail a pass.

The file is a YAML list. Each entry names what it lets through, the issue that reports it and why:

    - event: DataProducts.dpCat.DpFileXmitError      # an event by name, or
      issue: https://github.com/owner/repo/issues/15
      why: An open-loop pass whose radio stops early cuts the file in flight.
    - failure: no data product came down   # a failure text of a test, matched as a substring
      issue: https://...
      why: ...

An entry without the address of its issue is refused. An entry is taken out in the change that fixes
its issue: nothing here reads the state of an issue.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import yaml

KINDS = ("event", "failure")
# A failure is matched as a substring: a short one would cover what it does not mean
MIN_FAILURE_TEXT = 12


class KnownError(Exception):
    """The file of known issues cannot be used."""


@dataclasses.dataclass(frozen=True)
class Known:
    kind: str  # one of KINDS
    match: str
    issue: str
    why: str

    @property
    def key(self) -> str:
        return f"{self.kind}: {self.match}"

    def covers(self, kind: str, text: str) -> bool:
        if kind != self.kind:
            return False
        return text == self.match if kind == "event" else self.match in text


def load(path: Path | None) -> list[Known]:
    """The entries of the file; no file given is no entry."""
    if path is None:
        return []
    try:
        entries = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or []
    except (OSError, yaml.YAMLError) as error:
        raise KnownError(f"{path}: {error}") from None
    if not isinstance(entries, list):
        raise KnownError(f"{path}: expected a list of entries")
    known, keys = [], set()
    for entry in entries:
        kinds = [kind for kind in KINDS if isinstance(entry, dict) and kind in entry]
        if len(kinds) != 1 or set(entry) != {kinds[0], "issue", "why"}:
            raise KnownError(f"{path}: an entry holds one of {KINDS}, issue and why: {entry!r}")
        match, issue, why = (str(entry[name]).strip() for name in (kinds[0], "issue", "why"))
        if not match or not why:
            raise KnownError(f"{path}: an entry with an empty {kinds[0]} or why: {entry!r}")
        if kinds[0] == "failure" and len(match) < MIN_FAILURE_TEXT:
            raise KnownError(
                f"{path}: failure {match!r} is under {MIN_FAILURE_TEXT} characters: it would "
                "cover failures it does not mean"
            )
        if not issue.startswith("https://"):
            raise KnownError(f"{path}: {match}: issue must be the address of the issue")
        item = Known(kinds[0], match, issue, why)
        if item.key in keys:
            raise KnownError(f"{path}: {item.key} is listed twice")
        keys.add(item.key)
        known.append(item)
    return known


def find(known: list[Known], kind: str, text: str) -> Known | None:
    """The first entry that covers the outcome, or None when it is not known."""
    return next((item for item in known if item.covers(kind, text)), None)
