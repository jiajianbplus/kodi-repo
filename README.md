# Kodi 自建插件仓库模板

一套可直接上线的 Kodi 自建仓库脚手架。原理只有三个部件：

1. **`repository.<yourid>` 插件** —— 告诉 Kodi「仓库地址在哪」，用户装一次之后所有插件都能自动更新；
2. **`addons.xml`** —— 仓库清单，Kodi 只读它来判断有哪些插件、有没有新版本；
3. **`zips/<addonid>/<addonid>-<version>.zip`** —— 实际插件包，文件名格式固定，不能改。

`build/make_repo.py` 负责 2 和 3 的生成，CI 负责部署，日常你只需要改插件代码 + 抬 version 号。

---

## 目录结构

```
kodi-repo-template/
├─ src/                              # 手写，唯一需要你维护的地方
│  ├─ repository.jiajianbplus/           # 仓库插件本身
│  │  ├─ addon.xml
│  │  └─ resources/{icon.png,fanart.jpg}
│  └─ plugin.video.demo/             # 你的业务插件（示例）
│     ├─ addon.xml
│     ├─ addon.py
│     └─ resources/{icon.png,fanart.jpg}
├─ build/
│  └─ make_repo.py                   # 打包 + 生成 addons.xml / md5
├─ .github/workflows/build.yml       # push 即构建并发布到 GitHub Pages
├─ nginx/kodi-repo.conf              # 自建服务器时用的 nginx 片段
└─ docs/                             # 构建产物（git 忽略）
   ├─ addons.xml
   ├─ addons.xml.md5
   └─ zips/
      ├─ repository.jiajianbplus/repository.jiajianbplus-1.0.0.zip
      └─ plugin.video.demo/plugin.video.demo-1.0.0.zip
```

---

## 上线三步

### 1. 改成你自己的标识和地址

| 位置 | 改成 |
|---|---|
| 目录名 `src/repository.jiajianbplus` | 你的仓库 id，如 `repository.myrepo`（**目录名必须等于 addon id**） |
| `src/repository.jiajianbplus/addon.xml` 里的 `id` / `name` | 上面那个 id + 显示名 |
| 同上文件里三个 `https://jiajianbplus.github.io/kodi-repo/...` | 你的真实静态地址 |
| `src/plugin.video.demo/*` | 换成你的插件（或直接删掉这个示例） |

改完全局替换一下 `myaddons` 即可，`make_repo.py` 不需要动。

### 2. 推上 GitHub 并开启 Pages

```powershell
cd C:\Users\Administrator\Doubao\chats\2026-12-16\new-chat\kodi-repo-template
git init -b main
git add .
git commit -m "init kodi repo"
git remote add origin https://github.com/jiajianbplus/kodi-repo.git
git push -u origin main
```

然后仓库 **Settings → Pages → Source 选「GitHub Actions」**。推送后 Actions 自动构建，站点地址是
`https://jiajianbplus.github.io/kodi-repo/`，此时 `https://jiajianbplus.github.io/kodi-repo/addons.xml` 应能直接打开。

> 仓库名如果不是 `kodi-repo`，记得同步改 `addon.xml` 里的三个 URL。

### 3. Kodi 端安装

1. 设置 → 系统 → 插件 → **允许未知来源**（Kodi 19+ 需要，否则装不上第三方仓库）；
2. 下载 `https://jiajianbplus.github.io/kodi-repo/zips/repository.jiajianbplus/repository.jiajianbplus-1.0.0.zip` 到本地（手机/盒子可用浏览器或 adb push）；
3. Kodi → 插件 → 左上角盒子图标 → **从 zip 文件安装** → 选中这个 zip；
4. 回到 插件 → **从仓库安装** → 就能看到 `plugin.video.demo`，装上即可。

之后你发布新版本，Kodi 会在启动时和每天检查一次 `addons.xml`，发现更高 version 就会提示更新；也可手动 插件 → 左侧「检查更新」。

---

## 发布新版本

```powershell
# 1) 改插件代码
# 2) 抬 version（必须比线上高，Kodi 只认版本号，不认内容）
#    src/plugin.video.demo/addon.xml -> version="1.0.1"
python build/make_repo.py --check     # 本地先校验
python build/make_repo.py             # 本地构建到 docs/，可先本地起服务验证
git add -A; git commit -m "plugin.video.demo: 1.0.1"; git push
```

CI 构建完成后 Kodi 端就能收到更新。

版本号规则（`major.minor.patch`，纯数字加点）：

- 改 bug / 小改动 → `1.0.0 → 1.0.1`
- 加功能 → `1.0.1 → 1.1.0`
- 只允许递增，**不能降级也不能原地打补丁**：版本号没变，Kodi 永远不会重新下载。

---

## 几个一定会踩的坑

| 现象 | 原因 |
|---|---|
| 装仓库后看不到插件 | `addons.xml` 里版本与 zip 内 `addon.xml` 版本不一致；或 zip 内多套了一层目录（zip 根必须直接是 `addon.xml`） |
| Kodi 提示「无法连接仓库」 | `addons.xml` / `.md5` 被 CDN 或浏览器缓存；或用了 `raw.githubusercontent.com`（会 302，Kodi 部分版本跟不动）。静态站点直链最稳 |
| 改了代码但 Kodi 没更新 | version 没抬；或者 md5 文件内容不是 32 位十六进制 |
| 插件装上但图标空白 | `zips/<id>/` 下缺 `icon.png`（Kodi 未安装时从这儿取图），脚本会自动复制 |
| 插件目录名和 id 不一致 | Kodi 按 `<id>-<version>.zip` 找包，对不上就报下载失败。脚本会直接报错拦下 |
| Kodi 19/20/21 都想支持 | `xbmc.python` 写 `3.0.0` 可覆盖 19+；Kodi 18 是 Python 2，需要拆成另一个 addon id 单独发，不能同 id 多版本 |

---

## 不想用 GitHub Pages 怎么办

产物 `docs/` 是纯静态文件，扔哪都行：

- **NAS / VPS + nginx**：把 `docs/*` 拷到 `/var/www/kodi-repo/`，套用 `nginx/kodi-repo.conf`（重点是 md5 和 addons.xml 必须 `no-store`）。
- **局域网盒子**：Kodi 支持 `http://192.168.1.10:8080/` 这种内网地址，`addon.xml` 里写内网 IP 即可，不占公网。
- **Cloudflare Pages / Netlify / Vercel**：构建命令 `python build/make_repo.py`，输出目录 `docs`。
- **Gitee Pages**：国内速度快，但免费版功能受限且需实名，能用则用。

如果走 Cloudflare 之类的 CDN，务必确认它对 `.md5` 不做长时间缓存，否则更新会延迟数小时。

---

## 脚本参数

```
python build/make_repo.py              # 构建（默认 src -> docs），保留历史版本的 zip
python build/make_repo.py --clean      # 先清空 docs 再构建
python build/make_repo.py --check      # 只校验 addon.xml 和资源，不写文件（CI 里先跑这步）
```
