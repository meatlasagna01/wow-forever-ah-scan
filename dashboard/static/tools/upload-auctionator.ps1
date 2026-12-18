<#
  Uploads your Auctionator SavedVariables file to the AH scanner whenever WoW has saved a new one.

  Setup: run install-uploader.bat once (or: powershell -ExecutionPolicy Bypass -File upload-auctionator.ps1 -Install).
  It asks for a GitHub fine-grained token (this repo only; Contents and Actions: Read and write),
  stores it encrypted for your Windows user, finds Auctionator.lua, uploads it, and adds a
  scheduled task that runs this script every 15 minutes and at logon. Each run uploads only if the
  file changed since the last upload, so most runs do nothing.

  Files kept in %APPDATA%\wow-ah-uploader: token.txt (encrypted), state.json, log.txt
  Remove: powershell -ExecutionPolicy Bypass -File upload-auctionator.ps1 -Uninstall
#>
param(
  [switch]$Install,
  [switch]$Uninstall,
  [switch]$Force,
  [string]$WowPath = "",
  [string]$ApiBase = "https://api.github.com"  # for testing only
)

$ErrorActionPreference = "Stop"
$Repo = "meatlasagna01/wow-forever-ah-scan"
$Api = "$ApiBase/repos/$Repo"
$TaskName = "WoW AH Auctionator upload"
$Dir = Join-Path $env:APPDATA "wow-ah-uploader"
$TokenFile = Join-Path $Dir "token.txt"
$StateFile = Join-Path $Dir "state.json"
$LogFile = Join-Path $Dir "log.txt"
New-Item -ItemType Directory -Force -Path $Dir | Out-Null
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

function Log($msg) {
  $line = "{0:yyyy-MM-dd HH:mm:ss}  {1}" -f (Get-Date), $msg
  Write-Host $line
  Add-Content -Path $LogFile -Value $line
  # Keep the log short.
  $all = Get-Content $LogFile
  if ($all.Count -gt 500) { $all | Select-Object -Last 300 | Set-Content $LogFile }
}

function Get-State {
  if (Test-Path $StateFile) { return Get-Content $StateFile -Raw | ConvertFrom-Json }
  return [pscustomobject]@{ path = ""; uploaded = "" }
}

function Save-State($s) { $s | ConvertTo-Json | Set-Content $StateFile }

function Get-Token {
  if (-not (Test-Path $TokenFile)) { throw "No token saved yet. Run install-uploader.bat first." }
  $secure = Get-Content $TokenFile | ConvertTo-SecureString
  return [Runtime.InteropServices.Marshal]::PtrToStringBSTR([Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure))
}

