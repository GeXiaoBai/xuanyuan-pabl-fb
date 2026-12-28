$ErrorActionPreference = 'Stop'

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Root = Split-Path -Parent $ScriptDir
$Assets = Join-Path $Root 'assets'
$Fastboot = Join-Path $Root 'bin\fastboot.exe'

function Get-FbOutput {
    param([string[]]$FbArgs)
    $out = & $Fastboot @FbArgs 2>&1
    return (($out | ForEach-Object { "$_" }) -join "`n")
}

function Invoke-Fb {
    param([string[]]$FbArgs, [switch]$AllowFail)
    Write-Host ("fastboot " + ($FbArgs -join ' '))
    $out = & $Fastboot @FbArgs 2>&1
    $code = $LASTEXITCODE
    if ($out) { $out | ForEach-Object { Write-Host $_ } }
    if ((-not $AllowFail) -and ($code -ne 0)) {
        throw ("fastboot {0} failed ({1})" -f ($FbArgs -join ' '), $code)
    }
}

function Test-Fastboot {
    $text = Get-FbOutput @('devices')
    $lines = @($text -split "`r?`n" | Where-Object { $_.Trim() -ne '' })
    return ($lines.Count -gt 0)
}

function Test-PablFastboot {
    if (-not (Test-Fastboot)) { return $false }
    $text = Get-FbOutput @('getvar', 'pabl-fb-version')
    return (($text -match 'pabl-fb-version:') -and ($text -notmatch 'FAILED'))
}

function Wait-Fastboot {
    param([int]$TimeoutSeconds = 150)
    Write-Host '等待设备进入 fastboot...'
    $end = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $end) {
        if (Test-Fastboot) {
            Write-Host 'fastboot 已连接。'
            return
        }
        Start-Sleep -Seconds 2
    }
    throw '等待 fastboot 超时，请确认手机已进入 fastboot。'
}

function Wait-PablFastboot {
    param([int]$TimeoutSeconds = 180)
    Write-Host '等待 PABL-FB fastboot...'
    $end = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $end) {
        if (Test-PablFastboot) {
            Write-Host 'PABL-FB 已连接。'
            return
        }
        Start-Sleep -Seconds 2
    }
    throw '等待 PABL-FB fastboot 超时。'
}

function Require-Asset {
    param([string]$Name)
    $path = Join-Path $Assets $Name
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
        throw ("缺少工具资产: assets\{0}" -f $Name)
    }
}

function Confirm-Step {
    param([string]$Message)
    Write-Host ''
    Write-Host $Message
    $answer = Read-Host '输入 YES 继续，其他任意键取消'
    if ($answer -ne 'YES') { throw '已取消。' }
}

function Start-FakeMode {
    param([ValidateSet('green', 'orange')][string]$Mode)

    Require-Asset 'jiesuo_gpt_both4.bin'
    Require-Asset 'abl_4.0.4.0.elf'
    Require-Asset 'boot_trailing_gki_v31.img'
    $gpt = Join-Path $Assets 'jiesuo_gpt_both4.bin'
    $abl = Join-Path $Assets 'abl_4.0.4.0.elf'
    $boot = Join-Path $Assets 'boot_trailing_gki_v31.img'
    $pabl = Test-PablFastboot

    if ($Mode -eq 'green') {
        Require-Asset 'misc_fastboot.bin'
        Confirm-Step ("将切换到伪回锁 Green/Locked，并清除 metadata/userdata/secdata。`n" +
            '此操作会清空手机数据，请确认已备份！')
        if (-not $pabl) {
            Invoke-Fb @('flash', 'partition:4', $gpt)
            Invoke-Fb @('flash', 'abl_ab', $abl)
            Invoke-Fb @('flash', 'boot_ab', $boot)
        } else {
            Invoke-Fb @('flash', 'raw_boot_ab', $boot)
        }
        Invoke-Fb @('flash', 'misc', (Join-Path $Assets 'misc_fastboot.bin'))
        Invoke-Fb @('reboot')
        Wait-PablFastboot
        foreach ($part in @('metadata', 'userdata', 'secdata')) {
            Invoke-Fb @('erase', $part) -AllowFail
        }
        Invoke-Fb @('oem', 'set-primary-boot', 'android')
        Invoke-Fb @('reboot')
        Write-Host '已发出 Green 模式启动命令，请等待 Android 启动。'
    } else {
        Require-Asset 'misc_orange.bin'
        Confirm-Step ("将切换到伪回锁 Orange/Unlocked（保留现有解锁态数据）。`n" +
            "如果当前数据是在 Green/Locked 下初始化的，Orange 无法解密；`n" +
            '如果当前是官方未解锁数据，请不要使用此模式。')
        if (-not $pabl) {
            Invoke-Fb @('flash', 'partition:4', $gpt)
            Invoke-Fb @('flash', 'abl_ab', $abl)
            Invoke-Fb @('flash', 'boot_ab', $boot)
        } else {
            Invoke-Fb @('flash', 'raw_boot_ab', $boot)
        }
        Invoke-Fb @('flash', 'misc', (Join-Path $Assets 'misc_orange.bin'))
        Invoke-Fb @('reboot')
        Write-Host '已发出 Orange 模式启动命令，请等待 Android 启动。'
    }
}

