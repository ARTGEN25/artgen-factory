#!/usr/bin/env python3
"""_shared/video_audio.py - narration text -> voice.mp3 + words.json.

Turns a script into an MP3 voice track and a word-level timestamp list using
Microsoft Edge's neural TTS (edge-tts, no API key needed), then normalises the
audio to -14 LUFS with ffmpeg and reports the exact duration with ffprobe.

Usage:
    python3 video_audio.py --text "Three reasons cloud coding wins."
    python3 video_audio.py --script script.txt --out-dir public
    python3 video_audio.py --text "..." --voice hi-IN-MadhurNeural
    python3 video_audio.py --script script.txt --bgm public/assets/bgm.mp3

Outputs (inside --out-dir, default "public"):
    voice.mp3   normalised narration, with the BGM bed mixed in when --bgm is given
    words.json  [{"word": "...", "startMs": 120, "endMs": 410}, ...]

--bgm is optional: the bed is looped to the narration length and ducked under
the voice (sidechain compressor, static 0.14 volume as fallback). A missing or
unreadable BGM never fails the job: it falls back to voice-only and warns.

Exit codes: 0 ok, 1 any failure (never leaves a half-written words.json).
"""

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile

DEFAULT_VOICE = "en-US-AndrewNeural"
KNOWN_VOICES = ("en-US-AndrewNeural", "hi-IN-MadhurNeural")

# edge-tts reports offsets in 100-nanosecond ticks.
TICKS_PER_MS = 10_000


def die(message: str) -> "NoReturn":  # type: ignore[name-defined]
    print(f"AUDIO_FAIL: {message}", file=sys.stderr)
    sys.exit(1)


def require(tool: str) -> str:
    path = shutil.which(tool)
    if not path:
        die(f"{tool} not found on PATH")
    return path


async def synth(text: str, voice: str, raw_path: str, rate: str = "+0%") -> list:
    try:
        import edge_tts  # noqa: F401
    except Exception:
        die("edge-tts not installed (pip install edge-tts)")

    # edge-tts >= 7 defaults to SentenceBoundary. Ask for WordBoundary when the
    # installed version supports it; the sentence fallback below keeps older or
    # newer versions working even if the service ignores the request.
    boundary_kwargs = {}
    try:
        import inspect
        params = inspect.signature(edge_tts.Communicate.__init__).parameters
        if "boundary" in params:
            boundary_kwargs["boundary"] = "WordBoundary"
    except Exception:
        pass

    last_error = None
    for attempt in range(1, 4):
        words = []
        sentences = []
        audio_bytes = 0
        try:
            communicate = edge_tts.Communicate(text, voice, rate=rate,
                                               **boundary_kwargs)
            with open(raw_path, "wb") as fh:
                async for chunk in communicate.stream():
                    kind = chunk.get("type")
                    if kind == "audio":
                        data = chunk.get("data") or b""
                        fh.write(data)
                        audio_bytes += len(data)
                    elif kind in ("WordBoundary", "SentenceBoundary"):
                        start_ms = int(round(chunk["offset"] / TICKS_PER_MS))
                        end_ms = start_ms + int(round(chunk["duration"] / TICKS_PER_MS))
                        end_ms = max(start_ms + 1, end_ms)
                        label = str(chunk.get("text", "")).strip()
                        if kind == "WordBoundary":
                            words.append({"word": label, "startMs": start_ms,
                                          "endMs": end_ms})
                        else:
                            sentences.append({"text": label, "start_ms": start_ms,
                                              "end_ms": end_ms})
            if audio_bytes <= 0:
                last_error = "empty synthesis result"
            else:
                if not words:
                    words = _words_from_boundaries(sentences, text, raw_path)
                if words:
                    return words
                last_error = "no word timings produced"
        except Exception as exc:  # network hiccups are common on shared runners
            last_error = str(exc)[:200]
        await asyncio.sleep(2 * attempt)

    die(f"tts failed after 3 attempts: {last_error}")


def _words_from_boundaries(sentences: list, text: str, raw_path: str) -> list:
    """Derive word timings when edge-tts only returns sentence boundaries."""
    words = []
    for sentence in sentences:
        tokens = [t for t in str(sentence.get("text") or "").split() if t]
        if not tokens:
            continue
        start = int(sentence["start_ms"])
        end = max(start + 1, int(sentence["end_ms"]))
        weights = [max(1, len(token)) for token in tokens]
        total = sum(weights)
        cursor = start
        for token, weight in zip(tokens, weights):
            span = max(1, int(round((end - start) * weight / total)))
            words.append({"word": token, "startMs": cursor,
                          "endMs": min(end, cursor + span)})
            cursor += span
        words[-1]["endMs"] = max(words[-1]["startMs"] + 1, end)
    if words:
        return words

    # Last resort: spread every word over the real audio duration.
    try:
        duration_ms = probe_duration_ms(raw_path)
    except SystemExit:
        duration_ms = 0
    tokens = [t for t in str(text).split() if t]
    if duration_ms <= 0 or not tokens:
        return []
    weights = [max(1, len(token)) for token in tokens]
    total = sum(weights)
    cursor = 0
    for token, weight in zip(tokens, weights):
        span = max(1, int(round(duration_ms * weight / total)))
        words.append({"word": token, "startMs": cursor,
                      "endMs": min(duration_ms, cursor + span)})
        cursor += span
    words[-1]["endMs"] = max(words[-1]["startMs"] + 1, duration_ms)
    return words


ENCODE = ["-ar", "48000", "-ac", "1", "-codec:a", "libmp3lame", "-b:a", "192k"]


