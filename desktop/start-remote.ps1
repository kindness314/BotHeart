# ============================================================
# BotHeart 远程面板启动脚本（Windows PowerShell 5.1+）
#
# 作用：复用或建立 SSH 隧道 127.0.0.1:18080 -> botheart 上的 127.0.0.1:8080，
#       设置 BOTHEART_API_URL 后启动 BotHeart.exe（本地面板 + 远程后端）。
# 安全：设备绑定凭据使用当前Windows用户DPAPI加密；token仅注入子进程，不打印。
#       不启动 Docker / 本地 BotHeart / NapCat，不修改生产。
#
# 用法：powershell -ExecutionPolicy Bypass -File desktop/start-remote.ps1
#       可选参数：-LocalPort 18080 -SshHost botheart -ExePath .\desktop\dist\BotHeart.exe
# ============================================================

[CmdletBinding()]
param(
    [int]$LocalPort = 18080,
    [string]$SshHost = "botheart",
    [string]$ExePath = "",
    [int]$ReadyTimeoutSec = 30,
    [string]$SshConnectHost = "",
    [string]$SshHostKeyAlias = "",
    [string]$DirectUrl = ""
)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot 'device-token.ps1')
$deviceTokenPath = Join-Path $PSScriptRoot '..\data\desktop-device-token.dat'

# 生产容器把 8080 映射在服务器 127.0.0.1，只经 SSH 隧道访问。
$RemoteApiPort = 8080

function Get-ApiStatusCode {
    param([string]$Url, [int]$TimeoutMs = 3000)
    $resp = $null
    try {
        $req = [System.Net.HttpWebRequest]::Create($Url)
        $req.Method = "GET"
        $req.Timeout = $TimeoutMs
        $req.ReadWriteTimeout = $TimeoutMs
        $req.AllowAutoRedirect = $false
        $req.UserAgent = "BotHeart-start-remote"
        # 本地回环探测必须绕过 Windows 系统 HTTP 代理，否则坏代理会让有效隧道被误判为不可用
        $req.Proxy = $null
        $resp = $req.GetResponse()
        return [int]([System.Net.HttpWebResponse]$resp).StatusCode
    } catch [System.Net.WebException] {
        # 401/403/500 等通过 Response 返回；连接失败 / 超时没有 Response -> 0
        if ($null -ne $_.Exception.Response) {
            return [int]([System.Net.HttpWebResponse]$_.Exception.Response).StatusCode
        }
        return 0
    } catch {
        return 0
    } finally {
        if ($null -ne $resp) { $resp.Close() }
    }
}

function Test-PortOpen {
    param([int]$Port, [int]$TimeoutMs = 1000)
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $iar = $client.BeginConnect("127.0.0.1", $Port, $null, $null)
        if (-not $iar.AsyncWaitHandle.WaitOne($TimeoutMs)) { return $false }
        $client.EndConnect($iar)
        return $true
    } catch {
        return $false
    } finally {
        $client.Close()
    }
}

function Test-ApiReachable {
    param([int]$Status)
    # 200 = 无鉴权；401/403 = 需要 token。三者只证明“端口上有可达的 HTTP 服务”，
    # 并不证明它就是 BotHeart；身份另由 Test-BotHeartIdentity 轻量确证。
    return ($Status -eq 200 -or $Status -eq 401 -or $Status -eq 403)
}

function Test-BotHeartIdentity {
    param([string]$BaseUrl, [int]$TimeoutMs = 10000)
    # 严格身份确证：仅校验 /api/panel/meta 返回 HTTP 200 且 JSON product 精确等于 "BotHeart"
    $resp = $null
    $reader = $null
    try {
        $req = [System.Net.HttpWebRequest]::Create($BaseUrl + "/api/panel/meta")
        $req.Method = "GET"
        $req.Timeout = $TimeoutMs
        $req.ReadWriteTimeout = $TimeoutMs
        $req.AllowAutoRedirect = $false
        $req.UserAgent = "BotHeart-start-remote"
        $req.Proxy = $null
        $resp = $req.GetResponse()
        if ([int]([System.Net.HttpWebResponse]$resp).StatusCode -ne 200) {
            return $false
        }
        $reader = New-Object System.IO.StreamReader($resp.GetResponseStream(), [System.Text.Encoding]::UTF8)
        $buf = New-Object char[] 8192
        $n = $reader.ReadBlock($buf, 0, $buf.Length)
        $body = if ($n -gt 0) { New-Object string($buf, 0, $n) } else { "" }
        if ([string]::IsNullOrWhiteSpace($body)) { return $false }
        $meta = $body | ConvertFrom-Json
        return ($null -ne $meta -and $meta.product -ceq "BotHeart")
    } catch {
        return $false
    } finally {
        if ($null -ne $reader) { $reader.Close() }
        if ($null -ne $resp) { $resp.Close() }
    }
}

