# Kodi 自建插件仓库（jiajianbplus）

**已上线并跑通。** 所有地址直接可 GET，无需任何服务器。

| 用途 | 地址 |
|---|---|
| **仓库插件 zip（Kodi 里装这个，国内用）** | `https://gh-proxy.com/https://raw.githubusercontent.com/jiajianbplus/kodi-repo/dist/zips/repository.jiajianbplus/repository.jiajianbplus-1.2.5.zip` |
| 同上 · raw 直链（海外/挂代理） | `https://raw.githubusercontent.com/jiajianbplus/kodi-repo/dist/zips/repository.jiajianbplus/repository.jiajianbplus-1.2.5.zip` |
| 仓库清单（Kodi 仓库源，加速版） | https://gh-proxy.com/https://raw.githubusercontent.com/jiajianbplus/kodi-repo/dist/addons.xml |
| 仓库清单（raw 直链） | https://raw.githubusercontent.com/jiajianbplus/kodi-repo/dist/addons.xml |
| GitHub Pages 镜像（国内常被墙，仅海外备用） | https://jiajianbplus.github.io/kodi-repo/addons.xml |
| 源码仓库 | https://github.com/jiajianbplus/kodi-repo |

> ⚠️ zip 链接里的版本号（当前 1.2.5）必须和上表 / `src/repository.jiajianbplus/addon.xml` 的版本一致：
> 每次给仓库插件抬版本后，CI 会重建 dist，**旧版本号的 zip 会被清掉**，文档里写死的旧链接就会 404。
> 更新版本时记得同步改这里，或者直接从「仓库清单」里看最新文件名。

原理只有三个部件：

1. **`repository.jiajianbplus` 插件** —— 告诉 Kodi「仓库地址在哪」，装一次之后所有插件都能自动更新；
2. **`addons.xml`** —— 仓库清单，Kodi 只读它判断有哪些插件、有没有新版本；
3. **`zips/<addonid>/<addonid>-<version>.zip`** —— 实际插件包，文件名格式固定，不能改。

`build/make_repo.py` 负责 2 和 3 的生成，GitHub Actions 负责构建部署，日常只需要改插件代码 + 抬 version 号。

---

## 目录结构

```
kodi-repo/
├─ src/                                 # 唯一需要手写维护的地方
│  ├─ repository.jiajianbplus/          # 仓库插件本身
│  │  ├─ addon.xml
│  │  └─ resources/{icon.png,fanart.jpg}
│  └─ service.ysp.live/                 # 业务插件（每个插件一个目录）
│     ├─ addon.xml
│     ├─ service.py
│     └─ resources/...
├─ apps/                                # 配套 App（APK 等，不是插件，随 dist 一起发布）
├─ build/make_repo.py                   # 打包 + 生成 addons.xml / md5
├─ build/new_addon.py                   # 新插件骨架生成
├─ build/import_zip.py                  # 现成 zip 导入
├─ .github/workflows/build.yml          # push 即构建并发布到 Pages + dist
├─ nginx/kodi-repo.conf                 # 将来换自建服务器时备用
└─ docs/                                # 构建产物（git 忽略，由 CI 生成）
```

---

## 当前仓库里的插件

