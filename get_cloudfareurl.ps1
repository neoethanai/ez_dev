#cloudflared tunnel --url http://localhost:8000

cloudflared tunnel --url http://localhost:8000 2>&1 | ForEach-Object {
    if ($_ -match 'https://[a-zA-Z0-9-]+\.trycloudflare\.com') {
        $Matches[0] | Set-Clipboard
        Write-Host "Copied to clipboard: $($Matches[0])" -ForegroundColor Green
    }
}
