<#
Starts Neon Deck Server in the background when you sign in to Windows.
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
$name = 'Neon Deck Server'

if ($Uninstall) {
    if ($PSCmdlet.ShouldProcess($name, 'Remove scheduled task')) {
        Stop-ScheduledTask -TaskName $name
        Unregister-ScheduledTask -TaskName $name -Confirm:$false
        Write-Output 'Removed. The library and the program were kept.'
    }
    return
}

$python = Join-Path (Split-Path $PSScriptRoot) '.venv\Scripts\pythonw.exe'
if (-not (Test-Path $python)) {
    throw "Not found: $python. Create the environment first; see server\README.md."
}
$arguments = '-m neondeck_server'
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
    Register-ScheduledTask -TaskName $name -InputObject $task -Force | Out-Null
    Start-ScheduledTask -TaskName $name
    Write-Output 'Neon Deck Server is starting. Open http://127.0.0.1:4040/admin'
}
