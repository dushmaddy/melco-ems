# data_keepalive.ps1 - watches the CBB meter DATA through the D-70 gateway (not just ping)
# and triggers the switch ping as soon as the data stops changing.
#
# Runs alongside switch_keepalive.ps1 (does not replace it).
# Fill in the CONFIG block, then test in a PowerShell window first:
#   powershell -ExecutionPolicy Bypass -File C:\ESSBridge\keepalive\data_keepalive.ps1

# ======================= CONFIG =======================
$D70        = "172.16.66.152"      # cluster 2 D-70 gateway (CBB meters)
$Port       = 502
$UnitId     = 0                    # <-- unit ID of the CBB_5 (DG2) meter behind the D-70 (copy from the Micro820 DIRIS FB)
$Regs       = @(                   # <-- registers that change every second: frequency and active power of CBB_5
                @{ Addr = 0; Count = 2; Name = "freq"  },   # holding-register address as used by the Micro820 (0-based)
                @{ Addr = 0; Count = 2; Name = "power" }
              )
$Switch     = "172.16.27.1"        # same values as in switch_keepalive.ps1
$User       = ""                   # switch login: set in keepalive.local.ps1 (not in Git)
$Pass       = ""
$EnablePass = ""
$LocalCfg   = Join-Path $PSScriptRoot "keepalive.local.ps1"
if (Test-Path $LocalCfg) { . $LocalCfg }   # defines $User, $Pass, $EnablePass
$PollMs     = 1000                 # read every 1 s over ONE persistent connection
$StaleSec   = 8                    # all registers unchanged this long = frozen (normal max seen: 7 s)
$RetrySec   = 20                   # repeat the switch ping every 20 s while still frozen
$Log        = "C:\ESSBridge\keepalive\data_keepalive.log"
# ======================================================

function Log([string]$msg, [string]$color = "White") {
  $line = (Get-Date -Format "yyyy-MM-dd HH:mm:ss") + "," + $msg
  Add-Content $Log $line; Write-Host $line -ForegroundColor $color
}

# ---------- Modbus TCP (function 3), persistent connection ----------
$script:mb = $null; $script:mbs = $null; $script:tid = 0
function Mb-Close { if ($script:mb) { $script:mb.Close() }; $script:mb = $null; $script:mbs = $null }
function Mb-Open {
  $script:mb = New-Object Net.Sockets.TcpClient
  $ar = $script:mb.BeginConnect($D70, $Port, $null, $null)
  if (-not $ar.AsyncWaitHandle.WaitOne(1500)) { Mb-Close; throw "connect timeout" }
  $script:mb.EndConnect($ar)
  $script:mbs = $script:mb.GetStream(); $script:mbs.ReadTimeout = 1500
}
function Mb-Read([int]$addr, [int]$count) {
  if (-not $script:mb -or -not $script:mb.Connected) { Mb-Open }
  $script:tid = ($script:tid + 1) % 65536
  $req = [byte[]]@( ($script:tid -shr 8), ($script:tid -band 255), 0, 0, 0, 6, $UnitId, 3,
                    ($addr -shr 8), ($addr -band 255), ($count -shr 8), ($count -band 255) )
  $script:mbs.Write($req, 0, $req.Length)
  $need = 9 + 2 * $count; $buf = New-Object byte[] 260; $got = 0
  while ($got -lt 9) { $n = $script:mbs.Read($buf, $got, 260 - $got); if ($n -le 0) { throw "closed" }; $got += $n }
  if ($buf[7] -ne 3) { throw ("exception code " + $buf[8]) }
  while ($got -lt $need) { $n = $script:mbs.Read($buf, $got, 260 - $got); if ($n -le 0) { throw "closed" }; $got += $n }
  $vals = @(); for ($i = 0; $i -lt $count; $i++) { $vals += ($buf[9 + 2*$i] * 256 + $buf[10 + 2*$i]) }
  return ($vals -join " ")
}

