[CmdletBinding()]
param([string]$Coordinator, [string]$Kit = "$PSScriptRoot\deploy", [switch]$AutoLogon,
      [switch]$SmokeOnly, [string]$Cnext, [string]$InstallRoot = "$env:LOCALAPPDATA\CATIA-Dataset-Farm")
$ErrorActionPreference = "Stop"
function Check-Native([string]$Action) {
    if ($LASTEXITCODE -ne 0) { throw "$Action failed with exit code $LASTEXITCODE" }
}
if (-not [Environment]::UserInteractive -or [Diagnostics.Process]::GetCurrentProcess().SessionId -eq 0) {
    throw "Run in the dedicated user's interactive desktop."
}
$taskName = 'CATIA Dataset Farm'
if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue | Where-Object State -eq 'Running') {
    throw 'Agent is running. Pause and drain this computer before reinstalling.'
}
$env:PYTHONUTF8 = '1'
$OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$py = Get-Command py.exe -ErrorAction SilentlyContinue
if ($py) { & py -3.12 -c "import sys;print(sys.executable)" 2>$null; $found = $LASTEXITCODE -eq 0 } else { $found = $false }
if (-not $found) {
    & winget install --id Python.Python.3.12 --exact --scope user --silent --accept-package-agreements --accept-source-agreements
    Check-Native 'Python installation'
}
$python = "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe"
if (-not (Test-Path $python)) { $python = (& py -3.12 -c "import sys;print(sys.executable)").Trim(); Check-Native 'Python discovery' }
$base = Join-Path $InstallRoot 'versions\0'
New-Item -Force -ItemType Directory $base | Out-Null
Copy-Item "$PSScriptRoot\farm" "$base\" -Force -Recurse
Copy-Item "$Kit\launch.py" $InstallRoot -Force
$venv = Join-Path $InstallRoot 'venv'
& $python -m venv $venv
Check-Native 'Virtual environment'
$exe = "$venv\Scripts\python.exe"
& $exe -m pip install --disable-pip-version-check -r "$PSScriptRoot\requirements-worker.txt"
Check-Native 'Worker dependencies'
$cfg = @{ name = $env:COMPUTERNAME; sessions_per_host = 1; timeout_seconds = 120; recycle_after = 300;
    heartbeat_seconds = 30; batch = 1; max_rss_mb = 8192; spool = "$InstallRoot\spool" }
$kitFile = "$Kit\enrollment.json"
if (Test-Path $kitFile) {
    $kitConfig = Get-Content -Raw $kitFile | ConvertFrom-Json
    if ($kitConfig.worker) {
        foreach ($prop in $kitConfig.worker.PSObject.Properties) { $cfg[$prop.Name] = $prop.Value }
    }
    if (-not $Coordinator) { $Coordinator = $kitConfig.coordinator }
}
if ($Cnext) { $cfg.cnext = $Cnext }
$testConfig = Join-Path $InstallRoot 'smoke-config.json'
$cfg | ConvertTo-Json -Depth 9 | Set-Content -Encoding UTF8 $testConfig
Push-Location $base
try {
    & $exe -m farm.smoke "$InstallRoot\smoke-$([guid]::NewGuid())" --config $testConfig
    Check-Native 'CATIA cube / drawing / relocation test'
} finally { Pop-Location }
if ($SmokeOnly) { return }
if (-not $Coordinator) { $Coordinator = Read-Host 'Coordinator HTTPS address' }
if (([uri]$Coordinator).Scheme -ne 'https') { throw 'HTTPS is required' }
$cfg.coordinator = $Coordinator.TrimEnd('/')
$clientCA = "$Kit\farm-ca.crt"
if (Test-Path $clientCA) {
    Copy-Item $clientCA "$InstallRoot\farm-ca.crt" -Force
    $cfg.ca_file = "$InstallRoot\farm-ca.crt"
}
if (Test-Path "$Kit\update-public.key") { $cfg.update_public_key = (Get-Content -Raw "$Kit\update-public.key").Trim() }
if (-not $kitConfig.enroll_secret) { throw "Operator enrollment.json missing in $Kit" }
# Use Python's scoped CA file. No global change to the Windows certificate store.
$cfg.enroll_secret = $kitConfig.enroll_secret
$cfg | ConvertTo-Json -Depth 9 | & $exe -c @'
import json, sys, pathlib, httpx
cfg=json.load(sys.stdin)
with httpx.Client(verify=cfg.get("ca_file") or True,timeout=20) as client:
    r=client.post(cfg["coordinator"]+"/enroll",json={"name":cfg["name"]},headers={"Authorization":"Bearer "+cfg.pop("enroll_secret")})
    r.raise_for_status()
cfg["key"]=r.json()["key"]
p=pathlib.Path(sys.argv[1])
tmp=p.with_suffix(".new")
tmp.write_text(json.dumps(cfg),encoding="utf8")
tmp.replace(p)
'@ "$InstallRoot\worker.json"
Check-Native 'Enrollment'
$identity=[Security.Principal.WindowsIdentity]::GetCurrent().Name
if ($AutoLogon) {
    $user = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principalCheck = [Security.Principal.WindowsPrincipal]$user
    if ($principalCheck.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Start the worker installer from the non-elevated desktop of the dedicated non-admin account.'
    }
    $helper = (Resolve-Path "$Kit\autologon.ps1").Path
    $argsText = '-NoProfile -File "' + $helper + '" -ExpectedAccount "' + $identity + '"'
    $result = Start-Process -FilePath (Get-Process -Id $PID).Path -ArgumentList $argsText -Verb RunAs -Wait -PassThru
    if ($result.ExitCode -ne 0) { throw 'Optional privileged autologon setup failed.' }
}
$trigger=New-ScheduledTaskTrigger -AtLogOn -User $identity
$principal=New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
$action=New-ScheduledTaskAction -Execute $exe -Argument ('"'+$InstallRoot+'\launch.py"') -WorkingDirectory $InstallRoot
$settings=New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 100 -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable
Register-ScheduledTask -TaskName $taskName -Trigger $trigger -Principal $principal -Action $action -Settings $settings -Force | Out-Null
Start-ScheduledTask $taskName
Write-Host "Smoke test passed. Task registered for $identity. Panel: $Coordinator"
