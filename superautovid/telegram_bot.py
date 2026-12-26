"""Telegram approval bot.

Two ways to run it:

    python -m superautovid bot-poll            # one pass, for the GitHub Actions cron
    python -m superautovid bot-poll --watch    # long-poll forever, for a local machine

Reply `upload` to a review video message and the bot publishes that exact video to
every platform enabled in config.yaml (YouTube by default), then reports each
result back to the chat.

State lives in state/telegram.json (see notify.py). The GitHub workflows commit
that file after every run, so the render job and the polling job share the same
pending/uploaded records.
"""
import hashlib
import os
import pathlib
import tempfile
import time

import requests

from . import publish
from .cli import add_script, pending_script_count, remaining_topics
from .notify import _save, _send, _state
from .util import env, load_config, log, read_json

HELP = (
    "ভিডিও রিভিউ মেসেজের reply হিসেবে upload লিখলে ভিডিওটি YouTube-এ আপলোড হবে "
    "(Facebook চালু থাকলে সেখানেও)।\n"
    "একটিই ভিডিও অপেক্ষা করলে শুধু upload লিখলেও হবে।\n"
    "You may also reply with a replacement video file.\n"
    "\n🎬 create video (বা /create) - এখনই তালিকার পরের বিষয়ে ভিডিও বানাবে\n"
    "/create <বিষয়> - এই বিষয়ে এখনই ভিডিও বানাবে\n"
    "/create <নম্বর> - তালিকার ওই নম্বরের বিষয়ে ভিডিও বানাবে\n"
    "/list - বাকি বিষয়ের তালিকা\n"
    "/add <বিষয়> - তালিকায় বিষয় যোগ করবে\n"
    "/remaining - কয়টা বিষয় বাকি\n"
    "/help - এই বার্তা"
)

_CREATE_WORDS = ("/create", "create", "/make", "make", "/video", "video", "ভিডিও", "বানাও", "তৈরি")


def _create_request(text):
    """('create', argument) if the message asks for a video now, else None.
    Accepts: create video | create | /create <topic or number> | make video | ভিডিও বানাও ..."""
    words = text.split()
    if not words:
        return None
    first = words[0].casefold().split("@", 1)[0]
    if first not in _CREATE_WORDS:
        return None
    rest = words[1:]
    while rest and rest[0].casefold() in ("video", "videos", "a", "ভিডিও", "বানাও", "তৈরি", "করো", "now"):
        rest = rest[1:]
    if first in ("video", "ভিডিও", "বানাও", "তৈরি") and rest:
        return None                       # ordinary sentence starting with "video ..." is not a command
    return " ".join(rest).strip()


def _gh(method, path, **kw):
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        raise RuntimeError("এখান থেকে GitHub-এ ভিডিও শুরু করা যাচ্ছে না (GH_TOKEN নেই)")
    r = requests.request(method, f"https://api.github.com/repos/{repo}/{path}", timeout=30,
                         headers={"Authorization": f"Bearer {token}",
                                  "Accept": "application/vnd.github+json"}, **kw)
    if r.status_code >= 300:
        raise RuntimeError(f"GitHub {r.status_code}: {r.text[:200]}")
    return r.json() if r.text else {}


def _video_busy():
    for status in ("in_progress", "queued"):
        runs = _gh("GET", f"actions/workflows/daily.yml/runs?status={status}&per_page=5")
        if runs.get("total_count"):
            return True
    return False


def _start_video(token, chat_id, state, topic=None, style="explainer"):
    if _video_busy():
        _send(token, chat_id, "⏳ একটা ভিডিও এখন তৈরি হচ্ছে। শেষ হলে টেলিগ্রামে পাঠাব, তারপর আবার create লিখুন।")
        return
    inputs = {"topic": topic, "style": style} if topic else {}
    _gh("POST", "actions/workflows/daily.yml/dispatches",
        json={"ref": os.environ.get("GITHUB_REF_NAME", "main"), "inputs": inputs})
    state.pop("awaiting_topic", None)
    label = topic or (remaining_topics() or [(None, "")])[0][1]
    _send(token, chat_id, f"🎬 ভিডিও বানানো শুরু হচ্ছে: {label}\nপ্রায় ১৫–২০ মিনিটে রিভিউ ভিডিও পাঠাব।")


