package org.botheart.companion

import androidx.activity.ComponentActivity
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.DatePicker
import androidx.compose.material3.DatePickerDialog
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.SelectableDates
import androidx.compose.material3.rememberDatePickerState
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.produceState
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import android.content.SharedPreferences
import java.time.Instant
import java.time.LocalDate
import java.time.LocalTime
import java.time.ZoneOffset
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject

@Composable
internal fun CompanionUsageReportsPage(
    activity: ComponentActivity,
    connection: ChatConnection?,
    permissions: CompanionPermissions,
    showWeekly: Boolean,
    showDate: String?,
    openUsage: () -> Unit,
    openNotifications: () -> Unit,
) {
    val prefs = remember(activity) { UsageReportJob.prefs(activity) }
    var revision by remember { mutableIntStateOf(0) }
    var weekly by rememberSaveable(showWeekly) { mutableStateOf(showWeekly) }
    var selectedDate by rememberSaveable(showDate) { mutableStateOf(showDate) }
    var editingTime by remember { mutableStateOf<Boolean?>(null) }
    var editingApp by remember { mutableStateOf<Pair<String, String>?>(null) }
    var enableFailed by remember { mutableStateOf(false) }
    val scope = rememberCoroutineScope()
    val today = LocalDate.now()
    var custom by rememberSaveable(showDate, showWeekly) { mutableStateOf(false) }
    var startText by rememberSaveable { mutableStateOf(today.minusDays(6).toString()) }
    var endText by rememberSaveable { mutableStateOf(today.toString()) }
    val start = LocalDate.parse(startText)
    val end = LocalDate.parse(endText)
    var editingStart by remember { mutableStateOf<Boolean?>(null) }
    var customReport by remember { mutableStateOf<JSONObject?>(null) }
    var collecting by remember { mutableStateOf(false) }
    var collectionFailed by remember { mutableStateOf(false) }
    var delivery by remember(connection) { mutableStateOf("") }
    MonitorOnResume(activity) { revision++ }
    DisposableEffect(prefs) {
        val listener = SharedPreferences.OnSharedPreferenceChangeListener { _, _ -> revision++ }
        prefs.registerOnSharedPreferenceChangeListener(listener)
        onDispose { prefs.unregisterOnSharedPreferenceChangeListener(listener) }
    }
    val enabled = remember(revision) { UsageReportJob.enabled(activity) }
    val notify = remember(revision) { UsageReportJob.notificationsAllowed(activity) }
    val dates = remember(revision, weekly) { UsageReportJob.dates(activity, weekly) }
    val date = selectedDate?.takeIf(dates::contains) ?: dates.firstOrNull()
    val report = if (custom) customReport else remember(revision, weekly, date) { date?.let { UsageReportJob.report(activity, weekly, it) } }
    val grouped by produceState<Pair<JSONObject, JSONObject>?>(null, report, revision) {
        if (report != null) {
            value = report to withContext(Dispatchers.IO) { UsageReportJob.displayCategories(activity, report) }
        }
    }
    val requestEnabled = remember(revision, connection) { UsageReportRequests.enabled(activity, connection) }
    val requestPending = remember(revision, connection) { UsageReportRequests.pending(activity, connection) }
    MonitorPage {
        MonitorSection(if (custom) "自定义总结" else "按日期统计") {
            if (!custom) {
                MonitorRow("按日期查看用机总结", "包含起止日，最多 56 天") {
                    RowActionButton(label = "自定义", onClick = { custom = true })
                }
            } else {
                MonitorRow("起始日期", startText) {
                    RowActionButton(label = "修改", onClick = { editingStart = true }, enabled = !collecting && delivery != "sending")
                }
                MonitorRow("结束日期", endText) {
                    RowActionButton(label = "修改", onClick = { editingStart = false }, enabled = !collecting && delivery != "sending")
                }
                val valid = UsageReport.validCustomRange(start, end, today)
                if (!valid) MonitorRow("请选择有效范围，起止日期均计入，最多 56 天")
                if (!permissions.usage) MonitorRow("访问 Android 近期用机记录需要授权") {
                    RowActionButton(label = "去授权", onClick = openUsage)
                }
                MonitorRow(if (collecting) "正在读取用机记录" else "应用明细仅在本机查看") {
                    RowActionButton(
                        label = "生成总结",
                        primary = true,
                        enabled = valid && !collecting && delivery != "sending",
                        onClick = {
                            collecting = true
                            collectionFailed = false
                            customReport = null
                            delivery = ""
                            scope.launch {
                                try {
                                    customReport = withContext(Dispatchers.IO) { UsageReportJob.custom(activity, start, end) }
                                } catch (cancelled: CancellationException) {
                                    throw cancelled
                                } catch (_: Exception) {
                                    collectionFailed = true
                                } finally {
                                    collecting = false
                                }
                            }
                        },
                    )
                }
                if (collectionFailed) MonitorRow("生成失败，请重新生成")
                MonitorDivider()
                MonitorRow("切换回常规统计") {
                    RowActionButton(label = "返回", onClick = { custom = false })
                }
            }
        }
        if (custom) {
            if (report != null) MonitorSection("查看报告") {
                UsageReportOverview(report)
                val sendStatus = when (delivery) {
                    "sending" -> "正在发送"
                    "sent" -> "已发送到 QQ 私聊"
                    "uncertain" -> "QQ 投递未取得确认，请在私聊中查看"
                    "failed" -> "发送失败，可以重试"
                    else -> if (connection == null) "配对手机后可发送" else "发送汇总和建议"
                }
                MonitorRow("QQ 投递", sendStatus) {
                    RowActionButton(
                        label = if (delivery == "failed") "重试" else "发送到 QQ",
                        primary = true,
                        enabled = connection != null && delivery !in setOf("sending", "sent", "uncertain"),
                        onClick = {
                            if (connection != null) {
                                delivery = "sending"
                                scope.launch {
                                    try {
                                        delivery = withContext(Dispatchers.IO) {
                                            UsageReportRequests.send(activity, connection, report)
                                        }
                                    } catch (cancelled: CancellationException) {
                                        throw cancelled
                                    } catch (_: Exception) {
                                        delivery = "failed"
                                    }
                                }
                            }
                        },
                    )
                }
            }
        }
        if (!custom) MonitorSection("查看报告") {
            MonitorRow(if (weekly) "用机周报" else "用机日报") {
                RowActionButton(
                    label = if (weekly) "看日报" else "看周报",
                    onClick = {
                        weekly = !weekly
                        selectedDate = null
                    },
                )
            }
            if (report == null) {
                MonitorRow(if (enabled) "报告生成后会显示在这里" else "开启推送后生成报告")
            } else {
                val period = report.optString("start") + if (weekly) " 至 ${report.optString("end")}" else ""
                val index = dates.indexOf(date)
                if (dates.size > 1) MonitorRow(period) {
                    TextButton(onClick = { selectedDate = dates[index + 1] }, enabled = index + 1 < dates.size) { Text("较早") }
                    TextButton(onClick = { selectedDate = dates[index - 1] }, enabled = index > 0) { Text("较新") }
                }
                MonitorDivider()
                UsageReportOverview(report, if (dates.size > 1) "总用量" else period)
                when (remember(revision, weekly) { prefs.getString(if (weekly) "delivery.weekly" else "delivery.daily", "") }) {
                    "sent" -> MonitorRow("最近一次 QQ 投递已确认")
                    "uncertain" -> MonitorRow("最近一次 QQ 投递未取得确认")
                }
            }
        }
        grouped?.takeIf { it.first === report }?.second?.let { chartReport ->
            UsageReportCharts(chartReport, showDays = custom || weekly)
            MonitorSection("总结与建议") { UsageReportInsights(chartReport) }
            val apps = chartReport.optJSONArray("apps")
            if (apps != null && apps.length() > 0) MonitorSection("应用明细") {
                for (i in 0 until apps.length()) apps.getJSONObject(i).let { row ->
                    val pkg = row.getString("package")
                    val label = row.getString("label")
                    val category = row.getString("category")
                    val minutes = row.getInt("minutes")
                    val time = if (minutes == 0) "不足 1 分钟" else duration(minutes)
                    MonitorRow(label, "$time · $category") {
                        RowActionButton(label = "改分类", onClick = { editingApp = pkg to label })
                    }
                }
            }
        }
        if (!custom) MonitorSection("日报与周报") {
            MonitorRow("推送用机报告", "手机通知和配对的 QQ 私聊。应用明细仅保存在手机上。") {
                Switch(checked = enabled, onCheckedChange = {
                    enableFailed = if (it) !UsageReportJob.enable(activity, connection) else {
                        UsageReportJob.disable(activity)
                        false
                    }
                }, enabled = enabled || (connection != null && permissions.usage && notify))
            }
            if (connection == null) MonitorRow("配对手机后可开启 QQ 推送")
            if (!permissions.usage) MonitorRow("使用情况访问") {
                RowActionButton(label = "去授权", onClick = openUsage)
            }
            if (!notify) MonitorRow("用机报告通知") {
                RowActionButton(label = "去授权", onClick = openNotifications)
            }
            if (enableFailed) MonitorRow("无法开启推送，请检查权限后重试")
            for (week in listOf(false, true)) {
                val minute = remember(revision, week) { UsageReportJob.minute(activity, week) }
                MonitorDivider()
                MonitorRow(if (week) "每周一·上周周报" else "每天·昨日用机日报", LocalTime.ofSecondOfDay(minute * 60L).toString()) {
                    RowActionButton(label = "修改", onClick = { editingTime = week })
                }
            }
        }
        MonitorSection("QQ 请求") {
            val requestStatus = when {
                connection == null -> "配对手机后可开启"
                requestPending && requestEnabled -> "等待与 QQ 同步授权"
                requestPending -> "手机已停止处理，等待与 QQ 同步关闭"
                requestEnabled && !permissions.usage -> "需要系统使用情况访问才能回传"
                else -> "从已配对的 QQ 私聊发起，只发送汇总和建议"
            }
            MonitorRow("允许从 QQ 请求用机总结", requestStatus) {
                Switch(checked = requestEnabled, enabled = connection != null && (requestEnabled || permissions.usage),
                    onCheckedChange = { desired ->
                        if (connection != null) {
                            UsageReportRequests.setEnabled(activity, connection, desired)
                            scope.launch(Dispatchers.IO) { UsageReportRequests.poll(activity.applicationContext) }
                        }
                    })
            }
        }
    }
    editingStart?.let { beginning ->
        UsageDateDialog(if (beginning) start else end, today, { editingStart = null }) { date ->
            if (beginning) startText = date.toString() else endText = date.toString()
            editingStart = null
            customReport = null
            collectionFailed = false
            delivery = ""
        }
    }
    editingTime?.let { week ->
        val minute = UsageReportJob.minute(activity, week)
        CompanionTimeDialog(minute / 60, minute % 60, if (week) "周报时间" else "日报时间", dismiss = { editingTime = null }) { hour, min ->
            UsageReportJob.setMinute(activity, week, hour * 60 + min)
            editingTime = null
        }
    }
    editingApp?.let { (pkg, label) ->
        val selected = prefs.getString("category.$pkg", "").orEmpty()
        val options = UsageReportCategories.OPTIONS.let { if (selected.isNotEmpty() && selected !in it) it + selected else it }
        AlertDialog(onDismissRequest = { editingApp = null }, title = { Text("$label 的分类") }, text = {
            Column(Modifier.heightIn(max = 380.dp).verticalScroll(rememberScrollState())) {
                for (category in listOf("") + options) {
                    TextButton(onClick = {
                        UsageReportJob.setCategory(activity, pkg, category)
                        editingApp = null
                    }) { Text(category.ifEmpty { "自动分类" } + if (category == selected) "（当前）" else "") }
                }
            }
        }, confirmButton = {}, dismissButton = { TextButton(onClick = { editingApp = null }) { Text("取消") } })
    }
}

