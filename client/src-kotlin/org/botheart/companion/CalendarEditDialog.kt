package org.botheart.companion

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawingPadding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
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
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.window.DialogProperties
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject
import java.time.DateTimeException
import java.time.Instant
import java.time.LocalDate
import java.time.LocalTime
import java.time.OffsetDateTime
import java.time.ZoneOffset
import java.time.temporal.ChronoUnit
import java.util.UUID

@Composable
internal fun CalendarEditDialog(
    connection: ChatConnection, event: CalendarEvent?, selected: LocalDate,
    supportsMetadata: Boolean, supportsPatch: Boolean, onDismiss: () -> Unit, onSaved: (LocalDate) -> Unit,
) {
    val eventId = event?.id
    val start = event?.start
    val end = event?.end
    val initialMetadata = event?.metadata ?: AgendaEventMetadata()
    val initialReminder = event?.reminders?.minutes
    val id = rememberSaveable { eventId ?: UUID.randomUUID().toString().replace("-", "") }
    var title by rememberSaveable { mutableStateOf(event?.title.orEmpty()) }
    var category by rememberSaveable { mutableStateOf(initialMetadata.category) }
    var important by rememberSaveable { mutableStateOf(initialMetadata.important) }
    var urgent by rememberSaveable { mutableStateOf(initialMetadata.urgent) }
    val now = OffsetDateTime.now(ZoneOffset.ofHours(8))
    val initialDate = start?.toLocalDate() ?: selected.coerceAtLeast(now.toLocalDate())
    val initialTime = start?.toLocalTime() ?: LocalTime.of(9, 0)
    var year by rememberSaveable { mutableStateOf(initialDate.year.toString()) }
    var month by rememberSaveable { mutableStateOf(initialDate.monthValue.toString()) }
    var day by rememberSaveable { mutableStateOf(initialDate.dayOfMonth.toString()) }
    var hour by rememberSaveable { mutableStateOf(initialTime.hour.toString().padStart(2, '0')) }
    var minute by rememberSaveable { mutableStateOf(initialTime.minute.toString().padStart(2, '0')) }
    var undated by rememberSaveable { mutableStateOf(event != null && start == null) }
    var choosingDate by rememberSaveable { mutableStateOf(false) }
    var choosingTime by rememberSaveable { mutableStateOf(false) }
    var choosingEndDate by rememberSaveable { mutableStateOf(false) }
    var choosingEndTime by rememberSaveable { mutableStateOf(false) }
    var endDay by rememberSaveable { mutableStateOf(end?.toLocalDate()?.toString()) }
    var endTime by rememberSaveable { mutableStateOf(end?.toLocalTime()?.truncatedTo(ChronoUnit.MINUTES)?.toString().orEmpty()) }
    var reminder by rememberSaveable { mutableStateOf(initialReminder?.toString().orEmpty()) }
    var clearReminders by rememberSaveable { mutableStateOf(false) }
    var pending by remember { mutableStateOf(false) }
    var confirmCancel by rememberSaveable { mutableStateOf(false) }
    var error by rememberSaveable { mutableStateOf<String?>(null) }
    val scope = rememberCoroutineScope()
    val focus = LocalFocusManager.current
    val date = calendarDate(year, month, day)
    val time = calendarTime(hour, minute)
    val endDate = endDay?.let(LocalDate::parse)
    val canChooseUndated = supportsPatch || event == null || start == null || event.deadline

    fun submit(action: String) {
        if (pending) return
        val body = JSONObject().put("action", action).put("id", id)
        var savedDay = start?.toLocalDate() ?: selected
        if (action != "cancel") {
            val begins = if (undated) null else if (date != null && time != null) agendaEditedTime(start, date, time) else {
                error = "请选择或填写有效的日期和时间。"
                return
            }
            val finish = if (undated) null else endDate?.let { agendaEditedTime(end, it, LocalTime.parse(endTime)) }
            val parsedMinutes = reminder.trim().toIntOrNull()?.takeIf { it in 0..10080 }
            val minutes = if (undated || clearReminders) null else parsedMinutes
            val nowAtSave = OffsetDateTime.now()
            val startChanged = begins != start
            val minutesChanged = minutes != initialReminder
            if (title.isBlank() || (begins != null && startChanged && !begins.isAfter(nowAtSave))) {
                error = "请填写事项，并将新选的时间设在未来。"
                return
            }
            if (!undated && !clearReminders && reminder.isNotBlank() && minutes == null) {
                error = "固定提醒须提前 0–10080 分钟。"
                return
            }
            if (undated && event?.reminders?.configured == true && !clearReminders) {
                error = "设为日期待定前，请先取消这项日程的全部提醒。"
                return
            }
            if (finish != null && begins != null && !finish.isAfter(begins)) {
                error = "结束时间须晚于开始时间。"
                return
            }
            if (begins != null && minutes != null && (startChanged || minutesChanged) &&
                !begins.minusMinutes(minutes.toLong()).isAfter(nowAtSave)) {
                error = "提醒时间已过，请缩短提前量。"
                return
            }

            if (begins != null) savedDay = begins.toLocalDate()
            val full = action == "add" || !supportsPatch
            if (full || title.trim() != event?.title) body.put("title", title.trim())
            if (full || startChanged) body.put("starts_at", begins?.toString().orEmpty())
            if (undated && (full || startChanged)) body.put("deadline", true)
            if (full || minutesChanged) body.put("minutes", minutes ?: JSONObject.NULL)
            if (full || finish != end || (startChanged && finish != null)) body.put("ends_at", finish?.toString() ?: JSONObject.NULL)
            if (clearReminders) body.put("clear_reminders", true)
            val updatedMetadata = AgendaEventMetadata(category.trim().ifBlank { DEFAULT_AGENDA_CATEGORY }, important, urgent)
            if (supportsMetadata && (full || updatedMetadata != initialMetadata)) body.put("metadata", JSONObject()
                .put("category", updatedMetadata.category)
                .put("important", updatedMetadata.important ?: JSONObject.NULL)
                .put("urgent", updatedMetadata.urgent ?: JSONObject.NULL))
        }
        pending = true
        error = null
        scope.launch {
            try {
                withContext(Dispatchers.IO) { connection.call("POST", "agenda", body).getJSONObject("event") }
                onSaved(savedDay)
            } catch (cancelled: CancellationException) {
                throw cancelled
            } catch (failure: Exception) {
                error = when ((failure as? ChatConnection.Failure)?.code) {
                    401, 403 -> "设备授权不可用，请重新配对。"
                    422 -> "Bot 未接受这次更改，请检查表单，或关闭后刷新日程。"
                    else -> "未能确认 Bot 是否已保存，可重试。"
                }
            } finally {
                pending = false
            }
        }
    }

    if (confirmCancel) {
        AlertDialog(
            onDismissRequest = { if (!pending) { confirmCancel = false; error = null } },
            title = { Text("取消这项日程？") },
            text = {
                Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Text("取消后，Bot 日程表和相关提醒会一并更新。")
                    error?.let { Text(it, color = MaterialTheme.colorScheme.error, style = MaterialTheme.typography.bodySmall) }
                }
            },
            confirmButton = {
                TextButton(enabled = !pending, onClick = { submit("cancel") }) {
                    Text(if (pending) "正在同步…" else "确认取消", color = MaterialTheme.colorScheme.error)
                }
            },
            dismissButton = {
                TextButton(enabled = !pending, onClick = { confirmCancel = false; error = null }) { Text("返回编辑") }
            },
        )
    } else {
        Dialog(
            onDismissRequest = { if (!pending) onDismiss() },
            properties = DialogProperties(usePlatformDefaultWidth = false),
        ) {
            Surface(Modifier.fillMaxSize(), color = MaterialTheme.colorScheme.background) {
                Column(Modifier.fillMaxSize().safeDrawingPadding()) {
                    Row(
                        Modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 8.dp),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        TextButton(enabled = !pending, onClick = onDismiss) { Text("关闭") }
                        Text(
                            if (eventId == null) "新增个人日程" else "编辑个人日程",
                            style = MaterialTheme.typography.titleMedium,
                            color = MaterialTheme.colorScheme.onSurface,
                        )
                        Button(enabled = !pending, onClick = { submit(if (eventId == null) "add" else "update") }) {
                            Text(if (pending) "同步中…" else "保存")
                        }
                    }
                    HorizontalDivider(color = MaterialTheme.colorScheme.outlineVariant)
                    Column(
                        Modifier.weight(1f).verticalScroll(rememberScrollState()).padding(horizontal = 20.dp, vertical = 16.dp),
                        verticalArrangement = Arrangement.spacedBy(12.dp),
                    ) {
                        OutlinedTextField(
                            title, { title = it.take(200); error = null },
                            label = { Text("事项") }, singleLine = true, enabled = !pending,
                            modifier = Modifier.fillMaxWidth(),
                        )
                        if (supportsMetadata) {
                            OutlinedTextField(
                                category, { category = it.take(40) }, modifier = Modifier.fillMaxWidth(),
                                label = { Text("日程类型") }, singleLine = true, enabled = !pending,
                            )
                            AgendaChoice("选择预设类型", agendaCategories.map { it to it }, enabled = !pending) { category = it }
                            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                                val importance = listOf(null to "重要度未设置", true to "重要", false to "不重要")
                                val urgency = listOf(null to "紧急度未设置", true to "紧急", false to "不紧急")
                                AgendaChoice(importance.first { it.first == important }.second, importance, enabled = !pending) { important = it }
                                AgendaChoice(urgency.first { it.first == urgent }.second, urgency, enabled = !pending) { urgent = it }
                            }
                        } else Text("类型和优先级需要更新 Bot 服务。", style = MaterialTheme.typography.bodySmall)
                        if (canChooseUndated) {
                            AgendaChoice(if (undated) "日期待定" else "指定日期", listOf(false to "指定日期", true to "日期待定"),
                                enabled = !pending) { undated = it }
                        }
                        if (!undated) {
                            val dateLabel = date?.toString() ?: "$year-$month-$day"
                            val timeLabel = time?.toString() ?: "$hour:$minute"
                            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                                OutlinedButton(
                                    enabled = !pending,
                                    onClick = { focus.clearFocus(); choosingDate = true },
                                    modifier = Modifier.weight(1f).heightIn(min = 48.dp),
                                ) { Text((if (event?.deadline == true) "截止 " else "日期 ") + dateLabel) }
                                OutlinedButton(
                                    enabled = !pending,
                                    onClick = { focus.clearFocus(); choosingTime = true },
                                    modifier = Modifier.weight(1f).heightIn(min = 48.dp),
                                ) { Text("时间 $timeLabel") }
                            }
                            if (endDate == null) {
                                TextButton(enabled = !pending && date != null && time != null, onClick = {
                                    val suggested = (date ?: initialDate).atTime(time ?: initialTime).plusHours(1)
                                    endDay = suggested.toLocalDate().toString()
                                    endTime = suggested.toLocalTime().truncatedTo(ChronoUnit.MINUTES).toString()
                                }) { Text("添加结束时间") }
                            } else {
                                Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                                    OutlinedButton(
                                        enabled = !pending,
                                        onClick = { focus.clearFocus(); choosingEndDate = true },
                                        modifier = Modifier.weight(1f).heightIn(min = 48.dp),
                                    ) { Text("结束 $endDate") }
                                    OutlinedButton(
                                        enabled = !pending,
                                        onClick = { focus.clearFocus(); choosingEndTime = true },
                                        modifier = Modifier.weight(1f).heightIn(min = 48.dp),
                                    ) { Text("时刻 $endTime") }
                                }
                                TextButton(enabled = !pending, onClick = { endDay = null }) { Text("清除结束时间") }
                            }
                            OutlinedTextField(
                                reminder, { reminder = it.filter(Char::isDigit).take(5); error = null },
                                label = { Text("固定提前提醒（分钟，可选）") },
                                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number), singleLine = true,
                                enabled = !pending && !clearReminders, supportingText = { Text("留空会停用固定提醒。") },
                                modifier = Modifier.fillMaxWidth(),
                            )
                        }
                        if (event?.reminders?.configured == true) {
                            if (clearReminders) Text("保存后将取消这项日程的固定提醒及所有提醒规则。")
                            else {
                                event.reminders.labels(event.deadline).forEach { Text(it) }
                                if (event.reminders.rules.isNotEmpty()) Text("提醒规则会保留，并随日期调整。")
                                if (event.reminders.snoozedUntil != null) Text("更改开始时间或提前分钟数会重新计算固定提醒。")
                            }
                            if (supportsPatch) TextButton(enabled = !pending, onClick = { clearReminders = !clearReminders }) {
                                Text(if (clearReminders) "保留原提醒设置" else "取消全部提醒")
                            }
                        }
                        if (eventId != null) {
                            HorizontalDivider(color = MaterialTheme.colorScheme.outlineVariant)
                            TextButton(
                                onClick = { error = null; confirmCancel = true },
                                enabled = !pending,
                                modifier = Modifier.heightIn(min = 48.dp),
                            ) { Text("取消这项日程", color = MaterialTheme.colorScheme.error) }
                        }
                    }
                    error?.let { err ->
                        Surface(color = MaterialTheme.colorScheme.errorContainer, modifier = Modifier.fillMaxWidth()) {
                            Text(
                                err,
                                color = MaterialTheme.colorScheme.onErrorContainer,
                                style = MaterialTheme.typography.bodySmall,
                                modifier = Modifier.padding(horizontal = 20.dp, vertical = 10.dp),
                            )
                        }
                    }
                }
            }
        }
    }
    if (choosingDate) {
        CompanionDateDialog(date?.takeIf { it.year in 1900..2100 } ?: initialDate, now.toLocalDate(), "确定",
            dismiss = { choosingDate = false }) { millis ->
            val picked = Instant.ofEpochMilli(millis).atOffset(ZoneOffset.UTC).toLocalDate()
            year = picked.year.toString()
            month = picked.monthValue.toString()
            day = picked.dayOfMonth.toString()
            choosingDate = false
        }
    }
    if (choosingTime) {
        val initial = time ?: initialTime
        CompanionTimeDialog(initial.hour, initial.minute, "选择北京时间", dismiss = { choosingTime = false }) { h, m ->
            hour = h.toString().padStart(2, '0')
            minute = m.toString().padStart(2, '0')
            choosingTime = false
        }
    }
    if (choosingEndDate && endDate != null) {
        CompanionDateDialog(endDate, date ?: now.toLocalDate(), "确定", dismiss = { choosingEndDate = false }) { millis ->
            endDay = Instant.ofEpochMilli(millis).atOffset(ZoneOffset.UTC).toLocalDate().toString()
            choosingEndDate = false
        }
    }
    if (choosingEndTime && endDate != null) {
        val initial = LocalTime.parse(endTime)
        CompanionTimeDialog(initial.hour, initial.minute, "选择结束时间", dismiss = { choosingEndTime = false }) { h, m ->
            endTime = LocalTime.of(h, m).toString()
            choosingEndTime = false
        }
    }
}

