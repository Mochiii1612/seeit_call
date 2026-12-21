"""What ./deploy.sh push copies to the server: the files git tracks, plus EXTRA_FILES, and
nothing else. No network: `deploy.sh files` and `deploy.sh preview` (pointed at a local
folder) run here. Needs this git checkout, so it runs on this machine only (deploy.sh
LOCAL_TESTS), not on the server.

Until 7 Dec 2026, push copied this whole folder minus a list of excludes, so the laptop's own
call history (data/calls.db*, gitignored) reached the server with every deploy. The first push
after that change made the server's code directory 700 (the mode of mktemp's directory), so
the agent could not start: the copy itself is checked too, with deploy.sh's own functions.

    python test_deploy_files.py
"""

import fnmatch
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
failures = 0
NEVER = ("data/calls.db", "data/calls.db-wal", "logs/", "recordings/", "venv/", "__pycache__/", ".env")


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def deploy(project: Path, *args: str, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(project / "deploy.sh"), *args], capture_output=True, text=True,
                          env={**os.environ, **env}, timeout=120)


def forbidden(path: str) -> bool:
    return (path.startswith(("data/calls.db", "logs/", "recordings/")) or path == ".env"
            or any(part in ("venv", "__pycache__") for part in path.split("/")) or path.endswith(".pyc"))


