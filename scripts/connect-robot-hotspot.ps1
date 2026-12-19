[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateNotNullOrEmpty()]
    [string]$Ssid,

    [string]$AdbPath = (Join-Path $PSScriptRoot '..\.tools\platform-tools\adb.exe'),

    [int]$TimeoutSeconds = 25
)

$ErrorActionPreference = 'Stop'

function Invoke-Adb {
    param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Arguments)
    & $script:ResolvedAdb @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "adb failed with exit code $LASTEXITCODE"
    }
}

$ResolvedAdb = (Resolve-Path -LiteralPath $AdbPath).Path
$deviceLines = @(& $ResolvedAdb devices | Select-Object -Skip 1 | Where-Object { $_ -match "\sdevice$" })
if ($deviceLines.Count -ne 1) {
    throw "Expected exactly one authorized ADB device, found $($deviceLines.Count). Run '$ResolvedAdb devices -l'."
}

Write-Host '用途：把小乐机器人 wlan0 切换到指定热点。脚本会备份配置，连接失败则恢复原网络。'
Write-Host '不会启动麦克风、扬声器、头部或底盘动作。USB ADB 在 Wi-Fi 切换期间保持连接。'
Invoke-Adb shell auth

$securePassword = Read-Host "请输入热点 '$Ssid' 的 WPA2 密码（不会回显）" -AsSecureString
$passwordPointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($securePassword)
$plainPassword = $null
$derive = $null
try {
    $plainPassword = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($passwordPointer)
    if ($plainPassword.Length -lt 8 -or $plainPassword.Length -gt 63) {
        throw 'WPA2 password must contain 8 to 63 characters.'
    }
    $ssidBytes = [Text.Encoding]::UTF8.GetBytes($Ssid)
    $passwordBytes = [Text.Encoding]::UTF8.GetBytes($plainPassword)
    $derive = [Security.Cryptography.Rfc2898DeriveBytes]::new(
        $passwordBytes,
        $ssidBytes,
        4096,
        [Security.Cryptography.HashAlgorithmName]::SHA1
    )
    $ssidHex = -join ($ssidBytes | ForEach-Object { $_.ToString('x2') })
    $pskHex = -join ($derive.GetBytes(32) | ForEach-Object { $_.ToString('x2') })

    $remoteTemplate = @'
set -eu
iface=wlan0
current_id="$(wpa_cli -i "$iface" status | sed -n 's/^id=//p' | head -n 1)"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
backup="/userdata/wpa_supplicant.conf.before-hotspot-$stamp"
cp -p /userdata/wpa_supplicant.conf "$backup"

new_id="$(wpa_cli -i "$iface" add_network | tail -n 1)"
case "$new_id" in
  ''|*[!0-9]*) echo "add_network failed: $new_id" >&2; exit 20 ;;
esac

rollback() {
  wpa_cli -i "$iface" remove_network "$new_id" >/dev/null 2>&1 || true
  if [ -n "$current_id" ]; then
    wpa_cli -i "$iface" select_network "$current_id" >/dev/null 2>&1 || true
  fi
}
trap rollback INT TERM HUP

[ "$(wpa_cli -i "$iface" set_network "$new_id" ssid __SSID_HEX__ | tail -n 1)" = OK ] || { rollback; exit 21; }
[ "$(wpa_cli -i "$iface" set_network "$new_id" psk __PSK_HEX__ | tail -n 1)" = OK ] || { rollback; exit 22; }
[ "$(wpa_cli -i "$iface" set_network "$new_id" scan_ssid 1 | tail -n 1)" = OK ] || { rollback; exit 23; }
[ "$(wpa_cli -i "$iface" select_network "$new_id" | tail -n 1)" = OK ] || { rollback; exit 24; }

remaining=__TIMEOUT__
while [ "$remaining" -gt 0 ]; do
  state="$(wpa_cli -i "$iface" status)"
  state_id="$(printf '%s\n' "$state" | sed -n 's/^id=//p' | head -n 1)"
  wpa_state="$(printf '%s\n' "$state" | sed -n 's/^wpa_state=//p' | head -n 1)"
  ip_address="$(printf '%s\n' "$state" | sed -n 's/^ip_address=//p' | head -n 1)"
  if [ "$state_id" = "$new_id" ] && [ "$wpa_state" = COMPLETED ] && [ -n "$ip_address" ]; then
    wpa_cli -i "$iface" save_config >/dev/null
    trap - INT TERM HUP
    echo "HOTSPOT_CONNECTED"
    echo "backup=$backup"
    printf '%s\n' "$state" | grep -E '^(ssid|id|wpa_state|ip_address)='
    ip route
    exit 0
  fi
  sleep 1
  remaining=$((remaining - 1))
done

echo 'New hotspot did not become ready; restoring the previous network.' >&2
rollback
exit 25
'@
    $remoteScript = $remoteTemplate.Replace('__SSID_HEX__', $ssidHex).
        Replace('__PSK_HEX__', $pskHex).
        Replace('__TIMEOUT__', [string][Math]::Max(5, $TimeoutSeconds))
    $remoteScript | & $ResolvedAdb shell /bin/bash -s
    if ($LASTEXITCODE -ne 0) {
        throw "Robot hotspot switch failed with exit code $LASTEXITCODE; the previous network was selected again."
    }
}
finally {
    if ($derive) { $derive.Dispose() }
    if ($passwordPointer -ne [IntPtr]::Zero) {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($passwordPointer)
    }
    $plainPassword = $null
    $securePassword = $null
}