function Stop-StaleBotHeartTunnel {
    param(
        [int]$Port,
        [int]$RemotePort,
        [string]$TargetHost,
        [string]$ConnectHost = "",
        [string]$HostKeyAlias = "",
        [string]$SshExecutablePath = "",
        [string[]]$ExpectedArgs = @()
    )
    # Fail-closed：先复用 Test-BotHeartTunnelOwner 做唯一监听者、ssh.exe 路径与精确 argv 校验，
    # 无法确认归属时绝不结束任何进程。
    $stopped = $false
    try {
        if (-not (Test-BotHeartTunnelOwner -Port $Port -RemotePort $RemotePort -TargetHost $TargetHost -ConnectHost $ConnectHost -HostKeyAlias $HostKeyAlias -SshExecutablePath $SshExecutablePath -ExpectedArgs $ExpectedArgs)) {
            return $false
        }
        $conns = Get-NetTCPConnection -LocalAddress "127.0.0.1" -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
        $pids = @($conns | Select-Object -ExpandProperty OwningProcess -Unique)
        if ($pids.Count -ne 1 -or -not $pids[0]) { return $false }
        Stop-Process -Id $pids[0] -Force -ErrorAction SilentlyContinue
        $stopped = $true
    } catch {
        return $false
    }
    if ($stopped) { Start-Sleep -Milliseconds 300 }
    return $stopped
}

