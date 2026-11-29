param(
    [Parameter(Mandatory = $true, Position = 0)]
    [ValidateSet('init', 'chat', 'serve', 'tunnel', 'init-ci')]
    [string]$Action,
    [string]$Repo
)

$ErrorActionPreference = 'Stop'

function Invoke-Cobra($Action, $Repo) {
    if ($Action -eq 'init-ci' -and -not $Repo) {
        throw 'Usage: .\cobra.ps1 init-ci -Repo OWNER/REPO'
    }
    if ($Action -ne 'tunnel') {
        Ensure-CobraTool uv 'astral-sh.uv'
    }
    switch ($Action) {
        'init' {
            Invoke-CobraTool uv @('sync')
            Invoke-CobraTool uv @('run', '--no-env-file', 'python', 'scripts/setup_env.py')
            Invoke-CobraTool uv @('tool', 'install', 'pre-commit')
            Invoke-CobraTool uv @('tool', 'run', 'pre-commit', 'install', '--install-hooks')
        }
        'chat' { Invoke-CobraWithEnv @('-m', 'agent_cobra.chat') }
        'serve' { Invoke-CobraWithEnv @('-m', 'agent_cobra.api') }
        'tunnel' {
            Ensure-CobraTool cloudflared 'Cloudflare.cloudflared'
            Invoke-CobraTool cloudflared @('tunnel', '--url', 'http://127.0.0.1:8080')
        }
        'init-ci' {
            Ensure-CobraTool gh 'GitHub.cli'
            Invoke-CobraWithEnv @('scripts/setup_ci.py', '--repo', $Repo)
        }
    }
}

function Invoke-CobraTool($Command, $Arguments) {
    & $Command @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Command exited with status $LASTEXITCODE."
    }
}

function Ensure-CobraTool($Command, $PackageId) {
    if (Get-Command $Command -CommandType Application -ErrorAction SilentlyContinue) {
        return
    }
    $instruction = "Install it with: winget install --exact --id $PackageId"
    if ([Console]::IsInputRedirected -or
        -not (Get-Command winget -CommandType Application -ErrorAction SilentlyContinue)) {
        throw "$Command is required. $instruction"
    }
    if ((Read-Host "Install $Command with WinGet now? [y/N]") -notmatch '^(y|yes)$') {
        throw "$Command is required. $instruction"
    }
    Invoke-CobraTool winget @('install', '--exact', '--id', $PackageId)

    # Installers can update persistent PATH without changing this shell's PATH.
    $machinePath = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
    $env:Path = "$env:Path;$machinePath;$userPath"
    if (-not (Get-Command $Command -CommandType Application -ErrorAction SilentlyContinue)) {
        throw "$Command is still missing from PATH. Open a new PowerShell window and retry."
    }
}

function Invoke-CobraWithEnv($Arguments) {
    $saved = @{}
    foreach ($name in @('OLLAMA_BASE_URL', 'OLLAMA_MODEL', 'COBRA_URL', 'COBRA_TOKEN',
                       'COBRA_CHAT_URL', 'COBRA_CHAT_TOKEN', 'COBRA_REPO')) {
        $saved[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
        [Environment]::SetEnvironmentVariable($name, $null, 'Process')
    }
    try {
        Invoke-CobraTool uv (@('run', '--env-file', '.env', 'python') + $Arguments)
    } finally {
        foreach ($name in $saved.Keys) {
            [Environment]::SetEnvironmentVariable($name, $saved[$name], 'Process')
        }
    }
}

Push-Location -LiteralPath $PSScriptRoot
try {
    Invoke-Cobra $Action $Repo
} finally {
    Pop-Location
}
