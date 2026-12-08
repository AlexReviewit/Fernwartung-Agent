#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Alex Reviewit – Fernwartung (Agent)
===================================
Eigenes Fernwartungs-Programm im Stil von TeamViewer / AnyDesk.

Modi:
  (ohne Argument)   Schnellhilfe: zeigt einen 6-stelligen Sitzungscode an.
  --enroll          Gerät einmalig dauerhaft einrichten (mit Code aus dem Intranet).
  --service         hinterlegtes Gerät laufen lassen (unbeaufsichtigt).

Es verbindet sich NIE von selbst. Bild/Steuerung starten erst nach
ausdrücklicher Zustimmung am Gerät (Schnellhilfe) bzw. nach der vom Inhaber
gesetzten Regel (hinterlegtes Gerät). Während einer Sitzung ist immer ein
sichtbares rotes Banner aktiv, das jederzeit trennen kann. Die Verbindung
(Bild + Steuerung) läuft Ende-zu-Ende verschlüsselt (WebRTC/DTLS-SRTP) direkt
zum Browser des Technikers; das Intranet vermittelt nur den Aufbau.

Abhängigkeiten (werden im fertigen .exe/.app mitgeliefert):
  aiortc av mss pynput aiohttp numpy   (+ tkinter, bei Python dabei)
"""

import argparse
import asyncio
import json
import os
import platform
import socket
import sys
import threading
import time

IS_WIN = platform.system() == "Windows"
IS_MAC = platform.system() == "Darwin"
FROZEN = getattr(sys, "frozen", False)

# Hohe DPI unter Windows: sorgt dafür, dass die Mausposition exakt stimmt
if IS_WIN:
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)   # PER_MONITOR_AWARE
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

def is_admin():
    """Läuft das Programm mit Administratorrechten? (Nur Windows relevant.)
    Ohne Adminrechte kann Windows Eingaben NICHT an Programme schicken, die
    selbst als Administrator laufen (z. B. Einstellungen, regedit) – Klicks und
    Einfügen bleiben dort wirkungslos. Auch die UAC-Sicherheitsabfrage ist dann
    nicht steuerbar."""
    if not IS_WIN:
        return True
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_as_admin():
    """Startet dasselbe Programm mit Administratorrechten neu (Windows, UAC-Abfrage).
    Gibt True zurück, wenn der Neustart angestoßen wurde."""
    if not IS_WIN:
        return False
    try:
        import ctypes
        if FROZEN:
            exe = sys.executable
            params = " ".join('"%s"' % a for a in sys.argv[1:])
        else:
            exe = sys.executable
            params = " ".join('"%s"' % a for a in sys.argv)
        r = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, None, 1)
        return int(r) > 32
    except Exception:
        return False


BASE_URL = os.environ.get("IR_REMOTE_URL", "https://intranet.alexreviewit.at").rstrip("/")
AGENT_EP = BASE_URL + "/api/remote/agent"
APP_NAME = "Alex Reviewit Fernwartung"
BRAND = "Alex Reviewit"
FPS = int(os.environ.get("IR_REMOTE_FPS", "12"))
POLL_SECS = 2.0


def _bundled_build():
    """Fortlaufende Versionsnummer (1, 2, 3 …). Wird beim Bauen in build.txt
    geschrieben und ins Programm gepackt. Beim lokalen Entwickeln fehlt sie."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    try:
        with open(os.path.join(base, "build.txt"), "r", encoding="utf-8") as f:
            v = f.read().strip()
            if v:
                return v
    except Exception:
        pass
    return "0"


AGENT_VERSION = _bundled_build()   # wird beim automatischen Update verglichen
RELEASE_BASE = os.environ.get("IR_RELEASE_BASE", "https://github.com/AlexReviewit/Fernwartung-Agent/releases/latest/download")
UPDATE_EVERY = 6 * 3600          # alle 6 Stunden auf neue Version prüfen


