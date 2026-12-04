"""Microphone recorder that keeps a short pre-roll so the first syllable isn't cut.

The input stream stays open the whole time. If the microphone is unplugged / re-plugged,
the PC wakes from sleep, or Windows resets its audio devices, that stream can silently
stop delivering audio (no error, just nothing). A watchdog notices when no audio block
has arrived for a moment and reopens the stream on the current default microphone.
"""
from __future__ import annotations

import collections
import logging
import threading
import time

import numpy as np
import sounddevice as sd

log = logging.getLogger("budazi")
STALL_S = 1.5        # no audio block for this long -> stream is dead, reopen it


class Recorder:
    def __init__(self, sample_rate: int = 16000, preroll_ms: int = 300):
        self.sr = sample_rate
        self.block = 1024
        self._preroll = collections.deque(
            maxlen=max(1, preroll_ms * sample_rate // 1000 // self.block + 1))
        self._chunks: list[np.ndarray] = []
        self._recording = False
        self._lock = threading.Lock()
        self.level = 0.0  # last block RMS, for UI
        self.reconnects = 0
        self.device_name = ""
        self._last_cb = time.monotonic()
        self._closed = False
        self._stream = None
        self._missing_logged = False
        try:
            self._open()
        except Exception as e:  # noqa: BLE001  no microphone right now: start anyway
            log.warning("no microphone available at start-up (%s); waiting for one", e)
            self._missing_logged = True
            self.device_name = "(none)"
        threading.Thread(target=self._watchdog, daemon=True, name="mic-watchdog").start()

    # ---- stream management ----
    def _open(self, refresh: bool = False) -> None:
        if refresh:
            # PortAudio caches the device list at start-up; re-scan so a re-plugged
            # microphone (new device index) is found again.
            sd._terminate()
            sd._initialize()
        self._stream = sd.InputStream(samplerate=self.sr, channels=1, dtype="float32",
                                      blocksize=self.block, callback=self._cb)
        self._stream.start()
        self._last_cb = time.monotonic()
        try:
            self.device_name = sd.query_devices(self._stream.device)["name"]
        except Exception:  # noqa: BLE001
            self.device_name = "?"

    def _reopen(self) -> None:
        old, self._stream = self._stream, None
        try:
            if old is not None:
                old.abort()
                old.close()
        except Exception:  # noqa: BLE001
            pass
        self._open(refresh=True)
        self.reconnects += 1
        self._missing_logged = False
        log.warning("microphone (re)connected: %s", self.device_name)

    @property
    def available(self) -> bool:
        return self._stream is not None

    def _watchdog(self) -> None:
        while not self._closed:
            time.sleep(0.5)
            if self._closed:
                return
            if time.monotonic() - self._last_cb > STALL_S:
                try:
                    self._reopen()
                except Exception as e:  # noqa: BLE001  e.g. no microphone right now: retry
                    self._stream = None
                    if not self._missing_logged:  # log once, not every 2 s
                        log.warning("microphone not available (%s); retrying", e)
                        self._missing_logged = True
                    self._last_cb = time.monotonic()  # wait another STALL_S before retrying

    def healthy(self) -> bool:
        return time.monotonic() - self._last_cb < STALL_S

    # ---- audio ----
    def _cb(self, indata, frames, time_info, status):
        self._last_cb = time.monotonic()
        data = indata[:, 0].copy()
        self.level = float(np.sqrt(np.mean(data * data)))
        with self._lock:
            if self._recording:
                self._chunks.append(data)
            else:
                self._preroll.append(data)

    def start(self) -> None:
        with self._lock:
            self._chunks = list(self._preroll)
            self._recording = True

    def snapshot(self) -> np.ndarray:
        """Audio recorded so far in the current take (empty when not recording)."""
        with self._lock:
            chunks = list(self._chunks) if self._recording else []
        return np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.float32)

    def stop(self) -> np.ndarray:
        with self._lock:
            self._recording = False
            chunks, self._chunks = self._chunks, []
        if not chunks:
            return np.zeros(0, dtype=np.float32)
        return np.concatenate(chunks)

    def close(self) -> None:
        self._closed = True
        if self._stream is None:
            return
        try:
            self._stream.stop()
            self._stream.close()
        except Exception:  # noqa: BLE001
            pass