function Find-AuctionatorFile([string]$hint) {
  $roots = @()
  if ($hint) { $roots += $hint }
  foreach ($key in "HKLM:\SOFTWARE\WOW6432Node\Blizzard Entertainment\World of Warcraft",
                   "HKLM:\SOFTWARE\Blizzard Entertainment\World of Warcraft") {
    try {
      $p = (Get-ItemProperty -Path $key -ErrorAction Stop).InstallPath
      if ($p) { $roots += (Split-Path ($p.TrimEnd('\')) -Parent); $roots += $p }
    } catch {}
  }
  foreach ($drive in (Get-PSDrive -PSProvider FileSystem | Where-Object { $_.Free -ne $null })) {
    foreach ($sub in "Program Files (x86)\World of Warcraft", "Program Files\World of Warcraft",
                     "World of Warcraft", "Games\World of Warcraft", "Blizzard\World of Warcraft") {
      $roots += (Join-Path $drive.Root $sub)
    }
  }
  $found = @()
  foreach ($r in ($roots | Select-Object -Unique)) {
    if (-not (Test-Path $r)) { continue }
    # <root>\_<version>_\WTF\Account\<ACCOUNT>\SavedVariables\Auctionator.lua (or the root is a version folder)
    foreach ($wtf in @((Join-Path $r "WTF")) + @(Get-ChildItem -Path $r -Directory -Filter "_*_" -ErrorAction SilentlyContinue | ForEach-Object { Join-Path $_.FullName "WTF" })) {
      $acct = Join-Path $wtf "Account"
      if (-not (Test-Path $acct)) { continue }
      $found += Get-ChildItem -Path $acct -Directory -ErrorAction SilentlyContinue | ForEach-Object {
        Get-Item (Join-Path $_.FullName "SavedVariables\Auctionator.lua") -ErrorAction SilentlyContinue }
    }
  }
  $found = $found | Where-Object { $_ } | Sort-Object LastWriteTime -Descending
  if (-not $found) { return $null }
  return $found[0].FullName
}

function Invoke-GitHub($method, $path, $body, [switch]$Allow422) {
  $headers = @{ Authorization = "Bearer $script:Token"; Accept = "application/vnd.github+json"; "X-GitHub-Api-Version" = "2022-11-28" }
  $json = if ($body) { $body | ConvertTo-Json -Depth 5 -Compress } else { $null }
  try {
    return Invoke-RestMethod -Method $method -Uri ($Api + $path) -Headers $headers -Body $json -ContentType "application/json"
  } catch {
    $code = $_.Exception.Response.StatusCode.value__
    if ($Allow422 -and $code -eq 422) { return $null }
    throw "GitHub $method $path failed (HTTP $code): $($_.Exception.Message)"
  }
}

function Send-File([string]$path) {
  $bytes = [IO.File]::ReadAllBytes($path)
  $text = [Text.Encoding]::UTF8.GetString($bytes)
  if ($text -notmatch "AUCTIONATOR_PRICE_DATABASE") { throw "$path has no Auctionator price database in it." }
  $ms = New-Object IO.MemoryStream
  $gz = New-Object IO.Compression.GZipStream($ms, [IO.Compression.CompressionMode]::Compress)
  $gz.Write($bytes, 0, $bytes.Length)
  $gz.Close()
  $packed = $ms.ToArray()
  Log ("Uploading {0} ({1:N1} MB, {2:N2} MB compressed)" -f $path, ($bytes.Length / 1MB), ($packed.Length / 1MB))
  $blob = Invoke-GitHub POST "/git/blobs" @{ content = [Convert]::ToBase64String($packed); encoding = "base64" }
  $tree = Invoke-GitHub POST "/git/trees" @{ tree = @(@{ path = "Auctionator.lua.gz"; mode = "100644"; type = "blob"; sha = $blob.sha }) }
  $stamp = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
  $commit = Invoke-GitHub POST "/git/commits" @{ message = "Auctionator upload $stamp (PC)"; tree = $tree.sha; parents = @() }
  $ref = Invoke-GitHub PATCH "/git/refs/heads/uploads" @{ sha = $commit.sha; force = $true } -Allow422
  if (-not $ref) {
    $ref = Invoke-GitHub POST "/git/refs" @{ ref = "refs/heads/uploads"; sha = $commit.sha } -Allow422
    if (-not $ref) { throw "Couldn't create the uploads branch." }
  }
  Log "Uploaded."
  try {
    Invoke-GitHub POST "/actions/workflows/collect.yml/dispatches" @{ ref = "main" } | Out-Null
    Log "Started a dashboard refresh."
  } catch {
    Log "Couldn't start a refresh (token needs Actions: Read and write); the next scheduled run imports it."
  }
}

if ($Uninstall) {
  Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
  Remove-Item -Recurse -Force $Dir -ErrorAction SilentlyContinue
  Write-Host "Removed the scheduled task and saved token."
  exit 0
}

if ($Install) {
  Write-Host "WoW AH scanner: Auctionator uploader setup`n"
  $keep = $false
  if (Test-Path $TokenFile) {
    $ans = Read-Host "A token is already saved. Press Enter to keep it, or type N to paste a new one"
    $keep = ($ans -notmatch '^[Nn]')
  }
  if (-not $keep) {
    $tok = Read-Host "Paste your GitHub token (github_pat_...)" -AsSecureString
    $tok | ConvertFrom-SecureString | Set-Content $TokenFile
  }
  $script:Token = Get-Token
  try { Invoke-GitHub GET "" $null | Out-Null } catch { Remove-Item $TokenFile; throw "That token can't read $Repo. Check it has access to this repository." }
  $file = Find-AuctionatorFile $WowPath
  if (-not $file) {
    $WowPath = Read-Host "Couldn't find Auctionator.lua. Paste your World of Warcraft folder (e.g. C:\Program Files (x86)\World of Warcraft)"
    $file = Find-AuctionatorFile $WowPath
    if (-not $file) { throw "Still no Auctionator.lua under $WowPath. Log in once with Auctionator enabled, log out, and try again." }
  }
  Log "Found $file"
  $state = Get-State
  $state.path = $file
  Save-State $state
  $self = $PSCommandPath
  # PowerShell always flashes a console window, even with -WindowStyle Hidden. Starting it from a
  # tiny VBScript through wscript.exe (which has no window) keeps every run completely invisible.
  $vbs = Join-Path $Dir "run-hidden.vbs"
  $cmd = "powershell.exe -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File ""$self"""
  Set-Content -Path $vbs -Encoding ASCII -Value @(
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
    -Description "Uploads Auctionator.lua to the WoW AH scanner when it changes." -Force | Out-Null
  Log "Scheduled task '$TaskName' added (every 15 minutes and at logon)."
  $Force = $true
}

# ---------- a normal run ----------
try {
  $script:Token = Get-Token
  $state = Get-State
  $file = $state.path
  if (-not $file -or -not (Test-Path $file)) {
    $file = Find-AuctionatorFile $WowPath
    if (-not $file) { Log "Auctionator.lua not found."; exit 0 }
    $state.path = $file
  }
  $item = Get-Item $file
  $stamp = $item.LastWriteTimeUtc.ToString("o")
  if (-not $Force -and $state.uploaded -eq $stamp) { exit 0 }  # unchanged since the last upload
  if (((Get-Date).ToUniversalTime() - $item.LastWriteTimeUtc).TotalSeconds -lt 60) { exit 0 }  # WoW may still be writing it
  Send-File $file
  $state.uploaded = $stamp
  Save-State $state
} catch {
  Log "ERROR: $($_.Exception.Message)"
  exit 1
}
