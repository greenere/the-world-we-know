"""Write the atlas's MIDI pieces from their transcriptions in data/scores/ into public/audio/midi/.

Each piece becomes a Standard MIDI File with one track per instrument, named for the member of the
tradition's ensemble that plays it (data/soundscapes.json), and markers the music can stop at: `cadence` at
the end of a line, `stanza` at the end of a stanza. The files open in any MIDI editor or notation program.

    python3 scripts/make_midi.py
"""

import json
import re
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCORES = ROOT / "data" / "scores"
OUT = ROOT / "public" / "audio" / "midi"
TPQ = 480  # ticks per quarter; at 60 beats a minute a quarter is a second
LETTERS = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}


def midi_of(note: str) -> int:
    m = re.fullmatch(r"([A-G])([#b]?)(-?\d)", note)
    if not m:
        raise ValueError(note)
    return 12 * (int(m.group(3)) + 1) + LETTERS[m.group(1)] + {"#": 1, "b": -1, "": 0}[m.group(2)]


def vlq(n: int) -> bytes:
    out = [n & 0x7F]
    n >>= 7
    while n:
        out.append(0x80 | (n & 0x7F))
        n >>= 7
    return bytes(reversed(out))


class Track:
    def __init__(self, name: str, channel: int):
        self.name = name
        self.channel = channel
        self.events: list[tuple[int, int, bytes]] = []  # (tick, order, data); note-offs sort before note-ons

    def note(self, at: float, dur: float, pitch: int, velocity: int):
        a, b = round(at * TPQ), round((at + dur) * TPQ)
        self.events.append((a, 1, bytes([0x90 | self.channel, pitch, velocity])))
        self.events.append((b, 0, bytes([0x80 | self.channel, pitch, 0])))

    def marker(self, at: float, text: str):
        t = text.encode()
        self.events.append((round(at * TPQ), 2, b"\xff\x06" + vlq(len(t)) + t))

    def chunk(self) -> bytes:
        name = self.name.encode()
        body = b"\x00\xff\x03" + vlq(len(name)) + name
        last = 0
        for tick, _, data in sorted(self.events, key=lambda e: (e[0], e[1])):
            body += vlq(tick - last) + data
            last = tick
        body += b"\x00\xff\x2f\x00"
        return b"MTrk" + struct.pack(">I", len(body)) + body


def write(path: Path, tracks: list[Track], bpm: float = 60):
    tempo = Track("tempo", 0)
    us = round(60_000_000 / bpm)
    tempo.events.append((0, 0, b"\xff\x51\x03" + us.to_bytes(3, "big")))
    data = b"MThd" + struct.pack(">IHHH", 6, 1, len(tracks) + 1, TPQ) + tempo.chunk() + b"".join(t.chunk() for t in tracks)
    path.write_bytes(data)
    return len(data)


# The atlas's orchestra: an arrangement for a modern ear beneath the historical players, as a game's score
# sets a folk tune over strings and horns. It harmonises a piece with the piece's own notes only (so a
# pentatonic tune keeps its colour: no note it does not use is added), one chord to each window of time,
# and voices that chord for strings, cellos and basses, a harp, horns and timpani. `level` says how much of
# the orchestra plays: 0 none, 1 a quiet string pad and cellos, 2 adds the harp and the basses, 3 the horns
# and the timpani, 4 everything at full voice.

ORCHESTRA = ["strings", "cello", "contrabass", "harp", "horn", "timpani", "taiko"]


def chord_for(weights: dict[int, float], scale: set[int], tonic: int, history: list[int], close: int | None) -> tuple[int, list[int]]:
    """The chord (root and pitch classes) that best carries a window's melody, from the scale's own notes.
    `close` is the pitch class a phrase ends on in this window, if one does: the chord gathers to it."""
    total = sum(weights.values()) or 1
    best = None
    for root in scale:
        if (root + 7) % 12 not in scale:
            continue
        third = next((root + i for i in (4, 3) if (root + i) % 12 in scale), None)
        tones = [root, third if third is not None else next((root + i for i in (2, 5) if (root + i) % 12 in scale), root), root + 7]
        colour = next((root + i for i in (9, 2, 10) if (root + i) % 12 in scale and (root + i) % 12 not in {t % 12 for t in tones}), None)
        pcs = {t % 12 for t in tones}
        score = sum(w for pc, w in weights.items() if pc in pcs) / total
        score -= 1.2 * sum(w for pc, w in weights.items() if any((pc - t) % 12 in (1, 11) for t in pcs)) / total
        if close is not None:
            score += 0.45 if root == close == tonic else 0.25 if root == close else 0.1 if close in pcs else -0.2
        if root == tonic:
            score += 0.08
        if third is None:
            score -= 0.08
        # Keep it moving: the same chord a third time running loses its pull.
        if history[-2:] == [root, root]:
            score -= 0.3
        elif history[-1:] == [root]:
            score += 0.05
        if best is None or score > best[0]:
            best = (score, root, [t % 12 for t in tones] + ([colour % 12] if colour is not None else []))
    assert best, "no chord fits"
    return best[1], best[2]


def nearest(pc: int, near: float, low: int, high: int) -> int:
    cands = [p for p in range(low, high + 1) if p % 12 == pc]
    return min(cands, key=lambda p: abs(p - near))


def orchestra(T: dict[str, Track], melody: list[tuple[float, float, int]], windows: list[tuple[float, float, float, bool]], *, beat: float, top: int, tonic: int = 2, swell_in: float = 0.0, taiko: bool = False):
    """Arrange `melody` (start, length, pitch) for the orchestra in `windows` (start, end, level, closes a
    phrase). The string chords stay below `top`, so the historical players carry the tune above them."""
    scale = {p % 12 for _, _, p in melody}
    history: list[int] = []
    voicing: list[int] = [50, 57, 62, 66]
    horn = 60
    for k, (a, b, level, closing) in enumerate(windows):
        if level <= 0:
            continue
        weights: dict[int, float] = {}
        for at, dur, p in melody:
            o = min(b, at + dur) - max(a, at)
            if o > 0:
                weights[p % 12] = weights.get(p % 12, 0) + o * (1.5 if abs(at - a) < 1e-3 else 1)
        if not weights:
            continue
        close = None
        if closing:
            last = [p for at, dur, p in melody if a <= at < b]
            close = last[-1] % 12 if last else None
        root, pcs = chord_for(weights, scale, tonic, history, close)
        span = b - a
        v = min(1.0, 0.45 + 0.14 * level)
        # Strings: the chord spread below the tune, each voice moving as little as it can.
        new = []
        for i, pc in enumerate(pcs[:4]):
            new.append(nearest(pc, voicing[i] if i < len(voicing) else voicing[-1] + 4, top - 22, top - 2))
        new = sorted(set(new))
        for p in new:
            T["strings"].note(a + 0.02, span - 0.04, p, round(46 * v + 8 * (level - 1)))
        voicing = new + [new[-1]] * (4 - len(new))
        # Cellos on the root; basses an octave under from level 2.
        T["cello"].note(a, span - 0.03, nearest(root, 45, 38, 52), round(60 * v))
        if level >= 2:
            T["contrabass"].note(a, span - 0.03, nearest(root, 36, 28, 43), round(66 * v))
            # The harp rolls the chord up through two octaves, one note to each half beat.
            notes = sorted({nearest(pc, 55 + 4 * i, 48, 76) for i, pc in enumerate(pcs)})
            notes += [n + 12 for n in notes if n + 12 <= 84]
            step = max(0.18, beat / 2 if beat < 1.2 else beat / 3)
            t, i = a, 0
            while t < b - 0.01 and i < 16:
                T["harp"].note(t, step * 2, notes[i % len(notes)], round(58 * v))
                t += step
                i += 1
        if level >= 3:
            # Horns: one warm line on the chord's third or fifth, swelling.
            horn = nearest(pcs[1] if abs(nearest(pcs[1], horn, 53, 67) - horn) <= abs(nearest(pcs[2], horn, 53, 67) - horn) else pcs[2], horn, 53, 67)
            T["horn"].note(a + 0.05, span - 0.1, horn, round(62 * v + 6 * (level - 3)))
        if level >= 3 and closing:
            # The timpani roll into the phrase's close and strike its last chord.
            n = int(min(span, 2.2) / 0.11)
            for j in range(n):
                T["timpani"].note(b - n * 0.11 + j * 0.11, 0.1, nearest(tonic, 40, 38, 50), round(22 + 50 * j / n))
        if level >= 3 and taiko:
            every = max(2, round(0.8 / beat))
            for j in range(int(span / beat + 1e-6)):
                if j % every == 0:
                    T["taiko"].note(a + j * beat, 0.4, 41, 70 if j == 0 else 52)
        history.append(root)
    if swell_in:
        T["timpani"].note(swell_in, 0.6, nearest(tonic, 40, 38, 50), 90)


def windows_of(start: float, total: float, size: float, ends: list[float], levels) -> list[tuple[float, float, float, bool]]:
    """Windows of `size` seconds from `start`, each with its level (`levels(t)`) and whether a phrase ends in it."""
    out = []
    t = start
    while t < start + total - 1e-6:
        b = min(start + total, t + size)
        out.append((t, b, levels(t), any(t < e <= b + 1e-6 for e in ends)))
        t = b
    return out


def confucius_hymn(score: dict) -> list[Track]:
    """The temple performance as Van Aalst describes it (p. 33), one syllable at a time: the bell-chime gives
    the note, the zithers answer, the winds and the six singers take it up, and the stone-chime closes it.
    The large bell opens each line; at the end of each stanza one drum is struck three times and another
    answers, the bell-chime gives the key-note, and the next stanza begins. The tiger-box ends the hymn.

    The hymn is moved up a fourth so that its final falls on the atlas's shared tonic, D: it was sung in a
    different key each month anyway, the key-note following the moon."""
    names = ["bianzhong", "qin", "se", "xiao", "dizi", "sheng", "voices", "bianqing", "tezhong", "drum", "drum2", "yu"]
    T = tracks(names + ORCHESTRA)
    melody: list[tuple[float, float, int]] = []
    wins: list[tuple[float, float, float, bool]] = []
    # The orchestra grows through the hymn and falls back for its last stanza.
    stanza_level = [1, 2, 2, 3, 3, 2]
    up = 5
    S = 2.6  # seconds to a syllable: "very slow"
    t = 1.0
    for si, stanza in enumerate(score["stanzas"]):
        for li, line in enumerate(stanza["lines"]):
            notes = [midi_of(tok[2:]) + up for tok in line.split()]
            T["tezhong"].note(t, 3.5, notes[0] - 24, 70)
            for k, p in enumerate(notes):
                at = t + k * S
                T["bianzhong"].note(at, 2.0, p, 78)
                T["qin"].note(at + 0.3, 2.0, p - 12, 82)
                T["se"].note(at + 0.36, 2.0, p - 24, 60)
                T["xiao"].note(at + 0.55, 1.65, p - 12, 64)
                T["dizi"].note(at + 0.57, 1.6, p, 48)
                T["sheng"].note(at + 0.55, 1.65, p - 12, 52)
                T["sheng"].note(at + 0.55, 1.65, p - 5, 40)
                T["voices"].note(at + 0.55, 1.75, p - 12, 84)
                T["bianqing"].note(at + 2.25, 0.4, p - 12, 70)
                melody.append((at, S, p))
            wins += [(t, t + 2 * S, stanza_level[si], False), (t + 2 * S, t + 4 * S, stanza_level[si], True)]
            t += 4 * S
            T["bianzhong"].marker(t, "cadence")
        # The drums between stanzas, then the bell-chime gives the key-note.
        T["bianzhong"].marker(t, "stanza")
        for k in range(3):
            T["drum"].note(t + 0.4 + k * 0.9, 0.3, 48, 100)
        for k in range(3):
            T["drum2"].note(t + 3.2 + k * 0.9, 0.3, 45, 90)
        t += 6.2
        if si < len(score["stanzas"]) - 1:
            T["bianzhong"].note(t, 2.2, midi_of("A4") + up, 74)
            t += 2.8
    T["yu"].note(t + 0.3, 1.6, 60, 90)
    T["bianzhong"].marker(t + 2.4, "end")
    orchestra(T, melody, wins, beat=S, top=68)
    return list(T.values())


def parse_notes(text: str, up: int) -> list[tuple[int | None, float, bool]]:
    """`pitch:beats` notation (the same as data/soundscapes.json's tunes): (MIDI pitch or None, beats, ends a phrase)."""
    out: list[tuple[int | None, float, bool]] = []
    for tok in text.split():
        if tok == "|":
            continue
        if tok == "/":
            if out:
                out[-1] = (out[-1][0], out[-1][1], True)
            continue
        pitch, beats = tok.split(":")
        out.append((None if pitch == "r" else midi_of(pitch) + up, float(beats), False))
    return out


CHANNELS = [c for c in range(16) if c != 9]


def tracks(names: list[str]) -> dict[str, Track]:
    return {n: Track(n, CHANNELS[i % len(CHANNELS)]) for i, n in enumerate(names)}


def guiding_march(score: dict) -> list[Track]:
    """Van Aalst's band (p. 26): two each of sheng, di, xiao, yunluo gong-chimes, tou-kuan double reeds, drums
    and castanets, all on the one tune, the reeds and flutes a little apart, the gongs and drums on the beats.
    Played three times, the flutes leaping an octave the second time. Moved down a minor third, so that its
    final falls on D."""
    T = tracks(["guanzi", "dizi", "xiao", "sheng", "yunluo", "drum", "clapper"] + ORCHESTRA)
    beat = 0.78
    notes = parse_notes(score["notes"], -3)
    t = 0.6
    for rep in range(3):
        b = 0.0
        melody: list[tuple[float, float, int]] = []
        ends: list[float] = []
        for pitch, beats, end in notes:
            at = t + b * beat
            dur = beats * beat * 0.94
            if pitch is not None:
                T["guanzi"].note(at, dur, pitch, 84)
                T["dizi"].note(at + 0.01, dur, pitch + (24 if rep == 1 else 12), 60)
                T["xiao"].note(at + 0.02, dur, pitch, 54)
                T["sheng"].note(at, dur, pitch, 50)
                T["sheng"].note(at, dur, pitch + 7, 38)
                if abs(b - round(b)) < 1e-6 and round(b) % 2 == 0:
                    T["yunluo"].note(at, 1.0, pitch + 12, 62)
                melody.append((at, beats * beat, pitch))
            if end:
                T["guanzi"].marker(at + beats * beat, "cadence")
                ends.append(at + beats * beat)
            b += beats
        # The drums and castanets keep the march's slow step: drum on the first beat, castanets on the third.
        for k in range(int(b)):
            at = t + k * beat
            if k % 4 == 0:
                T["drum"].note(at, 0.3, 48, 96)
            elif k % 4 == 2:
                T["clapper"].note(at, 0.2, 76, 90)
        # The procession gathers: strings alone the first time, the full orchestra and great drums the third.
        orchestra(T, melody, windows_of(t, b * beat, 4 * beat, ends, lambda _: rep + 1.5), beat=beat, top=70, taiko=rep == 2, swell_in=t if rep == 2 else 0)
        t += b * beat + beat
        T["guanzi"].marker(t, "stanza")
    return list(T.values())


def madame_wang(score: dict) -> list[Track]:
    """A popular song as the street and the teahouse played it: the pipa, trembling its long notes, the huqin
    shadowing it, the di an octave up, the clapper on each downbeat and a wood block between. Twice through,
    the di joining the second time. Moved down a tone, so that its final falls on D."""
    T = tracks(["pipa", "huqin", "dizi", "clapper", "woodblock"] + ORCHESTRA)
    beat = 0.46
    notes = parse_notes(score["notes"], -2)
    t = 0.5
    for rep in range(2):
        b = 0.0
        melody: list[tuple[float, float, int]] = []
        ends: list[float] = []
        for pitch, beats, end in notes:
            at = t + b * beat
            dur = beats * beat * 0.95
            if pitch is not None:
                T["pipa"].note(at, dur, pitch, 92)
                T["huqin"].note(at + 0.03, dur, pitch, 66)
                if rep == 1:
                    T["dizi"].note(at, dur, pitch + 12, 50)
                melody.append((at, beats * beat, pitch))
            if end:
                T["pipa"].marker(at + beats * beat, "cadence")
                ends.append(at + beats * beat)
            b += beats
        for k in range(int(b)):
            at = t + k * beat
            (T["clapper"] if k % 2 == 0 else T["woodblock"]).note(at, 0.15, 76, 80 if k % 2 == 0 else 55)
        # A teahouse song stays intimate: strings and harp beneath it, the horns only the second time.
        orchestra(T, melody, windows_of(t, b * beat, 4 * beat, ends, lambda _: 2 + rep), beat=beat, top=66)
        t += b * beat + beat * 2
        T["pipa"].marker(t, "stanza")
    return list(T.values())


def molihua(score: dict) -> list[Track]:
    """The song as a street band of the nineteenth century would play it at a wedding: the suona on the tune,
    the sheng beneath it, drum and small cymbals on the beats and a gong at the end of each phrase. Twice
    through. Moved up a tone, so that its tonic falls on D."""
    T = tracks(["suona", "sheng", "drum", "cymbals", "gong"] + ORCHESTRA)
    beat = 0.5
    notes = parse_notes(score["notes"], 2)
    t = 0.5
    for rep in range(2):
        b = 0.0
        melody: list[tuple[float, float, int]] = []
        ends: list[float] = []
        for pitch, beats, end in notes:
            at = t + b * beat
            dur = beats * beat * 0.92
            if pitch is not None:
                T["suona"].note(at, dur, pitch + 12, 88)
                T["sheng"].note(at, dur, pitch, 46)
                T["sheng"].note(at, dur, pitch + 7, 36)
                melody.append((at, beats * beat, pitch))
            if end:
                T["gong"].note(at + beats * beat - 0.05, 2.5, 38, 70)
                T["suona"].marker(at + beats * beat, "cadence")
                ends.append(at + beats * beat)
            b += beats
        for k in range(int(b)):
            at = t + k * beat
            if k % 2 == 0:
                T["drum"].note(at, 0.2, 48, 84)
            T["cymbals"].note(at + (beat / 2 if k % 2 else 0), 0.2, 80, 50)
        # The nineteenth century's song gets the whole orchestra, building to full voice the second time.
        orchestra(T, melody, windows_of(t, b * beat, 4 * beat, ends, lambda _: 3 + rep), beat=beat, top=72, swell_in=t if rep == 1 else 0)
        t += b * beat + beat * 2
        T["suona"].marker(t, "stanza")
    return list(T.values())


def guanju(score: dict) -> list[Track]:
    """The ode as the Zhou court might have sung it, one note to each syllable and slow: the xun alone first,
    then the singers with the se plucking beneath them, then the whole ritual band (the bell-chime giving
    each note, the stone-chime closing each line, the great bell opening it), and the xun alone again to
    close. The orchestra stays far back: a breath of strings, never more than the pad and the harp."""
    T = tracks(["xun", "voices", "se", "bianzhong", "bianqing", "tezhong", "sheng", "drum", "yu"] + ORCHESTRA)
    notes = parse_notes(score["notes"], 0)
    t = 1.0
    plan = [(1.6, 0), (1.5, 1), (1.4, 2), (1.75, 1)]  # seconds a syllable, orchestra level, each time through
    for rep, (S, level) in enumerate(plan):
        melody: list[tuple[float, float, int]] = []
        wins: list[tuple[float, float, float, bool]] = []
        line_start = t
        for k, (p, beats, end) in enumerate(notes):
            at = t + k * S
            first = k % 4 == 0
            if rep in (0, 3):
                T["xun"].note(at, S * 0.92, p + 12, 70 if rep == 0 else 58)
                if first:
                    T["drum"].note(at, 0.3, 45, 60)
            elif rep == 1:
                T["voices"].note(at, S * 0.95, p, 80)
                T["se"].note(at + 0.04, S, p - 12, 66)
                T["xun"].note(at + 0.35, S * 0.6, p + 12, 34)
            else:
                if first:
                    T["tezhong"].note(at, 3.0, p - 24, 70)
                T["bianzhong"].note(at, 1.6, p + 12, 74)
                T["se"].note(at + 0.25, S, p - 12, 70)
                T["voices"].note(at + 0.4, S * 0.85, p, 84)
                T["xun"].note(at + 0.42, S * 0.8, p + 12, 52)
                T["sheng"].note(at + 0.4, S * 0.85, p, 40)
                T["sheng"].note(at + 0.4, S * 0.85, p + 7, 30)
            melody.append((at, S, p))
            if end:
                T["bianqing"].note(at + S * 0.7, 0.4, p, 64 if rep else 50)
                T["xun"].marker(at + S, "cadence")
                wins += [(line_start, line_start + 2 * S, level, False), (line_start + 2 * S, at + S, level, True)]
                line_start = at + S
        t += len(notes) * S
        orchestra(T, melody, wins, beat=S, top=64)
        # Between the verses the drum is struck three times, as in the temple.
        for k in range(3):
            T["drum"].note(t + 0.5 + k * 0.8, 0.3, 48, 70 + 8 * k)
        t += 3.2
        T["xun"].marker(t, "stanza")
    T["yu"].note(t, 1.6, 60, 80)
    T["xun"].marker(t + 2.0, "end")
    return list(T.values())


def mama_hao_mingbai(score: dict) -> list[Track]:
    """A popular air of North China set as a twentieth-century Chinese orchestra might: the erhu (the huqin)
    sings it first over the yangqin and a quiet string section, the di takes it up an octave higher the
    second time with the horns beneath, and the third time everyone plays, the strings doubling the erhu,
    the timpani rolling it home."""
    T = tracks(["huqin", "dizi", "yangqin", "pipa", "woodblock"] + ORCHESTRA)
    beat = 0.5
    notes = parse_notes(score["notes"], 0)
    t = 0.6
    for rep, level in enumerate([2, 3, 4]):
        b = 0.0
        melody: list[tuple[float, float, int]] = []
        ends: list[float] = []
        for pitch, beats, end in notes:
            at = t + b * beat
            dur = beats * beat * 0.96
            if pitch is not None:
                T["huqin"].note(at, dur, pitch, 88 if rep != 1 else 64)
                if rep >= 1:
                    T["dizi"].note(at, dur, pitch + 12, 70 if rep == 1 else 56)
                if rep == 2:
                    T["strings"].note(at, dur, pitch, 58)
                    T["pipa"].note(at + 0.01, dur, pitch - 12, 60)
                # The yangqin strikes the notes on the beat, an octave down, and rolls the long ones.
                if abs(b - round(b)) < 1e-6:
                    T["yangqin"].note(at, beat, pitch - 12, 62)
                    if beats >= 1.5:
                        for k in range(1, int(beats * 4)):
                            T["yangqin"].note(at + k * beat / 4, beat / 4, pitch - 12 + (12 if k % 2 else 0), 40)
                melody.append((at, beats * beat, pitch))
            if end:
                T["huqin"].marker(at + beats * beat, "cadence")
                ends.append(at + beats * beat)
            b += beats
        if rep == 1:
            for k in range(int(b)):
                T["woodblock"].note(t + k * beat, 0.1, 76, 44 if k % 2 else 56)
        orchestra(T, melody, windows_of(t, b * beat, 4 * beat, ends, lambda _: level), beat=beat, top=66, swell_in=t if rep == 2 else 0)
        t += b * beat + beat * 2
        T["huqin"].marker(t, "stanza")
    return list(T.values())