def put(root: Path, path: str, text: str = "x") -> None:
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text(text)


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def main() -> None:
    print("this checkout")
    run = deploy(HERE, "files")
    listed = run.stdout.split()
    tracked = subprocess.run(["git", "-C", str(HERE), "ls-files", "--", "."], capture_output=True,
                             text=True, check=True).stdout.split("\n")
    expected = sorted(p for p in tracked if p and (HERE / p).is_file() and not fnmatch.fnmatch(p.split("/")[-1], ".env.*"))
    check(f"`deploy.sh files` lists the tracked files ({len(listed)}), and only those", listed == expected,
          sorted(set(listed) ^ set(expected))[:10])
    check("none of them is call history, a log, a recording, venv, bytecode or .env",
          not [p for p in listed if forbidden(p)], [p for p in listed if forbidden(p)])
    check("the code the server needs is there", {"exotel_app.py", "voice_agent/llm.py", "data/facts.json",
                                                  "deploy/Caddyfile", "deploy/trana-agent.service",
                                                  "deploy/requirements-server.txt"} <= set(listed))
    stale = subprocess.run([sys.executable, str(HERE / "dev" / "dark_theme.py"), "--check"]).returncode
    check("dashboard/static/dark.css matches app.css (after changing app.css: venv/bin/python dev/dark_theme.py)",
          stale == 0)
    local = [p for p in NEVER if (HERE / p).exists()]
    print(f"       (this folder has: {', '.join(local) or 'none of them right now'})")

    print("\na made-up project with everything that must not be copied")
    root = Path(tempfile.mkdtemp())
    try:
        shutil.copy(HERE / "deploy.sh", root / "deploy.sh")
        git(root, "init", "-q")
        put(root, ".gitignore", ".env\nvenv/\nlogs/\nrecordings/\n__pycache__/\n*.pyc\ndata/calls.db*\n")
        for path in ("app.py", "voice_agent/llm.py", "data/facts.json", "deploy/Caddyfile", ".env.example", "gone.py"):
            put(root, path)
        for path in (".env", "venv/bin/python", "logs/exotel_app.log", "recordings/vobiz/a_in.wav",
                     "__pycache__/app.cpython-312.pyc", "voice_agent/__pycache__/llm.cpython-312.pyc",
                     "data/calls.db", "data/calls.db-wal", "data/calls.db-shm"):
            put(root, path)
        git(root, "add", "-A")
        git(root, "add", "-f", "data/calls.db", "logs/exotel_app.log")  # tracked by mistake
        (root / "gone.py").unlink()  # deleted, not yet committed
        put(root, "notes.txt")  # neither tracked nor ignored
        put(root, "extra/allowed.bin")
        run = deploy(root, "files")
        listed = run.stdout.split()
        check("exactly the tracked code: no .env, venv, logs, recordings, bytecode or call history, even "
              "tracked by mistake; nothing deleted from disk",
              listed == [".gitignore", "app.py", "data/facts.json", "deploy.sh", "deploy/Caddyfile",
                         "voice_agent/llm.py"], listed)
        check("an untracked file is not copied, and push would refuse to go without it",
              "notes.txt" not in listed and "push would refuse" in run.stderr and "notes.txt" in run.stderr,
              run.stderr)
        script = (root / "deploy.sh").read_text()
        (root / "deploy.sh").write_text(script.replace("EXTRA_FILES=()", "EXTRA_FILES=(extra/allowed.bin)", 1))
        check("a file on the allowlist (EXTRA_FILES) is copied though untracked",
              "extra/allowed.bin" in deploy(root, "files").stdout.split())
        (root / "deploy.sh").write_text(script)

        print("\nwhat push would delete on the server (a dry run against a local folder)")
        server = Path(tempfile.mkdtemp())
        for path in ("app.py", "stale.py", ".env", "venv/bin/python", "logs/exotel_app.log",
                     "recordings/vobiz/b_out.wav", "data/calls.db", "data/calls.db-wal", "__pycache__/x.pyc"):
            put(server, path)
        run = deploy(root, "preview", DEPLOY_PREVIEW_TARGET=str(server))
        lines = run.stdout.splitlines()
        deleted = sorted(line.split(None, 1)[1] for line in lines if line.startswith("*deleting"))
        check("only the file that is no longer code is deleted", deleted == ["stale.py"], (deleted, run.stderr))
        check("the server's .env, venv, logs, recordings and call history are left alone",
              not any(p in run.stdout for p in (".env\n", "venv/", "logs/", "recordings/", "calls.db")), lines)
        check("and nothing really changed: it was a dry run", (server / "stale.py").exists()
              and not (server / "voice_agent").exists())
        shutil.rmtree(server)

        print("\nthe copy itself, with deploy.sh's own functions, into a local folder")
        server = Path(tempfile.mkdtemp())
        server.chmod(0o755)
        put(server, "stale.py")
        functions = subprocess.run(
            ["sed", "-n", "/^NEVER_COPY=/p; /^EXTRA_FILES=/p; /^never_copy() {/,/^}/p; /^code_files() {/,/^}/p; "
                          "/^stage_code() {/,/^}/p; /^server_rsync() {/,/^}/p", str(root / "deploy.sh")],
            capture_output=True, text=True, check=True).stdout
        run = subprocess.run(["bash", "-c", functions + '\nstage="$(stage_code)" && stat -c %a "$stage" '
                              '&& chmod 700 "$stage" && server_rsync "$stage" "$1" && rm -rf "$stage"', "copy", str(server)],
                             capture_output=True, text=True, env={**os.environ, "PROJECT": str(root)}, timeout=60)
        check("the staged copy is 755, not mktemp's 700", run.returncode == 0 and run.stdout.split()[:1] == ["755"],
              (run.stdout, run.stderr))
        mode = oct(server.stat().st_mode & 0o777)
        check("and the server's code directory stays 755 even from a 700 copy, so the agent can enter it",
              mode == "0o755" and oct((server / "voice_agent").stat().st_mode & 0o777) == "0o755", mode)
        check("the code arrived and the stale file went", (server / "app.py").exists() and not (server / "stale.py").exists())
        shutil.rmtree(server)
    finally:
        shutil.rmtree(root)

    restarts()
    arguments()
    env_line()
    razorpay_keys()

    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


