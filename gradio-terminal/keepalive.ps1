# keepalive.ps1 — Windows PowerShell version of keepalive.sh
# External keep-alive: every ~2 min, runs a command on EVERY studio in studios.json
# from outside. Pure PowerShell orchestration; only python = existing mshell.py
# (or -Mode curl for no python at runtime).
#
# Usage:
#   pwsh -File keepalive.ps1            # loop forever
#   pwsh -File keepalive.ps1 -Once      # one pass
#   $env:KEEPALIVE_CMD='tailscale status'; pwsh -File keepalive.ps1
[CmdletBinding()] param([switch]$Once)

$ErrorActionPreference = 'Continue'
$Here      = $env:KEEPALIVE_DIR     ?? (Split-Path -Parent $MyInvocation.MyCommand.Path)
$Studios   = $env:KEEPALIVE_JSON    ?? (Join-Path $Here 'studios.json')
$Sessions  = $env:KEEPALIVE_SESSIONS ?? (Join-Path $Here '.sessions')
$Interval  = [int]($env:KEEPALIVE_INTERVAL ?? 120)
$Cmd       = $env:KEEPALIVE_CMD     ?? 'echo keepalive'
$Mode      = $env:KEEPALIVE_MODE    ?? 'mshell'      # mshell | curl
$Log       = $env:KEEPALIVE_LOG     ?? (Join-Path $Here 'keepalive.log')
$Mshell    = $env:KEEPALIVE_MSHELL  ?? (Join-Path $Here 'mshell.py')

function Log($msg) { Add-Content -Path $Log -Value ("{0} {1}" -f (Get-Date -Format o), $msg) }
function OwnerSid($owner) {
    if (-not (Test-Path $Sessions)) { return '' }
    (Get-Content $Sessions | Where-Object { $_ -like "$owner|*" } | Select-Object -First 1) -replace '^[^|]*\|',''
}

if (-not (Test-Path $Studios)) { throw "no studios.json at $Studios" }

function Pass {
    Log "PASS start $(Get-Date -Format o)"
    $items = (Get-Content $Studios -Raw | ConvertFrom-Json).studios
    $n = 0
    foreach ($s in $items) {
        $owner = ($s.studio -split '/')[0]
        $sid   = OwnerSid $owner
        if (-not $sid) { Log "WARN $($s.name) ($($s.studio)): no m_session_id for owner=$owner"; continue }
        $t0 = Get-Date
        if (($env:KEEPALIVE_TS_RESTART ?? '0') -eq '1' -and $Mode -eq 'mshell') {
            $env:MS_M_SESSION_ID = $sid
            & python3 $Mshell --config $Studios --studio $s.name --exec 'set +e; TS=/mnt/workspace/.tailscale; [ -x "$TS/tailscaled" ] || TS=/tmp/tailscale; S=$TS/tailscaled.sock; "$TS/tailscale" --socket="$S" status >/dev/null 2>&1 || { setsid nohup "$TS/tailscaled" --tun=userspace-networking --state="$TS/tailscaled.state" --socket="$S" >/dev/null 2>&1 </dev/null & sleep 4; }' *>> $Log
        }
        if ($Mode -eq 'curl') {
            try {
                Invoke-WebRequest -Method Get -TimeoutSec 20 -UseBasicParsing `
                  -Headers @{ 'User-Agent'='Mozilla/5.0'; 'Cookie'="m_session_id=$sid" } `
                  -Uri ($s.base_url + '/terminal/login') | Out-Null
                $rc = 0
            } catch { $rc = 1 }
        } else {
            $env:MS_M_SESSION_ID = $sid
            & python3 $Mshell --config $Studios --studio $s.name --exec $Cmd *>> $Log
            $rc = $LASTEXITCODE
        }
        Log ("RUN {0} ({1}) rc={2} wall={3}s mode={4}" -f $s.name,$s.studio,$rc,[int]((Get-Date)-$t0).TotalSeconds,$Mode)
        $n++
    }
    Log "PASS done n=$n"
}

Log "keepalive started dir=$Here interval=${Interval}s mode=$Mode cmd='$Cmd'"
do {
    Pass
    if ($Once) { break }
    Start-Sleep -Seconds $Interval
} while ($true)
Log "keepalive stopped"
