"""不打字 (budazi) for Windows and macOS: hold a key, speak, release -> cleaned text is pasted."""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
from datetime import datetime

import pystray
from PIL import Image, ImageDraw
from pynput import keyboard

from . import config, system
from .asr import SenseVoice
from .audio import Recorder
from .live import LiveTranscriber
from .polish import TARGET_LANGUAGES, VOICE_LEVELS, Polisher
from .system import foreground_exe, paste_text

log = logging.getLogger("budazi")
RED, AMBER, GREEN, GREY = "#ff4d4f", "#f5a524", "#3fb950", "#9aa4b2"   # indicator dot colors
HISTORY = config.ROOT / "history.jsonl"


def _icon(color: str) -> Image.Image:
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((22, 6, 42, 38), radius=10, fill=color)       # mic head
    d.arc((14, 18, 50, 48), 0, 180, fill=color, width=4)               # holder
    d.line((32, 48, 32, 58), fill=color, width=4)
    d.line((22, 58, 42, 58), fill=color, width=4)
    return img


IDLE, REC, BUSY = _icon("#9aa4b2"), _icon("#e5484d"), _icon("#f5a524")


_FILLERS = {"", "yeah", "oh", "uh", "um", "hmm", "the", "a", "i",
            "嗯", "啊", "呃", "哦", "唉", "诶", "嗯嗯", "啊啊",
            "그", "음", "네", "ん", "うん"}  # SenseVoice also hears silence as Korean/Japanese


def _is_noise(raw: str) -> bool:
    """SenseVoice turns silence/breath into 'Yeah.' or '嗯。' -- don't paste those."""
    core = "".join(ch for ch in raw.lower() if ch.isalnum())
    return core in _FILLERS


def load_voice_samples(path, n: int = 3, exclude_raw: str | None = None) -> list[str]:
    """Recent cleaned texts that still sound like the user (not concise/restructured)."""
    out = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in reversed(lines):
        try:
            h = json.loads(line)
        except ValueError:
            continue
        text = h.get("text", "")
        if h.get("level", "strong") in ("light", "strong") and 40 <= len(text) <= 300 \
                and text not in out and h.get("raw") != exclude_raw:
            out.append(text)
        if len(out) >= n:
            break
    return out


def _beep(kind: str) -> None:
    try:
        system.play_tone(kind)
    except Exception:  # noqa: BLE001
        pass