def _loudnorm(raw_path: str, out_path: str) -> None:
    ffmpeg = require("ffmpeg")
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-i", raw_path,
        "-af", "loudnorm=I=-14:TP=-1.5:LRA=11",
    ] + ENCODE + [out_path]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0 or not os.path.exists(out_path) or os.path.getsize(out_path) == 0:
        # A broken loudnorm filter must not lose the narration.
        shutil.copyfile(raw_path, out_path)
        print("AUDIO_WARN: loudnorm failed, kept clean mp3", file=sys.stderr)


def _mix_bgm(voice_path: str, bgm_path: str, out_path: str, volume: float) -> bool:
    """Duck the bed under the voice. Returns False when ffmpeg refuses."""
    ffmpeg = require("ffmpeg")

    # Preferred: a sidechain compressor keyed by the voice, so the bed drops
    # only while somebody is speaking. Bed is pre-scaled to a sane level.
    ducked = (
        "[1:a]volume=0.35,aloop=loop=-1:size=2147483647[bg];"
        "[0:a]asplit=2[voice][key];"
        "[bg][key]sidechaincompress=threshold=0.03:ratio=10:attack=8:release=350[duck];"
        "[voice][duck]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[out]"
    )
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-i", voice_path, "-i", bgm_path,
        "-filter_complex", ducked, "-map", "[out]",
    ] + ENCODE + [out_path]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
        return True

    # Fallback: a static low bed. Still mixed under the narration.
    static = (
        "[1:a]volume=%s,aloop=loop=-1:size=2147483647[bg];"
        "[0:a][bg]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[out]"
    ) % volume
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-i", voice_path, "-i", bgm_path,
        "-filter_complex", static, "-map", "[out]",
    ] + ENCODE + [out_path]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
        print("AUDIO_WARN: sidechain ducking failed, used static bed", file=sys.stderr)
        return True

    return False


def normalise(raw_path: str, out_path: str, bgm_path: str = "", bgm_volume: float = 0.14) -> None:
    ffmpeg = require("ffmpeg")
    if not bgm_path:
        _loudnorm(raw_path, out_path)
        print("AUDIO_BGM: none (voice only)", file=sys.stderr)
        return

    if not os.path.isfile(bgm_path) or os.path.getsize(bgm_path) == 0:
        _loudnorm(raw_path, out_path)
        print(f"AUDIO_WARN: bgm not found ({os.path.basename(bgm_path)}), voice only", file=sys.stderr)
        return

    norm = out_path + ".voice.mp3"
    _loudnorm(raw_path, norm)
    if _mix_bgm(norm, bgm_path, out_path, bgm_volume):
        print(f"AUDIO_BGM: ducked bed {os.path.basename(bgm_path)} @ {bgm_volume}", file=sys.stderr)
    else:
        shutil.copyfile(norm, out_path)
        print("AUDIO_WARN: bgm mix failed, voice only", file=sys.stderr)
    try:
        os.remove(norm)
    except OSError:
        pass


def probe_duration_ms(path: str) -> int:
    ffprobe = require("ffprobe")
    result = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", path],
        capture_output=True, text=True,
    )
    try:
        return int(round(float(result.stdout.strip()) * 1000))
    except Exception:
        die("ffprobe returned no duration")


def main() -> int:
    parser = argparse.ArgumentParser(description="Script -> voice.mp3 + words.json")
    parser.add_argument("--text", help="narration script as a string")
    parser.add_argument("--script", help="path to a text file with the narration")
    parser.add_argument("--voice", default=DEFAULT_VOICE, help=f"edge-tts voice (default {DEFAULT_VOICE})")
    parser.add_argument("--out-dir", default="public", help="output directory (default: public)")
    parser.add_argument("--rate", default="+0%", help="speaking rate, e.g. +8%%")
    parser.add_argument("--bgm", default="", help="optional music bed mixed under the voice")
    parser.add_argument("--bgm-volume", type=float, default=0.14,
                        help="static bed volume used if ducking is unavailable (default 0.14)")
    args = parser.parse_args()

    text = args.text
    if not text and args.script:
        with open(args.script, "r", encoding="utf-8") as fh:
            text = fh.read()
    if not text and not sys.stdin.isatty():
        text = sys.stdin.read()
    text = " ".join((text or "").split())
    if not text:
        die("no narration text (use --text, --script or stdin)")

    out_dir = os.path.abspath(args.out_dir)
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, "voice.mp3")
    words_path = os.path.join(out_dir, "words.json")

    with tempfile.TemporaryDirectory(prefix="artgen_tts_") as tmp:
        raw_path = os.path.join(tmp, "raw.mp3")
        words = asyncio.run(synth(text, args.voice, raw_path, args.rate))
        normalise(raw_path, out_path, args.bgm, args.bgm_volume)

    duration_ms = probe_duration_ms(out_path)

    # Keep every timestamp inside the real audio, and never end on a zero-length word.
    cleaned = []
    for item in words:
        if not item["word"]:
            continue
        if item["startMs"] >= duration_ms:
            continue
        item["endMs"] = min(item["endMs"], duration_ms)
        cleaned.append(item)

    if not cleaned:
        die("no word timestamps produced")

    tmp_words = words_path + ".tmp"
    with open(tmp_words, "w", encoding="utf-8") as fh:
        json.dump(cleaned, fh, ensure_ascii=False, indent=1)
        fh.write("\n")
    os.replace(tmp_words, words_path)

    print(
        f"AUDIO_OK voice={args.voice} duration_ms={duration_ms} "
        f"words={len(cleaned)} file={out_path}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
