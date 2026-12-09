# Bridge PC services

| Folder / file | Service | What it does |
|---|---|---|
| `bridge.py`, `config.yaml` | `EssBridge` (NSSM, `C:\ESSBridge`) | ESS bridge v2.5: PCS, IFE breaker and energy meters (Modbus TCP) <-> ControlLogix (EtherNet/IP). Start/stop/fault-clear sequencer, setpoint transmission, 400 V bus power gate. |
| `agc_reader/` | `EssAgcReader` | Reads DG2 power from the AGC-4 (input register 520, FC4) every 0.5 s and writes `ALT_DG2_Power` / `ALT_DG2_Counter` for `EMS_Input_Backup`. v2 adds a D-70 probe that logs only. |
| `keepalive/switch_keepalive.ps1` | `EssKeepalive` (NSSM, `C:\ESSBridge\keepalive`) | v2: pings the D-70/AGC gateways every 5 s; on failure logs in to the L3 switch and has it ping them. Also pings both Micro820s from the switch every 30 s. |
| `keepalive/data_keepalive.ps1` | (draft) | Watches CBB meter data through the cluster 2 D-70 and triggers the switch ping when the data freezes. Unit ID and register addresses not filled in yet. |

## Build

- Bridge: run `build_exe.bat` (it checks the config, builds `dist\EssBridge\` and tests the exe).
- AGC reader: run `agc_reader\build_agc_reader.bat`.

The production PC has no Python. Deploy only the built `dist\...` folders; they are not committed.

## Switch login

The keep-alive scripts read the switch login from `keepalive\keepalive.local.ps1`, which is not in Git. Copy `keepalive.local.ps1.example` to that name on the bridge PC and fill it in.
