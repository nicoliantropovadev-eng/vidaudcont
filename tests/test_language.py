"""Projects in other languages (Spanish): English stretches cut, the verdict on the language, listed Spanish words."""
from vidaudcont.engine.analyzer import (Settings, default_settings, english_stretches, find_phrases, language_check,
                                        language_windows, suitability, word_list)


def piece(s, e, en, es, top=None):
    return [s, e, en, es, top or ("en" if en > es else "es"), max(en, es)]


def spanish_with_english(english=((30.0, 33.0), (60.0, 61.0)), length=600.0):
    out, t = [], 0.0
    while t < length:
        e = min(t + 3.0, length)
        hit = any(a < e and b > t for a, b in english)
        out.append(piece(t, e, 0.9, 0.05) if hit else piece(t, e, 0.0, 0.98))
        t = e
    return out


def test_speech_is_judged_in_pieces_of_about_three_seconds():
    w = language_windows([[0.0, 0.8], [1.0, 4.0], [5.0, 14.5]])
    assert w[0] == (1.0, 4.0) and len(w) == 4 and all(1.5 <= e - s <= 4.5 for s, e in w)


def test_english_stretches_are_cut_from_two_seconds_and_the_verdict():
    st = default_settings("es")
    assert st.language == "es" and not st.accent and not st.topic and not st.dialogue
    assert "suscrib*" in st.words
    pieces = spanish_with_english()
    assert [s[:2] for s in english_stretches(pieces)] == [[30.0, 33.0], [60.0, 63.0]]
    cuts, summary = language_check(pieces, st)
    assert [(c["start"], c["end"]) for c in cuts] == [(30.0, 33.0), (60.0, 63.0)]
    assert summary["english_n"] == 2 and summary["english_share"] == 0.01 and summary["target_share"] == 0.99
    res = {"language": dict(summary, target="es", english_unfit=st.english_unfit), "bg_music": {"share": 0.0}}
    assert suitability(res, False) == []

    # a cut moved out to the pauses between words, never into a word
    words = [[29.0, 30.4, "hola", 1.0], [32.8, 33.6, "thanks", 1.0]]
    assert language_check(pieces, st, words)[0][0] == {"start": 29.0, "end": 33.6, "reason": "речь на английском"}

    lots = spanish_with_english([(t, t + 3.0) for t in range(0, 600, 30)])  # 3 s of English every 30 s
    _, summary = language_check(lots, st)
    res["language"] = dict(summary, target="es", english_unfit=st.english_unfit)
    assert suitability(res, False) == ["МНОГО АНГЛИЙСКОГО"]

    st.english_cut = False
    assert language_check(pieces, st)[0] == []


def test_a_recording_in_another_language_does_not_fit():
    st = default_settings("es")
    pt = [piece(t, t + 3.0, 0.0, 0.2, "pt") for t in range(0, 300, 3)]
    _, summary = language_check(pt, st)
    res = {"language": dict(summary, target="es", english_unfit=10.0)}
    assert suitability(res, False) == ["НЕ ИСПАНСКИЙ ЯЗЫК"]


def test_british_english_heard_as_welsh_counts_as_english():
    st = default_settings("es")
    pieces = spanish_with_english(())
    pieces[10] = [30.0, 33.0, 0.95, 0.0, "cy", 0.93]  # language_pieces adds Welsh and Scots into P(English)
    _, summary = language_check(pieces, st)
    assert summary["english_n"] == 1 and "cy" not in summary["other"]


def test_spanish_words_are_found_without_their_accents():
    entries = word_list("Suscríbete, canal, dale like, vídeo")
    assert entries == ["suscribete", "canal", "dale like", "video"]
    words = [[0.0, 0.5, "¡Hola!", 1], [0.6, 1.2, "Suscribete", 1], [1.3, 1.8, "al", 1], [1.9, 2.5, "canal.", 1],
             [5.0, 5.5, "Dale", 1], [5.6, 6.0, "like.", 1], [9.0, 9.5, "Mira", 1], [9.6, 10.0, "los", 1],
             [10.1, 10.6, "vídeos.", 1], [14.0, 15.0, "Bueno.", 1]]
    found = find_phrases(words, entries, 20.0)
    assert [f["word"] for f in found] == ["Suscribete", "Dale like", "vídeos"]  # "canal": in the same phrase
    assert found[0]["start"] == 0.0 and found[0]["end"] >= 2.5
    assert Settings().language == "en"


def test_spanish_heard_as_galician_or_catalan_counts_as_spanish():
    st = default_settings("es")
    tops = ["es"] * 5 + ["gl"] * 3 + ["ca"] * 2
    pieces = [piece(3.0 * i, 3.0 * i + 3.0, 0.0, 0.4, top) for i, top in enumerate(tops * 10)]
    _, summary = language_check(pieces, st)
    assert summary["target_share"] == 1.0 and summary["other"] == {}
