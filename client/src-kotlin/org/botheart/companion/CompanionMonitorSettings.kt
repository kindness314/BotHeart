package org.botheart.companion

import android.content.SharedPreferences
import androidx.activity.ComponentActivity
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.relocation.BringIntoViewRequester
import androidx.compose.foundation.relocation.bringIntoViewRequester
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.DatePicker
import androidx.compose.material3.DatePickerDialog
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.SelectableDates
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TimePicker
import androidx.compose.material3.TimePickerLayoutType
import androidx.compose.material3.rememberDatePickerState
import androidx.compose.material3.rememberTimePickerState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalFocusManager
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import androidx.compose.ui.window.DialogProperties
import java.text.DateFormat
import java.time.Instant
import java.time.LocalDate
import java.time.ZoneId
import java.time.ZoneOffset
import java.util.Date
import kotlinx.coroutines.launch

@Composable
internal fun CompanionStudySettingsPage(
    activity: ComponentActivity,
    permissions: CompanionPermissions,
    openUsage: () -> Unit,
    openNotifications: () -> Unit,
) {
    val store = remember(activity) { FocusStore(activity) }
    var picker by rememberSaveable { mutableStateOf<MonitorAppMode?>(null) }
    var savedMinutes by remember { mutableStateOf(store.studyMinutes()) }
    var draftMinutes by rememberSaveable { mutableStateOf<String?>(null) }
    MonitorPage {
        MonitorSection("学习提醒") {
            MonitorRow("未允许 App 的累计时长", "超过 $savedMinutes 分钟提醒，下次开始学习时生效。") {
                RowActionButton(label = "修改", onClick = { draftMinutes = savedMinutes.toString() })
            }
        }
        MonitorSection("复习豁免应用") {
            MonitorRow("AI 例外应用") {
                RowActionButton(label = "管理", onClick = { picker = MonitorAppMode.AiExceptions })
            }
            MonitorDivider()
            MonitorRow("其他例外应用") {
                RowActionButton(label = "管理", onClick = { picker = MonitorAppMode.OtherExceptions })
            }
            MonitorDivider()
            MonitorRow("例外设置在下次开启复习检测时生效。")
        }
        MonitorPermissionsSection(activity, permissions, openUsage, openNotifications)
    }
    picker?.let { mode ->
        MonitorAppPicker(mode, dismiss = { picker = null }) { selected ->
            store.setExceptions(mode == MonitorAppMode.AiExceptions, selected)
            picker = null
        }
    }
    draftMinutes?.let { value ->
        val minutes = value.toIntOrNull()?.takeIf { it in 1..1440 }
        AlertDialog(
            onDismissRequest = { draftMinutes = null },
            title = { Text("学习提醒阈值") },
            text = {
                OutlinedTextField(value, { draftMinutes = it.filter(Char::isDigit).take(4) },
                    label = { Text("累计时长（分钟）") }, supportingText = { Text("1–1440 分钟") },
                    keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                    singleLine = true, isError = minutes == null)
            },
            confirmButton = {
                TextButton(enabled = minutes != null, onClick = {
                    if (minutes != null) {
                        store.studyMinutes(minutes)
                        savedMinutes = minutes
                        draftMinutes = null
                    }
                }) { Text("保存") }
            },
            dismissButton = { TextButton(onClick = { draftMinutes = null }) { Text("取消") } },
        )
    }
}

