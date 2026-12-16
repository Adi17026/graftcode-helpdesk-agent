<#
.SYNOPSIS
  Start Graftcode Gateway over the helpdesk backend (Windows PowerShell).

.DESCRIPTION
  Hosts ./backend on `gg`, which inspects HelpdeskService's public static
  methods and serves them as MCP tools at POST /mcp. Nothing in this repo
  defines those tools -- Gateway generates them.

  Ports 8080/8081 are used instead of the Gateway defaults (80/81) because
  port 80 is usually already taken on Windows.

.EXAMPLE
  .\scripts\run-gateway.ps1
  .\scripts\run-gateway.ps1 -Port 9000 -HttpPort 9001
#>
[CmdletBinding()]
param(
    [int]$Port = 8080,
    [int]$HttpPort = 8081
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot

if (-not (Get-Command gg -ErrorAction SilentlyContinue)) {
    Write-Host 'Graftcode Gateway (gg) is not on PATH.' -ForegroundColor Red
    Write-Host 'Install it with:' -ForegroundColor Yellow
    Write-Host '    iwr https://grft.dev/get | iex'
    exit 1
}

# .env is the source of truth, re-read on every run. Do NOT skip this when the
# variable is already set: a previous run in the same terminal would otherwise
# pin a stale value and silently ignore edits to .env.
$envFile = Join-Path $repo '.env'
if (Test-Path $envFile) {
    Get-Content $envFile | ForEach-Object {
        if ($_ -match '^\s*GC_PROJECT_KEY\s*=\s*(.+?)\s*$') {
            $env:GC_PROJECT_KEY = $Matches[1].Trim('"').Trim("'")
        }
    }
}
else {
    Write-Host 'No .env found. Copy it from the template first:' -ForegroundColor Red
    Write-Host '    Copy-Item .env.example .env'
    exit 1
}

if (-not $env:GC_PROJECT_KEY -or $env:GC_PROJECT_KEY -eq 'your_graftcode_project_key_here') {
    Write-Host 'GC_PROJECT_KEY is missing from .env, or is still the placeholder.' -ForegroundColor Red
    Write-Host 'Get a key from https://portal.graftcode.com and put it in .env (not .env.example).'
    exit 1
}

if ($env:GC_PROJECT_KEY -notmatch '^[^:\s]+:\S+$') {
    Write-Host 'GC_PROJECT_KEY is not in username:token form.' -ForegroundColor Red
    Write-Host 'Gateway will reject it with: Invalid projectKey format. Expected username:token.'
    Write-Host ("  current value starts: {0}..." -f $env:GC_PROJECT_KEY.Substring(0, [Math]::Min(24, $env:GC_PROJECT_KEY.Length)))
    Write-Host '  check for a stray line break or quotes around the value in .env'
    exit 1
}

Write-Host ''
Write-Host '  Starting Graftcode Gateway over ./backend' -ForegroundColor Cyan
Write-Host "  Vision : http://localhost:$Port/"
Write-Host "  MCP    : http://localhost:$Port/mcp   <- put this in .env as GRAFTCODE_MCP_URL"
Write-Host ''

Push-Location $repo
try {
    # gg reads GC_PROJECT_KEY from the environment; it overrides --projectKey.
    & gg ./backend `
        --runtime python `
        --types helpdesk_service.HelpdeskService `
        --port $Port `
        --httpPort $HttpPort
}
finally {
    Pop-Location
}
