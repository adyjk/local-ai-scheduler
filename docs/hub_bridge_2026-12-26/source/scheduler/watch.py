import os, sys, time, shutil, subprocess, glob

BASE  = os.path.dirname(os.path.abspath(__file__))
INBOX = os.path.join(BASE, "inbox")
DONE  = os.path.join(BASE, "done")
FAIL  = os.path.join(BASE, "failed")
LOG   = os.path.join(BASE, "watch.log")

for d in (INBOX, DONE, FAIL):
    os.makedirs(d, exist_ok=True)

def log(s):
    line = time.strftime("%H:%M:%S ") + s
    print(line)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")

def handle(p):
    name = os.path.basename(p)
    env = dict(os.environ, SCHEDULER_SOURCE="watch")
    r = subprocess.run(
        [sys.executable, "-X", "utf8", os.path.join(BASE, "run_task.py"), p],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)
    out = (r.stdout or "") + (r.stderr or "")
    log("[%s] exit=%d" % (name, r.returncode))
    for ln in out.strip().splitlines():
        log("    " + ln)
    shutil.move(p, os.path.join(DONE if r.returncode == 0 else FAIL, name))

def main():
    once = "--once" in sys.argv
    log("watcher 启动 inbox=%s" % INBOX)
    while True:
        for p in sorted(glob.glob(os.path.join(INBOX, "*.json"))):
            if time.time() - os.path.getmtime(p) < 1.0:
                continue          # 文件还在写，等下一轮
            handle(p)
        if once:
            break
        time.sleep(2)

main()