# China's theme through the ages. One tune, Mo Li Hua, arranged once for each era of the timeline, as a game
# scores a civilisation's theme from its ancient to its modern age: the melody stays, the instruments around
# it change. Every arrangement plays it three times with the same phrases, so the music can move from one
# age's arrangement to the next at the end of a phrase and carry on with the following one.

# Tunes too short to make a verse alone go round this many times in each verse (the same in every age, so
# that a change of age still finds the matching phrase).
PASSES = {"huayno": 3, "mbira-cycle": 3, "gallop": 3, "son": 2, "doos-ya-lellee": 2, "seikilos": 2, "call-response": 2, "dolanan": 2, "bilahari": 2, "calliope": 2, "lamban": 2, "riu-riu-chiu": 2, "claire-fontaine": 3, "stomp-dance": 2, "katajjaq": 2, "shuffle-dance": 2, "ahidus": 2, "canoe-song": 2, "tende": 2, "manikay": 2, "maraca-dance": 2, "batey-dance": 2, "paddle-song": 2}


def theme(name: str, members: list[str], beat: float, levels: list[float], play, top: int = 66, taiko: bool = False, transpose: int = 2, bars: int = 0, bed=None):
    """`play(T, rep, at, dur, pitch, on_beat, phrase_start, beats, pos)` sounds one melody note (at `pos`
    beats into its bar) in time through `rep` (0, 1, 2); the orchestra plays beneath at `levels[rep]`."""

    def arrange(score: dict) -> list[Track]:
        T = tracks(members + ORCHESTRA)
        mark = T[members[0]]
        notes = parse_notes(score["notes"], transpose)
        meter = score.get("meter", 4)
        pickup = score.get("pickup", 0)
        t = 0.6
        for rep, level in enumerate(levels):
            b = 0.0
            melody: list[tuple[float, float, int]] = []
            ends: list[float] = []
            start = True
            # A short tune goes round more than once in a verse, as players repeat it; each time after the
            # first, the instruments of the neighbouring verse take it, so the repeat changes colour.
            for k in range(PASSES.get(score.get("id", ""), 1)):
                who = rep if k % 2 == 0 else (rep + 1 if rep < len(levels) - 1 else rep - 1)
                for pitch, beats, end in notes:
                    at = t + b * beat
                    if pitch is not None:
                        play(T, who, at, beats * beat * 0.94, pitch, abs(b - round(b)) < 1e-6, start, beats, (b - pickup) % meter)
                        melody.append((at, beats * beat, pitch))
                        start = False
                    if end:
                        mark.marker(at + beats * beat, "cadence")
                        ends.append(at + beats * beat)
                        start = True
                    b += beats
            if bed:
                bed(T, rep, t, b * beat, beat, meter)
            # The harmony changes every four beats, or (`bars`) with the bar lines, a few bars at a time.
            wins = bars_of(t, b * beat, beat, meter * bars, pickup, ends, level) if bars else windows_of(t, b * beat, 4 * beat, ends, lambda _: level)
            orchestra(T, melody, wins, beat=beat, top=top, taiko=taiko and rep == 2, swell_in=t if level >= 3.5 else 0)
            t += b * beat + beat * 2
            mark.marker(t, "stanza")
        return list(T.values())

    arrange.__name__ = name
    return arrange


