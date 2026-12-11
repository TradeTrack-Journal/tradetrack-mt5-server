param([Parameter(Mandatory=$true)][string]$ReleaseDirectory)
$ErrorActionPreference = 'Stop'
$release = (Resolve-Path -LiteralPath $ReleaseDirectory).Path.TrimEnd('\')
if ($release -notmatch '^C:\\TradeTrack\\releases\\mt5-[a-f0-9]{7,40}$' -or
    -not (Test-Path -LiteralPath (Join-Path $release 'scripts\maintain_cold_storage.py'))) {
    throw 'An immutable tested release is required.'
}
$name = 'TradeTrack MT5 Cold Storage Maintenance'
$python = 'C:\TradeTrack\projects-restored\tradetrack-mt5-server\.venv\Scripts\pythonw.exe'
$arguments = '-m scripts.maintain_cold_storage --root C:\TradeTrack\worker --store C:\TradeTrack\worker\cold-storage --max-seconds 180 --max-files 128 --apply'
$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$existing = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
if ($existing) {
    if (@($existing.Actions).Count -ne 1 -or $existing.Actions[0].Execute -ne $python -or
        $existing.Actions[0].Arguments -ne $arguments -or $existing.Principal.RunLevel -ne 'Limited' -or
        $existing.Principal.UserId.Split('\')[-1] -ne $user.Split('\')[-1]) {
        throw 'Existing task does not match the standard-user housekeeping task.'
    }
    if ($existing.State -eq 'Running') { throw 'Existing task is running.' }
}
$action = New-ScheduledTaskAction -Execute $python -Argument $arguments -WorkingDirectory $release
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$trigger = New-ScheduledTaskTrigger -Once -At ([datetime]::Now.AddHours(1)) -RepetitionInterval (New-TimeSpan -Hours 1)
$settings = New-ScheduledTaskSettingsSet -Hidden -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 8) -StartWhenAvailable
if ($existing) {
    Set-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings | Out-Null
} else {
    Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
        -Description 'Lossless NTFS compression of inactive quote caches and old logs; exclusive handle and SHA-256 verification; no deletion.' | Out-Null
}
Write-Output 'Installed hourly standard-user cold-storage maintenance; no password or elevation.'
