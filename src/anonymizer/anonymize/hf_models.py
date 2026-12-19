"""Remote Hugging Face model ids.

A config value may name a known default or ``org/name@<40-hex-commit>``.
Anything else is rejected before a download starts. The two models this
package knows how to load are pinned to a commit so an unpinned hub id
cannot float to a later revision.
"""

from __future__ import annotations

import re

# Commits recorded from the Hub on 2026-12-19.
DEFAULT_GLINER_REVISION = "1fcf13e85f4eef5394e1fcd406cf2ca9ea82351d"
DEFAULT_FINBERT_REVISION = "70719afa0f5cc40ada29f3e8c8eb22a8e79207b0"

PINNED_REVISIONS = {
    "urchade/gliner_multi_pii-v1": DEFAULT_GLINER_REVISION,
    "Kansallisarkisto/finbert-ner": DEFAULT_FINBERT_REVISION,
}

_REPO_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,95})/[A-Za-z0-9](?:[A-Za-z0-9._-]{0,95})$"
)
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def has_parent_segment(value: str) -> bool:
    """True when *value* walks out of its directory with ``..``."""
    return any(part == ".." for part in value.replace("\\", "/").split("/"))


def split_model_id(model_id: str) -> tuple[str, str]:
    """Return ``(org/name, revision)`` or raise ``ValueError``.

    A known default may omit the commit. Every other remote id must end
    with ``@`` and 40 hex digits. Paths, extra slashes, and ``..`` fail.
    """
    raw = (model_id or "").strip()
    if (
        not raw
        or raw.startswith(("/", "~", "\\"))
        or "\\" in raw
        or has_parent_segment(raw)
        or "://" in raw
    ):
        raise ValueError(f"unsafe model id: {model_id!r}")
    revision: str | None = None
    repo = raw
    if "@" in raw:
        repo, _, revision = raw.rpartition("@")
        if not _SHA_RE.fullmatch(revision or ""):
            raise ValueError(
                f"model id {model_id!r} must pin a 40-hex commit after @"
            )
    if not _REPO_RE.fullmatch(repo):
        raise ValueError(f"model id {model_id!r} must look like org/name")
    if revision is None:
        revision = PINNED_REVISIONS.get(repo)
    if revision is None:
        raise ValueError(
            f"remote model id {model_id!r} needs an @<40-hex-commit> pin"
        )
    return repo, revision
