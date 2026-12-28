"""Text-to-speech providers with word timings where the provider supports them."""
import asyncio
import base64
import io
import pathlib
import re
import subprocess
import time
import wave

import requests

from .util import env, load_config, log, media_duration, run


class GeminiVoiceUnavailable(RuntimeError):
    """Gemini voice could not be made (usually the free daily quota is used up)."""


class SplitFailed(RuntimeError):
    """Gemini answered, but its audio could not be matched to the scenes (bad pauses or cut short)."""


USED = []   # voice providers used in this run (shown in the Telegram review)


def _silent(text, out, cfg):
    seconds = max(1.5, len(text.split()) * 0.42)
    run(["ffmpeg", "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
         "-t", f"{seconds:.2f}", "-c:a", "libmp3lame", "-q:a", "6", out])
    return out, media_duration(out), None


def _edge(text, out, cfg):
    import edge_tts

    words = []

    async def generate():
        voice = cfg["tts"].get("edge_voice", "bn-BD-NabanitaNeural")
        communicate = edge_tts.Communicate(
            text, voice, rate=cfg["tts"].get("edge_rate", "+0%"), boundary="WordBoundary"
        )
        with open(out, "wb") as audio_file:
            async for chunk in communicate.stream():
                if chunk["type"] == "audio":
                    audio_file.write(chunk["data"])
                elif chunk["type"] == "WordBoundary":
                    start = chunk["offset"] / 1e7
                    words.append((chunk["text"], start, start + chunk["duration"] / 1e7))

    asyncio.run(generate())
    return out, media_duration(out), words or None


# ElevenLabs only accepts `language_code` on its Turbo/Flash/v3/v4 models. Sending it
# to eleven_multilingual_v2 is rejected, which is why the voice silently fell back to
# Gemini before. Keep the payload model-aware.
def _eleven_language_supported(model_id):
    # v3/v4 and Turbo/Flash support `language_code`; multilingual_v2 does not, and it
    # does not support Bengali at all. v3/v4 are the correct models for Bangla.
    return any(model_id.startswith(prefix) for prefix in
               ("eleven_turbo", "eleven_flash", "eleven_v3", "eleven_v4"))


def _eleven(text, out, cfg):
    tts = cfg["tts"]
    voice_id = str(tts.get("elevenlabs_voice_id") or "").strip()
    fallback_voice = str(tts.get("elevenlabs_fallback_voice_id") or "").strip()
    if not voice_id and not fallback_voice:
        raise RuntimeError("tts.elevenlabs_voice_id is not configured")
    api_key = env("ELEVENLABS_API_KEY", False)
    if not api_key:
        raise RuntimeError("ELEVENLABS_API_KEY is not set")
    model_id = tts.get("elevenlabs_model", "eleven_v4")
    payload = {
        "text": text,
        "model_id": model_id,
        "voice_settings": {
            "stability": float(tts.get("elevenlabs_stability", 0.45)),
            "similarity_boost": float(tts.get("elevenlabs_similarity_boost", 0.8)),
            "style": float(tts.get("elevenlabs_style", 0.15)),
            "use_speaker_boost": True,
        },
    }
    if _eleven_language_supported(model_id):
        payload["language_code"] = "bn"

    # Free-tier keys cannot use Voice Library voices through the API. If the preferred
    # voice is rejected, try the configured premade voice before falling back to Gemini.
    voices = [v for i, v in enumerate([voice_id, fallback_voice])
              if v and v not in [voice_id, fallback_voice][:i]]
    last_error = ""
    for vid in voices:
        response = requests.post(
            f"https://api.elevenlabs.io/v1/text-to-speech/{vid}/with-timestamps",
            params={"output_format": tts.get("elevenlabs_output_format", "mp3_44100_128")},
            headers={"xi-api-key": api_key, "Accept": "application/json",
                     "Content-Type": "application/json"},
            json=payload,
            timeout=300,
        )
        if response.status_code < 400:
            voice_id = vid
            break
        last_error = f"ElevenLabs error {response.status_code}: {response.text[:500]}"
        log(f"TTS: ElevenLabs voice {vid} rejected -> {last_error[:200]}")
    else:
        raise RuntimeError(last_error or "ElevenLabs returned no usable voice")
    data = response.json()
    audio_base64 = data.get("audio_base64")
    if not audio_base64:
        raise RuntimeError(f"ElevenLabs returned no audio: {str(data)[:400]}")
    pathlib.Path(out).write_bytes(base64.b64decode(audio_base64))
    alignment = data.get("alignment") or {}
    words, current, start, end = [], "", None, None
    for char, char_start, char_end in zip(
        alignment.get("characters", []),
        alignment.get("character_start_times_seconds", []),
        alignment.get("character_end_times_seconds", []),
    ):
        if char.isspace():
            if current:
                words.append((current, start, end))
            current, start = "", None
            continue
        if start is None:
            start = char_start
        current, end = current + char, char_end
    if current:
        words.append((current, start, end))
    return out, media_duration(out), words or None


