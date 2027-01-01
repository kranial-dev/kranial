# Kranial OpenCode shell wrapper (thin routing + guard; core decides).
# Routes every invocation through `kranial project run` so the child
# resolves the project DB (never the live/default DB), then delegates
# the argument guard + fail-closed pre-tool check to `kranial adapter wrap`.
# Usage:
#   .\scripts\kranial-opencode.ps1 --home D:/Agents/Shared/kranial-projects/kranial -- <kranial args...>
# Example:
#   .\scripts\kranial-opencode.ps1 --home D:/Agents/Shared/kranial-projects/kranial -- `
#       adapter wrap --ticket T-XXX --holder "Kranial Builder" -- checkpoint --ticket T-XXX --holder "Kranial Builder" --require-lease --fence 1 --state-file state.json
param(
  [Parameter(Mandatory = $true)][string]$ProjectHome,
  [Parameter(Mandatory = $true, ValueFromRemainingArguments = $true)][string[]]$Rest
)
if ($Rest.Count -lt 2 -or $Rest[0] -ne '--') {
  Write-Error "usage: kranial-opencode.ps1 --home <project-home> -- <kranial args...>"
  exit 2
}
& kranial project run --home $ProjectHome -- @($Rest[1..($Rest.Count - 1)])
exit $LASTEXITCODE
