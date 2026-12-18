package org.botheart.companion

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalFocusManager
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp

internal data class CompanionPermissions(
    val usage: Boolean = false,
    val studyNotifications: Boolean = false,
    val bedtimeNotifications: Boolean = false,
    val batteryUnrestricted: Boolean = false,
    val keepAliveEnabled: Boolean = false,
    val keepAliveLive: Boolean = false,
    val keepAliveStatus: String = FocusStore.IDLE,
    val hideFromRecents: Boolean = true,
    val defaultAssistant: Boolean = false,
    val autoListenOnWake: Boolean = true,
    val wakeWordEnabled: Boolean = false,
    val wakeWordLive: Boolean = false,
    val wakeWordSensitivity: String = WakeWordService.SENSITIVITY_HIGH,
    val audioSourceMode: String = AssistantStatusHelper.AUDIO_SOURCE_MIC,
    val wakeVerifyEnabled: Boolean = true,
    val bargeInEnabled: Boolean = true,
    val chargingScreenOffWake: Boolean = false,
    val voiceMetricsSummary: String = "",
    val notificationListenerGranted: Boolean = false,
    val accessibilityConnected: Boolean = false,
    val contactsGranted: Boolean = false,
)

@Composable
internal fun CompanionSettingsPage(
    state: CompanionChatState,
    origin: String,
    permissions: CompanionPermissions,
    saveOrigin: (String) -> Boolean,
    openUsage: () -> Unit,
    openNotifications: () -> Unit,
    toggleKeepAlive: (Boolean) -> Unit,
    toggleHideFromRecents: (Boolean) -> Unit,
    openBatteryOptimization: () -> Unit,
    openAssistantSettings: () -> Unit,
    launchAssistantOverlay: () -> Unit,
    toggleAutoListen: (Boolean) -> Unit,
    toggleWakeWord: (Boolean) -> Unit,
    cycleWakeWordSensitivity: () -> Unit,
    cycleAudioSourceMode: () -> Unit,
    toggleWakeVerify: (Boolean) -> Unit,
    toggleBargeIn: (Boolean) -> Unit,
    toggleChargingScreenOffWake: (Boolean) -> Unit,
    resetVoiceMetrics: () -> Unit,
    openNotificationListenerSettings: () -> Unit,
    openAccessibilitySettings: () -> Unit,
    requestContactsPermission: () -> Unit,
    revoke: () -> Unit,
    endCheck: () -> Unit,
    goToChat: () -> Unit,
) {
    val colors = MaterialTheme.colorScheme
    Column(
        Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(horizontal = 20.dp, vertical = 24.dp),
        verticalArrangement = Arrangement.spacedBy(24.dp),
    ) {
        Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
            Text(
                "此设备",
                style = MaterialTheme.typography.headlineLarge,
                color = colors.onSurface,
                modifier = Modifier.semantics { heading() },
            )
            Text("管理连接和本机提醒权限。", style = MaterialTheme.typography.bodyMedium, color = colors.onSurfaceVariant)
        }
        CompanionSection("服务连接") {
            val connection = state.connection
            if (connection == null) {
                Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                    Text("尚未配对", style = MaterialTheme.typography.titleMedium, color = colors.onSurface)
                    OriginEditor(origin, state.busy, saveOrigin)
                    if (state.status.isNotEmpty()) CompanionStatus(state.status, state.busy)
                    FormActionButton(
                        label = "前往聊天配对",
                        onClick = goToChat,
                        primary = true,
                        modifier = Modifier.fillMaxWidth(),
                    )
                }
            } else {
                Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Text("已配对", style = MaterialTheme.typography.titleMedium, color = colors.primary)
                    Text("服务地址", style = MaterialTheme.typography.labelMedium, color = colors.onSurfaceVariant)
                    Text(connection.origin(), style = MaterialTheme.typography.bodyLarge, color = colors.onSurface)
                    if (state.status.isNotEmpty()) CompanionStatus(state.status, state.busy)
                }
                HorizontalDivider(color = colors.outlineVariant)
                CompanionDouyinRecovery(connection)
                HorizontalDivider(color = colors.outlineVariant)
                CompanionAnyRouterRecovery(connection)
            }
            if (state.pending != null) {
                HorizontalDivider(color = colors.outlineVariant)
                Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                    Text("有一条消息待核对", style = MaterialTheme.typography.titleMedium, color = colors.onSurface)
                    FormActionButton(
                        label = "结束核对",
                        onClick = endCheck,
                        enabled = !state.busy,
                        danger = true,
                        modifier = Modifier.fillMaxWidth(),
                    )
                }
            }
        }
        CompanionSection("系统语音助理（接管小爱）") {
            SettingsRow(
                title = "系统默认数字助理",
                detail = if (permissions.defaultAssistant) {
                    "已接管 · 长按电源键或底部斜滑直接唤起「心」（语音 + 识屏 + 控机）"
                } else {
                    "未接管 · 在「默认数字助理应用」中切换为「BotHeart · 心」即可接管小爱"
                },
                symbol = CompanionSymbol.Chat,
                actionLabel = if (permissions.defaultAssistant) "查看" else "去切换",
                action = openAssistantSettings,
            )
            HorizontalDivider(color = colors.outlineVariant)
            SettingsRow(
                title = "立即试唤「心」语音浮层",
                detail = "支持直接说闹钟、开应用、手电筒、音量、导航、加日历；也可在控制中心添加「唤起心助理」磁贴",
                symbol = CompanionSymbol.Pulse,
                actionLabel = "唤起",
                action = launchAssistantOverlay,
            )
            HorizontalDivider(color = colors.outlineVariant)
            SettingsRow(
                title = "离线语音唤醒「${WakeWordService.WAKE_WORD_LABEL}」",
                detail = when {
                    permissions.wakeWordEnabled && permissions.wakeWordLive ->
                        "监听中 · 亮屏喊「${WakeWordService.WAKE_WORD_LABEL}」即刻唤起「心」（100% 本地离线，息屏自动休眠）"
                    permissions.wakeWordEnabled -> "已开启 · 等待麦克风服务就绪"
                    else -> "已关闭 · 开启后亮屏喊「${WakeWordService.WAKE_WORD_LABEL}」免按键唤醒"
                },
                symbol = CompanionSymbol.Pulse,
                actionLabel = if (permissions.wakeWordEnabled) "关闭" else "开启",
                action = { toggleWakeWord(!permissions.wakeWordEnabled) },
            )
            HorizontalDivider(color = colors.outlineVariant)
            SettingsRow(
                title = "唤醒灵敏度",
                detail = "当前：${WakeWordService.sensitivityLabel(permissions.wakeWordSensitivity)} · 觉得喊不醒调高，易误触调低",
                symbol = CompanionSymbol.Settings,
                actionLabel = "切换",
                action = cycleWakeWordSensitivity,
            )
            HorizontalDivider(color = colors.outlineVariant)
            SettingsRow(
                title = "收音模式（A/B 调优）",
                detail = "当前：${AssistantStatusHelper.audioSourceLabel(permissions.audioSourceMode)}",
                symbol = CompanionSymbol.Settings,
                actionLabel = "切换",
                action = cycleAudioSourceMode,
            )
            HorizontalDivider(color = colors.outlineVariant)
            SettingsRow(
                title = "误唤醒二级复核",
                detail = if (permissions.wakeVerifyEnabled) {
                    "已开启 · 命中唤醒词后快速复核发音，静默过滤电视/旁白误触"
                } else {
                    "已关闭 · 仅使用一级唤醒模型直接弹层"
                },
                symbol = CompanionSymbol.Lock,
                actionLabel = if (permissions.wakeVerifyEnabled) "关闭" else "开启",
                action = { toggleWakeVerify(!permissions.wakeVerifyEnabled) },
            )
            HorizontalDivider(color = colors.outlineVariant)
            SettingsRow(
                title = "播报时语音打断",
                detail = if (permissions.bargeInEnabled) {
                    "已开启 · 回复播报期间喊「${WakeWordService.WAKE_WORD_LABEL}」即刻打断转听写（需硬件 AEC 或耳机）"
                } else {
                    "已关闭 · 播报期间仅支持点击屏幕打断"
                },
                symbol = CompanionSymbol.Pulse,
                actionLabel = if (permissions.bargeInEnabled) "关闭" else "开启",
                action = { toggleBargeIn(!permissions.bargeInEnabled) },
            )
            HorizontalDivider(color = colors.outlineVariant)
            SettingsRow(
                title = "充电时息屏唤醒（可选）",
                detail = if (permissions.chargingScreenOffWake) {
                    "已开启 · 仅插电息屏时保持监听，锁屏态仍禁止执行控机操作"
                } else {
                    "已关闭 · 息屏自动休眠最省电"
                },
                symbol = CompanionSymbol.Pulse,
                actionLabel = if (permissions.chargingScreenOffWake) "关闭" else "开启",
                action = { toggleChargingScreenOffWake(!permissions.chargingScreenOffWake) },
            )
            HorizontalDivider(color = colors.outlineVariant)
            SettingsRow(
                title = "语音链路指标（仅数值）",
                detail = permissions.voiceMetricsSummary.ifBlank { "暂无语音统计数据" },
                symbol = CompanionSymbol.Settings,
                actionLabel = "清零",
                action = resetVoiceMetrics,
            )
            HorizontalDivider(color = colors.outlineVariant)
            SettingsRow(
                title = "通知摘要与免切屏回复",
                detail = if (permissions.notificationListenerGranted) {
                    "已授权 · 可让「心」语音播报未读通知并经确认后快捷回复（自动跳过验证码/银行通知）"
                } else {
                    "未授权 · 按需开启后可让「心」读微信/QQ 未读通知并免切屏回复"
                },
                symbol = CompanionSymbol.Bell,
                actionLabel = if (permissions.notificationListenerGranted) "管理" else "去授权",
                action = openNotificationListenerSettings,
            )
            HorizontalDivider(color = colors.outlineVariant)
            SettingsRow(
                title = "跨 App 精准操作（无障碍 · 按需）",
                detail = if (permissions.accessibilityConnected) {
                    "已开启 · 支持受控跨应用点击/滚动/填字（支付/转账/删除/发送强制确认）"
                } else {
                    "未开启 · 仅在需要让「心」操作应用内按钮时按需开启"
                },
                symbol = CompanionSymbol.Lock,
                actionLabel = if (permissions.accessibilityConnected) "管理" else "去开启",
                action = openAccessibilitySettings,
            )
            HorizontalDivider(color = colors.outlineVariant)
            SettingsRow(
                title = "通讯录模糊找人（按需）",
                detail = if (permissions.contactsGranted) {
                    "已授权 · 支持语音按姓名拨号/发短信草稿（仅按次查本机，仍需点击确认）"
                } else {
                    "未授权 · 授权后可直接说「给妈妈打电话」，无需背手机号"
                },
                symbol = CompanionSymbol.Chat,
                actionLabel = if (permissions.contactsGranted) "已授权" else "授权",
                action = requestContactsPermission,
            )
            HorizontalDivider(color = colors.outlineVariant)
            SettingsRow(
                title = "唤起时自动开始听写",
                detail = if (permissions.autoListenOnWake) "已开启 · 唤起浮层后自动收音" else "已关闭 · 唤起后手动点「说话」或打字",
                symbol = CompanionSymbol.Settings,
                actionLabel = if (permissions.autoListenOnWake) "关闭" else "开启",
                action = { toggleAutoListen(!permissions.autoListenOnWake) },
            )
        }
        CompanionSection("后台守护") {
            val keepAliveDetail = when {
                permissions.keepAliveEnabled && permissions.keepAliveLive -> "前台服务运行中 · 看门狗与开机自愈已联动"
                permissions.keepAliveEnabled && permissions.keepAliveStatus == FocusStore.PERMISSION -> "缺少通知权限，请先开启通知后自动恢复"
                permissions.keepAliveEnabled -> "已开启 · 等待前台服务就绪"
                else -> "已关闭 · 开启后常驻前台防杀后台"
            }
            SettingsRow(
                title = "常驻后台守护",
                detail = keepAliveDetail,
                symbol = CompanionSymbol.Pulse,
                actionLabel = if (permissions.keepAliveEnabled) "关闭" else "开启",
                action = { toggleKeepAlive(!permissions.keepAliveEnabled) },
            )
            HorizontalDivider(color = colors.outlineVariant)
            SettingsRow(
                title = "无页面后台（隐藏最近任务卡片）",
                detail = when {
                    !permissions.keepAliveEnabled -> "开启上方「常驻后台守护」后生效 · 无需保留 App 页面"
                    permissions.hideFromRecents -> "已隐藏 · 切出后不留多任务卡片，点图标或通知随时唤出"
                    else -> "未隐藏 · 切出后仍在最近任务保留页面卡片"
                },
                symbol = CompanionSymbol.Settings,
                actionLabel = if (permissions.hideFromRecents) "显示卡片" else "隐藏卡片",
                action = { toggleHideFromRecents(!permissions.hideFromRecents) },
            )
            HorizontalDivider(color = colors.outlineVariant)
            SettingsRow(
                title = "电池优化白名单",
                detail = if (permissions.batteryUnrestricted) "已放行（后台运行无限制）" else "未放行（建议放行防系统杀后台）",
                symbol = CompanionSymbol.Lock,
                actionLabel = if (permissions.batteryUnrestricted) "查看" else "放行",
                action = openBatteryOptimization,
            )
        }
        CompanionSection("本机权限") {
            SettingsRow(
                title = "使用情况访问",
                detail = if (permissions.usage) "已授权" else "未授权",
                symbol = CompanionSymbol.Lock,
                actionLabel = if (permissions.usage) "管理" else "授权",
                action = openUsage,
            )
            HorizontalDivider(color = colors.outlineVariant)
            SettingsRow(
                title = "学习与睡觉通知",
                detail = when {
                    permissions.studyNotifications && permissions.bedtimeNotifications -> "已开启"
                    permissions.studyNotifications || permissions.bedtimeNotifications -> "部分开启"
                    else -> "未开启"
                },
                symbol = CompanionSymbol.Bell,
                actionLabel = "管理",
                action = openNotifications,
            )
        }
        if (state.connection != null) {
            CompanionSection("危险操作", danger = true) {
                Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                    Text(
                        "解除配对会清除本机保存的设备密钥、草稿与缓存，服务端聊天记录保留。",
                        style = MaterialTheme.typography.bodySmall,
                        color = colors.onSurfaceVariant,
                    )
                    FormActionButton(
                        label = "解除本机配对",
                        onClick = revoke,
                        enabled = !state.busy,
                        danger = true,
                        modifier = Modifier.fillMaxWidth(),
                    )
                }
            }
        }
    }
}

