"""The agent as an OS user of its own: the setup the signed decisions rest on (core.decisions).

A signature proves a decision is the person's only while the agent cannot sign: it must not reach
the person's private key (or the ssh-agent holding it), nor write the trust root the readers check
it against. Both are the operating system's to enforce, so the agent runs as a separate OS user.
This module never changes the machine: it PRINTS a shell script for the person to read and run.

    python3.10 -I CORE/bin/aec core.agent_user plan --agent-user NAME --project PROJECT \
        --principal YOUR-PRINCIPAL --public-key ~/.ssh/id_ed25519.pub [--trust-root home|etc]

  --trust-root home (the default, no sudo needed for it): the trust root is
      ~/.config/amd-enablement/allowed_signers in the person's home, the agent user given only the
      right to traverse the directories above it (an ACL where setfacl exists);
  --trust-root etc: /etc/amd-enablement/allowed_signers, root's (sudo).

Creating the agent user itself needs root once (useradd). Where the person has no sudo at all,
the trust root in their home still works for every reader the person runs, but an agent of the
same OS user can write that file and use the person's ssh-agent: the lock then holds only against
a key with a passphrase (or a hardware key) and an agent session started without SSH_AUTH_SOCK,
and the person's own audit (core.decisions audit) is the check that counts.

The project directory stays the person's (sticky, the agent's group may create in it), so the
agent cannot rename the pinned core away and plant its own; the person's audit from their own
checkout of the core (core.decisions audit) remains the check that counts.

User namespaces stay allowed by default (the person's decision of 2026-11-26): no sysctl is touched.
In one of its own the agent can mount a /proc and a core of its own and make its OWN processes read
every project as legacy; it still cannot forge a signature, and core.decisions' namespace check only
catches an honest or accidental namespace. The boundary is the person's `core.decisions audit`, run
from the person's own core checkout before accepting a verdict or a delivery. --block-userns (opt-in,
for a host dedicated to the agent) makes the HOST-WIDE switch and refuses to finish while the agent
can still create one.

Exit 0 printed, 2 refused (a name or key that cannot be put in the script as given).
"""
from __future__ import annotations

import argparse
import os
import pwd
import re
import shlex
import sys
from pathlib import Path

NAME = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
PRINCIPAL = re.compile(r"^[A-Za-z0-9._@+-]+$")
PUBKEY = re.compile(r"^(ssh-ed25519|sk-ssh-ed25519@openssh\.com|ecdsa-sha2-nistp(?:256|384|521)|"
                    r"sk-ecdsa-sha2-nistp256@openssh\.com|ssh-rsa) [A-Za-z0-9+/]+={0,2}( [ -~]*)?$")


class PlanError(ValueError):
    pass


def public_key(path: Path) -> str:
    """The key type and base64 of a PUBLIC key file; a private key is refused unread past its head."""
    path = Path(path)
    if path.suffix != ".pub":
        raise PlanError(f"{path} is not a .pub file: give the PUBLIC key, never the private one")
    with open(path, encoding="ascii", errors="replace") as fh:
        text = fh.read(16384).strip()
    if "PRIVATE KEY" in text:
        raise PlanError(f"{path} holds a private key: give the .pub file")
    if not PUBKEY.match(text) or "\n" in text:
        raise PlanError(f"{path} is not one OpenSSH public key line")
    return " ".join(text.split()[:2])


USERNS_LEFT = (
    "# 4. User namespaces stay ALLOWED (the default; no sysctl is touched). In one of its own (unshare -Urm)",
    "#    the agent mounts a /proc and a core of its own, and can make ITS OWN processes read every project",
    "#    as legacy. It still cannot forge a signature. The boundary is your audit, run from YOUR OWN core",
    "#    checkout before you accept a verdict or a delivery:",
    "#      python3.10 -I YOUR-CORE/bin/aec core.decisions audit --root PROJECT",
    "#    On a host dedicated to the agent, where nobody needs bwrap, print this script with --block-userns.",
    "echo 'NOTE: the agent may create user namespaces: run core.decisions audit from your own checkout "
    "before you accept a verdict or a delivery'",
    "",
)


