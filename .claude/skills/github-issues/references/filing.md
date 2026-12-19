# Filing an issue in rigtop

- **File instead of fixing in the PR** when the problem is outside the current change, or needs a decision. A fix of a few lines in code you are already changing goes in that PR, no issue.
- **Search first**, open and closed: `gh issue list --state all --search "<topic>"`. Also grep `README.md` for the feature. Link an existing issue rather than file a duplicate.
- **Labels at creation:** one type (`bug`, `enhancement`, `documentation`, `question`) and one priority (`p0`..`p3`, see `labels.md`). Say "priority guessed" in the body when you chose it without the owner, plus one clause on why.
- **Title:** plain, no `[P0]` prefix (the label carries it).
- **Body:** what happens, what you expected, how to reproduce. For anything rig-related name the radio model, the rigctld/Hamlib version, the rigtop version (`uv run rigtop --version` if available, else the commit) and the sink or source involved (TUI, APRS-IS, Direwolf, NMEA, gpsd, CI-V proxy, GPS2IP). Never paste a callsign passcode, APRS-IS password or full config; redact.
- **PR links:** `Closes #N` only when the PR does everything the issue asks; `Refs #N` or `Part of #N` for partial work.
