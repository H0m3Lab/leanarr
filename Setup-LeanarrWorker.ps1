<#
.SYNOPSIS
  Installs the Leanarr remote worker on a Windows PC (by H0m3Lab): GPU worker, CPU worker or 4K worker (-Kind).

.DESCRIPTION
  Run once in an ELEVATED PowerShell (Run as administrator):
      powershell -ExecutionPolicy Bypass -File .\Setup-LeanarrWorker.ps1 -Server <https address> -Token <worker token>
  The /worker-setup page of the Leanarr server shows the full command.

  What it does:
    1. Checks for an NVIDIA GPU (nvidia-smi); GPU worker only.
    2. Installs Python 3.12 with winget if it's missing.
    3. Downloads ffmpeg (gyan.dev "release essentials" build, has NVENC; 4K worker: BtbN build, has libvmaf) and checks
       its SHA-256.
    4. Downloads the worker program of the server's version from GitHub (HTTPS) and tests that ffmpeg can use NVENC.
    5. Creates the scheduled task "Leanarr Worker": runs as LOCAL SERVICE (a low-rights Windows account, not an
       administrator) at startup (no login needed) and restarts if it stops. At each start it asks the server which
       version it runs and, if that is newer, fetches exactly that release from GitHub (HTTPS). The connection to the
       Leanarr server may be plain HTTP, so it may only name a version number; it never supplies code.

  Everything lives in C:\LeanarrWorker (log: C:\LeanarrWorker\logs\worker.log). The worker can write only to
  app\ (its own program, for updates), work*\ and logs\; ffmpeg and the runner (which holds the key) are read-only
  for it. Running this script again upgrades an older install (SYSTEM task, updates from the server) in place.
  The worker only talks to the Leanarr server: it downloads one video at a time, encodes it on the
  GPU and uploads the result. It never touches the media library or any network share.
  When jobs run is set on the Leanarr settings page ("Remote worker hours").

  Not trusted: the server's version answer, the parameters (they end up in a script file) and an install folder that
  was there before. This script has no automated tests: its safety checks are (untested).

  Remove:  Unregister-ScheduledTask -TaskName "Leanarr Worker" -Confirm:$false ; Remove-Item C:\LeanarrWorker -Recurse