def restarts() -> None:
    """push restarts only the services whose own files changed (deploy.sh owners, fingerprint)."""
    print("\nwhich service each file belongs to")
    expected = {
        "exotel_app.py": "agent", "web/ops.html": "agent", "deploy/trana-agent.service": "agent",
        "data/facts.json": "agent", "something_new.py": "agent",
        "dashboard_app.py": "dashboard", "dashboard/web.py": "dashboard",
        "dashboard/migrations/0002_next.sql": "dashboard", "deploy/callvilo-dashboard.service": "dashboard",
        "voice_agent/assets/pricing.json": "none", "voice_agent/assets/rates.json": "none",
        "voice_agent/llm.py": "agent dashboard", "deploy/requirements-server.txt": "agent dashboard",
        "deploy/Caddyfile": "caddy",
        "README.md": "none", "docs/STATUS.md": "none", "test_vobiz.py": "none", "dev/compose.yaml": "none",
        "deploy.sh": "none", "deploy/dashboard_setup.sh": "none", "deploy/calls_setup.sh": "none",
        "site/index.html": "none", "site/landing.css": "none", "deploy/install_site.sh": "none",
        "site/assets/index-x.js": "none", "site-src/src/main.jsx": "none", "site-src/package.json": "none",
    }
    run = deploy(HERE, "owners", *expected)
    got = dict(reversed(line.split("\t")) for line in run.stdout.splitlines())
    for path, owner in expected.items():
        check(f"{path}: {owner}", got.get(path) == owner, got.get(path))
    listed = deploy(HERE, "files").stdout.split()
    owned = dict(reversed(line.split("\t")) for line in deploy(HERE, "owners", *listed).stdout.splitlines())
    check(f"every file push copies ({len(listed)}) has an owner", len(owned) == len(listed) and all(owned.values()))

    print("\nwhat each unit may reach (Phase 2)")
    agent = (HERE / "deploy/trana-agent.service").read_text()
    dashboard = (HERE / "deploy/callvilo-dashboard.service").read_text()
    check("the agent reads the Postgres flags file, and starts without it",
          "EnvironmentFile=-/opt/trana/data/agent-db.env" in agent)
    hidden = next((line for line in dashboard.splitlines() if line.startswith("InaccessiblePaths=")), "")
    check("the dashboard cannot see the agent's data or .env", "/opt/trana/data" in hidden and "/opt/trana/app/.env" in hidden,
          hidden)
    check("the dashboard reads recordings, read-only",
          "ReadOnlyPaths=-/opt/trana/app/recordings" in dashboard and "recordings" not in hidden
          and "ReadWritePaths=-/opt/trana/app/recordings" not in dashboard)

    print("\nwhat a change restarts (each service's hash of its own files)")
    root = Path(tempfile.mkdtemp())
    try:
        for path in ("exotel_app.py", "voice_agent/llm.py", "dashboard_app.py", "dashboard/web.py",
                     "dashboard/migrations/0001_foundation.sql", "README.md", "deploy/Caddyfile"):
            put(root, path, f"v1 of {path}")

        def hashes() -> dict:
            return dict(line.split() for line in deploy(HERE, "fingerprints", str(root)).stdout.splitlines())

        def changed(before: dict) -> set:
            after = hashes()
            return {service for service in after if after[service] != before[service]}

        base = hashes()
        check("the same files give the same hashes", hashes() == base and len(base) == 2, base)
        for label, change, services in [
            ("a dashboard page", lambda: put(root, "dashboard/web.py", "v2"), {"dashboard"}),
            ("a new migration", lambda: put(root, "dashboard/migrations/0002_next.sql", "x"), {"dashboard"}),
            ("a README edit", lambda: put(root, "README.md", "v2"), set()),
            ("a Caddyfile edit (Caddy is reloaded on its own check)", lambda: put(root, "deploy/Caddyfile", "v2"), set()),
            ("the agent's code", lambda: put(root, "exotel_app.py", "v2"), {"agent"}),
            ("shared code (voice_agent/)", lambda: put(root, "voice_agent/llm.py", "v2"), {"agent", "dashboard"}),
            ("a dashboard file deleted", lambda: (root / "dashboard/web.py").unlink(), {"dashboard"}),
            ("an agent file renamed, same content",
             lambda: (root / "exotel_app.py").rename(root / "exotel_app2.py"), {"agent"}),
        ]:
            before = hashes()
            change()
            got = changed(before)
            check(f"{label}: restarts {', '.join(sorted(services)) or 'nothing'}", got == services, got)
    finally:
        shutil.rmtree(root)


