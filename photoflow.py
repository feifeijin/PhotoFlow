#!/usr/bin/env python3
"""PhotoFlow - cull RAW shoots and track them through
01_Import -> 02_Working/Raw -> 02_Working/PImages -> 03_Export.

Runs locally (http://127.0.0.1:8765), Python 3 standard library only.
Never deletes or moves anything: picks are COPIED into 02_Working/Raw.
Also watches /Volumes and imports new files from camera cards into 01_Import.
"""
import base64
import hashlib
import math
import operator
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get("PHOTOFLOW_ROOT") or os.path.dirname(APP_DIR)
IMPORT = os.path.join(ROOT, "01_Import")
RAW = os.path.join(ROOT, "02_Working", "Raw")
EDITED = os.path.join(ROOT, "02_Working", "PImages")
EXPORT_DIRS = [os.path.join(ROOT, "03_Export"), os.path.join(ROOT, "05_Distribute")]
STATE = os.path.join(APP_DIR, "state.json")
HISTORY = os.path.join(APP_DIR, "history.jsonl")
SNAPSHOT = os.path.join(APP_DIR, "snapshot.json")
SESSION_GAP = 2 * 3600  # saves less than 2h apart count as one edit session
if os.environ.get("PHOTOFLOW_CACHE"):
    CACHE = os.environ["PHOTOFLOW_CACHE"]
elif sys.platform == "darwin":
    CACHE = os.path.expanduser("~/Library/Caches/PhotoFlow")
else:
    CACHE = os.path.join(APP_DIR, ".cache")
PORT = int(os.environ.get("PHOTOFLOW_PORT", "8765"))
HAVE_SIPS = shutil.which("sips") is not None

RAW_EXT = {".arw", ".dng", ".cr3", ".cr2", ".nef", ".raf", ".rw2", ".orf"}
IMG_EXT = RAW_EXT | {".jpg", ".jpeg", ".heic", ".heif", ".png", ".tif", ".tiff"}
VID_EXT = {".mp4", ".mov", ".m4v"}  # formats the browser can play (Sony XAVC S, phones)
VID_TYPES = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime"}
KEY_RE = re.compile(r"^_?([A-Za-z]{3,4}_?\d{4,5}|\d{8}_\d{6})")
DATE_RE = re.compile(r"^(?:20)?(\d{6})")
LOCK = threading.Lock()
HIST_LOCK = threading.Lock()
PART = ".photoflow-part"
EXPORT_MERGE = 600   # re-writes of the same export file within 10 min = one export
SAVE_THROTTLE = 300  # log at most one save per edited file every 5 min (autosave)
_LAST_LOGGED = {}
JOBS = {}


# ---------------------------------------------------------------- helpers
def key_of(name):
    """DSC07496.ARW / DSC07496.pxd / 'DSC05326　10m.jpg' -> DSC07496"""
    stem = os.path.splitext(name)[0]
    m = KEY_RE.match(stem)
    return (m.group(1) if m else stem).upper()


def date_of(folder):
    m = DATE_RE.match(folder)
    return m.group(1) if m else ""


def nfc(s):
    return unicodedata.normalize("NFC", s or "")


def resolve_shoot(name):
    """Match a shoot name regardless of Unicode normalization (macOS uses NFD)."""
    want = nfc(name)
    for d in subdirs(IMPORT):
        if nfc(d) == want:
            return d
    raise KeyError("Unknown shoot")


def subdirs(d):
    try:
        return sorted(n for n in os.listdir(d)
                      if not n.startswith((".", "_")) and os.path.isdir(os.path.join(d, n)))
    except OSError:
        return []


def list_images(d):
    """{stem: [file names]} for image files directly inside d."""
    out = {}
    try:
        names = os.listdir(d)
    except OSError:
        return out
    for n in names:
        if n.startswith("."):
            continue
        stem, ext = os.path.splitext(n)
        if ext.lower() in IMG_EXT and os.path.isfile(os.path.join(d, n)):
            out.setdefault(stem, []).append(n)
    for files in out.values():
        files.sort(key=lambda f: (os.path.splitext(f)[1].lower() not in RAW_EXT, f))
    return out


def list_videos(d, taken=()):
    """{stem: relpath} for video files in d and one folder level below (e.g. <shoot>/Videos/C0349.MP4).
    A video whose stem clashes with a photo (iPhone Live Photo IMG_1234.HEIC + .MOV) keeps its extension."""
    out = {}
    for sub in [""] + subdirs(d):
        full = os.path.join(d, sub) if sub else d
        try:
            names = sorted(os.listdir(full))
        except OSError:
            continue
        for n in names:
            if n.startswith("."):
                continue
            stem, ext = os.path.splitext(n)
            if ext.lower() not in VID_EXT or not os.path.isfile(os.path.join(full, n)):
                continue
            k = n if stem in taken else stem
            if k in out:
                k = sub + "/" + n
            out.setdefault(k, os.path.join(sub, n) if sub else n)
    return out


def video_path(shoot, stem):
    d = os.path.join(IMPORT, shoot)
    vids = list_videos(d, set(list_images(d)))
    rel = vids.get(stem) or next((v for k, v in vids.items() if nfc(k) == nfc(stem)), None)
    return os.path.join(d, rel) if rel else None


def file_keys(d):
    try:
        return {key_of(n) for n in os.listdir(d)
                if not n.startswith(".") and not n.endswith(PART) and os.path.isfile(os.path.join(d, n))}
    except OSError:
        return set()


def best_match(keys, date, candidates):
    best, best_score = None, 0
    for name, (ks, dt) in candidates.items():
        score = len(keys & ks) * 10 + (5 if date and dt == date else 0)
        if score > best_score:
            best, best_score = name, score
    return best


# ---------------------------------------------------------------- state
def load_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            st = json.load(f)
            st.setdefault("shoots", {})
            return st
    except (OSError, ValueError):
        return {"shoots": {}}


def save_state(st):
    data = json.dumps(st, ensure_ascii=False, indent=1)
    tmp = STATE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(data)
        os.replace(tmp, STATE)
    except OSError:
        with open(STATE, "w", encoding="utf-8") as f:
            f.write(data)


def shoot_state(st, name):
    ss = st["shoots"].setdefault(name, {})
    ss.setdefault("picks", [])
    ss.setdefault("rejects", [])
    ss.setdefault("done", False)
    ss.setdefault("boxes", {})
    return ss


# ---------------------------------------------------------------- scan
def scan():
    shoots = subdirs(IMPORT)
    imports = {s: list_images(os.path.join(IMPORT, s)) for s in shoots}
    videos = {s: list_videos(os.path.join(IMPORT, s), set(imports[s])) for s in shoots}
    import_keys = {s: {key_of(stem) for stem in imports[s]} for s in shoots}

    raw_dirs = {d: (file_keys(os.path.join(RAW, d)), date_of(d)) for d in subdirs(RAW)}
    ed_dirs = {d: (file_keys(os.path.join(EDITED, d)), date_of(d)) for d in subdirs(EDITED)}

    shoot_cands = {s: (import_keys[s], date_of(s)) for s in shoots}
    raw_owner = {}
    raw_map = {s: [] for s in shoots}
    for d, (ks, dt) in raw_dirs.items():
        s = best_match(ks, dt, shoot_cands)
        if s:
            raw_owner[d] = s
            raw_map[s].append(d)
    ed_map = {s: [] for s in shoots}
    for d, (ks, dt) in ed_dirs.items():
        r = best_match(ks, dt, raw_dirs)
        s = raw_owner.get(r) if r else None
        if not s:
            s = best_match(ks, dt, shoot_cands)
        if s:
            ed_map[s].append(d)

    exported = set()
    for root in EXPORT_DIRS:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [n for n in dirnames if not n.startswith(".")]
            exported.update(key_of(n) for n in filenames if not n.startswith("."))

    ctx = {"shoots": shoots, "imports": imports, "videos": videos, "raw_dirs": raw_dirs, "ed_dirs": ed_dirs,
           "raw_map": raw_map, "ed_map": ed_map, "exported": exported}
    try:
        record_history(ctx)
    except Exception as e:  # history must never break the app
        print("history error:", e)
    return ctx


# ---------------------------------------------------------------- history / lineage
def iso(ts):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def stage_files(ctx):
    """(event, relpath, abspath, key, shoot) for every file in Working/Raw, PImages and Export."""
    raw_owner = {d: s for s, ds in ctx["raw_map"].items() for d in ds}
    ed_owner = {d: s for s, ds in ctx["ed_map"].items() for d in ds}
    work_owner = {}
    for d, (ks, _) in ctx["raw_dirs"].items():
        for k in ks:
            work_owner.setdefault(k, raw_owner.get(d))
    for base, dirs, ev, owner in ((RAW, ctx["raw_dirs"], "copied", raw_owner),
                                  (EDITED, ctx["ed_dirs"], "edited", ed_owner)):
        for d in dirs:
            full = os.path.join(base, d)
            try:
                names = os.listdir(full)
            except OSError:
                continue
            for n in names:
                if n.startswith(".") or n.endswith(PART):
                    continue
                ab = os.path.join(full, n)
                if os.path.isfile(ab):
                    k = key_of(n)
                    yield ev, os.path.relpath(ab, ROOT), ab, k, owner.get(d) or work_owner.get(k)
    for root in EXPORT_DIRS:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [n for n in dirnames if not n.startswith(".")]
            for n in filenames:
                if n.startswith("."):
                    continue
                ab = os.path.join(dirpath, n)
                k = key_of(n)
                yield "exported", os.path.relpath(ab, ROOT), ab, k, work_owner.get(k)


def record_history(ctx):
    """Diff the Working/Edited/Export folders against the last snapshot and log what changed."""
    with HIST_LOCK:
        try:
            with open(SNAPSHOT, encoding="utf-8") as f:
                snap = json.load(f)
        except (OSError, ValueError):
            snap = None
        first = snap is None
        snap = snap or {}
        new, events = {}, []
        for ev, rel, ab, k, shoot in stage_files(ctx):
            try:
                st = os.stat(ab)
            except OSError:
                continue
            sig = [int(st.st_mtime), st.st_size]
            new[rel] = sig
            old = snap.get(rel)
            if old is not None and (old[0] == sig[0] or ev == "copied"):
                continue
            if ev == "copied":  # copy keeps the camera mtime, so use creation time
                ts = getattr(st, "st_birthtime", None) or (st.st_ctime if first else time.time())
            else:
                ts = st.st_mtime
            if ev in ("edited", "exported") and not first:
                prev = _LAST_LOGGED.get(rel)
                limit = SAVE_THROTTLE if ev == "edited" else EXPORT_MERGE
                if prev is not None and ts - prev < limit:
                    continue
                _LAST_LOGGED[rel] = ts
            e = {"ts": int(ts), "ev": ev, "shoot": shoot, "key": k, "file": rel}
            if first:
                e["found"] = True
            events.append(e)
        if events:
            events.sort(key=lambda e: e["ts"])
            with open(HISTORY, "a", encoding="utf-8") as f:
                for e in events:
                    f.write(json.dumps(e, ensure_ascii=False) + "\n")
        if new != snap:
            data = json.dumps(new, ensure_ascii=False).encode("utf-8")
            try:
                atomic_write(SNAPSHOT, data)
            except OSError:
                with open(SNAPSHOT, "wb") as f:
                    f.write(data)


_HIST_CACHE = [None, []]


def load_history():
    try:
        m = os.stat(HISTORY).st_mtime_ns
    except OSError:
        return []
    if _HIST_CACHE[0] != m:
        out = []
        with open(HISTORY, encoding="utf-8") as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
        _HIST_CACHE[0], _HIST_CACHE[1] = m, out
    return _HIST_CACHE[1]


def history_counts(shoot):
    """{key: {"edits": sessions, "saves": n, "exports": n}} for one shoot."""
    want = nfc(shoot)
    per = {}
    for e in load_history():
        if nfc(e.get("shoot")) != want:
            continue
        per.setdefault(e["key"], []).append(e)
    out = {}
    for k, evs in per.items():
        sessions, saves, exports, last, last_exp = 0, 0, 0, None, {}
        for e in sorted(evs, key=lambda x: x["ts"]):
            if e["ev"] == "edited":
                saves += 1
                if last is None or e["ts"] - last > SESSION_GAP:
                    sessions += 1
                last = e["ts"]
            elif e["ev"] == "exported":
                if e["ts"] - last_exp.get(e["file"], -10 ** 12) > EXPORT_MERGE:
                    exports += 1
                last_exp[e["file"]] = e["ts"]
        out[k] = {"edits": sessions, "saves": saves, "exports": exports}
    return out


def photo_history(shoot, stem):
    shoot = resolve_shoot(shoot)
    d = os.path.join(IMPORT, shoot)
    imgs = list_images(d)
    files = imgs.get(stem) or next((v for kk, v in imgs.items() if nfc(kk) == nfc(stem)), None)
    if not files:
        vp = video_path(shoot, stem)
        if not vp:
            raise KeyError("Unknown photo")
        files = [os.path.relpath(vp, d)]
    k = key_of(stem)
    items = []
    try:
        st = os.stat(os.path.join(d, files[0]))
        items.append({"ev": "shot", "t": iso(st.st_mtime), "ts": int(st.st_mtime), "file": os.path.join("01_Import", shoot, files[0])})
        bt = getattr(st, "st_birthtime", None)
        if bt and bt - st.st_mtime > 60:
            items.append({"ev": "imported", "t": iso(bt), "ts": int(bt)})
    except OSError:
        pass
    want = nfc(shoot)
    sess, n, last_exp = None, 0, {}
    for e in sorted((e for e in load_history() if e["key"] == k and nfc(e.get("shoot")) == want),
                    key=lambda x: x["ts"]):
        if e["ev"] == "edited":
            if sess and e["ts"] - sess["last"] <= SESSION_GAP:
                sess["saves"] += 1
                sess["last"] = e["ts"]
                sess["end"] = iso(e["ts"])
                continue
            n += 1
            sess = {"ev": "edited", "n": n, "t": iso(e["ts"]), "ts": e["ts"], "last": e["ts"],
                    "saves": 1, "file": e["file"], "found": e.get("found", False)}
            items.append(sess)
        elif e["ev"] == "exported":
            merged = e["ts"] - last_exp.get(e["file"], -10 ** 12) <= EXPORT_MERGE
            last_exp[e["file"]] = e["ts"]
            if not merged:
                items.append(dict(e, t=iso(e["ts"])))
        else:
            items.append(dict(e, t=iso(e["ts"])))
    items.sort(key=lambda x: x["ts"])
    return {"stem": stem, "key": k, "items": items}


def shoot_sets(ctx, s, ss):
    work, ed = set(), set()
    for d in ctx["raw_map"][s]:
        work |= ctx["raw_dirs"][d][0]
    for d in ctx["ed_map"][s]:
        ed |= ctx["ed_dirs"][d][0]
    imgs = ctx["imports"][s]
    pending = {p for p in ss["picks"] if p in imgs and key_of(p) not in work}
    return work, ed, pending


def summary(ctx, s, st):
    ss = shoot_state(st, s)
    work, ed, pending = shoot_sets(ctx, s, ss)
    exported = work & ctx["exported"]
    edited = (work & ed) | exported
    to_edit = work - edited
    to_export = (work & ed) - exported
    if ss["done"]:
        status = "done"
    elif pending:
        status = "picking"
    elif not work:
        status = "cull"
    elif to_edit:
        status = "editing"
    elif to_export:
        status = "exporting"
    else:
        status = "done"
    d = date_of(s)
    return {
        "name": s,
        "date": ("20%s-%s-%s" % (d[:2], d[2:4], d[4:])) if d else "",
        "total": len(ctx["imports"][s]),
        "videos": len(ctx["videos"][s]),
        "videos_picked": len(set(ss["picks"]) & set(ctx["videos"][s])),
        "pending": len(pending),
        "in_working": len(work),
        "picked": len(work) + len(pending),
        "edited": len(edited),
        "exported": len(exported),
        "to_edit": len(to_edit),
        "to_export": len(to_export),
        "rejected": len(ss["rejects"]),
        "crop_notes": len(ss["boxes"]),
        "status": status,
        "manual_done": ss["done"],
        "working_dirs": ctx["raw_map"][s],
        "edited_dirs": ctx["ed_map"][s],
    }


def shoot_detail(name):
    name = resolve_shoot(name)
    ctx = scan()
    st = load_state()
    ss = shoot_state(st, name)
    work, ed, _ = shoot_sets(ctx, name, ss)
    picks, rejects = set(ss["picks"]), set(ss["rejects"])
    boxes = ss["boxes"]
    counts = history_counts(name)
    photos = []
    for stem in sorted(ctx["imports"][name]):
        k = key_of(stem)
        files = ctx["imports"][name][stem]
        photos.append({
            "stem": stem,
            "exts": [os.path.splitext(f)[1].lstrip(".").upper() for f in files],
            "in_working": k in work,
            "picked": stem in picks or k in work,
            "rejected": stem in rejects and k not in work,
            "edited": k in ed,
            "exported": k in work and k in ctx["exported"],
            "boxes": boxes.get(stem, []),
            "edits": counts.get(k, {}).get("edits", 0),
            "saves": counts.get(k, {}).get("saves", 0),
            "exports": counts.get(k, {}).get("exports", 0),
        })
    d = os.path.join(IMPORT, name)
    for stem, rel in sorted(ctx["videos"][name].items()):
        src = os.path.join(d, rel)
        k = key_of(stem)
        photos.append({
            "stem": stem,
            "video": True,
            "file": rel,
            "exts": [os.path.splitext(rel)[1].lstrip(".").upper()],
            "in_working": False,
            "picked": stem in picks,
            "rejected": stem in rejects,
            "edited": False,
            "exported": k in ctx["exported"],
            "boxes": [],
            "edits": 0, "saves": 0, "exports": 0,
            "meta": video_meta(src),
            "has_poster": os.path.exists(cache_path(src, "vposter")),
            "has_strip": os.path.exists(cache_path(src, "vstrip")),
            "vsum": video_summary(src),
        })
    out = summary(ctx, name, st)
    out["photos"] = photos
    out["target"] = copy_target(ctx, name)
    return out


def copy_target(ctx, s):
    if ctx["raw_map"][s]:
        best = max(ctx["raw_map"][s], key=lambda d: len(ctx["raw_dirs"][d][0]))
        return os.path.join(RAW, best)
    return os.path.join(RAW, re.sub(r"^20(\d{6})", r"\1", s))


# ---------------------------------------------------------------- previews
def raw_preview(path):
    """Largest embedded JPEG in a TIFF-based RAW (ARW/DNG/NEF...) + orientation."""
    orient = 1
    try:
        f = open(path, "rb")
    except OSError:
        return None, orient
    with f:
        head = f.read(8)
        if head[:2] == b"II":
            bo = "<"
        elif head[:2] == b"MM":
            bo = ">"
        else:
            return None, orient

        def rd(off, n):
            f.seek(off)
            return f.read(n)

        best = (0, 0)
        seen = set()
        todo = [(struct.unpack(bo + "I", head[4:8])[0], True)]
        while todo and len(seen) < 32:
            off, first = todo.pop(0)
            if not off or off in seen:
                continue
            seen.add(off)
            raw = rd(off, 2)
            if len(raw) < 2:
                continue
            n = struct.unpack(bo + "H", raw)[0]
            if n == 0 or n > 1000:
                continue
            ents = rd(off + 2, n * 12 + 4)
            if len(ents) < n * 12:
                continue
            jo = jl = None
            for i in range(n):
                e = ents[i * 12:i * 12 + 12]
                tag, typ, cnt, val = struct.unpack(bo + "HHII", e)
                if tag == 0x0112 and first:
                    orient = struct.unpack(bo + "H", e[8:10])[0]
                elif tag == 0x0201:
                    jo = val
                elif tag == 0x0202:
                    jl = val
                elif tag == 0x014A:
                    if cnt == 1:
                        todo.append((val, False))
                    elif 1 < cnt < 16:
                        todo.extend((v, False) for v in struct.unpack(bo + "%dI" % cnt, rd(val, 4 * cnt)))
            if len(ents) >= n * 12 + 4:
                todo.append((struct.unpack(bo + "I", ents[n * 12:n * 12 + 4])[0], False))
            if jo and jl and jl > best[1]:
                best = (jo, jl)
        if not best[1]:
            return None, orient
        data = rd(best[0], best[1])
        if data[:2] != b"\xff\xd8":
            return None, orient
        return data, orient


def with_orientation(jpeg, o):
    if o in (0, 1) or o > 8:
        return jpeg
    tiff = (b"II*\x00" + struct.pack("<I", 8) + struct.pack("<H", 1)
            + struct.pack("<HHIHH", 0x0112, 3, 1, o, 0) + struct.pack("<I", 0))
    app1 = b"Exif\x00\x00" + tiff
    return jpeg[:2] + b"\xff\xe1" + struct.pack(">H", len(app1) + 2) + app1 + jpeg[2:]


def cache_path(src, tag):
    try:
        stt = os.stat(src)
        sig = "%s|%s|%s|%s" % (src, stt.st_mtime, stt.st_size, tag)
    except OSError:
        sig = src + tag
    h = hashlib.sha1(sig.encode("utf-8", "surrogateescape")).hexdigest()
    d = os.path.join(CACHE, h[:2])
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, h + ".jpg")


def atomic_write(path, data):
    tmp = "%s.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def sips(src, dst, args):
    tmp = "%s.%d.tmp.jpg" % (dst, threading.get_ident())
    try:
        subprocess.run(["sips", "-s", "format", "jpeg"] + args + [src, "--out", tmp],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120, check=True)
        os.replace(tmp, dst)
        return dst
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return None


ROTATE = {3: "180", 6: "90", 8: "270"}


def image_for(shoot, stem, size):
    """Return (path or None, bytes or None) for a photo at thumb/preview/full size."""
    d = os.path.join(IMPORT, shoot)
    imgs = list_images(d)
    files = imgs.get(stem)
    if not files:
        want = nfc(stem)
        files = next((v for k, v in imgs.items() if nfc(k) == want), None)
    if not files:
        return None, None
    raw = next((f for f in files if os.path.splitext(f)[1].lower() in RAW_EXT), None)
    jpg = next((f for f in files if os.path.splitext(f)[1].lower() in (".jpg", ".jpeg")), None)
    src = os.path.join(d, jpg or files[0])

    if size == "full":
        if jpg:
            return os.path.join(d, jpg), None
        if raw and HAVE_SIPS:
            rp = os.path.join(d, raw)
            cp = cache_path(rp, "full")
            if os.path.exists(cp) or sips(rp, cp, ["-s", "formatOptions", "92"]):
                return cp, None
        size = "preview"

    if raw:
        rp = os.path.join(d, raw)
        emb = cache_path(rp, "emb")
        orient = 1
        if not os.path.exists(emb):
            data, orient = raw_preview(rp)
            if data:
                atomic_write(emb, data)
                atomic_write(emb + ".o", str(orient).encode())
        if os.path.exists(emb):
            try:
                with open(emb + ".o") as f:
                    orient = int(f.read().strip() or 1)
            except (OSError, ValueError):
                orient = 1
            if size == "thumb" and HAVE_SIPS:
                tp = cache_path(rp, "thumb")
                args = ["-s", "formatOptions", "80", "-Z", "360"]
                if orient in ROTATE:
                    args += ["-r", ROTATE[orient]]
                if os.path.exists(tp) or sips(emb, tp, args):
                    return tp, None
            with open(emb, "rb") as f:
                return None, with_orientation(f.read(), orient)
        if not jpg and HAVE_SIPS:
            src = rp

    if HAVE_SIPS:
        px, tag = ("360", "thumb") if size == "thumb" else ("2400", "preview")
        cp = cache_path(src, tag)
        if os.path.exists(cp) or sips(src, cp, ["-s", "formatOptions", "85", "-Z", px]):
            return cp, None
    return src, None


# ---------------------------------------------------------------- videos
# Metadata is read from the MP4/MOV header in pure Python (no ffmpeg needed).
# The first frame + an 8-frame contact strip are rendered by the browser itself
# (<video> + <canvas>) and sent back once to be cached in ~/Library/Caches/PhotoFlow.
_VMETA = {}


def _boxes(buf, off, end):
    while off + 8 <= end:
        size, typ = struct.unpack(">I4s", buf[off:off + 8])
        hdr = 8
        if size == 1:
            size = struct.unpack(">Q", buf[off + 8:off + 16])[0]
            hdr = 16
        elif size == 0:
            size = end - off
        if size < hdr:
            return
        yield typ, off + hdr, min(off + size, end)
        off += size


def _trak(buf, a, b):
    r = {}
    for typ, x, y in _boxes(buf, a, b):
        if typ == b"tkhd":
            v = buf[x]
            m = x + 4 + (32 if v == 1 else 20) + 16
            mat = struct.unpack(">9i", buf[m:m + 36])
            w, h = struct.unpack(">II", buf[m + 36:m + 44])
            r["w"], r["h"] = w >> 16, h >> 16
            if mat[0] == 0 and mat[1] == 65536:
                r["rot"] = 90
            elif mat[0] == 0 and mat[1] == -65536:
                r["rot"] = 270
            elif mat[0] == -65536:
                r["rot"] = 180
        elif typ == b"mdia":
            for t2, x2, y2 in _boxes(buf, x, y):
                if t2 == b"hdlr":
                    r["handler"] = buf[x2 + 8:x2 + 12]
                elif t2 == b"mdhd":
                    v = buf[x2]
                    o = x2 + 4 + (16 if v == 1 else 8)
                    r["ts"] = struct.unpack(">I", buf[o:o + 4])[0]
                elif t2 == b"minf":
                    for t3, x3, y3 in _boxes(buf, x2, y2):
                        if t3 != b"stbl":
                            continue
                        for t4, x4, y4 in _boxes(buf, x3, y3):
                            if t4 == b"stts":
                                n = struct.unpack(">I", buf[x4 + 4:x4 + 8])[0]
                                cnt = dl = 0
                                for i in range(min(n, 100000)):
                                    c, d_ = struct.unpack(">II", buf[x4 + 8 + i * 8:x4 + 16 + i * 8])
                                    cnt += c
                                    dl += c * d_
                                r["frames"], r["ticks"] = cnt, dl
    return r


def _parse_mp4(path, fsize):
    moov = None
    with open(path, "rb") as f:
        off = 0
        while off + 8 <= fsize:
            f.seek(off)
            h = f.read(16)
            if len(h) < 8:
                break
            size, typ = struct.unpack(">I4s", h[:8])
            hdr = 8
            if size == 1:
                size = struct.unpack(">Q", h[8:16])[0]
                hdr = 16
            elif size == 0:
                size = fsize - off
            if size < hdr:
                break
            if typ == b"moov":
                if size > 64 << 20:
                    return {}
                f.seek(off + hdr)
                moov = f.read(size - hdr)
                break
            off += size
    if not moov:
        return {}
    out = {"audio": False}
    for typ, a, b in _boxes(moov, 0, len(moov)):
        if typ == b"mvhd":
            v = moov[a]
            if v == 1:
                ts, dur = struct.unpack(">IQ", moov[a + 20:a + 32])
            else:
                ts, dur = struct.unpack(">II", moov[a + 12:a + 20])
            if ts:
                out["dur"] = round(dur / ts, 2)
        elif typ == b"trak":
            tr = _trak(moov, a, b)
            if tr.get("handler") == b"vide" and "w" not in out:
                w, h = tr.get("w", 0), tr.get("h", 0)
                if tr.get("rot") in (90, 270):
                    w, h = h, w
                out["w"], out["h"] = w, h
                if tr.get("ticks") and tr.get("ts"):
                    out["fps"] = round(tr["ts"] * tr["frames"] / tr["ticks"], 2)
            elif tr.get("handler") == b"soun":
                out["audio"] = True
    return out


def video_meta(path):
    """{dur, w, h, fps, audio, size, time} - cached per file version."""
    try:
        st = os.stat(path)
    except OSError:
        return {}
    ck = (path, st.st_mtime, st.st_size)
    if ck not in _VMETA:
        meta = {"size": st.st_size, "time": iso(st.st_mtime)}
        try:
            meta.update(_parse_mp4(path, st.st_size))
        except Exception:
            pass
        _VMETA[ck] = meta
    return _VMETA[ck]


def video_summary(path):
    try:
        with open(cache_path(path, "vsum") + ".json", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def save_video_cache(shoot, stem, kind, data_url, summ):
    src = video_path(shoot, stem)
    if not src:
        raise KeyError("Unknown video")
    if kind not in ("poster", "strip"):
        raise ValueError("bad kind")
    b64 = (data_url or "").split(",", 1)[-1]
    data = base64.b64decode(b64)
    if data[:2] != b"\xff\xd8" or len(data) > 8 << 20:
        raise ValueError("not a JPEG")
    atomic_write(cache_path(src, "v" + kind), data)
    if isinstance(summ, dict):
        clean = {}
        for k in ("motion", "bright", "cuts", "frames"):
            v = summ.get(k)
            if isinstance(v, (int, float)):
                clean[k] = round(float(v), 2)
        atomic_write(cache_path(src, "vsum") + ".json", json.dumps(clean).encode("utf-8"))


# ---------------------------------------------------------------- actions
def do_mark(shoot, stems, action):
    with LOCK:
        st = load_state()
        ss = shoot_state(st, shoot)
        picks, rejects = set(ss["picks"]), set(ss["rejects"])
        for stem in stems:
            picks.discard(stem)
            rejects.discard(stem)
            if action == "pick":
                picks.add(stem)
            elif action == "reject":
                rejects.add(stem)
        ss["picks"], ss["rejects"] = sorted(picks), sorted(rejects)
        save_state(st)


def start_copy(shoot):
    shoot = resolve_shoot(shoot)
    ctx = scan()
    st = load_state()
    ss = shoot_state(st, shoot)
    _, _, pending = shoot_sets(ctx, shoot, ss)
    target = copy_target(ctx, shoot)
    src_dir = os.path.join(IMPORT, shoot)
    pairs = []
    for stem in sorted(pending):
        files = ctx["imports"][shoot][stem]
        raws = [f for f in files if os.path.splitext(f)[1].lower() in RAW_EXT]
        for f in (raws or files):
            pairs.append((os.path.join(src_dir, f), os.path.join(target, f)))
    jid = str(int(time.time() * 1000))
    job = {"id": jid, "total": len(pairs), "done": 0, "errors": [], "running": True,
           "target": target, "target_name": os.path.relpath(target, ROOT)}
    JOBS[jid] = job

    edited_dir = (os.path.join(EDITED, ctx["ed_map"][shoot][0]) if ctx["ed_map"][shoot]
                  else os.path.join(EDITED, os.path.basename(target)))
    job["edited_name"] = os.path.relpath(edited_dir, ROOT)

    def run():
        try:
            os.makedirs(target, exist_ok=True)
            os.makedirs(edited_dir, exist_ok=True)
            for src, dst in pairs:
                try:
                    if not os.path.exists(dst):
                        tmp = dst + PART
                        shutil.copy2(src, tmp)
                        os.replace(tmp, dst)
                except Exception as e:
                    job["errors"].append("%s: %s" % (os.path.basename(src), e))
                job["done"] += 1
        except Exception as e:
            job["errors"].append(str(e))
        job["running"] = False

    threading.Thread(target=run, daemon=True).start()
    return job


# ---------------------------------------------------------------- open in other apps
KNOWN_APPS = ["Pixelmator Pro", "Adobe Lightroom Classic", "Adobe Lightroom", "Adobe Photoshop",
              "Affinity Photo", "Capture One", "DxO PhotoLab", "Luminar", "Imaging Edge", "Hypic", "Preview"]
KNOWN_VIDEO_APPS = ["Final Cut Pro", "DaVinci Resolve", "CapCut", "剪映", "VideoFusion", "iMovie",
                    "Adobe Premiere Pro", "QuickTime Player", "IINA", "VLC"]
_APPS = [0, []]
APP_ROOTS = ["/Applications", os.path.expanduser("~/Applications"), "/System/Applications"]
if os.environ.get("PHOTOFLOW_APP_ROOTS"):
    APP_ROOTS = os.environ["PHOTOFLOW_APP_ROOTS"].split(":")


def detect_apps():
    """Photo editors installed on this Mac (+ any app names listed in apps.txt next to this script)."""
    if time.time() - _APPS[0] < 60:
        return _APPS[1]
    paths = []
    for r in APP_ROOTS:
        try:
            names = os.listdir(r)
        except OSError:
            continue
        for n in names:
            pth = os.path.join(r, n)
            if n.endswith(".app"):
                paths.append(pth)
            elif os.path.isdir(pth):
                try:
                    paths += [os.path.join(pth, m) for m in os.listdir(pth) if m.endswith(".app")]
                except OSError:
                    pass
    wanted = [(n, "photo") for n in KNOWN_APPS] + [(n, "video") for n in KNOWN_VIDEO_APPS]
    try:
        with open(os.path.join(APP_DIR, "apps.txt"), encoding="utf-8") as f:
            wanted = [(l.strip(), "any") for l in f if l.strip() and not l.startswith("#")] + wanted
    except OSError:
        pass
    found, seen = [], set()
    for prefix, kind in wanted:
        hits = sorted((pth for pth in paths if nfc(os.path.basename(pth)[:-4]).startswith(nfc(prefix))
                       and pth not in seen), reverse=True)
        if hits:
            seen.add(hits[0])
            found.append({"name": os.path.basename(hits[0])[:-4], "path": hits[0], "kind": kind})
    _APPS[0], _APPS[1] = time.time(), found
    return found


def photo_files(shoot, stem, ctx=None):
    """Where this photo lives at each stage: import original, working copy, newest edited file."""
    ctx = ctx or scan()
    k = key_of(stem)
    imgs = ctx["imports"][shoot]
    files = imgs.get(stem) or next((v for kk, v in imgs.items() if nfc(kk) == nfc(stem)), [])
    out = {"import": os.path.join(IMPORT, shoot, files[0]) if files else None, "working": None, "edited": None}
    cands = []
    for d in ctx["raw_map"][shoot]:
        full = os.path.join(RAW, d)
        for n in os.listdir(full):
            if key_of(n) == k and not n.startswith(".") and not n.endswith(PART):
                cands.append(os.path.join(full, n))
    if cands:
        cands.sort(key=lambda x: (os.path.splitext(x)[1].lower() not in RAW_EXT, x))
        out["working"] = cands[0]
    ed = []
    for d in ctx["ed_map"][shoot]:
        full = os.path.join(EDITED, d)
        for n in os.listdir(full):
            if key_of(n) == k and not n.startswith("."):
                pth = os.path.join(full, n)
                ed.append((os.path.getmtime(pth), pth))
    if ed:
        out["edited"] = max(ed)[1]
    return out


def open_photo(shoot, stem, app, which):
    shoot = resolve_shoot(shoot)
    vp = video_path(shoot, stem) if stem not in list_images(os.path.join(IMPORT, shoot)) else None
    f = {"import": vp, "working": None, "edited": None} if vp else photo_files(shoot, stem)
    if which == "edited":
        path = f["edited"]
    elif which == "import":
        path = f["import"]
    else:
        path = f["working"] or f["import"]
    if not path:
        raise KeyError("File not found")
    if app == "finder":
        cmd = ["open", "-R", path]
    elif app == "default":
        cmd = ["open", path]
    else:
        if app not in [a["path"] for a in detect_apps()]:
            raise KeyError("App not found")
        cmd = ["open", "-a", app, path]
    if sys.platform == "darwin":
        subprocess.Popen(cmd)
    return {"ok": True, "path": os.path.relpath(path, ROOT)}


def open_photos(photos, app):
    """Several photos at once, in one go so the editor gets them together. Same choice as open_photo("auto"):
    the Working copy, or the original while there is none. Only opens files, never changes them."""
    if app not in ("finder", "default") and app not in [a["path"] for a in detect_apps()]:
        raise KeyError("App not found")
    ctx, names, paths, work, missing = scan(), {}, [], 0, []
    for p in photos[:500]:
        shoot, stem = p.get("shoot", ""), p.get("stem", "")
        if shoot not in names:
            names[shoot] = resolve_shoot(shoot)
        sh = names[shoot]
        if stem in ctx["videos"].get(sh, {}):
            path = video_path(sh, stem)
        else:
            f = photo_files(sh, stem, ctx)
            path = f["working"] or f["import"]
            work += bool(f["working"])
        if not path:
            missing.append(stem)
        elif path not in paths:
            paths.append(path)
    if not paths:
        raise KeyError("Files not found")
    cmd = ["open", "-R"] if app == "finder" else ["open"] if app == "default" else ["open", "-a", app]
    if sys.platform == "darwin":
        r = subprocess.run(cmd + paths, capture_output=True, text=True, timeout=120)
        if r.returncode:
            raise RuntimeError(r.stderr.strip()[:300] or "Could not open the photos")
    return {"ok": True, "n": len(paths), "working": work, "missing": missing}


def reveal(shoot, which):
    shoot = resolve_shoot(shoot)
    ctx = scan()
    if which == "import":
        path = os.path.join(IMPORT, shoot)
    elif which == "working" and ctx["raw_map"][shoot]:
        path = copy_target(ctx, shoot)
    elif which == "edited" and ctx["ed_map"][shoot]:
        path = os.path.join(EDITED, ctx["ed_map"][shoot][0])
    else:
        raise KeyError("Folder not found yet")
    if sys.platform == "darwin":
        subprocess.Popen(["open", path])
    return {"path": path}



# ---------------------------------------------------------------- card import
# Watches /Volumes; when a memory card with Sony photos/videos on it is mounted, copies the new ones into
# 01_Import/YYYYMMDD Name/. Other cameras (Insta360, GoPro…) are ignored – they have their own workflow. Already-imported files are tracked in
# 01_Import/.import_log.tsv (name + size), so re-inserting a card copies nothing twice.
# Nothing on the card is ever deleted.
VOLUMES = os.environ.get("PHOTOFLOW_VOLUMES", "/Volumes")
LEDGER = os.path.join(IMPORT, ".import_log.tsv")
IMPORT_LOG = os.path.expanduser("~/Library/Logs/photo-import.log")
CARD_EXT = {".arw", ".jpg", ".jpeg", ".hif", ".heif", ".heic", ".dng", ".raf", ".cr3", ".nef",
            ".mp4", ".mov", ".mts"}
SONY_DCIM = re.compile(r"^\d{3}MSDCF$", re.I)  # Sony's photo folders: 100MSDCF, 101MSDCF…
CARD_LOCK = threading.Lock()
CARD = {"running": False, "source": None, "total": 0, "done": 0, "message": "", "time": None, "errors": []}


def ilog(msg):
    line = "%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        with open(IMPORT_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def osa(script, *args):
    try:
        r = subprocess.run(["osascript", "-e", script, *args], capture_output=True, text=True, timeout=900)
        return r.stdout.strip() if r.returncode == 0 else None
    except Exception:
        return None


def _media_in(d, exts=CARD_EXT):
    try:
        return sorted(n for n in os.listdir(d) if not n.startswith(".") and os.path.splitext(n)[1].lower() in exts)
    except OSError:
        return []


def sony_roots(v):
    """Folders on a volume that really hold Sony photos / videos. Empty Sony folders don't count: a card that was
    once used in a Sony camera keeps them after it moves to an Insta360 or GoPro."""
    roots = []
    for n in subdirs(os.path.join(v, "DCIM")):
        d = os.path.join(v, "DCIM", n)
        files = _media_in(d)
        if not files:
            continue
        sony = bool(SONY_DCIM.match(n)) or any(f.lower().endswith(".arw") for f in files)
        if not sony:  # date-form or custom folder names: ask the first JPEG which camera made it
            jpg = next((f for f in files if f.lower().endswith((".jpg", ".jpeg"))), None)
            sony = bool(jpg) and "SONY" in str(exif_info(os.path.join(d, jpg)).get("make") or "").upper()
        if sony:
            roots.append(d)
    clip = os.path.join(v, "PRIVATE", "M4ROOT", "CLIP")             # XAVC video (only Sony uses M4ROOT)
    if _media_in(clip):
        roots.append(clip)
    stream = os.path.join(v, "PRIVATE", "AVCHD", "BDMV", "STREAM")  # AVCHD is used by other brands too
    if _media_in(stream) and (roots or os.path.isdir(os.path.join(v, "AVF_INFO"))):
        roots.append(stream)
    return roots


def is_card(v):
    return bool(sony_roots(v))


def find_cards():
    try:
        vols = [os.path.join(VOLUMES, n) for n in sorted(os.listdir(VOLUMES))]
    except OSError:
        return []
    return [v for v in vols if not os.path.islink(v) and os.path.isdir(v) and is_card(v)]


def load_ledger():
    if not os.path.exists(LEDGER):  # first run: register what's already in 01_Import
        rows = []
        for dp, dns, fns in os.walk(IMPORT):
            dns[:] = [d for d in dns if not d.startswith(".")]
            for n in fns:
                if not n.startswith("."):
                    try:
                        rows.append("%s\t%d\n" % (n, os.path.getsize(os.path.join(dp, n))))
                    except OSError:
                        pass
        with open(LEDGER, "w", encoding="utf-8") as f:
            f.writelines(rows)
    seen = set()
    with open(LEDGER, encoding="utf-8") as f:
        for line in f:
            p = line.rstrip("\n").split("\t")
            if len(p) >= 2:
                seen.add((nfc(p[0]), p[1]))
    return seen


def card_new_files(src, seen):
    # a mounted volume: only its Sony folders; any other path is a folder chosen on purpose
    roots = sony_roots(src) if os.path.dirname(os.path.abspath(src)) == os.path.abspath(VOLUMES) else [src]
    by_date = {}
    for r in roots:
        for dp, dns, fns in os.walk(r):
            dns[:] = [d for d in dns if d != "THMBNL" and not d.startswith(".")]
            for n in fns:
                if n.startswith("._") or os.path.splitext(n)[1].lower() not in CARD_EXT:
                    continue
                f = os.path.join(dp, n)
                try:
                    st = os.stat(f)
                except OSError:
                    continue
                if (nfc(n), str(st.st_size)) in seen:
                    continue
                d = time.strftime("%Y%m%d", time.localtime(st.st_mtime))
                by_date.setdefault(d, []).append((f, st.st_size))
    return by_date


ASK_NAME = """on run argv
set {d, n, def} to argv
set r to display dialog "发现 " & d & " 拍摄的 " & n & " 个新文件。
文件夹名称（会保存为「" & d & " 名称」，留空则只用日期）：" default answer def with title "导入照片" buttons {"跳过这天", "导入"} default button "导入" giving up after 600
if gave up of r then return def
if button returned of r is "跳过这天" then return "__SKIP__"
return text returned of r
end run"""


def existing_label(d):
    for n in sorted(os.listdir(IMPORT)):
        n2 = nfc(n)
        if os.path.isdir(os.path.join(IMPORT, n)) and (n2 == d or n2.startswith(d + " ") or n2.startswith(d + "　")):
            return n2[len(d):].lstrip(" 　")
    return ""


def import_cards(sources=None, interactive=True):
    """Import new files from the given sources (default: all mounted cards)."""
    if not CARD_LOCK.acquire(blocking=False):
        return False
    try:
        sources = sources or find_cards()
        if not sources:
            CARD.update(message="No Sony camera card found", time=time.time())
            return True
        seen = load_ledger()
        by_date = {}
        for src in sources:
            for d, items in card_new_files(src, seen).items():
                by_date.setdefault(d, []).extend(items)
        total = sum(len(v) for v in by_date.values())
        if not total:
            CARD.update(message="Nothing new on %s" % ", ".join(map(os.path.basename, sources)), time=time.time())
            return True
        mb = sum(s for v in by_date.values() for _, s in v) // 1048576
        ilog("来源: %s — 新文件 %d 个, %d MB, 日期: %s" % (", ".join(sources), total, mb, " ".join(sorted(by_date))))
        CARD.update(running=True, source=", ".join(map(os.path.basename, sources)), total=total, done=0,
                    errors=[], message="Importing…", time=time.time())
        copied, made = 0, []
        for d in sorted(by_date):
            items = by_date[d]
            default = existing_label(d)
            label = osa(ASK_NAME, d, str(len(items)), default) if interactive else default
            if label is None:
                label = default
            if label == "__SKIP__":
                ilog("跳过 %s" % d)
                CARD["done"] += len(items)
                continue
            label = label.replace("/", "-").replace(":", "-").strip()
            folder = os.path.join(IMPORT, d + (" " + label if label else ""))
            os.makedirs(folder, exist_ok=True)
            for f, size in items:
                n = os.path.basename(f)
                out = os.path.join(folder, n)
                if os.path.exists(out):  # same name, different file (counter wrapped)
                    b, e = os.path.splitext(n)
                    out = os.path.join(folder, "%s_%s%s%s" % (b, d, time.strftime("%H%M%S"), e))
                tmp = out + PART
                try:
                    shutil.copy2(f, tmp)
                    if os.path.getsize(tmp) != size:
                        raise IOError("size mismatch")
                    os.replace(tmp, out)
                    with open(LEDGER, "a", encoding="utf-8") as lf:
                        lf.write("%s\t%d\t%s\t%s\n" % (n, size, d, os.path.basename(folder)))
                    copied += 1
                except Exception as e:
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
                    ilog("复制失败: %s (%s)" % (f, e))
                    CARD["errors"].append(n)
                CARD["done"] += 1
            made.append(folder)
            ilog("→ %s: %d 个文件" % (os.path.basename(folder), len(items)))
        failed = len(CARD["errors"])
        msg = "已导入 %d 个文件到 %d 个文件夹" % (copied, len(made))
        if failed:
            msg += "，%d 个失败（见 ~/Library/Logs/photo-import.log）" % failed
        CARD.update(running=False, message=msg, time=time.time())
        if not made:
            return True
        ilog(msg)
        osa('on run argv\ndisplay notification (item 1 of argv) with title "照片导入完成"\nend run', msg)
        if interactive:
            subprocess.run(["open", *made])
        cards = [s for s in sources if s.startswith(VOLUMES + "/")]
        if interactive and cards and not failed:
            ans = osa('on run argv\nbutton returned of (display dialog (item 1 of argv) & "。\n要推出 SD 卡吗？" '
                      'with title "导入照片" buttons {"先不", "推出"} default button "推出" giving up after 120)\nend run', msg)
            if ans == "推出":
                for c in cards:
                    if subprocess.run(["diskutil", "eject", c], capture_output=True).returncode == 0:
                        ilog("已推出 %s" % c)
        return True
    except Exception as e:
        ilog("导入出错: %s" % e)
        CARD.update(running=False, message="Import error: %s" % e, time=time.time())
        return True
    finally:
        CARD["running"] = False
        CARD_LOCK.release()


def watch_cards():
    handled = set()
    while True:
        try:
            cards = find_cards()
            handled &= set(cards)          # forget cards that were ejected
            new = [c for c in cards if c not in handled]
            if new:
                time.sleep(3)              # let the card finish mounting
                if import_cards(new):
                    handled |= set(new)
        except Exception as e:
            ilog("watcher error: %s" % e)
        time.sleep(3)


# ---------------------------------------------------------------- projects (e.g. 湘南101)
# A project collects photos from many shoots. A photo belongs to it when
#   * it has GPS and the GPS is inside the project's area (GPS always wins), or
#   * it has no GPS and its shoot matches a keyword / was added by hand (and wasn't removed by hand).
# AI suggestions use the `claude` CLI (Claude Code) on small previews.
PROJECTS = os.path.join(APP_DIR, "projects.json")
PROJ_LOCK = threading.Lock()
CLAUDE_BIN = os.environ.get("PHOTOFLOW_CLAUDE") or next(
    (p for p in [os.path.expanduser("~/.local/bin/claude"), "/opt/homebrew/bin/claude", "/usr/local/bin/claude",
                 shutil.which("claude") or ""] if p and os.path.exists(p)), "claude")
SCORE_BATCH = 24      # thumbnails per AI scoring call (one contact sheet)
SCORE_MAX_RUN = 240   # photos analysed by "Analyze more photos"
SCORE_AUTO = 48       # new photos analysed automatically before suggesting (newest/picked first)
FINAL_POOL = 18       # photos (random sample of good ones) shown to the AI when composing posts
FINAL_PX = 1024       # long side of the images used for composing
SCORE_MODEL = os.environ.get("PHOTOFLOW_SCORE_MODEL", "sonnet")
COMPOSE_MODEL = os.environ.get("PHOTOFLOW_COMPOSE_MODEL", "opus")
SHEET_JS = os.path.join(APP_DIR, "contactsheet.js")
AI_SYSTEM = ("You are a photo editor working inside a photo app. Use only the Read tool to look at the image files "
             "in the current directory. Read all the files you need in a single turn (parallel tool calls), then "
             "answer with the JSON requested and nothing else.")
EDIT_PROMPT_PIXELMATOR = """修图软件：Pixelmator Pro（英文界面）。修图建议用中文写，但工具、面板和滑杆名称一律用 Pixelmator Pro 英文版的原名，并给出具体数值（按 Pixelmator 滑杆刻度，多数是 -100 到 +100），按操作顺序写。
常用名称：
- Crop（小红书用 3:4 竖图）、Straighten
- Adjust Colors：White Balance（Temperature、Tint）、Hue & Saturation（Saturation、Vibrance）、Light（Exposure、Highlights、Shadows、Brightness、Contrast、Black Point）、Texture、Clarity、Fade、Curves、Levels、Selective Color、Color Balance、Vignette、Sharpen、Grain
- ML Enhance、ML Denoise、ML Super Resolution、Auto White Balance
- 局部调整：Select Subject / Quick Selection / Color Selection → 新建 Color Adjustments 图层并加 Mask
- Repair（去掉杂物、路人）
Pixelmator 没有 Dehaze：用 Clarity + Contrast + Black Point 代替。
示例：「Crop 3:4 → Highlights −20、Shadows +15 → Select Subject 后对人物 Exposure +10 → Vignette 15」"""

DEFAULT_PROJECTS = {
    "湘南101": {
        "keywords": ["湘南", "鵠沼", "江ノ島", "江の島", "江之岛", "江之島", "鎌倉", "茅ヶ崎", "茅ケ崎", "辻堂", "藤沢",
                     "片瀬", "腰越", "七里ヶ浜", "七里ガ浜", "稲村", "由比ヶ浜", "材木座", "逗子", "葉山", "大磯", "海の辺り"],
        # lat_min, lat_max, lon_min, lon_max : 大磯 → 葉山, coast + Kamakura hills
        "area": [35.22, 35.37, 139.28, 139.63],
        "brief": "湘南101：用照片记录湘南一带（鵠沼、江之岛、镰仓、茅崎……）的海、光、人和日常。每次在小红书发 2–3 张组图。",
        "include": [], "exclude": [], "posted": [], "skipped": [], "scores": {}, "suggestions": [], "runs": [],
        "group_prompt": "", "set_min": 3, "set_max": 5, "edit_prompt": EDIT_PROMPT_PIXELMATOR, "context": "",
    }
}


def load_projects():
    try:
        with open(PROJECTS, encoding="utf-8") as f:
            pr = json.load(f)
    except (OSError, ValueError):
        pr = {}
    if not pr:
        pr = json.loads(json.dumps(DEFAULT_PROJECTS))
    for p in pr.values():
        for k, v in DEFAULT_PROJECTS["湘南101"].items():
            if k not in p:
                p[k] = {"keywords": [], "area": None, "brief": ""}.get(k, json.loads(json.dumps(v)))
        for x in p.get("suggestions", []):
            if x["id"] in set(p.get("skipped") or []) and not x.get("trashed"):
                x["trashed"] = time.time()
            x.setdefault("source", "roll" if x["id"].startswith("r") else "ai")
        p["skipped"] = []
        if p.get("edit_prompt") is None:
            p["edit_prompt"] = EDIT_PROMPT_PIXELMATOR
    for proj in pr.values():  # parallel 🔋 rounds used to give different sets the same id – give later ones their own
        seen = set()
        for x in proj.get("suggestions", []) + proj.get("roll", []):
            base, n = x["id"], 1
            while x["id"] in seen:
                n += 1
                x["id"] = "%s-%d" % (base, n)
            seen.add(x["id"])
    return pr


def save_projects(pr):
    atomic_write(PROJECTS, json.dumps(pr, ensure_ascii=False, indent=1).encode("utf-8"))


def get_project(pr, name):
    name = nfc(name)
    for k in pr:
        if nfc(k) == name:
            return k, pr[k]
    raise KeyError("Unknown project: %s" % name)


# ---- GPS from EXIF (ARW / DNG / TIFF-based RAW and JPEG), pure Python
_GPS = {}


def _tiff_gps(b, base):
    e = "<" if b[base:base + 2] == b"II" else ">"
    u16 = lambda o: struct.unpack(e + "H", b[base + o:base + o + 2])[0]
    u32 = lambda o: struct.unpack(e + "I", b[base + o:base + o + 4])[0]

    def find(ifd, tag):
        n = u16(ifd)
        for i in range(n):
            p = ifd + 2 + i * 12
            if u16(p) == tag:
                return u32(p + 8)
        return None

    ifd0 = u32(4)
    g = find(ifd0, 0x8825)
    if not g:
        return None
    n, vals = u16(g), {}
    for i in range(n):
        p = g + 2 + i * 12
        tag, typ, cnt = u16(p), u16(p + 2), u32(p + 4)
        if typ == 5 and cnt <= 3:
            off = u32(p + 8)
            vals[tag] = [u32(off + 8 * k) / (u32(off + 8 * k + 4) or 1) for k in range(cnt)]
        elif typ == 2:
            vals[tag] = b[base + p + 8:base + p + 8 + min(cnt, 4)].rstrip(b"\0")
    if 2 not in vals or 4 not in vals:
        return None
    dms = lambda v: v[0] + v[1] / 60 + v[2] / 3600
    lat, lon = dms(vals[2]), dms(vals[4])
    if vals.get(1) == b"S":
        lat = -lat
    if vals.get(3) == b"W":
        lon = -lon
    if abs(lat) < 1e-6 and abs(lon) < 1e-6:
        return None
    return round(lat, 6), round(lon, 6)


def exif_gps(path):
    return _exif_basic(path).get("gps")


def photo_gps(shoot, files):
    d = os.path.join(IMPORT, shoot)
    for f in sorted(files, key=lambda x: os.path.splitext(x)[1].lower() not in (".jpg", ".jpeg")):
        if os.path.splitext(f)[1].lower() in (".jpg", ".jpeg", ".arw", ".dng", ".nef", ".cr2", ".tif", ".tiff"):
            g = exif_gps(os.path.join(d, f))
            if g:
                return g
    return None


# ---- orientation (横图 / 竖图) as shot: EXIF size + rotation, read together with GPS (one file read)
_EXB = {}


def _tiff_orient(b, base):
    e = "<" if b[base:base + 2] == b"II" else ">"
    u16 = lambda o: struct.unpack(e + "H", b[base + o:base + o + 2])[0]
    u32 = lambda o: struct.unpack(e + "I", b[base + o:base + o + 4])[0]

    def ent(ifd):
        for k in range(u16(ifd)):
            p = ifd + 2 + k * 12
            yield u16(p), u16(p + 2), p + 8
    val = lambda t, vp: u16(vp) if t == 3 else u32(vp)
    o, w, h, ex = 1, 0, 0, None
    for tag, t, vp in ent(u32(4)):
        if tag == 0x0112:
            o = val(t, vp)
        elif tag == 0x8769:
            ex = u32(vp)
    if ex:
        for tag, t, vp in ent(ex):
            if tag == 0xA002:
                w = val(t, vp)
            elif tag == 0xA003:
                h = val(t, vp)
    return o, w, h


def _tiff_taken(b, base):
    """EXIF DateTimeOriginal as seconds (local clock of the camera), or None."""
    e = "<" if b[base:base + 2] == b"II" else ">"
    u16 = lambda o: struct.unpack(e + "H", b[base + o:base + o + 2])[0]
    u32 = lambda o: struct.unpack(e + "I", b[base + o:base + o + 4])[0]

    def ent(ifd):
        for k in range(u16(ifd)):
            p = ifd + 2 + k * 12
            yield u16(p), u16(p + 2), u32(p + 4), p + 8
    ex = next((u32(vp) for tag, t, c, vp in ent(u32(4)) if tag == 0x8769), None)
    if not ex:
        return None
    for tag, t, c, vp in ent(ex):
        if tag == 0x9003 and t == 2 and c >= 19:
            raw = b[base + u32(vp):base + u32(vp) + 19].decode("ascii", "ignore")
            try:
                return time.mktime(time.strptime(raw, "%Y:%m:%d %H:%M:%S"))
            except (ValueError, OverflowError):
                return None
    return None


def _orient_code(o, w, h):
    if not (w and h):
        w, h = 3, 2  # camera sensors are 3:2 landscape unless the file says otherwise
    if o in (5, 6, 7, 8):
        w, h = h, w
    return "s" if max(w, h) / min(w, h) < 1.05 else ("h" if w > h else "v")


def _exif_basic(path):
    """{'gps': (lat, lon) | None, 'o': 'h' | 'v' | 's'} from the first 512 KB of a JPEG / TIFF-based RAW."""
    try:
        st = os.stat(path)
    except OSError:
        return {}
    ck = (path, st.st_mtime, st.st_size)
    if ck in _EXB:
        return _EXB[ck]
    r = {}
    try:
        with open(path, "rb") as f:
            b = f.read(512 * 1024)
        base = -1
        if b[:2] == b"\xff\xd8":
            i = b.find(b"Exif\0\0")
            base = i + 6 if 0 < i < 65536 else -1
        elif b[:2] in (b"II", b"MM"):
            base = 0
        if base >= 0:
            try:
                r["gps"] = _tiff_gps(b, base)
            except Exception:
                pass
            try:
                r["o"] = _orient_code(*_tiff_orient(b, base))
            except Exception:
                pass
            try:
                r["t"] = _tiff_taken(b, base)
            except Exception:
                pass
    except Exception:
        pass
    _EXB[ck] = r
    return r


def photo_orient(shoot, files):
    d = os.path.join(IMPORT, shoot)
    for f in sorted(files, key=lambda x: os.path.splitext(x)[1].lower() not in RAW_EXT):
        if os.path.splitext(f)[1].lower() in (".jpg", ".jpeg", ".arw", ".dng", ".nef", ".cr2", ".tif", ".tiff"):
            o = _exif_basic(os.path.join(d, f)).get("o")
            if o:
                return o
    return ""


def photo_taken(shoot, files):
    d = os.path.join(IMPORT, shoot)
    for f in sorted(files, key=lambda x: os.path.splitext(x)[1].lower() not in RAW_EXT):
        if os.path.splitext(f)[1].lower() in (".jpg", ".jpeg", ".arw", ".dng", ".nef", ".cr2", ".tif", ".tiff"):
            t = _exif_basic(os.path.join(d, f)).get("t")
            if t:
                return t
    return None


_LI = {}


def _shoot_files(shoot):
    d = os.path.join(IMPORT, shoot)
    try:
        m = os.stat(d).st_mtime
    except OSError:
        return {}
    c = _LI.get(d)
    if not c or c[0] != m:
        c = _LI[d] = (m, list_images(d))
    return c[1]


def orient_of(shoot, stem):
    return photo_orient(shoot, _shoot_files(shoot).get(stem) or [])


def with_orient(sets):
    for s in sets:
        for p in s.get("photos", []):
            if not p.get("o"):
                p["o"] = orient_of(p["shoot"], p["stem"])
    return sets


def _compat(o, so):
    """Square or unknown photos fit any set; otherwise landscape only with landscape, portrait with portrait."""
    return not o or not so or o == "s" or so == "s" or o == so


def set_orient(photos):
    for p in photos:
        o = p.get("o") or orient_of(p["shoot"], p["stem"])
        if o in ("h", "v"):
            return o
    return ""


def pool_ok(proj, p):
    """In the 🎲 / AI pool: picked (if only picked are wanted) and the photo that stands for its ⧉ stack."""
    return (p["picked"] or proj.get("pool") != "picked") and p.get("rep", True)



def in_area(g, area):
    return bool(area) and area[0] <= g[0] <= area[1] and area[2] <= g[1] <= area[3]


def shoot_match(proj, shoot):
    n = nfc(shoot)
    if n in map(nfc, proj["exclude"]):
        return "excluded"
    if n in map(nfc, proj["include"]):
        return "manual"
    if any(nfc(k) and nfc(k) in n for k in proj["keywords"]):
        return "keyword"
    return None


def project_photos(proj):
    """All photos of the project: list of dicts (shoot, stem, picked, rejected, gps, why)."""
    ctx, st = scan(), load_state()
    posted = {pid for p in proj["posted"] for pid in p["photos"]}
    out, shoots = [], {}
    for shoot in ctx["shoots"]:
        how = shoot_match(proj, shoot)
        ss = shoot_state(st, shoot)
        work, _, _ = shoot_sets(ctx, shoot, ss)
        picks, rejects = set(ss["picks"]), set(ss["rejects"])
        info = shoots.setdefault(shoot, {"name": shoot, "match": how, "photos": 0, "gps_in": 0, "gps_out": 0, "no_gps": 0})
        for stem, files in ctx["imports"][shoot].items():
            if not any(os.path.splitext(f)[1].lower() in IMG_EXT for f in files):
                continue
            g = photo_gps(shoot, files)
            if g:
                inside = in_area(g, proj.get("area"))
                info["gps_in" if inside else "gps_out"] += 1
                if not inside or how == "excluded":
                    continue
                why = "gps"
            else:
                info["no_gps"] += 1
                if how not in ("keyword", "manual"):
                    continue
                why = how
            k = key_of(stem)
            pid = shoot + "|" + stem
            info["photos"] += 1
            out.append({"id": pid, "shoot": shoot, "stem": stem, "date": date_of(shoot),
                        "picked": stem in picks or k in work, "rejected": stem in rejects and k not in work,
                        "posted": pid in posted, "gps": g, "why": why, "o": photo_orient(shoot, files),
                        "t": photo_taken(shoot, files)})
    apply_stacks(proj, out)
    return out, shoots


def project_summary(name):
    with PROJ_LOCK:
        pr = load_projects()
        name, proj = get_project(pr, name)
    photos, shoots = project_photos(proj)
    scores = proj["scores"]
    pool = [p for p in photos if not p["rejected"] and not p["posted"]]
    queued = queued_ids(proj)
    shufflable = [p for p in pool if p["id"] in scores and scores[p["id"]].get("score", 0) >= ROLL_MIN_SCORE
                  and p["id"] not in queued]
    rows = [s for s in shoots.values() if s["match"] or s["gps_in"]]
    rows.sort(key=lambda s: date_of(s["name"]), reverse=True)
    others = sorted((s["name"] for s in shoots.values() if not (s["match"] or s["gps_in"])),
                    key=date_of, reverse=True)
    skipped = set(proj.get("skipped", []))
    posted_ids = {pid for p in proj["posted"] for pid in p["photos"]}
    return {
        "name": name, "brief": proj["brief"], "keywords": proj["keywords"], "area": proj["area"],
        "context": proj.get("context", ""), "edit_prompt": proj.get("edit_prompt", ""), "group_prompt": proj.get("group_prompt", ""), "set_min": set_range(proj)[0], "set_max": set_range(proj)[1],
        "shoots": rows, "other_shoots": others,
        "counts": {"photos": len(photos), "pool": len(pool), "picked": sum(p["picked"] for p in pool),
                   "scored": sum(1 for p in pool if p["id"] in scores),
                   "with_gps": sum(1 for p in photos if p["gps"]), "posted": len(proj["posted"]),
                   "shuffle_picked": sum(1 for p in shufflable if p["picked"]), "shuffle_all": len(shufflable),
                   "roll_q_n": sum(1 for p in shufflable if pool_ok(proj, p) and kw_match(p, scores[p["id"]], kw_terms(proj.get("roll_q"))))
                   if proj.get("roll_q") else 0},
        "roll_q": proj.get("roll_q", ""), "roll_q_terms": kw_terms(proj.get("roll_q")),
        "pool": proj.get("pool", "all"), "mode": proj.get("mode", "factory"),
        "suggestions": with_orient(with_edit_state(live_suggestions(proj, skipped, posted_ids))),
        "trash": with_orient(sorted([dict(x, paid=is_paid(x)) for x in proj["suggestions"] if x.get("trashed")],
                                    key=lambda x: -x["trashed"])),
        "posted": proj["posted"][::-1],
        "claude": CLAUDE_BIN, "stats": proj.get("stats"), "campaigns": proj.get("campaigns", ""),
        "campaigns_live": len(live_campaigns(proj)), "note_match": note_options(proj, name),
        "runs": proj.get("runs", [])[-5:][::-1],
        "roll": with_orient([x for x in proj.get("roll", []) if not any(p["id"] in posted_ids for p in x["photos"])]),
        "since_keep": proj.get("rolls_since_keep", 0),
        "auto": SCORE_AUTO, "batch_max": SCORE_MAX_RUN,
    }



XHS_URL = re.compile(r"https?://[^\s，。！、\u3000<>\"']+")


def clean_url(text):
    """Accept a link or 小红书's share text ("… http://xhslink.com/xxx 复制本条信息…"); return the link."""
    m = XHS_URL.search(str(text or ""))
    if not m:
        return ""
    u = m.group(0).rstrip(".,)")
    pu = urllib.parse.urlsplit(u)
    if "xiaohongshu.com" in pu.netloc:  # drop tracking parameters, keep the note id (and xsec_token if any)
        q = [(k, v) for k, v in urllib.parse.parse_qsl(pu.query) if k in ("xsec_token",)]
        u = urllib.parse.urlunsplit((pu.scheme, pu.netloc, pu.path, urllib.parse.urlencode(q), ""))
    return u


def add_posted(proj, ids, url="", title="", suggestion=None):
    """Record photos as posted. Same link = same post, so photos are added to it."""
    ids = [i for i in ids if i]
    if not ids:
        return
    for e in proj["posted"]:  # a photo belongs to one post only
        e["photos"] = [x for x in e["photos"] if x not in ids]
    proj["posted"] = [e for e in proj["posted"] if e["photos"]]
    same = next((e for e in proj["posted"] if url and e.get("url") == url), None)
    if same:
        same["photos"] += ids
        if title and not same.get("title"):
            same["title"] = title
    else:
        proj["posted"].append({"time": time.time(), "photos": ids, "title": title, "url": url,
                               "suggestion": suggestion})


# ---- the post number inside the text. Stored as 「第N篇」/「N/101」, shown and exported with the real number,
# so changing the number later changes the text too.
def _no_total(pname):
    m = re.search(r"\d+$", pname or "")
    return m.group(0) if m else r"\d+"


def fill_no(text, no, pname):
    """第N篇 → 第17篇, N/101 → 17/101 (unchanged while there is no number)."""
    text, no = str(text or ""), str(no or "").strip()
    if not no:
        return text
    text = re.sub(r"(第\s*)[NnＮ](\s*篇)", lambda m: m.group(1) + no + m.group(2), text)
    return re.sub(r"(?<![A-Za-z0-9])[NnＮ](\s*[/／]\s*%s(?!\d))" % _no_total(pname), lambda m: no + m.group(1), text)


def keep_no(text, no, pname):
    """The other way round, before saving: this post's own number becomes N again."""
    text, no = str(text or ""), str(no or "").strip()
    if not no:
        return text
    text = re.sub(r"(第\s*)%s(\s*篇)" % re.escape(no), r"\1N\2", text)
    return re.sub(r"(?<![A-Za-z0-9/／.])%s(\s*[/／]\s*%s(?!\d))" % (re.escape(no), _no_total(pname)), r"N\1", text)


def set_post_no(s, no, pname):
    """Change a set's number. Text written before 2026-12-22 may hold the old number itself: turn it into N once."""
    old, no = str(s.get("post_no") or ""), str(no or "").strip()[:10]
    if old and old != no and not s.get("no_tpl"):
        for k in ("title", "caption"):
            s[k] = keep_no(s.get(k), old, pname)
    if old != no:
        s["no_tpl"] = True
    s["post_no"] = no


def with_edit_state(sets):
    if not any(x.get("status") in ("queued", "ready") for x in sets):
        return sets
    idx = edit_index()
    for x in sets:
        if x.get("status") in ("queued", "ready"):
            x["edit_state"] = {p["id"]: photo_edit_state(p["stem"], idx)[0] for p in x["photos"]}
    return sets


def is_paid(s):
    """Sets that cost tokens (built by AI, or captioned by AI) are never deleted – only moved to the bin."""
    return s.get("source") == "ai" or bool(s.get("captioned")) or bool(s.get("ai_filled")) or bool(s.get("rt"))


def live_suggestions(proj, skipped, posted_ids):
    """Suggestions not in the bin; posted photos are taken out of each set (sets need 2+ photos left)."""
    out = []
    for s in proj["suggestions"]:
        if s.get("trashed"):
            continue
        left = [x for x in s["photos"] if x["id"] not in posted_ids]
        if len(left) >= (1 if s.get("source") == "author" else 2):  # an author post may start with one photo
            x = dict(s, photos=left, removed=len(s["photos"]) - len(left))
            if s.get("rt"):
                x["rt"] = rt_brief(s)
            out.append(x)
    return out


def photo_projects(shoot, stem):
    """Projects this photo belongs to, and whether/where it was posted (for the right-click menu)."""
    shoot = resolve_shoot(shoot)
    ctx = scan()
    files = ctx["imports"].get(shoot, {}).get(stem)
    if not files:
        return []
    g = photo_gps(shoot, files)
    pid = shoot + "|" + stem
    with PROJ_LOCK:
        pr = load_projects()
    out = []
    for name, proj in pr.items():
        how = shoot_match(proj, shoot)
        member = in_area(g, proj.get("area")) and how != "excluded" if g else how in ("keyword", "manual")
        post = next((e for e in proj["posted"] if pid in e["photos"]), None)
        if member or post:
            out.append({"name": name, "posted": bool(post), "url": (post or {}).get("url", ""),
                        "title": (post or {}).get("title", "")})
    return out

def project_update(name, body):
    with PROJ_LOCK:
        pr = load_projects()
        name, proj = get_project(pr, name)
        if "shoot" in body:
            s, mode = resolve_shoot(body["shoot"]), body.get("mode")
            proj["include"] = [x for x in proj["include"] if nfc(x) != nfc(s)]
            proj["exclude"] = [x for x in proj["exclude"] if nfc(x) != nfc(s)]
            if mode == "include":
                proj["include"].append(s)
            elif mode == "exclude":
                proj["exclude"].append(s)
        if "keywords" in body:
            proj["keywords"] = [k.strip() for k in body["keywords"] if k.strip()]
        if "edit_prompt" in body:
            proj["edit_prompt"] = str(body["edit_prompt"] or "")[:4000] if body["edit_prompt"] != "__default__" \
                else EDIT_PROMPT_PIXELMATOR
        if "context" in body:
            proj["context"] = str(body["context"] or "")[:20000]
        if "campaigns" in body:
            proj["campaigns"] = str(body["campaigns"] or "")[:4000]
        if "group_prompt" in body:
            proj["group_prompt"] = str(body["group_prompt"])[:4000]
        if "set_min" in body or "set_max" in body:
            lo = max(2, min(9, int(body.get("set_min") or proj.get("set_min") or 3)))
            proj["set_min"], proj["set_max"] = lo, max(lo, min(9, int(body.get("set_max") or proj.get("set_max") or 5)))
        if "brief" in body:
            proj["brief"] = str(body["brief"])[:2000]
        if "roll_q" in body:
            proj["roll_q"] = re.sub(r"\s+", " ", str(body["roll_q"] or "")).strip()[:60]
        if body.get("pool") in ("picked", "all"):
            proj["pool"] = body["pool"]
        if body.get("mode") in ("author", "factory"):
            proj["mode"] = body["mode"]
        if "post" in body or "photos" in body:  # mark a suggestion or some photos as posted
            sug = next((s for s in proj["suggestions"] if s["id"] == body.get("post")), None)
            ids = [p["id"] for p in sug["photos"]] if sug else [str(x) for x in body.get("photos", [])]
            add_posted(proj, ids, clean_url(body.get("url")), (sug or {}).get("title", "") or body.get("title", ""),
                       (sug or {}).get("id"))
        if "unpost" in body:
            # an undone match is not made again by the next import
            proj["note_skip"] = (proj.get("note_skip") or []) + [
                p["note"] for p in proj["posted"] if p.get("time") == body["unpost"] and p.get("note")]
            proj["posted"] = [p for p in proj["posted"] if p.get("time") != body["unpost"]]
        if "unpost_photo" in body:
            for e in proj["posted"]:
                e["photos"] = [x for x in e["photos"] if x != body["unpost_photo"]]
            proj["posted"] = [e for e in proj["posted"] if e["photos"]]
        if "merge_into" in body:  # add photos to an existing post
            tgt = next((e for e in proj["posted"] if e.get("time") == body["merge_into"]), None)
            ids = [str(x) for x in body.get("ids", [])]
            if tgt and ids:
                for e in proj["posted"]:
                    e["photos"] = [x for x in e["photos"] if x not in ids]
                tgt["photos"] += ids
                proj["posted"] = [e for e in proj["posted"] if e["photos"]]
        if "set_url" in body:
            for e in proj["posted"]:
                if e.get("time") == body["set_url"]:
                    e["url"] = clean_url(body.get("url"))
                    if body.get("title") is not None:
                        e["title"] = str(body["title"])[:200]
        for key, st in (("to_ready", "ready"), ("to_queued", "queued")):
            for x in proj["suggestions"]:
                if body.get(key) and x["id"] == body[key]:
                    x["status"] = st
        if "queue" in body or "unqueue" in body:
            for x in proj["suggestions"]:
                if x["id"] == body.get("queue"):
                    x["status"], x["kept"] = "queued", time.time()
                elif x["id"] == body.get("unqueue"):
                    x["status"] = ""
            if body.get("unqueue"):  # a free shuffle set goes back into the 🎲 feed; paid ones stay (🧠 tab)
                x = next((y for y in proj["suggestions"] if y["id"] == body["unqueue"]), None)
                if x and not is_paid(x):
                    proj["suggestions"].remove(x)
                    proj["roll"] = [dict(x, via="top", status="")] + proj.get("roll", [])
        if body.get("clear_roll"):
            proj["roll"] = []
        if "keep_roll" in body:
            roll_feedback(proj, body["keep_roll"], True)
        if "dislike_roll" in body:
            roll_feedback(proj, body["dislike_roll"], False)
        for key in ("skip", "trash"):  # "skip" kept for old pages
            for x in proj["suggestions"]:
                if body.get(key) and x["id"] == body[key]:
                    x["trashed"] = time.time()
        if body.get("restore"):
            for x in proj["suggestions"]:
                if x["id"] == body["restore"]:
                    x.pop("trashed", None)
        if body.get("purge"):
            x = next((y for y in proj["suggestions"] if y["id"] == body["purge"]), None)
            if x and x.get("trashed"):
                if is_paid(x):
                    raise ValueError("AI-made sets are kept forever – they stay in the bin")
                proj["suggestions"].remove(x)
        save_projects(pr)
    if body.get("to_ready"):  # ✨ fill the cover & info card text right away (once, only empty fields)
        try:
            ai_card(name, body["to_ready"], auto=True)
        except Exception as e:
            print("auto card text:", e)
    return project_summary(name)


def create_project(name, keywords):
    name = nfc(name).strip().replace("/", "-")
    if not name:
        raise ValueError("Name required")
    with PROJ_LOCK:
        pr = load_projects()
        if any(nfc(k) == name for k in pr):
            raise ValueError("Project exists")
        p = json.loads(json.dumps(DEFAULT_PROJECTS["湘南101"]))
        p.update(keywords=[k.strip() for k in keywords if k.strip()], area=None, brief=name)
        pr[name] = p
        save_projects(pr)
    return {"ok": True, "name": name}


# ---- AI
def set_range(proj):
    lo = max(2, min(9, int(proj.get("set_min") or 3)))
    hi = max(lo, min(9, int(proj.get("set_max") or 5)))
    return lo, hi


# ---- 📈 how past 小红书 notes did (the .xlsx the creator site exports) and the running campaigns
STAT_COLS = {"笔记标题": "title", "首次发布时间": "at", "体裁": "kind", "曝光": "imp", "观看量": "views", "封面点击率": "ctr",
             "点赞": "likes", "评论": "comments", "收藏": "saves", "涨粉": "follows", "分享": "shares", "人均观看时长": "dur"}


def read_xlsx(data):
    """Rows of the first sheet as lists of strings (standard library only)."""
    import io
    import zipfile
    import xml.etree.ElementTree as ET
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        if sum(i.file_size for i in z.infolist()) > 50 << 20:
            raise ValueError("The file is too big")
        text = lambda e: "".join(t.text or "" for t in e.iter(ns + "t"))
        shared = [text(x) for x in ET.fromstring(z.read("xl/sharedStrings.xml")).iter(ns + "si")] \
            if "xl/sharedStrings.xml" in z.namelist() else []
        sheet = sorted(n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n))[0]
        out = []
        for r in ET.fromstring(z.read(sheet)).iter(ns + "row"):
            row = []
            for c in r.iter(ns + "c"):
                m = re.match(r"[A-Z]+", c.get("r") or "")
                i = len(row)
                if m:
                    i = 0
                    for ch in m.group(0):
                        i = i * 26 + ord(ch) - 64
                    i -= 1
                if i > 500:
                    continue
                row += [""] * (i + 1 - len(row))
                v = c.find(ns + "v")
                row[i] = text(c) if c.get("t") == "inlineStr" else "" if v is None else \
                    shared[int(v.text)] if c.get("t") == "s" else (v.text or "")
            out.append(row)
        return out
    except (zipfile.BadZipFile, KeyError, IndexError, ET.ParseError):
        raise ValueError("Can't read this file – choose the .xlsx exported from 小红书创作服务平台")


def _tkey(t):
    """A title without punctuation, emoji and glyph variants, to compare it with the published one."""
    return re.sub(r"[\W_]+", "", nfc(t or "").replace("鵠", "鹄")).lower()


def _note_time(at):
    return time.mktime(time.strptime(at, "%Y-%m-%d %H:%M"))


def _note_targets(proj, pname):
    """What a note can belong to: posts without a note yet, and unpublished sets in 待修图发布 / 成图."""
    gone = {pid for e in proj["posted"] for pid in e["photos"]}
    done = {e.get("suggestion") for e in proj["posted"]}
    sets = [x for x in live_suggestions(proj, [], gone) if x.get("status") in ("queued", "ready") and x["id"] not in done]
    return ([("p:%r" % e["time"], e.get("title") or "", e["photos"], e) for e in proj["posted"] if not e.get("note")],
            [("s:" + x["id"], fill_no(x.get("title"), x.get("post_no"), pname), [q["id"] for q in x["photos"]], x) for x in sets])


def _free_notes(proj):
    used = {e.get("note") for e in proj["posted"]}
    return [n for n in (proj.get("stats") or {}).get("notes", []) if n["at"] not in used and n["title"]]


def _link_note(proj, note, target):
    """Connect a published note with a post, or mark a set as posted at the time it was really published."""
    kind, x = target[0][0], target[3]
    if kind == "p":
        x.update(note=note["at"], title=note["title"])
        return x
    t = _note_time(note["at"])
    while any(e["time"] == t for e in proj["posted"]):  # the time is also a post's id
        t += 1
    add_posted(proj, target[2], "", note["title"], x["id"])
    e = proj["posted"][-1]
    e.update(time=t, note=note["at"])
    proj["posted"].sort(key=lambda y: y["time"])
    return e


def match_notes(proj, pname):
    """After an import: the same title on exactly one note and one post / set → connected by itself."""
    linked = marked = 0
    skip, free = set(proj.get("note_skip") or []), _free_notes(proj)
    for n in free:
        k = _tkey(n["title"])
        if len(k) < 4 or sum(1 for m in free if _tkey(m["title"]) == k) > 1:
            continue
        posts, sets = _note_targets(proj, pname)
        hit = [t for t in posts + sets if _tkey(t[1]) == k]
        if len(hit) != 1:
            continue
        if hit[0][0][0] == "p":
            _link_note(proj, n, hit[0])
            linked += 1
        # not by itself: undone before, a video, some photos already in another post, or a set / text made after publishing
        elif n["at"] not in skip and n["kind"] != "视频" and not hit[0][3].get("removed") \
                and max(hit[0][3].get("captioned") or 0, hit[0][3].get("time") or 0) < _note_time(n["at"]) + 86400:
            _link_note(proj, n, hit[0])["auto"] = True
            marked += 1
    return linked, marked


def note_options(proj, pname):
    """Notes that look like one of your posts or sets, for you to confirm: a similar title, or marked at about that time."""
    import difflib
    skip, out = set(proj.get("note_skip") or []), []
    free = [n for n in _free_notes(proj) if n["at"] not in skip]
    if not free:
        return out
    posts, sets = _note_targets(proj, pname)
    for n in free:
        k, t, opts = _tkey(n["title"]), _note_time(n["at"]), []
        for to, title, photos, x in posts + sets:
            r = difflib.SequenceMatcher(None, k, _tkey(title), False).ratio() if title else 0
            near = to[0] == "p" and abs(x["time"] - t) < 3 * 3600
            if r >= 0.6 or near:
                opts.append((r + (0.5 if near else 0), {"to": to, "title": title, "photos": photos[:9], "posted": to[0] == "p"}))
        if opts:
            out.append({"at": n["at"], "title": n["title"], "options": [o for _, o in sorted(opts, key=lambda o: -o[0])[:3]]})
    return out


def note_match(name, at, to):
    """Your answer for one note: connect it to a post / set, or ("") none of these."""
    with PROJ_LOCK:
        pr = load_projects()
        pname, proj = get_project(pr, name)
        n = next((x for x in _free_notes(proj) if x["at"] == at), None)
        if not n:
            raise KeyError("Note not found")
        if to:
            posts, sets = _note_targets(proj, pname)
            t = next((x for x in posts + sets if x[0] == to), None)
            if not t:
                raise KeyError("Set not found")
            _link_note(proj, n, t)
        else:
            proj["note_skip"] = (proj.get("note_skip") or []) + [at]
        save_projects(pr)
    return {"ok": True}


def import_stats(name, data, force=False):
    rows = read_xlsx(data)
    h = next((i for i, r in enumerate(rows) if "笔记标题" in r and "曝光" in r), None)
    if h is None:
        raise ValueError("这个表格里没有「笔记标题」和「曝光」– 请选小红书导出的「笔记列表明细表」")
    cols = {STAT_COLS[c]: i for i, c in enumerate(rows[h]) if c in STAT_COLS}
    notes = []
    for r in rows[h + 1:]:
        get = lambda k: r[cols[k]].strip() if k in cols and cols[k] < len(r) else ""
        n = {"title": get("title")[:200], "at": "", "kind": get("kind")[:10]}
        m = re.match(r"(\d{4})\D(\d{1,2})\D(\d{1,2})\D+(\d{1,2})\D(\d{1,2})", get("at"))
        if not m:
            continue
        n["at"] = "%s-%02d-%02d %02d:%02d" % (m.group(1), *map(int, m.groups()[1:]))
        for k in ("imp", "views", "ctr", "likes", "comments", "saves", "follows", "shares", "dur"):
            try:
                n[k] = round(float(get(k) or 0), 4)
            except ValueError:
                n[k] = 0
        notes.append(n)
    if not notes:
        raise ValueError("No notes found in this file")
    with PROJ_LOCK:
        pr = load_projects()
        pname, proj = get_project(pr, name)
        old = {n["at"]: n for n in (proj.get("stats") or {}).get("notes", [])}
        words = [nfc(k) for k in proj["keywords"]] + [nfc(re.sub(r"\d+$", "", pname))]
        hit = sum(1 for n in notes if n["at"] in old or any(w and w in nfc(n["title"]) for w in words))
        if hit * 2 < len(notes) and not force:  # probably the export of another account
            return {"confirm": True, "hit": hit, "total": len(notes), "titles": [n["title"] for n in notes[:4]]}
        new = sum(1 for n in notes if n["at"] not in old)
        old.update({n["at"]: n for n in notes})
        proj["stats"] = {"time": time.time(), "notes": sorted(old.values(), key=lambda n: n["at"], reverse=True)[:1000]}
        linked, marked = match_notes(proj, pname)
        ask = len(note_options(proj, pname))
        save_projects(pr)
    return {"ok": True, "new": new, "updated": len(notes) - new, "total": len(old), "linked": linked, "marked": marked, "ask": ask}


def live_campaigns(proj):
    """Campaign lines that are not over yet (the last date in a line is its end; no date = always on)."""
    today, out = time.strftime("%Y-%m-%d"), []
    for ln in str(proj.get("campaigns") or "").splitlines():
        d = re.findall(r"(\d{4})\D(\d{1,2})\D(\d{1,2})", ln)
        if ln.strip() and (not d or "%s-%02d-%02d" % (d[-1][0], int(d[-1][1]), int(d[-1][2])) >= today):
            out.append(ln.strip()[:300])
    return out[:20]


def post_facts(proj):
    """Results of past notes and running campaigns, as text for the AI ("" when there is nothing)."""
    out, notes = [], (proj.get("stats") or {}).get("notes", [])
    if notes:
        key = lambda t: re.sub(r"\W+", "", nfc(t or ""))
        tags = {key(x.get("title")): x.get("tags") for x in proj["suggestions"] if x.get("tags") and x.get("title")}
        lines = []
        byid = {x["id"]: x.get("tags") for x in proj["suggestions"]}
        linked = {e["note"]: byid.get(e.get("suggestion")) for e in proj["posted"] if e.get("note")}
        for n in notes[:40]:
            t = linked.get(n["at"]) or (tags.get(key(n["title"])) if n["title"] else None)
            lines.append("- %s %s「%s」 exposure %d, cover click %.1f%%, likes %d, saves %d, comments %d, avg %ds%s" % (
                n["at"], n["kind"], n["title"], n["imp"], n["ctr"] * 100, n["likes"], n["saves"], n["comments"], n["dur"],
                "; tags " + " ".join(t) if t else ""))
        out.append("Results of the photographer's published 小红书 notes (small numbers: use them as hints, not proof; the "
                   "newest notes are still collecting views):\n" + "\n".join(lines))
    camp = live_campaigns(proj)
    if camp:
        out.append("小红书 campaigns running now. Use a campaign's tags only if the photos really fit its topic:\n- "
                   + "\n- ".join(camp))
    return "\n\n".join(out)


TAGS_PROMPT = """You choose 小红书 hashtags for a photographer's posts.
Project: {brief}

Posts to tag:
{sets}

{facts}

Rules:
- 5 to 8 tags per post, most important first. Real words people search for: place, subject, season or light, camera, travel use.
- Keep the series tag{series}. Every tag must be true for these photos; never invent a place or subject.
- Mix 2–3 broad tags with 2–4 specific ones, and vary the specific ones between posts: the same list on every post is what we want to avoid.
- Learn from the results above where they say something; don't claim to know what is trending today.
- "why": one short Chinese sentence: what you changed and what it is based on.
Do not read any files. Reply with ONLY JSON: {{"sets": {{"<id>": {{"tags": ["#…"], "why": "…"}}}}}}"""


def ai_tags(name, set_id=""):
    """🏷 New tags for one set, or for all sets in 待修图发布 and 成图 (one text-only call). The old ones are kept for undo."""
    if AI["running"]:
        raise ValueError("AI is already working")
    with PROJ_LOCK:
        pname, proj = get_project(load_projects(), name)
    gone = {pid for p in proj["posted"] for pid in p["photos"]}
    done = {p.get("suggestion") for p in proj["posted"]}  # published posts keep the tags they were posted with
    sets = [x for x in live_suggestions(proj, [], gone) if x["id"] not in done and (
        x["id"] == set_id if set_id else x.get("status") in ("queued", "ready") and (x.get("caption") or x.get("title")))][:40]
    if not sets:
        raise ValueError("还没有写好文案的组")
    AI.update(running=True, step="🏷 正在更新标签…", done=0, total=1, error=None, project=pname, cost=0.0, mode="tags",
              set=set_id or None, job=time.time())

    def run():
        d = os.path.join(CACHE, "ai", "t%d" % int(time.time()))
        try:
            os.makedirs(d, exist_ok=True)
            lines = []
            for x in sets:
                seen = list(dict.fromkeys(t for p in x["photos"] for t in p.get("tags") or []))[:14]
                lines.append("- id %s | title: %s | theme: %s | shoots: %s | in the photos: %s | text: %s | tags now: %s" % (
                    x["id"], x.get("title", ""), x.get("intent") or x.get("theme", ""),
                    ", ".join(sorted({p["shoot"] for p in x["photos"]})),
                    "; ".join(p["subject"] for p in x["photos"] if p.get("subject"))[:300] + " " + "、".join(seen),
                    re.sub(r"\s+", " ", x.get("caption") or "")[:300], " ".join(x.get("tags") or []) or "(none)"))
            res, cost = claude_json(TAGS_PROMPT.format(
                brief=proj["brief"] or pname, sets="\n".join(lines), facts=post_facts(proj) or "(no results of past notes yet)",
                series=" #" + pname if re.search(r"\d$", pname) else ""), d, model=CAPTION_MODEL, effort="low")
            AI["cost"] += cost or 0
            got, n = res.get("sets") or {}, 0
            with PROJ_LOCK:
                pr = load_projects()
                p2 = pr[pname]
                for x in p2["suggestions"]:
                    g = got.get(x["id"])
                    if not isinstance(g, dict) or x["id"] not in {y["id"] for y in sets}:
                        continue
                    new = list(dict.fromkeys("#" + re.sub(r"[\s#]+", "", str(t)) for t in g.get("tags") or [] if str(t).strip(" #")))[:10]
                    if new:
                        if new != (x.get("tags") or []):
                            x["tags_prev"] = x.get("tags") or []
                        x["tags"], x["tags_why"], n = new, str(g.get("why") or "")[:200], n + 1
                p2.setdefault("runs", []).append({"time": time.time(), "mode": "tags", "scored": 0, "cost": round(AI["cost"], 4)})
                save_projects(pr)
            if not n:
                raise RuntimeError("Claude gave no tags")
            AI.update(done=1, step="🏷 已更新 %d 组的标签" % n)
        except Exception as e:
            AI["error"] = str(e)
            AI["step"] = "Error"
        finally:
            AI["running"] = False
            shutil.rmtree(d, ignore_errors=True)

    threading.Thread(target=run, daemon=True).start()
    return dict(AI)


def tags_undo(name, set_id):
    with PROJ_LOCK:
        pr = load_projects()
        _, proj = get_project(pr, name)
        s = _find_set(proj, set_id)
        if not s or "tags_prev" not in s:
            raise KeyError("Nothing to undo")
        s["tags"] = s.pop("tags_prev")
        s.pop("tags_why", None)
        save_projects(pr)
        return with_orient([dict(s)])[0]


def with_rules(prompt, proj, context=False):
    """Put the photographer's own grouping instructions and set size into an AI prompt."""
    lo, hi = set_range(proj)
    rng = str(lo) if lo == hi else "%d to %d" % (lo, hi)
    prompt = prompt.replace("3 to 5 photos", rng + " photos").replace("3–5 photo set", rng + " photo set")
    edit = (proj.get("edit_prompt") or "").strip()
    if edit:
        prompt += ("\n\nHow to write editing advice (every 'note' / 'edits' field) – follow exactly:\n" + edit)
    ctx = (proj.get("context") or "").strip()
    if context and ctx:
        prompt += ("\n\nSeries context from the photographer (posting rules, past posts, story style). "
                   "Use it for grouping and writing; don't repeat ideas of past posts:\n" + ctx)
    facts = post_facts(proj) if context else ""
    if facts:
        prompt += "\n\n" + facts
    rules = (proj.get("group_prompt") or "").strip()
    if rules:
        prompt += ("\n\nThe photographer's own instructions for this project – follow them closely "
                   "(they override the defaults above):\n" + rules)
    return prompt


# ---- how much of the Claude Code plan is used (the CLI's /usage – no model call, costs nothing)
USAGE = {"t": 0, "data": None}
USAGE_LOCK = threading.Lock()
SESSION_RE = re.compile(r"Current session:\s*(\d+(?:\.\d+)?)%\s*used(?:\s*·\s*resets\s*([^\n]+))?", re.I)
WEEK_RE = re.compile(r"Current week \(all models\):\s*(\d+(?:\.\d+)?)%\s*used(?:\s*·\s*resets\s*([^\n]+))?", re.I)


def claude_usage(max_age=30):
    """{'ok', 'session' %, 'session_reset', 'week' %, 'week_reset'} – ok False when it can't be read (e.g. API key)."""
    with USAGE_LOCK:
        if USAGE["data"] is not None and time.time() - USAGE["t"] < max_age:
            return USAGE["data"]
        env = dict(os.environ)
        for k in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):
            env.pop(k, None)
        d = {"ok": False}
        try:
            os.makedirs(CACHE, exist_ok=True)
            r = subprocess.run([CLAUDE_BIN, "-p", "/usage", "--output-format", "json", "--no-session-persistence"],
                               cwd=CACHE, capture_output=True, text=True, timeout=60, env=env)
            text = json.loads(r.stdout).get("result") or ""
            m, w = SESSION_RE.search(text), WEEK_RE.search(text)
            if m:
                d = {"ok": True, "session": float(m.group(1)), "session_reset": (m.group(2) or "").strip(),
                     "week": float(w.group(1)) if w else None, "week_reset": ((w.group(2) or "").strip() if w else "")}
            else:
                d = {"ok": False, "error": text[:200] or (r.stderr or "")[:200]}
        except Exception as e:
            d = {"ok": False, "error": str(e)[:200]}
        USAGE.update(t=time.time(), data=d)
        return d


def stopping():
    """True when ⏹ was pressed for the job that is running now."""
    return bool(AI.get("stop")) and AI.get("stop") == AI.get("job")


_PROCS = set()  # claude processes started by PhotoFlow (⏹ ends them at once)


def claude_json(prompt, cwd, timeout=900, model=None, effort=None):
    """Run Claude Code headless in `cwd` (it may Read images there); return parsed JSON from its answer."""
    env = dict(os.environ)
    for k in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):
        env.pop(k, None)
    try:
        cmd = [CLAUDE_BIN, "-p", prompt, "--output-format", "json",
               "--tools", "Read", "--allowedTools", "Read",        # only the Read tool …
               "--strict-mcp-config",                              # … no MCP servers
               "--system-prompt", AI_SYSTEM,                       # short prompt instead of Claude Code's
               "--no-session-persistence"]
        if model:
            cmd += ["--model", model]
        if effort:
            cmd += ["--effort", effort]
        pr = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        _PROCS.add(pr)
        try:
            out, err = pr.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            pr.kill()
            pr.communicate()
            raise
        finally:
            _PROCS.discard(pr)
        r = subprocess.CompletedProcess(cmd, pr.returncode, out, err)
    except FileNotFoundError:
        raise RuntimeError("Can't find the claude command (%s)" % CLAUDE_BIN)
    except subprocess.TimeoutExpired:
        raise RuntimeError("Claude took too long")
    if stopping():
        raise RuntimeError("Stopped by you")
    try:
        meta = json.loads(r.stdout)
    except ValueError:
        raise RuntimeError(("claude failed: " + (r.stderr or r.stdout).strip())[:400])
    text = meta.get("result") or ""
    if meta.get("is_error") or r.returncode:
        if "auth" in text.lower() or "login" in text.lower() or "oauth" in text.lower():
            raise RuntimeError("Claude Code isn't logged in. Run `claude` in Terminal and type /login, then try again.")
        raise RuntimeError(("claude: " + text)[:400])
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    raw = m.group(1) if m else text[text.find("{") if "{" in text else 0:]
    try:
        return json.loads(raw), meta.get("total_cost_usd")
    except ValueError:
        i, j = raw.find("{"), raw.rfind("}")
        if i >= 0 and j > i:
            return json.loads(raw[i:j + 1]), meta.get("total_cost_usd")
        raise RuntimeError("Couldn't read Claude's answer: " + text[:300])


def ai_image(p, size, dst):
    """Write an upright JPEG of photo p (long side ~`size` px) to dst."""
    path, data = image_for(p["shoot"], p["stem"], "thumb" if size <= 400 else "preview")
    if size > 400 and data is not None:  # RAW: use the cached embedded preview + its orientation
        d = os.path.join(IMPORT, p["shoot"])
        raw = next((f for f in list_images(d).get(p["stem"], []) if os.path.splitext(f)[1].lower() in RAW_EXT), None)
        emb = cache_path(os.path.join(d, raw), "emb") if raw else None
        if emb and os.path.exists(emb):
            try:
                with open(emb + ".o") as f:
                    o = int(f.read().strip() or 1)
            except (OSError, ValueError):
                o = 1
            args = ["-s", "formatOptions", "82", "-Z", str(size)] + (["-r", ROTATE[o]] if o in ROTATE else [])
            return sips(emb, dst, args)
    if data is not None:
        tmp = dst + ".src.jpg"
        with open(tmp, "wb") as f:
            f.write(data)
        path = tmp
    if not path:
        return False
    if size <= 400 and path.endswith(".jpg"):
        shutil.copy(path, dst)
        return True
    ok = sips(path, dst, ["-s", "formatOptions", "82", "-Z", str(size)])
    if path.endswith(".src.jpg"):
        try:
            os.remove(path)
        except OSError:
            pass
    return ok


def contact_sheet(items, out, cols=6, cw=260, ch=300):
    """items: [(jpg path, label)] -> one labeled grid image. Returns True on success."""
    args = ["osascript", "-l", "JavaScript", SHEET_JS, out, str(cols), str(cw), str(ch)]
    for f, label in items:
        args += [f, label]
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=120)
        return r.stdout.strip() == "ok" and os.path.exists(out)
    except Exception:
        return False


SCORE_PROMPT = """You are a photo editor helping a photographer with a long-running Xiaohongshu (小红书) series.
Project: {brief}

{source}
For each photo, judge it as a candidate for a 小红书 post in this series:
- composition, light, moment, mood, story; is it strong as-is or with a reasonable edit?
- would it work in a 3–5 photo set?
Score 1–10 (7+ = worth posting, 9+ = standout). Be strict and use the whole range.

Reply with ONLY a JSON object, no prose:
{{"photos": [{{"id": "<label>", "score": <1-10>, "subject": "<5-12 words, Chinese>",
  "tags": ["<3-6 short Chinese tags: place, light/time of day, subject type, colour, mood>"],
  "role": "<主图 | 配图 | 过渡>",
  "note": "<one sentence in Chinese: why / what edit would lift it>"}}]}}
Include every label exactly once."""

COMPOSE_PROMPT = """You are a photo editor and 小红书 content planner for a photographer's series.
Project: {brief}

The current directory has the {n} strongest unposted photos ({files}). Some info per photo
(shoot folder = date + place, picked = the photographer marked it as a keeper, earlier analysis):
{info}

Previously posted sets (don't repeat the same idea):
{posted}

Read ALL the images in one turn (parallel Read calls). Then propose {k} different post ideas. Each post is a set of 3 to 5 photos that work
together (a shared colour, light, place, story, rhythm or contrast); order them as they'd appear.
Prefer photos the photographer picked, but include an unpicked one when it's clearly strong.
Each photo can be used in at most one idea. All photos in one post must have the same orientation:
all 横图 (landscape) or all 竖图 (portrait) – a 方图 (square) fits either.

Write all text in Chinese. Reply with ONLY JSON:
{{"posts": [{{
  "photos": ["<id>", "<id>"],
  "theme": "<short theme>",
  "why": "<2–3 sentences: why these work together and the order>",
  "edits": {{"<id>": "<concrete editing ideas: crop/ratio for 小红书 3:4, exposure, colour, retouching>"}},
  "title": "<小红书 title, ≤20 chars, may use 1 emoji>",
  "caption": "<post body, 3–6 short lines, personal tone, no hard sell>",
  "tags": ["#湘南101", "..."]
}}]}}"""

AI = {"running": False, "step": "", "done": 0, "total": 0, "error": None, "project": None, "cost": 0.0}


def _suggest_work(name, k=3, mode="suggest"):
    """One AI run: analyse new photos, then (mode "suggest") build k new sets. Returns how many sets were made."""
    mine = [0.0]  # this run's own cost (several runs can be going at once)
    with PROJ_LOCK:
        pr = load_projects()
        pname, proj = get_project(pr, name)
    brief = proj["brief"] or pname
    photos, _ = project_photos(proj)
    pool = [p for p in photos if not p["rejected"] and not p["posted"] and pool_ok(proj, p)]
    if not pool:
        raise RuntimeError("No unposted photos in this project" + (" (only picked photos are used – see 🎲 filter)"
                                                                   if proj.get("pool") == "picked" else ""))
    scores = dict(proj["scores"])
    todo = [p for p in pool if p["id"] not in scores]
    todo.sort(key=lambda p: (not p["picked"], -int(p["date"] or 0)))
    todo = todo[:SCORE_MAX_RUN if mode == "analyze" else SCORE_AUTO]
    batches = [todo[i:i + SCORE_BATCH] for i in range(0, len(todo), SCORE_BATCH)]
    AI.update(total=len(batches) + (0 if mode == "analyze" else 1))
    run_dir = os.path.join(CACHE, "ai", str(int(time.time())))
    for bi, batch in enumerate(batches):
        AI["step"] = AI.get("prefix", "") + "Analysing new photos (%d/%d)…" % (bi * SCORE_BATCH + len(batch), len(todo))
        d = os.path.join(run_dir, "s%d" % bi)
        tdir = os.path.join(d, "t")
        os.makedirs(tdir, exist_ok=True)
        ids = {}
        for i, p in enumerate(batch):
            fid = "p%03d" % i
            if ai_image(p, 360, os.path.join(tdir, fid + ".jpg")):
                ids[fid] = p
        if not ids:
            continue
        if contact_sheet([(os.path.join(tdir, f + ".jpg"), f) for f in ids], os.path.join(d, "sheet.jpg")):
            shutil.rmtree(tdir, ignore_errors=True)
            source = ("sheet.jpg in the current directory is a contact sheet of %d photos; each photo's "
                      "label (%s) is printed in yellow under it. Read it once." % (len(ids), ", ".join(ids)))
        else:  # fallback: separate files
            for f in ids:
                os.replace(os.path.join(tdir, f + ".jpg"), os.path.join(d, f + ".jpg"))
            source = "The current directory has %d photo previews: %s. Labels = file names without .jpg." % (
                len(ids), ", ".join(f + ".jpg" for f in ids))
        res, cost = claude_json(with_rules(SCORE_PROMPT.format(brief=brief, source=source), proj), d,
                                model=SCORE_MODEL, effort="low")
        AI["cost"] += cost or 0
        mine[0] += cost or 0
        for r in res.get("photos", []):
            p = ids.get(str(r.get("id", "")).replace(".jpg", ""))
            if p:
                scores[p["id"]] = {"score": float(r.get("score") or 0), "subject": r.get("subject", ""),
                                   "tags": [str(t) for t in (r.get("tags") or [])][:8],
                                   "role": r.get("role", ""), "note": r.get("note", ""),
                                   "model": SCORE_MODEL, "t": time.time()}
        with PROJ_LOCK:  # save progress after every batch
            pr = load_projects()
            pr[pname]["scores"].update({p["id"]: scores[p["id"]] for p in ids.values() if p["id"] in scores})
            save_projects(pr)
        AI["done"] = bi + 1

    if mode == "analyze":
        with PROJ_LOCK:
            pr = load_projects()
            pr[pname].setdefault("runs", []).append({"time": time.time(), "mode": "analyze",
                                                     "scored": len(todo), "cost": round(mine[0], 4)})
            save_projects(pr)
        AI.update(done=AI["total"], step="Analysed %d photos" % len(todo))
        shutil.rmtree(run_dir, ignore_errors=True)
        return
    AI["step"] = AI.get("prefix", "") + "Building post ideas…"
    used = {pid for s in proj["suggestions"] if not s.get("trashed") for pid in
            (x["id"] for x in s["photos"])}
    queued = queued_ids(proj)
    cand = [p for p in pool if p["id"] in scores and p["id"] not in queued and scores[p["id"]]["score"] >= 6] or \
           [p for p in pool if p["id"] in scores and p["id"] not in queued]
    weight = {p["id"]: max(scores[p["id"]]["score"] - 4, 0.5) ** 2 * (1.4 if p["picked"] else 1)
              * (0.4 if p["id"] in used else 1) for p in cand}
    final, per_shoot = [], {}
    while cand and len(final) < FINAL_POOL:  # weighted random, max 5 per shoot
        p = _wpick(cand, [weight[c["id"]] for c in cand])
        cand.remove(p)
        if per_shoot.get(p["shoot"], 0) >= 5:
            continue
        final.append(p)
        per_shoot[p["shoot"]] = per_shoot.get(p["shoot"], 0) + 1
    if len(final) < 2:
        raise RuntimeError("Not enough scored photos yet")
    d = os.path.join(run_dir, "final")
    os.makedirs(d, exist_ok=True)
    ids, info = {}, []
    for i, p in enumerate(final):
        fid = "f%02d" % i
        if ai_image(p, FINAL_PX, os.path.join(d, fid + ".jpg")):
            ids[fid] = p
            sc = scores[p["id"]]
            info.append("- %s: %s, shoot \"%s\", %s, score %.0f, %s%s%s %s" % (
                fid, {"h": "横图 landscape", "v": "竖图 portrait", "s": "方图 square"}.get(p.get("o"), "orientation unknown"),
                p["shoot"], "picked" if p["picked"] else "not marked", sc["score"], sc.get("subject", ""),
                (" [" + "、".join(sc.get("tags") or []) + "]") if sc.get("tags") else "",
                (" role: " + sc["role"]) if sc.get("role") else "", sc.get("note", "")))
    posted = "\n".join("- " + (x.get("title") or ", ".join(x["photos"])) for x in proj["posted"][-10:]) or "(none yet)"
    res, cost = claude_json(with_rules(COMPOSE_PROMPT.format(brief=brief, n=len(ids), k=k,
                                                  files=", ".join(f + ".jpg" for f in ids),
                                                  info="\n".join(info), posted=posted), proj, True), d,
                            model=COMPOSE_MODEL)
    AI["cost"] += cost or 0
    mine[0] += cost or 0
    new = []
    for post in res.get("posts", []):
        ps = [ids[x.replace(".jpg", "")] for x in post.get("photos", []) if x.replace(".jpg", "") in ids]
        so = set_orient(ps)
        same = [q for q in ps if _compat(q.get("o"), so)]
        if len(same) >= 2:  # keep one orientation per post
            ps = same
        if len(ps) < 2:
            continue
        edits = {ids[k2.replace(".jpg", "")]["id"]: v for k2, v in (post.get("edits") or {}).items()
                 if k2.replace(".jpg", "") in ids}
        new.append({
            "id": "s%d%04d%d" % (int(time.time() * 1000), _rnd.randrange(10000), len(new)), "time": time.time(),
            "photos": [{"id": p["id"], "shoot": p["shoot"], "stem": p["stem"], "picked": p["picked"],
                        "score": scores[p["id"]]["score"], "edit": edits.get(p["id"], "")} for p in ps],
            "theme": post.get("theme", ""), "why": post.get("why", ""), "title": post.get("title", ""),
            "caption": post.get("caption", ""), "tags": post.get("tags", []), "source": "ai",
        })
    if not new:
        raise RuntimeError("Claude didn't return any usable sets")
    with PROJ_LOCK:
        pr = load_projects()
        pr[pname]["suggestions"] = new + pr[pname]["suggestions"]  # keep every earlier set
        pr[pname].setdefault("runs", []).append({"time": time.time(), "mode": "suggest",
                                                 "scored": len(todo), "cost": round(mine[0], 4)})
        save_projects(pr)
    AI["done"] = AI["total"]
    AI["step"] = "Done – %d new ideas" % len(new)
    shutil.rmtree(run_dir, ignore_errors=True)
    return len(new)


def ai_suggest(name, k=3, mode="suggest"):
    if AI["running"]:
        raise ValueError("AI is already working")
    AI.update(running=True, step="Collecting photos…", done=0, total=0, error=None, project=name, cost=0.0,
              mode=mode, set=None, job=time.time(), prefix="", stop=False)  # ⏹ = ai_stop()

    def run():
        try:
            _suggest_work(name, k, mode)
        except Exception as e:
            AI["error"] = str(e)
            AI["step"] = "Error"
        finally:
            AI["running"] = False

    threading.Thread(target=run, daemon=True).start()
    return dict(AI)


# ---- 🔋 use up the rest of the Claude Code limit: AI 重新配组 in several parallel workers until the limit is hit
BATCH_MAX = 300
# the limit is used up → stop everything
HARD_RE = re.compile(r"usage limit|limit reached|hit your limit|reached your limit|weekly limit|resets? (at )?\d|quota|"
                     r"logged in|can't find the claude", re.I)
# too many at once → wait and try again
SOFT_RE = re.compile(r"rate.?limit|\b429\b|\b529\b|overloaded|too many requests|took too long", re.I)


def _limit_hit(msg):
    return bool(HARD_RE.search(msg or ""))


def _unscored(name):
    with PROJ_LOCK:
        pr = load_projects()
        pname, proj = get_project(pr, name)
    photos, _ = project_photos(proj)
    return sum(1 for p in photos if not p["rejected"] and not p["posted"] and pool_ok(proj, p)
               and p["id"] not in proj["scores"])


def ai_batch(name, rounds=BATCH_MAX, workers=4, k=3, cap=None, week_cap=None):
    """cap / week_cap: stop before the 5-hour / weekly plan usage goes past this many percent."""
    if AI["running"]:
        raise ValueError("AI is already working")
    rounds = max(1, min(BATCH_MAX, int(rounds or BATCH_MAX)))
    workers = max(1, min(8, int(workers or 4)))
    cap = max(1, min(100, float(cap))) if cap else None
    week_cap = max(1, min(100, float(week_cap))) if week_cap else None
    u0 = None
    if cap or week_cap:
        u0 = claude_usage(0)
        if not u0.get("ok"):
            raise ValueError("读不到 Claude 的用量（%s）– 没法按百分比停。可以清空百分比，改用「最多几轮」。"
                             % (u0.get("error") or "unknown")[:80])
        if cap and u0["session"] >= cap:
            raise ValueError("5 小时额度已经用了 %d%%，已经到了你设的 %d%%" % (u0["session"], cap))
        if week_cap and u0.get("week") is not None and u0["week"] >= week_cap:
            raise ValueError("本周额度已经用了 %d%%，已经到了你设的 %d%%" % (u0["week"], week_cap))
    AI.update(running=True, step="🔋 Starting %d at once…" % workers, done=0, total=rounds, error=None, project=name,
              cost=0.0, mode="batch", set=None, job=time.time(), prefix="🔋 ×%d · " % workers, stop=False, made=0,
              rounds=0, workers=workers, usage=u0, cap=cap, week_cap=week_cap)
    st = {"started": 0, "done": 0, "made": 0, "fails": 0, "soft": 0, "why": ""}
    lock = threading.Lock()

    def prefix():
        u = AI.get("usage") or {}
        use = (" · 5h %d%%%s" % (u["session"], "/%d%%" % cap if cap else "")) if u.get("ok") else ""
        AI["prefix"] = "🔋 ×%d%s · %d rounds · %d new sets · $%.2f · " % (workers, use, st["done"], st["made"], AI["cost"])

    def over_cap():
        """Stop starting rounds when the rounds already running would take usage past the cap."""
        if not (cap or week_cap):
            return ""
        u = claude_usage(25)
        if not u.get("ok"):
            return ""  # can't read it right now – the plan's own limit still stops the run
        AI["usage"] = u
        # usage so far = finished rounds + part of the rounds still running (count those as half done)
        inflight = st["started"] - st["done"]
        units = st["done"] + 0.5 * inflight
        ahead = 0.5 * inflight + 1  # what the running rounds still need + the round about to start

        def per_round(now, start, default):
            d = now - start
            return max(default / 5, d / units) if units >= 1 and d > 0 else default
        if cap:
            if u["session"] + per_round(u["session"], u0["session"], 1.5) * ahead > cap:
                return "reached your %d%% cap of the 5-hour limit (now %d%%)" % (cap, u["session"])
        if week_cap and u.get("week") is not None:
            perw = per_round(u["week"], u0.get("week") or 0, 0.5)
            if u["week"] + perw * ahead > week_cap:
                return "reached your %d%% cap of the weekly limit (now %d%%)" % (week_cap, u["week"])
        return ""

    def worker(n):
        for _ in range(n * 4):  # start a few seconds apart
            if stopping() or st["why"]:
                return
            time.sleep(1)
        while True:
            why = over_cap()
            with lock:
                if why and not st["why"]:
                    st["why"] = why
                if stopping() or st["why"] or st["started"] >= rounds:
                    return
                st["started"] += 1
                prefix()
            try:
                made = _suggest_work(name, k, "suggest") or 0
                with lock:
                    st["done"] += 1
                    st["made"] += made
                    st["fails"] = st["soft"] = 0
                    AI.update(made=st["made"], rounds=st["done"], done=st["done"])
                    prefix()
            except Exception as e:
                msg = str(e)
                with lock:
                    st["started"] -= 1  # this round didn't happen
                    if stopping():
                        return
                    if _limit_hit(msg):
                        st["why"] = "limit reached – " + msg[:160]
                        return
                    if SOFT_RE.search(msg):
                        st["soft"] += 1
                        if st["soft"] >= 4 * workers:
                            st["why"] = "Claude keeps saying it's busy – " + msg[:160]
                            return
                        wait = min(180, 20 * st["soft"])
                        AI["prefix"] = "🔋 ×%d · waiting %ds (Claude is busy) · " % (workers, wait)
                    else:
                        st["fails"] += 1  # an odd answer – go on, give up after a few in a row
                        if st["fails"] >= 2 + workers:
                            st["why"] = "stopped after %d errors in a row – %s" % (st["fails"], msg[:160])
                            return
                        wait = 2
                for _ in range(wait):
                    if stopping() or st["why"]:
                        return
                    time.sleep(1)

    def run():
        awake = None
        try:
            if sys.platform == "darwin" and shutil.which("caffeinate"):
                awake = subprocess.Popen(["caffeinate", "-i", "-s"])  # keep the Mac awake while this runs
        except Exception:
            awake = None
        try:
            if _unscored(name):  # analyse new photos once, before the parallel rounds (so they aren't paid twice)
                AI["prefix"] = "🔋 analysing new photos first · "
                _suggest_work(name, k, "analyze")
            prefix()
            ts = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(workers)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
        except Exception as e:
            st["why"] = st["why"] or "stopped – " + str(e)[:160]
        finally:
            end = "stopped by you" if stopping() else st["why"] or "done"
            if cap or week_cap:
                u = claude_usage(0)
                if u.get("ok"):
                    AI["usage"] = u
                    end += " · now 5h %d%%%s" % (u["session"], (" · week %d%%" % u["week"]) if u.get("week") is not None else "")
            AI.update(step="🔋 %d round%s · %d new sets · $%.2f · %s" % (
                st["done"], "" if st["done"] == 1 else "s", st["made"], AI["cost"], end),
                running=False, prefix="", stop=False, made=st["made"], rounds=st["done"])
            if awake:
                awake.terminate()

    threading.Thread(target=run, daemon=True).start()
    return dict(AI)


def ai_stop():
    """⏹ Stop the running AI job now – the claude processes PhotoFlow started are ended at once."""
    if AI["running"]:
        AI["stop"] = AI.get("job")
        AI["prefix"] = "⏹ stopping… "
        AI["step"] = "⏹ stopping…"
        for pr in list(_PROCS):
            try:
                pr.terminate()
            except Exception:
                pass
    return dict(AI)



# ---------------------------------------------------------------- shuffle (0 tokens)
# Builds 3–5 photo sets locally from the cached AI analysis (score, tags, role, notes).
# 👍 keeps a set and boosts its tags, 👎 blocks that combination and lowers its shared tags.
import random as _rnd

ROLL_MIN_SCORE = 5
CAPTION_MODEL = os.environ.get("PHOTOFLOW_CAPTION_MODEL", "sonnet")


# tags derived from the one-line description, for photos analysed before tags existed (0 tokens)
TAG_WORDS = [
    ("黄昏", ["黄昏", "夕阳", "日落", "夕照", "晚霞", "余晖", "暮色"]), ("蓝调", ["蓝调", "日落后", "暮光"]),
    ("夜景", ["夜", "灯光", "烟花", "花火"]), ("晴天", ["蓝天", "晴", "白天", "正午"]),
    ("逆光", ["逆光"]), ("剪影", ["剪影"]), ("粉紫", ["粉紫", "粉色", "粉橙", "紫"]), ("金色", ["金色", "金光"]),
    ("江之岛", ["江之岛", "江ノ島", "江の島"]), ("灯塔", ["灯塔"]), ("富士山", ["富士"]), ("镰仓", ["镰仓", "鎌倉"]),
    ("江之电", ["江之电", "电车", "道口"]), ("鹄沼", ["鹄沼", "鵠沼"]), ("海浪", ["海浪", "浪花", "浪边"]),
    ("沙滩", ["沙滩", "海滩"]), ("海面", ["海面", "海平线", "倒影"]), ("街道", ["马路", "斑马线", "路口", "街", "电线杆", "小店"]),
    ("排球", ["排球"]), ("冲浪", ["冲浪"]), ("人物", ["人", "少年", "女孩", "男生", "情侣", "人群"]),
    ("背影", ["背影"]), ("自拍", ["自拍"]), ("动物", ["狗", "鸟", "猫", "海鸟"]), ("祭典", ["祭", "神轿", "活动"]),
]


GENERIC_TAGS = {"人物", "黄昏", "海面", "沙滩"}


def derived_tags(sc):
    if sc.get("tags"):
        return set(sc["tags"])
    text = sc.get("subject", "") + " " + sc.get("note", "")[:20]
    return {t for t, words in TAG_WORDS if any(w in text for w in words)}


def _num(stem):
    m = re.search(r"(\d+)$", stem)
    return int(m.group(1)) if m else None


def _near_dup(a, b):
    """Same shoot and frame numbers within 3 → probably a burst / near-duplicate."""
    if a["shoot"] != b["shoot"]:
        return False
    x, y = _num(a["stem"]), _num(b["stem"])
    return x is not None and y is not None and abs(x - y) <= 3


def _wpick(items, weights):
    tot = sum(weights)
    if not items or tot <= 0:
        return None
    return _rnd.choices(items, weights=weights, k=1)[0]


def _combo_key(ids):
    return "||".join(sorted(ids))


def queued_ids(proj):
    return {x["id"] for s in proj["suggestions"] if s.get("status") in ("queued", "ready") and not s.get("trashed")
            for x in s["photos"]}


# ---- 🔎 shuffle by keyword: only photos whose AI description / tags (or shoot folder) mention it
KW_RELATED = {  # a word also finds its close relatives
    "阴天": ["阴天", "阴云", "阴沉", "阴霾", "多云", "乌云", "灰蒙", "灰调", "雾", "雨天", "下雨", "雨中"],
    "晴天": ["晴天", "晴朗", "蓝天", "阳光", "明亮"],
    "日落": ["日落", "夕阳", "落日", "黄昏", "傍晚", "晚霞", "暮色"],
    "黄昏": ["黄昏", "傍晚", "日落", "夕阳", "暮色", "晚霞"],
    "夜景": ["夜景", "夜晚", "夜色", "灯光", "霓虹"],
    "剪影": ["剪影", "逆光"],
    "富士山": ["富士山", "初冠雪"],
    "人像": ["人像", "人物", "背影", "情侣", "女孩", "男孩", "孩子"],
    "海浪": ["海浪", "浪花", "冲浪"],
}


def kw_terms(q):
    out = []
    for w in re.split(r"[\s,，、/]+", str(q or "").strip()):
        if w:
            for t in KW_RELATED.get(w, [w]):
                if t not in out:
                    out.append(t)
    return out


def kw_match(p, sc, terms):
    text = "%s %s %s" % ((sc or {}).get("subject", ""), " ".join((sc or {}).get("tags") or []), p["shoot"])
    return any(t in text for t in terms)


def local_roll(name, n=3, where="top"):
    with PROJ_LOCK:
        pr = load_projects()
        pname, proj = get_project(pr, name)
    photos, _ = project_photos(proj)
    scores = proj["scores"]
    elig = [p for p in photos if not p["rejected"] and not p["posted"] and p["id"] in scores
            and scores[p["id"]].get("score", 0) >= ROLL_MIN_SCORE and pool_ok(proj, p)]
    q = proj.get("roll_q", "")
    terms = kw_terms(q)
    if terms:
        elig = [p for p in elig if kw_match(p, scores[p["id"]], terms)]
        if len(elig) < 2:
            raise ValueError("只有 %d 张照片的描述提到「%s」– 换个关键词，或者清空关键词" % (len(elig), q))
    if len(elig) < 2:
        raise ValueError("Pick 过、并且已经分析过的照片不够 – 切到「全部」，或者先 🔍 Analyse more photos"
                         if proj.get("pool") == "picked" else
                         "Not enough analysed photos yet – press “Analyse more photos” first")
    prefs = proj.get("prefs", {})
    disliked = set(proj.get("disliked", []))
    seen = dict(proj.get("seen", {}))
    if sum(1 for p in elig if seen.get(p["id"])) > 0.7 * len(elig):
        seen = {}  # everything has been shown – start a new cycle
    queued = queued_ids(proj)
    elig = [p for p in elig if p["id"] not in queued]
    if len(elig) < 2:
        raise ValueError("Every analysed photo is already in a queued set – analyse more photos")
    saved = {x["id"] for s in proj["suggestions"] for x in s["photos"]}

    def tags(p):
        return derived_tags(scores[p["id"]])

    def base(p):
        sc = scores[p["id"]]
        w = max(sc.get("score", 0) - 4, 0.5) ** 2
        w *= 1.4 if p["picked"] else 1
        w /= 1 + 1.5 * seen.get(p["id"], 0)
        w *= 0.5 if p["id"] in saved else 1
        pref = sum(prefs.get(t, 0) for t in tags(p)) * 0.15
        return w * math.exp(max(-1.0, min(1.2, pref)))

    lo, hi = set_range(proj)
    used, sets = set(), []
    for i in range(n):
        for _attempt in range(8):
            pool = [p for p in elig if p["id"] not in used]
            hero = _wpick(pool, [base(p) * (1.3 if scores[p["id"]].get("role") == "主图" else 1) for p in pool])
            if not hero:
                break
            mode = "contrast" if _rnd.random() < 0.25 else "match"
            sizes = list(range(lo, hi + 1))
            size = _rnd.choices(sizes, weights=[1 / (1 + 0.4 * i) for i in range(len(sizes))])[0]
            members = [hero]
            so = hero.get("o") if hero.get("o") in ("h", "v") else ""
            for _ in range(size - 1):
                ref = tags(hero)
                cands = [c for c in pool if c not in members and not any(_near_dup(c, m) for m in members)
                         and _compat(c.get("o"), so)]
                ws = []
                for c in cands:
                    shared = sum(0.4 if t in GENERIC_TAGS else 1 for t in tags(c) & ref)
                    other_day = c["date"] != hero["date"]
                    if mode == "match":
                        sim = 0.4 + 1.6 * shared + (0.5 if other_day else 0)
                    else:  # contrast: something in common (place…), but a different day/light
                        sim = (2.5 if 0.4 <= shared <= 2 else 0.4) * (1.5 if other_day else 0.6)
                    ws.append(sim * base(c))
                c = _wpick(cands, ws)
                if c:
                    members.append(c)
                    if not so and c.get("o") in ("h", "v"):
                        so = c["o"]
            if len(members) >= 2 and _combo_key(m["id"] for m in members) not in disliked:
                break
        else:
            continue
        if not hero or len(members) < 2:  # nothing left to draw from
            break
        used.update(m["id"] for m in members)
        common = set.intersection(*[tags(m) for m in members])
        rank = lambda t: (t in GENERIC_TAGS, -prefs.get(t, 0))
        theme_tags = sorted(common, key=rank)[:3]
        if not theme_tags or all(t in GENERIC_TAGS for t in theme_tags):  # add what makes the hero distinctive
            theme_tags = (theme_tags + [t for t in sorted(tags(hero), key=rank) if t not in theme_tags])[:3]
        if mode == "match":
            why = ("共同点：" + "、".join(sorted(common))) if common else "风格相近的一组"
        else:
            why = "对比组：" + ("同在「%s」，" % "、".join(sorted(common)) if common else "") + "不同的光线与时刻"
        why += "。主图：%s（%.0f 分）" % (scores[hero["id"]].get("subject", hero["stem"]), scores[hero["id"]].get("score", 0))
        sets.append({
            "id": "r%d%d" % (int(time.time() * 1000), i), "time": time.time(), "local": True, "mode": mode, "q": q,
            "theme": " · ".join(theme_tags), "why": why, "title": "", "caption": "", "tags": [],
            "photos": [{"id": m["id"], "shoot": m["shoot"], "stem": m["stem"], "picked": m["picked"],
                        "score": scores[m["id"]].get("score", 0), "edit": scores[m["id"]].get("note", ""),
                        "subject": scores[m["id"]].get("subject", ""), "tags": sorted(tags(m)),
                        "role": scores[m["id"]].get("role", ""), "o": m.get("o", "")} for m in members],
        })
    with PROJ_LOCK:
        pr = load_projects()
        proj = pr[pname]
        for s in sets:
            for x in s["photos"]:
                seen[x["id"]] = seen.get(x["id"], 0) + 1
        proj["seen"] = seen
        batch = proj.get("roll_n", 0) + 1
        proj["roll_n"] = batch
        for s_ in sets:
            s_["batch"], s_["bt"], s_["via"] = batch, time.time(), where
        if where == "bottom":
            proj["roll"] = (proj.get("roll", []) + sets)[-600:]
        else:
            proj["roll"] = (sets + proj.get("roll", []))[:600]
        proj["rolls_since_keep"] = proj.get("rolls_since_keep", 0) + 1
        save_projects(pr)
    return {"sets": sets, "batch": proj["roll_n"], "since_keep": proj["rolls_since_keep"], "eligible": len(elig)}


def roll_feedback(proj, set_id, like):
    s = next((x for x in proj.get("roll", []) if x["id"] == set_id), None)
    if not s:
        return
    proj["roll"] = [x for x in proj["roll"] if x["id"] != set_id]
    prefs = proj.setdefault("prefs", {})
    all_tags = [set(p.get("tags") or []) for p in s["photos"]]
    if like:
        for t in set().union(*all_tags):
            prefs[t] = min(10, prefs.get(t, 0) + 1)
        proj["suggestions"].insert(0, dict(s, kept=time.time(), status="queued", source="roll"))
        proj["rolls_since_keep"] = 0
    else:
        for t in set.intersection(*all_tags) if all_tags else []:
            prefs[t] = max(-5, prefs.get(t, 0) - 0.5)
        proj.setdefault("disliked", []).append(_combo_key(p["id"] for p in s["photos"]))
        proj["disliked"] = proj["disliked"][-500:]


CAPTION_PROMPT = """You are a 小红书 content planner and photo editor for a photographer's series.
Project: {brief}

The photographer picked this set of {n} photos for one post: {files} (in that order).
What we know about each (from an earlier analysis):
{info}

Read ALL the images in one turn (parallel Read calls). Write in Chinese. Reply with ONLY JSON:
{{"order": ["<id>", ...],
  "theme": "<short theme>",
  "why": "<1–2 sentences: why these work together and the order>",
  "edits": {{"<id>": "<concrete editing ideas: crop/ratio for 小红书 3:4, exposure, colour, local adjustments>"}},
  "title": "<小红书 title, ≤20 chars, may use 1 emoji>",
  "caption": "<post body, 3–6 short lines, personal tone, no hard sell>",
  "tags": ["#湘南101", "..."]}}"""


def ai_caption(name, set_id, post_no=""):
    if AI["running"]:
        raise ValueError("AI is already working")
    AI.update(running=True, step="Writing the caption…", done=0, total=1, error=None, project=name, cost=0.0,
              mode="caption", set=set_id, job=time.time())

    def run():
        run_dir = os.path.join(CACHE, "ai", "c%d" % int(time.time()))
        try:
            with PROJ_LOCK:
                pr = load_projects()
                pname, proj = get_project(pr, name)
            s = next((x for x in proj["suggestions"] if x["id"] == set_id), None)
            if not s:
                raise RuntimeError("Set not found")
            post_no_line = ("\n\nThis post's number in the series: %s." % post_no) if post_no else \
                "\n\nThe post number is not known yet: write it as 「第N篇」/「N/101」 so the photographer can fill it in."
            os.makedirs(run_dir, exist_ok=True)
            ids, info = {}, []
            for i, p in enumerate(s["photos"]):
                fid = "f%d" % (i + 1)
                if ai_image(p, FINAL_PX, os.path.join(run_dir, fid + ".jpg")):
                    ids[fid] = p
                    info.append("- %s: %s, %s [%s] %s" % (fid, p["shoot"], p.get("subject", ""),
                                                          "、".join(p.get("tags") or []), p.get("edit", "")))
            res, cost = claude_json(with_rules(CAPTION_PROMPT.format(brief=proj["brief"] or pname, n=len(ids),
                                                          files=", ".join(f + ".jpg" for f in ids),
                                                          info="\n".join(info)) + post_no_line, proj, True), run_dir,
                                    model=CAPTION_MODEL)
            AI["cost"] += cost or 0
            order = [ids[x.replace(".jpg", "")] for x in res.get("order", []) if x.replace(".jpg", "") in ids]
            if sorted(p["id"] for p in order) != sorted(p["id"] for p in ids.values()):
                order = list(ids.values())
            fid_of = {p["id"]: f for f, p in ids.items()}
            edits = res.get("edits") or {}
            with PROJ_LOCK:
                pr = load_projects()
                for x in pr[pname]["suggestions"]:
                    if x["id"] == set_id:
                        x["photos"] = [dict(p, edit=edits.get(fid_of[p["id"]]) or p.get("edit", "")) for p in order]
                        x.update(theme=res.get("theme") or x.get("theme", ""), why=res.get("why") or x.get("why", ""),
                                 title=res.get("title", ""), caption=res.get("caption", ""), tags=res.get("tags", []),
                                 local=False, captioned=time.time())
                        if post_no:
                            set_post_no(x, post_no, pname)
                        x["title"], x["caption"] = (keep_no(x[k], x.get("post_no"), pname) for k in ("title", "caption"))
                pr[pname].setdefault("runs", []).append({"time": time.time(), "mode": "caption", "scored": 0,
                                                         "cost": round(AI["cost"], 4)})
                save_projects(pr)
            AI.update(done=1, step="Caption ready")
        except Exception as e:
            AI["error"] = str(e)
            AI["step"] = "Error"
        finally:
            AI["running"] = False
            shutil.rmtree(run_dir, ignore_errors=True)

    threading.Thread(target=run, daemon=True).start()
    return dict(AI)




# ---------------------------------------------------------------- edit a set: remove / add / auto-fill (0 tokens)
def _find_set(proj, set_id):
    for lst in (proj.get("roll", []), proj["suggestions"]):
        for x in lst:
            if x["id"] == set_id:
                return x
    return None


def _photo_entry(p, sc, auto=False):
    return {"id": p["id"], "shoot": p["shoot"], "stem": p["stem"], "picked": p["picked"],
            "score": sc.get("score", 0), "edit": sc.get("note", ""), "subject": sc.get("subject", ""),
            "tags": sorted(derived_tags(sc)), "role": sc.get("role", ""), "auto": auto, "o": p.get("o", "")}


def _candidates(proj, s, limit=None, orient=True):
    """Analysed, unposted, unrejected photos not in this set or another queued set, ranked by fit with the set.
    orient: only photos with the set's orientation (横图 / 竖图)."""
    photos, _ = project_photos(proj)
    so = set_orient([x for x in s["photos"] if not x.get("auto")] or s["photos"]) if orient else ""
    author = s.get("source") == "author"
    words = _idea_words(s.get("intent", "")) if author else set()
    scores = proj["scores"]
    inset = {x["id"] for x in s["photos"]}
    queued = queued_ids(proj) - inset
    anchors = [x for x in s["photos"] if not x.get("auto")] or s["photos"]
    atags = [derived_tags(scores.get(x["id"], {})) for x in anchors]
    union = set().union(*atags) if atags else set()
    common = set.intersection(*atags) if atags else set()
    prefs = proj.get("prefs", {})
    out = []
    for p in photos:
        if p["id"] in inset or p["id"] in queued or p["rejected"] or p["posted"] or (p["id"] not in scores and not author):
            continue
        if not pool_ok(proj, p) or not _compat(p.get("o"), so):
            continue
        if any(_near_dup(p, x) for x in s["photos"]):
            continue
        sc = scores.get(p["id"], {})
        t = derived_tags(sc)
        fit = sum(0.4 if g in GENERIC_TAGS else 1 for g in t & union) + \
            sum(0.6 if g in GENERIC_TAGS else 1.5 for g in t & common)
        if words and any(w in sc.get("subject", "") + " ".join(t) + p["shoot"] for w in words):
            fit += 3
        if s.get("q") and kw_match(p, sc, kw_terms(s["q"])):
            fit += 3
        if author and any(p["shoot"] == x["shoot"] for x in anchors):
            fit += 1  # same shoot as the photo the post starts from
        quality = max(sc.get("score", 0) - 4, 0.5) if sc else 1.5
        pref = math.exp(max(-1.0, min(1.2, 0.15 * sum(prefs.get(g, 0) for g in t))))
        out.append((p, sc, (0.5 + fit) * quality * pref * (1.3 if p["picked"] else 1)))
    out.sort(key=lambda r: -r[2])
    return out[:limit] if limit else out


def _retheme(s, scores):
    anchors = [x for x in s["photos"] if not x.get("auto")] or s["photos"]
    common = set.intersection(*[derived_tags(scores.get(x["id"], {})) for x in anchors]) if anchors else set()
    rank = lambda t: (t in GENERIC_TAGS, t)
    tt = sorted(common, key=rank)[:3]
    if tt:
        s["theme"] = " · ".join(tt)
    s["edited"] = time.time()


def set_edit(name, set_id, op, photo=None, n=None):
    with PROJ_LOCK:
        pr = load_projects()
        pname, proj = get_project(pr, name)
        s = _find_set(proj, set_id)
        if not s:
            raise KeyError("This set is gone – shuffle again")
        scores = proj["scores"]
        if op == "remove":
            s["photos"] = [x for x in s["photos"] if x["id"] != photo]
        elif op == "order":  # photo = list of ids in the new order
            want = [str(x) for x in (photo or [])]
            byid = {x["id"]: x for x in s["photos"]}
            if sorted(want) != sorted(byid):
                raise ValueError("Order doesn't match the set – refresh the page")
            s["photos"] = [byid[i] for i in want]
        elif op == "keep":  # mark a photo as one you want (an anchor for 补全)
            for x in s["photos"]:
                if x["id"] == photo:
                    x["auto"] = False
        elif op == "add":
            if photo not in {x["id"] for x in s["photos"]}:
                p = next((c for c, _, _ in _candidates(proj, s, orient=False) if c["id"] == photo), None)
                if not p:
                    raise KeyError("That photo can't be added (posted, rejected or queued elsewhere?)")
                s["photos"].append(_photo_entry(p, scores[photo]))
        elif op == "fill":  # keep your photos, (re)draw the rest
            lo, hi = set_range(proj)
            target = max(len([x for x in s["photos"] if not x.get("auto")]) + 1, min(9, int(n or hi)))
            s["photos"] = [x for x in s["photos"] if not x.get("auto")]
            cands = _candidates(proj, s)
            while len(s["photos"]) < target and cands:
                pick = _wpick(cands, [w for _, _, w in cands])
                cands.remove(pick)
                p, sc, _ = pick
                if any(_near_dup(p, x) for x in s["photos"]):
                    continue
                s["photos"].append(_photo_entry(p, sc, auto=True))
        else:
            raise ValueError("unknown op")
        _retheme(s, scores)
        save_projects(pr)
        return with_orient([s])[0]


def set_candidates(name, set_id, limit=60):
    with PROJ_LOCK:
        pr = load_projects()
        pname, proj = get_project(pr, name)
    s = _find_set(proj, set_id)
    if not s:
        raise KeyError("This set is gone – shuffle again")
    so = set_orient([x for x in s["photos"] if not x.get("auto")] or s["photos"])
    pool = _candidates(proj, s, orient=False)
    fit = [r for r in pool if _compat(r[0].get("o"), so)][:limit]
    other = [r for r in pool if not _compat(r[0].get("o"), so)][:limit]
    return {"photos": [_photo_entry(p, sc) for p, sc, _ in fit + other], "set_o": so}




# ---------------------------------------------------------------- 🧠 AI 补全: fill a set following your own idea
FILL_MODEL = os.environ.get("PHOTOFLOW_FILL_MODEL", "sonnet")
FILL_PROMPT = """You are a photo editor helping a photographer finish a 小红书 post for their series.
Project: {brief}

The photographer has started a set and wants it completed to {target} photos.
Their idea for this post (follow it closely): {idea}

sheet.jpg is a contact sheet. Photos labelled K1, K2… are the ones the photographer already chose – they stay.
Photos labelled c01, c02… are candidates from their library. Notes per photo:
{info}

Read sheet.jpg (one Read). Choose {need} candidate(s) that best realise the idea together with the K photos,
then give the final order of the whole set as it should appear in the post (it can reorder K photos too).
Write text in Chinese. Reply with ONLY JSON:
{{"add": ["c..", ...], "order": ["K1", "c..", ...], "theme": "<short theme>", "why": "<1–2 sentences: how the set tells the idea, why this order – refer to photos as 第1张, 第2张… by their position in your final order, never by label>"}}"""


def _idea_words(idea):
    """2–4 character chunks of the idea, to pull matching photos into the candidate list."""
    words = set()
    for run in re.findall(r"[一-鿿぀-ヿA-Za-z0-9]+", idea or ""):
        for n in (2, 3, 4):
            for i in range(0, max(0, len(run) - n + 1)):
                words.add(run[i:i + n])
    return words


def ai_fill(name, set_id, idea="", target=None):
    if AI["running"]:
        raise ValueError("AI is already working")
    AI.update(running=True, step="AI 补全 – choosing photos…", done=0, total=1, error=None, project=name, cost=0.0,
              mode="fill", set=set_id, job=time.time())

    def run():
        run_dir = os.path.join(CACHE, "ai", "fill%d" % int(time.time()))
        try:
            with PROJ_LOCK:
                pr = load_projects()
                pname, proj = get_project(pr, name)
            s = _find_set(proj, set_id)
            if not s:
                raise RuntimeError("Set not found")
            lo, hi = set_range(proj)
            keep = [x for x in s["photos"] if not x.get("auto")] or s["photos"]
            tgt = max(len(keep) + 1, min(9, int(target or hi)))
            need = tgt - len(keep)
            work = dict(s, photos=keep)
            ranked = _candidates(proj, work)
            words = _idea_words(idea)
            if words:  # photos whose description matches the idea come first, then the best fits
                hit = [r for r in ranked if any(w in (r[1].get("subject", "") + " ".join(derived_tags(r[1])) + r[0]["shoot"]) for w in words)]
                pool = hit[:14] + [r for r in ranked if r not in hit[:14]]
            else:
                pool = ranked
            cands = pool[:30 - len(keep)]
            if not cands:
                raise RuntimeError("No candidate photos left")
            os.makedirs(os.path.join(run_dir, "t"), exist_ok=True)
            items, labels, info = [], {}, []
            for i, x in enumerate(keep):
                lab = "K%d" % (i + 1)
                f = os.path.join(run_dir, "t", lab + ".jpg")
                if ai_image(x, 360, f):
                    items.append((f, lab))
                    labels[lab] = ("keep", x)
                    sc = proj["scores"].get(x["id"], {})
                    info.append("- %s (chosen): %s [%s]" % (lab, sc.get("subject", ""), "、".join(sorted(derived_tags(sc)))))
            for i, (p, sc, _) in enumerate(cands):
                lab = "c%02d" % (i + 1)
                f = os.path.join(run_dir, "t", lab + ".jpg")
                if ai_image(p, 360, f):
                    items.append((f, lab))
                    labels[lab] = ("cand", p, sc)
                    info.append("- %s: %s, %s [%s] %.0f分" % (lab, p["shoot"], sc.get("subject", ""),
                                                             "、".join(sorted(derived_tags(sc))), sc.get("score", 0)))
            if not contact_sheet(items, os.path.join(run_dir, "sheet.jpg")):
                raise RuntimeError("Couldn't build the contact sheet")
            prompt = FILL_PROMPT.format(brief=proj["brief"] or pname, target=tgt, need=need,
                                        idea=(idea or "（没有特别说明：让整组更完整、更有故事感）"), info="\n".join(info))
            res, cost = claude_json(with_rules(prompt, proj, True), run_dir, model=FILL_MODEL, effort="low")
            AI["cost"] += cost or 0
            add = [a for a in res.get("add", []) if a in labels and labels[a][0] == "cand"][:need]
            if not add:
                raise RuntimeError("AI didn't pick any photos")
            chosen = {lab: (_photo_entry(labels[lab][1], labels[lab][2], auto=True) if labels[lab][0] == "cand"
                            else labels[lab][1]) for lab in [k for k, v in labels.items() if v[0] == "keep"] + add}
            order = [lab for lab in res.get("order", []) if lab in chosen]
            order += [lab for lab in chosen if lab not in order]
            with PROJ_LOCK:
                pr = load_projects()
                proj = pr[pname]
                s = _find_set(proj, set_id)
                if not s:
                    raise RuntimeError("Set was removed meanwhile")
                s["photos"] = [chosen[lab] for lab in order]
                s["theme"] = res.get("theme") or s.get("theme", "")
                s["why"] = res.get("why") or s.get("why", "")
                s["ai_filled"], s["fill_idea"] = time.time(), idea
                proj.setdefault("runs", []).append({"time": time.time(), "mode": "fill", "scored": 0,
                                                    "cost": round(AI["cost"], 4)})
                save_projects(pr)
            AI.update(done=1, step="AI 补全 done – %d photo%s added" % (len(add), "s" if len(add) > 1 else ""))
        except Exception as e:
            AI["error"] = str(e)
            AI["step"] = "Error"
        finally:
            AI["running"] = False
            shutil.rmtree(run_dir, ignore_errors=True)

    threading.Thread(target=run, daemon=True).start()
    return dict(AI)




# ---------------------------------------------------------------- 成图: edit status, platform versions, export
# A photo's "master" is its newest export in 03_Export (made from the .pxd in 02_Working/PImages).
# Each platform gets a version: a file you made yourself (found by aspect ratio or chosen by you),
# or a crop of the master that PhotoFlow renders (full resolution, JPEG 97, 4:4:4, ICC kept).
PLATFORMS = [
    {"id": "xhs", "name": "小红书", "ratio": [3, 4], "label": "3:4"},
    {"id": "ig", "name": "Instagram", "ratio": [4, 5], "label": "4:5"},
    {"id": "x", "name": "X", "ratio": None, "label": "原比例"},
]
PLAT = {p["id"]: p for p in PLATFORMS}
MASTER_DIRS = [os.path.join(ROOT, "03_Export")]
DISTRIBUTE = os.path.join(ROOT, "05_Distribute")
OUT_EXT = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".heic", ".heif"}
MAGICK = next((p for p in ["/opt/homebrew/bin/magick", "/usr/local/bin/magick", shutil.which("magick") or ""]
               if p and os.path.exists(p)), None)
_SIZE = {}


def img_size(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    ck = (path, st.st_mtime, st.st_size)
    if ck not in _SIZE:
        try:
            r = subprocess.run(["sips", "-g", "pixelWidth", "-g", "pixelHeight", path],
                               capture_output=True, text=True, timeout=30)
            w = int(re.search(r"pixelWidth: (\d+)", r.stdout).group(1))
            h = int(re.search(r"pixelHeight: (\d+)", r.stdout).group(1))
            _SIZE[ck] = (w, h)
        except Exception:
            _SIZE[ck] = None
    return _SIZE[ck]


def edit_index():
    """key -> {"pxd": [(mtime, path)], "out": [(mtime, path)]} for edited (.pxd) and exported files."""
    idx = {}
    for d in subdirs(EDITED):
        full = os.path.join(EDITED, d)
        for n in os.listdir(full):
            if n.startswith(".") or not n.lower().endswith(".pxd"):
                continue
            k = key_of(n)
            if k:
                p = os.path.join(full, n)
                idx.setdefault(k, {"pxd": [], "out": []})["pxd"].append((os.path.getmtime(p), p))
    for root in MASTER_DIRS:
        for dp, dns, fns in os.walk(root):
            dns[:] = [x for x in dns if not x.startswith(".")]
            for n in fns:
                if n.startswith(".") or os.path.splitext(n)[1].lower() not in OUT_EXT:
                    continue
                k = key_of(n)
                if k:
                    p = os.path.join(dp, n)
                    idx.setdefault(k, {"pxd": [], "out": []})["out"].append((os.path.getmtime(p), p))
    return idx


def photo_edit_state(stem, idx):
    """('raw' | 'editing' | 'done', master path, all exported paths)"""
    e = idx.get(key_of(stem)) or {"pxd": [], "out": []}
    outs = sorted(e["out"], reverse=True)
    pxd_t = max((t for t, _ in e["pxd"]), default=None)
    if outs and (pxd_t is None or outs[0][0] >= pxd_t - 5):
        state = "done"
    elif e["pxd"] or outs:
        state = "editing"
    else:
        state = "raw"
    # master: newest export whose ratio isn't obviously a platform crop, else the newest
    master = outs[0][1] if outs else None
    return state, master, [p for _, p in outs]


def _ratio_ok(size, r, tol=0.015):
    if not size or not r:
        return False
    return abs(size[0] / size[1] - r[0] / r[1]) <= tol * (r[0] / r[1])


def default_crop(size, r):
    """Largest centred crop of ratio r, as [x, y, w, h] in 0–1 of the master."""
    if not size or not r:
        return [0, 0, 1, 1]
    W, H = size
    want = r[0] / r[1]
    if W / H > want:  # too wide → trim the sides
        w = H * want / W
        return [round((1 - w) / 2, 4), 0, round(w, 4), 1]
    h = W / want / H
    return [0, round((1 - h) / 2, 4), 1, round(h, 4)]


def set_versions(proj, s, idx=None):
    """Rows for the 成图 table: per photo, its edit state, master and the version for each platform."""
    idx = idx or edit_index()
    over = s.get("versions", {})
    rows = []
    for p in s["photos"]:
        state, master, outs = photo_edit_state(p["stem"], idx)
        msize = img_size(master) if master else None
        cells = {}
        for pl in PLATFORMS:
            o = over.get(p["id"], {}).get(pl["id"])
            if o and o.get("mode") == "file" and o.get("file") and os.path.exists(o["file"]):
                cells[pl["id"]] = {"mode": "file", "file": o["file"], "size": img_size(o["file"]), "chosen": True}
                continue
            if pl["ratio"] is None:  # X: the master as it is
                cells[pl["id"]] = {"mode": "file", "file": master, "size": msize} if master else {"mode": "missing"}
                continue
            found = next((f for f in outs if f != master and _ratio_ok(img_size(f), pl["ratio"])), None) or \
                (master if _ratio_ok(msize, pl["ratio"]) else None)
            if found and not (o and o.get("mode") == "crop"):
                cells[pl["id"]] = {"mode": "file", "file": found, "size": img_size(found), "detected": True}
            elif master:
                crop = (o or {}).get("crop") or default_crop(msize, pl["ratio"])
                cells[pl["id"]] = {"mode": "crop", "file": master, "size": msize, "crop": crop,
                                   "adjusted": bool(o and o.get("crop"))}
            else:
                cells[pl["id"]] = {"mode": "missing"}
        rows.append({"id": p["id"], "stem": p["stem"], "shoot": p["shoot"], "state": state, "master": master,
                     "msize": msize, "cells": cells})
    return rows


def rel(path):
    return os.path.relpath(path, ROOT) if path else None


def versions_payload(name, set_id):
    with PROJ_LOCK:
        pr = load_projects()
        pname, proj = get_project(pr, name)
    s = _find_set(proj, set_id)
    if not s:
        raise KeyError("Set not found")
    rows = set_versions(proj, s)
    for r in rows:
        r["master"] = rel(r["master"])
        for c in r["cells"].values():
            if c.get("file"):
                c["file"] = rel(c["file"])
    return {"rows": rows, "platforms": PLATFORMS, "set": s, "magick": bool(MAGICK)}


def set_version(name, set_id, photo, platform, mode, crop=None, file=None):
    if platform not in PLAT:
        raise ValueError("unknown platform")
    with PROJ_LOCK:
        pr = load_projects()
        pname, proj = get_project(pr, name)
        s = _find_set(proj, set_id)
        if not s:
            raise KeyError("Set not found")
        v = s.setdefault("versions", {}).setdefault(photo, {})
        if mode == "auto":
            v.pop(platform, None)
        elif mode == "crop":
            c = [min(1.0, max(0.0, float(x))) for x in (crop or [])][:4]
            if len(c) != 4 or c[2] <= 0 or c[3] <= 0:
                raise ValueError("bad crop")
            r = PLAT[platform]["ratio"]
            ph = next((x for x in s["photos"] if x["id"] == photo), None)
            master = photo_edit_state(ph["stem"], edit_index())[1] if ph else None
            size = img_size(master) if master else None
            if r and size:  # keep the platform's exact ratio and stay inside the picture
                W, H = size
                want = r[0] / r[1]
                c[2] = min(c[2], 1.0)
                c[3] = c[2] * W / want / H
                if c[3] > 1:
                    c[3] = 1.0
                    c[2] = H * want / W
                c[0] = min(max(c[0], 0), 1 - c[2])
                c[1] = min(max(c[1], 0), 1 - c[3])
            v[platform] = {"mode": "crop", "crop": [round(x, 5) for x in c]}
        elif mode == "file":
            if not file or not os.path.isfile(file):
                raise ValueError("file not found")
            v[platform] = {"mode": "file", "file": file}
        else:
            raise ValueError("unknown mode")
        save_projects(pr)
    return versions_payload(name, set_id)


def choose_file(default_dir):
    """macOS file picker (runs on this Mac). Returns a POSIX path or None."""
    script = ('on run argv\nset f to choose file with prompt "选择这个平台要用的成图（你自己裁好的版本）" '
              'default location (POSIX file (item 1 of argv))\nreturn POSIX path of f\nend run')
    try:
        r = subprocess.run(["osascript", "-e", script, default_dir], capture_output=True, text=True, timeout=600)
        return r.stdout.strip() or None
    except Exception:
        return None


def render_version(src, out, crop=None, size=None):
    """Full-resolution JPEG 97, 4:4:4, ICC profile kept."""
    tmp = out + ".part.jpg"
    if MAGICK:
        cmd = [MAGICK, src, "-auto-orient"]
        if crop and size:
            W, H = size
            x, y, w, h = crop
            cmd += ["-crop", "%dx%d+%d+%d" % (round(w * W), round(h * H), round(x * W), round(y * H)), "+repage"]
        cmd += ["-quality", "97", "-sampling-factor", "4:4:4", tmp]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            raise RuntimeError("ImageMagick: " + r.stderr[-300:])
    else:  # fallback: sips (lower quality: 4:2:0)
        args = ["-s", "format", "jpeg", "-s", "formatOptions", "97"]
        if crop and size:
            W, H = size
            x, y, w, h = crop
            args += ["-c", str(round(h * H)), str(round(w * W)), "--cropOffset", str(round(y * H)), str(round(x * W))]
        if not sips(src, tmp, args):
            raise RuntimeError("sips failed")
    os.replace(tmp, out)


def _jpeg_upright(path):
    try:
        with open(path, "rb") as f:
            b = f.read(256 * 1024)
        if b[:2] != b"\xff\xd8":
            return False
        i = b.find(b"Exif\0\0")
        return not (0 < i < 65536) or _tiff_orient(b, i + 6)[0] in (0, 1)
    except Exception:
        return False


def export_version(src, out, crop=None, size=None):
    """A JPEG that needs no crop is copied exactly as it is (no second compression); anything else is rendered."""
    if not crop and os.path.splitext(src)[1].lower() in (".jpg", ".jpeg") and _jpeg_upright(src):
        tmp = out + ".part.jpg"
        shutil.copyfile(src, tmp)
        os.replace(tmp, out)
        return "copy"
    render_version(src, out, crop, size)
    return "render"


def _post_prefix(pname, post_no):
    m = re.match(r"^(.*?)(\d+)$", pname)
    if post_no:
        return "%s%s-%s" % (m.group(1), post_no, m.group(2)) if m else "%s-%s" % (pname, post_no)
    return pname


def export_set(name, set_id, platforms, post_no=""):
    with PROJ_LOCK:
        pr = load_projects()
        pname, proj = get_project(pr, name)
    s = _find_set(proj, set_id)
    if not s:
        raise KeyError("Set not found")
    platforms = [p for p in platforms if p in PLAT] or ["xhs", "ig"]
    rows = set_versions(proj, s)
    prefix = _post_prefix(pname, str(post_no).strip())
    s = dict(s, title=fill_no(s.get("title"), post_no, pname), caption=fill_no(s.get("caption"), post_no, pname))
    title = (s.get("title") or s.get("theme") or "").replace("/", "-").strip()[:40]
    folder = os.path.join(DISTRIBUTE, ("%s %s" % (prefix, title)).strip() if post_no else
                          ("%s %s %s" % (time.strftime("%Y%m%d"), prefix, title)).strip())
    done, missing, copied = [], [], 0
    renders = {k: v for k, v in (s.get("renders") or {}).items() if v and os.path.exists(v)}
    for pl in platforms:
        d = os.path.join(folder, PLAT[pl]["name"])
        os.makedirs(d, exist_ok=True)
        if pl == "xhs":
            for kind, fn in (("cover_3x4", "cover_3x4"),):  # the 9:16 is only the design frame – not exported
                if kind in renders:
                    out = os.path.join(d, "%s_%s.jpg" % (prefix, fn))
                    png_to_jpeg(renders[kind], out)
                    done.append(out)
        tag = PLAT[pl]["label"].replace(":", "x") if PLAT[pl]["ratio"] else "orig"
        for i, r in enumerate(rows, 1):
            c = r["cells"][pl]
            if c["mode"] == "missing":
                missing.append("%s %s" % (PLAT[pl]["name"], r["stem"]))
                continue
            out = os.path.join(d, "%s_%02d_%s.jpg" % (prefix, i, tag))
            how = export_version(c["file"], out, c.get("crop") if c["mode"] == "crop" else None, c.get("size"))
            copied += how == "copy"
            done.append(out)
        if pl == "xhs" and "info_3x4" in renders:
            out = os.path.join(d, "%s_info_card_3x4.jpg" % prefix)
            png_to_jpeg(renders["info_3x4"], out, 98)
            done.append(out)
        if pl == "xhs" and (s.get("caption") or s.get("title")):
            with open(os.path.join(d, "%s_caption.txt" % prefix), "w", encoding="utf-8") as f:
                f.write("%s\n\n%s\n\n%s\n" % (s.get("title", ""), s.get("caption", ""), " ".join(s.get("tags") or [])))
    with PROJ_LOCK:
        pr = load_projects()
        x = _find_set(pr[pname], set_id)
        if x:
            x.setdefault("exports", []).append({"time": time.time(), "folder": folder, "platforms": platforms,
                                                "post_no": str(post_no)})
            if post_no:
                set_post_no(x, post_no, pname)
            save_projects(pr)
    if sys.platform == "darwin" and done:
        subprocess.Popen(["open", folder])
    return {"folder": rel(folder), "files": len(done), "missing": missing, "copied": copied}


def file_thumb(relpath, px=700):
    """Small JPEG of a file inside the PhotoWorkflow folder (for the 成图 table)."""
    p = os.path.realpath(os.path.join(ROOT, relpath))
    if not p.startswith(os.path.realpath(ROOT) + os.sep) or not os.path.isfile(p):
        raise KeyError("not found")
    cp = cache_path(p, "fthumb%d" % px)
    if os.path.exists(cp) or sips(p, cp, ["-s", "format", "jpeg", "-s", "formatOptions", "82", "-Z", str(px)]):
        with open(cp, "rb") as f:
            return f.read()
    raise KeyError("can't make a thumbnail")




# ---------------------------------------------------------------- covers & info cards (per-project templates)
# The template is a design spec (JSON) – the browser draws it on a canvas at full resolution (same code for
# preview and final), uploads a PNG, and PhotoFlow turns it into JPEG 97 / 4:4:4 / sRGB ICC on export.
SERIF = '"Noto Serif CJK SC", "Source Han Serif SC", "Songti SC", "Hiragino Mincho ProN", serif'
TEMPLATE_SHONAN = {
    "base_width": 1242,
    "font_family": SERIF,
    "cover": {
        "enabled": True,
        "frame": [9, 16],                       # cover is first made 9:16 (full height)
        "xhs": {"ratio": [3, 4], "top": 0.075},  # 小红书 3:4 = cut from the 9:16, starting 7.5% from the top
        "color": "#ffffff",
        "shadow": {"color": "rgba(10,30,60,0.59)", "blur": 8, "dy": 3},
        "layers": [
            {"text": "湘南 {no}/101", "weight": 700, "size": 150, "y": 250},
            {"text": "{subtitle}", "weight": 300, "size": 64, "y": 450},
        ],
    },
    "info": {
        "enabled": True,
        "ratio": [3, 4],
        "background": {"blur": 60, "blur_ref_width": 1932, "brightness": 0.45, "overlay": "rgba(14,18,40,0.47)"},
        "scale": 0.83, "left": 110, "top": 150,
        "color": "#ffffff", "dim": "rgba(255,255,255,0.745)", "accent": "rgb(244,170,120)",
        "header": {"text": "湘南 {no}/101", "weight": 300, "size": 40},
        "title": {"text": "{card_title}", "weight": 700, "size": 76, "gap": 75},
        "divider_gap": 150, "body_gap": 60,
        "label": {"weight": 700, "size": 46}, "body": {"weight": 400, "size": 40, "line": 1.55}, "section_gap": 52,
        "sections": ["机位", "时间", "交通", "器材"],
        "footer": {"lines": ["住在湘南，用101篇记录这片海", "Living in Live"], "from_bottom": 150, "size": 36},
    },
}
TEMPLATE_GENERIC = json.loads(json.dumps(TEMPLATE_SHONAN))
TEMPLATE_GENERIC["cover"]["layers"] = [{"text": "{subtitle}", "weight": 600, "size": 96, "y": 300}]
TEMPLATE_GENERIC["info"]["header"]["text"] = "{project} {no}"
TEMPLATE_GENERIC["info"]["footer"]["lines"] = ["{project}"]


def project_template(pname, proj):
    t = proj.get("template")
    if not t:
        t = json.loads(json.dumps(TEMPLATE_SHONAN if "湘南" in pname else TEMPLATE_GENERIC))
    return t


# ---- EXIF for the 器材 section (pure Python, ARW / JPEG / DNG)
_EXIF = {}


def exif_info(path):
    try:
        st = os.stat(path)
    except OSError:
        return {}
    ck = (path, st.st_mtime)
    if ck in _EXIF:
        return _EXIF[ck]
    out = {}
    try:
        with open(path, "rb") as f:
            b = f.read(1024 * 1024)
        base = 0
        if b[:2] == b"\xff\xd8":
            i = b.find(b"Exif\0\0")
            base = i + 6 if i > 0 else -1
        if base >= 0 and b[base:base + 2] in (b"II", b"MM"):
            e = "<" if b[base:base + 2] == b"II" else ">"
            u16 = lambda o: struct.unpack(e + "H", b[base + o:base + o + 2])[0]
            u32 = lambda o: struct.unpack(e + "I", b[base + o:base + o + 4])[0]

            def entries(ifd):
                n = u16(ifd)
                for k in range(n):
                    p = ifd + 2 + k * 12
                    yield u16(p), u16(p + 2), u32(p + 4), p + 8

            def val(typ, cnt, vp):
                if typ == 2:
                    off = vp if cnt <= 4 else u32(vp)
                    return b[base + off:base + off + cnt].split(b"\0")[0].decode("utf-8", "ignore").strip()
                if typ == 3:
                    return u16(vp)
                if typ == 4:
                    return u32(vp)
                if typ in (5, 10):
                    off = u32(vp)
                    num, den = struct.unpack(e + ("II" if typ == 5 else "ii"), b[base + off:base + off + 8])
                    return num / den if den else 0
                return None
            want = {0x010F: "make", 0x0110: "model", 0xA434: "lens", 0x920A: "focal", 0x829D: "fnumber",
                    0x829A: "exposure", 0x8827: "iso", 0x9003: "taken"}
            exif_ifd = None
            for tag, typ, cnt, vp in entries(u32(4)):
                if tag == 0x8769:
                    exif_ifd = u32(vp)
                elif tag in want:
                    out[want[tag]] = val(typ, cnt, vp)
            if exif_ifd:
                for tag, typ, cnt, vp in entries(exif_ifd):
                    if tag in want:
                        out[want[tag]] = val(typ, cnt, vp)
    except Exception:
        pass
    _EXIF[ck] = out
    return out


def _camera_name(x):
    m = (x.get("model") or "").strip()
    names = {"ILCE-7RM4": "Sony A7R4", "ILCE-7RM4A": "Sony A7R4", "ILCE-7M4": "Sony A7 IV", "ILCE-7CM2": "Sony A7C II",
             "ILCE-7RM5": "Sony A7R5", "ILCE-7M3": "Sony A7 III", "DSC-RX100M5": "Sony RX100 V",
             "DSC-RX100M5A": "Sony RX100 VA", "DSC-RX100M6": "Sony RX100 VI", "DSC-RX100M7": "Sony RX100 VII"}
    return names.get(m, m)


def gear_text(rows_or_photos):
    """器材 section from EXIF only (nothing invented): camera + lens, then per-photo settings."""
    lines, bodies, lenses = [], set(), set()
    marks = "①②③④⑤⑥⑦⑧⑨"
    for i, p in enumerate(rows_or_photos):
        src = None
        imgs = list_images(os.path.join(IMPORT, p["shoot"])).get(p["stem"]) or []
        if imgs:
            raw = next((f for f in imgs if os.path.splitext(f)[1].lower() in RAW_EXT), imgs[0])
            src = os.path.join(IMPORT, p["shoot"], raw)
        x = exif_info(src) if src else {}
        if not x:
            continue
        if _camera_name(x):
            bodies.add(_camera_name(x))
        if x.get("lens"):
            lenses.add(x["lens"])
        bits = []
        if x.get("focal"):
            bits.append("%dmm" % round(x["focal"]))
        if x.get("fnumber"):
            bits.append("f/%g" % round(x["fnumber"], 1))
        if x.get("exposure"):
            ex = x["exposure"]
            bits.append(("1/%ds" % round(1 / ex)) if 0 < ex < 1 else ("%gs" % ex))
        if x.get("iso"):
            bits.append("ISO %d" % x["iso"])
        if bits:
            lines.append("%s %s" % (marks[i] if i < len(marks) else str(i + 1), " · ".join(bits)))
    head = " + ".join(filter(None, [" / ".join(sorted(bodies)), " / ".join(sorted(lenses))]))
    return "\n".join(filter(None, [head] + lines))


def card_content(name, set_id):
    with PROJ_LOCK:
        pr = load_projects()
        pname, proj = get_project(pr, name)
    s = _find_set(proj, set_id)
    if not s:
        raise KeyError("Set not found")
    c = dict(s.get("card") or {})
    c.setdefault("no", s.get("post_no", ""))
    c.setdefault("subtitle", s.get("intent", "") if s.get("source") == "author" else "")
    c.setdefault("card_title", "")
    c.setdefault("cover_photo", s["photos"][0]["id"] if s["photos"] else "")
    secs = dict(c.get("sections") or {})
    t = project_template(pname, proj)
    for k in t["info"]["sections"]:
        secs.setdefault(k, "")
    if not secs.get("器材"):
        secs["器材"] = gear_text(s["photos"])
    c["sections"] = secs
    c.setdefault("ai", {})
    return {"content": c, "template": t, "project": pname, "set_title": fill_no(s.get("title"), c.get("no"), pname), "set_theme": s.get("theme", ""),
            "ai_tried": bool(s.get("card_ai_t")), "status": s.get("status", ""),
            "renders": {k: bool(v and os.path.exists(v)) for k, v in (s.get("renders") or {}).items()}}


def save_card(name, set_id, content=None, template=None):
    with PROJ_LOCK:
        pr = load_projects()
        pname, proj = get_project(pr, name)
        s = _find_set(proj, set_id)
        if not s:
            raise KeyError("Set not found")
        if content is not None:
            keep = {k: content.get(k) for k in ("no", "subtitle", "card_title", "cover_photo")}
            keep["sections"] = {str(k): str(v)[:2000] for k, v in (content.get("sections") or {}).items()}
            ai = content.get("ai") if isinstance(content.get("ai"), dict) else (s.get("card") or {}).get("ai", {})
            keep["ai"] = {str(k): str(v)[:2000] for k, v in ai.items()}
            s["card"] = keep
            set_post_no(s, keep.get("no"), pname)
            s.pop("renders", None)  # content changed → old renders are stale
        if template is not None:
            cur = project_template(pname, proj)
            if template != cur:
                proj.setdefault("template_history", []).append({"time": time.time(), "template": cur,
                                                                "note": "cover / info card switched on or off"})
                proj["template_history"] = proj["template_history"][-50:]
                proj["template"] = template
        save_projects(pr)
    return card_content(name, set_id)


RENDER_KINDS = {"cover_9x16", "cover_3x4", "info_3x4"}


def save_render(name, set_id, kind, data):
    if kind not in RENDER_KINDS:
        raise ValueError("bad kind")
    if data[:8] != b"\x89PNG\r\n\x1a\n" or len(data) > 400 << 20:
        raise ValueError("not a PNG")
    d = os.path.join(CACHE, "renders", re.sub(r"[^A-Za-z0-9_-]", "_", set_id))
    os.makedirs(d, exist_ok=True)
    out = os.path.join(d, kind + ".png")
    atomic_write(out, data)
    with PROJ_LOCK:
        pr = load_projects()
        pname, proj = get_project(pr, name)
        s = _find_set(proj, set_id)
        if not s:
            raise KeyError("Set not found")
        s.setdefault("renders", {})[kind] = out
        save_projects(pr)
    return {"ok": True}


SRGB_ICC = "/System/Library/ColorSync/Profiles/sRGB Profile.icc"


def png_to_jpeg(src, out, quality=97):
    tmp = out + ".part.jpg"
    if MAGICK:
        cmd = [MAGICK, src, "-alpha", "off"]
        if os.path.exists(SRGB_ICC):
            cmd += ["-profile", SRGB_ICC]
        cmd += ["-quality", str(quality), "-sampling-factor", "4:4:4", tmp]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            raise RuntimeError("ImageMagick: " + r.stderr[-300:])
    elif not sips(src, tmp, ["-s", "format", "jpeg", "-s", "formatOptions", str(quality)]):
        raise RuntimeError("sips failed")
    os.replace(tmp, out)


def full_file(relpath):
    p = os.path.realpath(os.path.join(ROOT, relpath))
    if not p.startswith(os.path.realpath(ROOT) + os.sep) or not os.path.isfile(p):
        raise KeyError("not found")
    with open(p, "rb") as f:
        return f.read()




# ---------------------------------------------------------------- 🎨 template chat
TEMPLATE_MODEL = os.environ.get("PHOTOFLOW_TEMPLATE_MODEL", "sonnet")
TEMPLATE_SCHEMA = """Template JSON (all sizes/positions are px on a canvas {base_width} px wide; the app scales them to the real photo):
- base_width: number. font_family: CSS font-family list (fonts installed on macOS; Noto Serif CJK SC may be missing → keep fallbacks).
- cover: the text cover, made from one photo.
  - enabled: bool. frame: [w,h] ratio the cover is first cut to (e.g. [9,16]).
  - xhs: {ratio:[3,4], top: 0–0.3} – the 小红书 3:4 cover is cut from the frame starting at `top` × frame height.
  - color: default text colour. shadow: {color: css rgba, blur: px, dy: px}.
  - overlay (optional): {color: css rgba, from: 0–1, to: 0–1} – a gradient band (from `color` at `from` to transparent at `to`, fractions of the height) to make text readable. Omit for none.
  - layers: list of text layers, each {text, weight: 100–900, size: px, y: px (top of the text, measured on the frame),
    x (optional, px; default = centre), align: "center"|"left"|"right" (default center), color (optional),
    opacity (optional 0–1), letter_spacing (optional px), font (optional CSS family list)}.
- info: the last image, an info card on a blurred version of the cover photo.
  - enabled: bool. ratio: [3,4]. background: {blur: px at blur_ref_width, blur_ref_width, brightness: 0–1, overlay: css rgba}.
  - scale: overall text scale (0.5–1.2). left, top: margins in px. color, dim (secondary text), accent (highlight) – css colours.
  - header: {text, weight, size}. title: {text, weight, size, gap: px below header}. divider_gap, body_gap: px.
  - label: {weight, size} (section names). body: {weight, size, line: line-height factor}. section_gap: px.
  - sections: list of section names shown in order (the photographer fills them per post; lines starting with ! use accent).
  - footer: {lines: [text…], from_bottom: px, size: px}.
Text may use variables: {no} post number, {subtitle}, {card_title}, {project}, {title} set title, {theme}."""

TEMPLATE_PROMPT = """You are the design assistant of a photo app. You edit the JSON template used to draw a photographer's
小红书 cover image and info card. The app renders it on an HTML canvas, so stick to the schema.

Project: {project} – {brief}

{schema}

Current template:
```json
{template}
```

Conversation so far:
{history}

The photographer now says: {message}

Change only what they ask for (keep everything else exactly as it is). If something can't be done with this schema,
say so in your reply and do the closest thing. Reply in Chinese, briefly. Return ONLY JSON:
{{"reply": "<1–3 sentences: what you changed>", "template": <the full updated template>}}"""


def _merge(base, new):
    """Deep-merge the AI's template onto the current one, so missing keys keep their values."""
    if not isinstance(new, dict):
        return new if new is not None else base
    out = dict(base) if isinstance(base, dict) else {}
    for k, v in new.items():
        out[k] = _merge(out.get(k), v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def _check_template(t):
    if not isinstance(t, dict) or not isinstance(t.get("cover"), dict) or not isinstance(t.get("info"), dict):
        raise ValueError("template must have cover and info")
    if not isinstance(t["cover"].get("layers"), list):
        raise ValueError("cover.layers must be a list")
    for L in t["cover"]["layers"]:
        if not isinstance(L, dict) or "text" not in L:
            raise ValueError("each cover layer needs text")
        L["size"] = max(8, min(600, float(L.get("size", 64))))
    t["base_width"] = max(300, min(4000, float(t.get("base_width", 1242))))
    if not isinstance(t["info"].get("sections"), list):
        t["info"]["sections"] = ["机位", "时间", "交通", "器材"]
    return t


def template_payload(name):
    with PROJ_LOCK:
        pr = load_projects()
        pname, proj = get_project(pr, name)
    hist = [{"i": i, "time": h["time"], "note": h.get("note", "")} for i, h in enumerate(proj.get("template_history", []))
            if h.get("template")]
    # a set with at least one finished photo, for the live preview
    idx = edit_index()
    sample = None
    for s in proj["suggestions"]:
        if s.get("trashed"):
            continue
        if any(photo_edit_state(p["stem"], idx)[1] for p in s["photos"]):
            sample = s["id"]
            if s.get("status") in ("ready", "queued"):
                break
    return {"template": project_template(pname, proj), "custom": bool(proj.get("template")),
            "history": hist[::-1][:30], "chat": proj.get("template_chat", [])[-40:], "sample": sample,
            "project": pname}


def set_template(name, template=None, restore=None, reset=False, note=""):
    with PROJ_LOCK:
        pr = load_projects()
        pname, proj = get_project(pr, name)
        cur = project_template(pname, proj)
        if reset:
            new = json.loads(json.dumps(TEMPLATE_SHONAN if "湘南" in pname else TEMPLATE_GENERIC))
            note = note or "reset to default"
        elif restore is not None:
            h = proj.get("template_history", [])
            new = json.loads(json.dumps(h[int(restore)]["template"]))
            note = note or "restored an earlier version"
        else:
            new = _check_template(_merge(cur, template))
        if new != cur:
            proj.setdefault("template_history", []).append({"time": time.time(), "template": cur, "note": note})
            proj["template_history"] = proj["template_history"][-50:]
            proj["template"] = new
        save_projects(pr)
    return template_payload(name)


def ai_template(name, message):
    if AI["running"]:
        raise ValueError("AI is already working")
    message = str(message or "").strip()[:2000]
    if not message:
        raise ValueError("Say what to change")
    AI.update(running=True, step="🎨 Updating the template…", done=0, total=1, error=None, project=name, cost=0.0,
              mode="template", set=None, job=time.time())

    def run():
        run_dir = os.path.join(CACHE, "ai", "tpl%d" % int(time.time()))
        try:
            os.makedirs(run_dir, exist_ok=True)
            with PROJ_LOCK:
                pr = load_projects()
                pname, proj = get_project(pr, name)
                proj.setdefault("template_chat", []).append({"role": "you", "text": message, "time": time.time()})
                save_projects(pr)
            cur = project_template(pname, proj)
            hist = "\n".join("%s: %s" % ("Photographer" if m["role"] == "you" else "Assistant", m["text"])
                             for m in proj.get("template_chat", [])[-12:-1]) or "(none)"
            prompt = TEMPLATE_PROMPT.format(project=pname, brief=proj.get("brief", ""),
                                            schema=TEMPLATE_SCHEMA.replace("{base_width}", str(int(cur.get("base_width", 1242)))),
                                            template=json.dumps(cur, ensure_ascii=False, indent=1),
                                            history=hist, message=message)
            res, cost = claude_json(prompt, run_dir, model=TEMPLATE_MODEL, effort="low")
            AI["cost"] += cost or 0
            reply = str(res.get("reply") or "已更新。")
            if isinstance(res.get("template"), dict):
                set_template(name, template=res["template"], note=message[:80])
            with PROJ_LOCK:
                pr = load_projects()
                p2 = pr[pname]
                p2.setdefault("template_chat", []).append({"role": "ai", "text": reply, "time": time.time(),
                                                           "cost": round(AI["cost"], 4)})
                p2["template_chat"] = p2["template_chat"][-80:]
                p2.setdefault("runs", []).append({"time": time.time(), "mode": "template", "scored": 0,
                                                  "cost": round(AI["cost"], 4)})
                save_projects(pr)
            AI.update(done=1, step="🎨 Template updated")
        except Exception as e:
            AI["error"] = str(e)
            AI["step"] = "Error"
        finally:
            AI["running"] = False
            shutil.rmtree(run_dir, ignore_errors=True)

    threading.Thread(target=run, daemon=True).start()
    return dict(AI)




# ---------------------------------------------------------------- ✨ AI writes the cover & info card text
def sun_times(day, lat, lon):
    """Sunrise / sunset for a date (NOAA approximation, about ±1 min), as local datetimes of this Mac."""
    import datetime as _dt
    n = day.timetuple().tm_yday
    g = 2 * math.pi / 365 * (n - 1 + 0.5)
    eqt = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g) - 0.014615 * math.cos(2 * g)
                    - 0.040849 * math.sin(2 * g))
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
            + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    la = math.radians(lat)
    cosha = math.cos(math.radians(90.833)) / (math.cos(la) * math.cos(decl)) - math.tan(la) * math.tan(decl)
    if abs(cosha) > 1:
        return None
    ha = math.degrees(math.acos(cosha))
    base = _dt.datetime(day.year, day.month, day.day, tzinfo=_dt.timezone.utc)
    loc = lambda m: (base + _dt.timedelta(minutes=m)).astimezone()
    return loc(720 - 4 * (lon + ha) - eqt), loc(720 - 4 * (lon - ha) - eqt)


def _raw_src(p):
    imgs = _shoot_files(p["shoot"]).get(p["stem"]) or []
    if not imgs:
        return None
    raw = next((f for f in imgs if os.path.splitext(f)[1].lower() in RAW_EXT), imgs[0])
    return os.path.join(IMPORT, p["shoot"], raw)


def card_facts(proj, s):
    """Facts for the info card, from the files only: capture time (EXIF), GPS, sunset for that day and place."""
    import datetime as _dt
    marks = "①②③④⑤⑥⑦⑧⑨"
    area = proj.get("area")
    centre = ((area[0] + area[1]) / 2, (area[2] + area[3]) / 2) if area else None
    rows, per_day = [], {}
    for i, p in enumerate(s["photos"]):
        src = _raw_src(p)
        x = exif_info(src) if src else {}
        g = exif_gps(src) if src else None
        taken = None
        try:
            taken = _dt.datetime.strptime(str(x.get("taken", ""))[:19], "%Y:%m:%d %H:%M:%S")
        except ValueError:
            pass
        where = g or centre
        sun = sun_times(taken.date(), *where) if taken and where else None
        if taken:
            d = per_day.setdefault(taken.date(), {"times": [], "sunset": sun[1] if sun else None})
            d["times"].append(taken)
        rows.append({"mark": marks[i] if i < len(marks) else str(i + 1), "p": p, "taken": taken, "gps": g,
                     "sunset": sun[1] if sun else None})
    # line 1 of 时间, computed (never written by the AI)
    lines = []
    for day in sorted(per_day):
        d = per_day[day]
        ts = sorted(d["times"])
        rng = ts[0].strftime("%H:%M") + ("–" + ts[-1].strftime("%H:%M") if ts[-1] - ts[0] >= _dt.timedelta(minutes=2) else "")
        sunset = ("日落 %s · " % d["sunset"].strftime("%H:%M")) if d["sunset"] else ""
        lines.append(("%d/%d " % (day.month, day.day) if len(per_day) > 1 else "") + sunset + "拍摄 " + rng)
    return rows, "\n".join(lines)


CARD_PROMPT = """You write the text for a photographer's 小红书 cover and info card (the last image of the post).
Project: {brief}

The post uses {n} photos, in this order: {files} (images in the current directory – Read them all in one turn,
parallel Read calls). Facts from the files (use them as they are; never invent numbers, times or settings):
{facts}

Already written for this post (stay consistent with it):
{known}

Write in Chinese. Fill ONLY these fields:
{want}

Field rules:
- subtitle: one short line for the cover (about 8–16 字): the feeling of this post, in the voice of the series' past
  subtitles. No place name, no date, no number.
- card_title: 「<地名+场景> · 拍摄信息」 – the place from the shoot folder name / GPS, plus the scene.
- 机位: one line per photo, starting with ①②③… in photo order: where it was taken from and which way it looks /
  what is in frame. Only what the photo, the folder name or GPS shows; if unsure keep it general.
- 时间: ONE practical tip only (when to arrive, what the light/clouds do after sunset…), based on the times in Facts.
  It is printed after the computed line「{time_line}」.
- 交通: 1–2 short lines: nearest station and line, and the walk. From general knowledge of the place – keep it
  plain and don't add details you aren't sure of (the photographer checks it).
- other sections: write what the section name asks for, 1–3 short lines.
- cover: the id of the best cover photo for a text cover (cleanest sky / most empty space at the top; usually the first).
- title / caption / tags: the 小红书 post, following the series rules above.

Return ONLY JSON with exactly the requested keys, e.g.
{{"subtitle": "...", "card_title": "...", "sections": {{"机位": "...", "时间": "...", "交通": "..."}}, "cover": "f1",
  "title": "...", "caption": "...", "tags": ["#..."]}}"""

CARD_TEXT_FIELDS = ("subtitle", "card_title")


def _card_want(proj, s, pname, fields, auto):
    """Which fields to write. auto = only the empty ones (and only once per set)."""
    c = s.get("card") or {}
    secs = c.get("sections") or {}
    t = project_template(pname, proj)
    names = [k for k in t["info"]["sections"] if k != "器材"]
    all_f = list(CARD_TEXT_FIELDS) + ["sec:" + k for k in names]
    if fields:
        want = [f for f in fields if f in all_f or f in ("cover", "caption")]
    elif auto:
        want = [f for f in CARD_TEXT_FIELDS if not (c.get(f) or "").strip()
                and not (f == "subtitle" and s.get("source") == "author")] + \
               ["sec:" + k for k in names if not (secs.get(k) or "").strip()]
        if want and "cover_photo" not in c:
            want.append("cover")
    else:
        want = all_f + ["cover"]
    if want and not (s.get("caption") or "").strip() and "caption" not in want and not fields \
            and s.get("source") != "author":
        want.append("caption")  # one call also writes the post text when there is none yet
    return want


def ai_card(name, set_id, fields=None, auto=False):
    with PROJ_LOCK:
        pr = load_projects()
        pname, proj = get_project(pr, name)
        s = _find_set(proj, set_id)
        if not s:
            raise KeyError("Set not found")
        if auto and s.get("card_ai_t"):
            return {"skipped": "already filled once"}
        want = _card_want(proj, s, pname, fields, auto)
        if not want:
            return {"skipped": "nothing to fill"}
        if AI["running"]:
            raise ValueError("AI is already working")
        s["card_ai_t"] = time.time()
        save_projects(pr)
    AI.update(running=True, step="✨ Writing the cover & info card…", done=0, total=1, error=None, project=name,
              cost=0.0, mode="card", set=set_id, job=time.time())

    def run():
        run_dir = os.path.join(CACHE, "ai", "card%d" % int(time.time()))
        try:
            os.makedirs(run_dir, exist_ok=True)
            rows, time_line = card_facts(proj, s)
            ids, facts = {}, []
            for i, r in enumerate(rows):
                fid = "f%d" % (i + 1)
                p = r["p"]
                if ai_image(p, 768, os.path.join(run_dir, fid + ".jpg")):
                    ids[fid] = p
                bits = ["shoot folder 「%s」" % p["shoot"]]
                if r["taken"]:
                    bits.append("taken %s" % r["taken"].strftime("%Y-%m-%d %H:%M"))
                if r["sunset"]:
                    bits.append("sunset that day %s" % r["sunset"].strftime("%H:%M"))
                bits.append("GPS %.4f, %.4f" % r["gps"] if r["gps"] else "no GPS")
                if p.get("subject"):
                    bits.append("earlier note: " + p["subject"])
                facts.append("- %s %s: %s" % (r["mark"], fid, "; ".join(bits)))
            if not ids:
                raise RuntimeError("No preview images for this set")
            c = s.get("card") or {}
            known = "\n".join("- %s: %s" % (k, v) for k, v in (
                ("post number", c.get("no") or s.get("post_no") or "not decided (write N)"),
                ("set theme", s.get("theme", "")), ("why these photos", s.get("why", "")),
                ("小红书 title", s.get("title", "")), ("caption", (s.get("caption") or "")[:400]),
                ("subtitle", c.get("subtitle", "")), ("card title", c.get("card_title", ""))) if v) or "(nothing yet)"
            desc = {"subtitle": "subtitle", "card_title": "card_title", "cover": "cover",
                    "caption": "title, caption, tags"}
            want_txt = ", ".join(desc.get(f) or ("sections.%s" % f[4:]) for f in want)
            prompt = CARD_PROMPT.format(brief=proj["brief"] or pname, n=len(ids), files=", ".join(f + ".jpg" for f in ids),
                                        facts="\n".join(facts), known=known, want=want_txt,
                                        time_line=time_line or "（没有拍摄时间）")
            res, cost = claude_json(with_rules(prompt, proj, True), run_dir, model=CAPTION_MODEL, effort="low")
            AI["cost"] += cost or 0
            secs_in = res.get("sections") or {}
            with PROJ_LOCK:
                pr = load_projects()
                p2 = pr[pname]
                x = _find_set(p2, set_id)
                if not x:
                    raise RuntimeError("Set was removed meanwhile")
                c = x.setdefault("card", {})
                c.setdefault("sections", {})
                ai = c.setdefault("ai", {})
                for f in want:
                    if f in CARD_TEXT_FIELDS and str(res.get(f) or "").strip():
                        c[f] = ai[f] = str(res[f]).strip()[:200]
                    elif f.startswith("sec:"):
                        k = f[4:]
                        v = str(secs_in.get(k) or "").strip()
                        if k == "时间":
                            tip = v if v.startswith("!") else ("! " + v if v else "")
                            v = "\n".join(filter(None, [time_line, tip]))
                        if v:
                            c["sections"][k] = v[:2000]
                            ai["sec:" + k] = c["sections"][k]
                    elif f == "cover":
                        cp = ids.get(str(res.get("cover", "")).replace(".jpg", ""))
                        if cp:
                            c["cover_photo"] = cp["id"]
                    elif f == "caption" and str(res.get("caption") or "").strip():
                        no = c.get("no") or x.get("post_no")
                        x.update(title=keep_no(str(res.get("title", ""))[:60], no, pname), caption=keep_no(res["caption"], no, pname),
                                 tags=[str(t) for t in (res.get("tags") or [])][:12], captioned=time.time())
                x.pop("renders", None)
                p2.setdefault("runs", []).append({"time": time.time(), "mode": "card", "scored": 0,
                                                  "cost": round(AI["cost"], 4)})
                save_projects(pr)
            AI.update(done=1, step="✨ Cover & info card text ready")
        except Exception as e:
            AI["error"] = str(e)
            AI["step"] = "Error"
        finally:
            AI["running"] = False
            shutil.rmtree(run_dir, ignore_errors=True)

    threading.Thread(target=run, daemon=True).start()
    return dict(AI)


# ---------------------------------------------------------------- live edit status (page refreshes itself)
def edit_states(name):
    with PROJ_LOCK:
        pr = load_projects()
        pname, proj = get_project(pr, name)
    idx = edit_index()
    out = {}
    for s in proj["suggestions"]:
        if s.get("status") in ("queued", "ready") and not s.get("trashed"):
            st, sig = {}, []
            for p in s["photos"]:
                state, master, outs = photo_edit_state(p["stem"], idx)
                st[p["id"]] = state
                for f in outs:
                    try:
                        sig.append("%s:%d" % (f, os.path.getmtime(f)))
                    except OSError:
                        pass
            out[s["id"]] = {"states": st, "sig": "|".join(sorted(sig))}
    return {"sets": out}


FONT_DIR = os.path.join(APP_DIR, "fonts")
FONT_FILES = {"NotoSerifSC-Light.otf", "NotoSerifSC-Regular.otf", "NotoSerifSC-Bold.otf", "NotoSerifSC-SemiBold.otf"}




# ---------------------------------------------------------------- ✍️ 作者模式: a post starts from one photo and one sentence
def author_pool(name):
    """Every usable photo of the project (no scores), newest shoot first – to choose the photo a post starts from."""
    with PROJ_LOCK:
        pr = load_projects()
        pname, proj = get_project(pr, name)
    photos, _ = project_photos(proj)
    queued = queued_ids(proj)
    out = [{"id": p["id"], "shoot": p["shoot"], "stem": p["stem"], "picked": p["picked"], "o": p["o"],
            "date": p["date"], "busy": p["id"] in queued}
           for p in photos if not p["rejected"] and not p["posted"]]
    out.sort(key=lambda p: (-int(p["date"] or 0), p["shoot"], p["stem"]))
    return {"photos": out}


def author_new(name, photo, intent=""):
    with PROJ_LOCK:
        pr = load_projects()
        pname, proj = get_project(pr, name)
    photos, _ = project_photos(proj)
    p = next((x for x in photos if x["id"] == photo and not x["rejected"] and not x["posted"]), None)
    if not p:
        raise KeyError("That photo can't start a post (posted or rejected?)")
    intent = str(intent or "").strip()[:200]
    s = {"id": "a%d" % int(time.time() * 1000), "time": time.time(), "kept": time.time(), "status": "queued",
         "source": "author", "intent": intent, "theme": intent, "why": "", "title": "", "caption": "", "tags": [],
         "photos": [_photo_entry(p, proj["scores"].get(p["id"], {}))]}
    with PROJ_LOCK:
        pr = load_projects()
        pr[pname]["suggestions"].insert(0, s)
        save_projects(pr)
    return with_orient([s])[0]


def set_text(name, set_id, body):
    """Your own words for a post: the sentence it is about, 小红书 title, body text, tags."""
    with PROJ_LOCK:
        pr = load_projects()
        pname, proj = get_project(pr, name)
        s = _find_set(proj, set_id)
        if not s:
            raise KeyError("Set not found")
        for k, n in (("title", 60), ("caption", 4000), ("intent", 200)):
            if k in body:
                s[k] = str(body[k] or "").strip()[:n]
        for k in ("title", "caption"):
            if k in body:
                s[k] = keep_no(s[k], s.get("post_no"), pname)
        if "intent" in body and s.get("source") == "author":
            s["theme"] = s["intent"]
        if "tags" in body:
            s.pop("tags_prev", None)
            s.pop("tags_why", None)
            s["tags"] = ["#" + t.lstrip("#") for t in re.split(r"[\s,，、]+", str(body["tags"] or "")) if t.lstrip("#")][:15]
        s["edited"] = time.time()
        save_projects(pr)
        return with_orient([dict(s)])[0]




# ---------------------------------------------------------------- ⧉ similar photos stacked (only a record – files are never touched)
# Photos of the same shoot, same orientation, taken within 5 minutes that look alike (layout, outlines and colours of a
# 32×32 version of the thumbnail) form a stack. One photo stands for the stack (your pick, else the best AI score, else the first); 🎲 and AI only
# use that one. You can choose the cover, merge photos into a stack, or take them out.
FP_FILE = os.path.join(CACHE, "fingerprints.json")
FP = {"hash": None, "running": False, "done": 0, "total": 0}
FP_LOCK = threading.Lock()


def _fp_hashes():
    with FP_LOCK:
        if FP["hash"] is None:
            try:
                with open(FP_FILE, encoding="utf-8") as f:
                    FP["hash"] = json.load(f)
            except (OSError, ValueError):
                FP["hash"] = {}
        return FP["hash"]


STACK_SPAN = 300            # a stack covers at most 5 minutes, counted from its first photo
STACK_CORR = 0.55           # brightness layout alike (correlation of a 32×32 grey version)
STACK_EDGE = (0.12, 0.10)   # outlines alike: needed edge correlation = a + b × (time since the first photo / 5 min)
STACK_COLOR = 35            # colours alike: mean difference of 4×4 regions (0–255)
FP_VERSION = 2


def _fp_from_bmp(b):
    """32×32 grey (base64) + 4×4 colour layout from a BMP written by sips."""
    off = struct.unpack("<I", b[10:14])[0]
    w, h = struct.unpack("<ii", b[18:26])
    bpp = struct.unpack("<H", b[28:30])[0]
    if w < 8 or abs(h) < 8 or bpp not in (24, 32):
        return None
    step, rows = bpp // 8, abs(h)
    row = (w * step + 3) & ~3
    grey, rgb = bytearray(), []
    for y in range(rows):
        r = y if h < 0 else rows - 1 - y
        for x in range(w):
            i = off + r * row + x * step
            R, G, B = b[i + 2], b[i + 1], b[i]
            grey.append(int(0.299 * R + 0.587 * G + 0.114 * B))
            rgb.append((R, G, B))
    col = []
    for by in range(4):
        for bx in range(4):
            cells = [rgb[y * w + x] for y in range(by * rows // 4, (by + 1) * rows // 4) for x in range(bx * w // 4, (bx + 1) * w // 4)]
            col += [round(sum(c[k] for c in cells) / len(cells)) for k in range(3)]
    return {"v": FP_VERSION, "w": w, "h": rows, "g": base64.b64encode(bytes(grey)).decode("ascii"), "c": col}


def ensure_fingerprints(photos):
    """Compute missing fingerprints in the background (first time ~10 s for a big project)."""
    hashes = _fp_hashes()
    todo = [p for p in photos if not (isinstance(hashes.get(p["id"]), dict) and hashes[p["id"]].get("v") == FP_VERSION)]
    with FP_LOCK:
        if FP["running"] or not todo or not HAVE_SIPS:
            return
        FP.update(running=True, done=0, total=len(todo))

    def run():
        tmp = os.path.join(CACHE, "fp_tmp")
        try:
            for i in range(0, len(todo), 40):
                chunk = todo[i:i + 40]
                shutil.rmtree(tmp, ignore_errors=True)
                out = os.path.join(tmp, "out")
                os.makedirs(out, exist_ok=True)
                ins = []
                for k, p in enumerate(chunk):
                    try:
                        path, data = image_for(p["shoot"], p["stem"], "thumb")
                    except Exception:
                        path, data = None, None
                    link = os.path.join(tmp, "f%03d.jpg" % k)
                    try:
                        if path:
                            os.link(path, link)  # a hard link keeps this name (sips names output after a symlink's target)
                        elif data:
                            atomic_write(link, data)
                        else:
                            continue
                    except OSError:
                        shutil.copyfile(path, link)
                    ins.append((p["id"], link))
                if ins:
                    subprocess.run(["sips", "-s", "format", "bmp", "-z", "32", "32"] + [x for _, x in ins] + ["--out", out],
                                   capture_output=True, timeout=300)
                new = {}
                for pid, link in ins:
                    try:
                        with open(os.path.join(out, os.path.splitext(os.path.basename(link))[0] + ".bmp"), "rb") as f:
                            new[pid] = _fp_from_bmp(f.read()) or {"v": FP_VERSION}
                    except (OSError, struct.error, IndexError):
                        new[pid] = {"v": FP_VERSION}
                with FP_LOCK:
                    FP["hash"].update(new)
                    FP["done"] = min(FP["total"], i + len(chunk))
                    FP["rev"] = FP.get("rev", 0) + 1
                    atomic_write(FP_FILE, json.dumps(FP["hash"]).encode("utf-8"))
        except Exception as e:
            print("fingerprints:", e)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
            FP["running"] = False

    threading.Thread(target=run, daemon=True).start()


_FEAT = {}


def _features(pid, fp):
    """(w, z-scored grey, z-scored edges, colour layout) – cached in memory."""
    if not isinstance(fp, dict) or "g" not in fp:
        return None
    key = (pid, fp["g"][:32])
    f = _FEAT.get(key)
    if f:
        return f
    w, h = fp["w"], fp["h"]
    g = list(base64.b64decode(fp["g"]))
    if len(g) != w * h:
        return None

    def z(v):
        m = sum(v) / len(v)
        sd = (sum((x - m) ** 2 for x in v) / len(v)) ** 0.5 or 1
        return [(x - m) / sd for x in v]
    zg = z(g)
    edges = [zg[y * w + x + 1] - zg[y * w + x] for y in range(h) for x in range(w - 1)] + \
            [zg[(y + 1) * w + x] - zg[y * w + x] for y in range(h - 1) for x in range(w)]
    f = _FEAT[key] = (w, zg, z(edges), fp["c"])
    return f


def _alike(a, b, span):
    """Same angle? a, b = features; span = seconds since the stack's first photo."""
    n = len(a[1])
    if a[0] != b[0] or n != len(b[1]):
        return None
    r = sum(map(operator.mul, a[1], b[1])) / n
    if r < STACK_CORR:
        return None
    cd = sum(abs(x - y) for x, y in zip(a[3], b[3])) / len(a[3])
    if cd > STACK_COLOR:
        return None
    e = sum(map(operator.mul, a[2], b[2])) / len(a[2])
    if e < STACK_EDGE[0] + STACK_EDGE[1] * min(1, span / STACK_SPAN):
        return None
    return r + e


_STACK_CACHE = {"key": None, "groups": None}


def _auto_stacks(photos, split):
    """Same shoot, same orientation, within STACK_SPAN of the stack's first photo, and alike the first or the latest photo."""
    hashes = _fp_hashes()
    key = (FP.get("rev", 0), len(hashes), tuple(sorted(split)),
           tuple((p["id"], p.get("t"), p.get("o")) for p in photos if not p["rejected"]))
    if _STACK_CACHE["key"] == key:
        return _STACK_CACHE["groups"]
    by_shoot = {}
    for p in photos:
        if not p["rejected"] and p["id"] not in split:
            by_shoot.setdefault(p["shoot"], []).append(p)
    groups = []
    for items in by_shoot.values():
        items.sort(key=lambda p: (p.get("t") or 0, _num(p["stem"]) or 0, p["stem"]))
        open_, allc = [], []  # [first photo, its features, members, latest features]
        for p in items:
            f = _features(p["id"], hashes.get(p["id"]))
            t = p.get("t") or 0
            best = None
            for c in open_:
                first = c[0]
                span = t - (first.get("t") or 0)
                if span > STACK_SPAN or first.get("o") != p.get("o"):
                    continue
                if f is None or c[1] is None:  # no fingerprint yet: only a true burst joins
                    last = c[2][-1]
                    if abs(t - (last.get("t") or 0)) <= 1.5 and t:
                        best = (9, c)
                    continue
                for ref in (c[1], c[3]):
                    s = _alike(ref, f, span) if ref else None
                    if s is not None and (best is None or s > best[0]):
                        best = (s, c)
            if best:
                c = best[1]
                c[2].append(p)
                c[3] = f
            else:
                c = [p, f, [p], f]
                open_.append(c)
                allc.append(c)
            open_ = [c for c in open_ if t - (c[0].get("t") or 0) <= STACK_SPAN]
        groups += [c for c in allc if len(c[2]) > 1]
    out = [[p["id"] for p in c[2]] for c in groups if len(c[2]) > 1]
    _STACK_CACHE.update(key=key, groups=out)
    return out


def apply_stacks(proj, photos):
    """Adds stack / rep / n to each photo. Rejected photos are never stacked."""
    split = set(proj.get("stack_split", []))
    covers = proj.get("stack_cover", [])
    parent = {p["id"]: p["id"] for p in photos}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)
    for ids in _auto_stacks(photos, split) + proj.get("stack_merge", []):
        ids = [i for i in ids if i in parent]
        for a, b in zip(ids, ids[1:]):
            union(a, b)
    groups = {}
    for p in photos:
        groups.setdefault(find(p["id"]), []).append(p)
    scores = proj.get("scores", {})
    order = {pid: i for i, pid in enumerate(covers)}
    for key, mem in groups.items():
        if len(mem) == 1:
            mem[0].update(stack="", rep=True, n=1)
            continue
        chosen = [m for m in mem if m["id"] in order]
        if chosen:
            rep = max(chosen, key=lambda m: order[m["id"]])
        else:
            rep = max(mem, key=lambda m: (m["picked"], (scores.get(m["id"]) or {}).get("score", -1), -mem.index(m)))
        for m in mem:
            m.update(stack=key, rep=m is rep, n=len(mem))
    return photos


def stack_edit(name, op, ids):
    ids = [str(i) for i in (ids or [])]
    if not ids:
        raise ValueError("No photos")
    with PROJ_LOCK:
        pr = load_projects()
        pname, proj = get_project(pr, name)
    photos, _ = project_photos(proj)
    members = {}
    for p in photos:
        members.setdefault(p["stack"] or p["id"], []).append(p["id"])
    stack_of = {p["id"]: (p["stack"] or p["id"]) for p in photos}
    with PROJ_LOCK:
        pr = load_projects()
        proj = pr[pname]
        split = proj.setdefault("stack_split", [])
        merge = proj.setdefault("stack_merge", [])
        cover = proj.setdefault("stack_cover", [])
        if op == "cover":  # this photo stands for its stack
            pid = ids[0]
            mem = set(members.get(stack_of.get(pid, pid), [pid]))
            proj["stack_cover"] = [x for x in cover if x not in mem] + [pid]
        elif op == "merge":  # these photos (and the stacks they are in) become one stack
            allm = []
            for i in ids:
                for m in members.get(stack_of.get(i, i), [i]):
                    if m not in allm:
                        allm.append(m)
            if len(allm) < 2:
                raise ValueError("Choose at least two photos")
            proj["stack_split"] = [x for x in split if x not in allm]
            proj["stack_merge"] = [g for g in merge if not set(g) & set(allm)] + [allm]
        elif op in ("remove", "split"):  # take photos out (split = the whole stack falls apart)
            out, keep = set(ids), []
            for i in ids:
                mem = members.get(stack_of.get(i, i), [i])
                if op == "split":
                    out |= set(mem)
                else:  # the rest of the stack stays together even when a photo in the middle of a burst leaves
                    rest = [m for m in mem if m not in ids]
                    if len(rest) >= 2:
                        keep.append(rest)
            proj["stack_split"] = sorted(set(split) | out)
            gone = out | {m for g in keep for m in g}
            proj["stack_merge"] = [g for g in ([[x for x in g if x not in gone] for g in merge]) if len(g) >= 2] + keep
            proj["stack_cover"] = [x for x in cover if x not in out]
        else:
            raise ValueError("unknown op")
        save_projects(pr)
    return project_photo_list(name)


# ---------------------------------------------------------------- 📷 全部照片: every photo of the project
def project_photo_list(name):
    with PROJ_LOCK:
        pr = load_projects()
        pname, proj = get_project(pr, name)
    photos, _ = project_photos(proj)
    scores = proj["scores"]
    where = {}
    for x in proj["suggestions"]:
        if x.get("trashed") or x.get("status") not in ("queued", "ready"):
            continue
        for ph in x["photos"]:
            if x["status"] == "ready" or ph["id"] not in where:
                where[ph["id"]] = x["status"]
    idx = edit_index()
    out = []
    for ph in photos:
        sc = scores.get(ph["id"], {})
        out.append({"id": ph["id"], "shoot": ph["shoot"], "stem": ph["stem"], "date": ph["date"],
                    "picked": ph["picked"], "rejected": ph["rejected"], "posted": ph["posted"], "o": ph["o"],
                    "score": sc.get("score"), "subject": sc.get("subject", ""), "role": sc.get("role", ""),
                    "edit": sc.get("note", ""), "tags": sorted(derived_tags(sc)) if sc else [],
                    "set": where.get(ph["id"], ""), "state": photo_edit_state(ph["stem"], idx)[0],
                    "stack": ph.get("stack", ""), "rep": ph.get("rep", True), "n": ph.get("n", 1)})
    out.sort(key=lambda x: (-int(x["date"] or 0), x["shoot"], x["stem"]))
    ensure_fingerprints([ph for ph in photos if not ph["rejected"]])
    return {"photos": out, "fp": {"running": FP["running"], "done": FP["done"], "total": FP["total"]}}

# ---------------------------------------------------------------- 🪄 自动修图: AI proposes directions, this Mac develops them
# Claude looks at the set and writes recipes (numbers); develop.js renders them from the RAW on this Mac. Originals are
# only read. Everything is kept in the set (s["rt"]): directions, recipes, every earlier version and the chat.
# "采用" writes a full-size JPEG into 03_Export/Web – never over a file PhotoFlow didn't make.
RT_JS = os.path.join(APP_DIR, "develop.js")
RT_DIR = os.path.join(CACHE, "retouch")
RT_OUT = os.path.join(ROOT, "03_Export", "Web")
RT_MODEL = os.environ.get("PHOTOFLOW_RETOUCH_MODEL", "opus")
RT_CHAT_MODEL = os.environ.get("PHOTOFLOW_RETOUCH_CHAT_MODEL", "sonnet")
RT_PX = 1500
RT_LOCK = threading.Lock()
RT_HUES = ("red", "orange", "yellow", "green", "aqua", "blue", "purple", "magenta")

RT_RECIPE = """A recipe is JSON; leave out everything you don't need (0 = no change). x/y/w/h are fractions 0–1 of the whole upright
photo, origin top-left.
- ratio "3:4" etc., crop [x,y,w,h]: the part to keep. straighten: degrees (− = turn counter-clockwise, + = clockwise).
- exposure: EV, −2…2. These, −100…100: temp (+ warmer), tint (+ magenta), highlights (− recovers), shadows (+ opens), contrast,
  blacks (− deeper), whites, saturation, vibrance, clarity (− = soft), vignette (+ darkens the edges).
- fade 0…100 (lifted, milky blacks), grain 0…100, bw true (black and white; hsl lum then sets how bright each colour becomes).
- hsl {"red": [hue, sat, lum], …} each −100…100, for red orange yellow green aqua blue purple magenta: change one colour only.
- split {"shadows": [hue 0–360, amount 0–100], "highlights": [hue, amount]}: colour the darks / the lights.
- local: at most 4 of {"area": "people"|"background"|"top"|"bottom"|"left"|"right"|"spot", "exposure": EV, "saturation", "temp"}.
  people / background need "box": [x,y,w,h] around the people. top/bottom/left/right fade out over "size" (0–1 of the photo).
  spot is a soft circle at "at": [x,y] with "size" 0–1. Keep people exposure within ±0.8 or an outline shows.
Useful sizes: 10–20 is visible, 40–60 is strong, 80+ is extreme. The photo you see is the untouched RAW: flat and often too
dark – most need exposure and some contrast before anything else. Don't lift big shadows of a silhouette: they are noise."""

RT_PROMPT = """You are the photo editor of a serious photographer who is tired of their photos all looking alike.
Project: {brief}

The post: {about}
{n} photos, in this order: {files} (Read them all in one turn, parallel Read calls). They are undeveloped RAWs.
{info}

Think first about what each photo is really about and what this post wants to say. Then propose {k} DIRECTIONS for the whole set.
A direction is a point of view, not a filter: decide what the viewer should notice or feel, then let crop, light and colour serve it.
The directions must be clearly different from each other – different in what they say, in what they leave out, and in tone
(for example dark vs airy, close vs far, colour vs none, warm vs cold). At least one should surprise the photographer.
Within one direction the photos must look like they belong together (same ratio, same tonality, same colour idea), but each photo
gets its own recipe for its own light.
NOT wanted: the usual formula (a little less highlights, a little more shadows, slightly warmer, +10 vibrance, small vignette).
Natural skin and believable skies, unless the idea needs otherwise. Never cut heads, hands or feet in half; keep the horizon level.
{ratio}
{avoid}{keep}
{recipe}

Reply with ONLY JSON, texts in Chinese:
{{"remark": "<optional, one sentence: something the photographer should know, e.g. a fact the caption gets wrong; else \"\">",
  "directions": [{{"name": "<2–6 字>", "idea": "<一句话，40 字以内：想让人看到什么>",
  "photos": {{"f1": {{"note": "<一句话：这张怎么处理、为什么，不要写数值>", "r": {{<recipe>}}}}, "f2": …}}}}]}}"""

RT_CHECK = """You edited these photos: sheets {sheets} in the current directory show the results, labelled direction-photo (A-f1 = direction A,
photo f1). Read them all in one turn. f*.jpg are the undeveloped originals; read one only if you need to compare.
Your directions and recipes:
{recipes}

{recipe}

Check like a strict photo editor: people or important things cut off by the crop, crooked horizon, too dark to read on a phone,
blown or dirty-looking sky, ugly colour cast on skin, colours so strong they look fake, halos, photos in one direction that don't
match each other, or a direction that ended up looking like the original or like another direction. Fix only what is wrong.
Reply with ONLY JSON: {{"fixes": [{{"id": "A-f1", "why": "<short, Chinese>", "r": {{<the full corrected recipe>}}}}]}} – an empty list if all is good."""

RT_CHAT = """You are the photo editor; the photographer looks at your edit and tells you what to change.
The post: {about}
Direction: {direction}
{files}
Read the images in one turn.

Current recipes:
{recipes}

Conversation so far:
{history}

The photographer now says: {message}

{recipe}

Do what they ask, strongly enough that they see it, and leave everything else as it is. If they are vague ("再有感觉一点"), make a
decision and say what you chose. If something can't be done with a recipe (removing an object, adding something), say so and name
Pixelmator's tool for it. Reply with ONLY JSON:
{{"reply": "<1–2 句中文：改了什么、为什么，不要列数值>", "recipes": {{"<id>": {{<the full updated recipe>}}}}}}"""


def _lim(v, lo, hi):
    """v as a number clamped to lo…hi; 0 when it isn't a number."""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return 0
    return 0 if v != v else max(lo, min(hi, v))


def rt_clean(r, W, H):
    """A safe recipe: known keys, sane ranges, crop fitted to the asked ratio and inside the photo."""
    r = r if isinstance(r, dict) else {}
    out = {}

    def put(k, v, nd=2):
        v = round(v, nd)
        if v:
            out[k] = v
    put("exposure", _lim(r.get("exposure"), -2.5, 2.5))
    put("straighten", _lim(r.get("straighten"), -12, 12))
    for k in ("temp", "tint", "highlights", "shadows", "contrast", "blacks", "whites", "saturation", "vibrance", "clarity", "vignette"):
        put(k, _lim(r.get(k), -100, 100), 1)
    for k in ("fade", "grain"):
        put(k, _lim(r.get(k), 0, 100), 1)
    if r.get("bw") is True:
        out["bw"] = True
    hsl = {}
    for k, v in (r.get("hsl") or {}).items() if isinstance(r.get("hsl"), dict) else ():
        if k in RT_HUES and isinstance(v, (list, tuple)):
            v = [round(_lim(x, -100, 100)) for x in (list(v) + [0, 0, 0])[:3]]
            if any(v):
                hsl[k] = v
    if hsl:
        out["hsl"] = hsl
    sp = {}
    for k in ("shadows", "highlights"):
        v = (r.get("split") or {}).get(k) if isinstance(r.get("split"), dict) else None
        if isinstance(v, (list, tuple)) and len(v) >= 2 and _lim(v[1], 0, 100):
            sp[k] = [round(_lim(v[0], -360, 720)) % 360, round(_lim(v[1], 0, 100))]
    if sp:
        out["split"] = sp

    def box(b):
        if not (isinstance(b, (list, tuple)) and len(b) == 4):
            return None
        x, y, w, h = [_lim(v, 0, 1) for v in b]
        w, h = min(w, 1 - x), min(h, 1 - y)
        return [x, y, w, h] if w > 0.01 and h > 0.01 else None
    loc = []
    for L in (r.get("local") or [])[:4] if isinstance(r.get("local"), list) else ():
        if not isinstance(L, dict) or L.get("area") not in ("people", "background", "top", "bottom", "left", "right", "spot"):
            continue
        lim = 1.2 if L["area"] in ("people", "background") else 2
        n = {"area": L["area"], "exposure": round(_lim(L.get("exposure"), -lim, lim), 2),
             "saturation": round(_lim(L.get("saturation"), -100, 100)), "temp": round(_lim(L.get("temp"), -100, 100))}
        if not (n["exposure"] or n["saturation"] or n["temp"]):
            continue
        if box(L.get("box")):
            n["box"] = [round(v, 4) for v in box(L["box"])]
        if isinstance(L.get("at"), (list, tuple)) and len(L["at"]) == 2:
            n["at"] = [round(_lim(v, 0, 1), 4) for v in L["at"]]
        if L["area"] not in ("people", "background"):
            n["size"] = round(_lim(L.get("size"), 0.05, 1) or 0.5, 3)
        loc.append(n)
    if loc:
        out["local"] = loc
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*[:/x]\s*(\d+(?:\.\d+)?)\s*$", str(r.get("ratio") or ""))
    R = float(m.group(1)) / float(m.group(2)) if m and float(m.group(2)) else None
    R = R if R and 0.4 <= R <= 3 else None
    c = box(r.get("crop"))
    if R or c:
        x, y, w, h = c or [0, 0, 1, 1]
        pw, ph = w * W, h * H
        if R:  # same centre and area, asked shape
            area = pw * ph
            pw = (area * R) ** 0.5
            ph = pw / R
        k = min(1, W / pw, H / ph)
        pw, ph = pw * k, ph * k
        k = max(1, 0.4 * max(W, H) / max(pw, ph))  # never less than 40% of the long side: keep enough pixels
        k = min(k, W / pw, H / ph)
        pw, ph = pw * k, ph * k
        cx, cy = (x + w / 2) * W, (y + h / 2) * H
        x0, y0 = max(0, min(W - pw, cx - pw / 2)), max(0, min(H - ph, cy - ph / 2))
        out["crop"] = [round(x0 / W, 5), round(y0 / H, 5), round(pw / W, 5), round(ph / H, 5)]
        if m:
            out["ratio"] = "%s:%s" % (m.group(1), m.group(2))
    return out


def rt_path(src, r, long=RT_PX):
    st = os.stat(src)
    core = {k: v for k, v in r.items() if k != "ratio"}
    sig = "%s|%s|%s|%s|%s|%s" % (src, st.st_mtime, st.st_size, long, json.dumps(core, sort_keys=True), os.path.getmtime(RT_JS))
    h = hashlib.sha1(sig.encode("utf-8", "surrogateescape")).hexdigest()
    return os.path.join(RT_DIR, h[:2], h + ".jpg")


def _rt_run(jobs):
    """Run develop.js for [{src, out, long, r, tiff}]; returns its result rows."""
    os.makedirs(RT_DIR, exist_ok=True)
    jf = os.path.join(RT_DIR, "jobs_%d_%d.json" % (os.getpid(), time.time() * 1000))
    atomic_write(jf, json.dumps(jobs).encode("utf-8"))
    try:
        r = subprocess.run(["osascript", "-l", "JavaScript", RT_JS, jf], capture_output=True, text=True, timeout=900)
        rows = [json.loads(x) for x in r.stdout.splitlines() if x.startswith("{")]
        if len(rows) != len(jobs):
            raise RuntimeError("develop.js: " + (r.stderr or r.stdout).strip()[-300:])
        return rows
    finally:
        os.remove(jf)


def rt_render(items, long=RT_PX):
    """[(src, recipe)] → preview paths (rendered once, then cached)."""
    paths = [rt_path(s, r, long) for s, r in items]
    with RT_LOCK:
        todo = {}
        for (s, r), p in zip(items, paths):
            if not os.path.exists(p):
                todo[p] = {"src": s, "out": p + ".part.jpg", "long": long, "r": r}
        for p in todo:
            os.makedirs(os.path.dirname(p), exist_ok=True)
        if todo:
            for (p, j), row in zip(todo.items(), _rt_run(list(todo.values()))):
                if not row.get("ok"):
                    raise RuntimeError("%s: %s" % (os.path.basename(j["src"]), row.get("error")))
                os.replace(j["out"], p)
    return paths


def _rt_about(s):
    return " / ".join(filter(None, [s.get("intent") and "「%s」(the photographer's own words)" % s["intent"], s.get("theme"),
                                    s.get("title"), s.get("why")]))[:900] or "(no theme yet)"


def _rt_get(name, set_id):
    with PROJ_LOCK:
        pr = load_projects()
        pname, proj = get_project(pr, name)
    s = _find_set(proj, set_id)
    if not s:
        raise KeyError("Set not found")
    return pname, proj, s


def _rt_job(name, set_id, mode, step, work):
    if AI["running"]:
        raise ValueError("AI is already working")
    AI.update(running=True, step=step, done=0, total=1, error=None, project=name, cost=0.0, mode=mode, set=set_id,
              job=time.time(), prefix="", stop=False)

    def run():
        run_dir = os.path.join(CACHE, "ai", "rt%d" % int(time.time() * 1000))
        try:
            os.makedirs(run_dir, exist_ok=True)
            work(run_dir)
            AI.update(done=1)
        except Exception as e:
            AI["error"] = str(e)
            AI["step"] = "Error"
        finally:
            AI["running"] = False
            shutil.rmtree(run_dir, ignore_errors=True)

    threading.Thread(target=run, daemon=True).start()
    return dict(AI)


def rt_brief(s):
    """What the cards show: per photo "ok" (accepted) or "v" (has auto versions), counts, number of directions."""
    rt = s["rt"]
    ph = rt.get("ph", {})
    mine = {p["id"]: ("ok" if (ph.get(p["id"]) or {}).get("out") else "v") for p in s["photos"] if p["id"] in ph}
    return {"n": len(mine), "ok": sum(v == "ok" for v in mine.values()), "dirs": len(rt.get("dirs") or []),
            "t": rt.get("t", 0), "ph": mine}


def ai_retouch(name, set_id, more=False):
    """First time: 3 directions for the photos not finished yet. more: 3 further directions (earlier ones stay).
    Photos added to the set later get the directions the set already has."""
    pname, proj, s = _rt_get(name, set_id)
    rt = s.get("rt") or {}
    have = rt.get("ph", {})
    idx = edit_index()
    state = {p["id"]: photo_edit_state(p["stem"], idx) for p in s["photos"]}
    if rt.get("dirs") and not more:
        todo, same = [p for p in s["photos"] if p["id"] not in have], True
    elif rt.get("dirs"):
        todo, same = [p for p in s["photos"] if p["id"] in have] or list(s["photos"]), False
    else:
        todo, same = [p for p in s["photos"] if state[p["id"]][0] != "done"] or list(s["photos"]), False
    todo = [p for p in todo if _raw_src(p)][:9]
    if not todo:
        raise ValueError("这一组没有需要修的照片")

    def work(d):
        dirs = rt.get("dirs", [])
        srcs = {p["id"]: _raw_src(p) for p in todo}
        AI["step"] = "🪄 正在显影 %d 张 RAW…" % len(todo)
        plain = rt_render([(srcs[p["id"]], {}) for p in todo], 1200)
        ids, dims, info = {}, {}, []
        for i, (p, f) in enumerate(zip(todo, plain)):
            fid = "f%d" % (i + 1)
            shutil.copyfile(f, os.path.join(d, fid + ".jpg"))
            ids[fid], dims[fid] = p, img_size(f)
            x = exif_info(srcs[p["id"]])
            info.append("- %s: %d×%d, taken %s, %s" % (fid, *dims[fid], str(x.get("taken", "?"))[:16], p.get("subject") or
                                                       proj["scores"].get(p["id"], {}).get("subject", "")))
        done = [p for p in s["photos"] if p not in todo and state[p["id"]][1]]
        for i, p in enumerate(done[:3]):  # what the photographer already finished sets the bar
            if sips(state[p["id"]][1], os.path.join(d, "m%d.jpg" % (i + 1)), ["-s", "format", "jpeg", "-Z", "900"]):
                info.append("- m%d.jpg: already finished by the photographer and in the same post – read it too; your photos "
                            "must sit well next to it" % (i + 1))
        tall = sum(h > w for w, h in dims.values()) * 2 >= len(dims)
        ratio = ("Ratio: the post is for 小红书. One ratio per direction, for all its photos: %s."
                 % ("3:4 normally; 4:5 or 1:1 if the idea gains from it" if tall else
                    "4:3 normally; 3:2, 1:1 or 16:9 if the idea gains from it; 2:1 only if the idea depends on it"))
        used = proj.get("rt_used", [])[-12:]
        avoid = ("Treatments used in recent posts – don't repeat them:\n%s\n" % "\n".join("- " + u for u in used)) if used else ""
        if dirs and not same:
            avoid += "Directions this set already has – propose something else:\n%s\n" % "\n".join("- %s: %s" % (x["name"], x["idea"]) for x in dirs)
        keep = ("These directions are already chosen for this post; use exactly them, in this order, same names:\n%s\n"
                % "\n".join("- %s: %s | example recipe: %s" % (x["name"], x["idea"], json.dumps(next(
                    (v[x["id"]]["r"] for v in (h["v"] for h in have.values()) if x["id"] in v), {}), ensure_ascii=False)) for x in dirs)) if same else ""
        AI["step"] = "🪄 AI 在看这组照片，想 %d 个不同的方向…" % (len(dirs) if same else 3)
        res, cost = claude_json(RT_PROMPT.format(brief=proj["brief"] or pname, about=_rt_about(s), n=len(ids), k=len(dirs) if same else 3,
                                                 files=", ".join(f + ".jpg" for f in ids), info="\n".join(info), ratio=ratio,
                                                 avoid=avoid, keep=keep, recipe=RT_RECIPE), d, model=RT_MODEL, effort="medium")
        AI["cost"] += cost or 0
        got = [x for x in res.get("directions", []) if isinstance(x, dict) and isinstance(x.get("photos"), dict)]
        if not got:
            raise RuntimeError("AI 没有给出可用的方案，再试一次")
        letters = [x["id"] for x in dirs] if same else \
            [c for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ" if c not in {x["id"] for x in dirs}]
        plan, new = [], {}
        for L, x in zip(letters, got[:len(dirs) if same else 3]):
            plan.append({"id": L, "name": str(x.get("name") or L)[:20], "idea": str(x.get("idea") or "")[:120]})
            for fid in ids:
                v = x["photos"].get(fid) or {}
                new["%s-%s" % (L, fid)] = {"r": rt_clean(v.get("r"), *dims[fid]), "note": str(v.get("note") or "")[:200]}
        pid = lambda key: ids[key.split("-")[1]]["id"]
        AI["step"] = "🪄 正在修 %d 张…" % len(new)
        rt_render([(srcs[pid(k)], v["r"]) for k, v in new.items()])
        # second look: the AI checks its own results and corrects what went wrong
        try:
            AI["step"] = "🪄 AI 在检查自己修的效果…"
            sheets = []
            for x in plan:
                items = [(rt_render([(srcs[pid(k)], v["r"])])[0], k) for k, v in new.items() if k.startswith(x["id"] + "-")]
                f = "sheet%s.jpg" % x["id"]
                if contact_sheet(items, os.path.join(d, f), min(3, len(items)), 620, 640):
                    sheets.append(f)
            if sheets:
                txt = "\n".join("%s %s – %s" % (x["id"], x["name"], x["idea"]) for x in plan) + "\n" + \
                    "\n".join("%s: %s" % (k, json.dumps(v["r"], ensure_ascii=False)) for k, v in new.items())
                fix, cost = claude_json(RT_CHECK.format(sheets=", ".join(sheets), recipes=txt, recipe=RT_RECIPE), d,
                                        timeout=240, model=RT_CHAT_MODEL, effort="low")  # slow → skipped, the first version stays
                AI["cost"] += cost or 0
                for x in fix.get("fixes", []):
                    if x.get("id") in new and isinstance(x.get("r"), dict):
                        new[x["id"]]["r"] = rt_clean(x["r"], *dims[x["id"].split("-")[1]])
                AI["step"] = "🪄 正在出最后的预览…"
                rt_render([(srcs[pid(k)], v["r"]) for k, v in new.items()])
        except Exception as e:
            if stopping():
                raise
            print("retouch check:", e)  # the first version is still good to show
        with PROJ_LOCK:
            pr = load_projects()
            x = _find_set(pr[pname], set_id)
            if not x:
                raise RuntimeError("Set was removed meanwhile")
            R = x.setdefault("rt", {"dirs": [], "ph": {}})
            if str(res.get("remark") or "").strip():
                R["remark"] = str(res["remark"]).strip()[:300]
            if not same:
                R["dirs"] += plan
            for k, v in new.items():
                L = k.split("-")[0]
                ph = R["ph"].setdefault(pid(k), {"dir": L, "v": {}, "chat": []})
                ph["v"][L] = dict(v, hist=[])
                if not same and L == plan[0]["id"] and not ph.get("out"):
                    ph["dir"] = L
            R["t"] = time.time()
            pr[pname].setdefault("runs", []).append({"time": time.time(), "mode": "retouch", "scored": 0, "cost": round(AI["cost"], 4)})
            save_projects(pr)
        AI["step"] = "🪄 修好了 %d 张，%d 个方向" % (len(ids), len(plan))
    return _rt_job(name, set_id, "retouch", "🪄 准备照片…", work)


def ai_retouch_chat(name, set_id, photo, message, whole=False):
    pname, proj, s = _rt_get(name, set_id)
    R = s.get("rt") or {}
    message = str(message or "").strip()[:1000]
    if not message:
        raise ValueError("说说哪里不满意")
    ph = R.get("ph", {}).get(photo)
    if not ph:
        raise ValueError("这张照片还没有自动修过")
    L = ph["dir"]
    todo = [p for p in s["photos"] if p["id"] in R["ph"] and L in R["ph"][p["id"]]["v"] and (whole or p["id"] == photo) and _raw_src(p)]

    def work(d):
        ids, dims, lines = {}, {}, []
        cur = {p["id"]: R["ph"][p["id"]]["v"][L]["r"] for p in todo}
        AI["step"] = "🪄 AI 在看你说的地方…"
        now = rt_render([(_raw_src(p), cur[p["id"]]) for p in todo])
        plain = rt_render([(_raw_src(p), {}) for p in todo], 1200)
        for i, p in enumerate(todo):
            fid = "f%d" % (i + 1)
            ids[fid], dims[fid] = p, img_size(plain[i])
            sips(now[i], os.path.join(d, fid + "_now.jpg"), ["-Z", "1200"])
            shutil.copyfile(plain[i], os.path.join(d, fid + "_raw.jpg"))
            lines.append("- %s: %s_now.jpg = your current edit, %s_raw.jpg = the whole undeveloped photo (%d×%d)" % (fid, fid, fid, *dims[fid]))
        x = next((x for x in R["dirs"] if x["id"] == L), {"name": L, "idea": ""})
        hist = "\n".join("%s: %s" % ("Photographer" if m["role"] == "you" else "You", m["text"]) for m in ph.get("chat", [])[-8:]) or "(none)"
        res, cost = claude_json(RT_CHAT.format(about=_rt_about(s), direction="%s – %s" % (x["name"], x["idea"]), files="\n".join(lines),
                                               recipes="\n".join("%s: %s" % (f, json.dumps(cur[p["id"]], ensure_ascii=False)) for f, p in ids.items()),
                                               history=hist, message=message, recipe=RT_RECIPE), d, model=RT_CHAT_MODEL, effort="low")
        AI["cost"] += cost or 0
        new = {ids[f]["id"]: rt_clean(r, *dims[f]) for f, r in (res.get("recipes") or {}).items() if f in ids and isinstance(r, dict)}
        new = {k: v for k, v in new.items() if v != cur[k]}
        if new:
            AI["step"] = "🪄 正在重新修…"
            rt_render([(_raw_src(p), new[p["id"]]) for p in todo if p["id"] in new])
        with PROJ_LOCK:
            pr = load_projects()
            y = _find_set(pr[pname], set_id)
            if not y or photo not in (y.get("rt") or {}).get("ph", {}):
                raise RuntimeError("Set was removed meanwhile")
            for k, r in new.items():
                v = y["rt"]["ph"][k]["v"][L]
                v["hist"] = (v.get("hist", []) + [{"r": v["r"], "note": v.get("note", "")}])[-30:]
                v["r"] = r
                v["note"] = str(res.get("reply") or v.get("note", ""))[:300]  # the note describes the current version
            chat = y["rt"]["ph"][photo].setdefault("chat", [])
            chat += [{"role": "you", "text": message + ("（整组）" if whole else ""), "dir": L, "time": time.time()},
                     {"role": "ai", "text": str(res.get("reply") or ("改好了。" if new else "这次没有改动。"))[:600], "dir": L,
                      "time": time.time(), "cost": round(AI["cost"], 4)}]
            y["rt"]["ph"][photo]["chat"] = chat[-60:]
            pr[pname].setdefault("runs", []).append({"time": time.time(), "mode": "retouch-chat", "scored": 0, "cost": round(AI["cost"], 4)})
            save_projects(pr)
        AI["step"] = "🪄 改好了 %d 张" % len(new) if new else "🪄 没有改动"
    return _rt_job(name, set_id, "rtchat", "🪄 …", work)


def retouch_payload(name, set_id):
    pname, proj, s = _rt_get(name, set_id)
    R = s.get("rt") or {}
    idx = edit_index()
    rows = []
    for p in s["photos"]:
        src, h = _raw_src(p), R.get("ph", {}).get(p["id"])
        row = {"id": p["id"], "shoot": p["shoot"], "stem": p["stem"], "state": photo_edit_state(p["stem"], idx)[0], "v": {}, "chat": []}
        if h and src:
            row.update(dir=h["dir"], chat=h.get("chat", []),
                       v={L: {"k": os.path.basename(rt_path(src, v["r"]))[:12], "note": v.get("note", ""), "undo": len(v.get("hist", []))}
                          for L, v in h["v"].items()})
            o = h.get("out")
            if o and os.path.exists(os.path.join(ROOT, o["path"])):
                row["out"] = {"dir": o["dir"], "path": o["path"], "same": o["dir"] == h["dir"] and o["r"] == h["v"].get(h["dir"], {}).get("r")}
        rows.append(row)
    return {"set": set_id, "title": s.get("intent") or s.get("title") or s.get("theme") or "", "dirs": R.get("dirs", []), "rows": rows,
            "remark": R.get("remark", "")}


def rt_image(name, set_id, photo, L):
    pname, proj, s = _rt_get(name, set_id)
    p = next(x for x in s["photos"] if x["id"] == photo)
    with open(rt_render([(_raw_src(p), s["rt"]["ph"][photo]["v"][L]["r"])])[0], "rb") as f:
        return f.read()


def _rt_ours(o):
    """The file an earlier 采用 wrote, if it is still exactly that file."""
    f = os.path.join(ROOT, o["path"]) if o else ""
    try:
        st = os.stat(f)
        return f if st.st_size == o["size"] and abs(st.st_mtime - o["mtime"]) < 2 else None
    except OSError:
        return None


def rt_master(src, r, out, tiff=False):
    """Full-size, 16-bit develop → JPEG 97 4:4:4 (or a 16-bit TIFF) with the Display P3 profile."""
    tmp = os.path.join(RT_DIR, "full_%d.tif" % (time.time() * 1000))
    part = out + PART + (".tif" if tiff else ".jpg")
    meta = out + PART + ".meta" + (".tif" if tiff else ".jpg")
    try:
        with RT_LOCK:
            row = _rt_run([{"src": src, "out": tmp if MAGICK else part, "long": 0, "r": r, "tiff": bool(MAGICK) or tiff, "meta": True}])[0]
        if not row.get("ok"):
            raise RuntimeError(row.get("error") or "develop failed")
        if MAGICK:
            opts = ["-compress", "zip"] if tiff else ["-quality", "97", "-sampling-factor", "4:4:4"]
            q = subprocess.run([MAGICK, tmp] + opts + [part], capture_output=True, text=True, timeout=300)
            if q.returncode:
                raise RuntimeError("ImageMagick: " + q.stderr[-300:])
            # ImageMagick drops the camera's EXIF: ImageIO adds it back without re-encoding the pixels
            with RT_LOCK:
                row = _rt_run([{"meta_from": src, "src": part, "out": meta}])[0]
            if row.get("ok"):
                os.replace(meta, part)
        os.replace(part, out)
    finally:
        for f in (tmp, part, meta):
            if os.path.exists(f):
                os.remove(f)


def retouch_op(name, set_id, op, ids=None, L=None):
    pname, proj, s = _rt_get(name, set_id)
    ids = [i for i in (ids or []) if i in (s.get("rt") or {}).get("ph", {})]
    if not ids:
        raise ValueError("No photos")
    by = {p["id"]: p for p in s["photos"]}
    files = {}
    if op == "accept":
        os.makedirs(RT_OUT, exist_ok=True)
        for i in ids:
            h, src = s["rt"]["ph"][i], _raw_src(by[i])
            r, n = h["v"][h["dir"]]["r"], 1
            out = _rt_ours(h.get("out"))  # our own untouched file is updated in place …
            while not out:                 # … otherwise a free name: never over somebody else's file
                f = os.path.join(RT_OUT, "%s_auto%s.jpg" % (by[i]["stem"], "" if n == 1 else n))
                out, n = (None if os.path.exists(f) else f), n + 1
            rt_master(src, r, out)
            st = os.stat(out)
            files[i] = {"path": os.path.relpath(out, ROOT), "size": st.st_size, "mtime": st.st_mtime, "dir": h["dir"], "r": r, "t": time.time()}
    elif op == "pixelmator":
        i, ctx = ids[0], scan()
        shoot = by[i]["shoot"]
        d = os.path.join(EDITED, ctx["ed_map"][shoot][0] if ctx["ed_map"].get(shoot) else shoot)
        os.makedirs(d, exist_ok=True)
        n, out = 1, os.path.join(d, by[i]["stem"] + "_auto.tif")
        while os.path.exists(out):
            n += 1
            out = os.path.join(d, "%s_auto%d.tif" % (by[i]["stem"], n))
        h = s["rt"]["ph"][i]
        rt_master(_raw_src(by[i]), h["v"][h["dir"]]["r"], out, tiff=True)
        app = next((a["path"] for a in detect_apps() if "Pixelmator" in a["name"]), None)
        if sys.platform == "darwin":
            subprocess.Popen(["open", "-a", app, out] if app else ["open", out])
        return dict(retouch_payload(name, set_id), file=os.path.relpath(out, ROOT), mb=round(os.path.getsize(out) / 1e6))
    with PROJ_LOCK:
        pr = load_projects()
        x = _find_set(pr[pname], set_id)
        R = x["rt"]
        for i in ids:
            h = R["ph"].get(i)
            if not h:
                continue
            if op == "dir" and L in h["v"]:
                h["dir"] = L
            elif op == "undo":
                v = h["v"][h["dir"]]
                if v.get("hist"):
                    v.update(v["hist"].pop())
            elif op == "accept":
                h["out"] = files[i]
                d = next((y for y in R["dirs"] if y["id"] == h["dir"]), None)
                line = "%s: %s" % (d["name"], d["idea"]) if d else ""
                if line and line not in pr[pname].get("rt_used", [])[-12:]:
                    pr[pname]["rt_used"] = (pr[pname].get("rt_used", []) + [line])[-40:]
            elif op == "unaccept":  # only a file we made and nobody changed; it is moved aside, not deleted
                f = _rt_ours(h.get("out"))
                if h.get("out") and not f and os.path.exists(os.path.join(ROOT, h["out"]["path"])):
                    raise ValueError("这个文件后来被改过，PhotoFlow 不会动它：" + h["out"]["path"])
                if f:
                    os.makedirs(os.path.join(RT_DIR, "undone"), exist_ok=True)
                    shutil.move(f, os.path.join(RT_DIR, "undone", "%d_%s" % (time.time(), os.path.basename(f))))
                h.pop("out", None)
        save_projects(pr)
    return retouch_payload(name, set_id)


# ---------------------------------------------------------------- server
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, body, ctype, code=200, cache=False):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "private, max-age=3600" if cache else "no-store")
        self.end_headers()
        self.wfile.write(body)

    def json(self, obj, code=200):
        self.send(json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", code)

    def send_range(self, path, ctype, head=False):
        """Stream a (possibly multi-GB) file with HTTP Range support so <video> can seek."""
        size = os.path.getsize(path)
        start, end, code = 0, size - 1, 200
        m = re.match(r"bytes=(\d*)-(\d*)", (self.headers.get("Range") or "").strip())
        if m and (m.group(1) or m.group(2)):
            a, b = m.groups()
            if a == "":
                start = max(0, size - int(b))
            else:
                start = int(a)
                if b:
                    end = min(int(b), size - 1)
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Cache-Control", "no-store")
        if code == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        if head:
            return
        with open(path, "rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(1 << 20, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    def do_HEAD(self):
        u = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        try:
            if u.path == "/video":
                src = video_path(resolve_shoot(q.get("shoot", "")), q.get("stem", ""))
                if src:
                    return self.send_range(src, VID_TYPES.get(os.path.splitext(src)[1].lower(), "video/mp4"), head=True)
            self.send_response(404)
            self.end_headers()
        except Exception:
            self.send_response(404)
            self.end_headers()

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        try:
            if u.path == "/":
                self.send(HTML.encode("utf-8"), "text/html; charset=utf-8")
            elif u.path == "/api/shoots":
                ctx, st = scan(), load_state()
                rows = [summary(ctx, s, st) for s in ctx["shoots"]]
                rows.sort(key=lambda r: (r["date"], r["name"]), reverse=True)
                self.json({"root": ROOT, "shoots": rows})
            elif u.path == "/api/shoot":
                self.json(shoot_detail(q.get("name", "")))
            elif u.path == "/api/apps":
                self.json({"apps": detect_apps()})
            elif u.path == "/api/files":
                shoot = resolve_shoot(q.get("shoot", ""))
                f = photo_files(shoot, q.get("stem", ""))
                self.json({k: (os.path.relpath(v, ROOT) if v else None) for k, v in f.items()})
            elif u.path == "/api/history":
                self.json(photo_history(q.get("shoot", ""), q.get("stem", "")))
            elif u.path == "/api/projects":
                with PROJ_LOCK:
                    pr = load_projects()
                self.json({"projects": [{"name": k, "posted": len(v["posted"]), "ideas": len(
                    [x for x in v["suggestions"] if not x.get("trashed")])} for k, v in pr.items()]})
            elif u.path == "/api/project":
                self.json(project_summary(q.get("name", "")))
            elif u.path == "/api/photo-projects":
                self.json({"projects": photo_projects(q.get("shoot", ""), q.get("stem", ""))})
            elif u.path == "/api/ai":
                self.json(AI)
            elif u.path == "/api/card":
                self.json(dict(CARD, cards=[os.path.basename(c) for c in find_cards()]))
            elif u.path == "/api/job":
                job = JOBS.get(q.get("id", ""))
                self.json(job or {"error": "no job"}, 200 if job else 404)
            elif u.path == "/api/template":
                self.json(template_payload(q.get("name", "")))
            elif u.path == "/api/project-photos":
                self.json(project_photo_list(q.get("name", "")))
            elif u.path == "/api/retouch":
                self.json(retouch_payload(q.get("name", ""), q.get("set", "")))
            elif u.path == "/rt":
                self.send(rt_image(q.get("name", ""), q.get("set", ""), q.get("photo", ""), q.get("dir", "")), "image/jpeg", cache=True)
            elif u.path == "/api/usage":
                self.json(claude_usage(max(0, min(600, float(q.get("age", 60))))))
            elif u.path == "/api/author-pool":
                self.json(author_pool(q.get("name", "")))
            elif u.path == "/api/edit-states":
                self.json(edit_states(q.get("name", "")))
            elif u.path.startswith("/font/"):
                fn = u.path[6:]
                if fn not in FONT_FILES or not os.path.exists(os.path.join(FONT_DIR, fn)):
                    return self.json({"error": "font not found"}, 404)
                with open(os.path.join(FONT_DIR, fn), "rb") as f:
                    self.send(f.read(), "font/otf", cache=True)
            elif u.path == "/api/cardinfo":
                self.json(card_content(q.get("name", ""), q.get("set", "")))
            elif u.path == "/ffull":
                f = q.get("f", "")
                ext = os.path.splitext(f)[1].lower()
                self.send(full_file(f), {".png": "image/png", ".tif": "image/tiff", ".tiff": "image/tiff",
                                         ".heic": "image/heic"}.get(ext, "image/jpeg"), cache=True)
            elif u.path == "/api/versions":
                self.json(versions_payload(q.get("name", ""), q.get("set", "")))
            elif u.path == "/fimg":
                self.send(file_thumb(q.get("f", ""), max(100, min(2000, int(q.get("px", 700))))), "image/jpeg", cache=True)
            elif u.path == "/img":
                shoot, stem = resolve_shoot(q.get("shoot", "")), q.get("stem", "")
                path, data = image_for(shoot, stem, q.get("size", "preview"))
                if data is None and path:
                    with open(path, "rb") as f:
                        data = f.read()
                if data is None:
                    return self.json({"error": "not found"}, 404)
                ext = os.path.splitext(path or "x.jpg")[1].lower()
                ctype = {".png": "image/png", ".heic": "image/heic", ".heif": "image/heif",
                         ".tif": "image/tiff", ".tiff": "image/tiff"}.get(ext, "image/jpeg")
                self.send(data, ctype, cache=True)
            elif u.path == "/video":
                src = video_path(resolve_shoot(q.get("shoot", "")), q.get("stem", ""))
                if not src:
                    return self.json({"error": "not found"}, 404)
                self.send_range(src, VID_TYPES.get(os.path.splitext(src)[1].lower(), "video/mp4"))
            elif u.path == "/vimg":
                src = video_path(resolve_shoot(q.get("shoot", "")), q.get("stem", ""))
                kind = q.get("kind", "poster")
                cp = cache_path(src, "v" + kind) if src and kind in ("poster", "strip") else None
                if not cp or not os.path.exists(cp):
                    return self.json({"error": "not generated yet"}, 404)
                with open(cp, "rb") as f:
                    self.send(f.read(), "image/jpeg", cache=True)
            else:
                self.json({"error": "not found"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except KeyError as e:
            self.json({"error": str(e).strip("'\"")}, 404)
        except Exception as e:
            self.json({"error": str(e)}, 500)

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            pu = urllib.parse.urlparse(self.path)
            if pu.path == "/api/render-upload":
                qq = {k: v[0] for k, v in urllib.parse.parse_qs(pu.query).items()}
                return self.json(save_render(qq.get("name", ""), qq.get("set", ""), qq.get("kind", ""), self.rfile.read(n)))
            if pu.path == "/api/stats-import":
                qq = {k: v[0] for k, v in urllib.parse.parse_qs(pu.query).items()}
                if n > 10 << 20:
                    raise ValueError("The file is too big")
                return self.json(import_stats(qq.get("name", ""), self.rfile.read(n), qq.get("force") == "1"))
            body = json.loads(self.rfile.read(n) or b"{}")
            u = urllib.parse.urlparse(self.path).path
            shoot = body.get("shoot", "")
            if u in ("/api/mark", "/api/shootflag", "/api/boxes", "/api/vcache"):
                shoot = resolve_shoot(shoot)
            if u == "/api/vcache":
                save_video_cache(shoot, body.get("stem", ""), body.get("kind", ""), body.get("data", ""), body.get("sum"))
                self.json({"ok": True})
            elif u == "/api/mark":
                do_mark(shoot, body.get("stems", []), body.get("action", "clear"))
                self.json({"ok": True})
            elif u == "/api/boxes":
                stem = body.get("stem", "")
                clean = []
                for b in body.get("boxes", [])[:20]:
                    v = [min(1.0, max(0.0, float(x))) for x in b[:4]]
                    if len(v) == 4 and v[2] > 0 and v[3] > 0:
                        clean.append([round(x, 4) for x in v])
                with LOCK:
                    st = load_state()
                    bx = shoot_state(st, shoot)["boxes"]
                    if clean:
                        bx[stem] = clean
                    else:
                        bx.pop(stem, None)
                    save_state(st)
                self.json({"ok": True, "boxes": clean})
            elif u == "/api/shootflag":
                with LOCK:
                    st = load_state()
                    shoot_state(st, shoot)["done"] = bool(body.get("done"))
                    save_state(st)
                self.json({"ok": True})
            elif u == "/api/project":
                self.json(project_update(body.get("name", ""), body))
            elif u == "/api/project-new":
                self.json(create_project(body.get("name", ""), body.get("keywords", [])))
            elif u == "/api/template-chat":
                self.json(ai_template(body.get("name", ""), body.get("message", "")))
            elif u == "/api/template-set":
                self.json(set_template(body.get("name", ""), body.get("template"), body.get("restore"),
                                       bool(body.get("reset"))))
            elif u == "/api/card-save":
                self.json(save_card(body.get("name", ""), body.get("set", ""), body.get("content"), body.get("template")))
            elif u == "/api/version":
                self.json(set_version(body.get("name", ""), body.get("set", ""), body.get("photo", ""),
                                      body.get("platform", ""), body.get("mode", ""), body.get("crop")))
            elif u == "/api/version-choose":
                f = choose_file(os.path.join(ROOT, "03_Export"))
                if not f:
                    return self.json({"error": "No file chosen"}, 400)
                self.json(set_version(body.get("name", ""), body.get("set", ""), body.get("photo", ""),
                                      body.get("platform", ""), "file", file=f))
            elif u == "/api/export-set":
                self.json(export_set(body.get("name", ""), body.get("set", ""), body.get("platforms") or [],
                                     body.get("post_no", "")))
            elif u == "/api/open-folder":
                d = os.path.realpath(os.path.join(ROOT, body.get("folder", "")))
                if not d.startswith(os.path.realpath(ROOT) + os.sep) or not os.path.isdir(d):
                    raise KeyError("Folder not found")
                subprocess.Popen(["open", d])
                self.json({"ok": True})
            elif u == "/api/set-edit":
                self.json(set_edit(body.get("name", ""), body.get("set", ""), body.get("op", ""),
                                   body.get("photo"), body.get("n")))
            elif u == "/api/ai-fill":
                self.json(ai_fill(body.get("name", ""), body.get("set", ""), str(body.get("idea", ""))[:500]))
            elif u == "/api/set-candidates":
                self.json(set_candidates(body.get("name", ""), body.get("set", "")))
            elif u == "/api/roll":
                self.json(local_roll(body.get("name", ""), max(1, min(60, int(body.get("n", 10)))),
                                     "top" if body.get("where") == "top" else "bottom"))
            elif u == "/api/ai-retouch":
                self.json(ai_retouch(body.get("name", ""), body.get("set", ""), bool(body.get("more"))))
            elif u == "/api/ai-retouch-chat":
                self.json(ai_retouch_chat(body.get("name", ""), body.get("set", ""), body.get("photo", ""), body.get("message", ""),
                                          bool(body.get("whole"))))
            elif u == "/api/retouch":
                self.json(retouch_op(body.get("name", ""), body.get("set", ""), body.get("op", ""), body.get("ids"), body.get("dir")))
            elif u == "/api/stack":
                self.json(stack_edit(body.get("name", ""), body.get("op", ""), body.get("ids")))
            elif u == "/api/author-new":
                self.json(author_new(body.get("name", ""), body.get("photo", ""), body.get("intent", "")))
            elif u == "/api/set-text":
                self.json(set_text(body.get("name", ""), body.get("set", ""), body))
            elif u == "/api/ai-card":
                self.json(ai_card(body.get("name", ""), body.get("set", ""),
                                  [str(f) for f in body.get("fields") or []][:12] or None, bool(body.get("auto"))))
            elif u == "/api/ai-caption":
                self.json(ai_caption(body.get("name", ""), body.get("set", ""), str(body.get("post_no", "")).strip()[:10]))
            elif u == "/api/ai-tags":
                self.json(ai_tags(body.get("name", ""), body.get("set", "")))
            elif u == "/api/note-match":
                self.json(note_match(body.get("name", ""), body.get("at", ""), body.get("to", "")))
            elif u == "/api/tags-undo":
                self.json(tags_undo(body.get("name", ""), body.get("set", "")))
            elif u == "/api/ai-batch":
                self.json(ai_batch(body.get("name", ""), body.get("rounds") or BATCH_MAX, body.get("workers") or 4,
                                   cap=body.get("cap"), week_cap=body.get("week_cap")))
            elif u == "/api/ai-stop":
                self.json(ai_stop())
            elif u == "/api/ai-suggest":
                self.json(ai_suggest(body.get("name", ""), int(body.get("k", 3)),
                                     "analyze" if body.get("mode") == "analyze" else "suggest"))
            elif u == "/api/card-import":
                if CARD["running"]:
                    return self.json({"error": "An import is already running"}, 409)
                threading.Thread(target=import_cards, daemon=True).start()
                self.json({"ok": True})
            elif u == "/api/copy":
                self.json(start_copy(shoot))
            elif u == "/api/open":
                self.json(open_photo(shoot, body.get("stem", ""), body.get("app", "default"), body.get("which", "auto")))
            elif u == "/api/open-many":
                self.json(open_photos(body.get("photos") or [], body.get("app", "default")))
            elif u == "/api/reveal":
                self.json(reveal(shoot, body.get("which", "import")))
            else:
                self.json({"error": "not found"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except KeyError as e:
            self.json({"error": str(e).strip("'\"")}, 404)
        except Exception as e:
            self.json({"error": str(e)}, 500)


HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>PhotoFlow</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#121212;--panel:#1b1b1b;--panel2:#252525;--line:#2f2f2f;--text:#ececec;--dim:#8d8d8d;
--pick:#34c759;--rej:#ff5f57;--edit:#ffb340;--exp:#4aa3ff}
*{box-sizing:border-box}html,body{margin:0;height:100%}
body{background:var(--bg);color:var(--text);font:13px/1.45 -apple-system,BlinkMacSystemFont,"Hiragino Sans","PingFang SC",sans-serif;-webkit-font-smoothing:antialiased;overflow:hidden}
button{font:inherit;color:var(--text);background:var(--panel2);border:1px solid var(--line);border-radius:6px;padding:5px 11px;cursor:pointer;white-space:nowrap}
button:hover:not(:disabled){border-color:#5a5a5a}
button:disabled{opacity:.35;cursor:default}
button.primary{background:var(--pick);border-color:var(--pick);color:#05210e;font-weight:600}
.seg{display:inline-flex;border:1px solid var(--line);border-radius:7px;overflow:hidden}
.seg button{border:0;border-radius:0;background:transparent;color:var(--dim)}
.seg button.on{background:var(--panel2);color:var(--text)}
.dash{height:100vh;overflow:auto}
.wrap{max-width:1120px;margin:0 auto;padding:28px 24px 80px}
h1{font-size:21px;margin:0;letter-spacing:-.01em}
.root{color:var(--dim);font-size:12px;margin-top:2px}
.totals{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:20px 0 18px}
.tot{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.tot b{display:block;font-size:24px;font-weight:600;font-variant-numeric:tabular-nums}
.tot span{color:var(--dim);font-size:12px}
.rows{margin-top:12px;border-top:1px solid var(--line)}
.row{display:grid;grid-template-columns:minmax(200px,1.2fr) 2fr 104px 150px;gap:18px;align-items:center;padding:11px 8px;border-bottom:1px solid var(--line);cursor:pointer}
.row:hover{background:var(--panel)}
.row .nm{font-weight:600;font-size:14px}
.sub{color:var(--dim);font-size:12px;font-variant-numeric:tabular-nums}
.pipe{display:flex;gap:7px;align-items:baseline;color:var(--dim);font-size:12px;font-variant-numeric:tabular-nums;flex-wrap:wrap}
.pipe b{color:var(--text);font-weight:600;font-size:13px}
.pipe .ar{color:#555}
.bar{height:5px;background:var(--panel2);border-radius:3px;overflow:hidden;display:flex;margin-top:7px}
.bar i{display:block;height:100%}
.pill{font-size:11px;padding:1px 9px;border-radius:99px;border:1px solid currentColor;justify-self:start;white-space:nowrap}
.st-cull{color:#a0a0a0}.st-picking{color:var(--pick)}.st-editing{color:var(--edit)}.st-exporting{color:var(--exp)}.st-done{color:#5c5c5c}
.legend{display:flex;gap:14px;color:var(--dim);font-size:12px;margin-left:auto}
.legend i{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:5px;vertical-align:-1px}
.bar-row{display:flex;align-items:center;gap:12px}
.shoot{display:flex;flex-direction:column;height:100vh}
.top{display:flex;gap:8px;align-items:center;padding:9px 12px;border-bottom:1px solid var(--line);background:var(--panel);flex-wrap:wrap}
.top .title{font-weight:600;font-size:15px;margin:0 4px;max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.stats{color:var(--dim);font-variant-numeric:tabular-nums;margin-right:6px}
.stats b{color:var(--text)}
.spacer{flex:1}
.stage{position:relative;flex:1;min-height:0;overflow:hidden;background:#0a0a0a;display:flex;align-items:center;justify-content:center}
.stage img{position:absolute;left:0;top:0;max-width:none;max-height:none;cursor:zoom-in;user-select:none;-webkit-user-drag:none;image-rendering:auto}
.stage.zoomed img{cursor:grab}
.stage.panning img{cursor:grabbing}
.stage.drawing,.stage.drawing img{cursor:crosshair}
#ov{position:absolute;left:0;top:0;pointer-events:none}
.box{position:absolute;border:2px dashed #ffd60a;background:rgba(255,214,10,.07);box-shadow:0 0 0 1px rgba(0,0,0,.5)}
.box.tmp{border-style:solid}
.box b{position:absolute;right:-1px;top:-20px;background:#ffd60a;color:#000;font-size:11px;line-height:18px;padding:0 6px;border-radius:4px 4px 0 0;pointer-events:auto;cursor:pointer}
.b-crop{background:#ffd60a}
#tl{position:fixed;right:12px;width:300px;max-height:60vh;overflow:auto;background:rgba(27,27,27,.97);border:1px solid var(--line);border-radius:10px;padding:12px 14px;display:none;z-index:5;box-shadow:0 8px 30px rgba(0,0,0,.5)}
#tl h3{margin:0 0 2px;font-size:13px}
#tl .ev{display:grid;grid-template-columns:12px 1fr;gap:8px;padding:7px 0;border-top:1px solid var(--line)}
#tl .dot{width:9px;height:9px;border-radius:50%;margin-top:4px}
#tl .lbl{font-weight:600}
#tl .f{color:var(--dim);font-size:11px;word-break:break-all}
#ctx{position:fixed;z-index:20;min-width:250px;background:rgba(36,36,36,.98);border:1px solid #3a3a3a;border-radius:9px;padding:5px;box-shadow:0 10px 30px rgba(0,0,0,.55);display:none;font-size:13px}
#ctx .hd{padding:5px 10px 6px;color:var(--dim);font-size:11px;border-bottom:1px solid var(--line);margin-bottom:4px}
#ctx .it{padding:6px 10px;border-radius:5px;cursor:pointer;display:flex;justify-content:space-between;gap:16px}
#ctx .it:hover{background:#3478f6}
#ctx .it .k{color:var(--dim);font-size:11px}
#ctx .it:hover .k{color:#dfe9ff}
#ctx .sep{height:1px;background:var(--line);margin:4px 2px}
.modepill{position:fixed;left:50%;transform:translateX(-50%);background:#ffd60a;color:#000;font-weight:700;font-size:12px;padding:3px 12px;border-radius:99px;pointer-events:none;display:none}
.hud{position:fixed;left:14px;background:rgba(0,0,0,.65);padding:3px 10px;border-radius:6px;font-variant-numeric:tabular-nums;pointer-events:none}
.flag{position:fixed;right:16px;font-size:12px;font-weight:700;padding:3px 10px;border-radius:6px;pointer-events:none;letter-spacing:.04em}
.empty{color:var(--dim);font-size:15px}
#thumbs.strip{display:flex;gap:5px;overflow-x:auto;overflow-y:hidden;padding:7px;background:var(--panel);border-top:1px solid var(--line);flex:0 0 106px}
#thumbs.grid{flex:1;min-height:0;overflow:auto;display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:8px;padding:12px;align-content:start}
.th{position:relative;flex:0 0 auto;width:136px;height:90px;background:#000;border:2px solid transparent;border-radius:5px;overflow:hidden;cursor:pointer}
#thumbs.grid .th{width:auto;height:150px}
.th img{width:100%;height:100%;object-fit:contain;display:block}
.th.picked{border-color:var(--pick)}
.th.rejected{border-color:var(--rej)}
.th.rejected img{opacity:.28}
.th.cur{outline:2px solid #fff;outline-offset:1px}
.th.sel::after,.phit.sel::after{content:'✓';position:absolute;inset:0;border:3px solid #3478f6;border-radius:4px;background:rgba(52,120,246,.24);color:#fff;font-size:12px;font-weight:700;line-height:18px;text-align:right;padding:2px 6px;pointer-events:none;text-shadow:0 0 4px #000}
.phit.sel::after{text-align:left}
#mq{position:fixed;z-index:21;border:1px solid #7fb0ff;background:rgba(52,120,246,.18);pointer-events:none;display:none}
#shsel{width:max-content;max-width:96vw;box-sizing:border-box;position:fixed;left:50%;transform:translateX(-50%);z-index:19;display:none;gap:8px;align-items:center;background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:8px 12px;box-shadow:0 8px 30px rgba(0,0,0,.5);white-space:nowrap}
.th .nm{position:absolute;right:3px;bottom:3px;font-size:10px;color:#ddd;background:rgba(0,0,0,.55);padding:0 4px;border-radius:3px;display:none}
#thumbs.grid .th .nm{display:block}
.badges{position:absolute;left:3px;top:3px;display:flex;gap:2px}
.badges span{font-size:9px;line-height:14px;padding:0 4px;border-radius:3px;font-weight:700;color:#000;letter-spacing:.03em}
.b-pick{background:var(--pick)}.b-rej{background:var(--rej)}.b-work{background:#e6e6e6}.b-edit{background:var(--edit)}.b-exp{background:var(--exp)}
.keys{padding:6px 14px;color:var(--dim);font-size:12px;border-top:1px solid var(--line);display:flex;gap:16px;flex-wrap:wrap;background:var(--bg)}
kbd{background:var(--panel2);border:1px solid var(--line);border-bottom-width:2px;border-radius:4px;padding:0 5px;font:11px ui-monospace,Menlo,monospace;color:var(--text)}
.toast{position:fixed;left:50%;bottom:150px;transform:translateX(-50%);background:#f2f2f2;color:#111;padding:8px 16px;border-radius:8px;font-weight:500;opacity:0;transition:opacity .2s;pointer-events:none;z-index:9;max-width:80vw}
.toast.show{opacity:1}
#vid{max-width:100%;max-height:100%;display:none;background:#000;outline:none}
.th .dur{position:absolute;left:3px;bottom:3px;font-size:10px;font-weight:600;color:#fff;background:rgba(0,0,0,.65);padding:0 5px;border-radius:3px;font-variant-numeric:tabular-nums}
.th.video .nm{max-width:calc(100% - 62px);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.th .scrub{position:absolute;inset:0;background-repeat:no-repeat;background-size:800% 100%;background-color:#000;display:none}
.th.video img{position:relative}
.th.video .ph{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;color:#555;font-size:22px}
.b-vid{background:#c58cff}
#vsum{display:none;gap:14px;align-items:center;padding:6px 12px;background:var(--panel);border-top:1px solid var(--line);flex:0 0 auto}
#vsum .frames{display:flex;gap:3px;flex:1;min-width:0;height:62px}
#vsum .frames div{flex:0 1 auto;min-width:0;background-color:#000;background-repeat:no-repeat;background-size:800% 100%;border-radius:3px;cursor:pointer;outline:2px solid transparent;outline-offset:-2px}
#vsum .frames div.on{outline-color:#fff}
#vsum .frames .wait{flex:1;display:flex;align-items:center;color:var(--dim);font-size:12px}
#vsum .chips{display:flex;flex-wrap:wrap;gap:5px;max-width:46%;justify-content:flex-end}
#vsum .chips span{font-size:11px;padding:1px 8px;border-radius:99px;background:var(--panel2);border:1px solid var(--line);white-space:nowrap;font-variant-numeric:tabular-nums}
#vsum .chips span.hi{border-color:#c58cff;color:#e3c8ff}
.projs{display:flex;gap:8px;flex-wrap:wrap;margin:-4px 0 16px}
h2{font-size:15px;margin:28px 0 8px}
.prow{display:flex;gap:12px;align-items:center;padding:7px 4px;border-bottom:1px solid var(--line)}
.prow .nm{font-weight:600;min-width:180px}.prow button{margin-left:auto}
.pth{display:flex;gap:4px}.pth img{height:44px;border-radius:3px}
select{font:inherit;color:var(--text);background:var(--panel2);border:1px solid var(--line);border-radius:6px;padding:5px 8px}
.sugs{display:flex;flex-direction:column;gap:14px;margin-top:14px}
.sug{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px;display:grid;grid-template-columns:1.6fr 1fr;gap:16px}
.simgs{display:flex;gap:8px;min-width:0}
.simgs figure{margin:0;flex:1;min-width:0}
.simgs img{width:100%;height:300px;object-fit:cover;border-radius:6px;cursor:pointer;background:#000}
.nm1{padding:8px 0;border-top:1px solid var(--line);margin-top:8px}.nm1 .prow{border:0}
.tagrow{margin-top:4px}.tagrow button{font-size:12px;padding:2px 8px;margin-right:4px}
.stbl{border-collapse:collapse;font-size:13px;width:100%;margin-top:8px}.stbl th,.stbl td{padding:4px 8px;text-align:right;border-bottom:1px solid rgba(128,128,128,.22);white-space:nowrap}
.stbl th:first-child,.stbl td:first-child{text-align:left;white-space:normal}.stbl .hi{color:#8fd19e;font-weight:600}.stwrap{overflow-x:auto;max-height:420px;overflow-y:auto}
.simgs figcaption{font-size:12px;margin-top:5px}
.edit{color:#ffd9a0;margin-top:3px;line-height:1.4}
.theme{font-size:16px;font-weight:600;margin-bottom:4px}
.cap{white-space:pre-wrap;background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:10px;margin-top:10px;font-size:13px;user-select:text}
@media (max-width:900px){.sug{grid-template-columns:1fr}}
#pm{position:fixed;z-index:60;min-width:230px;background:rgba(36,36,36,.98);border:1px solid #3a3a3a;border-radius:9px;padding:5px;box-shadow:0 10px 30px rgba(0,0,0,.55);display:none;font-size:13px}
#pm .hd{padding:5px 10px 6px;color:var(--dim);font-size:11px;border-bottom:1px solid var(--line);margin-bottom:4px}
#pm .it{padding:6px 10px;border-radius:5px;cursor:pointer}#pm .it:hover{background:#3478f6}
#pm .sep{height:1px;background:var(--line);margin:4px 2px}
.prow a{color:var(--exp);text-decoration:none}.prow a:hover{text-decoration:underline}
.prow button+button{margin-left:0}
.sug.roll{border-color:#4a4a2a}
#lb{position:fixed;inset:0;z-index:30;background:rgba(0,0,0,.94);display:none;flex-direction:column;align-items:center;padding:14px 18px 10px}
#lb .lbx{position:absolute;right:14px;top:12px;font-size:16px;z-index:2}
#lb .lbmain{flex:1;min-height:0;width:100%;display:flex;align-items:center;justify-content:center;gap:12px}
#lb .lbimg{max-width:calc(100% - 120px);max-height:100%;object-fit:contain;border-radius:4px}
#lb .lbp,#lb .lbn{font-size:30px;line-height:1;padding:10px 16px;background:rgba(255,255,255,.06)}
#lb .lbinfo{max-width:900px;text-align:center;margin:8px 0 6px;font-size:13px}
#lb .lbstrip{display:flex;gap:6px}
#lb .lbstrip img{height:60px;border-radius:3px;opacity:.5;cursor:pointer;border:2px solid transparent}
#lb .lbstrip img.on{opacity:1;border-color:#fff}
.simgs img{height:260px}
.rules{margin-top:12px;background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:8px 12px}
.rules summary{cursor:pointer;font-weight:600}
.rules textarea{width:100%;font:inherit;color:var(--text);background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:8px;resize:vertical}
.tabs{display:flex;gap:2px;margin:18px 0 12px;border-bottom:1px solid var(--line)}
.tabs button{background:none;border:0;border-bottom:2px solid transparent;border-radius:0;padding:8px 14px;color:var(--dim);font-size:13px}
.tabs button.on{color:var(--text);border-bottom-color:var(--pick)}
.tabs .n{font-size:11px;background:var(--panel2);border-radius:99px;padding:0 6px;margin-left:3px}
.pane .sub:first-child{margin-bottom:4px}
.batch{margin-bottom:18px;display:flex;flex-direction:column;gap:14px}
.batch+.batch{border-top:1px dashed #444;padding-top:14px}
.bhd{font-size:12px;color:var(--dim);display:flex;gap:8px;align-items:center}
.batch.new .bhd{color:var(--text);font-weight:600}
.newtag{background:var(--pick);color:#05210e;font-size:10px;font-weight:700;padding:1px 7px;border-radius:99px}
.batch:not(.new) .sug{opacity:.82}
.fw{position:relative}
.fw .rm{position:absolute;right:6px;top:6px;padding:1px 7px;background:rgba(0,0,0,.6);border-color:transparent;opacity:.55;transition:opacity .15s}
.fw:hover .rm{opacity:1}
.fw .pin{position:absolute;left:6px;top:6px;padding:1px 7px;font-size:11px;background:rgba(255,179,64,.9);color:#000;border-color:transparent}
.fw .rtb{position:absolute;left:6px;top:6px;font-size:11px;font-weight:700;padding:1px 6px;border-radius:4px;background:rgba(197,140,255,.92);color:#000}
.fw .rtb.ok{background:#c58cff}
.fw .rtb+.pin{top:30px}
.rttag{display:inline-block;font-size:12px;font-weight:600;padding:2px 9px;border-radius:99px;border:1px solid #c58cff;color:#e3c8ff;margin-bottom:6px}
.rttag.done{background:rgba(197,140,255,.16)}
.qfbar{margin-top:10px}
.qfbar .qfnone{align-self:center}
#pk{position:fixed;inset:0;z-index:25;background:rgba(0,0,0,.7);display:none;align-items:center;justify-content:center}
#pk .pkbox{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px;width:min(1100px,94vw);max-height:86vh;display:flex;flex-direction:column;gap:10px}
#pk input{font:inherit;color:var(--text);background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:5px 8px;width:220px}
#pk .pkgrid{overflow:auto;display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:8px}
#pk .pkit{cursor:pointer;border:2px solid transparent;border-radius:6px;padding:3px}
#pk .pkit:hover{border-color:var(--pick)}
#pk .pkit img{width:100%;height:130px;object-fit:cover;border-radius:4px;display:block}
.bhd.more{justify-content:center;color:#555;font-size:11px}
.batch.cont{border-top:none!important;padding-top:0!important}
#more{text-align:center;padding:24px 0 40px}
.simgs figure[draggable="true"]{cursor:grab}
.simgs figure.dragging{opacity:.35}
.simgs figure.dropl{box-shadow:-3px 0 0 0 var(--pick)}
.simgs figure.dropr{box-shadow:3px 0 0 0 var(--pick)}
.sug{position:relative}
.sug.busy>*:not(.busyl){filter:blur(1px) brightness(.6);pointer-events:none}
.busyl{position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:8px;z-index:3;font-weight:600;text-align:center;padding:20px}
.spin{width:28px;height:28px;border:3px solid #555;border-top-color:var(--pick);border-radius:50%;animation:spin 1s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
#notices{position:fixed;right:16px;bottom:16px;z-index:40;display:flex;flex-direction:column;gap:8px;max-width:420px}
.notice{background:#2a2a2a;border:1px solid #444;border-radius:10px;padding:10px 12px;display:flex;gap:10px;align-items:center;box-shadow:0 8px 24px rgba(0,0,0,.5)}
.notice span{flex:1}
.sug.flash{animation:flash 1.6s ease-out}
@keyframes flash{0%{box-shadow:0 0 0 3px var(--pick)}100%{box-shadow:0 0 0 0 transparent}}
.tabs{position:sticky;top:0;z-index:12;background:rgba(18,18,18,.93);-webkit-backdrop-filter:blur(10px);backdrop-filter:blur(10px);padding-top:6px;align-items:center}
#tabst{margin-left:auto;display:flex;align-items:center;gap:6px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:40%}
.spin.sm{width:12px;height:12px;border-width:2px;display:inline-block}
.est{position:absolute;left:6px;bottom:6px;font-size:10px;font-weight:700;padding:1px 6px;border-radius:4px;color:#000}
.st-raw{background:#bdbdbd;color:#000}.st-editing{background:var(--edit);color:#000}.st-done{background:var(--pick);color:#05210e}
span.st-raw,span.st-editing,span.st-done{padding:0 5px;border-radius:3px;font-size:11px}
#ver,#crp{position:fixed;inset:0;z-index:26;background:rgba(0,0,0,.75);display:none;align-items:center;justify-content:center}
#crp{z-index:27}
.verbox{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px;width:min(1200px,96vw);max-height:92vh;overflow:auto;display:flex;flex-direction:column;gap:10px}
.verbox input{font:inherit;color:var(--text);background:var(--bg);border:1px solid var(--line);border-radius:5px;padding:2px 6px}
.vtable{display:grid;gap:10px;align-items:start}
.vh{font-weight:600;font-size:12px;display:flex;gap:6px;align-items:center}
.vm img{width:100%;border-radius:4px;display:block}
.vm{position:relative}.vidx{position:absolute;left:4px;top:4px;background:rgba(0,0,0,.6);border-radius:4px;padding:0 6px;font-weight:700}
.vc{position:relative;border-radius:5px;overflow:hidden;background:#000;cursor:pointer;max-height:320px;border:1px solid var(--line)}
.vc img{width:100%;height:100%;object-fit:contain;display:block}
.vcrop{position:absolute;inset:0;background-repeat:no-repeat}
.vc .vb{position:absolute;left:4px;bottom:4px;font-size:10px;background:rgba(0,0,0,.7);padding:1px 6px;border-radius:4px}
.vc.file .vb{background:var(--pick);color:#05210e;font-weight:700}
.vc.miss{display:flex;align-items:center;justify-content:center;text-align:center;color:var(--dim);font-size:12px;cursor:default;aspect-ratio:3/4}
.crpbox{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:12px;width:min(1100px,96vw);height:90vh;display:flex;flex-direction:column;gap:8px}
.crpstage{flex:1;min-height:0;position:relative;display:flex;align-items:center;justify-content:center;background:#000;border-radius:6px;overflow:hidden}
#crpimg{max-width:100%;max-height:100%;user-select:none;-webkit-user-drag:none}
#crpbox{position:absolute;border:2px solid #fff;box-shadow:0 0 0 9999px rgba(0,0,0,.55);cursor:move}
#crpbox i{position:absolute;right:-7px;bottom:-7px;width:14px;height:14px;background:#fff;border-radius:3px;cursor:nwse-resize}
.vcard{display:grid;grid-template-columns:minmax(280px,1fr) 1.3fr;gap:14px;background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:12px}
.vcform{display:flex;flex-direction:column;gap:6px}
.vcform .fl{display:grid;grid-template-columns:70px 1fr;gap:8px;align-items:start;font-size:12px;color:var(--dim)}
.vcform input:not([type=checkbox]),.vcform textarea,.vcform select{width:100%;font:inherit;font-size:13px;color:var(--text);background:var(--panel);border:1px solid var(--line);border-radius:5px;padding:4px 6px}
.vcprev #cprev{display:flex;gap:8px;align-items:flex-start;margin-top:6px}
.vcprev img{height:330px;border-radius:4px;box-shadow:0 2px 10px rgba(0,0,0,.5)}
@media (max-width:1000px){.vcard{grid-template-columns:1fr}}
.tplpanel{display:grid;grid-template-columns:minmax(320px,1fr) 1.2fr;gap:16px;background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px;margin-bottom:16px}
.tplchat{display:flex;flex-direction:column;gap:8px;min-width:0}
.tplchat .msgs{display:flex;flex-direction:column;gap:6px;max-height:320px;overflow:auto}
.msg{padding:7px 10px;border-radius:9px;max-width:92%;white-space:pre-wrap;line-height:1.45}
.msg.you{align-self:flex-end;background:#1f3a2a}
.msg.ai{align-self:flex-start;background:var(--panel2)}
.tplchat textarea{width:100%;font:inherit;color:var(--text);background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:8px;resize:vertical}
#tpljson{font:12px ui-monospace,Menlo,monospace}
.tplprev #tplimgs{display:flex;gap:8px;align-items:flex-start;margin-top:6px;flex-wrap:wrap}
.tplprev img{height:340px;border-radius:4px;box-shadow:0 2px 10px rgba(0,0,0,.5)}
@media (max-width:1000px){.tplpanel{grid-template-columns:1fr}}
.seg{display:inline-flex;border:1px solid var(--line);border-radius:8px;overflow:hidden}
.seg button{border:0;border-radius:0;margin:0}
.seg button.on{background:var(--pick);color:#05210e;font-weight:600}
.seg .n{opacity:.7;font-size:11px}
.ori{position:absolute;right:6px;bottom:6px;font-size:11px;font-weight:700;padding:1px 6px;border-radius:4px;background:#ff8a65;color:#000}
.pkit{position:relative}
.owarn{color:#ff8a65;font-size:12px;margin:4px 0}
.vcform .fl{grid-template-columns:96px 1fr}
.flab{display:flex;flex-wrap:wrap;gap:3px;align-items:center}
.regen{padding:0 5px;font-size:11px;line-height:16px}
.dtag{font-size:10px;color:#000;background:#ffd24d;border-radius:3px;padding:0 4px}
.vcform .draft{border-color:#ffd24d!important;background:rgba(255,210,77,.08)!important}
.vbanner{display:flex;gap:8px;align-items:center;padding:8px 10px;border-radius:8px;background:rgba(255,210,77,.12);color:#ffd24d;font-size:13px}
.vsum{margin:4px 0 6px;font-size:12px;color:var(--dim)}
.vsum b{color:var(--text);font-weight:600}
.warnc{color:#ff8a65}
.intent{font-size:17px;font-weight:600;margin-bottom:6px;line-height:1.4}
.modesw{display:inline-flex;gap:6px;align-items:center;margin-left:auto;padding:4px 12px;border:1px solid var(--line);border-radius:999px;font-size:13px;cursor:pointer;white-space:nowrap}
#pk .pkhd{grid-column:1/-1;font-weight:600;margin-top:6px;color:var(--dim)}
#pk .pkit.on{border-color:var(--pick)}
#pk .anfoot{display:flex;gap:10px;align-items:stretch;border-top:1px solid var(--line);padding-top:8px}
#pk #anprev{height:110px;border-radius:4px}
#pk textarea{width:100%;font:inherit;color:var(--text);background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:6px 8px;resize:vertical}
#pk .tebox input{width:100%}
#pk .tebox select{font:inherit;color:var(--text);background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:5px 8px;width:90px}
.lbkeys{opacity:.55;margin:-2px 0 6px;font-size:11px}
.phbar{margin:8px 0 4px;flex-wrap:wrap}
#phq{font:inherit;color:var(--text);background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:5px 8px;width:240px;margin-left:auto}
.phwrap{display:grid;grid-template-columns:210px minmax(0,1fr);gap:16px;align-items:start}
.phdirs{position:sticky;top:52px;max-height:calc(100vh - 68px);overflow:auto;display:flex;flex-direction:column;gap:2px;margin-top:10px}
.phdirs button{display:flex;align-items:center;gap:8px;width:100%;flex:none;min-height:40px;padding:3px 8px 3px 3px;background:none;border:1px solid transparent;border-radius:7px;text-align:left;color:var(--text);font-size:12px}
.phdirs button:first-child{padding-left:8px}
.phdirs button:hover{background:var(--panel)}
.phdirs button.on{background:var(--panel2);border-color:var(--pick)}
.phdirs button.none{opacity:.4}
.phdirs img{width:34px;height:34px;object-fit:cover;border-radius:4px;flex:none}
.phdn{flex:1;min-width:0;overflow:hidden;white-space:normal;overflow-wrap:anywhere;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;line-height:1.3}
.phdirs .n{color:var(--dim);font-size:11px;flex:none}
.phdk{padding:6px 8px;font-size:11px}
@media (max-width:820px){.phwrap{grid-template-columns:minmax(0,1fr);gap:4px}.phdirs{position:static;flex-direction:row;max-height:none;padding-bottom:6px}.phdirs button{width:170px}.phdk{display:none}}
.phhd{margin:16px 0 6px;font-weight:600}
.phgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:6px}
.phit{position:relative;cursor:pointer;border-radius:6px;overflow:hidden;background:#000;aspect-ratio:1}
.phit img{width:100%;height:100%;object-fit:cover;display:block;transition:opacity .15s}
.phit:hover img{opacity:.85}
.phtags{position:absolute;left:4px;bottom:4px;right:4px;display:flex;gap:3px;flex-wrap:wrap}
.phtags span{font-size:10px;font-weight:700;padding:0 5px;border-radius:3px;background:rgba(0,0,0,.7);color:#fff;line-height:16px}
.phtags .pk{background:var(--pick);color:#05210e}
.phtags .rj{background:#ff6b6b;color:#000}
.phtags .dn{background:#5ab0ff;color:#001}
.phtags .ed{background:var(--edit);color:#000}
.phit .stk{position:absolute;right:4px;top:4px;font-size:11px;font-weight:700;padding:1px 6px;border-radius:4px;background:rgba(0,0,0,.75);color:#fff}
#phsel{white-space:nowrap;width:max-content;max-width:96vw;box-sizing:border-box;position:fixed;left:50%;transform:translateX(-50%);bottom:18px;z-index:22;display:none;gap:10px;align-items:center;background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:8px 12px;box-shadow:0 8px 30px rgba(0,0,0,.5)}
#pk .stkbox{width:min(1200px,96vw);max-height:92vh}
.stkgrid{overflow:auto;display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:10px}
.stkit{border:2px solid transparent;border-radius:8px;padding:4px}
.stkit.rep{border-color:#ffd24d}
.stkit img{width:100%;height:240px;object-fit:contain;background:#000;border-radius:4px;cursor:zoom-in;display:block}
.stkbar{display:flex;gap:6px;align-items:center;margin:6px 0 2px;flex-wrap:wrap}
.stkrep{color:#ffd24d}
.stkbar button.on{background:var(--pick);color:#05210e;border-color:var(--pick)}
.kwbox{display:inline-flex;gap:6px;align-items:center}
#rollq{font:inherit;color:var(--text);background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:5px 8px;width:220px}
#rt{position:fixed;inset:0;z-index:24;background:rgba(0,0,0,.8);display:none;align-items:center;justify-content:center}
.rtbox{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:12px 14px;width:min(1500px,97vw);height:95vh;display:flex;flex-direction:column;gap:8px}
.rtmain{flex:1;min-height:0;display:grid;grid-template-columns:minmax(0,1fr) 380px;gap:14px}
.rtleft{display:flex;flex-direction:column;min-height:0;min-width:0;gap:8px}
.rtview{position:relative;flex:1;min-height:0;display:flex;align-items:center;justify-content:center;background:#0c0c0c;border-radius:8px;overflow:hidden}
.rtview>img{max-width:100%;max-height:100%;object-fit:contain;display:block;-webkit-user-drag:none;user-select:none}
#rtbig{cursor:pointer}
.rtview.cmp{gap:6px;padding:0 6px}
.rtview.cmp>figure{margin:0;position:relative;flex:1 1 0;min-width:0;height:100%;display:flex;align-items:center;justify-content:center}
.rtview.cmp>figure>img{max-width:100%;max-height:100%;object-fit:contain;display:block;user-select:none;-webkit-user-drag:none}
.rtview.cmp #rtbig{cursor:default}
.rtvbtns{position:absolute;right:10px;bottom:10px;display:flex;gap:6px;z-index:2}
.rtvbtns button{background:rgba(0,0,0,.66);border-color:rgba(255,255,255,.28);font-size:12px;padding:3px 10px}
.rtvbtns button.on{background:#c58cff;color:#000;border-color:#c58cff}
.rtlab{position:absolute;left:10px;top:10px;font-size:12px;font-weight:600;padding:2px 9px;border-radius:5px;background:rgba(0,0,0,.7);color:#fff}
.rtwait{position:absolute;inset:0;z-index:3;display:flex;flex-direction:column;gap:10px;align-items:center;justify-content:center;background:rgba(0,0,0,.62);text-align:center;padding:20px}
.rtstrip{display:flex;gap:6px;overflow-x:auto;flex:none;justify-content:center}
.rtstrip button{position:relative;padding:0;border:2px solid transparent;border-radius:6px;background:#000;height:78px;flex:none;overflow:hidden}
.rtstrip button.on{border-color:var(--text)}
.rtstrip img{height:100%;display:block}
.rtstrip .ok{position:absolute;right:3px;bottom:3px;font-size:10px;font-weight:700;padding:0 5px;border-radius:4px;background:var(--pick);color:#05210e}
.rtkeys{text-align:center;font-size:11px;opacity:.6}
.rtside{display:flex;flex-direction:column;gap:9px;min-height:0;overflow:auto;padding-right:2px}
.rtside>*{flex:none}
.rtdirs{display:flex;flex-direction:column;gap:5px;max-height:38vh;overflow:auto}
.rtdirs button{display:flex;gap:9px;align-items:center;text-align:left;white-space:normal;padding:5px;border-radius:8px;line-height:1.35}
.rtdirs button.on{border-color:var(--pick);background:var(--panel2)}
.rtdirs img{width:62px;height:62px;object-fit:cover;border-radius:5px;flex:none}
.rtnote{font-size:13px;line-height:1.5}
.rtremark{font-size:12px;line-height:1.5;color:var(--edit)}
.rtside .rtchat{flex:1 1 90px;min-height:70px;overflow:auto;display:flex;flex-direction:column;gap:6px}
#rtmsg{width:100%;box-sizing:border-box;font:inherit;color:var(--text);background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:7px 9px;resize:vertical}
.rtdone{display:flex;gap:6px;flex-wrap:wrap;border-top:1px solid var(--line);padding-top:9px}
@media (max-width:900px){.rtbox{height:97vh;overflow:auto}.rtmain{grid-template-columns:minmax(0,1fr);flex:none}.rtview{height:52vh;flex:none}.rtside{overflow:visible}}
</style></head><body><div id="app"></div><div class="toast" id="toast"></div>
<script>
const $=(s,e=document)=>e.querySelector(s);
const app=$('#app');
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function api(p,body){const r=await fetch(p,body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{});const j=await r.json();if(!r.ok)throw new Error(j.error||r.statusText);return j;}
let tt;function toast(m,ms=2600){const t=$('#toast');t.textContent=m;t.classList.add('show');clearTimeout(tt);tt=setTimeout(()=>t.classList.remove('show'),ms);}
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
const STATUS={cull:'To cull',picking:'Picked – copy',editing:'Editing',exporting:'Exporting',done:'Done'};
let view='dash',dashFilter='active';
function route(){
  {const ps=$('#phsel');if(ps)ps.style.display='none';}
  const od=app.querySelector('.dash');  // leaving a page: remember where you were
  if(od&&view==='project'&&PRJ)saveScroll(PRJ.name,PTAB,od.scrollTop);else if(od&&view==='dash'){try{sessionStorage.setItem('pf_dashy',od.scrollTop);}catch(e){}}
  const h=decodeURIComponent(location.hash.slice(1));if(h.startsWith('/shoot/')){const j=JUMP;JUMP=null;openShoot(h.slice(7),j);}else if(h.startsWith('/project/'))openProject(h.slice(9));else openDash();}
let FEED={name:null,batches:[]};
function feedCount(){return FEED.batches.reduce((a,b)=>a+b.sets.length,0);}
function buildFeed(name,roll){
  const out=[];
  (roll||[]).forEach(x=>{const k=x.batch||0,last=out[out.length-1];
    if(last&&last.n===k)last.sets.push(x);else out.push({n:k,t:(x.bt||x.time||0)*1000,via:x.via||'top',sets:[x]});});
  FEED={name,batches:out};
}
window.addEventListener('hashchange',route);

/* ------------------------------------------------ dashboard */
async function openDash(){
  const wasHere=view==='dash',od=app.querySelector('.dash'),keepY=wasHere&&od?od.scrollTop:+(sessionStorage.getItem('pf_dashy')||0);
  view='dash';
  let d;try{d=await api('/api/shoots');}catch(e){app.innerHTML='<div class="wrap">'+esc(e.message)+'</div>';return;}
  const sh=d.shoots,sum=(f)=>sh.reduce((a,s)=>a+f(s),0);
  const nCull=sh.filter(s=>s.status==='cull').length;
  const filters=[['active','In progress'],['cull','To cull'],['picking','Picked – copy'],['editing','Editing'],['exporting','Exporting'],['done','Done'],['all','All']];
  const list=sh.filter(s=>dashFilter==='all'||(dashFilter==='active'?s.status!=='done':s.status===dashFilter));
  const cnt=k=>k==='all'?sh.length:k==='active'?sh.filter(s=>s.status!=='done').length:sh.filter(s=>s.status===k).length;
  app.innerHTML=`<div class="dash"><div class="wrap">
   <h1>PhotoFlow</h1><div class="root">${esc(d.root)}</div>
   <div class="totals">
    <div class="tot"><b>${nCull}</b><span>shoots to cull</span></div>
    <div class="tot"><b>${sum(s=>s.pending)}</b><span>picks not yet copied to Working</span></div>
    <div class="tot"><b>${sum(s=>s.status==='done'?0:s.to_edit)}</b><span>photos waiting to edit</span></div>
    <div class="tot"><b>${sum(s=>s.status==='done'?0:s.to_export)}</b><span>edited, not exported</span></div>
   </div>
   <div id="card" class="sub" style="margin:-6px 0 14px;display:flex;gap:10px;align-items:center"></div>
   <div id="projs" class="projs"></div>
   <div class="bar-row"><div class="seg" id="df">${filters.map(([k,l])=>`<button data-f="${k}" class="${dashFilter===k?'on':''}">${l} <span class="sub">${cnt(k)}</span></button>`).join('')}</div>
   <div class="legend"><span><i style="background:var(--exp)"></i>Exported</span><span><i style="background:var(--edit)"></i>Edited</span><span><i style="background:#cfcfcf"></i>In Working</span><span><i style="background:var(--pick)"></i>Picked</span></div></div>
   <div class="rows">${list.map(row).join('')||'<div class="sub" style="padding:20px 8px">Nothing here.</div>'}</div>
  </div></div>`;
  cardStatus();
  projStrip();
  $('#df').onclick=e=>{const b=e.target.closest('button');if(b){dashFilter=b.dataset.f;openDash();}};
  app.querySelectorAll('.row').forEach(r=>r.onclick=e=>{
    const b=e.target.closest('button');
    if(b){e.stopPropagation();api('/api/reveal',{shoot:r.dataset.n,which:b.dataset.w}).catch(err=>toast(err.message));return;}
    location.hash='#/shoot/'+encodeURIComponent(r.dataset.n);});
  const dd=app.querySelector('.dash');if(dd){dd.scrollTop=keepY;dd.addEventListener('scroll',()=>{try{sessionStorage.setItem('pf_dashy',dd.scrollTop);}catch(e){}},{passive:true});}
}
let cardTimer;
async function cardStatus(){
  clearTimeout(cardTimer);const el=$('#card');if(!el||view!=='dash')return;
  let c;try{c=await api('/api/card');}catch(e){return;}
  const was=el.dataset.run==='1';el.dataset.run=c.running?'1':'';
  let h='';
  if(c.running)h=`Importing from ${esc(c.source)}… ${c.done}/${c.total}`;
  else{h=c.cards.length?`Sony card: ${c.cards.map(esc).join(', ')} <button id="cardgo">Import from card</button>`:'No Sony camera card inserted';
    if(c.message&&c.time&&Date.now()/1000-c.time<3600)h+=` <span>· ${esc(c.message)}</span>`;}
  el.innerHTML=h;
  const b=$('#cardgo');if(b)b.onclick=()=>api('/api/card-import',{}).then(()=>setTimeout(cardStatus,500)).catch(e=>toast(e.message));
  if(was&&!c.running){openDash();return;}
  cardTimer=setTimeout(cardStatus,c.running?1000:4000);
}
/* ------------------------------------------------ projects */
function pmenu(e,title,items){
  e.preventDefault();let m=$('#pm');if(!m){m=document.createElement('div');m.id='pm';document.body.appendChild(m);
    document.addEventListener('mousedown',ev=>{if(!ev.target.closest('#pm'))m.style.display='none';});
    document.addEventListener('scroll',()=>{m.style.display='none';},true);}
  m.innerHTML=(title?`<div class="hd">${esc(title)}</div>`:'')+items.map((it,i)=>it?`<div class="it" data-i="${i}"><span>${esc(it[0])}</span></div>`:'<div class="sep"></div>').join('');
  m.style.display='block';
  m.style.left=Math.min(e.clientX,innerWidth-m.offsetWidth-8)+'px';m.style.top=Math.min(e.clientY,innerHeight-m.offsetHeight-8)+'px';
  m.onclick=ev=>{const it=ev.target.closest('.it');if(!it)return;m.style.display='none';items[+it.dataset.i][1]();};
}
async function openItems(shoot,stem){
  const list=await apps();let f={};try{f=await api(`/api/files?shoot=${encodeURIComponent(shoot)}&stem=${encodeURIComponent(stem)}`);}catch(e){}
  const def=lastApp(list),go=(app,which)=>api('/api/open',{shoot,stem,app:app.path||app,which}).then(r=>toast(`Opening ${r.path.split('/').pop()}${app.name?' in '+app.name:''}`)).catch(e=>toast(e.message));
  const items=(def?[def,...list.filter(a=>a!==def)]:list).map(a=>[`Open in ${a.name}`+(f.working?'':' (original)'),()=>go(a,'auto')]);
  if(!list.length)items.push(['Open with default app',()=>go('default','auto')]);
  if(f.edited)items.push([`Continue editing ${f.edited.split('/').pop()}`,()=>go(def||'default','edited')]);
  items.push(['Show in Finder',()=>go('finder','auto')]);
  return items;
}
function askLink(cur){const v=prompt('小红书 link (optional) – paste the link or the whole share text.\nPhotos with the same link are grouped into one post.',cur||'');return v===null?null:v.trim();}
function postPhotos(project,ids,done){const url=askLink();if(url===null)return;
  api('/api/project',{name:project,photos:ids,url}).then(()=>{toast('Marked as posted');done&&done();}).catch(e=>toast(e.message));}
let JUMP=null,aiTimer;
async function projStrip(){
  const el=$('#projs');if(!el)return;
  let d;try{d=await api('/api/projects');}catch(e){return;}
  el.innerHTML=d.projects.map(p=>`<button data-p="${esc(p.name)}">📍 ${esc(p.name)} <span class="sub">${p.ideas} ideas · ${p.posted} posted</span></button>`).join('')+'<button id="pnew" class="sub">+ Project</button>';
  el.querySelectorAll('[data-p]').forEach(b=>b.onclick=()=>location.hash='#/project/'+encodeURIComponent(b.dataset.p));
  $('#pnew').onclick=async()=>{const n=prompt('Project name');if(!n)return;const k=prompt('Folder keywords (comma separated)','')||'';
    try{const r=await api('/api/project-new',{name:n,keywords:k.split(/[,，、]/)});location.hash='#/project/'+encodeURIComponent(r.name);}catch(e){toast(e.message);}};
}
const pthumb=(p,size='thumb')=>`/img?shoot=${encodeURIComponent(p.shoot)}&stem=${encodeURIComponent(p.stem)}&size=${size}`;
async function openProject(name){
  const od=view==='project'&&PRJ&&PRJ.name===name?app.querySelector('.dash'):null,keep=od?{t:PTAB,y:od.scrollTop}:null;  // re-draw after an action: stay where you are
  view='project';clearTimeout(aiTimer);
  let P;try{P=await api('/api/project?name='+encodeURIComponent(name));}catch(e){toast(e.message);location.hash='#/';return;}
  PRJ=P;AUTHOR=P.mode==='author';
  const c=P.counts;
  const area=P.area?`GPS area ${P.area[0]}–${P.area[1]}N, ${P.area[2]}–${P.area[3]}E`:'no GPS area';
  const sh=P.shoots.map(s=>`<div class="prow"><span class="nm">${esc(s.name)}</span>
     <span class="sub">${s.photos} photos · ${s.match==='excluded'?'removed by you':s.match==='manual'?'added by you':s.match==='keyword'?'keyword':'GPS only'}${s.gps_in?` · ${s.gps_in} GPS in area`:''}${s.gps_out?` · ${s.gps_out} GPS outside`:''}</span>
     <button data-s="${esc(s.name)}" data-m="${s.match==='excluded'?'reset':'exclude'}">${s.match==='excluded'?'Undo':'Remove'}</button></div>`).join('');
  app.innerHTML=`<div class="dash"><div class="wrap">
   <div style="display:flex;gap:10px;align-items:center"><button onclick="location.hash='#/'">← All shoots</button><h1>📍 ${esc(P.name)}</h1>
     <label class="modesw" title="Each post starts from one photo you choose and one sentence; scores and AI grouping are hidden"><input type="checkbox" id="authmode" ${AUTHOR?'checked':''}> ✍️ 作者模式</label></div>
   <div class="root">${esc(P.brief)}</div>
   <div class="totals">
    <div class="tot"><b>${c.pool}</b><span>unposted photos (${c.picked} picked)</span></div>
    <div class="tot"><b>${c.scored}<span class="sub" style="font-size:14px"> / ${c.pool}</span></b><span>analysed by AI (kept – never re-analysed)</span></div>
    <div class="tot"><b>${P.suggestions.filter(x=>x.status==='queued').length}</b><span>sets to edit &amp; post</span></div>
    <div class="tot"><b>${c.posted}</b><span>posts published</span></div>
   </div>
   <div class="bar-row">
    ${AUTHOR?'<button id="authnew" class="primary">✍️ 新的一篇 · 从一张照片开始</button>':''}<button id="aigo" ${AUTHOR?'style="display:none"':''} title="AI looks at a random batch of good photos and builds new sets">🧠 AI 重新配组</button>
    <button id="aibatch" ${AUTHOR?'style="display:none"':''} title="Keep running 🧠 AI 重新配组 until this 5-hour Claude limit is used up (or you stop it)">🔋 用完剩余额度</button><button id="aistop" style="display:none" title="Stop the AI job that is running now">⏹ 立刻停下</button><span id="usage" class="sub"></span>
    <button id="aian" ${AUTHOR?'style="display:none"':''} ${c.pool-c.scored?'':'disabled'}>🔍 Analyse more photos (${Math.min(P.batch_max,c.pool-c.scored)} of ${c.pool-c.scored} left)</button><span id="aist" class="sub"></span></div>
   ${AUTHOR?'<div class="sub" style="margin-top:6px">✍️ 作者模式：每一篇从你选的一张照片和一句你想说的话开始，其余照片由你来挑。分数和 AI 配组都藏起来了；AI 只在你需要时帮你找照片，或者写机位、时间、交通这些信息。🎲 灵感 = 随手翻翻你忘掉的照片。</div>':''}
   <div class="sub" style="margin-top:6px${AUTHOR?';display:none':''}">🎲 摇一摇: just scroll down – more sets load by themselves, built on this Mac from the saved analysis (no AI, no cost). 👍 saves a set and teaches it what you like; 👎 never shows that combination again. ✍️ asks AI for a caption only for sets you keep.${P.runs.length?'<br>Recent AI runs: '+P.runs.map(r=>`${new Date(r.time*1000).toLocaleDateString()} ${r.mode||'suggest'}${r.scored?' '+r.scored+' new':''} · $${(r.cost||0).toFixed(2)}`).join(' · '):''}</div>
   <div class="tabs" id="ptabs">
    <button data-t="roll">${rollLabel()}</button>
    <button data-t="photos">📷 全部照片 <span class="n">${c.photos}</span></button>
    <button data-t="queued">✅ 待修图发布 <span class="n">${P.suggestions.filter(x=>x.status==='queued').length}</span></button>
    <button data-t="ready">🖼 成图 <span class="n">${P.suggestions.filter(x=>x.status==='ready').length}</span></button>
    <button data-t="ai" ${AUTHOR?'style="display:none"':''}>🧠 AI 推荐 <span class="n">${P.suggestions.filter(x=>x.status!=='queued'&&x.status!=='ready').length}</span></button>
    <button data-t="posted">📮 Posted <span class="n">${P.posted.length}</span></button>
    <button data-t="trash">🗑 回收站 <span class="n">${P.trash.length}</span></button>
    <button data-t="settings">⚙️ 设置</button>
    <span id="tabst" class="sub"></span>
   </div>
   <div class="pane" data-p="roll">
   <div class="bar-row"><span class="seg" id="poolsel"><button data-pool="picked" class="${P.pool==='picked'?'on':''}">只摇 Pick 过的 <span class="n">${c.shuffle_picked}</span></button><button data-pool="all" class="${P.pool!=='picked'?'on':''}">全部 <span class="n">${c.shuffle_all}</span></button></span>
    <span class="kwbox"><input id="rollq" value="${esc(P.roll_q||'')}" placeholder="🔎 关键词：阴天、剪影、富士山…" title="Only photos whose AI description or tags mention it (related words count too). Enter to shuffle."
      >${P.roll_q?`<span class="sub" title="${esc((P.roll_q_terms||[]).join(' · '))}">${c.roll_q_n} 张符合</span><button id="rollqx" title="清空关键词">✕</button>`:''}</span>
    <button id="clearroll" class="sub" style="margin-left:auto" title="Remove all shuffled sets from this page">🧹 清空摇过的</button></div>
   <div id="hint"></div>
   <div id="rollbox" class="sugs"></div>
   </div>
   <div class="pane" data-p="photos">
   <div id="phbar" class="bar-row phbar"></div>
   <div class="phwrap"><nav id="phdirs" class="phdirs" aria-label="文件夹"></nav><div id="phgrid"></div></div>
   </div>
   <div class="pane" data-p="queued">
   <div class="sub">Sets you're happy with. Their photos are left out of 🎲 and AI regrouping until you post them or move the set out.</div>
   <div id="qfbar" class="bar-row qfbar"></div>
   <div id="sugs" class="sugs">${P.suggestions.filter(x=>x.status==='queued').map(s=>sug(s,'queued')).join('')||'<div class="sub" style="padding:8px 0">Nothing here yet – 🎲 and press ✅ on a set you like.</div>'}</div>
   </div>
   <div class="pane" data-p="ready">
   <div class="sub">Finished sets. Open 🛠 版本与导出 to check each platform’s version (your own crops or auto crops of the master) and export them to 05_Distribute.</div>
   <div id="readybox" class="sugs">${P.suggestions.filter(x=>x.status==='ready').map(s=>sug(s,'ready')).join('')||'<div class="sub" style="padding:8px 0">Nothing here yet – when a set in ✅ 待修图发布 is edited, press 🖼 进入成图.</div>'}</div>
   </div>
   <div class="pane" data-p="ai">
   <div class="sub">Sets from 🧠 AI 重新配组. ✅ moves a set to 待修图发布.</div>
   <div id="aisugs" class="sugs">${P.suggestions.filter(x=>x.status!=='queued'&&x.status!=='ready').map(s=>sug(s,'ai')).join('')||'<div class="sub" style="padding:8px 0">No AI suggestions – press 🧠 AI 重新配组.</div>'}</div>
   </div>
   <div class="pane" data-p="trash">
   <div class="sub">Sets you removed. Sets made or captioned by AI (they cost tokens) are kept here forever – restore them any time.</div>
   <div id="trashbox" class="sugs">${P.trash.map(s=>sug(s,'trash')).join('')||'<div class="sub" style="padding:8px 0">The bin is empty.</div>'}</div>
   </div>
   <div class="pane" data-p="posted">
   ${statsPane(P)}
   ${matchPane(P)}
   <div>${P.posted.map(x=>`<div class="prow"><span class="nm">${x.url?`<a href="${esc(x.url)}" target="_blank" rel="noopener">${esc(x.title||'小红书 post')} ↗</a>`:esc(x.title||'(untitled)')}</span><span class="sub"${x.auto?' title="导入数据表格时按标题自动标记的，不对就点 Undo"':''}>${x.auto?'🔗 自动 · ':x.note?'📈 · ':''}${x.note?esc(x.note.slice(0,10)):new Date(x.time*1000).toLocaleDateString()} · ${x.photos.length} photo${x.photos.length>1?'s':''}${x.url?'':' · no link'}</span><span class="pth">${x.photos.map(id=>{const [s,t]=id.split('|');return `<img data-pid="${esc(id)}" title="${esc(t)} · right-click for more" src="${pthumb({shoot:s,stem:t})}">`;}).join('')}</span><button data-l="${x.time}">${x.url?'Edit link':'Add link'}</button><button data-u="${x.time}" style="margin-left:0">Undo</button></div>`).join('')||'<div class="sub">Nothing marked as posted yet. Right-click a photo (here or while culling) to mark it.</div>'}</div>
   </div>
   <div class="pane" data-p="settings">
   <div id="tplpanel" class="tplpanel"></div>
   <details class="rules" open><summary>⚙️ 分组 &amp; 修图规则 · Rules <span class="sub">${P.set_min===P.set_max?P.set_min:P.set_min+'–'+P.set_max} photos per set${P.context?' · series context':''}${P.group_prompt?' · grouping prompt':''}</span></summary>
    <div class="sub" style="margin:6px 0">Tell the AI how to group this project – themes, what to avoid, order, mood… It is used when analysing photos, 🧠 regrouping and ✍️ captions. 🎲 shuffle (no AI) only uses the number of photos.</div>
    <div style="margin:4px 0 2px;font-weight:600">📘 系列资料 · Series context</div>
    <div class="sub" style="margin-bottom:4px">Posting rules, past posts, story style… Used by 🧠 regrouping and ✍️ captions (not by photo analysis, to keep that cheap).</div>
    <textarea id="ctx" rows="6" placeholder="Paste your series notes here (Markdown is fine)">${esc(P.context||'')}</textarea>
    <div style="margin:10px 0 2px;font-weight:600">🧩 分组说明 · Grouping prompt</div>
    <textarea id="gp" rows="4" placeholder="例：每组以一张有人物的照片开头；同一组最好是同一天拍的；尽量把江之岛灯塔和富士山分开成不同组；不要用自拍；色调要统一……">${esc(P.group_prompt||'')}</textarea>
    <div style="margin-top:10px;font-weight:600">✎ 修图建议规则 · Editing advice</div>
    <div class="sub" style="margin:4px 0">Which editor you use and how the AI should write editing tips (tool names, language, numbers). Default: Pixelmator Pro, English UI.</div>
    <textarea id="ep" rows="7">${esc(P.edit_prompt||'')}</textarea>
    <div class="bar-row" style="margin-top:6px">Photos per set: <select id="smin">${[2,3,4,5,6,7,8,9].map(n=>`<option ${n===P.set_min?'selected':''}>${n}</option>`).join('')}</select> to
     <select id="smax">${[2,3,4,5,6,7,8,9].map(n=>`<option ${n===P.set_max?'selected':''}>${n}</option>`).join('')}</select>
     <button id="gpsave" class="primary">Save rules</button><button id="epreset" title="Restore the Pixelmator Pro (English) editing rules">Reset editing rules</button></div>
   </details>
   <h2>Shoots in this project</h2>
   <div class="sub" style="margin-bottom:6px">A photo with GPS is included only if it was taken inside the area (${area}). Photos without GPS follow their shoot: keyword match (${P.keywords.map(esc).join('、')}) or added by you.</div>
   <div>${sh}</div>
   <div class="bar-row" style="margin-top:10px"><select id="addsh"><option value="">Add a shoot…</option>${P.other_shoots.map(s=>`<option>${esc(s)}</option>`).join('')}</select>
    <button id="kw">Edit keywords</button><button id="br">Edit project description</button></div>
   </div>
  </div></div>`;
  const upd=b=>api('/api/project',Object.assign({name:P.name},b)).then(()=>openProject(P.name)).catch(e=>toast(e.message));
  PUPD=upd;
  app.querySelectorAll('[data-s]').forEach(b=>b.onclick=()=>upd({shoot:b.dataset.s,mode:b.dataset.m}));
  app.querySelectorAll('[data-u]').forEach(b=>b.onclick=()=>upd({unpost:+b.dataset.u}));
  app.querySelectorAll('[data-l]').forEach(b=>b.onclick=()=>{const x=P.posted.find(y=>y.time==b.dataset.l);const url=askLink(x&&x.url);
    if(url===null)return;const t=prompt('Post title (optional)',x&&x.title||'');upd({set_url:+b.dataset.l,url,title:t===null?undefined:t});});
  app.querySelectorAll('img[data-pid]').forEach(im=>im.oncontextmenu=async e=>{e.preventDefault();const [sh,st]=im.dataset.pid.split('|');const oi=await openItems(sh,st);
    pmenu(e,st,[...oi,null,['Unmark as posted',()=>upd({unpost_photo:im.dataset.pid})],
    ['Open in shoot',()=>{JUMP=st;location.hash='#/shoot/'+encodeURIComponent(sh);}]]);});
  $('#addsh').onchange=e=>e.target.value&&upd({shoot:e.target.value,mode:'include'});
  $('#kw').onclick=()=>{const k=prompt('Folder keywords (comma separated)',P.keywords.join(', '));if(k!=null)upd({keywords:k.split(/[,，、]/)});};
  bindStats(P);
  $('#gpsave').onclick=()=>{const lo=+$('#smin').value,hi=Math.max(lo,+$('#smax').value);
    api('/api/project',{name:P.name,context:$('#ctx').value,group_prompt:$('#gp').value,edit_prompt:$('#ep').value,set_min:lo,set_max:hi}).then(()=>{toast('Rules saved');openProject(P.name);}).catch(e=>toast(e.message));};
  $('#epreset').onclick=()=>{if(confirm('Replace the editing rules with the Pixelmator Pro (English) default?'))
    api('/api/project',{name:P.name,edit_prompt:'__default__'}).then(()=>{toast('Editing rules reset');openProject(P.name);}).catch(e=>toast(e.message));};
  $('#br').onclick=()=>{const k=prompt('What is this project about? (the AI reads this)',P.brief);if(k!=null)upd({brief:k});};
  bindCards($('#sugs'));if($('#aisugs'))bindCards($('#aisugs'));bindCards($('#trashbox'));bindCards($('#readybox'));watchQF();
  $('#ptabs').onclick=e=>{const b=e.target.closest('[data-t]');if(b)setTab(b.dataset.t);};
  if(AUTHOR&&PTAB==='ai')PTAB='queued';
  setTab(PTAB);
  const an=$('#authnew');if(an)an.onclick=()=>authorNew();
  $('#authmode').onchange=e=>{const on=e.target.checked;api('/api/project',{name:P.name,mode:on?'author':'factory'})
    .then(()=>{if(on&&PTAB==='ai')PTAB='queued';return openProject(P.name);}).then(()=>toast(on?'✍️ 作者模式':'作者模式 off')).catch(er=>toast(er.message));};
  buildFeed(P.name,P.roll);renderFeed();
  const dash=app.querySelector('.dash');
  let st=0;dash.addEventListener('scroll',()=>{clearTimeout(st);const t=PTAB,y=dash.scrollTop;st=setTimeout(()=>saveScroll(P.name,t,y),150);},{passive:true});
  if(keep&&keep.t===PTAB)dash.scrollTop=keep.y;
  else if(!JUMPSET){const y=savedScroll(P.name,PTAB);if(y!=null)dash.scrollTop=y;}
  const setKw=v=>{v=v.trim();if(v===(P.roll_q||''))return;
    api('/api/project',{name:P.name,roll_q:v}).then(()=>{
      const clear=feedCount()&&confirm(`${v?`之后只摇描述里提到「${v}」的照片。`:'清空了关键词，之后摇全部照片。'}\n要不要清空现在页面上摇过的组，马上按新的范围重新摇？\n（✅ 待修图发布 不受影响）`);
      return clear?api('/api/project',{name:P.name,clear_roll:1}).then(()=>{try{localStorage.removeItem('pf_scroll_'+P.name+'_roll');localStorage.removeItem('pf_rollscroll_'+P.name);}catch(e){}}):null;})
    .then(()=>openProject(P.name)).catch(e=>toast(e.message));};
  {const kq=$('#rollq');if(kq){kq.onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();setKw(kq.value);}};kq.onchange=()=>setKw(kq.value);}
   const kx=$('#rollqx');if(kx)kx.onclick=()=>setKw('');}
  app.querySelectorAll('#poolsel [data-pool]').forEach(b=>b.onclick=()=>{const v=b.dataset.pool;if(v===(P.pool||'all'))return;
    api('/api/project',{name:P.name,pool:v}).then(()=>{
      const clear=feedCount()&&confirm(`${v==='picked'?'之后只摇 Pick 过的照片。':'之后摇全部照片（Pick + 未标记）。'}\n要不要清空现在页面上摇过的组，马上按新的范围重新摇？\n（✅ 待修图发布 不受影响）`);
      return clear?api('/api/project',{name:P.name,clear_roll:1}).then(()=>{try{localStorage.removeItem('pf_rollscroll_'+P.name);}catch(e){}}):null;})
    .then(()=>openProject(P.name)).catch(e=>toast(e.message));});
  $('#clearroll').onclick=()=>{if(!feedCount())return;if(confirm('Clear all shuffled sets from this page? (✅ 待修图发布 sets are not affected)'))
    api('/api/project',{name:P.name,clear_roll:1}).then(()=>{FEED.batches=[];try{localStorage.removeItem('pf_rollscroll_'+P.name);}catch(e){}renderFeed();toast('Cleared');}).catch(e=>toast(e.message));};
  $('#aigo').onclick=()=>{if(confirm('AI 重新配组 uses tokens (roughly $0.1–0.3).'+(P.pool==='picked'?'\nOnly picked photos are used (🎲 filter).':'')+' Continue?'))api('/api/ai-suggest',{name:P.name}).then(a=>{watchJob(a);aiPoll();toast('🧠 AI 重新配组开始了 – 好了会通知你，新的组在 🧠 AI 推荐',4000);}).catch(e=>toast(e.message));};
  const ab=$('#aibatch');if(ab)ab.onclick=()=>batchDialog(P);
  const sp=$('#aistop');if(sp)sp.onclick=()=>api('/api/ai-stop',{}).then(()=>{toast('⏹ 已停下');aiPoll();}).catch(e=>toast(e.message));
  api('/api/usage?age=120').then(showUsage).catch(()=>{});
  $('#aian').onclick=()=>api('/api/ai-suggest',{name:P.name,mode:'analyze'}).then(a=>{watchJob(a);aiPoll();}).catch(e=>toast(e.message));
  aiPoll(true);
  markBusy();
  if(JUMPSET&&JUMPSET.project===P.name){const j=JUMPSET;JUMPSET=null;setTimeout(()=>goToSet(j),100);}
}
let ROLLN=10,MORE_BUSY=false,MORE_OBS=null;
let PRJ=null,PUPD=null,PTAB=(()=>{try{return localStorage.getItem('pf_ptab')||'roll';}catch(e){return 'roll';}})();
const scrollKey=(n,t)=>'pf_scroll_'+n+'_'+t;
function saveScroll(n,t,y){try{localStorage.setItem(scrollKey(n,t),Math.round(y));}catch(e){}}
function savedScroll(n,t){try{const v=localStorage.getItem(scrollKey(n,t))??(t==='roll'?localStorage.getItem('pf_rollscroll_'+n):null);return v==null?null:+v;}catch(e){return null;}}
function setTab(t){const prev=PTAB,d=app.querySelector('.dash'),y=d?d.scrollTop:0;if(PRJ&&d&&prev!==t)saveScroll(PRJ.name,prev,y);
  PTAB=t;try{localStorage.setItem('pf_ptab',t);}catch(e){}
  app.querySelectorAll('#ptabs [data-t]').forEach(b=>b.classList.toggle('on',b.dataset.t===t));
  app.querySelectorAll('.pane').forEach(p=>p.style.display=p.dataset.p===t?'':'none');
  if(PRJ&&d&&prev!==t){  // each tab comes back where you left it; first visit: tab bar stays at the top
    const s=savedScroll(PRJ.name,t),tb=$('#ptabs'),top=tb&&tb.previousElementSibling?tb.previousElementSibling.getBoundingClientRect().bottom-d.getBoundingClientRect().top+y:0;
    d.scrollTop=s!=null?s:(y>top?top:y);}
  if(t==='settings')loadTemplatePanel();
  if(t==='photos')loadPhotos();else{const ps=$('#phsel');if(ps)ps.style.display='none';}
  if(t==='roll')setTimeout(()=>{const el=$('#more'),root=app.querySelector('.dash');if(el&&root&&el.getBoundingClientRect().top<root.clientHeight+1600)loadMore();},0);}
function batchHTML(b,i){
  const head=i===0?'':`<div class="bhd more">· · · ${new Date(b.t).toLocaleString([], {month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit'})}</div>`;
  return `<div class="batch cont">${head}
     ${b.sets.length?b.sets.map(s=>sug(s,'roll')).join(''):''}</div>`;
}
function renderFeed(since){
  const box=$('#rollbox');if(!box)return;
  if(PRJ)PRJ.roll=FEED.batches.flatMap(b=>b.sets);
  box.innerHTML=FEED.batches.map(batchHTML).join('')+'<div id="more" class="sub">Loading more sets…</div>';
  bindCards(box);
  if(since!==undefined)$('#hint').innerHTML=since>=10?`<div class="sub" style="margin-top:10px;color:var(--edit)">看了很多组还没满意？试试 🧠 AI 重新配组 – it looks at the photos themselves and builds story-driven sets.</div>`:'';
  const n=app.querySelector('#ptabs [data-t="roll"]');if(n)n.innerHTML=rollLabel()+(feedCount()?` <span class="n">${feedCount()}</span>`:'');
  watchMore();
}
function watchMore(){
  if(MORE_OBS)MORE_OBS.disconnect();
  const el=$('#more'),root=app.querySelector('.dash');if(!el||!root)return;
  MORE_OBS=new IntersectionObserver(es=>{if(es.some(e=>e.isIntersecting))loadMore();},{root,rootMargin:'0px 0px 1600px 0px'});
  MORE_OBS.observe(el);
}
async function loadMore(){
  if(MORE_BUSY||PTAB!=='roll'||!PRJ)return;MORE_BUSY=true;let got=0;
  try{const r=await api('/api/roll',{name:PRJ.name,n:ROLLN,where:'bottom'});got=r.sets.length;
    if(got){const b={n:r.batch,t:Date.now(),via:'bottom',sets:r.sets};FEED.batches.push(b);PRJ.roll=FEED.batches.flatMap(x=>x.sets);
    const tmp=document.createElement('div');tmp.innerHTML=batchHTML(b,FEED.batches.length-1);const node=tmp.firstElementChild;
    $('#more').before(node);bindCards(node);
    const n=app.querySelector('#ptabs [data-t="roll"] .n');if(n)n.textContent=feedCount();else renderTabCount();}
  }catch(e){$('#more').textContent=e.message;MORE_BUSY=false;return;}
  MORE_BUSY=false;
  // still near the bottom (e.g. a tall screen)? keep filling
  const el=$('#more'),root=app.querySelector('.dash');
  if(!got){if(el)el.textContent=PRJ&&PRJ.roll_q?`「${PRJ.roll_q}」的照片已经摇完了 – 换个关键词，或者清空关键词`:'No more sets right now.';return;}
  if(el&&root&&el.getBoundingClientRect().top<root.clientHeight+1600)setTimeout(loadMore,50);
}
function renderTabCount(){const t=app.querySelector('#ptabs [data-t="roll"]');if(t)t.innerHTML=rollLabel()+(feedCount()?` <span class="n">${feedCount()}</span>`:'');}
function dropFromFeed(id){FEED.batches.forEach(b=>b.sets=b.sets.filter(x=>x.id!==id));if(PRJ)PRJ.roll=FEED.batches.flatMap(b=>b.sets);
  const n=app.querySelector('#ptabs [data-t="roll"] .n');if(n)n.textContent=feedCount();}
let LB=null;
function lightbox(photos,i,setId){
  LB={photos,i,setId};let el=$('#lb');
  if(!el){el=document.createElement('div');el.id='lb';document.body.appendChild(el);
    bindBackdrop(el,t=>t===el||t.classList.contains('lbmain')||t.classList.contains('lbstrip'),()=>closeLB());
    el.addEventListener('click',e=>{if(e.target.classList.contains('lbx'))closeLB();
      const n=e.target.closest('[data-n]');if(n){LB.i=+n.dataset.n;drawLB();}
      if(e.target.classList.contains('lbp'))stepLB(-1);if(e.target.classList.contains('lbn'))stepLB(1);});
    el.addEventListener('contextmenu',e=>{const n=e.target.closest('[data-n]');if(!n&&!e.target.closest('.lbimg'))return;
      const p=LB.photos[n?+n.dataset.n:LB.i];
      photoMenu(e,p,LB.setId,{close:closeLB,removed:s=>{if(!LB)return;if(!s.photos.length){closeLB();return;}
        LB.photos=s.photos;LB.i=Math.min(LB.i,s.photos.length-1);drawLB();}});});}
  el.style.display='flex';drawLB();
}
function drawLB(){
  const el=$('#lb'),p=LB.photos[LB.i],n=LB.photos.length;
  el.innerHTML=`<button class="lbx" title="Close (Esc · or click the dark background)">✕</button>
   <div class="lbmain"><button class="lbp" ${n<2?'disabled':''}>‹</button>
    <img class="lbimg" src="${pthumb(p,'preview')}" title="Right-click: open in Pixelmator…"><button class="lbn" ${n<2?'disabled':''}>›</button></div>
   <div class="lbinfo"><b>${LB.i+1} / ${n}</b> · ${esc(p.stem)} <span class="sub">${esc(p.shoot)}${AUTHOR||p.score==null?'':` · ${p.score}/10${p.role?' · '+esc(p.role):''}`}</span>
    ${p.subject?`<div>${esc(p.subject)}</div>`:''}${p.edit?`<div class="edit">✎ ${esc(p.edit)}</div>`:''}</div>
   <div class="sub lbkeys">A / D 切换 · Esc 或点黑色背景关闭</div>
   <div class="lbstrip">${(()=>{const a=Math.max(0,Math.min(LB.i-10,n-21)),b=Math.min(n,a+21);  /* a window around the current photo – a project can have hundreds */
      return LB.photos.slice(a,b).map((q,j)=>`<img data-n="${a+j}" class="${a+j===LB.i?'on':''}" src="${pthumb(q)}">`).join('');})()}</div>`;
}
function stepLB(d){if(!LB)return;LB.i=(LB.i+d+LB.photos.length)%LB.photos.length;drawLB();}
function closeLB(){const el=$('#lb');if(el)el.style.display='none';LB=null;}
window.addEventListener('keydown',e=>{if(!LB||$('#lb').style.display!=='flex')return;
  if(e.metaKey||e.ctrlKey||e.altKey||shown('#pm'))return;
  const k=e.key.length===1?e.key.toLowerCase():e.key;if(k==='ArrowLeft'||k==='a')stepLB(-1);else if(k==='ArrowRight'||k==='d'||k===' ')stepLB(1);else return;
  e.preventDefault();e.stopImmediatePropagation();},true);
/* ✅ 待修图发布 filter: find the sets 🪄 自动修图 has worked on. Cards stay in the page, the filter only hides them. */
const rtState=s=>!(s.rt&&s.rt.n)?'none':s.rt.ok<s.rt.n?'wait':'done';
const QFS=[['all','全部'],['rt','🪄 自动修过'],['wait','还没采用完'],['none','没自动修']];
let QF=localStorage.getItem('pf_qf')||'all';
const qfOk=(st,k)=>k==='all'||(k==='rt'?st!=='none':st===k);
function applyQF(){
  const box=$('#sugs'),bar=$('#qfbar');if(!box||!bar)return;
  const cards=[...box.children].filter(c=>c.classList.contains('sug'));
  if(!cards.length){bar.innerHTML='';return;}
  if(!QFS.some(([k])=>k===QF))QF='all';
  const n=k=>cards.filter(c=>qfOk(c.dataset.rt,k)).length,shown=n(QF);
  bar.innerHTML=`<span class="seg">${QFS.map(([k,l])=>`<button data-f="${k}" class="${QF===k?'on':''}">${l} <span class="n">${n(k)}</span></button>`).join('')}</span>${shown?'':`<span class="sub qfnone">${QF==='none'?'每一组都自动修过了':'还没有自动修过的组 – 在卡片上点 🪄 自动修图'}</span>`}`;
  cards.forEach(c=>c.style.display=qfOk(c.dataset.rt,QF)?'':'none');
  bar.querySelectorAll('button[data-f]').forEach(b=>b.onclick=()=>{QF=b.dataset.f;localStorage.setItem('pf_qf',QF);applyQF();});
}
let QFOBS=null;
function watchQF(){const box=$('#sugs');if(QFOBS)QFOBS.disconnect();QFOBS=null;if(!box)return;
  QFOBS=new MutationObserver(applyQF);QFOBS.observe(box,{childList:true});applyQF();}
/* after something changes in the 🪄 panel, the card behind it shows the same */
function rtSync(){
  if(!RT||!RT.d||!PRJ)return;const s=PRJ.suggestions.find(x=>x.id===RT.id);if(!s)return;
  const ph={};RT.d.rows.forEach(r=>{if(r.dir)ph[r.id]=r.out?'ok':'v';});
  const ids=Object.keys(ph),b={n:ids.length,ok:ids.filter(i=>ph[i]==='ok').length,dirs:RT.d.dirs.length,t:(s.rt&&s.rt.t)||0,ph};
  if(JSON.stringify(s.rt||null)===JSON.stringify(b.n?b:(s.rt||null)))return;
  replaceSet(Object.assign({},s,{rt:b.n?b:null}));
}
function replaceSet(set){
  FEED.batches.forEach(b=>b.sets=b.sets.map(x=>x.id===set.id?set:x));
  if(PRJ){PRJ.suggestions=PRJ.suggestions.map(x=>x.id===set.id?Object.assign({},x,set):x);PRJ.roll=FEED.batches.flatMap(b=>b.sets);}
  const card=app.querySelector(`.sug[data-id="${set.id}"]`);if(!card)return;
  const kind=card.dataset.kind,parent=card.parentElement;card.outerHTML=sug(PRJ.suggestions.find(x=>x.id===set.id)||set,kind);bindCards(parent);
}
function editSet(id,op,photo){return api('/api/set-edit',{name:PRJ.name,set:id,op,photo}).then(s=>{replaceSet(s);return s;}).catch(e=>toast(e.message));}
async function openPicker(id){
  const el=pkEl();
  el.innerHTML='<div class="pkbox"><div class="sub">Loading…</div></div>';el.style.display='flex';
  let d;try{d=await api('/api/set-candidates',{name:PRJ.name,set:id});}catch(e){toast(e.message);el.style.display='none';return;}
  const so=d.set_o,fits=p=>!so||!p.o||p.o==='s'||p.o===so,other=so==='h'?'竖图':'横图';let all=false;
  const draw=f=>{const list=d.photos.filter(p=>(all||fits(p))&&(!f||(p.subject+' '+p.tags.join(' ')+' '+p.shoot).includes(f)));
    el.querySelector('.pkgrid').innerHTML=list.map(p=>`<div class="pkit" data-id="${esc(p.id)}" title="${esc(p.subject)}"><img src="${pthumb(p)}">${fits(p)?'':`<span class="ori">${p.o==='h'?'横':'竖'}</span>`}<div class="sub">${AUTHOR?esc(p.shoot):p.score+'/10 · '+esc(p.tags.slice(0,3).join(' · '))}</div></div>`).join('')||'<div class="sub">No match.</div>';};
  const nOther=d.photos.filter(p=>!fits(p)).length;
  el.innerHTML=`<div class="pkbox"><div class="bar-row"><b>➕ Add photos</b><span class="sub">${so?`这组是${so==='h'?'横图':'竖图'} – 只列同方向的 · `:''}best matches first · click to add</span>
    ${so&&nOther?`<label class="sub"><input type="checkbox" id="pkall"> 也显示${other} (${nOther})</label>`:''}
    <input id="pkf" placeholder="filter: 富士山, 剪影, 1017…" style="margin-left:auto"><button id="pkx">Done</button></div><div class="pkgrid"></div></div>`;
  draw('');
  $('#pkf').oninput=e=>draw(e.target.value.trim());$('#pkf').focus();
  const pa=$('#pkall');if(pa)pa.onchange=()=>{all=pa.checked;draw($('#pkf').value.trim());};
  $('#pkx').onclick=()=>el.style.display='none';
  el.onclick=async e=>{const it=e.target.closest('.pkit');if(!it)return;
    const p=d.photos.find(x=>x.id===it.dataset.id),off=p&&!fits(p);
    const s=await editSet(id,'add',it.dataset.id);if(s){it.remove();d.photos=d.photos.filter(x=>x.id!==it.dataset.id);
      toast(off?`Added – 注意：这张是${p.o==='h'?'横图':'竖图'}，和这组方向不一样`:'Added',off?4000:2600);}};
}
function bindCards(root){
  setTimeout(markBusy,0);
  const P=PRJ,upd=PUPD;
  root.querySelectorAll('.sug').forEach(card=>{
    const id=card.dataset.id,q=s=>card.querySelector(s);
    const like=q('.like'),dis=q('.dislike');
    if(like)like.onclick=()=>api('/api/project',{name:P.name,keep_roll:id}).then(()=>{toast('Added to 待修图发布 – these photos won’t be shuffled for now');card.remove();dropFromFeed(id);
      const n=app.querySelector('#ptabs [data-t="queued"] .n');if(n)n.textContent=+n.textContent+1;}).catch(e=>toast(e.message));
    if(q('.queue'))q('.queue').onclick=()=>upd({queue:id}).then(()=>toast('已加入 ✅ 待修图发布'));
    if(q('.unqueue'))q('.unqueue').onclick=()=>{const st=(P.suggestions.find(x=>x.id===id)||{});const paid=st.source==='ai'||st.captioned;
      upd({unqueue:id}).then(()=>toast(paid?'Moved to 🧠 AI 推荐 – photos can be shuffled again':'Back in the 🎲 feed – photos can be shuffled again'));};
    if(q('.toready'))q('.toready').onclick=()=>{const st=Object.values((P.suggestions.find(x=>x.id===id)||{}).edit_state||{});
      if(st.some(x=>x!=='done')&&!confirm('Not every photo is finished yet. Move to 成图 anyway?'))return;
      upd({to_ready:id}).then(()=>{api('/api/ai').then(a=>toast(a.running&&a.mode==='card'?'已移到 🖼 成图 · ✨ AI 正在写封面和信息卡文字':'已移到 🖼 成图',4000)).catch(()=>{});});};
    if(q('.toqueued'))q('.toqueued').onclick=()=>upd({to_queued:id}).then(()=>toast('Back in ✅ 待修图发布'));
    if(q('.vers'))q('.vers').onclick=()=>openVersions(id);
    if(q('.trash'))q('.trash').onclick=()=>upd({trash:id}).then(()=>toast('Moved to 🗑 回收站 – restore it any time'));
    if(q('.restore'))q('.restore').onclick=()=>upd({restore:id}).then(()=>toast('Restored'));
    if(q('.purge'))q('.purge').onclick=()=>{if(confirm('Delete this shuffle set for good? It cannot be restored.'))upd({purge:id}).then(()=>toast('Deleted'));};
    if(dis)dis.onclick=()=>api('/api/project',{name:P.name,dislike_roll:id}).then(()=>{card.remove();dropFromFeed(id);toast('Won’t show this combination again');}).catch(e=>toast(e.message));
    if(q('.post'))q('.post').onclick=()=>{const url=askLink();if(url!==null)upd({post:id,url}).then(()=>toast('Marked as posted'));};
    if(q('.skip'))q('.skip').onclick=()=>upd({skip:id});
    if(q('.retouch'))q('.retouch').onclick=()=>openRetouch(id,true);
    if(q('.txt'))q('.txt').onclick=()=>editText(id);
    if(q('.newtags'))q('.newtags').onclick=()=>runTags(id);
    if(q('.oldtags'))q('.oldtags').onclick=()=>api('/api/tags-undo',{name:P.name,set:id}).then(s=>{const o=PRJ.suggestions.find(x=>x.id===id);if(o){delete o.tags_prev;delete o.tags_why;}replaceSet(s);toast('已用回旧标签');}).catch(e=>toast(e.message));
    if(q('.copy'))q('.copy').onclick=()=>{const t=q('.cap').innerText;navigator.clipboard.writeText(t).then(()=>toast('Copied'),()=>toast('Copy failed'));};
    if(q('.fill'))q('.fill').onclick=()=>editSet(id,'fill').then(s=>s&&toast('补全 – your photos kept, the rest drawn to match'));
    if(q('.addp'))q('.addp').onclick=()=>openPicker(id);
    if(q('.aifill'))q('.aifill').onclick=()=>{const idea=prompt('🧠 AI 补全 – 这一组想讲什么？\n例：「从白天走到天黑，最后一张要有江之岛灯塔」「以人物背影开头，结尾留一张空镜」\n（留空 = 让 AI 自己补得更完整）\nYour own photos stay; photos marked 补 can be replaced. Costs a few cents.',(()=>{const x=PRJ.suggestions.concat(PRJ.roll||[]).find(x=>x.id===id)||{};return x.fill_idea||x.intent||'';})());
      if(idea===null)return;api('/api/ai-fill',{name:P.name,set:id,idea}).then(a=>{toast('🧠 AI 补全 is working – keep browsing, you’ll get a message when it’s done');watchJob(a);aiPoll();}).catch(e=>toast(e.message));};
    let dragFrom=null;const box=card.querySelector('.simgs');
    box.querySelectorAll('figure[draggable="true"]').forEach(f=>{
      f.ondragstart=e=>{dragFrom=f;f.classList.add('dragging');if(e.dataTransfer){e.dataTransfer.effectAllowed='move';e.dataTransfer.setData('text/plain',f.dataset.pid);}};
      f.ondragend=()=>{f.classList.remove('dragging');box.querySelectorAll('figure').forEach(x=>x.classList.remove('dropl','dropr'));};
      f.ondragover=e=>{if(!dragFrom||dragFrom===f)return;e.preventDefault();const r=f.getBoundingClientRect(),left=e.clientX<r.left+r.width/2;
        f.classList.toggle('dropl',left);f.classList.toggle('dropr',!left);};
      f.ondragleave=()=>f.classList.remove('dropl','dropr');
      f.ondrop=e=>{e.preventDefault();if(!dragFrom||dragFrom===f)return;const left=f.classList.contains('dropl');
        f.classList.remove('dropl','dropr');left?f.before(dragFrom):f.after(dragFrom);
        const ids=[...box.querySelectorAll('figure')].map(x=>x.dataset.pid);dragFrom=null;editSet(id,'order',ids).then(s=>s&&toast('Order saved'));};
    });
    card.querySelectorAll('[data-rm]').forEach(b=>b.onclick=e=>{e.stopPropagation();editSet(id,'remove',b.dataset.rm);});
    card.querySelectorAll('[data-pin]').forEach(b=>b.onclick=e=>{e.stopPropagation();editSet(id,'keep',b.dataset.pin);});
    if(q('.write'))q('.write').onclick=()=>{const n=prompt('Post number for this post (e.g. 14). Leave empty if not decided yet – the caption will say 第N篇.','');
      if(n===null)return;api('/api/ai-caption',{name:P.name,set:id,post_no:n}).then(a=>{toast('✍️ Writing the caption – keep browsing, you’ll get a message when it’s done');watchJob(a);aiPoll();}).catch(e=>toast(e.message));};
    const all=[...(P.roll||[]),...P.suggestions,...(P.trash||[])],set=all.find(x=>x.id===id);
    card.querySelectorAll('img[data-sh]').forEach((im,k)=>{
      const go=()=>{JUMP=im.dataset.st;location.hash='#/shoot/'+encodeURIComponent(im.dataset.sh);};
      im.onclick=()=>set?lightbox(set.photos,k,id):go();
      im.oncontextmenu=e=>photoMenu(e,{id:im.dataset.id,shoot:im.dataset.sh,stem:im.dataset.st},id);});
  });
}
async function aiPoll(first){
  clearTimeout(aiTimer);const el=$('#aist'),b=$('#aigo');if(!el||view!=='project')return;
  let a;try{a=await api('/api/ai');}catch(e){return;}
  b.disabled=a.running;const b2=$('#aian');if(b2&&a.running)b2.disabled=true;
  const bb=$('#aibatch');if(bb)bb.disabled=a.running;const sp=$('#aistop');if(sp)sp.style.display=a.running?'':'none';if(a.usage)showUsage(a.usage);
  app.querySelectorAll('.write').forEach(w=>w.disabled=a.running);
  el.textContent=a.running?a.step:a.error?'⚠ '+a.error:(first===true?'':a.step+(a.cost?` · $${a.cost.toFixed(2)}`:''));
  const ts=$('#tabst');if(ts)ts.innerHTML=a.running?'<span class="spin sm"></span> '+esc(a.step):'';
  if(a.running){aiTimer=setTimeout(aiPoll,1500);watchJob(a);}
}
/* 📈 results of past notes (小红书 export) + campaigns → used for captions and tags */
function statsPane(P){
  const st=P.stats,N=(st&&st.notes)||[],med=k=>{const v=N.map(n=>n[k]).sort((a,b)=>a-b);return v.length?v[v.length>>1]:0;};
  const days=st?Math.floor((Date.now()/1000-st.time)/86400):0,mi=med('imp'),mc=med('ctr');
  return `<details class="rules" id="stbox" open><summary>📈 笔记数据和标签 <span class="sub">${N.length?`${N.length} 篇 · ${days?days+' 天前更新':'今天更新'}`:'还没导入'}${P.campaigns_live?` · ${P.campaigns_live} 个活动进行中`:''}</span></summary>
   <div class="sub" style="margin:6px 0">从小红书创作服务平台导出「笔记列表明细表」（.xlsx），在这里导入。同一篇会更新，不会重复。标题和你的组一样时，会自动标记为已发布。AI 写文案、配组和选标签时会参考。建议每 1–2 周导入一次。</div>
   <div class="bar-row"><button id="stimp" class="${!N.length||days>=14?'primary':''}">📥 导入数据表格</button><input type="file" id="stfile" accept=".xlsx" style="display:none">
    <button id="tagall" title="All sets in 待修图发布 and 成图 that have a text, in one AI call (a few cents)">🏷 更新全部标签</button>${N.length&&days>=14?'<span class="warnc">数据超过两周了，建议重新导出一次</span>':''}</div>
   <div style="margin:10px 0 2px;font-weight:600">🎯 正在进行的活动话题</div>
   <div class="sub">每行一个，写上结束日期，过期后自动不用。AI 只在照片真的符合时才加。</div>
   <textarea id="camp" rows="3" placeholder="2026-12-01 ~ 2027-02-28 滑雪笔记：#活动话题 #另一个话题">${esc(P.campaigns||'')}</textarea>
   <div class="bar-row"><button id="campsave">保存活动</button></div>
   ${N.length?`<div class="sub" style="margin-top:8px">中位数：曝光 ${mi} · 封面点击率 ${(mc*100).toFixed(1)}%。绿色 = 比中位数高三成以上。</div><div class="stwrap"><table class="stbl"><thead><tr><th>笔记</th><th>发布</th><th>曝光</th><th>点击率</th><th>点赞</th><th>收藏</th><th>评论</th><th>停留</th></tr></thead><tbody>${N.map(n=>`<tr><td>${esc(n.title||'（没有标题）')}</td><td>${esc(n.at)}</td><td class="${n.imp>mi*1.3?'hi':''}">${n.imp}</td><td class="${n.ctr>mc*1.3?'hi':''}">${(n.ctr*100).toFixed(1)}%</td><td>${n.likes}</td><td>${n.saves}</td><td>${n.comments}</td><td>${n.dur}s</td></tr>`).join('')}</tbody></table></div>`:''}
  </details>`;}
/* notes whose title is only similar: you confirm which post / set they are */
function matchPane(P){
  const M=P.note_match||[];if(!M.length)return '';
  return `<div class="rules" id="nmbox"><b>🔗 这几篇笔记是哪一组？</b> <span class="sub">标题不完全一样，或发布时间接近，需要你确认</span>
   ${M.map((n,i)=>`<div class="nm1" data-at="${esc(n.at)}"><div><b>${esc(n.title)}</b> <span class="sub">${esc(n.at)}</span> <button data-to="" title="以后不再问这一篇">都不是</button></div>
    ${n.options.map(o=>`<div class="prow"><span class="nm">${esc(o.title||'（没有标题）')}</span><span class="sub">${o.posted?'已标记发布':'还没标记发布'}</span><span class="pth">${o.photos.map(id=>{const [s,t]=id.split('|');return `<img title="${esc(t)}" src="${pthumb({shoot:s,stem:t})}">`;}).join('')}</span><button data-to="${esc(o.to)}">就是这组</button></div>`).join('')}</div>`).join('')}</div>`;}
function bindStats(P){
  app.querySelectorAll('#nmbox .nm1 button').forEach(b=>b.onclick=()=>{const row=b.closest('.nm1');row.querySelectorAll('button').forEach(x=>x.disabled=true);
    api('/api/note-match',{name:P.name,at:row.dataset.at,to:b.dataset.to}).then(async()=>{toast(b.dataset.to?'已对上，标记为已发布':'好，不再问这一篇');
      const d=app.querySelector('.dash'),y=d?d.scrollTop:0;await openProject(P.name);const d2=app.querySelector('.dash');if(d2)d2.scrollTop=y;})
      .catch(e=>{toast(e.message);row.querySelectorAll('button').forEach(x=>x.disabled=false);});});
  const f=$('#stfile');if(!f)return;
  $('#stimp').onclick=()=>f.click();
  f.onchange=async()=>{const file=f.files[0];f.value='';if(!file)return;
    const send=async force=>{const r=await fetch(`/api/stats-import?name=${encodeURIComponent(P.name)}${force?'&force=1':''}`,{method:'POST',body:file}),j=await r.json();if(!r.ok)throw new Error(j.error||'Import failed');return j;};
    try{let r=await send(false);
      if(r.confirm){if(!confirm(`这份表格里 ${r.total} 篇笔记，只有 ${r.hit} 篇像「${P.name}」的内容，可能是另一个账号的：\n\n${r.titles.join('\n')}\n\n还是要导入吗？`))return;r=await send(true);}
      await openProject(P.name);toast(`📈 新增 ${r.new} 篇，更新 ${r.updated} 篇${r.marked?` · 自动标记 ${r.marked} 组已发布`:''}${r.ask?` · ${r.ask} 篇要你确认`:''}`,6000);}catch(e){toast(e.message,5000);}};
  $('#campsave').onclick=()=>api('/api/project',{name:P.name,campaigns:$('#camp').value}).then(()=>{toast('活动已保存');openProject(P.name);}).catch(e=>toast(e.message));
  $('#tagall').onclick=()=>{const out=new Set(P.posted.map(x=>x.suggestion)),n=P.suggestions.filter(x=>!out.has(x.id)&&(x.status==='queued'||x.status==='ready')&&(x.caption||x.title)).length;
    if(!n){toast('还没有写好文案的组');return;}if(confirm(`让 AI 重新选 ${n} 组的标签吗？\n旧标签会留着，每组都可以用回去。大约几美分。`))runTags('');};}
function runTags(id){api('/api/ai-tags',{name:PRJ.name,set:id}).then(a=>{toast('🏷 正在更新标签，可以继续做别的');watchJob(a);aiPoll();}).catch(e=>toast(e.message));}
let AIJOB=null,JOBT=null,JUMPSET=null;
const JOBNAME={tags:'🏷 标签',retouch:'🪄 自动修图',rtchat:'🪄 修改',batch:'🔋 用完额度',card:'✨ 封面 & 信息卡文字',template:'🎨 模板',fill:'🧠 AI 补全',caption:'✍️ 文案',suggest:'🧠 AI 重新配组',analyze:'🔍 照片分析'};
function watchJob(a){
  if(!a||!a.running)return;
  if(!AIJOB||AIJOB.job!==a.job){AIJOB={job:a.job,mode:a.mode,set:a.set,project:a.project};markBusy();}
  clearTimeout(JOBT);JOBT=setTimeout(pollJob,1500);
}
async function pollJob(){
  if(!AIJOB)return;let a;try{a=await api('/api/ai');}catch(e){JOBT=setTimeout(pollJob,3000);return;}
  if(a.running&&a.job===AIJOB.job){AIJOB.step=a.step;const rs=$('#rtstep');if(rs)rs.textContent=a.step;markBusy(a.step);if(AIJOB.mode==='batch'&&a.rounds!==AIJOB.rounds){AIJOB.rounds=a.rounds;batchCount();}
    JOBT=setTimeout(pollJob,1500);return;}
  const job=AIJOB;AIJOB=null;markBusy();
  if(a.error&&a.job===job.job){notice(`⚠ ${JOBNAME[job.mode]||'AI'} failed: ${a.error}`,job);if(job.set)refreshVersions(job.set,true,true);if(RT)loadRT();return;}
  // refresh what changed – in place, without jumping
  let P2=null;try{P2=await api('/api/project?name='+encodeURIComponent(job.project));}catch(e){}
  const here=view==='project'&&PRJ&&PRJ.name===job.project;
  if(P2&&here){
    if(job.set){const set=(P2.roll||[]).concat(P2.suggestions,P2.trash||[]).find(x=>x.id===job.set);if(set)replaceSet(set);refreshVersions(job.set,true,true);}
    else{const d=app.querySelector('.dash'),y=d?d.scrollTop:0;await openProject(job.project);const d2=app.querySelector('.dash');if(d2)d2.scrollTop=y;}
  }
  const cost=a.cost?` · $${a.cost.toFixed(2)}`:'';
  if((job.mode==='retouch'||job.mode==='rtchat')&&RT&&RT.id===job.set){await loadRT();toast(a.step+cost,4000);return;}  // you are looking at it
  const msg=job.mode==='fill'?`${JOBNAME.fill} done – ${a.step.replace(/^AI 补全 done – /,'')}${cost}`
    :job.mode==='caption'?`${JOBNAME.caption} ready${cost}`
    :job.mode==='retouch'||job.mode==='rtchat'?a.step+cost
    :job.mode==='batch'?a.step
    :job.mode==='tags'?a.step+cost
    :job.mode==='card'?`${JOBNAME.card} ready – check the yellow fields${cost}`
    :job.mode==='suggest'?`${JOBNAME.suggest} done – new sets in 🧠 AI 推荐${cost}`
    :`${JOBNAME[job.mode]||'AI'} done${cost}`;
  notice(msg,job);
  if(document.hidden&&window.Notification&&Notification.permission==='granted')new Notification('PhotoFlow',{body:msg});
}
function usageText(u){if(!u||!u.ok)return '';
  return `Claude 额度：5 小时 <b class="${u.session>=80?'warnc':''}">${Math.round(u.session)}%</b>${u.session_reset?`（${esc(u.session_reset)} 重置）`:''}${u.week!=null?` · 本周 <b class="${u.week>=80?'warnc':''}">${Math.round(u.week)}%</b>`:''}`;}
function showUsage(u){const el=$('#usage');if(el)el.innerHTML=usageText(u);}
async function batchDialog(P){
  const el=pkEl();
  const w=+(localStorage.getItem('pf_batchw')||4),cap=localStorage.getItem('pf_cap')||'90',wcap=localStorage.getItem('pf_wcap')||'90';
  el.style.display='flex';el.innerHTML='<div class="pkbox" style="width:min(560px,94vw)"><div class="sub">Reading your Claude usage…</div></div>';
  let u={ok:false};try{u=await api('/api/usage?age=15');}catch(e){}
  showUsage(u);
  el.innerHTML=`<div class="pkbox tebox" style="width:min(560px,94vw)"><div class="bar-row"><b>🔋 用完剩余额度</b><button id="bx" style="margin-left:auto">Cancel</button></div>
    <div class="sub">AI 会不停地重新配组（每轮 3 组），到你设的上限、额度用完，或者你点 ⏹ 立刻停下为止。新的组都放在 🧠 AI 推荐，永久保留。</div>
    <div>${u.ok?usageText(u):'<span class="warnc">读不到 Claude 的用量（可能不是订阅账号）– 只能按轮数，或跑到额度用完</span>'}</div>
    <div class="bar-row"><label class="sub">5 小时额度用到</label><input id="bc" type="number" min="1" max="100" value="${cap}" style="width:70px" ${u.ok?'':'disabled'}><span class="sub">% 就停</span>
      <label class="sub" style="margin-left:12px">本周最多到</label><input id="bwc" type="number" min="1" max="100" value="${wcap}" style="width:70px" ${u.ok?'':'disabled'}><span class="sub">%</span></div>
    <div class="sub">PhotoFlow 每隔半分钟查一次用量，并按每轮大约用多少，提前停下来，尽量不超过你设的百分比。留空 = 不设上限。</div>
    <div class="bar-row"><label class="sub">同时跑几个</label><select id="bw">${[1,2,3,4,5,6,7,8].map(n=>`<option ${n===w?'selected':''}>${n}</option>`).join('')}</select>
      <label class="sub" style="margin-left:12px">最多几轮</label><input id="br" placeholder="不限" inputmode="numeric" style="width:80px"></div>
    <div class="sub">越多越快：4 个 ≈ 快 4 倍。遇到 Claude「忙」会自动等一会再试。</div>
    <div class="sub" style="color:var(--edit)">跑的时候 Mac 会保持唤醒（屏幕可以关，别合盖，最好插电源）；其他 AI 功能要等它停下。</div>
    <div class="bar-row"><button id="bgo" class="primary">🔋 开始</button></div></div>`;
  el.querySelector('#bx').onclick=()=>el.style.display='none';
  el.querySelector('#br').addEventListener('keydown',e=>{if(e.key==='Enter')el.querySelector('#bgo').click();});
  el.querySelector('#bgo').onclick=()=>{const workers=+el.querySelector('#bw').value,rounds=parseInt(el.querySelector('#br').value)||0;
    const c=u.ok?el.querySelector('#bc').value.trim():'',wc=u.ok?el.querySelector('#bwc').value.trim():'';
    localStorage.setItem('pf_batchw',workers);if(u.ok){localStorage.setItem('pf_cap',c);localStorage.setItem('pf_wcap',wc);}
    api('/api/ai-batch',{name:P.name,rounds,workers,cap:+c||null,week_cap:+wc||null}).then(a=>{el.style.display='none';watchJob(a);aiPoll();
      toast(`🔋 开始了 – ${workers} 个同时跑${+c?`，5 小时额度到 ${c}% 就停`:''}`,4000);}).catch(e=>toast(e.message,6000));};
}
async function batchCount(){if(view!=='project'||!PRJ)return;
  try{const P2=await api('/api/project?name='+encodeURIComponent(PRJ.name));const t=app.querySelector('#ptabs [data-t="ai"] .n');
    if(t)t.textContent=P2.suggestions.filter(x=>x.status!=='queued'&&x.status!=='ready').length;}catch(e){}}
function markBusy(step){
  app.querySelectorAll('.sug.busy').forEach(c=>{if(!AIJOB||c.dataset.id!==AIJOB.set){c.classList.remove('busy');const l=c.querySelector('.busyl');if(l)l.remove();}});
  if(!AIJOB||!AIJOB.set)return;
  const c=app.querySelector(`.sug[data-id="${AIJOB.set}"]`);if(!c)return;
  c.classList.add('busy');let l=c.querySelector('.busyl');
  if(!l){l=document.createElement('div');l.className='busyl';c.appendChild(l);}
  l.innerHTML=`<div class="spin"></div><div>${esc(step||(JOBNAME[AIJOB.mode]||'AI')+' working…')}</div><div class="sub">You can keep browsing – you’ll get a message when it’s done.</div>`;
}
function notice(text,job){
  let box=$('#notices');if(!box){box=document.createElement('div');box.id='notices';document.body.appendChild(box);}
  const n=document.createElement('div');n.className='notice';
  n.innerHTML=`<span>${esc(text)}</span>${job&&(job.set||job.mode==='suggest'||job.mode==='batch')?'<button class="primary go">查看 →</button>':''}<button class="x">✕</button>`;
  box.appendChild(n);
  const close=()=>n.remove();n.querySelector('.x').onclick=close;
  const go=n.querySelector('.go');if(go)go.onclick=()=>{close();goToSet(job);};
  setTimeout(close,30000);
}
function tabOfSet(id){
  if(!PRJ)return 'roll';
  if((PRJ.roll||[]).some(x=>x.id===id))return 'roll';
  if((PRJ.trash||[]).some(x=>x.id===id))return 'trash';
  const s=PRJ.suggestions.find(x=>x.id===id);return s&&s.status==='queued'?'queued':s&&s.status==='ready'?'ready':'ai';
}
function goToSet(job){
  const here=view==='project'&&PRJ&&PRJ.name===job.project;
  if(!here){JUMPSET=job;location.hash='#/project/'+encodeURIComponent(job.project);return;}
  if(job.mode==='retouch'||job.mode==='rtchat'){setTab(tabOfSet(job.set));openRetouch(job.set);return;}
  if(!job.set){setTab('ai');app.querySelector('.dash').scrollTo({top:0,behavior:'smooth'});return;}
  setTab(tabOfSet(job.set));
  const c=app.querySelector(`.sug[data-id="${job.set}"]`);if(!c){toast('That set is no longer on this page');return;}
  c.scrollIntoView({behavior:'smooth',block:'center'});c.classList.remove('flash');void c.offsetWidth;c.classList.add('flash');
}
// a job may already be running when the page opens (e.g. after a reload)
api('/api/ai').then(a=>{if(a.running)watchJob(a);}).catch(()=>{});
if(window.Notification&&Notification.permission==='default')document.addEventListener('click',()=>{try{Notification.requestPermission();}catch(e){}},{once:true});
/* ------------------------------------------------ 成图: versions & export */
const STATE_LBL={raw:['原图','st-raw'],editing:['修图中','st-editing'],done:['已修完','st-done']};
function cropStyle(c,file){
  const [x,y,w,h]=c.crop,bx=w>=1?0:x/(1-w)*100,by=h>=1?0:y/(1-h)*100;
  return `background-image:url('/fimg?f=${encodeURIComponent(file)}&px=700');background-size:${100/w}% ${100/h}%;background-position:${bx}% ${by}%`;
}
async function openVersions(id){
  let el=$('#ver');if(!el){el=document.createElement('div');el.id='ver';document.body.appendChild(el);
    bindBackdrop(el,t=>t===el,()=>{el.style.display='none';});}
  el.style.display='flex';el.dataset.set=id;el.innerHTML='<div class="verbox"><div class="sub">Loading…</div></div>';
  let d;try{d=await api(`/api/versions?name=${encodeURIComponent(PRJ.name)}&set=${encodeURIComponent(id)}`);}catch(e){toast(e.message);el.style.display='none';return;}
  drawVersions(el,id,d);
  refreshEdits(true);
}
function vCellHTML(r,pl){const c=r.cells[pl.id];
  const ar=pl.ratio?`aspect-ratio:${pl.ratio[0]}/${pl.ratio[1]}`:(r.msize?`aspect-ratio:${r.msize[0]}/${r.msize[1]}`:'aspect-ratio:3/4');
  if(c.mode==='missing')return `<div class="vc miss" style="${ar}" data-p="${esc(r.id)}" data-pl="${pl.id}"><span>缺母版<br><small>export from Pixelmator to 03_Export</small></span></div>`;
  const badge=c.mode==='crop'?(c.adjusted?'裁切 · 已调整':'自动裁切'):(c.chosen?'你选的文件':c.detected?'你的版本（按比例识别）':'母版原图');
  const inner=c.mode==='crop'?`<div class="vcrop" style="${cropStyle(c,c.file)}"></div>`:`<img src="/fimg?f=${encodeURIComponent(c.file)}&px=700">`;
  return `<div class="vc ${c.mode}" style="${ar}" data-p="${esc(r.id)}" data-pl="${pl.id}" title="Click: adjust crop · Right-click: choose your own file…">${inner}<span class="vb">${badge}</span></div>`;}
function vMasterHTML(r,i){return `<div class="vm" data-row="${esc(r.id)}"><div class="vidx">${i+1}</div>${r.master?`<img data-vm="${esc(r.id)}" title="Right-click: open in Pixelmator…" src="/fimg?f=${encodeURIComponent(r.master)}&px=400">`:'<div class="vc miss"><span>—</span></div>'}
      <div class="sub">${esc(r.stem)} · <span class="${STATE_LBL[r.state][1]}">${STATE_LBL[r.state][0]}</span></div></div>`;}
let CARD_PREVIEW=null;
function drawVersions(el,id,d){
  const s=d.set,sel=JSON.parse(localStorage.getItem('pf_plats')||'["xhs","ig"]');
  const nDone=()=>d.rows.filter(r=>r.state==='done').length;
  el.innerHTML=`<div class="verbox">
   <div class="bar-row"><b style="font-size:15px">🖼 ${esc(s.title||s.theme||'成图')}</b>
    <span class="sub" id="vdone"></span>
    <label class="sub" style="margin-left:auto">第 <input id="vno" value="${esc(s.post_no||'')}" placeholder="N" style="width:44px"> 篇</label>
    <button id="vclose">Close</button></div>
   ${d.magick?'':'<div class="sub" style="color:var(--edit)">ImageMagick not found – exports fall back to macOS sips (4:2:0, no ICC).</div>'}
   <div id="vcard" class="vcard"></div>
   <div class="vtable" style="grid-template-columns:150px repeat(${d.platforms.length},1fr)">
    <div class="vh">母版 · Master</div>${d.platforms.map(pl=>`<label class="vh"><input type="checkbox" class="vpl" value="${pl.id}" ${sel.includes(pl.id)?'checked':''}> ${pl.name} <span class="sub">${pl.label}</span></label>`).join('')}
    ${d.rows.map((r,i)=>vMasterHTML(r,i)+d.platforms.map(pl=>vCellHTML(r,pl)).join('')).join('')}
   </div>
   <div class="sub" style="margin:4px 0 8px">Your own versions win: export a 3:4 / 4:5 version yourself into 03_Export (any name starting with the photo’s file name) and it is picked up automatically – or right-click a cell to choose a file. Otherwise PhotoFlow crops the master (click to adjust). Files that need no crop are copied exactly as they are (no second compression); crops are rendered at full resolution, JPEG 97, 4:4:4, ICC kept.</div>
   <div id="vsum" class="vsum"></div>
   <div class="bar-row"><button id="vexport" class="primary">📤 导出到发布文件夹</button><span id="vlast" class="bar-row" style="margin:0"></span><span id="vnotdone" class="sub" style="color:var(--edit)"></span></div>
  </div>`;
  const findCell=(rid,pid)=>[...el.querySelectorAll('.vc[data-pl]')].find(c=>c.dataset.p===rid&&c.dataset.pl===pid);
  const bindMaster=im=>{if(!im)return;const r=d.rows.find(x=>x.id===im.dataset.vm);
    im.oncontextmenu=e=>photoMenu(e,{id:r.id,shoot:r.shoot,stem:r.stem},id,{close:()=>{el.style.display='none';},removed:()=>refreshVersions(id,true)});};
  const bindCell=c=>{if(!c)return;
    const row=d.rows.find(r=>r.id===c.dataset.p),pl=d.platforms.find(p=>p.id===c.dataset.pl),cc=()=>row.cells[pl.id];
    c.onclick=()=>{if(pl.ratio&&row.master)openCropper(row,pl,cc().mode==='crop'?cc().crop:null,crop=>api('/api/version',{name:PRJ.name,set:id,photo:row.id,platform:pl.id,mode:'crop',crop}).then(r=>{reload(r);toast('Crop saved');}).catch(e=>toast(e.message)));};
    c.oncontextmenu=e=>{e.preventDefault();pmenu(e,`${row.stem} · ${pl.name}`,[
      ['选择我自己的文件…',()=>{toast('Choose the file in the dialog (it may open behind this window)');api('/api/version-choose',{name:PRJ.name,set:id,photo:row.id,platform:pl.id}).then(reload).catch(e=>toast(e.message));}],
      ...(pl.ratio&&row.master?[['从母版裁切 · 调整裁切框',()=>c.onclick()],['恢复自动（识别你的版本 / 自动裁切）',()=>api('/api/version',{name:PRJ.name,set:id,photo:row.id,platform:pl.id,mode:'auto'}).then(reload).catch(e=>toast(e.message))]]:[]),
      ...(cc().file?[null,['Show in Finder',()=>api('/api/open',{shoot:row.shoot,stem:row.stem,app:'finder',which:'auto'}).catch(()=>{})]]:[])]);};};
  const status=()=>{const ex=d.set.exports||[],box=el.querySelector('#vlast');
    box.innerHTML=ex.length?`<button id="vopen">Open last export</button><span class="sub">last: ${esc((ex[ex.length-1].folder||'').split('/').slice(-1)[0])}</span>`:'';
    const vo=box.querySelector('#vopen');if(vo)vo.onclick=()=>api('/api/open-folder',{folder:ex[ex.length-1].folder}).catch(e=>toast(e.message));
    el.querySelector('#vdone').textContent=`${nDone()}/${d.rows.length} 已修完`;
    el.querySelector('#vnotdone').textContent=nDone()===d.rows.length?'':'Some photos aren’t finished yet – they’ll be exported from what exists.';};
  // what the export will write – and a warning when the cover / info card would be left out
  const plats=()=>[...el.querySelectorAll('.vpl:checked')].map(x=>x.value);
  const cardsOn=()=>{const t=CARD&&CARD.template;return {cov:!!(t&&t.cover.enabled),inf:!!(t&&t.info.enabled)};};
  const sumUp=()=>{const box=el.querySelector('#vsum');if(!box)return;const P=plats(),n=d.rows.length,{cov,inf}=cardsOn();
    const parts=P.map(pid=>{const pl=d.platforms.find(p=>p.id===pid);
      if(pid==='xhs')return `<b>${esc(pl.name)}</b>：${[cov?'带字封面':'',`${n} 张 ${pl.label}`,inf?'信息卡':'',(d.set.caption||d.set.title)?'文案 .txt':''].filter(Boolean).join(' + ')}`;
      return `<b>${esc(pl.name)}</b>：${n} 张${pl.ratio?' '+pl.label:' 原图'}`;});
    box.innerHTML=(parts.length?'这次会导出 → '+parts.join(' · '):'<span class="warnc">还没勾选平台</span>')
      +(!P.includes('xhs')&&(cov||inf)?`<div class="warnc">⚠ 带字封面和信息卡只会导出到「小红书」– 现在没有勾选小红书</div>`:'');};
  el._sum=sumUp;
  // apply new data in place: only the cells / rows that changed are redrawn (no jump, the card panel stays)
  const patch=(nd,withCard)=>{
    if(nd.rows.map(r=>r.id).join('\n')!==d.rows.map(r=>r.id).join('\n')){
      const b=el.querySelector('.verbox'),y=b?b.scrollTop:0;drawVersions(el,id,nd);const b2=el.querySelector('.verbox');if(b2)b2.scrollTop=y;return;}
    let cover=false;
    nd.rows.forEach((nr,i)=>{const or=d.rows[i];
      const head=nr.master!==or.master||nr.state!==or.state;
      const pls=d.platforms.filter(pl=>JSON.stringify(nr.cells[pl.id])!==JSON.stringify(or.cells[pl.id]));
      Object.assign(or,nr);
      if(head){const m=[...el.querySelectorAll('.vm[data-row]')].find(x=>x.dataset.row===or.id);
        if(m){m.outerHTML=vMasterHTML(or,i);bindMaster([...el.querySelectorAll('img[data-vm]')].find(x=>x.dataset.vm===or.id));}cover=true;}
      pls.forEach(pl=>{const c=findCell(or.id,pl.id);if(c){c.outerHTML=vCellHTML(or,pl);bindCell(findCell(or.id,pl.id));}if(pl.id==='xhs')cover=true;});});
    d.set=nd.set;status();sumUp();
    if(withCard)loadCard(el,id,d).then(sumUp);else if(cover&&CARD_PREVIEW)CARD_PREVIEW();};
  el._patch=patch;
  const reload=r=>{if(r)patch(r);};
  status();
  loadCard(el,id,d).then(sumUp);
  el.querySelectorAll('img[data-vm]').forEach(bindMaster);
  el.querySelectorAll('.vc[data-pl]').forEach(bindCell);
  el.querySelector('#vclose').onclick=()=>{el.style.display='none';};
  el.querySelectorAll('.vpl').forEach(c=>c.onchange=()=>{localStorage.setItem('pf_plats',JSON.stringify(plats()));sumUp();});
  el.querySelector('#vexport').onclick=async()=>{const b=el.querySelector('#vexport');const P=plats(),{cov,inf}=cardsOn();
    if(!P.length){toast('Pick at least one platform');return;}
    if(!P.includes('xhs')&&(cov||inf)&&!confirm('带字封面和信息卡只会导出到「小红书」，现在没有勾选小红书。\n不导出封面和信息卡，继续吗？'))return;
    b.disabled=true;b.textContent='Exporting… (full resolution, may take a little while)';
    try{if(P.includes('xhs'))await prepareCards(id,d,m=>b.textContent=m);
      b.textContent='Exporting photos…';
      const r=await api('/api/export-set',{name:PRJ.name,set:id,platforms:P,post_no:el.querySelector('#vno').value.trim()});
      toast(`Exported ${r.files} files${r.copied?` (${r.copied} copied as-is)`:''} → ${r.folder}${r.missing.length?` · missing: ${r.missing.length}`:''}`,6000);
      const nv=await api(`/api/versions?name=${encodeURIComponent(PRJ.name)}&set=${encodeURIComponent(id)}`);syncNo(id,nv.set.post_no);reload(nv);}
    catch(e){toast(e.message);}
    b.disabled=false;b.textContent='📤 导出到发布文件夹';};
}
function openCropper(row,pl,crop,save){
  let el=$('#crp');if(!el){el=document.createElement('div');el.id='crp';document.body.appendChild(el);
    bindBackdrop(el,t=>t===el,()=>{const c=$('#crpcancel');if(c)c.click();});}
  el.style.display='flex';
  el.innerHTML=`<div class="crpbox"><div class="bar-row"><b>${esc(row.stem)} · ${pl.name} ${pl.label}</b><span class="sub">drag to move · drag the corner to resize</span>
    <button id="crpreset" style="margin-left:auto">Centre</button><button id="crpcancel">Cancel</button><button id="crpsave" class="primary">Save crop</button></div>
    <div class="crpstage"><img id="crpimg" src="/fimg?f=${encodeURIComponent(row.master)}&px=1400"><div id="crpbox"><i></i></div></div></div>`;
  const img=el.querySelector('#crpimg'),box=el.querySelector('#crpbox'),W=row.msize[0],H=row.msize[1],want=pl.ratio[0]/pl.ratio[1];
  const def=()=>{if(W/H>want){const w=H*want/W;return [(1-w)/2,0,w,1];}const h=W/want/H;return [0,(1-h)/2,1,h];};
  let c=(crop||def()).slice();
  const draw=()=>{const r=img.getBoundingClientRect(),pr=img.parentElement.getBoundingClientRect();
    Object.assign(box.style,{left:(r.left-pr.left+c[0]*r.width)+'px',top:(r.top-pr.top+c[1]*r.height)+'px',width:c[2]*r.width+'px',height:c[3]*r.height+'px'});};
  img.onload=draw;if(img.complete)draw();
  const clamp=()=>{c[2]=Math.min(c[2],1);c[3]=c[2]*W/want/H;if(c[3]>1){c[3]=1;c[2]=H*want/W;}c[0]=Math.min(Math.max(c[0],0),1-c[2]);c[1]=Math.min(Math.max(c[1],0),1-c[3]);};
  let drag=null;
  box.onmousedown=e=>{e.preventDefault();drag={mode:e.target.tagName==='I'?'size':'move',x:e.clientX,y:e.clientY,c:c.slice()};};
  const mm=e=>{if(!drag)return;const r=img.getBoundingClientRect(),dx=(e.clientX-drag.x)/r.width,dy=(e.clientY-drag.y)/r.height;
    if(drag.mode==='move'){c[0]=drag.c[0]+dx;c[1]=drag.c[1]+dy;}else{c[2]=Math.max(0.1,drag.c[2]+dx);c[3]=c[2]*W/want/H;}clamp();draw();};
  const mu=()=>{drag=null;};
  window.addEventListener('mousemove',mm);window.addEventListener('mouseup',mu);
  const close=()=>{el.style.display='none';window.removeEventListener('mousemove',mm);window.removeEventListener('mouseup',mu);};
  el.querySelector('#crpcancel').onclick=close;
  el.querySelector('#crpreset').onclick=()=>{c=def();draw();};
  el.querySelector('#crpsave').onclick=()=>{close();save(c.map(v=>+v.toFixed(4)));};
}
/* ------------------------------------------------ cover & info card renderer (same code for preview and final) */
function tfill(s,v){return String(s||'').replace(/\{(\w+)\}/g,(m,k)=>v[k]!=null?v[k]:'');}
function loadImage(url){return new Promise((ok,no)=>{const i=new Image();i.decoding='async';i.onload=()=>ok(i);i.onerror=()=>no(new Error('image failed to load'));i.src=url;});}
function wrapLines(ctx,text,maxW){
  const out=[];String(text||'').split('\n').forEach(par=>{let line='';
    for(const ch of [...par]){const t=line+ch;if(ctx.measureText(t).width>maxW&&line){out.push(line);line=ch.trimStart();}else line=t;}
    out.push(line);});
  return out;
}
// base: {img, sx, sy, sw, sh} – the photo area the cover is made from
function coverCanvases(t,vars,img,isThreeFour){
  const c=t.cover,BW=t.base_width,fam=t.font_family;
  const draw=(cv,scale,shift)=>{const g=cv.getContext('2d');
    const ov=c.overlay;if(ov&&ov.color){const y0=(ov.from||0)*cv.height,y1=(ov.to==null?0.4:ov.to)*cv.height;
      const gr=g.createLinearGradient(0,y0,0,y1);gr.addColorStop(0,ov.color);gr.addColorStop(1,'rgba(0,0,0,0)');g.fillStyle=gr;g.fillRect(0,Math.min(y0,y1),cv.width,Math.abs(y1-y0));}
    g.textBaseline='top';  /* layer y = top of the text (design px at base width) */
    const sh=c.shadow||{};g.shadowColor=sh.color||'transparent';g.shadowBlur=(sh.blur||0)*scale;g.shadowOffsetY=(sh.dy||0)*scale;
    for(const L of c.layers){const txt=tfill(L.text,vars).trim();if(!txt)continue;
      const al=L.align||'center';g.textAlign=al;g.fillStyle=L.color||c.color||'#fff';g.globalAlpha=L.opacity==null?1:L.opacity;
      g.font=`${L.weight||400} ${L.size*scale}px ${L.font||fam}`;if('letterSpacing' in g)g.letterSpacing=`${(L.letter_spacing||0)*scale}px`;
      const x=L.x!=null?L.x*scale:al==='left'?80*scale:al==='right'?cv.width-80*scale:cv.width/2;
      g.fillText(txt,x,(L.y-shift)*scale);}
    g.globalAlpha=1;if('letterSpacing' in g)g.letterSpacing='0px';};
  const W0=img.naturalWidth,H0=img.naturalHeight,out={};
  if(isThreeFour){ // the photo already is 3:4 → it is the 3:4 cover; texts keep their place relative to the 9:16 design
    const cv=document.createElement('canvas');cv.width=W0;cv.height=H0;cv.getContext('2d').drawImage(img,0,0);
    out.clean=cv;const tx=document.createElement('canvas');tx.width=W0;tx.height=H0;tx.getContext('2d').drawImage(img,0,0);
    draw(tx,W0/BW,c.xhs.top*BW*c.frame[1]/c.frame[0]);out.cover_3x4=tx;return out;}
  const fr=c.frame[0]/c.frame[1];let sw=W0,sh=H0,sx=0,sy=0;
  if(W0/H0>fr){sw=Math.round(H0*fr);sx=Math.round((W0-sw)/2);}else{sh=Math.round(W0/fr);sy=Math.round((H0-sh)/2);}
  const nine=document.createElement('canvas');nine.width=sw;nine.height=sh;nine.getContext('2d').drawImage(img,sx,sy,sw,sh,0,0,sw,sh);
  const r=c.xhs.ratio,cw=sw,ch=Math.round(sw*r[1]/r[0]),cy=Math.round(c.xhs.top*sh);
  const clean=document.createElement('canvas');clean.width=cw;clean.height=ch;clean.getContext('2d').drawImage(nine,0,cy,cw,ch,0,0,cw,ch);
  draw(nine,sw/BW,0);out.cover_9x16=nine;
  const t34=document.createElement('canvas');t34.width=cw;t34.height=ch;t34.getContext('2d').drawImage(nine,0,cy,cw,ch,0,0,cw,ch);
  out.cover_3x4=t34;out.clean=clean;return out;
}
function infoCanvas(t,vars,sections,clean){
  const I=t.info,BW=t.base_width,fam=t.font_family,W=clean.width,H=clean.height;
  const cv=document.createElement('canvas');cv.width=W;cv.height=H;const g=cv.getContext('2d');
  const bg=I.background,k=W/BW;
  g.filter=`blur(${bg.blur*W/bg.blur_ref_width}px) brightness(${bg.brightness})`;
  const m=0.06;g.drawImage(clean,-W*m,-H*m,W*(1+2*m),H*(1+2*m));g.filter='none';
  g.fillStyle=bg.overlay;g.fillRect(0,0,W,H);
  const col=x=>x==='accent'?I.accent:x==='dim'?I.dim:x||I.color;
  const footTop=H-I.footer.from_bottom*k;
  let sc=I.scale;
  const layout=(paint)=>{const s=k*sc,L=I.left*k,maxW=W-2*L;let y=I.top*k;g.textAlign='left';g.textBaseline='top';
    g.font=`${I.header.weight} ${I.header.size*s}px ${fam}`;g.fillStyle=I.accent;if(paint)g.fillText(tfill(I.header.text,vars),L,y);
    y+=I.title.gap*s;g.font=`${I.title.weight} ${I.title.size*s}px ${fam}`;g.fillStyle=I.color;
    const tl=wrapLines(g,tfill(I.title.text,vars),maxW);tl.forEach((ln,i)=>{if(paint)g.fillText(ln,L,y+i*I.title.size*s*1.25);});
    y+=(tl.length-1)*I.title.size*s*1.25+I.divider_gap*s;
    if(paint){g.fillStyle='rgba(255,255,255,0.35)';g.fillRect(L,y,maxW,Math.max(1,2*s));}
    y+=I.body_gap*s;
    for(const name of I.sections){const body=(sections[name]||'').trim();if(!body)continue;
      g.font=`${I.label.weight} ${I.label.size*s}px ${fam}`;g.fillStyle=I.color;if(paint)g.fillText(name,L,y);y+=I.label.size*s*1.45;
      g.font=`${I.body.weight} ${I.body.size*s}px ${fam}`;
      for(const raw of body.split('\n')){const hi=/^[!！★]/.test(raw),txt=hi?raw.replace(/^[!！★]\s*/,''):raw;
        g.fillStyle=hi?I.accent:I.dim;
        for(const ln of wrapLines(g,txt,maxW)){if(paint)g.fillText(ln,L,y);y+=I.body.size*s*I.body.line;}}
      y+=I.section_gap*s;}
    return y;};
  for(let i=0;i<14&&layout(false)>footTop-30*k;i++)sc*=0.95;   // too much text → smaller, never cut
  layout(true);
  g.textAlign='center';g.textBaseline='top';g.fillStyle=I.dim;
  I.footer.lines.forEach((ln,i)=>{g.font=`${i?300:400} ${I.footer.size*k*(i?0.85:1)}px ${fam}`;g.fillText(tfill(ln,vars),W/2,footTop+i*I.footer.size*k*1.7);});
  return cv;
}
async function renderCards(card,rowsById,full){
  await loadFonts();
  const t=card.template,c=card.content,vars={no:c.no||'N',subtitle:c.subtitle||'',card_title:c.card_title||'',project:card.project,
    title:card.set_title||'',theme:card.set_theme||''};
  const row=rowsById[c.cover_photo]||Object.values(rowsById)[0];
  if(!row)throw new Error('No photo for the cover');
  const x=row.cells.xhs,own=x&&x.mode==='file'&&x.size&&Math.abs(x.size[0]/x.size[1]-0.75)<0.01;
  const src=own?x.file:row.master;if(!src)throw new Error('The cover photo has no master yet – export it from Pixelmator first');
  const img=await loadImage(full?`/ffull?f=${encodeURIComponent(src)}`:`/fimg?f=${encodeURIComponent(src)}&px=1000`);
  const cov=t.cover.enabled?coverCanvases(t,vars,img,own):{clean:null};
  if(!cov.clean){const cv=document.createElement('canvas');cv.width=img.naturalWidth;cv.height=Math.round(img.naturalWidth*4/3);
    cv.getContext('2d').drawImage(img,0,Math.max(0,(img.naturalHeight-cv.height)/2),cv.width,cv.height,0,0,cv.width,cv.height);cov.clean=cv;}
  const out={};if(t.cover.enabled){if(cov.cover_9x16)out.cover_9x16=cov.cover_9x16;out.cover_3x4=cov.cover_3x4;}
  if(t.info.enabled)out.info_3x4=infoCanvas(t,vars,c.sections||{},cov.clean);
  return out;
}
/* ------------------------------------------------ 成图: cover & info card panel */
let CARD=null,CARDT=null;
const CARD_KEYS=c=>['subtitle','card_title',...Object.keys(c.sections||{}).filter(k=>k!=='器材').map(k=>'sec:'+k)];
function cardVal(c,k){return k.startsWith('sec:')?((c.sections||{})[k.slice(4)]||''):(c[k]||'');}
async function loadCard(el,id,d){
  const box=el.querySelector('#vcard');if(!box)return;
  try{CARD=await api(`/api/cardinfo?name=${encodeURIComponent(PRJ.name)}&set=${encodeURIComponent(id)}`);}catch(e){box.innerHTML=`<div class="sub">${esc(e.message)}</div>`;return;}
  CARD_DIRTY=false;
  const c=CARD.content,t=CARD.template,ai=c.ai||(c.ai={});
  const busy=!!(AIJOB&&AIJOB.mode==='card'&&AIJOB.set===id);
  const isDraft=k=>{const v=cardVal(c,k).trim();return !!v&&ai[k]!=null&&String(ai[k]).trim()===v;};
  const keys=t.info.sections.filter(k=>k!=='器材').map(k=>'sec:'+k).concat(['subtitle','card_title']),drafts=keys.filter(isDraft);
  const lab=(k,name)=>`<span class="flab">${name}${k?`<button class="regen" data-f="${esc(k)}" title="让 AI 只重写这一项（约 $0.02）" ${busy?'disabled':''}>↻</button>`:''}${k&&isDraft(k)?`<span class="dtag">AI 草稿${k==='sec:交通'?' · 请核对':''}</span>`:''}</span>`;
  const dis=busy?'disabled':'';
  box.innerHTML=`<div class="vcform">
     <div class="bar-row"><b>封面 &amp; 信息卡</b><span class="sub">小红书 only · design = project template (⚙️ 设置)</span></div>
     <div class="bar-row"><button id="c_ai" class="primary" ${dis}>✨ AI 帮我填</button>${drafts.length?`<button id="c_ok" title="Keep the AI text as it is" ${dis}>✓ 全部确认 (${drafts.length})</button>`:''}
       <span class="sub">${drafts.length?'Yellow = AI draft – read it, change anything, then ✓.':'AI fills what’s empty · ↻ rewrites one field.'}</span></div>
     ${busy?'<div class="vbanner"><span class="spin sm"></span> ✨ AI 正在写封面和信息卡… 大约 20–40 秒，写好后自动填进来</div>':''}
     <div id="c_msg" class="sub"></div>
     <label class="sub"><input type="checkbox" id="cc_on" ${t.cover.enabled?'checked':''}> 带字封面</label>
     <label class="sub"><input type="checkbox" id="ci_on" ${t.info.enabled?'checked':''}> 信息卡（最后一张）</label>
     <div class="fl">${lab('','封面照片')}<select id="c_photo" ${dis}>${d.rows.map((r,i)=>`<option value="${esc(r.id)}" ${r.id===c.cover_photo?'selected':''}>${i+1}. ${esc(r.stem)}${r.master?'':' (no master yet)'}</option>`).join('')}</select></div>
     <div class="fl">${lab('subtitle','副标题')}<input id="c_sub" data-k="subtitle" class="${isDraft('subtitle')?'draft':''}" value="${esc(c.subtitle||'')}" placeholder="这篇的情绪，一句话" ${dis}></div>
     <div class="fl">${lab('card_title','卡片标题')}<input id="c_title" data-k="card_title" class="${isDraft('card_title')?'draft':''}" value="${esc(c.card_title||'')}" placeholder="地名+场景 · 拍摄信息" ${dis}></div>
     ${t.info.sections.map(k=>`<div class="fl">${lab(k==='器材'?'':'sec:'+k,esc(k))}<textarea data-sec="${esc(k)}" data-k="${k==='器材'?'':'sec:'+esc(k)}" class="${k!=='器材'&&isDraft('sec:'+k)?'draft':''}" rows="${k==='器材'||k==='机位'?4:3}" placeholder="${k==='时间'?'日落 16:31 · 拍摄 16:38–16:52\n! 一句关键提示（! 开头 = 强调色）':''}" ${busy&&k!=='器材'?'disabled':''}>${esc((c.sections||{})[k]||'')}</textarea></div>`).join('')}
     <div class="sub">器材 comes from the photos’ EXIF and 时间 line 1 (sunset, capture time) is computed from EXIF and the place – nothing is made up. Lines starting with ! use the accent colour.</div>
   </div>
   <div class="vcprev"><div class="sub" id="cprevmsg">Rendering preview…</div><div id="cprev"></div></div>`;
  const rowsById=Object.fromEntries(d.rows.map(r=>[r.id,r]));
  const read=()=>{c.no=el.querySelector('#vno').value.trim();c.subtitle=box.querySelector('#c_sub').value;c.card_title=box.querySelector('#c_title').value;
    c.cover_photo=box.querySelector('#c_photo').value;c.sections={};box.querySelectorAll('[data-sec]').forEach(x=>c.sections[x.dataset.sec]=x.value);
    t.cover.enabled=box.querySelector('#cc_on').checked;t.info.enabled=box.querySelector('#ci_on').checked;};
  const preview=async()=>{read();const msg=box.querySelector('#cprevmsg');
    try{const out=await renderCards(CARD,rowsById,false);
      box.querySelector('#cprev').innerHTML='';
      for(const [k,cv] of Object.entries(out)){if(k==='cover_9x16')continue;const im=document.createElement('img');im.src=cv.toDataURL('image/jpeg',0.85);im.title=k;box.querySelector('#cprev').appendChild(im);}
      msg.textContent='Preview (low-res). Export renders at full resolution.'+fontNote();}
    catch(e){msg.textContent='⚠ '+e.message;}};
  CARD_PREVIEW=preview;
  const changed=()=>{CARD_DIRTY=true;read();if(el._sum)el._sum();box.querySelectorAll('[data-k]').forEach(x=>{if(x.dataset.k){x.classList.toggle('draft',isDraft(x.dataset.k));}});
    clearTimeout(CARDT);CARDT=setTimeout(()=>{preview();saveCard(id,false).then(()=>{CARD_DIRTY=false;});},500);};
  box.querySelectorAll('input,textarea,select').forEach(x=>x.addEventListener(x.type==='checkbox'||x.tagName==='SELECT'?'change':'input',changed));
  el.querySelector('#vno').addEventListener('input',changed);
  const run=fields=>{read();clearTimeout(CARDT);return saveCard(id,false).then(()=>api('/api/ai-card',{name:PRJ.name,set:id,fields}))
    .then(a=>{CARD_DIRTY=false;if(a.skipped){toast('Nothing to fill');return;}watchJob(a);aiPoll();loadCard(el,id,d);}).catch(e=>toast(e.message));};
  box.querySelector('#c_ai').onclick=()=>{read();const empty=keys.filter(k=>!cardVal(c,k).trim());
    if(empty.length){run(empty);return;}
    if(confirm('所有字段都已经有内容。让 AI 全部重写吗？\n（你改过的文字会被替换，约 $0.03）'))run([...keys,'cover']);};
  box.querySelectorAll('.regen').forEach(b=>b.onclick=()=>run([b.dataset.f]));
  const ok=box.querySelector('#c_ok');if(ok)ok.onclick=()=>{read();c.ai={};clearTimeout(CARDT);saveCard(id,false).then(()=>loadCard(el,id,d));};
  preview();
  // first time a finished set is opened: AI writes the empty fields by itself (once)
  if(!busy&&!CARD.ai_tried&&CARD.status==='ready'&&keys.some(k=>!cardVal(c,k).trim()))
    api('/api/ai-card',{name:PRJ.name,set:id,auto:true}).then(a=>{if(a.running){watchJob(a);aiPoll();loadCard(el,id,d);}})
      .catch(()=>{const m=box.querySelector('#c_msg');if(m)m.textContent='AI is busy with another job – press ✨ AI 帮我填 when it’s done.';});
}
function saveCard(id,withTemplate){if(!CARD)return Promise.resolve();
  return api('/api/card-save',{name:PRJ.name,set:id,content:CARD.content,template:CARD.template}).then(r=>{syncNo(id,CARD&&CARD.content.no);return r;}).catch(e=>toast(e.message));}
function syncNo(id,no){const s=PRJ&&PRJ.suggestions.find(x=>x.id===id);no=no||'';if(s&&(s.post_no||'')!==no)replaceSet(Object.assign({},s,{post_no:no}));}
async function prepareCards(id,d,status){
  if(!CARD||!(CARD.template.cover.enabled||CARD.template.info.enabled))return;
  await saveCard(id,true);
  status('Rendering cover & info card at full resolution…');
  const out=await renderCards(CARD,Object.fromEntries(d.rows.map(r=>[r.id,r])),true);
  for(const [kind,cv] of Object.entries(out)){if(kind==='cover_9x16')continue;
    status(`Saving ${kind.replace('_',' ')}…`);
    const blob=await new Promise(ok=>cv.toBlob(ok,'image/png'));
    const r=await fetch(`/api/render-upload?name=${encodeURIComponent(PRJ.name)}&set=${encodeURIComponent(id)}&kind=${kind}`,{method:'POST',body:blob});
    if(!r.ok)throw new Error((await r.json()).error||'upload failed');
  }
}
/* ------------------------------------------------ ⚙️ 设置: 🎨 template chat + live preview */
let TPL=null;
async function loadTemplatePanel(){
  const box=$('#tplpanel');if(!box||!PRJ)return;
  try{TPL=await api('/api/template?name='+encodeURIComponent(PRJ.name));}catch(e){box.innerHTML=`<div class="sub">${esc(e.message)}</div>`;return;}
  const busy=AIJOB&&AIJOB.mode==='template';
  box.innerHTML=`<div class="tplchat">
     <div class="bar-row"><b>🎨 封面 &amp; 信息卡模板</b><span class="sub">${TPL.custom?'customised for this project':'default template'}</span></div>
     <div class="msgs">${TPL.chat.length?TPL.chat.map(m=>`<div class="msg ${m.role}">${esc(m.text)}${m.cost?`<span class="sub"> · $${m.cost.toFixed(3)}</span>`:''}</div>`).join(''):'<div class="sub">Tell the assistant how this project’s cover and info card should look – it edits the template, and the preview on the right updates. Every change is saved as a version you can go back to.</div>'}
       ${busy?'<div class="msg ai"><span class="spin sm"></span> 正在修改模板…</div>':''}</div>
     <textarea id="tplmsg" rows="3" placeholder="例：副标题再小一点、往下挪 40；封面顶部加一层淡淡的黑色渐变让字更清楚；信息卡背景再暗一点；新项目改成左上角大号编号的杂志风"></textarea>
     <div class="bar-row"><button id="tplsend" class="primary" ${busy?'disabled':''}>发送 · Send</button><span class="sub">AI, about a cent per message</span></div>
     <details><summary class="sub">Versions (${TPL.history.length})</summary>
       ${TPL.history.map(h=>`<div class="prow"><span class="sub">${new Date(h.time*1000).toLocaleString()}</span><span>${esc(h.note||'')}</span><button data-restore="${h.i}">Restore</button></div>`).join('')||'<div class="sub">No earlier versions yet.</div>'}
       <div class="bar-row" style="margin-top:6px"><button id="tplreset">Reset to the default template</button></div></details>
     <details><summary class="sub">JSON (advanced)</summary><textarea id="tpljson" rows="14" spellcheck="false">${esc(JSON.stringify(TPL.template,null,1))}</textarea>
       <button id="tplsavejson">Save JSON</button></details>
   </div>
   <div class="tplprev"><div class="sub" id="tplprevmsg">${TPL.sample?'Rendering preview…':'No finished photo yet – export one photo of any set from Pixelmator to see a preview.'}</div><div id="tplimgs"></div></div>`;
  {const m=box.querySelector('.msgs');if(m)m.scrollTop=m.scrollHeight;}  // newest message in view
  const setT=b=>api('/api/template-set',Object.assign({name:PRJ.name},b)).then(()=>{toast('Template saved');loadTemplatePanel();}).catch(e=>toast(e.message));
  box.querySelector('#tplsend').onclick=()=>{const m=box.querySelector('#tplmsg').value.trim();if(!m)return;
    api('/api/template-chat',{name:PRJ.name,message:m}).then(a=>{watchJob(a);aiPoll();loadTemplatePanel();}).catch(e=>toast(e.message));};
  box.querySelectorAll('[data-restore]').forEach(b=>b.onclick=()=>setT({restore:+b.dataset.restore}));
  box.querySelector('#tplreset').onclick=()=>{if(confirm('Go back to the default template? (the current one stays in Versions)'))setT({reset:true});};
  box.querySelector('#tplsavejson').onclick=()=>{let t;try{t=JSON.parse(box.querySelector('#tpljson').value);}catch(e){toast('Not valid JSON: '+e.message);return;}setT({template:t});};
  if(TPL.sample)previewTemplate(box);
}
async function previewTemplate(box){
  const msg=box.querySelector('#tplprevmsg');
  try{
    const [d,ci]=await Promise.all([api(`/api/versions?name=${encodeURIComponent(PRJ.name)}&set=${encodeURIComponent(TPL.sample)}`),
                                    api(`/api/cardinfo?name=${encodeURIComponent(PRJ.name)}&set=${encodeURIComponent(TPL.sample)}`)]);
    const c=JSON.parse(JSON.stringify(ci.content)),S=c.sections||{};
    // sample text for empty fields – preview only, nothing is saved
    c.no=c.no||'14';c.subtitle=c.subtitle||'（示例）这一篇的情绪，一句话';c.card_title=c.card_title||'（示例）鹄沼海岸 · 拍摄信息';
    if(!d.rows.some(r=>r.id===c.cover_photo&&r.master))c.cover_photo=(d.rows.find(r=>r.master)||{}).id;
    TPL.template.info.sections.forEach(k=>{if(!S[k])S[k]=k==='时间'?'（示例）日落 16:31 · 最佳 16:45–17:10\n! （示例）一句关键提示':`（示例）${k}…`;});
    c.sections=S;
    const out=await renderCards({template:TPL.template,content:c,project:TPL.project,set_title:ci.set_title,set_theme:ci.set_theme},
                                Object.fromEntries(d.rows.map(r=>[r.id,r])),false);
    const imgs=box.querySelector('#tplimgs');imgs.innerHTML='';
    for(const [k,cv] of Object.entries(out)){const im=document.createElement('img');im.src=cv.toDataURL('image/jpeg',0.85);im.title=k;imgs.appendChild(im);}
    msg.textContent='Preview with sample text (your real text is filled in per post in 🖼 成图).'+fontNote();
  }catch(e){msg.textContent='⚠ '+e.message;}
}
/* ------------------------------------------------ one right-click menu for a photo of a set (thumbnails, large view, 成图) */
async function photoMenu(e,ph,setId,opts={}){
  e.preventDefault();const P=PRJ,oi=await openItems(ph.shoot,ph.stem);
  const go=()=>{if(opts.close)opts.close();JUMP=ph.stem;location.hash='#/shoot/'+encodeURIComponent(ph.shoot);};
  pmenu(e,ph.stem,[
    ...(setId?[['✕ 从这组剔除 · Remove from this set',()=>editSet(setId,'remove',ph.id).then(s=>{if(s&&opts.removed)opts.removed(s);})],null]:[]),
    ...oi,null,
    ...(AUTHOR?[['✍️ 以这张开始新的一篇',()=>{if(opts.close)opts.close();authorNew(ph.id);}],null]:[]),
    ['Mark this photo as posted…',()=>postPhotos(P.name,[ph.id],()=>{if(opts.close)opts.close();openProject(P.name);})],
    ['Already posted – add to an earlier post…',()=>pickPost(P,ph.id)],null,
    ['Open in shoot',go]]);
}
/* ------------------------------------------------ live edit status: exports / .pxd saves show up by themselves */
let ESIG={},ESBUSY=false,VPEND=null,CARD_DIRTY=false;
async function refreshEdits(force){
  if(ESBUSY||view!=='project'||!PRJ||document.hidden)return;
  const vo=$('#ver'),vopen=!!(vo&&vo.style.display==='flex');
  if(!force&&!vopen&&PTAB!=='queued'&&PTAB!=='ready')return;
  ESBUSY=true;
  try{const r=await api('/api/edit-states?name='+encodeURIComponent(PRJ.name));
    for(const [id,x] of Object.entries(r.sets)){
      const s=PRJ.suggestions.find(y=>y.id===id),prev=ESIG[id];ESIG[id]=x.sig;
      if(s&&JSON.stringify(s.edit_state||{})!==JSON.stringify(x.states)){s.edit_state=x.states;replaceSet(s);}
      if(vopen&&vo.dataset.set===id&&prev!==undefined&&prev!==x.sig)refreshVersions(id);
    }}catch(e){}
  ESBUSY=false;
}
async function refreshVersions(id,force,withCard){
  const el=$('#ver');if(!el||el.style.display!=='flex'||el.dataset.set!==id)return;
  try{const d=await api(`/api/versions?name=${encodeURIComponent(PRJ.name)}&set=${encodeURIComponent(id)}`);
    if(el._patch)el._patch(d,withCard);else drawVersions(el,id,d);}catch(e){}
}
setInterval(()=>refreshEdits(false),4000);
window.addEventListener('focus',()=>refreshEdits(true));
document.addEventListener('visibilitychange',()=>{if(!document.hidden)refreshEdits(true);});
/* ------------------------------------------------ fonts: the series font ships with PhotoFlow */
let FONTS_P=null,FONT_OK=null;
function loadFonts(){
  if(!FONTS_P)FONTS_P=Promise.all([['Light',300],['Regular',400],['Bold',700]].map(([n,w])=>
    new FontFace('Noto Serif CJK SC',`url(/font/NotoSerifSC-${n}.otf)`,{weight:String(w)}).load()
      .then(f=>{document.fonts.add(f);return true;}).catch(()=>false))).then(r=>FONT_OK=r.every(Boolean));
  return FONTS_P;
}
function fontNote(){return FONT_OK===false?' ⚠ Noto Serif CJK SC didn’t load – this preview uses a fallback font.':'';}
/* ------------------------------------------------ ✍️ 作者模式: a post starts from one photo you choose and one sentence */
let AUTHOR=false;
const rollLabel=()=>AUTHOR?'🎲 灵感':'🎲 摇一摇';
async function authorNew(preset){
  if(preset){const intent=prompt('✍️ 这一篇你想说什么？\n一句话就好，比如「傍晚大家都不想回家」。它会写在卡片最上面，也是封面副标题的初稿。','');
    if(intent===null)return;return startAuthor(preset,intent);}
  const el=pkEl();
  el.innerHTML='<div class="pkbox"><div class="sub">Loading…</div></div>';el.style.display='flex';
  let d;try{d=await api('/api/author-pool?name='+encodeURIComponent(PRJ.name));}catch(e){toast(e.message);el.style.display='none';return;}
  let only=d.photos.some(p=>p.picked),sel=null;
  const draw=()=>{const f=el.querySelector('#anf').value.trim();let last='';
    const list=d.photos.filter(p=>(!only||p.picked)&&(!f||(p.shoot+' '+p.stem).includes(f)));
    el.querySelector('.pkgrid').innerHTML=list.map(p=>{const h=p.shoot!==last?`<div class="pkhd">${esc(p.shoot)}</div>`:'';last=p.shoot;
      return h+`<div class="pkit${sel===p.id?' on':''}" data-id="${esc(p.id)}"><img loading="lazy" src="${pthumb(p)}">${p.busy?'<span class="ori" style="background:#bdbdbd">已在待修图</span>':''}<div class="sub">${esc(p.stem)}</div></div>`;}).join('')||'<div class="sub">No photos.</div>';};
  el.innerHTML=`<div class="pkbox"><div class="bar-row"><b>✍️ 新的一篇 · 从一张照片开始</b><span class="sub">选一张你真正有感觉的照片</span>
    <label class="sub"><input type="checkbox" id="anpk" ${only?'checked':''}> 只看 Pick 过的</label>
    <input id="anf" placeholder="filter: 1122, 鵠沼…" style="margin-left:auto"><button id="anx">Cancel</button></div>
    <div class="pkgrid"></div>
    <div class="anfoot"><img id="anprev" style="display:none"><div style="flex:1;display:flex;flex-direction:column;gap:6px">
      <textarea id="anint" rows="2" placeholder="这一篇你想说什么？一句话就好，比如「傍晚大家都不想回家」——它会写在卡片最上面，也是封面副标题的初稿"></textarea>
      <div class="bar-row"><button id="ango" class="primary" disabled>开始这一篇 →</button><span class="sub" id="anmsg">先选一张照片</span></div></div></div></div>`;
  draw();
  el.querySelector('#anf').oninput=draw;
  el.querySelector('#anpk').onchange=e=>{only=e.target.checked;draw();};
  el.querySelector('#anx').onclick=()=>el._close();
  el._close=()=>{const t=el.querySelector('#anint');if(t&&t.value.trim()&&!confirm('放弃这一篇？你写的那句话不会保存。'))return;el.style.display='none';};
  el.onclick=e=>{const it=e.target.closest('.pkit');if(!it)return;
    sel=it.dataset.id;const p=d.photos.find(x=>x.id===sel);el.querySelectorAll('.pkit.on').forEach(x=>x.classList.remove('on'));it.classList.add('on');
    const pv=el.querySelector('#anprev');pv.src=pthumb(p,'preview');pv.style.display='';el.querySelector('#ango').disabled=false;
    el.querySelector('#anmsg').textContent=p.stem+' · '+p.shoot+(p.busy?' – 这张已经在另一组待修图里了':'');el.querySelector('#anint').focus();};
  el.querySelector('#ango').onclick=()=>{if(sel){el.style.display='none';startAuthor(sel,el.querySelector('#anint').value);}};
}
function startAuthor(photo,intent){
  return api('/api/author-new',{name:PRJ.name,photo,intent}).then(async s=>{
    await openProject(PRJ.name);setTab('queued');
    const c=app.querySelector(`.sug[data-id="${s.id}"]`);if(c)c.scrollIntoView({block:'center'});
    toast('新的一篇开始了 – 现在挑其余的照片',3500);openPicker(s.id);}).catch(e=>toast(e.message));
}
/* your own words for a post – title, body, tags (and the sentence it is about) */
function editText(id){
  const s=PRJ.suggestions.find(x=>x.id===id)||(PRJ.roll||[]).find(x=>x.id===id);if(!s)return;
  const el=pkEl();
  el.style.display='flex';
  el.innerHTML=`<div class="pkbox tebox"><div class="bar-row"><b>✏️ 文案</b><span class="sub">你自己的话 · 导出时写进 小红书/…_caption.txt</span><button id="tex" style="margin-left:auto">Cancel</button><button id="tesave" class="primary">Save</button></div>
    ${s.source==='author'?`<label class="sub">这一篇想说的话</label><input id="te_int" value="${esc(s.intent||'')}">`:''}
    <label class="sub">小红书标题 <span id="te_n"></span></label><input id="te_title" value="${esc(fillNo(s.title,s.post_no))}" placeholder="≤20 字，不带编号">
    <label class="sub">正文</label><textarea id="te_cap" rows="12">${esc(fillNo(s.caption,s.post_no))}</textarea>
    <label class="sub">标签</label><input id="te_tags" value="${esc((s.tags||[]).join(' '))}" placeholder="#湘南101 #江之岛 …"></div>`;
  const n=()=>{const v=[...el.querySelector('#te_title').value].length;el.querySelector('#te_n').textContent=`${v}/20`;el.querySelector('#te_n').style.color=v>20?'#ff8a65':'';};
  n();el.querySelector('#te_title').oninput=n;
  const vals=()=>[...el.querySelectorAll('input,textarea')].map(x=>x.value).join('\u0001'),start=vals();
  el._close=()=>{if(vals()!==start&&!confirm('文案还没保存，关掉会丢失修改。确定关闭吗？'))return;el.style.display='none';};
  el.querySelector('#tex').onclick=()=>el._close();
  el.querySelector('#te_cap').addEventListener('keydown',e=>{if(e.key==='Enter'&&(e.metaKey||e.ctrlKey)){e.preventDefault();el.querySelector('#tesave').click();}});
  el.querySelector('#te_title').focus();
  el.querySelector('#tesave').onclick=()=>{const b={name:PRJ.name,set:id,title:el.querySelector('#te_title').value,caption:el.querySelector('#te_cap').value,tags:el.querySelector('#te_tags').value};
    const i=el.querySelector('#te_int');if(i)b.intent=i.value;
    api('/api/set-text',b).then(s2=>{el.style.display='none';replaceSet(s2);toast('Saved');const vo=$('#ver');if(vo&&vo.style.display==='flex'&&vo.dataset.set===id)refreshVersions(id,true);}).catch(e=>toast(e.message));};
}
/* ------------------------------------------------ overlays: click the dark background or press Esc to close */
function bindBackdrop(el,isBg,close){
  if(el._bd)return;el._bd=true;let down=false;
  el.addEventListener('mousedown',e=>{down=isBg(e.target);},true);   // only a click that also started on the background
  el.addEventListener('click',e=>{const bg=down&&isBg(e.target);down=false;if(bg){e.stopPropagation();(el._close||close)();}},true);
}
function pkEl(){let el=$('#pk');if(!el){el=document.createElement('div');el.id='pk';document.body.appendChild(el);}
  bindBackdrop(el,t=>t===el,()=>{el.style.display='none';});el._close=null;el.onclick=null;return el;}
const shown=id=>{const x=$(id);return !!x&&!!x.style.display&&x.style.display!=='none';};
window.addEventListener('keydown',e=>{if(e.key!=='Escape')return;
  if(shown('#pm'))$('#pm').style.display='none';
  else if(shown('#lb'))closeLB();
  else if(shown('#pk')&&shown('#rt')){const k=$('#pk');(k._close||(()=>{k.style.display='none';}))();}
  else if(shown('#rt'))closeRT();
  else if(shown('#crp')){const c=$('#crpcancel');if(c)c.click();}
  else if(shown('#ver')){const v=$('#ver');(v._close||(()=>{v.style.display='none';}))();}
  else if(shown('#pk')){const k=$('#pk');(k._close||(()=>{k.style.display='none';}))();}
  else if(typeof PHSEL!=='undefined'&&PHSEL.size){PHSEL.clear();drawPhotos(false);}
  else return;
  e.preventDefault();e.stopImmediatePropagation();},true);
/* ------------------------------------------------ 📷 全部照片: browse every photo of the project (⧉ similar photos stacked) */
let PH=null,PHF='all',PHQ='',PHD='',PHT=null,PHSEL=new Set(),PHANCHOR=null;
let PHSTACK=(()=>{try{return localStorage.getItem('pf_phstack')!=='0';}catch(e){return true;}})();
const PHFILTERS=[['all','全部'],['picked','Pick 过'],['plain','未标记'],['done','已修完'],['inset','在待修图 / 成图里'],['posted','已发布'],['rejected','Rejected']];
function phMatch(p,f){return f==='all'?!p.rejected:f==='picked'?p.picked:f==='plain'?!p.picked&&!p.rejected:f==='done'?p.state==='done'
  :f==='inset'?!!p.set:f==='posted'?p.posted:f==='rejected'?p.rejected:true;}
async function phFetch(){const name=PRJ.name;const d=await api('/api/project-photos?name='+encodeURIComponent(name));
  if(!PRJ||PRJ.name!==name)return null;PH={name,photos:d.photos,fp:d.fp||{}};
  if(PHD&&!PH.photos.some(p=>p.shoot===PHD))PHD='';  // folder renamed or no longer in the project
  return PH;}
async function loadPhotos(){
  if(!PRJ)return;const name=PRJ.name;
  if(PH&&PH.name===name)drawPhotos(true);else{PH=null;PHSEL.clear();try{PHD=localStorage.getItem('pf_phdir_'+name)||'';}catch(e){PHD='';}const g=$('#phgrid');if(g)g.innerHTML='<div class="sub">Loading photos…</div>';}
  try{if(!await phFetch())return;}catch(e){toast(e.message);return;}
  drawPhotos(true);
  clearTimeout(PHT);if(PH.fp.running)PHT=setTimeout(()=>{if(view==='project'&&PTAB==='photos')loadPhotos();},3000);  // fingerprints still being made
}
function phFound(){const q=PHQ.trim();return PH.photos.filter(p=>phMatch(p,PHF)&&(!q||(p.stem+' '+p.shoot+' '+(p.subject||'')+' '+(p.tags||[]).join(' ')).includes(q)));}
function phList(){return phFound().filter(p=>!PHD||p.shoot===PHD);}
/* folder column: click a folder (or W / S) to see only its photos; counts follow the filter and the search */
function phFolders(){return [...new Set(PH.photos.map(p=>p.shoot))];}  // photos come newest folder first
function drawFolders(){
  const el=$('#phdirs');if(!el)return;const dirs=phFolders(),key=PH.name+'|'+dirs.join('|'),cnt={};let all=0;
  phFound().forEach(p=>{cnt[p.shoot]=(cnt[p.shoot]||0)+1;all++;});
  if(el.dataset.key!==key){  // built once, then only counts and the selection change (no flicker, keeps its scroll)
    el.dataset.key=key;
    const cover=d=>{const m=PH.photos.filter(p=>p.shoot===d&&!p.rejected);return m.find(p=>p.picked&&p.rep)||m.find(p=>p.rep)||m[0];};
    el.innerHTML=`<button data-d=""><span class="phdn">全部文件夹</span><span class="n"></span></button>`+dirs.map(d=>{const c=cover(d);
      return `<button data-d="${esc(d)}" title="${esc(d)}">${c?`<img loading="lazy" src="${pthumb(c)}">`:''}<span class="phdn">${esc(d)}</span><span class="n"></span></button>`;}).join('')
      +'<div class="sub phdk">W / S 上一个 / 下一个文件夹</div>';
    el.onclick=e=>{const b=e.target.closest('[data-d]');if(b)setFolder(b.dataset.d);};}
  el.querySelectorAll('[data-d]').forEach(b=>{const n=b.dataset.d?cnt[b.dataset.d]||0:all;
    b.querySelector('.n').textContent=n;b.classList.toggle('on',b.dataset.d===PHD);b.classList.toggle('none',!n);});
}
function setFolder(d){
  if(d===PHD)return;PHD=d;try{localStorage.setItem('pf_phdir_'+PH.name,d);}catch(e){}
  drawPhotos(true);phTop();
  const b=$('#phdirs .on');if(b)b.scrollIntoView({block:'nearest',inline:'nearest'});
}
document.addEventListener('keydown',e=>{
  if(view!=='project'||PTAB!=='photos'||!PH||e.metaKey||e.ctrlKey||e.altKey)return;
  const k=e.key.toLowerCase();if(k!=='w'&&k!=='s')return;
  if(/^(INPUT|TEXTAREA|SELECT)$/.test((document.activeElement||{}).tagName)||['#lb','#pk','#ver','#crp','#pm','#rt'].some(shown))return;
  const all=['',...phFolders()],i=all.indexOf(PHD)+(k==='s'?1:-1);
  e.preventDefault();if(i>=0&&i<all.length)setFolder(all[i]);
});
function phTiles(list){  // one tile per photo – or per ⧉ stack (its cover photo) when stacking is on
  if(!PHSTACK)return list.map(p=>({p,n:1}));
  const seen=new Map(),out=[];
  list.forEach(p=>{if(!p.stack||p.n<2){out.push({p,n:1});return;}
    const t=seen.get(p.stack);if(t){if(p.rep)t.p=p;t.k++;return;}
    const nt={p,n:p.n,k:1,stack:p.stack};seen.set(p.stack,nt);out.push(nt);});
  return out;
}
function drawPhotos(withBar){
  const bar=$('#phbar'),box=$('#phgrid');if(!bar||!box||!PH)return;
  drawFolders();
  if(withBar||!bar.firstChild){
    const here=PH.photos.filter(p=>!PHD||p.shoot===PHD),fp=PH.fp||{},nst=new Set(here.filter(p=>p.stack&&p.n>1).map(p=>p.stack)).size;
    bar.innerHTML=`<span class="seg" id="phf">${PHFILTERS.map(([k,l])=>`<button data-f="${k}" class="${PHF===k?'on':''}" ${k==='all'?'title="All photos except Rejected"':''}>${l} <span class="n">${here.filter(p=>phMatch(p,k)).length}</span></button>`).join('')}</span>
      <label class="sub" title="Photos taken seconds apart that look alike are shown as one – click a stack to choose its cover"><input type="checkbox" id="phst" ${PHSTACK?'checked':''}> ⧉ 叠起相似照片${nst?` (${nst} 摞)`:''}</label>
      ${fp.running?`<span class="sub">🔍 正在识别相似照片 ${fp.done}/${fp.total}…</span>`:''}
      <input id="phq" placeholder="搜索：文件名、拍摄、富士山、剪影…" value="${esc(PHQ)}">`;
    bar.querySelector('#phf').onclick=e=>{const b=e.target.closest('[data-f]');if(!b||b.dataset.f===PHF)return;PHF=b.dataset.f;
      bar.querySelectorAll('#phf [data-f]').forEach(x=>x.classList.toggle('on',x.dataset.f===PHF));drawPhotos(false);phTop();};
    bar.querySelector('#phq').oninput=e=>{PHQ=e.target.value;drawPhotos(false);};
    bar.querySelector('#phst').onchange=e=>{PHSTACK=e.target.checked;try{localStorage.setItem('pf_phstack',PHSTACK?'1':'0');}catch(er){}drawPhotos(false);};}
  const tiles=phTiles(phList()),groups=[];let last=null;
  tiles.forEach((t,i)=>{t.i=i;if(!last||last.shoot!==t.p.shoot){last={shoot:t.p.shoot,items:[]};groups.push(last);}last.items.push(t);});
  const tags=p=>[p.rejected?'<span class="rj">✕ Rejected</span>':p.picked?'<span class="pk">Pick</span>':'',
    p.state==='done'?'<span class="dn">已修完</span>':p.state==='editing'?'<span class="ed">修图中</span>':'',
    p.set==='ready'?'<span>成图</span>':p.set==='queued'?'<span>待修图</span>':'',p.posted?'<span>📮 已发</span>':''].join('');
  const sel=t=>t.stack?PH.photos.some(x=>x.stack===t.stack&&PHSEL.has(x.id)):PHSEL.has(t.p.id);
  box.innerHTML=groups.map(g=>`<div class="phhd">${esc(g.shoot)} <span class="sub">${g.items.length}</span></div>
    <div class="phgrid">${g.items.map(t=>`<div class="phit${sel(t)?' sel':''}" data-i="${t.i}" title="${esc(t.p.stem)}${t.p.subject?' · '+esc(t.p.subject):''}${t.n>1?` · ⧉ ${t.n} 张相似照片 – 点开选代表`:''}"><img loading="lazy" src="${pthumb(t.p)}">${t.n>1?`<span class="stk">⧉ ${t.n}</span>`:''}<div class="phtags">${tags(t.p)}</div></div>`).join('')}</div>`).join('')
    ||'<div class="sub" style="padding:10px 0">No photos match.</div>';
  const flat=tiles.map(t=>t.p);
  /* choose several: ⇧-drag, ⇧-click (range), ⌘-click. A stack counts as a whole for ⧉ 合并; opening takes the photo you see */
  const idsOf=t=>t.stack?PH.photos.filter(x=>x.stack===t.stack).map(x=>x.id):[t.p.id],paint=()=>{box.querySelectorAll('.phit').forEach(el=>el.classList.toggle('sel',sel(tiles[+el.dataset.i])));phSelBar();};
  box._mq={start:()=>{box._base=new Set(PHSEL);},hits:els=>{PHSEL=new Set(box._base);els.forEach(el=>idsOf(tiles[+el.dataset.i]).forEach(id=>PHSEL.add(id)));paint();}};
  if(!box._mqOn){box._mqOn=true;bindMarquee(box,{scroller:()=>app.querySelector('.dash'),axis:()=>'y',item:'.phit',start:()=>box._mq.start(),hits:x=>box._mq.hits(x)});}
  box.onclick=e=>{if(MQCLICK)return;const it=e.target.closest('.phit');if(!it)return;const i=+it.dataset.i,t=tiles[i];
    if(e.shiftKey){const a=PHSEL.size?tiles.findIndex(x=>x.p.id===PHANCHOR):-1,b=a<0?i:a;
      for(let j=Math.min(b,i);j<=Math.max(b,i);j++)idsOf(tiles[j]).forEach(id=>PHSEL.add(id));if(a<0)PHANCHOR=t.p.id;paint();return;}
    if(e.metaKey||e.ctrlKey){const on=sel(t);idsOf(t).forEach(id=>on?PHSEL.delete(id):PHSEL.add(id));PHANCHOR=t.p.id;paint();return;}
    if(t.n>1)openStack(t.p.id);else lightbox(flat,+it.dataset.i,null);};
  box.oncontextmenu=e=>{const it=e.target.closest('.phit');if(!it)return;const t=tiles[+it.dataset.i];
    if(sel(t)&&phChosen().length>1)phSelMenu(e);else photoMenu(e,t.p,null);};
  phSelBar();
}
function phChosen(){  // the photos you see as chosen: one per stack – the one shown on its tile
  const by=new Map(),rank=p=>(phMatch(p,PHF)?2:0)+(p.rep?1:0);
  PH.photos.forEach(p=>{if(!PHSEL.has(p.id))return;const k=PHSTACK&&p.stack&&p.n>1?p.stack:p.id,c=by.get(k);if(!c||rank(p)>rank(c))by.set(k,p);});
  return [...by.values()];}
async function phSelMenu(e){
  e.preventDefault();const ps=phChosen(),list=await apps(false),def=lastApp(list,false);
  pmenu(e,`已选 ${ps.length} 张`,[...(def?[def,...list.filter(a=>a!==def)]:list).map(a=>[`Open ${ps.length} in ${a.name}`,()=>openMany(ps,a)]),
    ...(list.length?[]:[[`Open ${ps.length} with default app`,()=>openMany(ps,'default')]]),
    [`Show ${ps.length} in Finder`,()=>openMany(ps,'finder')],null,['取消选择',()=>{PHSEL.clear();drawPhotos(false);}]]);
}
document.addEventListener('keydown',e=>{  // ⌘A: everything shown now
  if(view!=='project'||PTAB!=='photos'||!PH||!e.metaKey||e.shiftKey||e.altKey||e.ctrlKey||e.key.toLowerCase()!=='a')return;
  if(/^(INPUT|TEXTAREA|SELECT)$/.test((document.activeElement||{}).tagName)||['#lb','#pk','#ver','#crp','#pm','#rt'].some(shown))return;
  e.preventDefault();phTiles(phList()).forEach(t=>(t.stack?PH.photos.filter(x=>x.stack===t.stack):[t.p]).forEach(p=>PHSEL.add(p.id)));drawPhotos(false);
});
async function phSelBar(){
  let el=$('#phsel');if(!el){el=document.createElement('div');el.id='phsel';document.body.appendChild(el);}
  const n=PHSEL.size,on=()=>PHSEL.size&&view==='project'&&PTAB==='photos';if(!on()){el.style.display='none';return;}
  const def=lastApp(await apps(false),false);if(!on()||PHSEL.size!==n)return;el.style.display='flex';const ps=phChosen();
  el.innerHTML=`<span>已选 ${ps.length} 张${n>ps.length?` <span class="sub">（含叠起的共 ${n} 张）</span>`:''}</span>${def?`<button class="primary" id="phopen">在 ${esc(def.name)} 打开 ${ps.length} 张</button>`:''}<button id="phmerge" ${n<2?'disabled':''}>⧉ 合并成一摞</button><button id="phclr">取消</button><span class="sub">⇧ 拖动 / ⌘ 点选 · 右键更多</span>`;
  if(def)el.querySelector('#phopen').onclick=()=>openMany(phChosen(),def);
  el.querySelector('#phclr').onclick=()=>{PHSEL.clear();drawPhotos(false);};
  el.querySelector('#phmerge').onclick=()=>api('/api/stack',{name:PRJ.name,op:'merge',ids:[...PHSEL]}).then(d=>{PH.photos=d.photos;PHSEL.clear();
    drawPhotos(true);toast('⧉ 合并成一摞了 – 点开可以选代表');}).catch(e=>toast(e.message));
}
function openStack(anchor){
  const el=pkEl();el.style.display='flex';
  const act=(op,ids,msg)=>api('/api/stack',{name:PRJ.name,op,ids}).then(d=>{PH.photos=d.photos;draw();drawPhotos(true);if(msg)toast(msg);}).catch(e=>toast(e.message));
  const draw=()=>{
    const a=PH.photos.find(p=>p.id===anchor),mem=a&&a.stack?PH.photos.filter(p=>p.stack===a.stack):[];
    if(mem.length<2){el.style.display='none';return;}
    el.innerHTML=`<div class="pkbox stkbox"><div class="bar-row"><b>⧉ 相似照片 · ${mem.length} 张</b><span class="sub">${esc(mem[0].shoot)} · ★ 代表会显示在全部照片里；🎲 摇一摇和 AI 只用代表这一张</span><button id="skx" style="margin-left:auto">完成</button></div>
      <div class="stkgrid">${mem.map((p,i)=>`<div class="stkit${p.rep?' rep':''}"><img data-i="${i}" loading="lazy" src="${pthumb(p,'preview')}" title="Click: view large">
        <div class="stkbar">${p.rep?'<b class="stkrep">★ 代表</b>':`<button data-a="cover" data-i="${i}">★ 设为代表</button>`}
          <button data-a="pick" data-i="${i}" class="${p.picked?'on':''}">${p.picked?'✓ Picked':'Pick'}</button>
          <button data-a="remove" data-i="${i}" title="Take this photo out of the stack">移出</button></div>
        <div class="sub">${esc(p.stem)}${p.score!=null&&!AUTHOR?' · '+p.score+'/10':''}${p.state==='done'?' · 已修完':''}${p.set?' · '+(p.set==='ready'?'成图':'待修图'):''}</div></div>`).join('')}</div>
      <div class="bar-row"><button id="sksplit" title="Every photo stands alone again">拆开整摞</button><span class="sub">点照片看大图 · Esc 或点黑色背景关闭</span></div></div>`;
    el.querySelector('#skx').onclick=()=>{el.style.display='none';};
    el.querySelector('#sksplit').onclick=()=>act('split',[anchor],'拆开了');
    el.querySelector('.stkgrid').onclick=e=>{const b=e.target.closest('[data-a]'),im=e.target.closest('img[data-i]');
      if(im){lightbox(mem,+im.dataset.i,null);return;}if(!b)return;const p=mem[+b.dataset.i];
      if(b.dataset.a==='cover'){anchor=p.id;act('cover',[p.id],'★ '+p.stem+' 现在是这一摞的代表');}
      else if(b.dataset.a==='remove'){if(p.id===anchor)anchor=(mem.find(x=>x.id!==p.id)||{}).id;act('remove',[p.id],p.stem+' 移出了这一摞');}
      else api('/api/mark',{shoot:p.shoot,stems:[p.stem],action:p.picked?'clear':'pick'}).then(()=>phFetch()).then(()=>{draw();drawPhotos(true);}).catch(er=>toast(er.message));};
  };
  draw();
}
function phTop(){const d=app.querySelector('.dash'),tb=$('#ptabs');if(!d||!tb||!tb.previousElementSibling)return;
  const top=tb.previousElementSibling.getBoundingClientRect().bottom-d.getBoundingClientRect().top+d.scrollTop;if(d.scrollTop>top)d.scrollTop=top;}
/* ------------------------------------------------ 🪄 自动修图: preview, compare, talk, accept */
let RT=null;  // {id, d: payload, i: photo index, whole: chat for the whole set, raw: original while E / mouse is held, pin: original by click, cmp: side by side}
function rtEl(){let el=$('#rt');if(!el){el=document.createElement('div');el.id='rt';document.body.appendChild(el);
    bindBackdrop(el,t=>t===el,closeRT);}return el;}
function closeRT(){const el=$('#rt'),t=el&&el.querySelector('#rtmsg');
  if(t&&t.value.trim()&&!confirm('你写的修改意见还没发送，关掉会丢失。确定关闭吗？'))return;if(el)el.style.display='none';RT=null;}
const rtUrl=(p,L)=>`/rt?name=${encodeURIComponent(PRJ.name)}&set=${encodeURIComponent(RT.id)}&photo=${encodeURIComponent(p.id)}&dir=${L}&k=${p.v[L].k}`;
const rtBusy=()=>AIJOB&&(AIJOB.mode==='retouch'||AIJOB.mode==='rtchat')&&RT&&AIJOB.set===RT.id?AIJOB:null;
function startRetouch(id,more){
  return api('/api/ai-retouch',{name:PRJ.name,set:id,more:!!more}).then(a=>{watchJob(a);aiPoll();if(RT&&RT.id===id)drawRT();}).catch(e=>toast(e.message,5000));}
async function openRetouch(id,start){
  const el=rtEl();RT={id,d:null,i:0,whole:false,raw:false,pin:false,cmp:localStorage.getItem('pf_rtcmp')==='1'};el.style.display='flex';el.innerHTML='<div class="rtbox"><div class="sub">Loading…</div></div>';
  await loadRT();
  if(RT&&RT.id===id&&start&&!RT.d.dirs.length)startRetouch(id);
}
async function loadRT(){
  if(!RT)return;const id=RT.id;let d;
  try{d=await api(`/api/retouch?name=${encodeURIComponent(PRJ.name)}&set=${encodeURIComponent(id)}`);}catch(e){toast(e.message);return;}
  if(!RT||RT.id!==id)return;
  const first=!RT.d;RT.d=d;RT.i=Math.min(RT.i,Math.max(0,d.rows.length-1));
  if(first){const j=d.rows.findIndex(r=>r.dir&&!r.out);if(j>=0)RT.i=j;}
  drawRT();rtSync();
}
function rtOp(op,ids,extra){return api('/api/retouch',Object.assign({name:PRJ.name,set:RT.id,op,ids},extra||{})).then(d=>{if(RT){RT.d=d;drawRT();rtSync();}return d;}).catch(e=>toast(e.message,6000));}
function drawRT(){
  const el=$('#rt');if(!el||!RT||!RT.d)return;const d=RT.d,busy=rtBusy(),keep=el.querySelector('#rtmsg'),text=keep?keep.value:'',foc=keep&&document.activeElement===keep;
  const rows=d.rows,p=rows[RT.i],dir=d.dirs.find(x=>x.id===p.dir),ver=p.dir&&p.v[p.dir],cmp=RT.cmp,raw=RT.raw||RT.pin,miss=rows.filter(r=>!r.dir&&r.state!=='done').length,nOut=rows.filter(r=>r.out&&r.out.same).length,nEd=rows.filter(r=>r.dir).length;
  const wait=s=>`<div class="rtwait"><div class="spin"></div><div id="rtstep">${esc(s||'🪄 …')}</div><div class="sub">可以先关掉去做别的，修好了会通知你。</div></div>`;
  el.innerHTML=`<div class="rtbox">
   <div class="bar-row"><b>🪄 自动修图</b><span class="sub">${esc(d.title)}</span><span class="sub" style="margin-left:auto">${nEd?`已采用 ${nOut} / ${nEd}`:''}</span><button id="rtx">关闭</button></div>
   <div class="rtmain">
    <div class="rtleft">
     <div class="rtview${cmp?' cmp':''}">${ver&&cmp?`<figure><img id="rtbig" src="${rtUrl(p,p.dir)}" title="右键：更多"><span class="rtlab">修过${dir?' · '+esc(dir.name):''}</span></figure><figure><img src="${pthumb(p,'preview')}"><span class="rtlab">原片</span></figure>`
        :ver?`<img id="rtbig" src="${raw?pthumb(p,'preview'):rtUrl(p,p.dir)}" title="按住 E 或按住鼠标：看原片 · 右键：更多">`
        :p.state==='done'?`<img src="${pthumb(p,'preview')}"><span class="rtlab">这张你已经自己修完了，没有动它</span>`:`<img src="${pthumb(p,'preview')}"><span class="rtlab">还没有自动修</span>`}
       ${ver&&!cmp&&raw?'<span class="rtlab raw">原片</span>':''}
       ${ver?`<div class="rtvbtns">${cmp?'':`<button id="rtorig" class="${RT.pin?'on':''}" title="点一下换成原片，再点换回来（也可以按住 E 或按住图片）">${RT.pin?'◐ 看修过的':'◐ 原片'}</button>`}<button id="rtcmp" class="${cmp?'on':''}" title="左边修过的，右边原片 · Q">⇆ 并排对比</button></div>`:''}
       ${busy&&(busy.mode==='retouch'||ver)?wait(busy.step):''}</div>
     <div class="rtstrip">${rows.map((r,k)=>`<button data-k="${k}" class="${k===RT.i?'on':''}" title="${esc(r.stem)}"><img src="${r.dir?rtUrl(r,r.dir):pthumb(r)}">${r.out&&r.out.same?'<span class="ok">✓</span>':r.state==='done'&&!r.dir?'<span class="ok">已修完</span>':''}</button>`).join('')}</div>
     <div class="sub rtkeys">A / D 换照片 · W / S 换方向 · 按住 E 看原片 · Q 并排对比 · Esc 关闭</div>
    </div>
    <div class="rtside">
     ${!d.dirs.length?`<div class="sub">AI 会先看这组照片想说什么，给整组出 3 个不同的方向，修好后在这里直接看。RAW 在你的 Mac 上处理，原片不会改动。</div>
        <button id="rtgo" class="primary" ${busy?'disabled':''}>🪄 开始自动修图</button>`:`
     ${d.remark?`<div class="rtremark">💡 ${esc(d.remark)}</div>`:''}
     <div class="rtdirs">${d.dirs.map(x=>`<button data-dir="${x.id}" class="${x.id===p.dir?'on':''}" ${p.v[x.id]?'':'disabled'}>${p.v[x.id]?`<img loading="lazy" src="${rtUrl(p,x.id)}">`:''}<span><b>${esc(x.name)}</b><br><span class="sub">${esc(x.idea)}</span></span></button>`).join('')}</div>
     <div class="bar-row">${ver&&nEd>1?`<button id="rtall" title="Every photo of the set takes this direction">整组都用「${esc(dir?dir.name:'')}」</button>`:''}<button id="rtmore" ${busy?'disabled':''} title="Keeps these; costs about the same as the first time">＋ 再想 3 个方向</button>
       ${miss?`<button id="rtmiss" ${busy?'disabled':''}>🪄 修新加的 ${miss} 张</button>`:''}</div>
     ${ver?`${ver.note?`<div class="rtnote">${esc(ver.note)}</div>`:''}
     <div class="rtchat">${p.chat.map(m=>`<div class="msg ${m.role}">${m.dir!==p.dir?`<span class="sub">[${esc((d.dirs.find(x=>x.id===m.dir)||{}).name||m.dir)}] </span>`:''}${esc(m.text)}${m.cost?`<span class="sub"> · $${m.cost.toFixed(3)}</span>`:''}</div>`).join('')||'<div class="sub">哪里不满意，直接说。比如：「天空太亮」「人再亮一点」「不要这么黄」「再往左裁一点」「改成黑白」。</div>'}</div>
     <textarea id="rtmsg" rows="2" placeholder="说说怎么改…（⌘+Enter 发送）"></textarea>
     <div class="bar-row"><button id="rtsend" class="primary" ${busy?'disabled':''}>发送</button>
       ${nEd>1?`<label class="sub"><input type="checkbox" id="rtwhole" ${RT.whole?'checked':''}> 整组一起改</label>`:''}
       ${ver.undo?`<button id="rtundo" style="margin-left:auto">↶ 退回上一版</button>`:''}</div>
     <div class="rtdone"><button id="rtok" class="primary" ${p.out&&p.out.same?'disabled':''}>${p.out&&p.out.same?'✓ 已采用':p.out?'✓ 改用这一版':'✓ 采用这张'}</button>
       ${nEd>1&&nOut<nEd?`<button id="rtokall">✓ 整组采用 (${nEd-nOut})</button>`:''}
       <button id="rtpx" title="Writes a 16-bit TIFF into 02_Working/PImages and opens it">在 Pixelmator 里接着改</button>
       ${p.out?`<button id="rtno" title="${esc(p.out.path)}">撤销采用</button>`:''}</div>
     <div class="sub">${p.out?`成片：${esc(p.out.path)}${p.out.same?'':' – 还是之前那一版'}`:'采用 = 全分辨率成片存到 03_Export/Web，这张变成「已修完」。不会覆盖你自己的文件。'}</div>`
       :p.state==='done'?'<div class="sub">这张已经有你自己的成片，自动修图跳过了它。</div>':''}`}
    </div></div></div>`;
  const q=s=>el.querySelector(s),ids=rows.filter(r=>r.dir).map(r=>r.id);
  q('#rtx').onclick=closeRT;
  el.querySelectorAll('[data-k]').forEach(b=>b.onclick=()=>{RT.i=+b.dataset.k;RT.raw=RT.pin=false;drawRT();});
  if(q('#rtorig'))q('#rtorig').onclick=()=>{RT.pin=!RT.pin;rtShowRaw();};
  if(q('#rtcmp'))q('#rtcmp').onclick=rtCmp;
  el.querySelectorAll('[data-dir]').forEach(b=>b.onclick=()=>rtDir(b.dataset.dir));
  if(q('#rtgo'))q('#rtgo').onclick=()=>startRetouch(RT.id);
  if(q('#rtmore'))q('#rtmore').onclick=()=>{if(confirm('让 AI 再给这组想 3 个新方向吗？现在这些会保留。'))startRetouch(RT.id,true);};
  if(q('#rtmiss'))q('#rtmiss').onclick=()=>startRetouch(RT.id);
  if(q('#rtall'))q('#rtall').onclick=()=>rtOp('dir',ids.filter(i=>rows.find(r=>r.id===i).v[p.dir]),{dir:p.dir}).then(d2=>d2&&toast('整组都换成这个方向了'));
  if(q('#rtundo'))q('#rtundo').onclick=()=>rtOp('undo',[p.id]);
  const big=q('#rtbig');if(big){big.onmousedown=e=>{if(e.button===0){e.preventDefault();rtRaw(true);}};
    big.oncontextmenu=e=>photoMenu(e,{id:p.id,shoot:p.shoot,stem:p.stem},RT.id,{close:closeRT,removed:loadRT});}
  const msg=q('#rtmsg');if(msg){msg.value=text;if(foc){msg.focus();msg.setSelectionRange(text.length,text.length);}
    const send=()=>{const m=msg.value.trim();if(!m||rtBusy())return;
      api('/api/ai-retouch-chat',{name:PRJ.name,set:RT.id,photo:p.id,message:m,whole:RT.whole}).then(a=>{msg.value='';watchJob(a);aiPoll();drawRT();}).catch(e=>toast(e.message,5000));};
    q('#rtsend').onclick=send;msg.onkeydown=e=>{if(e.key==='Enter'&&(e.metaKey||e.ctrlKey)){e.preventDefault();send();}};
    const ch=q('.rtchat');ch.scrollTop=ch.scrollHeight;}
  if(q('#rtwhole'))q('#rtwhole').onchange=e=>{RT.whole=e.target.checked;};
  const accept=(list,b)=>{el.querySelectorAll('.rtdone button').forEach(x=>x.disabled=true);b.textContent=`正在输出全分辨率 ${list.length} 张…`;
    rtOp('accept',list).then(d2=>{if(!d2){if(RT)drawRT();return;}toast(`✓ ${list.length} 张存到 03_Export/Web`,4000);refreshEdits(true);
      if(RT&&list.length===1){const n=RT.d.rows.findIndex(r=>r.dir&&!r.out);if(n>=0){RT.i=n;drawRT();}}});};
  if(q('#rtok'))q('#rtok').onclick=e=>accept([p.id],e.target);
  if(q('#rtokall'))q('#rtokall').onclick=e=>accept(rows.filter(r=>r.dir&&!(r.out&&r.out.same)).map(r=>r.id),e.target);
  if(q('#rtno'))q('#rtno').onclick=()=>rtOp('unaccept',[p.id]).then(d2=>{if(d2){toast('已撤销，成片移出了 03_Export');refreshEdits(true);}});
  if(q('#rtpx'))q('#rtpx').onclick=e=>{e.target.disabled=true;e.target.textContent='正在输出 16-bit TIFF…';rtOp('pixelmator',[p.id]).then(d2=>{if(d2)toast(`已在 Pixelmator 打开 · ${d2.file}（${d2.mb} MB）`,6000);else if(RT)drawRT();});};
}
function rtDir(L){const p=RT.d.rows[RT.i];if(!p.v[L]||L===p.dir)return;p.dir=L;RT.pin=false;if(p.out)p.out.same=false;drawRT();rtOp('dir',[p.id],{dir:L});}
/* the original: held (E / mouse) or pinned (◐ button); side by side shows both at once */
function rtShowRaw(){
  if(!RT||!RT.d||RT.cmp)return;const big=$('#rtbig');if(!big)return;const p=RT.d.rows[RT.i],on=RT.raw||RT.pin;
  const src=on?pthumb(p,'preview'):rtUrl(p,p.dir);if(big.getAttribute('src')!==src)big.src=src;
  let l=$('#rt .rtview>.rtlab.raw');if(on&&!l){l=document.createElement('span');l.className='rtlab raw';l.textContent='原片';$('#rt .rtview').appendChild(l);}else if(!on&&l)l.remove();
  const b=$('#rtorig');if(b){b.classList.toggle('on',!!RT.pin);b.textContent=RT.pin?'◐ 看修过的':'◐ 原片';}
}
function rtRaw(on){if(!RT||RT.raw===on||RT.cmp||!$('#rtbig'))return;RT.raw=on;rtShowRaw();}
function rtCmp(){if(!RT)return;RT.cmp=!RT.cmp;RT.raw=RT.pin=false;localStorage.setItem('pf_rtcmp',RT.cmp?'1':'');drawRT();}
window.addEventListener('mouseup',()=>rtRaw(false));
window.addEventListener('blur',()=>rtRaw(false));
window.addEventListener('keyup',e=>{if(e.key.toLowerCase()==='e')rtRaw(false);});
window.addEventListener('keydown',e=>{
  if(!RT||!RT.d||!shown('#rt')||e.metaKey||e.ctrlKey||e.altKey||['#pm','#lb','#pk'].some(shown)||/^(INPUT|TEXTAREA|SELECT)$/.test((document.activeElement||{}).tagName))return;
  const k=e.key.toLowerCase(),n=RT.d.rows.length,p=RT.d.rows[RT.i];
  if(k==='a'||k==='d'||k==='arrowleft'||k==='arrowright'){RT.i=(RT.i+(k==='a'||k==='arrowleft'?-1:1)+n)%n;RT.raw=RT.pin=false;drawRT();}
  else if(k==='q'){if(!e.repeat)rtCmp();}
  else if((k==='w'||k==='s')&&p.dir){const L=RT.d.dirs.map(x=>x.id).filter(x=>p.v[x]),i=L.indexOf(p.dir)+(k==='s'?1:-1);if(i>=0&&i<L.length)rtDir(L[i]);}
  else if(k==='e'){if(!e.repeat)rtRaw(true);}
  else return;
  e.preventDefault();e.stopImmediatePropagation();},true);
function pickPost(P,pid){
  if(!P.posted.length){postPhotos(P.name,[pid],()=>openProject(P.name));return;}
  const list=P.posted.slice(0,15).map((x,i)=>`${i+1}. ${x.title||x.url||'(untitled)'} (${new Date(x.time*1000).toLocaleDateString()})`).join('\n');
  const n=prompt('Add to which post? Enter the number:\n'+list,'1');const x=P.posted[(+n||0)-1];if(!x)return;
  api('/api/project',{name:P.name,merge_into:x.time,ids:[pid]}).then(()=>{toast('Added to post');openProject(P.name);}).catch(e=>toast(e.message));}
/* 「第N篇」/「N/101」 in the text shows the set's real number (same rule as fill_no on the server) */
function fillNo(t,no){t=t||'';no=String(no||'').trim();if(!no)return t;const m=/\d+$/.exec(PRJ?PRJ.name:''),tot=m?m[0]:'\\d+';
  return t.replace(/(第\s*)[NnＮ](\s*篇)/g,(x,a,b)=>a+no+b).replace(new RegExp('(^|[^A-Za-z0-9])[NnＮ](\\s*[/／]\\s*'+tot+'(?!\\d))','g'),(x,a,b)=>a+no+b);}
function sug(s,kind){
  const has=!!(s.caption||s.title);
  const capBtns=(has?'<button class="copy">Copy text</button>':'')+(AUTHOR||s.source==='author'||has?'':'<button class="write">✍️ Write caption (AI)</button>')+'<button class="txt" title="Write or edit the title and text yourself">✏️ 文案</button>';
  const ors=s.photos.map(p=>p.o||''),nh=ors.filter(o=>o==='h').length,nv=ors.filter(o=>o==='v').length,mixed=nh>0&&nv>0;
  const cap=`${fillNo(s.title,s.post_no)}\n\n${fillNo(s.caption,s.post_no)}\n\n${(s.tags||[]).join(' ')}`;
  const tagrow=has&&(kind==='ready'||kind==='queued')?`<div class="sub tagrow">${s.tags_why?`🏷 ${esc(s.tags_why)} `:''}<button class="newtags" title="AI picks tags again from this post, your past results and running campaigns (text only, about a cent)">🏷 更新标签</button>${s.tags_prev?`<button class="oldtags" title="${esc(s.tags_prev.join(' '))}">↩︎ 用回旧标签</button>`:''}</div>`:'';
  const tagline=p=>p.tags&&p.tags.length?`<div class="sub">${p.tags.map(esc).join(' · ')}</div>`:'';
  const btns=kind==='roll'
    ?`<button class="like primary">✅ 满意 · 待修图发布</button><button class="dislike">👎 Not this</button>`
    :kind==='trash'
    ?`<button class="restore primary">↩︎ 恢复 · Restore</button>${has?'<button class="copy">Copy text</button>':''}${s.paid?'<span class="sub" style="align-self:center">🧠 AI-made · kept forever</span>':'<button class="purge">Delete forever</button>'}`
    :kind==='ai'
    ?`<button class="queue primary">✅ 满意 · 待修图发布</button>${has?'<button class="copy">Copy text</button>':''}<button class="trash" title="Move to the bin – you can restore it later">🗑 移到回收站</button>`
    :kind==='ready'
    ?`<button class="vers primary">🛠 版本与导出</button>${capBtns}<button class="post">Mark as posted</button><button class="toqueued" title="Back to 待修图发布">↩︎ 待修图</button>`
    :`${s.rt&&s.rt.n?`<button class="retouch primary" title="Preview, change by chat, accept">🪄 看自动修图 · 已采用 ${s.rt.ok}/${s.rt.n}</button>`:'<button class="retouch primary" title="AI edits the photos of this set that aren’t finished yet; you preview and decide">🪄 自动修图</button>'}${(()=>{const st=Object.values(s.edit_state||{}),n=st.filter(x=>x==='done').length;return st.length?`<button class="toready${n===st.length?' primary':''}" title="${n}/${st.length} edited">🖼 进入成图 · ${n}/${st.length}</button>`:'';})()}${capBtns}<button class="post">Mark as posted</button>${s.source==='author'?'':'<button class="unqueue" title="Shuffle sets go back to 🎲; AI sets go back to 🧠 AI 推荐">Move out</button>'}<button class="trash" title="Move to the bin – you can restore it later">🗑</button>`;
  const edit=kind==='trash'?'':AUTHOR?'<button class="addp primary" title="Pick the other photos yourself">➕ 挑照片</button><button class="aifill" title="Tell AI what you want to say; it suggests photos that fit (a few cents)">🧠 帮我找几张</button>':`<button class="fill" title="Keep your photos and fill the set back up with matching ones (free). Again = new picks.">🔁 补全</button><button class="addp" title="Pick photos to add (free)">➕ 加照片</button><button class="aifill" title="Tell AI your idea; it looks at your photos and fills the set (a few cents)">🧠 AI 补全</button>`;
  const rb=s.rt&&s.rt.n?s.rt:null,rph=(rb&&rb.ph)||{};
  const rtag=rb&&kind!=='roll'&&kind!=='ai'?`<div class="rttag${rb.ok===rb.n?' done':''}" title="点 🪄 看自动修图 打开">🪄 自动修过${rb.dirs?` · ${rb.dirs} 个方向`:''} · ${rb.ok===rb.n?'已全部采用':rb.ok?`已采用 ${rb.ok}/${rb.n}`:`${rb.n} 张待你看`}</div>`:'';
  return `<div class="sug${kind==='roll'?' roll':''}" data-id="${s.id}" data-kind="${kind}" data-rt="${rtState(s)}">
   <div class="simgs">${s.photos.map((p,i)=>`<figure draggable="${kind==='trash'?'false':'true'}" data-pid="${esc(p.id)}"><div class="fw"><img draggable="false" loading="lazy" data-sh="${esc(p.shoot)}" data-st="${esc(p.stem)}" data-id="${esc(p.id)}" src="${pthumb(p,'preview')}" title="Click: view this set large · Right-click: more">${rph[p.id]?`<span class="rtb${rph[p.id]==='ok'?' ok':''}" title="${rph[p.id]==='ok'?'自动修图已采用':'有自动修图版本，还没采用'}">🪄${rph[p.id]==='ok'?' ✓':''}</span>`:''}<button class="rm" data-rm="${esc(p.id)}" title="Remove from this set">✕</button>${mixed&&(p.o==='h'||p.o==='v')?`<span class="ori">${p.o==='h'?'横':'竖'}</span>`:''}${s.edit_state&&s.edit_state[p.id]?`<span class="est ${STATE_LBL[s.edit_state[p.id]][1]}">${STATE_LBL[s.edit_state[p.id]][0]}</span>`:''}${p.auto?`<button class="pin" data-pin="${esc(p.id)}" title="Added by 补全 – click to keep it when you 补全 again">补 · 📌 keep</button>`:''}</div><figcaption><b>${i+1}</b> ${esc(p.stem)} <span class="sub">${esc(p.shoot)}${p.picked?' · <span style="color:var(--pick)">picked</span>':''}${AUTHOR||p.score==null?'':` · ${p.score}/10${p.role?' · '+esc(p.role):''}`}</span>${p.subject&&kind==='roll'?`<div>${esc(p.subject)}</div>`:''}${kind==='roll'?tagline(p):''}${p.edit?`<div class="edit">✎ ${esc(p.edit)}</div>`:''}</figcaption></figure>`).join('')}</div>
   <div class="stxt">${rtag}${s.intent?`<div class="intent">「${esc(s.intent)}」</div>`:`<div class="theme">${kind==='roll'?(s.mode==='contrast'?'🎲 对比 · ':'🎲 ')+'':''}${s.q?'🔎 '+esc(s.q)+' · ':''}${esc(s.theme||'')}</div>`}${s.removed?`<div class="sub" style="color:var(--edit)">${s.removed} photo${s.removed>1?'s':''} already posted – removed from this set</div>`:''}${mixed&&kind!=='trash'?`<div class="owarn">⚠ 横竖混在一起（横 ${nh} · 竖 ${nv}）– 一组最好统一方向：✕ 剔除少数方向的，再 🔁 补全（只会补同方向的）</div>`:''}${s.why?`<div class="sub">${esc(s.why)}</div>`:''}
    ${has?`<div class="cap">${esc(cap)}</div>${tagrow}`:''}
    <div style="display:flex;gap:6px;margin-top:8px;flex-wrap:wrap">${btns}</div>
    <div style="display:flex;gap:6px;margin-top:6px;flex-wrap:wrap">${edit}</div></div>
  </div>`;
}
function row(s){
  const p=Math.max(s.picked,1),w=v=>(100*v/p).toFixed(2)+'%';
  const exp=s.exported,ed=s.edited-s.exported,wk=s.in_working-s.edited,pd=s.pending;
  return `<div class="row" data-n="${esc(s.name)}">
   <div><div class="nm">${esc(s.name)}</div><div class="sub">${s.date} · ${s.total} photos${s.videos?` · ${s.videos} video${s.videos>1?'s':''}${s.videos_picked?` (${s.videos_picked} picked)`:''}`:''}${s.rejected?` · ${s.rejected} rejected`:''}${s.crop_notes?` · ${s.crop_notes} crop note${s.crop_notes>1?'s':''}`:''}</div></div>
   <div><div class="pipe"><span><b>${s.picked}</b> picked</span><span class="ar">→</span><span><b>${s.in_working}</b> in Working</span><span class="ar">→</span><span><b>${s.edited}</b> edited</span><span class="ar">→</span><span><b>${s.exported}</b> exported</span></div>
   <div class="bar">${s.picked?`<i style="width:${w(exp)};background:var(--exp)"></i><i style="width:${w(ed)};background:var(--edit)"></i><i style="width:${w(wk)};background:#cfcfcf"></i><i style="width:${w(pd)};background:var(--pick)"></i>`:''}</div></div>
   <span class="pill st-${s.status}">${STATUS[s.status]}${s.manual_done?' ✓':''}</span>
   <div style="display:flex;gap:6px;justify-content:flex-end">${s.working_dirs.length?'<button data-w="working">Working</button>':''}${s.edited_dirs.length?'<button data-w="edited">Edited</button>':''}</div>
  </div>`;
}

/* ------------------------------------------------ choose several photos: ⇧-drag a box over them (works while scrolling) */
let MQ=null,MQCLICK=false;  // MQCLICK: this click only ends a drag
function bindMarquee(box,o){  // o: {scroller(), axis(), item, start(), hits([elements])}
  box.addEventListener('mousedown',e=>{if(e.button!==0||!e.shiftKey)return;e.preventDefault();
    const sc=o.scroller();MQ={o,box,sc,ax:o.axis(),x0:e.clientX+sc.scrollLeft,y0:e.clientY+sc.scrollTop,x:e.clientX,y:e.clientY,on:false};});}
function mqApply(){
  const m=MQ,ax=m.x0-m.sc.scrollLeft,ay=m.y0-m.sc.scrollTop,l=Math.min(ax,m.x),r=Math.max(ax,m.x),t=Math.min(ay,m.y),b=Math.max(ay,m.y);
  let q=$('#mq');if(!q){q=document.createElement('div');q.id='mq';document.body.appendChild(q);}
  const c=m.sc.getBoundingClientRect(),L=Math.max(l,c.left),T=Math.max(t,c.top);
  q.style.cssText=`display:block;left:${L}px;top:${T}px;width:${Math.max(0,Math.min(r,c.right)-L)}px;height:${Math.max(0,Math.min(b,c.bottom)-T)}px`;
  m.o.hits([...m.box.querySelectorAll(m.o.item)].filter(el=>{const k=el.getBoundingClientRect();return k.left<r&&k.right>l&&k.top<b&&k.bottom>t;}));
}
function mqScroll(){  // near the edge: keep scrolling
  if(!MQ||!MQ.on)return;const m=MQ,c=m.sc.getBoundingClientRect(),v=m.ax==='x'?m.x:m.y,lo=m.ax==='x'?c.left:c.top,hi=m.ax==='x'?c.right:c.bottom;
  const d=v<lo+40?-Math.min(22,(lo+40-v)/2):v>hi-40?Math.min(22,(v-hi+40)/2):0;
  if(d){if(m.ax==='x')m.sc.scrollLeft+=d;else m.sc.scrollTop+=d;mqApply();}
  requestAnimationFrame(mqScroll);}
function mqEnd(){if(!MQ)return;MQCLICK=MQ.on;MQ=null;const q=$('#mq');if(q)q.style.display='none';}
window.addEventListener('mousedown',()=>{MQCLICK=false;},true);
window.addEventListener('mousemove',e=>{if(!MQ)return;if(!(e.buttons&1)){mqEnd();return;}
  MQ.x=e.clientX;MQ.y=e.clientY;
  if(!MQ.on){if(Math.abs(MQ.x+MQ.sc.scrollLeft-MQ.x0)+Math.abs(MQ.y+MQ.sc.scrollTop-MQ.y0)<5)return;MQ.on=true;MQ.o.start();requestAnimationFrame(mqScroll);}
  mqApply();});
window.addEventListener('mouseup',mqEnd);
/* open several photos in one app, all in one go */
async function openMany(ps,app,video){
  if(!ps.length)return;const name=app.name||(app==='finder'?'Finder':'the default app');
  if(app!=='finder'&&ps.length>20&&!confirm(`Open ${ps.length} photos at once in ${name}? RAW files are big, this can take a while.`))return;
  toast(`Opening ${ps.length} in ${name}…`,8000);
  try{const r=await api('/api/open-many',{photos:ps.map(p=>({shoot:p.shoot,stem:p.stem})),app:app.path||app});
    if(app.path){try{localStorage.setItem(appKey(!!video),app.path);}catch(e){}}
    toast(app==='finder'?`${r.n} selected in Finder`:`${r.n} opened in ${name}`+(r.missing.length?` · ${r.missing.length} not found`:''),3500);
  }catch(e){toast(e.message,5000);}
}

/* ------------------------------------------------ shoot / culling */
let S=null,vis=[],cur=0,prevCur=-1,mode='loupe',filt='all',auto=true,shownStem=null;
const P=()=>S&&vis.length?S.photos[vis[cur]]:null;
/* several photos chosen: ⇧-drag, ⇧-click (range), ⌘-click, ⌘A. Right-click / the bar act on all of them; in the grid the keys do too */
let SEL=new Set(),selAnchor=null;
const selPhotos=()=>vis.map(i=>S.photos[i]).filter(p=>SEL.has(p.stem));
const selKeys=()=>mode==='grid'&&SEL.size>0;
function paintSel(){const t=$('#thumbs');if(!t)return;[...t.children].forEach((el,pos)=>{const i=vis[pos];if(i!==undefined)el.classList.toggle('sel',SEL.has(S.photos[i].stem));});selBar();}
function selVerbs(ps){const m=ps.filter(p=>!p.in_working),all=k=>m.length>0&&m.every(p=>p[k]);return {pick:all('picked')?'Unpick':'Pick',reject:all('rejected')?'Unreject':'Reject'};}  // like F / X on one photo: a second press takes it back
function clearSel(){if(!SEL.size)return;SEL.clear();selAnchor=null;paintSel();}
function selApps(ps){const ph=ps.filter(p=>!p.video);return {what:ph.length?ph:ps,video:!ph.length};}  // photos go to photo apps; videos only when nothing else is chosen
async function selBar(){
  const b=$('#shsel');if(!b)return;const n=SEL.size;if(!n){b.style.display='none';return;}
  const {what,video}=selApps(selPhotos()),def=lastApp(await apps(video),video);if(!SEL.size||SEL.size!==n||!$('#shsel'))return;
  const k=x=>mode==='grid'?` <kbd>${x}</kbd>`:'';
  b.innerHTML=`<b>${n} selected</b>${def?`<button class="primary" data-a="open">Open ${what.length} in ${esc(def.name)}${k('Tab')}</button>`:''}<button data-a="pick">${selVerbs(selPhotos()).pick}${k('F')}</button><button data-a="reject">${selVerbs(selPhotos()).reject}${k('X')}</button><button data-a="none">Cancel <kbd>Esc</kbd></button>`;
  b.onclick=e=>{const x=e.target.closest('[data-a]');if(!x)return;x.blur();const a=x.dataset.a;if(a==='open')openSel();else if(a==='none')clearSel();else markMany(a);};
  const r=$('#thumbs').getBoundingClientRect();b.style.display='flex';b.style.bottom=Math.max(12,innerHeight-(mode==='grid'?r.bottom-12:r.top-44))+'px';
}
async function openSel(app){const {what,video}=selApps(selPhotos());openMany(what.map(p=>({shoot:S.name,stem:p.stem})),app||lastApp(await apps(video),video)||'default',video);}
function markMany(action){
  const all=selPhotos(),ps=all.filter(p=>!p.in_working),skip=all.length-ps.length;
  if(!ps.length){toast('Already copied to Working — remove them there in Finder if you changed your mind.');return;}
  if(action==='pick'&&ps.every(p=>p.picked)||action==='reject'&&ps.every(p=>p.rejected))action='clear';
  ps.forEach(p=>{p.picked=action==='pick';p.rejected=action==='reject';});
  for(let i=0;i<vis.length;i++)updateThumb(i);updateHeader();show();selBar();
  api('/api/mark',{shoot:S.name,stems:ps.map(p=>p.stem),action}).then(()=>toast(`${ps.length} ${action==='pick'?'picked':action==='reject'?'rejected':'unmarked'}${skip?` · ${skip} already in Working, left as they are`:''}`)).catch(e=>toast('Not saved: '+e.message));
}
const url=(stem,size)=>`/img?shoot=${encodeURIComponent(S.name)}&stem=${encodeURIComponent(stem)}&size=${size}`;
function applyFilter(){vis=[];S.photos.forEach((p,i)=>{if(filt==='all'||(filt==='videos'&&p.video)||(filt==='picked'&&p.picked)||(filt==='unmarked'&&!p.picked&&!p.rejected)||(filt==='rejected'&&p.rejected)||(filt==='crop'&&p.boxes&&p.boxes.length)||(filt==='toedit'&&p.in_working&&!p.edited&&!p.exported))vis.push(i);});}
async function openShoot(name,keepStem){
  view='shoot';if(!S||S.name!==name){SEL.clear();selAnchor=null;}
  try{S=await api('/api/shoot?name='+encodeURIComponent(name));}catch(e){toast(e.message);location.hash='#/';return;}
  applyFilter();
  if(keepStem){cur=Math.max(0,vis.findIndex(i=>S.photos[i].stem===keepStem));}
  else{cur=vis.findIndex(i=>!S.photos[i].picked&&!S.photos[i].rejected);if(cur<0)cur=0;}
  renderShoot();
}
function renderShoot(){
  const F=[['all','All'],['unmarked','Unmarked'],['picked','Picked'],['rejected','Rejected'],['crop','Crop notes'],['toedit','To edit']];
  if(S.photos.some(p=>p.video))F.push(['videos','Videos']);
  app.innerHTML=`<div class="shoot">
   <div class="top">
    <button id="back">← Shoots</button><span class="title">${esc(S.name)}</span><span class="stats" id="stats"></span>
    <div class="seg" id="filt">${F.map(([k,l])=>`<button data-f="${k}" class="${filt===k?'on':''}">${l}</button>`).join('')}</div>
    <span class="spacer"></span>
    <button id="copyBtn" class="primary"></button>
    <button data-w="import" title="Open in Finder">Import</button>
    <button data-w="working" title="Open in Finder" ${S.working_dirs.length?'':'disabled'}>Working</button>
    <button data-w="edited" ${S.edited_dirs.length?'':'disabled'}>Edited</button>
    <button id="doneBtn"></button>
   </div>
   <div class="stage" id="stage"><img id="big" alt=""><video id="vid" playsinline controls preload="auto"></video><div id="ov"></div><div class="empty" id="empty"></div></div><div id="tl"></div><div id="ctx"></div><div id="shsel"></div><div class="modepill" id="modepill">CROP NOTE MODE — drag a box · B to exit</div>
   <div class="hud" id="hud"></div><div class="flag" id="flag"></div>
   <div id="vsum"></div>
   <div id="thumbs" class="${mode==='grid'?'grid':'strip'}"></div>
   <div class="keys"><span><kbd>W</kbd><kbd>A</kbd><kbd>S</kbd><kbd>D</kbd> move</span><span><kbd>Space</kbd>/<kbd>F</kbd> pick</span><span><kbd>X</kbd> reject</span><span><kbd>C</kbd> unmark</span><span><kbd>E</kbd>/<kbd>Q</kbd> zoom</span><span><kbd>Z</kbd> fit↔100%</span><span><kbd>1</kbd>–<kbd>4</kbd> fit/50/100/200%</span><span><kbd>⇧</kbd><kbd>WASD</kbd> pan</span><span><kbd>B</kbd> crop note · <kbd>V</kbd> clear</span><span><kbd>T</kbd> history</span><span><kbd>Tab</kbd> open in editor</span><span>video: <kbd>Space</kbd> play · <kbd>Q</kbd>/<kbd>E</kbd> ∓3s · <kbd>⇧</kbd><kbd>Q</kbd>/<kbd>E</kbd> frame · <kbd>1</kbd>–<kbd>4</kbd> jump</span><span><kbd>G</kbd> grid</span><span><kbd>⇧</kbd> drag / <kbd>⌘</kbd> click / <kbd>⌘A</kbd> select several</span><span><kbd>Esc</kbd> back</span><span><kbd>R</kbd> auto: <b id="autoS"></b></span></div>
  </div>`;
  $('#back').onclick=()=>location.hash='#/';
  $('#filt').onclick=e=>{const b=e.target.closest('button');if(!b)return;const stem=P()&&P().stem;filt=b.dataset.f;applyFilter();cur=Math.max(0,vis.findIndex(i=>S.photos[i].stem===stem));renderShoot();};
  app.querySelectorAll('.top [data-w]').forEach(b=>b.onclick=()=>api('/api/reveal',{shoot:S.name,which:b.dataset.w}).catch(e=>toast(e.message)));
  $('#copyBtn').onclick=copyPicks;
  $('#doneBtn').onclick=toggleDone;
  setupZoom();setupVideo();shownStem=null;drawMode=false;drawing=null;
  buildThumbs();layoutFloat();updateHeader();show();queueVideos();
  $('#stage').oncontextmenu=e=>{if(P())showCtx(e);};
  $('#thumbs').oncontextmenu=e=>{const th=e.target.closest('.th');if(!th)return;e.preventDefault();
    const on=SEL.has(S.photos[vis[+th.dataset.pos]].stem);if(on&&SEL.size>1){showSelCtx(e);return;}
    if(!on)clearSel();go(+th.dataset.pos);showCtx(e);};
  let base=null;
  bindMarquee($('#thumbs'),{scroller:()=>$('#thumbs'),axis:()=>mode==='grid'?'y':'x',item:'.th',start:()=>{base=new Set(SEL);},
    hits:els=>{SEL=new Set(base);els.forEach(el=>{const p=S.photos[vis[+el.dataset.pos]];if(p)SEL.add(p.stem);});paintSel();}});
}
function layoutFloat(){
  const st=$('#stage').getBoundingClientRect();
  $('#hud').style.top=(st.bottom-34)+'px';$('#flag').style.top=(st.top+12)+'px';$('#modepill').style.top=(st.top+12)+'px';$('#tl').style.top=(st.top+46)+'px';
  $('#hud').style.display=$('#flag').style.display=mode==='grid'?'none':'';
  $('#stage').style.display=mode==='grid'?'none':'';
}
window.addEventListener('resize',()=>{if(view==='shoot'){layoutFloat();refit();selBar();}});
function buildThumbs(){
  const t=$('#thumbs');
  t.innerHTML=vis.map((i,pos)=>{const p=S.photos[i];
    if(p.video)return `<div class="th video" data-pos="${pos}"><div class="ph">▶</div><img loading="lazy" decoding="async" ${p.has_poster?`src="${vimg(p,'poster')}"`:'style="display:none"'}><div class="scrub"></div><div class="badges"></div><span class="dur">▶ ${fmtDur(p.meta.dur)}</span><div class="nm">${esc(p.stem)}</div></div>`;
    return `<div class="th" data-pos="${pos}"><img loading="lazy" decoding="async" src="${url(p.stem,'thumb')}"><div class="badges"></div><div class="nm">${esc(p.stem)}</div></div>`;}).join('');
  {const seen=new Set(vis.map(i=>S.photos[i].stem));SEL=new Set([...SEL].filter(x=>seen.has(x)));selAnchor=null;}  // only what you can see stays chosen
  for(let pos=0;pos<vis.length;pos++)updateThumb(pos);
  t.onclick=e=>{if(MQCLICK)return;const th=e.target.closest('.th');if(!th){if(!e.shiftKey&&!e.metaKey)clearSel();return;}
    const pos=+th.dataset.pos,st=x=>S.photos[vis[x]].stem;
    if(e.shiftKey){const a=SEL.size&&selAnchor!=null?selAnchor:cur;for(let i=Math.min(a,pos);i<=Math.max(a,pos);i++)SEL.add(st(i));selAnchor=a;paintSel();return;}
    if(e.metaKey){SEL.has(st(pos))?SEL.delete(st(pos)):SEL.add(st(pos));selAnchor=pos;paintSel();return;}
    clearSel();go(pos);};
  /* hover-scrub: move the mouse across a video thumbnail to skim its 8 summary frames */
  let scrubEl=null;const unscrub=()=>{if(scrubEl){scrubEl.style.display='none';scrubEl=null;}};
  t.onmousemove=e=>{const th=e.target.closest('.th.video');if(!th){unscrub();return;}
    const p=S.photos[vis[+th.dataset.pos]];if(!p||!p.has_strip){unscrub();return;}
    const sc=th.querySelector('.scrub');if(scrubEl!==sc)unscrub();scrubEl=sc;
    const r=th.getBoundingClientRect(),i=Math.max(0,Math.min(7,Math.floor((e.clientX-r.left)/r.width*8)));
    sc.style.backgroundImage=`url("${vimg(p,'strip')}")`;sc.style.backgroundPosition=`${i/7*100}% 0`;sc.style.display='block';};
  t.onmouseleave=unscrub;
  t.ondblclick=e=>{if(mode==='grid'&&!e.shiftKey&&!e.metaKey&&e.target.closest('.th'))setMode('loupe');};
  prevCur=-1;selBar();
}
function badges(p){let b='';
  const x=n=>n>1?' ×'+n:'';
  if(p.exported)b+=`<span class="b-exp">EXP${x(p.exports)}</span>`;
  if(p.edited)b+=`<span class="b-edit">EDIT${x(p.edits)}</span>`;
  if(p.exported||p.edited);else if(p.in_working)b+='<span class="b-work">WORK</span>';
  else if(p.picked)b+='<span class="b-pick">PICK</span>';
  if(p.video&&!p.picked&&!p.exported)b+='<span class="b-vid">VIDEO</span>';
  if(p.rejected)b+='<span class="b-rej">✕</span>';
  if(p.boxes&&p.boxes.length)b+='<span class="b-crop">CROP</span>';return b;}
function updateThumb(pos){const el=$('#thumbs').children[pos];if(!el)return;const p=S.photos[vis[pos]];
  el.className='th'+(p.video?' video':'')+(pos===cur?' cur':'')+(p.picked?' picked':'')+(p.rejected?' rejected':'')+(SEL.has(p.stem)?' sel':'');el.querySelector('.badges').innerHTML=badges(p);}
function updateHeader(){
  let pk=0,rj=0,pend=0;S.photos.forEach(p=>{if(p.picked)pk++;if(p.rejected)rj++;if(p.picked&&!p.in_working&&!p.video)pend++;});
  const left=S.photos.length-pk-rj;
  $('#stats').innerHTML=`<b>${S.photos.length}</b> · <b style="color:var(--pick)">${pk}</b> picked · <b style="color:var(--rej)">${rj}</b> rej · <b>${left}</b> left`;
  const b=$('#copyBtn');b.textContent=pend?`Copy ${pend} → Working`:'Nothing to copy';b.disabled=!pend;
  $('#doneBtn').textContent=S.manual_done?'Reopen':'Mark done';
  $('#autoS').textContent=auto?'on':'off';
}
function show(){
  const big=$('#big'),p=P();
  if(!p){big.style.display='none';stopVideo();renderVsum();$('#empty').textContent='No photos in this view.';$('#hud').textContent='';$('#flag').textContent='';$('#flag').style.background='none';shownStem=null;return;}
  $('#empty').textContent='';big.style.display=p.video?'none':'';
  if(p.stem!==shownStem){shownStem=p.stem;loadPhoto(p);if(tlOpen)loadTimeline();}
  drawBoxes();
  updateHud();
  const f=$('#flag');
  const [txt,bg]=p.exported?['EXPORTED','var(--exp)']:p.edited?['EDITED','var(--edit)']:p.in_working?['IN WORKING','#e6e6e6']:p.picked?['PICKED','var(--pick)']:p.rejected?['REJECTED','var(--rej)']:['',''];
  f.textContent=txt;f.style.background=bg||'none';f.style.color='#000';
  if(prevCur>=0&&prevCur!==cur)updateThumb(prevCur);updateThumb(cur);prevCur=cur;
  const el=$('#thumbs').children[cur];if(el)el.scrollIntoView({block:'nearest',inline:'center'});
  [1,2,-1].forEach(d=>{const q=vis[cur+d];if(q!==undefined&&!S.photos[q].video)(new Image()).src=url(S.photos[q].stem,'preview');});
  if(p.video&&needGen(p)){const i=VQ.indexOf(p);if(i>0)VQ.splice(i,1);if(i!==0)VQ.unshift(p);vWork();}
}
function updateHud(){const p=P();if(!p)return;
  if(p.video){const m=p.meta||{};$('#hud').textContent=`${cur+1} / ${vis.length}   ${p.stem}   ${p.exts.join('')}   ${fmtDur(m.dur)}   ${resLabel(m)}${m.fps?' '+Math.round(m.fps)+'p':''}`;return;}
  const pct=Z.fullW?Math.round(Z.w/Z.fullW*100)+'%':(Z.loading?'loading…':'');
  const lin=(p.edits?`   edited ${p.edits}×`:'')+(p.exports?`   exported ${p.exports}×`:'');
  $('#hud').textContent=`${cur+1} / ${vis.length}   ${p.stem}   ${p.exts.join(' + ')}${lin}   ${Z.fit?'Fit':'Zoom'}${pct&&!Z.fit?' '+pct:''}`;}
function go(pos){if(!vis.length)return;cur=Math.max(0,Math.min(vis.length-1,pos));show();}
function setMode(m){mode=m;$('#thumbs').className=m==='grid'?'grid':'strip';if(m==='grid')$('#vid').pause();layoutFloat();show();renderVsum();refit();loadTimeline();selBar();}
function gridCols(){const t=$('#thumbs'),c=t.children[0];if(!c)return 1;return Math.max(1,Math.round((t.clientWidth-24)/(c.offsetWidth+8)));}
async function mark(action){
  const p=P();if(!p)return;
  if(p.in_working){toast('Already copied to Working — remove it there in Finder if you changed your mind.');return;}
  let a=action;
  if(action==='pick'&&p.picked)a='clear';
  if(action==='reject'&&p.rejected)a='clear';
  p.picked=a==='pick';p.rejected=a==='reject';
  updateThumb(cur);updateHeader();show();
  api('/api/mark',{shoot:S.name,stems:[p.stem],action:a}).catch(e=>toast('Not saved: '+e.message));
  if(auto&&a!=='clear'&&cur<vis.length-1)setTimeout(()=>go(cur+1),120);
}
/* ---- zoom: wheel / pinch / keys, drag to pan, zoom kept while browsing ---- */
const Z={w:0,h:0,x:0,y:0,ar:1.5,fit:true,fullW:0,fullH:0,loading:false,token:0,keep:null,pending:null};
const stageR=()=>$('#stage').getBoundingClientRect();
function fitDims(){const r=stageR();let w=r.width,h=w/Z.ar;if(h>r.height){h=r.height;w=h*Z.ar;}return{w,h};}
function applyZ(){const b=$('#big'),o=$('#ov');b.style.width=o.style.width=Z.w+'px';b.style.height=o.style.height=Z.h+'px';b.style.transform=o.style.transform=`translate(${Z.x}px,${Z.y}px)`;
  $('#stage').classList.toggle('zoomed',!Z.fit);updateHud();}
function clampZ(){const r=stageR();
  Z.x=Z.w<=r.width?(r.width-Z.w)/2:Math.min(0,Math.max(r.width-Z.w,Z.x));
  Z.y=Z.h<=r.height?(r.height-Z.h)/2:Math.min(0,Math.max(r.height-Z.h,Z.y));}
function setFit(){const f=fitDims();Z.w=f.w;Z.h=f.h;Z.fit=true;clampZ();applyZ();}
function refit(){if(!$('#big'))return;if(Z.fit)setFit();else{clampZ();applyZ();}}
function zoomTo(w,ax,ay){
  if(isV())return;
  const r=stageR();if(ax==null){ax=r.width/2;ay=r.height/2;}
  const f=fitDims(),maxW=Z.fullW?Z.fullW*4:40000;
  w=Math.max(f.w,Math.min(maxW,w));
  const k=w/Z.w;Z.x=ax-(ax-Z.x)*k;Z.y=ay-(ay-Z.y)*k;Z.w=w;Z.h=w/Z.ar;
  Z.fit=w-f.w<1;clampZ();applyZ();if(!Z.fit)ensureFull();
}
function zoomBy(m,ax,ay){zoomTo(Z.w*m,ax,ay);}
function zoomPct(pct,ax,ay){ // pct of real pixels; waits for full-res size if unknown
  if(!Z.fullW){Z.pending=[pct,ax,ay];ensureFull();if(Z.fit)zoomTo(fitDims().w*2,ax,ay);return;}
  zoomTo(Z.fullW*pct/100,ax,ay);}
function ensureFull(){
  const p=P();if(!p||Z.fullW||Z.loading)return;
  Z.loading=true;const tok=Z.token,im=new Image();updateHud();
  im.onload=()=>{if(tok!==Z.token)return;Z.loading=false;Z.fullW=im.naturalWidth;Z.fullH=im.naturalHeight;
    $('#big').src=im.src;
    if(Z.pending){const[pc,ax,ay]=Z.pending;Z.pending=null;zoomTo(Z.fullW*pc/100,ax,ay);}else applyZ();};
  im.onerror=()=>{if(tok===Z.token){Z.loading=false;updateHud();}};
  im.src=url(p.stem,'full');
}
function loadPhoto(p){
  if(p.video){Z.token++;Z.fit=true;Z.fullW=0;loadVideo(p);return;}
  stopVideo();renderVsum();
  const big=$('#big');Z.token++;const tok=Z.token;
  // remember zoom level + centre so the next frame opens at the same spot
  if(!Z.fit&&Z.w){const r=stageR();Z.keep={ratio:Z.w/fitDims().w,pct:Z.fullW?Z.w/Z.fullW*100:0,cx:(r.width/2-Z.x)/Z.w,cy:(r.height/2-Z.y)/Z.h};}else Z.keep=null;
  Z.fullW=Z.fullH=0;Z.loading=false;Z.pending=null;
  const im=new Image();
  im.onload=()=>{if(tok!==Z.token)return;Z.ar=im.naturalWidth/im.naturalHeight||1.5;big.src=im.src;
    setFit();
    if(Z.keep){const k=Z.keep,r=stageR(),w=Z.w*k.ratio;Z.w=w;Z.h=w/Z.ar;Z.x=r.width/2-k.cx*w;Z.y=r.height/2-k.cy*Z.h;Z.fit=false;clampZ();applyZ();if(k.pct)Z.pending=[k.pct,null,null];ensureFull();}};
  im.src=url(p.stem,'preview');
}
function setupZoom(){
  const st=$('#stage');let drag=null,moved=false;
  st.addEventListener('wheel',e=>{e.preventDefault();if(!P())return;
    if(isV()){const v=$('#vid'),d=e.deltaMode===1?e.deltaY*30:e.deltaY;if(v.duration)v.currentTime=Math.max(0,Math.min(v.duration,v.currentTime+d*0.01));return;}
    const r=stageR();
    const d=e.deltaMode===1?e.deltaY*30:e.deltaY;
    zoomBy(Math.exp(-d*(e.ctrlKey?0.01:0.0025)),e.clientX-r.left,e.clientY-r.top);},{passive:false});
  st.addEventListener('mousedown',e=>{if(e.button!==0||e.target.closest('.box b')||isV())return;
    if(drawMode&&P()){const n=toNorm(e);drawing={x0:n.x,y0:n.y,x1:n.x,y1:n.y};drawBoxes();e.preventDefault();return;}
    drag={x:e.clientX,y:e.clientY,zx:Z.x,zy:Z.y};moved=false;e.preventDefault();});
  window.addEventListener('mousemove',e=>{if(!drawing||view!=='shoot')return;const n=toNorm(e);drawing.x1=n.x;drawing.y1=n.y;drawBoxes();});
  window.addEventListener('mouseup',e=>{if(!drawing)return;const d=drawing;drawing=null;
    const b=[Math.min(d.x0,d.x1),Math.min(d.y0,d.y1),Math.abs(d.x1-d.x0),Math.abs(d.y1-d.y0)];
    if(b[2]>0.01&&b[3]>0.01){const p=P();p.boxes=(p.boxes||[]).concat([b]);saveBoxes(p);}else drawBoxes();});
  $('#ov').addEventListener('click',e=>{const x=e.target.closest('.box b');if(!x)return;const p=P();p.boxes.splice(+x.dataset.i,1);saveBoxes(p);});
  window.addEventListener('mousemove',e=>{if(!drag||view!=='shoot')return;const dx=e.clientX-drag.x,dy=e.clientY-drag.y;
    if(Math.abs(dx)+Math.abs(dy)>3)moved=true;if(moved&&!Z.fit){st.classList.add('panning');Z.x=drag.zx+dx;Z.y=drag.zy+dy;clampZ();applyZ();}});
  window.addEventListener('mouseup',e=>{if(!drag)return;const wasDrag=moved;drag=null;st.classList.remove('panning');
    if(!wasDrag&&e.target.id==='big'){const r=stageR();if(Z.fit)zoomPct(100,e.clientX-r.left,e.clientY-r.top);else setFit();}});
}
/* ---- videos: play in the stage, first-frame thumbnail, quick summary ---- */
const isV=()=>{const p=P();return !!(p&&p.video);};
const vsrc=(shoot,stem)=>`/video?shoot=${encodeURIComponent(shoot)}&stem=${encodeURIComponent(stem)}`;
const vimg=(p,kind)=>`/vimg?shoot=${encodeURIComponent(S.name)}&stem=${encodeURIComponent(p.stem)}&kind=${kind}&v=${p.gen||0}`;
function fmtDur(s){if(s==null||isNaN(s))return '–';s=Math.round(s);const h=Math.floor(s/3600),m=Math.floor(s%3600/60),x=s%60;return (h?h+':'+String(m).padStart(2,'0'):m)+':'+String(x).padStart(2,'0');}
function resLabel(m){if(!m||!m.w)return '';const lo=Math.min(m.w,m.h),hi=Math.max(m.w,m.h);
  const r=hi>=3800?'4K':hi>=2500?'2.7K':lo>=1080?'1080p':lo>=720?'720p':lo+'p';return r+(m.h>m.w?' vertical':'');}
const fmtMB=b=>b>=1e9?(b/1e9).toFixed(1)+' GB':b>=1e6?Math.round(b/1e6)+' MB':'<1 MB';
let vMuted=true;
function setupVideo(){const v=$('#vid');
  v.onvolumechange=()=>{vMuted=v.muted;};
  v.ontimeupdate=()=>{if(!v.duration)return;const i=Math.min(7,Math.floor(v.currentTime/v.duration*8));
    $('#vsum').querySelectorAll('.frames div[data-i]').forEach(d=>d.classList.toggle('on',+d.dataset.i===i));};
  v.onerror=()=>{if(isV())toast("This video can't play in the browser (codec?) — Tab opens it in a video app.",4000);};
  $('#vsum').onclick=e=>{const d=e.target.closest('[data-i]');if(!d||!v.duration)return;v.currentTime=v.duration*(+d.dataset.i+0.5)/8;};
}
function stopVideo(){const v=$('#vid');if(!v)return;if(v.getAttribute('src')){v.pause();v.removeAttribute('src');v.load();}v.style.display='none';}
function loadVideo(p){const v=$('#vid');
  v.style.display='block';v.muted=vMuted;
  v.poster=p.has_poster?vimg(p,'poster'):'';
  v.src=vsrc(S.name,p.stem);
  if(mode!=='grid'){const pr=v.play();if(pr)pr.catch(()=>{});}
  renderVsum();}
function renderVsum(){const el=$('#vsum');if(!el)return;const p=P();
  if(!p||!p.video||mode==='grid'){if(el.style.display!=='none'){el.style.display='none';refit();layoutFloat();}return;}
  const m=p.meta||{},s=p.vsum,c=[];
  c.push(`<span>${fmtDur(m.dur)}</span>`);
  if(m.w)c.push(`<span>${resLabel(m)}${m.fps?' · '+(Math.round(m.fps*100)/100)+' fps':''}</span>`);
  if(m.fps>=100)c.push('<span class="hi">slow-mo</span>');
  if(m.dur&&m.fps&&m.dur<=60&&/タイムラプス|timelapse/i.test(p.file.normalize('NFC')))c.push('<span class="hi">time-lapse</span>');
  c.push(`<span>${m.audio?'🔊 audio':'🔇 no audio'}</span>`);
  if(s){c.push(`<span class="hi">${s.motion<5?'static shot':s.motion<14?'some motion':'lots of motion'}</span>`);
    if(s.bright<45)c.push('<span>dark / night</span>');else if(s.bright>200)c.push('<span>very bright</span>');
    if(s.cuts>=2)c.push(`<span>${s.cuts} scene changes</span>`);}
  if(m.size)c.push(`<span>${fmtMB(m.size)}</span>`);
  if(m.time)c.push(`<span>${esc(m.time)}</span>`);
  const tw=Math.round(62*(m.w&&m.h?m.w/m.h:16/9));
  const fr=p.has_strip?Array.from({length:8},(_,i)=>`<div data-i="${i}" title="Jump here" style="width:${tw}px;background-image:url('${vimg(p,'strip')}');background-position:${i/7*100}% 0"></div>`).join('')
    :`<div class="wait">${p.gen_failed?'Summary unavailable for this file':'Building summary…'}</div>`;
  el.innerHTML=`<div class="frames">${fr}</div><div class="chips">${c.join('')}</div>`;
  if(el.style.display!=='flex'){el.style.display='flex';refit();layoutFloat();}}
/* background worker: renders the first frame + 8 evenly spaced frames in the browser, caches them on the server */
const VQ=[];let vBusy=false;
const needGen=p=>p.video&&!p.gen_failed&&(!p.has_poster||!p.has_strip);
function queueVideos(){VQ.length=0;const order=vis.slice(cur).concat(vis.slice(0,cur));
  order.forEach(i=>{const p=S.photos[i];if(needGen(p))VQ.push(p);});
  S.photos.forEach(p=>{if(needGen(p)&&!VQ.includes(p))VQ.push(p);});vWork();}
async function vWork(){if(vBusy)return;vBusy=true;
  while(VQ.length){const p=VQ.shift();if(!S||!needGen(p))continue;const shoot=S.name;
    try{await genVideo(p,shoot);}catch(e){p.gen_failed=true;}
    if(S&&S.name===shoot){refreshVThumb(p);if(P()===p)renderVsum();}}
  vBusy=false;}
function once(el,ev,ms){return new Promise((res,rej)=>{const t=setTimeout(()=>{cl();rej(new Error('timeout '+ev));},ms);
  const ok=()=>{cl();res();},bad=()=>{cl();rej(new Error('error'));};
  const cl=()=>{clearTimeout(t);el.removeEventListener(ev,ok);el.removeEventListener('error',bad);};
  el.addEventListener(ev,ok);el.addEventListener('error',bad);});}
async function seekTo(v,t){if(Math.abs(v.currentTime-t)<0.01)return;const w=once(v,'seeked',10000);v.currentTime=t;await w;}
async function genVideo(p,shoot){
  const v=document.createElement('video');v.muted=true;v.preload='auto';v.playsInline=true;
  const loaded=once(v,'loadeddata',20000);v.src=vsrc(shoot,p.stem);
  try{
    await loaded;const W=v.videoWidth,H=v.videoHeight,dur=v.duration;
    if(!W||!H)throw new Error('no video');
    if(!p.has_poster){ // the first frame
      await seekTo(v,0);
      const s=Math.min(1,640/Math.max(W,H)),c=document.createElement('canvas');c.width=Math.round(W*s);c.height=Math.round(H*s);
      c.getContext('2d').drawImage(v,0,0,c.width,c.height);
      await api('/api/vcache',{shoot,stem:p.stem,kind:'poster',data:c.toDataURL('image/jpeg',0.82)});
      p.has_poster=true;p.gen=(p.gen||0)+1;if(S&&S.name===shoot)refreshVThumb(p);}
    if(!p.has_strip&&isFinite(dur)&&dur>0){ // 8 frames across the clip + a quick motion / brightness read
      const N=8,s=Math.min(1,240/Math.max(W,H)),fw=Math.round(W*s),fh=Math.round(H*s);
      const sp=document.createElement('canvas');sp.width=fw*N;sp.height=fh;const g=sp.getContext('2d');
      const tc=document.createElement('canvas');tc.width=32;tc.height=18;const tg=tc.getContext('2d',{willReadFrequently:true});
      const grays=[];let bright=0;
      for(let i=0;i<N;i++){await seekTo(v,Math.min(dur-0.05,dur*(i+0.5)/N));
        g.drawImage(v,i*fw,0,fw,fh);tg.drawImage(v,0,0,32,18);
        const d=tg.getImageData(0,0,32,18).data,a=new Float32Array(576);
        for(let j=0;j<576;j++){a[j]=0.299*d[j*4]+0.587*d[j*4+1]+0.114*d[j*4+2];bright+=a[j];}grays.push(a);}
      const diffs=[];for(let i=1;i<N;i++){let s2=0;for(let j=0;j<576;j++)s2+=Math.abs(grays[i][j]-grays[i-1][j]);diffs.push(s2/576);}
      diffs.sort((x,y)=>x-y);
      const sum={motion:diffs[Math.floor(diffs.length/2)],bright:bright/(576*N),cuts:diffs.filter(x=>x>45).length,frames:N};
      await api('/api/vcache',{shoot,stem:p.stem,kind:'strip',data:sp.toDataURL('image/jpeg',0.8),sum});
      p.has_strip=true;p.vsum=sum;p.gen=(p.gen||0)+1;}
  }finally{v.removeAttribute('src');v.load();}
}
function refreshVThumb(p){if(!S)return;const pos=vis.findIndex(i=>S.photos[i]===p);const el=pos>=0&&$('#thumbs').children[pos];if(!el)return;
  const im=el.querySelector('img');if(p.has_poster){im.src=vimg(p,'poster');im.style.display='';}
  if(P()===p&&p.has_poster){const v=$('#vid');if(!v.poster)v.poster=vimg(p,'poster');}}
/* ---- crop notes: reminder boxes, stored by PhotoFlow only (never written into the photo) ---- */
let drawMode=false,drawing=null;
const clamp01=v=>Math.max(0,Math.min(1,v));
function toNorm(e){const r=stageR();return{x:clamp01((e.clientX-r.left-Z.x)/Z.w),y:clamp01((e.clientY-r.top-Z.y)/Z.h)};}
function drawBoxes(){const o=$('#ov');if(!o)return;const p=P();let h='';
  ((p&&p.boxes)||[]).forEach((b,i)=>{h+=`<div class="box" style="left:${b[0]*100}%;top:${b[1]*100}%;width:${b[2]*100}%;height:${b[3]*100}%"><b data-i="${i}" title="Remove this box">✕</b></div>`;});
  if(drawing){const d=drawing;h+=`<div class="box tmp" style="left:${Math.min(d.x0,d.x1)*100}%;top:${Math.min(d.y0,d.y1)*100}%;width:${Math.abs(d.x1-d.x0)*100}%;height:${Math.abs(d.y1-d.y0)*100}%"></div>`;}
  o.innerHTML=h;}
function saveBoxes(p){drawBoxes();updateThumb(cur);
  api('/api/boxes',{shoot:S.name,stem:p.stem,boxes:p.boxes||[]}).catch(e=>toast('Not saved: '+e.message));}
function setDrawMode(on){drawMode=on;$('#stage').classList.toggle('drawing',on);$('#modepill').style.display=on?'block':'none';}
/* ---- history / lineage panel (T) ---- */
let tlOpen=false;
const EV={shot:['Shot','#8d8d8d'],imported:['Imported','#8d8d8d'],copied:['Copied to Working','#e6e6e6'],edited:['Edit session','var(--edit)'],exported:['Exported','var(--exp)']};
async function loadTimeline(){
  const el=$('#tl'),p=P();
  if(!tlOpen||!p||mode==='grid'){el.style.display='none';return;}
  el.style.display='block';
  let d;try{d=await api(`/api/history?shoot=${encodeURIComponent(S.name)}&stem=${encodeURIComponent(p.stem)}`);}catch(e){el.innerHTML='<div class="sub">'+esc(e.message)+'</div>';return;}
  if(P()!==p)return;
  const sum=[p.in_working?'in Working':'',p.edits?`${p.edits} edit session${p.edits>1?'s':''}`:'',p.exports?`exported ${p.exports}×`:''].filter(Boolean).join(' · ')||'not in Working yet';
  el.innerHTML=`<h3>${esc(p.stem)} — history</h3><div class="sub" style="margin-bottom:6px">${sum}</div>`+
   d.items.map(it=>{const[l,c]=EV[it.ev]||[it.ev,'#888'];
     const label=it.ev==='edited'?`${l} ${it.n}${it.saves>1?` · ${it.saves} saves`:''}`:l;
     const when=it.ev==='edited'&&it.end&&it.end!==it.t?`${it.t} → ${it.end.slice(-5)}`:it.t;
     return `<div class="ev"><div class="dot" style="background:${c}"></div><div><div class="lbl">${esc(label)}${it.found?' <span class="sub">(found existing)</span>':''}</div><div class="sub">${esc(when)}</div>${it.file?`<div class="f">${esc(it.file)}</div>`:''}</div></div>`;}).join('');
}
function toggleTimeline(){tlOpen=!tlOpen;loadTimeline();}
/* ---- live refresh: picks up saves in PImages / new exports while you work ---- */
async function refreshFlags(){
  if(view!=='shoot'||!S||document.hidden||drawing)return;
  let d;try{d=await api('/api/shoot?name='+encodeURIComponent(S.name));}catch(e){return;}
  if(view!=='shoot'||!S||nfcEq(d.name,S.name)===false)return;
  const by={};d.photos.forEach(p=>by[p.stem]=p);let changed=false;
  S.photos.forEach(p=>{const n=by[p.stem];if(!n)return;
    ['in_working','edited','exported','edits','saves','exports'].forEach(k=>{if(p[k]!==n[k]){p[k]=n[k];changed=true;}});
    if(p.in_working&&!p.picked){p.picked=true;p.rejected=false;changed=true;}});
  S.working_dirs=d.working_dirs;S.edited_dirs=d.edited_dirs;
  app.querySelectorAll('.top [data-w]').forEach(b=>{if(b.dataset.w!=='import')b.disabled=!(b.dataset.w==='working'?S.working_dirs:S.edited_dirs).length;});
  if(changed){for(let i=0;i<vis.length;i++)updateThumb(i);updateHeader();show();if(tlOpen)loadTimeline();}
}
const nfcEq=(a,b)=>a.normalize('NFC')===b.normalize('NFC');
setInterval(refreshFlags,8000);
document.addEventListener('visibilitychange',()=>{if(!document.hidden){if(view==='shoot')refreshFlags();else if(view==='dash')openDash();}});
/* ---- right-click: open in Pixelmator / Lightroom / Photoshop … ---- */
let APPS=null;
async function apps(video=isV()){if(!APPS){try{APPS=(await api('/api/apps')).apps;}catch(e){APPS=[];}}
  const want=video?'video':'photo';return APPS.filter(a=>a.kind===want||a.kind==='any');}
const appKey=(video=isV())=>video?'pf_vapp':'pf_app';
function lastApp(list,video=isV()){let l=null;try{l=localStorage.getItem(appKey(video));}catch(e){}return list.find(a=>a.path===l)||list[0];}
async function openIn(app,which){const p=P();if(!p)return;
  if(p.video)$('#vid').pause();
  try{const r=await api('/api/open',{shoot:S.name,stem:p.stem,app:app.path||app,which});
    if(app.path){try{localStorage.setItem(appKey(),app.path);}catch(e){}toast(`Opening ${r.path.split('/').pop()} in ${app.name}`);} }
  catch(e){toast(e.message);}}
function hideCtx(){$('#ctx')&&($('#ctx').style.display='none');}
async function showCtx(e){
  e.preventDefault();const p=P();if(!p)return;const m=$('#ctx');
  const [list,f]=await Promise.all([apps(),p.video?Promise.resolve({}):api(`/api/files?shoot=${encodeURIComponent(S.name)}&stem=${encodeURIComponent(p.stem)}`).catch(()=>({}))]);
  const from=p.video?'video in Import':f.working?'Working copy':'original in Import (not copied yet)';
  const def=lastApp(list);
  let h=`<div class="hd">${esc(p.stem)} · opens the ${from}</div>`;
  list.forEach((a,i)=>{h+=`<div class="it" data-a="${i}"><span>Open in ${esc(a.name)}</span>${def&&a.path===def.path?'<span class="k">Tab</span>':''}</div>`;});
  if(!list.length)h+='<div class="it" data-d="1"><span>Open with default app</span></div>';
  if(f.edited)h+=`<div class="sep"></div><div class="it" data-ed="1"><span>Continue editing ${esc(f.edited.split('/').pop())}</span></div>`;
  if(f.working)h+=`<div class="it" data-imp="1"><span>Open original from Import</span></div>`;
  h+=`<div class="sep"></div><div class="it" data-fi="1"><span>Show in Finder</span></div>`;
  if(!p.in_working)h+=`<div class="it" data-pk="1"><span>${p.picked?'Unpick':'Pick'}</span><span class="k">F</span></div><div class="it" data-rj="1"><span>${p.rejected?'Unreject':'Reject'}</span><span class="k">X</span></div>`;
  h+=`<div class="it" data-hi="1"><span>${tlOpen?'Hide':'Show'} history</span><span class="k">T</span></div>`;
  const prj=p.video?[]:((await api(`/api/photo-projects?shoot=${encodeURIComponent(S.name)}&stem=${encodeURIComponent(p.stem)}`).catch(()=>({projects:[]}))).projects||[]);
  if(prj.length)h+='<div class="sep"></div>'+prj.map((x,i)=>x.posted
    ?`<div class="it" data-pu="${i}"><span>Unmark posted · ${esc(x.name)}</span>${x.url?'<span class="k">has link</span>':''}</div>`
    :`<div class="it" data-pp="${i}"><span>Mark as posted · ${esc(x.name)}…</span></div>`).join('');
  m.innerHTML=h;m.style.display='block';
  const w=m.offsetWidth,hh=m.offsetHeight;
  m.style.left=Math.min(e.clientX,innerWidth-w-8)+'px';m.style.top=Math.min(e.clientY,innerHeight-hh-8)+'px';
  m.onclick=ev=>{const it=ev.target.closest('.it');if(!it)return;hideCtx();const d=it.dataset;
    if(d.a)openIn(list[+d.a],'auto');else if(d.d)openIn('default','auto');else if(d.ed)openIn('default','edited');
    else if(d.imp)openIn(def||'default','import');else if(d.fi)openIn('finder','auto');
    else if(d.pk)mark('pick');else if(d.rj)mark('reject');else if(d.hi)toggleTimeline();
    else if(d.pp)postPhotos(prj[+d.pp].name,[S.name+'|'+p.stem]);
    else if(d.pu)api('/api/project',{name:prj[+d.pu].name,unpost_photo:S.name+'|'+p.stem}).then(()=>toast('Unmarked')).catch(er=>toast(er.message));};
}
/* right-click on one of several chosen photos: the menu is about all of them */
async function showSelCtx(e){
  e.preventDefault();const ps=selPhotos(),{what,video}=selApps(ps),list=await apps(video),def=lastApp(list,video),m=$('#ctx');if(!m)return;
  const w=what.filter(p=>p.in_working).length,o=what.length-w,left=ps.length-what.length,g=mode==='grid',k=x=>g?`<span class="k">${x}</span>`:'';
  const from=video?'the videos in Import':w&&o?`${w} from Working, ${o} from Import (not copied yet)`:w?'the Working copies':'the originals in Import (not copied yet)';
  m.innerHTML=`<div class="hd">${ps.length} selected · opens ${from}${left?` · ${left} video${left>1?'s':''} left out`:''}</div>`
    +list.map((a,i)=>`<div class="it" data-a="${i}"><span>Open ${what.length} in ${esc(a.name)}</span>${def&&a.path===def.path?k('Tab'):''}</div>`).join('')
    +(list.length?'':`<div class="it" data-d="1"><span>Open ${what.length} with default app</span></div>`)
    +`<div class="sep"></div><div class="it" data-fi="1"><span>Show ${ps.length} in Finder</span></div><div class="sep"></div>
      <div class="it" data-m="pick"><span>${selVerbs(ps).pick} ${ps.length}</span>${k('F')}</div><div class="it" data-m="reject"><span>${selVerbs(ps).reject} ${ps.length}</span>${k('X')}</div><div class="it" data-m="clear"><span>Unmark ${ps.length}</span>${k('C')}</div>`;
  m.style.display='block';m.style.left=Math.min(e.clientX,innerWidth-m.offsetWidth-8)+'px';m.style.top=Math.min(e.clientY,innerHeight-m.offsetHeight-8)+'px';
  m.onclick=ev=>{const it=ev.target.closest('.it');if(!it)return;hideCtx();const d=it.dataset;
    if(d.a)openSel(list[+d.a]);else if(d.d)openSel('default');else if(d.m)markMany(d.m);
    else if(d.fi)openMany(ps.map(p=>({shoot:S.name,stem:p.stem})),'finder');};
}
document.addEventListener('mousedown',e=>{if(!e.target.closest('#ctx'))hideCtx();});
async function openDefaultEditor(){const list=await apps();const a=lastApp(list);if(a)openIn(a,'auto');else openIn('default','auto');}
function pan(dx,dy){if(Z.fit)return;Z.x-=dx;Z.y-=dy;clampZ();applyZ();}
async function copyPicks(){
  const b=$('#copyBtn');b.disabled=true;
  try{
    let j=await api('/api/copy',{shoot:S.name});
    while(j.running){b.textContent=`Copying ${j.done}/${j.total} files…`;await sleep(400);j=await api('/api/job?id='+j.id);}
    toast(j.errors.length?`Copied with ${j.errors.length} error(s): ${j.errors[0]}`:`Copied ${j.total} file${j.total===1?'':'s'} to ${j.target_name} · edit folder ready: ${j.edited_name}`,4000);
  }catch(e){toast(e.message);}
  const p=P();await openShoot(S.name,p&&p.stem);
}
async function toggleDone(){
  try{await api('/api/shootflag',{shoot:S.name,done:!S.manual_done});S.manual_done=!S.manual_done;updateHeader();toast(S.manual_done?'Shoot marked done':'Shoot reopened');}catch(e){toast(e.message);}
}
document.addEventListener('keydown',e=>{
  if(view==='shoot'&&e.metaKey&&!e.shiftKey&&!e.altKey&&!e.ctrlKey&&e.key.toLowerCase()==='a'){e.preventDefault();SEL=new Set(vis.map(i=>S.photos[i].stem));paintSel();return;}
  if(view!=='shoot'||e.metaKey||e.ctrlKey||e.altKey)return;
  const k=e.key.toLowerCase();let h=true;
  if($('#ctx').style.display==='block'){if(k==='escape'){hideCtx();e.preventDefault();return;}hideCtx();}
  const step=mode==='grid'?gridCols():1,single=mode!=='grid';
  if(single&&isV()&&'qe1234 '.includes(k)&&k.length===1||single&&isV()&&'zbv'.includes(k)&&k.length===1){
    const v=$('#vid'),fps=(P().meta&&P().meta.fps)||30;
    if(k===' '){if(v.paused){const pr=v.play();if(pr)pr.catch(()=>{});}else v.pause();}
    else if(k==='q'||k==='e'){const sg=k==='q'?-1:1;if(e.shiftKey){v.pause();v.currentTime=Math.max(0,v.currentTime+sg/fps);}
      else v.currentTime=Math.max(0,Math.min(v.duration||0,v.currentTime+sg*3));}
    else if('1234'.includes(k)&&v.duration)v.currentTime=v.duration*(+k-1)/4;
    e.preventDefault();return;}
  if(e.shiftKey&&single&&!Z.fit&&'wasd'.includes(k)&&k.length===1){const r=stageR(),px=r.width*0.25;
    pan(k==='a'?-px:k==='d'?px:0,k==='w'?-px:k==='s'?px:0);}
  else if(k==='d'||k==='arrowright')go(cur+1);
  else if(k==='a'||k==='arrowleft')go(cur-1);
  else if(k==='s'||k==='arrowdown')go(cur+step);
  else if(k==='w'||k==='arrowup')go(cur-step);
  else if(k==='home')go(0);else if(k==='end')go(vis.length-1);
  else if(selKeys()&&' fpxcu'.includes(k)&&k.length===1)markMany(k==='x'?'reject':k==='c'||k==='u'?'clear':'pick');
  else if(selKeys()&&k==='tab')openSel();
  else if(k===' '||k==='f'||k==='p')mark('pick');
  else if(k==='x')mark('reject');
  else if(k==='c'||k==='u')mark('clear');
  else if(k==='e'&&!single)setMode('loupe');
  else if(k==='e')zoomBy(1.5);
  else if(k==='q')zoomBy(1/1.5);
  else if(k==='z'){if(!single)setMode('loupe');if(Z.fit)zoomPct(100);else setFit();}
  else if(k==='1'&&single)setFit();
  else if(k==='2'&&single)zoomPct(50);
  else if(k==='3'&&single)zoomPct(100);
  else if(k==='4'&&single)zoomPct(200);
  else if(k==='g')setMode(single?'grid':'loupe');
  else if(k==='enter'&&!single)setMode('loupe');
  else if(k==='t')toggleTimeline();
  else if(k==='tab')openDefaultEditor();
  else if(k==='b'&&single)setDrawMode(!drawMode);
  else if(k==='v'&&single){const p=P();if(p&&p.boxes&&p.boxes.length){p.boxes=[];saveBoxes(p);toast('Crop notes cleared');}}
  else if(k==='r'){auto=!auto;updateHeader();toast('Auto-advance '+(auto?'on':'off'));}
  else if(k==='escape'||k==='`'){if(drawMode)setDrawMode(false);else if(SEL.size)clearSel();else if(single&&!Z.fit)setFit();else if(!single)setMode('loupe');else location.hash='#/';}
  else h=false;
  if(h)e.preventDefault();
});
route();
</script></body></html>
"""


def main():
    if not os.path.isdir(IMPORT):
        print("Can't find %s - put this folder inside your PhotoWorkflow folder." % IMPORT)
        sys.exit(1)
    url = "http://127.0.0.1:%d/" % PORT
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        print("PhotoFlow already running - opening", url)
        webbrowser.open(url)
        return
    server.daemon_threads = True
    if not os.environ.get("PHOTOFLOW_NO_CARD_WATCH"):
        threading.Thread(target=watch_cards, daemon=True).start()
    print("PhotoFlow running at %s  (folder: %s)" % (url, ROOT))
    print("Leave this window open while you work. Press Ctrl+C to stop.")
    if not os.environ.get("PHOTOFLOW_NO_BROWSER"):
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