@Composable
private fun OriginEditor(origin: String, busy: Boolean, saveOrigin: (String) -> Boolean) {
    val focus = LocalFocusManager.current
    var address by rememberSaveable(origin) { mutableStateOf(origin) }
    var error by rememberSaveable { mutableStateOf<String?>(null) }
    var savedAddress by rememberSaveable { mutableStateOf<String?>(null) }
    val canSave = !busy && address.isNotBlank() && address != origin
    val save: () -> Unit = {
        if (canSave) {
            val normalized = try {
                ChatConnection.validateOrigin(address)
            } catch (_: IllegalArgumentException) {
                null
            }
            when {
                normalized == null -> error = "请输入完整的 HTTPS 服务地址，无需添加路径。"
                !saveOrigin(normalized) -> error = "无法保存服务地址，请重试。"
                else -> {
                    address = normalized
                    savedAddress = normalized
                    error = null
                    focus.clearFocus()
                }
            }
        }
    }
    OutlinedTextField(
        value = address,
        onValueChange = {
            address = it
            error = null
            savedAddress = null
        },
        label = { Text("服务地址") },
        singleLine = true,
        enabled = !busy,
        isError = error != null,
        shape = RoundedCornerShape(15.dp),
        modifier = Modifier.fillMaxWidth(),
        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Uri, imeAction = ImeAction.Done),
        keyboardActions = KeyboardActions(onDone = { save() }),
    )
    if (error != null) CompanionStatus(error.orEmpty(), false)
    if (savedAddress == address) CompanionStatus("服务地址已保存。", false)
    if (address != origin) {
        FormActionButton(
            label = "保存地址",
            onClick = save,
            primary = true,
            enabled = canSave,
            modifier = Modifier.fillMaxWidth(),
        )
    }
}

