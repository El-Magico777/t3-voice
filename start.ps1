param(
    [string]$ThreadId = $env:T3CODE_THREAD_ID
)

$ErrorActionPreference = 'Stop'
if ($ThreadId -notmatch '^[A-Za-z0-9:_-]+$') {
    throw 'Open a T3 thread first or supply -ThreadId.'
}

$python = Join-Path $PSScriptRoot '.venv/Scripts/pythonw.exe'
if (!(Test-Path -LiteralPath $python)) {
    throw 'From the T3 Voice folder, run uv sync once.'
}
$arguments = @('"-B"', '"voice.py"', $ThreadId)
Start-Process -FilePath $python -ArgumentList $arguments -WorkingDirectory $PSScriptRoot -WindowStyle Hidden
Write-Output 'T3 Voice started.'
