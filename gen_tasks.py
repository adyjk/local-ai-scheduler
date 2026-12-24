import glob, json, os, sys

BASE = os.path.dirname(os.path.abspath(__file__))
OUTBOX = r"D:\索引\data\outbox"
INBOX = os.path.join(BASE, "inbox")
os.makedirs(INBOX, exist_ok=True)
if glob.glob(os.path.join(INBOX, "*.json")):
    sys.exit("inbox 里还有未处理的卡，不覆盖")

files = sorted(glob.glob(os.path.join(OUTBOX, "*.md")))
for i, path in enumerate(files, 1):
    card = {"id": "t%03d" % i, "file": path, "check": "line_count"}
    with open(os.path.join(INBOX, card["id"] + ".json"), "w", encoding="utf-8", newline="\n") as f:
        json.dump(card, f, ensure_ascii=False)
print("generated=%d outbox=%s inbox=%s" % (len(files), OUTBOX, INBOX))