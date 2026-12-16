package org.botheart.companion

import android.Manifest
import android.content.ActivityNotFoundException
import android.content.Intent
import android.net.Uri
import android.content.SharedPreferences
import android.content.pm.PackageManager
import android.provider.Settings
import androidx.activity.ComponentActivity
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.ScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Surface
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.time.LocalTime

private data class BedtimeState(
    val enabled: Boolean,
    val status: String,
    val alerted: Boolean,
)

private fun bedtimeState(store: FocusStore) = BedtimeState(
    enabled = store.bedtimeEnabled(),
    status = store.bedtimeStatus(),
    alerted = store.bedtimeAlertAt() >= store.bedtimeWindow(System.currentTimeMillis()).start(),
)

@Composable
internal fun CompanionBedtimePage(
    activity: ComponentActivity,
    permissions: CompanionPermissions,
    openUsage: () -> Unit,
) {
    val store = remember(activity) { FocusStore(activity) }
    var state by remember(store) { mutableStateOf(bedtimeState(store)) }
    var qqLinkage by remember(store) { mutableStateOf(store.bedtimeQqLinkage()) }
    var actionToken by remember(store) { mutableStateOf(store.quickActionToken()) }
    var message by remember { mutableStateOf<String?>(null) }
    var editing by rememberSaveable { mutableStateOf(false) }
    var settings by remember { mutableStateOf(BedtimeSettings.read(store)) }
    val update = { state = bedtimeState(store) }
    MonitorOnResume(activity, update)
    DisposableEffect(activity, store) {
        val changed = SharedPreferences.OnSharedPreferenceChangeListener { _, key ->
            if (key == "bedtime_status" || key == "bedtime_since" || key == FocusStore.BEDTIME_ALERT_AT_KEY) update()
        }
        store.prefs.registerOnSharedPreferenceChangeListener(changed)
        onDispose { store.prefs.unregisterOnSharedPreferenceChangeListener(changed) }
    }

    MonitorPage {
        MonitorSection("睡前提醒") {
            MonitorRow(settings.label(), "连续使用 ${settings.minutes} 分钟后提醒，未处理时每分钟再提醒。锁屏后重新累计。") {
                Switch(checked = state.enabled, onCheckedChange = { enabled ->
                    message = when {
                        !enabled -> {
                            FocusService.disableBedtime(activity)
                            null
                        }
                        !permissions.usage || !permissions.bedtimeNotifications -> "请在下方授权使用情况访问及提醒通知。"
                        FocusService.enableBedtime(activity) -> null
                        else -> "系统未能开启睡前提醒，请重试。"
                    }
                    update()
                })
            }
            MonitorDivider()
            MonitorRow(
                when {
                    !state.enabled -> "已关闭"
                    state.status == FocusStore.PENDING -> "正在开启"
                    state.status == FocusStore.PERMISSION -> "等待授权"
                    state.status == FocusStore.ACTIVE && state.alerted -> "已提醒 · 继续检测"
                    state.status == FocusStore.ACTIVE -> "提醒时段内"
                    state.status == FocusStore.INTERRUPTED -> "提醒已中断"
                    else -> "等待提醒时段"
                },
                message,
            ) {
                if (state.enabled && state.status == FocusStore.INTERRUPTED) {
                    RowActionButton(
                        label = "重试",
                        onClick = {
                            FocusService.restoreBedtime(activity, true)
                            update()
                        },
                    )
                }
            }
            MonitorDivider()
            MonitorRow("监测时段和提醒阈值") {
                RowActionButton(label = "修改", onClick = { editing = true })
            }
            MonitorDivider()
            MonitorRow(
                "联动 QQ 早睡提醒",
                "在睡前时段仅同步亮屏/息屏状态。息屏满 10 分钟后停掉当晚后续 QQ 固定早睡提醒；手动报入睡后短暂亮屏不误解，点「恢复提醒」或跨周期自动解除。",
            ) {
                Switch(checked = qqLinkage, onCheckedChange = { enabled ->
                    qqLinkage = enabled
                    store.setBedtimeQqLinkage(enabled)
                    FocusService.bedtimeLinkageChanged(activity, enabled)
                })
            }
        }
        ReminderPermissionsSection(activity, permissions, openUsage)
        MonitorSection("HyperOS / 小爱 / NFC 联动") {
            MonitorRow(
                "我准备睡了（立刻停今夜催睡）",
                "立刻告诉心你已准备入睡，停掉当晚后续 QQ 固定早睡提醒。",
            ) {
                RowActionButton(label = "报入睡", onClick = {
                    val app = activity.applicationContext
                    android.widget.Toast.makeText(app, "正在同步入睡状态…", android.widget.Toast.LENGTH_SHORT).show()
                    BedtimePresenceReporter.reportSleepNow(app, store.bedtimeStart(), store.bedtimeEnd()) { result ->
                        CompanionWidgetProvider.requestUpdate(app)
                        val msg = when (result) {
                            BedtimePresenceReporter.SleepReportResult.SUCCESS -> "已告诉心你准备睡了，今晚不再催睡"
                            BedtimePresenceReporter.SleepReportResult.OUTSIDE_WINDOW -> "已同步状态，但当前不在睡前守护时段，未抑制今晚后续催睡"
                            BedtimePresenceReporter.SleepReportResult.UNPAIRED -> "本机尚未配对，无法同步入睡状态"
                            BedtimePresenceReporter.SleepReportResult.FAILED -> "同步入睡状态失败，请检查网络后重试"
                        }
                        android.widget.Toast.makeText(app, msg, android.widget.Toast.LENGTH_SHORT).show()
                    }
                })
            }
            MonitorDivider()
            MonitorRow(
                "我醒了（恢复今夜催睡）",
                "若报过入睡后又醒来使用手机，点这里手动解除当晚静默，恢复后续 QQ 早睡提醒。",
            ) {
                RowActionButton(label = "恢复提醒", onClick = {
                    val app = activity.applicationContext
                    android.widget.Toast.makeText(app, "正在恢复今晚早睡提醒…", android.widget.Toast.LENGTH_SHORT).show()
                    BedtimePresenceReporter.reportManualWake(app, store.bedtimeStart(), store.bedtimeEnd()) { result ->
                        CompanionWidgetProvider.requestUpdate(app)
                        val msg = when (result) {
                            BedtimePresenceReporter.WakeReportResult.SUCCESS -> "已解除今晚静默，QQ 早睡提醒已恢复"
                            BedtimePresenceReporter.WakeReportResult.UNPAIRED -> "本机尚未配对，无法同步状态"
                            BedtimePresenceReporter.WakeReportResult.FAILED -> "恢复提醒失败，请检查网络后重试"
                        }
                        android.widget.Toast.makeText(app, msg, android.widget.Toast.LENGTH_SHORT).show()
                    }
                })
            }
            MonitorDivider()
            MonitorRow(
                "小爱捷径 / NFC 床头贴深链",
                "已带本机鉴权令牌（尾号 ${actionToken.takeLast(6)}），外部未带令牌链接需弹窗确认；也可在桌面添加「BotHeart · 心」微件。",
            ) {
                Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    RowActionButton(label = "复制链接", onClick = {
                        val link = QuickActionActivity.buildAuthorizedDeepLink(QuickActionActivity.ACTION_SLEEP, actionToken)
                        val clip = activity.getSystemService(android.content.ClipboardManager::class.java)
                        val data = android.content.ClipData.newPlainText("BotHeart Sleep", link).apply {
                            description.extras = android.os.PersistableBundle().apply {
                                putBoolean(android.content.ClipDescription.EXTRA_IS_SENSITIVE, true)
                            }
                        }
                        clip?.setPrimaryClip(data)
                        android.widget.Toast.makeText(activity, "已复制带令牌的入睡深链", android.widget.Toast.LENGTH_SHORT).show()
                    })
                    RowActionButton(label = "重置令牌", onClick = {
                        actionToken = store.rotateQuickActionToken()
                        android.widget.Toast.makeText(activity, "已重置深链令牌，旧链接将需要弹窗确认", android.widget.Toast.LENGTH_SHORT).show()
                    })
                }
            }
        }
    }
    if (editing) {
        BedtimeSettingsDialog(settings, dismiss = { editing = false }) { start, end, minutes ->
            if (store.saveBedtimeSettings(start, end, minutes, System.currentTimeMillis())) {
                FocusService.bedtimeSettingsChanged()
                FocusService.restoreBedtime(activity, true)
            }
            settings = BedtimeSettings.read(store)
            update()
            editing = false
        }
    }
}