def _gemini_wav(text, wav, cfg, style_extra=""):
    """One Gemini TTS call -> 16-bit mono WAV. Free tier is about 10 calls a day, so callers keep calls few."""
    voice = cfg.get("voice", {})
    model = voice.get("gemini_voice_model", "gemini-2.5-flash-preview-tts")
    api_key = env("GEMINI_API_KEY")
    style = voice.get("gemini_voice_style",
                      "Speak naturally in Bangladeshi Bengali with a warm, conversational tone.") + style_extra

    def body(with_lang=True):
        # Gemini TTS models do not accept a system/developer instruction, so the speaking style is
        # given as a short spoken-style direction at the top of the text itself.
        # Only the Bengali narration is sent. Any instruction text (English or not) risks being read
        # aloud by the TTS model, which happened once ("You are a friendly..." at the video start).
        prompt = text
        b = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {
                    "voiceName": voice.get("gemini_voice_name", "Sulafat")}}},
            },
        }
        if with_lang:
            b["generationConfig"]["speechConfig"]["languageCode"] = voice.get("gemini_language", "bn-BD")
        return b

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    response = requests.post(url, params={"key": api_key}, json=body(True), timeout=600)
    if response.status_code == 400:
        log("Gemini TTS: retrying without languageCode -> " + response.text[:150].replace("\n", " "))
        response = requests.post(url, params={"key": api_key}, json=body(False), timeout=600)
    if response.status_code >= 400:
        raise RuntimeError(f"Gemini TTS error {response.status_code}: {response.text[:400]}")
    parts = response.json().get("candidates", [{}])[0].get("content", {}).get("parts", [])
    inline = next((p.get("inlineData") for p in parts if p.get("inlineData")), None)
    if not inline or not inline.get("data"):
        raise RuntimeError("Gemini TTS returned no audio data")
    pcm = base64.b64decode(inline["data"])
    mime = inline.get("mimeType", "audio/L16;rate=24000")
    rate = int(mime.split("rate=", 1)[1].split(";", 1)[0]) if "rate=" in mime else 24000
    with wave.open(str(wav), "wb") as audio_file:
        audio_file.setnchannels(1)
        audio_file.setsampwidth(2)
        audio_file.setframerate(rate)
        audio_file.writeframes(pcm)
    return wav


def _gemini(text, out, cfg):
    wav = pathlib.Path(out).with_suffix(".wav")
    _gemini_wav(text, wav, cfg)
    run(["ffmpeg", "-y", "-v", "error", "-i", wav, "-codec:a", "libmp3lame", "-q:a", "3", out])
    wav.unlink(missing_ok=True)
    return out, media_duration(out), None


# ---------------------------------------------------------------- whole narration in ONE Gemini call
def _silences(path, noise_db=-35, min_len=0.22):
    r = run(["ffmpeg", "-v", "info", "-i", path, "-af",
             f"silencedetect=noise={noise_db}dB:d={min_len}", "-f", "null", "-"])
    starts = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", r.stderr)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", r.stderr)]
    return list(zip(starts, ends))


