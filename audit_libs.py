#!/usr/bin/env python3
"""
Which Python libraries can the Pyvora app really install?

Pyvora installs libraries with pip on the phone (Python 3.11, Android arm64) from two places:
  * PyPI           : only wheels that contain no compiled code (py3-none-any)
  * Android repo  : https://chaquo.com/pypi-13.1  (wheels built for Android: numpy, pandas, scipy ...)
For every library of a long wish list this script follows the whole chain of dependencies and says
  OK            installable (and from where)
  BUILT IN      already inside the app (tkinter, pygame, kivy)
  BLOCKED       something in the chain has no Android build  -> we would have to build it ourselves
  NOT POSSIBLE  needs things an Android app can not do (control other apps, a desktop screen, Qt ...)

Usage:  audit_libs.py --out report [--extra "name1 name2"]
Writes report/libs-report.md and report/libs.json
"""
import argparse, json, os, re, sys, time, urllib.error, urllib.request
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import InvalidSdistFilename, InvalidWheelFilename, canonicalize_name, parse_sdist_filename, parse_wheel_filename
from packaging.version import InvalidVersion, Version

CHAQUOPY = os.environ.get("CHAQUOPY_INDEX", "https://chaquo.com/pypi-13.1")
PYPI = os.environ.get("PYPI_URL", "https://pypi.org")
PY_FULL = "3.11.8"
ENV = {"python_version": "3.11", "python_full_version": PY_FULL, "sys_platform": "linux", "platform_system": "Linux",
       "os_name": "posix", "platform_machine": "aarch64", "implementation_name": "cpython",
       "platform_python_implementation": "CPython", "platform_release": "", "platform_version": "",
       "implementation_version": PY_FULL, "extra": ""}

# already inside the app (real, not simulated)
BUNDLED = {"kivy": "Kivy 2.3 (real SDL2 + OpenGL ES)", "pygame": "pygame (real SDL2)", "tkinter": "Tk (real)",
           "kivy-garden": "", "pip": "", "setuptools": "", "wheel": ""}
# an Android app can not do these, whatever we build
IMPOSSIBLE = {
    "pyautogui": "controls the mouse / keyboard of a desktop; Android does not allow an app to control other apps",
    "pynput": "global keyboard / mouse hooks do not exist on Android",
    "keyboard": "global keyboard hooks do not exist on Android",
    "mouse": "global mouse hooks do not exist on Android",
    "pygetwindow": "desktop windows do not exist on Android",
    "pyscreeze": "desktop screenshots of other apps are not allowed on Android",
    "pywin32": "Windows only", "pywinauto": "Windows only", "comtypes": "Windows only", "wmi": "Windows only",
    "pywhatkit": "drives a desktop browser with pyautogui",
    "pyqt5": "needs the Qt toolkit for Android (not available as a library)", "pyqt6": "needs the Qt toolkit for Android",
    "pyside6": "needs the Qt toolkit for Android", "pyside2": "needs the Qt toolkit for Android",
    "wxpython": "needs wxWidgets / GTK (desktop)", "pygobject": "needs GTK (desktop)",
    "selenium": "needs a desktop browser + driver", "playwright": "needs desktop browsers",
    "rpi-gpio": "Raspberry Pi pins", "gpiozero": "Raspberry Pi pins", "pybluez": "Linux Bluetooth stack",
    "pyinstaller": "builds desktop executables", "cx-freeze": "builds desktop executables", "py2exe": "Windows only",
}

