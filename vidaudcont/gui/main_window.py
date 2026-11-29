"""Main window: file list, analysis results with editable timecodes, separate lossless "Cut" button."""
import csv
import hashlib
import json
import os
import queue
import re
import shutil
import threading
import time
import traceback
from dataclasses import asdict, fields, replace

from PySide6.QtCore import QObject, QSettings, QStandardPaths, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QActionGroup, QColor, QDesktopServices, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
                               QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
                               QMainWindow, QMenu, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QSpinBox, QSplitter,
                               QTableWidget, QTableWidgetItem, QToolBar, QToolButton, QVBoxLayout, QWidget)

from .. import __version__, cutter
from ..engine.analyzer import (LANGUAGES, Settings, default_settings, default_threads, final_cuts, find_phrases,
                               language_check, suitability, word_list)
from ..engine.pool import AnalysisPool
from ..applog import log_event
from ..downloads import (FolderWatcher, clean_link, first_rows, norm_path, parse_rows, repeats, select_links,
                         select_text_links, write_links)
from .. import naming
from ..matching import TitleCache, length_candidates, match_files
from ..sheet import (COLORS_VERSION, SCRIPT_VERSION, TEXTS_VERSION, SheetClient, SheetError, export_connection,
                     import_connection, new_key, row_marked_red, script_code)
from ..timecodes import fmt_time, format_cuts, parse

MEDIA_EXT = {".m4a", ".mp3", ".aac", ".wav", ".flac", ".ogg", ".oga", ".opus", ".wma", ".aiff", ".aif", ".alac",
             ".ape", ".wv", ".amr", ".ac3", ".eac3", ".mka", ".caf", ".m4b", ".mp2", ".mp4", ".m4v", ".mov", ".mkv",
             ".webm", ".avi", ".wmv", ".flv", ".mpg", ".mpeg", ".ts", ".mts", ".m2ts", ".3gp", ".3g2", ".ogv",
             ".vob", ".asf", ".dv", ".mxf", ".f4v", ".rm", ".rmvb"}

SETTING_LABELS = {
    "max_gap": ("Вырезать паузы длиннее, с", 1, 60, 0.5),
    "edge_min": ("Вырезать начало/конец без речи от, с", 0, 30, 0.5),
    "music_min": ("Вырезать музыку от, с", 0.5, 30, 0.5),
    "music_thr": ("Чувствительность к музыке (0.1–0.9, меньше = строже)", 0.1, 0.9, 0.05),
    "bg_music": ("Вырезать тихую фоновую музыку под речью", None, None, None),
    "bg_music_thr": ("… чувствительность к фоновой музыке (0.03–0.5, меньше = строже)", 0.03, 0.5, 0.01),
    "min_keep": ("Вырезать кусок речи между вырезами короче, с", 0, 60, 1),
    "quiet_enabled": ("Вырезать слишком тихую речь", None, None, None),
    "quiet_abs": ("… тихая речь: громкость ниже, дБ", -60, -10, 1),
    "quiet_rel": ("… и тише остальной записи на, дБ", -30, 0, 1),
    "words": ("Вырезать фразы со словами", None, None, None),
    "words_phrase": ("… всю фразу со словом, а не только слово", None, None, None),
    "threads": ("Потоков процессора для анализа (0 = половина)", 0, 64, 1),
    "accent": ("Определять акцент", None, None, None),
    "topic": ("Проверять тему (медицинская ли)", None, None, None),
    "dialogue": ("Определять, разговор ли это (два голоса по очереди)", None, None, None),
    "english_cut": ("Вырезать куски речи на английском", None, None, None),
    "english_min": ("… от длины, с (английское слово внутри фразы остаётся)", 0.5, 30, 0.5),
    "english_unfit": ("Не подходит, если английского в речи от, %", 1, 100, 1),
    "only_suitable": ("«Вырезать все»: только подходящие по проверкам выше (акцент, тема, разговор)", None, None, None),
    "auto_cut": ("Вырезать сразу после анализа, без «Вырезать все» (нужна таблица: имя файла — номер строки)",
                 None, None, None),
}
ONLY_ENGLISH = {"accent", "topic", "dialogue"}  # checks of the English medical project
NOT_ENGLISH = {"english_cut", "english_min", "english_unfit"}  # checks of projects in other languages


def col_letter(n):
    """1 -> A, 27 -> AA."""
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def clipboard():
    """The system clipboard (a function of its own, so tests can use a stand-in: CI machines have no desktop)."""
    return QGuiApplication.clipboard()


def _plain(o):
    """For json: numbers from numpy and sets become plain numbers and lists; anything else becomes text."""
    if hasattr(o, "item"):
        return o.item()
    if isinstance(o, (set, frozenset, tuple)):
        return sorted(o, key=str)
    return str(o)


def app_data_dir():
    d = QStandardPaths.writableLocation(QStandardPaths.AppDataLocation)
    os.makedirs(d, exist_ok=True)
    return d


# ---------------------------------------------------------------- projects
# A project has its own settings, table, folders and file list. The first one is the English medical project the
# program always had: its settings and files stay where they were. Others are kept in QSettings
# "VidAudCont-<id>" and in AppData/projects/<id>.
MAIN_PROJECT = {"id": "", "name": "Английский — медицина", "language": "en"}


def _base_settings():
    return QSettings("VidAudCont", "VidAudCont")


def project_list():
    try:
        more = json.loads(_base_settings().value("projects", "[]") or "[]")
    except ValueError:
        more = []
    return [dict(MAIN_PROJECT)] + [p for p in more if isinstance(p, dict) and p.get("id")]


def add_project(name, language):
    """A new project; returns its entry."""
    more = project_list()[1:]
    n = 1
    while any(p["id"] == f"p{n}" for p in more):
        n += 1
    entry = {"id": f"p{n}", "name": name.strip() or f"Проект {n}", "language": language}
    more.append(entry)
    _base_settings().setValue("projects", json.dumps(more, ensure_ascii=False))
    return entry


def rename_project(pid, name):
    more = project_list()[1:]
    for p in more:
        if p["id"] == pid:
            p["name"] = name.strip() or p["name"]
    _base_settings().setValue("projects", json.dumps(more, ensure_ascii=False))


class PoolSignals(QObject):
    """Brings the analysis pool's callbacks (called from its threads) into the window's thread."""
    progress = Signal(int, float, str)
    done = Signal(int, str, object)
    failed = Signal(int, str, str)


class Worker(QThread):
    """Runs cuts, or table and row-search jobs, away from the UI thread: one after another, or `threads` at a time
    (cuts: most of a cut is waiting for the disk and for the table's answer)."""
    progress = Signal(int, float, str)
    done = Signal(int, str, object)
    failed = Signal(int, str, str)

    def __init__(self, parent=None, threads=1):
        super().__init__(parent)
        self.jobs = queue.Queue()
        self.threads = max(1, threads)
        self.lock = threading.Lock()
        self.pending = 0
        self._running = set()  # the cancel flags of the jobs being done
        self._local = threading.local()
        self._extra = []

    @property
    def cancel_flag(self):
        """The flag of the job this thread is doing: "Остановить" sets it."""
        flag = getattr(self._local, "flag", None)
        if flag is None:
            flag = self._local.flag = threading.Event()
        return flag

    def add(self, fid, kind, payload):
        with self.lock:
            self.pending += 1
        self.jobs.put((fid, kind, payload))

    def cancel_all(self):
        dropped = []
        try:
            while True:
                dropped.append(self.jobs.get_nowait())
                with self.lock:
                    self.pending -= 1
        except queue.Empty:
            pass
        with self.lock:
            for flag in self._running:
                flag.set()
        return dropped

    def stop(self):
        self.cancel_all()
        for _ in range(self.threads):
            self.jobs.put((0, "quit", None))
        self.wait(5000)
        for t in self._extra:
            t.join(5)

    def run(self):
        self._extra = [threading.Thread(target=self._loop, daemon=True, name=f"worker-{i}")
                       for i in range(1, self.threads)]
        for t in self._extra:
            t.start()
        self._loop()

    def _loop(self):
        while True:
            fid, kind, payload = self.jobs.get()
            if kind == "quit":
                return
            flag = self._local.flag = threading.Event()
            with self.lock:
                self._running.add(flag)
            report = lambda f, t, fid=fid: self.progress.emit(fid, float(f), t)  # noqa: E731
            try:
                if kind == "match":
                    res = self._match(payload, report)
                elif kind == "names":
                    rows = SheetClient.from_config(payload["cfg"], retries=2, cancelled=self.cancel_flag.is_set).rows()
                    cache = TitleCache(payload["cache_path"])
                    cache.fetch([r["id"] for r in rows], lang=payload["lang"], cancelled=self.cancel_flag.is_set,
                                progress=lambda f, t: report(0.05 + 0.25 * f, t))
                    res = {"folder": payload["folder"], "plan": naming.check_folder(
                        payload["folder"], rows, cache.data, payload["lang"], payload["sources"],
                        progress=lambda f, t: report(0.3 + 0.7 * f, t))}
                elif kind == "text_rows":
                    res = {"rows": SheetClient.from_config(payload["cfg"], retries=2,
                                                           cancelled=self.cancel_flag.is_set).rows()}
                elif kind == "texts":  # transcripts into their own sheet: A = link, B = text
                    client = SheetClient.from_config(payload["cfg"], cancelled=self.cancel_flag.is_set)
                    if payload.get("append"):
                        client.append_texts(payload["append"])
                    else:
                        client.write(payload["updates"])
                    res = {"fids": payload["fids"]}
                elif kind == "compact":
                    res = SheetClient.from_config(payload["cfg"], retries=2, cancelled=self.cancel_flag.is_set).compact()
                elif kind == "rows":
                    client = SheetClient.from_config(payload["cfg"], retries=2, cancelled=self.cancel_flag.is_set)
                    res = {"rows": client.rows(), "version": client.version}
                elif kind == "log":  # finished and rejected videos onto sheets of their own
                    client = SheetClient.from_config(payload["cfg"], cancelled=self.cancel_flag.is_set)
                    res = {"fids": payload["fids"], "written": {}}
                    for target, header, entries in payload["groups"]:
                        res["written"][target] = client.log(target, header, entries)
                elif kind == "sheet":
                    SheetClient.from_config(payload["cfg"], cancelled=self.cancel_flag.is_set).write(payload["updates"])
                    res = {"sheet": "записано", "updates": payload["updates"], "fids": payload.get("fids", []),
                           "noted": payload.get("noted", [])}
                else:
                    res = self._cut(payload, report)
                self.done.emit(fid, kind, res)
            except InterruptedError:
                self.failed.emit(fid, kind, "остановлено")
            except Exception as e:  # shown to the user, details go to the log
                self.failed.emit(fid, kind, f"{e}\n\n{traceback.format_exc(limit=3)}")
            finally:
                with self.lock:
                    self._running.discard(flag)
                    self.pending -= 1


    def _match(self, payload, report):
        report(0.02, "читаю таблицу")
        client = SheetClient.from_config(payload["cfg"], cancelled=self.cancel_flag.is_set)
        rows = client.rows()
        cache = TitleCache(payload["cache_path"])
        cache.fetch([r["id"] for r in rows], lang=payload["lang"], cancelled=self.cancel_flag.is_set,
                    progress=lambda f, t: report(0.05 + 0.75 * f, t))
        # a title can lead to another video with a near-identical one: the file's length tells them apart
        durations = dict(payload.get("durations") or {})
        for p in payload["paths"]:
            if not durations.get(p):
                try:
                    durations[p] = cutter.probe(p)["duration"]
                except Exception:  # not readable (yet): checked by its title only
                    pass
        cache.fetch_lengths(length_candidates(payload["paths"], rows, cache.data, payload["lang"]),
                            cancelled=self.cancel_flag.is_set, progress=lambda f, t: report(0.8 + 0.18 * f, t))
        return {"rows": rows, "version": client.version,
                "matches": match_files(payload["paths"], rows, cache.data, lang=payload["lang"],
                                       durations=durations, lengths=cache.lengths())}

    def _cut(self, payload, report):
        if payload["cuts"]:
            try:
                res = cutter.cut(payload["path"], payload["cuts"], out_path=payload.get("out_path"),
                                 mode=payload["mode"], progress=report, cancelled=self.cancel_flag.is_set,
                                 tags=payload.get("tags"))
            except cutter.NothingLeft:  # the whole recording goes: no file, no window; the timecodes are written
                dur = cutter.probe(payload["path"])["duration"]
                res = {"output": "", "mode": "empty", "keep": [], "empty": True,
                       "notes": ["вырезается вся запись — файл не создан"], "source_duration": dur,
                       "expected_duration": 0.0, "output_duration": 0.0, "verification": {}}
        else:  # nothing to cut: the file is only copied under its new name (bit-for-bit)
            os.makedirs(os.path.dirname(payload["out_path"]), exist_ok=True)
            shutil.copy2(payload["path"], payload["out_path"])
            dur = cutter.probe(payload["out_path"])["duration"]
            res = {"output": payload["out_path"], "mode": "copy", "keep": [], "notes": ["вырезать было нечего — файл скопирован"],
                   "source_duration": dur, "expected_duration": dur, "output_duration": dur,
                   "verification": {"lossless": True, "copy": True}}
        res["timecodes"] = payload.get("tc")
        if payload.get("sheet"):
            report(0.99, "запись в таблицу")
            try:
                SheetClient.from_config(payload["sheet"]["cfg"], cancelled=self.cancel_flag.is_set).write(
                    [payload["sheet"]["update"]])
                res["sheet"], res["sheet_update"] = "записано", payload["sheet"]["update"]
            except Exception as e:  # the file is cut; only the table update failed ("Вырезать все" repeats it)
                res["sheet"] = f"ошибка: {e}"
        return res


