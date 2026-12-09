Param(
    [Parameter(Mandatory = $true, Position = 0)]
    [ValidateSet("start", "pre", "post", "stop", "end")]
    [string]$Event
)

$ErrorActionPreference = "SilentlyContinue"
$utf8 = [System.Text.UTF8Encoding]::new($false)
[Console]::InputEncoding = $utf8
[Console]::OutputEncoding = $utf8
$OutputEncoding = $utf8
$env:PYTHONUTF8 = "1"
$SelfDir = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$InputJson = [Console]::In.ReadToEnd()

if (Get-Command rtxn -ErrorAction SilentlyContinue) {
    $InputJson | & rtxn hook $Event
    if ($LASTEXITCODE -eq 0) { exit 0 }
}

$EntryScript = Join-Path (Join-Path $SelfDir "rtxn") "__main__.py"
foreach ($PyCmd in @("python", "python3")) {
    $Resolved = Get-Command $PyCmd -ErrorAction SilentlyContinue
    if ($Resolved -and ($Resolved.Source -notlike "*\WindowsApps\*")) {
        $InputJson | & $Resolved.Source -B $EntryScript hook $Event
        if ($LASTEXITCODE -eq 0) { exit 0 }
    }
}
if (Get-Command py -ErrorAction SilentlyContinue) {
    $InputJson | & py -3 -B $EntryScript hook $Event
    if ($LASTEXITCODE -eq 0) { exit 0 }
}
exit 0
