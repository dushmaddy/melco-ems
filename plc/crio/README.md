# cRIO (NI CompactRIO, LabVIEW)

LabVIEW project(s) for the site cRIO. PCS control moved from the cRIO to the Python bridge in Sep–Nov 2026 (see `docs/system-level-fixes-sep-2026.md`, fix 1); the cRIO still runs the remaining functions.

Commit the whole project folder: `.lvproj`, `.lvlib`, `.vi`, `.ctl`, and any FPGA bitfiles the project needs. Note the LabVIEW and NI software versions here when known.

VIs are binary. To see what changed between two commits, use LabVIEW's **Compare VIs** tool (LVCompare). Build outputs (`builds/`, `.rtexe`) and per-user files (`.aliases`, `.lvlps`) are not committed.
