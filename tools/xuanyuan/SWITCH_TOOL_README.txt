Xuanyuan PABL-FB 伪回锁切换工具
================================

运行方式：
  1. 解压整个工具目录，保持 bin/、assets/、scripts/ 的相对位置不变。
  2. 手机进入 fastboot（官方 fastboot 或 PABL-FB fastboot 均可识别）。
  3. Windows 双击 xuanyuan-switch.bat 即可运行。

使用 Windows 自带的 PowerShell（Windows 10/11 默认提供），不需要 Python。
命令行 fastboot 已随工具放在 bin/ 下。

菜单：
  [1] 开启伪回锁 Green/Locked（清除数据）
      刷入伪回锁 GPT、4.0.4.0 官方签名 ABL、PABL-FB v3.1 + GKI 组合 boot、
      Green misc；重启进入 PABL-FB fastboot 后清除
      metadata/userdata/secdata，然后设置 Android 为主启动目标。
      此操作会清除手机数据。

  [2] 开启伪回锁 Orange/Unlocked（保留解锁态数据）
      刷入相同的伪回锁 GPT/ABL/boot，但使用 Orange misc，直接启动 Android。
      适合原先解锁态（Orange）数据；不能用于 Green/Locked 数据。

  [3] 恢复官方
      刷入官方 GPT、稳定版 GKI boot、官方 ABL、官方 vbmeta/vbmeta_system/
      pvmfw 和官方 misc。保留 GKI，但回到官方分区表与官方安全启动状态。
      如果数据是在 PABL-FB Green/Locked 下初始化的，官方 KeyMint 可能无法
      解密，请先备份并评估。

注意：
  - 4.0.5.0 卡刷包里的 images/abl.img 不支持 NO_AVB，不能替代本工具中的
    4.0.4.0 官方签名 abl_4.0.4.0.elf。
  - 伪回锁 GPT 操作仍属于高风险操作，请先备份数据、确认电量充足。
  - 如果 fastboot 检测到多个设备，请先断开其他设备。