function Split-Win32CommandLine {
    param([string]$CommandLine)
    if ([string]::IsNullOrWhiteSpace($CommandLine)) { return $null }
    try {
        if (-not ("BotHeartWin32CmdLine" -as [type])) {
            Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class BotHeartWin32CmdLine {
    [DllImport("shell32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    private static extern IntPtr CommandLineToArgvW([MarshalAs(UnmanagedType.LPWStr)] string lpCmdLine, out int pNumArgs);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern IntPtr LocalFree(IntPtr hMem);
    public static string[] Split(string cmdLine) {
        int count = 0;
        IntPtr argv = CommandLineToArgvW(cmdLine, out count);
        if (argv == IntPtr.Zero || count <= 0) return null;
        try {
            string[] result = new string[count];
            for (int i = 0; i < count; i++) {
                IntPtr ptr = Marshal.ReadIntPtr(argv, i * IntPtr.Size);
                result[i] = Marshal.PtrToStringUni(ptr) ?? "";
            }
            return result;
        } finally {
            LocalFree(argv);
        }
    }
}
"@ -ErrorAction Stop
        }
        return [BotHeartWin32CmdLine]::Split($CommandLine)
    } catch {
        return $null
    }
}

function Test-BotHeartTunnelOwner {
    param(
        [int]$Port,
        [int]$RemotePort,
        [string]$TargetHost,
        [string]$ConnectHost = "",
        [string]$HostKeyAlias = "",
        [int]$ExpectedPid = 0,
        [string]$SshExecutablePath = "",
        [string[]]$ExpectedArgs = @()
    )
    # Fail-closed：校验唯一 127.0.0.1 监听者、可信 ssh.exe 路径，以及 Win32 CommandLineToArgvW 精确参数表白名单匹配
    try {
        if ([string]::IsNullOrWhiteSpace($SshExecutablePath) -or $null -eq $ExpectedArgs -or $ExpectedArgs.Count -eq 0) {
            return $false
        }
        $conns = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Where-Object {
            $_.LocalAddress -in @("127.0.0.1", "0.0.0.0", "::", "::1")
        })
        if ($conns.Count -eq 0) { return $false }
        if ($conns | Where-Object { $_.LocalAddress -ne "127.0.0.1" }) { return $false }
        $ownerPids = @($conns | Select-Object -ExpandProperty OwningProcess -Unique)
        if ($ownerPids.Count -ne 1) { return $false }
        $opid = $ownerPids[0]
        if (-not $opid) { return $false }
        if ($ExpectedPid -gt 0 -and $opid -ne $ExpectedPid) { return $false }
        $pinfo = Get-CimInstance Win32_Process -Filter "ProcessId=$opid" -ErrorAction SilentlyContinue
        if ($null -eq $pinfo -or $pinfo.Name -ne "ssh.exe") { return $false }
        if ([string]::IsNullOrWhiteSpace($pinfo.ExecutablePath) -or ($pinfo.ExecutablePath -ine $SshExecutablePath)) {
            return $false
        }
        $argv = Split-Win32CommandLine -CommandLine ([string]$pinfo.CommandLine)
        if ($null -eq $argv -or $argv.Count -ne ($ExpectedArgs.Count + 1)) { return $false }
        for ($i = 0; $i -lt $ExpectedArgs.Count; $i++) {
            if ($argv[$i + 1] -cne $ExpectedArgs[$i]) { return $false }
        }
        return $true
    } catch {
        return $false
    }
}

# ---------- 0. 前置检查 ----------
if ($LocalPort -lt 1 -or $LocalPort -gt 65535) {
    Write-Host "[错误] -LocalPort 超出有效范围 (1-65535)：$LocalPort" -ForegroundColor Red
    exit 1
}
if ([string]::IsNullOrWhiteSpace($ExePath)) {
    $ExePath = Join-Path $PSScriptRoot "dist\BotHeart.exe"
}
if (-not (Test-Path $ExePath)) {
    Write-Host "[错误] 未找到 BotHeart.exe：$ExePath" -ForegroundColor Red
    Write-Host "        请先运行 desktop/build.ps1 打包；或用 -ExePath 指定 exe 位置。" -ForegroundColor Red
    exit 1
}
$ExePath = (Resolve-Path $ExePath).Path

# ---------- 0b. 直连模式（Tailscale / HTTPS，免建 SSH 隧道，禁止非回环 HTTP 降级） ----------
if (-not [string]::IsNullOrWhiteSpace($DirectUrl)) {
    $cleanDirect = $DirectUrl.Trim().TrimEnd("/")
    $directUri = $null
    $isValidUri = [System.Uri]::TryCreate($cleanDirect, [System.UriKind]::Absolute, [ref]$directUri)
    $isAllowedScheme = $false
    if ($isValidUri -and $null -ne $directUri) {
        $scheme = $directUri.Scheme.ToLowerInvariant()
        $hostLower = $directUri.Host.ToLowerInvariant()
        $hasNoExtras = [string]::IsNullOrEmpty($directUri.UserInfo) -and
            ($directUri.AbsolutePath -eq "" -or $directUri.AbsolutePath -eq "/") -and
            [string]::IsNullOrEmpty($directUri.Query) -and
            [string]::IsNullOrEmpty($directUri.Fragment)
        if ($hasNoExtras -and $scheme -eq "https" -and -not [string]::IsNullOrWhiteSpace($hostLower)) {
            $isAllowedScheme = $true
        } elseif ($hasNoExtras -and $scheme -eq "http" -and ($hostLower -eq "127.0.0.1" -or $hostLower -eq "localhost")) {
            $isAllowedScheme = $true
        }
    }
    if (-not $isAllowedScheme) {
        Write-Host "[错误] -DirectUrl 仅允许无路径/凭据的 https:// 或本机回环 http://127.0.0.1，拒绝：$cleanDirect" -ForegroundColor Red
        exit 1
    }
    $env:BOTHEART_API_URL = $cleanDirect
    $directBindingKey = "direct:" + $cleanDirect.ToLowerInvariant()
    $token = Get-BotHeartDeviceToken -Path $deviceTokenPath -SshHost $directBindingKey
    try {
        if ([string]::IsNullOrWhiteSpace($token)) {
            Remove-Item Env:BOTHEART_API_TOKEN -ErrorAction SilentlyContinue
            Write-Warning "当前电脑未绑定服务器令牌，面板需要手动认证。"
        } else {
            $env:BOTHEART_API_TOKEN = $token
        }
        Write-Host "[直连模式] 启动 BotHeart.exe -> $cleanDirect" -ForegroundColor Cyan
        $directProc = Start-Process -FilePath $ExePath -PassThru
        Remove-Item Env:BOTHEART_API_TOKEN -ErrorAction SilentlyContinue
        $directProc.WaitForExit()
        exit $directProc.ExitCode
    } finally {
        Remove-Item Env:BOTHEART_API_TOKEN -ErrorAction SilentlyContinue
    }
}

$systemSsh = Join-Path $env:SystemRoot "System32\OpenSSH\ssh.exe"
if (Test-Path -LiteralPath $systemSsh -PathType Leaf) {
    $sshPath = $systemSsh
} else {
    $sshCommand = Get-Command ssh -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -eq $sshCommand) {
        Write-Host "[错误] 未找到 OpenSSH 客户端 ssh.exe（Windows 设置 → 应用 → 可选功能 → OpenSSH 客户端）。" -ForegroundColor Red
        exit 1
    }
    $sshPath = $sshCommand.Source
    if ([string]::IsNullOrWhiteSpace($sshPath)) { $sshPath = $sshCommand.Path }
}
if ([string]::IsNullOrWhiteSpace($sshPath)) {
    Write-Host "[错误] 找到的 ssh 不是可执行文件（可能是别名或函数），请直接安装 OpenSSH 客户端。" -ForegroundColor Red
    exit 1
}

