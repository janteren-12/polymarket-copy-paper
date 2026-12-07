"""
Keeps the bot running inside one GitHub Actions job.

GitHub's "every 5 minutes" schedule is best-effort and in practice ran only every
5-10 hours, so trades were copied hours late. This runner instead checks every
INTERVAL_S seconds for RUN_MINUTES, then the workflow starts the next job itself.

It saves (git commit + push) when something real changed - a trade, skip, close,
error or new equity point - or at least every COMMIT_EVERY_S seconds, so the
dashboard stays fresh without a commit every 2 minutes.
"""
import json, os, subprocess, sys, time

INTERVAL_S = int(os.environ.get("INTERVAL_S", "120"))
RUN_MINUTES = int(os.environ.get("RUN_MINUTES", "330"))
COMMIT_EVERY_S = int(os.environ.get("COMMIT_EVERY_S", "900"))
MIN_MINUTES_TO_CHAIN = 30          # don't restart ourselves if we crashed early
BOT_TIMEOUT_S = 25 * 60
MODES = (("copy", "state.json"), ("grok", "state_grok.json"))


def sh(*cmd):
    return subprocess.run(cmd, capture_output=True, text=True)


def fingerprint():
    out = []
    for _, f in MODES:
        try:
            with open(f, encoding="utf-8") as fh:
                s = json.load(fh)
            out.append((len(s.get("trades", [])), len(s.get("skipped", [])),
                        len(s.get("closed", [])), len(s.get("errors", [])),
                        len(s.get("equity_history", [])), sorted(s.get("positions", {}))))
        except (OSError, ValueError):
            out.append(None)
    return json.dumps(out)


def run_bot(mode):
    try:
        r = subprocess.run([sys.executable, "bot.py"], env={**os.environ, "MODE": mode},
                           capture_output=True, text=True, timeout=BOT_TIMEOUT_S)
        print((r.stdout + r.stderr).strip(), flush=True)
    except subprocess.TimeoutExpired:
        print(f"[{mode}] timed out after {BOT_TIMEOUT_S}s", flush=True)


def commit():
    sh("git", "add", "state.json", "state_grok.json", "docs/data.json", "docs/data_grok.json")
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
    start = time.time()
    last_commit, last_fp = 0.0, fingerprint()
    while time.time() - start < RUN_MINUTES * 60:
        t0 = time.time()
        sh("git", "pull", "--rebase", "--autostash", "-q")   # pick up code changes between iterations
        for mode, _ in MODES:
            run_bot(mode)
        fp = fingerprint()
        if fp != last_fp or time.time() - last_commit >= COMMIT_EVERY_S:
            commit()
            last_commit, last_fp = time.time(), fp
        if time.time() - start >= MIN_MINUTES_TO_CHAIN * 60:
            open(".chain", "w").close()
        time.sleep(max(5, INTERVAL_S - (time.time() - t0)))
    commit()


if __name__ == "__main__":
    main()