def _early(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    # Bronze and clay: the xun alone, then the se beneath, then the bell-chime giving each beat's note.
    T["xun"].note(at, dur, p, 74 if rep != 2 else 60)
    if rep >= 1 and on_beat:
        T["se"].note(at + 0.03, dur, p - 12, 60)
    if rep == 2 and on_beat:
        T["bianzhong"].note(at, 1.4, p + 12, 66)
    if start:
        T["drum"].note(at, 0.3, 45, 50 + 10 * rep)
        if rep == 2:
            T["tezhong"].note(at, 2.5, p - 24, 60)
    if beats >= 2:
        T["bianqing"].note(at + dur * 0.6, 0.4, p, 56)


def _classical(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    # The scholar's qin, then the xiao singing over it, then the court: se and bells.
    if rep == 0:
        T["qin"].note(at, dur, p, 86)
    else:
        T["xiao"].note(at, dur, p + 12, 70)
        if on_beat:
            T["qin"].note(at + 0.02, dur, p - 12, 68)
    if rep == 2:
        if on_beat:
            T["se"].note(at + 0.05, dur, p - 24, 52)
        if start:
            T["bianzhong"].note(at, 1.8, p + 12, 64)


def _caravans(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    # The pipa from Central Asia, trembling its long notes; the di and the sheng's chords; a frame drum.
    if rep != 1:
        T["pipa"].note(at, dur, p, 88 if rep == 0 else 70)
    if rep >= 1:
        T["dizi"].note(at, dur, p + 12, 64 if rep == 1 else 52)
    if rep >= 1 and on_beat:
        T["sheng"].note(at, dur, p, 40)
        T["sheng"].note(at, dur, p + 7, 30)
    if start or (rep == 2 and on_beat and beats >= 1):
        T["drum"].note(at, 0.25, 48, 56 + 8 * rep)


def _crossings(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    # The teahouse: huqin and pipa, the di joining, clapper and wood block keeping time.
    T["huqin"].note(at, dur, p, 84 if rep != 1 else 66)
    if rep >= 1:
        T["dizi"].note(at, dur, p + 12, 62 if rep == 1 else 50)
    if on_beat:
        T["pipa"].note(at + 0.02, dur, p - 12, 58)
        if rep >= 1:
            (T["clapper"] if start else T["woodblock"]).note(at, 0.12, 76, 60 if start else 44)


def _steam(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    # The street band: the sheng alone first, then the suona over it, drums, cymbals and a gong at each close.
    if rep == 0:
        T["sheng"].note(at, dur, p, 60)
        T["sheng"].note(at, dur, p + 7, 40)
    else:
        T["suona"].note(at, dur, p + 12, 80 if rep == 1 else 86)
        T["sheng"].note(at, dur, p, 44)
    if on_beat and rep >= 1:
        T["drum"].note(at, 0.2, 48, 70)
        T["cymbals"].note(at, 0.2, 80, 40)
    if beats >= 2 and rep >= 1:
        T["gong"].note(at + dur * 0.8, 2.5, 38, 60)


def _shared(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    # A modern Chinese orchestra: the erhu over the yangqin, the di joining, then everyone, the strings
    # doubling the erhu.
    T["huqin"].note(at, dur, p, 88 if rep != 1 else 66)
    if rep >= 1:
        T["dizi"].note(at, dur, p + 12, 70 if rep == 1 else 56)
    if rep == 2:
        T["strings"].note(at, dur, p, 56)
    if on_beat:
        T["yangqin"].note(at, 0.5, p - 12, 60)
        if beats >= 1.5:
            for k in range(1, int(beats * 4)):
                T["yangqin"].note(at + k * 0.14, 0.14, p - 12 + (12 if k % 2 else 0), 38)


# The second theme, the serious one: the Guiding March, the court's processional, from a slow procession of
# bells and drums to a modern orchestra's anthem. Moved down a minor third, so that it ends on D.

def _march_drums(T, rep, at, pos, big=False):
    if pos == 0:
        T["drum"].note(at, 0.3, 48, 74 + 6 * rep)
    elif pos == 2 and rep >= 1:
        T["drum"].note(at, 0.3, 45, 56)


def _m_early(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    # A procession of bronze: the bell-chime gives the tune, the drum walks, the xun joins, the great bell
    # opens each phrase.
    T["bianzhong"].note(at, max(dur, 1.2), p + 12, 70)
    if rep >= 1:
        T["xun"].note(at, dur, p, 60)
    if start:
        T["tezhong"].note(at, 3.0, p - 24, 66)
    if beats >= 4:
        T["bianqing"].note(at + dur * 0.5, 0.4, p, 58)
    _march_drums(T, rep, at, pos)


def _m_classical(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    # The court of the Han and Tang: the sheng's chords carrying the tune, the xiao over it, then bells.
    T["sheng"].note(at, dur, p, 56)
    T["sheng"].note(at, dur, p + 7, 40)
    if rep >= 1:
        T["xiao"].note(at, dur, p + 12, 66)
    if rep == 2 and on_beat and pos in (0, 2):
        T["bianzhong"].note(at, 1.4, p + 12, 60)
    _march_drums(T, rep, at, pos)


def _m_caravans(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    # The band Van Aalst heard: double reeds and flutes on the tune, the sheng beneath, gong-chimes, drums
    # and castanets.
    T["guanzi"].note(at, dur, p, 80)
    if rep >= 1:
        T["dizi"].note(at, dur, p + 12, 58)
        T["sheng"].note(at, dur, p, 44)
    if on_beat and pos in (0, 2):
        T["yunluo"].note(at, 1.0, p + 12, 56)
    _march_drums(T, rep, at, pos)
    if pos == 2:
        T["clapper"].note(at, 0.2, 76, 70)


def _m_crossings(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    # The Ming court: the same band, fuller, the di an octave up and the gong-chimes on every beat.
    T["guanzi"].note(at, dur, p, 76)
    T["dizi"].note(at, dur, p + 12, 56 if rep else 46)
    T["sheng"].note(at, dur, p, 44)
    T["sheng"].note(at, dur, p + 7, 32)
    if on_beat:
        T["yunluo"].note(at, 0.9, p + 12, 52)
    _march_drums(T, rep, at, pos)
    if pos == 2:
        T["clapper"].note(at, 0.2, 76, 66)


def _m_steam(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    # The procession as the nineteenth century heard it: suonas over the sheng, drums, cymbals, a gong at the
    # end of each phrase.
    T["suona"].note(at, dur, p + 12, 74 if rep == 0 else 84)
    T["sheng"].note(at, dur, p, 46)
    _march_drums(T, rep, at, pos)
    if on_beat and pos in (1, 3):
        T["cymbals"].note(at, 0.2, 80, 44)
    if beats >= 4:
        T["gong"].note(at + dur * 0.4, 2.5, 38, 66)


def _m_shared(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    # A modern orchestra's anthem: strings take the tune first with the di, then the horns, then everyone.
    if rep == 0:
        T["strings"].note(at, dur, p, 62)
        T["dizi"].note(at, dur, p + 12, 52)
    else:
        T["horn"].note(at, dur, p, 76 if rep == 1 else 84)
        T["dizi"].note(at, dur, p + 12, 56)
    if rep == 2:
        T["strings"].note(at, dur, p + 12, 60)
        T["suona"].note(at, dur, p + 12, 50)
    if pos == 0:
        T["timpani"].note(at, 0.4, 38 if p % 12 in (2, 9) else 45, 60 + 8 * rep)


# Rome's two themes through the ages of Italy: Mesomedes' Hymn to the Sun, written for Hadrian's court (the
# ceremonial one), and the Seikilos epitaph, a song carved on a grave, "while you live, shine" (the folk one).
# From the lyre and aulos of the Etruscans to the chant of the medieval church, the lutes and viols of the
# Renaissance, the opera house and the film orchestra. A historical instrument always has the tune.

def _down(pos):
    return abs(pos) < 1e-6


def _sol_early(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    T["kithara"].note(at, dur, p, 84 if rep == 0 else 60)
    if rep >= 1:
        T["tibia"].note(at, dur, p, 74)
    if rep >= 1 and _down(pos):
        T["tympanum"].note(at, 0.3, 48, 60 + 8 * rep)


def _sol_classical(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    # The emperor's hymn: the kithara, then the tibia over the water organ, then the bronze cornu.
    lead = ["kithara", "tibia", "cornu"][rep]
    T[lead].note(at, dur, p, 82)
    if rep >= 1 and _down(pos):
        T["hydraulis"].note(at, dur * 1.8, p - 12, 48)
    if rep == 2:
        T["tibia"].note(at, dur, p + 12, 52)
        if _down(pos):
            T["tympanum"].note(at, 0.3, 48, 78)
        elif on_beat:
            T["crotala"].note(at, 0.15, 76, 56)


def _sol_caravans(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    # The medieval church: singers in plain chant, then in organum (a fifth below), then with the organ and
    # bells.
    T["cantores"].note(at, dur, p, 80)
    if rep >= 1:
        T["cantores"].note(at, dur, p - 7, 60)
    if rep == 2:
        T["organum"].note(at, dur, p - 12, 46)
        if start:
            T["campane"].note(at, 2.5, p + 12, 56)


def _sol_crossings(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    # A baroque court: the recorder over the harpsichord's continuo and the viol, then the trumpet.
    T["flauto" if rep < 2 else "tromba"].note(at, dur, p + 12 if rep < 2 else p, 76)
    if on_beat:
        T["cembalo"].note(at, 0.4, p - 12, 56)
    if rep >= 1 and _down(pos):
        T["viola"].note(at, dur * 1.8, p - 24, 58)


def _sol_steam(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    # The opera house: the oboe sings it over the harp, then the strings join, then the trumpet leads.
    T["oboe" if rep < 2 else "tromba"].note(at, dur, p + 12 if rep < 2 else p, 80)
    if rep >= 1:
        T["strings"].note(at, dur, p, 52)
    if on_beat:
        T["harp"].note(at, 0.6, p - 12, 50)


def _sol_shared(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    # A film orchestra: the piano alone, then the strings and horns, then everyone.
    T["pianoforte"].note(at, dur, p + 12, 74 if rep == 0 else 60)
    if _down(pos):
        T["pianoforte"].note(at, dur * 1.5, p - 12, 50)
    if rep >= 1:
        T["strings"].note(at, dur, p, 60)
    if rep == 2:
        T["horn"].note(at, dur, p, 74)
        T["tromba"].note(at, dur, p + 12, 52)


def _seik_early(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    T["tibia" if rep == 1 else "kithara"].note(at, dur, p, 82)
    if rep == 2:
        T["tibia"].note(at, dur, p, 54)
    if rep >= 1 and _down(pos):
        T["kithara"].note(at, dur, p - 12, 50)


def _seik_classical(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    T["kithara" if rep == 0 else "tibia"].note(at, dur, p, 82)
    if rep >= 1 and on_beat:
        T["kithara"].note(at + 0.02, dur, p - 12, 56)
    if rep == 2 and _down(pos):
        T["crotala"].note(at, 0.15, 76, 50)


def _seik_caravans(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    # A jongleur's song: the vielle, then the recorder over it, then the lute and the tabor.
    T["vielle" if rep != 1 else "flauto"].note(at, dur, p + (12 if rep == 1 else 0), 78)
    if rep >= 1 and on_beat:
        T["vielle" if rep == 1 else "liuto"].note(at, dur, p - 12, 50)
    if rep == 2 and _down(pos):
        T["tympanum"].note(at, 0.25, 50, 56)


def _seik_crossings(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    T["liuto" if rep == 0 else "flauto"].note(at, dur, p + (12 if rep else 0), 80)
    if rep >= 1 and on_beat:
        T["liuto"].note(at, 0.5, p - 12, 56)
    if rep == 2 and _down(pos):
        T["viola"].note(at, dur * 1.5, p - 24, 52)
        T["cembalo"].note(at, 0.4, p, 44)


def _seik_steam(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    # A Neapolitan evening: the mandolin trembling the tune, then the oboe answering, the strings beneath.
    T["mandolino"].note(at, dur, p + 12, 84 if rep != 1 else 62)
    if rep >= 1:
        T["oboe"].note(at, dur, p, 66 if rep == 1 else 52)
    if rep == 2:
        T["strings"].note(at, dur, p, 50)


def _seik_shared(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    T["pianoforte"].note(at, dur, p + 12, 74 if rep == 0 else 58)
    if on_beat:
        T["pianoforte"].note(at, beats * 0.4, p - 12, 44)
    if rep >= 1:
        T["strings"].note(at, dur, p, 58 if rep == 1 else 66)
    if rep == 2:
        T["horn"].note(at, dur, p - 12, 60)
        T["oboe"].note(at, dur, p + 12, 50)


# Japan's two themes through its ages: Kōjō no Tsuki, Taki's solemn song of a moon over a ruined castle
# (the ceremonial one), and Sakura (the folk one). From clay flutes and the wagon zither, to gagaku's shō,
# hichiriki and ryūteki at the Heian court, the koto, shakuhachi and shamisen of Edo, the harmonium and
# school choirs of Meiji, and a film orchestra with koto and shakuhachi.

def _sho(T, at, dur, p, v=40):
    # The shō's cluster (aitake): the note with its fourth and fifth above, held.
    for i in (0, 5, 7):
        T["sho"].note(at, dur, p + i, v)


def _j_early(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    T["tsuchibue"].note(at, dur, p, 70 if rep != 1 else 52)
    if rep >= 1 and _down(pos):
        T["wagon"].note(at, dur * 1.5, p - 12, 60)
    if start:
        T["odaiko"].note(at, 0.5, 41, 50 + 8 * rep)


def _j_classical(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    T["wagon" if rep == 0 else "kagurabue"].note(at, dur, p + (12 if rep else 0), 82 if rep == 0 else 70)
    if rep >= 1 and on_beat:
        T["wagon"].note(at, 0.6, p - 12, 56)
    if rep == 2 and _down(pos):
        T["odaiko"].note(at, 0.5, 41, 64)


def _j_caravans(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    # The Heian court's gagaku: hichiriki and ryūteki on the tune, the shō's clusters, gakuso and biwa
    # marking the beats, kakko and taiko.
    T["hichiriki"].note(at, dur, p, 76)
    if rep >= 1:
        T["ryuteki"].note(at, dur, p + 12, 56)
    if _down(pos):
        _sho(T, at, dur * 2, p, 34 + 6 * rep)
        if rep >= 1:
            T["gakuso"].note(at, 0.6, p - 12, 56)
            T["biwa"].note(at + 0.05, 0.4, p - 12, 50)
    if start:
        T["odaiko"].note(at, 0.6, 41, 66)
    elif on_beat and rep == 2:
        T["kakko"].note(at, 0.1, 76, 46)


def _j_crossings(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    # Edo's sankyoku: the shakuhachi, then the koto leading, then with the shamisen.
    if rep == 0:
        T["shakuhachi"].note(at, dur, p + 12, 74)
    else:
        T["koto"].note(at, dur, p, 82)
        T["shakuhachi"].note(at, dur, p + 12, 50)
    if rep == 2 and on_beat:
        T["shamisen"].note(at + 0.02, 0.4, p, 56)


def _j_steam(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    # Meiji: a school song at the harmonium, the choir singing it, then a band's trumpet.
    T["harmonium"].note(at, dur, p, 52)
    if _down(pos):
        T["harmonium"].note(at, dur, p - 12 if p - 12 >= 55 else p - 5, 40)
    if rep >= 1:
        T["voices"].note(at, dur, p, 74)
    if rep == 2:
        T["rappa"].note(at, dur, p, 58)


def _j_shared(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    T["koto" if rep != 1 else "shakuhachi"].note(at, dur, p + (12 if rep == 1 else 0), 80 if rep != 1 else 72)
    if rep >= 1:
        T["strings"].note(at, dur, p, 54 if rep == 1 else 62)
    if rep == 2:
        T["shakuhachi"].note(at, dur, p + 12, 52)
        T["horn"].note(at, dur, p - 12, 56)


JAPAN_MEMBERS = {
    "early": ["tsuchibue", "wagon", "odaiko"],
    "classical": ["wagon", "kagurabue", "odaiko"],
    "caravans": ["hichiriki", "ryuteki", "sho", "gakuso", "biwa", "kakko", "odaiko"],
    "crossings": ["shakuhachi", "koto", "shamisen"],
    "steam": ["harmonium", "voices", "rappa"],
    "shared": ["koto", "shakuhachi", "strings", "horn"],
}
JAPAN_PLAY = {"early": _j_early, "classical": _j_classical, "caravans": _j_caravans, "crossings": _j_crossings, "steam": _j_steam, "shared": _j_shared}


# India's two themes: a Pillari gita in raga Malahari, a hymn to Ganesha and the first song every student of
# Carnatic music learns (the ceremonial one), and an old and popular svarajati in Bilahari (the folk one).
# From voices chanting over the veena, to the temple's nadaswaram and tavil, the sitar, shehnai and sarangi of
# the courts, the violin and harmonium of the nineteenth century, and a film orchestra. A tanpura sounds
# beneath them all.

def _tanpura(T, rep, start, length, beat, meter):
    """The tanpura: pa, sa, sa and the low sa, plucked evenly through each cycle of two seconds or so."""
    step = max(0.45, min(0.75, beat * meter / 4))
    t, k = start, 0
    while t < start + length - 0.1:
        T["tanpura"].note(t, step * 3, [57, 62, 62, 50][k % 4], 44 if k % 4 else 50)
        t += step
        k += 1


def _i_early(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    # The voices chant it; the veena joins, then the drum.
    T["voices"].note(at, dur, p, 76)
    if rep >= 1 and on_beat:
        T["veena"].note(at, 0.6, p - 12, 54)
    if rep == 2 and _down(pos):
        T["mridangam"].note(at, 0.2, 50, 56)


def _i_classical(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    T["veena" if rep != 1 else "venu"].note(at, dur, p + (12 if rep == 1 else 0), 82 if rep != 1 else 70)
    if rep >= 1 and on_beat:
        T["veena"].note(at, 0.5, p - 12, 50)
    if rep == 2:
        T["venu"].note(at, dur, p + 12, 50)
    if on_beat and rep >= 1:
        T["mridangam"].note(at, 0.15, 50 if _down(pos) else 62, 60 if _down(pos) else 40)


def _i_caravans(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    # The temple: nadaswaram over its drone reed (the sruti), the tavil beating.
    T["nadaswaram"].note(at, dur, p + 12, 80 if rep else 66)
    if _down(pos):
        T["sruti"].note(at, dur * 2, 62, 34)
    if on_beat:
        T["tavil"].note(at, 0.2, 48 if _down(pos) else 60, 64 if _down(pos) else 42)
    if rep == 2:
        T["veena"].note(at, dur, p, 50)


def _i_crossings(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    # A court: the sitar, then the shehnai, then the sarangi with the sitar; the tabla.
    lead = ["sitar", "shehnai", "sarangi"][rep]
    T[lead].note(at, dur, p + (12 if lead == "shehnai" else 0), 82)
    if rep == 2:
        T["sitar"].note(at, dur, p - 12, 50)
    if on_beat:
        T["tabla"].note(at, 0.12, 50 if _down(pos) else 64, 62 if _down(pos) else 40)


def _i_steam(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    # The violin that Carnatic music took up about 1800, with the harmonium and the mridangam.
    T["violin" if rep != 1 else "harmonium"].note(at, dur, p + (12 if rep != 1 else 0), 80 if rep != 1 else 66)
    if rep >= 1 and _down(pos):
        T["harmonium"].note(at, dur * 1.5, p - 12 if p - 12 >= 55 else p - 5, 40)
    if on_beat:
        T["mridangam"].note(at, 0.15, 50 if _down(pos) else 62, 58 if _down(pos) else 38)


def _i_shared(T, rep, at, dur, p, on_beat, start, beats, pos=0):
    T["sitar" if rep == 0 else "bansuri"].note(at, dur, p + (12 if rep else 0), 80 if rep == 0 else 72)
    if rep >= 1:
        T["strings"].note(at, dur, p, 52 if rep == 1 else 62)
    if rep == 2:
        T["sitar"].note(at, dur, p - 12, 50)
    if on_beat:
        T["tabla"].note(at, 0.12, 50 if _down(pos) else 64, 60 if _down(pos) else 40)


INDIA_MEMBERS = {
    "early": ["voices", "veena", "mridangam", "tanpura"],
    "classical": ["veena", "venu", "mridangam", "tanpura"],
    "caravans": ["nadaswaram", "sruti", "tavil", "veena", "tanpura"],
    "crossings": ["sitar", "shehnai", "sarangi", "tabla", "tanpura"],
    "steam": ["violin", "harmonium", "mridangam", "tanpura"],
    "shared": ["sitar", "bansuri", "strings", "tabla", "tanpura"],
}
INDIA_PLAY = {"early": _i_early, "classical": _i_classical, "caravans": _i_caravans, "crossings": _i_crossings, "steam": _i_steam, "shared": _i_shared}
LEVELS = {"early": [0, 1, 1], "classical": [1, 1, 2], "caravans": [1, 2, 2], "crossings": [1, 2, 2.5], "steam": [2, 2, 3], "shared": [2, 3, 4]}
ERA_KEYS = ["early", "classical", "caravans", "crossings", "steam", "shared"]
JAPAN_BEAT = {"kojo": [0.8, 0.72, 0.72, 0.66, 0.62, 0.62], "sakura": [0.75, 0.68, 0.7, 0.62, 0.6, 0.6]}
INDIA_BEAT = {"gita": [0.62, 0.52, 0.5, 0.48, 0.46, 0.46], "bilahari": [0.9, 0.78, 0.74, 0.72, 0.68, 0.66]}

ASIA_THEME = {}
for th, score in (("kojo", "kojo-no-tsuki"), ("sakura", "sakura")):
    for i, era in enumerate(ERA_KEYS):
        ASIA_THEME[f"{th}-{era}"] = (score, theme(f"{th}_{era}", JAPAN_MEMBERS[era], JAPAN_BEAT[th][i], LEVELS[era], JAPAN_PLAY[era], top=62, transpose=json.loads((SCORES / f"{score}.json").read_text())["transpose"], bars=1, taiko=era == "shared"))
for th, score in (("gita", "malahari-gita"), ("bilahari", "bilahari")):
    for i, era in enumerate(ERA_KEYS):
        ASIA_THEME[f"{th}-{era}"] = (score, theme(f"{th}_{era}", INDIA_MEMBERS[era], INDIA_BEAT[th][i], [min(x, 3) for x in LEVELS[era]], INDIA_PLAY[era], top=60, transpose=2, bars=1, bed=_tanpura))


# A table-driven arrangement, for the traditions added later: for each era, who leads each verse, who joins
# (from which verse), who plays the bass on the downbeats, who holds the bar's first note, and the drums.

def arranged(spec, meter: int = 4, scale: set[int] | None = None):
    """`spec`: lead: [(member, octave)] for verses 1-3; join: [(from verse, member, octave, velocity)];
    bass: (member, octave, from verse); hold: (member, octave, from verse); drums: [(member, pitch, "down" |
    "beat" | "start" | "roll" | [beats into the bar], from verse, velocity)]; respond: [(member, octave,
    velocity)], who sings every second phrase, the chorus answering the leader; pulse: [(member, from verse, velocity,
    step in beats, [semitones from the tune's note, in turn])], an ostinato under the tune (the kora's
    kumbengo); thirds: (member, from verse, velocity), the tune doubled a third below in its own scale (the
    marimba's two players)."""

    def third_below(p: int) -> int:
        if not scale:
            return p - 3
        steps = [q for q in range(p - 1, p - 6, -1) if q % 12 in scale]
        return steps[1] if len(steps) > 1 else p - 3

    phrase = [0]

    def play(T, rep, at, dur, p, on_beat, start, beats, pos=0):
        if start:
            phrase[0] += 1
        m, o = spec["lead"][rep]
        # Call and answer: every second phrase is the chorus's answer, sung by `respond` instead of the leader.
        answer = spec.get("respond") and phrase[0] % 2 == 0
        if answer:
            for rm, ro, rv in spec["respond"]:
                T[rm].note(at, dur, p + 12 * ro, rv)
        else:
            T[m].note(at, dur, p + 12 * o, 82)
        for frm, jm, jo, v in spec.get("join", []):
            if rep >= frm and jm != m and not answer:
                T[jm].note(at + 0.015, dur, p + 12 * jo, v)
        beat = dur / max(beats, 0.125) / 0.94
        if spec.get("thirds") and rep >= spec["thirds"][1]:
            tm, _, tv = spec["thirds"]
            T[tm].note(at + 0.01, dur, third_below(p + 12 * o), tv)
        for pm, frm, v, step, offsets in spec.get("pulse", []):
            if rep < frm:
                continue
            k0 = int(round(pos / step))
            for k in range(max(1, int(round(beats / step)))):
                off = offsets[(k0 + k) % len(offsets)]
                T[pm].note(at + k * step * beat, step * beat * 0.9, p + off, v - (0 if (k0 + k) % 2 == 0 else 8))
        down = abs(pos) < 1e-6
        if spec.get("bass") and rep >= spec["bass"][2] and down:
            bm, bo, _ = spec["bass"]
            T[bm].note(at, max(dur, 0.6), p + 12 * bo, 58)
        if spec.get("hold") and rep >= spec["hold"][2] and down:
            hm, ho, _ = spec["hold"]
            T[hm].note(at, dur * 2, p + 12 * ho, 40)
        # A fixed drone at each phrase's start: the throat singer's fundamental, the overtone whistling above.
        for dm, pitch, frm, v in spec.get("drone", []):
            if rep >= frm and start:
                T[dm].note(at, dur * 10, pitch, v)
        for dm, pitch, when, frm, v in spec.get("drums", []):
            if rep < frm:
                continue
            if isinstance(when, list):
                # A rhythm laid out in the bar: every stroke that falls within this note.
                for x in when:
                    for y in (x, x + meter):
                        if pos - 1e-6 <= y < pos + beats - 1e-6:
                            T[dm].note(at + (y - pos) * beat, 0.2, pitch, v if abs(x) > 1e-6 else min(127, v + 10))
            elif when == "roll":
                # A tremolo as each song begins (the Haudenosaunee rattles' roll before the beat sets in).
                if start and phrase[0] % 4 == 1:
                    for k in range(int(beats / 0.125)):
                        T[dm].note(at + k * 0.125 * beat, 0.08, pitch, v - 6 + (k % 2) * 6)
            elif (when == "down" and down) or (when == "start" and start) or (when == "beat" and on_beat and not down):
                T[dm].note(at, 0.2, pitch, v)

    return play


def members_of(spec):
    out = [m for m, _ in spec["lead"]] + [j[1] for j in spec.get("join", [])] + [r[0] for r in spec.get("respond", [])]
    out += [spec[k][0] for k in ("bass", "hold", "thirds") if spec.get(k)] + [d[0] for d in spec.get("drums", [])] + [d[0] for d in spec.get("drone", [])] + [d[0] for d in spec.get("pulse", [])]
    return list(dict.fromkeys(out))


# Europe's two themes: the processional chant Veni, veni Emmanuel (the ceremonial one) and Greensleeves (the
# folk one). From the bronze lurs and lyres of the north, the harps and crwths of the Celts, through the chant
# and organ of the medieval church, the lutes, recorders and viols of the Renaissance, the Victorian organ and
# parlour, to a film orchestra.
EUROPE = {
    "emmanuel": {
        "early": {"lead": [("lur", 0), ("lur", 0), ("lur", 0)], "join": [(1, "lyre", 0, 56)], "drums": [("drum", 45, "start", 0, 60)], "hold": ("lur", -1, 2)},
        "classical": {"lead": [("cruit", 0), ("crwth", 0), ("crwth", 0)], "join": [(1, "cruit", -1, 54), (2, "carnyx", 0, 46)], "drums": [("drum", 45, "down", 1, 56)]},
        "caravans": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(1, "voices", -1, 56), (2, "organ", -1, 44)], "hold": ("organ", -1, 1), "drums": [("bells", 74, "start", 2, 50)]},
        "crossings": {"lead": [("voices", 0), ("viol", 0), ("voices", 0)], "join": [(1, "organ", -1, 44), (2, "viol", -1, 50)], "bass": ("viol", -1, 1)},
        "steam": {"lead": [("organ", 0), ("voices", 0), ("voices", 0)], "join": [(1, "organ", -1, 46), (2, "strings", 0, 54)], "bass": ("organ", -1, 0)},
        "shared": {"lead": [("voices", 0), ("strings", 0), ("horn", 0)], "join": [(1, "voices", -1, 56), (2, "strings", 1, 56), (2, "voices", 0, 60)], "drums": [("timpani", 38, "start", 2, 66)]},
    },
    "greensleeves": {
        "early": {"lead": [("lyre", 0), ("pipe", 1), ("pipe", 1)], "join": [(1, "lyre", -1, 52)], "drums": [("drum", 48, "down", 2, 52)]},
        "classical": {"lead": [("cruit", 0), ("pipe", 1), ("crwth", 0)], "join": [(1, "cruit", -1, 52), (2, "pipe", 1, 48)], "drums": [("drum", 48, "down", 1, 50)]},
        "caravans": {"lead": [("vielle", 0), ("recorder", 1), ("vielle", 0)], "join": [(1, "lute", -1, 48), (2, "vielle", 0, 46)], "drums": [("tabor", 62, "down", 1, 54)]},
        "crossings": {"lead": [("lute", 0), ("recorder", 1), ("viol", 0)], "join": [(1, "lute", -1, 54), (2, "virginals", 0, 44)], "bass": ("viol", -1, 1)},
        "steam": {"lead": [("piano", 0), ("violin", 0), ("violin", 0)], "join": [(1, "piano", -1, 50), (2, "oboe", 1, 46)], "bass": ("piano", -2, 0)},
        "shared": {"lead": [("piano", 0), ("strings", 0), ("oboe", 1)], "join": [(1, "piano", -1, 48), (2, "strings", 0, 60), (2, "horn", -1, 52)]},
    },
}

# The maqam world's two themes, both noted by Edward Lane in Cairo in the 1830s: the chant of a poet of the
# Hilali epic (the ceremonial one) and the popular song "Doos ya lellee" (the folk one). From the lyre and
# reed pipe of Mesopotamia, the barbat, chang and ney of the Sasanian court, the oud, qanun and ney of the
# Abbasid and Andalusian golden age, the mehter's zurnas and drums, Cairo's takht with its violin, to a film
# orchestra.
MAQAM = {
    "hilali": {
        "early": {"lead": [("lyre", 0), ("zummara", 0), ("zummara", 0)], "join": [(1, "lyre", -1, 54)], "drums": [("daf", 48, "down", 1, 58)]},
        "classical": {"lead": [("barbat", 0), ("ney", 1), ("ney", 1)], "join": [(1, "barbat", -1, 54), (2, "chang", 0, 46)], "drums": [("daf", 48, "down", 1, 58), ("daf", 60, "beat", 2, 40)]},
        "caravans": {"lead": [("oud", 0), ("ney", 1), ("oud", 0)], "join": [(1, "qanun", 0, 50), (2, "ney", 1, 50)], "drums": [("darbuka", 48, "down", 0, 60), ("riq", 64, "beat", 1, 42)]},
        "crossings": {"lead": [("zurna", 1), ("zurna", 1), ("zurna", 1)], "join": [(1, "zurna", 0, 56)], "drums": [("davul", 45, "down", 0, 74), ("davul", 45, "beat", 1, 52), ("zil", 80, "beat", 2, 44)]},
        "steam": {"lead": [("oud", 0), ("violin", 0), ("violin", 0)], "join": [(1, "qanun", 0, 50), (2, "ney", 1, 50), (2, "oud", -1, 50)], "drums": [("riq", 64, "beat", 0, 44), ("darbuka", 48, "down", 0, 58)]},
        "shared": {"lead": [("oud", 0), ("strings", 0), ("horn", 0)], "join": [(1, "ney", 1, 52), (2, "strings", 0, 60), (2, "oud", -1, 50)], "drums": [("darbuka", 48, "down", 1, 56)]},
    },
    "doos": {
        "early": {"lead": [("zummara", 0), ("zummara", 0), ("lyre", 0)], "join": [(1, "lyre", -1, 52), (2, "zummara", 0, 56)], "drums": [("daf", 48, "down", 0, 56)]},
        "classical": {"lead": [("ney", 1), ("barbat", 0), ("ney", 1)], "join": [(1, "ney", 1, 48), (2, "barbat", -1, 52)], "drums": [("daf", 48, "down", 0, 56), ("daf", 60, "beat", 1, 38)]},
        "caravans": {"lead": [("oud", 0), ("qanun", 0), ("ney", 1)], "join": [(1, "oud", -1, 52), (2, "qanun", 0, 48)], "drums": [("darbuka", 48, "down", 0, 60), ("riq", 64, "beat", 0, 42)]},
        "crossings": {"lead": [("kemenche", 0), ("ney", 1), ("kemenche", 0)], "join": [(1, "oud", -1, 52), (2, "ney", 1, 48)], "drums": [("darbuka", 48, "down", 0, 58), ("riq", 64, "beat", 1, 40)]},
        "steam": {"lead": [("violin", 0), ("qanun", 0), ("violin", 0)], "join": [(1, "oud", -1, 52), (2, "qanun", 0, 48)], "drums": [("riq", 64, "beat", 0, 44), ("darbuka", 48, "down", 0, 58)]},
        "shared": {"lead": [("oud", 0), ("strings", 0), ("ney", 1)], "join": [(1, "oud", -1, 50), (2, "strings", 0, 60), (2, "horn", -1, 50)], "drums": [("darbuka", 48, "down", 0, 56), ("riq", 64, "beat", 1, 40)]},
    },
}
# The Greek world's two themes: Mesomedes' Prayer to Calliope (the ceremonial one) and a lullaby from Smyrna
# (the folk one). From the phorminx and aulos of the archaic age, the kithara and water organ, the chant and
# ison of Byzantium, the lyra, laouto and santouri of the islands, the klarino of the nineteenth century, to
# the bouzouki and a film orchestra.
GREEK = {
    "calliope": {
        "early": {"lead": [("phorminx", 0), ("aulos", 0), ("aulos", 0)], "join": [(1, "phorminx", -1, 52)], "drums": [("tympanon", 45, "start", 0, 54)]},
        "classical": {"lead": [("kithara", 0), ("aulos", 0), ("hydraulis", 0)], "join": [(1, "kithara", -1, 54), (2, "aulos", 0, 50)], "drums": [("krotala", 76, "beat", 2, 44)]},
        "caravans": {"lead": [("psaltes", 0), ("psaltes", 0), ("psaltes", 0)], "join": [(1, "psaltes", -1, 54), (2, "lyra", 0, 44)], "hold": ("psaltes", -1, 0)},
        "crossings": {"lead": [("santouri", 0), ("lyra", 0), ("zurna", 0)], "join": [(1, "laouto", -1, 52), (2, "santouri", 0, 48)], "drums": [("daouli", 45, "down", 1, 60)]},
        "steam": {"lead": [("klarino", 0), ("violi", 0), ("klarino", 0)], "join": [(1, "santouri", 0, 48), (1, "laouto", -1, 50), (2, "violi", 0, 50)], "drums": [("daouli", 45, "down", 0, 56)]},
        "shared": {"lead": [("bouzouki", 0), ("strings", 0), ("horn", 0)], "join": [(1, "bouzouki", -1, 50), (2, "strings", 0, 58), (2, "klarino", 1, 46)]},
    },
    "lullaby": {
        "early": {"lead": [("aulos", 0), ("phorminx", 0), ("aulos", 0)], "join": [(1, "phorminx", -1, 50)]},
        "classical": {"lead": [("kithara", 0), ("aulos", 0), ("kithara", 0)], "join": [(1, "kithara", -1, 50), (2, "aulos", 0, 44)]},
        "caravans": {"lead": [("lyra", 0), ("psaltes", 0), ("lyra", 0)], "join": [(1, "laouto", -1, 48)]},
        "crossings": {"lead": [("lyra", 0), ("santouri", 0), ("lyra", 0)], "join": [(1, "laouto", -1, 50), (2, "santouri", 0, 46)], "drums": [("daouli", 48, "down", 2, 50)]},
        "steam": {"lead": [("klarino", 0), ("violi", 0), ("klarino", 0)], "join": [(1, "laouto", -1, 50), (2, "santouri", 0, 46)]},
        "shared": {"lead": [("bouzouki", 0), ("strings", 0), ("klarino", 0)], "join": [(1, "bouzouki", -1, 48), (2, "strings", 0, 56), (2, "horn", -1, 48)]},
    },
}

# The Andes' two themes: Hanacpachap cussicuinin, the Quechua hymn printed in 1631 (the ceremonial one), and a
# huayno (the folk one). From the conch and clay ocarinas of Chavín, the antara panpipes and quena flutes, the
# siku and great bombo, the voices, organ and harp of the colonial church, the harp, violin and charango of the
# nineteenth century, to a film orchestra.
ANDES = {
    "hanac": {
        "early": {"lead": [("ocarina", 0), ("antara", 0), ("antara", 0)], "join": [(1, "ocarina", 0, 46)], "hold": ("pututu", -1, 2), "drums": [("tinya", 48, "start", 0, 54)]},
        "classical": {"lead": [("antara", 0), ("quena", 1), ("antara", 0)], "join": [(1, "antara", 0, 46), (2, "quena", 1, 44)], "drums": [("wankara", 45, "down", 1, 58)]},
        "caravans": {"lead": [("siku", 0), ("quena", 1), ("siku", 0)], "join": [(1, "quena", 1, 46)], "hold": ("pututu", -1, 2), "drums": [("bombo", 45, "down", 0, 60)]},
        "crossings": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(0, "arpa", -1, 56), (1, "organ", -1, 52), (2, "violin", 0, 50)], "hold": ("organ", -1, 0)},
        "steam": {"lead": [("arpa", 0), ("violin", 0), ("quena", 1)], "join": [(1, "arpa", -1, 50), (2, "violin", 0, 48)], "drums": [("bombo", 45, "down", 1, 52)]},
        "shared": {"lead": [("quena", 1), ("strings", 0), ("horn", 0)], "join": [(1, "charango", 0, 46), (2, "strings", 0, 58), (2, "quena", 1, 46)], "drums": [("bombo", 45, "down", 1, 54)]},
    },
    "huayno": {
        "early": {"lead": [("antara", 0), ("ocarina", 0), ("antara", 0)], "join": [(1, "antara", 0, 46)], "drums": [("tinya", 48, "down", 0, 56)]},
        "classical": {"lead": [("quena", 1), ("antara", 0), ("quena", 1)], "join": [(1, "quena", 1, 44)], "drums": [("wankara", 45, "down", 0, 58)]},
        "caravans": {"lead": [("siku", 0), ("quena", 1), ("siku", 0)], "join": [(2, "quena", 1, 44)], "drums": [("bombo", 45, "down", 0, 60), ("tinya", 60, "beat", 1, 40)]},
        "crossings": {"lead": [("charango", 0), ("quena", 1), ("arpa", 0)], "join": [(1, "charango", 0, 48), (2, "violin", 0, 44)], "drums": [("bombo", 45, "down", 0, 56)]},
        "steam": {"lead": [("violin", 0), ("arpa", 0), ("charango", 0)], "join": [(1, "arpa", -1, 50), (2, "quena", 1, 44)], "drums": [("bombo", 45, "down", 0, 56)]},
        "shared": {"lead": [("quena", 1), ("charango", 0), ("strings", 0)], "join": [(1, "arpa", -1, 48), (2, "quena", 1, 46), (2, "horn", -1, 46)], "drums": [("bombo", 45, "down", 0, 54)]},
    },
}
GREEK_BEAT = {"calliope": [0.72, 0.65, 0.7, 0.62, 0.6, 0.6], "lullaby": [0.9, 0.85, 0.82, 0.78, 0.75, 0.72]}
ANDES_BEAT = {"hanac": [0.8, 0.72, 0.68, 0.65, 0.6, 0.6], "huayno": [0.5, 0.46, 0.44, 0.42, 0.4, 0.4]}

# The gamelan of Java and its neighbours: a ladrang in pelog (the ceremonial theme) and a dolanan song in
# slendro (the folk one), both composed for the atlas in those styles. The colotomic instruments mark the
# cycle by where a beat falls in it: the great gong closes each gongan, the kenong each quarter of it, the
# kempul and kethuk between; the saron pair (a few cents apart, so they shimmer) plays the core melody, the
# peking doubles every beat, the bonang answers off the beat, the gender and gambang elaborate below and
# above, the suling and rebab float over the top and the sindhen sings. From the Dong Son bronze drums and
# bamboo of the early kingdoms to the full court gamelan, keroncong, and a film orchestra.

def gamelan(spec, cycle):
    """`spec`: lead: [(member, octave)] for each verse; layers: {member: from verse}; `cycle`: beats in a gongan."""
    has = lambda name, rep: name in spec["layers"] and rep >= spec["layers"][name]

    def play(T, rep, at, dur, p, on_beat, start, beats, pos=0):
        beat = dur / max(beats, 0.25) / 0.94
        m, o = spec["lead"][rep]
        T[m].note(at, dur, p + 12 * o, 80)
        if has("saron", rep):
            T["saron"].note(at, max(dur, beat), p, 72)
            T["saron2"].note(at + 0.01, max(dur, beat), p, 58)
        if has("peking", rep):
            for k in range(max(1, int(round(beats * 2)))):
                T["peking"].note(at + k * beat / 2, beat / 2, p + 12, 46 if k % 2 else 54)
        if has("bonang", rep) and beats >= 0.99:
            T["bonang"].note(at + beat / 2, beat / 2, p + 12, 50)
        if has("gender", rep):
            T["gender"].note(at, dur * 1.6, p - 12 if p - 12 >= 53 else p, 44)
        if has("gambang", rep):
            for k in range(max(1, int(round(beats * 4)))):
                T["gambang"].note(at + k * beat / 4, beat / 4, p + (12 if k % 2 else 0), 40)
        if has("rebab", rep):
            T["rebab"].note(at, dur, p + 12, 48)
        if has("sindhen", rep):
            T["sindhen"].note(at, dur, p, 60)
        if has("suling", rep) and start:
            T["suling"].note(at + beat * 0.5, beat * 3, p + 12, 52)
        # The colotomic part: where in the gongan this beat falls.
        b = int(round(pos)) % cycle
        q = cycle // 4
        gong = "nekara" if "nekara" in spec["layers"] else "gong"
        if has(gong, rep) and b == cycle - 1:
            T[gong].note(at + dur * 0.9, 4.0, 38, 90)
        if has("kenong", rep) and (b + 1) % q == 0:
            T["kenong"].note(at, 1.5, p, 56)
        if has("kempul", rep) and b % q == q // 2 - 1 and b != cycle - 1:
            T["kempul"].note(at, 1.5, p - 12, 54)
        if has("kethuk", rep) and b % 2 == 0:
            T["kethuk"].note(at + beat / 2, 0.1, 60, 40)
        if has("kendang", rep):
            T["kendang"].note(at, 0.15, 48 if b % 4 == 0 else 60, 58 if b % 4 == 0 else 36)

    return play


GAMELAN = {
    "gending": {
        "early": {"lead": [("suling", 1), ("suling", 1), ("angklung", 0)], "layers": {"nekara": 0, "angklung": 1, "kendang": 2}},
        "classical": {"lead": [("suling", 1), ("saron", 0), ("saron", 0)], "layers": {"nekara": 0, "saron": 1, "kendang": 1, "suling": 2}},
        "caravans": {"lead": [("saron", 0), ("saron", 0), ("saron", 0)], "layers": {"saron": 0, "gong": 0, "kenong": 0, "kendang": 1, "kempul": 1, "suling": 2}},
        "crossings": {"lead": [("saron", 0), ("saron", 0), ("saron", 0)], "layers": {"saron": 0, "gong": 0, "kenong": 0, "kempul": 0, "kethuk": 0, "kendang": 0, "peking": 1, "bonang": 1, "gender": 1, "suling": 2, "rebab": 2}},
        "steam": {"lead": [("saron", 0), ("saron", 0), ("saron", 0)], "layers": {"saron": 0, "gong": 0, "kenong": 0, "kempul": 0, "kethuk": 0, "kendang": 0, "peking": 0, "bonang": 1, "gender": 1, "rebab": 1, "gambang": 2, "sindhen": 2}},
        "shared": {"lead": [("saron", 0), ("strings", 0), ("saron", 0)], "layers": {"saron": 0, "gong": 0, "kenong": 0, "kempul": 0, "kethuk": 0, "kendang": 0, "peking": 1, "bonang": 1, "gender": 0, "suling": 1, "sindhen": 2, "rebab": 2}},
    },
    "dolanan": {
        "early": {"lead": [("suling", 0), ("angklung", 0), ("suling", 0)], "layers": {"nekara": 0, "angklung": 1, "kendang": 1}},
        "classical": {"lead": [("suling", 0), ("saron", 0), ("suling", 0)], "layers": {"nekara": 0, "saron": 1, "kendang": 0}},
        "caravans": {"lead": [("suling", 0), ("saron", 0), ("suling", 0)], "layers": {"saron": 1, "gong": 0, "kenong": 0, "kendang": 0, "peking": 2}},
        "crossings": {"lead": [("sindhen", 0), ("suling", 0), ("sindhen", 0)], "layers": {"saron": 0, "gong": 0, "kenong": 0, "kempul": 0, "kendang": 0, "peking": 1, "bonang": 1, "gambang": 2}},
        "steam": {"lead": [("biola", 0), ("keroncong", 0), ("biola", 0)], "layers": {"keroncong": 1, "gong": 0, "kendang": 0, "suling": 2}},
        "shared": {"lead": [("sindhen", 0), ("suling", 0), ("strings", 0)], "layers": {"saron": 0, "gong": 0, "kenong": 0, "kendang": 0, "peking": 1, "gambang": 1, "sindhen": 2}},
    },
}
GAMELAN_MEMBERS = ["suling", "angklung", "nekara", "saron", "saron2", "peking", "bonang", "gender", "gambang", "kenong", "kempul", "gong", "kethuk", "kendang", "rebab", "sindhen", "biola", "keroncong", "strings"]
GAMELAN_BEAT = {"gending": [1.0, 0.92, 0.85, 0.8, 0.78, 0.75], "dolanan": [0.62, 0.58, 0.56, 0.54, 0.52, 0.5]}


# Mbira: a cycle in the manner of mbira dzavadzimu music (the ceremonial theme) and a call-and-response song
# (the folk one), composed for the atlas. The second mbira interlocks a pulse behind the first; the hosho
# shakes in threes; the ngoma drum marks the beat. From voices, clapping and the kudu horn, the karimba, the
# mbira of Great Zimbabwe and the Mutapa court, the xylophones of the south, to a modern band and orchestra.

def mbira(spec):
    has = lambda name, rep: name in spec["layers"] and rep >= spec["layers"][name]

    def play(T, rep, at, dur, p, on_beat, start, beats, pos=0):
        beat = dur / max(beats, 0.25) / 0.94
        m, o = spec["lead"][rep]
        T[m].note(at, dur, p + 12 * o, 80)
        if has("mbira2", rep):
            # Kutsinhira: the same falling line a pulse behind, the two weaving into one.
            T["mbira2"].note(at + beat * 0.5, dur, p + (12 if spec.get("high2") else 0), 58)
        if has("voices", rep) and m != "voices":
            T["voices"].note(at, dur, p, 50)
        pulses = max(1, int(round(beats * 2)))
        for k in range(pulses):
            t = at + k * beat / 2
            n = int(round((pos * 2 + k))) % 3
            if has("hosho", rep):
                T["hosho"].note(t, 0.08, 70, 52 if n == 0 else 34)
            if has("clap", rep) and n == 0:
                T["clap"].note(t, 0.1, 76, 50)
            if has("ngoma", rep) and n == 0:
                T["ngoma"].note(t, 0.2, 45 if int(round(pos * 2 + k)) % 6 == 0 else 50, 60)
        if has("kudu", rep) and start:
            T["kudu"].note(at, beat * 3, p - 12, 50)
        if has("marimba", rep):
            T["marimba"].note(at, dur, p - 12, 54)
        if has("guitar", rep):
            T["guitar"].note(at + beat * 0.25, dur * 0.6, p, 46)

    return play


MBIRA = {
    "cycle": {
        "early": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "layers": {"clap": 0, "kudu": 1, "hosho": 2}},
        "classical": {"lead": [("karimba", 1), ("karimba", 1), ("voices", 0)], "layers": {"clap": 0, "hosho": 1, "voices": 2}},
        "caravans": {"lead": [("mbira", 0), ("mbira", 0), ("mbira", 0)], "layers": {"hosho": 0, "mbira2": 1, "ngoma": 1, "kudu": 2}},
        "crossings": {"lead": [("mbira", 0), ("mbira", 0), ("mbira", 0)], "layers": {"hosho": 0, "mbira2": 0, "ngoma": 1, "voices": 2}},
        "steam": {"lead": [("mbira", 0), ("mbira", 0), ("voices", 0)], "layers": {"hosho": 0, "mbira2": 0, "ngoma": 0, "marimba": 1}},
        "shared": {"lead": [("mbira", 0), ("guitar", 0), ("mbira", 0)], "layers": {"hosho": 0, "mbira2": 0, "ngoma": 0, "marimba": 1, "guitar": 1, "voices": 2}, "high2": True},
    },
    "song": {
        "early": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "layers": {"clap": 0, "ngoma": 1}},
        "classical": {"lead": [("voices", 0), ("karimba", 1), ("voices", 0)], "layers": {"clap": 0, "ngoma": 1}},
        "caravans": {"lead": [("voices", 0), ("mbira", 0), ("voices", 0)], "layers": {"hosho": 0, "ngoma": 0, "mbira2": 1}},
        "crossings": {"lead": [("voices", 0), ("marimba", 0), ("voices", 0)], "layers": {"hosho": 0, "ngoma": 0, "clap": 1, "marimba": 2}},
        "steam": {"lead": [("voices", 0), ("mbira", 0), ("voices", 0)], "layers": {"hosho": 0, "ngoma": 0, "mbira2": 1, "marimba": 2}},
        "shared": {"lead": [("voices", 0), ("guitar", 0), ("voices", 0)], "layers": {"hosho": 0, "ngoma": 0, "marimba": 0, "guitar": 1, "clap": 2}},
    },
}
MBIRA_MEMBERS = ["voices", "karimba", "mbira", "mbira2", "hosho", "clap", "ngoma", "kudu", "marimba", "guitar"]
MBIRA_BEAT = {"cycle": [0.5, 0.46, 0.42, 0.4, 0.4, 0.38], "song": [0.62, 0.58, 0.55, 0.52, 0.5, 0.5]}

# The steppe's two themes, composed for the atlas: a long song (the ceremonial one) and a galloping short song
# (the folk one), over the throat singer's drone (khöömei) and its whistled overtone (sygyt). From voices and
# drone alone, the tovshuur lute, the morin khuur horse-head fiddle and limbe flute of the Mongol empire, the
# yatga zither and khuuchir fiddle, to a film orchestra.
KHOOMEI = [("khoomei", 50, 0, 46), ("sygyt", 86, 2, 30)]
STEPPE = {
    "urtyn": {
        "early": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "drone": KHOOMEI, "drums": [("drum", 45, "start", 1, 50)]},
        "classical": {"lead": [("tovshuur", 0), ("voices", 0), ("voices", 0)], "join": [(1, "tovshuur", -1, 50)], "drone": KHOOMEI},
        "caravans": {"lead": [("morin", 0), ("voices", 0), ("morin", 0)], "join": [(1, "limbe", 1, 46), (2, "tovshuur", -1, 48)], "drone": KHOOMEI, "drums": [("drum", 45, "start", 0, 54)]},
        "crossings": {"lead": [("morin", 0), ("limbe", 1), ("voices", 0)], "join": [(1, "yatga", -1, 50), (2, "morin", 0, 48)], "drone": KHOOMEI},
        "steam": {"lead": [("voices", 0), ("morin", 0), ("morin", 0)], "join": [(0, "yatga", -1, 46), (1, "limbe", 1, 44), (2, "khuuchir", 1, 40)], "drone": KHOOMEI},
        "shared": {"lead": [("morin", 0), ("strings", 0), ("horn", 0)], "join": [(1, "limbe", 1, 46), (2, "morin", 0, 56), (2, "voices", 0, 50)], "drone": KHOOMEI},
    },
    "gallop": {
        "early": {"lead": [("tovshuur", 0), ("voices", 0), ("tovshuur", 0)], "drums": [("drum", 48, "down", 0, 58), ("hooves", 72, "beat", 1, 40)]},
        "classical": {"lead": [("tovshuur", 0), ("tovshuur", 0), ("limbe", 1)], "join": [(1, "tovshuur", -1, 48)], "drums": [("drum", 48, "down", 0, 58), ("hooves", 72, "beat", 0, 40)]},
        "caravans": {"lead": [("morin", 0), ("limbe", 1), ("morin", 0)], "join": [(1, "tovshuur", -1, 50)], "drums": [("drum", 48, "down", 0, 60), ("hooves", 72, "beat", 1, 42)]},
        "crossings": {"lead": [("morin", 0), ("khuuchir", 0), ("morin", 0)], "join": [(1, "yatga", -1, 48), (2, "limbe", 1, 44)], "drums": [("hooves", 72, "beat", 0, 42)]},
        "steam": {"lead": [("morin", 0), ("yatga", 0), ("morin", 0)], "join": [(1, "limbe", 1, 44), (2, "khuuchir", 0, 44)], "drums": [("drum", 48, "down", 0, 54), ("hooves", 72, "beat", 1, 40)]},
        "shared": {"lead": [("morin", 0), ("strings", 0), ("morin", 0)], "join": [(1, "yatga", -1, 48), (2, "strings", 0, 56), (2, "horn", -1, 46)], "drums": [("drum", 48, "down", 0, 58), ("hooves", 72, "beat", 0, 42)]},
    },
}

# The Mexica's two themes, composed for the atlas: a temple song (the ceremonial one) and a son (the folk one).
# From the Olmec clay ocarinas and turtle-shell drums, the flutes of Teotihuacan, the huehuetl drum, the
# two-toned teponaztli slit drum, rattles and the conch of the Toltecs and the Mexica, to the colonial son's
# vihuela, harp and violin, the jarana and guitarrón, and mariachi trumpets.
MEXICA = {
    "teo": {
        "early": {"lead": [("ocarina", 0), ("ocarina", 0), ("tlapitzalli", 0)], "hold": ("atecocolli", -1, 1), "drums": [("ayotl", 76, "down", 0, 50), ("ayacachtli", 70, "beat", 1, 36)]},
        "classical": {"lead": [("tlapitzalli", 0), ("ocarina", 0), ("tlapitzalli", 0)], "hold": ("atecocolli", -1, 2), "drums": [("huehuetl", 45, "down", 0, 60), ("ayacachtli", 70, "beat", 1, 36)]},
        "caravans": {"lead": [("tlapitzalli", 0), ("cantores", 0), ("tlapitzalli", 0)], "join": [(1, "ocarina", 0, 44)], "hold": ("atecocolli", -1, 1), "drums": [("huehuetl", 45, "down", 0, 62), ("teponaztli", 50, "beat", 0, 54), ("teponaztli", 57, "start", 1, 60)]},
        "crossings": {"lead": [("cantores", 0), ("tlapitzalli", 0), ("cantores", 0)], "join": [(1, "tlapitzalli", 0, 46), (2, "ocarina", 0, 44)], "hold": ("atecocolli", -1, 0), "drums": [("huehuetl", 45, "down", 0, 66), ("teponaztli", 50, "beat", 0, 56), ("teponaztli", 57, "start", 0, 62), ("ayacachtli", 70, "beat", 1, 40)]},
        "steam": {"lead": [("cantores", 0), ("arpa", 0), ("cantores", 0)], "join": [(1, "arpa", -1, 50), (2, "violin", 0, 46)], "drums": [("huehuetl", 45, "down", 0, 54), ("teponaztli", 50, "beat", 1, 44)]},
        "shared": {"lead": [("tlapitzalli", 0), ("strings", 0), ("horn", 0)], "join": [(1, "cantores", 0, 50), (2, "strings", 0, 58)], "hold": ("atecocolli", -1, 2), "drums": [("huehuetl", 45, "down", 0, 60), ("teponaztli", 50, "beat", 0, 50)]},
    },
    "son": {
        "early": {"lead": [("ocarina", 0), ("tlapitzalli", 0), ("ocarina", 0)], "drums": [("ayacachtli", 70, "beat", 0, 40), ("ayotl", 76, "down", 0, 50)]},
        "classical": {"lead": [("tlapitzalli", 0), ("ocarina", 0), ("tlapitzalli", 0)], "drums": [("huehuetl", 45, "down", 0, 52), ("ayacachtli", 70, "beat", 0, 40)]},
        "caravans": {"lead": [("tlapitzalli", 0), ("tlapitzalli", 0), ("ocarina", 0)], "join": [(1, "ocarina", 0, 44)], "drums": [("huehuetl", 45, "down", 0, 54), ("teponaztli", 50, "beat", 1, 46)]},
        "crossings": {"lead": [("vihuela", 0), ("violin", 0), ("arpa", 0)], "join": [(1, "vihuela", -1, 50), (2, "violin", 0, 46)], "bass": ("guitarron", -1, 1)},
        "steam": {"lead": [("arpa", 0), ("jarana", 0), ("violin", 0)], "join": [(0, "jarana", -1, 48), (1, "arpa", -1, 50), (2, "violin", 0, 46)], "bass": ("guitarron", -1, 0)},
        "shared": {"lead": [("trompeta", 0), ("violin", 0), ("trompeta", 0)], "join": [(0, "jarana", -1, 50), (1, "violin", 0, 52), (2, "strings", 0, 52)], "bass": ("guitarron", -1, 0)},
    },
}
STEPPE_BEAT = {"urtyn": [1.0, 0.95, 0.9, 0.85, 0.82, 0.8], "gallop": [0.5, 0.46, 0.44, 0.42, 0.4, 0.4]}
MEXICA_BEAT = {"teo": [0.8, 0.75, 0.72, 0.68, 0.64, 0.62], "son": [0.5, 0.46, 0.44, 0.42, 0.4, 0.38]}

# The Maya's two themes, composed for the atlas: a dance of the tun and trumpets (the ceremonial one, in the
# manner of the Rabinal Achí, the dance-drama the K'iche' still perform to the slit drum and trumpets) and a son
# for marimba (the folk one). From clay ocarinas, turtle shells and the conch, the long trumpets, drums and
# rattles of the Bonampak murals, the tun slit drum of the Postclassic, the chirimía shawm and tun of the
# colonial cofradías, to the marimba of the nineteenth century and the double marimba with an orchestra.
TUN = [("tun", 50, [0, 2], 0, 62), ("tun", 57, [1, 1.5, 3], 0, 50)]
RATTLES4 = ("rattles", 70, [0, 0.5, 1, 1.5, 2, 2.5, 3, 3.5], 1, 30)
MAYA = {
    "tun": {
        "early": {"lead": [("ocarina", 0), ("ocarina", 0), ("ocarina", 0)], "drone": [("hub", 50, 1, 44)], "drums": [("turtle", 76, [1, 3], 0, 46), RATTLES4]},
        "classical": {"lead": [("ocarina", 0), ("trumpets", 0), ("trumpets", 0)], "join": [(2, "ocarina", 1, 40)], "drone": [("hub", 50, 0, 44)], "drums": [("kayum", 45, [0, 2], 0, 58), ("turtle", 76, [1, 3], 0, 44), RATTLES4]},
        "caravans": {"lead": [("chul", 0), ("voices", 0), ("trumpets", 0)], "join": [(1, "chul", 0, 44)], "drone": [("hub", 50, 1, 44)], "drums": TUN + [RATTLES4]},
        "crossings": {"lead": [("chirimia", 0), ("chirimia", 0), ("voices", 0)], "join": [(1, "voices", -1, 48), (2, "chirimia", 0, 44)], "drums": TUN + [("kayum", 45, [0], 1, 54)]},
        "steam": {"lead": [("marimba", 0), ("chirimia", 0), ("marimba", 0)], "join": [(1, "marimba", 0, 50)], "bass": ("marimba", -1, 0), "drums": TUN},
        "shared": {"lead": [("marimba", 0), ("strings", 0), ("horn", 0)], "join": [(1, "chirimia", 0, 42), (2, "marimba", 0, 56)], "bass": ("marimba", -1, 0), "drone": [("hub", 50, 2, 40)], "drums": [(d, p, w, 1, v) for d, p, w, _, v in TUN]},
    },
    "son": {
        "early": {"lead": [("ocarina", 0), ("chul", 0), ("ocarina", 0)], "drums": [("rattles", 70, [0, 2, 3, 5], 0, 34), ("turtle", 76, [0, 3], 1, 44)]},
        "classical": {"lead": [("chul", 0), ("ocarina", 0), ("chul", 0)], "drums": [("kayum", 45, [0, 3], 0, 52), ("rattles", 70, [0, 2, 3, 5], 0, 32)]},
        "caravans": {"lead": [("chul", 0), ("voices", 0), ("chul", 0)], "join": [(1, "ocarina", 0, 42)], "drums": [("tun", 50, [0], 0, 58), ("tun", 57, [3, 5], 0, 48), ("rattles", 70, [0, 2, 3, 5], 1, 32)]},
        "crossings": {"lead": [("chirimia", 0), ("chul", 0), ("chirimia", 0)], "drums": [("tun", 50, [0], 0, 58), ("tun", 57, [3, 5], 0, 48), ("kayum", 45, [0, 3], 1, 50)]},
        "steam": {"lead": [("marimba", 0), ("marimba", 0), ("marimba", 0)], "thirds": ("marimba", 0, 52), "bass": ("marimba", -1, 0), "join": [(2, "chirimia", 0, 40)]},
        "shared": {"lead": [("marimba", 0), ("marimba", 0), ("strings", 0)], "thirds": ("marimba", 0, 50), "bass": ("marimba", -1, 0), "join": [(1, "marimba", 1, 44), (2, "horn", -1, 44)], "drums": [("rattles", 70, [0, 2, 3, 5], 1, 30)]},
    },
}

# Ethiopia's two themes, composed for the atlas: a chant of the church in the manner of the zema of St Yared
# (the ceremonial one, in the ambassel mode), sung by the debtera to the kebero drum and the tsenatsel sistrum,
# and a song of longing in the tizita mode (the folk one), in the 6/8 lilt of the highlands. From voices and
# drum, the krar lyre and washint flute of Aksum, the begena's buzzing low lyre and the masenqo fiddle of the
# Christian kingdom and Gondar, the azmari minstrels, to Addis Ababa's Ethio-jazz of vibraphone and saxophone.
KEBERO4 = [("kebero", 45, [0, 2], 0, 60), ("atamo", 60, [1.5, 3], 1, 44)]
SISTRUM = ("tsenatsel", 80, [1, 3], 1, 44)
SIX = [("kebero", 45, [0, 3], 0, 58), ("atamo", 60, [2, 4, 5], 0, 44)]
ETHIOPIA = {
    "zema": {
        "early": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(1, "krar", -1, 46)], "drums": [("kebero", 45, [0], 0, 56), ("clap", 76, [1, 3], 1, 38)]},
        "classical": {"lead": [("krar", 0), ("voices", 0), ("washint", 0)], "join": [(1, "krar", -1, 48), (2, "voices", 0, 50)], "drums": [("kebero", 45, [0, 2], 0, 56)]},
        "caravans": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(1, "begena", -1, 54), (2, "voices", -1, 46)], "drums": KEBERO4 + [SISTRUM]},
        "crossings": {"lead": [("voices", 0), ("masenqo", 0), ("voices", 0)], "join": [(0, "begena", -1, 52), (1, "voices", -1, 46), (2, "washint", 0, 42)], "drums": KEBERO4 + [SISTRUM]},
        "steam": {"lead": [("masenqo", 0), ("voices", 0), ("krar", 0)], "join": [(0, "begena", -1, 50), (1, "krar", -1, 46), (2, "masenqo", 0, 44)], "drums": KEBERO4 + [SISTRUM]},
        "shared": {"lead": [("voices", 0), ("strings", 0), ("horn", 0)], "join": [(0, "begena", -1, 50), (2, "voices", 0, 54)], "drums": KEBERO4 + [SISTRUM]},
    },
    "tizita": {
        "early": {"lead": [("voices", 0), ("washint", 0), ("voices", 0)], "drums": [("kebero", 45, [0, 3], 0, 54), ("clap", 76, [2, 5], 1, 38)]},
        "classical": {"lead": [("krar", 0), ("washint", 0), ("krar", 0)], "join": [(1, "krar", -1, 46)], "drums": SIX},
        "caravans": {"lead": [("washint", 0), ("krar", 0), ("washint", 0)], "join": [(1, "masenqo", 0, 40), (2, "krar", -1, 46)], "drums": SIX},
        "crossings": {"lead": [("masenqo", 0), ("washint", 0), ("masenqo", 0)], "join": [(1, "krar", -1, 48), (2, "krar", -1, 46)], "drums": SIX},
        "steam": {"lead": [("masenqo", 0), ("krar", 0), ("voices", 0)], "join": [(0, "krar", -1, 48), (2, "masenqo", 0, 46)], "drums": SIX + [("clap", 76, [2, 5], 2, 36)]},
        "shared": {"lead": [("sax", 0), ("vibes", 0), ("sax", 0)], "join": [(1, "sax", -1, 42), (2, "vibes", 1, 40), (2, "trumpet", 0, 38)], "bass": ("piano", -2, 0), "drums": [("kebero", 45, [0, 3], 0, 56), ("atamo", 60, [2, 5], 0, 40), ("hat", 84, [0, 1, 2, 3, 4, 5], 1, 22)]},
    },
}

# West Africa's two themes, composed for the atlas in the manner of the Mande griots (jeliw): a praise song
# (fasa) in the kora's sauta tuning (the ceremonial one) and a dance for the drums in 12/8 (the folk one). From
# voices, clapping and the bolon bass harp, the ngoni lute of the Niger towns, the balafon of the Mali empire
# (the Sosso Bala, kept since the thirteenth century), the kora of Kaabu with its running ostinato, to the
# guitar bands of the twentieth century and an orchestra.
KUMBENGO = ("kora", 0, 44, 0.5, [-12, -5, -12, -7])
BELL12 = ("bell", 84, [0, 2, 4, 5, 7, 9, 11], 1, 40)
DJEMBE = ("djembe", 60, [0, 2, 3, 6, 8, 9], 0, 50)
DUNDUN = ("dundun", 45, [0, 7], 1, 56)
SHAKER12 = ("shaker", 70, list(range(12)), 2, 24)
GRIOT = {
    "fasa": {
        "early": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(1, "bolon", -1, 50)], "drums": [("tama", 50, [0, 1.5, 2.5], 0, 50), ("clap", 76, [1, 3], 1, 38)]},
        "classical": {"lead": [("ngoni", 0), ("voices", 0), ("ngoni", 0)], "join": [(1, "ngoni", -1, 46)], "bass": ("bolon", -1, 2), "drums": [("tama", 50, [0, 1.5, 2.5], 0, 50), ("shaker", 70, [0.5, 1.5, 2.5, 3.5], 1, 28)]},
        "caravans": {"lead": [("balafon", 0), ("voices", 0), ("balafon", 0)], "join": [(1, "balafon", -1, 48), (2, "ngoni", 0, 42)], "drums": [("dundun", 45, [0, 2.5], 0, 56), ("tama", 50, [1.5], 0, 46), ("shaker", 70, [0.5, 1.5, 2.5, 3.5], 1, 28)]},
        "crossings": {"lead": [("kora", 0), ("voices", 0), ("kora", 0)], "pulse": [KUMBENGO], "join": [(2, "balafon", 0, 42)], "drums": [("tama", 50, [0, 1.5, 2.5], 1, 46)]},
        "steam": {"lead": [("kora", 0), ("voices", 0), ("kora", 0)], "pulse": [KUMBENGO], "join": [(1, "balafon", -1, 44), (2, "ngoni", 0, 42)], "bass": ("bolon", -1, 0), "drums": [("tama", 50, [0, 1.5, 2.5], 0, 46), ("dundun", 45, [0], 1, 50)]},
        "shared": {"lead": [("kora", 0), ("strings", 0), ("voices", 0)], "pulse": [KUMBENGO], "join": [(2, "horn", -1, 46)], "bass": ("bolon", -1, 0), "drums": [("tama", 50, [0, 1.5, 2.5], 1, 44)]},
    },
    "lamban": {
        "early": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "drums": [DJEMBE, ("clap", 76, [0, 3, 6, 9], 1, 40), SHAKER12]},
        "classical": {"lead": [("ngoni", 0), ("voices", 0), ("ngoni", 0)], "drums": [DJEMBE, DUNDUN, SHAKER12]},
        "caravans": {"lead": [("balafon", 0), ("voices", 0), ("balafon", 0)], "join": [(2, "ngoni", 0, 42)], "drums": [DJEMBE, DUNDUN, BELL12, SHAKER12]},
        "crossings": {"lead": [("balafon", 0), ("kora", 0), ("balafon", 0)], "join": [(1, "balafon", -1, 46)], "drums": [DJEMBE, DUNDUN, BELL12, SHAKER12]},
        "steam": {"lead": [("kora", 0), ("balafon", 0), ("ngoni", 0)], "join": [(1, "kora", -1, 42), (2, "balafon", -1, 44)], "drums": [DJEMBE, DUNDUN, BELL12, SHAKER12]},
        "shared": {"lead": [("guitar", 0), ("balafon", 0), ("strings", 0)], "join": [(1, "guitar", -1, 44), (2, "balafon", 1, 40)], "bass": ("bolon", -1, 0), "drums": [DJEMBE, DUNDUN, BELL12, SHAKER12]},
    },
}

# The Swahili coast's two themes, composed for the atlas: a hymn in the manner of the Maulidi sung at Lamu to
# the tari frame drums (the ceremonial one, in maqam kurd), with the great siwa horn sounding at its phrases,
# and a taarab song (the folk one, in maqam rast without its quarter tones). From voices, ngoma drums, the
# kayamba rattle and the horn, the zumari shawm of the Arabian trade, the oud of the Shirazi towns, the siwa of
# Pate, to Zanzibar's taarab orchestra of oud, qanun, violin and accordion.
TARI = [("tari", 45, [0, 2], 0, 56), ("tari2", 60, [1, 1.5, 3], 0, 40)]
KAYAMBA4 = ("kayamba", 70, [0, 0.5, 1, 1.5, 2, 2.5, 3, 3.5], 1, 26)
DUMBAK = [("dumbak", 48, [0, 1.5], 0, 56), ("dumbak2", 64, [1, 2, 3, 3.5], 0, 40)]
SWAHILI = {
    "maulidi": {
        "early": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "drone": [("pembe", 50, 1, 42)], "drums": [("ngoma", 45, [0, 2], 0, 54), KAYAMBA4]},
        "classical": {"lead": [("voices", 0), ("zumari", 0), ("voices", 0)], "join": [(1, "voices", -1, 46)], "drums": [("ngoma", 45, [0, 2], 0, 54), KAYAMBA4]},
        "caravans": {"lead": [("voices", 0), ("oud", 0), ("voices", 0)], "join": [(1, "zumari", 0, 40), (2, "oud", -1, 46)], "drums": TARI},
        "crossings": {"lead": [("voices", 0), ("zumari", 0), ("voices", 0)], "drone": [("siwa", 50, 0, 50)], "join": [(1, "oud", -1, 46), (2, "zumari", 0, 40)], "drums": TARI + [("msondo", 45, [0], 1, 56)]},
        "steam": {"lead": [("voices", 0), ("violin", 0), ("qanun", 0)], "join": [(0, "oud", -1, 46), (1, "qanun", 0, 40), (2, "violin", 0, 44)], "drums": TARI},
        "shared": {"lead": [("voices", 0), ("strings", 0), ("horn", 0)], "join": [(0, "oud", -1, 44), (1, "qanun", 0, 40), (2, "voices", 0, 52)], "drone": [("siwa", 50, 1, 46)], "drums": TARI + [("msondo", 45, [0], 2, 54)]},
    },
    "taarab": {
        "early": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "drums": [("ngoma", 45, [0, 1.5, 2], 0, 54), KAYAMBA4, ("clap", 76, [1, 3], 1, 36)]},
        "classical": {"lead": [("zumari", 0), ("voices", 0), ("zumari", 0)], "drums": [("ngoma", 45, [0, 1.5, 2], 0, 54), KAYAMBA4]},
        "caravans": {"lead": [("oud", 0), ("zumari", 0), ("oud", 0)], "join": [(1, "oud", -1, 46)], "drums": DUMBAK + [KAYAMBA4]},
        "crossings": {"lead": [("oud", 0), ("voices", 0), ("zumari", 0)], "join": [(1, "oud", -1, 46), (2, "oud", -1, 44)], "drums": DUMBAK + [("msondo", 45, [0], 1, 50), KAYAMBA4]},
        "steam": {"lead": [("violin", 0), ("qanun", 0), ("voices", 0)], "join": [(0, "oud", -1, 46), (1, "violin", 0, 44), (2, "qanun", 0, 40)], "drums": DUMBAK},
        "shared": {"lead": [("accordion", 0), ("violin", 0), ("voices", 0)], "join": [(0, "oud", -1, 44), (1, "qanun", 0, 40), (2, "strings", 0, 52)], "drums": DUMBAK + [KAYAMBA4]},
    },
}
# Europe's own countries, each with two real tunes through every age, in place of the shared chant and
# Greensleeves. Iberia: Cantiga 100 of Alfonso X (ceremonial) and the villancico Ríu, ríu, chíu (folk); from
# the lyre and pipe of Tartessos and Roman Hispania, the oud, rebec, psaltery and darbuka the Cantigas' own
# pictures show, the chirimía and vihuela of the Golden Age, to guitar, bandurria and castanets.
IBERIA = {
    "cantiga": {
        "early": {"lead": [("lyre", 0), ("tibia", 0), ("tibia", 0)], "join": [(1, "lyre", -1, 50)], "drums": [("drum", 45, [0], 0, 54)]},
        "classical": {"lead": [("tibia", 0), ("lyre", 0), ("tibia", 0)], "join": [(1, "lyre", -1, 48), (2, "lyre", 0, 44)], "drums": [("drum", 45, [0], 0, 52), ("cymbals", 80, [1], 1, 30)]},
        "caravans": {"lead": [("voices", 0), ("oud", 0), ("rebec", 0)], "join": [(1, "psaltery", 0, 44), (2, "oud", -1, 46)], "drums": [("darbuka", 48, [0, 1.5], 0, 54), ("pandero", 64, [1], 0, 40)]},
        "crossings": {"lead": [("voices", 0), ("chirimia", 0), ("vihuela", 0)], "join": [(0, "vihuela", -1, 48), (1, "organ", -1, 44), (2, "recorder", 1, 40)], "drums": [("pandero", 64, [0, 1], 1, 36)]},
        "steam": {"lead": [("guitar", 0), ("bandurria", 0), ("guitar", 0)], "join": [(1, "guitar", -1, 46), (2, "bandurria", 0, 42)], "drums": [("castanets", 76, [0, 0.5, 1], 0, 36)]},
        "shared": {"lead": [("guitar", 0), ("strings", 0), ("horn", 0)], "join": [(1, "guitar", -1, 44), (2, "strings", 0, 56), (2, "bandurria", 0, 40)], "drums": [("castanets", 76, [0, 0.5, 1], 1, 32)]},
    },
    "riu": {
        "early": {"lead": [("tibia", 0), ("lyre", 0), ("tibia", 0)], "join": [(1, "lyre", -1, 46)], "drums": [("drum", 45, [0, 2], 0, 54)]},
        "classical": {"lead": [("lyre", 0), ("tibia", 0), ("lyre", 0)], "join": [(1, "lyre", -1, 46)], "drums": [("drum", 45, [0, 2], 0, 52), ("cymbals", 80, [2], 1, 30)]},
        "caravans": {"lead": [("recorder", 0), ("oud", 0), ("rebec", 0)], "join": [(1, "psaltery", 0, 42), (2, "oud", -1, 46)], "drums": [("darbuka", 48, [0, 1.5, 2], 0, 54), ("pandero", 64, [1, 3], 0, 40)]},
        "crossings": {"lead": [("voices", 0), ("vihuela", 0), ("voices", 0)], "join": [(0, "vihuela", -1, 48), (1, "voices", -1, 44), (2, "recorder", 1, 40)], "drums": [("pandero", 64, [0, 1, 2, 3], 0, 34)]},
        "steam": {"lead": [("guitar", 0), ("bandurria", 0), ("guitar", 0)], "join": [(1, "guitar", -1, 46), (2, "bandurria", 0, 40)], "drums": [("castanets", 76, [0, 0.5, 1, 2, 2.5, 3], 0, 34)]},
        "shared": {"lead": [("guitar", 0), ("strings", 0), ("bandurria", 0)], "join": [(1, "guitar", -1, 44), (2, "strings", 0, 54), (2, "horn", -1, 42)], "drums": [("castanets", 76, [0, 0.5, 1, 2, 2.5, 3], 1, 32)]},
    },
}
# France: L'homme armé (ceremonial) and À la claire fontaine (folk); from the Gauls' carnyx, the tibia and
# water organ of Roman Gaul, the cathedral choirs and the trouvères' vielle and harp, the trumpets, oboes and
# harpsichord of Louis XIV and the musette, the Romantic organ and the bal-musette's accordion.
FRANCE = {
    "armed": {
        "early": {"lead": [("carnyx", 0), ("lyre", 0), ("carnyx", 0)], "join": [(1, "lyre", -1, 46), (2, "lyre", -1, 44)], "drums": [("drum", 45, [0], 0, 58)]},
        "classical": {"lead": [("tibia", 0), ("lyre", 0), ("hydraulis", 0)], "join": [(1, "lyre", -1, 46), (2, "tibia", 0, 44)], "drums": [("drum", 45, [0], 1, 52)]},
        "caravans": {"lead": [("voices", 0), ("vielle", 0), ("voices", 0)], "join": [(1, "voices", -1, 46), (2, "organ", -1, 44)], "drums": [("bells", 74, "start", 2, 46)]},
        "crossings": {"lead": [("trompette", 0), ("hautbois", 0), ("trompette", 0)], "join": [(0, "clavecin", -1, 44), (2, "hautbois", 0, 42)], "drums": [("timbales", 45, [0], 0, 60), ("tambourin", 62, [1, 2], 1, 40)]},
        "steam": {"lead": [("organ", 0), ("voices", 0), ("organ", 0)], "join": [(1, "organ", -1, 46), (2, "trompette", 0, 42)], "bass": ("organ", -1, 0)},
        "shared": {"lead": [("trompette", 0), ("strings", 0), ("horn", 0)], "join": [(1, "hautbois", 0, 44), (2, "strings", 0, 58)], "drums": [("timbales", 45, [0], 1, 56)]},
    },
    "fontaine": {
        "early": {"lead": [("lyre", 0), ("flute", 1), ("lyre", 0)], "join": [(1, "lyre", -1, 44)], "drums": [("drum", 45, [0], 1, 50)]},
        "classical": {"lead": [("tibia", 0), ("lyre", 0), ("tibia", 0)], "join": [(1, "lyre", -1, 46), (2, "lyre", -1, 44)]},
        "caravans": {"lead": [("vielle", 0), ("flute", 1), ("harpe", 0)], "join": [(1, "harpe", -1, 44), (2, "vielle", 0, 40)], "drums": [("tambourin", 62, [0, 1], 1, 34)]},
        "crossings": {"lead": [("musette", 0), ("vielle", 0), ("musette", 0)], "join": [(1, "vielle", -1, 44)], "drone": [("musette", 62, 0, 30)], "drums": [("tambourin", 62, [0, 1], 0, 34)]},
        "steam": {"lead": [("accordion", 0), ("violin", 0), ("accordion", 0)], "join": [(0, "guitare", -1, 46), (2, "violin", 0, 40)], "drums": [("guitare", 50, [1], 0, 36)]},
        "shared": {"lead": [("accordion", 0), ("strings", 0), ("harpe", 0)], "join": [(0, "guitare", -1, 44), (1, "accordion", 0, 40), (2, "strings", 0, 54)]},
    },
}
# Germany: Es ist ein Ros entsprungen (ceremonial) and Innsbruck, ich muss dich lassen (folk); from the
# bronze lurs and the lyre of the Germanic tribes, the monasteries' voices, organ and bells and the
# minnesingers' fiddle and harp, Praetorius's voices, trombones and viols and Isaac's recorder and lute, the
# Romantic organ, clarinet, zither and piano.
GERMANY = {
    "ros": {
        "early": {"lead": [("lur", 0), ("lur", 0), ("lur", 0)], "join": [(1, "lur", -1, 44)], "drums": [("drum", 45, "start", 0, 56)]},
        "classical": {"lead": [("lyre", 0), ("lur", 0), ("lyre", 0)], "join": [(1, "lyre", -1, 46), (2, "lur", -1, 42)], "drums": [("drum", 45, [0], 0, 52)]},
        "caravans": {"lead": [("voices", 0), ("voices", 0), ("fiedel", 0)], "join": [(1, "organ", -1, 44), (2, "voices", -1, 46)], "drums": [("bells", 74, "start", 2, 44)]},
        "crossings": {"lead": [("voices", 0), ("posaune", 0), ("voices", 0)], "join": [(0, "organ", -1, 46), (1, "voices", -1, 46), (2, "recorder", 1, 38)], "bass": ("viol", -1, 1)},
        "steam": {"lead": [("organ", 0), ("voices", 0), ("voices", 0)], "join": [(1, "organ", -1, 46), (2, "posaune", -1, 44)], "bass": ("organ", -1, 0), "drums": [("bells", 74, "start", 1, 40)]},
        "shared": {"lead": [("voices", 0), ("strings", 0), ("horn", 0)], "join": [(0, "organ", -1, 44), (2, "strings", 0, 58), (2, "voices", 0, 52)], "drums": [("bells", 74, "start", 1, 38)]},
    },
    "innsbruck": {
        "early": {"lead": [("pipe", 1), ("lyre", 0), ("pipe", 1)], "join": [(1, "lyre", -1, 44)]},
        "classical": {"lead": [("lyre", 0), ("pipe", 1), ("lyre", 0)], "join": [(1, "lyre", -1, 46)], "drums": [("drum", 45, [0], 1, 50)]},
        "caravans": {"lead": [("fiedel", 0), ("pipe", 1), ("harfe", 0)], "join": [(1, "harfe", -1, 44), (2, "fiedel", 0, 40)]},
        "crossings": {"lead": [("recorder", 1), ("lute", 0), ("viol", 0)], "join": [(0, "lute", -1, 46), (2, "recorder", 1, 38)], "bass": ("viol", -1, 0)},
        "steam": {"lead": [("clarinet", 0), ("zither", 0), ("violin", 0)], "join": [(0, "piano", -1, 44), (2, "zither", 0, 40)], "bass": ("piano", -2, 0)},
        "shared": {"lead": [("oboe", 0), ("strings", 0), ("horn", 0)], "join": [(0, "piano", -1, 40), (1, "oboe", 0, 40), (2, "strings", 0, 56)]},
    },
}
# The Norse lands: Kong Christian stod ved højen mast (ceremonial) and Ack Värmeland, du sköna (folk); from
# the paired bronze lurs, the lyre, goat horn and drum of the Viking age, the trumpets and kettledrums of the
# Danish-Norwegian court, the nyckelharpa, langeleik and Hardanger fiddle of the farms, to an orchestra.
NORSE = {
    "christian": {
        "early": {"lead": [("lur", 0), ("lur", 0), ("lur", 0)], "join": [(1, "lur", -1, 46)], "drums": [("drum", 45, "start", 0, 56)]},
        "classical": {"lead": [("lur", 0), ("lyre", 0), ("lur", 0)], "join": [(1, "lyre", -1, 46), (2, "lyre", -1, 44)], "drums": [("drum", 45, [0], 0, 54)]},
        "caravans": {"lead": [("voices", 0), ("bukkehorn", 0), ("lyre", 0)], "join": [(0, "lyre", -1, 46), (1, "voices", -1, 44)], "drums": [("drum", 45, [0, 2], 0, 56)]},
        "crossings": {"lead": [("trompet", 0), ("trompet", 0), ("voices", 0)], "join": [(1, "trompet", -1, 46), (2, "organ", -1, 44)], "drums": [("pauker", 45, [0, 2], 0, 60)]},
        "steam": {"lead": [("voices", 0), ("trompet", 0), ("voices", 0)], "join": [(0, "organ", -1, 44), (1, "voices", -1, 46), (2, "trompet", 0, 42)], "drums": [("pauker", 45, [0], 0, 56)]},
        "shared": {"lead": [("trompet", 0), ("strings", 0), ("horn", 0)], "join": [(1, "voices", 0, 46), (2, "strings", 0, 58), (2, "hardingfele", 1, 38)], "drums": [("pauker", 45, [0], 0, 56)]},
    },
    "varmeland": {
        "early": {"lead": [("seljefloyte", 1), ("lyre", 0), ("seljefloyte", 1)], "join": [(1, "lyre", -1, 44)]},
        "classical": {"lead": [("lyre", 0), ("seljefloyte", 1), ("lyre", 0)], "join": [(1, "lyre", -1, 44)]},
        "caravans": {"lead": [("lyre", 0), ("voices", 0), ("lyre", 0)], "join": [(1, "lyre", -1, 44), (2, "seljefloyte", 1, 38)], "drums": [("drum", 45, [0], 1, 46)]},
        "crossings": {"lead": [("nyckelharpa", 0), ("langeleik", 0), ("nyckelharpa", 0)], "join": [(0, "langeleik", -1, 44)], "drone": [("langeleik", 50, 0, 34)]},
        "steam": {"lead": [("hardingfele", 0), ("accordion", 0), ("hardingfele", 0)], "join": [(1, "hardingfele", 0, 40), (2, "accordion", 0, 38)], "drone": [("hardingfele", 62, 0, 28)]},
        "shared": {"lead": [("hardingfele", 0), ("strings", 0), ("voices", 0)], "join": [(0, "piano", -1, 40), (2, "strings", 0, 56), (2, "horn", -1, 42)]},
    },
}
# Russia: God Save the Tsar! (ceremonial) and Ej, uchnem!, the Volga boatmen's song (folk); from the voices,
# horn and drum of the Scythians, the gusli and svirel of the early Slavs, znamenny chant and the bells of
# Kiev, Novgorod and Muscovy, the rozhok horn and gudok fiddle, to the Imperial choir and brass, the
# balalaika and the bayan.
RUSSIA = {
    "tsar": {
        "early": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(1, "rog", -1, 44)], "drums": [("drum", 45, [0], 0, 54)]},
        "classical": {"lead": [("gusli", 0), ("voices", 0), ("gusli", 0)], "join": [(1, "gusli", -1, 44), (2, "voices", 0, 48)], "drums": [("drum", 45, [0], 1, 50)]},
        "caravans": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(1, "voices", -1, 48)], "drums": [("bells", 74, "start", 0, 46), ("bells", 62, [0], 2, 38)]},
        "crossings": {"lead": [("voices", 0), ("voices", 0), ("rozhok", 0)], "join": [(0, "voices", -1, 48), (1, "gusli", 0, 40)], "drums": [("bells", 74, "start", 0, 46), ("bells", 62, [0], 1, 38)]},
        "steam": {"lead": [("voices", 0), ("truba", 0), ("voices", 0)], "join": [(0, "voices", -1, 50), (1, "truba", -1, 44), (2, "truba", 0, 42)], "drums": [("litavry", 45, [0, 2], 1, 56), ("bells", 74, "start", 2, 40)]},
        "shared": {"lead": [("voices", 0), ("strings", 0), ("horn", 0)], "join": [(0, "voices", -1, 50), (2, "strings", 0, 58), (2, "truba", 0, 42)], "drums": [("litavry", 45, [0], 0, 54), ("bells", 74, "start", 1, 40)]},
    },
    "uchnem": {
        "early": {"lead": [("voices", -1), ("voices", -1), ("voices", -1)], "drums": [("drum", 45, [0], 0, 54)]},
        "classical": {"lead": [("voices", -1), ("gusli", 0), ("voices", -1)], "join": [(1, "voices", -1, 44), (2, "gusli", 0, 40)], "drums": [("drum", 45, [0], 0, 52)]},
        "caravans": {"lead": [("gudok", 0), ("voices", -1), ("gudok", 0)], "join": [(1, "gusli", 0, 40), (2, "voices", -1, 46)], "drums": [("drum", 45, [0], 0, 52)]},
        "crossings": {"lead": [("voices", -1), ("rozhok", 0), ("voices", -1)], "join": [(0, "gusli", 0, 40), (1, "voices", -1, 46)], "drums": [("drum", 45, [0], 0, 54)]},
        "steam": {"lead": [("balalaika", 0), ("voices", -1), ("bayan", 0)], "join": [(0, "bayan", -1, 44), (1, "balalaika", 0, 42), (2, "voices", -1, 46)]},
        "shared": {"lead": [("voices", -1), ("strings", 0), ("horn", -1)], "join": [(0, "balalaika", 0, 40), (1, "voices", -1, 48), (2, "strings", 0, 54), (2, "bayan", 0, 40)], "drums": [("litavry", 45, [0], 1, 52)]},
    },
}
# Egypt, Persia and the Turks, each with two themes composed for the atlas through every age. Egypt: a hymn in
# hijaz (ceremonial) and a Ṣaʿīdī song of the Nile (folk); from the harp, double pipe, sistrum and clappers of
# the pharaohs, the lyre, aulos and water organ of Alexandria, Coptic chant with cymbals and triangle, the
# zikr's ney and daf, the mizmar and tabl of Upper Egypt, Cairo's takht, to the great Cairo orchestra.
SAIDI = [("tabl", 45, [0, 1.5, 2], 0, 58), ("tabl2", 60, [0.5, 3], 0, 42)]
RIQ = ("riq", 64, [0, 1, 1.5, 2, 3], 0, 38)
EGYPT = {
    "hymn": {
        "early": {"lead": [("benet", 0), ("voices", 0), ("benet", 0)], "join": [(1, "benet", -1, 46), (2, "memet", 0, 40)], "drums": [("sistrum", 80, [1, 3], 0, 42), ("clappers", 76, [0, 2], 1, 34)]},
        "classical": {"lead": [("lyre", 0), ("aulos", 0), ("hydraulis", 0)], "join": [(1, "lyre", -1, 46), (2, "aulos", 0, 42)], "drums": [("sistrum", 80, [1, 3], 0, 40), ("tympanon", 45, [0], 1, 50)]},
        "caravans": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(1, "voices", -1, 46)], "drums": [("cymbals", 80, [0, 2], 0, 34), ("triangle", 84, [1, 3], 1, 30)]},
        "crossings": {"lead": [("ney", 0), ("voices", 0), ("ney", 0)], "join": [(1, "ney", 0, 38), (2, "voices", -1, 44)], "drums": [("daf", 45, [0, 2, 2.5], 0, 54)]},
        "steam": {"lead": [("oud", 0), ("violin", 0), ("qanun", 0)], "join": [(0, "qanun", 0, 40), (1, "oud", -1, 44), (2, "ney", 0, 40)], "drums": [RIQ]},
        "shared": {"lead": [("violin", 0), ("strings", 0), ("voices", 0)], "join": [(0, "oud", -1, 42), (1, "qanun", 0, 40), (2, "strings", 0, 56), (2, "accordion", 0, 36)], "drums": [RIQ]},
    },
    "nile": {
        "early": {"lead": [("memet", 0), ("benet", 0), ("memet", 0)], "join": [(1, "benet", -1, 44)], "drums": [("drum", 45, [0, 1.5, 2], 0, 52), ("clappers", 76, [0.5, 3], 0, 38)]},
        "classical": {"lead": [("aulos", 0), ("lyre", 0), ("aulos", 0)], "join": [(1, "lyre", -1, 44)], "drums": [("tympanon", 45, [0, 1.5, 2], 0, 50), ("clappers", 76, [0.5, 3], 1, 34)]},
        "caravans": {"lead": [("ney", 0), ("oud", 0), ("ney", 0)], "join": [(1, "oud", -1, 44)], "drums": SAIDI},
        "crossings": {"lead": [("mizmar", 0), ("mizmar", 0), ("voices", 0)], "join": [(1, "mizmar", -1, 44)], "drums": SAIDI},
        "steam": {"lead": [("violin", 0), ("oud", 0), ("mizmar", 0)], "join": [(0, "oud", -1, 44), (1, "qanun", 0, 40)], "drums": SAIDI + [RIQ]},
        "shared": {"lead": [("accordion", 0), ("violin", 0), ("mizmar", 0)], "join": [(0, "oud", -1, 42), (1, "strings", 0, 50), (2, "strings", 0, 54)], "drums": SAIDI},
    },
}
# Persia: a song of the drum house in chahārgāh (ceremonial) and a shesh-o-hasht dance in Esfahān (folk); from
# the Elamite and Achaemenid harp and long trumpet, Barbad's barbat and the ney of the Sasanian court, the
# naqqāra-khāna's sorna, karnāy and kettledrums, the kamancheh, santur and tar of Safavid Isfahan, the Qajar
# court's European trumpets, to an orchestra.
# No drums: the melody instruments carry Persia's themes on their own.
PERSIA = {
    "royal": {
        "early": {"lead": [("chang", 0), ("karnay", 0), ("chang", 0)], "join": [(1, "chang", -1, 46)]},
        "classical": {"lead": [("barbat", 0), ("ney", 0), ("chang", 0)], "join": [(1, "barbat", -1, 46), (2, "ney", 0, 40)]},
        "caravans": {"lead": [("sorna", 0), ("sorna", 0), ("ney", 0)], "join": [(1, "sorna", -1, 44)], "drone": [("karnay", 50, 0, 44)]},
        "crossings": {"lead": [("kamancheh", 0), ("sorna", 0), ("tar", 0)], "join": [(0, "santur", 0, 40), (2, "kamancheh", 0, 40)], "drone": [("karnay", 50, 1, 40)]},
        "steam": {"lead": [("trumpet", 0), ("tar", 0), ("trumpet", 0)], "join": [(0, "santur", 0, 40), (1, "kamancheh", 0, 40), (2, "trumpet", -1, 40)]},
        "shared": {"lead": [("kamancheh", 0), ("strings", 0), ("horn", 0)], "join": [(0, "santur", 0, 40), (2, "strings", 0, 56)], "drone": [("karnay", 50, 2, 40)]},
    },
    "shesh": {
        "early": {"lead": [("ney", 0), ("chang", 0), ("ney", 0)], "join": [(1, "chang", -1, 44)]},
        "classical": {"lead": [("barbat", 0), ("ney", 0), ("barbat", 0)], "join": [(1, "barbat", -1, 44)]},
        "caravans": {"lead": [("ney", 0), ("kamancheh", 0), ("barbat", 0)], "join": [(1, "barbat", -1, 44), (2, "ney", 0, 38)]},
        "crossings": {"lead": [("tar", 0), ("kamancheh", 0), ("santur", 0)], "join": [(0, "santur", 0, 38), (1, "tar", -1, 42)]},
        "steam": {"lead": [("santur", 0), ("tar", 0), ("kamancheh", 0)], "join": [(0, "tar", -1, 42), (2, "santur", 0, 38)]},
        "shared": {"lead": [("kamancheh", 0), ("santur", 0), ("strings", 0)], "join": [(0, "tar", -1, 42), (2, "ney", 0, 38)]},
    },
}
# The Turks: a mehter march in rast (ceremonial) and a türkü in nine (folk); from the kopuz and drums of the
# Altai and the Göktürks, the Seljuks' zurna and the Mevlevi ney and kudüm, the Ottoman mehter of zurnas,
# trumpets, kös, davul, nakkare and zils, the bağlama, kaval and kemençe of the villages, the clarinets of
# the nineteenth century, to an orchestra.
MEHTER = [("kos", 45, [0], 0, 48), ("davul", 45, [0, 2, 2.5], 0, 42), ("nakkare", 60, [1, 3], 0, 36), ("zil", 80, [0, 2], 1, 30)]
KARS = [("darbuka", 48, [0, 6], 0, 56), ("darbuka2", 64, [2, 4, 7], 0, 40)]
TURKS = {
    "mehter": {
        "early": {"lead": [("voices", 0), ("kopuz", 0), ("voices", 0)], "join": [(1, "kopuz", -1, 44)], "drums": [("drum", 45, [0, 2], 0, 54)]},
        "classical": {"lead": [("kopuz", 0), ("borgu", 0), ("kopuz", 0)], "join": [(1, "kopuz", -1, 44)], "drums": [("kos", 45, [0], 0, 58), ("drum", 45, [2], 1, 48)]},
        "caravans": {"lead": [("zurna", 0), ("ney", 0), ("zurna", 0)], "join": [(1, "zurna", -1, 42)], "drums": [("kudum", 48, [0, 1.5, 2], 0, 52), ("kos", 45, [0], 1, 56)]},
        "crossings": {"lead": [("zurna", 0), ("zurna", 0), ("boru", 0)], "join": [(1, "zurna", -1, 48), (2, "zurna", 0, 46)], "drums": MEHTER},
        "steam": {"lead": [("boru", 0), ("clarinet", 0), ("boru", 0)], "join": [(0, "clarinet", -1, 42), (2, "zurna", 0, 40)], "drums": [("davul", 45, [0, 2], 0, 56), ("zil", 80, [1, 3], 0, 36)]},
        "shared": {"lead": [("zurna", 0), ("strings", 0), ("horn", 0)], "join": [(0, "boru", 0, 40), (2, "strings", 0, 56)], "drums": MEHTER},
    },
    "turku": {
        "early": {"lead": [("kopuz", 0), ("voices", 0), ("kopuz", 0)], "drums": [("drum", 45, [0, 6], 0, 50)]},
        "classical": {"lead": [("kopuz", 0), ("kaval", 0), ("kopuz", 0)], "join": [(1, "kopuz", -1, 42)], "drums": [("drum", 45, [0, 6], 0, 50), ("kasik", 76, [2, 4, 7], 1, 34)]},
        "caravans": {"lead": [("kaval", 0), ("saz", 0), ("kaval", 0)], "join": [(1, "saz", -1, 42)], "drums": KARS},
        "crossings": {"lead": [("saz", 0), ("kemence", 0), ("saz", 0)], "join": [(1, "saz", -1, 42)], "drums": KARS + [("kasik", 76, [2, 4, 7], 1, 32)]},
        "steam": {"lead": [("clarinet", 0), ("kanun", 0), ("violin", 0)], "join": [(0, "saz", -1, 42), (2, "clarinet", 0, 38)], "drums": KARS},
        "shared": {"lead": [("clarinet", 0), ("saz", 0), ("strings", 0)], "join": [(0, "kanun", 0, 38), (1, "saz", -1, 42), (2, "violin", 0, 44)], "drums": KARS + [("kasik", 76, [2, 4, 7], 1, 30)]},
    },
}
# The Inuit's two themes, composed for the atlas: a drum-dance song (the ceremonial one), sung to the qilaut,
# the wide frame drum struck on its rim, in a limping five-beat bar; and a game song (the folk one), a quick
# tune with two women's katajjaq, the throat game, pulsing beneath. From voices and drum, through the Moravian
# missions' hymns and brass in Labrador, to the whalers' fiddle and accordion and a film orchestra.
QILAUT5 = ("qilaut", 45, [0, 3], 0, 60)
KATAJJAQ = ("katajjaq", 0, 50, 0.5, [-12, -7, -12, -5])
INUIT = {
    "qilaut": {
        "early": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(1, "voices", -1, 46)], "drums": [QILAUT5]},
        "classical": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(1, "voices", -1, 48)], "drums": [QILAUT5, ("qilaut", 45, [1.5, 4], 2, 44)]},
        "caravans": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(1, "voices", -1, 50)], "pulse": [("katajjaq", 2, 46, 0.5, [-12, -7])], "drums": [QILAUT5, ("qilaut", 45, [1.5, 4], 1, 44)]},
        "crossings": {"lead": [("voices", 0), ("harmonium", 0), ("voices", 0)], "join": [(1, "voices", -1, 50)], "hold": ("harmonium", -1, 1), "drums": [QILAUT5]},
        "steam": {"lead": [("voices", 0), ("brass", 0), ("voices", 0)], "join": [(1, "voices", -1, 48), (2, "brass", -1, 42)], "hold": ("harmonium", -1, 0), "drums": [QILAUT5]},
        "shared": {"lead": [("voices", 0), ("strings", 0), ("horn", 0)], "join": [(1, "voices", -1, 46), (2, "voices", 0, 52)], "drums": [QILAUT5, ("qilaut", 45, [1.5, 4], 1, 42)]},
    },
    "katajjaq": {
        "early": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "pulse": [KATAJJAQ]},
        "classical": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "pulse": [KATAJJAQ], "drums": [("qilaut", 45, [0], 1, 50)]},
        "caravans": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(2, "voices", -1, 44)], "pulse": [KATAJJAQ], "drums": [("qilaut", 45, [0, 2], 1, 50)]},
        "crossings": {"lead": [("voices", 0), ("voices", 0), ("harmonium", 0)], "pulse": [KATAJJAQ], "drums": [("qilaut", 45, [0, 2], 0, 50)]},
        "steam": {"lead": [("fiddle", 0), ("accordion", 0), ("fiddle", 0)], "join": [(2, "accordion", 0, 44)], "bass": ("accordion", -1, 0), "drums": [("stomp", 45, [0, 1, 2, 3], 0, 40)]},
        "shared": {"lead": [("accordion", 0), ("fiddle", 0), ("strings", 0)], "join": [(1, "accordion", 0, 44), (2, "fiddle", 0, 48)], "bass": ("accordion", -1, 0), "pulse": [("katajjaq", 2, 44, 0.5, [-12, -7])], "drums": [("stomp", 45, [0, 2], 0, 40)]},
    },
}

# Polynesia's two themes, composed for the atlas: a chant to the pahu, the sharkskin drum (the ceremonial
# one), recited on a few notes as the Hawaiian mele pahu were, and a paddling song (the folk one), a leader's
# line and the paddlers' answer over the tōʻere slit drum. From voices and drums, the ʻohe hano ihu (nose
# flute), through the himene the missions taught from the 1820s, to the guitar and ukulele and a film orchestra.
PAHU = ("pahu", 45, [0, 2], 0, 60)
IPU = ("ipu", 60, [1, 3], 0, 44)
TOERE = ("toere", 76, [0, 1, 2, 3], 0, 46)
POLYNESIA = {
    "mele": {
        "early": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(1, "voices", -1, 46)], "drums": [PAHU]},
        "classical": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(1, "voices", -1, 48)], "drums": [PAHU, ("ipu", 60, [1, 3], 1, 44)]},
        "caravans": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(0, "voices", -1, 50)], "drums": [PAHU, IPU, ("pahu", 45, [1.5], 2, 44)]},
        "crossings": {"lead": [("voices", 0), ("ihu", 0), ("voices", 0)], "join": [(0, "voices", -1, 50)], "drums": [PAHU, IPU]},
        "steam": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(1, "himene", 0, 46), (1, "voices", -1, 48)], "hold": ("himene", -1, 1), "drums": [("pahu", 45, [0, 2], 0, 52)]},
        "shared": {"lead": [("voices", 0), ("strings", 0), ("horn", 0)], "join": [(0, "voices", -1, 48), (2, "voices", 0, 52)], "drums": [PAHU, ("ipu", 60, [1, 3], 1, 40)]},
    },
    "canoe": {
        "early": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "respond": [("men", -1, 76)], "drums": [TOERE]},
        "classical": {"lead": [("voices", 0), ("voices", 0), ("ihu", 0)], "respond": [("men", -1, 76)], "drums": [TOERE]},
        "caravans": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "respond": [("men", -1, 78)], "join": [(2, "ihu", 1, 36)], "drums": [TOERE, ("pahu", 45, [0], 1, 52)]},
        "crossings": {"lead": [("ihu", 0), ("voices", 0), ("voices", 0)], "respond": [("men", -1, 78)], "drums": [TOERE, ("pahu", 45, [0], 1, 52)]},
        "steam": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "respond": [("men", -1, 74)], "join": [(0, "guitar", 0, 44), (1, "himene", -1, 40)], "pulse": [("guitar", 1, 40, 0.5, [-12, -5])], "drums": [("ipu", 60, [0, 1.5, 2, 3], 0, 40)]},
        "shared": {"lead": [("guitar", 0), ("strings", 0), ("voices", 0)], "respond": [("himene", -1, 70)], "pulse": [("guitar", 0, 38, 0.5, [-12, -5])], "drums": [("toere", 76, [0, 1, 2, 3], 0, 42)]},
    },
}

