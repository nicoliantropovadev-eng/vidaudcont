"""Finds what to cut from a recording of a (British English, medical) conversation.

Pipeline for one file:
  audio (phase-aware mono) -> speech segments (Silero VAD) -> per-second AudioSet tags (EfficientAT)
  -> breaks: intro/outro, pauses > max_gap, music, quiet speech, short leftovers -> cut list
  + phrases with listed words ("subscribe", "YouTube"…: Whisper with word times) -> cut as well
  + accent vote (CommonAccent ECAPA) + topic hint (Whisper excerpts + medical vocabulary).
The rules and thresholds were tuned against the user's manual cut lists (sheet rows 5-69).
"""
import json
import math
import os
import platform
import re
import subprocess
import sys
import tempfile
import threading
import unicodedata
from collections import Counter
from dataclasses import asdict, dataclass

import numpy as np

from .. import resources
from ..timecodes import fmt_time, format_cuts
from .topic import topic_score

KIND_MUSIC = "музыка"
KIND_SILENCE = "тишина"
KIND_QUIET_SOUNDS = "тихие звуки"
KIND_OTHER = "шум/другое"
KIND_NO_SPEECH = "нет речи"
KIND_MUSIC_UNDER = "музыка под речью"
KIND_QUIET_SPEECH = "тихая речь"
KIND_LEFTOVER = "короткий кусок между вырезами"
KIND_BG_MUSIC = "фоновая музыка под речью"
BG_MUSIC_WINDOW = 9     # seconds the music probability is averaged over: a music bed plays on, words come and go
BG_MUSIC_MIN_RUN = 10   # ... and cut when it stays up this long
UNFIT_MUSIC_SHARE = 0.5  # music under this share of the speech or more: the recording does not fit
LANG_UNFIT_SHARE = 0.5   # less of the speech than this heard in the project's language: the recording does not fit
WORDS_DEFAULT = "YouTube, subscribe, video, channel, actor, exam"
WORDS_DEFAULT_ES = "YouTube, suscríbete, suscrib*, canal, vídeo, campanita, dale like, patreon"
LANGUAGES = {"en": "английский", "es": "испанский"}


@dataclass
class Settings:
    max_gap: float = 7.0        # a pause longer than this is cut
    edge_min: float = 3.0       # silence/music before the first / after the last words is cut from this length
    music_min: float = 2.0      # music (between or under speech) from this length is cut
    music_thr: float = 0.30     # AudioSet "Music" probability treated as music
    bg_music: bool = True       # quiet background music under speech is cut too (see background_music)
    bg_music_thr: float = 0.10  # ... from this music probability averaged over BG_MUSIC_WINDOW s
    min_keep: float = 8.0       # speech left between two cuts shorter than this is cut as well
    quiet_enabled: bool = True  # cut stretches where people speak much more quietly than in the rest
    quiet_abs: float = -31.0    # ... speech level below this (dBFS, 90th pct of 30-ms speech frames) ...
    quiet_rel: float = -7.0     # ... and this many dB below the video's typical speech level
    quiet_win: float = 60.0     # ... measured over this window
    quiet_min: float = 20.0     # ... for at least this long
    blip_max: float = 1.5       # an isolated phrase shorter than this ...
    blip_isolation: float = 4.0  # ... with this much non-speech around it is not conversation
    event_db: float = 12.0      # a pause "has sounds" when its loud frames rise this far above the pause level
    prominent_db: float = 10.0  # ... and they are "prominent" when within this of the speech level
    other_min: float = 0.0      # cut prominent sounds from this length (0 = only via max_gap)
    short_gap: float = 5.0      # pauses short_gap..max_gap are listed as a hint (not cut)
    merge_gap: float = 1.0      # cuts closer than this are merged
    words: str = WORDS_DEFAULT  # phrases with these words are cut (comma-separated; forms like "videos" count too)
    words_phrase: bool = True   # ... the whole phrase (sentence) with the word, not only the word itself
    accent: bool = True
    topic: bool = True
    dialogue: bool = True       # tell a conversation (two voices taking turns) from a lecture or a voice-over
    only_suitable: bool = True  # "Cut all" cuts only what passes the checks turned on (accent, topic, conversation)
    auto_cut: bool = False      # what is analysed is cut (or its note written) at once, without "Cut all"
    threads: int = 0            # processor threads for analysis (0 = half of the logical cores)
    language: str = "en"        # spoken language of the project: "en" (British medical) or "es" (Spanish, any)
    english_cut: bool = True    # not English: stretches of English speech are cut ...
    english_min: float = 2.0    # ... from this length, s (an English word inside a sentence stays)
    english_unfit: float = 10.0  # ... and the recording does not fit with this % of its speech in English or more


def default_settings(language="en"):
    """The defaults of a project in this language: English projects check accent, topic and conversation;
    the others check only the language (any accent, any topic, any format) and cut other-language stretches."""
    if language == "en":
        return Settings()
    return Settings(language=language, accent=False, topic=False, dialogue=False, words=WORDS_DEFAULT_ES,
                    auto_cut=True)


ACCENT_NOTE = {"американский": "АМЕРИКАНСКИЙ АКЦЕНТ", "ирландский": "ИРЛАНДСКИЙ АКЦЕНТ",
               "австралийский": "АВСТРАЛИЙСКИЙ АКЦЕНТ", "индийский": "ИНДИЙСКИЙ АКЦЕНТ", "другой": "НЕ БРИТАНСКИЙ АКЦЕНТ"}
ACCENT_GROUP = {"england": "британский", "scotland": "британский", "wales": "британский",
                "ireland": "ирландский", "us": "американский", "canada": "американский",
                "australia": "австралийский", "newzealand": "австралийский", "indian": "индийский"}


