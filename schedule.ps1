# Windows PowerShell 5.1+; preview is read-only and does not access Task Scheduler.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Config,
    [ValidateSet('Preview','Install','Remove')][string]$Mode = 'Preview',
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$')][string]$Instance = 'default',
    [string]$Python = 'python.exe'
)
$ErrorActionPreference = 'Stop'
$cfg = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Config)
$entry = Join-Path $PSScriptRoot 'backup.py'
if ($cfg -match '["%\x00-\x1f]' -or $entry -match '["%\x00-\x1f]') {
    throw 'Use paths without quotes, percent signs or control characters.'
}
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$utf8 = [Text.Encoding]::UTF8
$hash = [Security.Cryptography.SHA256]::Create()
try {
    $data = $utf8.GetBytes(($identity.User.Value, $entry, $cfg, $Instance -join '|').ToUpperInvariant())
    $id = [BitConverter]::ToString($hash.ComputeHash($data)).Replace('-', '')
} finally { $hash.Dispose() }
$prefix = "AgentCloudBackup-$Instance-"
$tag = "AgentCloudBackup/v1/$id"
$work = $PSScriptRoot
$pythonw = $null
if ($Mode -ne 'Remove') {
    $console = (Get-Command -CommandType Application -Name $Python | Select-Object -First 1).Source
    $pythonw = Join-Path (Split-Path $console) 'pythonw.exe'
    if ($pythonw -match '%' -or !(Test-Path -LiteralPath $pythonw -PathType Leaf)) {
        throw 'Provide -Python with a python.exe path next to pythonw.exe.'
    }
    & $console -I -B -c 'import sys; sys.exit(sys.version_info < (3,11))'
    if ($LASTEXITCODE -ne 0) { throw 'Python 3.11+ required.' }
}
function New-BackupPlanEntry($Role, $Command, $Minutes, $At, $Login, $Hours) {
    [pscustomobject]@{
        Name = $prefix + $Role
        Execute = $pythonw
        Arguments = ('-B "' + $entry + '" --config "' + $cfg + '" ' + $Command)
        WorkingDirectory = $work
        IntervalMinutes = $Minutes
        Calendar = $At
        AtLogon = $Login
        TimeLimitHours = $Hours
        Description = "$tag/$Role"
    }
}
$plan = @(
    New-BackupPlanEntry 'tick-ssh' 'tick --target ssh' 15 'Daily 02:30' $true 24
    New-BackupPlanEntry 'tick-baidu' 'tick --target baidu' 15 'Daily 02:30' $true 24
    New-BackupPlanEntry 'sync-ssh' 'sync --target ssh' 5 $null $false 36
    New-BackupPlanEntry 'sync-baidu' 'sync --target baidu' 5 $null $false 36
    New-BackupPlanEntry 'health' 'health' 15 $null $false 1
    New-BackupPlanEntry 'audit-ssh' 'audit --target ssh' 0 'Sunday 04:10' $false 12
    New-BackupPlanEntry 'audit-baidu' 'audit --target baidu' 0 'Sunday 04:40' $false 12
)
if ($Mode -eq 'Preview') {
    [pscustomobject]@{
        ConfigExists = Test-Path -LiteralPath $cfg -PathType Leaf
        EntryExists = Test-Path -LiteralPath $entry -PathType Leaf
        User = $identity.Name
        Tasks = $plan
    } | ConvertTo-Json -Depth 5
    return
}
Import-Module ScheduledTasks
function Get-BackupTask($Item) {
    $found = @(Get-ScheduledTask -TaskPath '\' | Where-Object { $_.TaskName -eq $Item.Name })
    if ($found.Count -eq 0) { return }
    if ($found.Count -ne 1 -or $found[0].Description -ne $Item.Description -or
        $found[0].Actions.Count -ne 1 -or $found[0].Actions[0].Arguments -ne $Item.Arguments -or
        $found[0].Actions[0].WorkingDirectory -ne $work) {
        throw "Refusing to modify unrelated task: $($Item.Name)"
    }
    $found[0]
}
# Include the v1 combined task in ownership checks and removal only.
$legacy = New-BackupPlanEntry 'tick' 'tick' 15 'Daily 02:30' $true 24
$registered = @($plan) + @($legacy)
$existing = @{}
foreach ($item in $registered) {
    $task = Get-BackupTask $item
    if ($null -ne $task) { $existing[$item.Name] = $task }
}
if ($Mode -eq 'Remove') {
    if (@($existing.Values | Where-Object { $_.State -in 'Running','Queued' }).Count) {
        throw 'Wait for running jobs to finish before removing this schedule.'
    }
    foreach ($item in $registered) {
        if ($existing.ContainsKey($item.Name)) {
            $task = Get-BackupTask $item
            if ($task.State -in 'Running','Queued') { throw 'Job is active. Retry later.' }
            Unregister-ScheduledTask -InputObject $task -Confirm:$false
            Write-Output "Removed $($item.Name)"
        }
    }
    return
}
if ($existing.Count) { throw 'Schedule already exists. Remove it first or use another instance.' }
foreach ($file in @($cfg, $entry)) {
    if (!(Test-Path -LiteralPath $file -PathType Leaf)) { throw "Missing file: $file" }
}
$principal = New-ScheduledTaskPrincipal -UserId $identity.Name -LogonType Interactive -RunLevel Limited
$created = @()
try {
    foreach ($item in $plan) {
        $triggers = @()
        if ($item.AtLogon) { $triggers += New-ScheduledTaskTrigger -AtLogOn -User $identity.Name }
        if ($item.Calendar -like 'Daily *') {
            $triggers += New-ScheduledTaskTrigger -Daily -At $item.Calendar.Split(' ')[1]
        } elseif ($item.Calendar -like 'Sunday *') {
            $triggers += New-ScheduledTaskTrigger -Weekly -DaysOfWeek Sunday -At $item.Calendar.Split(' ')[1]
        }
        if ($item.IntervalMinutes) {
            $interval = New-TimeSpan -Minutes $item.IntervalMinutes
            $triggers += New-ScheduledTaskTrigger -Once -At ((Get-Date) + $interval) -RepetitionInterval $interval
        }
        $action = New-ScheduledTaskAction -Execute $item.Execute -Argument $item.Arguments -WorkingDirectory $work
        $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours $item.TimeLimitHours)
        Register-ScheduledTask -TaskPath '\' -TaskName $item.Name -Action $action -Trigger $triggers -Settings $settings -Principal $principal -Description $item.Description | Out-Null
        $created += $item
        Write-Output "Registered $($item.Name)"
    }
} catch {
    foreach ($item in $created) {
        try {
            $owned = Get-BackupTask $item
            if ($owned -and $owned.State -notin 'Running','Queued') {
                Unregister-ScheduledTask -InputObject $owned -Confirm:$false
            }
        } catch { Write-Warning "Check $($item.Name) manually." }
    }
    throw
}
