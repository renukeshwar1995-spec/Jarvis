/* Speech-only normalization. Do not apply to chat bubbles, citations, saved messages, or source links. */
window.JarvisSpeechText = Object.freeze({
  normalize(text) {
    return String(text || "")
      // Answer citations are visual references, not words. Handle [S1], [S1][S2], and [S1, S2].
      .replace(/\[(?:\s*S\d+\s*(?:,\s*S\d+\s*)*)\]/gi, " ")
      // Spell any dotted initialism before sentence splitting: U.S. -> U, S; E.U. -> E, U.
      // Don't guess expansions; leave ordinary words, decimal numbers and abbreviations untouched.
      .replace(/\b(?:[A-Za-z]\.){2,}(?![A-Za-z0-9])/g, (initialism) =>
        initialism.match(/[A-Za-z]/g).join(", "));
  }
});
