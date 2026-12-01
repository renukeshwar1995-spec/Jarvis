"""Background voice + floating (Picture-in-Picture) reactor wiring, and readable link colours."""
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "static"


def read(name):
    return (STATIC / name).read_text(encoding="utf-8")


def test_voice_keeps_running_in_background_and_sleeps_after_30s():
    js = read("voice.js")
    assert "Conversation paused while Jarvis is in the background" not in js   # tab switch no longer ends it
    assert "const SILENCE_MS = 30000;" in js
    assert "function watchSilence()" in js and "watchSilence();" in js      # backstop timer for stalled recognisers
    assert "V.rec = null; setTimeout(listen, 300)" in js                    # failed restarts really retry


def test_voice_broadcasts_state_for_the_pop_out():
    js = read("voice.js")
    for t in ('emit("phase")', 'emit("caption")', 'emit("start")', 'emit("stop")'):
        assert t in js
    assert '"jarvis:voice"' in js


def test_pip_is_loaded_after_voice_with_an_always_visible_button_only():
    html = read("index.html")
    assert html.index("/static/voice.js") < html.index("/static/pip.js")
    top = html[html.index('<div class="top-right">'):html.index("</header>")]
    assert 'id="pipTopBtn"' in top and "pip-toggle" in top                   # in the top bar: visible on every screen
    pip = read("pip.js")
    assert "documentPictureInPicture" in pip and "requestWindow" in pip
    # automatic pop-out never fired on Chrome / Edge 155: those code paths are gone
    for gone in ("setActionHandler", "enterpictureinpicture", "getUserMedia", "userActivation"):
        assert gone not in pip
    # closes itself on coming back to Jarvis from another tab or app
    assert "function comeBack() { if (pip && away && onJarvis()) close(); }" in pip
    assert 'window.addEventListener("focus", comeBack);' in pip
    # the mini window takes focus on open, so leaving for another app must be detected from IT too (verified in Edge 155)
    assert 'w.addEventListener("blur"' in pip and "if (pip && !document.hasFocus()) away = true;" in pip
    assert 'addEventListener("jarvis:voice"' in pip
    assert "window.JarvisVoice.toggle()" in pip


def test_links_are_not_browser_default_blue():
    css = read("app.css")
    assert "--link:#7ee8d0" in css
    assert ":where(a:not(.btn):not(.elink))" in css   # zero specificity: nav/menu link colours still win
