"""Estimate dialogue length from text for the storyboard workbench."""
import re
import unicodedata

# Allow a small estimation error before showing an overflow reminder.
WARNING_RATIO = 1.12
WORD_RATE = {"en":3.3,"es":3.2,"fr":3.1,"de":2.8,"it":3.3,"pt":3.1,"vi":4.6}
CHARACTER_RATE = {"zh":4.6,"ja":6.4,"ko":5.2,"th":9,"lo":9,"km":9,"my":9}
LANGUAGE_ALIASES = {"cmn":"zh","yue":"zh","zho":"zh"}
_HAN = re.compile(r"[\u3400-\u9fff\uf900-\ufaff\U00020000-\U0002ffff]")
_UNSPACED = re.compile(r"[\u0e01-\u0edf\u1000-\u109f\u1780-\u17ff\u3041-\u30ff\u3400-\u9fff\uac00-\ud7a3\uf900-\ufaff\U00020000-\U0002ffff]")
_NUMBER = re.compile(r"[$€£¥]?\d+(?:[.,:/-]\d+)*%?")
_LETTER = rf"(?:(?!{_UNSPACED.pattern})[^\W\d_])"
_DIALOGUE_TOKEN = re.compile(
    rf"{_NUMBER.pattern}|{_UNSPACED.pattern}|{_LETTER}+(?:['’]{_LETTER}+)*|[,.!?;:、。？！…–—]+"
)


def estimate_seconds(locale,text):
    language=locale.lower().replace("_","-").split("-")[0]
    language=LANGUAGE_ALIASES.get(language,language)
    word_rate=WORD_RATE.get(language,3.0)
    character_rate=CHARACTER_RATE.get(language,5.0)
    normalized="".join(char for char in unicodedata.normalize("NFKC",text) if not unicodedata.combining(char))
    duration=pause=0.0
    for token in _DIALOGUE_TOKEN.findall(normalized):
        if _NUMBER.fullmatch(token):
            digits=sum(char.isdigit() for char in token)
            unit=int(token[0] in "$€£¥" or token.endswith("%"))
            seconds=((digits+unit)/character_rate if language in CHARACTER_RATE
                     else (max(1,digits*.7)+unit)/word_rate)
        elif _UNSPACED.fullmatch(token):
            if not token.isalpha():
                continue
            units=1.5 if language=="ja" and _HAN.fullmatch(token) else 1.0
            seconds=units/character_rate
        elif token[0].isalpha():
            seconds=max(1,len(token)/8)/word_rate
        else:
            pause=max(pause,.28 if any(char in ".!?。？！…" for char in token) else .14)
            continue
        duration+=seconds+(pause if duration else 0)
        pause=0
    return round(duration,3)


def estimate_timing(locale,text,available_seconds):
    return assess_timing(estimate_seconds(locale,text),available_seconds)


def assess_timing(seconds,available_seconds):
    available_seconds=round(available_seconds,3)
    return dict(seconds=round(seconds,3),available_seconds=available_seconds,method="text",
                fits=seconds<=available_seconds*WARNING_RATIO+.001)