@Composable
private fun SettingsRow(title: String, detail: String, symbol: CompanionSymbol, actionLabel: String, action: () -> Unit) {
    val colors = MaterialTheme.colorScheme
    Row(
        modifier = Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 8.dp),
        horizontalArrangement = Arrangement.spacedBy(12.dp),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Box(
            Modifier.size(37.dp).background(colors.surfaceVariant, RoundedCornerShape(11.dp)),
            contentAlignment = Alignment.Center,
        ) {
            CompanionIcon(symbol, colors.primary, Modifier.size(21.dp))
        }
        Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(2.dp)) {
            Text(title, style = MaterialTheme.typography.titleMedium, color = colors.onSurface)
            Text(detail, style = MaterialTheme.typography.bodySmall, color = colors.onSurfaceVariant)
        }
        RowActionButton(label = actionLabel, onClick = action)
    }
}

internal enum class DestructiveAction(val title: String, val detail: String, val label: String) {
    Revoke("解除本机配对？", "本机需要重新配对才能聊天。服务端的聊天记录会保留。", "解除配对"),
    EndCheck("结束核对上一条消息？", "这条消息可能已经送达。正文会放回空白输入框，请确认未送达后再发送。", "结束核对"),
}

@Composable
internal fun CompanionDestructiveDialog(
    action: DestructiveAction,
    enabled: Boolean,
    dismiss: () -> Unit,
    confirm: () -> Unit,
) {
    AlertDialog(
        onDismissRequest = dismiss,
        title = {
            HideDialogOverlays()
            Text(action.title)
        },
        text = { Text(action.detail) },
        dismissButton = { TextButton(onClick = dismiss) { Text("取消") } },
        confirmButton = {
            TextButton(onClick = confirm, enabled = enabled) {
                Text(action.label, color = if (enabled) MaterialTheme.colorScheme.error else MaterialTheme.colorScheme.onSurfaceVariant)
            }
        },
        shape = CompanionCardShape,
        containerColor = MaterialTheme.colorScheme.surface,
    )
}