| addon id | 版本 | 说明 |
|---|---|---|
| `repository.jiajianbplus` | 1.2.5 | 仓库插件本身，单源（gh-proxy） |
| `service.ysp.live` | 1.3.24 | ysp-live 央视频直播网关（依赖 `pvr.iptvsimple` ≥ 20.0.0）因华视界源使用个人token停更 |
| `service.elecmonitor` | 4.4 | 播放信息监控 · 手机副屏（浏览器开 `http://本机IP:8099/` 看播放信息并暂停/拖进度/切集，含 115 网盘入口，配套 APK 见下，致谢小白大佬） |
| `plugin.video.hongguo` | 1.1.3 | 红果短剧（短剧/漫剧/AI 剧、真果鉴多站源） |
| `plugin.video.simplelive-arm64` | 0.3.0 | Simple Live 直播 · ARM64（Amlogic/CoreELEC 盒子） |
| `plugin.video.simplelive-arm32` | 0.3.0 | Simple Live 直播 · ARM32（armv7 老设备） |
| `plugin.video.simplelive-win64` | 0.3.0 | Simple Live 直播 · Win64（Windows 调试机） |
| `plugin.video.simplelive-linux64` | 0.3.0 | Simple Live 直播 · Linux x64（x86_64 Linux PC/NAS） |
| `plugin.video.fnmedia` | 0.7.19 | 飞牛影视（fnOS NAS 媒体库，致谢猫猫头大佬 Edward） |
| `plugin.video.juku-linux-x64` | 0.81.12 | 巨库 · Linux x86_64（自带 `daemon-linux-amd64`，致谢云佬） |
| `plugin.video.juku-windows-x64` | 0.81.4 | 巨库 · Windows x86_64（自带 `daemon-windows-amd64.exe`，致谢云佬） |
| `plugin.video.juku-android` | 0.79.1 | 巨库 · Android arm64/armv7（`.so`，非 Android 设备不要装，致谢云佬） |
| `skin.confluence.diy` | 2026.12.1.4 | Confluence 影院版皮肤（43 MB，带 Textures.xbt） |
| `script.skinvariables` | 2.2.8 | Skin Variables 皮肤变量工具（依赖 `script.module.jurialmunkey`、`script.module.infotagger`） |
| `script.arctic.installer` | 3.7.5 | LE 用的导火线 3 一键安装皮肤（内置离线包，致谢繁华大佬） |
| `script.hdmi.frl` | 3.3.0 | HDMI + DP Link 链路检测（读 TMDS / FRL1-6 / DP 速率，仅 Linux，致谢耶罗大佬） |
| `script.bilitv` | 0.3.4 | 哔哩哔哩 B 站 TV 版（扫码登录 / 分集 / 弹幕，依赖 `script.module.qrcode`，致谢 `.大佬`） |
| `plugin.program.systemtools` | 1.0.9 | System Tools 系统工具箱（致谢繁华大佬） |
| `service.clouddrive2` | 1.2.3 | CloudDrive2 服务端 · **ARM armv7 专用**（`bin/clouddrive` 45.6 MB 32 位，仅 ARM 盒子，致谢明斯克） |
| `service.clouddrive` | 22.1.1.0 | CloudDrive2 服务端 · **x86_64 专用**（LibreELEC / Kodi 22，`bin/clouddrive` 22.1 MB 64 位，systemd 拉起，Web 端口 19798） |
| `repository.juku` | 1.0.1 | 剧库插件源（第三方源，致谢云佬） |
| `repository.forbxy.ghproxy` | 1.3.0 | forbxy 插件源 GHProxy 版（第三方源，致谢晓佬） |

共计 22 条。最后两个是**别人的仓库源**，上架只是方便统一安装入口，装了它们的用户后续更新走原作者服务器。

> **两个 CloudDrive2 别装错**：`service.clouddrive` 是 **x86_64**（LibreELEC / Kodi 22 的 Intel/AMD 机器，`bin/clouddrive` 22.1 MB），`service.clouddrive2` 是 **ARM armv7**（CoreELEC / Amlogic 盒子，`bin/clouddrive` 45.6 MB）。两者 id 不同、架构不同，Kodi 没法按 CPU 架构过滤（`<platform>` 只区分操作系统），装错了服务起不来，`kodi.log` 里会是 `Exec format error` 或 `cannot execute binary file`。ARM 盒子只能装 `service.clouddrive2`，x86_64 只能装 `service.clouddrive`。

### 配套 App（不是 Kodi 插件）

`service.elecmonitor` 配套的安卓手机端不在 `addons.xml` 里 —— Kodi 仓库只认带 `addon.xml` 的插件包，APK 塞进去清单会校验失败，装的时候也只会报「不是有效插件」。所以它单独放在仓库的 `apps/` 目录，由 CI 原样拷到 `docs/apps/`，跟着 dist 一起发布：

| 用途 | 地址 |
|---|---|
| 播放信息监控 · 手机端 2.8 APK（加速） | `https://gh-proxy.com/https://raw.githubusercontent.com/jiajianbplus/kodi-repo/dist/apps/elecmonitor-phone-2.8.apk` |
| 同上 · raw 直链 | `https://raw.githubusercontent.com/jiajianbplus/kodi-repo/dist/apps/elecmonitor-phone-2.8.apk` |

装法：