class App:
    def __init__(self):
        self.cfg, key = config.load()
        log.info("loading SenseVoice ...")
        self.asr = SenseVoice(self.cfg.model_dir, self.cfg.language, self.cfg.asr_threads)
        self.rec = Recorder(self.cfg.sample_rate)
        self.polisher = None
        self.startup_note = ""
        local = config.is_local_url(self.cfg.polish_base_url)
        if key or local:
            self.polisher = Polisher(key, self.cfg.polish_base_url, self.cfg.polish_model,
                                     self.cfg.polish_timeout_s if not local else
                                     max(self.cfg.polish_timeout_s, 30))
            threading.Thread(target=self.polisher.warmup, daemon=True).start()
            log.info("polish via %s (%s)", self.cfg.polish_base_url, "local" if local else "cloud")
        elif self.cfg.polish and self.cfg.backend != "local":
            self.startup_note = "\n未配置 API key：只输出识别原文，不做 AI 润色（见 README）。"
            log.warning("no API key found; pasting raw transcripts")
        # local LLM (Ollama / LM Studio): no key, text never leaves the computer
        self.local_polisher = Polisher(None, self.cfg.local_base_url, self.cfg.local_model,
                                       self.cfg.local_timeout_s)
        if self.cfg.backend == "local":
            self.startup_note = f"\n润色用本地模型：{self.cfg.local_model}"
            threading.Thread(target=self._warm_local, daemon=True).start()
        names = {"ctrl": ["ctrl_l", "ctrl_r", "ctrl"], "alt": ["alt_l", "alt_r", "alt_gr"]}
        self.hotkeys = {getattr(keyboard.Key, n) for n in names.get(self.cfg.hotkey, [self.cfg.hotkey])}
        ctrl = "Control" if system.IS_MAC else "Ctrl"
        self.hotkey_label = {"ctrl": f"{ctrl}（左右都行）", "ctrl_r": f"右 {ctrl}",
                             "alt_r": "右 Option" if system.IS_MAC else "右 Alt"}.get(
            self.cfg.hotkey, self.cfg.hotkey)
        self.recording = False
        self.cancelled = False
        self.active_key = None
        self.live: LiveTranscriber | None = None
        self._worker_thread: threading.Thread | None = None
        self.overlay = None
        if self.cfg.overlay:  # macOS also colors the menu-bar icon
            try:
                if system.IS_MAC:
                    from .macoverlay import Overlay
                else:
                    from .overlay import Overlay
                self.overlay = Overlay(lambda: self.rec.level)
            except Exception:  # noqa: BLE001
                log.exception("overlay failed to start; continuing without it")
        self._ignore_keys_until = 0.0
        self._take = 0          # counts Ctrl holds, so a late timer can't touch a newer one
        self._ui_shown = False
        self.handsfree = False
        self._stop_on_release = False
        self._first_down: float | None = None   # first Ctrl of a possible double tap
        self._first_dirty = False               # ...turned out to be part of a shortcut
        self._double_tap_until = 0.0            # a Ctrl press before this starts recording
        self.t_start = 0.0
        self.last_text = ""
        self.jobs: queue.Queue = queue.Queue()
        key = self.hotkey_label.split("（")[0]
        self.how_to = (f"按住 {self.hotkey_label} 说话，说完松开" if self.cfg.activation == "hold"
                       else f"连按两下 {key}：第二下按住说话松开结束；或按两下后免提说话，再按一下 {key} 结束")
        self.tray = pystray.Icon("budazi", IDLE, f"不打字：{self.how_to}"[:120],
                                 self._menu())

    # ---------- tray ----------
    def _menu(self):
        return pystray.Menu(
            pystray.MenuItem("AI 润色", self._toggle_polish, checked=lambda _: self.cfg.polish),
            pystray.MenuItem("  轻度（去口头禅、改口误）", lambda: self._set_level("light"),
                             checked=lambda _: self.cfg.polish_level == "light", radio=True),
            pystray.MenuItem("  重度（再合并重复、理顺语序）", lambda: self._set_level("strong"),
                             checked=lambda _: self.cfg.polish_level == "strong", radio=True),
            pystray.MenuItem("  精炼（删铺垫、先说重点，约一半长度）", lambda: self._set_level("concise"),
                             checked=lambda _: self.cfg.polish_level == "concise", radio=True),
            pystray.MenuItem("  梳理（补上跳掉的逻辑、调顺序，保留你的文风）",
                             lambda: self._set_level("restructure"),
                             checked=lambda _: self.cfg.polish_level == "restructure", radio=True),
            pystray.MenuItem(lambda _: f"  翻译（先梳理，再写成地道的{self._target_label()}）",
                             lambda: self._set_level("translate"),
                             checked=lambda _: self.cfg.polish_level == "translate", radio=True),
            pystray.MenuItem("  自定义（用你自己的提示词，在 config.toml 的 custom_prompt 里改）",
                             lambda: self._set_level("custom"),
                             checked=lambda _: self.cfg.polish_level == "custom", radio=True),
            pystray.MenuItem("  翻译成", pystray.Menu(*[
                pystray.MenuItem(label, (lambda k: lambda: self._set_target(k))(key),
                                 checked=(lambda k: lambda _: self.cfg.translate_to == k)(key),
                                 radio=True)
                for key, (label, _) in TARGET_LANGUAGES.items()])),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("用云端模型", lambda: self._set_backend("cloud"),
                             checked=lambda _: self.cfg.backend == "cloud", radio=True),
            pystray.MenuItem(lambda _: f"用本地模型（{self.cfg.local_model}，不联网）",
                             lambda: self._set_backend("local"),
                             checked=lambda _: self.cfg.backend == "local", radio=True),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("重新粘贴上一条", lambda: self.jobs.put(("repaste", None))),
            pystray.MenuItem("打开历史记录", lambda: system.open_path(HISTORY)
                             if HISTORY.exists() else None),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出", self._quit),
        )

    def _on_tray_ready(self, icon):
        icon.visible = True
        try:
            icon.notify(f"已启动。{self.how_to}。"
                        + self.startup_note, "不打字")
        except Exception:  # noqa: BLE001
            pass
        if self.cfg.beep:
            _beep("ready")

    def _set_level(self, level: str):
        self.cfg.polish_level = level
        log.info("polish level -> %s", level)

    def _target_label(self) -> str:
        return TARGET_LANGUAGES.get(self.cfg.translate_to, TARGET_LANGUAGES["english"])[0]

    def _set_target(self, target: str):
        """Picking a language also switches to the 翻译 level: that's why you picked one."""
        self.cfg.translate_to = target
        self.cfg.polish_level = "translate"
        log.info("translate to -> %s", target)

    def _toggle_polish(self):
        self.cfg.polish = not self.cfg.polish

    # ---------- cloud / local switch ----------
    def _set_backend(self, backend: str):
        if backend == self.cfg.backend:
            return
        self.cfg.backend = backend
        log.info("polish backend -> %s", backend)
        if backend == "local":
            threading.Thread(target=self._warm_local, daemon=True).start()
        else:
            threading.Thread(target=self._unload_local, daemon=True).start()

    def _warm_local(self):
        """Load the local model into VRAM now, so the next dictation isn't the slow one."""
        self._ui("processing", "本地模型加载中")
        try:
            _, dt = self.local_polisher.polish("测试", level="light")
            log.info("local model %s ready (%.1fs)", self.cfg.local_model, dt)
            self._ui("flash", f"本地模型已就绪（{dt:.0f} 秒）", GREEN, 1.5)
        except Exception as e:  # noqa: BLE001
            log.warning("local model not reachable: %s", e)
            self._ui("flash", "本地模型连不上：Ollama 开了吗？", RED, 3.0)

    def _unload_local(self):
        """Free the GPU right away when going back to the cloud (Ollama keeps models 5 min)."""
        base = self.cfg.local_base_url.rsplit("/v1", 1)[0]
        try:
            import httpx
            httpx.post(f"{base}/api/generate", json={"model": self.cfg.local_model, "keep_alive": 0},
                       timeout=10)
            log.info("unloaded local model %s", self.cfg.local_model)
        except Exception:  # noqa: BLE001  not Ollama, or not running: nothing to unload
            pass

    def _quit(self):
        self.jobs.put(("quit", None))
        self.tray.stop()

    def _ui(self, kind: str, *args) -> None:
        """Update the on-screen indicator (no-op if it's turned off or failed to start)."""
        if self.overlay is None:
            return
        try:
            getattr(self.overlay, {"recording": "recording", "processing": "processing",
                                   "flash": "flash", "hide": "hide"}[kind])(*args)
        except Exception:  # noqa: BLE001
            pass

    def _set_icon(self, img) -> None:
        if system.IS_MAC:
            # AppKit may only be touched from the main thread (where pystray runs the app)
            from PyObjCTools import AppHelper
            AppHelper.callAfter(setattr, self.tray, "icon", img)
            return
        # Windows: updating the tray can block; keep it off the keyboard-hook thread
        threading.Thread(target=setattr, args=(self.tray, "icon", img), daemon=True).start()

    def _cancel(self, why: str) -> None:
        if self.recording and not self.cancelled:
            log.info("cancelled: %s", why)
            self.cancelled = True
            if self._ui_shown:  # it's a shortcut after all: just get out of the way
                self._ui("hide")
                self._set_icon(IDLE)

    def _show_recording_ui(self, take: int) -> None:
        """Show 'recording' (hold mode: after ui_delay_ms, only if still a plain Ctrl hold)."""
        if self.recording and not self.cancelled and take == self._take:
            self._ui_shown = True
            self._ui("recording")
            self._set_icon(REC)
            if self.cfg.beep:
                _beep("start")

    # ---------- hotkey (must return fast: it runs inside the OS keyboard hook) ----------
    #
    # activation = "double_tap" (default): a quick Ctrl tap, then Ctrl again within
    #   double_tap_gap_ms starts recording on that second press.
    #     - keep holding the second press: talk, release to finish (like hold-to-talk)
    #     - tap the second press too: hands-free; talk freely, tap Ctrl once more to finish,
    #       Esc to cancel
    #   A single Ctrl, a long Ctrl hold and every Ctrl+key shortcut never record.
    # activation = "hold": the old behaviour, recording starts as soon as Ctrl goes down.

    def _start_take(self, key, show_ui_now: bool) -> None:
        self.recording, self.cancelled, self.active_key = True, False, key
        self.handsfree, self._stop_on_release = False, False
        self.t_start = time.perf_counter()
        self.rec.start()          # the pre-roll keeps the ~300 ms before this moment
        self.live = LiveTranscriber(self.asr, self.rec, self.cfg.sample_rate, _is_noise)
        self._take += 1
        self._ui_shown = False
        if show_ui_now:
            self._show_recording_ui(self._take)
        else:  # hold mode: wait a moment so quick Ctrl+C / Ctrl+V don't flash the indicator
            t = threading.Timer(self.cfg.ui_delay_ms / 1000, self._show_recording_ui,
                                args=(self._take,))
            t.daemon = True
            t.start()

    def _enter_handsfree(self) -> None:
        self.handsfree = True
        take = self._take
        log.info("hands-free recording (tap Ctrl to finish, Esc to cancel)")
        self._ui("recording", "免提中")
        t = threading.Timer(self.cfg.handsfree_max_s, self._handsfree_timeout, args=(take,))
        t.daemon = True
        t.start()

    def _handsfree_timeout(self, take: int) -> None:
        if self.recording and self.handsfree and take == self._take:
            log.info("hands-free recording reached %ss; finishing", self.cfg.handsfree_max_s)
            self._end_take()

    def _on_press(self, key):
        if time.perf_counter() < self._ignore_keys_until:
            return  # synthetic Ctrl+V from our own paste
        now = time.perf_counter()
        if key in self.hotkeys:
            if self.recording:
                if self.handsfree:
                    self._stop_on_release = True   # finish when this Ctrl tap is released
                return                             # (otherwise: key auto-repeat while held)
            if self.cfg.activation == "hold":
                self._start_take(key, show_ui_now=False)
            elif now <= self._double_tap_until:   # second Ctrl of a double tap
                self._double_tap_until = 0.0
                self._start_take(key, show_ui_now=True)
            elif self._first_down is None:          # maybe the first Ctrl of a double tap
                self._first_down, self._first_dirty = now, False
            return
        # any other key
        self._double_tap_until = 0.0
        if self._first_down is not None:
            self._first_dirty = True                # Ctrl was part of a shortcut
        if not self.recording:
            return
        if self.handsfree:
            if key == keyboard.Key.esc:
                self._cancel("Esc pressed in hands-free mode")
                self._end_take()
            elif self._stop_on_release:
                self._stop_on_release = False       # it's Ctrl+something, not the stop tap
        else:
            # another key while holding -> user is typing a shortcut (Ctrl+C...), not dictating
            self._cancel(f"{key} pressed while holding hotkey")

    def _on_click(self, x, y, button, pressed):
        if pressed:
            self._double_tap_until = 0.0
            if not self.handsfree:
                self._cancel("mouse click while holding hotkey")

    def _on_scroll(self, x, y, dx, dy):
        if not self.handsfree:
            self._cancel("mouse scroll while holding hotkey")

    def _on_release(self, key):
        if time.perf_counter() < self._ignore_keys_until:
            return
        if key not in self.hotkeys:
            return
        now = time.perf_counter()
        if not self.recording:
            if self._first_down is not None:
                tap = not self._first_dirty and (now - self._first_down) * 1000 <= self.cfg.tap_max_ms
                self._first_down = None
                if tap:
                    self._double_tap_until = now + self.cfg.double_tap_gap_ms / 1000
            return
        if self.handsfree:
            if self._stop_on_release:
                self._end_take()
            return
        if (self.cfg.activation != "hold" and not self.cancelled
                and (now - self.t_start) * 1000 <= self.cfg.tap_max_ms):
            self._enter_handsfree()                 # second Ctrl was a tap too
            return
        self._end_take()

    def _end_take(self) -> None:
        if not self.recording:
            return
        self.recording = False
        self.handsfree = False
        audio = self.rec.stop()
        held_ms = (time.perf_counter() - self.t_start) * 1000
        log.info("hotkey released after %.0fms, audio %.1fs, peak %.3f", held_ms,
                 len(audio) / self.cfg.sample_rate, float(abs(audio).max()) if len(audio) else 0)
        live, self.live = self.live, None
        audio_ms = len(audio) / self.cfg.sample_rate * 1000
        if not self.cancelled and not self.rec.available:
            live.cancel()
            self._set_icon(IDLE)
            log.warning("no microphone connected")
            self._ui("flash", "没找到麦克风：插好后会自动连上", AMBER, 3.0)
            return
        if not self.cancelled and held_ms > 1000 and audio_ms < held_ms * 0.5:
            # the microphone stream died during this take (the watchdog reopens it)
            live.cancel()
            self._set_icon(IDLE)
            log.warning("got %.0fms of audio for a %.0fms hold: microphone dropped", audio_ms, held_ms)
            self._ui("flash", "麦克风刚断开，已重连，请再说一次", AMBER, 2.5)
            return
        peak = float(abs(audio).max()) if len(audio) else 0.0
        if not self.cancelled and held_ms >= self.cfg.min_hold_ms and peak < 0.001:
            # digital silence: real rooms always have some noise (peak > 0.002). The mic is
            # muted (hardware mute button, Windows input volume 0) or another device is used.
            live.cancel()
            self._set_icon(IDLE)
            log.warning("microphone %s delivered pure silence (peak %.5f)", self.rec.device_name, peak)
            self._ui("flash", "麦克风没声音：检查静音键 / 输入音量", AMBER, 3.0)
            return
        if self.cancelled or held_ms < self.cfg.min_hold_ms:
            live.cancel()
            self._set_icon(IDLE)
            self._ui("hide")   # shortcuts and taps end silently
            return
        if self.cfg.beep:
            _beep("stop")
        self._ui("processing", "识别中")
        self._set_icon(BUSY)
        self._ensure_worker()
        self.jobs.put(("dictate", (audio, foreground_exe(), live)))

    # ---------- worker ----------
    def _worker(self):
        # This thread must never die: one bad job (or a tray-icon hiccup) used to kill it,
        # after which every recording just piled up unprocessed.
        while True:
            try:
                kind, arg = self.jobs.get()
                if kind == "quit":
                    return
                if kind == "repaste" and self.last_text:
                    time.sleep(0.2)
                    self._paste(self.last_text, foreground_exe())
                elif kind == "dictate":
                    self._dictate(*arg)
            except BaseException:  # noqa: BLE001
                log.exception("job failed")
                self._ui("flash", "出错了，详情见 budazi.log", RED, 2.5)
            finally:
                try:
                    self._set_icon(IDLE)
                except BaseException:  # noqa: BLE001
                    pass

    def _ensure_worker(self):
        if self._worker_thread is None or not self._worker_thread.is_alive():
            if self._worker_thread is not None:
                log.error("worker thread had died; restarting it")
            self._worker_thread = threading.Thread(target=self._worker, daemon=True, name="worker")
            self._worker_thread.start()

    def _paste(self, text: str, exe: str):
        # our own Ctrl+V goes through the keyboard hook too; ignore it there
        self._ignore_keys_until = time.perf_counter() + 5
        try:
            paste_text(text, self.cfg.restore_clipboard, exe)
        finally:  # hook events for our keystrokes can arrive a moment later
            self._ignore_keys_until = time.perf_counter() + 0.15

    def _save_take(self, audio) -> str | None:
        """Keep the last N recordings in recordings/ for debugging recognition."""
        if self.cfg.keep_recordings <= 0:
            return None
        import soundfile as sf
        d = config.ROOT / "recordings"
        d.mkdir(exist_ok=True)
        path = d / f"{datetime.now():%Y%m%d-%H%M%S}.wav"
        sf.write(path, audio, self.cfg.sample_rate)
        for old in sorted(d.glob("*.wav"))[:-self.cfg.keep_recordings]:
            old.unlink(missing_ok=True)
        return path.name

    def _dictate(self, audio, exe: str, live: LiveTranscriber | None = None):
        t0 = time.perf_counter()
        try:
            wav = self._save_take(audio)
        except Exception:  # noqa: BLE001
            wav = None
        if live is not None:
            raw, t_asr, pieces = live.finish(audio)
            if pieces > 1:
                log.info("transcribed in %d pieces while recording", pieces)
        else:
            raw, t_asr = self.asr.transcribe(audio, self.cfg.sample_rate)
        if _is_noise(raw):
            log.info("(no speech: %r)", raw)
            self._ui("flash", "没听到说话", GREY, 1.2)
            return
        level_name = {"light": "轻度", "strong": "重度", "concise": "精炼",
                      "restructure": "梳理", "custom": "自定义",
                      "translate": f"译{self._target_label()}"}.get(self.cfg.polish_level, "")
        use_local = self.cfg.backend == "local"
        polisher = self.local_polisher if use_local else self.polisher
        if self.cfg.polish and polisher:
            self._ui("processing", f"整理中（{level_name}{'·本地' if use_local else ''}）")
        text, t_llm, err, model_used = raw, 0.0, None, None
        level = self.cfg.polish_level
        # 翻译 always goes to the LLM: a short phrase still has to come out in the target language
        if self.cfg.polish and polisher and (len(raw) >= self.cfg.skip_polish_under_chars
                                             or level == "translate"):
            style = self.cfg.app_styles.get(exe)
            if use_local:
                # one local model for everything; no cloud fallback (text must stay on this computer)
                models = [self.cfg.local_model]
            else:
                models = [self.cfg.polish_model]
                if level in self.cfg.level_models:            # e.g. restructure on a smarter model
                    models.insert(0, self.cfg.level_models[level])
                elif (len(raw) >= self.cfg.long_min_chars and self.cfg.long_model
                        and level in self.cfg.long_model_levels):
                    models.insert(0, self.cfg.long_model)  # fall back to the fast model
            voice = load_voice_samples(HISTORY, 3) if level in VOICE_LEVELS else None
            for m in models:
                try:
                    text, t_llm = polisher.polish(raw, self.cfg.dictionary, style,
                                                  model=m, level=level, voice_samples=voice,
                                                  target=self.cfg.translate_to,
                                                  custom_prompt=self.cfg.custom_prompt)
                    text, err, model_used = text or raw, None, m
                    break
                except Exception as e:  # noqa: BLE001  never lose what the user said
                    err = f"{m.split('/')[-1]}: {type(e).__name__}: {e}"
                    log.warning("polish failed (%s)", err)
                    text = raw
        self._paste(text, exe)
        self.last_text = text
        if err and use_local:
            self._ui("flash", "本地模型没响应，已输入原文", AMBER, 2.5)
        elif err:
            self._ui("flash", "润色失败，已输入原文", AMBER, 2.0)
        else:
            self._ui("flash", f"已输入 {len(text)} 字", GREEN, 0.9)
        total = time.perf_counter() - t0
        short = model_used.split("/")[-1] if model_used else "raw"
        log.info("[%s] asr %.0fms llm %.0fms (%s) total %.0fms | %s -> %s",
                 exe, t_asr * 1000, t_llm * 1000, short, total * 1000, raw, text)
        with HISTORY.open("a", encoding="utf-8") as f:
            f.write(json.dumps({
                "time": datetime.now().isoformat(timespec="seconds"), "app": exe,
                "audio_s": round(len(audio) / self.cfg.sample_rate, 2),
                "raw": raw, "text": text, "asr_ms": round(t_asr * 1000),
                "llm_ms": round(t_llm * 1000), "model": short, "wav": wav,
                "level": self.cfg.polish_level if model_used else "raw",
                "backend": self.cfg.backend,
                "total_ms": round(total * 1000), "error": err,
            }, ensure_ascii=False) + "\n")

    def run(self):
        self._ensure_worker()
        listener = keyboard.Listener(on_press=self._on_press, on_release=self._on_release)
        listener.start()
        from pynput import mouse
        mouse.Listener(on_click=self._on_click, on_scroll=self._on_scroll, daemon=True).start()
        log.info("ready: hold %s and speak (microphone: %s)", self.cfg.hotkey, self.rec.device_name)
        self.tray.run(setup=self._on_tray_ready)
        listener.stop()
        self.rec.close()


def main():
    if not system.single_instance():
        system.message_box("不打字 已经在运行了。\n\n" + system.TRAY_HINT)
        return
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S",
        handlers=[logging.StreamHandler(),
                  logging.FileHandler(config.ROOT / "budazi.log", encoding="utf-8")])
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # pythonw has no stderr: send uncaught errors from any thread to the log file
    import sys
    threading.excepthook = lambda a: log.error(
        "uncaught error in thread %s", a.thread.name if a.thread else "?",
        exc_info=(a.exc_type, a.exc_value, a.exc_traceback))
    sys.excepthook = lambda t, v, tb: log.error("uncaught error", exc_info=(t, v, tb))
    try:
        import faulthandler
        globals()["_FAULT_LOG"] = open(config.ROOT / "budazi.crash.log", "a", encoding="utf-8")
        faulthandler.enable(globals()["_FAULT_LOG"], all_threads=True)
    except Exception:  # noqa: BLE001
        pass
    try:
        App().run()
    except Exception as e:  # noqa: BLE001  pythonw has no console, so show startup errors
        log.exception("startup failed")
        system.message_box(f"不打字 启动失败：\n{type(e).__name__}: {e}\n\n详情见 budazi.log",
                           error=True)


if __name__ == "__main__":
    main()