private data class BedtimeSettings(val start: Int, val end: Int, val minutes: Int) {
    fun label() = "每日 ${bedtimeTime(start)} – ${if (end < start) "次日 " else ""}${bedtimeTime(end)}"

    companion object {
        fun read(store: FocusStore) = BedtimeSettings(store.bedtimeStart(), store.bedtimeEnd(), store.bedtimeMinutes())
    }
}

private fun bedtimeTime(minute: Int): String = LocalTime.of(minute / 60, minute % 60).toString()

@Composable
private fun BedtimeSettingsDialog(settings: BedtimeSettings, dismiss: () -> Unit, save: (Int, Int, Int) -> Unit) {
    var start by rememberSaveable { mutableStateOf(settings.start) }
    var end by rememberSaveable { mutableStateOf(settings.end) }
    var threshold by rememberSaveable { mutableStateOf(settings.minutes.toString()) }
    var choosing by rememberSaveable { mutableStateOf<String?>(null) }
    val minutes = threshold.toIntOrNull() ?: 0
    val sameTime = start == end
    val valid = BedtimeWindow.validSettings(start, end, minutes)
    val minutesError = !sameTime && !valid
    AlertDialog(
        onDismissRequest = dismiss,
        title = { Text("睡前检测设置") },
        text = {
            Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                    TextButton(onClick = { choosing = "开始" }) { Text("开始 ${bedtimeTime(start)}") }
                    TextButton(onClick = { choosing = "结束" }) {
                        Text("结束 ${if (end < start) "次日 " else ""}${bedtimeTime(end)}")
                    }
                }
                if (sameTime) {
                    Text(
                        "开始和结束时间须不同。",
                        color = MaterialTheme.colorScheme.error,
                        style = MaterialTheme.typography.bodySmall,
                    )
                }
                OutlinedTextField(threshold, { threshold = it.filter(Char::isDigit).take(4) },
                    label = { Text("连续使用（分钟）") }, singleLine = true,
                    keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                    isError = minutesError, supportingText = {
                        Text(when {
                            minutesError -> "连续时长须至少 1 分钟，且短于监测时段。"
                            else -> "保存后立即生效，连续用时重新计算。"
                        })
                    })
            }
        },
        confirmButton = { TextButton(enabled = valid, onClick = { save(start, end, minutes) }) { Text("保存") } },
        dismissButton = { TextButton(onClick = dismiss) { Text("取消") } },
    )
    choosing?.let { label ->
        val initial = if (label == "开始") start else end
        CompanionTimeDialog(initial / 60, initial % 60, "选择${label}时间", dismiss = { choosing = null }) { hour, minute ->
            if (label == "开始") start = hour * 60 + minute else end = hour * 60 + minute
            choosing = null
        }
    }
}