def arguments() -> None:
    """The commands that take an argument of their own get it (8 Dec 2026: the --force check
    refused them all, "unknown option on"). Each is given a wrong one, so it stops at its own
    usage line, before any SSH."""
    print("\ncommands with an argument of their own (stopped before SSH by a wrong one)")
    for args, usage in [(("assistant", "maybe"), "usage: ./deploy.sh assistant on|off"),
                        (("greeting-clips", "maybe"), "usage: ./deploy.sh greeting-clips on|off"),
                        (("daily-limit", "0"), "usage: ./deploy.sh daily-limit"),
                        (("daily-limit-unpaid", "x"), "usage: ./deploy.sh daily-limit-unpaid"),
                        (("calls-to-pg", "maybe"), "usage: ./deploy.sh calls-to-pg on|off"),
                        (("routing", "maybe"), "usage: ./deploy.sh routing on|off"),
                        (("keyterms", "maybe"), "usage: ./deploy.sh keyterms on|off"),
                        (("noisy-line", "maybe"), "usage: ./deploy.sh noisy-line on|off"),
                        (("booking", "maybe"), "usage: ./deploy.sh booking on|off"),
                        (("caller-memory", "maybe"), "usage: ./deploy.sh caller-memory on|off"),
                        (("checklist", "yes"), "usage: ./deploy.sh checklist on|off"),
                        (("import-employee", "a b"), "usage: ./deploy.sh import-employee"),
                        (("call-costs", "maybe"), "usage: ./deploy.sh call-costs [write]"),
                        (("assistant", "on", "now"), "takes one argument"),
                        (("max-call", "0"), "usage: ./deploy.sh max-call <1-120 minutes>|default|off"),
                        (("max-call", "121"), "usage: ./deploy.sh max-call <1-120 minutes>|default|off"),
                        (("wallets", "floor", "x"), "usage: ./deploy.sh wallets floor <whole number from 0 to 1000000>"),
                        (("wallets", "warn", "0"), "usage: ./deploy.sh wallets warn <whole number from 1 to 365>"),
                        (("wallets", "reserve", "500"), "usage: ./deploy.sh wallets floor|warn|urgent"),
                        (("wallets", "floor", "50", "now"), "takes two arguments"),
                        (("provider-balance", "sarvam", "12.345"), "usage: ./deploy.sh provider-balance sarvam <rupees>"),
                        (("provider-balance", "sarvam", "100", "2027-01-01"), "usage: ./deploy.sh provider-balance sarvam <rupees>"),
                        (("provider-balance", "cartesia", "80000"), "usage: ./deploy.sh provider-balance cartesia <credits>"),
                        (("provider-balance", "groq", "5"), "usage: ./deploy.sh provider-balance sarvam <rupees> | cartesia"),
                        (("provider-balance", "cartesia", "1", "2027-01-01", "x"), "takes three arguments at most"),
                        (("finance", "losses", "x"), "usage: ./deploy.sh finance losses [days]"),
                        (("finance", "maybe"), "usage: ./deploy.sh finance [report|wallets|backfill|losses [days]]"),
                        (("push", "--soon"), "unknown option --soon")]:
        r = deploy(HERE, *args)
        check(f"./deploy.sh {' '.join(args)}: {usage}", r.returncode != 0 and usage in r.stderr, r.stderr[-200:])

    # 9 Dec 2026: call-costs was missed ("unknown option write"). Every command that reads an
    # argument of its own ($2) must be on the list the --force check lets through.
    text = (HERE / "deploy.sh").read_text()
    allowed = set()
    for line in text.split('case "${1:-}" in', 1)[1].split("esac", 1)[0].splitlines():
        line = line.strip()
        if ")" in line and not line.startswith(("*", "#", "[")):
            allowed.update(line.split(")", 1)[0].split("|"))
    readers, command = set(), None
    for line in text.split('case "${1:-status}" in', 1)[1].splitlines():
        head = re.match(r"  ([a-z][a-z0-9|-]*)\)", line)  # hire-v2 has a digit
        if head:
            command = head.group(1).split("|")
        elif command and re.search(r"(?<!\\)\$\{?[2-9]", line):  # \$4 is the server's awk
            readers.update(command)
    readers -= {"fingerprints"}  # for the tests; takes a path
    check(f"commands that read an argument are let through: {', '.join(sorted(readers))}",
          bool(readers) and readers <= allowed, sorted(readers - allowed))


