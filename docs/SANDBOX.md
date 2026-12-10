# 联网代码沙盒

BotHeart提供两种明确选择的后端：`docker`为原有无网Python沙盒，`gvisor`为同机独立执行服务，支持公网联网Python和Shell。gVisor使用systrap，不需要KVM，也不需要更换宿主系统或内核。运行时或执行服务不可用时，gvisor模式拒绝执行，不回落普通联网Docker。

## 部署

执行器是独立应用容器，不启动QQ，不挂载BotHeart数据、QQ登录态、主程序.env或宿主Docker socket。不发布宿主端口；主程序通过内部控制网络和独立Bearer密钥调用。执行器容器需要管理自身网络namespace、挂载和cgroup的权限，任务内部不拥有这些宿主权限。

执行器镜像要求 x86-64（`linux/amd64`）和 Linux 5.14 及以上。独立容器内需要可写的 cgroup v2 cpu、memory、pids 委派与 `cgroup.kill`。启动时，执行器检查这些接口，并在独立的 OCI 环境中由 Bash 启动 Python，验证任务挂载、解释器及清理。探针使用固定内容，无需访问外部服务。正常停止给运行请求 5 秒宽限，随后取消请求并等待清理。Compose 为整个停止过程预留 90 秒。任务工作区使用临时内存挂载，容器重启后清空。

先在项目目录创建`data/secrets/sandbox_token`，写入至少32字节随机密钥，限制文件权限。不要使用管理员面板token作为沙盒token，不把文件提交到Git。两个服务通过Compose secret只读挂载同一文件。

在`docker/.env`中设置`SANDBOX_DENY_IPV4`，逗号分隔服务器全部公网IPv4和额外需阻断的IPv4/CIDR。执行器还会阻断非全球地址及自身接口、网关地址；公网IP改变时必须更新此列表并重启执行服务。拒绝列表为空或格式非法时不提供执行能力。

使用显式覆盖文件启用：

```sh
cd docker
docker compose -f docker-compose.yml -f docker-compose.sandbox.yml build sandbox-executor
docker compose -f docker-compose.yml -f docker-compose.sandbox.yml up -d sandbox-executor botheart
```

更新主应用镜像后才能识别新后端。覆盖文件同时设置沙盒启用、后端和认证路径，等待执行器健康后启动主服务。主服务容器重建会短暂中断QQ，服务器本身无需重启。默认Compose仍支持旧部署；不使用覆盖文件时没有新执行器secret或拒绝列表的要求。

当前服务器通过`docker/sandbox-compose.sh`管理已验证镜像与最小主程序接线，执行`sh sandbox-compose.sh ps`查看状态、`sh sandbox-compose.sh up -d`重启部署。该入口额外读取项目内`sandbox.env`和`sandbox-release`镜像覆盖；不要直接用旧的单文件Compose命令重建主容器，否则会丢失联网沙盒接线。旧主镜像保留为`botheart-botheart:before-gvisor-20261028`供回滚。

镜像固定gVisor `release-20261026.0`，下载完整runsc及gvisor-bin，并校验官方SHA512。基础任务环境包含Python、pip、Bash、Git、curl、C/C++编译工具、NumPy、pandas、Matplotlib和中文字体。构建支持`APT_MIRROR`主机前缀及`PIP_INDEX_URL`。嵌套veth环境使用`--gso=false`保证HTTPS兼容，仍使用gVisor自身网络栈。

## 使用

`sandbox_exec`执行Python，`sandbox_shell`执行Shell。安装依赖和使用依赖需要在同一次任务中完成；例如在Shell中依次执行pip、编译和运行。每次调用结束销毁任务环境，不保留登录凭据或跨任务安装。需要交付的文件保存到环境变量`SANDBOX_OUT`对应目录。

两种联网工具都遵循原沙盒审批与联网审批设置，任一要求审批就必须批准。执行前复核来源和权限，缺少来源消息上下文时拒绝需要审批的任务。联网任务不会自动重试。主程序定期检查执行器健康状态，也会在执行回执报告未就绪时立即停用工具，服务恢复后重新开放能力。

主程序与执行器均同时处理一个联网任务，忙时立即拒绝，执行器返回 HTTP 429。忙碌期间工具保持可用。请求体必须在 5 秒内上传完成，超时返回 HTTP 408 并释放席位。任务 CPU 1 核、内存 1536 MiB、进程 128、可写空间 2 GiB、inode 32768，默认执行时限 120 秒，最大 1800 秒。辅助进程启动预算最多 5 秒，终止辅助进程后最多再等待 2 秒确认退出。任务清理预算为 45 秒。客户端在执行时限之外为上传、设置收尾、清理和回执预留 79 秒。若调用剩余时间较短，客户端先保留收尾和回执时间，再缩短执行时限。剩余时间不足以执行至少 1 秒时直接返回失败。输入 128 KiB，stdout 和 stderr 各 64 KiB。文件最多 5 个、单文件 4 MiB、合计 8 MiB，输出目录最多扫描 128 项，拒绝符号链接、硬链接和越界文件。

## 隔离边界

每个任务使用独立文件系统、PID namespace、网络 namespace、cgroup 和内部 IPv4 子网。同一执行器容器内的任务地址只分配一次，回包规则限定到当前任务地址。任务外防火墙允许公网出站与对应回包，阻断私网、宿主、元数据、其他任务和 IPv6。gVisor 使用自身网络栈，过滤规则由执行器管理。确认任务链路消失后才撤销过滤，确认内核挂载清单中没有任务挂载后才删除工作目录。清理失败或任务地址池耗尽时，执行器停止接收任务。重建执行器容器会同时重置任务地址池和连接跟踪状态。

gVisor减少不可信代码直接接触宿主内核的机会，仍依赖宿主内核、运行时和执行服务实现的正确性。联网任务能把主动交给它的数据发送到公网，因此仅传入任务需要的数据，不复制业务配置和凭据。特殊系统调用、内核模块及硬件设备不保证兼容。

## 已验证证据（2026-10-28）

目标服务器实际执行通过：Python/NumPy、Shell、pip安装、C编译、公网HTTPS、中文文件回传；配置的宿主公网、私网、云元数据地址均连接失败，业务密钥和数据库不可见；符号链接不回传，输出限制64KiB；超时后下一任务成功；内存视图1536MiB、进程耗尽受限、磁盘2GiB/inode32768；运行时cgroup cpu.max/memory.max/pids.max与限额一致；忙时429，实际TCP断开后工作区/cgroup清空。完成后检查netns/nft/任务进程/工作区无残留。Linux执行器行为回归36项通过。

运行中发送停止信号后，服务在5秒宽限结束时取消请求并完成清理，进程退出码0；重启后再次完成Python、装包、编译、阻断和文件回传验收。正式主程序已接入独立执行服务，认证健康、两个工具注册、实际Python/Shell调用、文件回传及统计均验证成功。实际QQ发消息链路未验收：主容器重启后NapCat报告登录态失效、密码登录需要验证码，需管理员在QQ管理界面完成登录。

临时工作区硬终止恢复已验证：写入残留标记后SIGKILL并启动同一容器，标记消失且认证health恢复可用。

上述检查不是绝对防逃逸证明。公网IP变化、运行时升级或部署权限变化后，需要重新验收出网过滤和清理。
