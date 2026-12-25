$ErrorActionPreference = 'Stop'
$tokenFile = Join-Path $PSScriptRoot '.secrets\mcp_token'
$logDir = 'C:\Users\Administrator\.windows-mcp'
if (-not (Test-Path -LiteralPath $tokenFile)) {
    Add-Content -LiteralPath (Join-Path $logDir 'server.error.log') -Value ((Get-Date -Format s) + ' missing MCP auth token; refusing to start')
    exit 1
}
$token = (Get-Content -LiteralPath $tokenFile -Raw -Encoding Ascii).Trim()
if (-not $token) {
    Add-Content -LiteralPath (Join-Path $logDir 'server.error.log') -Value ((Get-Date -Format s) + ' empty MCP auth token; refusing to start')
    exit 1
}
$env:WINDOWS_MCP_AUTH_KEY = $token
$env:WINDOWS_MCP_MAX_IMAGE_WIDTH = '3840'
$env:WINDOWS_MCP_MAX_IMAGE_HEIGHT = '2160'
$ErrorActionPreference = 'Continue'
& 'C:\Users\Administrator\AppData\Roaming\uv\tools\windows-mcp\Scripts\python.exe' -m windows_mcp serve --transport streamable-http --host 127.0.0.1 --port 8000 1>> (Join-Path $logDir 'server.log') 2>> (Join-Path $logDir 'server.error.log')