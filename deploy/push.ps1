<#
.SYNOPSIS
Installs or updates the relay on the VM from this checkout.

.DESCRIPTION
Runs the tests, copies the relay's files and deploy\vm\* over SSH, and
runs install.sh there, which restarts the relay. A restart ends the
games in progress, so push when nobody is playing.

.EXAMPLE
.\deploy\push.ps1
.\deploy\push.ps1 -SkipTests
#>
[CmdletBinding()]
param(
    [string]$HostName = "192.168.1.200",
    [string]$User = "relayadmin",
    [switch]$SkipTests
)
$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
$target = "$User@$HostName"
$ssh = @("-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=10")

Push-Location $repo
try {
    if (-not $SkipTests) {
        python test_relay.py
        if ($LASTEXITCODE -ne 0) { throw "Tests failed; nothing pushed (-SkipTests to push anyway)." }
    }
    $version = (git describe --always --dirty).Trim()
    if ($version -like "*-dirty") { Write-Warning "Pushing uncommitted changes ($version)." }

    $stage = Join-Path ([IO.Path]::GetTempPath()) "relay-push-$PID"
    New-Item -ItemType Directory -Force $stage | Out-Null
    try {
        Copy-Item protocol.py, relay.py, registry.py, stats.py, web.py, games.json, deploy\vm\* $stage
        Copy-Item logos\*.png, docs\guide.md, tools\request.py $stage    # (install.sh puts them in folders)
        New-Item -ItemType Directory -Force (Join-Path $stage "sdk") | Out-Null
        Copy-Item sdk\relay.inc, sdk\example.s, sdk\example.cfg, sdk\relay.h, sdk\relay.c, sdk\example.c,
            sdk\relay.bas, sdk\relay.prg (Join-Path $stage "sdk")
        [IO.File]::WriteAllText((Join-Path $stage "VERSION"), "$version`n")

        ssh @ssh $target "rm -rf ~/relay-push && mkdir ~/relay-push"
        if ($LASTEXITCODE -ne 0) { throw "ssh to $target failed." }
        scp @ssh -q -r (Get-ChildItem $stage).FullName "${target}:relay-push/"
        if ($LASTEXITCODE -ne 0) { throw "scp to $target failed." }
        ssh @ssh $target "cloud-init status --wait >/dev/null 2>&1; sudo sh ~/relay-push/install.sh && rm -rf ~/relay-push"
        if ($LASTEXITCODE -ne 0) { throw "install.sh failed on $HostName." }
    } finally {
        Remove-Item -Recurse -Force $stage
    }
} finally {
    Pop-Location
}