class Timeline(QWidget):
    """Speech (blue), cuts (red) and hint pauses (amber) along the file."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(46)
        self.setMouseTracking(True)
        self.dur, self.segs, self.cuts, self.hints = 0.0, [], [], []

    def set_data(self, dur, segs, cuts, hints):
        self.dur, self.segs, self.cuts, self.hints = dur, segs, cuts, hints
        self.update()

    def _x(self, t):
        return 4 + (self.width() - 8) * (t / self.dur if self.dur else 0)

    def paintEvent(self, _):
        p = QPainter(self)
        w, h = self.width(), self.height()
        p.fillRect(4, 8, w - 8, h - 22, QColor("#eceff1"))
        if self.dur > 0:
            for s, e in self.segs:
                p.fillRect(int(self._x(s)), 14, max(1, int(self._x(e) - self._x(s))), h - 34, QColor("#5c8dd6"))
            for s, e in self.hints:
                p.fillRect(int(self._x(s)), 8, max(1, int(self._x(e) - self._x(s))), h - 22, QColor(255, 179, 0, 140))
            for s, e in self.cuts:
                p.fillRect(int(self._x(s)), 8, max(2, int(self._x(e) - self._x(s))), h - 22, QColor(220, 50, 47, 170))
            p.setPen(QPen(QColor("#607d8b")))
            step = 60 if self.dur <= 900 else (300 if self.dur <= 3600 else 600)
            t = 0
            while t <= self.dur:
                x = int(self._x(t))
                p.drawLine(x, h - 14, x, h - 10)
                p.drawText(x + 2, h - 1, fmt_time(t))
                t += step
        p.end()

    def mouseMoveEvent(self, ev):
        if self.dur > 0:
            t = max(0.0, min(self.dur, (ev.position().x() - 4) / max(1, self.width() - 8) * self.dur))
            self.setToolTip(fmt_time(t))


class SettingsDialog(QDialog):
    def __init__(self, settings, extra, parent=None, project_name=""):
        super().__init__(parent)
        self.setWindowTitle("Настройки" + (f" — {project_name}" if project_name else ""))
        self.orig = settings
        form = QFormLayout(self)
        self.widgets = {}
        english = settings.language == "en"
        for f in fields(Settings):
            if f.name not in SETTING_LABELS or f.name in (NOT_ENGLISH if english else ONLY_ENGLISH):
                continue
            label, lo, hi, step = SETTING_LABELS[f.name]
            if f.name == "only_suitable" and not english:
                label = "«Вырезать все»: только подходящие (язык, английский, музыка под речью)"
            val = getattr(settings, f.name)
            if isinstance(val, bool):
                w = QCheckBox()
                w.setChecked(val)
            elif isinstance(val, str):
                w = QLineEdit(val)
                w.setMinimumWidth(360)
                w.setPlaceholderText("пусто — не искать слова")
                w.setToolTip("Через запятую. Формы слова находятся сами: video — videos, subscribe — subscribed, "
                             "subscribers.\nЗвёздочка — любое окончание: subscri*. Можно и несколько слов подряд: "
                             "like and subscribe.\nУдарения не важны: suscríbete = suscribete.")
            else:
                w = QDoubleSpinBox()
                w.setRange(lo, hi)
                w.setSingleStep(step)
                w.setDecimals(0 if isinstance(val, int) else (2 if step < 0.5 else 1))
                w.setValue(val)
            self.widgets[f.name] = w
            form.addRow(label, w)
        self.out_dir = QLineEdit(extra.get("out_dir", ""))
        self.out_dir.setPlaceholderText("рядом с исходным файлом")
        browse = QPushButton("…")
        browse.clicked.connect(self._browse)
        row = QHBoxLayout()
        row.addWidget(self.out_dir)
        row.addWidget(browse)
        form.addRow("Куда сохранять вырезанное", row)
        self.suffix = QLineEdit(extra.get("suffix", "_cut"))
        form.addRow("Добавка к имени файла", self.suffix)
        reset = QPushButton("Вернуть значения по умолчанию")
        reset.clicked.connect(self._reset)
        form.addRow(reset)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        form.addRow(bb)

    def _browse(self):
        d = QFileDialog.getExistingDirectory(self, "Папка для результатов", self.out_dir.text())
        if d:
            self.out_dir.setText(d)

    def _reset(self):
        default = default_settings(self.orig.language)
        for name, w in self.widgets.items():
            v = getattr(default, name)
            if isinstance(w, QCheckBox):
                w.setChecked(v)
            elif isinstance(w, QLineEdit):
                w.setText(v)
            else:
                w.setValue(v)

    def values(self):
        st = replace(self.orig)
        for name, w in self.widgets.items():
            if isinstance(w, QCheckBox):
                setattr(st, name, w.isChecked())
            elif isinstance(w, QLineEdit):
                setattr(st, name, w.text().strip())
            else:
                setattr(st, name, int(w.value()) if isinstance(getattr(st, name), int) else float(w.value()))
        return st, {"out_dir": self.out_dir.text().strip(), "suffix": self.suffix.text() or "_cut"}


class SheetDialog(QDialog):
    """Connection to the Google Sheet (Apps Script web app) and what to write there."""
    pinged = Signal(str)

    def __init__(self, cfg, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Google Таблица")
        self.setMinimumWidth(640)
        self.cfg = dict(cfg)
        if not self.cfg.get("key"):
            self.cfg["key"] = new_key()
        form = QFormLayout(self)
        steps = QLabel(
            "<b>Подключение (один раз):</b><br>"
            "1. Нажмите «Скопировать код для Google».<br>"
            "2. В таблице: Расширения → Apps Script. Удалите всё в редакторе, вставьте код, нажмите «Сохранить».<br>"
            "3. «Начать развёртывание» → «Новое развёртывание» → шестерёнка → «Веб-приложение»; "
            "запуск от имени: «Я», доступ: «Все» → «Начать развёртывание», разрешите доступ.<br>"
            "4. Скопируйте «URL веб-приложения» в поле ниже и нажмите «Проверить связь».<br>"
            "<b>Второй компьютер:</b> код в Apps Script не трогайте — иначе первый компьютер потеряет связь. "
            "На первом нажмите «Скопировать подключение», перешлите себе эту строку, а здесь нажмите "
            "«Вставить подключение».")
        steps.setWordWrap(True)
        form.addRow(steps)
        codes = QHBoxLayout()
        b_code = QPushButton("Скопировать код для Google")
        b_code.clicked.connect(self._copy_code)
        b_export = QPushButton("Скопировать подключение")
        b_export.setToolTip("Адрес и ключ одной строкой — для этой же таблицы на другом компьютере. Это как пароль: "
                            "пересылайте только себе")
        b_export.clicked.connect(self._export)
        b_import = QPushButton("Вставить подключение")
        b_import.clicked.connect(self._import)
        for b in (b_code, b_export, b_import):
            codes.addWidget(b)
        codes.addStretch(1)
        form.addRow(codes)
        self.url = QLineEdit(self.cfg.get("url", ""))
        self.url.setPlaceholderText("https://script.google.com/macros/s/…/exec")
        form.addRow("URL веб-приложения", self.url)
        self.sheet = QLineEdit(self.cfg.get("sheet", ""))
        self.sheet.setPlaceholderText("первый лист")
        form.addRow("Лист", self.sheet)
        cols = QHBoxLayout()
        self.link_col = QLineEdit(self.cfg.get("link_col", "C"))
        self.cuts_col = QLineEdit(self.cfg.get("cuts_col", "D"))
        self.note_col = QLineEdit(self.cfg.get("note_col", "E"))
        for label, w in (("ссылки", self.link_col), ("таймкоды", self.cuts_col), ("пометки", self.note_col)):
            w.setMaximumWidth(40)
            cols.addWidget(QLabel(label))
            cols.addWidget(w)
        cols.addStretch(1)
        form.addRow("Колонки", cols)
        self.write_note = QCheckBox("Писать в колонку пометок, почему видео не подходит («НЕ РАЗГОВОР», "
                                    "«АМЕРИКАНСКИЙ АКЦЕНТ»…), если там пусто")
        self.write_note.setChecked(self.cfg.get("write_note", True))
        form.addRow(self.write_note)
        self.overwrite = QCheckBox("Перезаписывать таймкоды, которые уже есть в таблице")
        self.overwrite.setChecked(self.cfg.get("overwrite", False))
        form.addRow(self.overwrite)
        self.text_sheet = QLineEdit(self.cfg.get("text_sheet", ""))
        self.text_sheet.setPlaceholderText("пусто — не расшифровывать")
        self.text_sheet.setToolTip("Лист этой же таблицы (создайте его сами). Расшифровка видео из строки N основного "
                                   "листа попадёт в строку N этого листа: в A — ссылка, в B — текст. Расшифровываются "
                                   "все видео, и подходящие, и нет")
        form.addRow("Лист для расшифровок", self.text_sheet)
        self.done_sheet = QLineEdit(self.cfg.get("done_sheet", ""))
        self.done_sheet.setPlaceholderText("пусто — не записывать")
        self.done_sheet.setToolTip("Каждое вырезанное видео — строкой на этот лист: номер, лист-источник, ссылка, "
                                   "таймкоды, что вырезано, чистое время, файл. Лист создаётся сам, если его нет")
        form.addRow("Лист для готовых", self.done_sheet)
        self.reject_sheet = QLineEdit(self.cfg.get("reject_sheet", ""))
        self.reject_sheet.setPlaceholderText("пусто — не записывать")
        self.reject_sheet.setToolTip("Видео, которые не подошли (музыка, другой язык…), — строкой на этот лист с "
                                     "причиной. Лист создаётся сам, если его нет")
        form.addRow("Лист для брака", self.reject_sheet)
        watch = QHBoxLayout()
        self.watch_links = QCheckBox("Следить за таблицей: новые ссылки сразу копировать для 4K Video Downloader+, по")
        self.watch_links.setChecked(self.cfg.get("watch_links", False))
        self.links_batch = QSpinBox()
        self.links_batch.setRange(1, 500)
        self.links_batch.setValue(int(self.cfg.get("links_batch", LINKS_BATCH)))
        watch.addWidget(self.watch_links)
        watch.addWidget(self.links_batch)
        watch.addWidget(QLabel("шт."))
        watch.addStretch(1)
        form.addRow(watch)
        self.lang = QLineEdit(self.cfg.get("lang", "ru"))
        self.lang.setMaximumWidth(40)
        self.lang.setToolTip("На каком языке YouTube показывал названия, когда вы скачивали файлы (ru, en, …)")
        form.addRow("Язык названий в именах файлов", self.lang)
        row = QHBoxLayout()
        b_ping = QPushButton("Проверить связь")
        b_ping.clicked.connect(self._ping)
        self.b_ping = b_ping
        self.pinged.connect(self._on_pinged)
        row.addWidget(b_ping)
        self.ping_result = QLabel("")
        self.ping_result.setWordWrap(True)
        row.addWidget(self.ping_result, 1)
        form.addRow(row)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        form.addRow(bb)

    def _copy_code(self):
        clipboard().setText(script_code(self.cfg["key"]))
        self.ping_result.setText("Код скопирован — вставьте его в Apps Script.")

    def _export(self):
        if not self.url.text().strip():
            self.ping_result.setText("<span style='color:#c62828'>Сначала подключите таблицу на этом компьютере.</span>")
            return
        clipboard().setText(export_connection(self.values()))
        self.ping_result.setText("Подключение скопировано. Перешлите эту строку себе на другой компьютер и там нажмите "
                                 "«Таблица…» → «Вставить подключение».")

    def _import(self):
        try:
            got = import_connection(clipboard().text())
        except ValueError as e:
            self.ping_result.setText(f"<span style='color:#c62828'>{e}</span>")
            return
        self.cfg.update(got)
        self.url.setText(got["url"])
        for field, w in (("sheet", self.sheet), ("link_col", self.link_col), ("cuts_col", self.cuts_col),
                         ("note_col", self.note_col)):
            if field in got:
                w.setText(got[field])
        self.ping_result.setText("Подключение вставлено — нажмите «Проверить связь», затем OK.")

    def _ping(self):
        """Checked in a background thread: the window stays usable however long Google takes."""
        cfg, text_sheet = self.values(), self.text_sheet.text().strip()
        logs = cfg.get("done_sheet") or cfg.get("reject_sheet")
        self.b_ping.setEnabled(False)
        self.ping_result.setText("Проверяю связь…")

        def check():
            try:
                d = SheetClient.from_config(cfg, retries=1, timeout=30).ping()
                out = (f"<span style='color:#2e7d32'>✓ Связь есть: «{d['spreadsheet']}», лист «{d['sheet']}», "
                       f"строк: {d['last_row']}</span>")
                if d.get("version", 1) < SCRIPT_VERSION:
                    out += ("<br><span style='color:#c62828'>Код скрипта в таблице старый" +
                            (": программа не видит строки, отмеченные красным" if d.get("version", 1) < COLORS_VERSION
                             else ": расшифровки пишутся не подряд" if d.get("version", 1) < TEXTS_VERSION
                             else ": листы для готовых и брака не заполняются" if logs
                             else ": листы для готовых и брака (если понадобятся) не заполнятся") +
                            ". Скопируйте код заново, замените его в Apps Script, сохраните, затем «Начать "
                            "развёртывание» → «Управление развёртываниями» → карандаш → Версия: «Новая версия» → "
                            "«Развернуть».</span>")
                if text_sheet:
                    try:
                        SheetClient.from_config(dict(cfg, sheet=text_sheet), retries=1, timeout=30).ping()
                        out += f"<br>✓ Лист для расшифровок «{text_sheet}» есть."
                    except SheetError as e:
                        out += (f"<br><span style='color:#c62828'>Лист для расшифровок «{text_sheet}»: {e}. Создайте "
                                "его в таблице (имя — точь-в-точь).</span>")
            except (SheetError, ValueError) as e:
                out = f"<span style='color:#c62828'>{e}</span>"
            try:
                self.pinged.emit(out)
            except RuntimeError:  # the dialog was closed meanwhile
                pass
        threading.Thread(target=check, daemon=True, name="ping").start()

    def _on_pinged(self, text):
        self.ping_result.setText(text)
        self.b_ping.setEnabled(True)

    def values(self):
        return dict(self.cfg, url=self.url.text().strip(), sheet=self.sheet.text().strip(),
                    link_col=self.link_col.text().strip() or "C", cuts_col=self.cuts_col.text().strip() or "D",
                    note_col=self.note_col.text().strip() or "E", write_note=self.write_note.isChecked(),
                    overwrite=self.overwrite.isChecked(), lang=self.lang.text().strip() or "ru",
                    text_sheet=self.text_sheet.text().strip(), done_sheet=self.done_sheet.text().strip(),
                    reject_sheet=self.reject_sheet.text().strip(), watch_links=self.watch_links.isChecked(),
                    links_batch=self.links_batch.value())


class NameCheckDialog(QDialog):
    """Row numbers in file names against the sheet: check a folder, show what differs, rename on request."""

    def __init__(self, window, folder):
        super().__init__(window)
        self.window, self.plan = window, []
        self.setWindowTitle("Проверка имён файлов")
        self.setMinimumSize(760, 480)
        lay = QVBoxLayout(self)
        about = QLabel("Программа узнаёт, какое видео в каждом файле, по ссылке или названию внутри файла, и сверяет "
                       "число в начале имени (например, «80» в «80.m4a») со строкой этого видео в таблице. Файлы, у "
                       "которых имя не начинается с числа, не трогаются.")
        about.setWordWrap(True)
        lay.addWidget(about)
        row = QHBoxLayout()
        row.addWidget(QLabel("Папка:"))
        self.folder = QLineEdit(folder)
        row.addWidget(self.folder, 1)
        browse = QPushButton("…")
        browse.clicked.connect(self._browse)
        row.addWidget(browse)
        self.b_check = QPushButton("Проверить")
        self.b_check.clicked.connect(self._check)
        row.addWidget(self.b_check)
        lay.addLayout(row)
        self.report = QPlainTextEdit()
        self.report.setReadOnly(True)
        lay.addWidget(self.report, 1)
        buttons = QHBoxLayout()
        self.b_rename = QPushButton("Переименовать")
        self.b_rename.setEnabled(False)
        self.b_rename.clicked.connect(self._rename)
        buttons.addWidget(self.b_rename)
        buttons.addStretch(1)
        close = QPushButton("Закрыть")
        close.clicked.connect(self.reject)
        buttons.addWidget(close)
        lay.addLayout(buttons)

    def _browse(self):
        d = QFileDialog.getExistingDirectory(self, "Папка с файлами для проверки", self.folder.text())
        if d:
            self.folder.setText(d)

    def _check(self):
        folder = self.folder.text().strip()
        if not os.path.isdir(folder):
            self.report.setPlainText("Такой папки нет — выберите папку кнопкой «…».")
            return
        self.b_check.setEnabled(False)
        self.b_rename.setEnabled(False)
        self.report.setPlainText("Проверяю… (читаю таблицу и открываю каждый файл)")
        self.window.check_names(folder)

    def show_plan(self, folder, plan):
        self.b_check.setEnabled(True)
        self.plan, self.checked_folder = plan, folder
        wrong = [x for x in plan if x["new"]]
        unknown = [x for x in plan if not x["row"]]
        lines = [f"Файлов с номером в имени: {len(plan)}. Совпадают со строкой: {len(plan) - len(wrong) - len(unknown)}. "
                 f"Нужно переименовать: {len(wrong)}. Не удалось узнать видео: {len(unknown)}.", ""]
        lines += [f"{x['name']}  →  {x['new']}   (строка {x['row']}; {x['how']})" for x in wrong]
        if unknown:
            lines += ["", "Не удалось узнать (оставлены как есть):"] + [f"{x['name']} — {x['how']}" for x in unknown]
        self.report.setPlainText("\n".join(lines))
        self.b_rename.setText(f"Переименовать ({len(wrong)})")
        self.b_rename.setEnabled(bool(wrong))

    def show_error(self, msg):
        self.b_check.setEnabled(True)
        self.report.setPlainText(f"Не удалось проверить: {msg}")

    def _rename(self):
        done = self.window.apply_renames(self.checked_folder, self.plan)
        self.b_rename.setEnabled(False)
        self.report.setPlainText(f"Переименовано: {len(done)}.\n\n" + "\n".join(
            f"{os.path.basename(a)}  →  {os.path.basename(b)}" for a, b in done) +
            "\n\nТаймкоды в колонке D программа не переносит: если файл был назван не той строкой, проверьте в "
            "таблице обе строки — старую и новую.")


WATCH_ACTIONS = [("analyze", "анализировать и вырезать, как обычно (и расшифровать, если задан лист)"),
                 ("text", "только расшифровать — без анализа, вырезания и таймкодов"),
                 ("add", "только добавить в список")]


class DownloaderDialog(QDialog):
    """Links for 4K Video Downloader+ and the folder the program watches for finished downloads."""

    def __init__(self, rows, have_rows, watch_dir, watching, watch_action, parent=None, script_version=SCRIPT_VERSION,
                 work_spec=""):
        super().__init__(parent)
        if isinstance(watch_action, bool):  # older callers: analyse or not
            watch_action = "analyze" if watch_action else "add"
        self.setWindowTitle("4K Video Downloader+")
        self.setMinimumWidth(660)
        self.rows, self.have_rows = rows, set(have_rows)
        form = QFormLayout(self)
        first = min(r["row"] for r in rows) if rows else 1
        last = max(r["row"] for r in rows) if rows else 1
        rng = QHBoxLayout()
        self.first, self.last = QSpinBox(), QSpinBox()
        for w, v in ((self.first, first), (self.last, last)):
            w.setRange(1, 100000)
            w.setValue(v)
            w.valueChanged.connect(self._update)
        rng.addWidget(QLabel("с"))
        rng.addWidget(self.first)
        rng.addWidget(QLabel("по"))
        rng.addWidget(self.last)
        rng.addStretch(1)
        form.addRow("Строки таблицы", rng)
        self.skip_filled = QCheckBox("пропустить строки, где уже есть таймкоды (D) или пометка (E)")
        self.skip_filled.setChecked(True)
        self.skip_have = QCheckBox("пропустить видео, файлы которых уже есть в программе")
        self.skip_have.setChecked(True)
        for w in (self.skip_filled, self.skip_have):
            w.toggled.connect(self._update)
            form.addRow(w)
        n_rep = sum(1 for r, _ in repeats(rows).items()
                    if not any(x["row"] == r and ((x.get("note") or "").strip() or row_marked_red(x)) for x in rows))
        self.mark_repeats = QCheckBox(f"пометить повторы в таблице: «ПОВТОР строки N» в колонке E ({n_rep})")
        self.mark_repeats.setChecked(bool(n_rep))
        self.mark_repeats.setEnabled(bool(n_rep))
        form.addRow(self.mark_repeats)
        if rows and script_version < COLORS_VERSION:
            old = QLabel("<span style='color:#c62828'><b>Код скрипта в таблице старый:</b> программа не видит строки, "
                         "отмеченные красным.</span> Обновите его: «Таблица…» → «Скопировать код для Google» → в Apps Script "
                         "замените код и сохраните → «Начать развёртывание» → «Управление развёртываниями» → карандаш → "
                         "Версия: «Новая версия» → «Развернуть». Адрес останется прежним.")
            old.setWordWrap(True)
            form.addRow(old)
        self.count = QLabel("")
        form.addRow("Ссылок", self.count)
        folder = QHBoxLayout()
        self.watch_dir = QLineEdit(watch_dir)
        self.watch_dir.setPlaceholderText("папка, куда 4K Video Downloader+ сохраняет файлы")
        browse = QPushButton("…")
        browse.clicked.connect(self._browse)
        folder.addWidget(self.watch_dir)
        folder.addWidget(browse)
        form.addRow("Папка загрузок", folder)
        self.watching = QCheckBox("следить за этой папкой: новые файлы сами добавляются в программу")
        self.watching.setChecked(watching)
        form.addRow(self.watching)
        self.action = QComboBox()
        for key, label in WATCH_ACTIONS:
            self.action.addItem(label, key)
        self.action.setCurrentIndex([k for k, _ in WATCH_ACTIONS].index(watch_action))
        form.addRow("Новые файлы из папки", self.action)
        work = QHBoxLayout()
        self.work = QLineEdit(work_spec)
        self.work.setPlaceholderText("все строки")
        self.work.setToolTip("Например: 300-420 или 300-420, 450, 500-510")
        same = QPushButton("= строки выше")
        same.setToolTip("Те же строки, для которых копируются ссылки")
        same.clicked.connect(lambda: self.work.setText(f"{self.first.value()}-{self.last.value()}"))
        work.addWidget(self.work)
        work.addWidget(same)
        form.addRow("Анализировать только строки", work)
        work_note = QLabel(f"Файлы из других строк программа не трогает: не анализирует, не расшифровывает и не "
                           f"вырезает, они ждут со статусом «{OUT_OF_ROWS}». Пусто — все строки.")
        work_note.setWordWrap(True)
        form.addRow(work_note)
        buttons = QHBoxLayout()
        b_copy = QPushButton("Скопировать ссылки")
        b_copy.clicked.connect(self._copy)
        b_save = QPushButton("Сохранить список в файл…")
        b_save.clicked.connect(self._save)
        buttons.addWidget(b_copy)
        buttons.addWidget(b_save)
        buttons.addStretch(1)
        form.addRow(buttons)
        # its File → Import only takes its own export files (*.json *.csv *.4kv), but Paste Link takes many links at once
        self.help = QLabel(
            "<b>В 4K Video Downloader+:</b> включите «Умный режим» (значок лампочки): <i>Аудио</i>, формат <i>M4A</i>, "
            "папка — та же, что выше. Нажмите здесь «Скопировать ссылки», а там — «Вставить ссылку»: добавятся "
            "все ссылки сразу. Если добавились не все, копируйте частями, например по 50 строк. "
            "Готовые файлы программа подхватит сама.")
        self.help.setWordWrap(True)
        form.addRow(self.help)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        form.addRow(bb)
        self._update()

    def links(self, stats=None):
        return select_links(self.rows, self.first.value(), self.last.value(), self.skip_filled.isChecked(),
                            self.have_rows if self.skip_have.isChecked() else (), stats=stats)

    def _update(self):
        stats = {}
        n = len(self.links(stats))
        left = [f"{k} — {stats[v]}" for k, v in (("красных", "red"), ("повторов", "repeat"),
                                                   ("с таймкодами или пометкой", "filled"), ("уже в программе", "have"))
                if stats.get(v)]
        self.count.setText(f"{n}" + (f"   пропущено: {', '.join(left)}" if left else "")
                           + ("  (ничего не выбрано — проверьте диапазон и галочки)" if not n else ""))

    def _browse(self):
        d = QFileDialog.getExistingDirectory(self, "Папка загрузок 4K Video Downloader+", self.watch_dir.text())
        if d:
            self.watch_dir.setText(d)

    def _copy(self):
        clipboard().setText("\n".join(link for _, link in self.links()))
        self.count.setText(self.count.text().split("  ")[0] + "  — скопированы")

    def _save(self):
        links = self.links()
        if not links:
            return
        start = os.path.join(self.watch_dir.text() or os.path.expanduser("~"),
                             f"ссылки_строки_{links[0][0]}-{links[-1][0]}.txt")
        path, _ = QFileDialog.getSaveFileName(self, "Файл со ссылками", start, "Текст (*.txt)")
        if path:
            write_links(path, links)
            self.count.setText(f"{len(links)}  — сохранено в {os.path.basename(path)}")

    def accept(self):
        try:
            parse_rows(self.work.text())
        except ValueError as e:
            QMessageBox.warning(self, "Анализировать только строки", str(e))
            return
        super().accept()

    def values(self):
        return (self.watch_dir.text().strip(), self.watching.isChecked(), self.action.currentData(),
                self.work.text().strip())

    def repeats_to_mark(self):
        """Updates for column E of repeated videos not marked yet (and not red, which the user already marked)."""
        if not self.mark_repeats.isChecked():
            return []
        by_row = {r["row"]: r for r in self.rows}
        return [{"row": r, "note": f"ПОВТОР строки {first}"} for r, first in sorted(repeats(self.rows).items())
                if not (by_row[r].get("note") or "").strip() and not row_marked_red(by_row[r])]


class TranscriptionDialog(QDialog):
    """Transcripts of chosen rows: files already at hand are only transcribed; for the rest the dialog gives links
    to download, and the files downloaded into its folder are only transcribed as well."""

    def __init__(self, window, rows, text_done, have_ids, text_sheet, spec, folder, watching):
        super().__init__(window)
        self.window, self.rows, self.text_done, self.have_ids = window, rows, set(text_done), set(have_ids)
        self.setWindowTitle("Расшифровка видео")
        self.setMinimumSize(700, 560)
        form = QFormLayout(self)
        about = QLabel(f"Расшифровки пишутся на лист «{text_sheet}»: строка N — видео из строки N основного листа "
                       "(A — ссылка, B — текст). Уже скачанные файлы программа только расшифрует — без анализа и "
                       "вырезания. Для видео, файлов которых нет, здесь будут ссылки для скачивания.")
        about.setWordWrap(True)
        form.addRow(about)
        self.spec = QLineEdit(spec)
        self.spec.setPlaceholderText("например: 80-120, 150, 200-250   (пусто — все строки)")
        self.spec.textChanged.connect(self._update)
        form.addRow("Строки", self.spec)
        self.skip_red = QCheckBox("пропустить строки, отмеченные красным")
        self.skip_red.setChecked(True)
        self.skip_red.toggled.connect(self._update)
        form.addRow(self.skip_red)
        found = QHBoxLayout()
        b_add = QPushButton("Добавить папку с аудио…")
        b_add.setToolTip("Папка с уже скачанными файлами (например, прежняя папка загрузок или «готово»): программа "
                         "найдёт их строки и расшифрует их, а их видео не попадут в ссылки для скачивания")
        b_add.clicked.connect(self._add_folder)
        found.addWidget(b_add)
        self.found = QLabel("")
        found.addWidget(self.found, 1)
        form.addRow(found)
        self.summary = QLabel("")
        self.summary.setWordWrap(True)
        form.addRow(self.summary)
        self.links_box = QPlainTextEdit()
        self.links_box.setReadOnly(True)
        self.links_box.setPlaceholderText("Здесь будут ссылки на видео, файлов которых нет")
        form.addRow(self.links_box)
        gather = QHBoxLayout()
        b_compact = QPushButton("Собрать расшифровки подряд")
        b_compact.setToolTip("Убрать пустые строки между расшифровками на листе (остальное остаётся как есть и по порядку)")
        b_compact.clicked.connect(self._compact)
        gather.addWidget(b_compact)
        self.compact_result = QLabel("")
        gather.addWidget(self.compact_result, 1)
        form.addRow(gather)
        buttons = QHBoxLayout()
        b_copy = QPushButton("Скопировать ссылки на недостающие")
        b_copy.clicked.connect(self._copy)
        b_save = QPushButton("Сохранить в файл…")
        b_save.clicked.connect(self._save)
        buttons.addWidget(b_copy)
        buttons.addWidget(b_save)
        buttons.addStretch(1)
        form.addRow(buttons)
        folder_row = QHBoxLayout()
        self.folder = QLineEdit(folder)
        self.folder.setPlaceholderText("папка, куда скачивать эти видео")
        browse = QPushButton("…")
        browse.clicked.connect(self._browse)
        folder_row.addWidget(self.folder)
        folder_row.addWidget(browse)
        form.addRow("Скачивать в папку", folder_row)
        self.watching = QCheckBox("следить за этой папкой и только расшифровывать новые файлы")
        self.watching.setChecked(watching)
        form.addRow(self.watching)
        hint = QLabel("В 4K Video Downloader+ укажите в «Умном режиме» эту папку (Аудио, M4A), нажмите «Вставить "
                      "ссылку» — скачанные файлы программа подхватит и расшифрует сама.")
        hint.setWordWrap(True)
        form.addRow(hint)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self._accept)
        bb.rejected.connect(self.reject)
        form.addRow(bb)
        self._update()

    def wanted(self):
        return parse_rows(self.spec.text())

    def links(self, stats=None):
        try:
            wanted = self.wanted()
        except ValueError:
            return []
        return select_text_links(self.rows, wanted, self.text_done, self.have_ids, self.skip_red.isChecked(), stats)

    def set_have_ids(self, have_ids):
        """Files added meanwhile: their videos need no download."""
        self.have_ids = set(have_ids)
        self._update()

    def _update(self):
        try:
            self.wanted()
        except ValueError as e:
            self.summary.setText(f"<span style='color:#c62828'>{e}</span>")
            self.links_box.setPlainText("")
            return
        stats = {}
        links = self.links(stats)
        self.summary.setText(
            f"Видео в выбранных строках: {stats.get('videos', 0)}. Уже расшифровано: {stats.get('done', 0)}. "
            f"Есть файлы, расшифруются: {stats.get('have', 0)}. "
            + (f"Красных пропущено: {stats['red']}. " if stats.get("red") else "")
            + f"<b>Не хватает файлов: {len(links)}</b>" + (" — ссылки ниже." if links else "."))
        self.links_box.setPlainText("\n".join(f"{link}    (строка {row})" for row, link in links))

    def _add_folder(self):
        d = QFileDialog.getExistingDirectory(self, "Папка с уже скачанными файлами", self.folder.text())
        if d:
            n = self.window.add_text_files(d)
            self.found.setText(f"добавлено файлов: {n} — ищу их строки…" if n else "новых файлов в этой папке нет")

    def _copy(self):
        clipboard().setText("\n".join(link for _, link in self.links()))
        self.summary.setText(self.summary.text() + " Скопированы.")

    def _save(self):
        links = self.links()
        if not links:
            return
        start = os.path.join(self.folder.text() or os.path.expanduser("~"), "ссылки_для_расшифровки.txt")
        path, _ = QFileDialog.getSaveFileName(self, "Файл со ссылками", start, "Текст (*.txt)")
        if path:
            write_links(path, links)

    def _compact(self):
        self.compact_result.setText("Собираю…")
        self.window.compact_texts()

    def compacted(self, msg):
        self.compact_result.setText(msg)

    def _browse(self):
        d = QFileDialog.getExistingDirectory(self, "Папка для скачиваемых видео", self.folder.text())
        if d:
            self.folder.setText(d)

    def _accept(self):
        try:
            self.wanted()
        except ValueError as e:
            QMessageBox.warning(self, "Строки", str(e))
            return
        self.accept()

    def values(self):
        return self.spec.text().strip(), self.folder.text().strip(), self.watching.isChecked()


COLS = ["Файл", "Строка", "Длит.", "Статус", "Таймкоды для вырезки", "Акцент", "Тема", "Подходит", "Текст",
        "Вырезано"]
COL_WIDTH = [220, 56, 56, 110, 250, 90, 95, 150, 80, 90]
C_FILE, C_ROW, C_DUR, C_STATUS, C_TC, C_ACC, C_TOPIC, C_FIT, C_TEXT, C_CUT = range(10)
CELL_MAX = 49000  # a Google Sheets cell holds at most 50 000 characters
TEXTS_PER_WRITE = 20
SHORT_WHY = {"НЕ РАЗГОВОР": "не разговор", "НЕ МЕДИЦИНСКАЯ ТЕМА": "не медицина", "МУЗЫКА ПОД РЕЧЬЮ": "музыка",
             "МНОГО АНГЛИЙСКОГО": "много английского"}
MUSIC_ASIDE = "музыка под речью"  # results folder's subfolder for files cut before their background music was found
MATCH_EVERY = 20  # seconds between row searches started by themselves (new files from the downloader)
LINKS_EVERY = 180      # seconds between looks at the table for new links (when it is watched)
LINKS_BATCH = 30       # new links copied for 4K Video Downloader+ at a time
LINKS_AGAIN = 12 * 3600  # a batch not downloaded after this long: the next one is offered; its links later again
LINKS_TRIES = 2        # ... at most this many times
DONE_HEADER = ["Nr.", "Лист", "Link", "Таймкоды", "Пометки", "Строка", "Чистое время", "Длительность", "Файл", "Дата"]
REJECT_HEADER = ["Nr.", "Лист", "Link", "Причина", "Строка", "Длительность", "Дата"]
CUT_GROUPS = [  # what was cut, for the note on the sheet of finished videos (the first that fits names a cut)
    ("английский", ("речь на английском",)), ("слова про канал", ("фраза со словом", "слово «")),
    ("музыка", ("музыка",)), ("тихая речь", ("тихая речь",)),
    ("паузы и тишина", ("тишина", "тихие звуки", "нет речи", "шум/другое")),
    ("обрывки речи", ("короткий кусок между вырезами",))]
CUT_THREADS = 4   # files cut at a time: a cut is mostly waiting (the disk, the table's answer), not the processor
WAIT_ROW = "ждёт номера строки"       # rows are chosen for the analysis and this file's row is not known yet
OUT_OF_ROWS = "вне выбранных строк"  # ...and its row is not among them: it waits


class ProjectDialog(QDialog):
    """A new project: its name and the language spoken in its videos."""

    def __init__(self, parent=None, current=None):
        super().__init__(parent)
        self.setWindowTitle("Новый проект")
        form = QFormLayout(self)
        note = QLabel("У проекта свои настройки, таблица, папка загрузок и список файлов. Старые проекты "
                      "остаются как были — между ними можно переключаться.")
        note.setWordWrap(True)
        form.addRow(note)
        self.name = QLineEdit()
        self.name.setPlaceholderText("например: Испанский — Лос-Анджелес")
        form.addRow("Название", self.name)
        self.language = QComboBox()
        for code, name in LANGUAGES.items():
            self.language.addItem(name, code)
        self.language.setCurrentIndex(self.language.findData("es"))
        form.addRow("Язык видео", self.language)
        self.hint = QLabel("")
        self.hint.setWordWrap(True)
        form.addRow(self.hint)
        self.same_sheet = QCheckBox(f"Та же Google Таблица, что в проекте «{current}»" if current else "")
        self.same_sheet.setToolTip("Например, две половины одной таблицы: в каждом проекте свои строки "
                                   "(«4K Video Downloader+…» → «Анализировать только строки»)")
        self.same_sheet.setVisible(bool(current))
        form.addRow(self.same_sheet)
        self.language.currentIndexChanged.connect(self._hint)
        self._hint()
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        form.addRow(bb)

    def _hint(self):
        self.hint.setText("Проверки как раньше: британский акцент, медицинская тема, разговор."
                          if self.language.currentData() == "en" else
                          "Любой акцент, любая тема и формат. Проверяется, что говорят на этом языке; куски на "
                          "английском вырезаются, а если английского много — видео не подходит. Музыка, паузы и "
                          "слова про канал вырезаются как раньше.")

    def values(self):
        return self.name.text().strip(), self.language.currentData()


class MainWindow(QMainWindow):
    watch_found = Signal(object)  # files the background look at the downloads folder found ready

    @property
    def auto_analyze(self):
        return self.watch_action == "analyze"

    @auto_analyze.setter
    def auto_analyze(self, on):
        self.watch_action = "analyze" if on else "add"

    def __init__(self, project=None):
        super().__init__()
        projects = project_list()
        pid = (_base_settings().value("project", "") or "") if project is None else project
        self.project = next((p for p in projects if p["id"] == pid), projects[0])
        self.switch_to = None  # the project to open once this window has closed
        self.setWindowTitle(f"VidAudCont {__version__} — вырезка пауз, музыки и лишнего")
        self.resize(1320, 820)
        self.setAcceptDrops(True)
        self.items = {}   # fid -> dict(path, status, result, text, cut)
        self.next_id = 1
        self.current = None
        pid = self.project["id"]
        self.qs = _base_settings() if not pid else QSettings("VidAudCont", "VidAudCont-" + pid)
        self.data_dir = app_data_dir() if not pid else os.path.join(app_data_dir(), "projects", pid)
        os.makedirs(self.data_dir, exist_ok=True)
        self.settings = replace(default_settings(self.project["language"]),
                                **{k: v for k, v in json.loads(self.qs.value("settings", "{}") or "{}").items()
                                   if k in Settings.__dataclass_fields__})
        self.settings.language = self.project["language"]
        self.extra = json.loads(self.qs.value("extra", "{}")) or {"out_dir": "", "suffix": "_cut"}
        self.sheet_cfg = json.loads(self.qs.value("sheet", "{}") or "{}")
        self.sheet_rows = {}  # row -> {id, link, cuts, note} as last read from the table
        self._loading = False
        self._match_queued = False
        self._match_quiet = False
        self._match_last = 0.0  # time.monotonic() of the last row search started
        self.match_timer = QTimer(self)  # automatic row searches: not more often than MATCH_EVERY, retry on failure
        self.match_timer.setSingleShot(True)
        self.match_timer.timeout.connect(lambda: self.find_rows(quiet=True))
        self.watch_dir = self.qs.value("watch_dir", "") or ""
        self.watching = self.qs.value("watching", "false") == "true"
        # new files from the downloads folder: "analyze" (the usual), "text" (transcribe only) or "add"
        self.watch_action = self.qs.value("watch_action", "") or \
            ("analyze" if self.qs.value("auto_analyze", "true") == "true" else "add")
        self.text_done_rows = set()  # videos (ids) with a link on the transcripts sheet, as last read
        self.text_spec = self.qs.value("text_rows", "") or ""  # rows chosen for transcripts ("" = every row)
        self.work_spec = self.qs.value("work_rows", "") or ""  # rows chosen for the analysis ("" = every row)
        self._update_title()
        self.text_dir = self.qs.value("text_dir", "") or ""     # videos downloaded only for their transcripts
        self.text_watching = self.qs.value("text_watching", "false") == "true"
        self.text_watcher = FolderWatcher(self.text_dir)
        self._text_rows_then = None
        self._downloader_dialog = None
        self.watcher = FolderWatcher(self.watch_dir)
        self._scanning = False
        self.watch_found.connect(self._on_watch_found)
        self._row_index = {}  # fid -> table row, checked on every use and rebuilt when stale
        self._missing = []  # saved entries whose file is not on disk now: kept in the saved list, not shown
        self._dialogue_pending = set()  # files whose conversation check is queued
        self._text_pending = set()      # files whose transcription is queued
        self._analysis_pending = set()  # files whose analysis is queued or running
        self._cut_outputs = {}          # file -> the name its queued or running cut will save
        self._names_dialog = None
        self.seen = self._load_seen()   # every file ever added: the downloads folder gives each only once
        self._texts_in_flight = set()   # transcripts being written to the table
        self.text_timer = QTimer(self)  # transcripts go to the table in batches
        self.text_timer.setSingleShot(True)
        self.text_timer.timeout.connect(self._flush_texts)
        self._rows_then = None  # what to do once the table has been read in the background
        self.sheet_version = None  # version of the script in the table (2 = reports row colours)
        self.save_timer = QTimer(self)  # many changes in a row end up in one write of the file list
        self.save_timer.setSingleShot(True)
        self.save_timer.setInterval(3000)
        self.save_timer.timeout.connect(self._write_session)
        self.log_timer = QTimer(self)  # finished / rejected videos onto their sheets: a few at a time
        self.log_timer.setSingleShot(True)
        self.log_timer.timeout.connect(self._flush_log)
        self._log_in_flight = False
        self.auto_timer = QTimer(self)  # "Cut all" by itself a few seconds after an analysis (auto_cut)
        self.auto_timer.setSingleShot(True)
        self.auto_timer.setInterval(4000)
        self.auto_timer.timeout.connect(lambda: self.cut_all(auto=True))
        self._noting = set()  # files whose "does not fit" note is on its way to the table
        self.links_timer = QTimer(self)  # new links in the table, for 4K Video Downloader+
        self.links_timer.setInterval(LINKS_EVERY * 1000)
        self.links_timer.timeout.connect(self._poll_links)
        self._links_notice = None
        try:
            self.offered = json.loads(self.qs.value("offered_links", "{}") or "{}")  # id -> [time, times offered]
        except ValueError:
            self.offered = {}
        self.watch_timer = QTimer(self)
        self.watch_timer.setInterval(4000)
        self.watch_timer.timeout.connect(self._scan_watch)
        if self._watched():
            self.watch_timer.start()

        self.worker = Worker(self, threads=CUT_THREADS)  # cuts, several at a time
        self.net = Worker(self)     # row search and table writes: network only, runs next to the analysis
        self.pool_signals = PoolSignals(self)
        for w in (self.worker, self.net, self.pool_signals):
            w.progress.connect(self.on_progress)
            w.done.connect(self.on_done)
            w.failed.connect(self.on_failed)
        self.worker.start()
        self.net.start()
        sig = self.pool_signals
        self.pool = AnalysisPool(sig.progress.emit, sig.done.emit, sig.failed.emit)
        self._configure_pool()

        self._build_ui()
        self._restore_session()
        self._update_hours()
        self._resume()

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        tb = QToolBar("Главное")
        tb.setMovable(False)
        self.addToolBar(tb)

        def act(text, slot, tip=""):
            a = QAction(text, self)
            a.triggered.connect(slot)
            a.setToolTip(tip or text)
            tb.addAction(a)
            return a

        self.project_button = QToolButton()
        self.project_button.setText("Проект: " + self.project["name"] + " ▾")
        self.project_button.setToolTip("Свои настройки, таблица, папки и список файлов у каждого проекта")
        self.project_button.setPopupMode(QToolButton.InstantPopup)
        menu = QMenu(self.project_button)
        group = QActionGroup(menu)
        for p in project_list():
            a = menu.addAction(f"{p['name']}  ({LANGUAGES.get(p['language'], p['language'])})")
            a.setCheckable(True)
            a.setChecked(p["id"] == self.project["id"])
            group.addAction(a)
            a.triggered.connect(lambda _=False, pid=p["id"]: self.switch_project(pid))
        menu.addSeparator()
        menu.addAction("Новый проект…", self.new_project)
        if self.project["id"]:
            menu.addAction("Переименовать этот проект…", self.rename_this_project)
        self.project_button.setMenu(menu)
        tb.addWidget(self.project_button)
        tb.addSeparator()
        act("Добавить файлы…", self.add_files_dialog)
        act("Добавить папку…", self.add_folder_dialog)
        act("Убрать из списка", self.remove_selected)
        tb.addSeparator()
        act("Анализировать все", self.analyze_all, "Найти таймкоды для всех файлов без результата")
        act("Вырезать все ✂", self.cut_all, "Вырезать все проанализированные файлы, назвать их номером строки "
                                             "и записать таймкоды в таблицу")
        act("Остановить", self.stop_all)
        tb.addSeparator()
        act("Таблица…", self.open_sheet, "Подключение к Google Таблице")
        act("Найти строки", self.find_rows, "Определить, в какой строке таблицы ссылка на каждый файл")
        act("Проверить имена…", self.open_name_check, "Сверить номера в именах файлов со строками таблицы "
                                                      "и исправить несовпадающие")
        act("4K Video Downloader+…", self.open_downloader, "Ссылки из таблицы для загрузки и папка, за которой "
                                                           "следит программа")
        act("Расшифровка видео…", self.open_transcription, "Только текст для выбранных строк: уже скачанные файлы "
                                                           "расшифровываются, на недостающие — ссылки")
        act("Экспорт в CSV…", self.export_csv, "Таблица с таймкодами всех файлов (открывается в Excel/Google Таблицах)")
        act("Настройки…", self.open_settings)

        split = QSplitter(Qt.Horizontal)
        self.table = QTableWidget(0, len(COLS))
        self.table.setHorizontalHeaderLabels(COLS)
        if self.settings.language != "en":  # these two columns show the language and the English instead
            self.table.setHorizontalHeaderItem(C_ACC, QTableWidgetItem("Язык"))
            self.table.setHorizontalHeaderItem(C_TOPIC, QTableWidgetItem("Английский"))
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed)
        self.table.verticalHeader().setVisible(False)
        self.table.itemChanged.connect(self.on_item_changed)
        hh = self.table.horizontalHeader()
        for c, wdt in enumerate(COL_WIDTH):
            hh.setSectionResizeMode(c, QHeaderView.Interactive)
            self.table.setColumnWidth(c, wdt)
        hh.setStretchLastSection(True)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.ElideMiddle)
        self.table.itemSelectionChanged.connect(self.on_select)
        split.addWidget(self.table)

        right = QWidget()
        rl = QVBoxLayout(right)
        self.title = QLabel("Перетащите сюда аудио или видео файлы, или нажмите «Добавить файлы…»")
        self.title.setWordWrap(True)
        self.title.setStyleSheet("font-size: 15px; font-weight: 600;")
        rl.addWidget(self.title)
        self.info = QLabel("")
        self.info.setWordWrap(True)
        rl.addWidget(self.info)
        self.timeline = Timeline()
        rl.addWidget(self.timeline)
        legend = QLabel('<span style="color:#5c8dd6">■</span> речь &nbsp; <span style="color:#dc322f">■</span> вырезается'
                        ' &nbsp; <span style="color:#ffb300">■</span> паузы 5–7 с (не вырезаются)')
        rl.addWidget(legend)

        box = QGroupBox("Таймкоды для вырезки (можно править вручную)")
        bl = QVBoxLayout(box)
        self.tc_edit = QPlainTextEdit()
        self.tc_edit.setMaximumHeight(90)
        self.tc_edit.setPlaceholderText("например: start-0:13, 3:10-3:17, 6:35-end   (good — вырезать нечего)")
        self.tc_edit.textChanged.connect(self.on_tc_changed)
        bl.addWidget(self.tc_edit)
        row = QHBoxLayout()
        self.tc_status = QLabel("")
        row.addWidget(self.tc_status, 1)
        b_copy = QPushButton("Копировать")
        b_copy.clicked.connect(lambda: clipboard().setText(self.tc_edit.toPlainText().strip()))
        row.addWidget(b_copy)
        b_reset = QPushButton("Вернуть найденные")
        b_reset.clicked.connect(self.reset_timecodes)
        row.addWidget(b_reset)
        self.b_to_sheet = QPushButton("В таблицу")
        self.b_to_sheet.setToolTip("Записать эти таймкоды в Google Таблицу, в строку этого файла")
        self.b_to_sheet.clicked.connect(self.write_current_to_sheet)
        row.addWidget(self.b_to_sheet)
        bl.addLayout(row)
        rl.addWidget(box)

        self.reasons = QTableWidget(0, 4)
        self.reasons.setHorizontalHeaderLabels(["Начало", "Конец", "Длит.", "Что там"])
        self.reasons.verticalHeader().setVisible(False)
        self.reasons.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.reasons.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self.reasons.setMaximumHeight(170)
        rl.addWidget(self.reasons)

        self.checks = QLabel("")
        self.checks.setWordWrap(True)
        self.checks.setTextFormat(Qt.RichText)
        rl.addWidget(self.checks)
        self.transcript = QPlainTextEdit()
        self.transcript.setReadOnly(True)
        self.transcript.setPlaceholderText("Расшифровка (целиком — если задан лист для расшифровок в «Таблица…», "
                                           "иначе фрагменты для проверки темы)")
        self.transcript.setMaximumHeight(120)
        rl.addWidget(self.transcript)

        act_row = QHBoxLayout()
        self.b_analyze = QPushButton("Анализировать")
        self.b_analyze.clicked.connect(self.analyze_current)
        act_row.addWidget(self.b_analyze)
        self.mode = QComboBox()
        self.mode.addItem("Видео и звук (границы по ключевым кадрам)", "video")
        self.mode.addItem("Только звук (точно)", "audio")
        self.mode.setToolTip("Для видео: без перекодирования видео можно резать только по ключевым кадрам.\n"
                             "«Только звук» сохраняет звуковую дорожку с точными границами.")
        act_row.addWidget(self.mode)
        act_row.addStretch(1)
        self.b_cut = QPushButton("Вырезать ✂")
        self.b_cut.setStyleSheet("font-weight: 600; padding: 6px 18px;")
        self.b_cut.setToolTip("Создать новый файл без выделенных кусков. Без перекодирования — качество не меняется.")
        self.b_cut.clicked.connect(self.cut_current)
        act_row.addWidget(self.b_cut)
        rl.addLayout(act_row)
        self.cut_info = QLabel("")
        self.cut_info.setWordWrap(True)
        self.cut_info.setTextFormat(Qt.RichText)
        self.cut_info.setOpenExternalLinks(False)
        self.cut_info.linkActivated.connect(lambda url: QDesktopServices.openUrl(QUrl.fromLocalFile(url)))
        rl.addWidget(self.cut_info)
        rl.addStretch(1)
        split.addWidget(right)
        split.setSizes([760, 640])
        self.setCentralWidget(split)

        self.progress = QProgressBar()
        self.progress.setMaximumWidth(260)
        self.progress.setVisible(False)
        self.status_text = QLabel("")
        self.statusBar().addWidget(self.status_text, 1)
        self.hours = QLabel("")
        self.hours.setToolTip("Сколько останется речи после вырезки: в уже вырезанных файлах и в подходящих, "
                              "которые ещё не вырезаны")
        self.statusBar().addPermanentWidget(self.hours)
        self.statusBar().addPermanentWidget(self.progress)
        self._show_details(None)

    # ------------------------------------------------------------------ files
    def dragEnterEvent(self, ev):
        if ev.mimeData().hasUrls():
            ev.acceptProposedAction()

    def dropEvent(self, ev):
        paths = [u.toLocalFile() for u in ev.mimeData().urls() if u.isLocalFile()]
        self.add_paths(paths)

    def add_files_dialog(self):
        pattern = " ".join("*" + e for e in sorted(MEDIA_EXT))
        files, _ = QFileDialog.getOpenFileNames(self, "Аудио и видео файлы", self.qs.value("last_dir", ""),
                                                f"Аудио и видео ({pattern});;Все файлы (*)")
        if files:
            self.qs.setValue("last_dir", os.path.dirname(files[0]))
            self.add_paths(files)

    def add_folder_dialog(self):
        d = QFileDialog.getExistingDirectory(self, "Папка с файлами", self.qs.value("last_dir", ""))
        if d:
            self.qs.setValue("last_dir", d)
            self.add_paths([d])

    def add_paths(self, paths, text_only=False):
        files = []
        for p in paths:
            if os.path.isdir(p):
                for root, dirs, names in os.walk(p):
                    dirs[:] = [d for d in dirs if d != "готово" and not d.startswith(".")]  # our own results
                    files += [os.path.join(root, n) for n in sorted(names) if os.path.splitext(n)[1].lower() in MEDIA_EXT]
            elif os.path.isfile(p):
                files.append(p)
        known = {norm_path(it["path"]) for it in self.items.values()}
        known |= {norm_path(it["cut"]["output"]) for it in self.items.values() if (it.get("cut") or {}).get("output")}
        added = 0
        for f in files:
            f = os.path.abspath(f)
            if norm_path(f) in known or os.path.basename(f).startswith(".") or "_cut" in os.path.basename(f):
                continue
            known.add(norm_path(f))
            self._add_item(f, {"status": "только расшифровка", "text_only": True} if text_only else None)
            self._remember_seen([f], save=False)
            added += 1
        self._save_session()
        if added and self.sheet_cfg.get("url"):
            self.find_rows(quiet=True)

    def _add_item(self, path, state=None):
        fid = self.next_id
        self.next_id += 1
        it = {"path": path, "status": "ожидает анализа", "result": None, "text": None, "cut": None,
              "row": None, "row_how": ""}
        if state:
            it.update({k: state.get(k) for k in ("status", "result", "text", "cut", "row", "row_how", "noted", "skip",
                                                 "full_text", "text_written", "text_only", "recut", "logged",
                                                 "log_pending")
                       if k in state and state.get(k) is not None})
        self.items[fid] = it
        self._loading = True
        r = self.table.rowCount()
        self.table.insertRow(r)
        name = QTableWidgetItem(os.path.basename(path))
        name.setData(Qt.UserRole, fid)
        name.setToolTip(path)
        name.setFlags(name.flags() & ~Qt.ItemIsEditable)
        self.table.setItem(r, C_FILE, name)
        for c in range(1, len(COLS)):
            cell = QTableWidgetItem("")
            if c != C_ROW:
                cell.setFlags(cell.flags() & ~Qt.ItemIsEditable)
            self.table.setItem(r, c, cell)
        self._loading = False
        self._refresh_row(fid)
        if self.table.rowCount() == 1:
            self.table.selectRow(0)
        return fid

    def _row_of(self, fid):
        r = self._row_index.get(fid, -1)
        item = self.table.item(r, C_FILE) if 0 <= r < self.table.rowCount() else None
        if item is None or item.data(Qt.UserRole) != fid:  # rows were removed or not indexed yet
            self._row_index = {}
            for i in range(self.table.rowCount()):
                cell = self.table.item(i, C_FILE)
                if cell is not None:
                    self._row_index[cell.data(Qt.UserRole)] = i
            r = self._row_index.get(fid, -1)
        return r

    def _refresh_row(self, fid):
        r, it = self._row_of(fid), self.items[fid]
        if r < 0:
            return
        self._loading = True
        res = it["result"] or {}
        row_item = self.table.item(r, C_ROW)
        row_item.setText(str(it["row"]) if it.get("row") else "")
        info = self.sheet_rows.get(it.get("row")) if it.get("row") else None
        how = it.get("row_how")
        row_item.setToolTip(((f"Найдено: {how}\n" if it.get("row") else f"{how}\n") if how else "") +
                            (info["link"] if info else "Двойной щелчок — указать номер строки вручную"))
        self.table.item(r, C_DUR).setText(fmt_time(res["duration"]) if res else "")
        self.table.item(r, C_STATUS).setText(it["status"])
        self.table.item(r, C_STATUS).setToolTip(("Пропускается: " + it["skip"]) if it.get("skip") else "")
        tc = it["text"] if it["text"] is not None else res.get("timecodes", "")
        self.table.item(r, C_TC).setText(tc)
        self.table.item(r, C_TC).setToolTip(tc)
        acc = (res.get("accent") or {}).get("groups") or {}
        top = next(iter(acc.items()), None)
        acc_item = self.table.item(r, C_ACC)
        short = {"британский": "брит.", "американский": "амер.", "ирландский": "ирл.", "австралийский": "австрал.",
                 "индийский": "инд.", "другой": "другой"}
        acc_item.setText(f"{short.get(top[0], top[0])} {top[1]:.0%}" if top else "")
        acc_item.setToolTip(", ".join(f"{k} {v:.0%}" for k, v in acc.items()))
        acc_item.setForeground(QColor("#2e7d32") if top and top[0] == "британский" else QColor("#c62828"))
        topic = res.get("topic")
        t_item = self.table.item(r, C_TOPIC)
        t_item.setText("" if not topic else ("медицинская" if topic.get("medical") else "проверьте"))
        t_item.setForeground(QColor("#2e7d32") if topic and topic.get("medical") else QColor("#ef6c00"))
        lang = res.get("language")
        if lang:  # a project in another language: the language and the English in place of accent and topic
            share = lang.get("target_share")
            acc_item.setText(f"{LANGUAGES.get(lang['target'], lang['target'])[:3]}. {share:.0%}" if share is not None
                             else "")
            acc_item.setToolTip("Доля речи на языке проекта" + (
                "; ещё слышно: " + ", ".join(f"{k} {v:.0%}" for k, v in lang["other"].items()) if lang.get("other")
                else ""))
            acc_item.setForeground(QColor("#2e7d32") if share is not None and share >= 0.5 else QColor("#c62828"))
            eng = lang.get("english_share", 0.0)
            t_item.setText(f"{eng:.0%}, кусков {lang.get('english_n', 0)}" if lang.get("english_n") else "нет")
            t_item.setToolTip(f"Английская речь: {eng:.1%} речи, кусков {lang.get('english_n', 0)}"
                              + (f" ({lang['english_per_10min']} на 10 мин речи)" if lang.get("english_per_10min")
                                 else "") + f"; вырезано: {len(lang.get('found') or [])}")
            t_item.setForeground(QColor("#2e7d32") if not lang.get("english_n") else QColor("#ef6c00"))
        fit_item = self.table.item(r, C_FIT)
        why = suitability(res, self.settings.dialogue) if res else None
        if it.get("skip"):
            fit_item.setText("✗ пропуск: " + ("красная строка" if "красным" in it["skip"] else "повтор"))
            fit_item.setForeground(QColor("#9e9e9e"))
            fit_item.setToolTip("Пропускается: " + it["skip"])
        elif why is None:
            fit_item.setText("проверяется…" if res and self.settings.dialogue else "")
            fit_item.setForeground(QColor("#607d8b"))
        else:
            fit_item.setText("✓ да" if not why else "✗ " + ", ".join(SHORT_WHY.get(w, w.lower()) for w in why))
            fit_item.setForeground(QColor("#2e7d32") if not why else QColor("#c62828"))
        d = (res or {}).get("dialogue") or {}
        if not it.get("skip"):
            fit_item.setToolTip(("Не подходит: " + ", ".join(why) + "\n" if why else "") + (
            f"Голосов: {'два' if d.get('separation', 0) >= 0.15 else 'один'}, реплики сменяются {d['turns_per_min']} раз "
            f"в минуту речи" if "turns_per_min" in d else d.get("reason", "")))
        text_item = self.table.item(r, C_TEXT)
        if it.get("text_written"):
            text_item.setText("✓ в таблице")
        elif it.get("full_text") is not None:
            text_item.setText("готов")
        elif fid in self._text_pending:
            text_item.setText(f"{it['text_progress']:.0%}" if it.get("text_progress") else "в очереди")
        else:
            text_item.setText("")
        text_item.setToolTip((it.get("full_text") or "")[:1500])
        cut = it.get("cut")
        cut_item = self.table.item(r, C_CUT)
        cut_item.setText(("— всё вырезано" if cut.get("empty") else
                          ("✓ " if (cut.get("verification") or {}).get("lossless") else "") +
                          os.path.basename(cut["output"])) if cut else "")
        cut_item.setToolTip(f"в таблице: {cut['sheet']}" if cut and cut.get("sheet") else "")
        self._loading = False

    def on_item_changed(self, item):
        if self._loading or item.column() != C_ROW:
            return
        fid = self.table.item(item.row(), C_FILE).data(Qt.UserRole)
        it = self.items.get(fid)
        if not it:
            return
        txt = item.text().strip()
        if not txt:
            it["row"], it["row_how"] = None, ""
        elif txt.isdigit() and int(txt) > 0:
            it["row"], it["row_how"] = int(txt), "вручную"
        else:
            QMessageBox.warning(self, "Строка", "Номер строки — это целое число, например 80.")
        self._refresh_row(fid)
        self._save_session()
        if self.work_spec:  # a file waiting for its row, or now in other rows
            self._apply_work_rows()

    def remove_selected(self):
        rows = sorted({i.row() for i in self.table.selectedItems()}, reverse=True)
        gone = set()
        for r in rows:
            fid = self.table.item(r, C_FILE).data(Qt.UserRole)
            self.items.pop(fid, None)
            gone.add(fid)
            self.table.removeRow(r)
        self.pool.remove(gone)  # their work still waiting in the queue is not done (a running one finishes)
        for pending in (self._analysis_pending, self._dialogue_pending, self._text_pending):
            pending -= gone
        self._save_session()
        self.on_select()
        self._maybe_idle(keep_text=True)

    def selected_fid(self):
        rows = self.table.selectionModel().selectedRows()
        return self.table.item(rows[0].row(), C_FILE).data(Qt.UserRole) if rows else None

    # ------------------------------------------------------------------ details
    def on_select(self):
        self._show_details(self.selected_fid())

    def _show_details(self, fid):
        self.current = fid
        it = self.items.get(fid)
        enabled = it is not None
        for w in (self.b_analyze, self.b_cut, self.tc_edit, self.mode, self.b_to_sheet):
            w.setEnabled(enabled)
        if not it:
            self.info.setText("")
            self.timeline.set_data(0, [], [], [])
            self.tc_edit.blockSignals(True)
            self.tc_edit.setPlainText("")
            self.tc_edit.blockSignals(False)
            self.reasons.setRowCount(0)
            self.checks.setText("")
            self.transcript.setPlainText("")
            self.cut_info.setText("")
            return
        res = it["result"]
        self.title.setText(os.path.basename(it["path"]))
        self.tc_edit.blockSignals(True)
        self.tc_edit.setPlainText(it["text"] if it["text"] is not None else (res or {}).get("timecodes", ""))
        self.tc_edit.blockSignals(False)
        self.on_tc_changed(store=False)
        if not res:
            self.info.setText(f"{it['path']}\nСтатус: {it['status']}")
            self.timeline.set_data(0, [], [], [])
            self.reasons.setRowCount(0)
            self.checks.setText("")
            self.transcript.setPlainText("")
        else:
            self.info.setText(f"{it['path']}\nДлительность {fmt_time(res['duration'])}, речь {res['speech_ratio']:.0%}")
            self.reasons.setRowCount(0)
            for c in res["cuts"]:
                r = self.reasons.rowCount()
                self.reasons.insertRow(r)
                for col, val in enumerate([fmt_time(c["start"]), fmt_time(c["end"], floor=True),
                                           f"{c['end'] - c['start']:.0f} с", ", ".join(c["reasons"])]):
                    self.reasons.setItem(r, col, QTableWidgetItem(val))
            self.checks.setText(self._checks_html(res, it))
            self.transcript.setPlainText(it.get("full_text") or res.get("transcript") or "")
        self._update_timeline()
        self._show_cut_info(it)
        if "has_video" not in it:
            try:
                it["has_video"] = bool(cutter.probe(it["path"])["video"])
            except Exception:
                it["has_video"] = False
        self.mode.setVisible(it["has_video"])

    def _checks_html(self, res, it=None):
        out = []
        bgm = res.get("bg_music") or {}
        if bgm.get("found"):
            out.append("<b>Фоновая музыка под речью:</b> " + ", ".join(
                f"{fmt_time(x['start'])}–{fmt_time(x['end'], floor=True)}" for x in bgm["found"])
                + f" — вырезается (под ней {bgm.get('share', 0):.0%} речи)")
        elif bgm.get("thr") is not None:
            out.append("<b>Фоновая музыка под речью:</b> не найдена")
        if it is not None and it.get("recut"):
            out.append("<span style='color:#c62828'><b>Вырезан раньше, чем нашлась фоновая музыка:</b> «Вырезать все» "
                       "перережет его под тем же именем.</span>")
        w = res.get("words")
        if it is not None and self._needs_words(it):
            out.append("<b>Слова из списка:</b> ищутся — таймкоды обновятся сами (колонка «Текст» показывает ход)")
        elif w and w.get("list"):
            out.append("<b>Слова из списка:</b> " + (
                ", ".join(f"«{x['word']}» {fmt_time(x['start'])}–{fmt_time(x['end'], floor=True)}" for x in w["found"])
                + (" — вырезаются целыми фразами" if w.get("phrase") else " — вырезаются") if w["found"]
                else "не найдены"))
        elif it is not None and it.get("cut") and word_list(self.settings.words) and not self._words_done(res):
            out.append("<b>Слова из списка:</b> файл вырезан раньше, чем их стали искать. Чтобы убрать и их, нажмите "
                       "«Анализировать» и вырежьте файл заново.")
        lang = res.get("language")
        if lang and lang.get("target_share") is not None:
            name = LANGUAGES.get(lang["target"], lang["target"])
            good = lang["target_share"] >= 0.5
            out.append(f"<b>Язык:</b> <span style='color:{'#2e7d32' if good else '#c62828'}'>{name} "
                       f"{lang['target_share']:.0%} речи</span>" + ("" if good else f" — <b>не {name}</b>"))
            found = lang.get("found") or []
            if lang.get("english_n"):
                out.append(f"<b>Английский:</b> {lang['english_share']:.1%} речи, кусков {lang['english_n']}"
                           + (f" ({lang['english_per_10min']} на 10 мин речи)" if lang.get("english_per_10min") else "")
                           + (" — вырезаются: " + ", ".join(f"{fmt_time(x['start'])}–{fmt_time(x['end'], floor=True)}"
                                                           for x in found) if found else " — короткие, не вырезаются"))
            else:
                out.append("<b>Английский:</b> не найден")
        acc = res.get("accent")
        if acc:
            groups = ", ".join(f"{k} {v:.0%}" for k, v in acc["groups"].items())
            good = acc["top"] == "британский"
            out.append(f"<b>Акцент:</b> <span style='color:{'#2e7d32' if good else '#c62828'}'>{groups}</span>"
                       + ("" if good else " — <b>не британский</b>"))
            if acc.get("non_british") and good:
                out.append("&nbsp;&nbsp;не британский на участках: " + ", ".join(
                    f"{o['group']} {fmt_time(o['start'])}–{fmt_time(o['end'])}" for o in acc["non_british"]))
        d = res.get("dialogue")
        if d:
            if d.get("conversation"):
                out.append("<b>Разговор:</b> <span style='color:#2e7d32'>да</span> — два голоса, реплики сменяются "
                           f"{d['turns_per_min']} раз в минуту речи")
            elif d.get("conversation") is False:
                out.append(f"<b>Разговор:</b> <span style='color:#c62828'>нет</span> — {d['reason']}")
            else:
                out.append(f"<b>Разговор:</b> {d['reason']}")
        top = res.get("topic")
        if top:
            if top["medical"]:
                out.append(f"<b>Тема:</b> <span style='color:#2e7d32'>медицинская</span> ({', '.join(top['top_terms'][:5])})")
            else:
                out.append("<b>Тема:</b> <span style='color:#ef6c00'>проверьте — мало медицинских слов</span>"
                           " (психотерапию программа узнаёт плохо; см. расшифровку ниже)")
        ph = res.get("phase") or {}
        if ph.get("phase_inverted_s"):
            rng = ", ".join(f"{fmt_time(a)}–{fmt_time(b)}" for a, b in ph["phase_inverted_ranges"][:6])
            out.append(f"<b>Внимание:</b> каналы в противофазе ({rng}) — при переводе в моно голос там пропадёт")
        if res.get("hints"):
            out.append("<b>Паузы 5–7 с</b> (не вырезаются): " + ", ".join(
                f"{fmt_time(h['start'])}–{fmt_time(h['end'])}" for h in res["hints"]))
        return "<br>".join(out)

    def _update_timeline(self):
        it = self.items.get(self.current)
        if not it or not it["result"]:
            return
        res = it["result"]
        try:
            cuts = parse(self.tc_edit.toPlainText(), res["duration"])
        except ValueError:
            cuts = [(c["start"], c["end"]) for c in res["cuts"]]
        self.timeline.set_data(res["duration"], res.get("segments", []), cuts,
                               [(h["start"], h["end"]) for h in res.get("hints", [])])

    def on_tc_changed(self, store=True):
        it = self.items.get(self.current)
        if not it:
            return
        text = self.tc_edit.toPlainText()
        dur = (it["result"] or {}).get("duration")
        try:
            cuts = parse(text, dur)
            total = sum(e - s for s, e in cuts if e != float("inf"))
            self.tc_status.setText(f"вырезов: {len(cuts)}, всего {total:.0f} с" if cuts else "вырезать нечего")
            self.tc_status.setStyleSheet("color: #455a64")
        except ValueError as e:
            self.tc_status.setText(str(e))
            self.tc_status.setStyleSheet("color: #c62828")
        if store:
            it["text"] = text
            self._refresh_row(self.current)
            self._update_timeline()
            self._save_session()

    def reset_timecodes(self):
        it = self.items.get(self.current)
        if it and it["result"]:
            it["text"] = None
            self._show_details(self.current)
            self._refresh_row(self.current)

    def _show_cut_info(self, it):
        cut = it.get("cut")
        if not cut:
            self.cut_info.setText("")
            return
        if cut.get("empty"):
            self.cut_info.setText("Вырезается вся запись: сохранять нечего, файл не создан. Таймкоды записаны в таблицу "
                                  "как у остальных, и «Вырезать все» этот файл больше не трогает.")
            return
        v = cut.get("verification") or {}
        folder = os.path.dirname(cut["output"])
        lines = [f"Сохранено: <a href='{folder}'>{os.path.basename(cut['output'])}</a> "
                 f"({fmt_time(cut.get('output_duration') or 0)} из {fmt_time(cut.get('source_duration') or 0)})"]
        if v.get("lossless"):
            if "identical_samples" in v.get("audio", {}):
                lines.append("<span style='color:#2e7d32'>✓ Без потери качества: звук совпадает с исходным до последнего отсчёта.</span>")
            else:
                a = v.get("audio", {})
                txt = f"все {a.get('packets', 0)} аудиопакетов"
                if "video" in v:
                    txt += f" и {v['video'].get('packets', 0)} видеокадров"
                lines.append(f"<span style='color:#2e7d32'>✓ Без перекодирования: {txt} скопированы бит-в-бит из исходника.</span>")
        elif v:
            lines.append("<span style='color:#c62828'>Проверка качества не прошла — не используйте этот файл и сообщите разработчику.</span>")
        for n in cut.get("notes", []):
            lines.append(f"<span style='color:#ef6c00'>{n}</span>")
        self.cut_info.setText("<br>".join(lines))

    # ------------------------------------------------------------------ actions
    def analyze_current(self):
        if self.current:
            self._queue_analysis(self.current)

    def analyze_all(self):
        self._check_music()
        self._check_dialogues()
        self._check_words()
        self._check_texts()
        wanted, n, waiting = self._work_rows(), 0, 0
        for fid, it in self.items.items():
            if it["result"] is None and not it.get("text_only") and not it.get("skip") \
                    and fid not in self._analysis_pending:
                if self._auto_analyze(fid, wanted):
                    n += 1
                else:
                    waiting += 1
        if waiting:
            self.status_text.setText(f"Анализ запущен: {n}. Ждут — вне строк {self.work_spec} или без номера строки: "
                                     f"{waiting}. Строки выбираются в «4K Video Downloader+».")
        elif not n:
            self.status_text.setText("Все файлы уже проанализированы (для повторного анализа — кнопка «Анализировать»).")

    def _queue_analysis(self, fid):
        it = self.items[fid]
        if it.get("skip"):
            return
        it["status"] = "в очереди"
        self._analysis_pending.add(fid)
        self._refresh_row(fid)
        self.pool.add(fid, it["path"], asdict(self.settings))
        self.progress.setVisible(True)

    def _text_cfg(self):
        """The connection for the transcripts sheet (same script, another sheet: A = link, B = text), or None."""
        name = (self.sheet_cfg.get("text_sheet") or "").strip()
        if not (self.sheet_cfg.get("url") and name):
            return None
        return dict(self.sheet_cfg, sheet=name, link_col="A", cuts_col="A", note_col="B")

    def _rows_of_videos(self, spec):
        """The rows in `spec` with every row of their videos, or None for every row."""
        try:
            wanted = parse_rows(spec)
        except ValueError:
            return None
        if wanted is None:
            return None
        ids = {r["id"] for r in self.sheet_rows.values() if r["row"] in wanted}
        return wanted | {r["row"] for r in self.sheet_rows.values() if r["id"] in ids}

    def _text_wanted(self):
        """Rows chosen in «Расшифровка видео…» (with every row of their videos), or None for every row."""
        return self._rows_of_videos(self.text_spec)

    def _work_rows(self):
        """Rows chosen for the analysis in «4K Video Downloader+» (with every row of their videos), or None for every
        row. Without the table no file has a row: then every file is worked on."""
        return self._rows_of_videos(self.work_spec) if self.sheet_cfg.get("url") else None

    @staticmethod
    def _in_work(it, wanted):
        """Whether the program works on this file by itself: True; False, its row is not among the rows chosen for
        the analysis; None, its row is not known yet. Files added only for their transcript always."""
        if wanted is None or it.get("text_only"):
            return True
        if not it.get("row"):
            return None
        return it["row"] in wanted

    def _auto_analyze(self, fid, wanted):
        """Analyses a file the program takes up by itself (from the downloads folder, after a restart, once its row
        is known) when it is in the rows chosen for the analysis; otherwise the file waits and says why."""
        it = self.items[fid]
        if it.get("skip") or it.get("text_only") or it["result"] is not None or fid in self._analysis_pending:
            return False
        inside = self._in_work(it, wanted)
        if inside:
            self._queue_analysis(fid)
            return True
        it["status"] = OUT_OF_ROWS if inside is False else WAIT_ROW
        self._refresh_row(fid)
        return False

    def _apply_work_rows(self):
        """Other rows chosen for the analysis, or files got their rows: work queued for files outside the rows is
        taken back (a running analysis finishes), waiting files inside them start."""
        wanted = self._work_rows()
        back = set()
        for fid, kind in self.pool.remove({f for f, it in self.items.items() if self._in_work(it, wanted) is not True}):
            {"analyze": self._analysis_pending, "dialogue": self._dialogue_pending,
             "transcribe": self._text_pending}.get(kind, set()).discard(fid)
            back.add(fid)
        for fid, it in self.items.items():
            if it["result"] is None and not it.get("text_only") and (fid in back or it["status"] in (WAIT_ROW, OUT_OF_ROWS)):
                self._auto_analyze(fid, wanted)
            elif fid in back:
                self._refresh_row(fid)
        self._check_dialogues()
        self._check_words()
        self._check_texts()
        self._maybe_idle(keep_text=True)

    def set_work_rows(self, spec):
        """Only files of these rows are analysed, transcribed and cut by the program itself; "" = every row."""
        self.work_spec = (spec or "").strip()
        self.qs.setValue("work_rows", self.work_spec)
        self._update_title()
        self._apply_work_rows()
        self._save_session()
        self.status_text.setText(f"Анализируются только строки {self.work_spec}: файлы из других строк ждут "
                                 f"(«{OUT_OF_ROWS}»)." if self.work_spec else "Анализируются все строки.")

    def _update_title(self):
        spec = (getattr(self, "work_spec", "") or "").strip()
        name = f"{self.project['name']} — " if self.project["id"] else ""
        self.setWindowTitle(f"VidAudCont {__version__} — {name}" + (f"анализ только строк {spec}" if spec
                                                                     else "вырезка пауз, музыки и лишнего"))

    # ------------------------------------------------------------------ projects
    def switch_project(self, pid):
        """Closes this window (the list is saved, the work stops) and opens the project's own."""
        if pid == self.project["id"]:
            return
        busy = len(self._analysis_pending) + len(self._text_pending)
        if busy and QMessageBox.question(
                self, "Другой проект", f"Сейчас в работе файлов: {busy}. Работа остановится и продолжится, когда "
                "вы вернётесь в этот проект. Переключиться?") != QMessageBox.Yes:
            self._mark_project()
            return
        _base_settings().setValue("project", pid)
        self.switch_to = pid
        self.close()

    def _mark_project(self):
        for a in self.project_button.menu().actions():
            if a.isCheckable():
                a.setChecked(a.text().startswith(self.project["name"] + "  ("))

    def new_project(self):
        dlg = ProjectDialog(self, self.project["name"] if self.sheet_cfg.get("url") else None)
        if not dlg.exec():
            return
        name, language = dlg.values()
        entry = add_project(name or ("Испанский" if language == "es" else "Новый проект"), language)
        if dlg.same_sheet.isChecked():  # the connection as it is: setting it up again would change the key
            QSettings("VidAudCont", "VidAudCont-" + entry["id"]).setValue("sheet", json.dumps(self.sheet_cfg))
        self.switch_project(entry["id"])

    def rename_this_project(self):
        from PySide6.QtWidgets import QInputDialog
        name, ok = QInputDialog.getText(self, "Название проекта", "Название:", text=self.project["name"])
        if ok and name.strip():
            rename_project(self.project["id"], name)
            self.project["name"] = name.strip()
            self.project_button.setText("Проект: " + self.project["name"] + " ▾")
            self._update_title()

    def _check_texts(self):
        """Every video with a row (of the chosen rows) is transcribed, fitting or not; the second copy of a video
        is not."""
        if not self._text_cfg():
            return
        wanted, work = self._text_wanted(), self._work_rows()
        with_text = bool(word_list(self.settings.words))  # the analysis transcribes the whole recording
        for fid, it in self.items.items():
            if it.get("full_text") is not None or fid in self._text_pending or not it.get("row"):
                continue
            if "повтор" in (it.get("skip") or "") or (wanted is not None and it["row"] not in wanted):
                continue
            if self._in_work(it, work) is not True or (with_text and fid in self._analysis_pending):
                continue
            segs = (it.get("result") or {}).get("segments")
            self._text_pending.add(fid)
            self.pool.add(fid, it["path"], asdict(self.settings), kind="transcribe",
                          extra={"segments": segs, "words": self._needs_words(it)})
            self._refresh_row(fid)
            self.progress.setVisible(True)

    def _flush_texts(self):
        """Writes finished transcripts to their sheet, a batch at a time."""
        cfg = self._text_cfg()
        if not cfg or self._texts_in_flight:
            return
        todo = [fid for fid, it in self.items.items()
                if it.get("full_text") is not None and not it.get("text_written") and it.get("row")
                and self.sheet_rows.get(it["row"])][:TEXTS_PER_WRITE]
        if not todo:
            return
        if (self.sheet_version or 0) >= TEXTS_VERSION:  # one after another, one row per video: see the script
            updates = []
            for fid in todo:
                it = self.items[fid]
                vid = self.sheet_rows[it["row"]]["id"]
                text = it["full_text"] or "(речи не найдено)"
                updates.append({"id": vid, "link": clean_link(vid),  # about 50 minutes of speech per cell: then C, D…
                                "parts": [text[i:i + CELL_MAX] for i in range(0, len(text), CELL_MAX)]})
            self._texts_in_flight = set(todo)
            self.net.add(0, "texts", {"cfg": cfg, "append": updates, "fids": todo})
            self.progress.setVisible(True)
            return
        # an older script in the table: the text goes to the row of the video's link in the main sheet
        rows_of = {}  # a video standing in several rows gets its text in each of them
        for r in self.sheet_rows.values():
            rows_of.setdefault(r["id"], []).append(r["row"])
        updates, more = [], {}  # more: pair of columns (C+D, E+F, …) -> updates for texts longer than a cell
        for fid in todo:
            it = self.items[fid]
            vid = self.sheet_rows[it["row"]]["id"]
            text = it["full_text"] or "(речи не найдено)"
            parts = [text[i:i + CELL_MAX] for i in range(0, len(text), CELL_MAX)]
            for row in sorted(set(rows_of.get(vid, [])) | {it["row"]}):
                updates.append({"row": row, "cuts": clean_link(vid), "note": parts[0]})
                for k in range(1, len(parts), 2):  # about 50 minutes of speech per cell: the rest goes on to C, D, …
                    more.setdefault(k, []).append({"row": row, "cuts": parts[k],
                                                   "note": parts[k + 1] if k + 1 < len(parts) else None})
        for k, ups in sorted(more.items()):  # queued first: done by the time the A/B batch reports back
            first = col_letter(k + 2)
            self.net.add(0, "texts", {"cfg": dict(cfg, cuts_col=first, note_col=col_letter(k + 3)), "updates": ups,
                                      "fids": []})
        self._texts_in_flight = set(todo)
        self.net.add(0, "texts", {"cfg": cfg, "updates": updates, "fids": todo})
        self.progress.setVisible(True)

    def _check_dialogues(self):
        """Files analysed before the conversation check existed, or while it was turned off, get only that check
        (seconds, not a new analysis)."""
        if not self.settings.dialogue:
            return
        wanted = self._work_rows()
        for fid, it in self.items.items():
            res = it.get("result")
            if res and res.get("dialogue") is None and res.get("segments") is not None and fid not in self._dialogue_pending \
                    and not it.get("skip") and self._in_work(it, wanted) is True:
                self._dialogue_pending.add(fid)
                self.pool.add(fid, it["path"], asdict(self.settings), kind="dialogue",
                              extra={"segments": res["segments"]})
                self.progress.setVisible(True)

    def _words_done(self, res):
        """The phrases with the listed words are among the file's cuts (or no words are listed)."""
        entries = word_list(self.settings.words)
        w = res.get("words") or {"list": [], "phrase": self.settings.words_phrase}
        return w["list"] == entries and (not entries or w.get("phrase") == self.settings.words_phrase)

    def _needs_words(self, it):
        """An analysed file not cut yet whose timecodes lack the phrases with the listed words (unless edited by hand)."""
        res = it.get("result")
        return bool(res and not it.get("cut") and not it.get("skip") and it["text"] is None
                    and not self._words_done(res))

    def _apply_words(self, fid, times=None):
        """The file's cuts again with the phrases of the listed words, found in its word times (kept since its
        transcription). False: the file has no word times stored, it needs a transcription."""
        it = self.items[fid]
        res = it["result"]
        entries = word_list(self.settings.words)
        if entries and times is None:
            times = self._load_words(it)
            if times is None:
                return False
        found = find_phrases(times, entries, res["duration"], self.settings.words_phrase) if entries else []
        res["words"] = {"list": entries, "phrase": self.settings.words_phrase, "found": found}
        self._recompute_cuts(it)
        self._refresh_row(fid)
        if fid == self.current:
            self._show_details(fid)
        self._save_session()
        return True

    def _recompute_cuts(self, it):
        """The file's cuts again: the sound rules' cuts with the layers on top (quiet background music from the music
        probability kept with the analysis, phrases with the listed words found before)."""
        res = it["result"]
        base = res.setdefault("base_cuts", res["cuts"])
        lang = res.get("language")
        if lang and lang.get("pieces") is not None:  # the English stretches again: their settings may have changed
            times = self._load_words(it) if (self.settings.english_cut and lang.get("pieces")) else None
            found, summary = language_check(lang["pieces"], self.settings, times)
            lang.update(summary, found=found, english_unfit=self.settings.english_unfit, params=self._lang_params())
        res["cuts"], bg, share = final_cuts(base, res["duration"], self.settings, res.get("music_per_second"),
                                            res.get("segments"), (res.get("words") or {}).get("found") or [],
                                            (lang or {}).get("found") or [])
        res["timecodes"] = format_cuts([(c["start"], c["end"]) for c in res["cuts"]], res["duration"])
        res["bg_music"] = {"thr": self.settings.bg_music_thr if self.settings.bg_music else None, "found": bg,
                           "share": share}

    def _lang_params(self):
        st = self.settings
        return [st.english_cut, st.english_min, st.english_unfit]

    def _check_language(self):
        """Other English settings: files not cut yet get their English cuts and verdict again (no new analysis)."""
        changed = 0
        for fid, it in self.items.items():
            res = it.get("result") or {}
            lang = res.get("language")
            if it.get("cut") or not lang or lang.get("params") == self._lang_params():
                continue
            before = res.get("timecodes")
            self._recompute_cuts(it)
            changed += res["timecodes"] != before
            self._refresh_row(fid)
            if fid == self.current:
                self._show_details(fid)
        if changed:
            self._save_session()
        return changed

    def _music_done(self, res):
        return "bg_music" in res and res["bg_music"].get("thr") == \
            (self.settings.bg_music_thr if self.settings.bg_music else None)

    def _check_music(self):
        """Quiet background music found again in every analysed file from the music probability kept with its
        analysis (no new analysis): files not cut yet get their timecodes again, cut ones whose timecodes change are
        to be cut again («Вырезать все» does it)."""
        changed, recut = 0, 0
        for fid, it in self.items.items():
            res = it.get("result")
            if not res or self._music_done(res):
                continue
            before = res.get("timecodes")
            self._recompute_cuts(it)
            if res["timecodes"] != before:
                changed += 1
            cut = it.get("cut")
            if cut and it["text"] is None and not it.get("recut") and res["timecodes"] != cut.get("timecodes") \
                    and (res.get("bg_music") or {}).get("found"):
                it["recut"] = True
                it["status"] = self._proper_status(it)
                recut += 1
            self._refresh_row(fid)
            if fid == self.current:
                self._show_details(fid)
        if changed or recut:
            self._save_session()
            log_event(f"фоновая музыка пересчитана: таймкоды изменились у {changed}, перерезать {recut}")
            self.status_text.setText(f"Фоновая музыка под речью: таймкоды пересчитаны у {changed} файлов" + (
                f"; уже вырезанных, которые нужно перерезать: {recut} — нажмите «Вырезать все»." if recut else "."))
        return changed, recut

    def _check_words(self):
        """Files analysed before these words were looked for, not cut yet: the words are found again in the word times
        kept from their transcription, or the file gets a transcription (not a new analysis)."""
        wanted = self._work_rows()
        for fid, it in self.items.items():
            if not self._needs_words(it) or fid in self._text_pending or self._in_work(it, wanted) is not True \
                    or self._apply_words(fid):
                continue
            self._text_pending.add(fid)
            self.pool.add(fid, it["path"], asdict(self.settings), kind="transcribe",
                          extra={"segments": it["result"].get("segments"), "words": True})
            self._refresh_row(fid)
            self.progress.setVisible(True)

    def _configure_pool(self):
        """Several files at once: the processor threads from the settings are shared between them."""
        n, each = self.pool.configure(self.settings.threads or default_threads())
        log_event(f"анализ: файлов одновременно {n}, потоков на файл {each}")

    def _resume(self):
        """Work left from the previous run goes on by itself: files without analysis, rows not found yet."""
        if self.watch_action != "add":
            wanted = self._work_rows()
            for fid, it in self.items.items():
                if it["result"] is None and it["status"] == "ожидает анализа":
                    self._auto_analyze(fid, wanted)
        self._check_music()
        self._check_dialogues()
        self._check_words()
        self._check_texts()
        self.text_timer.start(3000)
        if self.sheet_cfg.get("url") and any(not it.get("row") and it.get("row_how") != "вручную"
                                             for it in self.items.values()):
            self.find_rows(quiet=True)
        if any(it.get("log_pending") for it in self.items.values()):
            self._after_fresh_rows(lambda: self.log_timer.start(1000))  # their rows' links come with the table
        self._start_links_watch()
        self._auto_cut_soon()

    def cut_current(self):
        it = self.items.get(self.current)
        if not it:
            return
        dur = (it["result"] or {}).get("duration")
        if dur is None:
            try:
                dur = cutter.probe(it["path"])["duration"]
            except Exception as e:
                QMessageBox.warning(self, "Ошибка", str(e))
                return
        try:
            cuts = parse(self.tc_edit.toPlainText(), dur)
        except ValueError as e:
            QMessageBox.warning(self, "Таймкоды", str(e))
            return
        if not cuts and not it.get("row"):
            QMessageBox.information(self, "Вырезать", "Вырезать нечего — в поле нет таймкодов (или «good»).")
            return
        mode = self.mode.currentData() if it.get("has_video") else None
        fid, tc = self.current, format_cuts(cuts, dur)
        if it.get("row"):
            self._after_fresh_rows(lambda: self._queue_cut(fid, cuts, tc, mode))
        else:
            self._queue_cut(fid, cuts, tc, mode)

    # ------------------------------------------------------------------ Google Sheet
    def open_sheet(self):
        cfg = dict(self.sheet_cfg)
        if self.settings.language != "en":  # the Spanish table: finished videos to "Sheet", rejected to "Брак"
            for k, v in (("done_sheet", "Sheet"), ("reject_sheet", "Брак"), ("watch_links", True),
                         ("link_col", "A"), ("cuts_col", "B"), ("note_col", "C")):
                cfg.setdefault(k, v)
        dlg = SheetDialog(cfg, self)
        if dlg.exec():
            self.sheet_cfg = dlg.values()
            self.qs.setValue("sheet", json.dumps(self.sheet_cfg))
            self._start_links_watch()
            self._check_texts()
            self.text_timer.start(3000)
            if self.sheet_cfg.get("url") and self.items:
                self.find_rows()

    def find_rows(self, quiet=False):
        if not self.sheet_cfg.get("url"):
            if not quiet:
                QMessageBox.information(self, "Таблица", "Сначала подключите таблицу: кнопка «Таблица…».")
            return
        if self._match_queued:
            return
        wait = MATCH_EVERY - (time.monotonic() - self._match_last)
        if quiet and wait > 0:  # files keep arriving from the downloader: one search for all of them
            if not self.match_timer.isActive():
                self.match_timer.start(int(wait * 1000))
            return
        self.match_timer.stop()
        self._match_queued, self._match_quiet, self._match_last = True, quiet, time.monotonic()
        paths = [it["path"] for it in self.items.values()  # started by itself: only files still without a row
                 if it.get("row_how") != "вручную" and not (quiet and it.get("row"))]
        if not paths:
            self._match_queued = False
            return
        durations = {it["path"]: it["result"]["duration"] for it in self.items.values() if it.get("result")}
        self.net.add(0, "match", {"cfg": self.sheet_cfg, "paths": paths, "lang": self.sheet_cfg.get("lang", "ru"),
                                  "cache_path": os.path.join(app_data_dir(), "titles.json"),
                                  "durations": {p: durations[p] for p in paths if p in durations}})
        self.progress.setVisible(True)
        self.status_text.setText("Ищу строки таблицы для файлов…")

    def _apply_matches(self, res):
        self.sheet_rows = {r["row"]: r for r in res["rows"]}
        self.sheet_version = res.get("version")
        by_path = {it["path"]: fid for fid, it in self.items.items()}
        for path in res["matches"]:
            if path in by_path:
                self.items[by_path[path]]["_match_tried"] = True
        found, changed, cut_wrong = 0, [], []
        for path, (row, how) in res["matches"].items():
            fid = by_path.get(path)
            if fid is None or self.items[fid].get("row_how") == "вручную":
                continue
            it = self.items[fid]
            old = it.get("row")
            it["row"], it["row_how"] = row, how
            found += row is not None
            if old and old != row:  # checked again (by the file's length): its row was another video's
                changed.append(fid)
                log_event(f"строка исправлена: {os.path.basename(path)}: {old} -> {row or 'не найдена'} ({how})")
                if it.get("cut") and it["cut"].get("output"):
                    cut_wrong.append((fid, old, row))
            self._refresh_row(fid)
        missing = [os.path.basename(p) for p, (row, _) in res["matches"].items() if row is None]
        skipped = self._mark_skips()
        self._save_session()
        self._apply_work_rows()  # files that waited for their row start if it is among the chosen ones
        if self._downloader_dialog is not None:
            self._downloader_dialog.set_have_ids(self._have_ids())
        msg = f"Строки найдены для {found} из {len(res['matches'])} файлов."
        if skipped:
            msg += f" Пропускаются (красная строка или повтор): {skipped}."
        if changed:
            msg += f" Исправлено строк (не совпала длительность): {len(changed)}."
        if missing:
            msg += f" Не найдены: {len(missing)} — укажите номер вручную (двойной щелчок в колонке «Строка»)."
        self.status_text.setText(msg)
        if cut_wrong and not self._match_quiet:
            names = [f"{os.path.basename(self.items[f]['cut']['output'])} — {os.path.basename(self.items[f]['path'])}: "
                     f"это видео строки {new}" if new else
                     f"{os.path.basename(self.items[f]['cut']['output'])} — {os.path.basename(self.items[f]['path'])}: "
                     f"его строка не найдена" for f, _, new in cut_wrong]
            box = QMessageBox(QMessageBox.Information, "Найти строки",
                              f"Уже вырезаны под неверным номером строки: {len(cut_wrong)}. Их таймкоды записаны в "
                              "строку с этим номером. Правильные строки теперь в списке программы.\n\n"
                              + "\n".join(names[:15]) + ("\n…" if len(names) > 15 else ""), parent=self)
            box.open()

    def _mark_skips(self):
        """Files the table says to leave alone: their row is marked red, or another file is the same video
        (a second download "… (1).m4a", or the same video in another row). Returns how many are skipped."""
        if not self.sheet_rows:
            return 0
        first = first_rows(self.sheet_rows.values())

        def rank(fid):  # the copy to keep: already cut, already analysed, not a "(1)" copy, added first
            it = self.items[fid]
            copy = bool(re.search(r" \(\d+\)$", os.path.splitext(os.path.basename(it["path"]))[0]))
            return not it.get("cut"), it.get("result") is None, copy, fid

        kept, skipped, twice = {}, 0, []
        for fid in sorted(self.items, key=rank):
            it = self.items[fid]
            info = self.sheet_rows.get(it.get("row")) if it.get("row") else None
            reason = None
            if info is not None:
                if row_marked_red(info) or row_marked_red(self.sheet_rows.get(first.get(info["id"]), {})):
                    reason = "строка отмечена красным"
                elif info["id"] in kept:
                    other = self.items[kept[info["id"]]]["path"]
                    if norm_path(other) == norm_path(it["path"]):  # the very same file listed twice
                        twice.append(fid)
                        continue
                    reason = f"повтор: это же видео (строка {info['row']}) — файл {os.path.basename(other)}"
                else:
                    kept[info["id"]] = fid
            skipped += reason is not None
            if reason == it.get("skip"):
                continue
            if reason:
                it["skip"] = reason
                if it["result"] is None:
                    self.pool.drop(fid)
                    it["status"] = "пропущен: " + ("красная строка" if "красным" in reason else "повтор")
            else:
                it.pop("skip", None)
                self.pool.skip.discard(fid)
                if it["result"] is None and it["status"].startswith("пропущен"):
                    if it.get("text_only"):
                        it["status"] = "только расшифровка"
                    else:
                        it["status"] = "ожидает анализа"
                        if self.watch_action != "add":
                            self._auto_analyze(fid, self._work_rows())
            self._refresh_row(fid)
            if fid == self.current:
                self._show_details(fid)
        for fid in twice:  # keep one entry per file: the one that got further stays
            self.pool.drop(fid)
            self.items.pop(fid, None)
            r = self._row_of(fid)
            if r >= 0:
                self.table.removeRow(r)
        if twice:
            log_event(f"убраны записи одного и того же файла: {len(twice)}")
            self._save_session()
        return skipped

    def _pending_match_paths(self):
        return [it["path"] for it in self.items.values() if it.get("row") is None and it.get("row_how") != "вручную"
                and not it.get("_match_tried")]

    def open_name_check(self):
        if not self.sheet_cfg.get("url"):
            QMessageBox.information(self, "Проверка имён", "Сначала подключите таблицу: кнопка «Таблица…».")
            return
        folder = self.qs.value("names_dir", "") or ""
        if not os.path.isdir(folder):
            base = self.extra.get("out_dir") or (os.path.join(self.watch_dir, "готово") if self.watch_dir else "")
            folder = base if os.path.isdir(base) else self.watch_dir
        self._names_dialog = NameCheckDialog(self, folder)
        self._names_dialog.exec()
        self._names_dialog = None

    def check_names(self, folder):
        self.qs.setValue("names_dir", folder)
        sources = {norm_path(it["cut"]["output"]): it["path"] for it in self.items.values()
                   if (it.get("cut") or {}).get("output")}
        self.net.add(0, "names", {"cfg": self.sheet_cfg, "folder": folder, "sources": sources,
                                  "lang": self.sheet_cfg.get("lang", "ru"),
                                  "cache_path": os.path.join(app_data_dir(), "titles.json")})
        self.progress.setVisible(True)

    def apply_renames(self, folder, plan):
        """Renames the files and keeps the program's list pointing at them."""
        done = naming.rename(folder, plan)
        moved = {norm_path(a): b for a, b in done}
        for fid, it in self.items.items():
            if norm_path(it["path"]) in moved:
                new = moved[norm_path(it["path"])]
                for name in (self._text_file, self._words_file):  # kept under the file's new name
                    try:
                        os.replace(name(it["path"]), name(new))
                    except OSError:
                        pass
                it["path"] = new
                self.table.item(self._row_of(fid), C_FILE).setText(os.path.basename(it["path"]))
            if (it.get("cut") or {}).get("output") and norm_path(it["cut"]["output"]) in moved:
                it["cut"]["output"] = moved[norm_path(it["cut"]["output"])]
            self._refresh_row(fid)
        self._remember_seen([b for _, b in done])
        self._save_session()
        log_event(f"переименовано по строкам таблицы: {len(done)} в {folder}")
        self.status_text.setText(f"Переименовано файлов: {len(done)}.")
        return done

    def open_transcription(self):
        if not self._text_cfg():
            QMessageBox.information(self, "Расшифровка", "Сначала создайте в таблице лист для расшифровок и впишите его "
                                    "имя в «Таблица…» → «Лист для расшифровок».")
            return
        self._after_fresh_rows(lambda: self._after_text_rows(self._show_transcription))  # also learns the version

    def _show_transcription(self):
        folder = self.text_dir or (os.path.join(self.watch_dir, "для расшифровки") if self.watch_dir else "")
        dlg = TranscriptionDialog(self, list(self.sheet_rows.values()), self.text_done_rows, self._have_ids(),
                                  self.sheet_cfg.get("text_sheet", ""), self.text_spec, folder, True)
        self._downloader_dialog = dlg
        ok = dlg.exec()
        self._downloader_dialog = None
        if not ok:
            return
        self.text_spec, self.text_dir, self.text_watching = dlg.values()
        self.qs.setValue("text_rows", self.text_spec)
        self.qs.setValue("text_dir", self.text_dir)
        self.qs.setValue("text_watching", "true" if self.text_watching else "false")
        if self.text_dir and self.text_watching:
            os.makedirs(self.text_dir, exist_ok=True)
        if self.text_watcher.folder != self.text_dir:
            self.text_watcher = FolderWatcher(self.text_dir)
        self._update_watch_timer()
        self._check_texts()
        self.text_timer.start(3000)
        self.status_text.setText("Расшифровка: " + (f"строки {self.text_spec}" if self.text_spec else "все строки")
                                 + (f"; слежу за папкой {self.text_dir}" if self.text_watching and self.text_dir else ""))

    def _after_text_rows(self, then):
        """Which rows of the transcripts sheet have a text already (column A holds the link once it is written)."""
        self._text_rows_then = then
        self.net.add(0, "text_rows", {"cfg": dict(self._text_cfg(), link_col="A", cuts_col="A", note_col="A")})
        self.progress.setVisible(True)
        self.status_text.setText("Читаю лист расшифровок…")

    def _have_ids(self):
        return {self.sheet_rows[it["row"]]["id"] for it in self.items.values()
                if it.get("row") in self.sheet_rows and "повтор" not in (it.get("skip") or "")}

    def compact_texts(self):
        if (self.sheet_version or 0) < TEXTS_VERSION:
            msg = ("Для этого нужен новый код скрипта в таблице: «Таблица…» → «Скопировать код для Google» → замените код "
                   "в Apps Script → «Управление развёртываниями» → «Новая версия».")
            if self._downloader_dialog is not None and hasattr(self._downloader_dialog, "compacted"):
                self._downloader_dialog.compacted(msg)
            return
        self.net.add(0, "compact", {"cfg": self._text_cfg()})
        self.progress.setVisible(True)

    def add_text_files(self, folder):
        """Files already downloaded, for the transcripts only. Returns how many were new to the list."""
        before = len(self.items)
        self.add_paths([folder], text_only=True)
        added = len(self.items) - before
        if added:
            self.find_rows(quiet=False)
        return added

    def open_downloader(self):
        if self.sheet_cfg.get("url"):
            self._after_fresh_rows(self._show_downloader)
        elif QMessageBox.question(self, "4K Video Downloader+", "Таблица не подключена — список ссылок не составить. "
                                  "Настроить только папку загрузок?") == QMessageBox.Yes:
            self._show_downloader()

    def _show_downloader(self):
        rows = list(self.sheet_rows.values()) if self.sheet_cfg.get("url") else []
        have = {it["row"] for it in self.items.values() if it.get("row")}
        dlg = DownloaderDialog(rows, have, self.watch_dir, self.watching, self.watch_action, self,
                               script_version=self.sheet_version or SCRIPT_VERSION, work_spec=self.work_spec)
        if dlg.exec():
            marks = dlg.repeats_to_mark()
            if marks:
                self.net.add(0, "sheet", {"cfg": self.sheet_cfg, "updates": marks})
                self.progress.setVisible(True)
            self.watch_dir, self.watching, self.watch_action, work = dlg.values()
            self.qs.setValue("watch_dir", self.watch_dir)
            self.qs.setValue("watching", "true" if self.watching else "false")
            self.qs.setValue("watch_action", self.watch_action)
            if self.watcher.folder != self.watch_dir:
                self.watcher = FolderWatcher(self.watch_dir)
            self._update_watch_timer()
            if self.watching and self.watch_dir:
                self.status_text.setText(f"Слежу за папкой: {self.watch_dir}")
            if work != self.work_spec:
                self.set_work_rows(work)

    def _watched(self):
        """(watcher, what to do with its new files) for each folder being watched."""
        out = []
        if self.watching and self.watch_dir:
            out.append((self.watcher, self.watch_action))
        if self.text_watching and self.text_dir and norm_path(self.text_dir) != norm_path(self.watch_dir or "."):
            out.append((self.text_watcher, "text"))
        return out

    def _update_watch_timer(self):
        if self._watched():
            self.watch_timer.start()
            self._scan_watch()
        else:
            self.watch_timer.stop()

    def _scan_watch(self):
        """Looks at the downloads folder in a background thread: opening each new file takes a moment."""
        if self._scanning:
            return
        self._scanning = True
        known = {it["path"] for it in self.items.values()}
        known |= {it["cut"]["output"] for it in self.items.values() if (it.get("cut") or {}).get("output")}
        known |= set(self.seen)  # taken before: removed from the list since, or the list was lost
        watched = self._watched()
        if not watched:
            self._scanning = False
            return

        def look():
            found = []
            for watcher, action in watched:
                try:
                    found.append((watcher.scan(known), action))
                except Exception as e:  # a folder that went away, no access…: try again next time
                    log_event(f"папка загрузок: {e}")
            try:
                self.watch_found.emit(found)
            except RuntimeError:  # the window is already closed
                pass
        threading.Thread(target=look, daemon=True, name="watch-folder").start()

    def _on_watch_found(self, found):
        self._scanning = False
        if found and not isinstance(found[0], tuple):  # a plain list: the usual folder
            found = [(found, self.watch_action)]
        for new, action in found:
            if not new:
                continue
            before = set(self.items)
            self.add_paths(new, text_only=action == "text")
            added = [fid for fid in self.items if fid not in before]
            log_event(f"из папки загрузок добавлено: {len(added)} ({action})")
            wanted = self._work_rows()
            if action == "analyze":
                for fid in added:
                    self._auto_analyze(fid, wanted)
            started = {"analyze": " — анализ запущен" if wanted is None else
                       f" — анализируются только строки {self.work_spec}, ищу строки файлов",
                       "text": " — только расшифровка"}
            self.status_text.setText(f"Из папки загрузок добавлено файлов: {len(added)}" + (
                started.get(action, "") if added else ""))

    def _cuts_for(self, it):
        """(cuts, canonical timecode string) for a file, from the edited field or the analysis."""
        dur = it["result"]["duration"]
        text = it["text"] if it["text"] is not None else it["result"]["timecodes"]
        cuts = parse(text, dur)
        return cuts, format_cuts(cuts, dur)

    def _sheet_update(self, it, tc):
        """What to write for this file (respecting existing cells), or None."""
        if not (self.sheet_cfg.get("url") and it.get("row")):
            return None
        upd = {"row": it["row"]}
        old = self.sheet_rows.get(it["row"], {})
        mine = ((it.get("cut") or {}).get("timecodes") or "").strip()  # written by the program when it cut the file
        have = (old.get("cuts") or "").strip()
        if self.sheet_cfg.get("overwrite") or not have or have == tc or (mine and have == mine):
            upd["cuts"] = tc
        why = suitability(it["result"] or {}, self.settings.dialogue)
        if self.sheet_cfg.get("write_note", True) and why and not (old.get("note") or "").strip():
            upd["note"] = " + ".join(why)
        return upd if len(upd) > 1 else None

    def _row_output(self, it, ext):
        """<row><ext> in the results folder; a name another file has, or will have once its queued cut is done, gets
        " (2)", " (3)"…"""
        folder = self.extra.get("out_dir") or os.path.join(os.path.dirname(it["path"]), "готово")
        own = norm_path((it.get("cut") or {}).get("output") or ".")
        taken = {norm_path(p) for p in self._cut_outputs.values()}
        out, n = os.path.join(folder, f"{it['row']}{ext}"), 2
        while (os.path.exists(out) or norm_path(out) in taken) and norm_path(out) != own:
            out = os.path.join(folder, f"{it['row']} ({n}){ext}")
            n += 1
        return out

    def _remember_written(self, upd):
        row = self.sheet_rows.setdefault(upd["row"], {"row": upd["row"], "link": "", "cuts": "", "note": ""})
        for k in ("cuts", "note"):
            if k in upd:
                row[k] = upd[k]

    def _auto_cut_soon(self):
        if self.settings.auto_cut and self.sheet_cfg.get("url"):
            self.auto_timer.start()

    def cut_all(self, auto=False):
        """auto: started by itself after an analysis (auto_cut) — no questions; files cut or noted already, or on
        their way, are left alone, and so are files whose table write failed (the next «Вырезать все» does them)."""
        if auto and not (self.settings.auto_cut and self.sheet_cfg.get("url")):
            return
        todo, no_row, bad, unfit, unchecked, skipped = [], [], [], [], [], []
        wanted, outside = self._work_rows(), 0
        for r in range(self.table.rowCount()):
            fid = self.table.item(r, C_FILE).data(Qt.UserRole)
            it = self.items[fid]
            if fid in self._cut_outputs or fid in self._noting:  # on its way already
                continue
            if not it["result"] or (it.get("cut") and not it.get("recut") and
                                    (it["status"].startswith("вырезано") or
                                     self._proper_status(it).startswith("вырезано") and it["text"] is None)):
                continue
            if it.get("skip"):
                skipped.append(os.path.basename(it["path"]))
                continue
            if self._in_work(it, wanted) is False:
                outside += 1
                continue
            try:
                cuts, tc = self._cuts_for(it)
            except ValueError as e:
                bad.append(f"{os.path.basename(it['path'])}: {e}")
                continue
            if not it.get("row"):
                no_row.append(os.path.basename(it["path"]))
                if self.sheet_cfg.get("url"):  # they wait for their row: cut as "name_cut" they would be lost
                    continue
            if self._needs_words(it):  # its timecodes get the phrases with the listed words first
                unchecked.append(os.path.basename(it["path"]))
                continue
            if self.settings.only_suitable:
                why = suitability(it["result"], self.settings.dialogue)
                if why is None and self.settings.dialogue:
                    unchecked.append(os.path.basename(it["path"]))
                    continue
                if why:
                    if not it.get("noted"):
                        unfit.append((fid, tc, why))
                    continue
            todo.append((fid, cuts, tc))
        unwritten = self._unwritten() if self.sheet_cfg.get("url") and not auto else []
        if auto:
            if todo or unfit:
                log_event(f"вырезка сама: {len(todo)} подходят, {len(unfit)} не подходят")
                self._after_fresh_rows(lambda: self._start_cuts(todo, [], unfit))
            return
        if not todo and not unwritten and not unfit:
            text = "Нет проанализированных файлов, которые ещё не вырезаны."
            if no_row:
                text = (f"У всех проанализированных файлов ({len(no_row)}) пока нет номера строки таблицы. "
                        "Нажмите «Найти строки» или впишите номер двойным щелчком в колонке «Строка».")
            if outside:
                text += (f"\n\nВне выбранных строк ({self.work_spec}): {outside} — не вырезаются. Строки выбираются "
                         "в «4K Video Downloader+».")
            QMessageBox.information(self, "Вырезать все", text)
            return
        with_row = sum(1 for fid, _, _ in todo if self.items[fid].get("row"))
        text = f"Будет обработано файлов: {len(todo)}.\n\n" if todo else ""
        again = sum(1 for fid, _, _ in todo if self.items[fid].get("recut"))
        if again:
            text += (f"Из них перерезать заново (найдена фоновая музыка): {again} — прежние файлы с тем же именем "
                     "заменятся, таймкоды в таблице обновятся.\n\n")
        if with_row:
            text += (f"{with_row} получат имя по номеру строки (например «{self.items[todo[0][0]].get('row') or 80}.m4a»)"
                     f" в папке «{self.extra.get('out_dir') or 'готово'}»")
            text += " и таймкоды будут записаны в таблицу.\n" if self.sheet_cfg.get("url") else ".\n"
        if no_row:
            text += (f"\nБез номера строки ({len(no_row)}) — " +
                     ("пока не вырезаются. Нажмите «Найти строки» или впишите номер вручную двойным щелчком в "
                      "колонке «Строка»" if self.sheet_cfg.get("url") else "сохранятся как «имя_cut»") + ":\n  " +
                     "\n  ".join(no_row[:8]) + ("\n  …" if len(no_row) > 8 else "") + "\n")
        if unfit:
            names = [f"{os.path.basename(self.items[f]['path'])} — {', '.join(w).lower()}" for f, _, w in unfit]
            text += (f"\nНе подходят ({len(unfit)}) — не вырезаются" + (", причина запишется в колонку E"
                     if self.sheet_cfg.get("url") else "") + ":\n  " + "\n  ".join(names[:8])
                     + ("\n  …" if len(names) > 8 else "") + "\n")
        if unchecked:
            text += (f"\nЕщё проверяются ({len(unchecked)}): разговор ли это, нет ли слов из списка — вырежутся при "
                     "следующем нажатии, если подойдут.\n")
        if skipped:
            text += f"\nПропускаются: строка отмечена красным или повтор ({len(skipped)}).\n"
        if outside:
            text += f"\nВне выбранных строк ({self.work_spec}): {outside} — не вырезаются.\n"
        if bad:
            text += "\nПропущены из-за ошибок в таймкодах:\n  " + "\n  ".join(bad[:5]) + "\n"
        if unwritten:
            text += (f"\nУже вырезаны, но их таймкоды не попали в таблицу: {len(unwritten)}. "
                     "Программа допишет их, не вырезая файлы заново.\n")
        text += "\nИсходные файлы не изменяются. Продолжить?"
        if QMessageBox.question(self, "Вырезать все", text.lstrip()) != QMessageBox.Yes:
            return

        self._after_fresh_rows(lambda: self._start_cuts(todo, unwritten, unfit))

    def _start_cuts(self, todo, unwritten, unfit):
        for fid, cuts, tc in todo:
            if fid in self.items and fid not in self._cut_outputs:
                self._queue_cut(fid, cuts, tc)
        self._queue_rewrite(unwritten)
        self._queue_notes([u for u in unfit if u[0] in self.items and u[0] not in self._noting])

    def _queue_notes(self, unfit):
        """Files that do not fit: not cut; their timecodes and the reason go to the table (D and E)."""
        updates, fids = [], []
        for fid, tc, why in unfit:
            it = self.items[fid]
            if it.get("cut"):  # cut before its background music was found: that file has music in it
                self._put_aside(it["cut"].get("output"))
                it["cut"], it["recut"] = None, False
            it["status"] = "не подходит"
            self._refresh_row(fid)
            upd = self._sheet_update(it, tc)
            if upd:
                updates.append(upd)
                fids.append(fid)
                self._noting.add(fid)
            else:
                it["noted"] = True
                self._want_log(fid, "reject")
        if updates:
            self.net.add(0, "sheet", {"cfg": self.sheet_cfg, "updates": updates, "noted": fids})
            self.progress.setVisible(True)
        self._save_session()

    # ------------------------------------------------------------------ sheets of finished / rejected videos
    def _want_log(self, fid, kind):
        """kind "done" (cut, onto the sheet of finished videos) or "reject" (not fitting, onto the sheet for those)."""
        it = self.items.get(fid)
        target = self.sheet_cfg.get("done_sheet" if kind == "done" else "reject_sheet")
        if not it or not target or not self.sheet_cfg.get("url") or it.get("logged") == kind:
            return
        it["log_pending"] = kind
        if not self._log_in_flight:
            self.log_timer.start(3000)

    def _cut_note(self, it):
        """"вырезано 4:48: музыка 4:20, паузы и тишина 0:28" from the analysis' cuts."""
        res, cut = it["result"] or {}, it.get("cut") or {}
        total = max(0.0, (cut.get("source_duration") or res.get("duration") or 0) - (cut.get("output_duration") or 0))
        if it["text"] is not None:
            return f"вырезано {fmt_time(total)} (таймкоды поправлены вручную)"
        by = {}
        for c in res.get("cuts") or []:
            reasons = " ".join(c.get("reasons") or [c.get("reason", "")])
            name = next((g for g, keys in CUT_GROUPS if any(k in reasons for k in keys)), "начало/конец и прочее")
            by[name] = by.get(name, 0.0) + c["end"] - c["start"]
        parts = ", ".join(f"{k} {fmt_time(v)}" for k, v in sorted(by.items(), key=lambda kv: -kv[1]) if v >= 1)
        lang = res.get("language") or {}
        extra = (f"; {LANGUAGES.get(lang['target'], lang['target'])} {lang['target_share']:.0%} речи"
                 if lang.get("target_share") is not None else "")
        return (f"вырезано {fmt_time(total)}" + (f": {parts}" if parts else "") if total >= 1 else "вырезать было нечего") \
            + extra

    def _log_entry(self, it, kind):
        info = self.sheet_rows.get(it.get("row")) if it.get("row") else None
        if not info:
            return None
        res, cut = it["result"] or {}, it.get("cut") or {}
        source = self.sheet_cfg.get("sheet") or "первый лист"
        dur = fmt_time(res.get("duration") or cut.get("source_duration") or 0)
        when = time.strftime("%Y-%m-%d %H:%M")
        if kind == "done":
            tc = cut.get("timecodes") or res.get("timecodes") or ""
            cells = [source, info["link"], tc, self._cut_note(it), str(it["row"]),
                     fmt_time(cut.get("output_duration") or 0), dur, os.path.basename(cut.get("output") or ""), when]
        else:
            why = suitability(res, self.settings.dialogue) or []
            reason = " + ".join(why) or ("ВСЯ ЗАПИСЬ ВЫРЕЗАНА" if cut.get("empty") else "")
            cells = [source, info["link"], reason, str(it["row"]), dur, when]
        return {"id": info["id"], "cells": cells}

    def _flush_log(self):
        if self._log_in_flight or not self.sheet_cfg.get("url"):
            return
        groups, fids = {}, {}
        for fid, it in self.items.items():
            kind = it.get("log_pending")
            if not kind:
                continue
            entry = self._log_entry(it, kind)
            target = self.sheet_cfg.get("done_sheet" if kind == "done" else "reject_sheet")
            if entry is None or not target:
                continue
            groups.setdefault(target, (DONE_HEADER if kind == "done" else REJECT_HEADER, []))[1].append(entry)
            fids[fid] = kind
        if not fids:
            return
        self._log_in_flight = True
        self.net.add(0, "log", {"cfg": self.sheet_cfg, "fids": fids,
                                "groups": [(t, h, e) for t, (h, e) in groups.items()]})

    # ------------------------------------------------------------------ new links in the table, for 4K
    def _poll_links(self):
        """Looks at the table now and then: rows read afresh tell which links are new (see _offer_new_links)."""
        if not (self.sheet_cfg.get("url") and self.sheet_cfg.get("watch_links")):
            self.links_timer.stop()
            return
        if self.net.pending <= 0:
            self._after_fresh_rows(lambda: None)
        if self.settings.auto_cut and self._unwritten():  # cut while the table did not answer: written now
            self._queue_rewrite(self._unwritten())

    def _offer_new_links(self):
        """New links of the watched table (no timecodes, no note, not red, not a repeat, not in the program) are put
        on the clipboard for 4K Video Downloader+, a batch at a time: the next batch once this one has arrived
        (or after LINKS_AGAIN)."""
        if not (self.sheet_cfg.get("url") and self.sheet_cfg.get("watch_links")) or not self.sheet_rows:
            return
        have = {it["row"] for it in self.items.values() if it.get("row")}
        waiting = select_links(list(self.sheet_rows.values()), 1, 10 ** 9, True, have)
        by_id = {r["row"]: r["id"] for r in self.sheet_rows.values()}
        now = time.time()
        batch = json.loads(self.qs.value("links_batch_now", "[]") or "[]")  # [[row, link, id], …] offered last
        left = [b for b in batch if b[0] not in have and any(b[0] == w[0] for w in waiting)]
        offered_at = float(self.qs.value("links_batch_time", 0) or 0)
        if left and now - offered_at < LINKS_AGAIN:
            self._show_links_notice(left, len(waiting), again=False)
            return
        fresh = []
        for row, link in waiting:
            vid = by_id.get(row)
            seen = self.offered.get(vid)
            if seen and (now - seen[0] < LINKS_AGAIN or seen[1] >= LINKS_TRIES):
                continue
            fresh.append([row, link, vid])
            if len(fresh) >= int(self.sheet_cfg.get("links_batch") or LINKS_BATCH):
                break
        if not fresh:
            self._close_links_notice()
            return
        for _, _, vid in fresh:
            self.offered[vid] = [now, (self.offered.get(vid) or [0, 0])[1] + 1]
        self.qs.setValue("offered_links", json.dumps(self.offered))
        self.qs.setValue("links_batch_now", json.dumps(fresh))
        self.qs.setValue("links_batch_time", now)
        clipboard().setText("\n".join(link for _, link, _ in fresh))
        log_event(f"новые ссылки для 4K: {len(fresh)} (строки {fresh[0][0]}–{fresh[-1][0]}), всего ждут {len(waiting)}")
        self._show_links_notice(fresh, len(waiting), again=True)
        QApplication.alert(self)

    def _show_links_notice(self, batch, waiting, again):
        rows = f"строки {batch[0][0]}–{batch[-1][0]}" if len(batch) > 1 else f"строка {batch[0][0]}"
        text = (f"<b>Новые ссылки для 4K Video Downloader+: {len(batch)}</b> ({rows}; всего ждут загрузки {waiting}).<br>"
                + ("Они уже скопированы" if again else "Скопированы раньше, ещё не скачаны")
                + " — в 4K Video Downloader+ нажмите «Вставить ссылку». Следующие программа скопирует, когда эти "
                  "скачаются.")
        self.status_text.setText(f"Новые ссылки для 4K Video Downloader+: {len(batch)} — нажмите там «Вставить ссылку».")
        if self._links_notice is None:
            box = QDialog(self)
            box.setWindowTitle("Новые ссылки")
            lay = QVBoxLayout(box)
            box.label = QLabel("")
            box.label.setWordWrap(True)
            box.label.setMinimumWidth(420)
            lay.addWidget(box.label)
            buttons = QHBoxLayout()
            again_b = QPushButton("Скопировать ещё раз")
            again_b.clicked.connect(lambda: clipboard().setText("\n".join(b[1] for b in self._links_batch)))
            close_b = QPushButton("Закрыть")
            close_b.clicked.connect(box.close)
            buttons.addStretch(1)
            buttons.addWidget(again_b)
            buttons.addWidget(close_b)
            lay.addLayout(buttons)
            box.finished.connect(lambda *_: setattr(self, "_links_notice", None))
            self._links_notice = box
        self._links_batch = batch
        self._links_notice.label.setText(text)
        self._links_notice.show()

    def _close_links_notice(self):
        box, self._links_notice = self._links_notice, None
        if box is not None:
            box.close()

    def _start_links_watch(self):
        if self.sheet_cfg.get("url") and self.sheet_cfg.get("watch_links"):
            if not self.links_timer.isActive():
                self.links_timer.start()
            QTimer.singleShot(1500, self._poll_links)
        else:
            self.links_timer.stop()
            self._close_links_notice()

    def _put_aside(self, path):
        """A result with background music in it is moved into a subfolder (not deleted)."""
        if not path or not os.path.exists(path):
            return None
        folder = os.path.join(os.path.dirname(path), MUSIC_ASIDE)
        try:
            os.makedirs(folder, exist_ok=True)
            dest, n = os.path.join(folder, os.path.basename(path)), 2
            while os.path.exists(dest):
                base, ext = os.path.splitext(os.path.basename(path))
                dest, n = os.path.join(folder, f"{base} ({n}){ext}"), n + 1
            os.replace(path, dest)
            log_event(f"с фоновой музыкой, убран в «{MUSIC_ASIDE}»: {path}")
            return dest
        except OSError as e:
            log_event(f"не удалось убрать {path}: {e!r}")
            return None

    def _after_fresh_rows(self, then):
        """Read the table again right before writing, so filled cells are never overwritten by accident. It is
        read in the background (Google can take a while to answer), and `then` goes on once it is in."""
        if not self.sheet_cfg.get("url"):
            then()
            return
        if self._rows_then is not None:  # a read is already on its way: both go on after it
            first = self._rows_then
            self._rows_then = lambda: (first(), then())
            return
        self._rows_then = then
        self.net.add(0, "rows", {"cfg": self.sheet_cfg})
        self.progress.setVisible(True)
        self.status_text.setText("Читаю таблицу…")

    def _queue_cut(self, fid, cuts, tc, mode=None):
        it = self.items[fid]
        ext = os.path.splitext(it["path"])[1].lower()
        if mode == "audio" and it.get("has_video"):
            info = cutter.probe(it["path"])
            if info["audio"]:
                ext = cutter.AUDIO_CONTAINER.get(info["audio"][0]["codec_name"], ".mka")
        mode = mode or "auto"
        if it.get("row"):
            out = self._row_output(it, ext)
        elif cuts:
            out = cutter.default_output(it["path"], ext, suffix=self.extra.get("suffix", "_cut"),
                                        out_dir=self.extra.get("out_dir") or None)
        else:
            return  # nothing to cut and no row to name it after
        upd = self._sheet_update(it, tc)
        info = self.sheet_rows.get(it.get("row")) if it.get("row") else None
        self._cut_outputs[fid] = out
        it["status"] = "в очереди на вырезание"
        self._refresh_row(fid)
        self.worker.add(fid, "cut", {"path": it["path"], "cuts": cuts, "tc": tc, "mode": mode, "out_path": out,
                                     "sheet": {"cfg": self.sheet_cfg, "update": upd} if upd else None,
                                     # "Проверить имена…" recognises the file by this link, whatever its name
                                     "tags": {"comment": clean_link(info["id"])} if info else None})
        self.progress.setVisible(True)

    def _queue_rewrite(self, fids):
        """Files cut while the table did not answer: write their timecodes now, without cutting them again."""
        updates, done = [], []
        for fid in fids:
            it = self.items[fid]
            try:
                tc = it["cut"].get("timecodes") or self._cuts_for(it)[1]
            except ValueError:
                continue
            upd = self._sheet_update(it, tc)
            if upd:
                updates.append(upd)
                done.append(fid)
            else:  # the row was filled by hand meanwhile: nothing left to write
                it["cut"]["sheet"] = "не нужно: в таблице уже заполнено"
                it["status"] = it["status"].replace(", таблица: ошибка", "")
                self._refresh_row(fid)
        if updates:
            self.net.add(0, "sheet", {"cfg": self.sheet_cfg, "updates": updates, "fids": done})
            self.progress.setVisible(True)

    def _unwritten(self):
        """Files that are cut but whose timecodes did not reach the table."""
        return [fid for fid, it in self.items.items() if it.get("row") and it.get("cut")
                and str(it["cut"].get("sheet") or "").startswith("ошибка")]

    def write_current_to_sheet(self):
        it = self.items.get(self.current)
        if not it:
            return
        if not self.sheet_cfg.get("url"):
            QMessageBox.information(self, "Таблица", "Сначала подключите таблицу: кнопка «Таблица…».")
            return
        if not it.get("row"):
            QMessageBox.information(self, "Таблица", "Для этого файла не найдена строка таблицы. Укажите её в колонке "
                                                     "«Строка» (двойной щелчок).")
            return
        dur = (it["result"] or {}).get("duration") or cutter.probe(it["path"])["duration"]
        try:
            tc = format_cuts(parse(self.tc_edit.toPlainText(), dur), dur)
        except ValueError as e:
            QMessageBox.warning(self, "Таймкоды", str(e))
            return
        fid = self.current
        self._after_fresh_rows(lambda: self._write_to_sheet(fid, tc))

    def _write_to_sheet(self, fid, tc):
        it = self.items.get(fid)
        if not it or not it.get("row"):
            return
        old = (self.sheet_rows.get(it["row"]) or {}).get("cuts", "").strip()
        if old and old != tc and QMessageBox.question(
                self, "Таблица", f"В строке {it['row']} уже записано:\n{old}\n\nЗаменить на:\n{tc}?") != QMessageBox.Yes:
            return
        self.net.add(0, "sheet", {"cfg": self.sheet_cfg, "updates": [{"row": it["row"], "cuts": tc}],
                                  "fids": [fid] if fid in self._unwritten() else []})
        self.progress.setVisible(True)

    def stop_all(self):
        self.match_timer.stop()
        for fid, kind in self.pool.cancel_all():
            self._dialogue_pending.discard(fid)
            self._text_pending.discard(fid)
            self._analysis_pending.discard(fid)
            if fid in self.items:
                if kind == "analyze":
                    self.items[fid]["status"] = "остановлено"
                self._refresh_row(fid)
        for fid, kind, _ in self.worker.cancel_all() + self.net.cancel_all():
            if kind == "cut":
                self._cut_outputs.pop(fid, None)
            if kind == "match":
                self._match_queued = False
            elif kind == "rows":
                self._rows_then = None
            elif kind == "texts":
                self._texts_in_flight = set()
            elif fid in self.items and kind in ("analyze", "cut"):
                self.items[fid]["status"] = "остановлено"
                self._refresh_row(fid)

    # ------------------------------------------------------------------ worker signals
    def on_progress(self, fid, frac, text):
        it = self.items.get(fid)
        if not it:
            if self.worker.pending > 0 or self.pool.pending > 0:  # the analysis or cut keeps the status line
                return
            self.progress.setVisible(True)
            self.progress.setValue(int(frac * 100))
            self.status_text.setText(text)
            return
        if text == "расшифровка" and fid in self._text_pending:  # the file keeps its status: analysed, cut…
            it["text_progress"] = frac
        else:
            it["status"] = f"{text} {frac:.0%}"
        self._refresh_row(fid)
        self.progress.setVisible(True)
        self.progress.setValue(int(frac * 100))
        left = self.pool.pending + self.worker.pending
        self.status_text.setText(f"{os.path.basename(it['path'])}: {text}" + (f"   (в работе и в очереди ещё {left - 1})"
                                                                               if left > 1 else ""))

    def on_done(self, fid, kind, res):
        if kind == "analyze":
            self._analysis_pending.discard(fid)
        elif kind == "cut":
            self._cut_outputs.pop(fid, None)
        if kind == "compact":
            msg = f"Готово: расшифровок и других строк {res.get('rows', 0)}, пустых строк убрано {res.get('removed', 0)}."
            if self._downloader_dialog is not None and hasattr(self._downloader_dialog, "compacted"):
                self._downloader_dialog.compacted(msg)
            self.status_text.setText(msg)
            self._maybe_idle(keep_text=True)
            return
        if kind == "text_rows":
            self.text_done_rows = {r["id"] for r in res["rows"]}  # videos with a text, wherever their row is
            then, self._text_rows_then = self._text_rows_then, None
            self._maybe_idle(keep_text=True)
            if then:
                then()
            return
        if kind == "names":
            if self._names_dialog is not None:
                self._names_dialog.show_plan(res["folder"], res["plan"])
            self._maybe_idle(keep_text=True)
            return
        if kind == "transcribe":
            self._text_pending.discard(fid)
            it = self.items.get(fid)
            if it:
                if not (it.get("full_text") is not None and it.get("text_written")):  # one in the table stays
                    it["full_text"], it["text_written"] = res["text"], False
                    self._store_text(it)
                it.pop("text_progress", None)
                if res.get("word_times") is not None:
                    self._store_words(it, res["word_times"])
                    if self._needs_words(it):
                        self._apply_words(fid, res["word_times"])
                elif self._needs_words(it):  # transcribed for the table before the words were wanted
                    QTimer.singleShot(0, self._check_words)
                if it.get("text_only") and it["result"] is None:
                    it["status"] = "расшифровано"
                self._refresh_row(fid)
                if fid == self.current:
                    self._show_details(fid)
                self._save_session()
                if not self.text_timer.isActive():
                    self.text_timer.start(5000)
            self._maybe_idle()
            return
        if kind == "texts":
            if not res["fids"]:  # the continuation of long texts in C, D, …
                self._maybe_idle(keep_text=True)
                return
            for f in res["fids"]:
                if f in self.items:
                    self.items[f]["text_written"] = True
                    self._refresh_row(f)
            self._texts_in_flight = set()
            self._save_session()
            done = sum(1 for it in self.items.values() if it.get("text_written"))
            self.status_text.setText(f"Расшифровки на листе «{self.sheet_cfg.get('text_sheet', '')}»: записано ещё "
                                     f"{len(res['fids'])}, всего из этого списка {done}.")
            self._flush_texts()  # the next batch, if any
            self._maybe_idle(keep_text=True)
            return
        if kind == "dialogue":
            self._dialogue_pending.discard(fid)
            it = self.items.get(fid)
            if it and it.get("result"):
                it["result"]["dialogue"] = res["dialogue"]
                self._refresh_row(fid)
                if fid == self.current:
                    self._show_details(fid)
                self._save_session()
            self._maybe_idle()
            return
        if kind == "rows":
            self.sheet_rows = {r["row"]: r for r in res["rows"]}
            self.sheet_version = res.get("version")
            self._mark_skips()
            self._offer_new_links()
            if self.work_spec:  # the rows of the chosen videos may be others now
                self._apply_work_rows()
            then, self._rows_then = self._rows_then, None
            self._maybe_idle(keep_text=True)
            if then:
                then()
            return
        if kind == "match":
            self._match_queued = False
            self._apply_matches(res)
            self._offer_new_links()
            self._auto_cut_soon()  # files that waited for their row
            if any(it.get("row") is None and it.get("row_how") != "вручную" for it in self.items.values()) \
                    and self._pending_match_paths():
                self.find_rows(quiet=True)  # files that arrived while the search was running
            self._maybe_idle(keep_text=True)
            return
        if kind == "log":
            self._log_in_flight = False
            n = {}
            for f, k in res["fids"].items():
                f = int(f)
                if f in self.items and self.items[f].get("log_pending") == k:
                    self.items[f]["logged"], self.items[f]["log_pending"] = k, None
                    n[k] = n.get(k, 0) + 1
            self._save_session()
            names = {"done": self.sheet_cfg.get("done_sheet"), "reject": self.sheet_cfg.get("reject_sheet")}
            self.status_text.setText("Записано на лист " + ", ".join(f"«{names[k]}»: {v}" for k, v in n.items()) + ".")
            if any(it.get("log_pending") for it in self.items.values()):
                self.log_timer.start(1000)
            self._maybe_idle(keep_text=True)
            return
        it = self.items.get(fid)
        if kind == "sheet":
            ups = res.get("updates", [])
            for u in ups:
                self._remember_written(u)
            self.status_text.setText(f"Строка {ups[0]['row']}: таймкоды записаны в таблицу." if len(ups) == 1
                                     else f"Дописано в таблицу строк: {len(ups)}.")
            for f in res.get("noted", []):  # files that do not fit: their reason is in the table now
                self._noting.discard(f)
                if f in self.items:
                    self.items[f]["noted"] = True
                    self._want_log(f, "reject")
            for f in res.get("fids", []):  # cut earlier, written only now
                if f in self.items and self.items[f].get("cut"):
                    self._want_log(f, "done")
                    self.items[f]["cut"]["sheet"] = "записано"
                    self.items[f]["status"] = self.items[f]["status"].replace("таблица: ошибка", "в таблице ✓")
                    self._refresh_row(f)
            if res.get("fids") or res.get("noted"):
                self._save_session()
            self._maybe_idle(keep_text=True)
            return
        if it is not None:
            if kind == "analyze":
                text, times = res.pop("full_text", None), res.pop("word_times", None)
                it["result"], it["text"], it["cut"] = res, None, None
                it["status"] = "готово"
                if times is not None:
                    self._store_words(it, times)
                if text is not None and not (it.get("full_text") is not None and it.get("text_written")):
                    it["full_text"], it["text_written"] = text, False  # the transcript comes with the analysis
                    self._store_text(it)
                    if not self.text_timer.isActive():
                        self.text_timer.start(5000)
                log_event(f"анализ: {os.path.basename(it['path'])} -> {res['timecodes']}")
                QTimer.singleShot(0, self._check_texts)
                self._auto_cut_soon()
            else:
                before = it.get("cut") or {}
                if res.get("empty") and before.get("output"):  # cut again, and nothing is left: the old file goes
                    self._put_aside(before["output"])
                it["cut"], it["recut"] = res, False
                ok = (res.get("verification") or {}).get("lossless")
                log_event(f"вырезано: {os.path.basename(it['path'])} -> {res['output'] or 'целиком, без файла'} "
                          f"(без потерь: {ok}, таблица: {res.get('sheet', '-')})")
                it["status"] = self._proper_status(dict(it, cut=dict(res, sheet=None)))
                if res.get("empty"):
                    self._want_log(fid, "reject")  # nothing left of it
                elif res.get("sheet") in ("записано", None):
                    self._want_log(fid, "done")
                if res.get("sheet") == "записано":
                    it["status"] += ", в таблице ✓"
                    self._remember_written(res["sheet_update"])
                elif res.get("sheet"):
                    it["status"] += ", таблица: ошибка"
                    self.status_text.setText(f"Строка {it.get('row')}: не записано в таблицу ({res['sheet']}). "
                                             "Нажмите «Вырезать все» ещё раз — программа допишет.")
            self._refresh_row(fid)
            if fid == self.current:
                self._show_details(fid)
            self._save_session()
        self._maybe_idle()

    def on_failed(self, fid, kind, msg):
        if kind == "sheet":
            self._noting.clear()  # their notes did not reach the table: the next cut (by hand or by itself) tries again
        if kind == "analyze":
            self._analysis_pending.discard(fid)
        elif kind == "cut":
            self._cut_outputs.pop(fid, None)
        if kind == "log":
            self._log_in_flight = False
            log_event(f"ошибка (лист готовых/брака): {msg}")
            if msg != "остановлено":
                old = "unknown action" in msg
                self.status_text.setText(
                    "Листы готовых и брака не заполняются: код скрипта в таблице старый — «Таблица…» → «Скопировать код "
                    "для Google» и замените его в Apps Script (Управление развёртываниями → Новая версия)." if old else
                    "Не удалось записать на лист готовых/брака — повторю через 2 минуты: " + msg.splitlines()[0])
                self.log_timer.start(120000)
            self._maybe_idle(keep_text=True)
            return
        if kind == "compact":
            if self._downloader_dialog is not None and hasattr(self._downloader_dialog, "compacted"):
                self._downloader_dialog.compacted(f"Не получилось: {msg.splitlines()[0]}")
            self._maybe_idle()
            return
        if kind == "text_rows":
            self._text_rows_then = None
            if msg != "остановлено":
                QMessageBox.warning(self, "Расшифровка", f"Не удалось прочитать лист расшифровок: {msg.split(chr(10) * 2)[0]}")
            self._maybe_idle()
            return
        if kind == "names":
            if self._names_dialog is not None:
                self._names_dialog.show_error(msg.split("\n\n")[0])
            self._maybe_idle()
            return
        if kind in ("transcribe", "texts"):  # no window: the file keeps its analysis, the text comes later
            self._text_pending.discard(fid)
            if fid in self.items:
                self.items[fid].pop("text_progress", None)
            if kind == "texts":
                self._texts_in_flight = set()
                self.text_timer.start(60000)
            if msg != "остановлено":
                log_event(f"ошибка ({kind}): {msg}")
                self.status_text.setText(("Не удалось записать расшифровки в таблицу — повторю через минуту: " if kind == "texts"
                                          else "Не удалось расшифровать файл: ") + msg.splitlines()[0])
            if fid in self.items:
                self._refresh_row(fid)
            self._maybe_idle(keep_text=True)
            return
        if msg == "пропущено":  # dropped from the queue: its row is red or it is a second copy
            {"dialogue": self._dialogue_pending, "transcribe": self._text_pending}.get(kind, set()).discard(fid)
            if fid in self.items:
                self._refresh_row(fid)
            self._maybe_idle()
            return
        log_event(f"ошибка ({kind}): {msg}")
        if kind == "dialogue":  # a check in the background: the file keeps its analysis, no window for this
            self._dialogue_pending.discard(fid)
            if msg != "остановлено" and fid in self.items:
                self.status_text.setText(f"{os.path.basename(self.items[fid]['path'])}: не удалось проверить, "
                                         f"разговор ли это ({msg.splitlines()[0]})")
            self._maybe_idle(keep_text=True)
            return
        if kind == "rows":
            self._rows_then = None
            if msg != "остановлено":
                QMessageBox.warning(self, "Таблица", f"Не удалось прочитать таблицу: {msg.split(chr(10) * 2)[0]}\n\n"
                                    "Файлы можно вырезать и без таблицы — отключите её в «Таблица…» (очистите адрес).")
            self._maybe_idle()
            return
        if kind == "match":
            self._match_queued = False
            if self._match_quiet and msg != "остановлено":  # started by itself for new files: no dialog, retry
                self.status_text.setText("Таблица сейчас не отвечает — строки для новых файлов поищу снова через "
                                         "минуту.")
                self.match_timer.start(60000)
                self._maybe_idle(keep_text=True)
                return
        it = self.items.get(fid) if kind != "sheet" else None  # a failed table write leaves the file's own state alone
        if it is None and msg != "остановлено":
            QMessageBox.warning(self, "Таблица" if kind in ("match", "sheet") else "Ошибка", msg.split("\n\n")[0])
        if it is not None:
            it["status"] = "остановлено" if msg == "остановлено" else "ошибка"
            self._refresh_row(fid)
            if fid == self.current:
                self._show_details(fid)
            if msg != "остановлено":
                self.status_text.setText(f"{os.path.basename(it['path'])}: ошибка")
                QMessageBox.warning(self, "Ошибка", f"{os.path.basename(it['path'])}\n\n{msg}")
        self._maybe_idle()

    def _maybe_idle(self, keep_text=False):
        if self.worker.pending <= 0 and self.net.pending <= 0 and self.pool.pending <= 0:
            self.progress.setVisible(False)
            if not keep_text:
                n = len(self._unwritten())
                self.status_text.setText("Готово" + (f". Не записаны в таблицу: {n} — нажмите «Вырезать все» ещё раз, "
                                                     "программа допишет." if n else ""))

    # ------------------------------------------------------------------ settings, export, session
    def open_settings(self):
        dlg = SettingsDialog(self.settings, self.extra, self, self.project["name"] if self.project["id"] else "")
        if dlg.exec():
            self.settings, self.extra = dlg.values()
            self.qs.setValue("settings", json.dumps(asdict(self.settings)))
            self.qs.setValue("extra", json.dumps(self.extra))
            self._configure_pool()
            for fid in self.items:  # "Подходит" depends on which checks are on
                self._refresh_row(fid)
            self._check_music()  # another sensitivity to background music: timecodes again
            self._check_language()  # other English settings: English cuts and verdict again
            self._check_dialogues()
            self._check_words()  # another list of words: files not cut yet get their timecodes again
            self.status_text.setText("Настройки сохранены. Новые пороги применятся при следующем анализе.")

    def export_csv(self):
        path, _ = QFileDialog.getSaveFileName(self, "Экспорт", "vidaudcont.csv", "CSV (*.csv)")
        if not path:
            return
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["Файл", "Строка", "Длительность", "Таймкоды для вырезки", "Акцент", "Тема", "Вырезанный файл",
                        "Путь"])
            for r in range(self.table.rowCount()):
                it = self.items[self.table.item(r, C_FILE).data(Qt.UserRole)]
                res = it["result"] or {}
                acc = (res.get("accent") or {}).get("groups") or {}
                top = next(iter(acc.items()), None)
                w.writerow([os.path.basename(it["path"]), it.get("row") or "", fmt_time(res["duration"]) if res else "",
                            it["text"] if it["text"] is not None else res.get("timecodes", ""),
                            f"{top[0]} {top[1]:.0%}" if top else "",
                            "" if not res.get("topic") else ("медицинская" if res["topic"]["medical"] else "проверить"),
                            (it["cut"]["output"] or "всё вырезано") if it.get("cut") else "", it["path"]])
        self.status_text.setText(f"Сохранено: {path}")

    def _text_file(self, path):
        d = os.path.join(app_data_dir(), "texts")
        os.makedirs(d, exist_ok=True)
        return os.path.join(d, hashlib.sha1(norm_path(path).encode("utf-8")).hexdigest()[:20] + ".txt")

    def _words_file(self, path):
        return self._text_file(path)[:-4] + ".words.json"

    def _store_words(self, it, times):
        """The time of each word: the listed words are found again from these when the list changes."""
        try:
            with open(self._words_file(it["path"]), "w", encoding="utf-8") as f:
                json.dump(times, f, ensure_ascii=False, separators=(",", ":"))
        except OSError as e:
            log_event(f"не удалось сохранить слова расшифровки: {e!r}")

    def _load_words(self, it):
        try:
            with open(self._words_file(it["path"]), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def _store_text(self, it):
        """The transcript goes to its own file once; the saved list only says there is one."""
        try:
            with open(self._text_file(it["path"]), "w", encoding="utf-8") as f:
                f.write(it["full_text"])
            it["_text_stored"] = True
        except OSError as e:
            log_event(f"не удалось сохранить расшифровку: {e!r}")

    def _seen_file(self):
        return os.path.join(self.data_dir, "seen_files.json")

    def _load_seen(self):
        try:
            with open(self._seen_file(), encoding="utf-8") as f:
                return set(json.load(f))
        except (OSError, ValueError):
            pass
        # first start of a version that keeps this list: what was in the downloads folder before the program was
        # last closed has been taken already (files from later downloads stay new)
        seen = set()
        try:
            since = os.path.getmtime(self._session_file())
            if self.watch_dir and os.path.isdir(self.watch_dir):
                for n in os.listdir(self.watch_dir):
                    path = os.path.join(self.watch_dir, n)
                    if os.path.splitext(n)[1].lower() in MEDIA_EXT and os.path.getmtime(path) < since:
                        seen.add(norm_path(path))
        except OSError:
            pass
        return seen

    def _remember_seen(self, paths, save=True):
        self.seen |= {norm_path(p) for p in paths}
        if save:
            self._write_seen()

    def _write_seen(self):
        try:
            with open(self._seen_file() + ".tmp", "w", encoding="utf-8") as f:
                json.dump(sorted(self.seen), f, ensure_ascii=False)
            os.replace(self._seen_file() + ".tmp", self._seen_file())
        except OSError as e:
            log_event(f"не удалось сохранить список уже взятых файлов: {e!r}")

    def _session_file(self):
        return os.path.join(self.data_dir, "session.json")

    def _save_session(self):
        """Written a few seconds later, once for many changes in a row (see _write_session)."""
        if not self.save_timer.isActive():
            self.save_timer.start()

    @staticmethod
    def _proper_status(it):
        """The status a file should show from what is known about it (repairs one left by a transcription)."""
        cut = it.get("cut")
        if cut:
            if it.get("recut"):
                return "нужно перерезать: фоновая музыка"
            ok = (cut.get("verification") or {}).get("lossless")
            st = "вырезано целиком" if cut.get("empty") else "вырезано ✓" if ok else "вырезано (проверка не прошла!)"
            if cut.get("sheet") == "записано":
                st += ", в таблице ✓"
            elif str(cut.get("sheet") or "").startswith("ошибка"):
                st += ", таблица: ошибка"
            return st
        if it.get("result"):
            return "не подходит" if it.get("noted") else "готово"
        if it.get("text_only"):
            return "расшифровано" if it.get("full_text") is not None else "только расшифровка"
        return "ожидает анализа"

    def clean_time(self):
        """(seconds left after the cuts in the files cut, their number, seconds in the fitting files not cut yet,
        their number). The second copy of a video and files cut whole count for nothing."""
        done = ready = 0.0
        n_done = n_ready = 0
        for it in self.items.values():
            res = it.get("result")
            if not res or it.get("skip"):
                continue
            dur = res["duration"]
            cut = it.get("cut")
            try:
                if cut:
                    if cut.get("empty"):
                        continue
                    cuts = parse(cut.get("timecodes") or self._cuts_for(it)[1], dur)
                elif suitability(res, self.settings.dialogue) == []:
                    cuts = self._cuts_for(it)[0]
                else:
                    continue
            except ValueError:
                continue
            kept = dur - sum(min(e, dur) - s for s, e in cuts)
            if cut:
                done, n_done = done + kept, n_done + 1
            else:
                ready, n_ready = ready + kept, n_ready + 1
        return done, n_done, ready, n_ready

    def _update_hours(self):
        def hm(sec):
            h, m = divmod(int(round(sec / 60)), 60)
            return f"{h} ч {m:02d} мин"
        done, n_done, ready, n_ready = self.clean_time()
        goal = float(self.qs.value("hours_goal", 0 if self.settings.language == "en" else 50) or 0)
        text = f"Чистое время: вырезано {hm(done)}" + (f" из {goal:g} ч" if goal else "") + f" (файлов: {n_done})"
        if n_ready:
            text += f", подходит и ждёт вырезки ещё {hm(ready)} (файлов: {n_ready})"
        self.hours.setText(text)

    def _write_session(self):
        self.save_timer.stop()
        self._update_hours()
        data = []
        for r in range(self.table.rowCount()):
            it = self.items[self.table.item(r, C_FILE).data(Qt.UserRole)]
            if it["status"].startswith("расшифровка"):
                it["status"] = self._proper_status(it)
            st = it["status"] if it["status"].startswith(("готово", "вырезано")) or it["result"] else \
                (it["status"] if it["status"] == "ошибка" or it["status"].startswith("пропущен") or it.get("text_only")
                 else "ожидает анализа")
            if it["result"] and not st.startswith(("готово", "вырезано", "нужно перерезать")):
                st = "готово"
            data.append({"path": it["path"], "status": st, "result": it["result"], "text": it["text"], "cut": it["cut"],
                         "row": it.get("row"), "row_how": it.get("row_how", ""), "noted": it.get("noted", False),
                         "skip": it.get("skip"), "has_text": it.get("full_text") is not None,
                         "text_written": it.get("text_written", False), "text_only": it.get("text_only", False),
                         "recut": it.get("recut", False), "logged": it.get("logged"),
                         "log_pending": it.get("log_pending")})
        self._write_seen()
        for it in self.items.values():  # transcripts not in their own file yet (e.g. from version 1.6)
            if it.get("full_text") is not None and not it.get("_text_stored"):
                self._store_text(it)
        present = {norm_path(it["path"]) for it in self.items.values()}
        self._missing = [d for d in self._missing if norm_path(d.get("path", "")) not in present]  # it came back
        data += self._missing
        path = self._session_file()
        try:  # json.dumps uses the fast C encoder (json.dump would not); replace = never a half-written file
            text = json.dumps(data, ensure_ascii=False, default=_plain)
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                f.write(text)
            if os.path.exists(path):
                os.replace(path, path + ".bak")  # the previous list stays as a spare copy
            os.replace(path + ".tmp", path)
        except Exception as e:  # never lose the window over this, but leave a trace
            log_event(f"не удалось сохранить список файлов: {e!r}")

    def _restore_session(self):
        path, data = self._session_file(), None
        for name in (path, path + ".bak"):
            try:
                with open(name, encoding="utf-8") as f:
                    data = json.load(f)
                break
            except FileNotFoundError:
                continue
            except (OSError, ValueError) as e:  # kept aside, not overwritten: the results in it can be recovered
                keep = f"{path}.broken-{time.strftime('%Y%m%d-%H%M%S')}"
                log_event(f"сохранённый список не читается ({os.path.basename(name)}: {e}), отложен в {keep}")
                try:
                    os.replace(name, keep)
                except OSError:
                    pass
        if not isinstance(data, list):
            return
        best = {}  # one entry per file: the one that got further (cut, then analysed)
        for d in data:
            if isinstance(d, dict) and d.get("path"):
                key = norm_path(d["path"])
                if key not in best or (bool(d.get("cut")), d.get("result") is not None) > \
                        (bool(best[key].get("cut")), best[key].get("result") is not None):
                    best[key] = d
        for d in data:
            if not isinstance(d, dict) or not d.get("path") or best.get(norm_path(d["path"])) is not d:
                continue
            if d.get("has_text") and d.get("full_text") is None:  # the transcript is in its own file
                try:
                    with open(self._text_file(d["path"]), encoding="utf-8") as f:
                        d["full_text"] = f.read()
                except OSError:  # lost: it is made again
                    d["text_written"] = False
            if str(d.get("status") or "").startswith("расшифровка"):  # left there by version 1.6.0
                d["status"] = self._proper_status(d)
            if not os.path.exists(d["path"]):
                self._missing.append(d)
                continue
            status = d.get("status") or ""
            if d.get("result") is None and status != "ошибка" and not status.startswith("пропущен") \
                    and not d.get("text_only"):
                d["status"] = "ожидает анализа"  # it was waiting or being analysed
            self._add_item(d["path"], d)
        self._remember_seen([it["path"] for it in self.items.values()], save=False)
        log_event(f"список файлов восстановлен: {len(self.items)}, нет на диске: {len(self._missing)}")
        if self._missing:
            names = "\n".join(os.path.basename(d.get("path", "")) for d in self._missing[:5])
            box = QMessageBox(QMessageBox.Information, "Список файлов",
                              f"Файлов из списка нет на прежнем месте: {len(self._missing)}\n{names}"
                              + ("\n…" if len(self._missing) > 5 else "") + "\n\nОни перемещены, удалены или диск не "
                              "подключён. Их результаты сохранены: верните файлы на место и перезапустите программу.",
                              parent=self)
            QTimer.singleShot(500, box.open)  # after the window shows up; open() does not stop the program meanwhile

    def closeEvent(self, ev):
        self._write_session()
        self.match_timer.stop()
        self.pool.stop()
        self.worker.stop()
        self.net.stop()
        super().closeEvent(ev)
