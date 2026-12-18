"""Send the same Bengali sentence in several female voices to Telegram, so the owner can pick by ear.
Run:  python -m superautovid.voice_samples
Each Gemini sample uses one Gemini TTS request (free tier: about 10 a day)."""
import copy
import os
import pathlib
import tempfile

import requests

from . import tts
from .util import env, load_config, log

TEXT = ("আচ্ছা, তুমি কি জানো, এক চামচ মধু বানাতে মৌমাছিদের কত ফুলে যেতে হয়? "
        "শুনলে সত্যিই অবাক হবে! চলো, আজ সেই মজার গল্পটা একসাথে শুনি।")

CANDIDATES = [
    ("Gemini · Sulafat (warm)", "gemini", {"voice": {"gemini_voice_name": "Sulafat"}}),
    ("Gemini · Despina (smooth)", "gemini", {"voice": {"gemini_voice_name": "Despina"}}),
    ("Gemini · Callirrhoe (easy-going)", "gemini", {"voice": {"gemini_voice_name": "Callirrhoe"}}),
    ("Gemini · Leda (youthful)", "gemini", {"voice": {"gemini_voice_name": "Leda"}}),
    ("Sarvam · Ishita", "sarvam", {"tts": {"sarvam_speakers": ["ishita"]}}),
    ("Sarvam · Shreya", "sarvam", {"tts": {"sarvam_speakers": ["shreya"]}}),
    ("Edge · Nabanita (Bangladesh)", "edge", {"tts": {"edge_voice": "bn-BD-NabanitaNeural"}}),
    ("Edge · Tanishaa (India)", "edge", {"tts": {"edge_voice": "bn-IN-TanishaaNeural"}}),
]


def _send_audio(token, chat, path, title):
    with open(path, "rb") as f:
        r = requests.post(f"https://api.telegram.org/bot{token}/sendAudio",
                          data={"chat_id": chat, "title": title, "caption": f"🎙 {title}"},
                          files={"audio": (pathlib.Path(path).name, f, "audio/mpeg")}, timeout=(30, 120))
    r.raise_for_status()


def main():
    cfg = load_config()
    token, chat = env("TELEGRAM_BOT_TOKEN"), env("TELEGRAM_CHAT_ID")
    tmp = pathlib.Path(tempfile.mkdtemp())
    requests.post(f"https://api.telegram.org/bot{token}/sendMessage", timeout=30, data={
        "chat_id": chat, "text": "🎧 কণ্ঠের নমুনা আসছে। শুনে যেটা সবচেয়ে স্বাভাবিক লাগে, তার নাম জানান।"})
    only = os.environ.get("ONLY", "").strip().lower()
    cands = [c for c in CANDIDATES if not only or c[1] == only]
    for i, (title, provider, override) in enumerate(cands):
        c = copy.deepcopy(cfg)
        for section, values in override.items():
            c.setdefault(section, {}).update(values)
        out = tmp / f"sample{i}.mp3"
        try:
            tts._IMPLEMENTATIONS[provider](TEXT, str(out), c)
            _send_audio(token, chat, out, title)
            log(f"sent {title}")
        except (Exception, SystemExit) as e:
            log(f"{title} failed: {e}")
            requests.post(f"https://api.telegram.org/bot{token}/sendMessage", timeout=30, data={
                "chat_id": chat, "text": f"⚠️ {title}: তৈরি করা যায়নি ({str(e)[:200]})"})


if __name__ == "__main__":
    main()