@Composable
private fun UsageReportOverview(report: JSONObject, title: String = "总用量") {
    MonitorRow(title, "总用量 ${duration(report.optInt("total_minutes"))} · 睡前 ${duration(report.optInt("bedtime_minutes"))}")
    if (!report.isNull("week_delta_minutes")) {
        val change = report.optInt("week_delta_minutes")
        val difference = when {
            change > 0 -> "增加 ${duration(change)}"
            change < 0 -> "减少 ${duration(-change)}"
            else -> "持平"
        }
        MonitorRow("与前一周相比", difference)
    }
    if (!report.optBoolean("complete")) MonitorRow("系统可提供的历史记录不完整，统计仅供参考")
}

@Composable
private fun UsageReportInsights(report: JSONObject) {
    MonitorRow("总结", report.optString("summary"))
    if (report.optBoolean("legacy_system_time")) MonitorRow("历史汇总包含当时记录的系统界面用量")
    val suggestions = report.optJSONArray("recommendations")
    if (suggestions != null) for (i in 0 until suggestions.length()) {
        MonitorRow("建议 ${i + 1}", suggestions.optString(i))
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun UsageDateDialog(initial: LocalDate, today: LocalDate, dismiss: () -> Unit, confirm: (LocalDate) -> Unit) {
    val max = today.atStartOfDay(ZoneOffset.UTC).toInstant().toEpochMilli()
    val state = rememberDatePickerState(
        initialSelectedDateMillis = initial.coerceAtMost(today).atStartOfDay(ZoneOffset.UTC).toInstant().toEpochMilli(),
        yearRange = 1900..today.year.coerceAtLeast(1900),
        selectableDates = remember(max) {
            object : SelectableDates {
                override fun isSelectableDate(utcTimeMillis: Long): Boolean = utcTimeMillis <= max
            }
        },
    )
    val selected = state.selectedDateMillis?.takeIf { it <= max }
    DatePickerDialog(onDismissRequest = dismiss, confirmButton = {
        TextButton(enabled = selected != null, onClick = {
            selected?.let { confirm(Instant.ofEpochMilli(it).atOffset(ZoneOffset.UTC).toLocalDate()) }
        }) { Text("确定") }
    }, dismissButton = { TextButton(onClick = dismiss) { Text("取消") } }) { DatePicker(state = state, title = null) }
}

private fun duration(minutes: Int): String = if (minutes >= 60) "${minutes / 60} 小时 ${minutes % 60} 分" else "$minutes 分钟"
