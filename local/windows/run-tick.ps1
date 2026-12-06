# Runs one `dpt tick`. Task Scheduler calls this every 5 minutes and at logon.
# Settings come from local\env (KEY=VALUE per line, never committed).
$ErrorActionPreference = "Stop"
$Repo = (Resolve-Path "$PSScriptRoot\..\..").Path
$EnvFile = Join-Path $Repo "local\env"
if (Test-Path $EnvFile) {
    Get-Content $EnvFile | Where-Object { $_ -match '^\s*[^#].*=' } | ForEach-Object {
        $k, $v = $_ -split '=', 2
        [Environment]::SetEnvironmentVariable($k.Trim(), $v.Trim(), "Process")
    }
}
$env:PYTHONUTF8 = "1"
if (-not $env:DPT_DATA_DIR) { $env:DPT_DATA_DIR = Join-Path $Repo "data" }
Set-Location $Repo
$LogDir = Join-Path $Repo "data\logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$Log = Join-Path $LogDir ("tick-" + (Get-Date -Format "yyyy-MM") + ".log")
& "$Repo\.venv\Scripts\python.exe" -m dpt tick *>> $Log
exit $LASTEXITCODE
