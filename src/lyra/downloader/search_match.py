"""
Decides which YouTube search result is the wanted recording.

The first result is often a live version, a cover, a whole album or another
song by the same artist, and a wrong file completes the track for good. So a
result has to name the artist and exactly the title, must not announce another
version, and has to be about as long as the recording.
"""

import re
import unicodedata
from typing import Any, Dict, List, Optional, Sequence

# Music videos often have a short intro. More than this is another version.
LENGTH_TOLERANCE_S = 15
# Limit when the length of the recording is unknown: longer is an album or a loop.
MAX_LENGTH_S = 1800

# What stands between the parts of a video title.
_SEPARATORS = re.compile(
    r"\s[-~]|[-~]\s|[–—|()\[\]{}「」『』【】《》\"“”:：/,•·]|\b(?:feat|ft|featuring)\b\.?",
    re.IGNORECASE
)

# Words around a title that do not change what is heard.
_NOISE = frozenset(
    "official audio video music mv lyric lyrics lirik visualizer visualiser "
    "hd hq 4k explicit remaster remastered".split()
)

# Words that announce another recording, unless the wanted names have them too.
_OTHER_VERSION = re.compile(
    r"\b(?:live|covers?|karaoke|remix|mix|mashup|medley|instrumental|acoustic|demo|rehearsal|concert"
    r"|nightcore|slowed|sped up|reverb|8d|432 ?hz|hours?|loop(?:ed)?|extended|short|shorts"
    r"|a ?cap+el+a|(?:only|isolated|no) vocals?|vocals? only|bass boosted|piano|orchestral|parody"
    r"|choreography|dance (?:practice|performance)"
    r"|(?!(?:album|single|original|official|full|audio|video|mv|lyrics?|explicit|remaster(?:ed)?)\b)\w+ version"
    r"|teaser|trailer|preview|snippet|reaction|tutorial|lesson|full album)\b"
)

# The same in Korean and Japanese, which put no spaces around such words:
# left-right audio, live, cover, karaoke, backing track, one hour.
_OTHER_VERSION_CJK = (
    "좌우음성", "라이브", "커버", "노래방", "반주", "1시간",
    "ライブ", "カバー", "歌ってみた", "弾いてみた", "カラオケ", "1時間",
)

# What an artist's own channel may add to the name.
_CHANNEL_SUFFIXES = ("", "vevo", "topic", "official", "music", "tv", "channel")


def _fold(name: str) -> str:
    """Reduce a name to lower-case words without accents and punctuation."""
    decomposed = unicodedata.normalize("NFKD", name.casefold())
    plain = "".join(c for c in decomposed if not unicodedata.combining(c))
    plain = re.sub(r"['’`]", "", plain).replace("&", " and ")
    return re.sub(r"\bver\b", "version", re.sub(r"[\W_]+", " ", plain)).strip()


def _fold_artist(name: str) -> str:
    folded = _fold(name) or name.strip().casefold()  # a name of punctuation only, such as "!!!"
    return folded[4:] if folded.startswith("the ") else folded


def _has_words(text: str, words: str) -> bool:
    return f" {words} " in f" {text} "


def _is_artist_channel(channel: str, artist: str) -> bool:
    name, wanted = _fold_artist(channel).replace(" ", ""), artist.replace(" ", "")
    return name.startswith(wanted) and name[len(wanted):] in _CHANNEL_SUFFIXES


def _readings(text: str, artist: str) -> set[str]:
    """The text, and what is left as the artist and the noise around it are taken off."""
    found: set[str] = set()
    todo = [text]
    while todo:
        text = todo.pop()
        if not text or text in found:
            continue
        found.add(text)
        words = text.split()
        if words[0] in _NOISE or words[0] == "the":
            todo.append(" ".join(words[1:]))
        if words[-1] in _NOISE:
            todo.append(" ".join(words[:-1]))
        if text.startswith(f"{artist} "):
            todo.append(text[len(artist) + 1:])
        if text.endswith(f" {artist}"):
            todo.append(text[:-len(artist) - 1])
    return found