#>
param(
    [Parameter(Mandatory)] [string]$Token,
    [Parameter(Mandatory)] [string]$Server,   # e.g. https://leanarr.example.lan (the /worker-setup page fills it in)
    [ValidateSet('nvenc', 'x265', 'uhd')] [string]$Kind = 'nvenc',   # uhd = 4K worker (x265 + VMAF, no GPU needed)
    [string]$Dir     = 'C:\LeanarrWorker',
    [string]$Source  = 'https://raw.githubusercontent.com/H0m3Lab/leanarr',  # where the worker program comes from
    [switch]$AllowHttp   # accept a plain http:// server: the worker key and the videos then cross the network unencrypted
)
# --- Check the parameters before anything is changed ---
# Any PowerShell error stops the script, so a half-finished step is never built upon.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$InstallerVersion = '0.9.7'   # = VERSION in leanarr.py / leanarr_worker.py (the server serves the installer of its own tag)
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
$Server = $Server.TrimEnd('/'); $Source = $Source.TrimEnd('/')
if ($Source -notmatch '^https://') { throw '-Source must be an https:// address.' }
if ($Server -notmatch '^https?://') { throw '-Server must be an http:// or https:// address.' }
$httpArg = @()
if ($Server -match '^http://') {
    if (-not $AllowHttp) {
        throw ('-Server is plain http://: the worker key and the videos would cross the network unencrypted. ' +
               "Use the server's https:// address (behind a reverse proxy), or add -AllowHttp to accept that risk.")
    }
    Write-Warning 'Plain http:// server: the worker key and the videos cross the network unencrypted (-AllowHttp).'
    $httpArg = @('--allow-http')
}
# these values are written into the runner script below: a quote or $ could add commands to it
foreach ($v in @($Server, $Source, $Token, $Dir)) {
    if ($v -match "['`"``$]") { throw "Quotes, backticks and `$ are not allowed in -Server, -Source, -Token or -Dir." }
}

if (-not ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Please run this in PowerShell opened with "Run as administrator".'
}
# --- Folder and rights ---
# a 4K worker runs next to a GPU worker on the same PC: own task, work folder, log and name
$sfx      = if ($Kind -eq 'uhd') { '-4k' } else { '' }
$TaskName = if ($Kind -eq 'uhd') { 'Leanarr 4K Worker' } else { 'Leanarr Worker' }
$Work     = "$Dir\work$sfx"
$LogFile  = "$Dir\logs\worker$sfx.log"
$Name     = if ($Kind -eq 'uhd') { "$env:COMPUTERNAME-4K" } else { $env:COMPUTERNAME }
# An existing folder counts as ours only if an earlier run locked it down: it does not inherit C:\'s rights, it is owned
# by Administrators or SYSTEM, and nobody else may write to it. A folder made any other way (by default every signed-in
# user may create and change folders under C:\) could hold a planted ffmpeg.exe or worker that this ELEVATED script
# would run, so everything runnable in it is deleted and downloaded fresh below.
function Test-WorkerDirTrusted {
    if (-not (Test-Path $Dir)) { return $false }
    $acl = Get-Acl $Dir
    $admins = @('S-1-5-18', 'S-1-5-32-544')
    if (-not $acl.AreAccessRulesProtected) { return $false }
    if ($acl.GetOwner([Security.Principal.SecurityIdentifier]).Value -notin $admins) { return $false }
    $write = [Security.AccessControl.FileSystemRights]'WriteData, AppendData, WriteAttributes, WriteExtendedAttributes, Delete, DeleteSubdirectoriesAndFiles, ChangePermissions, TakeOwnership'
    foreach ($r in $acl.Access) {
        $sid = $r.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value
        if ($r.AccessControlType -eq 'Allow' -and ($r.FileSystemRights -band $write) -and $sid -notin $admins) { return $false }
    }
    return $true
}
$trusted = Test-WorkerDirTrusted
New-Item -ItemType Directory -Force -Path $Dir, $Work, "$Dir\app", "$Dir\logs" | Out-Null
# an older install runs as SYSTEM and holds its files open: stop it first (it is re-created below)
if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) { Stop-ScheduledTask -TaskName $TaskName }

# Rights: SYSTEM + Administrators full; LOCAL SERVICE (S-1-5-19) read + run everywhere (incl. run*.ps1 with the key),
# write only in app\ (its program, for updates), work*\ and logs\. ffmpeg stays read-only for it: this script runs
# ffmpeg as administrator. Only the top folder holds explicit rights; everything below INHERITS them (icacls /reset),
# because "/inheritance:r ... /T" leaves every file with an empty permission list that nobody can read (0.7.2 bug).
# Leftovers of an older install are owned by SYSTEM, so Administrators take them over first.
function Set-WorkerRights {
    takeown /A /R /F $Dir 2>&1 | Out-Null
    # a NEW permission list replaces the old one whole (icacls /grant:r would keep extra entries someone added)
    $acl = New-Object Security.AccessControl.DirectorySecurity
    $acl.SetAccessRuleProtection($true, $false)
    $acl.SetOwner([Security.Principal.SecurityIdentifier]'S-1-5-32-544')
    foreach ($g in @(@('S-1-5-18', 'FullControl'), @('S-1-5-32-544', 'FullControl'), @('S-1-5-19', 'ReadAndExecute'))) {
        $acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule([Security.Principal.SecurityIdentifier]$g[0], $g[1],
            'ContainerInherit, ObjectInherit', 'None', 'Allow')))
    }
    Set-Acl -Path $Dir -AclObject $acl
    icacls "$Dir\*" /reset /T /C /Q | Out-Null
    foreach ($w in @(Get-ChildItem $Dir -Directory | Where-Object { $_.Name -eq 'app' -or $_.Name -eq 'logs' -or $_.Name -like 'work*' })) {
        icacls $w.FullName /grant '*S-1-5-19:(OI)(CI)M' /C /Q | Out-Null
    }
}
# repair first, so an install broken by 0.7.2 (unreadable ffmpeg/python files) can run its checks below
Set-WorkerRights
if (-not $trusted) {
    # now only administrators can write here: drop anything that could have been planted before
    Write-Host "$Dir was not locked down yet: ffmpeg and the worker program are downloaded fresh."
    $other = if ($Kind -eq 'uhd') { 'Leanarr Worker' } else { 'Leanarr 4K Worker' }
    if (Get-ScheduledTask -TaskName $other -ErrorAction SilentlyContinue) {
        Stop-ScheduledTask -TaskName $other   # its files are removed too: it is set up again by its own command
        Write-Warning "Run the /worker-setup command for '$other' too: its files are downloaded fresh as well."
    }
    foreach ($p in @("$Dir\ffmpeg", "$Dir\ffmpeg-uhd", "$Dir\ffmpeg.zip", "$Dir\ffmpeg-uhd.zip", "$Dir\ffmpeg-tmp", "$Dir\ffmpeg-uhd-tmp",
                     "$Dir\leanarr_worker.py", "$Dir\run.ps1", "$Dir\run-4k.ps1")) {
        if (Test-Path $p) { Remove-Item $p -Recurse -Force }
    }
    Get-ChildItem "$Dir\app" -Force | Remove-Item -Recurse -Force
}
if ($Kind -eq 'uhd') {
    $free = (Get-PSDrive ($Dir.Substring(0, 1))).Free / 1GB
    Write-Host ("Free space on {0}: {1:N0} GB (a 4K movie needs up to ~2x its size while it is worked on)" -f $Dir.Substring(0, 2), $free)
    if ($free -lt 150) { Write-Warning 'Less than 150 GB free: big 4K remuxes will be refused until there is more room.' }
}

# --- Tools: GPU driver, Python, ffmpeg ---
# 1. GPU
if ($Kind -eq 'nvenc') {
    $smi = Get-Command nvidia-smi -ErrorAction SilentlyContinue
    if (-not $smi) { throw 'nvidia-smi not found: is the NVIDIA driver installed?' }
    Write-Host ("GPU: " + ((& nvidia-smi --query-gpu=name,driver_version --format=csv,noheader) -join ', '))
}

# 2. Python
function Find-Python {
    foreach ($c in @("$env:ProgramFiles\Python312\python.exe", "$env:ProgramFiles\Python313\python.exe")) {
        if (Test-Path $c) { return $c }
    }
    # LOCAL SERVICE cannot read a per-user install (C:\Users\...): only a machine-wide Python will do
    $py = Get-Command python.exe -ErrorAction SilentlyContinue |
          Where-Object { $_.Source -notmatch 'WindowsApps' -and $_.Source -notlike "$env:SystemDrive\Users\*" } |
          Select-Object -First 1
    if ($py) { return $py.Source }
    return $null
}
$python = Find-Python
if (-not $python) {
    Write-Host 'Installing Python 3.12 (winget)...'
    winget install --id Python.Python.3.12 -e --scope machine --silent --accept-package-agreements --accept-source-agreements | Out-Host
    $python = Find-Python
    if (-not $python) { throw 'Python install failed; install Python 3.12 manually and run this again.' }
}
Write-Host "Python: $python"

# The checksum comes from the same site as the file: it catches a broken download, not a hacked site.
# An ffmpeg that is already there (in a folder this script trusts) is kept, not updated.
# 3. ffmpeg (verified download)
$ffmpeg = "$Dir\ffmpeg\bin\ffmpeg.exe"
if ($Kind -eq 'uhd') {
    # 4K worker: BtbN's GPL build (libx265 + libvmaf with the 4K model built in), checksum from the same release
    $ffmpeg = "$Dir\ffmpeg-uhd\bin\ffmpeg.exe"
    if (-not (Test-Path $ffmpeg)) {
        $rel  = 'https://github.com/BtbN/FFmpeg-Builds/releases/download/latest'
        $file = 'ffmpeg-n8.1-latest-win64-gpl-8.1.zip'
        Write-Host "Downloading ffmpeg ($rel/$file)..."
        Invoke-WebRequest "$rel/$file" -OutFile "$Dir\ffmpeg-uhd.zip" -UseBasicParsing
        $sums = (Invoke-WebRequest "$rel/checksums.sha256" -UseBasicParsing).Content
        if ($sums -is [byte[]]) { $sums = [Text.Encoding]::UTF8.GetString($sums) }   # GitHub serves it as binary
        $line = ($sums -split "`n") | Where-Object { $_ -match [regex]::Escape($file) } | Select-Object -First 1
        if (-not $line) { Remove-Item "$Dir\ffmpeg-uhd.zip"; throw "no checksum for $file" }
        $want = ($line.Trim() -split '\s+')[0].ToLower()
        $got = (Get-FileHash "$Dir\ffmpeg-uhd.zip" -Algorithm SHA256).Hash.ToLower()
        if ($got -ne $want) { Remove-Item "$Dir\ffmpeg-uhd.zip"; throw "ffmpeg checksum mismatch ($got vs $want)" }
        Expand-Archive "$Dir\ffmpeg-uhd.zip" "$Dir\ffmpeg-uhd-tmp" -Force
        $inner = Get-ChildItem "$Dir\ffmpeg-uhd-tmp" -Directory | Select-Object -First 1
        if (Test-Path "$Dir\ffmpeg-uhd") { Remove-Item "$Dir\ffmpeg-uhd" -Recurse -Force }
        Move-Item $inner.FullName "$Dir\ffmpeg-uhd"
        Remove-Item "$Dir\ffmpeg-uhd-tmp", "$Dir\ffmpeg-uhd.zip" -Recurse -Force
    }
}
if (-not (Test-Path $ffmpeg)) {
    $base = 'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip'
    Write-Host "Downloading ffmpeg ($base)..."
    Invoke-WebRequest $base -OutFile "$Dir\ffmpeg.zip" -UseBasicParsing
    $want = ((Invoke-WebRequest "$base.sha256" -UseBasicParsing).Content -split '\s+')[0].Trim().ToLower()
    $got = (Get-FileHash "$Dir\ffmpeg.zip" -Algorithm SHA256).Hash.ToLower()
    if ($got -ne $want) { Remove-Item "$Dir\ffmpeg.zip"; throw "ffmpeg checksum mismatch ($got vs $want)" }
    Expand-Archive "$Dir\ffmpeg.zip" "$Dir\ffmpeg-tmp" -Force
    $inner = Get-ChildItem "$Dir\ffmpeg-tmp" -Directory | Select-Object -First 1
    if (Test-Path "$Dir\ffmpeg") { Remove-Item "$Dir\ffmpeg" -Recurse -Force }
    Move-Item $inner.FullName "$Dir\ffmpeg"
    Remove-Item "$Dir\ffmpeg-tmp", "$Dir\ffmpeg.zip" -Recurse -Force
}
Write-Host ("ffmpeg: " + ((& $ffmpeg -hide_banner -version)[0]))
if ($Kind -eq 'nvenc' -and -not ((& $ffmpeg -hide_banner -encoders) -match 'hevc_nvenc')) {
    throw 'This ffmpeg build has no hevc_nvenc encoder.'
}

