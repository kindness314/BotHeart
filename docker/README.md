# BotHeart 本地镜像构建

在候选工作树的根目录运行以下命令。构建需要 Linux `amd64` Docker Engine 和 BuildKit，以及对基础镜像仓库、PyPI、Debian Snapshot 和上游发布包的访问。三个示例标签仅用于本地验收。

```sh
docker buildx build --load --platform linux/amd64 -f docker/Dockerfile -t botheart-candidate:local .
docker buildx build --load --platform linux/amd64 -f docker/Dockerfile.executor -t botheart-executor-candidate:local .
docker buildx build --load --platform linux/amd64 -f docker/Dockerfile --target sandbox-rootfs -t botheart-sandbox:local .
```

主镜像内置 QQ NT、NapCat、Xvfb、FFmpeg、Qdrant 和 Docker 沙箱 rootfs。默认入口沿用线上启动脚本，先启动容器内各服务，再通过 `/opt/venv/bin/python -m botheart.main` 启动应用。独立执行器使用当前候选的 `executor.py` 和 `executor_network.py`，并沿用线上 cgroup 入口。两个镜像应从同一份候选源码构建。原生 Docker 沙箱可以单独构建 `sandbox-rootfs` 阶段，使用时将 `BOTHEART_SANDBOX_IMAGE` 指向构建标签。主镜像入口在内嵌 Docker 中首次导入 rootfs，复用已有 `/var/lib/docker` 卷时会继续使用其中现有的 `botheart-sandbox:latest`。验证当前 runner 时请使用独立的新卷。

基础镜像使用 OCI 摘要，Debian 软件包来自固定日期的签名快照，Python 依赖固定版本。YSU SDK 使用公开提交 `ee07091873bad400a3de96b72cb4126400446318`，构建时校验源码归档的 SHA-256。Qdrant、Docker 和 gVisor 发布包也在解压前校验。`PIP_INDEX_URL`、`YSU_SDK_ARCHIVE_URL`、`QDRANT_MIRROR`、`DOCKER_CE_MIRROR` 和 `GVISOR_ARCHIVE_URL` 可切换来源，归档镜像站须提供校验和完全匹配的文件。镜像基线按版本和内容摘要可重复获取，构建时间戳和 Python wheel 构建输出可能导致最终镜像摘要不同。

每个 Dockerfile 使用同名 `.dockerignore` 限定上下文。镜像只接收所需源码、面板资源、依赖清单和入口脚本。生产数据、`.env`、Android 签名材料、QQ 登录态、模型缓存、沙箱令牌以及 B 站和 YSU 中继凭据由运行环境单独管理。

## 从 Git 快照启动本地 Compose

在独立仓库的干净检出中运行以下命令。Compose 将应用与 Qdrant 放在同一项目网络内，面板仅发布到 `127.0.0.1:18080`。应用使用模拟模型，QQ、主动联系和沙箱关闭。应用和 Qdrant 分别使用专用命名卷。

```sh
docker compose -f docker/compose.local.yaml build botheart
docker compose -f docker/compose.local.yaml up -d --no-build
docker compose -f docker/compose.local.yaml logs -f botheart
```

打开 `http://127.0.0.1:18080/`。可以通过 `BOTHEART_LOCAL_PORT` 更换宿主端口，并通过 `BOTHEART_LOCAL_ADMIN_TOKEN` 提供本地管理令牌。未设置时，首次启动会在应用卷的 `/app/data/admin_token.txt` 生成令牌。执行 `docker compose -f docker/compose.local.yaml down` 停止容器并保留数据卷。需要回退时，从上一受验提交构建成独立镜像标签，配合该版本的数据库快照使用。

## 本地检查

```sh
docker buildx build --check --platform linux/amd64 -f docker/Dockerfile .
docker buildx build --check --platform linux/amd64 -f docker/Dockerfile.executor .
docker run --rm --network none --entrypoint /opt/venv/bin/python botheart-candidate:local -c 'import botheart.main, cryptography, faster_whisper, ysu_sdk'
docker run --rm --network none --entrypoint python botheart-executor-candidate:local -c 'from botheart.sandbox.executor import ExecuteRequest; assert {"network", "files"} <= set(ExecuteRequest.model_fields)'
```

执行器完整验收需要独立的 Linux cgroup v2 容器、可用的 gVisor 和网络隔离配置、相同的独立测试令牌，以及测试宿主对应的 `SANDBOX_DENY_IPV4`。启动测试应使用专用环境和空白数据目录，执行器端口只供应用在隔离网络内访问。真实 QQ 登录、教务及 B 站中继连通性取决于对应的外部服务与授权。

已在本地构建三个镜像。断网容器中通过应用及其依赖的导入检查、面板资源检查和独立沙箱的 runner 语法及依赖检查。主镜像中的 Qdrant、Docker 和时区符合目标版本。执行器能加载当前请求协议，内置 runsc 报告 `20261026.0`，其任务 rootfs 能导入数据分析及媒体下载依赖。已对照两个入口脚本的线上 SHA-256。完整执行路径仍需要上一段所述的隔离环境。

## 线上证据与差异

- 线上应用镜像 `botheart-local:agenda-54d6a1a` 的历史记录显示它由多次源码覆盖和依赖补装形成。运行容器和根仓库跟踪的主入口脚本 SHA-256 一致，线上运行 Python 3.12.15、Qdrant v1.19.1、Docker 27.5.1、`faster-whisper` 1.2.1 和 `ysu-sdk` 0.6.0。候选另需 `pyproject.toml` 中声明的 `cryptography`。
- 本地采用可获取的固定 NapCat 基础镜像。已验证该镜像的 QQ 和 NapCat 归档以及 Xvfb、gosu、FFmpeg。镜像内 QQ NT 为 `3.2.30-50969`，线上为 `3.2.34-53644`，线上原始 QQ 下载地址已返回 404。重现线上组件版本需要可用的原始基础镜像摘要或经核验的同版本发布包。可通过 `NAPCAT_IMAGE` 指定经核验的兼容基础镜像，真实 QQ 登录仍待验证。
- 线上执行器 `botheart-sandbox-executor:audit-a319c408c0` 使用 Python 3.12.16 和 gVisor `20261026.0`。其入口脚本 SHA-256 与候选入口相同。候选任务 rootfs 额外安装媒体读取代码所需的 `yt-dlp`。模型权重仍由运行环境按需获取或使用外部缓存。
- 活跃 Compose 依赖主机绑定路径、服务网络、宿主安全规则、登录态和凭据。当前构建资产用于本地验收。生产部署配置与回滚需要在授权环境中核对外部服务、配置来源和保留的镜像标签。
