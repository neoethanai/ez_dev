#ngrok.com registered email id tradejeneie@gmail.com

#ngrok config add-authtoken 3CFGjvV2S4RCVilKw871MXQsxdv_5jLeWY4kSFeaVZGcpioTQ 

#ngrok http --url=ezzibook-pune.ngrok-free.app 8000

# id - rd_3CFGkYBDd1EmDdKMSUtW4QAn9tJ
# token - 3CFGjvV2S4RCVilKw871MXQsxdv_5jLeWY4kSFeaVZGcpioTQ

# --- Configuration ---


# --- Configuration ---
$NgrokPath = "C:\Users\Dell\Downloads\software\ngrok\ngrok.exe"
$AuthToken = "3CFGjvV2S4RCVilKw871MXQsxdv_5jLeWY4kSFeaVZGcpioTQ"
$Domain    = "vastness-rotunda-regain.ngrok-free.dev"
$Port      = 8000

# 1. Verify ngrok.exe exists at that path
if (-not (Test-Path $NgrokPath)) {
    Write-Error "Could not find ngrok.exe at $NgrokPath. Please check the file path."
    exit 1
}

# 2. Configure the authtoken (only needed once, or if you replaced the placeholder)
if ($AuthToken -ne "YOUR_NGROK_AUTHTOKEN_HERE" -and -not [string]::IsNullOrWhiteSpace($AuthToken)) {
    Write-Host "Configuring ngrok authtoken..." -ForegroundColor Cyan
    & $NgrokPath config add-authtoken $AuthToken
}

# 3. Start the tunnel
Write-Host "Starting ngrok tunnel at https://$Domain -> localhost:$Port..." -ForegroundColor Green
& $NgrokPath http --url=$Domain $Port