def _handle_create(arg, token, chat_id, state):
    left = remaining_topics()
    if not arg:
        if left:
            _start_video(token, chat_id, state)
        else:
            state["awaiting_topic"] = True
            _send(token, chat_id, "📭 তালিকায় আর কোনো বিষয় বাকি নেই।\n"
                                  "নতুন বিষয়টা লিখে পাঠান (যেমন: চাঁদের দাগ কেন হয়), আমি সঙ্গে সঙ্গে ভিডিও বানানো শুরু করব।")
        return
    if arg.isdigit() or (arg and all(ch in "০১২৩৪৫৬৭৮৯" for ch in arg)):
        n = int(arg.translate(str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")))
        if not 1 <= n <= len(left):
            _send(token, chat_id, f"তালিকায় {len(left)}টা বিষয় আছে। /list লিখে নম্বর দেখে নিন।")
            return
        style, topic = left[n - 1]
        _start_video(token, chat_id, state, topic, style)
        return
    if len(arg) > 300:
        _send(token, chat_id, "বিষয়টা ৩০০ অক্ষরের মধ্যে লিখুন।")
        return
    _start_video(token, chat_id, state, arg, "explainer")


class WebhookActive(Exception):
    pass


class PollConflict(Exception):
    """Another getUpdates reader (a second workflow run) is polling right now."""


def recent_pending(state, hours=20):
    """Review videos sent in the last `hours` that are still waiting for an upload reply."""
    now = time.time()
    return [k for k, v in state.get("pending", {}).items()
            if isinstance(v, dict) and now - v.get("sent_at", 0) < hours * 3600]


def _slot_due():
    try:
        import importlib.util
        path = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "slot.py"
        spec = importlib.util.spec_from_file_location("slot", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.due()
    except Exception:
        return False


def _commit_state():
    """Save state/ to the repository right away (listener runs can be cancelled later)."""
    import subprocess
    script = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "commit_state.sh"
    if script.exists() and os.environ.get("GITHUB_ACTIONS"):
        r = subprocess.run(["bash", str(script)], capture_output=True, text=True)
        log("state saved to the repository" if r.returncode == 0 else f"state save failed: {r.stderr[-300:]}")


def _api(token, method, **kwargs):
    response = requests.post(
        f"https://api.telegram.org/bot{token}/{method}", timeout=120, **kwargs
    )
    data = response.json()
    if response.status_code == 409 and method == "getUpdates":
        if "webhook" in str(data.get("description", "")).lower():
            raise WebhookActive("a Telegram webhook (Cloudflare worker) is handling messages")
        raise PollConflict(data.get("description", "another getUpdates request is running"))
    if not response.ok:
        description = data.get("description", response.reason)
        raise RuntimeError(f"Telegram {method} failed ({response.status_code}): {description}")
    if not data.get("ok"):
        raise RuntimeError(f"Telegram {method} failed: {data}")
    return data["result"]


def _download_video(token, file_id, destination):
    if not isinstance(file_id, str) or not file_id.strip():
        raise ValueError("Telegram video file_id is missing")
    # Telegram accepts parameters in the query string for POST requests. Keep
    # file_id there so the API receives it even if a proxy strips form bodies.
    info = _api(token, "getFile", params={"file_id": file_id})
    with requests.get(
        f"https://api.telegram.org/file/bot{token}/{info['file_path']}",
        timeout=600, stream=True,
    ) as response:
        response.raise_for_status()
        with open(destination, "wb") as handle:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    handle.write(chunk)


def _media(message):
    return message.get("video") or message.get("document") or {}


def _meta_from_reply(reply):
    """Recover usable metadata if state/telegram.json was lost or not committed yet."""
    caption = (reply.get("caption") or "").strip()
    title, description = "Bengali Short", caption
    first, _, rest = caption.partition("\n")
    if first.startswith("ভিডিও রিভিউ:"):
        title = first.split(":", 1)[1].strip() or title
        # Drop the bot's own instruction lines so they never become the description.
        keep = [line for line in rest.splitlines()
                if not line.startswith(("আপলোড করতে", "বিকল্প হিসেবে", "অথবা /remaining"))]
        description = "\n".join(keep).strip()
    return {
        "title": title[:100],
        "description": description,
        "tags": [],
        "topic": title,
    }


def _platforms(cfg):
    pub = cfg.get("publish", {})
    enabled = []
    if pub.get("youtube", True):
        enabled.append("youtube")
    if pub.get("facebook", False):
        enabled.append("facebook")
    if pub.get("instagram", False):
        enabled.append("instagram")
    return enabled


def _publish(token, chat_id, message, pending, file_id, cfg, state, unique_id):
    enabled = _platforms(cfg)
    if not enabled:
        _send(token, chat_id, "config.yaml-এ কোনো publish platform চালু নেই।")
        return

    record = state["uploaded"].get(unique_id) or {}
    if isinstance(record, str):                       # old schema: a YouTube URL
        record = {"youtube": record}
    todo = [name for name in enabled if not record.get(name)]
    if not todo:
        _send(token, chat_id, "এই ভিডিও আগেই আপলোড হয়েছে:\n" + _report(record, cfg))
        return

    tmp = pathlib.Path(tempfile.gettempdir()) / f"superautovid-{unique_id}.mp4"
    try:
        _download_video(token, file_id, tmp)
    except (Exception, SystemExit) as exc:
        _send(token, chat_id, f"ভিডিও ডাউনলোড ব্যর্থ হয়েছে: {str(exc)[:700]}")
        return

    digest = hashlib.sha256()
    with open(tmp, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    digest = digest.hexdigest()
    digest_record = state["uploaded"].get(digest) or {}
    if isinstance(digest_record, str):
        digest_record = {"youtube": digest_record}
    for name, value in digest_record.items():
        record.setdefault(name, value)
    todo = [name for name in enabled if not record.get(name)]

    results, errors = dict(record), []
    try:
        for name in todo:
            try:
                if name == "youtube":
                    video_id = publish.youtube(tmp, pending, cfg)
                    results["youtube"] = f"https://youtube.com/shorts/{video_id}"
                elif name == "facebook":
                    video_id = publish.facebook_reel(tmp, pending, cfg)
                    results["facebook_video_id"] = video_id
                    results["facebook"] = f"https://www.facebook.com/reel/{video_id}"
                elif name == "instagram":
                    # Instagram requires a public HTTPS URL, which a Telegram upload does not have.
                    results["instagram"] = "skipped: needs a public video URL"
            except (Exception, SystemExit) as exc:
                log(f"{name} upload failed: {exc}")
                message = str(exc)
                if "invalid_grant" in message:
                    message = (
                        "YouTube OAuth টোকেন বাতিল বা মেয়াদ শেষ। "
                        "GitHub Secrets YT_CLIENT_ID, YT_CLIENT_SECRET এবং YT_REFRESH_TOKEN "
                        "নতুন Desktop OAuth flow দিয়ে তৈরি করে আপডেট করুন।"
                    )
                errors.append(f"{name}: {message[:700]}")
    finally:
        tmp.unlink(missing_ok=True)

    state["uploaded"][unique_id] = results
    state["uploaded"][digest] = results
    if not errors:
        for key, value in list(state["pending"].items()):
            if value is pending or (
                value.get("video_file_id")
                and value.get("video_file_id") == pending.get("video_file_id")
            ):
                state["pending"].pop(key, None)
    _save(state)

    lines = ["আপলোড রিপোর্ট:"]
    if results.get("youtube"):
        lines.append(f"✅ YouTube: {results['youtube']}")
    if results.get("facebook"):
        lines.append(f"✅ Facebook: {results['facebook']}")
    if results.get("instagram"):
        lines.append(f"ℹ️ Instagram: {results['instagram']}")
    for error in errors:
        lines.append(f"❌ {error}")
    if errors:
        lines.append("ব্যর্থ প্ল্যাটফর্মের জন্য আবার reply করে upload লিখুন।")
    _send(token, chat_id, "\n".join(lines))


def _report(record, cfg):
    lines = []
    if record.get("youtube"):
        lines.append(f"YouTube: {record['youtube']}")
    if record.get("facebook"):
        lines.append(f"Facebook: {record['facebook']}")
    return "\n".join(lines) or "(no URL recorded)"


def _handle_message(message, token, cfg, state):
    chat_id = str(message["chat"]["id"])
    allowed_chat = str(env("TELEGRAM_CHAT_ID", False) or "").strip()
    sender = str((message.get("from") or {}).get("id", ""))
    # Security: obey ONLY the owner's own private chat. Messages from anyone else (or from groups,
    # forwarded bots, unknown users) are ignored completely - nothing is downloaded or uploaded.
    if not allowed_chat or chat_id != allowed_chat or sender != allowed_chat \
            or (message.get("chat") or {}).get("type") != "private":
        log(f"ignored a message from chat {chat_id} (not the owner)")
        return

    text = (message.get("text") or "").strip()
    command, separator, argument = text.partition(" ")
    command = command.casefold().split("@", 1)[0]
    argument = argument.strip()

    if command in ("/start", "start", "/help", "help"):
        _send(token, chat_id, HELP)
        return
    if command in ("/list", "list", "তালিকা", "/topics", "topics"):
        left = remaining_topics()
        if not left:
            _send(token, chat_id, "📭 তালিকায় কোনো বিষয় বাকি নেই। create লিখে নতুন বিষয় দিন।")
        else:
            lines = [f"{i}. {t}" for i, (_, t) in enumerate(left[:40], 1)]
            more = f"\n…আরও {len(left) - 40}টা" if len(left) > 40 else ""
            _send(token, chat_id, f"বাকি বিষয় ({len(left)}টা):\n" + "\n".join(lines) + more +
                  "\n\nকোনোটা এখনই চাইলে লিখুন: /create <নম্বর>")
        return
    create_arg = _create_request(text)
    if create_arg is not None:
        _handle_create(create_arg, token, chat_id, state)
        return
    if state.get("awaiting_topic") and text and not text.startswith("/") \
            and command not in ("upload", "/upload") and not message.get("reply_to_message"):
        _handle_create(text, token, chat_id, state)
        return
    if command in ("/remaining", "/remaning", "remaining", "remaning", "/queue", "queue"):
        _send(token, chat_id, f"বাকি স্ক্রিপ্ট: {pending_script_count()}")
        return
    if command in ("/add", "add"):
        value = argument if separator else ""
        limit = cfg.get("telegram", {}).get("max_script_length", 500)
        if not value:
            _send(token, chat_id, "ব্যবহার: /add <বাংলা স্ক্রিপ্ট বা টপিক>")
        elif len(value) > limit:
            _send(token, chat_id, f"স্ক্রিপ্ট {limit} অক্ষরের বেশি হতে পারবে না।")
        else:
            add_script(value)
            _send(token, chat_id, f"স্ক্রিপ্ট তালিকায় যোগ হয়েছে। বাকি: {pending_script_count()}")
        return

    reply = message.get("reply_to_message") or {}
    reply_id = str(reply.get("message_id") or "")
    pending = state["pending"].get(reply_id)
    attached = _media(message)
    reply_media = _media(reply)

    if command in ("upload", "/upload") and not state["pending"] and not reply_media:
        _send(
            token,
            chat_id,
            "কোনো ভিডিও আপলোডের জন্য অপেক্ষমাণ নেই।",
        )
        return

    # A replacement video sent as a reply to the review message.
    if attached and reply_media:
        pending = pending or _meta_from_reply(reply)
        state["pending"][reply_id] = pending
        file_id = attached.get("file_id")
        if not file_id:
            _send(token, chat_id, "রিপ্লাই ভিডিওর file_id পাওয়া যায়নি। ভিডিওটি আবার পাঠিয়ে upload করুন।")
            return
        unique_id = attached.get("file_unique_id") or file_id
        _publish(token, chat_id, message, pending, file_id, cfg, state, unique_id)
        return

    if command not in ("upload", "/upload"):
        return

    # Be forgiving: a plain "upload" works when there is exactly one waiting video.
    if not reply_media and not pending and len(state["pending"]) == 1:
        reply_id, pending = next(iter(state["pending"].items()))

    if not reply_media and not pending:
        if state["pending"]:
            _send(token, chat_id, "একাধিক ভিডিও অপেক্ষা করছে। যে ভিডিওটি চান তার reply হিসেবে upload লিখুন।")
        else:
            _send(
                token,
                chat_id,
                "কোনো ভিডিও আপলোডের জন্য অপেক্ষমাণ নেই। আগে একটি ভিডিও রিভিউ মেসেজ তৈরি করুন।",
            )
        return

    pending = pending or _meta_from_reply(reply)
    state["pending"][reply_id] = pending
    # Prefer the file attached to the review message itself; fall back to the saved file id.
    file_id = reply_media.get("file_id") or pending.get("video_file_id")
    if not file_id:
        _send(token, chat_id, "এই রিভিউ মেসেজের ভিডিও পাওয়া যাচ্ছে না। নতুন ভিডিও জেনারেট করুন।")
        return
    unique_id = reply_media.get("file_unique_id") or file_id

    # Refresh metadata from the local render directory when it exists (local runs).
    out_dir = pending.get("dir")
    if out_dir and (pathlib.Path(out_dir) / "meta.json").exists():
        try:
            fresh = read_json(pathlib.Path(out_dir) / "meta.json")
            pending.update({k: fresh[k] for k in ("title", "description", "tags", "topic") if k in fresh})
        except Exception:
            pass

    _publish(token, chat_id, message, pending, file_id, cfg, state, unique_id)


def poll(config_path=None, watch=False, minutes=0, until_reviewed=False, stop_at_slot=False):
    """minutes > 0: keep listening for that long (stops early once a video was uploaded or
    rejected). Used right after a video is made, because GitHub runs the 5-minute bot schedule
    late or not at all, so an 'upload' reply could otherwise wait for hours."""
    token = env("TELEGRAM_BOT_TOKEN")
    cfg = load_config(config_path)
    state = _state()
    deadline = time.time() + minutes * 60 if minutes > 0 else None
    watch = watch or deadline is not None
    start_marks = (len(state.get("uploaded", {})), len(state.get("pending", {})))
    log("Telegram bot started" + (f" (listening up to {minutes} min)" if deadline else
                                  " (watch mode)" if watch else " (single pass)"))
    if until_reviewed and not recent_pending(state):
        log("no review video is waiting for a reply")
        until_reviewed = "done"
    while True:
        wait = 50 if watch else 0
        if deadline is not None:
            left = deadline - time.time()
            if left <= 1:
                log("listening time over")
                break
            wait = int(min(50, max(1, left)))
        try:
            updates = _api(
                token,
                "getUpdates",
                data={
                    "offset": state["offset"] + 1,
                    "timeout": wait,
                    "allowed_updates": '["message"]',
                },
            )
        except WebhookActive as exc:
            log(f"polling not needed: {exc}")
            return
        except PollConflict as exc:
            if deadline is None:
                log(f"another bot run is already listening: {exc}")
                return
            time.sleep(10)
            continue
        except (requests.RequestException, ValueError) as exc:
            if deadline is None:
                raise
            log(f"Telegram not reachable, retrying: {str(exc)[:120]}")
            time.sleep(15)
            continue
        for update in updates:
            state["offset"] = max(state["offset"], update["update_id"])
            message = update.get("message")
            if not message:
                continue
            if message.get("date", 0) <= state.get("ignore_before", 0):
                log(f"skipping old Telegram update {update['update_id']} (already handled)")
                continue
            try:
                _handle_message(message, token, cfg, state)
            except (Exception, SystemExit) as exc:
                log(f"Telegram update failed: {exc}")
                chat_id = str((message.get("chat") or {}).get("id", ""))
                if chat_id:
                    _send(token, chat_id, f"কমান্ড প্রসেস ব্যর্থ: {str(exc)[:700]}")
            _save(state)
        _save(state)
        if updates:
            # Tell Telegram these updates are handled, so they are never delivered again even if
            # saving state/telegram.json back to the repository fails (prevents double uploads).
            try:
                _api(token, "getUpdates", data={"offset": state["offset"] + 1, "timeout": 0,
                                                "allowed_updates": '["message"]'})
            except Exception as exc:
                log(f"could not confirm Telegram updates: {exc}")
        if updates and deadline is not None:
            _commit_state()
        if not watch:
            break
        if until_reviewed == "done":
            break
        if stop_at_slot and _slot_due():
            log("video time has come, stop listening so the next video can start")
            break
        if until_reviewed and not recent_pending(state):
            log("every new review video is answered, stop listening")
            break
        if not until_reviewed and deadline is not None and updates and (
                len(state.get("uploaded", {})) > start_marks[0]
                or len(state.get("pending", {})) < start_marks[1]):
            log("review answered, stop listening")
            break
        if not updates:
            time.sleep(1)


def process_update(update, config_path=None):
    """Process one Telegram update delivered by the webhook workflow."""
    token = env("TELEGRAM_BOT_TOKEN")
    cfg = load_config(config_path)
    state = _state()
    update_id = update.get("update_id")
    if update_id is not None:
        state["offset"] = max(state["offset"], update_id)
    message = update.get("message")
    if message:
        _handle_message(message, token, cfg, state)
    _save(state)