1. 手机浏览器打开上面的链接下载 APK（70 KB，极小），允许「安装未知应用」后装上；
2. 插件在 Kodi 里跑起来后，手机和盒子/PC 需在**同一局域网**，用 `http://盒子IP:8099/` 也能直接看（纯网页版，不装 APK 也能用）；
3. APK 只是把那个网页包成原生壳 + 桌面小组件，用来常驻/加桌面快捷方式。

以后 APK 更新：把新文件丢进 `apps/`（建议命名 `<插件简称>-phone-<版本>.apk`），改本表地址，push 即可 —— `apps/**` 已在 CI 的触发路径里，会自动重新部署。

> **巨库为什么要分三个包**：它每个平台的构建都把自己的 daemon 打进了根级 `bin/`（linux 是 `daemon-linux-amd64`、windows 是 `daemon-windows-amd64.exe`、android 是两个 `.so`），三份版本号也不一致（0.81.12 / 0.81.4 / 0.79.1），合并不了。Kodi 会按 `<platform>` 过滤，所以在 x86_64 机器上只看得到 windows/linux-x64，在 aarch64 盒子上只看得到 android 那条。

> **注意**：`plugin.video.juku-android` 的 `<platform>` 是原作者写的 `all`，在 CoreELEC 上会显示且能装，但 `.so` 是 Android NDK/bionic 编译的，CoreELEC 是 glibc，**装了跑不起来**。CoreELEC 盒子需要 `linux-aarch64` 版（`daemon.py` 候选表里已有 `daemon-linux-arm64`，但上游未放出该包，暂缺）。

---

## Kodi 端安装

1. 设置 → 系统 → 插件 → **允许未知来源**（Kodi 19+ 必须开，否则装不上第三方仓库）；
2. 把 `repository.jiajianbplus-<版本号>.zip` 下载到本地（盒子可用浏览器下 / `adb push` / U 盘）；版本号以第 7–8 行链接为准（当前 **1.2.5**，仓库插件每次发版都会变，旧版本 zip 会被 CI 清掉）；
3. Kodi → 插件 → 左上角盒子图标 → **从 zip 文件安装** → 选中该 zip；
4. 回到 插件 → **从仓库安装** → 即可看到上面那 21 个插件（仓库插件本身除外）。

之后每次发版，Kodi 启动时和每天检查一次 `addons.xml`，发现更高 version 提示更新；也可手动 插件 → 左侧「检查更新」。

---

## 添加新插件

### 全新插件：一条命令生成骨架

```powershell
python build/new_addon.py --id plugin.video.myplugin --name "我的插件"
```

支持类型：`--type video|audio|program|script|service`（默认 video）。会自动生成 `addon.xml`、入口 py、以及按 id 取色的 `icon.png`(512×512) / `fanart.png`(1280×720)，四类插件的 extension point 和入口文件名都已对齐：

| type | extension point | 入口文件 |
|---|---|---|
| video / audio / program | `xbmc.python.pluginsource` | `addon.py` |
| script | `xbmc.python.script` | `default.py` |
| service | `xbmc.service`（`start=startup`） | `service.py` |

生成后补 summary/description、换掉占位图，然后：

```powershell
python build/make_repo.py --check
git add -A; git commit -m "add plugin.video.myplugin: 1.0.0"; git push
```

### 手上有现成的 zip：一条命令导入

```powershell
python build/import_zip.py "C:\Users\Administrator\Documents\deepseek-harness\default-workspace\service.ysp.live-1.3.25.zip"
```

它会自动：识别并剥掉外面多余的那层目录、校验 `id`/`version`、比对本地版本（新旧版本会警告并拒绝）、把文件摊进 `src/<addonid>/`。

| 参数 | 作用 |
|---|---|
| `--force` | 目录已存在时覆盖 |
| `--dry-run` | 只看会做什么，不写文件 |

> **打包结构（踩过坑，务必记住）**：Kodi 从 zip 安装插件时，压缩包顶层必须**有且只有一个文件夹**，即 `<addonid>/addon.xml`。flat 结构（`addon.xml` 裸露在压缩包根）会被拒绝，日志里是：
>
> ```
> CAddonInstaller: installing addon failed 'xxx.zip' - itemsize: 2, first item is folder: false
> ```
>
> 依据是 `xbmc/addons/AddonInstaller.cpp` 的 `InstallFromZip()`：`items.Size() != 1 || !items[0]->m_bIsFolder` 就直接返回 false。官方镜像 mirrors.kodi.tv 的包也是这个结构。
>
> `make_repo.py` 打包时会自动补上这一层，并在构建后自检顶层条目数。而 `src/<addonid>/` 里保持扁平（`addon.xml` 直接在该目录下），不要手工在里面再套一层。

