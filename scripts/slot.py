"""Video time slots, independent of GitHub's (often hours-late) cron.

python scripts/slot.py due   -> prints yes if the latest slot time has passed with no video run since
python scripts/slot.py mark  -> records that a video run started now (state/runs.json)
Slot times are Bangladesh time (UTC+6)."""
import datetime as dt, json, pathlib, sys

SLOTS = ["15:13", "21:13"]
BD = dt.timezone(dt.timedelta(hours=6))
FILE = pathlib.Path(__file__).resolve().parent.parent / "state" / "runs.json"


def _runs():
    try:
        return [dt.datetime.fromisoformat(x) for x in json.loads(FILE.read_text())]
    except Exception:
        return []


def latest_slot(now):
    cands = []
    for day in (now.date() - dt.timedelta(days=1), now.date()):
        for s in SLOTS:
            h, m = map(int, s.split(":"))
            t = dt.datetime(day.year, day.month, day.day, h, m, tzinfo=BD)
            if t <= now:
                cands.append(t)
    return max(cands)


def due(now=None):
    now = now or dt.datetime.now(BD)
    s = latest_slot(now)
    return not any(r >= s for r in _runs())


def mark(now=None):
    now = now or dt.datetime.now(BD)
    keep = [r for r in _runs() if r > now - dt.timedelta(days=3)] + [now]
    FILE.parent.mkdir(exist_ok=True)
    FILE.write_text(json.dumps([r.isoformat(timespec="seconds") for r in keep], indent=1))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "due"
    if cmd == "due":
        print("yes" if due() else "no")
    elif cmd == "mark":
        mark()
        print("marked")
