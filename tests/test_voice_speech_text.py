"""Both speech paths normalize citations/dotted initialisms without changing on-screen answer text."""
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "static"


def test_shared_speech_normalizer_is_loaded_before_both_speech_paths():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert html.index('/static/voice_text.js') < html.index('/static/app.js') < html.index('/static/voice.js')
    assert 'window.JarvisSpeechText.normalize(text)' in (STATIC / 'app.js').read_text(encoding='utf-8')
    assert 'window.JarvisSpeechText.normalize(text)' in (STATIC / 'voice.js').read_text(encoding='utf-8')


def test_normalization_is_speech_only_and_screen_still_shows_citations():
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    assert 'bubble.innerHTML = md(d.text + (d.footer || ""))' in js
    assert 'out.text = d.text' in js
    normalizer = (STATIC / "voice_text.js").read_text(encoding="utf-8")
    assert r'\[(?:\s*S\d+\s*(?:,\s*S\d+\s*)*)\]' in normalizer
    assert r'\b(?:[A-Za-z]\.){2,}(?![A-Za-z0-9])' in normalizer
    assert 'initialism.match(/[A-Za-z]/g).join(", ")' in normalizer
    assert 'United States' not in normalizer
