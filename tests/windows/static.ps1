[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

$Repository = Resolve-Path (Join-Path $PSScriptRoot '..\..')
$parseFailures = [System.Collections.Generic.List[string]]::new()
Get-ChildItem -LiteralPath $Repository -Recurse -File -Filter '*.ps1' |
    Where-Object {
        $_.FullName -notmatch '[\\/](obj|node_modules|\.git)[\\/]'
    } |
    ForEach-Object {
        $tokens = $null
        $errors = $null
        [void][System.Management.Automation.Language.Parser]::ParseFile(
            $_.FullName,
            [ref]$tokens,
            [ref]$errors)
        foreach ($parseError in $errors) {
            $parseFailures.Add("$($_.FullName): $($parseError.Message)")
        }
    }
if ($parseFailures.Count -gt 0) {
    throw ($parseFailures -join [Environment]::NewLine)
}

if ([string]::IsNullOrEmpty($env:DOTNET_EnableDiagnostics)) {
    $env:DOTNET_EnableDiagnostics = '0'
}

$projects = @(
    'src\MachineControl.Windows\MachineControl.Windows.csproj',
    'src\MachineControl.Fixture\MachineControl.Fixture.csproj',
    'src\MachineControl.ElevatedFixture\MachineControl.ElevatedFixture.csproj',
    'tests\WindowsUnlock.Contracts\WindowsUnlock.Contracts.csproj'
    'tests\WindowsDesktop.Contracts\WindowsDesktop.Contracts.csproj'
)
foreach ($project in $projects) {
    & dotnet build (Join-Path $Repository $project) `
        --configuration Release --nologo
    if ($LASTEXITCODE -ne 0) {
        throw "dotnet build failed for $project"
    }
    & dotnet format (Join-Path $Repository $project) `
        --verify-no-changes --no-restore --verbosity minimal
    if ($LASTEXITCODE -ne 0) {
        throw "dotnet format verification failed for $project"
    }
}

& dotnet run --project (Join-Path $Repository 'tests\WindowsUnlock.Contracts') --configuration Release --no-build
if ($LASTEXITCODE -ne 0) { throw 'Unlock authorization contracts failed' }

& dotnet run --project (Join-Path $Repository 'tests\WindowsDesktop.Contracts') --configuration Release --no-build
if ($LASTEXITCODE -ne 0) { throw 'Desktop grant contracts failed' }

$node = if ($env:MACHINE_CONTROL_NODE) { $env:MACHINE_CONTROL_NODE } else { 'node' }
& $node --test (Join-Path $Repository 'tests\runtime\admission.test.mjs')
if ($LASTEXITCODE -ne 0) { throw 'Shared access admission contracts failed' }

Write-Output 'Windows native static, build, and format checks passed'
