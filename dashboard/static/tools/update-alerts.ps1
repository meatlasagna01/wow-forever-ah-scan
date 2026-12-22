<#
  Installs the Forever AH Alerts addon and keeps today's flip targets fresh in its folder.

  Setup: run install-alerts.bat once (or: powershell -ExecutionPolicy Bypass -File update-alerts.ps1 -Install).
  It finds your WoW Forever folder, installs the addon and adds a scheduled task that downloads
  new targets every 15 minutes and at logon. No token or password needed: the targets come from
  the dashboard site. The game reads them at login or when you type /reload.

  Files kept in %APPDATA%\wow-ah-alerts: this script, state.json, log.txt
  Remove everything: powershell -ExecutionPolicy Bypass -File update-alerts.ps1 -Uninstall
#>
param(
  [switch]$Install,
  [switch]$Uninstall,
  [string]$WowPath = "",
  [string]$Site = "https://wow-ah-dashboard.pages.dev"  # change for testing only
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"   # the progress bar makes downloads very slow
$Name = "ForeverAHAlerts"
$TaskName = "WoW AH alerts update"
$Dir = Join-Path $env:APPDATA "wow-ah-alerts"
$StateFile = Join-Path $Dir "state.json"
$LogFile = Join-Path $Dir "log.txt"
New-Item -ItemType Directory -Force -Path $Dir | Out-Null
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

function Log($msg) {
  $line = "{0:yyyy-MM-dd HH:mm:ss}  {1}" -f (Get-Date), $msg
  Write-Host $line
  Add-Content -Path $LogFile -Value $line
  $all = @(Get-Content $LogFile)
  if ($all.Count -gt 500) { $all | Select-Object -Last 300 | Set-Content $LogFile }
}

function Get-State {
  if (Test-Path $StateFile) { return Get-Content $StateFile -Raw | ConvertFrom-Json }
  return [pscustomobject]@{ game = ""; version = "" }
}

function Save-State($s) { $s | ConvertTo-Json | Set-Content $StateFile }

# The _forever_ folder inside World of Warcraft.
function Find-Game([string]$hint) {
  $roots = @()
  if ($hint) { $roots += $hint.Trim('"', ' ').TrimEnd('\') }
  # The Auctionator uploader already knows where the game is.
  $up = Join-Path $env:APPDATA "wow-ah-uploader\state.json"
  if (Test-Path $up) {
    $p = (Get-Content $up -Raw | ConvertFrom-Json).path
    if ($p -match '^(.*[\\/]_forever_)[\\/]') { $roots += $Matches[1] }
  }
  foreach ($key in "HKLM:\SOFTWARE\WOW6432Node\Blizzard Entertainment\World of Warcraft",
                   "HKLM:\SOFTWARE\Blizzard Entertainment\World of Warcraft") {
    try {
      $p = (Get-ItemProperty -Path $key -ErrorAction Stop).InstallPath
      if ($p) { $roots += $p.TrimEnd('\'); $roots += (Split-Path ($p.TrimEnd('\')) -Parent) }
    } catch {}
  }
  foreach ($drive in (Get-PSDrive -PSProvider FileSystem | Where-Object { $_.Free -ne $null })) {
    foreach ($sub in "Program Files (x86)\World of Warcraft", "Program Files\World of Warcraft",
                     "World of Warcraft", "Games\World of Warcraft", "Blizzard\World of Warcraft") {
      $roots += (Join-Path $drive.Root $sub)
    }
  }
  foreach ($r in ($roots | Where-Object { $_ } | Select-Object -Unique)) {
    if ((Split-Path $r -Leaf) -eq "_forever_" -and (Test-Path $r)) { return $r }
    $f = Join-Path $r "_forever_"
    if (Test-Path $f) { return $f }
  }
  return $null
}

function Get-SiteFile([string]$file, [string]$to) {
  $stamp = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
  Invoke-WebRequest -UseBasicParsing -Uri "$Site/addon/${file}?t=$stamp" -OutFile $to -TimeoutSec 60
}

function Update-Addon($state) {
  $addons = Join-Path (Join-Path $state.game "Interface") "AddOns"
  $dest = Join-Path $addons $Name
  $tmp = Join-Path $Dir "download"
  if (Test-Path $tmp) { Remove-Item -Recurse -Force $tmp }
  New-Item -ItemType Directory -Force -Path $tmp | Out-Null
  try {
    $vfile = Join-Path $tmp "version.txt"
    Get-SiteFile "version.txt" $vfile
    $version = (Get-Content $vfile -Raw).Trim()
    if ($version -notmatch '^\d+(\.\d+)+$') { throw "The site didn't return an addon version. Is the dashboard up to date?" }
    if ($version -ne $state.version -or -not (Test-Path (Join-Path $dest "$Name.toc"))) {
      $zip = Join-Path $tmp "$Name.zip"
      Get-SiteFile "$Name.zip" $zip
      Expand-Archive -Path $zip -DestinationPath $tmp -Force
      if (-not (Test-Path (Join-Path (Join-Path $tmp $Name) "$Name.toc"))) { throw "The downloaded addon is incomplete." }
      New-Item -ItemType Directory -Force -Path $dest | Out-Null
      Copy-Item -Path (Join-Path (Join-Path $tmp $Name) "*") -Destination $dest -Recurse -Force
      $state.version = $version
      Save-State $state
      Log "Installed addon version $version in $dest"
    }
    $new = Join-Path $tmp "Targets.lua"
    Get-SiteFile "Targets.lua" $new
    $text = [IO.File]::ReadAllText($new)
    # Never replace good targets with an error page or half a file.
    if ($text -notmatch '(?m)^ForeverAHAlerts_Targets = \{ format = 1,' -or $text.TrimEnd() -notmatch '\} \}$') {
      throw "The downloaded targets file is incomplete."
    }
    $cur = Join-Path $dest "Targets.lua"
    if (-not (Test-Path $cur) -or [IO.File]::ReadAllText($cur) -ne $text) {
      Copy-Item -Path $new -Destination $cur -Force
      Log ("Updated targets: {0} items" -f ([regex]::Matches($text, '(?m)^  \{ id = ')).Count)
    }
  } finally {
    Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
  }
}

if ($Uninstall) {
  Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
  $game = (Get-State).game
  if ($game) {
    Remove-Item -Recurse -Force (Join-Path (Join-Path (Join-Path $game "Interface") "AddOns") $Name) -ErrorAction SilentlyContinue
  }
  Remove-Item -Recurse -Force $Dir -ErrorAction SilentlyContinue
  Write-Host "Removed the scheduled task and the addon."
  exit 0
}

try {
  $state = Get-State
  if ($WowPath -or -not $state.game -or -not (Test-Path $state.game)) {
    $game = Find-Game $WowPath
    if (-not $game -and $Install) {
      $game = Find-Game (Read-Host "Couldn't find WoW Forever. Paste your World of Warcraft folder (e.g. C:\Program Files (x86)\World of Warcraft)")
    }
    if (-not $game) { throw "No _forever_ folder found. Run install-alerts.bat again and paste your World of Warcraft folder." }
    $state.game = $game
    Save-State $state
    Log "Found $game"
  }
  Update-Addon $state

  if ($Install) {
    # Run from a copy, so the downloaded files can be deleted.
    $self = Join-Path $Dir "update-alerts.ps1"
    if ($PSCommandPath -ne $self) { Copy-Item -Path $PSCommandPath -Destination $self -Force }
    # Started through wscript.exe so that no window flashes.
    $vbs = Join-Path $Dir "run-hidden.vbs"
    $cmd = "powershell.exe -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File ""$self"""
    Set-Content -Path $vbs -Encoding Unicode -Value @(
      'Set sh = CreateObject("WScript.Shell")',
      ('sh.Run "' + $cmd.Replace('"', '""') + '", 0, False')
    )
    $action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument "`"$vbs`""
    $every = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 15) `
      -RepetitionDuration (New-TimeSpan -Days 3650)
    $logon = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
      -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger @($every, $logon) -Settings $settings `
      -Description "Downloads today's flip targets for the Forever AH Alerts addon." -Force | Out-Null
    Log "Scheduled task '$TaskName' added (every 15 minutes and at logon)."
    Write-Host "`nDone. If WoW is open, restart it so it sees the new addon. After that, /reload picks up new targets."
  }
} catch {
  Log "ERROR: $($_.Exception.Message)"
  exit 1
}