@Composable
internal fun CompanionManualModePage(
    activity: ComponentActivity,
    permissions: CompanionPermissions,
    openUsage: () -> Unit,
    openNotifications: () -> Unit,
) {
    val store = remember(activity) { FocusStore(activity) }
    val focus = LocalFocusManager.current
    val permissionSection = remember { BringIntoViewRequester() }
    val scope = rememberCoroutineScope()
    var status by remember(store) { mutableStateOf(store.status()) }
    var exam by rememberSaveable { mutableLongStateOf(store.exam()) }
    var window by rememberSaveable { mutableStateOf(store.window().toString()) }
    var threshold by rememberSaveable { mutableStateOf(store.threshold().toString()) }
    var apps by rememberSaveable { mutableStateOf(ArrayList(store.apps())) }
    var pickApps by rememberSaveable { mutableStateOf(false) }
    var pickDate by rememberSaveable { mutableStateOf(false) }
    var pickedDay by rememberSaveable { mutableStateOf<Long?>(null) }
    var message by rememberSaveable { mutableStateOf<String?>(null) }
    var needsPermissions by rememberSaveable { mutableStateOf(false) }
    DisposableEffect(store) {
        val changed = SharedPreferences.OnSharedPreferenceChangeListener { _, key ->
            if (key == FocusStore.MANUAL_STATUS_KEY) status = store.status()
        }
        store.prefs.registerOnSharedPreferenceChangeListener(changed)
        onDispose { store.prefs.unregisterOnSharedPreferenceChangeListener(changed) }
    }
    val active = status == FocusStore.ACTIVE || status == FocusStore.PENDING
    val dateLabel = remember(exam) {
        if (exam == 0L) null else DateFormat.getDateTimeInstance(DateFormat.MEDIUM, DateFormat.SHORT).format(Date(exam))
    }
    val beforeParsed = window.trim().toIntOrNull()
    val limitParsed = threshold.trim().toIntOrNull()
    val windowInvalid = beforeParsed == null || beforeParsed !in 2..1440
    val thresholdInvalid = limitParsed == null || limitParsed < 1 || (beforeParsed != null && limitParsed >= beforeParsed)
    MonitorPage {
        MonitorSection("手动考前提醒") {
            MonitorRow(when (status) {
                FocusStore.PENDING -> "正在启动"
                FocusStore.ACTIVE -> "已开启 · 开考时自动停止"
                FocusStore.FIRED -> "已提醒 · 本次监测已结束"
                FocusStore.ENDED -> "已到开考时间"
                FocusStore.STOPPED -> "已停止"
                FocusStore.PERMISSION -> "权限不可用 · 本次监测已结束"
                FocusStore.INTERRUPTED -> "监测中断 · 可以重新开启"
                else -> "未开启"
            }, "所选应用每累计达到一次设定时长，就提醒一次，直到开考或手动停止。")
            MonitorDivider()
            MonitorRow("开考时间", dateLabel) {
                RowActionButton(
                    label = if (dateLabel == null) "选择" else "修改",
                    enabled = !active,
                    onClick = {
                        focus.clearFocus()
                        pickDate = true
                    },
                )
            }
            Column(Modifier.padding(horizontal = 16.dp, vertical = 8.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
                OutlinedTextField(
                    value = window,
                    onValueChange = { window = it.filter(Char::isDigit).take(4); message = null },
                    label = { Text("考前监测时长（分钟）") },
                    keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                    singleLine = true,
                    enabled = !active,
                    isError = windowInvalid,
                    supportingText = { Text(if (windowInvalid) "须为 2 至 1440 分钟" else "例如 120 表示开考前 2 小时开始监测") },
                    modifier = Modifier.fillMaxWidth(),
                )
                OutlinedTextField(
                    value = threshold,
                    onValueChange = { threshold = it.filter(Char::isDigit).take(4); message = null },
                    label = { Text("累计使用多久后提醒（分钟）") },
                    keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                    singleLine = true,
                    enabled = !active,
                    isError = thresholdInvalid,
                    supportingText = { Text(if (thresholdInvalid) "须至少 1 分钟且短于监测时长" else "达到该时长即触发一次提醒") },
                    modifier = Modifier.fillMaxWidth(),
                )
                message?.let { err ->
                    Text(err, color = MaterialTheme.colorScheme.error, style = MaterialTheme.typography.bodySmall)
                }
            }
            MonitorRow("监测应用", if (apps.isEmpty()) null else "已选择 ${apps.size} 个应用") {
                RowActionButton(
                    label = if (apps.isEmpty()) "选择" else "管理",
                    enabled = !active,
                    onClick = {
                        focus.clearFocus()
                        pickApps = true
                    },
                )
            }
            FormActionButton(
                label = if (active) "停止考前模式" else "开启考前模式",
                primary = true,
                danger = active,
                onClick = {
                    focus.clearFocus()
                    val current = store.status()
                    if (current == FocusStore.PENDING || current == FocusStore.ACTIVE) {
                        FocusService.stopManual(activity)
                    } else if (!FocusService.ready(activity, false)) {
                        needsPermissions = true
                    } else {
                        val before = window.trim().toIntOrNull()
                        val limit = threshold.trim().toIntOrNull()
                        message = when {
                            before == null || limit == null || !FocusRule.validManualWindow(before, limit) ->
                                "监测时长须为 2 至 1440 分钟，提醒阈值须至少为 1 分钟，并且短于监测时长。"
                            exam <= System.currentTimeMillis() || apps.isEmpty() -> "请选择未来的开考时间和至少一个应用。"
                            !FocusService.startManual(activity, exam, before, limit, apps.toSet()) ->
                                "系统未能启动考前模式，请在此页面重试。"
                            else -> null
                        }
                    }
                },
                modifier = Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 8.dp),
            )
        }
        Box(Modifier.bringIntoViewRequester(permissionSection)) {
            MonitorPermissionsSection(activity, permissions, openUsage, openNotifications)
        }
    }
    if (pickApps) {
        MonitorAppPicker(MonitorAppMode.Manual, apps, dismiss = { pickApps = false }) {
            apps = ArrayList(it)
            pickApps = false
        }
    }
    if (pickDate) {
        ExamDateDialog(exam, dismiss = { pickDate = false }) {
            pickedDay = it
            pickDate = false
        }
    }
    pickedDay?.let { day ->
        ExamTimeDialog(exam, day, dismiss = { pickedDay = null }) {
            exam = it
            pickedDay = null
        }
    }
    if (needsPermissions) {
        AlertDialog(
            onDismissRequest = { needsPermissions = false },
            text = { Text("请授予使用情况访问并允许相应的提醒通知。") },
            confirmButton = {
                TextButton(onClick = {
                    needsPermissions = false
                    scope.launch { permissionSection.bringIntoView() }
                }) { Text("前往权限") }
            },
            dismissButton = { TextButton(onClick = { needsPermissions = false }) { Text("取消") } },
        )
    }
}