# ---------- switch ping over Telnet ----------
function Send-Line($s, [string]$txt) { $b = [Text.Encoding]::ASCII.GetBytes($txt + "`r`n"); $s.Write($b, 0, $b.Length) }
function Read-Until($s, [string[]]$pats, [int]$ms) {
  $sb = New-Object Text.StringBuilder; $buf = New-Object byte[] 4096; $end = (Get-Date).AddMilliseconds($ms)
  while ((Get-Date) -lt $end) {
    if ($s.DataAvailable) { $n = $s.Read($buf, 0, 4096); [void]$sb.Append([Text.Encoding]::ASCII.GetString($buf, 0, $n))
      foreach ($p in $pats) { if ($sb.ToString() -match $p) { return $sb.ToString() } } }
    else { Start-Sleep -Milliseconds 50 }
  }
  return $sb.ToString()
}
function SwitchPing([string]$h) {
  $c = $null
  try {
    $c = New-Object Net.Sockets.TcpClient; $c.Connect($Switch, 23); $s = $c.GetStream()
    $out = Read-Until $s @('sername:', 'ogin:', 'assword:') 8000
    if ($out -match 'sername:|ogin:') { Send-Line $s $User; $out = Read-Until $s @('assword:') 5000 }
    Send-Line $s $Pass
    $out = Read-Until $s @('[>#]\s*$', 'incorrect', 'fail') 8000
    if ($out -notmatch '[>#]\s*$') { throw "switch login failed" }
    if ($out -match '>\s*$') {
      Send-Line $s "enable"; $o2 = Read-Until $s @('assword:', '#\s*$') 5000
      if ($o2 -match 'assword:') { Send-Line $s $EnablePass; [void](Read-Until $s @('#\s*$') 5000) }
    }
    Send-Line $s "ping $h"; $r = Read-Until $s @('#\s*$') 20000
    Send-Line $s "exit"
    return "$h=" + ([regex]::Matches($r, 'bytes from')).Count + " replies"
  } catch { return "ERROR " + $_.Exception.Message } finally { if ($c) { $c.Close() } }
}

# ---------- main loop ----------
New-Item -ItemType Directory -Force -Path (Split-Path $Log) | Out-Null
$prev = $null; $lastChange = Get-Date; $frozenSince = $null; $lastAction = [datetime]::MinValue
$noRespSince = $null; $lastAlive = Get-Date
Log "started, reading unit $UnitId on $D70 every $PollMs ms, frozen after $StaleSec s"

while ($true) {
  $t0 = Get-Date
  try {
    $now = ($Regs | ForEach-Object { Mb-Read $_.Addr $_.Count }) -join " | "
    if ($noRespSince) { Log ("D-70 answering again after " + [int]((Get-Date) - $noRespSince).TotalSeconds + " s") "Green"; $noRespSince = $null }
    if ($now -ne $prev) {
      if ($frozenSince) { Log ("DATA RECOVERED, frozen " + [int]((Get-Date) - $frozenSince).TotalSeconds + " s, values $now") "Green"; $frozenSince = $null }
      $prev = $now; $lastChange = Get-Date
    } elseif (((Get-Date) - $lastChange).TotalSeconds -ge $StaleSec) {
      if (-not $frozenSince) { $frozenSince = $lastChange; Log "DATA FROZEN at values $now (D-70 still answers)" "Yellow" }
      if (((Get-Date) - $lastAction).TotalSeconds -ge $RetrySec) {
        $lastAction = Get-Date
        Log ("switch ping: " + (SwitchPing $D70)) "Cyan"
        Mb-Close                                        # fresh connection for the next read
      }
    }
  } catch {
    Mb-Close
    if (-not $noRespSince) { $noRespSince = Get-Date; Log ("D-70 NOT ANSWERING: " + $_.Exception.Message) "Red" }
    if (((Get-Date) - $lastAction).TotalSeconds -ge $RetrySec) {
      $lastAction = Get-Date; Log ("switch ping: " + (SwitchPing $D70)) "Cyan"
    }
  }
  if (((Get-Date) - $lastAlive).TotalMinutes -ge 60) { Log "alive, last values $prev"; $lastAlive = Get-Date }
  $wait = $PollMs - [int]((Get-Date) - $t0).TotalMilliseconds
  if ($wait -gt 0) { Start-Sleep -Milliseconds $wait }
}