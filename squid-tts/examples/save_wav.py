#!/usr/bin/env python3
"""EXAMPLE 1 — save-to-file: synthesize text and stream the result into a WAV.

Shows the minimal correct Pocket TTS call pattern (the one that WORKS):
  • voice = bare NAME ("cosette"), never a pre-resolved hf:// path —
    path-form voice states silently degrade and EOS out after one phrase
  • chunks are float audio in [-1, 1]; the stock StreamingWAVWriter does the
    int16 conversion AND finalizes the WAV header for seekable files

Usage:
  python3 save_wav.py "J'aime vraiment beaucoup les chats." -o out.wav
  python3 save_wav.py "..." --language french --voice estelle -o out.wav

Run with the pocket-tts interpreter so the library is importable:
  ~/.local/share/uv/tools/pocket-tts/bin/python save_wav.py "hello" -o hi.wav
"""
import argparse
import time
from pathlib import Path

from pocket_tts.data.audio import StreamingWAVWriter
from pocket_tts.models.tts_model import TTSModel


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("text")
    ap.add_argument("--language", default="french")
    ap.add_argument("--voice", default="cosette")
    ap.add_argument("-o", "--output", default="tts_output.wav")
    args = ap.parse_args()

    t0 = time.time()
    model = TTSModel.load_model(language=args.language)
    # THE key line: voice NAME, not a resolved embedding path.
    voice_state = model.get_state_for_audio_prompt(args.voice)

    out = Path(args.output)
    writer = StreamingWAVWriter(open(out, "wb"), model.config.mimi.sample_rate)
    writer.write_header(model.config.mimi.sample_rate)
    n = 0
    for chunk in model.generate_audio_stream(voice_state, args.text, copy_state=True):
        writer.write_pcm_data(chunk)   # clamp(-1,1)*32767 -> int16, stock conversion
        n += 1
    writer.finalize()

    print(f"wrote {out} ({n} chunks) in {time.time()-t0:.1f}s")


if __name__ == "__main__":
    main()
