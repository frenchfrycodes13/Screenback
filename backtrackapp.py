# Screenback - a screen replay recorder for Windows
# Copyright (C) 2026 FrenchFryCodes
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the
# Free Software Foundation, version 3. It is distributed WITHOUT ANY
# WARRANTY. See legal/LICENSE.txt or <https://www.gnu.org/licenses/>.

import sys
import os
import time
import json
import re
import queue
import shutil
import subprocess
import tempfile
import threading
import wave
from pathlib import Path
from datetime import datetime

import keyboard
import imageio_ffmpeg
import pyaudiowpatch as pyaudio
from winotify import Notification

from PySide6.QtWidgets import (
    QApplication,
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QMessageBox,
    QProgressBar,
    QDialog,
    QComboBox,
    QFormLayout,
    QListWidget,
    QListWidgetItem,
    QFileDialog,
    QSlider,
    QCheckBox,
    QStackedWidget,
    QToolButton,
    QSizePolicy,
)
from PySide6.QtCore import (
    Qt,
    QTimer,
    QObject,
    Signal,
    QSettings,
    QStandardPaths,
    QUrl,
    QSize,
)
from PySide6.QtGui import (
    QIcon,
    QKeySequence,
    QShortcut,
    QPixmap,
    QPainter,
    QPen,
    QColor,
)
from PySide6.QtMultimedia import QMediaPlayer, QAudioOutput
from PySide6.QtMultimediaWidgets import QVideoWidget


FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()

SEGMENT_LENGTH = 10
PREVIEW_SECONDS = 60  # the viewer loads this much at a time

# If the sound is still slightly off: a positive number (in seconds)
# makes the audio play later, a negative number makes it play earlier.
AUDIO_DELAY = 0.0

# Start FFmpeg detached from the Windows console.
NO_CONSOLE = (
    subprocess.DETACHED_PROCESS
    if os.name == "nt"
    else 0
)


def segment_number(path):
    return int(path.stem.split("_")[-1])


def format_length(seconds):
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    parts = []

    for amount, unit in (
        (hours, "hour"), (minutes, "minute"), (seconds, "second")
    ):
        if amount:
            parts.append(f"{amount} {unit}" + ("s" if amount > 1 else ""))

    return " ".join(parts) or "0 seconds"


def format_clock(seconds):
    hours, seconds = divmod(max(0, int(seconds)), 3600)
    minutes, seconds = divmod(seconds, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}"


class AudioRecorder:
    """Records one device (computer sound or microphone) to disk.

    Every block of audio is kept on the clock, so it lines up
    with the video. Gaps are filled with silence.
    """

    def __init__(self, folder, name, microphone=False):
        self.folder = folder
        self.name = name
        self.microphone = microphone
        self.error = None
        self.audio = None
        self.stream = None
        self.thread = None
        self.thread_started = False
        self.queue = queue.Queue()
        self.stop_event = threading.Event()

    def start(self):
        try:
            self.audio = pyaudio.PyAudio()

            if self.microphone:
                device = self.audio.get_default_input_device_info()
                self.channels = min(2, int(device["maxInputChannels"]))
            else:
                device = self.audio.get_default_wasapi_loopback()
                self.channels = int(device["maxInputChannels"])

            if self.channels < 1:
                raise RuntimeError("No audio input channels were found.")

            self.rate = int(device["defaultSampleRate"])
            self.frame_size = self.channels * self.audio.get_sample_size(
                pyaudio.paInt16
            )
            self.segment_frames = self.rate * SEGMENT_LENGTH
            self.origin = time.monotonic()

            self.stream = self.audio.open(
                format=pyaudio.paInt16,
                channels=self.channels,
                rate=self.rate,
                input=True,
                input_device_index=device["index"],
                frames_per_buffer=1024,
                stream_callback=self.callback,
            )

            self.thread = threading.Thread(
                target=self.record_loop,
                daemon=True,
            )
            self.thread.start()
            self.thread_started = True

        except Exception:
            self.stop()
            raise

    def callback(self, data, frame_count, time_info, status):
        self.queue.put((time.monotonic(), data))
        return (None, pyaudio.paContinue)

    def record_loop(self):
        written = 0
        audio_file = None

        def write(data):
            nonlocal written, audio_file
            data = memoryview(data)

            while data:
                used = written % self.segment_frames

                if used == 0:
                    if audio_file:
                        audio_file.close()

                    audio_file = open(
                        self.path(written // self.segment_frames), "wb"
                    )

                room = (self.segment_frames - used) * self.frame_size
                part = data[:room]
                audio_file.write(part)
                written += len(part) // self.frame_size
                data = data[len(part):]

            if audio_file:
                audio_file.flush()

        def pad_to(moment):
            target = int((moment - self.origin) * self.rate)

            while written < target:
                count = min(target - written, self.rate)
                write(bytes(count * self.frame_size))

        try:
            while not (self.stop_event.is_set() and self.queue.empty()):
                try:
                    arrived, data = self.queue.get(timeout=0.1)

                except queue.Empty:
                    if (
                        not self.stop_event.is_set()
                        and not self.stream.is_active()
                    ):
                        raise RuntimeError(
                            "The audio device stopped responding."
                        )

                    pad_to(time.monotonic() - 0.5)
                    continue

                # When this block of sound began
                began = arrived - len(data) / self.frame_size / self.rate

                if (began - self.origin) - written / self.rate > 0.2:
                    pad_to(began)

                write(data)

            pad_to(time.monotonic())

        except Exception as e:
            if not self.stop_event.is_set():
                self.error = str(e)

        finally:
            if audio_file:
                audio_file.close()

    def stop(self):
        if self.stream is not None:
            try:
                self.stream.stop_stream()
            except Exception:
                pass

        self.stop_event.set()

        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=4)

        self.thread = None

        if self.stream is not None:
            try:
                self.stream.close()
            except Exception:
                pass

            self.stream = None

        if self.audio is not None:
            try:
                self.audio.terminate()
            except Exception:
                pass

            self.audio = None

    def path(self, number):
        return self.folder / f"{self.name}_{number:06d}.pcm"

    def files(self):
        return list(self.folder.glob(f"{self.name}_*.pcm"))

    def delete_older_than(self, moment):
        for clip in self.files():
            clip_end = (
                self.origin + (segment_number(clip) + 1) * SEGMENT_LENGTH
            )

            if clip_end < moment:
                try:
                    clip.unlink()
                except OSError:
                    pass

    def write_wav(self, path, start_moment, duration):
        """Save the audio for one stretch of time as a WAV file."""
        position = int((start_moment - self.origin) * self.rate)
        end = position + int(duration * self.rate)

        with wave.open(str(path), "wb") as output:
            output.setnchannels(self.channels)
            output.setsampwidth(self.frame_size // self.channels)
            output.setframerate(self.rate)

            while position < end:
                data = b""

                if position < 0:
                    count = min(-position, end - position, self.rate)
                else:
                    number, offset = divmod(position, self.segment_frames)
                    count = min(
                        self.segment_frames - offset, end - position
                    )

                    if self.path(number).exists():
                        with open(self.path(number), "rb") as clip:
                            clip.seek(offset * self.frame_size)
                            data = clip.read(count * self.frame_size)

                silence = bytes(count * self.frame_size - len(data))
                output.writeframes(data + silence)
                position += count


def checkmark_image(folder):
    """Draw the tick used inside the white checkboxes."""
    pixmap = QPixmap(18, 18)
    pixmap.fill(QColor("white"))
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(QPen(QColor("#2563eb"), 3))
    painter.drawLine(3, 9, 7, 13)
    painter.drawLine(7, 13, 15, 5)
    painter.end()
    path = folder / "checkmark.png"
    pixmap.save(str(path))
    return path.as_posix()


class Session:
    """One stretch of recording, from Start Buffer to Stop Buffer."""

    def __init__(self, folder, offset):
        self.folder = folder
        self.offset = offset  # where it begins on the buffer timeline
        self.video_started_at = None
        self.length = 0  # seconds, once recording has stopped
        self.system_audio = None
        self.mics = []
        self.video_format = None  # (fps, resolution) used to record it

    def seconds(self, live):
        if not live:
            return self.length

        if self.video_started_at is None:
            return 0

        return max(0, time.monotonic() - self.video_started_at)

    def recorders(self):
        return [self.system_audio] + [
            recorder for recorder in self.mics if recorder.files()
        ]

    def write_info(self, live):
        """Save what is needed to read this footage after a restart."""
        if self.video_started_at is None:
            return

        info = {
            "length": self.seconds(live),
            "video_format": self.video_format,
            "recorders": [
                {
                    "name": r.name,
                    "rate": r.rate,
                    "channels": r.channels,
                    "frame_size": r.frame_size,
                    "origin": r.origin - self.video_started_at,
                }
                for r in [self.system_audio, *self.mics]
            ],
        }
        temp = self.folder / "session.tmp"
        temp.write_text(json.dumps(info), encoding="utf-8")
        temp.replace(self.folder / "session.json")

    def finish(self, stopped_at):
        """Switch from the computer's clock to times within the session."""
        self.length = max(0, stopped_at - self.video_started_at)
        self.write_info(live=False)

        for recorder in [self.system_audio, *self.mics]:
            recorder.origin -= self.video_started_at

        self.video_started_at = 0

    @classmethod
    def load(cls, folder, offset):
        info = json.loads(
            (folder / "session.json").read_text(encoding="utf-8")
        )
        session = cls(folder, offset)
        session.video_started_at = 0
        session.length = info["length"]
        session.video_format = info.get("video_format")

        for saved in info["recorders"]:
            recorder = AudioRecorder(folder, saved["name"])
            recorder.rate = saved["rate"]
            recorder.channels = saved["channels"]
            recorder.frame_size = saved["frame_size"]
            recorder.segment_frames = recorder.rate * SEGMENT_LENGTH
            recorder.origin = saved["origin"]

            if recorder.name == "system":
                session.system_audio = recorder
            else:
                session.mics.append(recorder)

        if session.system_audio is None:
            raise ValueError("No computer audio")

        return session


# Tried in this order. libx264 uses the processor and works everywhere.
ENCODERS = {
    "h264_nvenc": (
        "NVIDIA graphics",
        [
            "-preset", "p4", "-rc", "vbr", "-cq", "23", "-b:v", "0",
            "-bf", "0", "-delay", "0", "-forced-idr", "1",
            "-pix_fmt", "nv12",
        ],
    ),
    "h264_amf": (
        "AMD graphics",
        [
            "-quality", "speed", "-rc", "cqp",
            "-qp_i", "23", "-qp_p", "23", "-bf", "0",
            "-pix_fmt", "nv12",
        ],
    ),
    "h264_qsv": (
        "Intel graphics",
        [
            "-preset", "veryfast", "-global_quality", "23",
            "-bf", "0", "-async_depth", "1", "-forced_idr", "1",
            "-pix_fmt", "nv12",
        ],
    ),
    "libx264": (
        "Processor",
        [
            "-preset", "ultrafast", "-tune", "zerolatency",
            "-crf", "23", "-sc_threshold", "0",
            "-pix_fmt", "yuv420p",
        ],
    ),
}


class HotkeySignals(QObject):
    toggle_buffer = Signal()
    save_replay = Signal()


class RecentReplays(QWidget):
    """The newest saved replays, shown as clickable pictures."""

    COUNT = 4
    loaded = Signal(int, list)  # request number, replay details
    chosen = Signal(str)  # a replay to watch

    def __init__(self, saved_dir, thumbnail_dir):
        super().__init__()
        self.saved_dir = saved_dir
        self.thumbnail_dir = thumbnail_dir
        self.thumbnail_dir.mkdir(parents=True, exist_ok=True)
        self.request = 0

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        title = QLabel("RECENT REPLAYS")
        title.setStyleSheet("color: #9ca3af; font-weight: bold;")
        layout.addWidget(title)

        self.empty_text = QLabel("Replays you save will appear here.")
        self.empty_text.setStyleSheet("color: #9ca3af;")
        self.empty_text.setMinimumHeight(140)
        self.empty_text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.empty_text)

        row = QHBoxLayout()
        row.setSpacing(14)
        self.cards = []

        for _ in range(self.COUNT):
            card = QToolButton()
            card.setToolButtonStyle(
                Qt.ToolButtonStyle.ToolButtonTextUnderIcon
            )
            card.setIconSize(QSize(176, 99))
            card.setMinimumHeight(150)
            card.setSizePolicy(
                QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
            )
            card.setStyleSheet(
                "QToolButton { background-color: #1f2937; border: 1px "
                "solid #374151; border-radius: 8px; padding: 6px; }"
                "QToolButton:hover { border-color: #2563eb; }"
                "QToolButton:disabled { background: transparent; "
                "border: none; }"
            )
            card.clicked.connect(
                lambda checked=False, button=card: self.play(button)
            )
            card.hide()
            row.addWidget(card, 1)
            self.cards.append(card)

        layout.addLayout(row)
        self.loaded.connect(self.show_replays)
        self.refresh()

    def refresh(self):
        # Reading video files takes a moment, so do it in the background.
        self.request += 1
        threading.Thread(
            target=self.read_replays, args=(self.request,), daemon=True
        ).start()

    def read_replays(self, request):
        replays = []

        try:
            files = sorted(
                self.saved_dir.glob("*.mp4"),
                key=lambda path: path.stat().st_mtime,
                reverse=True,
            )[: self.COUNT]

            names = {path.stem for path in self.saved_dir.glob("*.mp4")}

            for picture in self.thumbnail_dir.glob("*.jpg"):
                if picture.stem.rsplit("_", 1)[0] not in names:
                    picture.unlink()

            for path in files:
                replays.append(self.describe(path))

        except OSError:
            pass

        try:
            self.loaded.emit(request, replays)
        except RuntimeError:
            pass  # the app was closed

    def describe(self, path):
        modified = path.stat().st_mtime
        picture = self.thumbnail_dir / f"{path.stem}_{int(modified)}.jpg"
        command = [FFMPEG, "-y", "-i", str(path)]

        if not picture.exists():
            command += [
                "-frames:v", "1",
                "-vf", "scale=352:-2",
                str(picture),
            ]

        details = subprocess.run(
            command,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=30,
            creationflags=NO_CONSOLE,
        ).stderr

        length = ""
        match = re.search(r"Duration: (\d+):(\d+):(\d+)", details)

        if match:
            hours, minutes, seconds = map(int, match.groups())
            length = format_clock(hours * 3600 + minutes * 60 + seconds)

        when = datetime.fromtimestamp(modified).strftime("%b %d, %I:%M %p")
        return str(path), str(picture), f"{when}\n{length}"

    def show_replays(self, request, replays):
        if request != self.request:
            return

        self.empty_text.setVisible(not replays)

        for i, card in enumerate(self.cards):
            if i < len(replays):
                path, picture, text = replays[i]
                card.setProperty("path", path)
                card.setIcon(QIcon(picture))
                card.setText(text)
                card.show()

            elif replays:
                # Keep empty places so the cards don't stretch.
                card.setProperty("path", "")
                card.setIcon(QIcon())
                card.setText("")
                card.show()

            else:
                card.hide()

            card.setEnabled(i < len(replays))

    def play(self, card):
        path = card.property("path")

        if not path:
            return

        if Path(path).exists():
            self.chosen.emit(path)
        else:
            self.refresh()