internal fun agendaEditedTime(original: OffsetDateTime?, day: LocalDate, time: LocalTime): OffsetDateTime {
    // The form resolves minutes. An unchanged date and clock should keep their exact timestamp.
    if (original != null && original.toLocalDate() == day && original.toLocalTime().truncatedTo(ChronoUnit.MINUTES) == time) {
        return original
    }
    return day.atTime(time).atOffset(ZoneOffset.ofHours(8))
}

private fun calendarDate(year: String, month: String, day: String): LocalDate? {
    val y = year.toIntOrNull()?.takeIf { it in 1900..2100 } ?: return null
    return try {
        LocalDate.of(y, month.toIntOrNull() ?: return null, day.toIntOrNull() ?: return null)
    } catch (_: DateTimeException) {
        null
    }
}

private fun calendarTime(hour: String, minute: String): LocalTime? {
    val h = hour.toIntOrNull()?.takeIf { it in 0..23 } ?: return null
    val m = minute.toIntOrNull()?.takeIf { it in 0..59 } ?: return null
    return LocalTime.of(h, m)
}

@Composable
private fun CalendarNumberField(value: String, onChange: (String) -> Unit, label: String,
                                length: Int, enabled: Boolean, modifier: Modifier) {
    OutlinedTextField(value, { onChange(it.filter(Char::isDigit).take(length)) }, label = { Text(label) },
        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
        singleLine = true, enabled = enabled, modifier = modifier)
}