def resource_path(rel):
    """Pfad zu beigelegten Dateien – funktioniert auch im gebündelten .exe/.app."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, rel)


# ---------------------------------------------------------------------------
# Konfiguration für hinterlegte Geräte
# ---------------------------------------------------------------------------
def config_dir():
    if IS_WIN:
        base = os.environ.get("APPDATA", os.path.expanduser("~"))
    elif IS_MAC:
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.path.expanduser("~/.config")
    d = os.path.join(base, "AlexReviewitFernwartung")
    os.makedirs(d, exist_ok=True)
    return d


CONFIG_FILE = os.path.join(config_dir(), "device.json")

# ---------------------------------------------------------------------------
# Windows-UAC: Abfrage auf den normalen Desktop holen (nur mit Adminrechten)
# ---------------------------------------------------------------------------
# Standardmäßig zeigt Windows die UAC-Abfrage auf einem GESCHÜTZTEN Desktop, den
# ein normales Programm weder sehen noch bedienen kann -> aus der Ferne „geht
# dann nichts mehr". Wie TeamViewer/AnyDesk schalten wir das – NUR während einer
# laufenden Sitzung und NUR mit Adminrechten – kurz ab, damit die Abfrage auf dem
# normalen Bildschirm erscheint und steuerbar ist. Danach wird der ursprüngliche
# Wert IMMER wieder hergestellt (auch nach einem Absturz, siehe Wächterdatei).
_SECDESK_KEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System"
_SECDESK_VALUE = "PromptOnSecureDesktop"
_SECDESK_GUARD = os.path.join(config_dir(), "secure-desktop-restore.json")


def _secure_desktop_write(value):
    """Setzt PromptOnSecureDesktop und gibt den vorher gespeicherten Wert zurück."""
    if not IS_WIN:
        return None
    try:
        import winreg
        k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _SECDESK_KEY, 0,
                           winreg.KEY_READ | winreg.KEY_WRITE)
        try:
            prev, _ = winreg.QueryValueEx(k, _SECDESK_VALUE)
        except Exception:
            prev = None
        winreg.SetValueEx(k, _SECDESK_VALUE, 0, winreg.REG_DWORD, int(value))
        winreg.CloseKey(k)
        return prev
    except Exception:
        return None


def secure_desktop_disable():
    """UAC-Abfrage auf den normalen Desktop holen. Merkt sich den alten Wert in
    einer Wächterdatei, damit er selbst nach einem Absturz wiederhergestellt wird."""
    if not (IS_WIN and is_admin()):
        return
    try:
        prev = _secure_desktop_write(0)
        with open(_SECDESK_GUARD, "w", encoding="utf-8") as f:
            json.dump({"prev": (1 if prev is None else int(prev))}, f)
    except Exception:
        pass


def secure_desktop_restore():
    """Ursprünglichen UAC-Zustand wiederherstellen (Standard: geschützter Desktop an)."""
    if not IS_WIN:
        return
    prev = 1
    try:
        if os.path.exists(_SECDESK_GUARD):
            with open(_SECDESK_GUARD, "r", encoding="utf-8") as f:
                prev = int(json.load(f).get("prev", 1))
    except Exception:
        prev = 1
    if is_admin():
        _secure_desktop_write(prev)
    try:
        if os.path.exists(_SECDESK_GUARD):
            os.remove(_SECDESK_GUARD)
    except Exception:
        pass


def load_config():
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_config(cfg):
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f)


def update_config(**kw):
    cfg = load_config(); cfg.update(kw); save_config(cfg); return cfg


def gen_password(n=6):
    """Gut lesbares Zufallspasswort (ohne verwechselbare Zeichen wie 0/O, 1/l)."""
    import secrets
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    return "".join(secrets.choice(alphabet) for _ in range(n))


def device_label():
    try:
        return socket.gethostname()
    except Exception:
        return "Gerät"


def os_label():
    name = {"Windows": "Windows", "Darwin": "macOS", "Linux": "Linux"}.get(platform.system(), platform.system())
    return (name + " " + platform.release())[:40]


# ---------------------------------------------------------------------------
# Automatisches Update – prüft version.json im GitHub-Repo
# ---------------------------------------------------------------------------
REPO_BASE = os.environ.get("IR_REPO_BASE", "https://github.com/AlexReviewit/Fernwartung-Agent")
RELEASE_LATEST = REPO_BASE + "/releases/latest"
VERSION_URL = os.environ.get("IR_VERSION_URL", RELEASE_LATEST + "/download/version.json")


def _ver_tuple(v):
    out = []
    for part in str(v).split("."):
        try:
            out.append(int(part))
        except Exception:
            out.append(0)
    return tuple(out)


def installer_name(mode):
    """Dateiname des passenden Downloads für dieses Betriebssystem und diese Ausgabe."""
    full = mode != "quick"
    if IS_WIN:
        return "AlexReviewit-Fernwartung-Setup.exe" if full else "AlexReviewit-Schnellhilfe.exe"
    if IS_MAC:
        # Passende Architektur wählen – reine arm64-Pakete laufen nicht auf Intel-Macs.
        arch = "AppleSilicon" if platform.machine() == "arm64" else "Intel"
        base = "AlexReviewit-Fernwartung" if full else "AlexReviewit-Schnellhilfe"
        return base + "-" + arch + ".pkg"
    return None


def check_update(mode="service"):
    """Prüft version.json des neuesten Releases. Gibt dict zurück oder None."""
    try:
        import urllib.request
        req = urllib.request.Request(VERSION_URL, headers={"User-Agent": "AlexReviewit-Fernwartung"})
        with urllib.request.urlopen(req, timeout=8) as r:
            data = json.loads(r.read().decode("utf-8"))
        latest = str(data.get("version", "")).strip()
        if latest and _ver_tuple(latest) > _ver_tuple(AGENT_VERSION):
            name = installer_name(mode)
            url = (RELEASE_LATEST + "/download/" + name) if name else None
            return {"ver": latest, "page": data.get("page") or RELEASE_LATEST, "url": url, "name": name}
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# HTTP-Signaling (nur Verbindungsaufbau; keine Bilddaten)
# ---------------------------------------------------------------------------
import aiohttp  # noqa: E402


class Signal:
    def __init__(self, session):
        self.s = session

    async def call(self, payload):
        async with self.s.post(AGENT_EP, json=payload, timeout=aiohttp.ClientTimeout(total=15)) as r:
            try:
                data = await r.json()
            except Exception:
                data = {"error": "ungültige Antwort (%s)" % r.status}
            if r.status >= 400:
                raise RuntimeError(data.get("error", "Fehler %s" % r.status))
            return data


# ---------------------------------------------------------------------------
# Bildschirm als WebRTC-Video
# ---------------------------------------------------------------------------
from aiortc import RTCPeerConnection, RTCSessionDescription, RTCConfiguration, RTCIceServer  # noqa: E402
from aiortc.mediastreams import VideoStreamTrack  # noqa: E402
import av  # noqa: E402
import mss  # noqa: E402
import numpy as np  # noqa: E402


class ScreenTrack(VideoStreamTrack):
    """Erfasst fortlaufend den primären Bildschirm und liefert ihn als Videostrom."""

    def __init__(self, monitor_index=1):
        super().__init__()
        self._sct = mss.mss()
        # Liste echter Bildschirme (monitors[0] ist der Gesamtbereich -> weglassen)
        self.monitors = self._sct.monitors[1:] or [self._sct.monitors[0]]
        self.index = min(max(0, monitor_index - 1), len(self.monitors) - 1)
        self.monitor = self.monitors[self.index]
        self.width = self.monitor["width"]
        self.height = self.monitor["height"]
        self._interval = 1.0 / max(5, FPS)
        self._last = 0.0
        self.black_frames = 0   # für macOS-Berechtigungs-Hinweis

    def monitor_list(self):
        primary = None
        try:
            primary = self._sct.monitors[0]
        except Exception:
            pass
        out = []
        for m in self.monitors:
            out.append({"w": m["width"], "h": m["height"],
                        "primary": bool(primary and m.get("left", 0) == 0 and m.get("top", 0) == 0)})
        return out

    def set_monitor(self, i):
        if 0 <= i < len(self.monitors):
            self.index = i
            self.monitor = self.monitors[i]
            self.width = self.monitor["width"]
            self.height = self.monitor["height"]

    async def recv(self):
        pts, time_base = await self.next_timestamp()
        wait = self._interval - (time.time() - self._last)
        if wait > 0:
            await asyncio.sleep(wait)
        self._last = time.time()
        img = self._sct.grab(self.monitor)
        frame = np.frombuffer(img.rgb, dtype=np.uint8).reshape(img.height, img.width, 3)
        if IS_MAC:
            # ohne Bildschirmaufnahme-Recht liefert macOS nur schwarze/leere Bilder
            if int(frame[:: max(1, img.height // 8), :: max(1, img.width // 8)].max()) < 6:
                self.black_frames += 1
        vf = av.VideoFrame.from_ndarray(frame, format="rgb24")
        vf.pts = pts
        vf.time_base = time_base
        return vf


# ---------------------------------------------------------------------------
# Maus & Tastatur
# ---------------------------------------------------------------------------
from pynput import mouse as pmouse, keyboard as pkeyboard  # noqa: E402

_mouse = pmouse.Controller()
_kbd = pkeyboard.Controller()
_BTN = {0: pmouse.Button.left, 1: pmouse.Button.middle, 2: pmouse.Button.right}
_SPECIAL = {
    "Enter": pkeyboard.Key.enter, "Backspace": pkeyboard.Key.backspace, "Tab": pkeyboard.Key.tab,
    "Escape": pkeyboard.Key.esc, " ": pkeyboard.Key.space, "Delete": pkeyboard.Key.delete,
    "ArrowUp": pkeyboard.Key.up, "ArrowDown": pkeyboard.Key.down, "ArrowLeft": pkeyboard.Key.left,
    "ArrowRight": pkeyboard.Key.right, "Home": pkeyboard.Key.home, "End": pkeyboard.Key.end,
    "PageUp": pkeyboard.Key.page_up, "PageDown": pkeyboard.Key.page_down, "Insert": pkeyboard.Key.insert,
    "CapsLock": pkeyboard.Key.caps_lock, "Control": pkeyboard.Key.ctrl, "Alt": pkeyboard.Key.alt,
    "Shift": pkeyboard.Key.shift, "Meta": pkeyboard.Key.cmd, "OS": pkeyboard.Key.cmd,
}
for _i in range(1, 13):
    _SPECIAL["F%d" % _i] = getattr(pkeyboard.Key, "f%d" % _i)


def _to_key(name):
    if not name:
        return None
    if name in _SPECIAL:
        return _SPECIAL[name]
    if len(name) == 1:
        return name
    return None


class InputHandler:
    def __init__(self, track):
        self.track = track

    def _xy(self, m):
        x = int(max(0.0, min(1.0, m.get("x", 0))) * self.track.width) + self.track.monitor.get("left", 0)
        y = int(max(0.0, min(1.0, m.get("y", 0))) * self.track.height) + self.track.monitor.get("top", 0)
        return x, y

    def _place(self, m):
        """Mauszeiger setzen UND dem System kurz Zeit geben, die Bewegung zu
        verarbeiten. Ohne diese winzige Pause klickt pynput gelegentlich noch an
        der vorherigen Stelle – das fühlt sich an wie „kann nicht richtig klicken"."""
        xy = self._xy(m)
        _mouse.position = xy
        try:
            time.sleep(0.012)
        except Exception:
            pass
        return xy

    def handle(self, m):
        t = m.get("t")
        try:
            if t == "m":
                _mouse.position = self._xy(m)
            elif t == "d":
                self._place(m); _mouse.press(_BTN.get(m.get("b", 0), pmouse.Button.left))
            elif t == "u":
                self._place(m); _mouse.release(_BTN.get(m.get("b", 0), pmouse.Button.left))
            elif t == "w":
                # Vorzeichen wie im Browser (deltaY>0 = nach unten), aber mehrere
                # Zeilen pro „Rastung", sonst scrollt es quälend langsam.
                sx = -1 if m.get("dx", 0) > 0 else (1 if m.get("dx", 0) < 0 else 0)
                sy = -1 if m.get("dy", 0) > 0 else (1 if m.get("dy", 0) < 0 else 0)
                if sy:
                    _mouse.scroll(0, sy * 3)
                if sx:
                    _mouse.scroll(sx * 3, 0)
            elif t == "k":
                k = _to_key(m.get("k"))
                if k is None:
                    return
                _kbd.press(k) if m.get("down") else _kbd.release(k)
            elif t == "txt":
                _kbd.type(str(m.get("s", ""))[:2000])
            elif t == "paste":
                # Einfügen auslösen (Strg+V bzw. ⌘+V). Die Zwischenablage wurde
                # kurz zuvor per 'clip' mit dem Text des Helfers gefüllt.
                mod = pkeyboard.Key.cmd if IS_MAC else pkeyboard.Key.ctrl
                _kbd.press(mod); _kbd.press("v"); _kbd.release("v"); _kbd.release(mod)
            elif t == "combo" and m.get("name") == "cad":
                for key in (pkeyboard.Key.ctrl, pkeyboard.Key.alt, pkeyboard.Key.delete):
                    _kbd.press(key)
                for key in (pkeyboard.Key.delete, pkeyboard.Key.alt, pkeyboard.Key.ctrl):
                    _kbd.release(key)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Oberfläche (tkinter) – im Stil der beiden Vorbilder: klares Hauptfenster,
# großer Code, Status; Zustimmungsdialog; dauerhaftes Sitzungs-Banner.
# ---------------------------------------------------------------------------
import tkinter as tk  # noqa: E402
from tkinter import font as tkfont  # noqa: E402

# Farben aus dem Intranet (dunkles Design): bg #11141F, Text #F3F6FB,
# Akzent Blau→Lila→Pink. So wirken die Programme wie die Webseite.
BG = "#11141F"; PANEL = "#171C2B"; CARD = "#1E2436"; FG = "#F3F6FB"
ACC = "#8E7CFF"; ACC2 = "#5DADFF"; PINK = "#E0689B"
OK = "#5BD6A0"; RED = "#E0485F"; MUT = "#B9C4D6"; FAINT = "#6B7488"; LINE = "#283460"
GRAD = ["#5DADFF", "#8E7CFF", "#E0689B"]   # Signatur-Verlauf der Webseite

_FONT_FAMILY = None


def ui_font(size, weight="normal"):
    """Schriftart im Webseiten-Stil (Manrope, sonst die beste System-Schrift)."""
    global _FONT_FAMILY
    if _FONT_FAMILY is None:
        try:
            fams = set(tkfont.families())
        except Exception:
            fams = set()
        for cand in ("Manrope", "Segoe UI Variable", "Segoe UI", "SF Pro Text",
                     "SF Pro Display", "Helvetica Neue", "Inter", "Arial"):
            if cand in fams:
                _FONT_FAMILY = cand
                break
        else:
            _FONT_FAMILY = "TkDefaultFont"
    return tkfont.Font(family=_FONT_FAMILY, size=size, weight=weight)


def _lerp(a, b, t):
    return int(round(a + (b - a) * t))


def _hex(c):
    return (int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16))


def _grad_color(t):
    """Farbe im 3-Stopp-Verlauf (0..1): Blau → Lila → Pink."""
    stops = [_hex(c) for c in GRAD]
    if t <= 0.5:
        u = t / 0.5; a, b = stops[0], stops[1]
    else:
        u = (t - 0.5) / 0.5; a, b = stops[1], stops[2]
    return "#%02x%02x%02x" % (_lerp(a[0], b[0], u), _lerp(a[1], b[1], u), _lerp(a[2], b[2], u))


def gradient_header(parent, width, title, subtitle=None, height=64):
    """Verlaufs-Kopfzeile wie der Hero/KI-Bereich der Webseite."""
    cv = tk.Canvas(parent, width=width, height=height, highlightthickness=0, bd=0, bg=BG)
    for x in range(width):
        cv.create_line(x, 0, x, height, fill=_grad_color(x / max(1, width - 1)))
    cv.create_text(22, height // 2 - (8 if subtitle else 0), anchor="w", text=title,
                   fill="#FFFFFF", font=ui_font(15, "bold"))
    if subtitle:
        cv.create_text(22, height // 2 + 12, anchor="w", text=subtitle,
                       fill="#F3F0FF", font=ui_font(9))
    return cv


def round_rect(cv, x1, y1, x2, y2, r, **kw):
    """Abgerundetes Rechteck auf einem Canvas (für Karten im Webseiten-Look)."""
    pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
           x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
    return cv.create_polygon(pts, smooth=True, **kw)