@Composable
private fun MonitorPermissionsSection(
    activity: ComponentActivity,
    permissions: CompanionPermissions,
    openUsage: () -> Unit,
    openNotifications: () -> Unit,
) {
    MonitorSection("系统权限") {
        MonitorRow("使用情况访问", if (permissions.usage) "已授权" else "未授权") {
            RowActionButton(label = if (permissions.usage) "管理" else "授权", onClick = openUsage)
        }
        MonitorDivider()
        MonitorRow("检测提醒通知", if (permissions.studyNotifications) "已开启" else "未开启") {
            RowActionButton(label = if (permissions.studyNotifications) "管理" else "开启", onClick = openNotifications)
        }
        MonitorDivider()
        MonitorOverlayPermission(activity)
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun ExamDateDialog(exam: Long, dismiss: () -> Unit, confirm: (Long) -> Unit) {
    val zone = ZoneId.systemDefault()
    val today = LocalDate.now(zone)
    val initial = if (exam == 0L) today else Instant.ofEpochMilli(exam).atZone(zone).toLocalDate()
    CompanionDateDialog(initial, today, "下一步", dismiss, confirm)
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
internal fun CompanionDateDialog(initial: LocalDate, today: LocalDate, confirmLabel: String,
                                 dismiss: () -> Unit, confirm: (Long) -> Unit) {
    val todayUtc = today.atStartOfDay(ZoneOffset.UTC).toInstant().toEpochMilli()
    val date = rememberDatePickerState(
        initialSelectedDateMillis = initial.coerceAtLeast(today).atStartOfDay(ZoneOffset.UTC).toInstant().toEpochMilli(),
        selectableDates = remember(todayUtc) {
            object : SelectableDates {
                override fun isSelectableDate(utcTimeMillis: Long): Boolean = utcTimeMillis >= todayUtc
            }
        },
    )
    val day = date.selectedDateMillis
    DatePickerDialog(
        onDismissRequest = dismiss,
        confirmButton = {
            TextButton(enabled = day != null && day >= todayUtc, onClick = { day?.let(confirm) }) { Text(confirmLabel) }
        },
        dismissButton = { TextButton(onClick = dismiss) { Text("取消") } },
    ) { DatePicker(state = date, title = null) }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun ExamTimeDialog(exam: Long, dayUtc: Long, dismiss: () -> Unit, confirm: (Long) -> Unit) {
    val zone = ZoneId.systemDefault()
    val initial = if (exam == 0L) Instant.now().atZone(zone) else Instant.ofEpochMilli(exam).atZone(zone)
    CompanionTimeDialog(initial.hour, initial.minute, "选择开考时间", dismiss) { hour, minute ->
        val day = Instant.ofEpochMilli(dayUtc).atOffset(ZoneOffset.UTC).toLocalDate()
        val selected = day.atTime(hour, minute).atZone(zone).withLaterOffsetAtOverlap()
        confirm(selected.toInstant().toEpochMilli())
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
internal fun CompanionTimeDialog(hour: Int, minute: Int, title: String,
                                 dismiss: () -> Unit, confirm: (Int, Int) -> Unit) {
    val time = rememberTimePickerState(hour, minute, is24Hour = true)
    AlertDialog(
        onDismissRequest = dismiss,
        modifier = Modifier.padding(horizontal = 8.dp).widthIn(max = 360.dp).fillMaxWidth(),
        properties = DialogProperties(usePlatformDefaultWidth = false),
        title = { Text(title) },
        text = {
            Box(Modifier.fillMaxWidth().verticalScroll(rememberScrollState()), contentAlignment = Alignment.TopCenter) {
                TimePicker(state = time, layoutType = TimePickerLayoutType.Vertical)
            }
        },
        confirmButton = {
            TextButton(onClick = { confirm(time.hour, time.minute) }) { Text("确定") }
        },
        dismissButton = { TextButton(onClick = dismiss) { Text("取消") } },
    )
}
