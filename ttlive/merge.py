"""Join a session's .ts segments into .mp4, and merge leftover sessions in the background.

A session can hold segments from several ffmpeg runs (the recorder reconnects
when the stream drops). Runs can differ: a new resolution, another audio
sample rate, audio and video in the other order, or a short audio-only start.
Copying such parts into one file either fails or gives a broken video, so the
parts are grouped by their stream layout and each group becomes its own .mp4:
<session>.mp4, then <session>_2.mp4, <session>_3.mp4 ...
"""

import glob
import json
import logging
import os
import shutil
import subprocess
import threading

log = logging.getLogger(__name__)

AUDIO_ONLY_DROP_SECONDS = 120  # audio-only bits this short, in a session with video, are left out
_locks_guard = threading.Lock()
_busy = set()  # session folders being merged right now


class MergeError(Exception):
    """Merging failed; the message is shown to the user (Thai). The segments are kept."""


def _ffprobe_for(ffmpeg):
    d, name = os.path.split(ffmpeg)
    return os.path.join(d, name.replace("ffmpeg", "ffprobe"))


def _duration(ffprobe, path):
    """Length of a media file in seconds, or None if ffprobe can't tell."""
    try:
        r = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration",
                            "-of", "csv=p=0", path], capture_output=True, text=True, timeout=120)
        return float(r.stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def probe_part(ffprobe, path):
    """(layout, duration) of one segment; layout is None if it holds no audio or video."""
    try:
        r = subprocess.run([ffprobe, "-v", "error", "-show_entries",
                            "stream=codec_type,codec_name,width,height,sample_rate,channels:format=duration",
                            "-of", "json", path], capture_output=True, text=True, timeout=120)
        info = json.loads(r.stdout or "{}")
    except (OSError, ValueError, subprocess.SubprocessError):
        return None, None
    layout = []
    for s in info.get("streams", []):
        kind = s.get("codec_type")
        if kind == "video":
            layout.append(("video", s.get("codec_name"), s.get("width"), s.get("height")))
        elif kind == "audio":
            layout.append(("audio", s.get("codec_name"), s.get("sample_rate"), s.get("channels")))
        else:  # data streams are not copied, but they still take a stream slot in the concat
            layout.append((kind, s.get("codec_name")))
    try:
        dur = float(info.get("format", {}).get("duration"))
    except (TypeError, ValueError):
        dur = None
    if not any(s[0] in ("video", "audio") for s in layout):
        return None, dur
    return tuple(layout), dur


def plan_groups(parts):
    """parts: [(path, layout, duration)] in recording order, unreadable parts already left out.
    Returns runs of consecutive parts that can be copied into one file."""
    has_video = any(any(s[0] == "video" for s in lay) for _, lay, _ in parts)
    keep = []
    for p in parts:
        path, lay, dur = p
        if has_video and not any(s[0] == "video" for s in lay) and (dur or 0) < AUDIO_ONLY_DROP_SECONDS:
            log.warning("leaving out %s: %.0fs of audio only, the rest of the live has video",
                        os.path.basename(path), dur or 0)
            continue
        keep.append(p)
    groups = []
    for p in keep:
        if groups and groups[-1][-1][1] == p[1]:
            groups[-1].append(p)
        else:
            groups.append([p])
    return groups


def output_names(session_dir, n):
    base = session_dir.rstrip("/")
    return [base + ".mp4" if i == 0 else f"{base}_{i + 1}.mp4" for i in range(n)]


def _concat(ffmpeg, ffprobe, group, out, list_file):
    """Copy one group of parts into out. Raises MergeError."""
    with open(list_file, "w", encoding="utf-8") as f:
        for path, _, _ in group:
            f.write("file '" + os.path.abspath(path).replace("'", "'\\''") + "'\n")
    tmp = out + ".part"  # the UI never offers a half-written video
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
           "-fflags", "+genpts+discardcorrupt", "-err_detect", "ignore_err",
           "-f", "concat", "-safe", "0", "-i", list_file,
           "-map", "0:v?", "-map", "0:a?", "-c", "copy", "-movflags", "+faststart", "-f", "mp4", tmp]
    log.info("merging %d segment(s) -> %s", len(group), out)
    try:
        r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace")
    finally:
        if os.path.exists(list_file):
            os.remove(list_file)
    if r.returncode != 0 or not os.path.exists(tmp):
        if os.path.exists(tmp):
            os.remove(tmp)
        err = r.stderr.strip()[-500:]
        log.error("ffmpeg could not merge into %s: %s", out, err)
        if "No space left" in err:
            raise MergeError("พื้นที่ดิสก์ไม่พอสำหรับรวมไฟล์")
        raise MergeError("ffmpeg รวมไฟล์ไม่สำเร็จ: " + (err.splitlines()[-1] if err else f"code {r.returncode}"))
    # Check nothing was lost: the .mp4 must be about as long as its parts together
    want = sum(d or 0 for _, _, d in group)
    got = _duration(ffprobe, tmp)
    if got is not None and want and got < want * 0.95 - 2:
        os.remove(tmp)
        log.error("merged file is %.0fs but segments add up to %.0fs", got, want)
        raise MergeError(f"ไฟล์ที่รวมได้สั้นกว่าที่อัดไว้ ({got / 60:.0f} จาก {want / 60:.0f} นาที)")
    os.replace(tmp, out)


