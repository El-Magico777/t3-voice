# Installs T3 Voice for the current user: its dependencies, and the /voice skill
# for Codex and Claude Code when they are installed. Run it again after moving the folder.
$ErrorActionPreference = 'Stop'

uv sync --project $PSScriptRoot
if ($LASTEXITCODE -ne 0) { throw 'uv sync failed. Is uv installed?' }

$skill = (Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot 'skills/voice/SKILL.md')).Replace(
    '<T3 Voice folder>', $PSScriptRoot.Replace('\', '/'))
foreach ($agent in '.codex', '.claude') {
    $home_ = Join-Path $env:USERPROFILE $agent
    if (!(Test-Path -LiteralPath $home_)) { continue }
    $folder = Join-Path $home_ 'skills/voice'
    New-Item -ItemType Directory -Force -Path $folder | Out-Null
    # UTF-8 without a byte order mark, so the skill's front matter stays readable.
    [IO.File]::WriteAllText((Join-Path $folder 'SKILL.md'), $skill, [Text.UTF8Encoding]::new($false))
    Write-Output "Installed /voice in $folder"
}
Write-Output 'T3 Voice is ready. Type /voice in a T3 thread.'
