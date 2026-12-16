package org.botheart.companion

import android.Manifest
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.provider.CalendarContract.Events
import android.provider.CalendarContract.Instances
import android.provider.Settings
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.unit.dp
import java.time.Instant
import java.time.ZoneId
import java.time.ZoneOffset
import java.util.concurrent.TimeUnit
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONArray
import org.json.JSONObject

private const val MAX_BUSY_INTERVALS = 200
private const val CALENDAR_BUSY_ROUTE = "calendar-busy"

internal data class CalendarBusyOccurrence(val startMillis: Long, val endMillis: Long) {
    // Android stores all-day instances as UTC dates regardless of the device time zone.
    fun inLocalDates(zone: ZoneId): CalendarBusyOccurrence {
        fun localMidnight(millis: Long) = Instant.ofEpochMilli(millis).atOffset(ZoneOffset.UTC).toLocalDate()
            .atStartOfDay(zone).toInstant().toEpochMilli()
        return CalendarBusyOccurrence(localMidnight(startMillis), localMidnight(endMillis))
    }
}

internal data class CalendarBusyInterval(val start: Long, val end: Long)

internal fun calendarBusyIntervals(
    occurrences: List<CalendarBusyOccurrence>,
    windowStartMillis: Long,
    windowEndMillis: Long,
): List<CalendarBusyInterval> = buildList {
    fun addSeconds(startMillis: Long, endMillis: Long) {
        // Round inward so integer seconds stay inside the event and the export window.
        val start = Math.floorDiv(startMillis, 1_000L) + if (Math.floorMod(startMillis, 1_000L) == 0L) 0 else 1
        val end = Math.floorDiv(endMillis, 1_000L)
        if (start < end) add(CalendarBusyInterval(start, end))
    }

    var mergedStart = windowStartMillis
    var mergedEnd = windowStartMillis
    for (occurrence in occurrences.sortedBy { it.startMillis }) {
        val start = maxOf(occurrence.startMillis, windowStartMillis)
        val end = minOf(occurrence.endMillis, windowEndMillis)
        if (start >= end) continue
        if (start > mergedEnd) {
            addSeconds(mergedStart, mergedEnd)
            if (size == MAX_BUSY_INTERVALS) return@buildList
            mergedStart = start
        }
        mergedEnd = maxOf(mergedEnd, end)
    }
    addSeconds(mergedStart, mergedEnd)
}

private fun Context.calendarPermissionGranted(): Boolean =
    checkSelfPermission(Manifest.permission.READ_CALENDAR) == PackageManager.PERMISSION_GRANTED

private fun readCalendarBusyIntervals(context: Context): List<CalendarBusyInterval> {
    if (!context.calendarPermissionGranted()) throw SecurityException()
    val now = System.currentTimeMillis()
    val day = TimeUnit.DAYS.toMillis(1)
    val until = now + 7 * day
    val zone = ZoneId.systemDefault()
    val projection = arrayOf(Instances.BEGIN, Instances.END, Events.AVAILABILITY, Events.STATUS, Events.ALL_DAY)
    // Allow for the local-date conversion at both edges before clipping to the export window.
    val cursor = checkNotNull(Instances.query(context.contentResolver, projection, now - day, until + day))
    val occurrences = cursor.use {
        val beginColumn = it.getColumnIndexOrThrow(Instances.BEGIN)
        val endColumn = it.getColumnIndexOrThrow(Instances.END)
        val availabilityColumn = it.getColumnIndexOrThrow(Events.AVAILABILITY)
        val statusColumn = it.getColumnIndexOrThrow(Events.STATUS)
        val allDayColumn = it.getColumnIndexOrThrow(Events.ALL_DAY)
        buildList {
            while (it.moveToNext()) {
                if (it.isNull(availabilityColumn) || it.getInt(statusColumn) == Events.STATUS_CANCELED) continue
                val availability = it.getInt(availabilityColumn)
                if (availability == Events.AVAILABILITY_BUSY || availability == Events.AVAILABILITY_TENTATIVE) {
                    val occurrence = CalendarBusyOccurrence(it.getLong(beginColumn), it.getLong(endColumn))
                    add(if (it.getInt(allDayColumn) == 1) occurrence.inLocalDates(zone) else occurrence)
                }
            }
        }
    }
    return calendarBusyIntervals(occurrences, now, until)
}

private object CalendarBusyExport {
    data class Feedback(val confirmed: String? = null, val error: String? = null)

