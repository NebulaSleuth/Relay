#Requires -RunAsAdministrator
<#
.SYNOPSIS
Creates the relay VM in Hyper-V from Ubuntu 24.04's cloud image.

.DESCRIPTION
Downloads the official cloud image (checked against Ubuntu's SHA256SUMS),
converts it to VHDX with qemu-img, and boots it with a cloud-init seed
disk that sets the static address, an admin user with your SSH key (no
passwords), unattended upgrades and the firewall (SSH from the LAN only,
UDP 6465 from anywhere). It does not install the relay: run
deploy\push.ps1 afterwards, without elevation.

Needs qemu-img: either in Windows (PATH or C:\Program Files\qemu) or in
WSL Ubuntu (sudo apt install qemu-utils).

.EXAMPLE
.\deploy\hyperv\new-relay-vm.ps1
#>
[CmdletBinding()]
param(
    [string]$Name = "relay",
    [string]$Switch = "Internet",
    [string]$Address = "192.168.1.200/24",
    [string]$Gateway = "192.168.1.254",
    [string[]]$Dns = @("8.8.8.8", "1.1.1.1"),
    [string]$SshLan = "192.168.1.0/24",
    [string]$AdminUser = "relayadmin",
    [string]$SshKey = "$env:USERPROFILE\.ssh\id_rsa.pub",
    [string]$Path = (Join-Path (Get-VMHost).VirtualHardDiskPath "relay"),
    [int]$Cpus = 2,
    [long]$Memory = 2GB,
    [long]$DiskSize = 20GB,
    [string]$WslDistro = "Ubuntu"
)
$ErrorActionPreference = "Stop"
$base = "https://cloud-images.ubuntu.com/noble/current"
$image = "noble-server-cloudimg-amd64.img"

if (Get-VM -Name $Name -ErrorAction SilentlyContinue) { throw "A VM named '$Name' already exists." }
if (-not (Get-VMSwitch -Name $Switch -ErrorAction SilentlyContinue)) { throw "No Hyper-V switch named '$Switch'." }
if (-not (Test-Path $SshKey)) { throw "No SSH public key at $SshKey." }
$key = (Get-Content $SshKey -Raw).Trim()
$ip = $Address.Split("/")[0]
if (Test-Connection -ComputerName $ip -Count 1 -Quiet) { throw "$ip already answers ping: pick a free address." }

New-Item -ItemType Directory -Force -Path $Path | Out-Null
$cache = Join-Path $Path "image"
New-Item -ItemType Directory -Force -Path $cache | Out-Null
$img = Join-Path $cache $image
$disk = Join-Path $Path "$Name.vhdx"
$seed = Join-Path $Path "$Name-seed.vhdx"
if (Test-Path $disk) { throw "$disk already exists." }

# --- image -----------------------------------------------------------------
# PowerShell 5.1's Invoke-WebRequest returns this file as bytes; WebClient gives text.
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
$sums = (New-Object Net.WebClient).DownloadString("$base/SHA256SUMS")
$want = ($sums -split "`n" | ForEach-Object { $_.Trim() } |
         Where-Object { $_ -match "^[0-9a-f]{64} \*$([regex]::Escape($image))$" } |
         ForEach-Object { ($_ -split " ")[0] }) | Select-Object -First 1
if (-not $want) { throw "$image is not in SHA256SUMS." }
if (-not (Test-Path $img) -or (Get-FileHash $img -Algorithm SHA256).Hash -ne $want.ToUpper()) {
    Write-Host "Downloading $image ..."
    $ProgressPreference = "SilentlyContinue"
    Invoke-WebRequest -UseBasicParsing "$base/$image" -OutFile $img
    if ((Get-FileHash $img -Algorithm SHA256).Hash -ne $want.ToUpper()) {
        Remove-Item $img
        throw "SHA256 of the download does not match SHA256SUMS."
    }
}

# --- convert to VHDX ---------------------------------------------------------
$qemu = (Get-Command qemu-img.exe -ErrorAction SilentlyContinue).Source
if (-not $qemu -and (Test-Path "C:\Program Files\qemu\qemu-img.exe")) { $qemu = "C:\Program Files\qemu\qemu-img.exe" }
Write-Host "Converting to VHDX ..."
if ($qemu) {
    & $qemu convert -p -f qcow2 -O vhdx -o subformat=dynamic $img $disk
} else {
    $wimg = (wsl.exe -d $WslDistro -- wslpath -a ($img -replace '\\', '/')).Trim()
    $wdisk = (wsl.exe -d $WslDistro -- wslpath -a ($disk -replace '\\', '/')).Trim()
    wsl.exe -d $WslDistro -- sh -c "command -v qemu-img >/dev/null"
    if ($LASTEXITCODE -ne 0) {
        throw "qemu-img not found. Install it in WSL ($WslDistro): sudo apt install qemu-utils"
    }
    wsl.exe -d $WslDistro -- qemu-img convert -p -f qcow2 -O vhdx -o subformat=dynamic $wimg $wdisk
}
if ($LASTEXITCODE -ne 0 -or -not (Test-Path $disk)) { throw "qemu-img failed." }
Resize-VHD -Path $disk -SizeBytes $DiskSize

# --- cloud-init seed (a FAT disk labelled CIDATA) -----------------------------
$dnsList = ($Dns | ForEach-Object { "$_" }) -join ", "
$metaData = @"
instance-id: $Name-$(Get-Date -Format yyyyMMddHHmmss)
local-hostname: $Name
"@
$networkConfig = @"
version: 2
ethernets:
  lan:
    match:
      driver: hv_netvsc
    set-name: eth0
    dhcp4: false
    addresses: [$Address]
    routes:
      - to: default
        via: $Gateway
    nameservers:
      addresses: [$dnsList]
"@
$userData = @"
#cloud-config
hostname: $Name
ssh_pwauth: false
disable_root: true
users:
  - name: $AdminUser
    groups: [sudo]
    shell: /bin/bash
    sudo: "ALL=(ALL) NOPASSWD:ALL"
    lock_passwd: true
    ssh_authorized_keys:
      - $key
package_update: true
package_upgrade: true
packages: [ufw, unattended-upgrades, sqlite3]
runcmd:
  - [sh, -c, "apt-get install -y linux-cloud-tools-`$(uname -r) linux-cloud-tools-common || true"]
  - [ufw, default, deny, incoming]
  - [ufw, default, allow, outgoing]
  - [ufw, allow, from, "$SshLan", to, any, port, "22", proto, tcp]
  - [ufw, allow, "6465/udp"]
  - [ufw, --force, enable]
final_message: "relay VM ready after `$UPTIME seconds"
"@

New-VHD -Path $seed -SizeBytes 64MB -Dynamic | Out-Null
$vol = Mount-VHD -Path $seed -Passthru | Initialize-Disk -PartitionStyle MBR -PassThru |
       New-Partition -UseMaximumSize -AssignDriveLetter |
       Format-Volume -FileSystem FAT -NewFileSystemLabel CIDATA -Confirm:$false
try {
    $root = "$($vol.DriveLetter):\"
    $utf8 = New-Object System.Text.UTF8Encoding $false
    foreach ($f in @(@("meta-data", $metaData), @("user-data", $userData), @("network-config", $networkConfig))) {
        [IO.File]::WriteAllText((Join-Path $root $f[0]), ($f[1] -replace "`r`n", "`n") + "`n", $utf8)
    }
} finally {
    Dismount-VHD -Path $seed
}

# --- VM ---------------------------------------------------------------------
$vm = New-VM -Name $Name -Generation 2 -MemoryStartupBytes $Memory -VHDPath $disk `
             -SwitchName $Switch -Path $Path
Set-VMMemory -VM $vm -DynamicMemoryEnabled $false
Set-VMProcessor -VM $vm -Count $Cpus
Set-VMFirmware -VM $vm -EnableSecureBoot On -SecureBootTemplate MicrosoftUEFICertificateAuthority
Add-VMHardDiskDrive -VM $vm -Path $seed
Set-VM -VM $vm -AutomaticStartAction Start -AutomaticStartDelay 30 -AutomaticStopAction ShutDown `
       -AutomaticCheckpointsEnabled $false -CheckpointType Production
Enable-VMIntegrationService -VM $vm -Name "Guest Service Interface"
Start-VM -VM $vm

$mac = (Get-VMNetworkAdapter -VM $vm).MacAddress -replace '(..)(?!$)', '$1:'
Write-Host "Started '$Name' (MAC $mac). Waiting for SSH on $ip ..."
$deadline = (Get-Date).AddMinutes(10)
while ((Get-Date) -lt $deadline) {
    $c = New-Object Net.Sockets.TcpClient
    try { if ($c.ConnectAsync($ip, 22).Wait(2000) -and $c.Connected) { break } } catch {} finally { $c.Dispose() }
    Start-Sleep 5
}
if ((Get-Date) -ge $deadline) {
    Write-Warning "No SSH on $ip after 10 minutes. Look at the console: vmconnect localhost $Name"
} else {
    Write-Host "SSH is up. cloud-init may still be upgrading packages for a few minutes."
    Write-Host "Next, in a normal (not elevated) PowerShell:  .\deploy\push.ps1"
}