def _set_icon(win):
    try:
        if IS_WIN:
            win.iconbitmap(resource_path(os.path.join("assets", "icon.ico")))
        else:
            win._icon_img = tk.PhotoImage(file=resource_path(os.path.join("assets", "icon-128.png")))
            win.iconphoto(True, win._icon_img)
    except Exception:
        pass


class UI:
    def __init__(self, mode):
        self.mode = mode
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title(APP_NAME)
        _set_icon(self.root)
        self.main = None
        self.banner = None
        self.code_lbl = None
        self.status_lbl = None
        self.status_dot = None
        self.tray = None          # Symbol im Infobereich (nur Vollversion)
        self.cur_mode = "ask"     # aktuelle Zugriffsregel (für das Tray-Menü)
        self._pw_plain = ""
        self._pw_style = "random"

    # ---- Hauptfenster (Schnellhilfe) ----
    def show_main(self, on_close, on_admin=None):
        if self.main and self.main.winfo_exists():
            return
        W = 420
        w = self.main = tk.Toplevel(self.root)
        w.title(APP_NAME); w.configure(bg=BG); w.resizable(False, False)
        _set_icon(w)
        w.protocol("WM_DELETE_WINDOW", on_close)
        pad = tk.Frame(w, bg=BG); pad.pack()
        gradient_header(pad, W, "  " + BRAND, "Fernwartung · Schnellhilfe").pack()
        tk.Label(pad, text="Nenne diesen Code der Person, die dir hilft.", bg=BG, fg=MUT,
                 font=ui_font(11)).pack(padx=34, pady=(18, 12))
        # Code-Karte (abgerundet, im Webseiten-Look)
        cc = tk.Canvas(pad, width=W - 68, height=138, bg=BG, highlightthickness=0, bd=0)
        cc.pack(padx=34, pady=(0, 12))
        cw = W - 68
        round_rect(cc, 1, 1, cw - 1, 137, 18, fill=CARD, outline=LINE)
        cc.create_text(cw // 2, 24, text="SITZUNGSCODE", fill=ACC2, font=ui_font(9, "bold"))
        self._codec = cc
        self.code_lbl = tk.Label(cc, text="– – – – – –", bg=CARD, fg=FG, font=ui_font(40, "bold"))
        cc.create_window(cw // 2, 70, window=self.code_lbl)
        self.copy_btn = tk.Button(cc, text="Code kopieren", command=self._copy_code, bg=PANEL, fg=FG,
                                  activebackground="#2A3150", relief="flat", padx=14, pady=5,
                                  font=ui_font(10, "bold"), cursor="hand2", bd=0)
        cc.create_window(cw // 2, 112, window=self.copy_btn)
        # Status
        st = tk.Frame(pad, bg=BG); st.pack(padx=34, pady=(2, 6))
        self.status_dot = tk.Label(st, text="●", bg=BG, fg="#F5B14C", font=ui_font(11)); self.status_dot.pack(side="left", padx=(0, 7))
        self.status_lbl = tk.Label(st, text="Bereit – warte auf Verbindung …", bg=BG, fg=MUT, font=ui_font(10)); self.status_lbl.pack(side="left")
        # Windows: Adminrechte-Hinweis / -Knopf. Ohne Adminrechte kann der Helfer
        # in Programmen, die als Administrator laufen, nicht klicken/tippen und die
        # UAC-Abfrage bleibt unsteuerbar.
        if IS_WIN:
            if is_admin():
                tk.Label(pad, text="🛡 Läuft mit Administratorrechten", bg=BG, fg=OK,
                         font=ui_font(9, "bold")).pack(padx=34, pady=(2, 2))
            elif on_admin:
                tk.Button(pad, text="🛡 Als Administrator neu starten", command=on_admin,
                          bg=PANEL, fg=FG, activebackground="#2A3150", relief="flat",
                          padx=12, pady=6, font=ui_font(9, "bold"), cursor="hand2", bd=0
                          ).pack(padx=34, pady=(2, 2))
                tk.Label(pad, text="Nötig, damit der Helfer auch Administrator-Fenster\nund Windows-Sicherheitsabfragen bedienen kann.",
                         bg=BG, fg=FAINT, font=ui_font(8), justify="center").pack(padx=34, pady=(0, 4))
        tk.Label(pad, text="Niemand sieht deinen Bildschirm, bevor du zustimmst.\nDieses Fenster kannst du jederzeit schließen.",
                 bg=BG, fg=MUT, font=ui_font(9), justify="center").pack(padx=34, pady=(8, 6))
        tk.Label(pad, text="🔒 Ende-zu-Ende verschlüsselt · " + BASE_URL.replace("https://", ""),
                 bg=BG, fg=FAINT, font=ui_font(8)).pack(pady=(0, 18))
        self._center(w, 3)
        w.attributes("-topmost", True); w.deiconify(); w.attributes("-topmost", False)

    def _copy_code(self):
        try:
            code = (self.code_lbl.cget("text") or "").replace(" ", "")
            self.root.clipboard_clear(); self.root.clipboard_append(code)
            self.copy_btn.configure(text="Kopiert ✓")
            self.root.after(1500, lambda: self.copy_btn.configure(text="Code kopieren"))
        except Exception:
            pass

    def set_code(self, code):
        if self.code_lbl:
            self.code_lbl.configure(text=code[:3] + " " + code[3:])

    def set_status(self, text, color=MUT, dot="#F5B14C"):
        if self.status_lbl:
            try:
                self.status_lbl.configure(text=text, fg=color); self.status_dot.configure(fg=dot)
            except Exception:
                pass
        if self.tray:
            self.tray.set_status(text, dot)

    # ---- Zustimmungsdialog ----
    def ask_consent(self, who, timeout_s, result):
        dlg = tk.Toplevel(self.root); dlg.title("Fernwartungs-Anfrage"); dlg.configure(bg=BG); dlg.resizable(False, False)
        _set_icon(dlg); dlg.attributes("-topmost", True)
        gradient_header(dlg, 400, "  🔒  Fernwartungs-Anfrage", height=56).pack()
        tk.Label(dlg, text="%s\nmöchte deinen Bildschirm sehen und steuern." % who, bg=BG, fg=FG,
                 font=ui_font(12), justify="center").pack(padx=36, pady=(18, 4))
        tk.Label(dlg, text="Nur zustimmen, wenn du diese Hilfe gerade erwartest.", bg=BG, fg=MUT,
                 font=ui_font(9)).pack(padx=36, pady=(0, 12))
        countdown = tk.Label(dlg, text="", bg=BG, fg=MUT, font=ui_font(9)); countdown.pack()
        btns = tk.Frame(dlg, bg=BG); btns.pack(padx=36, pady=(10, 24))

        def answer(ok):
            result[0] = ok
            try:
                dlg.destroy()
            except Exception:
                pass

        tk.Button(btns, text="Ablehnen", command=lambda: answer(False), bg=PANEL, fg=FG, activebackground="#2A3150",
                  relief="flat", padx=22, pady=10, font=ui_font(11, "bold"), cursor="hand2", bd=0).pack(side="left", padx=9)
        tk.Button(btns, text="Zustimmen", command=lambda: answer(True), bg=OK, fg="#06281C", activebackground="#57e0a6",
                  relief="flat", padx=22, pady=10, font=ui_font(11, "bold"), cursor="hand2", bd=0).pack(side="left", padx=9)
        dlg.protocol("WM_DELETE_WINDOW", lambda: answer(False))
        self._center(dlg, 3)
        state = {"left": int(timeout_s)}

        def tick():
            if not dlg.winfo_exists() or result[0] is not None:
                return
            countdown.configure(text="Automatisch abgelehnt in %d s" % state["left"])
            state["left"] -= 1
            answer(False) if state["left"] < 0 else dlg.after(1000, tick)

        tick()

    # ---- Dauerhaftes Sitzungs-Banner ----
    def show_banner(self, who, on_disconnect):
        b = self.banner = tk.Toplevel(self.root)
        b.overrideredirect(True); b.configure(bg=RED); b.attributes("-topmost", True)
        try:
            b.attributes("-alpha", 0.96)
        except Exception:
            pass
        frm = tk.Frame(b, bg=RED); frm.pack(fill="both", expand=True, padx=14, pady=7)
        tk.Label(frm, text="●", bg=RED, fg="#FFFFFF", font=ui_font(12)).pack(side="left", padx=(2, 8))
        tk.Label(frm, text="Fernwartung aktiv – %s sieht und steuert diesen Bildschirm" % who,
                 bg=RED, fg="#FFFFFF", font=ui_font(10, "bold")).pack(side="left")
        tk.Button(frm, text="Trennen", command=on_disconnect, bg="#FFFFFF", fg=RED, relief="flat",
                  padx=14, pady=3, font=ui_font(10, "bold"), cursor="hand2", bd=0).pack(side="left", padx=14)
        b.update_idletasks()
        b.geometry("+%d+%d" % ((b.winfo_screenwidth() - b.winfo_width()) // 2, 8))
        self._pulse(b, 0)
        if self.tray:
            self.tray.set_session(who)

    def _pulse(self, b, step):
        if not b.winfo_exists():
            return
        try:
            b.attributes("-alpha", 0.8 + 0.18 * abs(((step % 20) / 10.0) - 1))
        except Exception:
            pass
        b.after(80, lambda: self._pulse(b, step + 1))

    def hide_banner(self):
        if self.banner:
            try:
                self.banner.destroy()
            except Exception:
                pass
            self.banner = None
        if self.tray:
            self.tray.set_session(None)

    # ---- Chat-Fenster (waehrend der Sitzung) ----
    def show_chat(self, on_send):
        if getattr(self, "chat", None) and self.chat.winfo_exists():
            self.chat.deiconify(); return
        w = self.chat = tk.Toplevel(self.root); w.title("Chat – Fernwartung"); w.configure(bg=BG)
        _set_icon(w)
        gradient_header(w, 360, "  💬  Chat", height=48).pack()
        self.chat_log = tk.Text(w, width=42, height=13, bg=CARD, fg=FG, relief="flat", wrap="word", state="disabled",
                                font=ui_font(10), padx=10, pady=8); self.chat_log.pack(padx=12, pady=(12, 6))
        self.chat_log.tag_configure("meta", foreground=FAINT, font=ui_font(8, "bold"))
        self.chat_log.tag_configure("me", foreground=ACC2)
        self.chat_log.tag_configure("them", foreground=FG)
        row = tk.Frame(w, bg=BG); row.pack(fill="x", padx=12, pady=(0, 12))
        ent = tk.Entry(row, bg=PANEL, fg=FG, relief="flat", insertbackground=FG, font=ui_font(11)); ent.pack(side="left", fill="x", expand=True, ipady=6)
        def go(_=None):
            t = ent.get().strip()
            if t:
                on_send(t); self.add_chat(t, True); ent.delete(0, "end")
        ent.bind("<Return>", go)
        tk.Button(row, text="Senden", command=go, bg=ACC, fg="#0C0A26", relief="flat",
                  font=ui_font(10, "bold"), cursor="hand2", bd=0, padx=12).pack(side="left", padx=(8, 0))
        w.protocol("WM_DELETE_WINDOW", w.withdraw)
        self._center(w, 2)

    def add_chat(self, text, me):
        try:
            if not getattr(self, "chat", None) or not self.chat.winfo_exists():
                return
            self.chat.deiconify()
            hh = time.strftime("%H:%M")
            self.chat_log.configure(state="normal")
            self.chat_log.insert("end", ("Du" if me else "Techniker") + " · " + hh + "\n", "meta")
            self.chat_log.insert("end", text + "\n", ("me" if me else "them"))
            self.chat_log.see("end"); self.chat_log.configure(state="disabled")
        except Exception:
            pass

    # ---- Status-Fenster der Vollversion (Host) ----
    MODES = [
        ("ask", "Fragen", "Bei jeder Verbindung wird hier am Gerät erst gefragt."),
        ("password", "Passwort", "Zugriff nur mit dem Zugriffs-Passwort – ohne Nachfrage."),
        ("allow", "Automatisch", "Verbindet sofort ohne Nachfrage – nur für eigene, sichere Geräte."),
        ("off", "Gesperrt", "Es sind keine eingehenden Verbindungen möglich."),
    ]

    def show_host(self, name, ident, cb):
        """cb: dict mit close, open, mode(mode), pwstyle(style), pwaction()"""
        W = 468
        self.host_ident = ident
        self._pw_plain = ""
        self._pw_style = "random"
        w = self.main = tk.Toplevel(self.root); w.title(APP_NAME + " – Vollversion"); w.configure(bg=BG); w.resizable(False, False)
        _set_icon(w)
        # Fenster schließen = läuft im Hintergrund weiter (Symbol im Infobereich),
        # das Taskleisten-/Dock-Symbol verschwindet. Beenden nur über „Beenden“.
        w.protocol("WM_DELETE_WINDOW", self.hide_to_tray)
        pad = tk.Frame(w, bg=BG); pad.pack(fill="both", expand=True)
        gradient_header(pad, W, "  " + BRAND, "Fernwartung · Vollversion").pack()
        # Geräte-Karte (abgerundet) mit großer ID und Kopier-Knopf
        cw = W - 68
        cc = self._ident_cv = tk.Canvas(pad, width=cw, height=132, bg=BG, highlightthickness=0, bd=0); cc.pack(padx=34, pady=(16, 8))
        round_rect(cc, 1, 1, cw - 1, 131, 18, fill=CARD, outline=LINE)
        cc.create_text(22, 24, anchor="w", text="DIESES GERÄT", fill=ACC2, font=ui_font(9, "bold"))
        cc.create_text(22, 52, anchor="w", text=name, fill=FG, font=ui_font(17, "bold"))
        cc.create_text(22, 92, anchor="w", text="ID", fill=MUT, font=ui_font(9, "bold"))
        self._ident_item = cc.create_text(22, 110, anchor="w", text=ident, fill=ACC2, font=ui_font(16, "bold"))
        _copybtn = tk.Button(cc, text="ID kopieren", command=self._copy_ident, bg=PANEL, fg=FG, activebackground="#2A3150",
                             relief="flat", padx=12, pady=5, font=ui_font(9, "bold"), cursor="hand2", bd=0)
        cc.create_window(cw - 14, 101, anchor="e", window=_copybtn)
        # Live-Status + letzter Zugriff
        st = tk.Frame(pad, bg=BG); st.pack(padx=34, pady=(0, 2), anchor="w")
        self.status_dot = tk.Label(st, text="●", bg=BG, fg="#F5B14C", font=ui_font(10)); self.status_dot.pack(side="left", padx=(0, 6))
        self.status_lbl = tk.Label(st, text="Verbinde mit dem Intranet …", bg=BG, fg=MUT, font=ui_font(10)); self.status_lbl.pack(side="left")
        self.host_status = self.status_lbl   # Kompatibilität
        self.host_last = tk.Label(pad, text="Letzter Zugriff: noch keiner", bg=BG, fg=FAINT, font=ui_font(9)); self.host_last.pack(padx=34, anchor="w", pady=(0, 12))
        # Zugriffsregel (wie TeamViewer/AnyDesk, aber einfacher)
        tk.Label(pad, text="WER DARF ZUGREIFEN?", bg=BG, fg=MUT, font=ui_font(9, "bold")).pack(padx=34, anchor="w")
        seg = tk.Frame(pad, bg=LINE); seg.pack(padx=34, pady=(6, 4), fill="x")
        self._mode_btns = {}
        for i, (key, label, _hint) in enumerate(self.MODES):
            b = tk.Button(seg, text=label, command=lambda k=key: cb["mode"](k), bg=PANEL, fg=MUT, relief="flat",
                          padx=6, pady=8, font=ui_font(10, "bold"), cursor="hand2", bd=0)
            b.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 1, 0))
            seg.grid_columnconfigure(i, weight=1)
            self._mode_btns[key] = b
        self._mode_hint = tk.Label(pad, text="", bg=BG, fg=MUT, font=ui_font(9), wraplength=cw, justify="left")
        self._mode_hint.pack(padx=34, anchor="w", pady=(2, 8))
        # Passwort-Bereich (nur sichtbar bei Modus „Passwort“)
        self.pwpanel = tk.Frame(pad, bg=BG)
        styrow = tk.Frame(self.pwpanel, bg=BG); styrow.pack(anchor="w", fill="x")
        tk.Label(styrow, text="Passwort-Art:", bg=BG, fg=MUT, font=ui_font(9, "bold")).pack(side="left", padx=(0, 8))
        self._pwstyle_btns = {}
        for key, label in (("random", "Zufällig (pro Sitzung)"), ("fixed", "Fest")):
            b = tk.Button(styrow, text=label, command=lambda k=key: cb["pwstyle"](k), bg=PANEL, fg=MUT, relief="flat",
                          padx=10, pady=4, font=ui_font(9, "bold"), cursor="hand2", bd=0)
            b.pack(side="left", padx=(0, 6)); self._pwstyle_btns[key] = b
        disp = tk.Frame(self.pwpanel, bg=BG); disp.pack(anchor="w", fill="x", pady=(8, 0))
        self._pw_display = tk.Label(disp, text="—", bg=CARD, fg=FG, font=ui_font(19, "bold"), padx=14, pady=6); self._pw_display.pack(side="left")
        self._pw_copy = tk.Button(disp, text="Kopieren", command=self._copy_pw, bg=PANEL, fg=FG, relief="flat",
                                  padx=10, pady=6, font=ui_font(9, "bold"), cursor="hand2", bd=0); self._pw_copy.pack(side="left", padx=6)
        self._pw_action = tk.Button(disp, text="🔄 Neu", command=lambda: cb["pwaction"](), bg=PANEL, fg=FG, relief="flat",
                                    padx=10, pady=6, font=ui_font(9, "bold"), cursor="hand2", bd=0); self._pw_action.pack(side="left")
        self._pw_note = tk.Label(self.pwpanel, text="", bg=BG, fg=FAINT, font=ui_font(8), wraplength=cw, justify="left")
        self._pw_note.pack(anchor="w", pady=(6, 2))
        # Update-Hinweis (zunächst versteckt)
        self.update_bar = tk.Frame(pad, bg="#15321F")
        self._update_lbl = tk.Label(self.update_bar, text="", bg="#15321F", fg="#8CE0B4",
                                    font=ui_font(10, "bold")); self._update_lbl.pack(side="left", padx=(14, 8), pady=9)
        self._update_later = tk.Button(self.update_bar, text="Später", bg="#15321F", fg="#8CE0B4", relief="flat",
                                       padx=8, pady=4, font=ui_font(9, "bold"), cursor="hand2", bd=0,
                                       command=self.update_bar.pack_forget)
        self._update_later.pack(side="right", padx=(0, 10), pady=9)
        self._update_btn = tk.Button(self.update_bar, text="Jetzt aktualisieren", bg=OK, fg="#06250F", relief="flat",
                                     padx=12, pady=4, font=ui_font(9, "bold"), cursor="hand2", bd=0); self._update_btn.pack(side="right", pady=9)
        # Windows: Adminrechte-Hinweis / -Knopf (für Admin-Fenster & UAC-Abfragen)
        if IS_WIN:
            arow = tk.Frame(pad, bg=BG); arow.pack(padx=34, pady=(4, 0), anchor="w")
            if is_admin():
                tk.Label(arow, text="🛡 Läuft mit Administratorrechten", bg=BG, fg=OK,
                         font=ui_font(9, "bold")).pack(side="left")
            elif cb.get("admin"):
                tk.Button(arow, text="🛡 Als Administrator neu starten", command=cb["admin"],
                          bg=PANEL, fg=FG, activebackground="#2A3150", relief="flat",
                          padx=12, pady=6, font=ui_font(9, "bold"), cursor="hand2", bd=0).pack(side="left")
        # Aktionen
        act = tk.Frame(pad, bg=BG); act.pack(padx=34, pady=(14, 6), fill="x")
        tk.Button(act, text="Intranet öffnen", command=cb["open"], bg=ACC, fg="#0C0A26", activebackground="#a99bff",
                  relief="flat", padx=12, pady=7, font=ui_font(10, "bold"), cursor="hand2", bd=0).pack(side="left")
        tk.Button(act, text="Im Hintergrund", command=self.hide_to_tray, bg=PANEL, fg=FG, activebackground="#2A3150",
                  relief="flat", padx=12, pady=7, font=ui_font(10, "bold"), cursor="hand2", bd=0).pack(side="left", padx=8)
        if cb.get("checkupdate"):
            tk.Button(act, text="Nach Updates suchen", command=cb["checkupdate"], bg=PANEL, fg=MUT, activebackground="#2A3150",
                      relief="flat", padx=12, pady=7, font=ui_font(10, "bold"), cursor="hand2", bd=0).pack(side="left")
        tk.Button(act, text="Beenden", command=cb["close"], bg=PANEL, fg=MUT, activebackground="#3A2130",
                  relief="flat", padx=12, pady=7, font=ui_font(10, "bold"), cursor="hand2", bd=0).pack(side="right")
        _vshow = ("Version " + AGENT_VERSION) if AGENT_VERSION != "0" else "Entwicklungs-Version"
        tk.Label(pad, text="🔒 Ende-zu-Ende verschlüsselt · " + _vshow, bg=BG, fg=FAINT,
                 font=ui_font(8)).pack(pady=(6, 14))
        self.set_host_mode("ask", False)
        self._center(w, 3); w.deiconify()

    def set_ident(self, pub_id):
        """ersetzt die angezeigte Geräte-ID durch die kurze Nummer (wie TeamViewer)."""
        try:
            digits = "".join(ch for ch in str(pub_id) if ch.isdigit())
            if not digits:
                return
            self.host_ident = digits
            pretty = digits
            if len(digits) == 9:
                pretty = digits[0:3] + " " + digits[3:6] + " " + digits[6:9]
            self._ident_cv.itemconfigure(self._ident_item, text=pretty)
        except Exception:
            pass

    def _copy_pw(self):
        try:
            if self._pw_plain:
                self.root.clipboard_clear(); self.root.clipboard_append(self._pw_plain)
                self._pw_copy.configure(text="Kopiert ✓")
                self.root.after(1400, lambda: self._pw_copy.configure(text="Kopieren"))
        except Exception:
            pass

    def set_pw_style(self, style):
        """Hebt die gewählte Passwort-Art hervor und passt Knöpfe/Hinweis an."""
        self._pw_style = style
        try:
            for key, b in getattr(self, "_pwstyle_btns", {}).items():
                on = key == style
                b.configure(bg=(ACC2 if on else PANEL), fg=("#06281C" if on else MUT))
            if style == "random":
                self._pw_action.configure(text="🔄 Neu")
                self._pw_copy.pack(side="left", padx=6)
                self._pw_note.configure(text="Das Passwort wechselt nach jeder Sitzung. Sag es der Person, die sich verbindet.")
            else:
                self._pw_action.configure(text="Ändern")
                self._pw_copy.pack_forget()
                self._pw_note.configure(text="Festes Passwort – bleibt gleich, bis du es änderst. Aus Sicherheitsgründen wird es nicht angezeigt.")
        except Exception:
            pass

    def set_pw_value(self, text):
        """Zeigt das aktuelle (zufällige) Passwort groß an; bei festem Passwort Punkte."""
        try:
            self._pw_plain = text if self._pw_style == "random" else ""
            if self.tray:
                self.tray.refresh()
            self._pw_display.configure(text=(text if (self._pw_style == "random" and text) else ("●●●●●●" if self._pw_style == "fixed" else "—")))
        except Exception:
            pass

    def _copy_ident(self, quiet=False):
        try:
            self.root.clipboard_clear(); self.root.clipboard_append(getattr(self, "host_ident", ""))
            if quiet:
                self.notify("Geräte-ID %s kopiert." % self.pretty_ident())
            else:
                self.info(APP_NAME, "Geräte-ID kopiert.")
        except Exception:
            pass

    def pretty_ident(self):
        d = str(getattr(self, "host_ident", "") or "")
        return (d[0:3] + " " + d[3:6] + " " + d[6:9]) if (len(d) == 9 and d.isdigit()) else (d or "–")

    # ---- Im Hintergrund weiterlaufen (Infobereich) ----
    def hide_to_tray(self, first_start=False):
        """Fenster ausblenden – das Programm läuft weiter. Mit Symbol im Infobereich
        verschwindet auch das Taskleisten-/Dock-Symbol; ohne (Fallback) wird minimiert."""
        if not self.main:
            return
        if not (self.tray and self.tray.ok):
            try:
                self.main.iconify()
            except Exception:
                pass
            return
        try:
            self.main.withdraw()
        except Exception:
            pass
        _mac_dock(False)
        if not first_start and not load_config().get("trayHint"):
            update_config(trayHint=True)
            msg = ("Die Fernwartung läuft im Hintergrund weiter und bleibt erreichbar.\n"
                   "Wieder öffnen: über das Symbol %s – oder das Programm einfach nochmal starten.\n"
                   "Ganz beenden: Symbol → „Beenden“."
                   % ("oben in der Menüleiste" if IS_MAC else "unten rechts im Infobereich (neben der Uhr)"))
            if not self.tray.notify(msg):
                self.info(APP_NAME, msg)

    def show_window(self):
        if not self.main:
            return
        _mac_dock(True)
        try:
            self.main.deiconify(); self.main.lift()
            self.main.attributes("-topmost", True)
            self.main.after(250, lambda: self.main.attributes("-topmost", False))
            self.main.focus_force()
        except Exception:
            pass

    def notify(self, text):
        """Kurze Benachrichtigung über das Tray-Symbol (falls vorhanden)."""
        try:
            if self.tray and self.tray.ok:
                self.tray.notify(text)
        except Exception:
            pass

    def set_host_mode(self, mode, has_pw):
        """Hebt die aktive Zugriffsregel hervor und zeigt den passenden Hinweis."""
        try:
            self.cur_mode = mode
            if self.tray:
                self.tray.refresh()
            for key, b in getattr(self, "_mode_btns", {}).items():
                on = key == mode
                b.configure(bg=(ACC if on else PANEL), fg=("#0C0A26" if on else MUT))
            hint = dict((k, h) for k, _l, h in self.MODES).get(mode, "")
            self._mode_hint.configure(text=hint)
            # Passwort-Bereich nur bei Modus „Passwort“ zeigen
            if mode == "password":
                if not self.pwpanel.winfo_ismapped():
                    self.pwpanel.pack(padx=34, fill="x", pady=(0, 4), after=self._mode_hint)
            else:
                self.pwpanel.pack_forget()
        except Exception:
            pass

    def set_last_access(self, ts, by):
        try:
            if not ts:
                self.host_last.configure(text="Letzter Zugriff: noch keiner"); return
            import time as _t
            secs = max(0, int(_t.time()) - int(ts) // 1000 if ts > 10 ** 12 else int(_t.time()) - int(ts))
            if secs < 90:
                rel = "gerade eben"
            elif secs < 3600:
                rel = "vor %d Min." % (secs // 60)
            elif secs < 86400:
                rel = "vor %d Std." % (secs // 3600)
            else:
                rel = "vor %d Tagen" % (secs // 86400)
            self.host_last.configure(text="Letzter Zugriff: %s%s" % ((by + ", ") if by else "", rel))
        except Exception:
            pass

    def open_url(self, url):
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception:
            pass

    def show_update(self, info, on_update):
        """Zeigt den Update-Hinweis mit Ein-Klick-Aktualisierung."""
        try:
            ver = info.get("ver") if isinstance(info, dict) else info
            self._update_lbl.config(text="⬆  Version %s ist verfügbar" % ver)
            self._update_btn.config(text="Jetzt aktualisieren", state="normal",
                                    command=lambda: (self._update_btn.config(state="disabled", text="…"),
                                                     self._update_later.pack_forget(), on_update(info)))
            try:
                self._update_later.pack(side="right", padx=(0, 10), pady=9)
            except Exception:
                pass
            if not self.update_bar.winfo_ismapped():
                self.update_bar.pack(padx=34, pady=(2, 6), fill="x")
        except Exception:
            pass

    def set_update_progress(self, text):
        try:
            self._update_lbl.config(text="⬆  " + text)
            if not self.update_bar.winfo_ismapped():
                self.update_bar.pack(padx=34, pady=(2, 6), fill="x")
        except Exception:
            pass

    def ask_text(self, title, prompt, show=None):
        try:
            from tkinter import simpledialog
            return simpledialog.askstring(title, prompt, show=show, parent=self.root)
        except Exception:
            return None

    def info(self, title, text):
        try:
            from tkinter import messagebox
            messagebox.showinfo(title, text)
        except Exception:
            pass

    def _center(self, w, div=2):
        w.update_idletasks()
        sw, sh = w.winfo_screenwidth(), w.winfo_screenheight()
        w.geometry("+%d+%d" % ((sw - w.winfo_width()) // 2, (sh - w.winfo_height()) // div))

    def run_soon(self, fn):
        self.root.after(0, fn)


# ---------------------------------------------------------------------------
# Infobereich / Menüleiste (Tray-Symbol) – nur Vollversion
# ---------------------------------------------------------------------------
def _mac_dock(visible):
    """macOS: Dock-Symbol ein-/ausblenden (Fenster zu = kein Dock-Symbol mehr)."""
    if not IS_MAC:
        return
    try:
        from AppKit import NSApplication
        app = NSApplication.sharedApplication()
        app.setActivationPolicy_(0 if visible else 1)   # 0 = normal, 1 = nur Menüleiste
        if visible:
            app.activateIgnoringOtherApps_(True)
    except Exception:
        pass


class Tray:
    """Symbol im Infobereich (Windows) bzw. in der Menüleiste (macOS) mit
    Schnellaktionen. Die Farbe des Punkts zeigt den Zustand:
    grün = bereit, orange = verbindet/offline, rot = Sitzung läuft."""

    COLORS = {"ok": (91, 214, 160, 255), "wait": (245, 177, 76, 255), "busy": (224, 72, 95, 255)}

    def __init__(self, ui, actions):
        self.ui = ui
        self.a = actions          # dict: show, copyid, disconnect, mode(k), copypw, newpw, open, update, quit
        self.icon = None
        self.ok = False
        self.state = "wait"
        self.status = "Verbinde mit dem Intranet …"
        self.who = None
        self._base = None
        self._imgs = {}

    # Aktionen kommen bei Windows aus dem Tray-Thread → immer in den Tk-Thread geben
    def _do(self, name, *args):
        fn = self.a.get(name)
        if fn:
            self.ui.run_soon(lambda: fn(*args))

    def _act(self, name, *args):
        def cb(icon, item):
            self._do(name, *args)
        return cb

    def _mode_checked(self, key):
        def chk(item):
            return self.ui.cur_mode == key
        return chk

    def _image(self, state):
        if state in self._imgs:
            return self._imgs[state]
        from PIL import Image, ImageDraw
        if self._base is None:
            self._base = Image.open(resource_path(os.path.join("assets", "icon-64.png"))).convert("RGBA").resize((64, 64))
        img = self._base.copy()
        d = ImageDraw.Draw(img)
        r = 12; x0 = 64 - 2 * r - 2; y0 = 64 - 2 * r - 2
        d.ellipse((x0 - 3, y0 - 3, x0 + 2 * r + 3, y0 + 2 * r + 3), fill=(17, 20, 31, 255))
        d.ellipse((x0, y0, x0 + 2 * r, y0 + 2 * r), fill=self.COLORS.get(state, self.COLORS["wait"]))
        self._imgs[state] = img
        return img

    def _title(self):
        t = APP_NAME + " – " + (("Sitzung mit %s" % self.who) if self.who else self.status)
        return t[:120]   # Windows erlaubt nur kurze Tooltips

    def start(self):
        try:
            import pystray
        except Exception:
            return False
        M = pystray.MenuItem
        SEP = pystray.Menu.SEPARATOR
        ui = self.ui
        modes = pystray.Menu(*[M(label, self._act("mode", key), checked=self._mode_checked(key), radio=True)
                               for key, label, _h in UI.MODES])
        menu = pystray.Menu(
            M("Fenster öffnen", self._act("show"), default=True),
            M(lambda item: "Geräte-ID %s kopieren" % ui.pretty_ident(), self._act("copyid")),
            SEP,
            M(lambda item: "Sitzung trennen (%s)" % (self.who or ""), self._act("disconnect"),
              visible=lambda item: bool(self.who)),
            M("Wer darf zugreifen?", modes),
            M(lambda item: "Passwort kopieren (%s)" % (ui._pw_plain or ""), self._act("copypw"),
              visible=lambda item: ui.cur_mode == "password" and ui._pw_style == "random" and bool(ui._pw_plain)),
            M("Neues Passwort erzeugen", self._act("newpw"),
              visible=lambda item: ui.cur_mode == "password" and ui._pw_style == "random"),
            SEP,
            M("Intranet öffnen", self._act("open")),
            M("Nach Updates suchen", self._act("update")),
            SEP,
            M("Beenden", self._act("quit")),
        )
        try:
            self.icon = pystray.Icon("AlexReviewitFernwartung", self._image(self.state), self._title(), menu)
            if IS_MAC:
                # macOS: Tk besitzt die Hauptschleife – das Symbol hängt sich dort an
                self.icon.run_detached()
            else:
                threading.Thread(target=self.icon.run, daemon=True).start()
            self.ok = True
        except Exception:
            self.icon = None
            self.ok = False
        return self.ok

    def refresh(self):
        if not self.icon:
            return
        try:
            self.icon.icon = self._image("busy" if self.who else self.state)
            self.icon.title = self._title()
            self.icon.update_menu()
        except Exception:
            pass

    def set_status(self, text, dot):
        self.status = text
        self.state = "ok" if dot in (OK, "#34D399") else ("busy" if dot == RED else "wait")
        self.refresh()

    def set_session(self, who):
        self.who = who
        self.refresh()

    def notify(self, text):
        """True, wenn eine System-Benachrichtigung gezeigt werden konnte."""
        try:
            if self.icon and getattr(self.icon, "HAS_NOTIFICATION", False):
                self.icon.notify(text, APP_NAME)
                return True
        except Exception:
            pass
        return False

    def stop(self):
        try:
            if self.icon:
                self.icon.stop()
        except Exception:
            pass
        self.icon = None
        self.ok = False


# ---------------------------------------------------------------------------
# Nur eine Vollversion gleichzeitig: ein zweiter Start holt das laufende
# Fenster nach vorne (wichtig, weil Schließen das Programm nicht mehr beendet).
# ---------------------------------------------------------------------------
_SINGLE_PORT = int(os.environ.get("IR_SINGLE_PORT", "47613"))
_SINGLE_HELLO = b"ARFW1"


def single_instance(on_show):
    """True = wir sind die erste Instanz. False = es läuft schon eine (die wurde geweckt)."""
    try:
        c = socket.create_connection(("127.0.0.1", _SINGLE_PORT), timeout=0.8)
        try:
            c.settimeout(0.8)
            c.sendall(b"show\n")
            if c.recv(16).startswith(_SINGLE_HELLO):
                return False
        finally:
            c.close()
    except Exception:
        pass
    try:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if IS_WIN and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        srv.bind(("127.0.0.1", _SINGLE_PORT))
        srv.listen(4)
    except Exception:
        return True   # Port anderweitig belegt – dann eben ohne Einzelinstanz-Schutz

    def loop():
        while True:
            try:
                conn, _ = srv.accept()
            except Exception:
                time.sleep(0.5); continue
            try:
                conn.settimeout(1.0)
                data = conn.recv(16)
                conn.sendall(_SINGLE_HELLO)
                if data.startswith(b"show"):
                    on_show()
            except Exception:
                pass
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

    threading.Thread(target=loop, daemon=True).start()
    return True


# ---------------------------------------------------------------------------
# Netzwerk-/Sitzungslogik
# ---------------------------------------------------------------------------
class Agent:
    def __init__(self, ui, mode):
        self.ui = ui
        self.mode = mode
        self.ident = {}
        self.stop = False
        self.pc = None
        self.active_sid = None
        self._disconnect_evt = None
        self.loop = None
        self._mac_hint = False
        self.random_pw = None   # aktuelles Zufallspasswort (Vollversion)

    async def run(self):
        self.loop = asyncio.get_event_loop()
        async with aiohttp.ClientSession() as s:
            sig = Signal(s)
            if self.mode == "quick":
                reg = await sig.call({"action": "register", "name": device_label(), "os": os_label()})
                self.ident = {"code": reg["code"], "key": reg["key"]}
                self.ui.run_soon(lambda: self.ui.set_code(reg["code"]))
            else:
                cfg = load_config()
                if not cfg.get("device") or not cfg.get("token"):
                    raise RuntimeError("Dieses Gerät ist noch nicht eingerichtet (zuerst: --enroll).")
                self.ident = {"device": cfg["device"], "token": cfg["token"]}
                asyncio.ensure_future(self.update_loop())
            await self.poll_loop(sig)

    async def update_loop(self):
        """Prüft regelmäßig auf eine neue Version (nur Vollversion/hinterlegtes Gerät)."""
        await asyncio.sleep(5)
        while not self.stop:
            await self.check_for_update()
            await asyncio.sleep(UPDATE_EVERY)

    async def check_for_update(self):
        try:
            res = await self.loop.run_in_executor(None, lambda: check_update(self.mode))
            if res and hasattr(self.ui, "show_update"):
                self.ui.run_soon(lambda r=res: self.ui.show_update(r, self.start_update))
            return res
        except Exception:
            return None

    def start_update(self, info):
        """Lädt den passenden Installer herunter und startet ihn (ein Klick)."""
        threading.Thread(target=self._do_update, args=(info,), daemon=True).start()

    def _do_update(self, info):
        import tempfile
        import urllib.request
        url = (info or {}).get("url")
        if not url:
            self.ui.run_soon(lambda: self.ui.open_url((info or {}).get("page") or RELEASE_LATEST))
            return
        try:
            self.ui.run_soon(lambda: self.ui.set_update_progress("Lädt herunter …"))
            dest = os.path.join(tempfile.gettempdir(), info.get("name") or "AlexReviewit-Update")
            req = urllib.request.Request(url, headers={"User-Agent": "AlexReviewit-Fernwartung"})
            with urllib.request.urlopen(req, timeout=30) as r:
                total = int(r.headers.get("Content-Length") or 0)
                got = 0
                with open(dest, "wb") as f:
                    while True:
                        chunk = r.read(65536)
                        if not chunk:
                            break
                        f.write(chunk); got += len(chunk)
                        if total:
                            pct = int(got * 100 / total)
                            self.ui.run_soon(lambda p=pct: self.ui.set_update_progress("Lädt herunter … %d %%" % p))
            self.ui.run_soon(lambda: self.ui.set_update_progress("Installation wird gestartet …"))
            # Installer starten – danach beendet sich das Programm, damit es ersetzt werden kann
            if IS_WIN:
                os.startfile(dest)   # noqa: S606 – vom Nutzer ausgelöstes Update
            elif IS_MAC:
                import subprocess
                subprocess.Popen(["open", dest])
            else:
                self.ui.run_soon(lambda: self.ui.open_url(info.get("page") or RELEASE_LATEST)); return
            self.ui.run_soon(lambda: (self.ui.info(APP_NAME,
                "Das Update wurde geladen und der Installer gestartet.\n"
                "Bitte den Anweisungen folgen – dieses Fenster schließt sich jetzt."), self.request_quit()))
        except Exception as e:
            msg = str(e)
            self.ui.run_soon(lambda: (self.ui.set_update_progress("Update fehlgeschlagen"),
                                      self.ui.info(APP_NAME,
                "Automatisches Update nicht möglich (%s).\n\nBitte lade die neue Version von der Webseite herunter." % msg),
                                      self.ui.open_url(info.get("page") or RELEASE_LATEST)))

    async def poll_loop(self, sig):
        while not self.stop:
            try:
                payload = {"action": "poll"}
                payload.update(self.ident)
                if self.mode == "service":
                    payload["os"] = os_label()
                res = await sig.call(payload)
                self.ui.run_soon(lambda: self.ui.set_status("Bereit – warte auf Verbindung …", MUT, "#34D399"))
                sess = res.get("session")
                if sess and sess.get("sid") and sess["sid"] != self.active_sid:
                    # WICHTIG: Liegt eine Sitzung an, schickt der Server die Zugriffsregel
                    # IN der Sitzung mit (session.unattended). Früher wurde nur oben
                    # nachgesehen – dort fehlt sie dann, und es wurde immer auf „Fragen“
                    # zurückgefallen: „Automatisch“ fragte trotzdem nach und lehnte
                    # ohne jemanden am Gerät nach 30 s ab.
                    rule = sess.get("unattended") or res.get("unattended") or "ask"
                    await self.handle_session(sig, sess, rule)
            except Exception:
                self.ui.run_soon(lambda: self.ui.set_status("Verbinde mit dem Intranet …", "#F5B14C", "#F5B14C"))
            await asyncio.sleep(POLL_SECS)

    async def handle_session(self, sig, sess, unattended):
        sid = sess["sid"]; who = sess.get("byName", "Ein Techniker")
        self.ui.run_soon(lambda: self.ui.set_status("Anfrage von %s …" % who, ACC2, ACC2))
        allow = False
        if self.mode == "quick" or unattended == "ask":
            result = [None]
            self.ui.run_soon(lambda: self.ui.ask_consent(who, 30, result))
            while result[0] is None and not self.stop:
                await asyncio.sleep(0.2)
            allow = bool(result[0])
        elif unattended in ("allow", "password"):
            # „Automatisch" und „Passwort" sind unbeaufsichtigt: beim Passwort-Modus
            # hat der Server das Zugriffs-Passwort bereits geprüft, bevor die Sitzung
            # überhaupt entstanden ist – hier wird daher nicht erneut nachgefragt.
            allow = True
            # trotzdem sichtbar machen, dass sich jemand verbindet (Banner folgt gleich)
            if hasattr(self.ui, "notify"):
                self.ui.run_soon(lambda: self.ui.notify("%s verbindet sich – ohne Nachfrage erlaubt (Regel „%s“)."
                                                        % (who, "Passwort" if unattended == "password" else "Automatisch")))
        elif unattended == "off":
            allow = False
        if not allow:
            await sig.call(dict({"action": "decline", "sid": sid, "reason": "am Gerät abgelehnt"}, **self.ident))
            self.ui.run_soon(lambda: self.ui.set_status("Anfrage abgelehnt.", MUT, "#8A93A6"))
            return
        await sig.call(dict({"action": "accept", "sid": sid}, **self.ident))
        if hasattr(self.ui, "set_last_access"):
            self.ui.run_soon(lambda: self.ui.set_last_access(int(time.time()), who))
        try:
            await self.run_session(sig, sid, who)
        finally:
            self.active_sid = None
            self.ui.run_soon(self.ui.hide_banner)
            self.ui.run_soon(lambda: self.ui.set_status("Sitzung beendet. Bereit.", MUT, "#34D399"))
            if self.mode == "quick":
                try:
                    reg = await sig.call({"action": "register", "name": device_label(), "os": os_label()})
                    self.ident = {"code": reg["code"], "key": reg["key"]}
                    self.ui.run_soon(lambda: self.ui.set_code(reg["code"]))
                except Exception:
                    pass
            else:
                # Vollversion mit Zufallspasswort: nach jeder Sitzung ein neues erzeugen
                try:
                    if load_config().get("pwstyle") == "random":
                        await self.rotate_random_pw(sig)
                except Exception:
                    pass

    async def rotate_random_pw(self, sig):
        pw = gen_password()
        await sig.call(dict({"action": "setpw", "password": pw}, **self.ident))
        self.random_pw = pw
        if hasattr(self.ui, "set_pw_value"):
            self.ui.run_soon(lambda: (self.ui.set_pw_style("random"), self.ui.set_pw_value(pw)))

    async def run_session(self, sig, sid, who):
        self.active_sid = sid
        self.ui.run_soon(lambda: self.ui.set_status("Verbindung wird aufgebaut …", ACC2, ACC2))
        off = await sig.call(dict({"action": "getOffer", "sid": sid}, **self.ident))
        offer = off.get("offer")
        if not offer:
            for _ in range(12):
                await asyncio.sleep(0.6)
                off = await sig.call(dict({"action": "getOffer", "sid": sid}, **self.ident))
                offer = off.get("offer")
                if offer:
                    break
        if not offer:
            raise RuntimeError("Kein Angebot erhalten")
        ice = [RTCIceServer(**srv) if isinstance(srv, dict) else RTCIceServer(urls=srv) for srv in off.get("ice", [])]
        self.pc = pc = RTCPeerConnection(RTCConfiguration(iceServers=ice) if ice else None)
        track = ScreenTrack()
        handler = InputHandler(track)
        pc.addTrack(track)
        self._disconnect_evt = asyncio.Event()

        self._dc = None
        recv = {}   # laufende Datei-Empfaenge

        def save_file(name, b64):
            import base64
            folder = os.path.join(os.path.expanduser("~"), "Desktop", "AlexReviewit-Empfangen")
            try:
                os.makedirs(folder, exist_ok=True)
            except Exception:
                folder = os.path.expanduser("~")
            safe = "".join(c for c in (name or "datei") if c not in '\\/:*?"<>|').strip() or "datei"
            path = os.path.join(folder, safe)
            n = 1
            while os.path.exists(path):
                base, ext = os.path.splitext(os.path.join(folder, safe)); path = "%s (%d)%s" % (base, n, ext); n += 1
            with open(path, "wb") as f:
                f.write(base64.b64decode(b64))
            return os.path.basename(path)

        def send_dc(o):
            try:
                if self._dc and self._dc.readyState == "open":
                    self._dc.send(json.dumps(o))
            except Exception:
                pass

        @pc.on("datachannel")
        def on_dc(channel):
            self._dc = channel

            @channel.on("message")
            def on_msg(message):
                try:
                    m = json.loads(message)
                except Exception:
                    return
                t = m.get("t")
                if t == "hello":
                    send_dc({"t": "mon", "list": track.monitor_list(), "cur": track.index})
                elif t == "setmon":
                    track.set_monitor(int(m.get("i", 0)))
                elif t == "clip":
                    self.ui.run_soon(lambda s=str(m.get("s", "")): self._set_clipboard(s))
                elif t == "chat":
                    self.ui.run_soon(lambda s=str(m.get("s", "")): (self.ui.show_chat(lambda x: send_dc({"t": "chat", "s": x})), self.ui.add_chat(s, False)))
                elif t == "file-begin":
                    recv[m.get("id")] = {"name": m.get("name", "datei"), "parts": []}
                elif t == "file-chunk":
                    r = recv.get(m.get("id"));  r and r["parts"].append(m.get("data", ""))
                elif t == "file-end":
                    r = recv.pop(m.get("id"), None)
                    if r:
                        try:
                            nm = save_file(r["name"], "".join(r["parts"]))
                            send_dc({"t": "file-ok", "name": nm})
                            self.ui.run_soon(lambda nm=nm: self.ui.add_chat("Datei empfangen: " + nm + "  (Ordner „AlexReviewit-Empfangen“ auf dem Schreibtisch)", False) if getattr(self.ui, "chat", None) else None)
                        except Exception:
                            pass
                else:
                    handler.handle(m)

        @pc.on("connectionstatechange")
        async def on_state():
            if pc.connectionState in ("failed", "closed", "disconnected"):
                self._disconnect_evt.set()

        await pc.setRemoteDescription(RTCSessionDescription(sdp=offer, type="offer"))
        answer = await pc.createAnswer()
        await pc.setLocalDescription(answer)
        await self._ice_complete(pc)
        await sig.call(dict({"action": "answer", "sid": sid, "sdp": pc.localDescription.sdp}, **self.ident))
        self.ui.run_soon(lambda: self.ui.show_banner(who, self.request_disconnect))
        self.ui.run_soon(lambda: self.ui.set_status("Verbunden mit %s" % who, OK, OK))
        # Mit Adminrechten: UAC-Abfragen für die Dauer der Sitzung steuerbar machen.
        secure_desktop_disable()

        while not self.stop:
            if self._disconnect_evt.is_set():
                break
            if IS_MAC and not self._mac_hint and track.black_frames > 20:
                self._mac_hint = True
                self.ui.run_soon(lambda: self.ui.info(
                    "Bildschirmaufnahme erlauben",
                    "macOS überträgt noch kein Bild.\n\nBitte unter Systemeinstellungen → Datenschutz & Sicherheit →\n"
                    "Bildschirmaufnahme das Programm '%s' erlauben und danach neu starten.\n"
                    "Für die Steuerung zusätzlich 'Bedienungshilfen' erlauben." % APP_NAME))
            try:
                st = await sig.call(dict({"action": "state", "sid": sid}, **self.ident))
                if st.get("state") == "ended":
                    break
            except Exception:
                pass
            await asyncio.sleep(2.0)
        # UAC wieder auf den geschützten Desktop zurückstellen (Normalzustand).
        secure_desktop_restore()
        try:
            await sig.call(dict({"action": "end", "sid": sid, "reason": "beendet"}, **self.ident))
        except Exception:
            pass
        await pc.close()
        self.pc = None

    async def _ice_complete(self, pc):
        if pc.iceGatheringState == "complete":
            return
        evt = asyncio.Event()

        @pc.on("icegatheringstatechange")
        def _chg():
            if pc.iceGatheringState == "complete":
                evt.set()

        try:
            await asyncio.wait_for(evt.wait(), timeout=3.0)
        except asyncio.TimeoutError:
            pass

    def _set_clipboard(self, text):
        try:
            self.ui.root.clipboard_clear(); self.ui.root.clipboard_append(text)
        except Exception:
            pass

    def request_disconnect(self):
        if self._disconnect_evt and self.loop:
            self.loop.call_soon_threadsafe(self._disconnect_evt.set)

    def request_quit(self):
        self.stop = True
        try:
            if getattr(self.ui, "tray", None):
                self.ui.tray.stop()
        except Exception:
            pass
        if self._disconnect_evt and self.loop:
            self.loop.call_soon_threadsafe(self._disconnect_evt.set)
        try:
            self.ui.root.after(300, self.ui.root.destroy)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Einrichtung eines hinterlegten Geräts
# ---------------------------------------------------------------------------
async def do_enroll(enroll_code, name, password=None):
    async with aiohttp.ClientSession() as s:
        sig = Signal(s)
        payload = {"action": "enroll", "enrollCode": enroll_code, "name": name or device_label(), "os": os_label()}
        if password:
            payload["password"] = password
        res = await sig.call(payload)
        save_config({"device": res["device"], "token": res["token"], "name": res.get("name"), "pubId": res.get("pubId", "")})
        return res


async def set_password(password):
    cfg = load_config()
    if not cfg.get("device"):
        raise RuntimeError("nicht eingerichtet")
    async with aiohttp.ClientSession() as s:
        return await Signal(s).call({"action": "setpw", "device": cfg["device"], "token": cfg["token"], "password": password or ""})


async def set_mode(mode):
    cfg = load_config()
    if not cfg.get("device"):
        raise RuntimeError("nicht eingerichtet")
    async with aiohttp.ClientSession() as s:
        return await Signal(s).call({"action": "setmode", "device": cfg["device"], "token": cfg["token"], "mode": mode})


async def get_status():
    cfg = load_config()
    if not cfg.get("device"):
        raise RuntimeError("nicht eingerichtet")
    async with aiohttp.ClientSession() as s:
        return await Signal(s).call({"action": "status", "device": cfg["device"], "token": cfg["token"]})


def run_enroll(args):
    code = args.code
    if not code:
        try:
            code = input("Einrichtungs-Code (6 Stellen, aus dem Intranet): ").strip()
        except EOFError:
            code = ""
    code = "".join(ch for ch in (code or "") if ch.isdigit())[:6]
    if len(code) != 6:
        print("Kein gültiger 6-stelliger Code.")
        return 1
    try:
        res = asyncio.run(do_enroll(code, args.name, getattr(args, "pw", None)))
        print("Gerät eingerichtet:", res.get("name"))
        print("Dauerhaft starten:  --service")
        return 0
    except Exception as e:
        print("Einrichtung fehlgeschlagen:", e)
        return 1


# ---------------------------------------------------------------------------
# Start
# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=APP_NAME)
    ap.add_argument("--service", action="store_true", help="hinterlegtes Gerät (unbeaufsichtigt)")
    ap.add_argument("--edition", choices=["quick", "full"], help="quick = Schnellhilfe, full = Vollversion (Host)")
    ap.add_argument("--enroll", action="store_true", help="Gerät einmalig einrichten")
    ap.add_argument("--code", help="Einrichtungs-Code (bei --enroll)")
    ap.add_argument("--pw", help="Zugriffs-Passwort (optional, bei --enroll)")
    ap.add_argument("--name", help="Anzeigename des Geräts")
    ap.add_argument("--tray", action="store_true", help="Vollversion versteckt im Infobereich starten (Autostart)")
    args, _ = ap.parse_known_args()

    # Sicherheitsnetz: falls eine frühere Sitzung die UAC-Einstellung nicht
    # zurücksetzen konnte (z. B. Absturz), jetzt den Normalzustand herstellen.
    secure_desktop_restore()

    if args.enroll:
        sys.exit(run_enroll(args))

    edition = args.edition or ("full" if args.service else "quick")
    mode = "quick" if edition == "quick" else "service"
    ui = UI(mode)

    # Vollversion läuft schon (z. B. im Infobereich)? Dann nur deren Fenster zeigen.
    if mode == "service" and not single_instance(lambda: ui.run_soon(ui.show_window)):
        try:
            ui.root.destroy()
        except Exception:
            pass
        return

    # Vollversion: erst einrichten, falls noch nicht geschehen
    if mode == "service" and not (load_config().get("device") and load_config().get("token")):
        tmp = tk.Tk(); tmp.withdraw()
        try:
            from tkinter import simpledialog, messagebox
            messagebox.showinfo(APP_NAME, "Vollversion einrichten:\nBitte den 6-stelligen Einrichtungs-Code aus dem Intranet\n(Fernwartung → Gerät hinzufügen) eingeben.\n\nEin Zugriffs-Passwort brauchst du jetzt nicht – das stellst du\nnachher bequem im Programm ein (zufällig oder fest).")
            code = simpledialog.askstring(APP_NAME, "Einrichtungs-Code (6 Stellen):") or ""
            code = "".join(ch for ch in code if ch.isdigit())[:6]
        finally:
            tmp.destroy()
        if len(code) != 6:
            return
        try:
            asyncio.run(do_enroll(code, device_label(), None))
        except Exception as e:
            UI("quick").info(APP_NAME, "Einrichtung fehlgeschlagen: %s" % e)
            return

    agent = Agent(ui, mode)

    def relaunch_admin():
        """Schnellhilfe mit Administratorrechten neu starten (Windows)."""
        try:
            from tkinter import messagebox
            ok = messagebox.askokcancel(
                APP_NAME,
                "Die Schnellhilfe wird mit Administratorrechten neu gestartet.\n\n"
                "• Windows zeigt gleich eine Sicherheitsabfrage – bitte auf „Ja“ tippen.\n"
                "• Danach erscheint ein NEUER Sitzungscode; nenne ihn der helfenden Person.\n\n"
                "Das ist nötig, damit auch Administrator-Fenster und Windows-Abfragen\n"
                "ferngesteuert werden können.")
            if not ok:
                return
        except Exception:
            pass
        if relaunch_as_admin():
            agent.request_quit()
        else:
            ui.info(APP_NAME, "Neustart mit Administratorrechten wurde abgebrochen oder ist fehlgeschlagen.")

    if mode == "quick":
        ui.show_main(agent.request_quit, on_admin=relaunch_admin)
    else:
        cfg = load_config()
        ident = str(cfg.get("device", ""))[-9:].upper() or "–"

        def apply_random():
            """Zufälliges Passwort erzeugen, setzen und anzeigen (Modus = Passwort)."""
            pw = gen_password()
            try:
                asyncio.run(set_password(pw))
                update_config(pwstyle="random")
                agent.random_pw = pw
                ui.run_soon(lambda: (ui.set_host_mode("password", True), ui.set_pw_style("random"), ui.set_pw_value(pw)))
            except Exception as e:
                ui.info(APP_NAME, "Fehler: %s" % e)

        def set_fixed():
            pw = ui.ask_text(APP_NAME, "Festes Zugriffs-Passwort (mind. 4 Zeichen):", show="•")
            if not pw:
                return
            if len(pw) < 4:
                ui.info(APP_NAME, "Passwort zu kurz (mind. 4 Zeichen).")
                return
            try:
                asyncio.run(set_password(pw))
                update_config(pwstyle="fixed")
                agent.random_pw = None
                ui.run_soon(lambda: (ui.set_host_mode("password", True), ui.set_pw_style("fixed"), ui.set_pw_value("")))
                ui.info(APP_NAME, "Festes Passwort gespeichert.")
            except Exception as e:
                ui.info(APP_NAME, "Fehler: %s" % e)

        def on_pwstyle(style):
            if style == "random":
                apply_random()
            else:
                ui.run_soon(lambda: ui.set_pw_style("fixed"))
                set_fixed()

        def on_pwaction():
            if load_config().get("pwstyle", "random") == "fixed":
                set_fixed()
            else:
                apply_random()

        def change_mode(mode):
            if mode == "password":
                style = load_config().get("pwstyle") or "random"
                if style == "fixed":
                    try:
                        st = asyncio.run(get_status())
                    except Exception:
                        st = {}
                    if st.get("hasPw"):
                        try:
                            asyncio.run(set_mode("password"))
                        except Exception as e:
                            ui.info(APP_NAME, "Fehler: %s" % e); return
                        ui.run_soon(lambda: (ui.set_host_mode("password", True), ui.set_pw_style("fixed"), ui.set_pw_value("")))
                    else:
                        set_fixed()
                else:
                    apply_random()
                return
            try:
                r = asyncio.run(set_mode(mode))
                ui.run_soon(lambda m=r.get("unattended", mode), h=r.get("hasPw", False): ui.set_host_mode(m, h))
            except Exception as e:
                ui.info(APP_NAME, "Fehler: %s" % str(e))

        def open_intranet():
            try:
                import webbrowser
                webbrowser.open(BASE_URL + "/fernwartung")
            except Exception:
                pass

        def check_update_now():
            def worker():
                res = check_update(agent.mode)
                if res:
                    ui.run_soon(lambda: ui.show_update(res, agent.start_update))
                else:
                    ui.run_soon(lambda: ui.info(APP_NAME, "Du hast bereits die neueste Version (Version %s)."
                                                % (AGENT_VERSION if AGENT_VERSION != "0" else "–")))
            threading.Thread(target=worker, daemon=True).start()

        ui.show_host(cfg.get("name") or device_label(), ident,
                     {"close": agent.request_quit, "open": open_intranet, "mode": change_mode,
                      "pwstyle": on_pwstyle, "pwaction": on_pwaction, "checkupdate": check_update_now,
                      "admin": relaunch_admin})

        # Symbol im Infobereich / in der Menüleiste mit Schnellaktionen
        def copy_pw_tray():
            ui._copy_pw()
            if ui._pw_plain:
                ui.notify("Passwort kopiert.")

        tray = Tray(ui, {"show": ui.show_window, "copyid": lambda: ui._copy_ident(quiet=True),
                         "disconnect": agent.request_disconnect, "mode": change_mode,
                         "copypw": copy_pw_tray, "newpw": apply_random, "open": open_intranet,
                         "update": check_update_now, "quit": agent.request_quit})
        if tray.start():
            ui.tray = tray
            if args.tray:
                ui.hide_to_tray(first_start=True)

        def load_status():
            try:
                r = asyncio.run(get_status())
                mode = r.get("unattended", "ask"); has_pw = r.get("hasPw", False)
                style = load_config().get("pwstyle") or "random"
                pub = r.get("pubId", "")
                ui.run_soon(lambda: (ui.set_ident(pub) if pub else None,
                                     ui.set_host_mode(mode, has_pw),
                                     ui.set_pw_style(style),
                                     ui.set_last_access(r.get("lastAccess", 0), r.get("lastBy", ""))))
                # Zufalls-Passwort: beim Start frisch erzeugen, damit die Anzeige stimmt
                if mode == "password" and style == "random":
                    apply_random()
            except Exception:
                pass
        threading.Thread(target=load_status, daemon=True).start()

    def net_thread():
        try:
            asyncio.run(agent.run())
        except Exception as e:
            ui.run_soon(lambda: (ui.set_status("Fehler: %s" % e, RED, RED) if getattr(ui, "status_lbl", None) else None))

    threading.Thread(target=net_thread, daemon=True).start()
    try:
        ui.root.mainloop()
    except KeyboardInterrupt:
        pass
    agent.stop = True
    # Beim Beenden sicher den UAC-Normalzustand wiederherstellen.
    secure_desktop_restore()


if __name__ == "__main__":
    main()
