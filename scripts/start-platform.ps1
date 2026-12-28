# Start the complete local GridWorld workspace on Windows.
[CmdletBinding()]
param([string]$DataDirectory, [string]$ReplayDirectory, [string]$EnvFile)
$ErrorActionPreference = 'Stop'
$project = Split-Path $PSScriptRoot -Parent
if (!$DataDirectory) { $DataDirectory = $project }
$workspace = (Resolve-Path -LiteralPath $DataDirectory).Path
if (!$ReplayDirectory) {
    $pointer = Join-Path $workspace 'artifacts/fog-harbor-3d/deepseek-preview-latest.txt'
    if (Test-Path $pointer) {
        $ReplayDirectory = Join-Path (Get-Content -Raw -LiteralPath $pointer).Trim() 'replays'
    }
    if (!$ReplayDirectory -or !(Test-Path -LiteralPath $ReplayDirectory)) {
        $ReplayDirectory = Join-Path $workspace 'artifacts/harbor-first-day/web'
        & node (Join-Path $project 'apps/web/scripts/prepare-harbor.mjs') $ReplayDirectory
        if ($LASTEXITCODE) { throw 'Unable to prepare Fog Harbor. Run npm ci in apps/web first.' }
    }
}
$archive = (Resolve-Path -LiteralPath $ReplayDirectory).Path
if (!$EnvFile) { $EnvFile = Join-Path $workspace '.env' }
$python = (Resolve-Path "$project/.venv/Scripts/python.exe").Path
$web = Join-Path $project 'apps/web'
$null = Resolve-Path "$web/node_modules/vite/bin/vite.js", "$project/apps/api/harbor.py"
foreach ($asset in 'three-days-example.html','harbor3d/viewer.js','harbor3d/fog-harbor.glb','harbor3d/iuno-chibi.glb','harbor3d/lindewein.glb','harbor3d/elda.glb') {
    $null = Resolve-Path -LiteralPath (Join-Path $archive $asset)
}
$logs = (New-Item -Force -ItemType Directory (Join-Path $workspace 'artifacts/local-platform')).FullName
$url = 'http://127.0.0.1:19981'
function Start-ServicePort($port, $name, $program, $arguments, $directory) {
    $record = Join-Path $logs "$port.json"
    $listener = Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue
    if ($listener) {
        $saved = if (Test-Path $record) { Get-Content -Raw $record | ConvertFrom-Json }
        $owner = Get-Process -Id ($listener | Select-Object -First 1).OwningProcess
        if ($saved.pid -eq $owner.Id -and $saved.started -eq $owner.StartTime.ToFileTimeUtc().ToString() -and
            $saved.project -eq $project -and $saved.archive -eq $archive -and $saved.envFile -eq $EnvFile) { return }
        throw "Port $port is occupied by another service. Check PID $($owner.Id) before restarting."
    }
    $proc = Start-Process -FilePath $program -ArgumentList $arguments -WorkingDirectory $directory -WindowStyle Hidden -PassThru -RedirectStandardOutput "$logs/$name.out.log" -RedirectStandardError "$logs/$name.err.log"
    $deadline = (Get-Date).AddSeconds(30)
    do {
        Start-Sleep -Milliseconds 250
        if ($proc.HasExited) { throw "$name exited. See $logs/$name.err.log" }
        $listener = Get-NetTCPConnection -State Listen -LocalAddress 127.0.0.1 -LocalPort $port -ErrorAction SilentlyContinue
    } until ($listener -or (Get-Date) -ge $deadline)
    if (!$listener) { throw "$name did not listen on $port. See $logs/$name.err.log" }
    $owner = Get-Process -Id $listener.OwningProcess
    @{pid=$owner.Id; started=$owner.StartTime.ToFileTimeUtc().ToString(); project=$project; archive=$archive; envFile=$EnvFile} | ConvertTo-Json | Set-Content $record
}

$lock = [Threading.Mutex]::new($false,'Local\AgentLabyrinth-full-start-19981')
try {
    try { $acquired = $lock.WaitOne(0) } catch [Threading.AbandonedMutexException] { $acquired = $true }
    if (!$acquired) { throw 'A platform launch is already in progress.' }
    Start-ServicePort 8765 'toollab' $python '-m packages.environments.tool_lab.mcp' $project
    Start-ServicePort 8766 'gridworld' $python '-m packages.environments.gridworld.mcp' $project
    @'
import asyncio
from mcp import Client

async def check(port, expected):
    async with asyncio.timeout(8), Client(f"http://127.0.0.1:{port}/mcp") as client:
        tools = await client.list_tools()
        if expected not in {tool.name for tool in tools.tools}:
            raise RuntimeError(f"MCP {port} is missing {expected}")

async def main():
    await asyncio.gather(check(8765, "search_documents"), check(8766, "gridworld_preview"))

asyncio.run(main())
'@ | & $python -
    if ($LASTEXITCODE) { throw 'MCP tool discovery failed.' }
    $env:AGENTLABYRINTH_HARBOR_REPLAYS = $archive
    $env:AGENTLABYRINTH_HARBOR_REAL = '1'
    $env:AGENTLABYRINTH_E2E_WEB_PORT = '19981'
    $apiArgs = 'run --offline --no-sync'
    if (Test-Path -LiteralPath $EnvFile) { $apiArgs += ' --env-file "' + (Resolve-Path -LiteralPath $EnvFile).Path.Replace('\','/') + '"' }
    Start-ServicePort 19980 'api' (Get-Command uv.exe | Select-Object -First 1).Source "$apiArgs python -m uvicorn apps.api.main:app --host 127.0.0.1 --port 19980" $project
    $env:AGENTLABYRINTH_E2E_PROXY_API_PORT = '19980'
    Start-ServicePort 19981 'web' (Get-Command node.exe | Select-Object -First 1).Source 'node_modules/vite/bin/vite.js --host 127.0.0.1 --port 19981 --strictPort' $web
    $meta = Invoke-RestMethod "$url/api/v1/meta" -TimeoutSec 40
    $caps = Invoke-RestMethod "$url/api/v1/harbor/runs/capabilities" -TimeoutSec 8
    $index = Invoke-RestMethod "$url/_local/fog-harbor/saved-runs.json" -TimeoutSec 8
    if ($null -eq $meta.models -or $null -eq $caps.deepseek_ready -or $index -isnot [array]) { throw 'Unexpected platform response.' }
    foreach ($resource in 'live.html','harbor3d/fog-harbor.glb') {
        $null = Invoke-WebRequest "$url/_local/fog-harbor/$resource" -UseBasicParsing -Method Head -TimeoutSec 8
    }
    if ($index.Count) {
        $null = Invoke-WebRequest "$url/_local/fog-harbor/run-$($index[0].id).html" -UseBasicParsing -Method Head -TimeoutSec 8
    }
    $models = @($meta.models | Where-Object provider -ne 'fake' | ForEach-Object id)
    Write-Output "$url/gridworld/harbor"
    Write-Output "Real models ($($models.Count)): $($models -join ', '). Harbor DeepSeek: $($caps.deepseek_ready). Saved voyages: $($index.Count)."
} finally {
    if ($acquired) { $lock.ReleaseMutex() }
    $lock.Dispose()
}