# Four peoples who are not viewpoints here, each with two themes composed for the atlas in their manner.
# Aboriginal Australia: a Central Australian song falling from high to low over clapsticks (the ceremonial
# one), and an Arnhem Land clan song over the yidaki's drone (the folk one); from the 1870s the mission
# choirs of Hermannsburg, and later the guitar.
STICKS = ("clapsticks", 76, [0, 1, 2, 3], 0, 52)
YIDAKI = ("yidaki", 38, 0, 70)
AUSTRALIA = {
    "songline": {
        "early": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(1, "voices", -1, 46)], "drums": [STICKS]},
        "classical": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(0, "voices", -1, 48)], "drums": [STICKS]},
        "caravans": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(0, "voices", -1, 48)], "drums": [STICKS]},
        "crossings": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(0, "voices", -1, 50)], "drums": [STICKS]},
        "steam": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(1, "choir", 0, 46), (1, "voices", -1, 46)], "hold": ("harmonium", -1, 1), "drums": [("clapsticks", 76, [0, 2], 0, 44)]},
        "shared": {"lead": [("voices", 0), ("strings", 0), ("voices", 0)], "join": [(0, "voices", -1, 46), (2, "strings", -1, 44)], "drums": [STICKS]},
    },
    "manikay": {
        "early": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "drone": [YIDAKI], "drums": [STICKS]},
        "classical": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "drone": [YIDAKI], "drums": [STICKS]},
        "caravans": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(2, "voices", -1, 44)], "drone": [YIDAKI], "drums": [STICKS]},
        "crossings": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(1, "voices", -1, 44)], "drone": [YIDAKI], "drums": [STICKS]},
        "steam": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(1, "voices", -1, 46)], "drone": [YIDAKI], "drums": [STICKS]},
        "shared": {"lead": [("voices", 0), ("guitar", 0), ("voices", 0)], "join": [(1, "guitar", -1, 40)], "drone": [YIDAKI], "drums": [STICKS]},
    },
}
# Siberia's peoples: a shaman's song over the frame drum, quickening (the ceremonial one), and a long song with
# the jaw harp's twang beneath (the folk one); the Russian accordion from the nineteenth century.
SHAMAN = [("drum", 45, [0, 2], 0, 58), ("drum", 45, [1, 3], 2, 48)]
KHOMUS = ("khomus", 0, 44, 0.5, [-12, -5, -12, 0])
SIBERIA = {
    "algys": {
        "early": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "drums": SHAMAN},
        "classical": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(2, "voices", -1, 44)], "drums": SHAMAN},
        "caravans": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(1, "voices", -1, 46)], "pulse": [("khomus", 2, 40, 0.5, [-12, -5])], "drums": SHAMAN},
        "crossings": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(1, "voices", -1, 46)], "drums": SHAMAN},
        "steam": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(1, "voices", -1, 46), (1, "accordion", 0, 40)], "drums": SHAMAN},
        "shared": {"lead": [("voices", 0), ("strings", 0), ("horn", 0)], "join": [(0, "voices", -1, 46)], "drums": SHAMAN},
    },
    "long": {
        "early": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "pulse": [KHOMUS]},
        "classical": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "pulse": [KHOMUS]},
        "caravans": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(2, "voices", -1, 42)], "pulse": [KHOMUS]},
        "crossings": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "pulse": [KHOMUS], "drums": [("drum", 45, [0], 1, 44)]},
        "steam": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(0, "accordion", 0, 42)], "bass": ("accordion", -1, 0), "pulse": [("khomus", 1, 40, 0.5, [-12, -5])]},
        "shared": {"lead": [("voices", 0), ("strings", 0), ("accordion", 0)], "join": [(1, "voices", -1, 44)], "pulse": [KHOMUS]},
    },
}
# The Tuareg of the Sahara: an imzad song, the one-string fiddle beneath a sung poem (the ceremonial one), and
# a women's tende song, call and answer over the mortar drum (the folk one); the desert guitar of the late
# twentieth century.
TENDE = [("tende", 45, [0, 3, 4], 0, 58), ("clap", 76, [1.5, 4.5], 1, 40)]
SAHARA = {
    "imzad": {
        "early": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(0, "imzad", 0, 46)]},
        "classical": {"lead": [("voices", 0), ("imzad", 0), ("voices", 0)], "join": [(0, "imzad", 0, 44)]},
        "caravans": {"lead": [("voices", 0), ("imzad", 0), ("voices", 0)], "join": [(0, "imzad", 0, 46)]},
        "crossings": {"lead": [("voices", 0), ("imzad", 0), ("voices", 0)], "join": [(0, "imzad", 0, 46), (2, "tehardent", -1, 40)]},
        "steam": {"lead": [("voices", 0), ("imzad", 0), ("voices", 0)], "join": [(0, "imzad", 0, 46), (1, "tehardent", -1, 40)]},
        "shared": {"lead": [("voices", 0), ("imzad", 0), ("strings", 0)], "join": [(0, "imzad", 0, 44), (2, "voices", -1, 44)]},
    },
    "tende": {
        "early": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "respond": [("women", 0, 74)], "drums": TENDE},
        "classical": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "respond": [("women", 0, 74)], "drums": TENDE},
        "caravans": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "respond": [("women", 0, 76)], "drums": TENDE},
        "crossings": {"lead": [("voices", 0), ("tehardent", 0), ("voices", 0)], "respond": [("women", 0, 76)], "drums": TENDE},
        "steam": {"lead": [("voices", 0), ("tehardent", 0), ("voices", 0)], "respond": [("women", 0, 76)], "drums": TENDE},
        "shared": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "respond": [("women", 0, 74)], "join": [(0, "guitar", 0, 44)], "pulse": [("guitar", 0, 38, 0.5, [-12, -5])], "drums": TENDE},
    },
}
# Amazonia and the Tupi coast: a Tupinambá song in chorus with maracas, as Léry heard them in 1557–58 (the
# ceremonial one), and a panpipe dance (the folk one); the Jesuit mission choirs, then fiddle and guitar.
MARACA = [("maraca", 76, [0, 1, 2, 3], 0, 50), ("maraca", 76, [0.5, 1.5, 2.5, 3.5], 1, 34)]
AMAZONIA = {
    "tupi": {
        "early": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "respond": [("men", -1, 76)], "drums": MARACA},
        "classical": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "respond": [("men", -1, 76)], "drums": MARACA},
        "caravans": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "respond": [("men", -1, 78)], "drums": MARACA},
        "crossings": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "respond": [("men", -1, 76)], "join": [(1, "choir", 0, 44)], "drums": MARACA},
        "steam": {"lead": [("voices", 0), ("fiddle", 0), ("voices", 0)], "respond": [("men", -1, 76)], "drums": MARACA},
        "shared": {"lead": [("voices", 0), ("strings", 0), ("horn", 0)], "respond": [("men", -1, 74)], "drums": MARACA},
    },
    "maraca": {
        "early": {"lead": [("panpipes", 0), ("voices", 0), ("panpipes", 0)], "drums": MARACA},
        "classical": {"lead": [("panpipes", 0), ("panpipes", 0), ("voices", 0)], "join": [(2, "panpipes", -1, 40)], "drums": MARACA},
        "caravans": {"lead": [("panpipes", 0), ("voices", 0), ("panpipes", 0)], "join": [(1, "panpipes", -1, 40)], "drums": MARACA},
        "crossings": {"lead": [("panpipes", 0), ("voices", 0), ("panpipes", 0)], "join": [(1, "panpipes", -1, 40)], "drums": MARACA},
        "steam": {"lead": [("fiddle", 0), ("panpipes", 0), ("guitar", 0)], "join": [(0, "guitar", -1, 38)], "drums": MARACA},
        "shared": {"lead": [("panpipes", 0), ("strings", 0), ("guitar", 0)], "join": [(1, "guitar", -1, 38)], "drums": MARACA},
    },
}