function Restore-Official {
    $names = @(
        'stock_gpt_both4_A.bin',
        'boot_stable_gki.img',
        'abl_official.img',
        'vbmeta.img',
        'vbmeta_system.img',
        'pvmfw.img',
        'misc_official.bin'
    )
    foreach ($name in $names) { Require-Asset $name }
    if (Test-PablFastboot) {
        throw ('当前处于 PABL-FB fastboot。请先重启进入 Android，再执行 ' +
            'adb reboot bootloader 进入原厂 fastboot 后重新运行本工具恢复官方。')
    }
    Confirm-Step ("将恢复官方 GPT、官方 ABL、官方 vbmeta/pvmfw 与稳定版 GKI。`n" +
        "若数据是 PABL-FB Green 下初始化的，官方 KeyMint 可能无法解密，`n" +
        '请先确认数据备份与兼容性。')

    Invoke-Fb @('flash', 'partition:4', (Join-Path $Assets 'stock_gpt_both4_A.bin'))
    foreach ($part in @('boot_a', 'boot_b')) {
        Invoke-Fb @('flash', $part, (Join-Path $Assets 'boot_stable_gki.img'))
    }
    foreach ($part in @('abl_a', 'abl_b')) {
        Invoke-Fb @('flash', $part, (Join-Path $Assets 'abl_official.img'))
    }
    Invoke-Fb @('flash', 'vbmeta_a', (Join-Path $Assets 'vbmeta.img'))
    Invoke-Fb @('flash', 'vbmeta_system_a', (Join-Path $Assets 'vbmeta_system.img'))
    Invoke-Fb @('flash', 'pvmfw_a', (Join-Path $Assets 'pvmfw.img'))
    Invoke-Fb @('flash', 'misc', (Join-Path $Assets 'misc_official.bin'))
    Invoke-Fb @('reboot')
    Write-Host '已发出恢复官方状态命令，请等待 Android 启动。'
}

if (-not (Test-Path -LiteralPath $Fastboot -PathType Leaf)) {
    Write-Host ("ERROR: 找不到 {0}" -f $Fastboot)
    exit 1
}

try {
    Write-Host 'Xuanyuan PABL-FB 伪回锁切换工具'
    Write-Host '===================================='
    Write-Host '[1] 开启伪回锁 Green/Locked（清除数据）'
    Write-Host '[2] 开启伪回锁 Orange/Unlocked（保留解锁态数据）'
    Write-Host '[3] 恢复官方分区表 + 官方 ABL + 稳定版 GKI'
    Write-Host '[0] 退出'
    $choice = (Read-Host '请选择').Trim()
    if ($choice -eq '0') { exit 0 }
    if ($choice -notin @('1', '2', '3')) {
        Write-Host '无效选择'
        exit 2
    }
    Wait-Fastboot
    if ($choice -eq '1') {
        Start-FakeMode green
    } elseif ($choice -eq '2') {
        Start-FakeMode orange
    } else {
        Restore-Official
    }
} catch {
    Write-Host ''
    Write-Host ("ERROR: {0}" -f $_.Exception.Message)
    exit 1
}
