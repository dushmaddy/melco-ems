# Micro820 (LVMGC clusters) – fail-fast comms redesign

## Problem
The ladder POUs (LVMGC_x_TCP / LVMGC_x_RTU) call device FBs one at a time through a `StepNo` chain. An offline device holds the chain until its watchdog runs out (1–5 s per message; the serial FBs re-trigger on error until the watchdog fires). With a group offline, the delays add up and slow every update. Devices were "skipped" by editing jump numbers in the ladder.

## Design (applied to all 7 FBs: DIRIS_D70, REF615, Generator, REA200N, SUN2000, LoadBankA, LoadBankB)
- **Fail fast:** check `.Error` on every Modbus message and stop the cycle on the first error or timeout. Cancel the message (`msg_Cancel` / `A_Cancel`).
- **Back-off:** after `MaxFails` failed cycles in a row → `Offline`. The FB writes zeros to its CLX tag once, then sets DN in about 2 scans with no comms. Every `RetryBaseMs` (30 s) it tries a normal read. Retries are staggered by UnitId/Node where one is available.
- **No device fault for CLX problems:** if the CIP write to the ControlLogix times out, the FB moves on without counting a device failure. (`MSG_CIPSYMBOLIC` has no `.Error` field in CCW.)
- **Commands:** `_old` values only update after a successful write. Offline devices get no command writes.
- **FB interfaces unchanged.** New local variables in each FB: Offline, FailCnt, MaxFails, ErrCode, RetryReq, RetryPT, RetryBaseMs, TON_Retry, CommTimeout, plus ConnTimeoutMs (TCP) or A_Cancel (serial).
- **Lanes:** the TCP POU is split into lane A (DIRIS via the DPM_A gateway, `StepNo`) and lane B (REF615 + Generator, `StepNoB`). Serial devices on one port stay in one lane. Cluster 2's LoadBankA (ch 5) can be its own lane.

## CCW ST gotchas found while compiling
- `MOD` is a function: `MOD(a, b)`, not `a MOD b`.
- `MSG_CIPSYMBOLIC` has no `.Error` output. `MSG_MODBUS2` / `MSG_MODBUS` do.

## Cluster differences
- **Cluster 1:** LoadBankA on serial ch 2. DIRIS UnitIds 13–21. Old watchdogs 5 s.
- **Cluster 2:** LoadBankA on serial ch 5. DIRIS UnitIds 3–11. Old watchdogs 1 s.

## Rollout
1. Back up the controller program.
2. Use conservative `CommTimeout` values first.
3. Deploy DIRIS first (read-only), then Generator/SUN2000/LoadBankB (FBs that write) in a maintenance window with commands neutral.
4. Make the ladder lane changes last.
