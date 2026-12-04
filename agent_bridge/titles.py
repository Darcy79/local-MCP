"""Metadata used when opening a native conversation by its sidebar title."""

from dataclasses import dataclass
from pathlib import Path
import unicodedata


def norm_title(title: str) -> str:
    return unicodedata.normalize("NFKC", title).strip().casefold()


class TitleLookupError(ValueError):
    """The native catalog could not be searched completely."""


@dataclass(frozen=True)
class ChatCandidate:
    harness: str
    title: str
    session_id: str
    path: Path | None
    updated_at: str | None = None
    roots: tuple[Path, ...] = ()

    def metadata(self):
        return {"harness": self.harness, "title": self.title, "session_id": self.session_id,
                "updated_at": self.updated_at}
