# Hivemind installer for Windows (PowerShell). Before upgrading, stop writers and jobs and back up the store and feedback database.
#
# RUN this file, don't paste its contents into PowerShell:
#   powershell -ExecutionPolicy Bypass -File "$env:USERPROFILE\hivemind-src\hivemind\install.ps1"
# Options:
#   -Remote          also keep the read-only ChatGPT-web server running
#   -NoSchedule      skip the nightly job
#   -Time 03:30      nightly time (laptop local time)
param([switch]$Remote, [switch]$NoSchedule, [string]$Time = "03:30")

function Install-Hivemind {
  $ErrorActionPreference = "Stop"
  $Src = $PSScriptRoot
  if (-not $Src -or -not (Test-Path (Join-Path $Src "pyproject.toml"))) {
    Write-Host "This installer has to be run as a file, not pasted. Use:" -ForegroundColor Yellow
    Write-Host '  powershell -ExecutionPolicy Bypass -File "<unzipped folder>\hivemind\install.ps1"'
    return
  }
  $App  = if ($env:HIVEMIND_APP)  { $env:HIVEMIND_APP }  else { Join-Path $env:USERPROFILE ".hivemind-app" }
  $Data = if ($env:HIVEMIND_HOME) { $env:HIVEMIND_HOME } else { Join-Path $env:USERPROFILE ".hivemind" }

  # Run a native command; return $true on exit code 0. stderr is shown, never turned into a script error.
  function Step([scriptblock]$Cmd) {
    $old = $ErrorActionPreference; $ErrorActionPreference = "Continue"
    try { & $Cmd | Out-Host; return ($LASTEXITCODE -eq 0) } catch { Write-Host $_ -ForegroundColor Yellow; return $false }
    finally { $ErrorActionPreference = $old }
  }

  $py = $null
  foreach ($c in @("py -3.13", "py -3.12", "py -3.11", "python")) {
    $parts = $c.Split(" ")
    if (-not (Get-Command $parts[0] -ErrorAction SilentlyContinue)) { continue }
    $ok = Step { & $parts[0] $parts[1..9] -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" 2>$null }
    if ($ok) { $py = $parts; break }
  }
  if (-not $py) { Write-Host "Python 3.11+ is required: winget install Python.Python.3.12" -ForegroundColor Red; return }

  Write-Host "-> Installing Hivemind app in $App (data stays in $Data)"
  New-Item -ItemType Directory -Force -Path $App | Out-Null
  $vpy = Join-Path $App "venv\Scripts\python.exe"
  if (-not (Test-Path $vpy)) {
    if (-not (Step { & $py[0] $py[1..9] -m venv (Join-Path $App "venv") })) {
      Write-Host "Could not create the virtual environment (see above)." -ForegroundColor Red; return
    }
  }
  Step { & $vpy -m pip install -q --upgrade pip } | Out-Null
  $pkg = "{0}[local-embeddings,keychain]" -f $Src
  if (-not (Step { & $vpy -m pip install -q $pkg })) {
    Write-Host "pip install failed (see the messages above). Nothing else was changed." -ForegroundColor Red; return
  }
  $hm = Join-Path $App "venv\Scripts\hivemind.exe"
  if (-not (Test-Path $hm)) { Write-Host "pip finished but $hm is missing." -ForegroundColor Red; return }
  $env:HIVEMIND_HOME = $Data

  # `hivemind` in every new terminal: a tiny hivemind.cmd in $App\bin on the user PATH.
  # (Only the shim goes on PATH, not the venv, so the venv's python.exe never shadows your normal Python.)
  $bin = Join-Path $App "bin"
  New-Item -ItemType Directory -Force -Path $bin | Out-Null
  Set-Content -Path (Join-Path $bin "hivemind.cmd") -Value @("@echo off", "`"$hm`" %*") -Encoding ASCII
  $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
  if (-not $userPath) { $userPath = "" }
  if (($userPath -split ";") -notcontains $bin) {
    [Environment]::SetEnvironmentVariable("Path", ($userPath.TrimEnd(";") + ";" + $bin).TrimStart(";"), "User")
    Write-Host "-> Added $bin to your PATH"
  }
  if (($env:Path -split ";") -notcontains $bin) { $env:Path = "$env:Path;$bin" }

  Step { & $hm init | Out-Null } | Out-Null
  Write-Host "-> Downloading the free local matching model (one time, ~70 MB)"
  if (-not (Step { & $hm models pull | Out-Null })) { Write-Host "   (model download failed; retry later: hivemind models pull)" }
  Step { & $hm clients --write (Join-Path $App "clients") | Out-Null } | Out-Null
  Step { & $hm install-rules --target codex --target opencode --target antigravity | Out-Null } | Out-Null

  if (Get-Command claude -ErrorAction SilentlyContinue) {
    Write-Host "-> Adding Hivemind to Claude Code (primary account)"
    Step { & claude mcp remove --scope user hivemind 2>&1 | Out-Null } | Out-Null   # re-runs: replace, don't fail
    # '--' must be quoted: PowerShell otherwise swallows it and claude reads `-m` as its own option.
    $ok = Step { & claude mcp add --scope user hivemind -e "HIVEMIND_HOME=$Data" -e "HIVEMIND_AGENT=claude-primary" '--' $vpy -m hivemind serve }
    if (-not $ok) { Write-Host "   (Claude Code wiring failed; see README > Claude Code)" -ForegroundColor Yellow }
    Step { & $hm install-rules --target claude | Out-Null } | Out-Null
  }
  if (-not $NoSchedule) {
    Write-Host "-> Scheduling the nightly job at $Time"
    $extra = @(); if ($Remote) { $extra += "--remote" }
    if (-not (Step { & $hm schedule install --time $Time @extra | Out-Null })) {
      Write-Host "   (scheduler problem: run 'hivemind schedule show' and inspect the output)" -ForegroundColor Yellow
    }
  }
  Write-Host "-> Backup targets:"; Step { & $hm backup --list } | Out-Null
  Write-Host "Fresh installs disable nightly backup and email; configure destinations and enable them explicitly. Manual backup still writes to listed targets."
  Step { & $hm doctor } | Out-Null
  Write-Host @"

Hivemind is installed.
  Command:  hivemind   (works in NEW PowerShell windows; full path: $hm)
  Data:     $Data
  Configs:  $App\clients   (merge the OpenCode / Codex / Antigravity / Claude Desktop files; see README)

Close this window, open a new PowerShell, then:
  1. Recap email:     hivemind secrets set gmail-app-password   (paste; input stays hidden) then: hivemind recap --send
  2. Notion export:   hivemind secrets set notion-token         (stored in Windows Credential Manager)
  3. Try it now:      hivemind nightly --dry-run
  4. ChatGPT web:     hivemind remote setup
"@ -ForegroundColor Green
}

Install-Hivemind
