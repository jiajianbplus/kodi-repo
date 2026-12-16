# Simple Live for Kodi

一个 Kodi 视频插件（`plugin.video.simplelive`），把 [dart_simple_live](https://github.com/zjj3555/dart_simple_live)
的直播聚合能力搬到 Kodi 上：浏览分类、热门直播间、搜索，并直接播放，支持弹幕。

支持 **哔哩哔哩 / 斗鱼 / 虎牙 / 抖音 / 快手** 五个平台。

实测环境：

| 平台 | Windows x64 / Kodi 21.3 | CoreELEC 22 (aarch64) / Kodi 22 |
|---|---|---|
| 斗鱼 | ✅（1920x1080） | ✅（1920x1080） |
| 哔哩哔哩 | ✅ | ✅ |
| 虎牙 | ✅ | ✅（4K 3840x2160） |
| 抖音 | ✅ | ✅（1920x1080） |
| 快手 | ✅ | ✅（2560x1440） |

五个平台均实测连续播放 40 秒以上、时钟持续推进（不是"播放器开着但卡住"）。
弹幕在两端均可用；海报墙与分类墙在两端均已实测渲染。

---

## 4.5 海报墙界面

Kodi 的插件列表是由**用户当前皮肤**绘制的，插件无法让它变成"海报墙"。所以本插件自带一个
自定义窗口（`resources/skins/Default/720p/LiveGrid.xml`），由 `resources/lib/grid.py`
通过 `xbmcgui.WindowXML` 加载和填充。

```
┌────────────────────────────────────────────────────────────────┐
│ Simple Live 直播   [哔哩哔哩]  斗鱼  虎牙  抖音  快手   搜索     │  ← 顶部平台切换
├────────────────────────────────────────────────────────────────┤
│  ┌──────────┐   ┌──────────┐   ┌──────────┐                    │
│  │封面      │标题│主播      │   │ ...      │                    │  ← 海报卡片
│  │          │人气│          │   │          │                    │     （每张缩略图+
│  └──────────┘   └──────────┘   └──────────┘                    │      标题/主播/人气）
│        ...                                                   │
├────────────────────────────────────────────────────────────────┤
│ 确定 播放 │ 菜单 清晰度/分类/刷新 │ ←→ 切换平台 │ 返回 退出      │
└────────────────────────────────────────────────────────────────┘
```

点卡片会先弹**清晰度选择**（自动/原画/蓝光/…），再交给插件的播放逻辑播放。
播放时窗口保持在播放器下方，退出播放后回到海报墙。

### ⚠️ 插件入口绝不能开 doModal()

这是本项目踩过的**最严重的坑**，值得单独说明：

插件入口是 `xbmc.python.pluginsource`。Kodi 调用插件时会**等待它返回**才会渲染目录。
而 `xbmcgui.WindowXML.doModal()` 是**阻塞**的，永不返回 —— 于是 Kodi 一直等，
整个 GUI 卡死转圈。**PC 和 CE 盒子都中过这个招**。

正确做法是**两步交接**：

```python
# 1) 先结束目录列表，让 Kodi 的调用立即返回
xbmcplugin.endOfDirectory(_HANDLE, succeeded=False)
# 2) 再用 RunPlugin 把"开窗口"这件事交给一个独立的调用去干
xbmc.executebuiltin('RunPlugin(plugin://plugin.video.simplelive/?action=opengrid)')
```

那个独立调用没有人在等，它的 `doModal()` 阻塞就无害了。
`tools/test_addon_logic.py` 里有 `test_no_blocking_modal()` 专门守这个回归。

### 焦点陷阱（另一个真实 bug）

窗口类里我曾写成 `self.window.getControl(...)`。但 `WindowXML` 子类**本身就是窗口**，
`self.window` 这个属性只存在于 `GridController` 上 —— 结果是
`AttributeError: 'LiveGridWindow' object has no attribute 'window'`，
面板永远拿不到、焦点 id 恒为 0（没有高亮，遥控器按上下也没反应）。

而且 `onInit` 触发时皮肤**还没把面板建好**，`getControl` 也会失败；面板要过几百毫秒才可用。
所以实现上要：**等面板就绪 → 再 setFocus → 失败就重试**。

---
---

## 1. 架构

最关键的技术约束：**斗鱼和抖音的接口需要真正的 JavaScript 引擎**。

| 平台 | 是否需要 JS | 说明 |
|---|---|---|
| 斗鱼 | **是** | 每次请求从 `douyu.com/swf_api/homeH5Enc` 拉一段混淆 JS，**运行时求值**出签名。连读房间详情都绕不开。 |
| 抖音 | **是**（部分） | 内置约 600 KB 混淆的 `webmssdk`，用于搜索、部分接口与弹幕（`a_bogus`）。 |
| 哔哩哔哩 | 否 | wbi 签名只是 md5 + 固定表。 |
| 虎牙 | 否 | 难点是 TARS RPC。 |
| 快手 | 否 | 纯 HTTP + HTML 解析，但风控最严。 |

```
Kodi (Python 插件)  ──stdout JSON──▶  simple-live-sidecar（Dart 编译，单一可执行文件）
                                            │
                                            └── simple_live_core（上游 GPL-3.0 库）
                                                  └── 纯 Dart JS 解释器（跑签名 JS）
```

### 1.1 为什么用纯 Dart 的 JS 解释器（重要）

上游用 `dart_quickjs` 绑定**原生** QuickJS，通过 Dart 的 native-assets build hook 编译 C。
这条路有两个硬伤：

1. 该 hook 在 Windows 上只认 MSVC，且固定传 `--target=x86_64-pc-windows-msvc`，MinGW gcc 不被接受；
2. 每个目标平台都要单独编译一份 `.so/.dll`，于是 aarch64（CoreELEC、Android）需要额外的 C 交叉工具链。

改成**纯 Dart 的 `js_interpreter`** 后这两个问题都消失了，sidecar 变成**单一自包含可执行文件**，
不需要任何配套动态库。已实测它能算出真实签名：

```
斗鱼: ub98484234('9999','10000000000000000000000000001501','<ts>')
   -> v=220120261013&did=10000000000000000000000000001501&tt=...&sign=c228564da30dcbe61d9209dc35ca1bfa
抖音: getABogus(query, ua) -> 164 字符的 a_bogus
```

实现见 `third_party/dart_quickjs_puredart/`。

**一个坑**：该解释器预置了 `module` / `exports`，导致 CryptoJS 这类 UMD 包走 CommonJS 分支、
不创建全局变量，下一次 `eval` 就取不到 `CryptoJS`。解法是在求值前 `delete module; delete exports;`。

---

## 2. 目录结构

```
addon/plugin.video.simplelive/     # 插件源码
  addon.py                         # 入口 / 路由
  resources/
    settings.xml                   # Cookie 与弹幕设置
    lib/
      sidecar.py                   # 调用 Dart 解析程序
      player.py                    # 防盗链请求头 + 播放器选择
      danmaku.py                   # 弹幕 -> ASS 字幕渲染
      danmaku_service.py           # 播放期间常驻的弹幕服务
sidecar/bin/sidecar.dart           # JSON CLI（含 danmaku 流式命令）
third_party/dart_quickjs_puredart/ # 纯 Dart JS 运行时（替代原生 QuickJS）
repo/                              # 上游 simple_live_core 源码
tools/                             # 构建 / 测试 / 部署脚本
```

---

## 3. 构建

```powershell
python tools/fetch_repo.py          # 抓上游源码（走 ghproxy 镜像）
python tools/get_dart_sdk.py        # 装 Dart SDK（走 flutter-io.cn 镜像）
python tools/get_mingw.py           # 装 MinGW gcc（Windows 宿主需要）

cd sidecar
$env:DART_RUN_CWD='D:\ce_simple_live\sidecar'
python ..\tools\dart_run.py compile exe bin\sidecar.dart -o ..\build\sidecar\simple-live-sidecar.exe
python ..\tools\dart_run.py compile exe bin\sidecar.dart --target-os linux --target-arch arm64 `
       -o ..\build\sidecar-linux-arm64\simple-live-sidecar
cd ..

python tools/build_addon.py --zip   # 打包（含两个平台的二进制）
python tools/install_addon.py       # 装到本机 Kodi
```

产物：`build/plugin.video.simplelive.zip`

### 3.1 部署到 CoreELEC

```powershell
python tools/deploy_ce.py           # 上传 + 安装 + 校验
python tools/run_ce_verify.py       # 在盒子上实测各平台播放
python tools/ce_final_check.py      # 汇总检查（播放 + 弹幕）
```

Kodi 的 JSON-RPC 只监听盒子的 127.0.0.1，所以验证脚本是先上传再在盒子上执行的
（`tools/kodi_verify_remote.py`）。

---

## 4. 播放实现要点

### 4.1 防盗链请求头

侧车只对**哔哩哔哩和虎牙**返回 headers，斗鱼/抖音/快手返回空，所以 `player.py`
内置各平台默认值。Kodi 的写法是 URL 管道语法：

```
<url>|Header=Value&Header2=Value2
```

用 `&` 分隔、**第一个 `=`** 分隔键值，键值都会被 URL 解码，所以值必须 percent-encode。

### 4.2 播放器选择

- **HLS（.m3u8）** → `inputstream.adaptive`，同时设置 `manifest_headers` 与 `stream_headers`。
- **FLV** → **不能**用 `inputstream.adaptive`（它是分片流解复用器），交给默认播放器。
- 必须 `setContentLookup(False)`，否则 Kodi 会自己发探测请求（不带我们的头，常 403）。

### 4.3 清晰度与线路

点直播间会先进**清晰度选择页**（自动 / 原画 / 蓝光 / 超清 / 高清…），选中后进**线路页**
（列出各 CDN 镜像节点），再播放。斗鱼的 原画/蓝光 可能是同一个文件（`_4000.flv`），
而 超清/高清 分别是 `_2000.flv` / `_900.flv` —— 这是斗鱼服务端的行为，不是插件问题。

### 4.4 弹幕

Kodi 没有可用的 2D 覆盖层 API，唯一路径是 **ASS 字幕**（Kodi 用 libass，
支持 `\move`/`\pos`）。

难点是**直播没有稳定时间零点**：ASS 事件带绝对时间戳，而直播播放时钟从播放那刻开始。
解法是**滚动窗口**：保留最近约 9 秒的弹幕，每 1.5 秒重写一次 ASS 文件，
每条事件都相对「写入时刻」重新计时。副作用是最多延迟一个刷新间隔。

> 若看不到弹幕，请在 Kodi 设置里把「字幕样式覆盖」设为**关闭**或**仅位置**，
> 否则 libass 会重排弹幕位置。

---

## 5. 已知问题

### 5.1 斗鱼曾无法播放 —— 已修复（CDN 不支持 Range）

**现象**：CoreELEC 盒子上播放约 2 秒后自动退出；PC 上约 9–10 秒后卡住。

**根因**（从盒子日志确认）：

```
CCurlFile::CReadState::FillBuffer - Failed: Failure when receiving data from the peer(56)
CCurlFile::CReadState::FillBuffer - Failed: Requested range was not delivered by the server(33)
```

斗鱼 CDN **不响应 HTTP Range 请求**（直接返回整个响应体），而 Kodi 的 curl 输入层
在探测和缓冲时**总会发 Range**，于是读取失败、播放器立刻 EOF 退出。
其他四个平台的 CDN 支持 Range，所以一直正常。

**排查过程中排除的假设**（都做了实测）：防盗链头、URL 过期（144 秒后仍 200）、
清晰度、镜像线路、IPv6、弹幕干扰、管道语法、解码器、`ffmpegdirect`、
`seekable=0`。

**修复**：内置一个**本地中继**（`resources/lib/relay.py`）。中继自己用 Python 抓上游
（实测可用），把数据缓冲起来，再以**持续流式**的方式提供给 Kodi，
并正确应答 Kodi 发来的 Range 请求。Kodi 因此看到一个"正常支持 Range"的源。

两个关键实现细节：

1. **必须持续流式输出**，不能"应答一个固定长度响应然后关闭"—— 后者会让 Kodi
   读到 EOF，几秒后停止播放（这正是最初 5 秒退出的原因）。
2. **首次写入要尽快**。Kodi 的解复用器要读开头几个字节才能识别流；如果第一次读取
   阻塞太久，它会放弃，视频线程根本不会创建（症状是日志停在 `Creating Demuxer`）。
   所以第一次读的超时设得很短（0.5 秒），之后才放宽。

只有斗鱼走中继（见 `player.py` 的 `NEEDS_RELAY`），其余平台直接连 CDN。

### 5.2 分类浏览曾是普通列表 —— 已修复

需求是分类的每一级都保持海报墙样式。实现上开了第二个"分类模式"的窗口，
逐级下钻，`返回` 逐级回退。

### 5.3 分类墙空白 —— 已修复（线程陷阱）

**现象**：分类窗口能打开，但面板永远是空的（日志 `categories painted: 0`）。

**根因**：`xbmcgui` **只能在调用 `doModal()` 的那个线程里访问**。
我最初把"取分类"和"画面板"都放在工作线程里 —— 网络请求成功、返回了 10 个分类，
但对面板的 `addItems()` **静默失败**，既不报错也不绘制。

**修复**：工作线程只做网络请求，结果通过共享变量交回 GUI 线程，
由 GUI 线程负责绘制（`_pump_categories` / `_pump_rooms` 用 `xbmc.sleep` 轮询等待）。

`test_addon_logic.py` 里的 `test_grid_paints_on_gui_thread()` 会记录每次 `addItems()`
所在线程，一旦有非 GUI 线程绘制就失败，防止回归。

### 5.4 分类卡片没有图标 —— 已修复

**现象**：分类墙只显示文字标题（网游竞技、娱乐天地…），没有图片。

**根因**：所有平台的**顶级分类本身就没有图片**，图片只在子分类上。
实测统计：

| 平台 | 顶级分类有图 | 子分类有图 |
|---|---|---|
| 斗鱼 | 0 / 11 | 506 |
| 虎牙 | 0 / 4 | 373 |
| 哔哩哔哩 | 0 / 12 | 464 |

**修复**：`category_cover()` 让顶级分类**借用其第一个子分类的图标**作为封面，
子分类用自己的图。只有当整棵子树都没有图时才留空。
同时把卡片缩略图区域放大（152x86 → 168x144），方形图标能完整显示。

### 5.5 选了 2K60 却播放 1080p —— 已查明（并修正了误导性的画质列表）

**现象**：选「原画2K60」或「自动（最高画质）」，实际播放出来是 1080p。

**根因**：斗鱼端的问题，不是插件解析错误。实测（解析每个档位直播流的 H.264 SPS，
见 `tools/probe_stream_resolution.py`）：

| 档位 | 实际码率 | 实际分辨率 | 实际流 |
|---|---|---|---|
| 原画2K60 | 4000 kbps | **1920x1080** | 同一个流 |
| 蓝光8M | 4000 kbps | **1920x1080** | 同一个流 |
| 蓝光4M | 4000 kbps | **1920x1080** | 同一个流 |
| 超清 | 2000 kbps | 1280x720 | |
| 高清 | 900 kbps | 960x540 | |

也就是说：斗鱼给这个房间宣传了 5 个档位，实际只有 3 个不同的流，
而且标称「2K60」的那档就是 4000kbps / 1080p。

**排除的假设**（都做了实测）：`hevc=0` 硬编码（改成 `hevc=1` 后档位与分辨率完全一样，
说明不是 HEVC 导致）、线路镜像、URL 签名、清晰度索引越界。

**已做的修正**：既然拿不到 2K，至少不能骗用户。新增 `tiers` 命令，
**一次性解析所有档位**并按「实际流」去重，清晰度列表现在显示为：

```
自动（最高画质）
原画2K60 · 4000kbps（同 蓝光8M/蓝光4M）
超清 · 2000kbps
高清 · 900kbps
```

即：相同的流合并成一条并注明别名，同时显示**真实码率**。
这样列表里每一项都对应一个真正不同的流，不会再让人以为选错了。

> 备注：能否拿到 2K 取决于主播的推流设置与斗鱼对匿名观众的限速，
> 插件侧无法绕过。若主播确实推了 2K 且平台放行，选原画即可拿到。

### 5.6 分类每一级都重新载入插件、返回键直接退出 —— 已修复

**现象**：进入分类后，每下一级都像重新进了一次插件；在任何一级按返回都退回视频插件界面。

**根因**：每一级都用 `RunPlugin(action=openrooms)` 开了一个**新的插件调用**
（即新的 Python 进程）。所以：
* 每级都要重新启动进程 + 重新请求网络（这就是「每级都慢」）
* 新调用替换了旧窗口，返回键自然只能退出到插件列表

**修复**：把「分类列表」和「某分类的直播间」都放进**同一个窗口**，
用 `_view` 区分当前显示哪种，并用栈记录来路：

```
分类根 → 进入分类 → 进入子分类 → 显示该分类直播间
   ↑返回    ↑返回      ↑返回        （返回键逐级回退，不再退出插件）
```

只有栈空了，返回键才真正关闭窗口。实测（`tools/ce_verify_navlogic.py`）：

```
step=root  view=categories depth=0 nodes=11
step=drill view=categories depth=1 nodes=119
step=rooms view=rooms      depth=2 rooms=120
step=back1 ret=True view=categories depth=1     ← 回到分类列表，没有退出插件
step=back2 ret=True view=categories depth=0
```

### 5.7 每级加载缓慢 —— 已修复（两级缓存）

**量化**：先测出时间到底花在哪 ——

| 操作 | 耗时 |
|---|---|
| `sites`（纯进程启动） | 0.31s |
| `categories` | 3.15s |
| `recommend` | 3.18s |

结论：**进程启动只占 0.3 秒，几乎全部是网络请求**。所以优化方向是缓存，不是做常驻进程。

**修复**：分类树加了两级缓存 —— 内存（同一窗口内逐级浏览）+ 磁盘
（跨插件调用；这一步才是关键，因为原来每级都是新调用）。

实测：`cold=3.18s warm=0.00s`，即重复进入分类从 3.2 秒降到瞬时。

### 5.8 播放时按返回没有弹出皮肤确认框 —— 已启用

**现象**：播放直播时按返回直接退出，没有弹出皮肤自带的确认框
（`custom_1126_Confirm.xml`），尽管设置里开关是开的。

**排查结论**：与插件无关 —— 插件从不调用 `Player.Stop`（已核对代码）。
真正原因在盒子皮肤设置里：

* 皮肤对话框 `custom_1126_Confirm.xml` 的第一条动作是
  `<onload condition="Skin.HasSetting(backstopplay) + [Player.Paused|Player.Playing]">stop</onload>`
* 按键映射 `/storage/.kodi/userdata/keymaps/gen.xml` 里
  `fullscreenvideo` 段的返回键确实映射为 `ActivateWindow(1126)`（即会打开对话框）
* 但皮肤设置 `backstopplay = false` —— 所以对话框**打开了却立刻停止播放、不询问**

**修复**：把该皮肤设置改为 `true`（`tools/ce_enable_backstop.py`，会自动备份），
UI 里的开关与存储值就一致了。改完需重载皮肤或重启 Kodi 生效。

### 5.9 弹幕开关开着却不显示 —— 已修复（进程生命周期问题）

**现象**：弹幕开关开着，播放时完全看不到弹幕，也没有实时加载。

**根因**：弹幕读取线程跑在**播放用的插件调用**里。
但 Kodi 在插件调用返回后就会结束该进程 —— 线程随之被杀。
所以弹幕最多闪现一两秒，通常一条都看不到。
（侧车本身没问题：手工运行 `danmaku` 命令能正常收到消息。）

**修复**：改成和其他长任务同样的**两步交接**：

1. `prepare()` 在播放调用里**同步**写好一个（暂时没有内容的）ASS 字幕文件并返回路径 ——
   必须同步，因为 Kodi 不会加载播放开始时还不存在的字幕文件
2. 弹幕的持续抓取交给**独立的 `?action=danmaku` 调用**，它自己持有侧车进程、
   持续重写 ASS 文件，直到播放结束

实测（`tools/ce_verify_danmaku.py`）：worker 调用出现、侧车进程存在、
`live.ass` 弹幕条数持续增长（0 → 2 → 3 → 5）。

另外顺手修掉了 `bufsize=1` 在二进制模式下报的 `RuntimeWarning`。

### 5.10 其他

- **只能在第三方仓库分发**。官方 Kodi 仓库禁止预编译二进制，本插件自带 Dart 产物。
- **目前有 Windows x64 与 Linux aarch64 二进制**。Android（10+ 的 W^X 限制）与 iOS/tvOS
  （不允许 fork/exec）基本无解；树莓派 32 位需要另编。
- **抖音搜索/部分内容需要 Cookie**（在设置里填）。
- 斗鱼走本地中继，因此首帧比直连稍慢（约 5–8 秒完成解析与预热）。

---

## 6. 测试脚本

| 脚本 | 作用 |
|---|---|
| `smoke_sidecar.py` | 侧车命令冒烟（17 项） |
| `test_playurls.py` | 五平台取真实播放地址 |
| `test_stream_fetch.py` | 用插件真实请求头抓流，验防盗链 |
| `test_addon_logic.py` | 用假 `xbmc*` 模块跑插件真实代码（40 项，含卡死与焦点回归） |
| `test_danmaku_ass.py` | 校验生成的 ASS 结构、颜色、转义 |
| `test_danmaku_timing.py` | 校验滚动窗口的时间行为 |
| `verify_in_kodi.py` / `verify_decoding.py` | PC 上 Kodi 内浏览/播放/解码验证 |
| `verify_grid_playback.py` | PC 上海报墙 → 播放 全链路 |
| `verify_no_freeze.py` | PC/CE 都能用：确认插件不再卡死、窗口打开且有焦点 |
| `screenshot_kodi.py` | 截取 Kodi 画面（验证界面用） |
| `run_ce_verify.py` / `run_ce_grid_verify.py` | CE 盒子上汇总验证 |
| `ce_final_check.py` | CE 上播放 + 弹幕汇总 |
| `check_douyu_tiers.py` | 检查各清晰度是否真的不同 |
| `ce_*` 系列 | 斗鱼问题排查用的诊断脚本 |
| `deploy_ce.py` / `install_addon.py` / `build_addon.py` | 部署与打包 |

---

## 7. 许可

上游 [dart_simple_live](https://github.com/zjj3555/dart_simple_live) 是 **GPL-3.0**。
本插件复用其库并分发编译产物，因此**同样以 GPL-3.0 发布**。

本项目仅供学习交流，不提供任何账号、付费或写入操作；内容版权归各平台及主播所有。
