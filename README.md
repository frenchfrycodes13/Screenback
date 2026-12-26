# Screenback

A free screen replay recorder for Windows. It keeps a rolling buffer of your screen and computer sound (and your microphone, if you turn it on), so you can save what just happened.

## Features
- Buffer from 10 minutes to 2 hours, with selectable replay length
- Watch the buffer and save any part of it
- In-app replay player
- Uses NVIDIA, AMD or Intel encoding when available

## Hotkeys
- Ctrl+Shift+F12: start or stop the buffer
- Ctrl+Shift+F11: save a replay

## Run from source (Windows, Python 3.11)
    pip install PySide6 keyboard imageio-ffmpeg PyAudioWPatch winotify
    python backtrackapp.py

## Privacy
Recordings stay on your computer. See PRIVACY_POLICY.md.

## License
Copyright (C) 2026 frenchfrycodes13. GNU General Public License version 3; see LICENSE.txt. Third-party notices are in the legal folder.
