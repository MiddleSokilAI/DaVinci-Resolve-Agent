param(
    [Parameter(Mandatory=$true)][string]$QtRoot,
    [string]$OutputDirectory = 'runtime/qt-bootstrap-build'
)
$ErrorActionPreference = 'Stop'
$repository = Split-Path -Parent $PSScriptRoot
$source = Join-Path $repository 'providers/resolve/native'
$output = [IO.Path]::GetFullPath((Join-Path $repository $OutputDirectory))
$root = [IO.Path]::GetFullPath($QtRoot)
if (-not (Test-Path -LiteralPath (Join-Path $root 'lib/cmake/Qt5Widgets/Qt5WidgetsConfig.cmake'))) {
    throw 'Select the Qt 5.15.2 x64 MSVC SDK root.'
}
& cmake -S $source -B $output -A x64 ('-DCMAKE_PREFIX_PATH=' + $root)
if ($LASTEXITCODE -ne 0) { throw 'Native bootstrap configuration failed.' }
& cmake --build $output --config Release
if ($LASTEXITCODE -ne 0) { throw 'Native bootstrap build failed.' }
$dll = Join-Path $output 'Release/ResolveQtBootstrap.dll'
if (-not (Test-Path -LiteralPath $dll)) { throw 'Native bootstrap DLL missing.' }
$worker = Join-Path $output 'Release/ResolveQtWorker.dll'
if (-not (Test-Path -LiteralPath $worker)) { throw 'Native Qt worker DLL missing.' }
$text = ''
foreach ($name in @('BootstrapProtocol.h','ResolveQtBootstrap.cpp','ResolveQtWorker.cpp')) {
    $body = [IO.File]::ReadAllText((Join-Path $source $name)).Replace("`r`n","`n")
    $text += $name + "`n" + $body + "`n"
}
$sha = [Security.Cryptography.SHA256]::Create()
try { $sourceHash = ([BitConverter]::ToString($sha.ComputeHash([Text.UTF8Encoding]::new($false).GetBytes($text)))).Replace('-','').ToLowerInvariant() }
finally { $sha.Dispose() }
$proof = @{
    schema_version = 1
    qt_version = '5.15.2'
    source_sha256 = $sourceHash
    dll_sha256 = (Get-FileHash -LiteralPath $dll -Algorithm SHA256).Hash.ToLowerInvariant()
    worker_sha256 = (Get-FileHash -LiteralPath $worker -Algorithm SHA256).Hash.ToLowerInvariant()
}
$proof | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $output 'Release/build-proof.json') -Encoding utf8