def save_copy(parent, source):
    """Let the person choose where to put a copy of a replay."""
    source = Path(source)
    folder = QStandardPaths.writableLocation(
        QStandardPaths.StandardLocation.DownloadLocation
    ) or str(Path.home())
    target, _ = QFileDialog.getSaveFileName(
        parent,
        "Save to Files",
        str(Path(folder) / source.name),
        "MP4 video (*.mp4)",
    )

    if not target:
        return

    target = Path(target)

    if target.suffix.lower() != ".mp4":
        target = target.with_name(target.name + ".mp4")

    try:
        shutil.copy2(source, target)

    except shutil.SameFileError:
        pass

    except OSError as e:
        QMessageBox.critical(parent, "Could Not Save", str(e))
        return

    QMessageBox.information(parent, "Saved", f"Saved a copy to:\n{target}")


class PlayerPage(QWidget):
    """Watch a saved replay inside the app."""

    closed = Signal()

    def __init__(self):
        super().__init__()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(30, 20, 30, 20)

        self.title = QLabel()
        self.title.setStyleSheet("font-size: 18px; font-weight: bold;")
        layout.addWidget(self.title)

        self.video = QVideoWidget()
        layout.addWidget(self.video, 1)

        self.time_text = QLabel()
        self.time_text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.time_text)

        self.timeline = QSlider(Qt.Orientation.Horizontal)
        layout.addWidget(self.timeline)

        buttons = QHBoxLayout()
        back = QPushButton("Back")
        earlier = QPushButton("-10 sec")
        self.play_button = QPushButton("Play")
        later = QPushButton("+10 sec")

        files_button = QPushButton("Save to Files")
        self.path = None

        for button in (back, earlier, self.play_button, later, files_button):
            buttons.addWidget(button)

        files_button.clicked.connect(lambda: save_copy(self, self.path))

        layout.addLayout(buttons)

        self.player = QMediaPlayer(self)
        self.audio_output = QAudioOutput(self)
        self.player.setAudioOutput(self.audio_output)
        self.player.setVideoOutput(self.video)

        back.clicked.connect(self.closed.emit)
        earlier.clicked.connect(lambda: self.jump(-10))
        later.clicked.connect(lambda: self.jump(10))
        self.play_button.clicked.connect(self.toggle_play)
        self.timeline.sliderMoved.connect(self.player.setPosition)
        self.timeline.actionTriggered.connect(
            lambda action: self.player.setPosition(
                self.timeline.sliderPosition()
            )
        )
        self.player.durationChanged.connect(
            lambda length: self.timeline.setRange(0, length)
        )
        self.player.positionChanged.connect(self.position_changed)
        self.player.playbackStateChanged.connect(
            lambda state: self.play_button.setText(
                "Pause"
                if state == QMediaPlayer.PlaybackState.PlayingState
                else "Play"
            )
        )
        self.player.errorOccurred.connect(
            lambda error, text: self.time_text.setText(
                "Could not play this video: " + text
            )
        )

        space = QShortcut(QKeySequence("Space"), self, self.toggle_play)
        space.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)

    def open(self, path):
        self.path = path
        self.title.setText(Path(path).name)
        self.time_text.setText("")
        self.player.setSource(QUrl.fromLocalFile(str(path)))
        self.player.play()
        self.play_button.setFocus()

    def close_player(self):
        self.player.stop()
        self.player.setSource(QUrl())  # lets the file be deleted

    def toggle_play(self):
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        else:
            self.player.play()

    def jump(self, seconds):
        target = self.player.position() + seconds * 1000
        self.player.setPosition(
            max(0, min(target, self.player.duration()))
        )

    def position_changed(self, position):
        if not self.timeline.isSliderDown():
            self.timeline.setValue(position)

        self.time_text.setText(
            f"{format_clock(position / 1000)} / "
            f"{format_clock(self.player.duration() / 1000)}"
        )