### 已有插件搬进来

1. **整个目录拷到 `src/<addonid>/`**，目录名必须与 `addon.xml` 里的 `id` 完全一致，否则 Kodi 找不到包（`--check` 会直接报错拦下）；
2. **`addon.xml` 三项自检**：
   - 必须有 `<extension point="xbmc.addon.metadata">`，否则 Kodi 列表里没有简介和图标；
   - `assets` 里写的 `icon` / `fanart` 文件要真实存在；
   - `<import addon="xbmc.python" version="3.0.0"/>` —— 原来是 `2.x` 的**必须改**，并确认代码是 Python 3（`print` 语句、`urllib2`、`iteritems`、`unicode()` 这些都要改写）；
3. **别把垃圾打进去**：`.git`、`__pycache__`、`*.pyc`、本地测试脚本，脚本会自动跳过常见项，其余手工清；
4. `python build/make_repo.py --check` 自检 → `git push`。

### 加完后 Kodi 端要做什么

已经装过仓库插件的盒子**不用重装**。等它下次自动检查（启动时 / 每 24 小时）或手动「检查更新」，新插件就会出现在「从仓库安装」里。

### 同一插件多平台：平台变体（VARIANTS）

Kodi 的 `addons.xml` 对同一个 addon id 只保留版本最高的一条，`<datadir>` 的取包路径也固定为 `zips/<addonid>/<addonid>-<version>.zip`，没有「按平台挑文件」的机制。所以想把一个插件按平台拆包，只能拆成不同的 id。

`build/make_repo.py` 里用 `VARIANTS` 声明这种派生关系，源码仍然只维护一份：

```python
VARIANTS = {
    "plugin.video.simplelive": [
        {"suffix": "-arm64", "name": "Simple Live 直播 (ARM64)", "keep_bin": ["linux-aarch64"]},
        {"suffix": "-arm32", "name": "Simple Live 直播 (ARM32)", "keep_bin": ["linux-armv7"]},
        {"suffix": "-win64", "name": "Simple Live 直播 (Win64)", "keep_bin": ["windows-x86_64"]},
        {"suffix": "-linux64", "name": "Simple Live 直播 (Linux x64)", "keep_bin": ["linux-x86_64"]},
    ],
}
```

命中 `VARIANTS` 的目录**本身不再单独出包**，只出下面列的每个变体：id 变成 `原id + suffix`，显示名替换成 `name`，`resources/bin/` 下不在 `keep_bin` 里的平台目录不打包。变体的 `addon.xml` 是改写之后才塞进 zip 的——否则 Kodi 会按包内的原 id 落地安装，和清单里的变体 id 对不上。

两条硬性要求：

- 插件代码里**不能写死自己的 `plugin://` 地址**。要拆变体就一律从 `xbmcaddon.Addon().getAddonInfo('id')` 取，否则 `RunPlugin` 会去调一个没装的 id。
- 变体 id 允许连字符（`plugin.video.simplelive-arm64` 这种，Kodi 接受，盒子上 `service.aml-vnc`、`service.liblzma-fix` 都是），但带连字符的 id 不能当 Python 包名用，别去 `import` 它。

### 发新版（更新已入库的插件）

```powershell
# 1) 改插件代码
# 2) 抬 version（必须比线上高，Kodi 只认版本号，不认内容）
#    src/service.ysp.live/addon.xml -> version="1.3.25"
python build/make_repo.py --check      # 本地校验
python build/make_repo.py              # 本地出包到 docs/，可先本地起服务验证
git add -A; git commit -m "service.ysp.live: 1.3.25"; git push
```

手上的活是打好的 zip 的话，更省事：

```powershell
python build/import_zip.py "xxx-1.3.25.zip" --force
python build/make_repo.py --check
git add -A; git commit -m "service.ysp.live: 1.3.25"; git push
```

CI 跑完 Kodi 端就能收到更新。

版本号规则（`major.minor.patch`，纯数字加点）：