@Composable
internal fun MonitorOnResume(activity: ComponentActivity, onResume: () -> Unit) {
    val current by rememberUpdatedState(onResume)
    DisposableEffect(activity) {
        val observer = LifecycleEventObserver { _, event ->
            if (event == Lifecycle.Event.ON_RESUME) current()
        }
        activity.lifecycle.addObserver(observer)
        onDispose { activity.lifecycle.removeObserver(observer) }
    }
}

internal fun openNotificationSettings(activity: ComponentActivity) {
    activity.startActivity(Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS)
        .putExtra(Settings.EXTRA_APP_PACKAGE, activity.packageName))
}

internal fun openPermissionSettings(activity: ComponentActivity, vararg routes: Intent) {
    for (route in routes) {
        try {
            activity.startActivity(route)
            return
        } catch (_: ActivityNotFoundException) {
        } catch (_: SecurityException) {
        }
    }
    activity.startActivity(Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.fromParts("package", activity.packageName, null)))
}

@Composable
internal fun ReminderPermissionsSection(activity: ComponentActivity, permissions: CompanionPermissions, openUsage: () -> Unit) {
    MonitorSection("权限解锁") {
        ReminderPermissionRow("使用情况访问", "用于判断连续使用时间", permissions.usage, openUsage)
        MonitorDivider()
        ReminderPermissionRow("提醒通知", "用于发送睡前提醒", permissions.bedtimeNotifications) {
            openNotificationSettings(activity)
        }
        MonitorDivider()
        MonitorOverlayPermission(activity)
    }
}

@Composable
private fun ReminderPermissionRow(title: String, detail: String, allowed: Boolean, open: () -> Unit) {
    MonitorRow(title, detail, Modifier.clickable(role = Role.Button, onClick = open)) {
        RowActionButton(label = if (allowed) "管理" else "去授权", onClick = open)
    }
}