# The Mississippian world's two themes, composed for the atlas in the manner of the Southeast's music, which
# its peoples (Muscogee, Cherokee, Choctaw, Chickasaw) carried on: a stomp dance of the Green Corn ceremony
# (the ceremonial one), where there is no drum, only a leader's call, the men's answer and the women's
# turtle-shell leg shakers; and a courting song for the river-cane flute (the folk one), a solo. From voices
# and rattles at Poverty Point, the Hopewell's copper panpipes, the cane flute and the deep water drum of the
# Southeast, to the fiddles of the nineteenth century.
SHAKERS = [("shakers", 70, [0, 1, 2, 3], 0, 48), ("shakers", 70, [0.5, 1.5, 2.5, 3.5], 0, 30)]
MEN = [("men", -1, 78)]
MISSISSIPPIAN = {
    "stomp": {
        "early": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "respond": MEN, "drums": SHAKERS},
        "classical": {"lead": [("voices", 0), ("panpipes", 0), ("voices", 0)], "respond": MEN, "drums": SHAKERS},
        "caravans": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "respond": MEN, "join": [(2, "caneflute", 1, 38)], "drums": SHAKERS},
        "crossings": {"lead": [("voices", 0), ("caneflute", 0), ("voices", 0)], "respond": MEN, "drums": SHAKERS},
        "steam": {"lead": [("voices", 0), ("fiddle", 0), ("voices", 0)], "respond": MEN, "drums": SHAKERS},
        "shared": {"lead": [("voices", 0), ("strings", 0), ("horn", 0)], "respond": MEN, "join": [(2, "voices", 0, 50)], "drums": SHAKERS},
    },
    "cane": {
        "early": {"lead": [("caneflute", 0), ("voices", 0), ("caneflute", 0)]},
        "classical": {"lead": [("panpipes", 0), ("caneflute", 0), ("panpipes", 0)], "join": [(2, "caneflute", 0, 38)]},
        "caravans": {"lead": [("caneflute", 0), ("caneflute", 0), ("voices", 0)], "drums": [("waterdrum", 45, [0], 1, 40)]},
        "crossings": {"lead": [("caneflute", 0), ("voices", 0), ("caneflute", 0)], "drums": [("waterdrum", 45, [0], 1, 40)]},
        "steam": {"lead": [("fiddle", 0), ("caneflute", 0), ("fiddle", 0)], "join": [(2, "caneflute", 0, 36)]},
        "shared": {"lead": [("caneflute", 0), ("strings", 0), ("caneflute", 0)], "join": [(2, "strings", -1, 44)]},
    },
}

