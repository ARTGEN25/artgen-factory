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
    python3 video_audio.py --script script.txt --with-sfx --with-ambient \
        --scene-cuts-ms "2600,5200,7800"

Outputs (inside --out-dir, default "public"):
    voice.mp3   normalised narration, with the BGM bed mixed in when --bgm is given
    words.json  [{"word": "...", "startMs": 120, "endMs": 410}, ...]

--bgm is optional: the bed is looped to the narration length and ducked under
the voice (sidechain compressor, static 0.14 volume as fallback). A missing or
unreadable BGM never fails the job: it falls back to voice-only and warns.

When no --bgm is supplied, --with-sfx / --with-ambient build a procedural bed
instead: a short filtered-noise whoosh at every scene cut and a warm low-pass
pad, both synthesised with ffmpeg, ducked under speech and limited. Every
filter is best-effort: any failure falls back to plain narration.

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


def _run(cmd: list) -> bool:
    return subprocess.run(cmd, capture_output=True, text=True).returncode == 0


def _make_whoosh(path: str) -> bool:
    """A short filtered-noise swell: crisp, quiet, ~350 ms of air."""
    ffmpeg = require("ffmpeg")
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i",
        "anoisesrc=color=white:sample_rate=48000:amplitude=0.6:duration=0.45",
        "-af",
        "highpass=f=700,lowpass=f=6500,"
        "volume='0.55*exp(-pow((t-0.18)/0.09,2))':eval=frame,"
        "afade=t=out:st=0.34:d=0.11",
        "-ar", "48000", "-ac", "1", "-c:a", "pcm_s16le", path,
    ]
    return _run(cmd) and os.path.exists(path) and os.path.getsize(path) > 0


def _make_ambient(path: str, seconds: float) -> bool:
    """A warm detuned pad, low-passed so it sits far under the voice."""
    ffmpeg = require("ffmpeg")
    expr = (
        "0.5*sin(2*PI*110*t)+0.35*sin(2*PI*164.81*t)+"
        "0.22*sin(2*PI*220*t)+0.14*sin(2*PI*329.63*t)"
    )
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i",
        "aevalsrc=%s:s=48000:d=%.2f" % (expr, max(0.5, seconds)),
        "-af", "lowpass=f=900,tremolo=f=0.12:d=0.35,volume=0.0398",
        "-ar", "48000", "-ac", "1", "-c:a", "pcm_s16le", path,
    ]
    return _run(cmd) and os.path.exists(path) and os.path.getsize(path) > 0


def _procedural_mix(
    raw_path: str,
    out_path: str,
    cuts_ms: list,
    with_sfx: bool,
    with_ambient: bool,
) -> bool:
    """Mix a synthetic whoosh/ambient bed into the narration.

    Every branch is optional: missing cuts, a failed synth or a rejected
    filtergraph returns False and the caller keeps the clean voice track.
    """
    ffmpeg = require("ffmpeg")
    try:
        duration_ms = probe_duration_ms(raw_path)
    except SystemExit:
        return False
    if duration_ms <= 0:
        return False

    cuts = []
    for value in cuts_ms:
        try:
            ms = int(value)
        except (TypeError, ValueError):
            continue
        if 250 <= ms <= duration_ms - 250 and ms not in cuts:
            cuts.append(ms)
    cuts.sort()
    with_sfx = bool(with_sfx and cuts)

    if not (with_sfx or with_ambient):
        return False

    with tempfile.TemporaryDirectory(prefix="artgen_bed_") as tmp:
        inputs = ["-i", raw_path]
        parts = []

        ambient_ok = with_ambient and _make_ambient(
            os.path.join(tmp, "ambient.wav"), duration_ms / 1000.0 + 0.6)
        if with_ambient and not ambient_ok:
            print("AUDIO_WARN: ambient synth failed, continuing without pad",
                  file=sys.stderr)

        whoosh_ok = with_sfx and _make_whoosh(os.path.join(tmp, "whoosh.wav"))
        if with_sfx and not whoosh_ok:
            print("AUDIO_WARN: whoosh synth failed, continuing without sfx",
                  file=sys.stderr)

        if not ambient_ok and not whoosh_ok:
            return False

        if ambient_ok:
            inputs += ["-i", os.path.join(tmp, "ambient.wav")]
            parts.append("[1:a]volume=0.0398[amb];")
            parts.append("[0:a]asplit=2[voice][key];")
            parts.append(
                "[amb][key]sidechaincompress=threshold=0.02:ratio=8:"
                "attack=10:release=300[duck];"
            )
            parts.append(
                "[voice][duck]amix=inputs=2:duration=first:"
                "dropout_transition=0:normalize=0[bed];"
            )
            bed = "bed"
        else:
            bed = "0:a"

        if whoosh_ok:
            inputs += ["-i", os.path.join(tmp, "whoosh.wav")]
            whoosh_index = 2 if ambient_ok else 1
            count = len(cuts)
            parts.append(
                "[%d:a]asplit=%d%s;" % (
                    whoosh_index, count,
                    "".join("[w%d]" % index for index in range(count)))
            )
            delayed = []
            for index, ms in enumerate(cuts):
                parts.append(
                    "[w%d]adelay=%d:all=1,volume=0.45[wd%d];" % (index, ms, index)
                )
                delayed.append("[wd%d]" % index)
            parts.append(
                "[%s]%samix=inputs=%d:duration=first:"
                "dropout_transition=0:normalize=0[sfx];" % (
                    bed, "".join(delayed), count + 1)
            )
            bed = "sfx"

        parts.append(
            "[%s]alimiter=limit=0.95,loudnorm=I=-14:TP=-1.5:LRA=11[out]" % bed
        )
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y"] + inputs + [
            "-filter_complex", "".join(parts), "-map", "[out]",
        ] + ENCODE + [out_path]
        if not _run(cmd):
            return False
        if not os.path.exists(out_path) or os.path.getsize(out_path) == 0:
            return False

        print(
            "AUDIO_BED: sfx=%d cuts ambient=%s duration_ms=%d" % (
                len(cuts) if whoosh_ok else 0,
                "yes" if ambient_ok else "no",
                duration_ms,
            ),
            file=sys.stderr,
        )
        return True


def normalise(raw_path: str, out_path: str, bgm_path: str = "", bgm_volume: float = 0.14,
              scene_cuts_ms: list = None, with_sfx: bool = False,
              with_ambient: bool = False) -> None:
    ffmpeg = require("ffmpeg")
    if not bgm_path:
        if with_sfx or with_ambient:
            print("AUDIO_BGM: none (procedural bed)", file=sys.stderr)
            if _procedural_mix(raw_path, out_path, scene_cuts_ms or [],
                               with_sfx, with_ambient):
                return
            print("AUDIO_WARN: procedural bed failed, voice only", file=sys.stderr)
            _loudnorm(raw_path, out_path)
            return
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
    parser.add_argument("--scene-cuts-ms", default="",
                        help="comma-separated scene transition timestamps in ms")
    parser.add_argument("--with-sfx", action="store_true",
                        help="procedural whoosh at each scene cut (no --bgm only)")
    parser.add_argument("--with-ambient", action="store_true",
                        help="procedural warm pad under the voice (no --bgm only)")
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
        cuts = [item.strip() for item in args.scene_cuts_ms.split(",") if item.strip()]
        normalise(raw_path, out_path, args.bgm, args.bgm_volume,
                  cuts, args.with_sfx, args.with_ambient)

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
