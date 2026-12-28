param(
    [string]$Event = "start"
)

if ($Event -notin @("start", "prompt", "pre", "post", "stop", "end")) {
    exit 0
}

$ErrorActionPreference = "SilentlyContinue"
$utf8 = [System.Text.UTF8Encoding]::new($false)
[Console]::InputEncoding = $utf8
[Console]::OutputEncoding = $utf8
$OutputEncoding = $utf8
$env:PYTHONUTF8 = "1"
$SelfDir = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$PipeItems = @($input)
$InputJson = if ($PipeItems.Count -gt 0) {
    $PipeItems -join "`n"
} elseif ([Console]::IsInputRedirected) {
    [Console]::In.ReadToEnd()
} else {
    ""
}

if ($Event -ne "prompt" -and (Get-Command rtxn -ErrorAction SilentlyContinue)) {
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
if ($Event -eq "prompt" -and (Get-Command rtxn -ErrorAction SilentlyContinue)) {
    $InputJson | & rtxn hook prompt
    if ($LASTEXITCODE -eq 0) { exit 0 }
}
exit 0
