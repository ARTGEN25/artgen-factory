#!/usr/bin/env python3
"""_shared/video_audio.py - narration text -> voice.mp3 + words.json.

Turns a script into an MP3 voice track and a word-level timestamp list using
Microsoft Edge's neural TTS (edge-tts, no API key needed), then normalises the
audio to -14 LUFS with ffmpeg and reports the exact duration with ffprobe.

Usage:
    python3 video_audio.py --text "Three reasons cloud coding wins."
    python3 video_audio.py --script script.txt --out-dir public
    python3 video_audio.py --text "..." --voice hi-IN-MadhurNeural

Outputs (inside --out-dir, default "public"):
    voice.mp3   normalised narration
    words.json  [{"word": "...", "startMs": 120, "endMs": 410}, ...]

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

    last_error = None
    for attempt in range(1, 4):
        words = []
        try:
            communicate = edge_tts.Communicate(text, voice, rate=rate)
            with open(raw_path, "wb") as fh:
                async for chunk in communicate.stream():
                    kind = chunk.get("type")
                    if kind == "audio":
                        fh.write(chunk["data"])
                    elif kind == "WordBoundary":
                        start_ms = int(round(chunk["offset"] / TICKS_PER_MS))
                        end_ms = start_ms + int(round(chunk["duration"] / TICKS_PER_MS))
                        words.append({
                            "word": str(chunk.get("text", "")).strip(),
                            "startMs": start_ms,
                            "endMs": max(start_ms + 1, end_ms),
                        })
            if os.path.getsize(raw_path) > 0 and words:
                return words
            last_error = "empty synthesis result"
        except Exception as exc:  # network hiccups are common on shared runners
            last_error = str(exc)[:200]
        await asyncio.sleep(2 * attempt)

    die(f"tts failed after 3 attempts: {last_error}")


def normalise(raw_path: str, out_path: str) -> None:
    ffmpeg = require("ffmpeg")
    loudnorm = (
        "loudnorm=I=-14:TP=-1.5:LRA=11"
    )
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-i", raw_path,
        "-af", loudnorm,
        "-ar", "48000", "-ac", "1",
        "-codec:a", "libmp3lame", "-b:a", "192k",
        out_path,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0 or not os.path.exists(out_path) or os.path.getsize(out_path) == 0:
        # A broken loudnorm filter must not lose the narration.
        shutil.copyfile(raw_path, out_path)
        print("AUDIO_WARN: loudnorm failed, kept clean mp3", file=sys.stderr)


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
        normalise(raw_path, out_path)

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
