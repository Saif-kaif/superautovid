import argparse
import datetime
import json
import pathlib
import re

from . import notify, publish
from .util import ROOT, load_config, log

STATE = ROOT / "state" / "done.json"


def _slug(s):
    s = re.sub(r"[^\wঀ-৿]+", "-", s, flags=re.U).strip("-").lower()
    return (s[:40] or "video")


def _done():
    return json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else []


def _norm_topic(t):
    t = re.sub(r"[^\w\u0980-\u09FF]+", " ", str(t).lower())
    return " ".join(t.split())


def _similar(a, b, threshold=0.55):
    """True when two topics are about the same thing (same words / mostly the same letters)."""
    a, b = _norm_topic(a), _norm_topic(b)
    if not a or not b:
        return False
    if a == b or a in b or b in a:
        return True
    grams = lambda x: {x[i:i + 3] for i in range(max(len(x) - 2, 1))}
    ga, gb = grams(a), grams(b)
    if len(ga & gb) / max(len(ga | gb), 1) >= threshold:
        return True
    # same main subject (first meaningful word, e.g. "ক্যাশ") and both are "how/what" or both history
    sa, sb = _subject(a), _subject(b)
    return bool(sa) and sa == sb and _is_history(a) == _is_history(b)


_STOP = set("কে কী কি কীভাবে কিভাবে কেন কেমন কোথায় কখন এবং ও আর কাজ করে করে? হয় থেকে আজ উদাহরণ "
            "what how why is the a an of and does do work works".split())


def _subject(t):
    for w in t.split():
        w = re.sub(r"(এর|ের|র|টি|টা|গুলো)$", "", w)
        if len(w) >= 2 and w not in _STOP:
            return w
    return ""


def _is_history(t):
    return any(k in t for k in ("ইতিহাস", "history", "বিবর্তন", "আবিষ্কার"))


def _already_made(topic):
    return any(_similar(topic, d["topic"]) for d in _done())


def _scripts_file():
    return ROOT / "scripts.json"


def _queued_scripts():
    path = _scripts_file()
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


def add_script(value, style="explainer"):
    """Append a Telegram-provided topic/script to the persistent queue."""
    parsed_style, separator, topic = value.partition("|")
    if separator and parsed_style.strip() in ("explainer", "timeline3d"):
        style, value = parsed_style.strip(), topic.strip()
    queue = _queued_scripts()
    queue.append({"topic": value.strip(), "style": style, "done": False})
    _scripts_file().write_text(json.dumps(queue, ensure_ascii=False, indent=2), encoding="utf-8")


def pending_script_count(topics_file=ROOT / "topics.txt"):
    done = {item["topic"] for item in _done()}
    queued = sum(1 for item in _queued_scripts() if not item.get("done"))
    topics = 0
    for line in pathlib.Path(topics_file).read_text(encoding="utf-8").splitlines():
        style, _, topic = line.partition("|")
        topic = topic.strip() if style.strip() in ("explainer", "timeline3d") else line.strip()
        if topic and not line.lstrip().startswith("#") and topic not in done:
            topics += 1
    return queued + topics


def _is_pending_topic(topic, topics_file=ROOT / "topics.txt"):
    if topic in {item["topic"] for item in _done()}:
        return False
    if any(not item.get("done") and item.get("topic") == topic for item in _queued_scripts()):
        return True
    for line in pathlib.Path(topics_file).read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        style, _, candidate = line.partition("|")
        candidate = candidate.strip() if style.strip() in ("explainer", "timeline3d") else line.strip()
        if candidate == topic:
            return True
    return False


def next_topic(topics_file):
    """First line of topics.txt (format 'style | topic') that has not been produced yet."""
    for item in _queued_scripts():
        if not item.get("done") and not _already_made(item["topic"]):
            return item.get("style", "explainer"), item["topic"]
    for line in pathlib.Path(topics_file).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        style, _, topic = line.partition("|")
        style, topic = style.strip(), topic.strip()
        if style not in ("explainer", "timeline3d"):
            style, topic = "explainer", line
        if not _already_made(topic):
            return style, topic
    return None, None


def remaining_topics(topics_file=ROOT / "topics.txt"):
    """Every not-yet-made topic, in the order videos will be made: [(style, topic), ...]."""
    out = []
    for item in _queued_scripts():
        if not item.get("done") and not _already_made(item["topic"]):
            out.append((item.get("style", "explainer"), item["topic"]))
    for line in pathlib.Path(topics_file).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        style, _, topic = line.partition("|")
        style, topic = style.strip(), topic.strip()
        if style not in ("explainer", "timeline3d"):
            style, topic = "explainer", line
        if not _already_made(topic) and all(t != topic for _, t in out):
            out.append((style, topic))
    return out