# The Haudenosaunee's two themes, composed for the atlas in the manner of the longhouse: the Great Feather
# Dance of the Thanksgiving ceremonies (the ceremonial one), sung by two singers striking turtle-shell rattles
# on their bench, each song opening with the rattles' tremolo, and no drum; and the women's shuffle dance, a
# social dance (the folk one), driven by the small, high water drum and the cow-horn rattle. From voices and
# rattles, the cedar flute, the water drum, to the fiddles of the Mohawk communities and a film orchestra.
TURTLE = [("turtlerattle", 70, "roll", 0, 52), ("turtlerattle", 70, [0, 1, 2, 3], 0, 56)]
HD_DRUM = [("waterdrum", 50, [0, 1, 2, 3], 0, 60), ("rattles", 70, [0, 1, 2, 3], 0, 42)]
HAUDENOSAUNEE = {
    "feather": {
        "early": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(1, "voices", -1, 52)], "drums": TURTLE},
        "classical": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(0, "voices", -1, 52)], "drums": TURTLE},
        "caravans": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(0, "voices", -1, 54)], "drums": TURTLE},
        "crossings": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(0, "voices", -1, 54)], "drums": TURTLE},
        "steam": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(0, "voices", -1, 54), (2, "voices", 1, 40)], "drums": TURTLE},
        "shared": {"lead": [("voices", 0), ("strings", 0), ("horn", 0)], "join": [(0, "voices", -1, 52), (2, "voices", 0, 54)], "drums": TURTLE},
    },
    "shuffle": {
        "early": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(1, "voices", -1, 46)], "drums": [("rattles", 70, [0, 1, 2, 3], 0, 44)]},
        "classical": {"lead": [("flute", 0), ("voices", 0), ("flute", 0)], "drums": [("rattles", 70, [0, 1, 2, 3], 0, 44), ("waterdrum", 50, [0, 2], 1, 56)]},
        "caravans": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(1, "voices", -1, 50)], "drums": HD_DRUM},
        "crossings": {"lead": [("voices", 0), ("flute", 0), ("voices", 0)], "join": [(0, "voices", -1, 48)], "drums": HD_DRUM},
        "steam": {"lead": [("fiddle", 0), ("voices", 0), ("fiddle", 0)], "join": [(1, "fiddle", -1, 42)], "drums": HD_DRUM},
        "shared": {"lead": [("voices", 0), ("strings", 0), ("fiddle", 0)], "join": [(1, "voices", -1, 48), (2, "voices", 0, 50)], "drums": HD_DRUM},
    },
}

