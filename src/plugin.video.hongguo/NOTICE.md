# 来源与许可证

本插件是非官方的 Kodi 适配项目，遵循 **GPL-3.0-only**。
许可证全文见同目录的 `LICENSE`。

## 上游项目

- 项目：N3urda/hongguoTV
- 地址：https://github.com/N3urda/hongguoTV
- 本次移植基准：`eea73e6a45569a2cbbb9440f7cd5290c459b0b70`
- 基准提交时间：2026-09-23 15:23:15 +08:00
- 取得日期：2026-10-07

以下 Python 文件移植自上游 `kotlin-tv/core/src/main/kotlin/com/hongguotv/core/`：

| Python 文件 | 上游文件 |
| --- | --- |
| `resources/lib/client.py` | `ContentRepository.kt`、`ComicRank.kt` |
| `resources/lib/signer.py` | `Signer.kt`、`Bytes.kt` |
| `resources/lib/vendor_constants.py` | `VendorConstants.kt` |
| `resources/lib/aes_v3.py` | `AesV3.kt` |
| `resources/lib/media_crypto.py` | `MediaCrypto.kt`、`Bytes.kt` |
| `resources/lib/remote_video.py` | `RemoteVideo.kt` |

上游的请求签名、Spade URL / key 处理、MP4 CENC 处理又源自：

- 项目：woshishiq1/drpys
- 提交：`22261adfa31435e3b3ef5a730b8a2a75bcaf1715`
- 地址：https://github.com/woshishiq1/drpys/tree/22261adfa31435e3b3ef5a730b8a2a75bcaf1715
- 文件：`spider/js/红果果[短].js`
- 许可证：GPL-3.0

原上游的声明见 `kotlin-tv/NOTICE.md` 和 `server/vendor/NOTICE.md`；
本插件保留以上来源，没有把上游作者列作 Kodi 版本的维护者。

## 本次改动

2026-10-07：移植为 Python 3；新增 Kodi 视频目录、播放器解析路由、
本机流式服务、收藏与进度数据库、安装清单、设置、测试和打包工具。
MP4 处理增加了结构化索引检查、资源变化识别与分段读取约束。
默认首页隐藏当前返回空响应的漫剧专属搜索，保留漫剧榜单。

签名测试向量来自上游 `kotlin-tv/core/src/test/resources/signing.json`，
源包中保留其来源和许可证。媒体测试样本是 FFmpeg 生成的测试图形与正弦音，
不是平台剧集；公开测试密钥仅用于该人工样本。

## 运行时依赖

- Kodi Python API：https://kodi.tv/ / https://github.com/xbmc/xbmc
- PyCryptodome：https://www.pycryptodome.org/ / https://github.com/Legrandin/pycryptodome

PyCryptodome 由 Kodi / 发行版的 `script.module.pycryptodome` 提供，
本 ZIP 不重新分发其二进制文件。媒体 AES 使用该原生组件；
签名用到的 SM3 有独立纯 Python 实现，不依赖主机 OpenSSL 是否启用 SM3。

项目与红果平台无隶属关系。剧集、海报及商标归各自权利方所有。
本插件不包含平台视频文件、用户账号、登录凭据或预先生成的临时播放地址。
