# Kodi 自建插件仓库（jiajianbplus）

**已上线并跑通。** 所有地址直接可 GET，无需任何服务器。

| 用途 | 地址 |
|---|---|
| 仓库清单 | https://jiajianbplus.github.io/kodi-repo/addons.xml |
| 清单校验 | https://jiajianbplus.github.io/kodi-repo/addons.xml.md5 |
| 插件包目录 | https://jiajianbplus.github.io/kodi-repo/zips/ |
| **仓库插件 zip（Kodi 里装这个）** | https://jiajianbplus.github.io/kodi-repo/zips/repository.jiajianbplus/repository.jiajianbplus-1.0.0.zip |
| 源码仓库 | https://github.com/jiajianbplus/kodi-repo |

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
│  └─ plugin.video.demo/                # 业务插件（示例，可替换）
│     ├─ addon.xml
│     ├─ addon.py
│     └─ resources/{icon.png,fanart.jpg}
├─ build/make_repo.py                   # 打包 + 生成 addons.xml / md5
├─ .github/workflows/build.yml          # push 即构建并发布到 Pages
├─ nginx/kodi-repo.conf                 # 将来换自建服务器时备用
└─ docs/                                # 构建产物（git 忽略，由 CI 生成）
```

---

## Kodi 端安装

1. 设置 → 系统 → 插件 → **允许未知来源**（Kodi 19+ 必须开，否则装不上第三方仓库）；
2. 把上面那个 `repository.jiajianbplus-1.0.0.zip` 下载到本地（盒子可用浏览器下 / `adb push` / U 盘）；
3. Kodi → 插件 → 左上角盒子图标 → **从 zip 文件安装** → 选中该 zip；
4. 回到 插件 → **从仓库安装** → 即可看到 `plugin.video.demo`。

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



```powershell
# 1) 改插件代码
# 2) 抬 version（必须比线上高，Kodi 只认版本号，不认内容）
#    src/plugin.video.demo/addon.xml -> version="1.0.1"
python build/make_repo.py --check      # 本地校验
python build/make_repo.py              # 本地出包到 docs/，可先本地起服务验证
git add -A; git commit -m "demo: 1.0.1"; git push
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
| Kodi 提示「无法连接仓库」 | `addons.xml` / `.md5` 被缓存；或用了 `raw.githubusercontent.com`（会 302，Kodi 部分版本跟不动）。静态站点直链最稳 |
| 改了代码但 Kodi 没更新 | version 没抬；或 md5 文件内容不是 32 位十六进制 |
| 插件装上但图标空白 | `zips/<id>/` 下缺 `icon.png`（Kodi 未安装时从这儿取图），脚本会自动复制 |
| 插件目录名和 id 不一致 | Kodi 按 `<id>-<version>.zip` 找包，对不上就报下载失败。脚本会直接报错拦下 |
| Kodi 19/20/21 都想支持 | `xbmc.python` 写 `3.0.0` 可覆盖 19+；Kodi 18 是 Python 2，需要拆成另一个 addon id 单独发，同 id 不能多版本 |

GitHub Pages 默认给 `addons.xml` 约 10 分钟缓存，所以发版后 Kodi 最多晚 10 分钟看到——正常现象。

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
