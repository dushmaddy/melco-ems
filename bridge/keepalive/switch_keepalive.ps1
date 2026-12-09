# switch_keepalive.ps1  (v2 - ping on demand)
# 1. Every $CheckEvery seconds the bridge PC pings each target.
# 2. Ping OK  -> nothing to do.
# 3. Ping fails -> log in to the L3 switch (Telnet) and let the SWITCH ping that target.
# 4. Check again from the bridge PC and log whether it recovered.
# While a target stays down, the switch ping is repeated at most every $SwitchRetry seconds.
#
# Service: EssKeepalive (NSSM) runs C:\ESSBridge\keepalive\switch_keepalive.ps1

# ---------------- settings ----------------
$Switch      = "172.16.27.1"
$User        = ""               # switch login: set in keepalive.local.ps1 (not in Git)
$Pass        = ""
$EnablePass  = ""               # only if 'enable' asks for a password, otherwise ""
$LocalCfg    = Join-Path $PSScriptRoot "keepalive.local.ps1"
if (Test-Path $LocalCfg) { . $LocalCfg }   # defines $User, $Pass, $EnablePass
$Targets     = "172.16.56.152","172.16.56.153","172.16.66.152","172.16.66.153","172.16.27.48"
$CheckEvery  = 5                # seconds between checks from the bridge PC
$SwitchRetry = 30               # minimum seconds between switch pings while a target is down
$Log         = "C:\ESSBridge\keepalive\switch_keepalive.log"
$AlwaysPing  = "172.16.27.179","172.16.27.178"   # cluster 2 and cluster 1 Micro820
$AlwaysEvery = 30                                # seconds between scheduled switch pings
# ------------------------------------------

function Log($msg, $color = "Gray") {
  $line = (Get-Date -Format "yyyy-MM-dd HH:mm:ss") + "," + $msg
  Add-Content $Log $line; Write-Host $line -ForegroundColor $color
}

# Ping from the bridge PC: OK if any of 2 pings answers (one lost ping is not an outage)
function PcPing([string]$h) {
  return ((ping -n 2 -w 500 $h | Select-String "TTL=") -ne $null)
}

function Send-Line($s, [string]$text) {
  $b = [Text.Encoding]::ASCII.GetBytes($text + "`r`n")
  $s.Write($b, 0, $b.Length); $s.Flush()
}

function Read-Until($s, [string[]]$patterns, [int]$timeoutMs) {
  $buf = New-Object Text.StringBuilder
  $bytes = New-Object byte[] 4096
  $sw = [Diagnostics.Stopwatch]::StartNew()
  while ($sw.ElapsedMilliseconds -lt $timeoutMs) {
    if ($s.DataAvailable) {
      $n = $s.Read($bytes, 0, $bytes.Length); $i = 0
      while ($i -lt $n) {
        $b = $bytes[$i]
        if ($b -eq 255 -and ($i + 2) -lt $n) {                 # Telnet negotiation
          $cmd = $bytes[$i+1]; $opt = $bytes[$i+2]
          if ($cmd -eq 251) { $r = if ($opt -eq 1 -or $opt -eq 3) { 253 } else { 254 }; $s.Write([byte[]](255,$r,$opt),0,3) }
          elseif ($cmd -eq 253) { $r = if ($opt -eq 3) { 251 } else { 252 }; $s.Write([byte[]](255,$r,$opt),0,3) }
          $i += 3; continue
        }
        [void]$buf.Append([char]$b); $i++
      }
      $text = $buf.ToString()
      foreach ($p in $patterns) { if ($text -match $p) { return $text } }
    } else { Start-Sleep -Milliseconds 100 }
  }
  return $buf.ToString()
}

# Log in to the switch and ping the given targets from it. Returns "ip=N replies; ..."
function SwitchPing([string[]]$hosts) {
  $c = $null
  try {
    $c = New-Object Net.Sockets.TcpClient
    $c.Connect($Switch, 23); $s = $c.GetStream()
    $out = Read-Until $s @('sername:', 'ogin:', 'assword:') 8000
    if ($out -match 'sername:|ogin:') { Send-Line $s $User; $out = Read-Until $s @('assword:') 5000 }
    Send-Line $s $Pass
    $out = Read-Until $s @('[>#]\s*$', 'incorrect', 'fail') 8000
    if ($out -notmatch '[>#]\s*$') { throw "switch login failed: $($out.Trim())" }
    if ($out -match '>\s*$') {
      Send-Line $s "enable"
      $o2 = Read-Until $s @('assword:', '#\s*$') 5000
      if ($o2 -match 'assword:') { Send-Line $s $EnablePass; [void](Read-Until $s @('#\s*$') 5000) }
    }
    $res = @()
    foreach ($h in $hosts) {
      Send-Line $s "ping $h"
      $r = Read-Until $s @('#\s*$') 20000
      $res += "$h=" + ([regex]::Matches($r, 'bytes from')).Count + " replies"
    }
    Send-Line $s "exit"
    return ($res -join "; ")
  } catch {
    return "ERROR " + $_.Exception.Message
  } finally { if ($c) { $c.Close() } }
}

New-Item -ItemType Directory -Force -Path (Split-Path $Log) | Out-Null
$downSince = @{}; $lastSwitch = @{}
foreach ($h in $Targets) { $downSince[$h] = $null; $lastSwitch[$h] = [datetime]::MinValue }
$lastAlive = Get-Date
$lastAlways = [datetime]::MinValue
Log "started, checking $($Targets -join ', ') every $CheckEvery s"

while ($true) {
  foreach ($h in $Targets) {
    if (PcPing $h) {
      if ($downSince[$h]) {
        $dur = [int]((Get-Date) - $downSince[$h]).TotalSeconds
        Log "$h,RECOVERED,down $dur s" "Green"
        $downSince[$h] = $null
      }
      continue
    }
    # bridge PC can't reach it
    if (-not $downSince[$h]) { $downSince[$h] = Get-Date; Log "$h,DOWN from bridge PC" "Yellow" }
    if (((Get-Date) - $lastSwitch[$h]).TotalSeconds -ge $SwitchRetry) {
      $lastSwitch[$h] = Get-Date
      $r = SwitchPing @($h)
      Log "$h,switch ping: $r" "Cyan"
      if (PcPing $h) {
        $dur = [int]((Get-Date) - $downSince[$h]).TotalSeconds
        Log "$h,RECOVERED after switch ping,down $dur s" "Green"
        $downSince[$h] = $null
      } else {
        Log "$h,still down after switch ping" "Red"
      }
    }
  }
    if (((Get-Date) - $lastAlways).TotalSeconds -ge $AlwaysEvery) {
    $lastAlways = Get-Date
    $r = SwitchPing $AlwaysPing
    if ($r -notmatch '^(\S+=5 replies; ?)+$') { Log "scheduled switch ping: $r" "Cyan" }
  }
  if (((Get-Date) - $lastAlive).TotalMinutes -ge 60) { Log "alive, all checks running"; $lastAlive = Get-Date }
  Start-Sleep $CheckEvery
}