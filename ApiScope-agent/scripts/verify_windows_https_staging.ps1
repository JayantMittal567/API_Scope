if ($PSVersionTable.PSVersion.Major -lt 7) {
    Write-Error "PowerShell 7 or later is required. Install PowerShell 7 and run this script with pwsh.exe."
    exit 2
}

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$Python = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$Executable = (Resolve-Path (Join-Path $PSScriptRoot "..\release\ApiScope-Agent-0.1.0-windows-x64.exe")).Path
$Stage = Join-Path $env:TEMP ("apiscope-agent-https-stage-" + [guid]::NewGuid().ToString("N"))
$HadConfigEnv = Test-Path Env:APISCOPE_AGENT_CONFIG
$PreviousConfigEnv = $env:APISCOPE_AGENT_CONFIG
$Server = $null
$RunnerStarted = $false
$caKey = $null
$serverKey = $null
$ca = $null
$leaf = $null

try {
    New-Item -ItemType Directory -Force -Path $Stage | Out-Null
    if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) { throw "Repository Python environment not found: $Python" }
    if (-not (Test-Path -LiteralPath $Executable -PathType Leaf)) { throw "Packaged runner not found: $Executable" }

    $caKey = [System.Security.Cryptography.RSA]::Create(2048)
    $caRequest = [System.Security.Cryptography.X509Certificates.CertificateRequest]::new(
        "CN=ApiScope Synthetic Test CA", $caKey,
        [System.Security.Cryptography.HashAlgorithmName]::SHA256,
        [System.Security.Cryptography.RSASignaturePadding]::Pkcs1)
    $caRequest.CertificateExtensions.Add(
        [System.Security.Cryptography.X509Certificates.X509BasicConstraintsExtension]::new($true, $false, 0, $true))
    $ca = $caRequest.CreateSelfSigned([datetimeoffset]::UtcNow.AddDays(-1), [datetimeoffset]::UtcNow.AddDays(2))

    $serverKey = [System.Security.Cryptography.RSA]::Create(2048)
    $serverRequest = [System.Security.Cryptography.X509Certificates.CertificateRequest]::new(
        "CN=localhost", $serverKey,
        [System.Security.Cryptography.HashAlgorithmName]::SHA256,
        [System.Security.Cryptography.RSASignaturePadding]::Pkcs1)
    $san = [System.Security.Cryptography.X509Certificates.SubjectAlternativeNameBuilder]::new()
    $san.AddDnsName("localhost")
    $san.AddIpAddress([System.Net.IPAddress]::Loopback)
    $serverRequest.CertificateExtensions.Add($san.Build())
    $eku = [System.Security.Cryptography.OidCollection]::new()
    [void]$eku.Add([System.Security.Cryptography.Oid]::new("1.3.6.1.5.5.7.3.1"))
    $serverRequest.CertificateExtensions.Add(
        [System.Security.Cryptography.X509Certificates.X509EnhancedKeyUsageExtension]::new($eku, $false))
    $unsignedLeaf = $serverRequest.Create(
        $ca, [datetimeoffset]::UtcNow.AddDays(-1), [datetimeoffset]::UtcNow.AddDays(2), [byte[]](1, 2, 3, 4))
    $leaf = [System.Security.Cryptography.X509Certificates.RSACertificateExtensions]::CopyWithPrivateKey($unsignedLeaf, $serverKey)

    $CaPath = Join-Path $Stage "ca.pem"
    $CertificatePath = Join-Path $Stage "server.pem"
    $KeyPath = Join-Path $Stage "server-key.pem"
    [IO.File]::WriteAllText($CaPath, $ca.ExportCertificatePem())
    [IO.File]::WriteAllText($CertificatePath, $leaf.ExportCertificatePem())
    [IO.File]::WriteAllText($KeyPath, $serverKey.ExportPkcs8PrivateKeyPem())

    $serverSource = @'
