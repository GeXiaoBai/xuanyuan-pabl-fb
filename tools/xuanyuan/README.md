# Xiaomi 15 Ultra（xuanyuan）构建与 CI 说明

该目录用于在 GitHub Actions 中构建可开机的 Xuanyuan PABL-FB v3.1 文件。公开仓库不包含闭源固件或原厂二进制；这些输入放在单独的私有 release 中，由 workflow 临时下载。

## 文件

- `.github/workflows/build-xuanyuan.yml`：GitHub Actions 构建、校验、打包与 artifact 上传。
- `tools/xuanyuan/trailing_boot_tool.py`：把 PABL-FB 前段、GKI boot 和 `PABT` 元数据打包成 96 MiB boot 分区镜像。
- `tools/xuanyuan/gki_tool.py`：GKI AVB 检查、重签与真机测试。
- `tools/xuanyuan/check_partition_table.py`：通过 fastboot 区分官方 GPT 与伪回锁 GPT。
- `tools/xuanyuan/xuanyuan_switch.ps1`、`xuanyuan-switch.bat`、`SWITCH_TOOL_README.txt`：最终 artifact 内的切换工具脚本，仅使用 Windows 自带 PowerShell，不依赖 Python。

公开仓库只保存源码、脚本和无闭源的构建元数据；不提交镜像、boot、GKI、GPT 或 `extracted/` 目录。

## 私有 seed release 输入

私有仓库默认名称为 `<owner>/xuanyuan-pabl-fb-seeds`，release tag 为 `seeds-v1`。如果要使用其他仓库或 tag，在 Actions 仓库变量中设置：

```text
FW_SEED_REPO
FW_SEED_TAG
```

需要以下四个资产：

| 资产 | 内容 | SHA-256 |
| --- | --- | --- |
| `sm8750-xiaomi-xuanyuan.tar.xz` | `OS4.0.5.0.XOACNXM` 15U 原厂 `uefi.elf` 与 `stock_dtb.dtb` 的最小 seed | `b0f638c1d300bc691e5cecd658663b3d20ad9549bbfd585c55e8f59f34423f46` |
| `GKI_boot_clean.img.xz` | 已清理 stock 布局并用 romtool 自签 AVB 的 GKI boot | `67430a6633c9051cddff1622d481e165a3b42bcaa180f07b89e7c5bf3d19698f` |
| `xuanyuan-flash-support.tar.xz` | 4.0.4.0 官方签名 `abl.elf`、恢复用官方 ABL/GKI/vbmeta/pvmfw、GPT、misc 与官方 fastboot | `bff4d302af76b70105b5867849c77e0ffa36bca2ba32a00505fea9a968597ad7` |

私有 release 资产只作为 CI 输入，不提交到公开仓库。运行 workflow 的仓库需要配置 Actions secret：

```text
FW_SEED_GH_TOKEN
```

该 token 只需要对私有 seed 仓库的 Release 具有读取权限。workflow 不创建 release，只上传保留 7 天的 Actions artifact。

## 15U 原生补丁

当前 profile 已按上游 review 定位并校验 `OS4.0.5.0.XOACNXM` 原厂 `uefi.elf` 的 15U 专用补丁偏移，提取阶段不再叠加任何 haotian 驱动。`PmicDxe` / `QcomChargerDxeLA` 均来自 15U 原厂固件，并同步使用对应的 15U patched hash。内层 Freeform 清单补齐到 88 项 RawFiles。

## 4.0.4.0 与 4.0.5.0 的区别

可以开机的是 **4.0.4.0 官方线刷包里的官方签名 `abl.elf`**。它仍包含 `LoadImageAndAuthVB1` 与 `NO_AVB` 路径。

卡刷包 `Whice_HyperOS_Xuanyuan_OS4.0.5.0.XOACNXM_17_dff2df5902.zip` 中的 `images/abl.img` 是 4.0.5.0 官方新版，已移除 `LoadImageAndAuthVB1`，只保留 AVB2 路径。单独刷它会进入官方 fastboot 并可能把活动槽标记为 `slot-unbootable`，不能替代 4.0.4.0 的旧官方 ABL。

同样，`PABL-FB` 不是 ABL 的替代物，而是 boot 分区里的 post-ABL UEFI。修改 ABL 或 XBL 会破坏官方签名链；当前不需要修改二者。

## 触发与产物

workflow 支持 `workflow_dispatch`，也会在 `main` push 时运行。成功后 artifact 名为 `xuanyuan-fakelock-switch-tool`，其中只有一个 `xuanyuan-fakelock-switch-tool.zip`。

解压后得到完整工具目录 `xuanyuan-fakelock-switch/`：

```text
xuanyuan-switch.bat
scripts\xuanyuan_switch.ps1
bin\fastboot.exe 及 DLL
assets\...
README.txt
SHA256SUMS.txt
```

运行 `xuanyuan-switch.bat` 后提供三种操作：

```text
[1] 切换伪回锁 Green/Locked（清除数据）
[2] 切换伪回锁 Orange/Unlocked（保留解锁态数据）
[3] 恢复官方 GPT + 官方 ABL + 稳定版 GKI
```

内部文件和原始 PABL-FB 构建中间产物不会在 artifact 中单独列出。需要保留当前解锁态数据时选择 Orange；当前 Green 测试版本在首次初始化前清除了 `metadata`、`userdata`、`secdata`。

## 许可与分发

公开仓库只有源码、脚本和元数据；原厂固件、GKI boot、GPT/misc 及兼容驱动来自私有 release。是否允许分发 Actions 产物或其中包含的厂商文件，取决于所在地法律、固件许可和项目许可；本仓库不对此作法律判断。