- 改 bug / 小改动 → `1.0.0 → 1.0.1`
- 加功能 → `1.0.1 → 1.1.0`
- 只允许递增。**版本号没变，Kodi 永远不会重新下载。**

### push 必须走代理

国内直连 `github.com` 的 git 服务会被 reset（`api.github.com` 不受影响），本仓库已配好仓库级代理：

```powershell
git config http.proxy http://127.0.0.1:7897    # 本仓库生效，不动全局
git config --get http.proxy                    # 查看
git config --unset http.proxy                  # 换端口/关代理时清掉
```

换节点端口变了记得同步改，否则 push 会卡住。凭据已由 Windows 凭据管理器提供（`jiajianbplus`），不用重复输入。

---

## 几个一定会踩的坑

| 现象 | 原因 |
|---|---|
| 装仓库后看不到插件 | `addons.xml` 里版本与 zip 内 `addon.xml` 版本不一致；或 zip 内多套了一层目录（zip 根必须直接是 `addon.xml`） |
| 刷了仓库但新插件不出现在列表里 | **当时正停在仓库列表页**（`addons://repository...`）。Kodi 的仓库更新任务在界面占用时只写 checksum、不重建插件清单，日志里一条错都没有。退回主菜单再刷，或直接重启 Kodi |
| 手工解压装上的插件收不到更新 | 手工装（含解压到 `addons/`）不会建立 `addonlinkrepo` 关联，Kodi 不认它来自本仓库。必须让 Kodi 走「从仓库安装」，或手工补 `addonlinkrepo(idRepo, idAddon)` 并置 `installed.origin=1` |
| 手工解压装上的插件显示为禁用 | 手工装会让 `installed.enabled=0`。用 JSON-RPC `Addons.SetAddonEnabled` 置 `true` 即可，别去改数据库 |
| Kodi 提示「无法连接仓库」 | `addons.xml` / `.md5` 被缓存；或用了 `raw.githubusercontent.com`（会 302，Kodi 部分版本跟不动）。静态站点直链最稳 |
| 改了代码但 Kodi 没更新 | version 没抬；或 md5 文件内容不是 32 位十六进制 |
| 插件装上但图标空白 | `zips/<id>/` 下缺 `icon.png`（Kodi 未安装时从这儿取图），脚本会自动复制 |
| 插件目录名和 id 不一致 | Kodi 按 `<id>-<version>.zip` 找包，对不上就报下载失败。脚本会直接报错拦下 |
| Kodi 19/20/21 都想支持 | `xbmc.python` 写 `3.0.0` 可覆盖 19+；Kodi 18 是 Python 2，需要拆成另一个 addon id 单独发，同 id 不能多版本 |

GitHub Pages 默认给 `addons.xml` 约 10 分钟缓存，所以发版后 Kodi 最多晚 10 分钟看到——正常现象。

---

## 国内访问与加速源（实测结论）

### github.akams.cn 这类站不能直接给 Kodi 用

三条实测证据：

1. 它用 `?url=` 前端跳转格式（`https://github.akams.cn/?url=<完整链接>`），返回的是 33KB 的 **HTML 页面**，不是文件内容 → Kodi 拿到会解析失败；
2. 路径拼接格式 `https://github.akams.cn/<完整链接>` 直接 **404**；
3. 更根本的原因：这类加速站只反向代理 `github.com` / `raw.githubusercontent.com`，**没有任何一家代理 `*.github.io`**。所以只要主站还是 GitHub Pages，加速站就无从下手。

### 只用单源 gh-proxy（多源会互相拖死）

`repository.jiajianbplus/addon.xml` 里**只有一个 `<dir>`**，全部指向 `gh-proxy.com` + `dist` 分支的 raw。这是踩坑后的定论：

Kodi 的 `CRepository::FetchIfChanged()` 对多个 `<dir>` 是「全有或全无」——它会把每个 dir 的 checksum 都取一遍，**任何一个读失败就整体返回 `STATUS_ERROR`**，整个仓库更新作废，并且进入 1 小时退避。所以「主备双源」在 Kodi 里不是冗余，是串联，备源抖动会把主源一起拖死。实测加第二个源后，盒子侧刷新直接卡死不再更新。

