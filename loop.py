"""
Keeps the bots running inside one GitHub Actions job: one cycle every INTERVAL_S for RUN_MINUTES,
then the workflow starts the next job. Results are saved to GitHub every COMMIT_EVERY_S.
"""
import os, subprocess, sys, time

INTERVAL_S = int(os.environ.get("INTERVAL_S", "120"))
RUN_MINUTES = int(os.environ.get("RUN_MINUTES", "330"))
COMMIT_EVERY_S = int(os.environ.get("COMMIT_EVERY_S", "1200"))
MIN_MINUTES_TO_CHAIN = 30          # don't restart ourselves if we crashed early
CYCLE_TIMEOUT_S = 15 * 60
SAVE = ["bots", "logs", "leaderboard.json", "docs/data.json"]


def sh(*cmd):
    return subprocess.run(cmd, capture_output=True, text=True)


def cycle():
    try:
        r = subprocess.run([sys.executable, "run.py"], capture_output=True, text=True, timeout=CYCLE_TIMEOUT_S)
        print((r.stdout + r.stderr[-1500:]).strip(), flush=True)
    except subprocess.TimeoutExpired:
        print(f"cycle timed out after {CYCLE_TIMEOUT_S}s", flush=True)


def commit():
    sh("git", "add", *[p for p in SAVE if os.path.exists(p)])
    if sh("git", "diff", "--cached", "--quiet").returncode == 0:
        return
    sh("git", "commit", "-m", "bot run " + time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    for _ in range(3):
        sh("git", "pull", "--rebase", "--autostash", "-q")
        if sh("git", "push", "-q").returncode == 0:
            print("saved to GitHub", flush=True)
            return
        time.sleep(5)
    print("WARNING: push failed", flush=True)


def main():
    sh("git", "config", "user.name", "paper-bot")
    sh("git", "config", "user.email", "paper-bot@users.noreply.github.com")
    start, last_commit = time.time(), 0.0
    while time.time() - start < RUN_MINUTES * 60:
        t0 = time.time()
        sh("git", "pull", "--rebase", "--autostash", "-q")   # pick up code changes between cycles
        cycle()
        if time.time() - last_commit >= COMMIT_EVERY_S:
            commit()
            last_commit = time.time()
        if time.time() - start >= MIN_MINUTES_TO_CHAIN * 60:
            open(".chain", "w").close()
        time.sleep(max(5, INTERVAL_S - (time.time() - t0)))
    commit()


if __name__ == "__main__":
    main()
