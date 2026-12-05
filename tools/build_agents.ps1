# #CTX:[ID:PY_002][ENV:PYTHON_TOOLS][D:]
$ErrorActionPreference = "Stop"
$BaseDir = if ($PSScriptRoot) { $PSScriptRoot } else { Join-Path (Get-Location) "tools" }
$ConfigPath = Join-Path $BaseDir "agents_config.json"
if (-not (Test-Path $ConfigPath)) {
    throw "Missing config file: $ConfigPath"
}

$Config = Get-Content -Raw -Encoding UTF8 $ConfigPath | ConvertFrom-Json
$ModelfileDir = Join-Path $BaseDir "modelfiles"
New-Item -ItemType Directory -Force -Path $ModelfileDir | Out-Null

$Count = 0
foreach ($Prop in $Config.agents.PSObject.Properties) {
    $Name = $Prop.Name
    $Agent = $Prop.Value
    $Content = @"
FROM $($Config.base_model)
PARAMETER num_ctx $($Config.num_ctx)
PARAMETER temperature $($Config.temperature)
PARAMETER top_p $($Config.top_p)

SYSTEM """
$($Agent.role_prompt)

$($Config.common_rules)
"""
"@
    $Path = Join-Path $ModelfileDir "$Name.Modelfile"
    [System.IO.File]::WriteAllText($Path, $Content, [System.Text.UTF8Encoding]::new($false))
    Write-Host "[Ollama] Building agent: $Name (base: $($Config.base_model))..." -ForegroundColor Cyan
    ollama create $Name -f $Path
    $Count++
}

Write-Host "`n[OK] Built $Count agents from agents_config.json (num_ctx=$($Config.num_ctx))!" -ForegroundColor Green