# The Maghreb's two themes, composed for the atlas: a nūba of the Andalusi tradition (the ceremonial one),
# in the slow six of the basīṭ, and an ahidus of the Amazigh Middle Atlas (the folk one), a pentatonic call
# and answer over the bendir. From the lyres, pipes and frame drums of Carthage, the water organ of Roman
# Africa, the oud, ney, rbab and tar of the Islamic cities, the ghaita and qraqeb of the countryside and the
# brotherhoods, the violin held on the knee in the Andalusi orchestras, to a film orchestra.
TAR6 = [("tar", 64, [0, 2, 3, 4, 5], 0, 38), ("darbuka", 48, [0, 3], 0, 54)]
BENDIR = [("bendir", 45, [0, 3, 4], 0, 58), ("clap", 76, [1.5, 4.5], 1, 40)]
MAGHREB = {
    "nuba": {
        "early": {"lead": [("kinnor", 0), ("pipes", 0), ("kinnor", 0)], "join": [(2, "pipes", 0, 40)], "drums": [("tof", 45, [0, 3], 0, 54)]},
        "classical": {"lead": [("kinnor", 0), ("pipes", 0), ("hydraulis", 0)], "join": [(1, "kinnor", -1, 44)], "hold": ("hydraulis", -1, 2), "drums": [("tof", 45, [0, 3], 0, 54), ("cymbals", 80, [0], 2, 30)]},
        "caravans": {"lead": [("oud", 0), ("ney", 0), ("rbab", 0)], "join": [(1, "oud", -1, 46), (2, "ney", 0, 40)], "drums": TAR6},
        "crossings": {"lead": [("rbab", 0), ("voices", 0), ("oud", 0)], "join": [(0, "oud", -1, 46), (1, "rbab", 0, 44)], "drums": TAR6},
        "steam": {"lead": [("kamanja", 0), ("voices", 0), ("kamanja", 0)], "join": [(0, "oud", -1, 46), (1, "kamanja", 0, 44), (2, "qanun", 0, 40)], "drums": TAR6},
        "shared": {"lead": [("kamanja", 0), ("strings", 0), ("horn", 0)], "join": [(0, "oud", -1, 44), (2, "kamanja", 0, 46)], "drums": TAR6},
    },
    "ahidus": {
        "early": {"lead": [("voices", 0), ("pipes", 0), ("voices", 0)], "join": [(1, "voices", -1, 46)], "drums": [("tof", 45, [0, 3, 4], 0, 56), ("clap", 76, [1.5, 4.5], 1, 40)]},
        "classical": {"lead": [("pipes", 0), ("voices", 0), ("pipes", 0)], "join": [(1, "voices", -1, 46)], "drums": [("tof", 45, [0, 3, 4], 0, 56), ("clap", 76, [1.5, 4.5], 1, 40)]},
        "caravans": {"lead": [("voices", 0), ("voices", 0), ("ghaita", 0)], "join": [(1, "voices", -1, 50)], "drums": BENDIR},
        "crossings": {"lead": [("ghaita", 0), ("voices", 0), ("ghaita", 0)], "join": [(1, "voices", -1, 50)], "drums": BENDIR + [("qraqeb", 80, [0, 1, 1.5, 3, 4, 4.5], 1, 30)]},
        "steam": {"lead": [("loutar", 0), ("ghaita", 0), ("voices", 0)], "join": [(0, "loutar", -1, 42), (2, "voices", -1, 46)], "drums": BENDIR},
        "shared": {"lead": [("ghaita", 0), ("strings", 0), ("loutar", 0)], "join": [(0, "loutar", -1, 40), (2, "voices", 0, 48)], "drums": BENDIR},
    },
}
EGYPT_BEAT = {"hymn": [0.8, 0.76, 0.75, 0.72, 0.7, 0.68], "nile": [0.46, 0.45, 0.44, 0.43, 0.42, 0.42]}
# Four more: the Taíno of the Caribbean, an areíto, the guide's line sung back by the dancers over the hollow
# log drum (the ceremonial one), and a batey dance on the cane flute with maracas and güiro (the folk one); the
# Spanish guitar and Africa's drums join from the sixteenth century, as the islands' music became creole.
MAYO = [("mayohuacan", 45, [0, 1.5, 2], 0, 56), ("maracas", 76, [0, 1, 2, 3], 0, 40)]
GUIRO = ("guiro", 76, [0.5, 1.5, 2.5, 3.5], 1, 34)
TAINO = {
    "areito": {
        "early": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "respond": [("men", -1, 76)], "drums": MAYO},
        "classical": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "respond": [("men", -1, 76)], "drums": MAYO},
        "caravans": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "respond": [("men", -1, 78)], "join": [(2, "flute", 1, 34)], "drums": MAYO},
        "crossings": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "respond": [("men", -1, 78)], "join": [(1, "guitar", -1, 36)], "drums": MAYO + [("drum", 45, [0, 1.5, 3], 2, 46)]},
        "steam": {"lead": [("voices", 0), ("guitar", 0), ("voices", 0)], "respond": [("men", -1, 76)], "pulse": [("guitar", 1, 38, 0.5, [-12, -5])], "drums": [("drum", 45, [0, 1.5, 3], 0, 52), ("maracas", 76, [0, 1, 2, 3], 0, 38)]},
        "shared": {"lead": [("voices", 0), ("strings", 0), ("horn", 0)], "respond": [("men", -1, 74)], "drums": MAYO},
    },
    "batey": {
        "early": {"lead": [("flute", 0), ("voices", 0), ("flute", 0)], "drums": MAYO + [GUIRO]},
        "classical": {"lead": [("flute", 0), ("voices", 0), ("flute", 0)], "join": [(2, "voices", -1, 40)], "drums": MAYO + [GUIRO]},
        "caravans": {"lead": [("flute", 0), ("voices", 0), ("flute", 0)], "join": [(1, "voices", -1, 40)], "drums": MAYO + [GUIRO]},
        "crossings": {"lead": [("flute", 0), ("voices", 0), ("flute", 0)], "join": [(2, "guitar", -1, 36)], "drums": MAYO + [GUIRO]},
        "steam": {"lead": [("guitar", 0), ("flute", 0), ("guitar", 0)], "pulse": [("guitar", 1, 38, 0.5, [-12, -5])], "drums": [("drum", 45, [0, 1.5, 3], 0, 50), GUIRO]},
        "shared": {"lead": [("guitar", 0), ("strings", 0), ("flute", 0)], "join": [(1, "guitar", -1, 36)], "drums": [("maracas", 76, [0, 1, 2, 3], 0, 38), GUIRO]},
    },
}
# The Pueblos of the Rio Grande and the Colorado Plateau: a corn dance song, the men in one deep unison over the
# drum and gourd rattles (the ceremonial one), and a corn-grinding song, the women singing while a man plays
# the flute, as Castañeda saw in 1540 (the folk one); the fiddle and guitar of the Spanish missions after 1600.
PDRUM = [("drum", 45, [0, 1, 2, 3], 0, 56), ("rattles", 76, [0, 1, 2, 3], 1, 38)]
PUEBLO = {
    "corn": {
        "early": {"lead": [("men", 0), ("men", 0), ("men", 0)], "drums": PDRUM},
        "classical": {"lead": [("men", 0), ("men", 0), ("men", 0)], "join": [(2, "men", -1, 46)], "drums": PDRUM},
        "caravans": {"lead": [("men", 0), ("men", 0), ("men", 0)], "join": [(1, "men", -1, 46)], "drums": PDRUM},
        "crossings": {"lead": [("men", 0), ("men", 0), ("men", 0)], "join": [(1, "men", -1, 46), (2, "fiddle", 0, 36)], "drums": PDRUM},
        "steam": {"lead": [("men", 0), ("fiddle", 0), ("men", 0)], "join": [(0, "men", -1, 46)], "drums": PDRUM},
        "shared": {"lead": [("men", 0), ("strings", 0), ("horn", 0)], "join": [(0, "men", -1, 46)], "drums": PDRUM},
    },
    "grinding": {
        "early": {"lead": [("flute", 0), ("women", 0), ("women", 0)], "join": [(2, "flute", 0, 38)], "drums": [("drum", 45, [0, 2], 1, 40)]},
        "classical": {"lead": [("flute", 0), ("women", 0), ("women", 0)], "join": [(2, "flute", 0, 38)], "drums": [("drum", 45, [0, 2], 1, 40)]},
        "caravans": {"lead": [("flute", 0), ("women", 0), ("flute", 0)], "join": [(1, "flute", 0, 38)], "drums": [("drum", 45, [0, 2], 1, 40)]},
        "crossings": {"lead": [("flute", 0), ("women", 0), ("flute", 0)], "join": [(1, "flute", 0, 38), (2, "guitar", -1, 34)], "drums": [("drum", 45, [0, 2], 1, 40)]},
        "steam": {"lead": [("fiddle", 0), ("women", 0), ("flute", 0)], "pulse": [("guitar", 0, 36, 1, [-12, -5])]},
        "shared": {"lead": [("flute", 0), ("strings", 0), ("women", 0)], "join": [(1, "flute", 0, 36)]},
    },
}
# The Northwest Coast and the Columbia: a welcome song, the men singing together in their canoes with carved
# rattles and the box drum, as Cook's crews heard at Nootka Sound in 1778 (the ceremonial one), and a steersman's
# song, the paddles striking the gunwales (the folk one); the traders' fiddles, and the brass bands of the
# coast's villages from the 1870s.
BOX = [("boxdrum", 45, [0, 1, 2, 3], 0, 54), ("rattle", 76, [0, 1, 2, 3], 1, 38)]
PADDLES = ("paddles", 76, [0, 2], 0, 50)
NORTHWEST = {
    "welcome": {
        "early": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(0, "men", -1, 48)], "drums": BOX},
        "classical": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(0, "men", -1, 48)], "drums": BOX},
        "caravans": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(0, "men", -1, 50), (2, "whistle", 1, 30)], "drums": BOX},
        "crossings": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(0, "men", -1, 50), (2, "whistle", 1, 30)], "drums": BOX},
        "steam": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "join": [(0, "men", -1, 48), (1, "brass", -1, 40)], "drums": BOX},
        "shared": {"lead": [("voices", 0), ("strings", 0), ("horn", 0)], "join": [(0, "men", -1, 46)], "drums": BOX},
    },
    "paddle": {
        "early": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "respond": [("men", -1, 76)], "drums": [PADDLES]},
        "classical": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "respond": [("men", -1, 76)], "drums": [PADDLES]},
        "caravans": {"lead": [("voices", 0), ("whistle", 0), ("voices", 0)], "respond": [("men", -1, 78)], "drums": [PADDLES, ("boxdrum", 45, [0], 1, 44)]},
        "crossings": {"lead": [("voices", 0), ("whistle", 0), ("voices", 0)], "respond": [("men", -1, 78)], "drums": [PADDLES, ("boxdrum", 45, [0], 1, 44)]},
        "steam": {"lead": [("voices", 0), ("fiddle", 0), ("voices", 0)], "respond": [("men", -1, 76)], "join": [(2, "brass", -1, 38)], "drums": [PADDLES]},
        "shared": {"lead": [("voices", 0), ("strings", 0), ("fiddle", 0)], "respond": [("men", -1, 74)], "drums": [PADDLES]},
    },
}
# The Khoikhoi of the Cape: a reed-pipe dance, each pipe giving its one note in turn, high and low, as da Gama's
# men heard at Mossel Bay in 1497 (the ceremonial one), and a herding song in a lilting three, the women
# answering (the folk one); from the eighteenth century the ramkie and the fiddle, then the ghoema drum.
KHOIKHOI = {
    "reed": {
        "early": {"lead": [("pipes", 0), ("pipes", 0), ("pipes", 0)], "join": [(0, "lowpipes", -1, 50)], "drums": [("clap", 76, [0, 2], 1, 36)]},
        "classical": {"lead": [("pipes", 0), ("pipes", 0), ("pipes", 0)], "join": [(0, "lowpipes", -1, 50)], "thirds": ("lowpipes", 1, 42), "drums": [("clap", 76, [0, 2], 1, 36)]},
        "caravans": {"lead": [("pipes", 0), ("pipes", 0), ("pipes", 0)], "join": [(0, "lowpipes", -1, 50)], "thirds": ("lowpipes", 1, 42), "drums": [("clap", 76, [0, 1, 2, 3], 1, 34)]},
        "crossings": {"lead": [("pipes", 0), ("pipes", 0), ("pipes", 0)], "join": [(0, "lowpipes", -1, 50), (2, "fiddle", 0, 34)], "thirds": ("lowpipes", 1, 42), "drums": [("clap", 76, [0, 1, 2, 3], 1, 34)]},
        "steam": {"lead": [("pipes", 0), ("fiddle", 0), ("pipes", 0)], "join": [(0, "lowpipes", -1, 48)], "drums": [("ghoema", 45, [0, 1.5, 2, 3], 0, 50)]},
        "shared": {"lead": [("pipes", 0), ("strings", 0), ("horn", 0)], "join": [(0, "lowpipes", -1, 46)], "drums": [("clap", 76, [0, 2], 0, 34)]},
    },
    "herding": {
        "early": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "respond": [("women", 0, 74)], "drums": [("clap", 76, [0], 1, 38)]},
        "classical": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "respond": [("women", 0, 74)], "drums": [("clap", 76, [0], 1, 38)]},
        "caravans": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "respond": [("women", 0, 76)], "join": [(2, "pipes", 0, 34)], "drums": [("clap", 76, [0, 2], 1, 38)]},
        "crossings": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)], "respond": [("women", 0, 76)], "join": [(1, "ramkie", -1, 38)], "drums": [("clap", 76, [0, 2], 1, 38)]},
        "steam": {"lead": [("ramkie", 0), ("voices", 0), ("fiddle", 0)], "respond": [("women", 0, 74)], "pulse": [("ramkie", 1, 38, 1, [-12, -5, 0])], "drums": [("ghoema", 45, [0, 1.5], 0, 48)]},
        "shared": {"lead": [("voices", 0), ("strings", 0), ("ramkie", 0)], "respond": [("women", 0, 74)], "drums": [("clap", 76, [0], 0, 34)]},
    },
}

# The United States and English Canada, heard only from their colonies on: Amazing Grace, to the tune New
# Britain as The Southern Harmony printed it (the ceremonial one), and the Shakers' Simple Gifts (the folk one).
# Colonial psalm singing, fife, drum and fiddle; then the banjo, the parlour piano, the reed organ and the
# brass bands of the nineteenth century; and an orchestra in the manner of Appalachian Spring.
AMERICANA = {
    "grace": {
        "early": {"lead": [("voices", 0), ("choir", 0), ("voices", 0)]},
        "classical": {"lead": [("voices", 0), ("choir", 0), ("voices", 0)]},
        "caravans": {"lead": [("voices", 0), ("choir", 0), ("voices", 0)]},
        "crossings": {"lead": [("voices", 0), ("choir", 0), ("voices", 0)], "join": [(1, "choir", -1, 44), (2, "fiddle", 0, 34)]},
        "steam": {"lead": [("voices", 0), ("fiddle", 0), ("choir", 0)], "join": [(2, "choir", -1, 44), (2, "brass", -1, 36)], "hold": ("organ", -1, 0)},
        "shared": {"lead": [("voices", 0), ("strings", 0), ("horn", 0)], "join": [(0, "choir", -1, 42)], "hold": ("organ", -1, 0)},
    },
    "gifts": {
        "early": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)]},
        "classical": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)]},
        "caravans": {"lead": [("voices", 0), ("voices", 0), ("voices", 0)]},
        "crossings": {"lead": [("fiddle", 0), ("fife", 0), ("fiddle", 0)], "join": [(2, "fife", 0, 34)], "drums": [("drum", 45, [0, 2], 1, 44), ("drum", 45, [1.5, 3.5], 2, 34)]},
        "steam": {"lead": [("fiddle", 0), ("banjo", 0), ("voices", 0)], "join": [(2, "piano", -1, 36)], "pulse": [("banjo", 1, 38, 0.5, [-12, -5])]},
        "shared": {"lead": [("strings", 0), ("fiddle", 0), ("horn", 0)], "join": [(1, "harp", -1, 34)]},
    },
}