# --- Worker program ---
# 4. worker program: the release on GitHub (HTTPS) that matches the server's version, + a real NVENC test
#    The server (plain HTTP) only names the version; a reply that is not a plain version number is refused.
try { $ver = ([string](Invoke-RestMethod "$Server/version" -TimeoutSec 15)).Trim() } catch { $ver = '' }
if ($ver -notmatch '^[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}$') {
    throw "The Leanarr server at $Server did not report its version (needs Leanarr 0.7.2 or newer, and the right address)."
}
# never install a worker older than this installer (a forged answer could otherwise pick an old release with known holes)
if ([version]$ver -lt [version]$InstallerVersion) {
    throw "The Leanarr server reports version $ver, older than this installer ($InstallerVersion). Update the server first."
}
# admin-only copy for the tests below; the task's own copy goes to app\ (which the worker may update)
Invoke-WebRequest "$Source/v$ver/leanarr_worker.py" -OutFile "$Dir\leanarr_worker.py" -UseBasicParsing
if (-not (Select-String -Path "$Dir\leanarr_worker.py" -SimpleMatch "VERSION = `"$ver`"" -Quiet)) {
    Remove-Item "$Dir\leanarr_worker.py" -Force
    throw "The worker from $Source/v$ver is not version $ver."
}
Write-Host "Worker $ver downloaded from $Source"
# The tests run as administrator, so their files go to a fresh folder only administrators can write to, not to work*\
# (LOCAL SERVICE may write there and could have left a link in the way).
$Test = "$Dir\selftest"
if (Test-Path $Test) { Remove-Item $Test -Recurse -Force }
New-Item -ItemType Directory $Test | Out-Null
if ($Kind -eq 'uhd') {
    # the same check the worker runs at every start: an x265 encode + a VMAF measurement with the 4K model
    $env:LEANARR_WORKER_TOKEN = $Token   # never on a command line (other programs can read those)
    & $python -I "$Dir\leanarr_worker.py" --server $Server @httpArg --kind uhd --ffmpeg $ffmpeg --work-dir $Test --selftest
    Remove-Item Env:LEANARR_WORKER_TOKEN
    if ($LASTEXITCODE -ne 0) { throw '4K self-test failed (see the message above).' }
    $cpu = Get-CimInstance Win32_Processor | Select-Object -First 1
    Write-Host ("CPU: {0} ({1} cores / {2} threads)" -f $cpu.Name.Trim(), $cpu.NumberOfCores, $cpu.NumberOfLogicalProcessors)
}
if ($Kind -eq 'nvenc') {
    & $ffmpeg -hide_banner -loglevel error -f lavfi -i testsrc2=size=1920x1080:rate=24 -t 2 -c:v hevc_nvenc -preset p7 -cq 24 -y "$Test\nvenc-test.mkv"
    if ($LASTEXITCODE -ne 0) { throw 'NVENC test encode failed (driver too old or GPU busy?).' }
    Write-Host 'NVENC test encode: OK'
}

Remove-Item $Test -Recurse -Force

# --- Runner and scheduled task ---
# 5. runner + scheduled task (LOCAL SERVICE)
Copy-Item "$Dir\leanarr_worker.py" "$Dir\app\leanarr_worker.py" -Force
$runner = @'
# Leanarr worker runner (written by Setup-LeanarrWorker.ps1; runs as LOCAL SERVICE, not SYSTEM).
# Updates come only from the GitHub release (HTTPS) matching the version the server reports. The server speaks
# plain HTTP, so its answer may only be a version number like 1.2.3; it can never supply code.
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
$ProgressPreference = 'SilentlyContinue'
$py = '__DIR__\app\leanarr_worker.py'
try {
    $want = ([string](Invoke-RestMethod '__SERVER__/version' -TimeoutSec 15)).Trim()
    $have = ''
    $m = Select-String -Path $py -Pattern '^VERSION = "([0-9.]+)"' | Select-Object -First 1
    if ($m) { $have = $m.Matches[0].Groups[1].Value }
    # only ever newer: a forged answer must not move the worker back to an old release with known holes
    if ($want -match '^[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}$' -and ($have -notmatch '^[0-9.]+$' -or [version]$want -gt [version]$have)) {
        Invoke-WebRequest "__SOURCE__/v$want/leanarr_worker.py" -OutFile "$py.new" -UseBasicParsing -TimeoutSec 60
        if (Select-String -Path "$py.new" -SimpleMatch "VERSION = `"$want`"" -Quiet) { Move-Item "$py.new" $py -Force }
        else { Remove-Item "$py.new" -Force }
    }
} catch { }
# the key goes to the worker in its environment, never on its command line (other programs can read those)
$env:LEANARR_WORKER_TOKEN = '__TOKEN__'
& '__PYTHON__' $py --server '__SERVER__' __HTTPARG__--kind '__KIND__' --name '__NAME__' `
    --ffmpeg '__FFMPEG__' --work-dir '__WORK__' --log-file '__LOG__'
'@
# fill in the placeholders; a single quote in a value is doubled so it stays inside its quotes
foreach ($kv in @{ '__DIR__' = $Dir; '__SERVER__' = $Server; '__SOURCE__' = $Source; '__PYTHON__' = $python;
                   '__TOKEN__' = $Token; '__KIND__' = $Kind; '__NAME__' = $Name; '__FFMPEG__' = $ffmpeg;
                   '__WORK__' = $Work; '__LOG__' = $LogFile }.GetEnumerator()) {
    $runner = $runner.Replace($kv.Key, $kv.Value.Replace("'", "''"))
}
$runner = $runner.Replace('__HTTPARG__', $(if ($httpArg) { '--allow-http ' } else { '' }))
Set-Content -Path "$Dir\run$sfx.ps1" -Value $runner -Encoding UTF8

# again, now that every file is in place (see Set-WorkerRights above); then check LOCAL SERVICE can really read them
Set-WorkerRights
foreach ($f in @("$Dir\run$sfx.ps1", "$Dir\app\leanarr_worker.py", $ffmpeg)) {
    $ok = (Get-Acl $f).Access | Where-Object { $_.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value -eq 'S-1-5-19' -and
                                                ($_.FileSystemRights -band [Security.AccessControl.FileSystemRights]::ReadAndExecute) -eq [Security.AccessControl.FileSystemRights]::ReadAndExecute }
    if (-not $ok) { throw "LOCAL SERVICE cannot read $f; the worker would not start." }
}

# starts with Windows, no login needed; restarts 5 minutes after a failure; no time limit (encodes take hours)
$action   = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$Dir\run$sfx.ps1`""
$trigger  = New-ScheduledTaskTrigger -AtStartup
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
            -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 5) -ExecutionTimeLimit ([TimeSpan]::Zero)
$principal = New-ScheduledTaskPrincipal -UserId 'NT AUTHORITY\LOCAL SERVICE' -LogonType ServiceAccount -RunLevel Limited
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName
# give the worker a moment to start, so its first log lines can be shown
Start-Sleep 8
Write-Host ''
Write-Host "$TaskName installed and started." -ForegroundColor Green
if (Test-Path $LogFile) { Get-Content $LogFile -Tail 3 }
Write-Host "Log: $LogFile   Status page: $Server"