def _plan_cuts(silences, total, weights):
    """Choose len(weights)-1 cut points among the pauses so that every scene's audio length matches its
    text length as well as possible (global dynamic programming), preferring longer pauses.
    Raises if no sensible split exists, so the caller can fall back to per-scene voices."""
    import math
    k = len(weights) - 1
    if k == 0:
        return []
    cands = [((a + b) / 2, b - a) for a, b in silences if a > 0.3 and b < total - 0.3]
    if len(cands) < k:
        raise RuntimeError(f"only {len(cands)} pauses found for {k} scene breaks")
    tot_w = float(sum(weights))
    exp = [total * w / tot_w for w in weights]
    n = len(cands)
    INF = float("inf")

    def seg_cost(seg, e):
        if seg < 0.5:
            return INF
        return math.log(seg / e) ** 2

    BONUS = 6                                         # reward per second of pause used as a cut
    # dp[j][c]: best cost with scene j ending at candidate c (scenes 0..j placed)
    dp = [[INF] * n for _ in range(k)]
    back = [[-1] * n for _ in range(k)]
    for c in range(n):
        dp[0][c] = seg_cost(cands[c][0], exp[0]) - BONUS * cands[c][1]
    for j in range(1, k):
        for c in range(j, n):
            best, arg = INF, -1
            for p in range(j - 1, c):
                if dp[j - 1][p] == INF:
                    continue
                v = dp[j - 1][p] + seg_cost(cands[c][0] - cands[p][0], exp[j])
                if v < best:
                    best, arg = v, p
            if arg >= 0:
                dp[j][c] = best - BONUS * cands[c][1]
                back[j][c] = arg
    best, last = INF, -1
    for c in range(n):
        if dp[k - 1][c] < INF:
            v = dp[k - 1][c] + seg_cost(total - cands[c][0], exp[k])
            if v < best:
                best, last = v, c
    if last < 0:
        raise RuntimeError("could not place every scene break")
    idx = [last]
    for j in range(k - 1, 0, -1):
        idx.append(back[j][idx[-1]])
    chosen = list(reversed(idx))
    cuts = [cands[i][0] for i in chosen]
    # confidence check: real scene breaks should be among the longest pauses; if many short pauses had
    # to be used, the split is a guess, so refuse it (the caller then uses per-scene voices instead)
    unchosen = [cands[i][1] for i in range(n) if i not in set(chosen)]
    shortest_cut = min(cands[i][1] for i in chosen)
    if unchosen and shortest_cut < 1.03 * max(unchosen):
        raise RuntimeError(f"scene pauses are not clearly longer than other pauses "
                           f"({shortest_cut:.2f}s vs {max(unchosen):.2f}s); split not reliable")
    bounds = [0.0] + cuts + [total]
    for i, e in enumerate(exp):
        seg = bounds[i + 1] - bounds[i]
        if seg < 0.6 or not (0.4 * e <= seg <= (1.9 if i == 0 else 2.4) * e):
            raise RuntimeError(f"scene {i + 1} split looks wrong ({seg:.1f}s, expected about {e:.1f}s)")
    return cuts


_BN_CHARS = re.compile(r"[\u0980-\u09FFA-Za-z0-9]")


def _nchars(text):
    return len(_BN_CHARS.findall(text or ""))


def _groq_words(wav):
    """Word timings of the narration from Groq's free Whisper (speech -> text with timestamps).
    Returns [(start, end, n_letters)]. Needs GROQ_API_KEY."""
    key = env("GROQ_API_KEY")
    mp3 = pathlib.Path(wav).with_suffix(".asr.mp3")
    run(["ffmpeg", "-y", "-v", "error", "-i", wav, "-ac", "1", "-ar", "16000", "-b:a", "48k", mp3])
    with open(mp3, "rb") as f:
        r = requests.post("https://api.groq.com/openai/v1/audio/transcriptions",
                          headers={"Authorization": "Bearer " + key},
                          data=[("model", "whisper-large-v3"), ("language", "bn"),
                                ("response_format", "verbose_json"),
                                ("timestamp_granularities[]", "word"),
                                ("timestamp_granularities[]", "segment")],
                          files={"file": ("narration.mp3", f, "audio/mpeg")}, timeout=(30, 300))
    mp3.unlink(missing_ok=True)
    if r.status_code >= 400:
        raise RuntimeError(f"Groq Whisper error {r.status_code}: {r.text[:200]}")
    j = r.json()
    words = [(float(w["start"]), float(w["end"]), w.get("word", ""))
             for w in (j.get("words") or []) if _nchars(w.get("word", ""))]
    if len(words) < 5:                       # no word timings: spread each segment's letters over its time
        for seg in j.get("segments") or []:
            parts = [x for x in str(seg.get("text", "")).split() if _nchars(x)]
            a, b = float(seg["start"]), float(seg["end"])
            tot = sum(_nchars(x) for x in parts) or 1
            t = a
            for x in parts:
                d = (b - a) * _nchars(x) / tot
                words.append((t, t + d, x))
                t += d
    if len(words) < 5:
        raise RuntimeError("Whisper returned no usable timings")
    return words