    // Keep manual uploads and clears serial across navigation and Activity recreation.
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main)
    private var owner: ChatConnection? = null
    private var feedback by mutableStateOf(Feedback())
    var working by mutableStateOf(false)
        private set

    fun feedbackFor(connection: ChatConnection?): Feedback = if (owner == connection) feedback else Feedback()

    fun update(context: Context, connection: ChatConnection, remove: Boolean) {
        if (working) return
        feedback = feedbackFor(connection).copy(error = null)
        owner = connection
        working = true
        val application = context.applicationContext
        scope.launch {
            try {
                val intervals = if (remove) emptyList() else try {
                    withContext(Dispatchers.IO) { readCalendarBusyIntervals(application) }
                } catch (failure: CancellationException) {
                    throw failure
                } catch (_: SecurityException) {
                    feedback = feedback.copy(error = "读取日历权限未获准。本次未上传。")
                    return@launch
                } catch (_: Exception) {
                    feedback = feedback.copy(error = "读取系统日历失败。本次未上传。")
                    return@launch
                }
                val confirmed = withContext(Dispatchers.IO) {
                    if (remove) {
                        connection.call("DELETE", CALENDAR_BUSY_ROUTE, null)
                        "已清除服务端保存的忙碌时段。"
                    } else {
                        val items = JSONArray()
                        for (interval in intervals) {
                            items.put(JSONObject().put("start", interval.start).put("end", interval.end))
                        }
                        val result = connection.call("POST", CALENDAR_BUSY_ROUTE, JSONObject().put("intervals", items))
                        val count = result.getInt("count")
                        check(count in 0..intervals.size)
                        if (intervals.size == MAX_BUSY_INTERVALS) {
                            "已上传 $count 个忙碌时段。快照覆盖至最后一个时段结束。"
                        } else {
                            "已上传 $count 个忙碌时段。"
                        }
                    }
                }
                feedback = Feedback(confirmed = confirmed)
            } catch (failure: CancellationException) {
                throw failure
            } catch (failure: Exception) {
                val action = if (remove) "清除" else "上传"
                val error = when ((failure as? ChatConnection.Failure)?.code) {
                    401, 403 -> "设备授权不可用，请重新配对。"
                    404, 405 -> "当前 Bot 服务不支持系统日历忙碌时段同步。"
                    422 -> "Bot 未接受忙碌时段，请检查设备时间后重试。"
                    else -> "${action}结果未确认，可重试。"
                }
                feedback = feedback.copy(error = error)
            } finally {
                working = false
            }
        }
    }
}

@Composable
internal fun CalendarBusySection(connection: ChatConnection) {
    val context = LocalContext.current
    var granted by remember(context) { mutableStateOf(context.calendarPermissionGranted()) }
    var denied by remember(context) { mutableStateOf(false) }
    var confirmingClear by remember(connection) { mutableStateOf(false) }
    val requestCalendar = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) { allowed ->
        granted = allowed
        denied = !allowed
    }
    val appSettings = rememberLauncherForActivityResult(ActivityResultContracts.StartActivityForResult()) {
        granted = context.calendarPermissionGranted()
    }
    val working = CalendarBusyExport.working
    val feedback = CalendarBusyExport.feedbackFor(connection)
    MonitorSection("系统日历忙碌时段") {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            Text("手动上传未来 7 天的忙碌时段，最多 200 段。BotHeart 日程服务仅接收区间起止时间。",
                style = MaterialTheme.typography.bodyMedium)
            if (working) Text("正在更新服务端忙碌时段…", style = MaterialTheme.typography.bodySmall)
            feedback.confirmed?.let { Text(it, style = MaterialTheme.typography.bodySmall) }
            feedback.error?.let { Text(it, style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.error) }
            if (denied && !granted) {
                Text("请在系统设置中允许读取日历。", style = MaterialTheme.typography.bodySmall)
            }
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                if (granted) {
                    FormActionButton(
                        label = "上传忙碌时段",
                        onClick = {
                            granted = context.calendarPermissionGranted()
                            if (granted) CalendarBusyExport.update(context, connection, remove = false)
                        },
                        primary = true,
                        enabled = !working,
                        modifier = Modifier.weight(1f),
                    )
                } else if (denied) {
                    FormActionButton(
                        label = "应用权限设置",
                        onClick = {
                            appSettings.launch(Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.fromParts("package", context.packageName, null)))
                        },
                        primary = true,
                        enabled = !working,
                        modifier = Modifier.weight(1f),
                    )
                } else {
                    FormActionButton(
                        label = "授权读取日历",
                        onClick = { requestCalendar.launch(Manifest.permission.READ_CALENDAR) },
                        primary = true,
                        enabled = !working,
                        modifier = Modifier.weight(1f),
                    )
                }
                FormActionButton(
                    label = "清除已上传",
                    onClick = { confirmingClear = true },
                    primary = false,
                    enabled = !working,
                    modifier = Modifier.weight(1f),
                )
            }
        }
    }
    if (confirmingClear) {
        AlertDialog(onDismissRequest = { confirmingClear = false }, title = {
            HideDialogOverlays()
            Text("清除已上传的忙碌时段？")
        },
            text = { Text("BotHeart 日程服务将移除这份系统日历忙闲快照。") },
            confirmButton = { TextButton(enabled = !working, onClick = {
                confirmingClear = false
                CalendarBusyExport.update(context, connection, remove = true)
            }) { Text("确认清除") } },
            dismissButton = { TextButton(onClick = { confirmingClear = false }) { Text("返回") } })
    }
}
