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

    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