$apiBase = "http://127.0.0.1:$LocalPort"
$probeUrl = "$apiBase/api/status"
$createdTunnel = $false
$sshProcess = $null
$sshLogDir = Join-Path $PSScriptRoot "..\.tmp\remote-panel"
New-Item -ItemType Directory -Path $sshLogDir -Force | Out-Null
$sshErrorLog = Join-Path $sshLogDir ("botheart-ssh-" + [guid]::NewGuid().ToString("N") + ".log")
$exeExitCode = 0
if ($SshHost -notmatch '^[A-Za-z0-9][A-Za-z0-9._:@-]*$') {
    Write-Host "[错误] 非法 SSH 主机名参数：$SshHost" -ForegroundColor Red
    exit 1
}
if ($SshConnectHost -and $SshConnectHost -notmatch '^[A-Za-z0-9][A-Za-z0-9._:-]*$') {
    Write-Host "[错误] 非法 SshConnectHost 参数：$SshConnectHost" -ForegroundColor Red
    exit 1
}
if ($SshHostKeyAlias -and $SshHostKeyAlias -notmatch '^[A-Za-z0-9][A-Za-z0-9._:-]*$') {
    Write-Host "[错误] 非法 SshHostKeyAlias 参数：$SshHostKeyAlias" -ForegroundColor Red
    exit 1
}
$sshArgs = @(
    "-N", "-L", "127.0.0.1:${LocalPort}:127.0.0.1:${RemoteApiPort}",
    "-o", "ExitOnForwardFailure=yes", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
    "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3",
    "-o", "StrictHostKeyChecking=yes"
)
if ($SshConnectHost) { $sshArgs += @("-o", "HostName=$SshConnectHost") }
if ($SshHostKeyAlias) { $sshArgs += @("-o", "HostKeyAlias=$SshHostKeyAlias") }
$sshArgs += @("--", $SshHost)