def _asr_cuts(words, silences, total, texts):
    """Scene boundaries from what was actually spoken: the Whisper transcript is aligned letter by letter
    to the script (spelling may differ a little), the end of each scene's last letter gives the time,
    and the cut is snapped to the nearest pause."""
    import difflib
    r_chars, r_times = [], []
    for a, b, w in words:
        letters = _BN_CHARS.findall(w)
        for i, ch in enumerate(letters):
            r_chars.append(ch)
            r_times.append((a + (b - a) * i / len(letters), a + (b - a) * (i + 1) / len(letters)))
    s_chars, ends = [], []
    for t in texts:
        s_chars += _BN_CHARS.findall(t)
        ends.append(len(s_chars))              # script index just after each scene
    if len(r_chars) < 0.5 * len(s_chars):
        raise RuntimeError("transcript much shorter than the script")
    sm = difflib.SequenceMatcher(None, s_chars, r_chars, autojunk=False)
    pairs = [(blk.a + k, blk.b + k) for blk in sm.get_matching_blocks() for k in range(blk.size)]
    if len(pairs) < 0.4 * len(s_chars):
        raise RuntimeError(f"transcript matches the script poorly ({len(pairs)}/{len(s_chars)} letters)")
    import bisect
    s_idx = [p[0] for p in pairs]

    def time_after(si):
        """time when script letter si-1 has been spoken (end of that letter)."""
        k = bisect.bisect_left(s_idx, si) - 1        # last matched letter before the boundary
        k2 = k + 1                                   # first matched letter after it
        t_end = r_times[pairs[k][1]][1] if k >= 0 else 0.0
        t_next = r_times[pairs[k2][1]][0] if k2 < len(pairs) else total
        left = (si - 1 - pairs[k][0]) if k >= 0 else si
        right = (pairs[k2][0] - si) if k2 < len(pairs) else 0
        if left > 6 or right > 6:                    # boundary inside an unmatched stretch: interpolate
            s0 = pairs[k][0] if k >= 0 else 0
            s1 = pairs[k2][0] if k2 < len(pairs) else len(s_chars)
            return t_end + (t_next - t_end) * (si - s0) / max(s1 - s0, 1), False
        return (t_end + t_next) / 2, left <= 2 and right <= 2

    pauses = [((a + b) / 2, b - a) for a, b in silences]
    est = []
    for e in ends[:-1]:
        t, sure = time_after(e)
        if sure:            # both neighbouring letters matched: the nearest pause is the scene break
            near = [(m, d) for m, d in pauses if abs(m - t) <= 0.35]
            pick = min(near, key=lambda x: abs(x[0] - t)) if near else None
        else:               # less certain: prefer a clear (long) pause close by
            near = [(m, d) for m, d in pauses if abs(m - t) <= 0.7]
            pick = max(near, key=lambda x: x[1] - 0.25 * abs(x[0] - t)) if near else None
        est.append([pick[0] if pick else t, sure])
    # Repair: a break that is out of order (usually around a very short scene) is re-estimated from the
    # neighbouring good breaks by letter share, instead of throwing the whole split away.
    MIN = 0.35
    good = [True] * len(est)
    for i in range(len(est)):
        lo = est[i - 1][0] if i else 0.0
        hi = est[i + 1][0] if i + 1 < len(est) else total
        if not (lo + MIN < est[i][0] < hi - MIN):
            good[i] = False
    if sum(good) < 0.6 * len(est):
        raise RuntimeError("too many uncertain scene breaks")
    anchors = [(0, 0.0)] + [(ends[i], est[i][0]) for i in range(len(est)) if good[i]] + [(ends[-1], total)]
    for i in range(len(est)):
        if good[i]:
            continue
        a = max((x for x in anchors if x[0] < ends[i]), key=lambda x: x[0])
        b = min((x for x in anchors if x[0] > ends[i]), key=lambda x: x[0])
        t = a[1] + (b[1] - a[1]) * (ends[i] - a[0]) / max(b[0] - a[0], 1)
        near = [(m, d) for m, d in pauses if abs(m - t) <= 0.4]
        est[i][0] = min(near, key=lambda x: abs(x[0] - t))[0] if near else t
        log(f"TTS: scene break {i + 1} re-estimated from its neighbours")
    cuts = [e[0] for e in est]
    for i in range(1, len(cuts)):
        if cuts[i] <= cuts[i - 1] + 0.25:
            raise RuntimeError("scene break order broken")
    weights = [max(_nchars(t), 1) for t in texts]
    tot = float(sum(weights))
    bounds = [0.0] + cuts + [total]
    for i, n in enumerate(weights):
        seg, e = bounds[i + 1] - bounds[i], total * n / tot
        # the cuts come from what was actually spoken, so only gross errors are rejected here
        if seg < 0.3 or not (0.2 * e <= seg <= 3.5 * e):
            raise RuntimeError(f"scene {i + 1} split looks wrong ({seg:.1f}s, expected about {e:.1f}s)")
    return cuts


