#!/usr/bin/env python3
"""Re-make hub_settings/speakers/chimes/*.mp3 loudness-matched to the speech.

Sonos ducks music under an audio clip by the clip's loudness, so a chime much
louder than the speech after it cuts the music out (it did with westminster
at -14 LUFS / -1.5 dBTP against Azure Ava at about -21 LUFS / -4.8 dBTP).
Each chime is made from bdh-sdk's source WAV (no MP3 re-encoding) so that:

- its integrated loudness is SPEECH_I - 3 LU, and
- its true peak is at most SPEECH_TP - 3 dB (short transient chimes like
  knock-knock hit this limit before the loudness target), and
- the silence after it is trimmed, so chime tail + the speech's own lead
  (SPEECH_LEAD) stays under MAX_PAUSE in the joined clip,

encoded like the speech: 24 kHz mono MP3, 64 kbps CBR, no ID3/Xing.
It writes chimes/levels.json (the measurements, and each MP3's sha256);
hub_settings.test_speakers checks the stored files against it.

    python tools/level_chimes.py [--wav-dir DIR] [--speech a.mp3 ...]

Needs ffmpeg (with libmp3lame) and, without --wav-dir, bdh-sdk installed.
--speech re-measures the reference from speech MP3s instead of SPEECH_*.
"""
import argparse
import hashlib
import json
import re
import subprocess
from pathlib import Path

# Measured 2026-11-28 with ffmpeg loudnorm on Azure en-US-AvaNeural,
# audio-24khz-96kbitrate-mono-mp3, three typical announcements:
# -21.75/-6.36, -21.46/-4.80, -19.65/-4.82 (LUFS/dBTP). gTTS (the default
# engine, same shuttle sentence): GTTS below. The reference is Ava's mean
# loudness and highest peak; gTTS is ~2 LU louder, so the chimes stay below it.
SPEECH_I, SPEECH_TP = -21.0, -4.8
# Silence at the start of an Ava clip (gTTS: ~0.1 s). Joined clips have no gap
# of their own, so chime tail + this is the pause before the speech.
SPEECH_LEAD, MAX_PAUSE = 0.2, 0.3
GTTS = "-19.3 LUFS / -4.6 dBTP"
LU_BELOW, PEAK_BELOW = 3.0, 3.0
TAIL, LEAD, SILENT = 0.03, 0.03, "-50dB"
OUT = Path(__file__).resolve().parent.parent / "hub_settings" / "speakers" / "chimes"


def run(*args):
    return subprocess.run(args, capture_output=True, text=True, check=True)


def loudness(path, filters=""):
    """``(integrated LUFS, true peak dBTP)`` of ``path``."""
    af = (filters + "," if filters else "") + "loudnorm=print_format=json"
    err = run("ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af", af, "-f", "null", "-").stderr
    data = json.loads(err[err.rindex("{"):err.rindex("}") + 1])
    return float(data["input_i"]), float(data["input_tp"])


def silences(path):
    """``(leading s, trailing s)`` below SILENT."""
    err = run("ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af",
              f"silencedetect=n={SILENT}:d=0.01", "-f", "null", "-").stderr
    dur = float(run("ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                    str(path)).stdout)
    starts = [float(x) for x in re.findall(r"silence_start: ([\d.e-]+)", err)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.e-]+)", err)]
    lead = ends[0] if starts and starts[0] <= 0.001 and ends else 0.0
    tail = dur - starts[-1] if starts and (len(ends) < len(starts) or ends[-1] >= dur - 0.001) else 0.0
    return round(lead, 3), round(tail, 3), round(dur, 3)


def sdk_wavs():
    import bdh_sdk

    return Path(bdh_sdk.__file__).parent / "chimes"


def make(wav, mp3, target_i, max_tp):
    """Encode ``wav`` to ``mp3`` at ``target_i`` LUFS or ``max_tp`` dBTP, whichever is lower."""
    before = loudness(wav)
    gain = min(target_i - before[0], max_tp - before[1])
    for _ in range(8):  # trimming and encoding move the levels: correct on the MP3
        af = (f"aformat=channel_layouts=mono,volume={gain:.2f}dB,"
              f"silenceremove=start_periods=1:start_threshold={SILENT}:start_silence={LEAD},areverse,"
              f"silenceremove=start_periods=1:start_threshold={SILENT}:start_silence={TAIL},areverse")
        run("ffmpeg", "-hide_banner", "-y", "-i", str(wav), "-af", af, "-ar", "24000", "-c:a", "libmp3lame",
            "-b:a", "64k", "-write_xing", "0", "-id3v2_version", "0", "-map_metadata", "-1", str(mp3))
        i, tp = loudness(mp3)
        step = min(target_i - i, max_tp - 0.2 - tp)
        if tp <= max_tp and i <= target_i + 0.5 and step <= 0.5:
            return before, (i, tp)
        gain += step
    raise SystemExit(f"{wav.name}: no gain meets {target_i} LUFS / {max_tp} dBTP")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--wav-dir", type=Path)
    parser.add_argument("--speech", nargs="*", type=Path)
    args = parser.parse_args()
    speech_i, speech_tp = SPEECH_I, SPEECH_TP
    if args.speech:
        levels = [loudness(p) for p in args.speech]
        speech_i = round(sum(i for i, _ in levels) / len(levels), 1)
        speech_tp = max(tp for _, tp in levels)
        print(f"speech: {speech_i} LUFS, {speech_tp} dBTP from {len(levels)} clips")
    target_i, max_tp = speech_i - LU_BELOW, speech_tp - PEAK_BELOW
    wavs = args.wav_dir or sdk_wavs()
    chimes = {}
    for wav in sorted(wavs.glob("*.wav")):
        mp3 = OUT / f"{wav.stem}.mp3"
        old = loudness(mp3) if mp3.exists() else None
        src, (i, tp) = make(wav, mp3, target_i, max_tp)
        lead, tail, dur = silences(mp3)
        chimes[wav.stem] = {"lufs": i, "true_peak": tp, "lead_silence": lead, "tail_silence": tail,
                            "duration": dur, "source_lufs": src[0], "source_true_peak": src[1],
                            "sha256": hashlib.sha256(mp3.read_bytes()).hexdigest()}
        was = f"{old[0]:6.1f} LUFS {old[1]:5.1f} dBTP -> " if old else ""
        print(f"{wav.stem:16} {was}{i:6.1f} LUFS {tp:5.1f} dBTP  tail {tail:.3f} s")
    out = {"speech": {"lufs": speech_i, "true_peak": speech_tp, "lead_silence": SPEECH_LEAD,
                      "voice": "en-US-AvaNeural", "gtts": GTTS},
           "target": {"lufs": target_i, "max_true_peak": max_tp, "max_pause": MAX_PAUSE},
           "chimes": chimes}
    (OUT / "levels.json").write_text(json.dumps(out, indent=2) + "\n")


if __name__ == "__main__":
    main()
