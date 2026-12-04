# End-to-end launcher: VirtualBox VM + VM SQLite RPC Daemon + WSL2 Monitoring Dashboard
param(
    [string]$VmName = "Ubuntu Server",
    [string]$VmUser = "",
    [string]$WslDistro = "Ubuntu-22.04",
    [switch]$SkipVm
)

$ErrorActionPreference = "Stop"
$ProjectDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$EnvFile = Join-Path $ProjectDir ".env"
$EnvExample = Join-Path $ProjectDir ".env.example"

function Test-TcpPort {
    param([string]$TargetHost, [int]$TargetPort, [int]$TimeoutMs = 1000)
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $iar = $client.BeginConnect($TargetHost, $TargetPort, $null, $null)
        if ($iar.AsyncWaitHandle.WaitOne($TimeoutMs, $false)) {
            $client.EndConnect($iar)
            return $true
        }
        return $false
    } catch {
        return $false
    } finally {
        $client.Close()
    }
}

if (-not (Test-Path $EnvFile)) {
    if (Test-Path $EnvExample) {
        Copy-Item $EnvExample $EnvFile
        Write-Warning "Created .env from .env.example. Edit .env to set real DB_USER and DB_PASSWORD, then re-run."
        exit 1
    }
    Write-Error ".env file is missing."
    exit 1
}

# Step 1: Boot VirtualBox VM and configure NAT port forwarding (3306, 2222)
if (-not $SkipVm) {
    Write-Host "=== [Step 1/3] Starting VirtualBox VM '$VmName' ==="
    & (Join-Path $PSScriptRoot "connect_vm_db.ps1") -VmName $VmName
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "VM startup returned exit code $LASTEXITCODE. Continuing in Local Fallback Buffer mode."
    } else {
        # Step 2: Ensure VM SQLite RPC daemon is running on port 3306
        Write-Host "=== [Step 2/3] Checking VM SQLite RPC Daemon (port 3306) ==="
        $dbUp = $false
        $sshUp = $false
        for ($i = 0; $i -lt 15; $i++) {
            if (Test-TcpPort -TargetHost "127.0.0.1" -TargetPort 3306 -TimeoutMs 500) {
                $dbUp = $true
                break
            }
            if ($VmUser -and (Test-TcpPort -TargetHost "127.0.0.1" -TargetPort 2222 -TimeoutMs 500)) {
                $sshUp = $true
                break
            }
            Start-Sleep -Seconds 2
        }

        if ($dbUp) {
            Write-Host "VM SQLite RPC Daemon is already reachable on port 3306."
        } elseif ($VmUser -and $sshUp) {
            Write-Host "Deploying database/vm_db_daemon.py and .env to ${VmUser}@127.0.0.1:2222 ..."
            & scp -P 2222 (Join-Path $ProjectDir "database\vm_db_daemon.py") $EnvFile "${VmUser}@127.0.0.1:~/"
            Write-Host "Starting vm_db_daemon.py inside the VM..."
            & ssh -p 2222 "${VmUser}@127.0.0.1" "pkill -f vm_db_daemon.py || true; nohup python3 ~/vm_db_daemon.py > ~/vm_db_daemon.log 2>&1 < /dev/null &"
            for ($j = 0; $j -lt 10; $j++) {
                if (Test-TcpPort -TargetHost "127.0.0.1" -TargetPort 3306 -TimeoutMs 500) {
                    $dbUp = $true
                    break
                }
                Start-Sleep -Seconds 1
            }
            if ($dbUp) {
                Write-Host "VM SQLite RPC Daemon is listening on port 3306."
            } else {
                Write-Warning "Daemon did not open port 3306 within 10s. Check ~/vm_db_daemon.log in the VM."
            }
        } else {
            Write-Warning "Port 3306 is not open yet. Start the VM daemon manually inside Ubuntu Server (python3 ~/vm_db_daemon.py) or pass -VmUser <user> to auto-start over SSH."
        }
    }
} else {
    Write-Host "=== [Step 1-2/3] Skipped VirtualBox VM (-SkipVm); WSL will use Local Fallback Buffer ==="
}

# Step 3: Start the WSL2 web application
Write-Host "=== [Step 3/3] Starting WSL2 Server Monitoring Dashboard ($WslDistro) ==="
$WslProjectDir = (& wsl.exe -d $WslDistro -- wslpath -u $ProjectDir).Trim()
if (-not $WslProjectDir) {
    Write-Error "Failed to resolve WSL path for $ProjectDir in distro $WslDistro."
    exit 1
}

& wsl.exe -d $WslDistro -- bash -c "cd '$WslProjectDir' && bash scripts/start_wsl_app.sh"
