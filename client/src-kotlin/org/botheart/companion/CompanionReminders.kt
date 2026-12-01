package org.botheart.companion

import androidx.activity.ComponentActivity
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue

@Composable
internal fun CompanionRemindersPage(
    activity: ComponentActivity,
    bedtimeNotifications: Boolean,
    openBedtime: () -> Unit,
    openMail: () -> Unit,
) {
    val store = remember(activity) { FocusStore(activity) }
    var bedtimeEnabled by remember(store) { mutableStateOf(store.bedtimeEnabled()) }
    var bedtimeStatus by remember(store) { mutableStateOf(store.bedtimeStatus()) }
    var mailEnabled by remember(activity) { mutableStateOf(MailAlertJob.enabled(activity)) }
    var mailPermission by remember(activity) { mutableStateOf(MailAlertJob.notificationsAllowed(activity)) }
    MonitorOnResume(activity) {
        bedtimeEnabled = store.bedtimeEnabled()
        bedtimeStatus = store.bedtimeStatus()
        mailEnabled = MailAlertJob.enabled(activity)
        mailPermission = MailAlertJob.notificationsAllowed(activity)
    }
    MonitorPage {
        MonitorSection("提醒设置") {
            MonitorRow("睡觉提醒", detail = when {
                !bedtimeEnabled -> "已关闭"
                !bedtimeNotifications || bedtimeStatus == FocusStore.PERMISSION -> "等待授权"
                bedtimeStatus == FocusStore.INTERRUPTED -> "提醒已中断"
                else -> "已开启"
            }) {
                OutlinedButton(onClick = openBedtime) { Text("设置") }
            }
            MonitorDivider()
            MonitorRow("163 新邮件", detail = when {
                !mailEnabled -> "已关闭"
                !mailPermission -> "通知权限已关闭"
                else -> "已开启"
            }) {
                OutlinedButton(onClick = openMail) { Text("管理") }
            }
        }
    }
}

@Composable
internal fun CompanionMailAlertsPage(activity: ComponentActivity, paired: Boolean, openNotifications: () -> Unit) {
    var enabled by remember(activity) { mutableStateOf(MailAlertJob.enabled(activity)) }
    var canNotify by remember(activity) { mutableStateOf(MailAlertJob.notificationsAllowed(activity)) }
    var scheduleFailed by remember(activity) { mutableStateOf(false) }
    MonitorOnResume(activity) {
        enabled = MailAlertJob.enabled(activity)
        canNotify = MailAlertJob.notificationsAllowed(activity)
    }
    MonitorPage {
        MonitorSection("邮件提醒") {
            MonitorRow(
                if (enabled) "已开启" else "已关闭",
                "只检查归类后的新未读邮件。通知只显示「有新邮件」，点开去 163 查看。",
            )
            if (!paired) MonitorRow("配对邮箱所有者的设备后可开启。")
            if (!canNotify) {
                MonitorRow("通知权限已关闭") {
                    TextButton(onClick = openNotifications) { Text("管理权限") }
                }
            }
            if (scheduleFailed) MonitorRow("无法安排后台检查，请重试。")
            MonitorRow("后台检查") {
                TextButton(
                    enabled = enabled || (paired && canNotify),
                    onClick = {
                        scheduleFailed = false
                        if (enabled) {
                            MailAlertJob.disable(activity)
                            enabled = false
                        } else {
                            enabled = MailAlertJob.enable(activity)
                            scheduleFailed = !enabled
                        }
                    },
                ) { Text(if (enabled) "关闭邮件提醒" else "开启邮件提醒") }
            }
        }
    }
}