try {
    # ---------- 1. 复用或建立隧道 ----------
    $existingStatus = Get-ApiStatusCode -Url $probeUrl -TimeoutMs 5000
    if ($existingStatus -eq 0 -and (Test-PortOpen -Port $LocalPort)) {
        if (Stop-StaleBotHeartTunnel -Port $LocalPort -RemotePort $RemoteApiPort -TargetHost $SshHost -ConnectHost $SshConnectHost -HostKeyAlias $SshHostKeyAlias -SshExecutablePath $sshPath -ExpectedArgs $sshArgs) {
            Write-Host "[1/3] 检测到残留失联的旧 BotHeart SSH 隧道，已自动清理并重建。" -ForegroundColor Yellow
        }
    }
    if (Test-ApiReachable -Status $existingStatus) {
        if ((Test-BotHeartTunnelOwner -Port $LocalPort -RemotePort $RemoteApiPort -TargetHost $SshHost -ConnectHost $SshConnectHost -HostKeyAlias $SshHostKeyAlias -SshExecutablePath $sshPath -ExpectedArgs $sshArgs) -and (Test-BotHeartIdentity -BaseUrl $apiBase)) {
            Write-Host "[1/3] 复用已有隧道：$apiBase（已核验属主 ssh.exe 与 BotHeart 身份，/api/status 返回 $existingStatus）" -ForegroundColor Green
        } else {
            Write-Host "[错误] 端口 $LocalPort 可达，但未能确认属于发往 $SshHost 的 BotHeart SSH 隧道；请换端口重试（-LocalPort 18081）。" -ForegroundColor Red
            exit 1
        }
    } elseif ($existingStatus -ne 0) {
        Write-Host "[错误] 本地端口 $LocalPort 上已有 HTTP 服务，但 /api/status 返回 $existingStatus（BotHeart 通常 200 / 401 / 403）。" -ForegroundColor Red
        Write-Host "        为避免盲目复用其他服务，脚本已中止。可用 -LocalPort 18081 换个端口重试。" -ForegroundColor Red
        exit 1
    } elseif (Test-PortOpen -Port $LocalPort) {
        Write-Host "[错误] 本地端口 $LocalPort 已被其他程序占用，且 /api/status 无 HTTP 响应。" -ForegroundColor Red
        Write-Host "        查看占用进程：netstat -ano | findstr :$LocalPort" -ForegroundColor Red
        Write-Host "        若那是一根残留的旧隧道（ssh 进程），先结束它；否则可用 -LocalPort 18081 换端口重试。" -ForegroundColor Red
        exit 1
    } else {
        $destination = if ($SshConnectHost) { $SshConnectHost } else { $SshHost }
        Write-Host "[1/3] 建立 SSH 隧道：127.0.0.1:${LocalPort} -> ${destination} 的 127.0.0.1:${RemoteApiPort}"
        $sshProcess = Start-Process -FilePath $sshPath -ArgumentList $sshArgs -PassThru `
            -WindowStyle Hidden -RedirectStandardError $sshErrorLog
        $createdTunnel = $true

        $deadline = (Get-Date).AddSeconds($ReadyTimeoutSec)
        $tunnelStatus = 0
        $tunnelVerified = $false
        while ((Get-Date) -lt $deadline) {
            if ($sshProcess.HasExited) { break }
            $tunnelStatus = Get-ApiStatusCode -Url $probeUrl -TimeoutMs 2000
            if (Test-ApiReachable -Status $tunnelStatus) {
                if ((Test-BotHeartTunnelOwner -Port $LocalPort -RemotePort $RemoteApiPort -TargetHost $SshHost -ConnectHost $SshConnectHost -HostKeyAlias $SshHostKeyAlias -ExpectedPid $sshProcess.Id -SshExecutablePath $sshPath -ExpectedArgs $sshArgs) -and (Test-BotHeartIdentity -BaseUrl $apiBase)) {
                    $tunnelVerified = $true
                    break
                }
            }
            Start-Sleep -Milliseconds 500
        }

        if (-not $tunnelVerified) {
            $detail = ""
            if (Test-Path $sshErrorLog) {
                $detail = (Get-Content $sshErrorLog -Raw -ErrorAction SilentlyContinue)
            }
            if ($sshProcess.HasExited) {
                Write-Host "[错误] SSH 隧道建立失败：ssh 已退出（退出码 $($sshProcess.ExitCode)）。" -ForegroundColor Red
            } else {
                Write-Host "[错误] SSH 隧道在 ${ReadyTimeoutSec} 秒内未就绪。" -ForegroundColor Red
                Stop-Process -Id $sshProcess.Id -Force -ErrorAction SilentlyContinue
            }
            if (-not [string]::IsNullOrWhiteSpace($detail)) {
                Write-Host "ssh 输出：" -ForegroundColor Red
                Write-Host $detail.Trim() -ForegroundColor Red
            }
            Write-Host "        检查 SSH 到 $destination 的连接，并确认生产 127.0.0.1:${RemoteApiPort} 正在运行。" -ForegroundColor Red
            exit 1
        }
        Write-Host "        隧道就绪（端口可达，/api/status 返回 $tunnelStatus）" -ForegroundColor Green
    }

    # ---------- 2. 本机绑定令牌与子进程环境 ----------
    $env:BOTHEART_API_URL = $apiBase
    $tokenBindingKey = $SshHost
    if ($SshConnectHost -or $SshHostKeyAlias) {
        $tokenBindingKey = "${SshHost}|${SshConnectHost}|${SshHostKeyAlias}"
    }
    $token = Get-BotHeartDeviceToken -Path $deviceTokenPath -SshHost $tokenBindingKey
    if ([string]::IsNullOrWhiteSpace($token)) {
        # 未绑定设备保持手动认证，不继承其他电脑的明文环境令牌。
        Remove-Item Env:BOTHEART_API_TOKEN -ErrorAction SilentlyContinue
        Write-Warning "当前电脑未绑定服务器令牌，面板需要手动认证。"
    } else {
        $env:BOTHEART_API_TOKEN = $token
        Write-Host "        已识别本机，自动填充已加密保存的令牌。" -ForegroundColor Green
    }
    if (-not [string]::IsNullOrWhiteSpace($env:BOTHEART_PANEL_URL)) {
        Write-Warning "检测到 BOTHEART_PANEL_URL，但 BOTHEART_API_URL 优先级更高，本次使用远程代理模式。"
    }

    # ---------- 3. 启动桌面应用 ----------
    Write-Host "[2/3] 启动 BotHeart.exe（远程模式：不启动 Docker / 本地后端 / NapCat）"
    $exeProcess = Start-Process -FilePath $ExePath -PassThru
    # 子进程已继承令牌，立即从当前脚本环境清除，防止后续重连 ssh.exe 或父 Shell 泄露令牌（R6-10）
    Remove-Item Env:BOTHEART_API_TOKEN -ErrorAction SilentlyContinue
    # 只探测管理读取，不重放任何业务请求；断网后保持窗口，联网后重建隧道。
    $nextTunnelCheck = Get-Date
    $failedChecks = 0
    $connectionLost = $false
    while (-not $exeProcess.WaitForExit(1000)) {
        if ((Get-Date) -lt $nextTunnelCheck) { continue }
        $nextTunnelCheck = (Get-Date).AddSeconds(5)
        $status = Get-ApiStatusCode -Url $probeUrl -TimeoutMs 5000
        $expectedPid = if ($createdTunnel -and $null -ne $sshProcess -and -not $sshProcess.HasExited) { $sshProcess.Id } else { 0 }
        $ownerMatches = Test-BotHeartTunnelOwner -Port $LocalPort -RemotePort $RemoteApiPort -TargetHost $SshHost -ConnectHost $SshConnectHost -HostKeyAlias $SshHostKeyAlias -ExpectedPid $expectedPid -SshExecutablePath $sshPath -ExpectedArgs $sshArgs
        if ((Test-ApiReachable -Status $status) -and $ownerMatches) {
            if ($connectionLost -and -not (Test-BotHeartIdentity -BaseUrl $apiBase)) {
                Write-Warning "重连探测端口未通过 BotHeart 身份校验，暂不标记恢复。"
            } else {
                $failedChecks = 0
                if ($connectionLost) {
                    Write-Host "远程连接已恢复，可在面板刷新读取最新状态。" -ForegroundColor Green
                    $connectionLost = $false
                }
                continue
            }
        }
        $failedChecks++
        if (-not $connectionLost) {
            Write-Warning "远程连接中断，正在等待网络恢复；不会重放业务请求。"
            $connectionLost = $true
        }
        if ($failedChecks -lt 3) { continue }
        # 连续 3 次探测失败：回收本启动器拥有的隧道，或仅当确认是失联的旧 BotHeart ssh 隧道时自动清理重建。
        if ($createdTunnel -and $null -ne $sshProcess -and -not $sshProcess.HasExited) {
            Stop-Process -Id $sshProcess.Id -Force -ErrorAction SilentlyContinue
            $sshProcess.WaitForExit()
        } elseif (Test-PortOpen -Port $LocalPort) {
            [void](Stop-StaleBotHeartTunnel -Port $LocalPort -RemotePort $RemoteApiPort -TargetHost $SshHost -ConnectHost $SshConnectHost -HostKeyAlias $SshHostKeyAlias -SshExecutablePath $sshPath -ExpectedArgs $sshArgs)
        }
        # 端口仍被其他外部程序占用时等待，不能盲目接管或杀掉其他应用。
        if (Test-PortOpen -Port $LocalPort) { continue }
        if ($null -ne $sshProcess) { $sshProcess.Dispose() }
        $sshProcess = Start-Process -FilePath $sshPath -ArgumentList $sshArgs -PassThru `
            -WindowStyle Hidden -RedirectStandardError $sshErrorLog
        $createdTunnel = $true
        $failedChecks = 0
    }
    $exeExitCode = $exeProcess.ExitCode
} finally {
    # ---------- 4. 只回收本次创建的隧道 ----------
    if ($createdTunnel -and $null -ne $sshProcess -and -not $sshProcess.HasExited) {
        Write-Host "[3/3] 关闭本次启动的 SSH 隧道（复用的隧道不受影响）"
        Stop-Process -Id $sshProcess.Id -Force -ErrorAction SilentlyContinue
    }
    Remove-Item Env:BOTHEART_API_TOKEN -ErrorAction SilentlyContinue
    Remove-Item $sshErrorLog -Force -ErrorAction SilentlyContinue
}

exit $exeExitCode