class SettingsPage(QWidget):
    # buffer seconds, replay seconds, fps, resolution, keep buffer
    saved = Signal(int, int, int, int, bool)
    closed = Signal()

    def __init__(self):
        super().__init__()

        outer = QVBoxLayout(self)
        panel = QWidget()
        panel.setFixedWidth(640)
        outer.addWidget(panel, 0, Qt.AlignmentFlag.AlignCenter)

        layout = QVBoxLayout(panel)
        layout.setSpacing(16)

        title = QLabel("Settings")
        title.setObjectName("title")
        layout.addWidget(title)

        # Buffer: 10 minutes to 2 hours, in 5 minute steps
        self.buffer_text = QLabel()
        self.buffer_length = self.make_slider(2, 24)
        layout.addWidget(self.buffer_text)
        layout.addWidget(self.buffer_length)

        # Replay: 30 second steps, never longer than the buffer
        self.replay_text = QLabel()
        self.replay_length = self.make_slider(1, 20)
        layout.addWidget(self.replay_text)
        layout.addWidget(self.replay_length)

        self.buffer_length.valueChanged.connect(self.buffer_changed)
        self.replay_length.valueChanged.connect(self.update_text)

        form = QFormLayout()
        self.fps = QComboBox()

        for fps in (30, 60):
            self.fps.addItem(f"{fps} FPS", fps)

        # 0 means record at the screen's own size
        self.resolution = QComboBox()
        self.resolution.addItem("Same as my screen", 0)

        for height in (1440, 1080, 720, 480):
            self.resolution.addItem(f"{height}p", height)

        form.addRow("Frame rate:", self.fps)
        form.addRow("Resolution:", self.resolution)
        layout.addLayout(form)

        self.keep_buffer = QCheckBox("Keep the buffer when I close the app")
        layout.addWidget(self.keep_buffer)

        note = QLabel(
            "Footage older than the buffer length is deleted "
            "automatically, so shortening it deletes footage as soon "
            "as you save. Long buffers can use many gigabytes, and a "
            "kept buffer stays on your drive after closing. Frame rate "
            "and resolution change the next time you start the buffer. "
            "A resolution larger than your screen records at screen size."
        )
        note.setWordWrap(True)
        note.setStyleSheet("color: #9ca3af;")
        layout.addWidget(note)

        buttons = QHBoxLayout()
        save = QPushButton("Save")
        cancel = QPushButton("Cancel")
        save.clicked.connect(self.save)
        cancel.clicked.connect(self.closed.emit)
        buttons.addWidget(save)
        buttons.addWidget(cancel)
        layout.addLayout(buttons)

        about = QPushButton("About and licenses")
        about.clicked.connect(self.show_about)
        layout.addWidget(about)

    def show_about(self):
        QMessageBox.information(
            self,
            "About Screenback",
            "Screenback is free software under the GNU General Public "
            "License version 3, and comes with no warranty.\n\n"
            "It uses FFmpeg (GPL v3), Qt and PySide6 (LGPL v3), "
            "PyAudioWPatch, keyboard, winotify and imageio-ffmpeg.\n\n"
            "The license texts are in the legal folder installed with "
            "the app:\n"
            + str(Path(__file__).resolve().parent / "legal"),
        )

    def make_slider(self, lowest, highest):
        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setRange(lowest, highest)
        slider.setPageStep(2)
        return slider

    def load(
        self, buffer_seconds, replay_seconds, fps, resolution, keep_buffer
    ):
        self.keep_buffer.setChecked(keep_buffer)
        self.buffer_length.setValue(buffer_seconds // 300)
        self.buffer_changed()
        self.replay_length.setValue(replay_seconds // 30)
        self.fps.setCurrentIndex(max(0, self.fps.findData(fps)))
        self.resolution.setCurrentIndex(
            max(0, self.resolution.findData(resolution))
        )
        self.update_text()

    def buffer_changed(self):
        self.replay_length.setMaximum(self.buffer_length.value() * 10)
        self.update_text()

    def update_text(self):
        self.buffer_text.setText(
            "Buffer length (how far back you can watch): "
            + format_length(self.buffer_length.value() * 300)
        )
        self.replay_text.setText(
            "Replay length (what Save Replay keeps): "
            + format_length(self.replay_length.value() * 30)
        )

    def save(self):
        self.saved.emit(
            self.buffer_length.value() * 300,
            self.replay_length.value() * 30,
            self.fps.currentData(),
            self.resolution.currentData(),
            self.keep_buffer.isChecked(),
        )


class ViewerPage(QWidget):
    """Watch the footage that is currently in the buffer."""

    closed = Signal()
    clip_ready = Signal(int, str, str)  # request number, file, error

    def __init__(self, app_window):
        super().__init__()

        self.app_window = app_window
        self.thread = None
        self.request = 0
        self.wanted = None  # position to load once the thread is free
        self.clip_start = 0  # seconds since recording began
        self.clip_end = 0
        self.mark_start = None
        self.mark_end = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(30, 20, 30, 20)

        self.video = QVideoWidget()
        layout.addWidget(self.video, 1)

        self.message = QLabel()
        self.message.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.message)

        self.timeline = QSlider(Qt.Orientation.Horizontal)
        layout.addWidget(self.timeline)

        buttons = QHBoxLayout()
        back = QPushButton("Back")
        self.earlier_button = QPushButton("-30 sec")
        self.play_button = QPushButton("Play")
        self.later_button = QPushButton("+30 sec")

        for button in (
            back, self.earlier_button, self.play_button, self.later_button
        ):
            buttons.addWidget(button)

        layout.addLayout(buttons)

        self.selection_text = QLabel()
        self.selection_text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.selection_text)

        selection = QHBoxLayout()
        start_button = QPushButton("Mark Start")
        end_button = QPushButton("Mark End")
        self.save_selection_button = QPushButton("Save Selection")

        for button in (
            start_button, end_button, self.save_selection_button
        ):
            selection.addWidget(button)

        layout.addLayout(selection)
        start_button.clicked.connect(lambda: self.mark("start"))
        end_button.clicked.connect(lambda: self.mark("end"))
        self.save_selection_button.clicked.connect(self.save_selection)

        self.player = QMediaPlayer(self)
        self.audio_output = QAudioOutput(self)
        self.player.setAudioOutput(self.audio_output)
        self.player.setVideoOutput(self.video)

        back.clicked.connect(self.closed.emit)
        self.play_button.clicked.connect(self.toggle_play)
        self.earlier_button.clicked.connect(lambda: self.jump(-30))
        self.later_button.clicked.connect(lambda: self.jump(30))
        self.timeline.sliderMoved.connect(self.show_time)
        self.timeline.sliderReleased.connect(
            lambda: self.load(self.timeline.value())
        )
        self.timeline.actionTriggered.connect(self.timeline_clicked)
        self.player.positionChanged.connect(self.position_changed)
        self.player.mediaStatusChanged.connect(self.status_changed)
        self.player.playbackStateChanged.connect(
            lambda state: self.play_button.setText(
                "Pause"
                if state == QMediaPlayer.PlaybackState.PlayingState
                else "Play"
            )
        )
        self.clip_ready.connect(self.on_clip_ready)

        self.range_timer = QTimer(self)
        self.range_timer.timeout.connect(self.update_range)
        self.range_timer.start(1000)

    def mark(self, which):
        if self.thread is None and not self.player.source().isEmpty():
            position = self.current_position()
        else:
            position = self.timeline.value()

        if which == "start":
            self.mark_start = position

            if self.mark_end is not None and self.mark_end <= position:
                self.mark_end = None
        else:
            self.mark_end = position

            if self.mark_start is not None and self.mark_start >= position:
                self.mark_start = None

        self.update_selection()

    def update_selection(self):
        first, last = self.app_window.footage_range()

        # A mark disappears once its footage has been deleted.
        if self.mark_start is not None and self.mark_start < first - 1:
            self.mark_start = None

        if self.mark_end is not None and self.mark_end < first - 1:
            self.mark_end = None

        def describe(mark):
            if mark is None:
                return "not set"

            return f"{format_clock(last - mark)} back"

        text = (
            f"Start: {describe(self.mark_start)}   •   "
            f"End: {describe(self.mark_end)}"
        )
        ready = (
            self.mark_start is not None
            and self.mark_end is not None
            and self.mark_end - self.mark_start >= 1
        )

        if ready:
            text += (
                "   •   Length: "
                + format_clock(self.mark_end - self.mark_start)
            )

        self.selection_text.setText(text)
        saving = self.app_window.save_thread is not None
        self.save_selection_button.setText(
            "Saving..." if saving else "Save Selection"
        )
        self.save_selection_button.setEnabled(ready and not saving)

    def save_selection(self):
        self.app_window.save_range(self.mark_start, self.mark_end)
        self.update_selection()

    def open(self):
        self.mark_start = self.mark_end = None
        first, last = self.app_window.footage_range()
        self.update_range()
        self.load(max(first, last - PREVIEW_SECONDS))

    def close_viewer(self):
        self.request += 1
        self.wanted = None
        self.player.stop()
        self.player.setSource(QUrl())

    def update_range(self):
        first, last = self.app_window.footage_range()
        self.timeline.blockSignals(True)
        value = self.timeline.value()
        self.timeline.setRange(int(first), max(int(first), int(last) - 1))
        if not self.timeline.isSliderDown():
            self.timeline.setValue(value)
        self.timeline.blockSignals(False)
        self.show_time(self.timeline.value())
        self.update_selection()

    def show_time(self, position):
        first, last = self.app_window.footage_range()

        if self.thread is not None:
            self.message.setText("Loading...")
            return

        if last <= first:
            self.message.setText("Nothing has been recorded yet.")
            return

        self.message.setText(
            f"{format_clock(last - position)} back   •   "
            f"{format_clock(last - first)} of footage"
        )

    def timeline_clicked(self, action):
        # A click or arrow key on the timeline (dragging is handled above)
        if not self.timeline.isSliderDown():
            self.load(self.timeline.sliderPosition())

    def current_position(self):
        return self.clip_start + self.player.position() / 1000

    def jump(self, seconds):
        self.load(int(self.current_position()) + seconds)

    def toggle_play(self):
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        else:
            self.player.play()

    def position_changed(self, milliseconds):
        if not self.timeline.isSliderDown() and self.thread is None:
            self.timeline.blockSignals(True)
            self.timeline.setValue(int(self.clip_start + milliseconds / 1000))
            self.timeline.blockSignals(False)
            self.show_time(self.timeline.value())

    def status_changed(self, status):
        # Carry on with the next minute of footage.
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            first, last = self.app_window.footage_range()
            if self.clip_end < last - 2:
                self.load(self.clip_end)

    def load(self, position):
        first, last = self.app_window.footage_range()

        if last - first < 2:
            self.message.setText("Nothing has been recorded yet.")
            return

        position = int(max(first, min(position, last - 2)))
        self.request += 1
        self.timeline.blockSignals(True)
        self.timeline.setValue(position)
        self.timeline.blockSignals(False)

        if self.thread is not None:
            self.wanted = position
            return

        self.player.stop()
        self.player.setSource(QUrl())
        self.message.setText("Loading...")

        self.clip_start = position
        duration = min(PREVIEW_SECONDS, last - position)
        self.clip_end = position + duration

        folder = self.app_window.buffer_dir / "preview"
        folder.mkdir(exist_ok=True)

        for old in folder.glob("*.mp4"):
            try:
                old.unlink()
            except OSError:
                pass

        self.thread = threading.Thread(
            target=self.build,
            args=(
                self.request,
                position,
                duration,
                folder / f"preview_{self.request}.mp4",
                self.app_window.clip_sources(),
            ),
        )
        self.thread.start()

    def build(self, request, position, duration, output, sources):
        try:
            self.app_window.build_clip(position, duration, output, sources)
            self.clip_ready.emit(request, str(output), "")

        except Exception as e:
            self.clip_ready.emit(request, "", str(e))

    def on_clip_ready(self, request, path, error):
        self.thread.join()
        self.thread = None

        if self.wanted is not None:
            position, self.wanted = self.wanted, None
            self.load(position)

        elif request != self.request:
            return

        elif error:
            self.message.setText("Could not load that part.")
            QMessageBox.warning(self, "Viewer Error", error)

        else:
            self.player.setSource(QUrl.fromLocalFile(path))
            self.player.play()
            self.show_time(self.clip_start)


