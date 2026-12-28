"""Offline tests (no API keys): python -m unittest discover -s tests"""
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

from superautovid import tts

TEXTS = [f"দৃশ্য নম্বর {w} নিয়ে ছোট একটা কথা।" for w in
         ("এক", "দুই", "তিন", "চার", "পাঁচ", "ছয়", "সাত", "আট")]


def _tone(path, seconds):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                    f"sine=f=220:r=24000:d={seconds}", "-ac", "1", str(path)], check=True)


class VoiceSplit(unittest.TestCase):
    """The fake voice reads 2 s per scene without any pause, so only Whisper timings can split it."""

    def run_batch(self, whisper_ok_up_to, error=None):
        calls = []

        def fake_gemini(script, wav, cfg, style_extra=""):
            if error:
                raise RuntimeError(error)
            calls.append(script.count("\n\n") + 1)
            _tone(wav, 2 * calls[-1])
            return wav

        def fake_words(wav):
            n = calls[-1]
            if n > whisper_ok_up_to:
                raise RuntimeError("no timings")
            first = sum(self.sizes(calls)[:-1])
            words = []
            for i, t in enumerate(TEXTS[first:first + n]):
                toks = t.split()
                d = 2 / len(toks)
                words += [(2 * i + k * d, 2 * i + (k + 1) * d, w) for k, w in enumerate(toks)]
            return words

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(tts, "_gemini_wav", fake_gemini), \
                mock.patch.object(tts, "_groq_words", fake_words):
            outs = [pathlib.Path(d) / f"s{i:02d}.mp3" for i in range(len(TEXTS))]
            res = tts.synthesize_batch(TEXTS, outs, {"voice": {}, "tts": {}})
            self.assertTrue(all(o.exists() for o in outs))
        return calls, res

    # Only successful parts line up with the script; failed (larger) calls carry no words.
    def sizes(self, calls):
        return [c for c in calls if c <= 4] if len(calls) > 1 else calls

    def test_whole_narration_in_one_call(self):
        calls, res = self.run_batch(8)
        self.assertEqual(calls, [8])
        self.assertEqual([r[0][-7:] for r in res], [f"s{i:02d}.mp3" for i in range(8)])

    def test_unsplittable_narration_is_read_in_halves(self):
        calls, res = self.run_batch(4)
        self.assertEqual(calls, [8, 4, 4])
        self.assertEqual([r[0][-7:] for r in res], [f"s{i:02d}.mp3" for i in range(8)])

    def test_quota_error_is_not_retried_in_halves(self):
        with self.assertRaisesRegex(RuntimeError, "429"):
            self.run_batch(8, error="Gemini TTS error 429: quota")


if __name__ == "__main__":
    unittest.main()
