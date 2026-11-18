#!/usr/bin/env python3
"""EXAMPLE 2 — live streaming: start playing BEFORE generation finishes.

Pipes each decoded chunk straight to aplay the instant it is produced.
Time-to-first-audio = model load + first chunk (~0.2 s) — NOT the full
utterance length. Generation runs ahead of playback, so the speaker never
starves (measured ~1.9x real-time on this machine).

Usage:
  python3 stream_play.py "Alors, ma journée ? ..." 
  python3 stream_play.py "..." --language french --voice estelle
  cat textfile.txt | python3 stream_play.py        # text from stdin

Run with the pocket-tts interpreter:
  ~/.local/share/uv/tools/pocket-tts/bin/python stream_play.py "bonjour"
"""
import argparse
import subprocess
import sys
import time


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("text", nargs="?", default=None,
                    help="text to speak (or pipe via stdin)")
    ap.add_argument("--language", default="french")
    ap.add_argument("--voice", default="cosette")
    args = ap.parse_args()

    text = args.text if args.text else sys.stdin.read()
    text = text.strip()
    if not text:
        sys.exit("no text given (argument or stdin)")

    t0 = time.time()
    print(f"[{time.time()-t0:.2f}s] loading {args.language} model...", flush=True)
    from pocket_tts.models.tts_model import TTSModel
    model = TTSModel.load_model(language=args.language)
    # THE key line: voice NAME, not a resolved embedding path.
    voice_state = model.get_state_for_audio_prompt(args.voice)
    print(f"[{time.time()-t0:.2f}s] ready — streaming to speakers", flush=True)

    # Raw PCM to aplay: 16-bit signed LE, mono, at the model's sample rate.
    proc = subprocess.Popen(
        ["aplay", "-q", "-r", str(model.sample_rate), "-f", "S16_LE", "-c", "1"],
        stdin=subprocess.PIPE)

    first = None
    n = 0
    for chunk in model.generate_audio_stream(voice_state, text, copy_state=True):
        # chunks arrive as float audio in [-1, 1] — convert once, write raw.
        pcm = (chunk.clamp(-1, 1) * 32767).short().cpu().numpy().tobytes()
        proc.stdin.write(pcm)
        n += 1
        if first is None:
            first = time.time() - t0
            print(f"[{first:.2f}s] FIRST AUDIO OUT OF SPEAKERS", flush=True)

    proc.stdin.close()
    proc.wait()
    print(f"[{time.time()-t0:.2f}s] done — {n} chunks, "
          f"first audio at {first:.2f}s", flush=True)


if __name__ == "__main__":
    main()
