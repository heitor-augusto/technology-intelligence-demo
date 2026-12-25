$ErrorActionPreference = 'Stop'

$name = 'TechnologyIntelligence-Bot'
if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $name -Confirm:$false
}