WISH = {
 "Data science": "numpy pandas scipy matplotlib seaborn plotly bokeh altair scikit-learn scikit-image statsmodels sympy mpmath networkx numba xgboost lightgbm catboost h5py tables pyarrow polars duckdb dask joblib numexpr bottleneck patsy cvxpy shap umap-learn",
 "AI": "tensorflow tflite-runtime keras torch torchvision torchaudio transformers tokenizers onnxruntime openvino mediapipe spacy nltk gensim textblob wordcloud sentence-transformers langchain openai anthropic google-generativeai huggingface-hub safetensors",
 "Images / vision": "pillow opencv-python opencv-python-headless opencv-contrib-python imageio imageio-ffmpeg pillow-heif cairosvg svgwrite pytesseract easyocr pyzbar qrcode python-barcode scikit-video rawpy",
 "Web / network": "requests httpx aiohttp urllib3 websockets websocket-client python-socketio flask django fastapi uvicorn starlette tornado bottle sanic gunicorn paramiko scapy beautifulsoup4 lxml html5lib scrapy mechanize pycurl grpcio protobuf zeroconf pyzmq cloudscraper fake-useragent",
 "Bots / APIs": "telethon python-telegram-bot pyrogram discord.py tweepy instaloader boto3 firebase-admin google-api-python-client gspread pymongo redis sqlalchemy psycopg2-binary mysql-connector-python pymysql aiosqlite peewee tortoise-orm motor",
 "Audio / video": "yt-dlp pytube moviepy pydub ffmpeg-python gtts pyttsx3 speechrecognition pyaudio sounddevice soundfile librosa simpleaudio playsound mutagen vosk edge-tts",
 "Games / GUI": "pygame kivy kivymd customtkinter ttkbootstrap pyglet arcade panda3d ursina pymunk pyopengl moderngl glfw dearpygui pysdl2 pyqt5 pyqt6 pyside6 wxpython",
 "Security": "cryptography pycryptodome pycryptodomex pynacl bcrypt passlib pyjwt pyopenssl certifi keyring argon2-cffi",
 "Files / documents": "openpyxl xlrd xlsxwriter python-docx python-pptx reportlab fpdf2 pypdf pymupdf pdfplumber pikepdf markdown mistune jinja2 pyyaml toml tomli orjson ujson simplejson msgpack jsonschema pyexcel",
 "Tools / utils": "rich tqdm click typer colorama termcolor tabulate prettytable pyfiglet emoji faker python-dateutil pytz tzdata arrow pendulum regex pydantic attrs marshmallow python-dotenv pyperclip psutil watchdog schedule apscheduler celery pytest black flake8 pylint mypy jedi ipython jupyter notebook cython setuptools wheel pygments docopt fire loguru humanize python-slugify unidecode cachetools tenacity",
 "Arabic": "arabic-reshaper python-bidi pyarabic camel-tools farasapy",
 "Maps / geo": "shapely geopandas pyproj fiona folium geopy rasterio",
 "Desktop automation / hardware": "pyautogui pynput keyboard mouse pywin32 pygetwindow pyscreeze pywhatkit pyserial selenium playwright rpi-gpio bleak pyinstaller",
}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


class Net:
    def get(self, url, accept=None, tries=4):
        """bytes, or None when the page does not exist"""
        last = None
        for i in range(tries):
            try:
                h = {"User-Agent": "pyvora-audit"}
                if accept:
                    h["Accept"] = accept
                with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=60) as r:
                    return r.read()
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return None
                last = e
            except Exception as e:      # noqa
                last = e
            time.sleep(1.5 * (i + 1))
        raise RuntimeError("cannot read %s (%s)" % (url, last))


NET = Net()
_chaq_names = None
_chaq = {}
_pypi = {}
_req = {}
_memo = {}


def chaq_names():
    global _chaq_names
    if _chaq_names is None:
        raw = NET.get(CHAQUOPY + "/")
        names = set()
        for h in re.findall(r'href="([^"#?]+)"', (raw or b"").decode("utf-8", "replace")):
            n = h.rstrip("/").rsplit("/", 1)[-1]
            if n and not n.startswith("."):
                names.add(canonicalize_name(n))
        _chaq_names = names
        log("Android repository lists %d projects" % len(names))
    return _chaq_names


def chaq_versions(name):
    """versions that have a wheel for cp311 + Android arm64 (API <= 24)"""
    if name in _chaq:
        return _chaq[name]
    out = set()
    if name in chaq_names():
        raw = NET.get("%s/%s/" % (CHAQUOPY, name))
        for fn in re.findall(r'>([^<>]+\.whl)<', (raw or b"").decode("utf-8", "replace")) + re.findall(r'href="[^"]*?([^"/#?]+\.whl)', (raw or b"").decode("utf-8", "replace")):
            try:
                _, ver, _, tags = parse_wheel_filename(fn)
            except (InvalidWheelFilename, InvalidVersion):
                continue
            for t in tags:
                m = re.fullmatch(r"android_(\d+)_arm64_v8a", t.platform)
                if t.interpreter == "cp311" and m and int(m.group(1)) <= 24:
                    out.add(ver)
    _chaq[name] = out
    return out