PERSIA_BEAT = {"royal": [0.8, 0.76, 0.74, 0.72, 0.7, 0.68], "shesh": [0.34, 0.32, 0.31, 0.3, 0.29, 0.28]}
TURKS_BEAT = {"mehter": [0.6, 0.58, 0.56, 0.55, 0.54, 0.54], "turku": [0.22, 0.21, 0.21, 0.2, 0.2, 0.2]}
IBERIA_BEAT = {"cantiga": [0.55, 0.52, 0.5, 0.48, 0.46, 0.45], "riu": [0.5, 0.48, 0.46, 0.45, 0.44, 0.42]}
FRANCE_BEAT = {"armed": [0.48, 0.45, 0.45, 0.42, 0.42, 0.4], "fontaine": [0.62, 0.6, 0.58, 0.56, 0.55, 0.54]}
GERMANY_BEAT = {"ros": [0.8, 0.75, 0.75, 0.7, 0.68, 0.66], "innsbruck": [0.75, 0.72, 0.7, 0.66, 0.64, 0.62]}
NORSE_BEAT = {"christian": [0.62, 0.6, 0.58, 0.56, 0.55, 0.54], "varmeland": [0.62, 0.6, 0.58, 0.56, 0.55, 0.54]}
INUIT_BEAT = {"qilaut": [0.46, 0.44, 0.42, 0.42, 0.4, 0.4], "katajjaq": [0.3, 0.29, 0.28, 0.27, 0.26, 0.26]}
MISSISSIPPIAN_BEAT = {"stomp": [0.5, 0.48, 0.47, 0.46, 0.45, 0.45], "cane": [0.6, 0.58, 0.56, 0.55, 0.54, 0.52]}
HAUDENOSAUNEE_BEAT = {"feather": [0.34, 0.33, 0.32, 0.31, 0.3, 0.3], "shuffle": [0.38, 0.37, 0.36, 0.35, 0.34, 0.34]}
MAGHREB_BEAT = {"nuba": [0.46, 0.44, 0.42, 0.42, 0.4, 0.4], "ahidus": [0.28, 0.27, 0.26, 0.26, 0.25, 0.25]}
AUSTRALIA_BEAT = {"songline": [0.5, 0.48, 0.47, 0.46, 0.45, 0.44], "manikay": [0.36, 0.35, 0.34, 0.34, 0.33, 0.32]}
SIBERIA_BEAT = {"algys": [0.42, 0.41, 0.4, 0.39, 0.38, 0.38], "long": [0.62, 0.6, 0.58, 0.56, 0.55, 0.54]}
SAHARA_BEAT = {"imzad": [0.62, 0.6, 0.58, 0.56, 0.55, 0.54], "tende": [0.32, 0.31, 0.3, 0.3, 0.29, 0.29]}
AMAZONIA_BEAT = {"tupi": [0.42, 0.41, 0.4, 0.39, 0.38, 0.38], "maraca": [0.3, 0.29, 0.29, 0.28, 0.28, 0.27]}
TAINO_BEAT = {"areito": [0.48, 0.47, 0.46, 0.45, 0.44, 0.43], "batey": [0.3, 0.29, 0.29, 0.28, 0.28, 0.27]}
PUEBLO_BEAT = {"corn": [0.46, 0.45, 0.44, 0.44, 0.43, 0.42], "grinding": [0.56, 0.55, 0.54, 0.53, 0.52, 0.5]}
NORTHWEST_BEAT = {"welcome": [0.6, 0.58, 0.57, 0.56, 0.55, 0.54], "paddle": [0.4, 0.39, 0.38, 0.38, 0.37, 0.36]}
AMERICANA_BEAT = {"grace": [0.62, 0.6, 0.6, 0.58, 0.56, 0.54], "gifts": [0.42, 0.41, 0.4, 0.4, 0.39, 0.38]}
KHOIKHOI_BEAT = {"reed": [0.36, 0.35, 0.35, 0.34, 0.34, 0.33], "herding": [0.34, 0.33, 0.33, 0.32, 0.32, 0.31]}
POLYNESIA_BEAT = {"mele": [0.5, 0.48, 0.46, 0.46, 0.45, 0.44], "canoe": [0.36, 0.35, 0.34, 0.34, 0.33, 0.32]}
RUSSIA_BEAT = {"tsar": [0.8, 0.76, 0.75, 0.72, 0.7, 0.7], "uchnem": [0.75, 0.72, 0.7, 0.68, 0.66, 0.65]}

MAYA_BEAT = {"tun": [0.8, 0.76, 0.72, 0.7, 0.66, 0.64], "son": [0.34, 0.32, 0.31, 0.3, 0.29, 0.28]}
ETHIOPIA_BEAT = {"zema": [0.85, 0.8, 0.8, 0.76, 0.72, 0.7], "tizita": [0.34, 0.32, 0.31, 0.3, 0.29, 0.28]}
GRIOT_BEAT = {"fasa": [0.66, 0.62, 0.6, 0.58, 0.56, 0.55], "lamban": [0.22, 0.21, 0.2, 0.2, 0.19, 0.19]}
SWAHILI_BEAT = {"maulidi": [0.78, 0.74, 0.72, 0.7, 0.68, 0.66], "taarab": [0.5, 0.47, 0.46, 0.45, 0.44, 0.42]}

EUROPE_BEAT = {"emmanuel":[0.95, 0.85, 0.82, 0.75, 0.7, 0.7], "greensleeves": [0.8, 0.72, 0.66, 0.6, 0.58, 0.56]}
MAQAM_BEAT = {"hilali": [0.78, 0.7, 0.66, 0.6, 0.6, 0.58], "doos": [0.62, 0.56, 0.52, 0.5, 0.48, 0.46]}
LATER_THEME = {}
for table, beats, scores in ((EUROPE, EUROPE_BEAT, {"emmanuel": "veni-emmanuel", "greensleeves": "greensleeves"}), (MAQAM, MAQAM_BEAT, {"hilali": "hilali", "doos": "doos-ya-lellee"}), (GREEK, GREEK_BEAT, {"calliope": "calliope", "lullaby": "greek-lullaby"}), (ANDES, ANDES_BEAT, {"hanac": "hanacpachap", "huayno": "huayno"}), (STEPPE, STEPPE_BEAT, {"urtyn": "urtyn-duu", "gallop": "gallop"}), (MEXICA, MEXICA_BEAT, {"teo": "teocuicatl", "son": "son"}),
                              (MAYA, MAYA_BEAT, {"tun": "xajoj-tun", "son": "maya-son"}), (ETHIOPIA, ETHIOPIA_BEAT, {"zema": "zema", "tizita": "tizita"}),
                              (GRIOT, GRIOT_BEAT, {"fasa": "fasa", "lamban": "lamban"}), (SWAHILI, SWAHILI_BEAT, {"maulidi": "maulidi", "taarab": "taarab"}),
                              (IBERIA, IBERIA_BEAT, {"cantiga": "cantiga-100", "riu": "riu-riu-chiu"}), (FRANCE, FRANCE_BEAT, {"armed": "lhomme-arme", "fontaine": "claire-fontaine"}),
                              (GERMANY, GERMANY_BEAT, {"ros": "es-ist-ein-ros", "innsbruck": "innsbruck"}), (NORSE, NORSE_BEAT, {"christian": "kong-christian", "varmeland": "ack-varmeland"}),
                              (RUSSIA, RUSSIA_BEAT, {"tsar": "god-save-the-tsar", "uchnem": "ej-uchnem"}),
                              (EGYPT, EGYPT_BEAT, {"hymn": "egypt-hymn", "nile": "nile-song"}), (PERSIA, PERSIA_BEAT, {"royal": "naqqareh-khaneh", "shesh": "shesh-o-hasht"}),
                              (TURKS, TURKS_BEAT, {"mehter": "mehter-march", "turku": "turku"}),
                              (INUIT, INUIT_BEAT, {"qilaut": "qilaut-song", "katajjaq": "katajjaq"}), (MISSISSIPPIAN, MISSISSIPPIAN_BEAT, {"stomp": "stomp-dance", "cane": "cane-flute"}),
                              (HAUDENOSAUNEE, HAUDENOSAUNEE_BEAT, {"feather": "feather-dance", "shuffle": "shuffle-dance"}), (MAGHREB, MAGHREB_BEAT, {"nuba": "nuba", "ahidus": "ahidus"}),
                              (POLYNESIA, POLYNESIA_BEAT, {"mele": "mele-pahu", "canoe": "canoe-song"}),
                              (AUSTRALIA, AUSTRALIA_BEAT, {"songline": "songline", "manikay": "manikay"}), (SIBERIA, SIBERIA_BEAT, {"algys": "algys", "long": "long-song-north"}),
                              (SAHARA, SAHARA_BEAT, {"imzad": "imzad", "tende": "tende"}), (AMAZONIA, AMAZONIA_BEAT, {"tupi": "tupi-song", "maraca": "maraca-dance"}),
                              (TAINO, TAINO_BEAT, {"areito": "areito", "batey": "batey-dance"}), (PUEBLO, PUEBLO_BEAT, {"corn": "corn-dance", "grinding": "grinding-song"}),
                              (NORTHWEST, NORTHWEST_BEAT, {"welcome": "welcome-song", "paddle": "paddle-song"}), (KHOIKHOI, KHOIKHOI_BEAT, {"reed": "reed-dance", "herding": "herding-song"}),
                              (AMERICANA, AMERICANA_BEAT, {"grace": "amazing-grace", "gifts": "simple-gifts"})):
    # A key is the theme's tune prefix; the Maya's son is "mayason" so its files don't meet the Mexica's.
    for th, eras in table.items():
        sc = json.loads((SCORES / f"{scores[th]}.json").read_text())
        key = "mayason" if scores[th] == "maya-son" else th
        scale = {p % 12 for p, _, _ in parse_notes(sc["notes"], sc["transpose"]) if p is not None}
        for i, era in enumerate(ERA_KEYS):
            spec = eras[era]
            assert f"{key}-{era}" not in LATER_THEME, f"two arrangements would both be {key}-{era}.mid"
            LATER_THEME[f"{key}-{era}"] = (scores[th], theme(f"{key}_{era}", members_of(spec), beats[th][i], LEVELS[era], arranged(spec, sc.get("meter", 4), scale), top=62, transpose=sc["transpose"], bars=1, taiko=era == "shared" and table is not PERSIA))
# Gamelan and mbira: the orchestra stays light (a gamelan carries its own harmony), and their own arrangers.
for th, score, cycle in (("gending", "gending-pelog", 32), ("dolanan", "dolanan", 16)):
    for i, era in enumerate(ERA_KEYS):
        LATER_THEME[f"{th}-{era}"] = (score, theme(f"{th}_{era}", GAMELAN_MEMBERS, GAMELAN_BEAT[th][i], [min(x, 2) for x in LEVELS[era]], gamelan(GAMELAN[th][era], cycle), top=60, transpose=0))
for th, score in (("mbira", "mbira-cycle"), ("song", "call-response")):
    for i, era in enumerate(ERA_KEYS):
        key = "cycle" if th == "mbira" else "song"
        assert f"{th}-{era}" not in LATER_THEME, f"two arrangements would both be {th}-{era}.mid"
        LATER_THEME[f"{th}-{era}"] = (score, theme(f"{th}_{era}", MBIRA_MEMBERS, MBIRA_BEAT[key][i], [min(x, 2.5) for x in LEVELS[era]], mbira(MBIRA[key][era]), top=60, transpose=0, bars=1))


ROME_THEME = {
    "sol-early": ("helios", theme("sol_early", ["kithara", "tibia", "tympanum"], 0.75, [0, 1, 1], _sol_early, top=60, transpose=-7, bars=2)),
    "sol-classical": ("helios", theme("sol_classical", ["kithara", "tibia", "cornu", "hydraulis", "tympanum", "crotala"], 0.62, [1, 2, 3], _sol_classical, top=62, transpose=-7, bars=2)),
    "sol-caravans": ("helios", theme("sol_caravans", ["cantores", "organum", "campane"], 0.7, [1, 1, 2], _sol_caravans, top=60, transpose=-7, bars=2)),
    "sol-crossings": ("helios", theme("sol_crossings", ["flauto", "tromba", "cembalo", "viola"], 0.6, [1, 2, 3], _sol_crossings, top=62, transpose=-7, bars=2)),
    "sol-steam": ("helios", theme("sol_steam", ["oboe", "tromba", "strings", "harp"], 0.62, [2, 3, 3.5], _sol_steam, top=64, transpose=-7, bars=2)),
    "sol-shared": ("helios", theme("sol_shared", ["pianoforte", "strings", "horn", "tromba"], 0.62, [2, 3, 4], _sol_shared, top=64, transpose=-7, bars=2, taiko=True)),
    "seikilos-early": ("seikilos", theme("seikilos_early", ["kithara", "tibia"], 0.8, [0, 1, 1], _seik_early, top=62, transpose=-2, bars=1)),
    "seikilos-classical": ("seikilos", theme("seikilos_classical", ["kithara", "tibia", "crotala"], 0.7, [1, 1, 2], _seik_classical, top=64, transpose=-2, bars=1)),
    "seikilos-caravans": ("seikilos", theme("seikilos_caravans", ["vielle", "flauto", "liuto", "tympanum"], 0.66, [1, 1, 2], _seik_caravans, top=64, transpose=-2, bars=1)),
    "seikilos-crossings": ("seikilos", theme("seikilos_crossings", ["liuto", "flauto", "viola", "cembalo"], 0.62, [1, 2, 2], _seik_crossings, top=64, transpose=-2, bars=1)),
    "seikilos-steam": ("seikilos", theme("seikilos_steam", ["mandolino", "oboe", "strings"], 0.6, [2, 2, 3], _seik_steam, top=66, transpose=-2, bars=1)),
    "seikilos-shared": ("seikilos", theme("seikilos_shared", ["pianoforte", "strings", "horn", "oboe"], 0.6, [2, 3, 4], _seik_shared, top=66, transpose=-2, bars=1)),
}


THEME = {
    "molihua-early": ("molihua", theme("molihua_early", ["xun", "se", "bianzhong", "bianqing", "tezhong", "drum"], 0.9, [0, 1, 1], _early, top=62)),
    "molihua-classical": ("molihua", theme("molihua_classical", ["qin", "xiao", "se", "bianzhong"], 0.8, [1, 1, 2], _classical, top=64)),
    "molihua-caravans": ("molihua", theme("molihua_caravans", ["pipa", "dizi", "sheng", "drum"], 0.68, [1, 2, 2], _caravans)),
    "molihua-crossings": ("molihua", theme("molihua_crossings", ["huqin", "dizi", "pipa", "clapper", "woodblock"], 0.6, [2, 2, 3], _crossings)),
    "molihua-steam": ("molihua", theme("molihua_steam", ["suona", "sheng", "drum", "cymbals", "gong"], 0.55, [2, 3, 3], _steam, top=68)),
    "molihua-shared": ("molihua", theme("molihua_shared", ["huqin", "dizi", "yangqin"], 0.55, [2, 3, 4], _shared, taiko=True)),
    "march-early": ("guiding-march", theme("march_early", ["bianzhong", "xun", "tezhong", "bianqing", "drum"], 0.85, [0, 1, 1], _m_early, top=62, transpose=-3)),
    "march-classical": ("guiding-march", theme("march_classical", ["sheng", "xiao", "bianzhong", "drum"], 0.8, [1, 1, 2], _m_classical, top=64, transpose=-3)),
    "march-caravans": ("guiding-march", theme("march_caravans", ["guanzi", "dizi", "sheng", "yunluo", "drum", "clapper"], 0.76, [1, 2, 2], _m_caravans, transpose=-3)),
    "march-crossings": ("guiding-march", theme("march_crossings", ["guanzi", "dizi", "sheng", "yunluo", "drum", "clapper"], 0.72, [2, 2, 3], _m_crossings, transpose=-3)),
    "march-steam": ("guiding-march", theme("march_steam", ["suona", "sheng", "drum", "cymbals", "gong"], 0.7, [2, 3, 3.5], _m_steam, top=68, transpose=-3)),
    "march-shared": ("guiding-march", theme("march_shared", ["strings", "horn", "dizi", "suona", "timpani"], 0.7, [2, 3, 4], _m_shared, taiko=True, transpose=-3)),
}


def bars_of(start: float, total: float, beat: float, meter: int, pickup: float, ends: list[float], level: float):
    """Windows of one bar each from `start`, the first only as long as the pickup."""
    out = []
    t = start
    first = pickup * beat
    while t < start + total - 1e-6:
        b = min(start + total, t + (first or meter * beat))
        first = 0
        out.append((t, b, level, any(t < e <= b + 1e-6 for e in ends)))
        t = b
    return out


def roman(levels: list[float]):
    """A Greek song as a Roman house would hear it: the kithara alone first, then the tibia takes the tune
    with the kithara plucking the bass of each bar beneath it, the water organ holding the bar's first note.
    Each time through, the orchestra beneath them a little fuller (`levels`, one for each time)."""

    def arrange(score: dict) -> list[Track]:
        T = tracks(["kithara", "tibia", "hydraulis"] + ORCHESTRA)
        beat, meter, pickup = score["beat"], score["meter"], score.get("pickup", 0)
        notes = parse_notes(score["notes"], score.get("transpose", 0))
        t = 0.5
        for rep, level in enumerate(levels):
            b = 0.0
            melody: list[tuple[float, float, int]] = []
            ends: list[float] = []
            for pitch, beats, end in notes:
                at = t + b * beat
                dur = beats * beat * 0.95
                if pitch is not None:
                    if rep == 0:
                        T["kithara"].note(at, dur, pitch, 88)
                    else:
                        T["tibia"].note(at, dur, pitch, 84)
                        if rep == len(levels) - 1:
                            T["kithara"].note(at + 0.02, dur, pitch - 12, 54)
                    melody.append((at, beats * beat, pitch))
                bar_pos = (b - pickup) % meter
                if rep > 0 and pitch is not None and abs(bar_pos) < 1e-6:
                    T["kithara"].note(at, beat * 0.9, pitch - 12, 60)
                    T["hydraulis"].note(at, meter * beat * 0.95, pitch - 12, 46)
                if end:
                    T["kithara"].marker(at + beats * beat, "cadence")
                    ends.append(at + beats * beat)
                b += beats
            orchestra(T, melody, bars_of(t, b * beat, beat, meter, pickup, ends, level), beat=beat, top=69, swell_in=t if level >= 3 else 0)
            t += b * beat + beat * 2
            T["kithara"].marker(t, "stanza")
        return list(T.values())

    return arrange


# Airs: the music of the empty places (the open sea, the ice), where no one lived to have music of their own.
# Whoever travels there plays the air, each tradition with its own players of the age and its own manner, the
# arrangement of its folk theme, and no drums. Files: air-<air>-<tradition>-<era>.mid.
AIRS = {"open-sea": (0.55, True), "the-ice": (0.85, True)}
TABLES = {"chant": EUROPE, "maqam": MAQAM, "greek": GREEK, "andes": ANDES, "steppe": STEPPE, "mexica": MEXICA, "maya": MAYA, "ethiopia": ETHIOPIA, "griot": GRIOT, "swahili": SWAHILI,
          "iberia": IBERIA, "france": FRANCE, "germany": GERMANY, "norse": NORSE, "russia": RUSSIA, "egypt": EGYPT, "persia": PERSIA, "turks": TURKS, "inuit": INUIT,
          "mississippian": MISSISSIPPIAN, "haudenosaunee": HAUDENOSAUNEE, "maghreb": MAGHREB, "polynesia": POLYNESIA,
          "australia": AUSTRALIA, "siberia": SIBERIA, "sahara": SAHARA, "amazonia": AMAZONIA,
          "taino": TAINO, "pueblo": PUEBLO, "northwest": NORTHWEST, "khoikhoi": KHOIKHOI, "americana": AMERICANA}


# A verse led or answered by a player who has not yet arrived in some year of its era would be silence there: the
# player's track is dropped. Leads and answers must come from players there from the era's first year.
ERA_START = {"early": -10_000, "classical": -500, "caravans": 500, "crossings": 1400, "steam": 1800, "shared": 1900}
_arrivals = {t["id"]: {m["id"]: m.get("from", -10_000) for m in t.get("ensemble", {}).get("members", [])}
             for t in json.loads((ROOT / "data" / "soundscapes.json").read_text(encoding="utf-8"))["traditions"]}
_late = []
for _trad, _table in TABLES.items():
    for _th, _eras in _table.items():
        for _era, _spec in _eras.items():
            for _who in dict.fromkeys([m for m, _ in _spec["lead"]] + [r[0] for r in _spec.get("respond", [])]):
                _from = _arrivals.get(_trad, {}).get(_who)
                if _from is None:
                    _late.append(f"{_trad} {_th}-{_era}: {_who!r} is not in the ensemble")
                elif _from > ERA_START[_era]:
                    _late.append(f"{_trad} {_th}-{_era}: {_who!r} leads or answers a verse but only arrives in {_from}; let it join instead")
assert not _late, "\n".join(_late)

def air_players(trad: str, era: str, meter: int, scale: set[int], empty: bool):
    """Who plays an air for `trad` in `era`, and how: (members, play, keyword arguments for theme())."""
    if trad in TABLES:
        spec = list(TABLES[trad].values())[1][era]
        if empty:
            spec = {k: v for k, v in spec.items() if k not in ("drums", "pulse", "drone")}
        return members_of(spec), arranged(spec, meter, scale), {"top": 62, "bars": 1}
    if trad == "japan":
        return JAPAN_MEMBERS[era], JAPAN_PLAY[era], {"top": 62, "bars": 1}
    if trad == "raga":
        return INDIA_MEMBERS[era], INDIA_PLAY[era], {"top": 60, "bars": 1, "bed": _tanpura}
    if trad == "gamelan":
        return GAMELAN_MEMBERS, gamelan(GAMELAN["dolanan"][era], 16), {"top": 60}
    if trad == "mbira":
        return MBIRA_MEMBERS, mbira(MBIRA["song"][era]), {"top": 60, "bars": 1}
    if trad in ("china", "rome"):
        play = {"china": {"early": _early, "classical": _classical, "caravans": _caravans, "crossings": _crossings, "steam": _steam, "shared": _shared},
                "rome": {"early": _seik_early, "classical": _seik_classical, "caravans": _seik_caravans, "crossings": _seik_crossings, "steam": _seik_steam, "shared": _seik_shared}}[trad][era]
        members = {"china": {"early": ["xun", "se", "bianzhong", "bianqing", "tezhong", "drum"], "classical": ["qin", "xiao", "se", "bianzhong"], "caravans": ["pipa", "dizi", "sheng", "drum"],
                             "crossings": ["huqin", "dizi", "pipa", "clapper", "woodblock"], "steam": ["suona", "sheng", "drum", "cymbals", "gong"], "shared": ["huqin", "dizi", "yangqin"]},
                   "rome": {"early": ["kithara", "tibia"], "classical": ["kithara", "tibia", "crotala"], "caravans": ["vielle", "flauto", "liuto", "tympanum"],
                            "crossings": ["liuto", "flauto", "viola", "cembalo"], "steam": ["mandolino", "oboe", "strings"], "shared": ["pianoforte", "strings", "horn", "oboe"]}}[trad][era]
        return members, play, {"top": 62, "bars": 1}
    return None


AIR_THEME = {}
for air, (beat, empty) in AIRS.items():
    sc = json.loads((SCORES / f"{air}.json").read_text())
    scale = {p % 12 for p, _, _ in parse_notes(sc["notes"], 0) if p is not None}
    for trad in [*TABLES, "china", "rome", "japan", "raga", "gamelan", "mbira"]:
        for era in ERA_KEYS:
            members, play, kw = air_players(trad, era, sc.get("meter", 4), scale, empty)
            levels = [min(x, 1.5) for x in LEVELS[era][:2]] if empty else LEVELS[era][:2]
            AIR_THEME[f"air-{air}-{trad}-{era}"] = (air, theme(f"air_{air}_{trad}_{era}", members, beat, levels, play, transpose=0, **kw))


PIECES = {
    "guanju": guanju,
    "confucius-hymn": confucius_hymn,
    "madame-wang": madame_wang,
    "mama-hao-mingbai": mama_hao_mingbai,
    # The epitaph is a short, private song: strings and harp at most. Mesomedes wrote for Hadrian's court.
}


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    jobs = {**{n: (n, a) for n, a in PIECES.items()}, **THEME, **ROME_THEME, **ASIA_THEME, **LATER_THEME, **AIR_THEME}
    for name, (source, arrange) in jobs.items():
        score = json.loads((SCORES / f"{source}.json").read_text(encoding="utf-8"))
        size = write(OUT / f"{name}.mid", arrange(score))
        print(f"  {name}.mid: {size / 1000:.1f} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