def _tail_burst_start(wav, end, look=0.35):
    """Gemini often ends its audio with a ~0.15 s crackle about 2-3x louder than the voice, right on or
    after the last word. If the final `look` seconds before `end` contain such a burst, return the time
    it starts (so it can be cut away), else None. Measured on real videos: voice ~0.37, burst ~0.97."""
    import numpy as np
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(wav), "-f", "s16le", "-ac", "1", "-ar", "16000", "-"],
                         capture_output=True).stdout
    x = np.frombuffer(raw, np.int16).astype(np.float32) / 32768
    sr, win = 16000, 800                                   # 50 ms windows (same as the audio check)
    n = min(int(end * sr), len(x))
    if n < 3 * sr:
        return None
    peaks = np.array([np.abs(x[i:i + win]).max() for i in range(0, n - win + 1, win)])
    speech = peaks[peaks > 0.05]
    if len(speech) < 30:
        return None
    typical = float(np.median(speech))
    limit = max(2.2 * typical, 0.65)             # real voice peaks stay below ~1.7x typical
    start = max(0, len(peaks) - int(look * sr / win))
    for k in range(start, len(peaks)):
        if peaks[k] > limit:
            j = k
            while j > start and peaks[j - 1] > 1.4 * typical:
                j -= 1
            t = j * win / sr
            log(f"TTS: loud noise at the end ({peaks[k]:.2f} vs typical voice {typical:.2f}) from {t:.2f}s, cutting it")
            return t
    return None


