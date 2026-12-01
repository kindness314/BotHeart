package org.botheart.companion

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalFocusManager
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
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
import java.util.UUID

@Composable
internal fun CalendarEditDialog(
    connection: ChatConnection, eventId: String?, initialTitle: String, start: OffsetDateTime?,
    initialReminder: Int?, selected: LocalDate, end: OffsetDateTime?, initialMetadata: AgendaEventMetadata,
    supportsMetadata: Boolean, onDismiss: () -> Unit, onSaved: (LocalDate) -> Unit,
) {
    val id = rememberSaveable { eventId ?: UUID.randomUUID().toString().replace("-", "") }
    var title by rememberSaveable { mutableStateOf(initialTitle) }
    var category by rememberSaveable { mutableStateOf(initialMetadata.category) }
    var important by rememberSaveable { mutableStateOf(initialMetadata.important) }
    var urgent by rememberSaveable { mutableStateOf(initialMetadata.urgent) }
    val offset = ZoneOffset.ofHours(8)
    val now = OffsetDateTime.now(offset)
    val initialDate = start?.toLocalDate() ?: selected.coerceAtLeast(now.toLocalDate())
    val initialTime = start?.toLocalTime() ?: LocalTime.of(9, 0)
    var year by rememberSaveable { mutableStateOf(initialDate.year.toString()) }
    var month by rememberSaveable { mutableStateOf(initialDate.monthValue.toString()) }
    var day by rememberSaveable { mutableStateOf(initialDate.dayOfMonth.toString()) }
    var hour by rememberSaveable { mutableStateOf(initialTime.hour.toString().padStart(2, '0')) }
    var minute by rememberSaveable { mutableStateOf(initialTime.minute.toString().padStart(2, '0')) }
    var choosingDate by rememberSaveable { mutableStateOf(false) }
    var choosingTime by rememberSaveable { mutableStateOf(false) }
    var choosingEnd by rememberSaveable { mutableStateOf(false) }
    var endTime by rememberSaveable { mutableStateOf(end?.toLocalTime()?.toString()) }
    var reminder by rememberSaveable { mutableStateOf(initialReminder?.toString().orEmpty()) }
    var pending by remember { mutableStateOf(false) }
    var confirmCancel by rememberSaveable { mutableStateOf(false) }
    var error by rememberSaveable { mutableStateOf<String?>(null) }
    val scope = rememberCoroutineScope()
    val focus = LocalFocusManager.current
    val date = calendarDate(year, month, day)
    val time = calendarTime(hour, minute)

    fun submit(action: String) {
        if (pending) return
        val body = JSONObject().put("action", action).put("id", id)
        var savedDay = start?.toLocalDate() ?: selected
        if (action != "cancel") {
            if (date == null || time == null) {
                error = "请选择或填写有效的日期和时间。"
                return
            }
            val begins = date.atTime(time).atOffset(offset)
            val minutes = reminder.trim().toIntOrNull()?.takeIf { it in 0..10080 }
            if (title.isBlank() || !begins.isAfter(OffsetDateTime.now()) || (reminder.isNotBlank() && minutes == null)) {
                error = "请填写事项和未来时间。提醒须提前 0–10080 分钟，留空表示不提醒。"
                return
            }
            if (minutes != null && !begins.minusMinutes(minutes.toLong()).isAfter(OffsetDateTime.now())) {
                error = "提醒时间已过，请缩短提前量。"
                return
            }
            savedDay = begins.toLocalDate()
            body.put("title", title.trim()).put("starts_at", begins.toString()).put("minutes", minutes ?: JSONObject.NULL)
            if (supportsMetadata) body.put("metadata", JSONObject()
                .put("category", category.trim().ifBlank { DEFAULT_AGENDA_CATEGORY })
                .put("important", important ?: JSONObject.NULL)
                .put("urgent", urgent ?: JSONObject.NULL))
            body.put("ends_at", JSONObject.NULL)
            endTime?.let {
                val finish = date.atTime(LocalTime.parse(it)).atOffset(offset)
                if (!finish.isAfter(begins)) {
                    error = "同一天的结束时间须晚于开始时间。"
                    return
                }
                body.put("ends_at", finish.toString())
            }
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

    AlertDialog(
        onDismissRequest = { if (!pending) onDismiss() },
        title = { Text(if (confirmCancel) "取消这项日程？" else if (eventId == null) "新增个人日程" else "编辑个人日程") },
        text = {
            Column(Modifier.verticalScroll(rememberScrollState()), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                if (confirmCancel) Text("取消后，Bot 日程表和相关提醒会一并更新。")
                else {
                    OutlinedTextField(title, { title = it.take(200) }, label = { Text("事项") }, singleLine = true, enabled = !pending)
                    if (supportsMetadata) {
                        OutlinedTextField(category, { category = it.take(40) }, modifier = Modifier.fillMaxWidth(),
                            label = { Text("日程类型") }, singleLine = true, enabled = !pending)
                        AgendaChoice("选择预设类型", agendaCategories.map { it to it }, enabled = !pending) { category = it }
                        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                            val importance = listOf(null to "重要度未设置", true to "重要", false to "不重要")
                            val urgency = listOf(null to "紧急度未设置", true to "紧急", false to "不紧急")
                            AgendaChoice(importance.first { it.first == important }.second, importance, enabled = !pending) { important = it }
                            AgendaChoice(urgency.first { it.first == urgent }.second, urgency, enabled = !pending) { urgent = it }
                        }
                    } else Text("类型和优先级需要更新 Bot 服务。")
                    TextButton(enabled = !pending, onClick = {
                        focus.clearFocus()
                        choosingDate = true
                    }) { Text("选择日期") }
                    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                        CalendarNumberField(year, { year = it }, "年", 4, !pending, Modifier.weight(1.4f))
                        CalendarNumberField(month, { month = it }, "月", 2, !pending, Modifier.weight(1f))
                        CalendarNumberField(day, { day = it }, "日", 2, !pending, Modifier.weight(1f))
                    }
                    TextButton(enabled = !pending, onClick = {
                        focus.clearFocus()
                        choosingTime = true
                    }) { Text("选择北京时间") }
                    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                        CalendarNumberField(hour, { hour = it }, "小时", 2, !pending, Modifier.weight(1f))
                        CalendarNumberField(minute, { minute = it }, "分钟", 2, !pending, Modifier.weight(1f))
                    }
                    Row {
                        TextButton(enabled = !pending, onClick = {
                            focus.clearFocus()
                            choosingEnd = true
                        }) { Text(endTime?.let { "结束 $it" } ?: "选择结束时间（可选）") }
                        if (endTime != null) TextButton(enabled = !pending, onClick = { endTime = null }) { Text("清除") }
                    }
                    OutlinedTextField(reminder, { reminder = it.take(5) }, label = { Text("提前提醒（分钟，可选）") },
                        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number), singleLine = true, enabled = !pending)
                    if (eventId != null) TextButton(onClick = { error = null; confirmCancel = true }, enabled = !pending) { Text("取消日程") }
                }
                error?.let { Text(it) }
            }
        },
        confirmButton = {
            TextButton(enabled = !pending, onClick = { submit(if (confirmCancel) "cancel" else if (eventId == null) "add" else "update") }) {
                Text(if (pending) "正在同步…" else if (confirmCancel) "确认取消" else "保存")
            }
        },
        dismissButton = {
            TextButton(enabled = !pending, onClick = { if (confirmCancel) { confirmCancel = false; error = null } else onDismiss() }) {
                Text(if (confirmCancel) "返回编辑" else "关闭")
            }
        },
    )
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
    if (choosingEnd) {
        val initial = endTime?.let(LocalTime::parse) ?: (time ?: initialTime).plusHours(1)
        CompanionTimeDialog(initial.hour, initial.minute, "选择结束时间", dismiss = { choosingEnd = false }) { h, m ->
            endTime = LocalTime.of(h, m).toString()
            choosingEnd = false
        }
    }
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
