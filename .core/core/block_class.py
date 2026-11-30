"""Read the failure class a block RECORDED, instead of inventing one.

An exit code has room for "something went wrong" and nothing else. A layer
that turns one back into a failure class is fabricating the field this
pipeline routes on -- and a fabricated class sends real work to the wrong
owner: an env failure relabelled `port` is an instruction to answer a
configuration fault by patching source.

So the caller NAMES the artifact of the block it ran and reads the class out
of it. Three outcomes, and collapsing any two loses information:

  a class    the block ran and classified its own failure -- believe it;
  `harness`  the block could not be asked (no artifact, unreadable, not valid
             evidence v2) or it contradicts itself (artifact and exit code
             disagree). Not a guess, and not the caller's default;
  None       no failure at all.

A contradiction is not a tie to break: if the artifact says `pass` while the
process exited non-zero, believing either half makes one authoritative for no
reason. The disagreement itself is the finding, and it is a harness fault.
"""
from __future__ import annotations

import json
from pathlib import Path

from core.evidence.validate import InvalidArtifactError, validate_artifact

# Statuses that mean "this block did not fail".
_OK_STATUS = ("pass", "skipped")


def read_class(artifact_path: str | Path, *, exit_code: int) -> str | None:
    """The class recorded in `artifact_path`, or 'harness', or None.

    Never returns a class derived from `exit_code`; that argument is used ONLY
    to detect a contradiction.
    """
    try:
        doc = json.loads(Path(artifact_path).read_text(encoding="utf-8"))
        validate_artifact(doc)
    except (OSError, ValueError, InvalidArtifactError):
        return "harness"

    failed_by_status = doc["status"] not in _OK_STATUS
    if failed_by_status != (exit_code != 0):
        return "harness"
    if not failed_by_status:
        return None
    return doc["class"]