def USERNS_DENIED(agent: str) -> tuple[str, ...]:
    """Step 4: no user namespaces for the agent, and a refusal while it can still make one."""
    return (
        "# 4. No user namespaces for the agent. Inside one (unshare -Urm) a process mounts its own /proc and",
        "#    its own core over the real one: no check the core makes in-process can hold there, so this step",
        "#    is the boundary against a hostile agent. The kernel switch is HOST-WIDE: it also takes unprivileged",
        "#    bwrap and rootless containers from every user, so core.deliver refuses (exit 2, naming the cause)",
        "#    unless the project sets delivery require_sandbox false. Undo: remove the sysctl.d file, reboot.",
        "#    Opt-in (--block-userns): for a host dedicated to the agent, where nobody needs bwrap.",
        "#    The agent's processes are stopped first: a namespace made before the switch would outlive it.",
        f"sudo pkill -KILL -u {agent}; sudo loginctl terminate-user {agent} 2>/dev/null; true",
        "#    unprivileged_userns_clone (Debian, Ubuntu) leaves root's namespaces alone; else no namespaces at all.",
        "#    The file sorts last in sysctl.d, and no other file may set the key back.",
        "if [ -e /proc/sys/kernel/unprivileged_userns_clone ]; then key=kernel.unprivileged_userns_clone; "
        "else key=user.max_user_namespaces; fi",
        "conf=/etc/sysctl.d/99-zz-aec-no-userns.conf",
        "echo \"$key = 0\" | sudo tee \"$conf\" >/dev/null && sudo sysctl -q -w \"$key=0\" "
        "|| { echo \"REFUSED: could not set $key\" >&2; exit 1; }",
        "#    sysctl.d spells a key with . or / and may prefix it with -: every spelling counts.",
        "pat=\"^[[:space:]]*-?[[:space:]]*${key//./[./]}[[:space:]]*=\"",
        "other=$(sudo grep -l -s -E \"$pat\" /etc/sysctl.conf /etc/sysctl.d/*.conf "
        "/run/sysctl.d/*.conf /usr/local/lib/sysctl.d/*.conf /usr/lib/sysctl.d/*.conf /lib/sysctl.d/*.conf "
        "| grep -v -x \"$conf\")",
        "test -z \"$other\" || { echo \"REFUSED: $key is also set in: $other\" >&2; exit 1; }",
        "test \"$(sysctl -n \"$key\")\" = 0 || { echo \"REFUSED: $key is not 0\" >&2; exit 1; }",
        "#    The check proves a DENIAL, not any failure: unshare exists, the agent runs, and unshare fails",
        "#    with the kernel's refusal (Operation not permitted, or No space left on device), nothing else.",
        f"test -x /usr/bin/unshare && sudo -u {agent} /bin/true "
        "|| { echo 'REFUSED: /usr/bin/unshare is missing or the agent cannot run' >&2; exit 1; }",
        "for flags in -U -Ur -Urm; do",
        f"  if why=$(sudo -u {agent} env -i PATH=/usr/bin:/bin /usr/bin/unshare \"$flags\" /bin/true 2>&1); then",
        "    echo \"REFUSED: the agent can still create a user namespace (unshare $flags)\" >&2; exit 1",
        "  fi",
        "  case \"$why\" in *'Operation not permitted'*|*'No space left on device'*) ;; "
        "*) echo \"REFUSED: unshare $flags failed, but not by the kernel's refusal: $why\" >&2; exit 1;; esac",
        "done",
        f"for pid in $(pgrep -u {agent}); do",
        "  test \"$(sudo readlink /proc/$pid/ns/user)\" = \"$(sudo readlink /proc/1/ns/user)\" "
        "|| { echo \"REFUSED: agent process $pid is in a user namespace of its own\" >&2; exit 1; }",
        "done",
        "echo 'the agent cannot create a user namespace'",
        "",
    )


# Run by the plan as root: the decision log and .aec become the person's (group the agent's, 0644),
# opened by descriptor below the project directory with O_NOFOLLOW, so no link the agent plants in
# its own evidence/ or .aec turns the chown onto another file. Refuses a link, a non-file or a file of
# more than one link. argv: project, person, agent, log name.
GRANT_PY = """\
import os, pwd, stat, sys
proj, person, agent, log = sys.argv[1:5]
u, a = pwd.getpwnam(person).pw_uid, pwd.getpwnam(agent)
D = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
def sub(at, name, uid):
    try:
        os.mkdir(name, 0o755, dir_fd=at)
    except FileExistsError:
        pass
    fd = os.open(name, D, dir_fd=at)
    os.fchown(fd, uid, a.pw_gid); os.fchmod(fd, 0o755)
    return fd
def own(at, name, create):
    fl = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | (os.O_CREAT if create else 0)
    fd = os.open(name, fl, 0o644, dir_fd=at)
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        sys.exit(f"REFUSED: {name} is not a plain file of one link")
    os.fchown(fd, u, a.pw_gid); os.fchmod(fd, 0o644); os.close(fd)
try:
    p = os.open(proj, D)
    own(sub(p, "evidence", a.pw_uid), log, True)
    c = sub(p, ".aec", u)
    for name in os.listdir(c):
        own(c, name, False)
except OSError as e:
    sys.exit(f"REFUSED: {e}")
print("the decision log and .aec are yours, the agent reads them")
"""


