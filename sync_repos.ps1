param (
    [string]$Message = "Routine update"
)

$repoPath = "C:\Users\Dell\Downloads\misc\niftyflow\hopeless\ezzibook\dev_eb"
$remotes = @("origin", "prod")

Set-Location $repoPath

git add .
git commit -m "$Message" 2>&1 | ForEach-Object { "$_" }

foreach ($remote in $remotes) {
    Write-Host "`n=========================================" -ForegroundColor Cyan
    Write-Host "Syncing with: $remote" -ForegroundColor Cyan
    Write-Host "=========================================" -ForegroundColor Cyan

    git pull $remote main 2>&1 | ForEach-Object { "$_" }
    git push $remote main 2>&1 | ForEach-Object { "$_" }
}
