HDMI + DP Link 3.3.0 | LibreELEC / Kodi
======================================

安装和使用
请保留 ZIP 原样，在 Kodi 的“插件 → 从 ZIP 文件安装”中选中安装包。
原插件 ID 保持不变，可直接升级 旧版。进入“程序插件 → HDMI + DP Link”。
多屏时选正在输出的端口。等待画面稳定后按“刷新”，用“详情”检查来源和原始值。
读取的是检测时的模式。打开插件可能使 Kodi 从影片刷新率切回桌面刷新率。

首页怎么读
大字是当前分辨率和刷新率。右侧显示输出颜色、连接速率、通道和画面压缩。
“推测”表示根据带宽或设备说明判断。“读到”表示驱动或显示器提供了状态。
仅一路有结果时，另一行会提示未提供，不代表连接有故障。读数不一致时先等画面稳定再刷新。
如果只有显示管线位深，首页会提示输出位深未知。详情里能看到管线位深和来源。

查看详情
“详情”与 Windows 版的“复制结果”采用相同顺序，先看传输模式、链路速率和 DSC 判断。
未压缩画面所需的最低带宽只计算有效像素。此数值与包含编码开销的链路总速率含义不同。
HDMI 2.1+ · FRL1 至 FRL6 表示这次采用 FRL。各档对应 3L3、3L6、4L6、
4L8、4L10、4L12，总线速率分别为 9、18、24、32、40、48 Gbps。
TMDS 表示当前未使用 FRL。1/40 的时钟比对应 HDMI 2.0 级高速 TMDS。
即使标称 HDMI 2.1，设备仍可能只使用 TMDS。仅凭 TMDS 不能定出标称版本。
设备声明上限来自 EDID。FRL 和 DSC 上限不能当作正在运行的档位。
DP 显示 RBR、HBR、HBR2、HBR3、UHBR10、UHBR13.5 或 UHBR20 及通道数。
DP 通道数是当前配置，不能证明每条通道锁定。总线速率包含编码开销。
若仅有通道数或单通道速率，保留已读到的部分和原始值。不据此计算总速率。
“输出”指驱动报告的输出位深，“管线”指显示引擎内部位深。
仅有管线位深时，输出位深仍未知。推断未压缩带宽时不会代入管线位深。

读数来源
HDMI 查内核 scdc_status 和 DDC。DDC 先匹配 EDID 基本块，再读取 SCDC
地址 0x54 的版本、0x31 和 0x40。TMDS 时另查 0x20 的时钟比。
两路可能访问相同的接收端寄存器。驱动不提供内核读数时仍可单独使用 DDC。
HDMI DSC 为推断。带宽足够容纳原始画面本身不足以判定 DSC 已关闭。
DP 查 AMD link_settings 或 Intel i915_display_info，以及映射到所选接口的
DRM AUX 设备。仅解析当前速率。DSC 读取来自驱动状态或直连 DPCD 0x160。
若没有可靠的状态，仅在无压缩画面带宽超出链路能力时给出带宽推断。
选择原生直连接口。功放、转接器、分配器可能只报告中间设备的状态。
不查询内置 eDP 或 MST 子输出。两路冲突、连接变化时不输出确定结论。
AMD、Intel、NVIDIA 的实际可读项取决于驱动、内核、文件权限及硬件。
NVIDIA 在 Linux 上使用 DRM 接口与对应的 DDC 或 AUX。部分专有驱动不公开这些接口。
有本地 X11、libXNVCtrl.so.0 和 NV-CONTROL 扩展时，按唯一 EDID 匹配显示器并查询。
没有 X11 的 GBM 会话跳过这一路。无需为此切换显示服务器。
NV-CONTROL 的 HDMI 信号类型可与 DDC 对照，单独读取时不能确认 FRL 数字档位。
NV-CONTROL 的 DP 速率优先读取属性 443，通道数读取属性 216。
仅旧速率属性 291 的 0x25、0x32、0x4A 按旧单位推算可能的 UHBR 档位。
标准 DPCD 0x100 中 0x01、0x04、0x02 分别表示 UHBR10、UHBR13.5、UHBR20。
两套速率码不能互换。详情中列出原始数据与位深来源。
本插件不联网、不提权，不加载模块或修改显示设置。适用 Kodi 19+ 的 Python 3 环境。

Install the ZIP directly in Kodi, then open Program add-ons → HDMI + DP Link.
Select the active HDMI or external DP output. Refresh after mode changes.
A single reading is labeled. Unavailable or conflicting values are never replaced with EDID limits.
DP uses mapped DRM AUX and optional AMD or Intel driver data. Local NVIDIA X11
sessions can also use NV-CONTROL if available. In GBM sessions only DRM paths are used.
Partial readings and legacy NVIDIA estimates are marked. Display pipe depth is separate
from output depth. The detailed report includes raw values and their sources.
No settings are changed. Driver-specific hardware support varies.

References
https://www.hdmi.org/blog/detail/139
https://github.com/torvalds/linux/blob/master/drivers/gpu/drm/display/drm_scdc_helper.c
https://github.com/torvalds/linux/blob/master/include/drm/display/drm_dp.h
https://github.com/NVIDIA/nvidia-settings/blob/main/src/libXNVCtrl/NVCtrl.h
https://github.com/NVIDIA/nvidia-settings/blob/main/src/gtk+-2.x/ctkdisplaydevice.c
https://docs.kernel.org/i2c/dev-interface.html

