"""Shared text utilities: tokenisation, stop words, light stemming, token counting."""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

WORD_RE = re.compile(r"[\wÀ-ɏ]+(?:['’][\wÀ-ɏ]+)?", re.UNICODE)

STOPWORDS = set(
    """
    a about above after again against all am an and any are as at be because been before being below between both
    but by can could did do does doing down during each few for from further had has have having he her here hers
    him his how i if in into is it its itself just me more most my no nor not now of off on once only or other our
    out over own same she should so some such than that the their them then there these they this those through to
    too under until up very was we were what when where which while who whom why will with you your
    il lo la i gli le un uno una di da in con su per tra fra e ed o od ma se che chi cui non più come anche del
    dello della dei degli delle al allo alla ai agli alle dal dallo dalla dai dagli dalle nel nello nella nei negli
    nelle sul sullo sulla sui sugli sulle è sono era erano essere ha hanno avere questo questa questi queste quello
    quella quelli quelle mi ti si ci vi ne lui lei noi voi loro mio mia tuo tua suo sua nostro vostro è l un' all
    dell nell sull d c s
    """.split()
)

_SUFFIXES = (
    "azioni", "azione", "amenti", "amento", "imenti", "imento", "mente", "ità", "ation", "ations", "ments", "ment",
    "ness", "ings", "ing", "edly", "ies", "ied", "ers", "er", "ed", "es", "s", "i", "e", "a", "o",
)


def fold(text: str) -> str:
    """Lower-case and strip accents."""
    text = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in text if not unicodedata.combining(c))


@lru_cache(maxsize=50_000)
def stem(word: str) -> str:
    """Very light, language-agnostic suffix stripping (good enough for EN/IT recall)."""
    if len(word) <= 4 or word.isdigit():
        return word
    for suf in _SUFFIXES:
        if word.endswith(suf) and len(word) - len(suf) >= 4:
            return word[: -len(suf)]
    return word


def tokenize(text: str, *, remove_stopwords: bool = True, stemming: bool = True) -> list[str]:
    out = []
    for m in WORD_RE.finditer(text):
        w = fold(m.group(0)).replace("’", "'")
        if "'" in w:  # l'indice -> indice
            w = w.split("'", 1)[1]
        if not w or (remove_stopwords and w in STOPWORDS):
            continue
        out.append(stem(w) if stemming else w)
    return out


_ENCODER = None
_ENCODER_TRIED = False


def count_tokens(text: str) -> int:
    """Count tokens with tiktoken (cl100k) when installed, otherwise a calibrated heuristic."""
    global _ENCODER, _ENCODER_TRIED
    if not _ENCODER_TRIED:
        _ENCODER_TRIED = True
        try:
            import tiktoken  # type: ignore

            _ENCODER = tiktoken.get_encoding("cl100k_base")
        except Exception:
            _ENCODER = None
    if _ENCODER is not None:
        return len(_ENCODER.encode(text, disallowed_special=()))
    if not text:
        return 0
    # heuristic: ~1 token per 4 chars for prose, words and punctuation counted separately
    words = len(WORD_RE.findall(text))
    punct = len(re.findall(r"[^\w\s]", text))
    return max(1, int(round(max(len(text) / 4.0, words * 1.3 + punct * 0.5))))
