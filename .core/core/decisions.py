"""The person's reserved decisions, signed with the person's SSH key and verified by every reader.

The owner's decision (2026-11-26). The reserved decisions a person records with an approve
command -- approve-repin (change_pinned_core), approve-refreeze (refreeze_reference), the GPU
series (use_gpu_on_shared_host), the autonomy switch (set_autonomy_mode) and a test-surface
change (approve_test_surface_change) -- were one line in evidence/autonomous_decisions.jsonl
whose `decided_by` was self-declared: any process of the same OS user could write the same line.
The lock must hold for any agent, Claude or not, so it rests on the OS and on cryptography:

  * SIGNING. The approve command signs the canonical JSON of the decision with the person's
    SSH key (`ssh-keygen -Y sign -n amd-enablement-decision`, OpenSSH 8.1 or later). The key is
    named by AEC_SIGNING_KEY: a private key file, or the public key of a key held by ssh-agent.
    The payload binds the project's identity (project.yaml's name AND the root commit(s) of its
    git history), the question, the answer, the rationale, decided_by, `at` and, for an expiring
    decision, `expires_at`: a signature cannot be replayed into another project or decision.

  * VERIFICATION. Every core reader of a reserved decision (core.init_project and the tripwire
    for a re-pin, core.frozen for a re-freeze and the freeze history, core.loop.gpu_series and
    the delivery's peers, core.autonomy, core.weakening.surface) asks accept() before it counts
    a line. Unsigned, badly signed, signed by a key the trust root does not hold, signed for
    another project or namespace, or signed by a principal other than decided_by: NOT approved,
    and the reason names the fix. The delegable judgements of auto mode stay unsigned.

  * THE TRUST ROOT is an OpenSSH allowed_signers file OUTSIDE the project, that the agent's OS
    user cannot write. "The person" is the owner of the core code that is running (this
    module's file): the agent-user setup (core.agent_user) makes the project's .core/ the
    person's and read-only to the agent. trust() looks at, always:
        /etc/amd-enablement/allowed_signers                       (root installs it)
        ~<core owner>/.config/amd-enablement/allowed_signers      (the person, no sudo)
    and at the file AEC_ALLOWED_SIGNERS names, if set. The environment only SELECTS a file:
    it never removes the requirement, since both defaults are looked at whatever it says.
    The file chosen must be trustworthy, or nothing reserved is approved:
        - it and every directory above it is owned by root or by the core owner, and none is
          writable by group or others (a sticky directory, such as /tmp, is allowed), and the
          running process, when it is not root or the core owner, cannot write it (ACLs);
        - every entry is strict allowed_signers syntax, with literal principals and the option
          namespaces="amd-enablement-decision", so a root-owned file the agent can put text into
          (a log) is refused whole;
        - it holds at least one key.
    So the agent's own file never passes in the agent's runs, and the person's audit, run from
    the person's own checkout, accepts the person's own home file.

  * REQUIRED, OR EXEMPT. When a trust root exists, signing is required for EVERY project read on
    the host. A project is exempt only by a line in the trust root itself:
        # aec-legacy name=<project.yaml name> roots=<root commit>[,<root commit>...]
    Nothing in the project or the environment can make an exemption. Renaming the project, or
    adding a root to its history, leaves it unlisted and therefore required: a denial, never a
    downgrade. With no trust root on the host, every project is legacy: unsigned lines count, as
    before, and the same-user limit stands.

  * MIGRATION. A legacy project's unsigned lines stop counting once its trust root requires
    signing; `core.decisions adopt --list` shows each with its hash, and the person signs, in one
    reserved decision (adopt_legacy_decisions), exactly the hashes they name -- never a sweep, which
    would adopt a line the agent planted with the rest. An unsigned
    line counts while required only if a verified adopt names its hash.

What this does NOT do, said plainly. The agent can run code of its own, and a check in code the
agent runs can be skipped. What the cryptography guarantees is that a decision cannot be forged
and that every honest reader refuses one: the gates run through a .core/ the agent cannot write,
the person's `core.decisions audit` from the person's own checkout, the remote verification pass.
Deleting a line takes the decision away, never its effect: the audit walks what was done
(effects: the re-freezes in the freeze history, the core pins in core.lock's git history, the GPU
passes, the controller runs in auto) and refuses each one with no counting decision; it reads the
log fail-closed and against git (read_log), so a committed line deleted or rewritten is named. The
autonomy switch is the one decision where a deleted, uncommitted later `hitl` makes runs after it
read as covered by an earlier `auto`: a signed `auto` expires (core.autonomy), so only for the
rest of its window. An agent running as the same OS user as the person can use
the person's ssh-agent or read an unencrypted key: the separate agent user is required, a
hardware-backed (sk) key is recommended.

    python3.10 -I CORE/bin/aec core.decisions trust  [--root R]
    python3.10 -I CORE/bin/aec core.decisions audit  [--root R]
    python3.10 -I CORE/bin/aec core.decisions adopt  [--root R] --list
    python3.10 -I CORE/bin/aec core.decisions adopt  [--root R] --decided-by NAME --reason TEXT --hash H [--hash H]

Exit: trust 0 shown, 2 the trust root is broken; audit 0 every reserved line and every effect
counts, 1 something is refused (a line, the log, an effect), 2 unreadable; adopt 0 listed or recorded, 2 refused.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pwd
import re
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

NAMESPACE = "amd-enablement-decision"
SCHEMA = "aec-decision.v1"
TRUST_ENV = "AEC_ALLOWED_SIGNERS"
KEY_ENV = "AEC_SIGNING_KEY"
SYSTEM_TRUST = Path("/etc/amd-enablement/allowed_signers")
HOME_TRUST = Path(".config/amd-enablement/allowed_signers")   # under the core owner's home
SSH_KEYGEN = (Path("/usr/bin/ssh-keygen"), Path("/bin/ssh-keygen"), Path("/usr/local/bin/ssh-keygen"))
TIMEOUT = 30
ADOPT_QUESTION = "adopt_legacy_decisions"

# The reserved questions a person records with an approve command: a line for one of them counts,
# while signing is required, only when its signature verifies (accept()).
SIGNED = ("change_pinned_core", "refreeze_reference", "use_gpu_on_shared_host", "set_autonomy_mode",
          "approve_test_surface_change", ADOPT_QUESTION)
# The fields of a decision the signature covers, besides the project identity; expires_at only
# when the decision carries one.
SIGNED_FIELDS = ("question", "answer", "rationale", "decided_by", "at")
OPTIONAL_FIELDS = ("expires_at",)

_KEYTYPES = ("ssh-ed25519", "sk-ssh-ed25519@openssh.com", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384",
             "ecdsa-sha2-nistp521", "sk-ecdsa-sha2-nistp256@openssh.com", "ssh-rsa")
_PRINCIPAL = r"[A-Za-z0-9._@+-]+"
_ENTRY = re.compile(r"^(?P<principals>" + _PRINCIPAL + r"(?:," + _PRINCIPAL + r")*)\s+"
                    r"(?P<options>\S+)\s+(?P<keytype>" + "|".join(re.escape(k) for k in _KEYTYPES) + r")\s+"
                    r"(?P<key>[A-Za-z0-9+/]+={0,2})(?:\s+[ -~]*)?$")
_OPTION = re.compile(r'^(?:namespaces="' + re.escape(NAMESPACE) + r'"|valid-(?:after|before)="?[0-9]{8,14}Z?"?)$')
_EXEMPT = re.compile(r"^#\s*aec-legacy\s+name=(?P<name>\S+)\s+roots=(?P<roots>[0-9a-f]{40}(?:,[0-9a-f]{40})*)\s*$")
_HEX40 = re.compile(r"^[0-9a-f]{40}$")


class DecisionError(ValueError):
    """A decision cannot be signed, or the trust root cannot be read: the reason names the fix."""


# --- who the person is ---------------------------------------------------------------------

def core_owner() -> int:
    """The uid that owns the core code now running (this file): the person, under the agent-user
    setup. Read from the file itself, never from the environment or the project."""
    return os.stat(Path(__file__).resolve()).st_uid


UID_MAP = Path("/proc/self/uid_map")
OVERFLOW_UID = Path("/proc/sys/kernel/overflowuid")
INITIAL_UID_MAP = ["0", "0", "4294967295"]


def namespace_problem(owner: int) -> str | None:
    """Why the uids this process sees cannot be trusted (None: they can). Inside a user namespace
    (unshare -U, a rootless container) the core's owner reads as the overflow uid, its home -- and
    the trust root in it -- vanish, and a mount namespace can hide /etc: the host's trust root would
    read as absent. Such a process is refused, never taken for a legacy host."""
    try:
        lines = UID_MAP.read_text(encoding="ascii").splitlines()
    except OSError as exc:
        return f"{UID_MAP} cannot be read ({exc.strerror}): the process's user namespace is unknown"
    if [ln.split() for ln in lines] != [INITIAL_UID_MAP]:
        return (f"this process runs in a user namespace ({UID_MAP}: {' | '.join(ln.strip() for ln in lines) or 'empty'}),"
                f" where the host's trust root cannot be seen as it is")
    try:
        overflow = int(OVERFLOW_UID.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        overflow = 65534
    if overflow in (owner, os.geteuid()):
        return f"the core's owner or this process reads as the overflow uid {overflow}: a namespace hides the host's users"
    return None


def _trusted_uids(owner: int | None = None) -> set[int]:
    return {0, core_owner() if owner is None else owner}


def unsafe(path: Path, owner: int | None = None) -> str | None:
    """Why `path` cannot be a trust root (None: it can). The real path and every directory above it
    must be owned by root or the core owner and not writable by group or others, a sticky directory
    excepted; and a process that is neither may not be able to write the file at all."""
    trusted = _trusted_uids(owner)
    try:
        real = Path(os.path.realpath(path))
        st = os.stat(real)
    except OSError as exc:
        return f"{path} cannot be read ({exc.strerror})"
    if not stat.S_ISREG(st.st_mode):
        return f"{real} is not a regular file"
    for p in [real, *real.parents]:
        try:
            s = os.stat(p)
        except OSError as exc:
            return f"{p} cannot be read ({exc.strerror})"
        if s.st_uid not in trusted:
            return (f"{p} is owned by uid {s.st_uid}, which is neither root nor the owner of the core that "
                    f"runs (uid {sorted(trusted - {0}) or [0]}): a trust root the agent's user owns is no trust root")
        if s.st_mode & 0o022 and not (stat.S_ISDIR(s.st_mode) and s.st_mode & stat.S_ISVTX):
            return f"{p} is writable by group or others (mode {stat.S_IMODE(s.st_mode):o}): chmod go-w it"
    if os.geteuid() not in trusted and os.access(real, os.W_OK):
        return f"{real} is writable by this process (uid {os.geteuid()}), the agent's user: no trust root"
    return None


# --- the trust root ------------------------------------------------------------------------

@dataclass
class Trust:
    """What trust() found: `required` False only when the host has no trust root at all."""
    required: bool
    path: Path | None = None
    real: Path | None = None              # the path resolved ONCE: what was checked is what ssh-keygen reads
    problem: str | None = None            # set: the trust root is broken, nothing reserved is approved
    entries: list[dict] = field(default_factory=list)
    exempt: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)
    looked_at: list[str] = field(default_factory=list)

    def principals(self) -> list[str]:
        out: list[str] = []
        for e in self.entries:
            out += [p for p in e["principals"] if p not in out]
        return out


def parse_allowed_signers(text: str) -> tuple[list[dict], list[tuple[str, tuple[str, ...]]], list[str]]:
    """(key entries, aec-legacy exemptions, problems). Strict: one bad line refuses the whole file."""
    entries, exempt, problems = [], [], []
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            if re.match(r"^#\s*aec-legacy\b", line):
                m = _EXEMPT.match(line)
                if not m:
                    problems.append(f"line {n}: an aec-legacy line is `# aec-legacy name=NAME roots=SHA[,SHA]`")
                else:
                    exempt.append((m["name"], tuple(sorted(m["roots"].split(",")))))
            continue
        m = _ENTRY.match(line)
        if not m:
            problems.append(f"line {n} is not a strict allowed_signers entry (principals, options, key type, key)")
            continue
        opts = m["options"].split(",")
        if f'namespaces="{NAMESPACE}"' not in opts or not all(_OPTION.match(o) for o in opts):
            problems.append(f'line {n}: its options must be namespaces="{NAMESPACE}" (and at most valid-after/'
                            f'valid-before), so the key signs nothing else here')
            continue
        entries.append({"principals": m["principals"].split(","), "line": n})
    return entries, exempt, problems


def trust(owner: int | None = None, *, system: Path | None = None, home: Path | None = None) -> Trust:
    """The host's trust root, as every reader sees it. `owner`, `system` and `home` exist for the
    tests; the core passes none of them, and nothing in the environment or a project sets them."""
    owner = core_owner() if owner is None else owner
    ns = namespace_problem(owner)
    if ns:
        return Trust(required=True, problem=f"{ns}; nothing reserved is approved here", looked_at=[])
    system = SYSTEM_TRUST if system is None else system
    if home is None:
        home = None
        if owner != 0:
            try:
                home = Path(pwd.getpwuid(owner).pw_dir) / HOME_TRUST
            except KeyError:
                home = None
    defaults = [p for p in (system, home) if p is not None]
    named = os.environ.get(TRUST_ENV) or None
    looked = [str(p) for p in defaults] + ([f"{named} ({TRUST_ENV})"] if named else [])
    existing = [p for p in defaults if os.path.lexists(p)]
    if not named and not existing:
        return Trust(required=False, looked_at=looked)
    if named and os.geteuid() not in _trusted_uids(owner):
        # The variable selects a file only for the person (or root): an agent's user could point it
        # at any file the person owns -- a backup holding a key or an exemption since removed.
        return Trust(required=True, path=Path(named), looked_at=looked,
                     problem=(f"{TRUST_ENV} is honoured only for root or the core's owner, and this process "
                              f"is uid {os.geteuid()}: unset it, and put the trust root at "
                              f"{' or '.join(map(str, defaults))}"))
    path = Path(named) if named else existing[0]
    t = Trust(required=True, path=path, looked_at=looked)
    real = Path(os.path.realpath(path))   # a link the agent can retarget is resolved once, here
    why = unsafe(real, owner)
    if why:
        t.problem = f"the trust root {path} is refused: {why}"
        return t
    t.real = real
    try:
        text = real.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        t.problem = f"the trust root {path} cannot be read ({exc})"
        return t
    entries, exempt, problems = parse_allowed_signers(text)
    if problems:
        t.problem = f"the trust root {path} is refused whole: {'; '.join(problems)}"
    elif not entries:
        t.problem = f"the trust root {path} holds no key: add the person's line (principal, namespaces, key)"
    t.entries, t.exempt = entries, exempt
    return t


# --- the project's identity ----------------------------------------------------------------

def identity(root: Path) -> dict:
    """{"name", "roots"}: project.yaml's name and the sorted root commit(s) of HEAD's history.
    Raises DecisionError when either cannot be read: a decision then binds nothing."""
    import yaml
    from core import gitenv
    root = Path(root)
    pf = root / "project.yaml"
    try:
        if pf.is_symlink():
            raise DecisionError(f"{pf} is a link")
        doc = yaml.safe_load(pf.read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise DecisionError(f"{pf} cannot be read ({exc}): the project has no identity to bind") from None
    name = doc.get("name") if isinstance(doc, dict) else None
    if not isinstance(name, str) or not name.strip() or not name.isprintable():
        raise DecisionError(f"{pf} names no project (name): the project has no identity to bind")
    try:
        bad = gitenv.identity_problems(root) + gitenv.substitution_problems(root)
        if bad:
            raise DecisionError(f"the project's git history cannot be trusted: {'; '.join(bad)}")
        proc = gitenv.run(root, "rev-list", "--max-parents=0", "HEAD")
    except gitenv.GitError as exc:
        raise DecisionError(f"the project's root commit cannot be read: {exc}") from None
    roots = sorted(proc.stdout.split())
    if proc.returncode != 0 or not roots or not all(_HEX40.match(r) for r in roots):
        raise DecisionError(f"{root} has no committed history (git rev-list --max-parents=0 HEAD): commit "
                            f"the project first, its root commit is part of what a decision binds")
    return {"name": name, "roots": roots}


def exempt(t: Trust, ident: dict) -> bool:
    return (ident["name"], tuple(ident["roots"])) in t.exempt


# --- the payload, signing, verifying -------------------------------------------------------

def payload(entry: dict, ident: dict) -> bytes:
    """The canonical bytes a signature covers: the identity, the namespace, and the decision."""
    doc = {"schema": SCHEMA, "namespace": NAMESPACE,
           "project": {"name": ident["name"], "roots": list(ident["roots"])}}
    for k in SIGNED_FIELDS:
        doc[k] = entry.get(k)
    for k in OPTIONAL_FIELDS:
        if k in entry:
            doc[k] = entry[k]
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def legacy_hash(entry: dict) -> str:
    """The hash an adopt names an unsigned line by: every field a signature would cover (the
    decision fields, and an optional one such as expires_at when the line carries it), canonically.
    A field the readers act on and the hash left out could be added after the adopt."""
    doc = {k: entry.get(k) for k in SIGNED_FIELDS}
    doc.update({k: entry[k] for k in OPTIONAL_FIELDS if k in entry})
    return hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=True).encode("ascii")).hexdigest()


def ssh_keygen() -> Path:
    """ssh-keygen at a fixed system path, owned by root and not writable by others; never PATH,
    which the agent sets."""
    for p in SSH_KEYGEN:
        try:
            s = os.stat(p)
        except OSError:
            continue
        if stat.S_ISREG(s.st_mode) and s.st_uid == 0 and not s.st_mode & 0o022:
            return p
    raise DecisionError(f"no root-owned ssh-keygen at {', '.join(map(str, SSH_KEYGEN))}: install OpenSSH "
                        f"8.1 or later")


def _clean_env(*, signing: bool = False) -> dict[str, str]:
    env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}
    if signing and os.environ.get("SSH_AUTH_SOCK"):   # a key ssh-agent holds; verify never needs it
        env["SSH_AUTH_SOCK"] = os.environ["SSH_AUTH_SOCK"]
    return env


def sign(data: bytes, key: str | Path) -> str:
    """The armored SSH signature of `data` under NAMESPACE with `key` (AEC_SIGNING_KEY)."""
    proc = subprocess.run([str(ssh_keygen()), "-q", "-Y", "sign", "-n", NAMESPACE, "-f", str(key)],
                          input=data, capture_output=True, env=_clean_env(signing=True), timeout=TIMEOUT)
    sig = proc.stdout.decode("ascii", "replace").strip()
    if proc.returncode != 0 or not sig.startswith("-----BEGIN SSH SIGNATURE-----"):
        raise DecisionError(f"ssh-keygen -Y sign with {key} failed: "
                            f"{proc.stderr.decode('utf-8', 'replace').strip() or proc.returncode}")
    return sig


def verify(data: bytes, signature: str, t: Trust, principal: str) -> str | None:
    """None when `signature` over `data` verifies for `principal` under NAMESPACE against the trust
    root; else why not."""
    if not isinstance(signature, str) or not signature.startswith("-----BEGIN SSH SIGNATURE-----"):
        return "the line carries no SSH signature"
    if t.real is None or t.problem:
        return f"no trustworthy trust root ({t.problem or 'none'})"
    if principal not in t.principals():
        return (f"decided_by {principal!r} is no principal of the trust root {t.path} (it holds "
                f"{', '.join(t.principals())}): the signer must decide under the name the trust root gives it")
    with tempfile.TemporaryDirectory(prefix="aec-verify-") as d:
        sig = Path(d) / "decision.sig"
        sig.write_text(signature + "\n", encoding="ascii")
        proc = subprocess.run([str(ssh_keygen()), "-Y", "verify", "-f", str(t.real), "-I", principal,
                               "-n", NAMESPACE, "-s", str(sig)],
                              input=data, capture_output=True, env=_clean_env(), timeout=TIMEOUT)
    if proc.returncode != 0:
        why = (proc.stderr or proc.stdout).decode("utf-8", "replace").strip().splitlines()
        return f"the signature does not verify for {principal} ({why[0] if why else proc.returncode})"
    return None


# --- what a reader asks --------------------------------------------------------------------

def _root_of(log: Path) -> Path:
    """A decision log is <root>/evidence/<log>: the root is taken from the path as the reader built
    it, NEVER resolved, so an evidence/ that is a link to another project's evidence still binds
    the lines to THIS project's identity (and another project's signatures do not verify)."""
    return Path(os.path.abspath(log)).parent.parent


def refusal(root: Path, entry: dict, *, t: Trust | None = None, _adopted: set[str] | None = None) -> str | None:
    """None when `entry` counts as the person's decision; else why it does not, naming the fix.

    A question outside SIGNED, or a host with no trust root, or a project the trust root exempts:
    None (the reader's own checks stand). Otherwise the signature must verify over the payload
    built from the LIVE project's identity, for decided_by as a principal of the trust root; or the
    line is unsigned and a verified adopt names its hash."""
    if not isinstance(entry, dict) or entry.get("question") not in SIGNED:
        return None
    t = trust() if t is None else t
    if not t.required:
        return None
    if t.problem:
        return f"{t.problem}; nothing reserved is approved until it is fixed"
    try:
        ident = identity(root)
    except DecisionError as exc:
        return str(exc)
    if exempt(t, ident):
        return None
    if "signature" not in entry:
        adopted = adopted_hashes(root, t=t, ident=ident) if _adopted is None else _adopted
        if entry.get("question") != ADOPT_QUESTION and legacy_hash(entry) in adopted:
            return None
        return (f"the {entry.get('question')} line by {entry.get('decided_by')!r} at {entry.get('at')} is not "
                f"signed, and the trust root {t.path} requires signing for {ident['name']}: the person records "
                f"it again with {KEY_ENV} set (or adopts it with core.decisions adopt)")
    why = verify(payload(entry, ident), entry["signature"], t, str(entry.get("decided_by")))
    if why:
        return (f"the {entry.get('question')} line by {entry.get('decided_by')!r} at {entry.get('at')} is not the "
                f"person's: {why} (a decision is bound to the project {ident['name']} at root "
                f"{','.join(r[:12] for r in ident['roots'])}, the namespace {NAMESPACE} and its own fields)")
    return None


def enforced(root: Path, t: Trust | None = None) -> tuple[bool, str | None]:
    """(signatures required for this project, the problem that refuses everything or None).
    (False, None): no trust root on the host, or the trust root exempts the project."""
    t = trust() if t is None else t
    if not t.required:
        return False, None
    if t.problem:
        return True, t.problem
    try:
        ident = identity(root)
    except DecisionError as exc:
        return True, str(exc)
    return (False, None) if exempt(t, ident) else (True, None)


def accepted(log: Path, entry: dict) -> bool:
    """A reader's one call: does this log line count as the person's decision."""
    return refusal(_root_of(log), entry) is None


def adopted_hashes(root: Path, *, t: Trust | None = None, ident: dict | None = None) -> set[str]:
    """The legacy-line hashes every verified adopt_legacy_decisions line names."""
    from core.loop.autonomy import DECISION_LOG
    out: set[str] = set()
    for entry in _entries(Path(root) / "evidence" / DECISION_LOG):
        if entry.get("question") != ADOPT_QUESTION or "signature" not in entry:
            continue
        if refusal(root, entry, t=t, _adopted=set()) is not None:
            continue
        try:
            names = json.loads(entry["answer"])["adopt"]
        except (ValueError, KeyError, TypeError):
            continue
        if isinstance(names, list):
            out |= {h for h in names if isinstance(h, str)}
    return out


def _read_regular(path: Path) -> bytes | None:
    """The bytes of `path` when it is a regular file, opened O_NOFOLLOW|O_NONBLOCK so neither a link
    nor a FIFO answers for it and nothing blocks; None for anything else."""
    import stat
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks = []
        while chunk := os.read(fd, 1 << 20):
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def _entries(log: Path) -> list[dict]:
    """The log's JSON-object lines for a READER: a log that is not a regular file, or not UTF-8,
    decides nothing (and never blocks: a FIFO is not opened for a wait). The audit reads with
    read_log, which names each of these instead."""
    data = _read_regular(Path(log))
    try:
        lines = data.decode("utf-8").splitlines() if data is not None else []
    except UnicodeDecodeError:
        return []
    out = []
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict):
            out.append(e)
    return out


def sign_entry(entry: dict, root: Path) -> dict:
    """Sign `entry` in place for the project at `root` when the person names a key, and refuse when
    the trust root requires a signature and none is named. Called by core.loop.autonomy.record
    for a SIGNED question, before anything is written."""
    if entry.get("question") not in SIGNED:
        return entry
    key = os.environ.get(KEY_ENV) or None
    t = trust()
    if not key:
        if not t.required:
            return entry
        try:
            if not t.problem and exempt(t, identity(root)):
                return entry
        except DecisionError:
            pass
        raise DecisionError(f"{entry['question']} is a reserved decision and the trust root "
                            f"{t.path} requires it signed: set {KEY_ENV} to the person's SSH key (a private "
                            f"key file, or the public key of a key ssh-agent holds) and run it again")
    ident = identity(root)
    entry["project"] = {"name": ident["name"], "roots": ident["roots"]}
    entry["signature"] = sign(payload(entry, ident), key)
    if t.required and not t.problem and not exempt(t, ident):
        why = verify(payload(entry, ident), entry["signature"], t, str(entry.get("decided_by")))
        if why:
            raise DecisionError(f"the signature just made does not verify against the trust root {t.path}: "
                                f"{why}. Nothing was recorded")
    return entry


# --- the person's commands -----------------------------------------------------------------

def _reserved_lines(root: Path) -> list[dict]:
    from core.loop.autonomy import DECISION_LOG
    return [e for e in _entries(Path(root) / "evidence" / DECISION_LOG) if e.get("question") in SIGNED]


def describe_trust(t: Trust, root: Path | None) -> str:
    out = [f"looked at: {', '.join(t.looked_at)}"]
    if not t.required:
        out.append("no trust root on this host: every project is legacy, decided_by is self-declared")
        return "\n".join(out)
    out.append(f"trust root: {t.path}")
    if t.problem:
        out.append(f"BROKEN: {t.problem}")
        return "\n".join(out)
    out.append(f"principals: {', '.join(t.principals())}")
    if root is not None:
        try:
            ident = identity(root)
            state = "EXEMPT (aec-legacy line)" if exempt(t, ident) else "signing REQUIRED"
            out.append(f"project: {ident['name']} roots {','.join(ident['roots'])}: {state}")
        except DecisionError as exc:
            out.append(f"project: {exc}")
    return "\n".join(out)


def read_log(root: Path, name: str) -> tuple[list[dict], list[str]]:
    """(entries, problems): <root>/evidence/<name> read for the AUDIT, failing closed where a reader
    would only decide nothing. Opened O_NOFOLLOW|O_NONBLOCK (a link or a FIFO never answers for a
    log), it must be a regular file on the project's own device (a FUSE or other mount over
    evidence/ is a problem), valid UTF-8, every non-empty line a JSON object; and against git it
    may only APPEND: HEAD's committed log must be its prefix, and every committed version the
    prefix of the next, so a line deleted or rewritten -- now or in a commit -- is named. A log that
    is absent in the tree and in git is empty, with no problem."""
    import stat
    from core import gitenv
    root = Path(root)
    rel = f"evidence/{name}"
    problems: list[str] = []
    data: bytes | None = None
    try:
        root_dev = os.stat(root).st_dev
        ev = os.lstat(root / "evidence") if os.path.lexists(root / "evidence") else None
        if ev is not None and (not stat.S_ISDIR(ev.st_mode) or ev.st_dev != root_dev):
            problems.append(f"{rel}: evidence/ is not a plain directory on the project's own device "
                            f"(a link or a mount over it): the log cannot be read as the project's")
        elif ev is not None and os.path.lexists(root / rel):
            fd = os.open(root / rel, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    problems.append(f"{rel} is not a regular file (a FIFO, a device or a directory)")
                elif st.st_dev != root_dev:
                    problems.append(f"{rel} is on another device than the project (a mount over it)")
                else:
                    chunks = []
                    while chunk := os.read(fd, 1 << 20):
                        chunks.append(chunk)
                    data = b"".join(chunks)
            finally:
                os.close(fd)
    except OSError as exc:
        problems.append(f"{rel} cannot be read ({exc.strerror or exc}): an unreadable log is no clean log")
    entries: list[dict] = []
    if data is not None:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            problems.append(f"{rel} is not UTF-8 text")
            text = ""
        for n, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            try:
                e = json.loads(line)
            except ValueError:
                e = None
            if isinstance(e, dict):
                entries.append(e)
            else:
                problems.append(f"{rel}:{n} is not a JSON object: a line no record could have written")
    try:
        versions = gitenv.run(root, "rev-list", "--full-history", "--topo-order", "--reverse", "HEAD", "--", rel)
        if versions.returncode != 0:
            problems.append(f"{rel}: the project's git history cannot be read ({versions.stderr.strip()[:160]})")
        else:
            before = b""
            for commit in versions.stdout.split():
                blob = gitenv.read_blob(root, commit, rel) or b""
                if not blob.startswith(before):
                    problems.append(f"{rel}: commit {commit[:12]} removed or rewrote a line committed before it; "
                                    f"a log only grows")
                before = blob
            if before and (data is None or not data.startswith(before)):
                problems.append(f"{rel}: the log in the tree is not HEAD's committed log plus appended lines "
                                f"(a line was removed or rewritten, or the file is gone)")
    except (gitenv.GitError, gitenv.ObjectError) as exc:
        problems.append(f"{rel}: {exc}")
    return entries, problems


def effects(root: Path, t: Trust) -> list[str]:
    """What the project's history shows was DONE under a reserved decision, each one that holds no
    counting decision: deleting a decision line takes the decision away, never the effect. By the
    readers' own predicates, so the audit and the gates cannot disagree:
      * every re-freeze in the freeze history (core.frozen.freeze_links, verifying its decision);
      * every change of core.lock in git after the first (core.init_project.repin_approval);
      * every GPU pass recorded under a series (core.loop.gpu_series.approvals);
      * every controller run in mode auto (core.autonomy.mode_at its moment)."""
    from core import autonomy, frozen, gitenv, init_project
    from core.loop import controller, gpu_series
    from core.loop.autonomy import DECISION_LOG
    root = Path(root)
    out: list[str] = []
    log_path = root / "evidence" / DECISION_LOG
    if os.path.islink(log_path.parent) or (os.path.lexists(log_path) and _read_regular(log_path) is None):
        # the readers below (repin, refreeze, GPU approvals) open the log their own way, and a FIFO
        # would block them: a log that is no readable regular file judges no effect at all
        return ["the decision log is no readable regular file: no effect can be judged"]
    try:   # history read through replace refs, grafts, alternates or a shallow cut is no history
        substituted = gitenv.substitution_problems(root)
    except gitenv.GitError as exc:
        substituted = [str(exc)]
    if substituted:
        return [f"git: {p}; the project's history cannot be judged" for p in substituted]
    try:
        _, problems = frozen.freeze_links(root, "HEAD")
        out += [f"freeze: {p}" for p in problems]
    except (frozen.FrozenError, gitenv.GitError, gitenv.ObjectError) as exc:
        out.append(f"freeze: the freeze history cannot be read: {exc}")
    log = root / "evidence" / DECISION_LOG
    try:
        rel = init_project.LOCK_FILE
        pins = gitenv.run(root, "rev-list", "--full-history", "--topo-order", "--reverse", "HEAD", "--", rel)
        if pins.returncode != 0:
            raise gitenv.GitError(pins.stderr.strip()[:160])
        last = None
        for commit in pins.stdout.split():
            blob = gitenv.read_blob(root, commit, rel)
            try:
                lock = json.loads(blob or b"null")
                pin = (str(lock["commit"]), str(lock["files_sha256"]))
            except (ValueError, KeyError, TypeError):
                out.append(f"pin: {rel} at {commit[:12]} is not a core lock record")
                continue
            if last is not None and pin != last and init_project.repin_approval(log, *pin) is None:
                out.append(f"pin: {rel} at {commit[:12]} pins core {pin[0][:12]} with no counting "
                           f"{init_project.REPIN_QUESTION} for exactly that pin")
            last = pin
    except (gitenv.GitError, gitenv.ObjectError) as exc:
        out.append(f"pin: the core.lock history cannot be read: {exc}")
    passes, problems = read_log(root, gpu_series.PASSES_LOG)
    out += [f"gpu: {p}" for p in problems]
    if passes:
        approved = {a.id: a for a in gpu_series.approvals(root)}
        used: dict[str, int] = {}
        for p in passes:
            a = approved.get(p.get("approval"))
            head = f"gpu: pass {p.get('pass')} at {p.get('at')} under approval {p.get('approval')!r}"
            if a is None:
                out.append(f"{head} names no counting {gpu_series.QUESTION}")
                continue
            n = used.get(a.id, 0)
            used[a.id] = n + 1
            try:   # the gate's own predicate at the pass's moment: count, ceiling, window
                at = datetime.fromisoformat(str(p.get("at")))
                if at.tzinfo is None:
                    raise ValueError
                why = gpu_series.why_not(a, target=a.target, device_uuid=a.device_uuid, gates=a.gates,
                                         freeze=a.freeze_commit, used_passes=n, now=at)
            except ValueError:
                why = "its time cannot be read"
            if why:
                out.append(f"{head} is not covered: {why}")
    runs, problems = read_log(root, controller.MODE_LOG)
    out += [f"auto: {p}" for p in problems]
    for r in runs:
        if r.get("mode") == "auto":
            why = autonomy.not_auto_at(root, r.get("at"), t)
            if why:
                out.append(f"auto: the controller run at {r.get('at')} ran auto ({r.get('source')}), but {why}")
    return out


def audit(root: Path) -> tuple[int, list[str]]:
    """(count of problems, report lines): every reserved line that does not count, every way the
    log cannot be read whole or was cut (read_log), and every effect with no counting decision
    (effects). The person's command; it reads the project's git, never only the agent's files."""
    from core.loop.autonomy import DECISION_LOG
    t = trust()
    lines, bad = [describe_trust(t, root)], 0
    entries, problems = read_log(root, DECISION_LOG)
    for p in problems:
        bad += 1
        lines.append(f"REFUSED  log: {p}")
    adopted = None
    for e in (e for e in entries if e.get("question") in SIGNED):
        if adopted is None and t.required and not t.problem:
            adopted = adopted_hashes(root, t=t)
        why = refusal(root, e, t=t, _adopted=adopted if adopted is not None else set())
        head = f"{e.get('at')} {e.get('question')} by {e.get('decided_by')!r}"
        if why:
            bad += 1
            lines.append(f"REFUSED  {head}: {why}")
        else:
            how = ("signed" if "signature" in e else "unsigned (legacy)") if t.required else "unsigned host"
            lines.append(f"counts   {head} ({how})")
    for p in effects(root, t):
        bad += 1
        lines.append(f"REFUSED  effect: {p}")
    return bad, lines