def mark_done(topic, style, out_dir):
    d = _done()
    d.append({"topic": topic, "style": style, "dir": str(out_dir),
              "date": datetime.date.today().isoformat()})
    STATE.parent.mkdir(exist_ok=True)
    STATE.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    queue = _queued_scripts()
    changed = False
    for item in queue:
        if not item.get("done") and item["topic"] == topic:
            item["done"] = True
            changed = True
            break
    if changed:
        _scripts_file().write_text(json.dumps(queue, ensure_ascii=False, indent=2), encoding="utf-8")


def _notify_publish_result(result):
    lines = ["Publish report:"]
    for platform, url in result.get("results", {}).items():
        lines.append(f"✅ {platform}: {url}")
    for platform, error in result.get("errors", {}).items():
        lines.append(f"❌ {platform}: {str(error)[:700]}")
    notify.telegram_message("\n".join(lines))


def main():
    ap = argparse.ArgumentParser(prog="superautovid")
    ap.add_argument("--config", default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)

    m = sub.add_parser("make", help="make one video")
    m.add_argument("--topic")
    m.add_argument("--style", default="explainer", choices=["explainer", "timeline3d"])
    m.add_argument("--script", help="skip the LLM: use this script.json")
    m.add_argument("--out", default="out/video")
    m.add_argument("--episode", type=int)
    m.add_argument("--notify", action="store_true", help="send the result to Telegram")

    c = sub.add_parser("create", help="create one requested topic and send it to Telegram for review")
    c.add_argument("--topic", required=True)
    c.add_argument("--style", default="explainer", choices=["explainer", "timeline3d"])
    c.add_argument("--out-root", default="out")

    n = sub.add_parser("next", help="take the next topic from topics.txt, make it, notify/publish")
    n.add_argument("--topics", default=str(ROOT / "topics.txt"))
    n.add_argument("--out-root", default="out")

    p = sub.add_parser("publish", help="publish an already-rendered video dir")
    p.add_argument("--dir", required=True)
    p.add_argument("--public-url")

    b = sub.add_parser("bot-poll", help="process Telegram commands and video approvals")
    b.add_argument("--watch", action="store_true",
                   help="keep long-polling (local use); default is a single pass for GitHub Actions")
    b.add_argument("--minutes", type=float, default=0,
                   help="listen for replies this many minutes (stops early after an upload/reject)")
    b.add_argument("--until-reviewed", action="store_true",
                   help="with --minutes: stop once every review video sent in the last 20 h is answered")
    b.add_argument("--stop-at-slot", action="store_true",
                   help="with --minutes: stop when a video time slot is due (see scripts/slot.py)")
    b.add_argument("--has-waiting", action="store_true",
                   help="print yes/no: is a review video from the last 20 h still waiting?")

    u = sub.add_parser("bot-update", help="process one Telegram webhook update")
    u.add_argument("--update-json", required=True)

    v = sub.add_parser("voice-check", help="test the ElevenLabs key, plan, and voice ID")
    v.add_argument("--test", action="store_true",
                   help="also synthesize a short Bangla sample (uses a few credits)")

    f = sub.add_parser("facebook-check", help="test the Facebook Page ID and Page access token")

    y = sub.add_parser("youtube-check", help="test the YouTube OAuth refresh token")
    ya = sub.add_parser("youtube-auth", help="create a YouTube refresh token via browser authorization")
    ya.add_argument("--port", type=int, default=8085)

    a = ap.parse_args()
    cfg = load_config(a.config)

    if a.cmd == "make":
        from . import pipeline   # heavy imports (Pillow, numpy, Playwright) only when making a video
        ep = a.episode or cfg["series"].get("episode_start", 1)
        pipeline.make_video(cfg, a.out, a.topic, a.style, a.script, ep)
        if a.notify:
            notify.telegram(a.out)

    elif a.cmd == "create":
        from . import pipeline
        topic = a.topic.strip()
        if not topic:
            raise ValueError("A topic is required to create a video")
        was_pending = _is_pending_topic(topic)
        remaining = max(0, pending_script_count() - int(was_pending))
        ep = cfg["series"].get("episode_start", 1) + len(_done())
        out = pathlib.Path(a.out_root) / f"{datetime.datetime.now():%Y-%m-%d-%H%M%S}-{_slug(topic)}"
        from .tts import GeminiVoiceUnavailable
        try:
            pipeline.make_video(cfg, out, topic, a.style, None, ep)
        except GeminiVoiceUnavailable as exc:
            notify.telegram_message(f"⏳ \"{topic}\": Gemini কণ্ঠে ভিডিও বানানো যায়নি (সম্ভবত আজকের ফ্রি কোটা শেষ)। "
                                    f"পরে আবার চেষ্টা করুন।\nকারণ: {str(exc)[:200]}")
            return
        message_id = notify.telegram(out, remaining=remaining)
        if not message_id:
            raise RuntimeError("Video was created but could not be sent to Telegram for review")
        mark_done(topic, a.style, out)

    elif a.cmd == "next":
        style, topic = next_topic(a.topics)
        if not topic and not cfg.get("telegram", {}).get("auto_topics", False):
            log("topic list used up; asking the owner on Telegram")
            st = notify._state()
            st["awaiting_topic"] = True
            notify._save(st)
            notify.telegram_message(
                "📭 তালিকায় আর কোনো বিষয় বাকি নেই, তাই ভিডিও বানানো হয়নি।\n"
                "নতুন বিষয়টা এখানে লিখে পাঠান (যেমন: চাঁদের দাগ কেন হয়), আমি সঙ্গে সঙ্গে ভিডিও বানানো শুরু করব।\n"
                "একসঙ্গে অনেক বিষয় দিতে চাইলে প্রতিটা আলাদা করে /add <বিষয়> লিখুন।")
            return
        if not topic:
            try:
                from . import script_gen
                style, topic = script_gen.suggest_topic([d["topic"] for d in _done()], cfg, _similar)
                log("topic list used up; new topic:", topic)
            except Exception as exc:
                log("could not invent a new topic:", exc)
                style, topic = None, None
        if not topic:
            log("no pending topics in", a.topics)
            notify.telegram_message("আজকের জন্য কোনো নতুন ভিডিও টপিক বাকি নেই। নতুন টপিক যোগ হলে পরের নির্ধারিত সময়ে তৈরি হবে।")
            return
        from . import pipeline
        ep = cfg["series"].get("episode_start", 1) + len(_done())
        out = pathlib.Path(a.out_root) / f"{datetime.date.today().isoformat()}-{_slug(topic)}"
        from .tts import GeminiVoiceUnavailable
        try:
            pipeline.make_video(cfg, out, topic, style, None, ep)
        except GeminiVoiceUnavailable as exc:
            log("Gemini voice not available, video postponed:", exc)
            if "429" in str(exc) or "quota" in str(exc).lower() or "RESOURCE_EXHAUSTED" in str(exc):
                notify.telegram_message(f"⏳ আজ Gemini কণ্ঠের ফ্রি কোটা শেষ। \"{topic}\" ভিডিওটা পরের বার তৈরি হবে।")
            else:
                notify.telegram_message(f"⏳ Gemini কণ্ঠে ভিডিও বানানো যায়নি, পরের বার আবার চেষ্টা হবে।\nকারণ: {str(exc)[:200]}")
            return
        # Send the review video first: if Telegram fails the topic is not marked done,
        # so the next run retries it instead of silently skipping the video. The count
        # is reduced by one because this topic is about to be marked done.
        message_id = notify.telegram(out, remaining=max(0, pending_script_count() - 1))
        mark_done(topic, style, out)
        if message_id and not cfg["publish"].get("require_approval", True):
            _notify_publish_result(publish.publish_all(out, cfg))

    elif a.cmd == "publish":
        result = publish.publish_all(a.dir, cfg, a.public_url)
        if result.get("errors"):
            errors = "; ".join(
                f"{platform}: {error}" for platform, error in result["errors"].items()
            )
            raise RuntimeError(f"Publish failed: {errors}")
        _notify_publish_result(result)

    elif a.cmd == "bot-poll":
        from .telegram_bot import poll
        if a.has_waiting:
            from .telegram_bot import recent_pending
            from .notify import _state
            print("yes" if recent_pending(_state()) else "no")
        else:
            poll(a.config, watch=a.watch, minutes=a.minutes, until_reviewed=a.until_reviewed,
                 stop_at_slot=a.stop_at_slot)

    elif a.cmd == "bot-update":
        from .telegram_bot import process_update
        process_update(json.loads(a.update_json), a.config)

    elif a.cmd == "voice-check":
        from .tts import voice_check
        raise SystemExit(0 if voice_check(cfg, test=a.test) else 1)

    elif a.cmd == "facebook-check":
        from .publish import facebook_check
        raise SystemExit(0 if facebook_check() else 1)

    elif a.cmd == "youtube-check":
        from .publish import youtube_check
        raise SystemExit(0 if youtube_check() else 1)

    elif a.cmd == "youtube-auth":
        from .publish import youtube_auth
        raise SystemExit(0 if youtube_auth(port=a.port) else 1)


if __name__ == "__main__":
    main()