def pypi_files(name):
    """{Version: {'pure': bool, 'sdist': bool, 'native': bool}} for the versions usable with Python 3.11"""
    if name in _pypi:
        return _pypi[name]
    raw = NET.get("%s/simple/%s/" % (PYPI, name), accept="application/vnd.pypi.simple.v1+json")
    out = {}
    if raw:
        for f in json.loads(raw).get("files", []):
            if f.get("yanked"):
                continue
            fn = f["filename"]
            try:
                rp = f.get("requires-python")
                if rp and not SpecifierSet(rp).contains(PY_FULL):
                    continue
            except InvalidSpecifier:
                pass
            try:
                if fn.endswith(".whl"):
                    _, ver, _, tags = parse_wheel_filename(fn)
                    kind = "pure" if any(t.platform == "any" and t.abi == "none" and t.interpreter in ("py3", "py311", "cp311") for t in tags) else "native"
                elif fn.endswith((".tar.gz", ".zip")):
                    _, ver = parse_sdist_filename(fn)
                    kind = "sdist"
                else:
                    continue
            except (InvalidWheelFilename, InvalidSdistFilename, InvalidVersion):
                continue
            out.setdefault(ver, {"pure": False, "sdist": False, "native": False})[kind] = True
    _pypi[name] = out
    return out


def requires(name, ver):
    key = (name, str(ver))
    if key not in _req:
        raw = NET.get("%s/pypi/%s/%s/json" % (PYPI, name, ver))
        _req[key] = (json.loads(raw).get("info", {}).get("requires_dist") or []) if raw else []
    return _req[key]


class Res:
    def __init__(self, ok, kind=None, version="", why=None):
        self.ok, self.kind, self.version, self.why = ok, kind, version, why or []


def candidates(name):
    """[(Version, 'android'|'pure')] newest first"""
    c = {}
    for v, f in pypi_files(name).items():
        if f["pure"]:
            c[v] = "pure"
    for v in chaq_versions(name):
        c.setdefault(v, "android")
    return sorted(c.items(), key=lambda x: x[0], reverse=True)


def diagnose(name):
    f = pypi_files(name)
    if not f and name not in chaq_names():
        return "not found on PyPI"
    if any(x["native"] for x in f.values()) and not any(x["pure"] for x in f.values()):
        return "compiled library: PyPI has desktop builds only, no Android build"
    if any(x["sdist"] for x in f.values()):
        return "source only (no wheel): it would have to be built on the phone"
    return "no version for Python 3.11"


def short(why, n=140):
    s = "; ".join(why[:2])
    return s if len(s) <= n else s[: n - 1] + "…"


def solve(name, spec="", extras=frozenset(), depth=0):
    name = canonicalize_name(name)
    key = (name, str(spec), extras)
    if key in _memo:
        return _memo[key]
    _memo[key] = Res(True, "pure", "?")          # a cycle: assume it works
    if name in BUNDLED:
        r = Res(True, "built-in", "", [BUNDLED[name]])
    elif depth > 14:
        r = Res(True, "pure", "?")
    else:
        r = _solve(name, spec, extras, depth)
    _memo[key] = r
    return r


def _solve(name, spec, extras, depth):
    try:
        ss = SpecifierSet(str(spec)) if spec else SpecifierSet()
    except InvalidSpecifier:
        ss = SpecifierSet()
    cands = candidates(name)
    filt = [(v, k) for v, k in cands if ss.contains(v, prereleases=False)] or [(v, k) for v, k in cands if ss.contains(v, prereleases=True)]
    if not filt:
        if cands:
            return Res(False, None, "", ["%s needs %s%s but for Android only %s exists" % (name, name, ss, cands[0][0])])
        return Res(False, None, "", ["%s: %s" % (name, diagnose(name))])
    first_bad = None
    for v, k in filt[:3]:
        bad = []
        for line in requires(name, v):
            try:
                rq = Requirement(line)
            except InvalidRequirement:
                continue
            active = (rq.marker is None) or any(rq.marker.evaluate(dict(ENV, extra=e)) for e in (extras or {""}))
            if not active:
                continue
            r = solve(rq.name, rq.specifier, frozenset(canonicalize_name(x) for x in rq.extras), depth + 1)
            if not r.ok:
                bad.append(short(r.why, 100) if canonicalize_name(rq.name) != name else short(r.why))
        if not bad:
            note = "" if v == filt[0][0] else "older version %s (newest %s is blocked)" % (v, filt[0][0])
            return Res(True, k, str(v), [note] if note else [])
        first_bad = first_bad or bad
    return Res(False, None, "", ["%s needs: %s" % (name, "; ".join(first_bad[:3]))])


