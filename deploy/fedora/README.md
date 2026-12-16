# Fedora 私有中继部署说明（抖音续火花/恢复 + AnyRouter 自动签到）

两项服务均只监听 Fedora 本机 `0600` Unix socket（或 `127.0.0.1` 私有转发端口），通过独立 `permitopen` SSH 隧道转发到腾讯云 BotHeart，不开公网端口、不改 Tailscale 策略。

## 0. 隐藏虚拟桌面（保护桌面隐私）

如需让抖音与 AnyRouter 专用浏览器完全不出现在实体屏幕上，可启用 `botheart-hidden-display.service`：

- 使用 `Xvnc :99 -nolisten tcp -rfbport -1`，不监听任何 TCP 端口，仅提供 `0600` 权限的本机 Unix socket（`%t/botheart-display/vnc.sock`），需要人工登录/过人机验证时可通过本机 VNC 客户端临时接入。
- 分别以独立 `--user-data-dir` 与独立 `127.0.0.1` 调试端口运行 `botheart-chrome-douyin.service` 和 `botheart-chrome-anyrouter.service`。

## 1. 抖音登录恢复与受控续火花中继

1. 按 `targets.example.json` 创建 `~/.config/botheart-douyin/targets.json`（权限 `0600`），仅列出允许续火花的 1:1 私聊对象，并可用 `not_before_date` 设定最早生效日期。
2. 创建 `~/.config/botheart-douyin/recovery.env`（权限 `0600`）：
```ini
# 注意：systemd 不会在 EnvironmentFile 中展开 %t / %h，请填写真实绝对路径（例：/run/user/1000 与 /home/<用户>）
BOTHEART_DOUYIN_RECOVERY_TOKEN=<32-128位随机字母数字token>
BOTHEART_DOUYIN_RECOVERY_SOCKET=/run/user/1000/botheart-douyin/recovery.sock
BOTHEART_DOUYIN_CHROME_CDP=http://127.0.0.1:9222
BOTHEART_DOUYIN_EXPECTED_ACCOUNT=<你已登录抖音账号的 sec_uid>
BOTHEART_DOUYIN_RECOVERY_LIFETIME=60
BOTHEART_DOUYIN_STREAK_TARGETS_FILE=/home/<你的用户名>/.config/botheart-douyin/targets.json
BOTHEART_DOUYIN_STREAK_STATE_FILE=/home/<你的用户名>/.local/state/botheart-douyin/streak_state.json
```
3. 安装并启动 `botheart-douyin-recovery.service`。
4. 腾讯云 BotHeart `.env` 配置：
```ini
BOTHEART_DOUYIN_RECOVERY_OWNER_CHANNEL=qqbot:private:<你的QQ号或OpenID>
BOTHEART_DOUYIN_RECOVERY_SOCKET=<转发后的容器内socket或私有转发地址>
BOTHEART_DOUYIN_RECOVERY_TOKEN=<同上token>
BOTHEART_DOUYIN_RECOVERY_POLL_MIN=10
BOTHEART_DOUYIN_STREAK_TIME=08:15
```

## 2. AnyRouter 自动签到与远程重登（推荐 CDP 持久化 Chrome 模式）

为什么优先用 `cdp` 模式：在 Fedora 专用 Chrome Profile 里手动登录一次 AnyRouter（支持任意登录方式），浏览器自动保存续期 Cookie，减少反复登录；若遇到登录失效，可通过手机 Companion 应用直传账号密码远程重登（密码仅直传浏览器，不落盘）；若遇到人机/WAF 验证，程序**绝不绕过验证**，立即通过 QQ 私聊提醒人工处理。

1. 启动 `botheart-chrome-anyrouter.service`（独立 `--user-data-dir` 与 `127.0.0.1:9225`），手动登录 `https://anyrouter.top` 并保持同源标签页打开。
2. 创建 `~/.config/botheart-anyrouter/checkin.env`（权限 `0600`）：
```ini
BOTHEART_ANYROUTER_MODE=cdp
BOTHEART_ANYROUTER_SITE=https://anyrouter.top
BOTHEART_ANYROUTER_CHROME_CDP=http://127.0.0.1:9225
# 可选；留空时自动从页面 localStorage/user.id 读取
BOTHEART_ANYROUTER_API_USER=
# 注意：systemd 不会在 EnvironmentFile 中展开 %t / %h，请填写真实绝对路径
BOTHEART_ANYROUTER_STATE_FILE=/home/<你的用户名>/.local/state/botheart-anyrouter/last_checkin.json
BOTHEART_ANYROUTER_RELAY_TOKEN=<32-128位随机字母数字token>
BOTHEART_ANYROUTER_RELAY_SOCKET=/run/user/1000/botheart-anyrouter/checkin.sock
```
   > 如改用轻量 HTTP Cookie 模式（`BOTHEART_ANYROUTER_MODE=http`），需创建 `0600` 权限的 `~/.config/botheart-anyrouter/session.json`：`{"session": "...", "api_user": "12345"}`。服务端下发新 `session` Cookie 时会自动回写续期；若站点开启 WAF/人机验证，会自动上报 `challenge_required` 提醒切回浏览器或人工处理。
3. 安装并启用：
   - `botheart-anyrouter-relay.service`
   - `botheart-anyrouter-checkin.timer`（每天 08:25 本地执行并落盘）
4. 腾讯云 BotHeart `.env` 配置：
```ini
BOTHEART_ANYROUTER_OWNER_CHANNEL=qqbot:private:<你的QQ号或OpenID>
BOTHEART_ANYROUTER_RELAY_SOCKET=<转发后的容器内socket或私有转发地址>
BOTHEART_ANYROUTER_RELAY_TOKEN=<同上token>
BOTHEART_ANYROUTER_CHECKIN_TIME=08:30
BOTHEART_ANYROUTER_POLL_MIN=15
```
5. 私聊 QQ 指令（仅限指定拥有者私聊）：
   - `/douyin`（`/抖音`）：只读查抖音登录状态与续火花名单状态
   - `/douyin renew`（`/抖音 续火花`）：对白名单内待续会话执行当日受控续火花
   - `/anyrouter`（`/签到`）：查看今日签到状态
   - `/anyrouter run`（`/签到 立即`）：立即触发一次当日签到检查