def adoptable(root: Path) -> dict[str, dict]:
    """{hash: decision}: every unsigned reserved line the log holds and every decision the freeze
    history carries, each one the person may adopt BY ITS HASH (never as a sweep: a line the agent
    planted would be adopted with the rest)."""
    out = {legacy_hash(e): e for e in _reserved_lines(root)
           if "signature" not in e and e.get("question") != ADOPT_QUESTION}
    out.update(_freeze_decisions(root))
    return out


def adopt(root: Path, decided_by: str, reason: str, hashes: list[str]) -> dict:
    """The person signs, in one adopt_legacy_decisions line, exactly the hashes they name, each
    one an adoptable decision they read (core.decisions adopt lists them)."""
    from core.loop import autonomy
    if not reason.strip():
        raise DecisionError("--reason is empty: an adopt is recorded with the person's reason")
    if not hashes:
        raise DecisionError("name each decision to adopt with --hash (core.decisions adopt --list shows them)")
    known = adoptable(root)
    unknown = [h for h in hashes if h not in known]
    if unknown:
        raise DecisionError(f"not an unsigned reserved decision of this project: {', '.join(unknown)}")
    return autonomy.record(ADOPT_QUESTION, json.dumps({"adopt": sorted(set(hashes))}, sort_keys=True), reason,
                           decided_by, log_path=Path(root) / "evidence" / autonomy.DECISION_LOG)


