# Connect this Windows computer to the CATIA farm. No keys, no admin rights, no questions.
#
#   irm https://raw.githubusercontent.com/VladimirGarmanov/catia-AI/farm/join.ps1 | iex
#
# Optional, before the command:  $FarmBoss = 'http://192.168.1.10:8765'  (if the network
# blocks broadcasts)   $FarmNoTest = $true  (skip the CATIA cube test)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$Repo = 'VladimirGarmanov/catia-AI'
$Branch = 'farm'
$Root = Join-Path $env:LOCALAPPDATA 'CATIA-Farm'
$TaskName = 'CATIA Farm'

function Say($text) { Write-Host "  * $text" -ForegroundColor DarkYellow }
function Done($text) { Write-Host "  v $text" -ForegroundColor Green }
Write-Host ''
Write-Host '  CATIA FARM - connecting this computer' -ForegroundColor DarkYellow
Write-Host ''

# 1. Stop a previous installation on this computer.
if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Say 'stopping the previous version'
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
}
Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.ExecutablePath -like "$Root*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
New-Item -ItemType Directory -Force $Root | Out-Null

# 2. Python 3.12 for this user only.
$python = Join-Path $Root 'python\python.exe'
if (-not (Test-Path $python)) {
    Say 'downloading Python 3.12'
    $installer = Join-Path $env:TEMP 'catia-farm-python.exe'
    Invoke-WebRequest 'https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe' -OutFile $installer
    Start-Process $installer -Wait -ArgumentList @('/quiet', 'InstallAllUsers=0', 'Include_launcher=0',
        'Include_test=0', 'PrependPath=0', 'Shortcuts=0', "TargetDir=$Root\python")
    Remove-Item $installer -ErrorAction SilentlyContinue
    if (-not (Test-Path $python)) { throw 'Python did not install' }
}
Done 'Python ready'

# 3. Farm code from GitHub. The boss later moves every computer to its exact version.
Say 'downloading the farm from GitHub'
$zip = Join-Path $env:TEMP 'catia-farm.zip'
Invoke-WebRequest "https://codeload.github.com/$Repo/zip/refs/heads/$Branch" -OutFile $zip
$unpack = Join-Path $env:TEMP 'catia-farm-unpack'
Remove-Item $unpack -Recurse -Force -ErrorAction SilentlyContinue
Expand-Archive $zip $unpack -Force
$top = Get-ChildItem $unpack | Select-Object -First 1
$code = Join-Path $Root 'app\initial'
Remove-Item $code -Recurse -Force -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force (Join-Path $Root 'app') | Out-Null
Move-Item $top.FullName $code
Remove-Item $zip, $unpack -Recurse -Force -ErrorAction SilentlyContinue
Copy-Item (Join-Path $code 'bootstrap.py') $Root -Force
Set-Content -Path (Join-Path $Root 'current') -Value 'initial' -NoNewline -Encoding ASCII
Done 'farm code in place'

# 4. Dependencies in a private environment.
$venv = Join-Path $Root 'venv'
if (-not (Test-Path "$venv\Scripts\python.exe")) { & $python -m venv $venv }
$py = "$venv\Scripts\python.exe"
Say 'installing dependencies (a few minutes)'
& $py -m pip install --disable-pip-version-check -q -r (Join-Path $code 'requirements-worker.txt')
if ($LASTEXITCODE -ne 0) { throw 'pip install failed' }
(Get-FileHash (Join-Path $code 'requirements-worker.txt') -Algorithm SHA256).Hash.ToLower() |
    Set-Content -NoNewline (Join-Path $venv 'requirements.sha256')
Done 'dependencies installed'

# 5. Local settings: the name of this computer and, if given, a fixed boss address.
$cfg = @{ name = $env:COMPUTERNAME }
if ($FarmBoss) { $cfg.boss = $FarmBoss }
$cfg | ConvertTo-Json | Set-Content -Encoding UTF8 (Join-Path $Root 'worker.json')

# 6. Prove CATIA works here: cube, drawing, PDF, relocation.
if (-not $FarmNoTest) {
    Say 'testing CATIA with a cube (1-3 minutes)'
    Push-Location $code
    try { & $py -m farm.smoke (Join-Path $Root "smoke-$(Get-Date -Format yyyyMMdd-HHmmss)") }
    finally { Pop-Location }
    if ($LASTEXITCODE -eq 0) { Done 'CATIA works' }
    else { Write-Host '  ! the CATIA test failed - see the text above. The farm is installed anyway.' -ForegroundColor Red }
}

# 7. Start at every logon, in a visible window, and right now.
$me = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $py -Argument ('"' + (Join-Path $Root 'bootstrap.py') + '"') -WorkingDirectory $Root
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $me
$principal = New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable -AllowStartIfOnBatteries
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName
Done "done: $env:COMPUTERNAME is connected, the farm window opens by itself"
Write-Host ''
