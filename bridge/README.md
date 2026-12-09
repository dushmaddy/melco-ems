# Bridge PC services

Python and PowerShell services run under NSSM on the bridge PC:

- `EssBridge`: PCS control and device polling
- `EssAgcReader` (`agc_reader`): direct DG2 power read from the AGC, input register 520
- `EssKeepalive`: D-70 gateway keep-alive via the Korenix switch

Keep switch logins and other credentials out of the repo (use a local config file listed in `.gitignore`).