import json, ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers.get("content-length", "0")))
        if self.headers.get("X-ApiScope-Contract") != "1.0":
            self.send_error(400); return
        if self.path == "/api/runners/pair":
            body = {"runner_id":"11111111-1111-4111-8111-111111111111", "project_id":"22222222-2222-4222-8222-222222222222", "runner_token":"synthetic-staging-runner-token", "contract_version":"1.0", "target_mode":"local"}
        elif self.path == "/api/runners/claim" and self.headers.get("Authorization") == "Bearer synthetic-staging-runner-token":
            body = {"job":None, "retry_after_s":0.2}
        else:
            self.send_error(404); return
        data=json.dumps(body).encode(); self.send_response(200); self.send_header("Content-Type","application/json"); self.send_header("Content-Length",str(len(data))); self.end_headers(); self.wfile.write(data)
    def log_message(self, *_): pass
server=ThreadingHTTPServer(("127.0.0.1",18443),Handler)
context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain(r"__CERTIFICATE__",r"__PRIVATE_KEY__")
server.socket=context.wrap_socket(server.socket,server_side=True)
server.serve_forever()
'@
    $serverSource = $serverSource.Replace("__CERTIFICATE__", $CertificatePath).Replace("__PRIVATE_KEY__", $KeyPath)
    $ServerPath = Join-Path $Stage "stage_server.py"
    Set-Content -LiteralPath $ServerPath -Value $serverSource -Encoding utf8
    $Server = Start-Process -FilePath $Python -ArgumentList $ServerPath -PassThru -WindowStyle Hidden
    Start-Sleep -Seconds 2
    if ($Server.HasExited) { throw "Synthetic HTTPS staging server exited during startup." }

    $ConfigPath = Join-Path $Stage "agent.yaml"
    & $Executable pair --cloud-url https://localhost:18443 --code agp_synthetic_staging_code `
        --config $ConfigPath --ca-bundle $CaPath --allow-target http://127.0.0.1:8123
    if ($LASTEXITCODE -ne 0) { throw "Pairing against trusted local HTTPS staging failed." }
    $env:APISCOPE_AGENT_CONFIG = $ConfigPath
    & $Executable status
    $Runner = Start-Process -FilePath $Executable -ArgumentList "start" -PassThru -WindowStyle Hidden
    $RunnerStarted = $true
    Start-Sleep -Seconds 3
    $RunningStatus = (& $Executable status | Out-String)
    Write-Host $RunningStatus
    if ($RunningStatus -notmatch "Process Running: yes") { throw "Runner did not enter the running state." }
    & $Executable stop
    if ($LASTEXITCODE -ne 0) { throw "Runner stop command failed." }
    Start-Sleep -Milliseconds 500
    $StoppedStatus = (& $Executable status | Out-String)
    if ($StoppedStatus -match "Process Running: yes") { throw "Runner did not stop cleanly." }
    $RunnerStarted = $false
    Write-Host "Trusted-CA HTTPS pairing and idle claim/start/stop lifecycle passed."
}
finally {
    if ($RunnerStarted -and (Test-Path -LiteralPath $Executable)) {
        $env:APISCOPE_AGENT_CONFIG = Join-Path $Stage "agent.yaml"
        & $Executable stop 2>$null | Out-Null
        for ($attempt = 0; $attempt -lt 10; $attempt++) {
            $FinalStatus = (& $Executable status 2>$null | Out-String)
            if ($FinalStatus -notmatch "Process Running: yes") { break }
            Start-Sleep -Milliseconds 500
        }
        if ($FinalStatus -match "Process Running: yes \(PID (\d+)\)") {
            Stop-Process -Id ([int]$Matches[1]) -Force -ErrorAction SilentlyContinue
        }
    }
    if ($Server -and -not $Server.HasExited) { Stop-Process -Id $Server.Id -Force -ErrorAction SilentlyContinue }
    if ($HadConfigEnv) { $env:APISCOPE_AGENT_CONFIG = $PreviousConfigEnv }
    else { Remove-Item Env:APISCOPE_AGENT_CONFIG -ErrorAction SilentlyContinue }
    if ($leaf) { $leaf.Dispose() }
    if ($ca) { $ca.Dispose() }
    if ($serverKey) { $serverKey.Dispose() }
    if ($caKey) { $caKey.Dispose() }
    if (Test-Path -LiteralPath $Stage) { Remove-Item -LiteralPath $Stage -Recurse -Force }
}