def _squeeze_pauses(wav_in, wav_out, max_gap=0.45, keep=0.30, thresh_db=-40):
    """Gemini sometimes stops for 1-2 s in the middle of a sentence. Shorten every silent stretch
    longer than `max_gap` seconds to `keep` seconds (with short crossfades, so no clicks).
    Returns the number of seconds removed."""
    import numpy as np, wave
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(wav_in), "-f", "s16le", "-ac", "1",
                          "-ar", "24000", "-"], capture_output=True).stdout
    x = np.frombuffer(raw, np.int16).astype(np.float32) / 32768
    sr, win = 24000, 480                                   # 20 ms windows
    n = len(x) // win
    if n < 10:
        pathlib.Path(wav_out).write_bytes(pathlib.Path(wav_in).read_bytes()); return 0.0
    rms = np.sqrt(np.mean(x[:n * win].reshape(n, win) ** 2, axis=1) + 1e-12)
    quiet = 20 * np.log10(rms) < thresh_db
    pieces, last, removed = [], 0, 0.0
    fade = int(0.015 * sr)
    k = 0
    while k < n:
        if quiet[k]:
            j = k
            while j < n and quiet[j]:
                j += 1
            if (j - k) * win / sr > max_gap and k > 0 and j < n:   # only pauses inside the speech
                half = int(keep * sr / 2)
                a_end = k * win + half                  # keep the start of the pause...
                b_start = j * win - half                # ...and its end
                pieces.append(x[last:a_end].copy())
                last = b_start
                removed += (b_start - a_end) / sr
            k = j
        else:
            k += 1
    pieces.append(x[last:].copy())
    for i in range(1, len(pieces)):                     # crossfade every join
        a, b = pieces[i - 1], pieces[i]
        f = min(fade, len(a), len(b))
        if f > 1:
            r = np.linspace(0, 1, f, dtype=np.float32)
            b[:f] = a[-f:] * (1 - r) + b[:f] * r
            pieces[i - 1] = a[:-f]
    y = np.concatenate(pieces)
    with wave.open(str(wav_out), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
        w.writeframes((np.clip(y, -1, 1) * 32767).astype(np.int16).tobytes())
    return removed


def synthesize_batch(texts, outs, cfg, depth=0):
    """All scene narrations in one Gemini TTS request (saves the tiny free daily quota). If that audio
    cannot be split into scenes, the narration is read again in two halves (then quarters): shorter
    texts are read completely and are easier to split. Quota/API errors are raised straight away."""
    try:
        return _synthesize_once(texts, outs, cfg, depth)
    except SplitFailed as e:
        if depth >= 2 or len(texts) < 4:
            raise
        mid = len(texts) // 2
        log(f"TTS: {e}; reading these {len(texts)} scenes again in two parts")
        return (synthesize_batch(texts[:mid], outs[:mid], cfg, depth + 1)
                + synthesize_batch(texts[mid:], outs[mid:], cfg, depth + 1))


def _synthesize_once(texts, outs, cfg, depth=0):
    """One Gemini reading of `texts`, cut at the pauses between scenes. Returns [(path, duration, None)]."""
    work = pathlib.Path(outs[0]).parent
    wav = work / "narration_full.wav"
    def _end(t):
        t = t.strip()
        return t if t.endswith(("…", "...")) else t.rstrip("।.!?,") + ("।…" if not t.endswith(("?", "!")) else t[-1] + "…")
    parts = [_end(t) for t in texts[:-1]] + [texts[-1].strip().rstrip("…").rstrip(".") or texts[-1].strip()]
    script = "\n\n".join(parts)
    _gemini_wav(script, wav, cfg)          # paragraph breaks alone give the pauses used for splitting
    script_chars = sum(_nchars(t) for t in texts)
    words = None
    try:
        words = _groq_words(wav)
    except (Exception, SystemExit) as e:
        log(f"Whisper transcription failed: {str(e)[:160]}")
    # Gemini sometimes stops reading part-way (the audio ends early). Then the video cannot be made
    # from it, so ask Gemini once more and keep whichever reading is complete.
    if words is not None:
        heard = sum(_nchars(w[2]) for w in words)
        if heard < 0.75 * script_chars and depth == 0:
            log(f"TTS: Gemini stopped early (read about {100 * heard // max(script_chars, 1)}% of the script), asking again")
            retry = work / "narration_retry.wav"
            try:
                _gemini_wav(script, retry, cfg)
                words2 = _groq_words(retry)
                heard2 = sum(_nchars(w[2]) for w in words2)
                log(f"TTS: second reading covers about {100 * heard2 // max(script_chars, 1)}%")
                if heard2 > heard:
                    retry.replace(wav)
                    words, heard = words2, heard2
            except (Exception, SystemExit) as e:
                log(f"TTS: second Gemini reading failed: {str(e)[:160]}")
        if heard < 0.70 * script_chars and depth < 2 and len(texts) >= 4:
            raise SplitFailed(f"Gemini read only about {100 * heard // max(script_chars, 1)}% of the text")
    total = media_duration(wav)
    weights = [max(len(t.strip()), 1) for t in texts]
    cuts = None
    speech_end = None
    try:                                   # 1st choice: real word timings from Whisper
        if words is None:
            raise RuntimeError("no Whisper words")
        speech_end = max(w[1] for w in words)
        cuts = _asr_cuts(words, _silences(wav, -35, 0.08), total, texts)
        log("TTS batch split: using Whisper word timings")
    except (Exception, SystemExit) as e:
        log(f"TTS batch split with Whisper failed: {str(e)[:160]}")
    for noise, ml in (() if cuts else ((-35, 0.12), (-30, 0.10), (-40, 0.12), (-28, 0.08))):
        try:
            cuts = _plan_cuts(_silences(wav, noise, ml), total, weights)
            break
        except RuntimeError as e:
            log(f"TTS batch split ({noise}dB, {ml}s): {e}")
    if cuts is None:
        raise SplitFailed("could not split the Gemini narration into scenes")
    # Gemini sometimes leaves a short glitch/crackle after the last word ("something disconnected" sound
    # at the end of the video). End the last scene just after the last spoken word instead of at the
    # end of the file.
    end = total
    if speech_end and cuts and speech_end > cuts[-1] + 0.5:
        end = min(total, speech_end + 0.30)
        if end < total - 0.05:
            log(f"TTS: dropping {total - end:.2f}s after the last spoken word")
    try:
        burst = _tail_burst_start(wav, end)
        if burst and (not cuts or burst > cuts[-1] + 0.8):
            end = burst
    except Exception as exc:
        log(f"TTS: end-noise check skipped: {exc}")
    bounds = [0.0] + cuts + [end]
    results = []
    for i, out in enumerate(outs):
        a, b = bounds[i], bounds[i + 1]
        cut = pathlib.Path(out).with_suffix(".cut.wav")
        tight = pathlib.Path(out).with_suffix(".tight.wav")
        run(["ffmpeg", "-y", "-v", "error", "-ss", f"{a:.3f}", "-to", f"{b:.3f}", "-i", wav,
             "-af", "silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.05,"
                    "areverse,silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.12,"
                    "areverse", cut])
        try:
            gone = _squeeze_pauses(cut, tight)
            if gone > 0.05:
                log(f"TTS: scene {i + 1}: shortened long pauses by {gone:.2f}s")
        except Exception as exc:
            log(f"TTS: pause shortening skipped: {exc}")
            tight = cut
        run(["ffmpeg", "-y", "-v", "error", "-i", tight,
             "-af", "afade=t=in:d=0.04,areverse,afade=t=in:d=0.012,areverse",   # soft edges: no clicks
             "-codec:a", "libmp3lame", "-q:a", "3", out])
        for tmp in (cut, pathlib.Path(out).with_suffix(".tight.wav")):
            tmp.unlink(missing_ok=True)
        if i == len(outs) - 1:                     # gentle ending: no hard stop on the last word
            soft = pathlib.Path(out).with_suffix(".soft.mp3")
            d = media_duration(out)
            run(["ffmpeg", "-y", "-v", "error", "-i", out, "-af",
                 f"afade=t=out:st={max(d - 0.18, 0):.3f}:d=0.18,apad=pad_dur=0.25",
                 "-codec:a", "libmp3lame", "-q:a", "3", soft])
            soft.replace(out)
        results.append((str(out), media_duration(out), None))
    USED.append("gemini")
    log(f"TTS: Gemini narration split into {len(outs)} scenes ({total:.1f}s)")
    return results


# ---------------------------------------------------------------- Sarvam (natural Indian-language voices)
def _sarvam(text, out, cfg):
    """Sarvam AI Bulbul (free starting credits). Needs SARVAM_API_KEY."""
    key = env("SARVAM_API_KEY")
    t = cfg["tts"]
    speakers = t.get("sarvam_speakers") or ["ishita", "shreya"]
    lang_key = "language_code"
    last = ""
    for speaker in speakers:
        for attempt in range(3):
            payload = {"text": text[:2500], lang_key: t.get("sarvam_language", "bn-IN"), "speaker": speaker,
                       "model": t.get("sarvam_model", "bulbul:v3"), "pace": float(t.get("sarvam_pace", 1.0)),
                       "speech_sample_rate": 24000}
            r = requests.post("https://api.sarvam.ai/text-to-speech", json=payload, timeout=180,
                              headers={"api-subscription-key": key, "Content-Type": "application/json"})
            if r.status_code in (400, 422) and "language_code" in r.text and attempt == 0:
                lang_key = "target_language_code" if lang_key == "language_code" else "language_code"
                continue
            if r.status_code == 429 and attempt < 2:
                time.sleep(10 * (attempt + 1))
                continue
            break
        if r.status_code < 400:
            break
        last = f"Sarvam error {r.status_code}: {r.text[:300]}"
        if r.status_code in (401, 402, 403):              # bad key / no credits: other speakers won't help
            raise RuntimeError(last)
        log(f"TTS: Sarvam speaker {speaker} failed -> {last[:150]}")
    else:
        raise RuntimeError(last or "Sarvam failed")
    audios = r.json().get("audios") or []
    if not audios:
        raise RuntimeError("Sarvam returned no audio")
    wav = pathlib.Path(out).with_suffix(".wav")
    params, frames = None, []
    for chunk in audios:
        with wave.open(io.BytesIO(base64.b64decode(chunk)), "rb") as w:
            params = params or w.getparams()
            frames.append(w.readframes(w.getnframes()))
    with wave.open(str(wav), "wb") as w:
        w.setparams(params)
        w.writeframes(b"".join(frames))
    run(["ffmpeg", "-y", "-v", "error", "-i", wav, "-codec:a", "libmp3lame", "-q:a", "3", out])
    wav.unlink(missing_ok=True)
    return out, media_duration(out), None


def _gtts(text, out, cfg):
    from gtts import gTTS

    raw = str(out) + ".raw.mp3"
    gTTS(text=text, lang=cfg["tts"].get("gtts_lang", "bn")).save(raw)
    run(["ffmpeg", "-y", "-v", "error", "-i", raw, "-filter:a", "atempo=1.08", out])
    pathlib.Path(raw).unlink(missing_ok=True)
    return out, media_duration(out), None


_IMPLEMENTATIONS = {
    "silent": _silent,
    "edge": _edge,
    "elevenlabs": _eleven,
    "gemini": _gemini,
    "sarvam": _sarvam,
    "gtts": _gtts,
}


def synthesize(text, out, cfg, skip=()):
    providers = cfg["tts"]["provider"]
    providers = [providers] if isinstance(providers, str) else list(providers)
    providers = [p for p in providers if p not in skip]
    errors = []
    for name in providers:
        if name not in _IMPLEMENTATIONS:
            raise SystemExit(f"unknown tts.provider {name}")
        try:
            log(f"TTS: trying {name}")
            res = _IMPLEMENTATIONS[name](text, str(out), cfg)
            USED.append(name)
            return res
        except (Exception, SystemExit) as exc:
            log(f"TTS: {name} failed -> {str(exc)[:300]}")
            errors.append(f"{name}: {exc}")
    if cfg.get("voice", {}).get("fallback_to_gemini", False) and "gemini" not in providers and "gemini" not in skip:
        try:
            log("TTS: trying gemini fallback")
            return _gemini(text, str(out), cfg)
        except (Exception, SystemExit) as exc:
            log(f"TTS: gemini fallback failed -> {str(exc)[:300]}")
            errors.append(f"gemini: {exc}")
    raise RuntimeError("all TTS providers failed:\n" + "\n".join(errors[-4:]))


def voice_check(cfg=None, test=False):
    """Print why ElevenLabs does/does not work: key, plan, model, voice, quota."""
    cfg = cfg or load_config()
    tts = cfg.get("tts", {})
    ok = True
    api_key = env("ELEVENLABS_API_KEY", False)
    voice_id = str(tts.get("elevenlabs_voice_id") or "").strip()
    fallback_id = str(tts.get("elevenlabs_fallback_voice_id") or "").strip()
    model_id = tts.get("elevenlabs_model", "eleven_v4")
    print(f"ElevenLabs model : {model_id}")
    print(f"Configured voice : {voice_id or '(missing in config.yaml)'}")
    print(f"Fallback voice   : {fallback_id or '(none)'}")
    if not api_key:
        print("API key          : MISSING (set ELEVENLABS_API_KEY)")
        return False
    print("API key          : present")
    headers = {"xi-api-key": api_key}
    try:
        user = requests.get("https://api.elevenlabs.io/v1/user", headers=headers, timeout=60)
        if user.status_code >= 400:
            print(f"Account check    : FAILED {user.status_code} {user.text[:300]}")
            return False
        info = user.json()
        sub = info.get("subscription") or {}
        print(f"Plan             : {sub.get('tier', 'unknown')}")
        print(f"Characters       : {sub.get('character_count', '?')}/{sub.get('character_limit', '?')}")
    except Exception as exc:
        print(f"Account check    : FAILED {exc}")
        return False

    try:
        models = requests.get("https://api.elevenlabs.io/v1/models", headers=headers, timeout=60)
        models.raise_for_status()
        model_ids = {m.get("model_id") for m in models.json()}
        if model_id in model_ids:
            print("Model check      : OK")
        else:
            ok = False
            print("Model check      : NOT AVAILABLE to this key")
            print(f"                   Available: {', '.join(sorted(m for m in model_ids if m))[:400]}")
    except Exception as exc:
        print(f"Model check      : FAILED {exc}")

    if "multilingual_v2" in model_id:
        ok = False
        print("Language check   : eleven_multilingual_v2 does NOT support Bengali.")
        print("                   Set tts.elevenlabs_model to eleven_v4 (or eleven_v3).")

    try:
        voices = requests.get("https://api.elevenlabs.io/v1/voices", headers=headers, timeout=60)
        voices.raise_for_status()
        ids = {v.get("voice_id") for v in voices.json().get("voices", [])}
        available = []
        for label, vid in (("primary", voice_id), ("fallback", fallback_id)):
            if not vid:
                continue
            if vid in ids:
                print(f"Voice check      : {label} voice OK")
                available.append(vid)
            else:
                print(f"Voice check      : {label} voice NOT AVAILABLE to this key ({vid})")
        if not available:
            ok = False
            print("                   Copy a voice ID from Voices -> My Voices. Voice Library")
            print("                   voices are NOT usable through the API on the free tier.")
    except Exception as exc:
        print(f"Voice check      : FAILED {exc}")
        return False

    if test and ok:
        import tempfile
        sample = pathlib.Path(tempfile.gettempdir()) / "superautovid-voicecheck.mp3"
        try:
            print("Synthesis test   : generating a short Bangla sample...")
            _, duration, _ = _eleven("হ্যালো, এটি একটি ছোট ভয়েস পরীক্ষা।", sample, cfg)
            print(f"Synthesis test   : OK ({duration:.1f}s audio)")
        except (Exception, SystemExit) as exc:
            ok = False
            print(f"Synthesis test   : FAILED {str(exc)[:400]}")
        finally:
            sample.unlink(missing_ok=True)

    print("Result           : " + ("READY" if ok else "NOT READY"))
    return ok