def plan(*, agent_user: str, project: Path, principal: str, pubkey: str, trust_root: str,
         person: str, person_home: Path, block_userns: bool = False) -> str:
    from core.decisions import NAMESPACE, SYSTEM_TRUST, HOME_TRUST
    from core.loop.autonomy import DECISION_LOG
    if not NAME.match(agent_user):
        raise PlanError(f"--agent-user {agent_user!r} is not a plain user name ([a-z_][a-z0-9_-]*)")
    if agent_user == person:
        raise PlanError("--agent-user is the person: the agent must be ANOTHER OS user")
    if not PRINCIPAL.match(principal):
        raise PlanError(f"--principal {principal!r} must be letters, digits and . _ @ + - only (it is the "
                        f"--decided-by you will give)")
    if trust_root not in ("home", "etc"):
        raise PlanError("--trust-root is home or etc")
    q = shlex.quote
    entry = f'{principal} namespaces="{NAMESPACE}" {pubkey}'
    proj = Path(project).resolve()
    trust = SYSTEM_TRUST if trust_root == "etc" else person_home / HOME_TRUST
    lines = [
        "#!/usr/bin/env bash",
        "# The agent as its own OS user (core.agent_user). Read every line before you run it.",
        "set -euo pipefail",
        "",
        "# 1. The agent's user (root once). It gets no access to ~/.ssh and no ssh-agent socket.",
        f"id {q(agent_user)} >/dev/null 2>&1 || sudo useradd --create-home --shell /bin/bash {q(agent_user)}",
        "",
        f"# 2. The trust root: {trust}, written by you, readable by the agent, never writable by it.",
    ]
    if trust_root == "etc":
        lines += [
            f"sudo install -d -o root -g root -m 0755 {q(str(trust.parent))}",
            f"printf '%s\\n' {q(entry)} | sudo tee -a {q(str(trust))} >/dev/null",
            f"sudo chown root:root {q(str(trust))} && sudo chmod 0644 {q(str(trust))}",
        ]
    else:
        lines += [
            f"mkdir -p {q(str(trust.parent))}",
            f"chmod go-w {q(str(person_home))} {q(str(trust.parent.parent))}",
            "# traverse only: the agent reads the trust root by its name and cannot list what else is there",
            f"chmod 0711 {q(str(trust.parent))}",
            f"printf '%s\\n' {q(entry)} >> {q(str(trust))}",
            f"chmod 0644 {q(str(trust))}",
            f"find {q(str(trust.parent))} -maxdepth 1 -type f ! -name allowed_signers -perm /044 "
            f"-printf 'WARNING: %p is readable by others: chmod 600 it\\n'",
            "# the agent may traverse your home to reach it, and nothing more:",
            f"if command -v setfacl >/dev/null; then setfacl -m u:{q(agent_user)}:x {q(str(person_home))} "
            f"{q(str(trust.parent.parent))}; else chmod o+x {q(str(person_home))} {q(str(trust.parent.parent))}; fi",
        ]
    lines += [
        "# A legacy project keeps unsigned decisions only by a line here, added BEFORE the key line on a",
        "# host whose projects predate signing (core.decisions trust --root PROJECT prints name and roots):",
        "#   # aec-legacy name=NAME roots=ROOTSHA",
        "",
        "# 3. The project: its contents the agent's to work in; the project directory itself and the",
        "#    pinned core in it yours. The directory is sticky and group-writable by the agent's group, so",
        "#    the agent creates and removes its own entries but can neither rename nor replace .core.",
        "#    The core has no symbolic links: one in .core (or .core itself a link) is refused before any chown.",
        "#    Every find below fails closed: an error (an unreadable directory) is a refusal, not an empty answer.",
        f"test -d {q(str(proj / '.core'))} && test ! -L {q(str(proj / '.core'))} "
        f"|| {{ echo 'REFUSED: .core is missing or a link' >&2; exit 1; }}",
        f"links=$(sudo find {q(str(proj / '.core'))} -type l -print -quit) && test -z \"$links\" "
        f"|| {{ echo 'REFUSED: .core holds a link, or could not be read whole' >&2; exit 1; }}",
        "#    Every directory above the project is root's or yours and not writable by others (a sticky one",
        "#    excepted): else the agent renames the project away and plants a project and .core of its own.",
        f"for d in {' '.join(q(str(a)) for a in proj.parents)}; do",
        "  u=$(stat -c %U -- \"$d\") && a=$(stat -c %A -- \"$d\") || { echo \"REFUSED: cannot stat $d\" >&2; exit 1; }",
        f"  {{ [ \"$u\" = root ] || [ \"$u\" = {q(person)} ]; }} "
        "&& { [ \"${a:9:1}\" = t ] || { [ \"${a:5:1}\" != w ] && [ \"${a:8:1}\" != w ]; }; } "
        "|| { echo \"REFUSED: $d ($u, $a) above the project is not root's or yours, or others may write it\" >&2; exit 1; }",
        "done",
        f"sudo find {q(str(proj))} -mindepth 1 -maxdepth 1 ! -name .core -exec chown -R {q(agent_user)}: {{}} +",
        f"sudo chown {q(person)}:{q(agent_user)} {q(str(proj))}",
        f"sudo chmod 1775 {q(str(proj))}",
        f"sudo chown -R {q(person)}: {q(str(proj / '.core'))}",
        f"sudo chmod -R go-w {q(str(proj / '.core'))}",
        "#    Yours too, the agent reading them only: the decision log your signed decisions are appended",
        "#    to, and .aec, where core.autonomy set writes the switch. The agent appends to neither; it commits",
        "#    them as they are. It can still remove the log (evidence/ is its directory): the readers then find",
        "#    no decision, so every effect that needs one is refused, and your audit names it.",
        "#    Done by descriptor, never by name: evidence/ and .aec are the agent's by now, and a name in them",
        "#    could be swapped for a link between a check and a root chown.",
        "py=$(command -v python3.10) || { echo 'REFUSED: no python3.10 on your PATH' >&2; exit 1; }",
        f"sudo \"$py\" -I -c {q(GRANT_PY)} {q(str(proj))} {q(person)} {q(agent_user)} "
        f"{q(DECISION_LOG)}",
        "#    The agent's own git trusts this one project (the work tree is yours, its .git the agent's, so the",
        "#    config git runs for the agent is the agent's own). Your commands read it with that config's",
        "#    code-running keys switched off, and only read (core.gitenv): it never goes in YOUR safe.directory.",
        f"sudo -u {q(agent_user)} -H git config --global --get-all safe.directory | grep -qxF -- {q(str(proj))} "
        f"|| sudo -u {q(agent_user)} -H git config --global --add safe.directory {q(str(proj))}",
        f"test \"$(stat -c %U {q(str(proj))})\" = {q(person)} && test -k {q(str(proj))} "
        f"|| {{ echo 'REFUSED: the project directory is not yours and sticky' >&2; exit 1; }}",
        f"foreign=$(sudo find {q(str(proj / '.core'))} \\( ! -user {q(person)} -o -perm /022 -o -type l \\) "
        f"-print -quit) && test -z \"$foreign\" "
        f"|| {{ echo \"REFUSED: .core holds an entry not yours, writable by others or a link: $foreign\" >&2; exit 1; }}",
        f"sudo -u {q(agent_user)} mv {q(str(proj / '.core'))} {q(str(proj / '.core.moved'))} 2>/dev/null "
        f"&& {{ echo 'REFUSED: the agent could move .core' >&2; exit 1; }} || echo 'the agent cannot move .core'",
        "",
        *(USERNS_DENIED(q(agent_user)) if block_userns else USERNS_LEFT),
        "# 5. Check: as the agent, the trust root holds and the project's decisions are audited.",
        f"sudo -u {q(agent_user)} env -u SSH_AUTH_SOCK python3.10 -I {q(str(proj / '.core' / 'bin' / 'aec'))} "
        f"core.decisions trust --root {q(str(proj))}",
        f"sudo -u {q(agent_user)} test -w {q(str(trust))} "
        f"&& {{ echo 'REFUSED: the agent can write the trust root' >&2; exit 1; }} || echo 'the agent cannot write the trust root'",
        "",
        "# Then start the agent as that user, with no SSH_AUTH_SOCK, and sign your decisions in your own",
        f"# shell: AEC_SIGNING_KEY=~/.ssh/YOURKEY ... --decided-by {principal}",
    ]
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python3.10 -I CORE/bin/aec core.agent_user",
                                 description="print the setup script for the agent's own OS user")
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("plan")
    p.add_argument("--agent-user", required=True)
    p.add_argument("--project", type=Path, required=True)
    p.add_argument("--principal", required=True)
    p.add_argument("--public-key", type=Path, required=True)
    p.add_argument("--trust-root", choices=("home", "etc"), default="home")
    p.add_argument("--block-userns", action="store_true",
                   help="opt-in, for a host dedicated to the agent: deny user namespaces to every unprivileged "
                        "user (HOST-WIDE sysctl; unprivileged bwrap and rootless containers go for everyone, and "
                        "core.deliver then exits 2 unless delivery require_sandbox is false). Without it no sysctl "
                        "is touched and your own core.decisions audit is the boundary")
    args = ap.parse_args(argv)
    try:
        me = pwd.getpwuid(os.getuid())
        print(plan(agent_user=args.agent_user, project=args.project, principal=args.principal,
                   pubkey=public_key(args.public_key), trust_root=args.trust_root,
                   person=me.pw_name, person_home=Path(me.pw_dir), block_userns=args.block_userns), end="")
        return 0
    except (PlanError, OSError) as exc:
        print(f"core.agent_user: refused -- {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
