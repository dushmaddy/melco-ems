# MELCO EMS

Controls, comms and monitoring code for the MELCO EMS site: battery energy storage (ESS/PCS), diesel generators (DG1/DG2), PV, load banks and metering, coordinated by an EMS.

## System overview

| Layer | What it does | Folder |
|---|---|---|
| **Micro820 PLCs (CCW)** | One per LVMGC cluster. User-defined function blocks poll field devices over Modbus TCP/RTU (DIRIS D-70 meters, REF615 relays, AGC-4 generator controllers, REA200N, SUN2000 inverters, load banks) and write the data to ControlLogix tags over EtherNet/IP. | `plc/micro820-ccw/` |
| **cRIO (LabVIEW)** | NI CompactRIO. Handled PCS control until it moved to the bridge; still runs the remaining functions. | `plc/crio/` |
| **ControlLogix (Studio 5000)** | Site PLC. Collects cluster data, hosts routines such as `EMS_Input_Backup` and `ALT_Alarm`, and serves EMS input registers. | `plc/controllogix/` |
| **Bridge PC services (Python / PowerShell)** | `EssBridge` (PCS control and polling), `EssAgcReader` (`agc_reader`, direct AGC DG2 power read), `EssKeepalive` (D-70 gateway keep-alive via the Korenix switch). Run as NSSM services. | `bridge/` |
| **Live dashboard / plotter** | `PLCLivePlotter`: live trends, logging, load-bank auto-restore and the day/night load schedule. Planned to become a generic, configurable template for future sites. | `dashboard/` |

## Docs

- [System-level fixes deployed, Sep–Nov 2026](docs/system-level-fixes-sep-2026.md)
- [Micro820 fail-fast comms redesign](docs/micro820-fail-fast-comms-redesign.md)

## Working rules

- Back up the controller program before every download; commit the export alongside the change.
- Offline devices: their ControlLogix tags are written with zeros. No ControlLogix logic changes unless agreed.
- The PLC cannot override EMS commands; EMS-side behaviour is changed only through its inputs.
- Do not commit credentials (switch logins, service accounts) or site network secrets.

## Storing PLC projects

CCW archives (`.ccwarc`) and Studio 5000 `.ACD` files are binary, so Git can't diff them. Where possible also commit a text export alongside each binary:

- CCW: export function blocks / POUs as structured text or PLCopen XML.
- Studio 5000: save an `.L5X` export of the project or the changed routines.