# ---------------------------------------------------------------- audio
def load_audio(path, sr, with_info=False):
    """Mono float32 audio with a phase-aware downmix.

    A plain (L+R)/2 downmix cancels speech where one channel is polarity-inverted (the voice
    drops by ~40 dB and only hum is left). Per 0.5-s block the right channel is flipped when
    L and R are strongly anti-correlated. Streamed, so long files do not need much memory.
    """
    cmd = [resources.tool("ffmpeg"), "-v", "error", "-nostdin", "-i", path, "-vn", "-ac", "2",
           "-ar", str(sr), "-f", "f32le", "-"]
    blk = sr // 2
    ramp = int(0.02 * sr)
    chunks, sign, prev = [], [], 1.0
    with tempfile.TemporaryFile() as err:
        proc = resources.popen(cmd, stdout=subprocess.PIPE, stderr=err)
        while True:
            buf = proc.stdout.read(blk * 8)
            if not buf:
                break
            st = np.frombuffer(buf[: len(buf) // 8 * 8], dtype=np.float32).reshape(-1, 2)
            l, r = st[:, 0], st[:, 1]
            e_mid, e_side = float(np.sum((l + r) ** 2)), float(np.sum((l - r) ** 2))
            s = -1.0 if e_side > 4 * e_mid and e_side / max(len(l), 1) > 1e-7 else 1.0
            if s != prev and len(l) > ramp:
                g = np.full(len(l), s, np.float32)
                g[:ramp] = np.linspace(prev, s, ramp, dtype=np.float32)
                chunks.append((l + g * r) / 2)
            else:
                chunks.append((l + s * r) / 2)
            sign.append(s)
            prev = s
        proc.stdout.close()
        if proc.wait() != 0:
            err.seek(0)
            raise RuntimeError("ffmpeg не смог прочитать файл: " + err.read().decode(errors="replace")[-400:])
    mono = np.concatenate(chunks).astype(np.float32, copy=False) if chunks else np.zeros(0, np.float32)
    if with_info:
        sign = np.array(sign)
        return mono, {"phase_inverted_s": round(float((sign < 0).sum()) * 0.5, 1),
                      "phase_inverted_ranges": [[a * 0.5, b * 0.5] for a, b in runs(sign < 0)]}
    return mono


def runs(mask, min_len=1):
    """[start, end) index runs where mask is True."""
    res, start = [], None
    for i, v in enumerate(list(mask) + [False]):
        if v and start is None:
            start = i
        elif not v and start is not None:
            if i - start >= min_len:
                res.append([start, i])
            start = None
    return res


def db(x):
    return float(20 * np.log10(np.sqrt(np.mean(np.square(x))) + 1e-9)) if len(x) else -120.0


def frame_db(x, frame=160):
    n = len(x) // frame
    if n == 0:
        return np.array([db(x)])
    return 20 * np.log10(np.sqrt(np.mean(np.square(x[: n * frame].reshape(n, frame)), axis=1)) + 1e-9)


def floor_db(x, frame=160):
    """Median level of 10-ms frames: ignores clicks that dominate a plain RMS."""
    return float(np.median(frame_db(x, frame)))


# ---------------------------------------------------------------- models
def _torch_amp_compat(torch):
    """speechbrain 1.1 decorates forward() with torch.amp.custom_fwd (torch >= 2.4). The Intel-Mac
    build has to stay on torch 2.2, where it does not exist; inference here runs in float32 without
    autocast, so a pass-through decorator behaves the same."""
    if hasattr(torch.amp, "custom_fwd"):
        return

    def custom_fwd(fwd=None, *, device_type=None, cast_inputs=None):
        return fwd if fwd is not None else (lambda f: f)

    def custom_bwd(bwd=None, *, device_type=None):
        return bwd if bwd is not None else (lambda f: f)

    torch.amp.custom_fwd, torch.amp.custom_bwd = custom_fwd, custom_bwd


def _load_state(torch, path):
    """torch.load through a Python file object (Unicode-safe on Windows)."""
    with open(path, "rb") as f:
        return torch.load(f, map_location="cpu")


WHISPER_MODELS = {"en": "whisper-base.en"}  # any other language: the multilingual model
WHISPER_MULTI = "whisper-base"


def whisper_name(language="en"):
    return WHISPER_MODELS.get(language, WHISPER_MULTI)


def load_whisper(models_dir, threads, language="en"):
    """Whisper loaded from memory (base.en for English, the multilingual base for the rest): CTranslate2 opens
    files by narrow path, which breaks on Windows when the program sits in a folder with non-Latin letters."""
    from faster_whisper import WhisperModel
    name = whisper_name(language)
    d = os.path.join(models_dir, name)
    files = {}
    for name in ("model.bin", "config.json", "vocabulary.txt", "tokenizer.json"):
        with open(os.path.join(d, name), "rb") as f:
            files[name] = f.read()
    return WhisperModel(name, device="cpu", compute_type="int8", cpu_threads=threads, files=files)


def default_threads():
    """Half of the logical cores: one per physical core on CPUs with SMT. Using every thread gains
    little for this work, but keeps the processor at 100% (heat, noise, a sluggish computer)."""
    return max(1, (os.cpu_count() or 2) // 2)


class Models:
    """Lazily loaded models, shared by all analyses in the process."""

    def __init__(self, models_dir=None, threads=0):
        import torch
        self.dir = models_dir or resources.models_dir()
        self.threads = threads or default_threads()
        torch.set_num_threads(self.threads)
        self._lock = threading.Lock()
        self._vad = self._tagger = self._accent = self._speaker = self._langid = None
        self._asr = {}  # model name -> Whisper
        # On Intel Macs torch (LLVM OpenMP) and CTranslate2 (Intel OpenMP) cannot share a process:
        # the transcription runs in a separate process of this same program there.
        self.asr_in_subprocess = ((sys.platform == "darwin" and platform.machine() == "x86_64")
                                  or os.environ.get("VIDAUDCONT_ASR_SUBPROCESS") == "1")

    def set_threads(self, n):
        import torch
        n = n or default_threads()
        if n != self.threads:
            with self._lock:
                self.threads = n
                torch.set_num_threads(n)
                self._asr = {}  # CTranslate2 takes its thread count at load time

    def vad(self):
        with self._lock:
            if self._vad is None:
                import io

                import silero_vad
                import torch
                path = os.path.join(os.path.dirname(silero_vad.__file__), "data", "silero_vad.jit")
                with open(path, "rb") as f:  # torch.jit.load(path) fails on Windows for D:\Загрузки\...
                    self._vad = torch.jit.load(io.BytesIO(f.read()), map_location="cpu").eval()
            return self._vad

    def tagger(self):
        with self._lock:
            if self._tagger is None:
                import torch
                from .efficientat import load_labels
                from .efficientat.mn.model import get_model
                from .efficientat.mn.utils import NAME_TO_WIDTH
                from .efficientat.preprocess import AugmentMelSTFT
                model = get_model(width_mult=NAME_TO_WIDTH("mn10_as"), pretrained_name=None)
                model.load_state_dict(_load_state(torch, os.path.join(self.dir, "efficientat", "mn10_as_mAP_471.pt")))
                mel = AugmentMelSTFT(n_mels=128, sr=32000, win_length=800, hopsize=320)
                self._tagger = (model.eval(), mel.eval(), load_labels())
            return self._tagger

    def accent(self):
        """CommonAccent ECAPA built directly from its checkpoints (no hyperpyyaml / symlinks)."""
        with self._lock:
            if self._accent is None:
                import torch
                _torch_amp_compat(torch)
                from speechbrain.lobes.features import Fbank
                from speechbrain.lobes.models.ECAPA_TDNN import ECAPA_TDNN, Classifier
                from speechbrain.processing.features import InputNormalization
                d = os.path.join(self.dir, "accent-ecapa")
                feats = Fbank(n_mels=80)
                norm = InputNormalization(norm_type="sentence", std_norm=False)
                emb = ECAPA_TDNN(input_size=80, activation=torch.nn.LeakyReLU, channels=[1024, 1024, 1024, 1024, 3072],
                                 kernel_sizes=[5, 3, 3, 3, 1], dilations=[1, 2, 3, 4, 1], attention_channels=128,
                                 lin_neurons=192)
                clf = Classifier(input_size=192, out_neurons=16)
                emb.load_state_dict(_load_state(torch, os.path.join(d, "embedding_model.ckpt")))
                clf.load_state_dict(_load_state(torch, os.path.join(d, "classifier.ckpt")))
                labels = {}
                with open(os.path.join(d, "accent_encoder.txt"), encoding="utf-8") as f:
                    for line in f:
                        if "=>" in line and not line.startswith("'starting_index'"):
                            name, idx = line.split("=>")
                            labels[int(idx)] = name.strip().strip("'")
                self._accent = (feats.eval(), norm.eval(), emb.eval(), clf.eval(), [labels[i] for i in range(len(labels))])
            return self._accent

    def langid(self):
        """VoxLingua107 ECAPA (SpeechBrain): which of 107 languages a few seconds of speech are in. Tells Spanish
        from English right on 3-s pieces (120 of 120 on FLEURS Spanish and the English recordings)."""
        with self._lock:
            if self._langid is None:
                import torch
                _torch_amp_compat(torch)
                from speechbrain.lobes.features import Fbank
                from speechbrain.lobes.models.ECAPA_TDNN import ECAPA_TDNN
                from speechbrain.lobes.models.Xvector import Classifier
                from speechbrain.processing.features import InputNormalization
                d = os.path.join(self.dir, "langid-voxlingua")
                emb = ECAPA_TDNN(input_size=60, channels=[1024, 1024, 1024, 1024, 3072], kernel_sizes=[5, 3, 3, 3, 1],
                                 dilations=[1, 2, 3, 4, 1], attention_channels=128, lin_neurons=256)
                clf = Classifier(input_shape=[None, None, 256], activation=torch.nn.LeakyReLU, lin_blocks=1,
                                 lin_neurons=512, out_neurons=107)
                emb.load_state_dict(_load_state(torch, os.path.join(d, "embedding_model.ckpt")))
                clf.load_state_dict(_load_state(torch, os.path.join(d, "classifier.ckpt")))
                codes = {}
                with open(os.path.join(d, "label_encoder.txt"), encoding="utf-8") as f:
                    for line in f:  # 'es: Spanish' => 22
                        if "=>" in line and ":" in line.split("=>")[0]:
                            name, idx = line.split("=>")
                            codes[int(idx)] = name.strip().strip("'").split(":")[0]
                self._langid = (Fbank(n_mels=60).eval(), InputNormalization(norm_type="sentence", std_norm=False).eval(),
                                emb.eval(), clf.eval(), [codes[i] for i in range(len(codes))])
            return self._langid

    def speaker(self):
        """x-vector speaker embeddings (SpeechBrain, VoxCeleb). Tells voices apart well enough to see two
        people taking turns, at a fraction of the cost of ECAPA (10 s instead of 3 min per recording)."""
        with self._lock:
            if self._speaker is None:
                import torch
                _torch_amp_compat(torch)
                from speechbrain.lobes.features import Fbank
                from speechbrain.lobes.models.Xvector import Xvector
                from speechbrain.processing.features import InputNormalization
                emb = Xvector(in_channels=24, activation=torch.nn.LeakyReLU, tdnn_blocks=5,
                              tdnn_channels=[512, 512, 512, 512, 1500], tdnn_kernel_sizes=[5, 3, 3, 1, 1],
                              tdnn_dilations=[1, 2, 3, 1, 1], lin_neurons=512)
                emb.load_state_dict(_load_state(torch, os.path.join(self.dir, "speaker-xvect", "embedding_model.ckpt")))
                self._speaker = (Fbank(n_mels=24).eval(), InputNormalization(norm_type="sentence", std_norm=False).eval(),
                                 emb.eval())
            return self._speaker

    def speaker_embeddings(self, wav16, wins, batch=64):
        """One 512-d embedding per (start, end) piece of speech (at most 1.5 s)."""
        import torch
        feats, norm, emb = self.speaker()
        n = int(SPEAKER_WIN * 16000)
        out = []
        with torch.no_grad():
            for i in range(0, len(wins), batch):
                chunk = wins[i:i + batch]
                x = np.zeros((len(chunk), n), np.float32)
                lens = np.zeros(len(chunk), np.float32)
                for j, (s, e) in enumerate(chunk):
                    a = wav16[int(s * 16000): int(s * 16000) + min(n, int((e - s) * 16000))]
                    x[j, :len(a)] = a
                    lens[j] = max(len(a), 1) / n
                xt, lt = torch.from_numpy(x), torch.from_numpy(lens)
                out.append(emb(norm(feats(xt), lt), lt).squeeze(1).numpy())
        return np.concatenate(out)

    def asr(self, language="en"):
        with self._lock:
            name = whisper_name(language)
            if name not in self._asr:
                self._asr = {name: load_whisper(self.dir, self.threads, language)}  # one at a time: memory
            return self._asr[name]


# ---------------------------------------------------------------- analysis steps
def speech_segments(models, wav16):
    import torch
    from silero_vad import get_speech_timestamps
    ts = get_speech_timestamps(torch.from_numpy(wav16), models.vad(), sampling_rate=16000, threshold=0.5,
                               min_speech_duration_ms=250, min_silence_duration_ms=400, speech_pad_ms=100,
                               return_seconds=True)
    segs = []
    for t in ts:
        if segs and t["start"] - segs[-1][1] < 0.3:
            segs[-1][1] = t["end"]
        else:
            segs.append([t["start"], t["end"]])
    return segs


def tag_seconds(models, wav32, win_s=6.0, batch=32, progress=None):
    """AudioSet probabilities for each second t (window of win_s centred on t+0.5)."""
    import torch
    model, mel, labels = models.tagger()
    sr = 32000
    n_sec = int(np.ceil(len(wav32) / sr))
    half = int(win_s * sr / 2)
    padded = np.concatenate([np.zeros(half, np.float32), wav32, np.zeros(half + sr, np.float32)])
    out = np.zeros((n_sec, len(labels)), np.float32)
    with torch.no_grad():
        for b0 in range(0, n_sec, batch):
            idx = range(b0, min(b0 + batch, n_sec))
            x = np.stack([padded[t * sr + sr // 2: t * sr + sr // 2 + 2 * half] for t in idx])
            logits, _ = model(mel(torch.from_numpy(x)).unsqueeze(1))
            out[b0:b0 + len(idx)] = torch.sigmoid(logits).numpy()
            if progress:
                progress(min(1.0, (b0 + len(idx)) / max(n_sec, 1)))
    return out, labels


def classify_gap(wav16, s, e, music_sec, bg_db, speech_db, st):
    seg = wav16[int(s * 16000):int(e * 16000)]
    fr = frame_db(seg)
    lvl, peak = float(np.median(fr)), float(np.percentile(fr, 95))
    secs = music_sec[int(s):max(int(np.ceil(e)), int(s) + 1)]
    music_frac = float(np.mean(secs >= st.music_thr)) if len(secs) else 0.0
    if music_frac >= 0.5:
        kind = KIND_MUSIC
    elif peak < -50 or peak < bg_db + st.event_db:
        kind = KIND_SILENCE
    elif db(seg) < speech_db - st.prominent_db:
        kind = KIND_QUIET_SOUNDS
    else:
        kind = KIND_OTHER
    return kind, lvl, music_frac


def drop_blips(segs, dur, st):
    """Remove an isolated short phrase (a knock and 'come in' behind the door) - not the conversation."""
    out = []
    for i, (s, e) in enumerate(segs):
        prev_end = segs[i - 1][1] if i > 0 else 0.0
        next_start = segs[i + 1][0] if i + 1 < len(segs) else dur
        left, right = s - prev_end, next_start - e
        if e - s < st.blip_max and min(left, right) >= 1.5 and left + right >= st.blip_isolation:
            continue
        out.append([s, e])
    return out


def quiet_speech(wav16, segs, dur, st):
    """Stretches where people speak much more quietly than in the rest of the recording."""
    if not segs or not st.quiet_enabled:
        return []
    fr = frame_db(wav16, 480)
    fps = 16000 / 480
    t = np.arange(len(fr)) / fps
    sp = np.zeros(len(fr), bool)
    for s, e in segs:
        sp[(t >= s) & (t < e)] = True
    centers = np.arange(0, dur, 5.0)
    lvl = np.full(len(centers), np.nan)
    for i, c in enumerate(centers):
        m = sp & (t >= c - st.quiet_win / 2) & (t < c + st.quiet_win / 2)
        if m.sum() / fps >= st.quiet_win * 0.25:
            lvl[i] = np.percentile(fr[m], 90)
    if np.all(np.isnan(lvl)):
        return []
    ref = float(np.nanpercentile(lvl, 80))
    with np.errstate(invalid="ignore"):
        quiet = (lvl < st.quiet_abs) & (lvl - ref < st.quiet_rel)
    thr = min(st.quiet_abs, ref + st.quiet_rel)
    seg_lvl = [(ss, ee, float(np.percentile(fr[(t >= ss) & (t < ee)], 90)) if ee - ss > 0.1 else -120.0)
               for ss, ee in segs]
    out = []
    for a, b in runs(quiet):
        s, e = centers[a], min(centers[b - 1] + 5.0, dur)
        inside = [i for i, (ss, ee, _) in enumerate(seg_lvl) if ee > s and ss < e]
        if not inside:
            continue
        i0, i1 = inside[0], inside[-1]
        while i0 > 0 and seg_lvl[i0 - 1][2] < thr + 3:
            i0 -= 1
        while i1 + 1 < len(seg_lvl) and seg_lvl[i1 + 1][2] < thr + 3:
            i1 += 1
        while i0 < i1 and seg_lvl[i0][2] >= thr + 3:
            i0 += 1
        while i1 > i0 and seg_lvl[i1][2] >= thr + 3:
            i1 -= 1
        s, e = seg_lvl[i0][0], seg_lvl[i1][1]
        if e - s >= st.quiet_min:
            out.append((s, e, float(np.nanmedian(lvl[a:b])), ref))
    return out


def find_cuts(wav16, dur, segs, P, labels, st):
    """The rules. Returns (cuts, events, hint pauses, speech level, per-second music probability)."""
    li = {l: i for i, l in enumerate(labels)}
    music_sec = P[:, li["Music"]]
    segs = drop_blips(segs, dur, st)
    speech_db = float(np.median([db(wav16[int(s * 16000):int(e * 16000)]) for s, e in segs])) if segs else -30.0
    pauses = [floor_db(wav16[int(a * 16000):int(b * 16000)]) for (_, a), (b, _) in zip(segs[:-1], segs[1:])
              if b - a >= 0.3]
    bg_db = float(np.median(pauses)) if pauses else float(np.percentile(frame_db(wav16), 10))

    events = []
    bounds = [0.0] + [x for s in segs for x in s] + [dur]
    for i in range(0, len(bounds), 2):
        s, e = bounds[i], bounds[i + 1]
        if e - s < 0.5:
            continue
        where = "intro" if i == 0 else ("outro" if i == len(bounds) - 2 else "inside")
        kind, lvl, mf = classify_gap(wav16, s, e, music_sec, bg_db, speech_db, st)
        events.append({"start": s, "end": e, "dur": e - s, "where": where, "kind": kind})
    if not segs:
        events = [{"start": 0.0, "end": dur, "dur": dur, "where": "all", "kind": KIND_NO_SPEECH}]

    # music under speech (the 6-s tagger window smears music ~3 s into neighbouring speech:
    # keep only seconds where all windows within +-2 s agree, then grow back)
    raw = music_sec >= st.music_thr
    n = len(raw)
    core = np.array([raw[max(0, t - 2):t + 3].all() for t in range(n)], bool)
    opened = np.array([core[max(0, t - 2):t + 3].any() for t in range(n)], bool) & raw
    in_speech = np.zeros(n, bool)
    for s, e in segs:
        in_speech[int(s):int(np.ceil(e))] = True
    m = opened & in_speech
    for i in range(1, len(m) - 1):
        if not m[i] and m[i - 1] and m[i + 1]:
            m[i] = True
    bad = []
    music_gaps = [ev for ev in events if ev["kind"] == KIND_MUSIC]
    for a, b in runs(m, min_len=int(st.music_min)):
        b = min(b, dur)
        touches = any(abs(a - ev["end"]) <= 1.0 or abs(ev["start"] - b) <= 1.0 for ev in music_gaps)
        if touches and b - a <= 4.0:
            continue
        bad.append({"start": float(a), "end": float(b), "kind": KIND_MUSIC_UNDER})

    for ev in events:
        if ev["where"] in ("intro", "outro", "all") and ev["dur"] >= st.edge_min:
            bad.append(ev)
        elif ev["where"] == "inside" and (ev["dur"] > st.max_gap
                                          or (ev["kind"] == KIND_MUSIC and ev["dur"] >= st.music_min)
                                          or (st.other_min > 0 and ev["kind"] == KIND_OTHER
                                              and ev["dur"] >= st.other_min)):
            bad.append(ev)
    for s, e, lv, ref in quiet_speech(wav16, segs, dur, st):
        bad.append({"start": s, "end": e, "kind": KIND_QUIET_SPEECH, "level_db": round(lv, 1)})
    bad.sort(key=lambda x: x["start"])

    merged = []
    for ev in bad:
        if merged and ev["start"] - merged[-1]["end"] <= st.merge_gap:
            merged[-1]["end"] = max(merged[-1]["end"], ev["end"])
            merged[-1]["kinds"].add(ev["kind"])
        else:
            merged.append({"start": ev["start"], "end": ev["end"], "kinds": {ev["kind"]}})
    merged2 = []
    for mg in merged:  # a short piece of speech left between two cuts is not a usable conversation
        if merged2 and mg["start"] - merged2[-1]["end"] < st.min_keep:
            merged2[-1]["end"] = max(merged2[-1]["end"], mg["end"])
            merged2[-1]["kinds"] |= mg["kinds"] | {KIND_LEFTOVER}
        else:
            merged2.append(mg)
    cuts = []
    for mg in merged2:
        a = 0.0 if mg["start"] <= 1.0 else float(round(mg["start"]))
        b = dur if mg["end"] >= dur - 1.0 else float(math.floor(mg["end"]))  # never eat the next syllable
        if b > a:
            cuts.append({"start": a, "end": b, "reasons": sorted(mg["kinds"])})
    hints = [ev for ev in events if ev["where"] == "inside" and st.short_gap <= ev["dur"] <= st.max_gap
             and not any(c["start"] <= ev["start"] and ev["end"] <= c["end"] for c in cuts)]
    return cuts, events, hints, speech_db, music_sec


def speech_chunks(segs, music_sec, st, max_len=8.0, min_len=3.0):
    chunks = []
    for s, e in segs:
        t = s
        while e - t >= min_len:
            b = min(t + max_len, e)
            if e - b < min_len:
                b = e if e - t <= max_len * 1.5 else b
            if float(np.mean(music_sec[int(t):max(int(np.ceil(b)), int(t) + 1)] >= st.music_thr)) < 0.3:
                chunks.append((t, b))
            t = b
    return chunks


# ---------------------------------------------------------------- which language
LANG_PIECE = 3.0      # speech is told by language in pieces of about this length (1.5-4.5 s)
LANG_MIN_SEG = 1.0    # shorter stretches of speech (a word or two) are not judged
KIND_ENGLISH = "речь на английском"
ENGLISH_SYSTEMATIC = 6  # English stretches per 10 min of speech from which the recording does not fit either
# VoxLingua hears British English mostly as Welsh (cy: 0.73-0.99 on the English recordings), at times as Scots
ENGLISH_LABELS = ("en", "cy", "sco")
# ... and Spanish, Spain's above all, often as Galician, Catalan or Basque (Cádiz: es 254, gl 76, ca 55, eu 14 of 420
# pieces): pieces heard as these count for the language of the project
LANG_FAMILY = {"es": ("es", "gl", "ca", "eu", "ast", "oc")}


def language_windows(segs):
    out = []
    for s, e in segs:
        if e - s < LANG_MIN_SEG:
            continue
        n = max(1, int(round((e - s) / LANG_PIECE)))
        step = (e - s) / n
        out += [(round(s + k * step, 2), round(s + (k + 1) * step, 2)) for k in range(n)]
    return out


def language_pieces(models, wav16, segs, batch=8, progress=None):
    """[[start, end, P(English), P(Spanish), most likely language, its P]] for every piece of speech."""
    import torch
    feats, norm, emb, clf, codes = models.langid()
    en, es = [codes.index(c) for c in ENGLISH_LABELS], codes.index("es")
    wins = language_windows(segs)
    out = []
    with torch.no_grad():
        for i in range(0, len(wins), batch):
            chunk = wins[i:i + batch]
            clips = [wav16[int(s * 16000):int(e * 16000)] for s, e in chunk]
            n = max(len(a) for a in clips)
            x = np.zeros((len(chunk), n), np.float32)
            lens = np.zeros(len(chunk), np.float32)
            for j, a in enumerate(clips):
                x[j, :len(a)] = a
                lens[j] = max(len(a), 1) / n
            xt, lt = torch.from_numpy(x), torch.from_numpy(lens)
            p = clf(emb(norm(feats(xt), lt), lt)).squeeze(1).exp().numpy()  # the classifier gives log-probabilities
            for (s, e), q in zip(chunk, p):
                top = int(q.argmax())
                out.append([s, e, round(float(q[en].sum()), 3), round(float(q[es]), 3), codes[top], round(float(q[top]), 3)])
            if progress:
                progress(min(1.0, (i + batch) / len(wins)))
    return out


def english_stretches(pieces, gap=1.5):
    """Runs of pieces heard as English rather than Spanish: [[start, end, pieces]]."""
    out = []
    for s, e, pen, pes, _, _ in pieces or []:
        if pen > pes and pen >= 0.5:
            if out and s - out[-1][1] <= gap:
                out[-1][1], out[-1][2] = e, out[-1][2] + 1
            else:
                out.append([s, e, 1])
    return out


def language_check(pieces, st, word_times=None):
    """What the language pieces say for a project in st.language: cuts of the English stretches (from
    st.english_min s, put into the pauses between words where the words are known) and the summary.
    Returns (cuts, summary)."""
    speech = sum(e - s for s, e, *_ in pieces or []) or 0.0
    if not pieces:
        return [], {"speech": 0.0, "target_share": None, "english_share": 0.0, "english_n": 0, "other": {}}
    target = st.language
    votes = Counter(p[4] for p in pieces)
    family = LANG_FAMILY.get(target, (target,))
    target_sec = sum(e - s for s, e, _, _, top, _ in pieces if top in family)
    votes = Counter("en" if top in ENGLISH_LABELS else top for top in votes.elements())
    eng = english_stretches(pieces)
    eng_sec = sum(e - s for s, e, pen, pes, _, _ in pieces if pen > pes and pen >= 0.5)  # without the pauses
    cuts = []
    if st.english_cut:
        for s, e, _ in eng:
            if e - s >= st.english_min:
                s, e = _word_bounds(word_times, s, e)
                cuts.append({"start": s, "end": e, "reason": KIND_ENGLISH})
    other = {k: round(v / len(pieces), 2) for k, v in votes.most_common(4) if k not in family and k != "en"}
    return cuts, {"speech": round(speech, 1), "target_share": round(target_sec / speech, 3),
                  "english_share": round(eng_sec / speech, 3), "english_n": len(eng),
                  "english_per_10min": round(len(eng) / max(speech / 600, 1e-9), 1) if speech >= 60 else None,
                  "other": other}


def _word_bounds(word_times, s, e):
    """A cut s..e moved out to the pauses around the words it touches (never into the middle of a word)."""
    if not word_times:
        return s, e
    for w in word_times:
        if w[0] < s < w[1]:
            s = w[0]
        if w[0] < e < w[1]:
            e = w[1]
    return float(math.floor(s * 10) / 10), float(math.ceil(e * 10) / 10)


def accent_vote(models, wav16, chunks, max_chunks=80):
    if not chunks:
        return None
    import torch
    feats, norm, emb, clf, labels = models.accent()
    if len(chunks) > max_chunks:
        pick = np.linspace(0, len(chunks) - 1, max_chunks).round().astype(int)
        chunks = [chunks[i] for i in pick]
    votes, timeline = Counter(), []
    with torch.no_grad():
        for s, e in chunks:
            x = torch.from_numpy(wav16[int(s * 16000):int(e * 16000)])[None].float()
            lens = torch.ones(1)
            f = norm(feats(x), lens)
            out = clf(emb(f, lens)).squeeze(1)
            lab = labels[int(out.argmax(dim=-1)[0])]
            votes[lab] += 1
            timeline.append((s, e, lab))
    n = sum(votes.values())
    groups = Counter()
    for k, v in votes.items():
        groups[ACCENT_GROUP.get(k, "другой")] += v
    other = []
    for s, e, lab in timeline:
        g = ACCENT_GROUP.get(lab, "другой")
        if other and other[-1]["group"] == g and s - other[-1]["end"] <= 15:
            other[-1]["end"], other[-1]["n"] = e, other[-1]["n"] + 1
        else:
            other.append({"group": g, "start": s, "end": e, "n": 1})
    other = [o for o in other if o["group"] != "британский" and o["n"] >= 2]
    return {"n": n, "labels": {k: round(v / n, 2) for k, v in votes.most_common()},
            "groups": {k: round(v / n, 2) for k, v in groups.most_common()},
            "top": groups.most_common(1)[0][0], "non_british": other}


def transcribe(model, clips, progress=None, words=False, language="en"):
    """Whisper text of each clip (16 kHz float32 arrays). words=True: [text, [[start, end, word, probability], …]]
    for each clip instead, the times in seconds from the start of the clip.
    Clips up to 30 s (pieces of speech) are decoded once each, as a whole: the usual decoding goes over the end of
    a clip a second time, which with word times took twice as long (measured: 46 s against 22 s for 213 s of speech)."""
    from faster_whisper import BatchedInferencePipeline
    whole = BatchedInferencePipeline(model) if all(len(c) <= 30 * 16000 for c in clips) else None
    out = []
    for i, clip in enumerate(clips):
        if whole is not None:
            seg_iter, _ = whole.transcribe(clip, language=language, beam_size=1, word_timestamps=words, batch_size=1,
                                           clip_timestamps=[{"start": 0.0, "end": len(clip) / 16000}])
        else:
            seg_iter, _ = model.transcribe(clip, language=language, beam_size=1, vad_filter=False,
                                           condition_on_previous_text=False, word_timestamps=words)
        segs = list(seg_iter)
        text = " ".join(x.text.strip() for x in segs)
        out.append([text, [[round(float(w.start), 2), round(float(w.end), 2), w.word, round(float(w.probability), 2)]
                           for x in segs for w in x.words or []]] if words else text)
        if progress:
            progress((i + 1) / len(clips))
    return out


def _transcribe_in_subprocess(models, clips, words=False, language="en"):
    with tempfile.TemporaryDirectory(prefix="vidaudcont-asr-") as d:
        src, dst = os.path.join(d, "clips.npz"), os.path.join(d, "texts.json")
        np.savez(src, *clips)
        cmd = resources.self_command() + ["--transcribe-clips", src, dst, "--threads", str(models.threads)] + \
            (["--words"] if words else []) + ["--language", language]
        r = resources.run(cmd, capture_output=True, text=True, timeout=900)
        if r.returncode != 0 or not os.path.exists(dst):
            raise RuntimeError(f"расшифровка не удалась (код {r.returncode}): {(r.stderr or '')[-300:]}")
        with open(dst, encoding="utf-8") as f:
            return json.load(f)


def transcribe_excerpts(models, wav16, dur, segs, n_excerpts=4, excerpt=45.0, language="en"):
    if not segs:
        return ""
    starts, clips = [], []
    for k in range(n_excerpts):
        c = dur * (k + 0.5) / n_excerpts
        s = max(0.0, c - excerpt / 2)
        e = min(dur, s + excerpt)
        starts.append(s)
        clips.append(np.ascontiguousarray(wav16[int(s * 16000):int(e * 16000)], dtype=np.float32))
    texts = (_transcribe_in_subprocess(models, clips, language=language) if models.asr_in_subprocess
             else transcribe(models.asr(language), clips, language=language))
    return "\n".join(f"[{fmt_time(s)}] {t}" for s, t in zip(starts, texts))


def speech_chunks_for_asr(segs, max_len=28.0, join_gap=1.5):
    """Speech segments grouped into pieces Whisper takes at once (it hears 30 s at a time)."""
    out = []
    for s, e in segs:
        while e - s > max_len:  # a very long stretch of speech: cut it into Whisper-sized pieces
            out.append([s, s + max_len])
            s += max_len
        if out and s - out[-1][1] <= join_gap and e - out[-1][0] <= max_len:
            out[-1][1] = e
        else:
            out.append([s, e])
    return [(a, b) for a, b in out if b - a >= 0.3]


def transcribe_full(models, wav16, segs, paragraph_gap=3.0, progress=None, words=False, language="en"):
    """The whole recording as text: every stretch of speech, a new paragraph after a longer pause.
    words=True: (text, [[start, end, word, probability], …] with times in seconds of the recording)."""
    chunks = speech_chunks_for_asr(segs)
    if not chunks:
        return ("", []) if words else ""
    clips = [np.ascontiguousarray(wav16[int(a * 16000):int(b * 16000)], dtype=np.float32) for a, b in chunks]
    res = (_transcribe_in_subprocess(models, clips, words, language) if models.asr_in_subprocess
           else transcribe(models.asr(language), clips, progress, words, language))
    texts = [r[0] for r in res] if words else res
    out, prev_end = [], None
    for (a, b), t in zip(chunks, texts):
        t = t.strip()
        if not t:
            continue
        if out:
            out.append("\n" if a - prev_end >= paragraph_gap else " ")
        out.append(t)
        prev_end = b
    if not words:
        return "".join(out)
    return "".join(out), [[round(a + ws, 2), round(a + we, 2), w, p] for (a, _), (_, ww) in zip(chunks, res)
                          for ws, we, w, p in ww]


def excerpts_from_words(words, dur, n_excerpts=4, excerpt=45.0):
    """The excerpts transcribe_excerpts would take (for the topic), from a transcript of the whole recording."""
    if not words:
        return ""
    out = []
    for k in range(n_excerpts):
        s = max(0.0, dur * (k + 0.5) / n_excerpts - excerpt / 2)
        e = min(dur, s + excerpt)
        out.append(f"[{fmt_time(s)}] " + " ".join(w[2].strip() for w in words if s <= w[0] < e))
    return "\n".join(out)


# ---------------------------------------------------------------- phrases with listed words
PHRASE_PAUSE = 0.8   # a pause this long between two words ends a phrase, even with no full stop heard
PHRASE_MAX = 20.0    # a longer phrase (no full stop) is cut only from the comma or pause before the word to the one after
CLAUSE_PAUSE = 0.4
KIND_WORD = "фраза со словом"


def _fold(text):
    """Lower case without accents: "Suscríbete" -> "suscribete", "Año" -> "ano" (Whisper writes Spanish words with or
    without them, and so may whoever types the list)."""
    return "".join(c for c in unicodedata.normalize("NFKD", text.lower().replace("’", "'"))
                   if not unicodedata.combining(c))


def word_list(text):
    """"YouTube, Subscribe; like and subscribe, subscri*" -> ["youtube", "subscribe", "like and subscribe", "subscri*"]."""
    out = []
    for part in re.split(r"[,;\n]+", text or ""):
        entry = " ".join(re.findall(r"[\w'*]+", _fold(part)))
        if entry.strip("*'") and entry not in out:
            out.append(entry)
    return out


def _forms(w):
    """A word with its endings: video -> videos, video's; subscribe -> subscribed, subscribing, subscribers."""
    stem = w[:-1] if w.endswith("e") else w
    out = {w, w + "s", w + "es", w + "'s", w + "s'", stem + "ed", stem + "ing", stem + "er", stem + "ers", stem + "er's"}
    if len(w) > 2 and w.endswith("y") and w[-2] not in "aeiou":
        out |= {w[:-1] + "ies", w[:-1] + "ied"}
    return out


def _token_test(token):
    if token.endswith("*"):
        head = token.rstrip("*")
        return lambda u: u.startswith(head)
    forms = _forms(token)
    return forms.__contains__


def _units(word):
    """The words Whisper heard as one ("YouTube's," "follow-up") in lower case, without punctuation."""
    return re.findall(r"[a-z0-9]+(?:'[a-z]+)?", _fold(word))


def find_phrases(words, entries, dur, whole=True):
    """Cuts for the listed words: [{start, end, word, reason}] with whole-second bounds (the sheet's timecodes),
    put into the pauses around the phrase where the pauses allow. words: [[start, end, word, …]] of the recording;
    whole: the whole phrase with the word (from the end of the previous sentence or pause to the next), else the word."""
    if not words or not entries:
        return []
    units = [(i, u) for i, w in enumerate(words) for u in _units(w[2])]
    tests = [[_token_test(t) for t in e.split()] for e in entries]
    hits = []  # (first word, last word)
    for k in range(len(units)):
        for e, test in zip(entries, tests):
            n = len(test)
            if k + n <= len(units) and all(t(units[k + j][1]) for j, t in enumerate(test)):
                hits.append((units[k][0], units[k + n - 1][0]))
            elif n == 1 and "*" not in e and k + 1 < len(units) and test[0](units[k][1] + units[k + 1][1]):
                hits.append((units[k][0], units[k + 1][0]))  # "you tube"
    out = []
    for i, j in sorted(set(hits)):
        a, b = (_phrase(words, i, j) if whole else (i, j))
        spoken = " ".join(w[2].strip(" ,.?!:;\"'…-") for w in words[i:j + 1])
        s, e = _snap(words, a, b, dur)
        if e > s and not (out and out[-1]["start"] == s and out[-1]["end"] == e):
            out.append({"start": s, "end": e, "word": spoken,
                        "reason": f"{KIND_WORD} «{spoken}»" if whole else f"слово «{spoken}»"})
    return out


def _phrase(words, i, j, pause=PHRASE_PAUSE, stops=".?!…"):
    """The first and last word of the sentence around words i..j."""
    def ends(k):
        return words[k][2].rstrip(" \"')]”’»").endswith(tuple(stops)) or words[k + 1][0] - words[k][1] >= pause
    a, b = i, j
    while a > 0 and not ends(a - 1):
        a -= 1
    while b + 1 < len(words) and not ends(b):
        b += 1
    if words[b][1] - words[a][0] > PHRASE_MAX:
        if stops == ".?!…":
            return _phrase(words, i, j, CLAUSE_PAUSE, ".?!…,;:")
        while words[a][0] < words[i][0] - PHRASE_MAX / 4:  # no commas either: a few seconds around the word
            a += 1
        while words[b][1] > words[j][1] + PHRASE_MAX / 4:
            b -= 1
    return a, b


def _snap(words, a, b, dur):
    """Whole seconds around words a..b: in the pause before / after them if a whole second falls there, else the
    second that takes the least of the neighbouring words or leaves the least of these."""
    s, e = words[a][0], words[b][1]
    prev_end = words[a - 1][1] if a > 0 else 0.0
    next_start = words[b + 1][0] if b + 1 < len(words) else dur
    inside = [t for t in range(math.ceil(prev_end), math.floor(s) + 1)]
    start = min(inside, key=lambda t: abs(t - (prev_end + s) / 2)) if inside else \
        (math.floor(s) if prev_end - math.floor(s) <= math.ceil(s) - s else math.ceil(s))
    inside = [t for t in range(math.ceil(e), math.floor(next_start) + 1)]
    end = min(inside, key=lambda t: abs(t - (e + next_start) / 2)) if inside else \
        (math.ceil(e) if math.ceil(e) - next_start <= e - math.floor(e) else math.floor(e))
    start = 0.0 if a == 0 or start <= 1.0 else float(start)  # no words before: from the very beginning
    end = dur if b == len(words) - 1 or end >= dur - 1.0 else float(end)
    return start, end


def background_music(music_sec, segs, dur, st, base_cuts=()):
    """Quiet music under the voices. A second of speech with music under it gets a low music probability that comes
    and goes, too weak for the rule in find_cuts; averaged over BG_MUSIC_WINDOW s it stays up while the music plays
    (with speech music was mixed under at -24/-30/-36 dB: 95/76/51 % of it found, against 77/57/20 % before; on the
    user's 17 cut lists 5 s more of kept speech cut). Returns (cuts [{start, end, reason}], the share of the speech
    with music under it, counting the music find_cuts cut in speech)."""
    mu = np.asarray(music_sec if music_sec is not None else [], float)
    n = len(mu)
    sp = np.zeros(n, bool)
    for s, e in segs or []:
        sp[int(s):int(np.ceil(e))] = True
    if n == 0 or not sp.any():
        return [], 0.0
    under = np.zeros(n, bool)
    for c in base_cuts:
        if KIND_MUSIC_UNDER in c.get("reasons", []):
            under[int(c["start"]):int(np.ceil(c["end"]))] = True
    cuts = []
    if st.bg_music:
        avg = np.convolve(mu, np.ones(BG_MUSIC_WINDOW) / BG_MUSIC_WINDOW, mode="same")
        reach = BG_MUSIC_WINDOW // 2  # the average rises a few seconds after the music starts: take those seconds too
        for a, b in runs((avg >= st.bg_music_thr) & sp, min_len=BG_MUSIC_MIN_RUN):
            for _ in range(reach):
                if a > 0 and mu[a - 1] >= st.bg_music_thr / 2:
                    a -= 1
            for _ in range(reach):
                if b < n and mu[b] >= st.bg_music_thr / 2:
                    b += 1
            cuts.append({"start": float(a), "end": float(min(b, dur)), "reason": KIND_BG_MUSIC})
            under[a:b] = True
    return cuts, round(float((under & sp).sum() / sp.sum()), 3)


def final_cuts(base_cuts, dur, st, music_sec=None, segs=None, phrases=(), foreign=()):
    """The sound rules' cuts with the layers added on top: quiet background music, phrases with listed words,
    stretches in another language. Returns (cuts, background music cuts, share of the speech with music under it)."""
    bg, share = background_music(music_sec, segs, dur, st, base_cuts)
    extra = bg + list(phrases) + list(foreign)
    return (merge_cuts(base_cuts, extra, dur, st) if extra else list(base_cuts)), bg, share


def merge_cuts(cuts, extra, dur, st):
    """The cuts of the sound rules with more cuts added (phrases with listed words), joined as find_cuts joins its
    own: closer than merge_gap, or less than min_keep of speech left between them."""
    items = sorted([{"start": c["start"], "end": c["end"], "kinds": set(c["reasons"])} for c in cuts] +
                   [{"start": x["start"], "end": x["end"], "kinds": {x["reason"]}} for x in extra],
                   key=lambda x: x["start"])
    merged = []
    for ev in items:
        if merged and ev["start"] - merged[-1]["end"] <= st.merge_gap:
            merged[-1]["end"] = max(merged[-1]["end"], ev["end"])
            merged[-1]["kinds"] |= ev["kinds"]
        elif merged and ev["start"] - merged[-1]["end"] < st.min_keep:
            merged[-1]["end"] = max(merged[-1]["end"], ev["end"])
            merged[-1]["kinds"] |= ev["kinds"] | {KIND_LEFTOVER}
        else:
            merged.append(dict(ev))
    return [{"start": float(m["start"]), "end": float(min(m["end"], dur)), "reasons": sorted(m["kinds"])}
            for m in merged if min(m["end"], dur) > m["start"]]


# ---------------------------------------------------------------- conversation or not
SPEAKER_WIN = 1.5           # pieces of speech of this length get a speaker embedding each
DIALOGUE_SEPARATION = 0.15  # two groups of voices at least this far apart (silhouette) = two people ...
DIALOGUE_MINOR = 0.15       # ... the second one speaking at least this share of the time ...
DIALOGUE_TURNS = 1.8        # ... and taking turns at least this often per minute of speech


def speaker_windows(segs, min_len=0.8):
    """Speech cut into 1.5-s pieces; a short reply ("Yes", "Same") is a piece of its own."""
    out = []
    for s, e in segs:
        if e - s < min_len:
            continue
        t, first = s, len(out)
        while t + SPEAKER_WIN <= e + 0.25:
            out.append((t, min(t + SPEAKER_WIN, e)))
            t += SPEAKER_WIN
        if len(out) == first:
            out.append((s, e))
    return out


def dialogue_structure(models, wav16, segs):
    """Two people taking turns? The pieces of speech are split into two groups by voice. A conversation has
    two distinct voices, each with a fair share, alternating through the recording. A lecture, a voice-over or
    an examination commented by one person has one voice, or two voices in long blocks (narrator, then scene)."""
    from scipy.cluster.hierarchy import fcluster, linkage
    wins = speaker_windows(segs)
    if len(wins) < 20:
        return {"pieces": len(wins), "conversation": None, "reason": "слишком мало речи, чтобы судить"}
    if len(wins) > 1500:  # hours of speech: every n-th piece is plenty and keeps memory in check
        wins = wins[::len(wins) // 1500 + 1]
    E = models.speaker_embeddings(wav16, wins)
    E = E - E.mean(axis=0)  # what every piece shares (room, microphone) says nothing about who is speaking
    E /= np.linalg.norm(E, axis=1, keepdims=True) + 1e-9
    lab = fcluster(linkage(E, method="ward"), t=2, criterion="maxclust")
    S = E @ E.T
    same = lab[:, None] == lab[None, :]
    inside = np.where(same, S, 0).sum(1) / np.maximum(same.sum(1), 1)
    across = np.where(~same, S, 0).sum(1) / np.maximum((~same).sum(1), 1)
    separation = float(np.mean(inside - across))
    minor = float(min(np.mean(lab == 1), np.mean(lab == 2)))
    smooth = [np.bincount(lab[max(0, i - 2): i + 3]).argmax() for i in range(len(lab))]
    turns = sum(1 for x, y in zip(smooth, smooth[1:]) if x != y)
    per_min = turns / max(sum(e - s for s, e in wins) / 60, 1e-6)
    two = separation >= DIALOGUE_SEPARATION and minor >= DIALOGUE_MINOR
    conversation = two and per_min >= DIALOGUE_TURNS
    reason = "" if conversation else ("говорит в основном один человек" if not two
                                      else "голоса звучат длинными блоками, а не чередуются")
    return {"pieces": len(wins), "separation": round(separation, 3), "minor_share": round(minor, 2),
            "turns_per_min": round(per_min, 1), "conversation": bool(conversation), "reason": reason}


ENCOUNTER_MIN = 1.0  # clinician-to-patient phrases per 100 words: examinations 1.4-10.8, a lecture 0


def encounter(res):
    """One voice most of the time, but a clinician speaking to a patient who is there (an examination:
    "can you look at my finger", "take a deep breath", "thank you"), not to an audience."""
    from .topic import encounter_score
    e = encounter_score(res.get("transcript") or "")
    return e["encounter"] >= ENCOUNTER_MIN and e["encounter"] > e["lecture"]


def suitability(res, check_dialogue=True):
    """Why a recording is not a medical conversation (or examination) with a British accent; [] = it is one.
    None when the conversation check has not been done for it yet, or nothing was checked at all.
    check_dialogue=False (the check turned off in the settings): only the accent and the topic count."""
    d, t, a = res.get("dialogue"), res.get("topic"), res.get("accent")
    lang = res.get("language")
    if lang:  # a project in another language: any accent, topic and format; the language is what counts
        why = []
        name = LANGUAGES.get(lang.get("target"), lang.get("target"))
        if lang.get("target_share") is not None and lang["target_share"] < LANG_UNFIT_SHARE:
            why.append(f"НЕ {name.upper()} ЯЗЫК")
        elif lang.get("english_share", 0.0) * 100 >= lang.get("english_unfit", 10.0) or \
                (lang.get("english_per_10min") or 0) >= ENGLISH_SYSTEMATIC:
            why.append("МНОГО АНГЛИЙСКОГО")
        if (res.get("bg_music") or {}).get("share", 0.0) >= UNFIT_MUSIC_SHARE:
            why.append("МУЗЫКА ПОД РЕЧЬЮ")
        return why
    if check_dialogue and d is None:
        return None
    why = []
    if check_dialogue and d.get("conversation") is False and not encounter(res):
        why.append("НЕ РАЗГОВОР")
    if t and t.get("medical") is False:
        why.append("НЕ МЕДИЦИНСКАЯ ТЕМА")
    if a and a.get("top") and a["top"] != "британский":
        why.append(ACCENT_NOTE.get(a["top"], "НЕ БРИТАНСКИЙ АКЦЕНТ"))
    if (res.get("bg_music") or {}).get("share", 0.0) >= UNFIT_MUSIC_SHARE:
        why.append("МУЗЫКА ПОД РЕЧЬЮ")
    if not why and not check_dialogue and not t and not (a and a.get("top")):
        return None
    return why


def analyze(path, models, settings=None, progress=None, cancelled=None):
    """Analyse one audio/video file. progress(fraction, text) is called along the way."""
    st = settings or Settings()

    def step(frac, text):
        if cancelled and cancelled():
            raise InterruptedError("остановлено")
        if progress:
            progress(frac, text)

    step(0.0, "чтение звука")
    wav16, phase = load_audio(path, 16000, with_info=True)
    dur = len(wav16) / 16000
    if dur < 1.0:
        raise ValueError("в файле нет звука или он короче секунды")
    step(0.08, "поиск речи")
    segs = speech_segments(models, wav16)
    step(0.15, "поиск музыки и шумов")
    wav32 = load_audio(path, 32000)
    P, labels = tag_seconds(models, wav32, progress=lambda f: step(0.15 + 0.45 * f, "поиск музыки и шумов"))
    del wav32
    step(0.5, "правила вырезки")
    base_cuts, events, hints, speech_db, music_sec = find_cuts(wav16, dur, segs, P, labels, st)
    accent = None
    if st.accent and st.language == "en":
        step(0.52, "определение акцента")
        accent = accent_vote(models, wav16, speech_chunks(segs, music_sec, st))
    dialogue = None
    if st.dialogue:
        step(0.58, "разговор или лекция")
        dialogue = dialogue_structure(models, wav16, segs)
    pieces = None
    if st.language != "en":
        step(0.52, "какой язык")
        pieces = language_pieces(models, wav16, segs, progress=lambda f: step(0.52 + 0.12 * f, "какой язык"))
    entries, found, full_text, word_times = word_list(st.words), [], None, None
    if entries:  # the whole recording with the time of each word; its text also serves as the transcript
        step(0.64, "расшифровка речи")
        full_text, word_times = transcribe_full(models, wav16, segs, words=True, language=st.language,
                                                progress=lambda f: step(0.64 + 0.35 * f, "расшифровка речи"))
        found = find_phrases(word_times, entries, dur, st.words_phrase)
    language, foreign = None, []
    if pieces is not None:
        foreign, language = language_check(pieces, st, word_times)
        language.update(target=st.language, english_unfit=st.english_unfit, found=foreign, pieces=pieces,
                        params=[st.english_cut, st.english_min, st.english_unfit])
    cuts, bg_found, music_share = final_cuts(base_cuts, dur, st, music_sec, segs, found, foreign)
    transcript, topic = "", None
    if st.topic and st.language == "en":
        if word_times is None:
            step(0.8, "расшифровка фрагментов для темы")
        transcript = (excerpts_from_words(word_times, dur) if word_times is not None
                      else transcribe_excerpts(models, wav16, dur, segs))
        topic = topic_score(transcript)
    step(1.0, "готово")
    return {
        "file": os.path.abspath(path),
        "duration": dur,
        "speech_ratio": round(sum(e - s for s, e in segs) / max(dur, 1e-9), 3),
        "speech_db": round(speech_db, 1),
        "cuts": cuts,
        "base_cuts": base_cuts,  # without the layers on top: found again when the settings change
        "words": {"list": entries, "phrase": st.words_phrase, "found": found} if entries else None,
        "bg_music": {"thr": st.bg_music_thr if st.bg_music else None, "found": bg_found, "share": music_share},
        "full_text": full_text,    # the window moves these two into their own files
        "word_times": word_times,
        "timecodes": format_cuts([(c["start"], c["end"]) for c in cuts], dur),
        "hints": [{"start": h["start"], "end": h["end"], "kind": h["kind"]} for h in hints
                  if not any(c["start"] <= h["start"] and h["end"] <= c["end"] for c in cuts)],
        "accent": accent,
        "topic": topic,
        "transcript": transcript,
        "phase": phase,
        "dialogue": dialogue,
        "language": language,  # projects in other languages: language pieces, English stretches, shares
        "segments": segs,
        "music_per_second": [round(float(x), 3) for x in music_sec],
        "settings": asdict(st),
    }
