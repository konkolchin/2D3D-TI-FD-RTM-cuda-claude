"""Where the core is, and where the project it operates on is.

The core operates on an enablement project, never on its own tree. A project is
the nearest directory holding `project.yaml`, found by walking up from a start
directory (default: the cwd), unless `AEC_PROJECT_ROOT` names it explicitly.

There is no fallback. Outside any project the answer is ProjectNotFoundError
(exit 2 from the CLI) naming the missing file -- never the core's own
directory, which would quietly turn the core into the thing it inspects. The
core checkout is refused as a project even if someone put a `project.yaml`
into it; a pinned copy of the core *inside* a project (`<project>/.core/`) is
passed over on the way up, so the project above it is found.

CLI: `python3.10 -I bin/aec core.paths [START]` prints the resolved root (exit 0), or
the reason it found none (exit 2).
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

CORE_ROOT: Path = Path(__file__).resolve().parents[1]
PROJECT_FILE = "project.yaml"
ENV_VAR = "AEC_PROJECT_ROOT"


class ProjectNotFoundError(RuntimeError):
    """No enablement project could be resolved; the message names why."""


def _is_core(path: Path) -> bool:
    return path.resolve() == CORE_ROOT


_CLAIMS_V1 = re.compile(r"""^\s*schema_version\s*:\s*["']?project\.v1\b""", re.MULTILINE)


PROJECT_FILE_READ_CAP = 1 << 20   # 1 MiB: a project description is never larger


def enclosing_project_reason(directory: Path) -> str | None:
    """Why `directory` counts as an enclosing project, or None if it does not (audit M8c).

    A project.yaml counts when it is ours, and is foreign only when it neither
    parses as schema_version project.v1 nor claims it in its text. Fail closed
    everywhere else, so that the rule never makes the real outer project read
    as foreign more easily than deleting its file would:
    - an entry that exists but is not a regular file (a FIFO, socket, device,
      symlink) counts, and is never opened (a FIFO would block);
    - a file larger than PROJECT_FILE_READ_CAP counts, unread beyond the cap;
    - an unreadable file counts;
    - a file whose text claims project.v1 counts whatever the parse returns
      (a duplicate key, a merge key, a quoted value with spaces).
    """
    f = Path(directory) / PROJECT_FILE
    try:
        st = os.lstat(f)
    except FileNotFoundError:
        return None
    except OSError:
        return f"{f} cannot be inspected, so it is taken as a project"
    import stat as _stat
    if not _stat.S_ISREG(st.st_mode):
        return f"{f} exists but is not a regular file, so it is taken as a project (not opened)"
    if st.st_size > PROJECT_FILE_READ_CAP:
        return f"{f} is larger than {PROJECT_FILE_READ_CAP} bytes, so it is taken as a project"
    try:
        fd = os.open(f, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as fh:
            data = fh.read(PROJECT_FILE_READ_CAP + 1)
        text = data.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return f"{f} is unreadable, so it is taken as a project"
    if len(data) > PROJECT_FILE_READ_CAP:
        return f"{f} is larger than {PROJECT_FILE_READ_CAP} bytes, so it is taken as a project"
    if _CLAIMS_V1.search(text):
        return f"{f} claims project.v1"
    import yaml
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    if isinstance(doc, dict) and doc.get("schema_version") == "project.v1":
        return f"{f} is a project.v1 description"
    return None


def enclosing_projects(root: Path) -> list[Path]:
    """Every ancestor of `root` (not `root` itself) that counts as a project, nearest first."""
    return [above for above in Path(root).parents
            if not _is_core(above) and enclosing_project_reason(above) is not None]


def scratch_of(root: Path) -> Path | None:
    """The project whose work/ holds `root` (the nearest enclosing one), or None.

    A project nested under another's work/ is a SCRATCH project (audit M8d): a
    copy the pipeline made, for instance a selftest clone. It is never the
    outer project, and everything it says must say so.
    """
    above = enclosing_projects(Path(root).resolve())
    return above[0] if above else None


def is_scratch(root: Path) -> bool:
    return scratch_of(root) is not None


def refuse_nested(root: Path) -> Path:
    """`root`, unless it lies inside another project outside that project's work/
    (audit M8b; M8d allows a scratch project under the work/ of every enclosing project).

    A project.yaml planted inside a project (for instance under its refs/) must
    never become "the project": the verdict, the cache's evidence confinement
    and the freeze check would then judge the planted directory instead.
    The core checkout above a project does not count (it is never a project).
    """
    for above in root.parents:
        if _is_core(above):
            continue
        reason = enclosing_project_reason(above)
        if reason is None:
            continue
        first = root.relative_to(above).parts[0]
        if first != "work":
            raise ProjectNotFoundError(
                f"{root} holds a {PROJECT_FILE} but lies inside the project {above} ({reason}), outside its "
                f"work/: a project nested inside another is refused (only a scratch project under the "
                f"work/ of every enclosing project is allowed)")
    return root


def project_root(start: Path | None = None) -> Path:
    """Return the enablement project's root directory.

    `AEC_PROJECT_ROOT` if set (it must hold project.yaml), else the nearest
    ancestor of `start` (default cwd), `start` included, holding project.yaml.
    Raises ProjectNotFoundError otherwise; never returns CORE_ROOT.
    """
    explicit = os.environ.get(ENV_VAR)
    if explicit:
        root = Path(explicit).resolve()
        if _is_core(root):
            raise ProjectNotFoundError(
                f"{ENV_VAR}={explicit} is the core checkout itself, not a project; "
                f"point it at a directory holding {PROJECT_FILE}")
        if not (root / PROJECT_FILE).is_file():
            raise ProjectNotFoundError(f"{ENV_VAR}={explicit}: no {PROJECT_FILE} in {root}")
        return refuse_nested(root)

    origin = Path.cwd() if start is None else Path(start)
    origin = origin.resolve()
    if not origin.is_dir():
        raise ProjectNotFoundError(f"start directory {origin} does not exist; "
                                   f"cannot look for {PROJECT_FILE}")
    for candidate in (origin, *origin.parents):
        if _is_core(candidate):
            continue
        if (candidate / PROJECT_FILE).is_file():
            return refuse_nested(candidate)
    raise ProjectNotFoundError(
        f"no {PROJECT_FILE} in {origin} or any directory above it, and {ENV_VAR} is unset; "
        f"run inside an enablement project or set {ENV_VAR}")


def main(argv: list[str]) -> int:
    if len(argv) > 1:
        print("usage: python3.10 -I bin/aec core.paths [START]", file=sys.stderr)
        return 2
    start = Path(argv[0]) if argv and argv[0] else None
    try:
        print(project_root(start))
    except ProjectNotFoundError as exc:
        print(f"core.paths: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