| 源 | 地址 | 实测耗时 | 清单缓存 |
|---|---|---|---|
| **唯一源** | `gh-proxy.com` + `raw(dist 分支)` | 1.7s（盒子侧 20s 内可见新 md5） | 60s |
| 备选（仅人工备份，不写进 `<dir>`） | GitHub Pages | 3.5–8.4s（波动大） | ~10min |

反面案例：`repository.forbxy.ghproxy` 里写了三组 `<dir>`，但它用 `minversion`/`maxversion` 把每组的适用 Kodi 版本错开了（21.0–21.90 / 21.90.1–22.90），同一台机器只有一组生效——那是多源的**正确**用法。没有版本范围限定就写多个 dir，就会互相拖死。

### 为什么多出一个 dist 分支

加速站只认 `raw.githubusercontent.com`，所以 CI 每次构建会额外 force push 一个**只含产物**的 `dist` 分支，主分支保持干净。raw 地址形如：

```
https://raw.githubusercontent.com/jiajianbplus/kodi-repo/dist/addons.xml
```

### 各家 CDN 能不能用（同一台机器实测）

| 服务 | 结果 | 能否用于 addons.xml |
|---|---|---|
| `gh-proxy.com/<url>` | ✅ 1.7s，内容正确 | **可以**，`s-maxage=60` |
| `cdn.jsdelivr.net/gh/<user>/<repo>@dist/...` | ✅ 1.2s，内容正确 | **不行**，`s-maxage=43200`（12 小时），更新会延迟半天 |
| `github.akams.cn/?url=` | ❌ 返回 HTML | 不行 |
| `github.akams.cn/<url>` | ❌ 404 | 不行 |
| `ghfast.top` / `hub.gitmirror.com` / `ghp.ci` / `github.moeyy.xyz` | ❌ SSL 握手失败 | — |
| `ghproxy.net` / `gh.llkk.cc` | ❌ 超时 | — |
| `raw.githubusercontent.com` 直连 | ❌ 25s 超时 | 不行，国内不稳 |

jsDelivr 唯一合适的用法是只扛 `datadir`（zip 文件名带版本号，命中永久缓存也无害），清单不要放它上面。

### 发版后有 1–3 分钟的清单不一致窗口

gh-proxy 对不同文件独立缓存。刚 push 完可能出现「md5 已更新、addons.xml 还是旧的」这种情况（实测约 2 分 20 秒才同步）。此时盒子若正好检查更新，可能漏掉一次；下次发版 md5 再变会自动补上。**发版后等 2–3 分钟再让 Kodi 检查更新最稳。**

### 想彻底解决速度，换托管而不是堆加速站

公益加速站随时会挂（上面 10 个里 6 个已经不可用），只适合当备源：

- **阿里云 OSS / 腾讯云 COS 静态托管**：国内最快最稳，几块钱/月，`addons.xml` 和 `.md5` 必须设 `Cache-Control: no-store`；
- **Cloudflare Pages**：比 github.io 略好，但治标不治本；
- **自建 nginx**：见 `nginx/kodi-repo.conf`。

---

## 换托管 / 加国内镜像

产物 `docs/` 是纯静态文件，扔哪都行：

- **NAS / VPS + nginx**：`docs/*` 拷到 `/var/www/kodi-repo/`，套用 `nginx/kodi-repo.conf`（重点：`addons.xml` 和 `.md5` 必须 `no-store`）。
- **局域网盒子**：Kodi 支持 `http://192.168.1.10:8080/` 内网地址，`addon.xml` 里写内网 IP 即可，不占公网。
- **Cloudflare Pages / Netlify / Vercel**：构建命令 `python build/make_repo.py`，输出目录 `docs`。
- **Gitee**：Pages 免费版已停（只剩付费 Pro），但可当纯文件直链用 —— 把 `docs/` 推到 Gitee 后把地址改成 `https://gitee.com/jiajianbplus/kodi-repo/raw/main/docs/`。注意 raw 对未登录访问大文件有限制，zip 超过 1MB 可能拉不动。

换任何地址都要同步改 `src/repository.jiajianbplus/addon.xml` 里那三个 URL，否则仓库插件会指向旧站。

---

## 脚本参数

```
python build/make_repo.py              # 构建（默认 src -> docs），保留历史版本 zip
python build/make_repo.py --clean      # 先清空 docs 再构建
python build/make_repo.py --check      # 只校验 addon.xml 和资源，不写文件（CI 先跑这步）
```
