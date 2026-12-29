<#
Starts Neonsonic Server in the background when you sign in to Windows.
Install the Python environment first; see server\README.md.

  powershell -ExecutionPolicy Bypass -File server\deploy\install-windows.ps1
  powershell -ExecutionPolicy Bypass -File server\deploy\install-windows.ps1 -Uninstall
#>
[CmdletBinding(SupportsShouldProcess)]
param(
    [string]$Config,
    [switch]$Uninstall
)
$ErrorActionPreference = 'Stop'
$name = 'Neonsonic Server'
$earlierName = 'Neon Deck Server'

function Remove-ServerTask([string]$TaskName) {
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Stop-ScheduledTask -TaskName $TaskName
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    }
}

if ($Uninstall) {
    if ($PSCmdlet.ShouldProcess($name, 'Remove scheduled task')) {
        Remove-ServerTask $name
        Remove-ServerTask $earlierName
        Write-Output 'Removed. The library and the program were kept.'
    }
    return
}

$python = Join-Path (Split-Path $PSScriptRoot) '.venv\Scripts\pythonw.exe'
if (-not (Test-Path $python)) {
    throw "Not found: $python. Create the environment first; see server\README.md."
}
$arguments = '-m neonsonic'
if ($Config) {
    $arguments += ' --config "{0}"' -f (Resolve-Path $Config).ProviderPath
}
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $python -Argument "$arguments serve"
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$task = New-ScheduledTask -Action $action -Trigger $trigger -Settings $settings -Principal $principal
if ($PSCmdlet.ShouldProcess($name, 'Create and start scheduled task')) {
    Remove-ServerTask $earlierName
    Register-ScheduledTask -TaskName $name -InputObject $task -Force | Out-Null
    Start-ScheduledTask -TaskName $name
    Write-Output 'Neonsonic Server is starting. Open http://127.0.0.1:4040/admin'
}
