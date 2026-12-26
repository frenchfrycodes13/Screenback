# Microsoft Store checklist (checked December 25, 2026; not legal advice)

## Decide
- [ ] Release your code as GPL v3 (the prepared files assume this).
- [ ] Check that the name "Screenback" is free: reserve it in Partner Center and search your country's trademark database.
- [ ] Make sure you made Screenback_Icon.ico or have permission to use it.

## Fill in and publish
- [x] Publisher name, date and contact email filled in.
- [ ] Put backtrackapp.py, the icon, the legal folder and PRIVACY_POLICY.md in a public GitHub repository. Its privacy policy page address goes in Partner Center.

## Open item: FFmpeg source
- [ ] GPL v3 asks for the complete corresponding source of the FFmpeg build, including the libraries built into it (such as x264).
      The links in THIRD_PARTY_NOTICES.txt cover FFmpeg itself, not all of those. Collect the rest and host it
      with your release, or ask the builder (gyan.dev) for it. Do this before publishing.

## Build (folder build, not one file)
    pyinstaller --noconfirm --clean --onedir --contents-directory . --windowed --name Screenback --icon=Screenback_Icon.ico --add-data "Screenback_Icon.ico;." --add-data "legal;legal" backtrackapp.py
- [ ] Package dist\Screenback as MSIX (with the runFullTrust and microphone capabilities). The Store signs MSIX for you.
      An .exe or .msi submission would need your own paid code-signing certificate.
- [ ] Install the MSIX on your PC and test recording, microphone, hotkeys, saving, playback and uninstall.
      Packaged apps can behave differently from the plain .exe.

## Submit in Partner Center
- [ ] Free developer account: storedeveloper.microsoft.com
- [ ] Price: Free
- [ ] Privacy policy URL
- [ ] License terms: GNU GPL v3, with the repository link
- [ ] Description that says it records screen, system sound and (optionally) microphone, and watches for two hotkeys
- [ ] Real screenshots, without anyone's private information
- [ ] Age rating questionnaire, answered truthfully
- [ ] In the notes for testers: how to start the buffer and save a replay