def env_line() -> None:
    """agent-sarvam-key's change to the server's .env (env_line_script), on a local file: one
    line changes, every other stays as it was, and the key never appears on a command line."""
    print("\nagent-sarvam-key: one line of an env file, the key on stdin")
    text = (HERE / "deploy.sh").read_text()
    function = text[text.index("env_line_script() {"):]
    function = function[:function.index("\n}\n") + 3]
    folder = Path(tempfile.mkdtemp())
    try:
        env = folder / ".env"
        lines = ['A=1', 'SARVAM_API_KEY=old_key_0123456789', '# a note with $HOME and \\n in it', 'Z="q w"',
                 'GROQ_API_KEY=gsk_untouched']
        env.write_text("\n".join(lines))  # no newline at the end
        env.chmod(0o640)

        def run(key: str, path: Path = env) -> subprocess.CompletedProcess:
            script = subprocess.run(["bash", "-c", function + '\nenv_line_script "$1" SARVAM_API_KEY', "x", str(path)],
                                    capture_output=True, text=True, check=True).stdout
            check("the script itself holds no key", "sk_new" not in script and "old_key" not in script)
            return subprocess.run(["bash", "-c", script], input=key + "\n", capture_output=True, text=True, timeout=10)

        r = run("sk_new_ABCdef_0123456789")
        after = env.read_text().splitlines()
        check("it says CHANGED", r.stdout.strip() == "CHANGED", (r.stdout, r.stderr))
        check("only SARVAM_API_KEY changed, in its place", after == [lines[0], "SARVAM_API_KEY=sk_new_ABCdef_0123456789",
                                                                    *lines[2:]], after)
        check("the file keeps its mode", oct(env.stat().st_mode & 0o777) == "0o640", oct(env.stat().st_mode))
        check("no .env.new is left behind", not (folder / ".env.new").exists())
        r = run("sk_new_ABCdef_0123456789")
        check("the same key again: SAME, and the file is untouched", r.stdout.strip() == "SAME"
              and env.read_text().splitlines() == after, r.stdout)
        env.write_text("A=1\n")
        r = run("sk_added_0123456789abc")
        check("a file without the line gets it added", r.stdout.strip() == "CHANGED"
              and env.read_text() == "A=1\nSARVAM_API_KEY=sk_added_0123456789abc\n", env.read_text())
        r = run("sk_x_0123456789abcdef", folder / "missing.env")
        check("a missing file: an error, nothing made", r.returncode != 0 and not (folder / "missing.env").exists(),
              r.stderr)
    finally:
        shutil.rmtree(folder)


FAKE_CURL = """#!/usr/bin/env bash
# Stands in for curl in razorpay_keys(): no network. Keeps its arguments and its stdin (the -K config) for the
# test, and answers the HTTP code in $FAKE_CODE.
printf '%s\\n' "$*" > "$FAKE_LOG.args"
cat > "$FAKE_LOG.stdin"
printf '%s' "${FAKE_CODE:-200}"
"""


