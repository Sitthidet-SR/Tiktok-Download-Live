"""Record one live session with ffmpeg, reconnecting while the room is still live."""

import logging
import os
import subprocess
import threading
import time

from .http_client import CaptchaRequired, TikTokError
from .merge import MergeError, merge_session

log = logging.getLogger(__name__)


def build_ffmpeg_cmd(cfg, url, session_dir, username, run=1):
    headers = f"User-Agent: {cfg.user_agent}\r\nReferer: https://www.tiktok.com/\r\n"
    pattern = os.path.join(session_dir, f"{username}_%Y%m%d_%H%M%S_r{run:03d}.ts")
    return [
        cfg.ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostdin",
        "-headers", headers,
        "-rw_timeout", "15000000",
        "-i", url,
        "-c", "copy", "-map", "0",
        "-f", "segment", "-segment_time", str(cfg.segment_seconds),
        "-segment_format", "mpegts", "-reset_timestamps", "1", "-strftime", "1",
        pattern,
    ]


class Recorder(threading.Thread):
    def __init__(self, cfg, api, notifier, username, room_id):
        super().__init__(name=f"rec-{username}", daemon=True)
        self.cfg, self.api, self.notifier = cfg, api, notifier
        self.username, self.room_id = username, room_id
        self._stop_event = threading.Event()
        self._shutdown = False  # the program is closing: leave merging to the next start
        self._proc = None
        self._runs = 0
        self._finished = False
        self.started_at = time.time()
        self.quality = ""
        self.phase = "starting"  # starting, recording, reconnecting, merging
        self.outputs = []  # final .mp4 file(s) once merged
        self.wait_until = None  # while waiting for a dropped live to come back
        self.stats = {}  # viewers, total_viewers, new_followers, peak_viewers, gift_senders, diamonds, updated
        self._gifters = {}  # user_id -> (name, most coins seen), kept after they leave the room
        self.history = []  # [(time, viewers)] for the viewer graph
        stamp = time.strftime("%Y%m%d_%H%M%S")
        self.session_dir = os.path.join(cfg.path(cfg.output_dir), username, f"{username}_{stamp}")

    def stop(self, shutdown=False):
        self._shutdown = self._shutdown or shutdown
        self._stop_event.set()
        p = self._proc
        if p and p.poll() is None:
            p.terminate()  # ffmpeg finishes the current .ts cleanly on SIGTERM

    def run(self):
        os.makedirs(self.session_dir, exist_ok=True)
        threading.Thread(target=self._stats_loop, name=f"stats-{self.username}", daemon=True).start()
        log.info("[%s] live! recording to %s", self.username, self.session_dir)
        self.notifier.send(f"🔴 @{self.username} เริ่มไลฟ์แล้ว กำลังบันทึก")
        try:
            self._record_loop()
        except Exception:
            log.exception("[%s] recorder crashed", self.username)
        self._finished = True
        summary = self._stats_summary()
        why = "หยุดบันทึกแล้ว" if self._stop_event.is_set() else "ไลฟ์จบ"
        if self.cfg.merge_on_end and self._shutdown and self.bytes_recorded():
            # A long merge would be killed when the service stops; the next start merges it
            self.notifier.send(f"⏹ @{self.username} หยุดบันทึกเพราะปิดโปรแกรม "
                               f"จะรวมไฟล์ให้อัตโนมัติเมื่อเปิดโปรแกรมใหม่{summary}")
        elif self.cfg.merge_on_end:
            self.phase = "merging"
            try:
                outs = self.outputs = merge_session(self.session_dir, self.cfg.ffmpeg,
                                                    self.cfg.delete_segments_after_merge)
                err = None
            except MergeError as e:
                outs, err = [], e
            if outs:
                where = outs[0] if len(outs) == 1 else f"{len(outs)} ไฟล์ (รูปแบบสตรีมเปลี่ยนกลางไลฟ์): " + ", ".join(outs)
                self.notifier.send(f"✅ @{self.username} {why} บันทึกไว้ที่ {where}{summary}")
            elif self.bytes_recorded():
                self.notifier.send(f"⚠️ @{self.username} {why} แต่รวมไฟล์เป็น MP4 ไม่สำเร็จ ({err}) "
                                   f"ไฟล์ย่อยยังอยู่ครบใน {self.session_dir} (กดรวมใหม่ได้ในหน้าเว็บ){summary}")
            else:
                self.notifier.send(f"⚠️ @{self.username} {why} แต่ไม่ได้ข้อมูลวิดีโอเลย "
                                   "(ไลฟ์อาจจำกัดอายุ/ประเทศ หรือ cookie หมดอายุ)")
                try:
                    os.rmdir(self.session_dir)
                except OSError:
                    pass
        else:
            self.notifier.send(f"✅ @{self.username} {why} ไฟล์อยู่ใน {self.session_dir}{summary}")

    def _stats_loop(self):
        """Refresh viewer and gift counts through the shared, rate-limited client."""
        while not self._stop_event.is_set() and not self._finished:
            try:
                s = self.api.room_stats(self.room_id)
                if s.get("anchor_id"):
                    self._add_gifters(self.api.gifters(self.room_id, s["anchor_id"]))
            except CaptchaRequired:
                return
            except (TikTokError, OSError, ValueError) as e:  # a dropped connection must not end the stats
                log.debug("[%s] stats failed: %s", self.username, e)
            else:
                peak = max(self.stats.get("peak_viewers") or 0, s.get("viewers") or 0)
                self.stats = {**s, "peak_viewers": peak, "updated": time.time(), **self._gift_totals()}
                if s.get("viewers") is not None:
                    self.history = (self.history + [(int(time.time()), s["viewers"])])[-1440:]
            if self._stop_event.wait(self.cfg.stats_interval):
                return

    def _add_gifters(self, seen):
        for uid, (name, coins) in seen.items():
            old = self._gifters.get(uid, ("", 0))
            self._gifters[uid] = (name or old[0], max(coins, old[1]))

    def _gift_totals(self):
        top = sorted(self._gifters.values(), key=lambda g: -g[1])
        return {"gift_senders": len(top), "diamonds": sum(c for _, c in top),
                "top_gifters": [{"name": n, "coins": c} for n, c in top[:3]]}

    def _stats_summary(self):
        s = self.stats
        parts = []
        if s.get("peak_viewers"):
            parts.append(f"คนดูสูงสุด {s['peak_viewers']:,}")
        if s.get("new_followers"):
            parts.append(f"ติดตามใหม่ {s['new_followers']:,}")
        if s.get("gift_senders"):
            parts.append(f"ส่งของขวัญ {s['gift_senders']:,} คน")
        if s.get("diamonds"):
            parts.append(f"เพชร {s['diamonds']:,}")
        return (" · " + " · ".join(parts)) if parts else ""

    def bytes_recorded(self):
        total = 0
        try:
            for e in os.scandir(self.session_dir):
                if e.name.endswith(".ts"):
                    total += e.stat().st_size
        except OSError:
            pass
        return total

    def _record_loop(self):
        """Record until the live is gone for longer than rejoin_minutes.

        A drop, or the streamer ending and starting a new live, within that
        window keeps writing into this session, so it all merges into one clip."""
        grace = self.cfg.rejoin_minutes * 60
        drop_since = None
        tries = 0
        while not self._stop_event.is_set():
            started = time.time()
            try:
                url, quality = self.api.stream_url(self.room_id, self.cfg.stream_preference)
                log.info("[%s] stream quality %s", self.username, quality)
                self.quality, self.phase = quality, "recording"
                self.wait_until = None
                self._run_ffmpeg(url)
            except CaptchaRequired as e:
                self.notifier.send(f"⚠️ @{self.username}: {e}")
                return
            except TikTokError as e:
                log.warning("[%s] cannot get stream: %s", self.username, e)
            if self._stop_event.is_set():
                return

            # A drop starts when real recording stops; brief failed retries don't restart the clock
            if drop_since is None or time.time() - started > 60:
                drop_since, tries = time.time(), 0
                log.info("[%s] stream stopped; waiting up to %g min for it to come back",
                         self.username, self.cfg.rejoin_minutes)
            if not self._wait_for_return(drop_since + grace, tries):
                log.info("[%s] not live again within %g min; finishing this clip",
                         self.username, self.cfg.rejoin_minutes)
                return
            tries += 1

    def _wait_for_return(self, deadline, tries):
        """Poll until the channel is live again (True) or the deadline passes (False)."""
        self.phase, self.wait_until = "waiting", deadline
        delays = self.cfg.reconnect_delays or [10]
        first = True
        while not self._stop_event.is_set():
            if not first or tries:
                delay = min(delays[min(tries, len(delays) - 1)], 30)
                tries += 1
                if self._stop_event.wait(max(0, min(delay, deadline - time.time()))):
                    return False
            first = False
            if self._is_live_again():
                log.info("[%s] live again (room %s); continuing the same clip", self.username, self.room_id)
                self.phase = "reconnecting"
                return True
            if time.time() >= deadline:
                return False
        return False

    def _is_live_again(self):
        """Look the user up again: a restarted live has a new room ID."""
        try:
            st = self.api.room_status(self.username)
        except CaptchaRequired as e:
            self.notifier.send(f"⚠️ @{self.username}: {e}")
            return False
        except TikTokError as e:
            log.warning("[%s] status check failed: %s", self.username, e)
            return False
        if st.is_live and st.room_id:
            self.room_id = st.room_id
            return True
        return False

    def _run_ffmpeg(self, url):
        # The run number keeps a reconnect in the same second from overwriting a file
        self._runs += 1
        cmd = build_ffmpeg_cmd(self.cfg, url, self.session_dir, self.username, self._runs)
        self._proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        for line in self._proc.stderr:
            line = line.strip()
            if line:
                log.debug("[%s] ffmpeg: %s", self.username, line)
        rc = self._proc.wait()
        self._proc.stderr.close()
        log.info("[%s] ffmpeg exited (code %s)", self.username, rc)