@Composable
internal fun MonitorOverlayPermission(activity: ComponentActivity) {
    var allowed by remember(activity) { mutableStateOf(Settings.canDrawOverlays(activity)) }
    MonitorOnResume(activity) { allowed = Settings.canDrawOverlays(activity) }
    ReminderPermissionRow("跨应用弹窗", "在其他应用上方显示提醒", allowed) {
        openPermissionSettings(
            activity,
            Intent(Settings.ACTION_MANAGE_OVERLAY_PERMISSION, Uri.fromParts("package", activity.packageName, null)),
            Intent("miui.intent.action.APP_PERM_EDITOR").setPackage("com.miui.securitycenter")
                .putExtra("extra_pkgname", activity.packageName),
        )
    }
}

internal fun requestMonitorNotifications(activity: ComponentActivity, request: () -> Unit) {
    val prefs = FocusStore(activity).prefs
    if (activity.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED &&
        (!prefs.getBoolean("notification_requested", false) ||
            activity.shouldShowRequestPermissionRationale(Manifest.permission.POST_NOTIFICATIONS))
    ) {
        prefs.edit().putBoolean("notification_requested", true).apply()
        request()
    } else {
        openNotificationSettings(activity)
    }
}

private val MonitorDateFormat = DateTimeFormatter.ofPattern("M月d日 HH:mm")

internal fun monitorDate(epochMillis: Long): String =
    MonitorDateFormat.format(Instant.ofEpochMilli(epochMillis).atZone(ZoneId.systemDefault()))

@Composable
internal fun MonitorPage(
    modifier: Modifier = Modifier,
    scrollState: ScrollState = rememberScrollState(),
    content: @Composable ColumnScope.() -> Unit,
) {
    Column(
        modifier = modifier.fillMaxSize()
            .background(MaterialTheme.colorScheme.background)
            .verticalScroll(scrollState)
            .padding(horizontal = 20.dp, vertical = 16.dp),
        verticalArrangement = Arrangement.spacedBy(20.dp),
        content = content,
    )
}

@Composable
internal fun MonitorSection(
    title: String,
    titleAction: (@Composable () -> Unit)? = null,
    content: @Composable ColumnScope.() -> Unit,
) {
    Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
        Row(
            modifier = Modifier.fillMaxWidth().heightIn(min = 40.dp).padding(horizontal = 16.dp),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.spacedBy(8.dp),
        ) {
            Text(title, modifier = Modifier.weight(1f).semantics { heading() },
                style = MaterialTheme.typography.titleMedium, color = MaterialTheme.colorScheme.onBackground)
            titleAction?.invoke()
        }
        Surface(shape = MaterialTheme.shapes.large, color = MaterialTheme.colorScheme.surface) {
            Column(Modifier.fillMaxWidth(), content = content)
        }
    }
}

@Composable
internal fun MonitorGroupLabel(label: String) {
    Text(
        text = label,
        modifier = Modifier.fillMaxWidth()
            .background(MaterialTheme.colorScheme.surfaceVariant)
            .padding(horizontal = 16.dp, vertical = 9.dp),
        color = MaterialTheme.colorScheme.onSurfaceVariant,
        style = MaterialTheme.typography.labelMedium,
    )
}

@Composable
internal fun MonitorRow(
    title: String,
    detail: String? = null,
    modifier: Modifier = Modifier,
    action: (@Composable () -> Unit)? = null,
) {
    Row(
        modifier = modifier.fillMaxWidth().heightIn(min = 56.dp).padding(horizontal = 16.dp, vertical = 8.dp),
        horizontalArrangement = Arrangement.spacedBy(10.dp),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(2.dp)) {
            Text(title, color = MaterialTheme.colorScheme.onSurface, style = MaterialTheme.typography.bodyLarge)
            if (detail != null) {
                Text(detail, color = MaterialTheme.colorScheme.onSurfaceVariant, style = MaterialTheme.typography.bodySmall)
            }
        }
        action?.invoke()
    }
}

@Composable
internal fun MonitorDivider() {
    HorizontalDivider(Modifier.padding(horizontal = 16.dp), color = MaterialTheme.colorScheme.surfaceVariant)
}

@Composable
internal fun MonitorLoading(label: String) {
    MonitorRow(label) { CircularProgressIndicator(Modifier.size(18.dp), strokeWidth = 2.dp) }
}