def _names_title(video_title: str, title: str, artist: str, by_artist: bool) -> bool:
    """Whether one part of the video title, or several in a row, is the wanted title."""
    wanted = _fold(title)
    if not wanted:  # punctuation only, such as "???"
        return title.strip().casefold() in video_title.casefold()

    parts = [part for part in map(_fold, _SEPARATORS.split(video_title)) if part]
    if wanted == artist:
        # "Black Sabbath - Paranoid" names the artist, not the song of that name.
        named = sum(wanted in _readings(part, "") for part in parts)
        others = [part for part in parts if wanted not in _readings(part, "") and set(part.split()) - _NOISE]
        return named > 1 or (named == 1 and by_artist and not others)

    # A guest may be named on one side only.
    wanted_forms = {wanted, _fold(re.split(r"[(\[\s](?:feat|ft|featuring)\b", title, flags=re.IGNORECASE)[0])}
    return any(
        wanted_forms & _readings(" ".join(parts[start:end]), artist)
        for start in range(len(parts))
        for end in range(start + 1, len(parts) + 1)
    )


def _strangeness(video_title: str, title: str, artist: str, wanted_words: str, by_artist: bool) -> int:
    """
    How much of the video title the wanted names and noise do not explain.

    Returns:
        0 for nothing, 1 for extra words, and 2 when another name stands where
        the title belongs, as in "Letal (Takedown)", the Spanish "Takedown"
    """
    explained = set(wanted_words.split()) | _NOISE
    if not set(_fold(video_title).split()) - explained:
        return 0
    outside = re.sub(r"\([^)]*\)|\[[^\]]*\]", " | ", video_title)
    if (
        not re.search(r"[(\[]", title)
        and set(_fold(outside).split()) - explained
        and not _names_title(outside, title, artist, by_artist)
    ):
        return 2
    return 1


def choose_result(
    results: Sequence[Dict[str, Any]], artist: str, title: str, length_s: Optional[float] = None
) -> Optional[Dict[str, Any]]:
    """
    Pick the search result that is the wanted recording.

    Args:
        results: Search results with title, uploader and seconds, best first
        artist: Artist name
        title: Recording title
        length_s: Length of the recording, None when unknown

    Returns:
        A result whose title has no unexplained words before the others, then
        the closest in length, then the artist's own channel. None when no
        result fits
    """
    wanted_artist = _fold_artist(artist)
    wanted_words = f"{_fold(artist)} {_fold(title)}"
    fitting: List[tuple[int, int, bool, int]] = []

    for position, result in enumerate(results):
        video_title, channel = str(result["title"]), str(result["uploader"])
        seconds = result.get("seconds")
        if not seconds:  # a live stream has no length
            continue
        difference = abs(seconds - length_s) if length_s else 0
        if difference > LENGTH_TOLERANCE_S or (not length_s and seconds > MAX_LENGTH_S):
            continue

        folded = _fold(video_title)
        if any(not _has_words(wanted_words, word) for word in _OTHER_VERSION.findall(folded)):
            continue
        if any(_fold(word) in folded and _fold(word) not in wanted_words for word in _OTHER_VERSION_CJK):
            continue
        by_artist = _is_artist_channel(channel, wanted_artist)
        named_somewhere = f"{video_title} {channel}".casefold() if not _fold(artist) else ""
        if not (
            by_artist
            or _has_words(folded, wanted_artist)
            or _has_words(_fold(channel), wanted_artist)
            or wanted_artist in named_somewhere
        ):
            continue
        if not _names_title(video_title, title, wanted_artist, by_artist):
            continue
        # No list knows every word for another version, so extra words count
        # against a video. Steps of 5 seconds: a smaller difference says nothing.
        strangeness = _strangeness(video_title, title, wanted_artist, wanted_words, by_artist)
        fitting.append((strangeness, int(difference // 5), not by_artist, position))

    return results[min(fitting)[3]] if fitting else None
