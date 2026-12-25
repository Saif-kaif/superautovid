"""Send rendered videos to Telegram and record messages awaiting approval.

`state/telegram.json` is the bridge between the render job and the bot-poll job:

    {
      "offset": 123456789,          # last processed Telegram update_id
      "pending": {"<message_id>": {title, description, tags, topic, video_file_id, dir}},
      "uploaded": {"<file_unique_id>": {"youtube": "...", "facebook": "..."}}
    }

Both jobs must persist this file (the GitHub workflows commit it back to the repo).
Without that shared file the bot cannot match an "upload" reply to the review video.
"""
import os
import time
import pathlib

import requests

from .util import ROOT, env, log, read_json, write_json

STATE = ROOT / "state" / "telegram.json"


def _state():
    state = read_json(STATE) if STATE.exists() else {}
    state.setdefault("offset", 0)
    state.setdefault("pending", {})
    state.setdefault("uploaded", {})
    # Older versions stored uploaded[<id>] as a plain YouTube URL string.
    for key, value in list(state["uploaded"].items()):
        if isinstance(value, str):
            state["uploaded"][key] = {"youtube": value}
    return state


def _save(state):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    write_json(STATE, state)


def _send(token, chat_id, text):
    response = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data={"chat_id": chat_id, "text": text[:4096]},
        timeout=60,
    )
    response.raise_for_status()
    return response.json().get("result", {})


def telegram_message(text):
    """Send a plain status or error update to the configured Telegram chat."""
    token, chat = env("TELEGRAM_BOT_TOKEN", False), env("TELEGRAM_CHAT_ID", False)
    if not token or not chat:
        log("Telegram not configured, skipping status notification")
        return None
    safe_text = str(text)
    for key, value in os.environ.items():
        if value and len(value) >= 8 and any(
            marker in key.upper() for marker in ("TOKEN", "SECRET", "API_KEY", "CLIENT_SECRET", "REFRESH")
        ):
            safe_text = safe_text.replace(value, "[redacted]")
    return _send(token, chat, safe_text)


def _post_video(token, chat, path, caption):
    with open(path, "rb") as video_file:
        r = requests.post(f"https://api.telegram.org/bot{token}/sendVideo",
                          data={"chat_id": chat, "caption": caption, "supports_streaming": "true"},
                          files={"video": (pathlib.Path(path).name, video_file, "video/mp4")},
                          timeout=(30, 300))
    r.raise_for_status()
    return r.json().get("result", {})


def _send_video_robust(token, chat, video, caption):
    """Upload the review video; retry on network trouble, then fall back to a lighter 720p copy
    (the 'upload' reply needs the file to be under Telegram's 20 MB bot download limit)."""
    import time
    from .util import run
    size_mb = video.stat().st_size / 1048576
    log(f"sending video to Telegram ({size_mb:.1f} MB)")
    candidates = [video]
    if size_mb > 15:
        candidates.append(None)                       # build a light copy only if needed
    last = None
    for cand in candidates:
        if cand is None:
            cand = video.with_name("final_tg.mp4")
            log("making a lighter 720p copy for Telegram")
            run(["ffmpeg", "-y", "-v", "error", "-i", video, "-vf", "scale=720:-2", "-c:v", "libx264",
                 "-preset", "veryfast", "-crf", "28", "-maxrate", "1500k", "-bufsize", "3000k",
                 "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", cand])
            log(f"light copy: {cand.stat().st_size / 1048576:.1f} MB")
        for attempt in range(3):
            try:
                return _post_video(token, chat, cand, caption)
            except (requests.exceptions.RequestException, OSError) as e:
                last = e
                log(f"Telegram video upload failed (try {attempt + 1}/3): {str(e)[:200]}")
                time.sleep(10 * (attempt + 1))
    raise RuntimeError(f"could not send the video to Telegram: {last}")


def telegram(out_dir, text_extra="", remaining=None):
    token, chat = env("TELEGRAM_BOT_TOKEN", False), env("TELEGRAM_CHAT_ID", False)
    if not token or not chat:
        log("Telegram not configured, skipping notification")
        return None
    out_dir = pathlib.Path(out_dir).resolve()
    meta = read_json(out_dir / "meta.json")
    caption = f"ভিডিও রিভিউ: {meta.get('title', '')}\n"
    if meta.get("voice"):
        caption += f"🎙 কণ্ঠ: {meta['voice']}\n"
    caption += f"\n{text_extra}\n"
    caption += "আপলোড করতে এই ভিডিও মেসেজের reply হিসেবে upload লিখুন।\n"
    caption += "বিকল্প হিসেবে reply করে নতুন ভিডিওও পাঠাতে পারেন।\n"
    caption += "অথবা /remaining লিখে বাকি স্ক্রিপ্ট দেখুন।"
    video = out_dir / "final.mp4"
    message = _send_video_robust(token, chat, video, caption[:1024])
    state = _state()
    state["pending"][str(message["message_id"])] = {
        "title": meta.get("title", ""),
        "description": meta.get("description", ""),
        "tags": meta.get("tags", []),
        "topic": meta.get("topic", ""),
        "dir": str(out_dir),
        "video_file_id": (message.get("video") or {}).get("file_id"),
        "sent_at": int(time.time()),
    }
    _save(state)
    count = remaining_scripts() if remaining is None else remaining
    _send(token, chat, f"বাকি স্ক্রিপ্ট: {count}")
    log("Telegram notified")
    return message["message_id"]


def remaining_scripts():
    from .cli import pending_script_count
    return pending_script_count()