def run(names_by_cat):
    rows = []
    for cat, names in names_by_cat.items():
        for n in names:
            c = canonicalize_name(n)
            if c in IMPOSSIBLE:
                rows.append(dict(cat=cat, name=n, status="impossible", how="", why=IMPOSSIBLE[c]))
                continue
            try:
                r = solve(c)
            except Exception as e:      # noqa
                rows.append(dict(cat=cat, name=n, status="error", how="", why=str(e)[:150]))
                continue
            if r.ok:
                st = "builtin" if r.kind == "built-in" else "ok"
                how = {"pure": "PyPI (pure Python)", "android": "Android repo", "built-in": "built in"}[r.kind]
                rows.append(dict(cat=cat, name=n, status=st, how=how, version=r.version, why="; ".join(r.why)))
            else:
                rows.append(dict(cat=cat, name=n, status="blocked", how="", why=short(r.why, 240)))
            log("%-26s %s" % (n, rows[-1]["status"]))
    return rows


ICON = {"ok": "✅", "builtin": "🟦", "blocked": "❌", "impossible": "⛔", "error": "⚠️"}


def report(rows):
    cnt = {}
    for r in rows:
        cnt[r["status"]] = cnt.get(r["status"], 0) + 1
    L = ["# Python libraries on Pyvora (Python 3.11, Android arm64)", "",
         "✅ %d installable · 🟦 %d built in · ❌ %d blocked (need an Android build) · ⛔ %d not possible on Android · ⚠️ %d errors" % (
             cnt.get("ok", 0), cnt.get("builtin", 0), cnt.get("blocked", 0), cnt.get("impossible", 0), cnt.get("error", 0)), ""]
    blocked = [r for r in rows if r["status"] == "blocked"]
    L += ["## ❌ Blocked: no Android build somewhere in the chain", "", "| Library | Why |", "|---|---|"]
    L += ["| %s | %s |" % (r["name"], r["why"].replace("|", "/")) for r in blocked] or ["| (none) | |"]
    L += ["", "## ⛔ Not possible on a phone", "", "| Library | Why |", "|---|---|"]
    L += ["| %s | %s |" % (r["name"], r["why"]) for r in rows if r["status"] == "impossible"]
    L += ["", "## ✅ / 🟦 Works", "", "| Library | How | Version |", "|---|---|---|"]
    L += ["| %s %s | %s | %s |" % (ICON[r["status"]], r["name"], r["how"], r.get("version", "")) for r in rows if r["status"] in ("ok", "builtin")]
    err = [r for r in rows if r["status"] == "error"]
    if err:
        L += ["", "## ⚠️ Could not check", ""] + ["- %s: %s" % (r["name"], r["why"]) for r in err]
    return "\n".join(L) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--extra", default="", help="more library names, separated by spaces")
    a = ap.parse_args()
    cats = {k: v.split() for k, v in WISH.items()}
    extra = a.extra.replace(",", " ").split()
    if extra:
        cats["Your list"] = extra
    rows = run(cats)
    os.makedirs(a.out, exist_ok=True)
    with open(os.path.join(a.out, "libs-report.md"), "w", encoding="utf-8") as f:
        f.write(report(rows))
    with open(os.path.join(a.out, "libs.json"), "w", encoding="utf-8") as f:
        json.dump({"schema": 1, "python": "3.11", "libs": {canonicalize_name(r["name"]): {k: r.get(k, "") for k in ("status", "how", "version", "why")} for r in rows}}, f, indent=1, ensure_ascii=False)
    print(report(rows))


if __name__ == "__main__":
    main()