def _freeze_decisions(root: Path) -> dict[str, dict]:
    try:
        from core import frozen
        links, _ = frozen.freeze_links(Path(root), "HEAD", verify_decisions=False)
    except Exception:  # noqa: BLE001 -- no freeze history: nothing embedded to adopt
        return {}
    out = {}
    for _, p in links:
        d = (p.get("supersedes") or {}).get("decision")
        if isinstance(d, dict) and "signature" not in d:
            out[legacy_hash(d)] = d
    return out


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python3.10 -I CORE/bin/aec core.decisions",
                                 description="the person's signed reserved decisions")
    sub = ap.add_subparsers(dest="command", required=True)
    for name in ("trust", "audit"):
        p = sub.add_parser(name)
        p.add_argument("--root", type=Path, default=None)
    p = sub.add_parser("adopt")
    p.add_argument("--root", type=Path, default=None)
    p.add_argument("--list", action="store_true", help="list the adoptable decisions with their hashes")
    p.add_argument("--hash", action="append", default=[], help="one decision to adopt (repeat)")
    p.add_argument("--decided-by")
    p.add_argument("--reason")
    args = ap.parse_args(argv)
    from core.paths import project_root
    try:
        root = Path(args.root) if args.root else project_root()
        if args.command == "trust":
            t = trust()
            print(describe_trust(t, root))
            return 2 if t.problem else 0
        if args.command == "audit":
            bad, lines = audit(root)
            print("\n".join(lines))
            print(f"audit: {bad} problem(s): a decision that does not count, a log that cannot be read whole, "
                  f"or an effect with no counting decision" if bad
                  else "audit: every reserved line counts, and every effect has its decision")
            return 1 if bad else 0
        if args.list:
            for h, d in sorted(adoptable(root).items(), key=lambda kv: str(kv[1].get("at"))):
                print(f"{h}  {d.get('at')} {d.get('question')} by {d.get('decided_by')!r}: {d.get('answer')}")
            return 0
        if not args.decided_by or args.reason is None:
            raise DecisionError("adopt needs --decided-by, --reason and one --hash per decision (or --list)")
        entry = adopt(root, args.decided_by, args.reason, args.hash)
        print(f"recorded {ADOPT_QUESTION} by {entry['decided_by']} at {entry['at']}: {len(args.hash)} decision(s)")
        return 0
    except Exception as exc:  # noqa: BLE001 -- a reason, never a traceback
        print(f"decisions: refused -- {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
