#!/usr/bin/env python3
"""Tests for the squid-tts language detector — seeded with real session texts.

Run:  python3 test_detect.py     (no pocket-tts import needed — pure logic)
"""
import sys
sys.path.insert(0, ".")
from squid_tts_server import detect_language, resolve_requested_lang

CASES = [
    # (text, expected)  — None = undecidable → default applies
    # ── French (real dictations + synthetics) ──
    ("J'aime vraiment beaucoup les chats.", "fr"),
    ("Est-ce que tu peux ouvrir le dossier de Petal Panic ?", "fr"),
    ("Alors, ma journée ? Elle a commencé comme d'habitude, un peu trop tôt, "
     "parce que le chat était assis sur mon réveil.", "fr"),
    ("Lance le serveur docker et vérifie les logs.", "fr"),
    ("C'est parfait, ça marche. Maintenant tu vas lui faire dire pourquoi "
     "les chats sont devenus si gros.", "fr"),
    ("Je voudrais un café, s'il te plaît.", "fr"),
    ("Le code ne compile pas, il y a une erreur dans le module.", "fr"),
    # ── English (real dictations + synthetics) ──
    ("Can you open my Galaga game?", "en"),
    ("So what I do next, is it time to install the TTS?", "en"),
    ("The first one worked pretty well, the second is really scary, "
     "it's just gibberish language.", "en"),
    ("Run go test on the internal app package and check the output.", "en"),
    ("I want you to open one of them randomly.", "en"),
    ("That did not work, it was complete gibberish.", "en"),
    ("Commit the changes and push to the remote.", "en"),
    # ── Mixed / adversarial ──
    ("c'est magnifique, the render is clean", None),  # genuinely 2-2 → default
    ("lance le serveur docker", "fr"),                    # FR + tech terms
    ("le commit est pushed, c'est bon", "fr"),
    ("ok", None),                                          # too short
    ("Galaga", None),                                       # single word
    ("commit please", None),                          # 1-1 → default (honest)
    ("merci beaucoup", "fr"),
]


def main():
    failed = 0
    for text, expected in CASES:
        got, scores = detect_language(text)
        ok = got == expected
        failed += 0 if ok else 1
        mark = "✔" if ok else "✘ FAIL"
        print(f"{mark}  {got or 'null':4} (want {str(expected):4}) "
              f"fr={scores['fr']} en={scores['en']}  {text[:52]!r}")

    # resolve_requested_lang behavior
    lang, det, _ = resolve_requested_lang("auto", "J'aime les chats", "english")
    assert lang == "french" and det == "fr", (lang, det)
    lang, det, _ = resolve_requested_lang("auto", "ok", "french")
    assert lang == "french" and det is None, (lang, det)   # fallback
    lang, _, _ = resolve_requested_lang("EN", "j'aime les chats", "english")
    assert lang == "english", lang                          # explicit wins
    print("\nresolve_requested_lang: ✔ all assertions passed")

    print(f"\n{len(CASES)-failed}/{len(CASES)} detection cases passed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