def razorpay_keys() -> None:
    """./deploy.sh razorpay-keys laptop, in a made-up checkout: Razorpay is a fake curl, so no network and
    nothing reaches the server (the laptop form never uses SSH)."""
    print("\nrazorpay-keys laptop: the keys checked, then into dev/.env, one line each")
    root = Path(tempfile.mkdtemp())
    try:
        shutil.copy(HERE / "deploy.sh", root / "deploy.sh")
        git(root, "init", "-q")
        put(root, ".gitignore", ".env\n")
        env = root / "dev" / ".env"
        put(root, "dev/.env", "GOOGLE_CLIENT_ID=123-abc.apps.googleusercontent.com\nOTHER=kept\n")
        env.chmod(0o600)
        bin_dir = root / "fakebin"
        bin_dir.mkdir()
        (bin_dir / "curl").write_text(FAKE_CURL)
        (bin_dir / "curl").chmod(0o755)
        log = root / "curl"
        key_id, key_secret = "rzp_test_Fake0123456", "FakeSecretAbcdef0123456789"

        def run(typed: str, code: str = "200") -> subprocess.CompletedProcess:
            return subprocess.run(["bash", str(root / "deploy.sh"), "razorpay-keys", "laptop"], input=typed,
                                  capture_output=True, text=True, timeout=60,
                                  env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_CODE": code,
                                       "FAKE_LOG": str(log)})

        before = env.read_text()
        r = run(f"rzp_live_Fake0123456\n{key_secret}\n")
        check("a live key on the laptop: refused, nothing changed", r.returncode != 0 and "test keys only" in r.stderr
              and env.read_text() == before, r.stderr)
        r = run(f"{key_id}\nshort\n")
        check("a secret that isn't one: refused, nothing changed", r.returncode != 0 and env.read_text() == before, r.stderr)
        r = run(f"{key_id}\n{key_secret}\n", code="401")
        check("Razorpay refuses the keys: nothing changed", r.returncode != 0 and "refused these keys" in r.stderr
              and env.read_text() == before, r.stderr)
        check("the secret went to curl on its stdin, not its command line",
              key_secret not in (log.with_suffix(".args")).read_text()
              and f'user = "{key_id}:{key_secret}"' in log.with_suffix(".stdin").read_text())

        r = run(f"{key_id}\n{key_secret}\n")
        lines = env.read_text().splitlines()
        hook = next((x.split("=", 1)[1] for x in lines if x.startswith("RAZORPAY_WEBHOOK_SECRET=")), "")
        check("accepted: the key id, key secret and a new webhook secret saved", r.returncode == 0
              and f"RAZORPAY_KEY_ID={key_id}" in lines and f"RAZORPAY_KEY_SECRET={key_secret}" in lines
              and len(hook) >= 24, (r.returncode, r.stderr, lines))
        check("every other line as it was, in its place", lines[:2] == before.splitlines())
        check("dev/.env still readable by its owner only", env.stat().st_mode & 0o777 == 0o600, oct(env.stat().st_mode))
        check("the key secret is never printed", key_secret not in r.stdout + r.stderr)
        check("the webhook to set up: its secret, once, and the events", f"Secret:          {hook}" in r.stdout
              and "payment.captured, order.paid" in r.stdout, r.stdout)

        r = run(f"{key_id}\n{key_secret}\nn\n")
        check("again, keeping the webhook secret: it stays, and isn't printed", r.returncode == 0
              and f"RAZORPAY_WEBHOOK_SECRET={hook}" in env.read_text().splitlines() and hook not in r.stdout
              and env.read_text().count("RAZORPAY_KEY_ID=") == 1, r.stdout)
        r = run(f"{key_id}\n{key_secret}\ny\n")
        check("again, asking for a new one: replaced", r.returncode == 0
              and f"RAZORPAY_WEBHOOK_SECRET={hook}" not in env.read_text().splitlines(), r.stdout)

        put(root, ".gitignore", "")
        r = run(f"{key_id}\n{key_secret}\n")
        check("dev/.env not gitignored: refused before anything is asked", r.returncode != 0
              and "not gitignored" in r.stderr, r.stderr)
    finally:
        shutil.rmtree(root)


if __name__ == "__main__":
    main()