class SavedReplaysDialog(QDialog):
    def __init__(self, saved_dir, parent=None):
        super().__init__(parent)

        self.saved_dir = Path(saved_dir)
        self.chosen_path = None  # the replay to watch after closing

        self.setWindowTitle("Saved Replays")
        self.setMinimumSize(540, 420)

        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        title = QLabel("Your Saved Replays")
        title.setStyleSheet(
            "font-size: 22px; font-weight: bold;"
        )
        layout.addWidget(title)

        description = QLabel(
            "Open or delete recordings you've saved."
        )
        description.setStyleSheet("color: #9ca3af;")
        layout.addWidget(description)

        self.replay_list = QListWidget()
        self.replay_list.setStyleSheet("""
            QListWidget {
                background-color: #1f2937;
                border: 1px solid #374151;
                border-radius: 8px;
                padding: 5px;
                font-size: 13px;
            }

            QListWidget::item {
                padding: 10px;
                border-radius: 5px;
            }

            QListWidget::item:selected {
                background-color: #2563eb;
            }
        """)

        self.replay_list.itemDoubleClicked.connect(
            lambda item: self.open_selected()
        )

        self.replay_list.currentItemChanged.connect(
            self.update_buttons
        )

        layout.addWidget(self.replay_list)

        button_layout = QHBoxLayout()

        self.open_button = QPushButton("Open Replay")
        self.delete_button = QPushButton("Delete")
        self.folder_button = QPushButton("Open Folder")

        self.open_button.clicked.connect(self.open_selected)
        self.delete_button.clicked.connect(self.delete_selected)
        self.folder_button.clicked.connect(self.open_folder)

        button_layout.addWidget(self.open_button)
        button_layout.addWidget(self.delete_button)
        button_layout.addWidget(self.folder_button)

        self.files_button = QPushButton("Save to Files")
        self.files_button.clicked.connect(self.save_selected_copy)
        button_layout.addWidget(self.files_button)

        layout.addLayout(button_layout)

        self.close_button = QPushButton("Close")
        self.close_button.clicked.connect(self.accept)
        layout.addWidget(self.close_button)

        self.refresh_replays()

    def refresh_replays(self):
        self.replay_list.clear()

        self.saved_dir.mkdir(parents=True, exist_ok=True)

        replay_files = sorted(
            self.saved_dir.glob("*.mp4"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )

        for replay in replay_files:
            try:
                size_mb = replay.stat().st_size / (1024 * 1024)

                modified = datetime.fromtimestamp(
                    replay.stat().st_mtime
                )

                display_text = (
                    f"{replay.name}\n"
                    f"{size_mb:.1f} MB   •   "
                    f"{modified.strftime('%b %d, %Y at %I:%M %p')}"
                )

                item = QListWidgetItem(display_text)
                item.setData(
                    Qt.ItemDataRole.UserRole,
                    str(replay),
                )

                self.replay_list.addItem(item)

            except OSError:
                continue

        if not replay_files:
            self.replay_list.addItem(
                "No saved replays yet. Save a replay to see it here."
            )

            self.replay_list.item(0).setFlags(
                Qt.ItemFlag.NoItemFlags
            )

        self.update_buttons()

    def update_buttons(self, *args):
        selected = self.replay_list.currentItem()

        has_selection = (
            selected is not None
            and selected.data(Qt.ItemDataRole.UserRole) is not None
        )

        self.open_button.setEnabled(has_selection)
        self.delete_button.setEnabled(has_selection)
        self.files_button.setEnabled(has_selection)

    def save_selected_copy(self):
        item = self.replay_list.currentItem()

        if item and item.data(Qt.ItemDataRole.UserRole):
            save_copy(self, item.data(Qt.ItemDataRole.UserRole))

    def open_selected(self):
        item = self.replay_list.currentItem()

        if item is None:
            return

        replay_path = item.data(
            Qt.ItemDataRole.UserRole
        )

        if not replay_path:
            return

        path = Path(replay_path)

        if not path.exists():
            QMessageBox.warning(
                self,
                "Replay Not Found",
                "This replay could not be found. "
                "It may have been moved or deleted.",
            )
            self.refresh_replays()
            return

        self.chosen_path = str(path)
        self.accept()

    def delete_selected(self):
        item = self.replay_list.currentItem()

        if item is None:
            return

        replay_path = item.data(
            Qt.ItemDataRole.UserRole
        )

        if not replay_path:
            return

        path = Path(replay_path)

        answer = QMessageBox.question(
            self,
            "Delete Replay?",
            f"Are you sure you want to delete:\n\n"
            f"{path.name}\n\n"
            "This cannot be undone.",
            QMessageBox.StandardButton.Yes
            | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )

        if answer != QMessageBox.StandardButton.Yes:
            return

        try:
            path.unlink()
            self.refresh_replays()

        except Exception as e:
            QMessageBox.critical(
                self,
                "Delete Error",
                str(e),
            )

    def open_folder(self):
        try:
            self.saved_dir.mkdir(
                parents=True,
                exist_ok=True,
            )

            os.startfile(str(self.saved_dir))

        except Exception as e:
            QMessageBox.critical(
                self,
                "Could Not Open Folder",
                str(e),
            )


class Screenback(QWidget):
    # Sent by the background thread: saved file path, error message
    save_finished = Signal(str, str)

    def __init__(self):
        super().__init__()

        self.setWindowTitle("Screenback")
        self.setMinimumSize(860, 560)

        # Application window icon
        icon_path = Path(__file__).resolve().parent / "Screenback_Icon.ico"
        self.setWindowIcon(QIcon(str(icon_path)))

        self.settings_store = QSettings("Screenback", "Screenback")

        self.buffer_seconds = int(
            self.settings_store.value("buffer_seconds", 3600)
        )

        if self.buffer_seconds not in range(600, 7201, 300):
            self.buffer_seconds = 3600

        self.replay_seconds = int(
            self.settings_store.value("replay_seconds", 120)
        )

        if self.replay_seconds not in range(30, self.buffer_seconds + 1, 30):
            self.replay_seconds = 120

        self.max_segments = self.buffer_seconds // SEGMENT_LENGTH

        self.fps = int(self.settings_store.value("fps", 30))

        if self.fps not in (30, 60):
            self.fps = 30

        self.resolution = int(self.settings_store.value("resolution", 0))

        if self.resolution not in (0, 1440, 1080, 720, 480):
            self.resolution = 0

        # These folders must be outside the app: a one-file .exe unpacks
        # into a temporary folder that is deleted when it closes.
        app_data = Path(os.environ.get("LOCALAPPDATA", Path.home()))
        self.buffer_dir = app_data / "Screenback" / "buffer"
        self.buffer_dir.mkdir(parents=True, exist_ok=True)

        videos = QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.MoviesLocation
        )
        self.saved_dir = Path(videos or Path.home()) / "Screenback"
        self.saved_dir.mkdir(parents=True, exist_ok=True)

        self.last_saved_time = self.settings_store.value(
            "last_saved_time", ""
        )

        self.process = None
        self.log_file = None
        self.recording_started_at = None
        self.encoder = None
        # ddagrab does not make the mouse pointer flicker. gdigrab is
        # the backup for PCs where ddagrab doesn't work.
        self.capture = "ddagrab"
        self.quick_stops = 0
        self.encoder_choices = {}  # (fps, resolution) -> encoder
        self.failed_encoders = set()
        self.save_thread = None
        self.sessions = []  # oldest first
        self.session = None  # the one being recorded
        self.keep_buffer = (
            str(self.settings_store.value("keep_buffer", "false")).lower()
            == "true"
        )
        self.save_finished.connect(self.on_save_finished)

        # The microphone recorder, while it is switched on
        self.mic = None

        self.mic_enabled = (
            str(self.settings_store.value("mic_enabled", "false")).lower()
            == "true"
        )

        self.setStyleSheet("""
            QWidget {
                background-color: #111827;
                color: white;
                font-family: Arial;
            }

            QLabel#title {
                font-size: 46px;
                font-weight: bold;
            }

            QLabel#status {
                font-size: 21px;
                font-weight: bold;
            }

            QLabel#recording_time {
                font-size: 48px;
                font-weight: bold;
            }

            QLabel#buffer_time {
                font-size: 34px;
                font-weight: bold;
                color: #4ade80;
            }

            QLabel#info {
                font-size: 16px;
                color: #9ca3af;
            }

            QCheckBox {
                spacing: 8px;
                font-size: 15px;
            }

            QCheckBox::indicator {
                width: 18px;
                height: 18px;
                background-color: white;
                border: 1px solid white;
                border-radius: 3px;
            }

            QCheckBox::indicator:checked {
                image: url("CHECKMARK");
            }

            QPushButton {
                background-color: #2563eb;
                color: white;
                border: none;
                border-radius: 8px;
                padding: 12px;
                font-size: 17px;
            }

            QPushButton:hover {
                background-color: #1d4ed8;
            }

            QPushButton:disabled {
                background-color: #374151;
                color: #9ca3af;
            }

            QProgressBar {
                background-color: #374151;
                border: none;
                border-radius: 5px;
                height: 12px;
                text-align: center;
            }

            QProgressBar::chunk {
                background-color: #16a34a;
                border-radius: 5px;
            }
        """.replace("CHECKMARK", checkmark_image(self.buffer_dir.parent)))

        # Left column: status. Right column: controls.
        layout = QHBoxLayout()
        layout.setSpacing(50)
        layout.setContentsMargins(40, 24, 40, 24)
        info = QVBoxLayout()
        info.setSpacing(7)
        controls = QVBoxLayout()
        controls.setSpacing(8)

        title = QLabel("SCREENBACK")
        title.setObjectName("title")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)

        subtitle = QLabel("Never miss a moment.")
        subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.status = QLabel("● BUFFER STOPPED")
        self.status.setObjectName("status")
        self.status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.status.setStyleSheet("color: #f87171;")

        self.recording_time = QLabel("00:00:00")
        self.recording_time.setObjectName("recording_time")
        self.recording_time.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.recording_caption = QLabel("Recording session time")
        self.recording_caption.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.recording_caption.setStyleSheet("color: #9ca3af;")

        self.buffer_caption = QLabel("FOOTAGE IN BUFFER")
        self.buffer_caption.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.buffer_caption.setStyleSheet(
            "color: #9ca3af; font-weight: bold;"
        )

        self.buffer_time = QLabel()
        self.buffer_time.setObjectName("buffer_time")
        self.buffer_time.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.buffer_progress = QProgressBar()
        self.buffer_progress.setRange(0, self.buffer_seconds)
        self.buffer_progress.setValue(0)
        self.buffer_progress.setTextVisible(False)

        self.replay_length_label = QLabel()
        self.replay_length_label.setObjectName("info")
        self.replay_length_label.setAlignment(
            Qt.AlignmentFlag.AlignCenter
        )
        self.update_replay_length_label()

        self.last_saved_label = QLabel()
        self.last_saved_label.setObjectName("info")
        self.last_saved_label.setAlignment(
            Qt.AlignmentFlag.AlignCenter
        )
        self.update_last_saved_label()

        self.start_button = QPushButton("Start Buffer")
        self.save_button = QPushButton("Save Replay")
        self.replays_button = QPushButton("Saved Replays")
        self.settings_button = QPushButton("Settings")
        self.view_button = QPushButton("View Buffer")

        self.start_button.clicked.connect(self.toggle_buffer)
        self.save_button.clicked.connect(self.save_replay)
        self.replays_button.clicked.connect(
            self.open_saved_replays
        )
        self.settings_button.clicked.connect(self.open_settings)
        self.view_button.clicked.connect(self.open_viewer)

        self.storage = QLabel("Buffer storage: 0.0 MB")
        self.storage.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.storage.setStyleSheet("color: #9ca3af;")

        info.addStretch()
        info.addWidget(title)
        info.addWidget(subtitle)
        info.addSpacing(8)
        info.addWidget(self.status)
        info.addWidget(self.recording_time)
        info.addWidget(self.recording_caption)
        info.addSpacing(8)
        info.addWidget(self.buffer_caption)
        info.addWidget(self.buffer_time)
        info.addWidget(self.buffer_progress)
        info.addWidget(self.replay_length_label)
        info.addWidget(self.last_saved_label)
        info.addWidget(self.storage)
        info.addStretch()

        self.mic_checkbox = QCheckBox("Record my microphone")
        self.mic_checkbox.setChecked(self.mic_enabled)
        self.mic_checkbox.toggled.connect(self.set_microphone)

        controls.addStretch()

        for button in (
            self.start_button,
            self.save_button,
            self.view_button,
            self.replays_button,
            self.settings_button,
        ):
            button.setMinimumHeight(48)
            button.setMaximumHeight(64)
            button.setSizePolicy(
                QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding
            )
            controls.addWidget(button)

        controls.addSpacing(6)
        controls.addWidget(
            self.mic_checkbox, 0, Qt.AlignmentFlag.AlignCenter
        )

        self.summary_label = QLabel()
        hotkey_label = QLabel(
            "Ctrl+Shift+F12: start / stop   •   Ctrl+Shift+F11: save replay"
        )

        for label in (self.summary_label, hotkey_label):
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            label.setWordWrap(True)
            label.setStyleSheet("color: #9ca3af; font-size: 13px;")
            controls.addWidget(label)

        self.update_summary()
        controls.addStretch()

        layout.addLayout(info, 1)
        layout.addLayout(controls, 1)

        # Home, settings and the buffer viewer are pages in one window.
        content = QWidget()
        content.setMaximumSize(1500, 900)
        self.recent = RecentReplays(
            self.saved_dir, self.buffer_dir.parent / "thumbnails"
        )
        stacked = QVBoxLayout(content)
        stacked.setContentsMargins(0, 0, 0, 16)
        stacked.addLayout(layout, 1)
        stacked.addWidget(self.recent)
        layout.setContentsMargins(40, 16, 40, 8)
        self.recent.layout().setContentsMargins(40, 0, 40, 0)

        # Fill the screen, up to a comfortable size, and stay centred.
        self.home_page = QWidget()
        across = QHBoxLayout(self.home_page)
        across.addStretch(1)
        down = QVBoxLayout()
        down.addStretch(1)
        down.addWidget(content, 100)
        down.addStretch(1)
        across.addLayout(down, 100)
        across.addStretch(1)

        self.settings_page = SettingsPage()
        self.settings_page.saved.connect(self.apply_settings)
        self.settings_page.closed.connect(self.show_home)

        self.viewer_page = ViewerPage(self)
        self.viewer_page.closed.connect(self.show_home)

        self.player_page = PlayerPage()
        self.player_page.closed.connect(self.show_home)
        self.recent.chosen.connect(self.play_replay)

        self.pages = QStackedWidget()
        for page in (
            self.home_page,
            self.settings_page,
            self.viewer_page,
            self.player_page,
        ):
            self.pages.addWidget(page)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self.pages)

        # F11 switches full screen on and off; Esc leaves it.
        QShortcut(QKeySequence("F11"), self, self.toggle_full_screen)
        QShortcut(QKeySequence("Escape"), self, self.leave_full_screen)

        self.check_timer = QTimer(self)
        self.check_timer.timeout.connect(self.check_buffer)
        self.check_timer.start(1000)

        self.cleanup_timer = QTimer(self)
        self.cleanup_timer.timeout.connect(self.cleanup_buffer)
        self.cleanup_timer.start(10000)

        self.load_buffer()

    # ---------------- WINDOW SIZE ----------------

    def resizeEvent(self, event):
        super().resizeEvent(event)

        if hasattr(self, "recent"):
            self.recent.setVisible(self.height() >= 650)

    def toggle_full_screen(self):
        if self.isFullScreen():
            self.showMaximized()
        else:
            self.showFullScreen()

    def leave_full_screen(self):
        if self.isFullScreen():
            self.showMaximized()

    # ---------------- STATUS INFORMATION ----------------

    def update_replay_length_label(self):
        self.replay_length_label.setText(
            f"Replay length: {format_length(self.replay_seconds)}"
        )

    def update_summary(self):
        size = f"{self.resolution}p" if self.resolution else "Screen size"
        self.summary_label.setText(
            f"{self.fps} FPS   •   {size}   •   "
            f"Buffer: {format_length(self.buffer_seconds)}   •   "
            f"Mic {'on' if self.mic_enabled else 'off'}"
            + (
                f"\nRecording with: {ENCODERS[self.encoder][0]}"
                if self.encoder
                else ""
            )
        )

    def update_last_saved_label(self):
        if self.last_saved_time:
            self.last_saved_label.setText(
                f"Last replay saved: {self.last_saved_time}"
            )
        else:
            self.last_saved_label.setText(
                "Last replay saved: Never"
            )

    # ---------------- PAGES AND SETTINGS ----------------

    def play_replay(self, path):
        self.pages.setCurrentWidget(self.player_page)
        self.player_page.open(path)

    def show_home(self):
        self.player_page.close_player()
        self.viewer_page.close_viewer()
        self.pages.setCurrentWidget(self.home_page)

    def open_settings(self):
        self.settings_page.load(
            self.buffer_seconds,
            self.replay_seconds,
            self.fps,
            self.resolution,
            self.keep_buffer,
        )
        self.pages.setCurrentWidget(self.settings_page)

    def open_viewer(self):
        self.pages.setCurrentWidget(self.viewer_page)
        self.viewer_page.open()

    def apply_settings(
        self, buffer_seconds, replay_seconds, fps, resolution, keep_buffer
    ):
        self.keep_buffer = keep_buffer
        self.settings_store.setValue(
            "keep_buffer", "true" if keep_buffer else "false"
        )
        self.buffer_seconds = buffer_seconds
        self.replay_seconds = replay_seconds
        self.fps = fps
        self.resolution = resolution
        self.max_segments = buffer_seconds // SEGMENT_LENGTH

        self.settings_store.setValue("buffer_seconds", buffer_seconds)
        self.settings_store.setValue("replay_seconds", replay_seconds)
        self.settings_store.setValue("fps", fps)
        self.settings_store.setValue("resolution", resolution)

        self.buffer_progress.setRange(0, buffer_seconds)
        self.update_replay_length_label()
        self.update_summary()
        self.cleanup_buffer()
        self.show_home()

    def open_saved_replays(self):
        dialog = SavedReplaysDialog(
            self.saved_dir,
            self,
        )

        dialog.exec()
        self.recent.refresh()  # something may have been deleted

        if dialog.chosen_path:
            self.play_replay(dialog.chosen_path)

    def toggle_buffer(self):
        if self.process is None:
            # Starting clears the old clips, which a save still needs.
            if self.save_thread is not None or self.viewer_page.thread:
                return

            self.start_buffer()
        else:
            self.stop_buffer()

    # ---------------- AUDIO ----------------

    def set_microphone(self, enabled):
        self.mic_enabled = enabled
        self.settings_store.setValue(
            "mic_enabled", "true" if enabled else "false"
        )

        self.update_summary()

        if not enabled:
            self.stop_microphone()
        elif self.process is not None:
            self.start_microphone()

    def start_microphone(self):
        # A new name each time, so earlier recordings are not overwritten.
        recorder = AudioRecorder(
            self.session.folder,
            f"mic{len(self.session.mics)}",
            microphone=True,
        )

        try:
            recorder.start()

        except Exception as e:
            self.mic_checkbox.setChecked(False)
            QMessageBox.warning(
                self,
                "Microphone Error",
                "Could not record the microphone. Check that one is "
                "plugged in and Windows allows apps to use it.\n\n"
                + str(e),
            )
            return

        self.mic = recorder
        self.session.mics.append(recorder)

    def stop_microphone(self):
        if self.mic is not None:
            self.mic.stop()
            self.mic = None

    def stop_audio_capture(self):
        self.stop_microphone()

        if self.session is not None and self.session.system_audio:
            self.session.system_audio.stop()

    def finish_session(self):
        """Close off the current recording and keep its footage."""
        self.stop_audio_capture()
        session, self.session = self.session, None

        if session is None:
            return

        if session.video_started_at is not None:
            session.finish(time.monotonic())

        if session.length < 1 and session in self.sessions:
            self.sessions.remove(session)
            shutil.rmtree(session.folder, ignore_errors=True)

    # ---------------- VIDEO BUFFER ----------------

    def watch_video_clock(self, process):
        """Work out when the first video frame was captured."""
        for line in process.stdout:
            if not line.startswith(b"out_time_us="):
                continue

            try:
                recorded = int(line.split(b"=")[1]) / 1_000_000
            except ValueError:
                continue

            if recorded <= 0 or process is not self.process:
                continue

            estimate = time.monotonic() - recorded

            session = self.session

            if session and (
                session.video_started_at is None
                or estimate < session.video_started_at
            ):
                session.video_started_at = estimate

    def clear_buffer_files(self):
        """Delete all footage in the buffer."""
        self.sessions = []

        for folder in self.buffer_dir.iterdir():
            if folder.is_dir():
                shutil.rmtree(folder, ignore_errors=True)
            elif folder.name != "ffmpeg.log":
                try:
                    folder.unlink()
                except OSError:
                    pass

    def load_buffer(self):
        """Bring back footage kept from the last time the app was open."""
        if not self.keep_buffer:
            self.clear_buffer_files()
        else:
            offset = 0

            for folder in sorted(self.buffer_dir.iterdir()):
                if not folder.is_dir():
                    continue

                try:
                    session = Session.load(folder, offset)
                except (OSError, ValueError, KeyError, TypeError):
                    shutil.rmtree(folder, ignore_errors=True)
                    continue

                self.sessions.append(session)
                offset += session.length

        self.cleanup_buffer()

    def screen_filter(self):
        # Shrink to the chosen height (never enlarge). H.264 needs
        # an even width and height.
        if self.resolution:
            return f"scale=-2:trunc(min(ih\\,{self.resolution})/2)*2"

        return "scale=trunc(iw/2)*2:trunc(ih/2)*2"

    def capture_input(self):
        if self.capture == "ddagrab":
            return [
                "-f", "lavfi",
                "-i",
                f"ddagrab=framerate={self.fps},hwdownload,format=bgra",
            ]

        return [
            "-f", "gdigrab",
            "-framerate", str(self.fps),
            "-i", "desktop",
        ]

    def encoder_works(self, name, options):
        """Record a few real frames to see if this combination works."""
        try:
            result = subprocess.run(
                [
                    FFMPEG, "-y",
                    *self.capture_input(),
                    "-frames:v", "10",
                    "-vf", self.screen_filter(),
                    "-c:v", name,
                    *options,
                    "-f", "null", "-",
                ],
                capture_output=True,
                timeout=10,
                creationflags=NO_CONSOLE,
            )

        except (OSError, subprocess.TimeoutExpired):
            return False

        return result.returncode == 0

    def choose_encoder(self):
        """Find a graphics card encoder that really works on this PC."""
        key = (self.fps, self.resolution, self.capture)

        if key in self.encoder_choices:
            return self.encoder_choices[key]

        self.status.setText("● CHECKING GRAPHICS CARD...")
        self.status.repaint()

        # If the newer capture method fails here, use the old one.
        if self.capture == "ddagrab" and not self.encoder_works(
            "libx264", ENCODERS["libx264"][1]
        ):
            self.capture = "gdigrab"
            key = (self.fps, self.resolution, self.capture)

        choice = "libx264"

        for name, (_, options) in ENCODERS.items():
            if name == "libx264" or name in self.failed_encoders:
                continue

            if self.encoder_works(name, options):
                choice = name
                break

        self.encoder_choices[key] = choice
        return choice

    def start_buffer(self, keep_existing=False):

        if self.process is not None:
            self.stop_buffer()
            return

        if not (self.keep_buffer or keep_existing):
            self.clear_buffer_files()

        self.encoder = self.choose_encoder()

        folder = self.buffer_dir / datetime.now().strftime(
            "session_%Y%m%d_%H%M%S_%f"
        )
        folder.mkdir()
        session = Session(folder, self.footage_range()[1])
        session.video_format = [
            self.fps, self.resolution, self.encoder, self.capture
        ]

        command = [
            FFMPEG,
            "-y",
            "-nostats",
            "-stats_period", "0.1",
            "-progress", "pipe:1",
            *self.capture_input(),
            "-an",
            "-vf", self.screen_filter(),
            "-c:v", self.encoder,
            *ENCODERS[self.encoder][1],

            # A keyframe every second, so clips can be cut precisely
            "-g", str(self.fps),
            "-force_key_frames", "expr:gte(t,n_forced*1)",

            "-f", "segment",
            "-segment_time", str(SEGMENT_LENGTH),
            "-segment_time_delta", "0.02",
            # Unlike MP4, a .ts file can be read while it is
            # still being written.
            "-segment_format", "mpegts",
            "-segment_format_options", "flush_packets=1",

            str(
                folder / "segment_%06d.ts"
            ),
        ]

        try:
            try:
                recorder = AudioRecorder(folder, "system")
                recorder.start()
                session.system_audio = recorder
                self.session = session
                self.sessions.append(session)

            except Exception as audio_exception:
                raise RuntimeError(
                    "Could not start system-audio capture. "
                    "Check that Windows has an active output "
                    "device and PyAudioWPatch is installed.\n\n"
                    + str(audio_exception)
                )

            self.log_file = open(
                self.buffer_dir / "ffmpeg.log",
                "w"
            )

            # Launch FFmpeg without creating or attaching a console window.
            startupinfo = None

            if os.name == "nt":
                startupinfo = subprocess.STARTUPINFO()
                startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                startupinfo.wShowWindow = subprocess.SW_HIDE

            self.process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=self.log_file,
                creationflags=NO_CONSOLE,
                startupinfo=startupinfo,
            )

            threading.Thread(
                target=self.watch_video_clock,
                args=(self.process,),
                daemon=True,
            ).start()

            self.recording_started_at = time.monotonic()

            self.status.setText(
                "● BUFFER RECORDING"
                + (" (NEW CAPTURE)" if self.capture == "ddagrab"
                   else " (OLD CAPTURE)")
            )
            self.update_summary()

            self.status.setStyleSheet(
                "color: #4ade80;"
            )

            self.start_button.setText("Stop Buffer")

            if self.mic_enabled:
                self.start_microphone()

        except Exception as e:

            self.finish_session()

            if session in self.sessions:
                self.sessions.remove(session)
                self.session = None

            shutil.rmtree(folder, ignore_errors=True)

            self.process = None
            self.recording_started_at = None

            if self.log_file:
                self.log_file.close()
                self.log_file = None

            QMessageBox.critical(
                self,
                "Recording Error",
                str(e)
            )

        self.update_buffer_availability()

    def stop_buffer(self):

        if self.process is None:
            return

        process = self.process

        try:

            if (
                process.poll() is None
                and process.stdin
            ):

                process.stdin.write(b"q\n")
                process.stdin.flush()
                process.wait(timeout=10)

        except Exception:

            process.terminate()

            try:
                process.wait(timeout=5)

            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

        if process.stdin:
            try:
                process.stdin.close()
            except OSError:
                pass

        self.finish_session()

        self.process = None
        self.recording_started_at = None

        if self.log_file:
            self.log_file.close()
            self.log_file = None

        self.status.setText("● BUFFER STOPPED")
        self.status.setStyleSheet("color: #f87171;")

        self.start_button.setText("Start Buffer")
        self.start_button.setEnabled(self.save_thread is None)

        self.update_recording_time()
        self.update_storage()
        self.update_buffer_availability()

    # ---------------- DISPLAY UPDATES ----------------

    def update_recording_time(self):

        if self.recording_started_at is None:
            self.recording_time.setText("00:00:00")
            return

        elapsed = int(
            time.monotonic() - self.recording_started_at
        )

        hours = elapsed // 3600
        minutes = (elapsed % 3600) // 60
        seconds = elapsed % 60

        self.recording_time.setText(
            f"{hours:02d}:{minutes:02d}:{seconds:02d}"
        )

    def update_buffer_availability(self):

        first, last = self.footage_range()
        available = int(last - first)

        self.buffer_time.setText(
            f"{format_clock(available)} / "
            f"{format_clock(self.buffer_seconds)}"
        )
        self.buffer_progress.setValue(available)

    def footage_range(self):
        """Oldest and newest footage, as positions on the buffer timeline."""
        if not self.sessions:
            return 0, 0

        newest = self.sessions[-1]
        last = newest.offset + newest.seconds(newest is self.session)
        first = max(self.sessions[0].offset, last - self.buffer_seconds)
        return first, last

    def check_buffer(self):

        if self.mic is not None and self.mic.error:
            mic_error = self.mic.error
            self.mic_checkbox.setChecked(False)

            QMessageBox.warning(
                self,
                "Microphone Error",
                "Microphone recording stopped.\n\n" + mic_error,
            )

        if (
            self.process is not None
            and self.session.system_audio.error
        ):

            audio_error = self.session.system_audio.error

            self.stop_buffer()

            QMessageBox.critical(
                self,
                "System Audio Error",
                "System-audio capture stopped.\n\n"
                + audio_error,
            )

        if (
            self.process is not None
            and self.process.poll() is not None
        ):

            ran_for = time.monotonic() - self.recording_started_at
            self.finish_session()

            self.process = None
            self.recording_started_at = None

            if self.log_file:
                self.log_file.close()
                self.log_file = None

            # A graphics encoder that gives up right away is swapped
            # for the next choice.
            if ran_for < 15 and self.encoder != "libx264":
                self.failed_encoders.add(self.encoder)
                self.encoder_choices.clear()
                self.start_buffer(keep_existing=True)
                return

            if self.capture == "ddagrab":
                # It stops when the screen changes (resolution, a
                # Windows permission prompt, some full-screen games).
                # Start again; if it fails at once, use the old method.
                self.quick_stops = self.quick_stops + 1 if ran_for < 15 else 0

                if self.quick_stops >= 3:
                    self.capture = "gdigrab"

                self.start_buffer(keep_existing=True)
                return

            self.status.setText(
                "● BUFFER STOPPED - CHECK LOG"
            )

            self.status.setStyleSheet(
                "color: #f87171;"
            )

            self.start_button.setText("Start Buffer")
            self.start_button.setEnabled(self.save_thread is None)

        self.update_recording_time()
        self.update_storage()
        self.update_buffer_availability()

    # ---------------- BUFFER CLEANUP ----------------

    def cleanup_buffer(self):

        # Don't delete clips while they are being saved or loaded.
        if self.save_thread is not None or self.viewer_page.thread:
            return

        first = self.footage_range()[0]

        for session in list(self.sessions):
            live = session is self.session
            cutoff = first - session.offset

            if not live and session.length <= cutoff:
                shutil.rmtree(session.folder, ignore_errors=True)
                self.sessions.remove(session)
                continue

            if session.video_started_at is None:
                continue

            for clip in session.folder.glob("segment_*.ts"):
                if (segment_number(clip) + 1) * SEGMENT_LENGTH < cutoff:
                    try:
                        clip.unlink()
                    except OSError:
                        pass

            for recorder in [session.system_audio, *session.mics]:
                recorder.delete_older_than(
                    session.video_started_at + cutoff - 3 * SEGMENT_LENGTH
                )

            # Saved as we go, so a crash loses very little.
            if live and self.keep_buffer:
                session.write_info(live=True)

        self.update_storage()
        self.update_buffer_availability()

    def update_storage(self):

        total = sum(
            clip.stat().st_size
            for pattern in (
                "session_*/segment_*.ts",
                "session_*/*.pcm"
            )
            for clip in self.buffer_dir.glob(pattern)
            if clip.exists()
        )

        size_mb = total / (1024 * 1024)

        size = (
            f"{size_mb / 1024:.2f} GB"
            if size_mb >= 1024
            else f"{size_mb:.1f} MB"
        )
        self.storage.setText(f"Buffer storage: {size}")

    # ---------------- SAVE REPLAY ----------------

    def save_replay(self):

        # One save at a time
        if self.save_thread is not None:
            return

        first, last = self.footage_range()

        if last - first < 1:

            QMessageBox.information(
                self,
                "No Replay Yet",
                "Start the buffer and wait a few seconds first."
            )

            return

        self.save_range(max(first, last - self.replay_seconds), last)

    def save_range(self, start, end):
        """Save part of the buffer, in the background."""

        # One save at a time
        if self.save_thread is not None:
            return

        first, last = self.footage_range()
        start = max(start, first)
        end = min(end, last)

        if end - start < 1:
            QMessageBox.information(
                self,
                "Nothing to Save",
                "That footage is no longer in the buffer.",
            )
            return

        output = self.saved_dir / (
            "Screenback_"
            + datetime.now().strftime("%Y%m%d_%H%M%S")
            + ".mp4"
        )

        # Don't overwrite a replay saved in the same second.
        number = 2
        stem = output.stem

        while output.exists():
            output = self.saved_dir / f"{stem}_{number}.mp4"
            number += 1

        self.save_thread = threading.Thread(
            target=self.build_replay,
            args=(start, end - start, output, self.clip_sources()),
        )

        self.save_button.setText("Saving...")
        self.save_button.setEnabled(False)

        if self.process is None:
            self.start_button.setEnabled(False)

        self.save_thread.start()

    def build_replay(self, start, duration, output, sources):
        """Runs in the background. It must not touch the window."""
        try:
            self.build_clip(start, duration, output, sources)
            self.save_finished.emit(str(output), "")

        except Exception as e:
            self.save_finished.emit("", str(e))

    def clip_sources(self):
        """A snapshot of the recordings, for the background thread."""
        return [
            (
                session.folder,
                session.offset,
                session.seconds(session is self.session),
                session.video_started_at,
                session.recorders(),
                session.video_format,
            )
            for session in self.sessions
            if session.video_started_at is not None
        ]

    def run_ffmpeg(self, arguments):
        result = subprocess.run(
            [FFMPEG, "-y", *arguments],
            capture_output=True,
            text=True,
            timeout=1800,
            creationflags=NO_CONSOLE,
        )

        if result.returncode != 0:
            raise RuntimeError(
                "Could not create the video:\n" + result.stderr[-1500:]
            )

    def build_clip(self, start, duration, output, sources):
        """Make an MP4 of one stretch of the buffer timeline."""
        pieces = []

        formats = []

        for folder, offset, length, started_at, recorders, shape in sources:
            begin = max(0, start - offset)
            end = min(length, start + duration - offset)

            if end - begin >= 0.5:
                pieces.append(
                    (folder, begin, end - begin, started_at, recorders)
                )
                formats.append(shape)

        if not pieces:
            raise RuntimeError("That footage is no longer in the buffer.")

        if len(pieces) == 1:
            self.build_part(*pieces[0], output)
            return

        # The selection covers more than one recording: join them.
        temp_dir = Path(tempfile.mkdtemp(dir=self.buffer_dir))

        try:
            lines = []

            for i, piece in enumerate(pieces):
                self.build_part(*piece, temp_dir / f"part_{i}.mp4")
                lines.append(f"file 'part_{i}.mp4'\n")

            # Parts recorded with different settings must be re-encoded
            # to match the newest one. Otherwise they are just copied.
            if any(shape != formats[-1] for shape in formats):
                self.join_and_convert(temp_dir, len(pieces), output)
                return

            list_file = temp_dir / "list.txt"
            list_file.write_text("".join(lines), encoding="utf-8")
            self.run_ffmpeg([
                "-f", "concat",
                "-safe", "0",
                "-i", str(list_file),
                "-c", "copy",
                str(output),
            ])

        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def join_and_convert(self, temp_dir, count, output):
        parts = [temp_dir / f"part_{i}.mp4" for i in range(count)]
        details = subprocess.run(
            [FFMPEG, "-i", str(parts[-1])],
            capture_output=True,
            text=True,
            creationflags=NO_CONSOLE,
        ).stderr
        width, height = re.search(
            r"Video:.*?, (\d{2,})x(\d{2,})", details
        ).groups()
        fps = re.search(r"([\d.]+) fps", details).group(1)

        inputs = []
        filters = []

        for i, part in enumerate(parts):
            inputs += ["-i", str(part)]
            filters.append(
                f"[{i}:v]scale={width}:{height}:"
                "force_original_aspect_ratio=decrease,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,"
                f"setsar=1,fps={fps}[v{i}]"
            )

        filters.append(
            "".join(f"[v{i}][{i}:a]" for i in range(count))
            + f"concat=n={count}:v=1:a=1[v][a]"
        )
        self.run_ffmpeg([
            *inputs,
            "-filter_complex", ";".join(filters),
            "-map", "[v]",
            "-map", "[a]",
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "23",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-b:a", "192k",
            str(output),
        ])

    def build_part(
        self, folder, start, duration, video_started_at, recorders, output
    ):
        """start is in seconds since that recording began."""
        first_number = int(start // SEGMENT_LENGTH)
        last_number = int((start + duration) // SEGMENT_LENGTH)

        videos = [
            clip
            for clip in sorted(folder.glob("segment_*.ts"), key=segment_number)
            if first_number <= segment_number(clip) <= last_number
        ]

        if not videos:
            raise RuntimeError("That footage is no longer in the buffer.")

        skip = max(0, start - segment_number(videos[0]) * SEGMENT_LENGTH)
        start_moment = video_started_at + start - AUDIO_DELAY

        temp_dir = Path(tempfile.mkdtemp(dir=self.buffer_dir))

        try:
            joined_video = temp_dir / "video.ts"

            # .ts files can simply be joined end to end.
            with open(joined_video, "wb") as joined:
                for clip in videos:
                    with open(clip, "rb") as source:
                        shutil.copyfileobj(source, joined)

            audio_inputs = []
            filters = []

            for i, recorder in enumerate(recorders):
                wav_path = temp_dir / f"audio_{i}.wav"
                recorder.write_wav(wav_path, start_moment, duration)
                audio_inputs += ["-i", str(wav_path)]
                filters.append(
                    f"[{i + 1}:a]aresample=48000,"
                    f"aformat=channel_layouts=stereo[a{i}]"
                )

            filters.append(
                "".join(f"[a{i}]" for i in range(len(recorders)))
                + f"amix=inputs={len(recorders)}:normalize=0,"
                "alimiter=level=disabled:limit=0.95,"
                "apad=pad_dur=1[audio]"
            )

            self.run_ffmpeg([
                "-ss", f"{skip:.3f}",
                "-i", str(joined_video),
                *audio_inputs,
                "-filter_complex", ";".join(filters),
                "-map", "0:v:0",
                "-map", "[audio]",
                "-c:v", "copy",
                "-c:a", "aac",
                "-b:a", "192k",
                "-shortest",
                str(output),
            ])

        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def on_save_finished(self, output, error):

        self.save_thread.join()
        self.save_thread = None

        self.save_button.setText("Save Replay")
        self.save_button.setEnabled(True)
        self.start_button.setEnabled(True)

        if error:
            QMessageBox.critical(self, "Save Error", error)
            return

        self.last_saved_time = datetime.now().strftime(
            "%b %d, %Y at %I:%M %p"
        )

        self.settings_store.setValue(
            "last_saved_time",
            self.last_saved_time
        )

        self.update_last_saved_label()
        self.recent.refresh()

        # A notification only, so a game is not interrupted.
        try:

            Notification(
                app_id="Screenback",
                title="Replay Saved!",
                msg="Your replay has been saved."
            ).show()

        except Exception:
            pass

    # ---------------- SHUTDOWN ----------------

    def closeEvent(self, event):

        if self.save_thread is not None:
            QMessageBox.information(
                self,
                "Still Saving",
                "Your replay is still saving. Close the app "
                "once the Save Replay button is back.",
            )
            event.ignore()
            return

        if self.process is not None:
            self.stop_buffer()
        else:
            self.stop_audio_capture()

        self.player_page.close_player()

        # Unless it is being kept, delete the buffer to free the space.
        self.viewer_page.close_viewer()
        if self.viewer_page.thread:
            self.viewer_page.thread.join()

        if self.keep_buffer:
            shutil.rmtree(self.buffer_dir / "preview", ignore_errors=True)
        else:
            self.clear_buffer_files()

        keyboard.unhook_all()

        event.accept()


if __name__ == "__main__":

    app = QApplication(sys.argv)

    # Set the application-wide icon.
    icon_path = Path(__file__).resolve().parent / "Screenback_Icon.ico"
    app.setWindowIcon(QIcon(str(icon_path)))

    window = Screenback()
    hotkeys = HotkeySignals()

    hotkeys.toggle_buffer.connect(
        window.toggle_buffer
    )

    hotkeys.save_replay.connect(
        window.save_replay
    )

    keyboard.add_hotkey(
        "ctrl+shift+f12",
        hotkeys.toggle_buffer.emit,
    )

    keyboard.add_hotkey(
        "ctrl+shift+f11",
        hotkeys.save_replay.emit,
    )

    window.showMaximized()

    sys.exit(app.exec())
