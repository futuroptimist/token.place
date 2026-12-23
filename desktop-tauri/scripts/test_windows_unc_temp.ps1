param([Parameter(Mandatory)][string] $Probe, [Parameter(Mandatory)][string] $ArtifactRoot)
$ErrorActionPreference = 'Stop'
$PSNativeCommandArgumentPassing = 'Standard'
$PSNativeCommandUseErrorActionPreference = $false
if (!$IsWindows -or $env:GITHUB_ACTIONS -cne 'true' -or
    $env:RUNNER_ENVIRONMENT -cne 'github-hosted' -or
    $env:GITHUB_REPOSITORY -cne 'futuroptimist/token.place' -or $env:USERNAME -ine 'runneradmin') {
    throw 'UNC fixture requires the hosted Windows token.place runner. Nothing changed.'
}
$probePath = (Resolve-Path -LiteralPath $Probe).Path
$policy = (Resolve-Path -LiteralPath (Join-Path (Split-Path $probePath) "ownership-tests.exe")).Path
$reportDir = Join-Path $ArtifactRoot 'network-temp'
New-Item -ItemType Directory -Path $reportDir -Force | Out-Null
$report = Join-Path $reportDir 'results.log'
function Record([string] $Message) {
    Add-Content -LiteralPath $report -Value $Message
    Write-Host $Message
}
$share = 'tokenplace-unc-' + [guid]::NewGuid().ToString('N')
$root = Join-Path $env:LOCALAPPDATA $share
$shared = Join-Path $root 'shared'
$unc = '\\127.0.0.1\' + $share
$account = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$oldTemp, $oldTmp = $env:TEMP, $env:TMP
# An empty successful enumeration proves absence; provider errors are not absence.
function Find-FixtureShare { Get-SmbShare -ErrorAction Stop | Where-Object Name -CEQ $share }
function Find-DriveMapping([string] $LocalPath) {
    Get-SmbMapping -ErrorAction Stop | Where-Object LocalPath -IEQ $LocalPath
}
if (!$account -or (Test-Path -LiteralPath $root) -or (Find-FixtureShare)) {
    throw 'Cannot allocate a unique owned SMB fixture.'
}
$drive = $null
$primary = $null
$issues = [Collections.Generic.List[string]]::new()
function Assert-Probe([string] $Name, [string] $Target, [int] $Expected) {
    $receipt = Join-Path $root "$Name.ini"
    # Unique synthetic package identity. The native probe installs nothing.
    & $probePath $Target $share $share 'probe-fixture.exe' '' $receipt 'verify'
    $actual = $LASTEXITCODE
    if ($actual -ne $Expected -or (Test-Path -LiteralPath $receipt) -ne ($Expected -eq 0)) {
        throw "$Name expected exit $Expected and matching receipt state, got exit $actual."
    }
    Record "$Name EXIT=$actual"
}
try {
    New-Item -ItemType Directory -Path (Join-Path $shared 'temp-root'), (Join-Path $shared 'temp-root-sibling') -Force | Out-Null
    New-SmbShare -Name $share -Path $shared -FullAccess $account -Temporary | Out-Null
    $access = @(Get-SmbShareAccess -Name $share)
    if ($access.Count -ne 1 -or $access[0].AccountName -ine $account -or
        $access[0].AccessControlType -ne 'Allow' -or $access[0].AccessRight -ne 'Full') {
        throw 'Fixture share ACL is not restricted to the runner account.'
    }
    foreach ($letter in 'Z','Y','X','W','V') {
        $candidate = $letter + ':'
        if (!(Get-PSDrive -Name $letter -ErrorAction SilentlyContinue) -and
            !(Find-DriveMapping $candidate)) {
            $drive = $candidate
            break
        }
    }
    if (!$drive) { throw 'No unused drive letter available for the alias test.' }
    New-SmbMapping -LocalPath $drive -RemotePath $unc -Persistent $false | Out-Null
    if ((Get-SmbMapping -LocalPath $drive).RemotePath -ine $unc -or
        !(Test-Path -LiteralPath ($drive + '\temp-root') -PathType Container)) {
        throw 'Loopback SMB mapping could not be verified.'
    }
    & $policy --assert-network-canonical ($unc + '\temp-root')
    if ($LASTEXITCODE -ne 0) { throw 'The live loopback path did not prove native GUID-to-DOS canonical fallback.' }
    Record 'UNC_NATIVE_GUID_UNAVAILABLE_DOS_CANONICAL=VERIFIED'
    $env:TEMP = $unc + '\temp-root'
    $env:TMP = $env:TEMP
    Assert-Probe 'unc-temp-allows-local-durable' (Join-Path $root 'durable-missing') 0
    Assert-Probe 'unc-temp-refuses-unc-missing' ($env:TEMP + '\missing') 20
    Assert-Probe 'unc-temp-refuses-mapped-missing' ($drive + '\temp-root\missing') 20
    Assert-Probe 'unc-temp-allows-unc-sibling' ($unc + '\temp-root-sibling\missing') 0
    $env:TEMP = $drive + '\temp-root'
    $env:TMP = $env:TEMP
    Assert-Probe 'mapped-temp-refuses-unc-missing' ($unc + '\temp-root\missing') 20
    if (@(Get-ChildItem -LiteralPath $shared -File -Recurse).Count -ne 0 -or
        @(Get-ChildItem -LiteralPath $shared -Directory -Recurse).Count -ne 2 -or
        (Test-Path -LiteralPath (Join-Path $root 'durable-missing'))) {
        throw 'Ownership probe unexpectedly wrote to an installation target.'
    }
    Record 'PROBE_TARGETS_UNCHANGED=VERIFIED'
}
catch {
    $primary = $_
    Record ("SMB_FIXTURE_FAILED=" + $_.Exception.Message)
}
finally {
    $env:TEMP, $env:TMP = $oldTemp, $oldTmp
    if ($drive) {
        try {
            $mapping = Find-DriveMapping $drive
            if ($mapping) {
                if ($mapping.RemotePath -ine $unc) { throw 'Drive now points elsewhere.' }
                Remove-SmbMapping -LocalPath $drive -Force
            }
            if (Find-DriveMapping $drive) { throw 'Mapping remains.' }
        } catch { $issues.Add('mapped alias') }
    }
    try {
        $ownedShare = Find-FixtureShare
        if ($ownedShare) {
            if ($ownedShare.Path -ine $shared) { throw 'Share now points elsewhere.' }
            Remove-SmbShare -Name $share -Force
        }
        if (Find-FixtureShare) { throw 'Share remains.' }
    } catch { $issues.Add('SMB share') }
    if ($issues.Count -eq 0 -and (Test-Path -LiteralPath $root)) {
        try {
            $entry = Get-Item -LiteralPath $root -Force
            if ($entry.FullName -ine $root -or ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                throw 'Unexpected recovery directory identity.'
            }
            Remove-Item -LiteralPath $root -Recurse -Force
            if (Test-Path -LiteralPath $root) { throw 'Fixture directory remains.' }
        } catch { $issues.Add('owned fixture directory') }
    }
    if ($issues.Count) { Record ("SMB_FIXTURE_CLEANUP_UNVERIFIED=" + ($issues -join ',')) }
    else { Record 'SMB_FIXTURE_CLEANUP=VERIFIED' }
}
if ($primary) { throw $primary }
if ($issues.Count) { throw 'Disposable SMB fixture cleanup could not be verified.' }

# Expected native refusals leave LASTEXITCODE nonzero; only verified success reaches here.
exit 0
