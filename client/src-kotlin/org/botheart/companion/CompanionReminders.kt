package org.botheart.companion

import androidx.activity.ComponentActivity
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.State
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue

import android.content.SharedPreferences
import java.text.DateFormat
import java.util.Date

@Composable
internal fun CompanionRemindersPage(
    activity: ComponentActivity,
    permissions: CompanionPermissions,
    openUsage: () -> Unit,
    openBedtime: () -> Unit,
    openMail: () -> Unit,
) {
    val store = remember(activity) { FocusStore(activity) }
    var bedtimeEnabled by remember(store) { mutableStateOf(store.bedtimeEnabled()) }
    var bedtimeStatus by remember(store) { mutableStateOf(store.bedtimeStatus()) }
    val mailEnabled by rememberMailAlertEnabled(activity)
    val mailCheck = rememberMailCheck(activity)
    var mailPermission by remember(activity) { mutableStateOf(MailAlertJob.notificationsAllowed(activity)) }
    MonitorOnResume(activity) {
        bedtimeEnabled = store.bedtimeEnabled()
        bedtimeStatus = store.bedtimeStatus()
        mailPermission = MailAlertJob.notificationsAllowed(activity)
    }
    MonitorPage {
        MonitorSection("提醒设置") {
            MonitorRow("睡觉提醒", detail = when {
                !bedtimeEnabled -> "已关闭"
                !permissions.bedtimeNotifications || bedtimeStatus == FocusStore.PERMISSION -> "等待授权"
                bedtimeStatus == FocusStore.INTERRUPTED -> "提醒已中断"
                else -> "已开启"
            }) {
                RowActionButton(label = "设置", onClick = openBedtime)
            }
            MonitorDivider()
            MonitorRow("163 新邮件", detail = when {
                !mailEnabled -> "已关闭"
                !mailPermission -> "通知权限已关闭"
                else -> mailCheck
            }) {
                RowActionButton(label = "管理", onClick = openMail)
            }
        }
        ReminderPermissionsSection(activity, permissions, openUsage)
    }
}

@Composable
internal fun CompanionMailAlertsPage(activity: ComponentActivity, paired: Boolean, openNotifications: () -> Unit) {
    val enabled by rememberMailAlertEnabled(activity)
    val mailCheck = rememberMailCheck(activity)
    var canNotify by remember(activity) { mutableStateOf(MailAlertJob.notificationsAllowed(activity)) }
    var scheduleFailed by remember(activity) { mutableStateOf(false) }
    MonitorOnResume(activity) {
        canNotify = MailAlertJob.notificationsAllowed(activity)
    }
    MonitorPage {
        MonitorSection("邮件提醒") {
            MonitorRow(
                if (enabled) mailCheck else "已关闭",
                "只检查归类后的新未读邮件。通知只显示「有新邮件」，点开去 163 查看。",
            )
            if (!paired) MonitorRow("配对邮箱所有者的设备后可开启。")
            if (!canNotify) {
                MonitorRow("通知权限已关闭") {
                    RowActionButton(label = "去开启", onClick = openNotifications)
                }
            }
            if (scheduleFailed) MonitorRow("无法安排后台检查，请重试。")
            if (enabled && canNotify) {
                MonitorRow("手动检查") {
                    RowActionButton(label = "立即检查", onClick = { scheduleFailed = !MailAlertJob.checkNow(activity) })
                }
            }
            MonitorRow("后台检查") {
                RowActionButton(
                    label = if (enabled) "关闭提醒" else "开启提醒",
                    primary = !enabled,
                    danger = enabled,
                    enabled = enabled || (paired && canNotify),
                    onClick = {
                        scheduleFailed = false
                        if (enabled) {
                            MailAlertJob.disable(activity)
                        } else {
                            scheduleFailed = !MailAlertJob.enable(activity)
                        }
                    },
                )
            }
        }
    }
}

@Composable
private fun rememberMailAlertEnabled(activity: ComponentActivity): State<Boolean> {
    val enabled = remember(activity) { mutableStateOf(MailAlertJob.enabled(activity)) }
    DisposableEffect(activity) {
        val unsubscribe = MailAlertJob.observeEnabled(MailAlertJob.prefs(activity)) { enabled.value = it }
        onDispose { unsubscribe.run() }
    }
    return enabled
}

@Composable
private fun rememberMailCheck(activity: ComponentActivity): String {
    val prefs = remember(activity) { MailAlertJob.prefs(activity) }
    fun description(): String {
        val checked = prefs.getLong("checked", 0)
        if (checked == 0L) return "等待首次检查结果"
        val time = DateFormat.getDateTimeInstance(DateFormat.SHORT, DateFormat.SHORT).format(Date(checked))
        return "$time · ${prefs.getString("result", "")}" 
    }
    var status by remember(prefs) { mutableStateOf(description()) }
    DisposableEffect(prefs) {
        val listener = SharedPreferences.OnSharedPreferenceChangeListener { _, _ -> status = description() }
        prefs.registerOnSharedPreferenceChangeListener(listener)
        status = description()
        onDispose { prefs.unregisterOnSharedPreferenceChangeListener(listener) }
    }
    return status
}