def merge_session(session_dir, ffmpeg="ffmpeg", delete_segments=False):
    """Merge session_dir/*.ts (in name order) into one .mp4, or a few when the
    stream changed format partway. Returns the .mp4 paths ([] if there was nothing
    to merge). Raises MergeError, keeping every segment, if it fails."""
    session_dir = session_dir.rstrip("/")
    key = os.path.realpath(session_dir)
    with _locks_guard:
        if key in _busy:
            raise MergeError("กำลังรวมไฟล์นี้อยู่แล้ว")
        _busy.add(key)
    try:
        return _merge(session_dir, ffmpeg, delete_segments)
    finally:
        with _locks_guard:
            _busy.discard(key)


def is_merging(session_dir):
    with _locks_guard:
        return os.path.realpath(session_dir) in _busy


def _merge(session_dir, ffmpeg, delete_segments):
    files = sorted(p for p in glob.glob(os.path.join(session_dir, "*.ts")) if os.path.getsize(p) > 0)
    if not files:
        log.info("no segments in %s", session_dir)
        return []
    need = sum(os.path.getsize(p) for p in files)
    free = shutil.disk_usage(session_dir).free
    if free < need * 1.05 + 200 * 1024**2:
        raise MergeError(f"พื้นที่ดิสก์ไม่พอสำหรับรวมไฟล์ (ต้องการ {need / 1024**3:.1f} GB "
                         f"เหลือ {free / 1024**3:.1f} GB) ลบคลิปเก่าแล้วกดรวมใหม่")
    ffprobe = _ffprobe_for(ffmpeg)
    parts = []
    for p in files:
        layout, dur = probe_part(ffprobe, p)
        if layout is None:
            log.warning("leaving out %s: no readable audio or video", os.path.basename(p))
            continue
        parts.append((p, layout, dur))
    if not parts:
        raise MergeError("ไฟล์ย่อยเสียทั้งหมด อ่านภาพหรือเสียงไม่ได้")
    groups = plan_groups(parts)
    if len(groups) > 1:
        log.info("%s: stream format changed during the live, making %d files", session_dir, len(groups))
    outs = output_names(session_dir, len(groups))
    done = []
    try:
        for i, (group, out) in enumerate(zip(groups, outs)):
            _concat(ffmpeg, ffprobe, group, out, os.path.join(session_dir, f"concat{i}.txt"))
            done.append(out)
    except BaseException:
        for out in done:  # all or nothing: a retry starts over from the segments
            os.remove(out)
        raise
    if delete_segments:
        for p in files:
            os.remove(p)
        for leftover in glob.glob(os.path.join(session_dir, "*.txt")):
            os.remove(leftover)
        try:
            os.rmdir(session_dir)
        except OSError:
            pass
    return outs


def unmerged_sessions(out_dir):
    """Session folders that still hold segments and have no merged .mp4, oldest first."""
    found = []
    for d in glob.glob(os.path.join(out_dir, "*", "*")):
        if os.path.isdir(d) and not os.path.exists(d + ".mp4") and glob.glob(os.path.join(d, "*.ts")):
            found.append(d)
    return sorted(found, key=os.path.getmtime)


class MergeQueue:
    """Merges sessions one at a time in a background thread, so a long merge never
    blocks a web request and two merges never fight over the disk."""

    def __init__(self, ffmpeg, delete_segments, on_done=None, notifier=None):
        self.ffmpeg, self.delete_segments = ffmpeg, delete_segments
        self.on_done = on_done  # (session_dir, [mp4 paths])
        self.notifier = notifier
        self.errors = {}  # realpath of session -> last error message
        self._queue = []
        self._cv = threading.Condition()
        self._thread = None

    def submit(self, session_dir):
        """Queue a session; returns False if it is already queued or merging."""
        key = os.path.realpath(session_dir)
        with self._cv:
            if key in self._queue or is_merging(key):
                return False
            self.errors.pop(key, None)
            self._queue.append(key)
            if not self._thread or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="merge", daemon=True)
                self._thread.start()
            self._cv.notify()
        return True

    def status(self, session_dir):
        """'merging', 'queued', 'error' or None, plus the error message."""
        key = os.path.realpath(session_dir)
        if is_merging(key):
            return "merging", None
        with self._cv:
            if key in self._queue:
                return "queued", None
            if key in self.errors:
                return "error", self.errors[key]
        return None, None

    def _run(self):
        while True:
            with self._cv:
                if not self._queue:
                    return
                key = self._queue[0]
            try:
                outs = merge_session(key, self.ffmpeg, self.delete_segments)
            except MergeError as e:
                outs = None
                self.errors[key] = str(e)
                log.error("merge of %s failed: %s", key, e)
            except Exception as e:  # never let the thread die
                outs = None
                self.errors[key] = f"รวมไฟล์ไม่สำเร็จ: {e}"
                log.exception("merge of %s failed", key)
            with self._cv:
                self._queue.remove(key)
            name = os.path.basename(key)
            if self.notifier:
                if outs:
                    self.notifier.send(f"✅ รวมไฟล์ {name} เสร็จแล้ว ({len(outs)} ไฟล์)" if len(outs) > 1
                                       else f"✅ รวมไฟล์ {name} เสร็จแล้ว")
                elif outs is None:
                    self.notifier.send(f"⚠️ รวมไฟล์ {name} ไม่สำเร็จ: {self.errors.get(key)}")
            if outs and self.on_done:
                try:
                    self.on_done(key, outs)
                except Exception:
                    log.exception("merge hook failed for %s", key)
