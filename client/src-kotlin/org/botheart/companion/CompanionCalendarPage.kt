package org.botheart.companion

import android.content.Context
import androidx.activity.compose.BackHandler
import androidx.compose.ui.platform.LocalContext
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.gestures.detectHorizontalDragGestures
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.wrapContentWidth
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.selection.selectable
import androidx.compose.foundation.selection.selectableGroup
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.PlainTooltip
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TooltipBox
import androidx.compose.material3.TooltipDefaults
import androidx.compose.material3.rememberTooltipState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clipToBounds
import androidx.compose.ui.draw.drawWithCache
import androidx.compose.ui.draw.rotate
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.drawText
import androidx.compose.ui.text.rememberTextMeasurer
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.compose.ui.zIndex
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import org.json.JSONArray
import org.json.JSONObject
import java.time.Instant
import java.time.LocalDate
import java.time.OffsetDateTime
import java.time.YearMonth
import java.time.ZoneId
import java.time.format.DateTimeFormatter

private val calendarZone = ZoneId.of("Asia/Shanghai")
private val calendarTime = DateTimeFormatter.ofPattern("HH:mm")
private val calendarDateTime = DateTimeFormatter.ofPattern("M月d日 HH:mm")
private val calendarFullDateTime = DateTimeFormatter.ofPattern("uuuu-MM-dd HH:mm")
private val weekdays = listOf("一", "二", "三", "四", "五", "六", "日")

internal data class CalendarReminderRule(val fromDays: Int, val toDays: Int, val clock: String) {
    fun label(): String = when {
        fromDays == 0 -> "当天 $clock 提醒"
        fromDays == toDays -> "提前 $fromDays 天 $clock 提醒"
        toDays == 0 -> "提前 $fromDays 天至当天，每天 $clock 提醒"
        else -> "提前 $fromDays–$toDays 天每天 $clock 提醒"
    }
}

internal data class CalendarReminders(val minutes: Int?, val snoozedUntil: OffsetDateTime?, val rules: List<CalendarReminderRule>) {
    val configured: Boolean get() = minutes != null || snoozedUntil != null || rules.isNotEmpty()

    fun labels(deadline: Boolean): List<String> = buildList {
        when {
            snoozedUntil != null -> add("固定提醒已延后至 ${snoozedUntil.format(calendarDateTime)}")
            minutes == 0 -> add(if (deadline) "截止时提醒" else "开始时提醒")
            minutes != null -> add("提前 $minutes 分钟提醒")
        }
        rules.forEach { add(it.label()) }
    }
}

internal data class CalendarEvent(
    val id: String?,
    val title: String,
    val day: LocalDate?,
    val start: OffsetDateTime?,
    val end: OffsetDateTime?,
    val location: String,
    val metadata: AgendaEventMetadata,
    val personal: Boolean,
    val online: Boolean,
    val cancelled: Boolean,
    val completedAt: OffsetDateTime?,
    val deadline: Boolean,
    val reminders: CalendarReminders,
) {
    val active: Boolean get() = !cancelled && completedAt == null
    val editable: Boolean get() = personal && id != null && active
    val timeLabel: String get() = start?.let { begins ->
        val from = begins.format(calendarTime)
        end?.let { "$from–${if (it.toLocalDate() == begins.toLocalDate()) it.format(calendarTime) else it.format(calendarDateTime)}" } ?: from
    } ?: "时间待定"
    val placeLabel: String get() = if (online) "线上" else location
}

private data class BotCalendar(val events: List<CalendarEvent>, val status: String?, val updated: Instant?,
                               val periods: List<TimetableBand>, val supportsMetadata: Boolean, val supportsPatch: Boolean)

private fun JSONObject.valueOrNull(key: String): String? = if (isNull(key)) null else getString(key)

private fun JSONArray.calendarEvents(personal: Boolean): List<CalendarEvent> = List(length()) { index ->
    val row = getJSONObject(index)
    fun stamp(key: String) = row.valueOrNull(key)?.let { OffsetDateTime.parse(it).atZoneSameInstant(calendarZone).toOffsetDateTime() }
    val start = stamp("starts_at")
    val schoolStart = stamp("school_starts_at")
    val end = stamp("ends_at")?.let { original ->
        if (start != null && schoolStart != null) start.plusSeconds(original.toEpochSecond() - schoolStart.toEpochSecond()) else original
    }?.takeIf { start != null && it.isAfter(start) }
    val metadata = if (personal) row.optJSONObject("metadata") else null
    val category = if (personal) {
        metadata?.optString("category")?.ifBlank { DEFAULT_AGENDA_CATEGORY } ?: DEFAULT_AGENDA_CATEGORY
    } else when (row.optString("kind")) {
        "lecture" -> "课程"
        "lab" -> "实验"
        "exam" -> "考试"
        else -> "教务日程"
    }
    val rules = row.optJSONArray("reminder_rules")?.let { items ->
        List(items.length()) { i ->
            val rule = items.getJSONObject(i)
            CalendarReminderRule(rule.getInt("from_days_before"), rule.getInt("to_days_before"), rule.getString("clock"))
        }
    }.orEmpty()
    CalendarEvent(
        id = row.valueOrNull("id"),
        title = row.getString("title"),
        day = start?.toLocalDate() ?: row.valueOrNull("date")?.let(LocalDate::parse),
        start = start,
        end = end,
        location = row.optString("location").orEmpty(),
        metadata = AgendaEventMetadata(category, metadata?.opt("important") as? Boolean, metadata?.opt("urgent") as? Boolean),
        personal = personal,
        online = row.optString("attendance") == "online",
        cancelled = row.optBoolean("cancelled"),
        completedAt = stamp("completed_at"),
        deadline = row.optBoolean("deadline"),
        reminders = CalendarReminders(if (row.isNull("minutes")) null else row.getInt("minutes"), stamp("remind_at"), rules),
    )
}

private fun parseCalendar(response: JSONObject): BotCalendar {
    val campus = response.optJSONObject("campus")
    val events = response.getJSONArray("personal").calendarEvents(personal = true) +
        (campus?.getJSONArray("events")?.calendarEvents(personal = false) ?: emptyList())
    return BotCalendar(events.sortedWith(compareBy({ it.start == null }, { it.start }, { it.title })),
        campus?.getString("status"), campus?.optDouble("updated_at")?.takeIf { it > 0 }?.let { Instant.ofEpochMilli((it * 1000).toLong()) },
        campus?.optJSONArray("periods")?.let { periods ->
            List(periods.length()) { i ->
                val period = periods.getJSONObject(i)
                TimetableBand(period.getInt("number").toString(), timetableMinute(period.getString("start")),
                    timetableMinute(period.getString("end")))
            }
        }.orEmpty(), response.optBoolean("supports_event_metadata"), response.optBoolean("supports_agenda_patch"))
}

private fun readCalendarPayload(connection: ChatConnection): Pair<String, BotCalendar> {
    val response = connection.call("GET", "agenda", null)
    return response.toString() to parseCalendar(response)
}

private fun loadCachedCalendar(context: Context, scope: String): Pair<BotCalendar, Long>? {
    val prefs = context.getSharedPreferences("calendar_cache", Context.MODE_PRIVATE)
    val raw = prefs.getString("json_$scope", null) ?: return null
    val cachedAt = prefs.getLong("ts_$scope", 0L)
    return try {
        parseCalendar(JSONObject(raw)) to cachedAt
    } catch (_: Exception) {
        null
    }
}

private fun saveCachedCalendar(context: Context, scope: String, rawJson: String, nowMs: Long) {
    context.getSharedPreferences("calendar_cache", Context.MODE_PRIVATE)
        .edit()
        .putString("json_$scope", rawJson)
        .putLong("ts_$scope", nowMs)
        .apply()
}

private fun clearCachedCalendar(context: Context, scope: String) {
    context.getSharedPreferences("calendar_cache", Context.MODE_PRIVATE)
        .edit()
        .remove("json_$scope")
        .remove("ts_$scope")
        .apply()
}

@Composable
internal fun CompanionCalendarPage(connection: ChatConnection?) {
    val context = LocalContext.current
    val today = LocalDate.now(calendarZone)
    var selectedDate by rememberSaveable { mutableStateOf(today.toString()) }
    var monthView by rememberSaveable { mutableStateOf(false) }
    var timetableView by rememberSaveable { mutableStateOf(false) }
    var hourly by rememberSaveable { mutableStateOf(false) }
    var grouping by rememberSaveable { mutableStateOf(AgendaGrouping.Time) }
    var dayView by rememberSaveable { mutableStateOf(false) }
    BackHandler(dayView || monthView) {
        if (dayView) dayView = false else monthView = false
    }
    val selected = LocalDate.parse(selectedDate)
    val month = YearMonth.from(selected)
    var revision by remember { mutableIntStateOf(0) }
    val initialCached = remember(connection) {
        connection?.let { loadCachedCalendar(context, it.scope()) }
    }
    var snapshot by remember(connection) { mutableStateOf<BotCalendar?>(initialCached?.first) }
    var cachedAt by remember(connection) { mutableStateOf(initialCached?.second ?: 0L) }
    var loading by remember(connection) { mutableStateOf(connection != null) }
    var failure by remember(connection) { mutableStateOf<String?>(null) }
    var detail by remember(connection) { mutableStateOf<CalendarEvent?>(null) }
    var editing by remember(connection) { mutableStateOf(false) }
    var editingEvent by remember(connection) { mutableStateOf<CalendarEvent?>(null) }

    LaunchedEffect(connection, revision) {
        if (connection == null) return@LaunchedEffect
        loading = true
        failure = null
        try {
            val (raw, parsed) = withContext(Dispatchers.IO) { readCalendarPayload(connection) }
            val nowMs = System.currentTimeMillis()
            snapshot = parsed
            cachedAt = nowMs
            withContext(Dispatchers.IO) { saveCachedCalendar(context, connection.scope(), raw, nowMs) }
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (exception: Exception) {
            val revoked = (exception as? ChatConnection.Failure)?.code in setOf(401, 403)
            if (revoked) {
                snapshot = null
                cachedAt = 0L
                detail = null
                withContext(Dispatchers.IO) { clearCachedCalendar(context, connection.scope()) }
            }
            failure = when {
                revoked -> "设备授权不可用，请重新配对。"
                snapshot != null && cachedAt > 0L -> {
                    val mins = ((System.currentTimeMillis() - cachedAt) / 60_000L).coerceAtLeast(0L)
                    if (mins <= 1L) "离线缓存（刚刚更新），暂无法刷新最新日程。"
                    else "离线缓存（约 $mins 分钟前更新），暂无法刷新最新日程。"
                }
                else -> "无法刷新 Bot 日程。"
            }
        } finally {
            loading = false
        }
    }

    fun CalendarEvent.occursOn(date: LocalDate): Boolean = day == date ||
        (day?.isBefore(date) == true && end?.isAfter(date.atStartOfDay(calendarZone).toOffsetDateTime()) == true)
    fun activeCount(date: LocalDate): Int? = snapshot?.events?.count { it.active && it.occursOn(date) }
    val byDay = remember(snapshot) { snapshot?.events.orEmpty().groupBy { it.day } }
    val days = remember(snapshot, selected) { snapshot?.events.orEmpty().filter { it.occursOn(selected) } }
    val inlineAgenda = !monthView && !timetableView
    val showAgenda = dayView || inlineAgenda
    val undated = byDay[null].orEmpty()
    fun moveMonth(offset: Long) { selectedDate = selected.plusMonths(offset).toString() }
    val nextDay = remember(selected, byDay) {
        byDay.entries.asSequence()
            .filter { (date, events) -> date != null && date.isAfter(selected) && events.any { it.active } }
            .mapNotNull { it.key }.minOrNull()
    }
    val weekStart = selected.minusDays((selected.dayOfWeek.value - 1).toLong())
    val weekEnd = weekStart.plusDays(6)

    fun openDay(date: LocalDate) {
        selectedDate = date.toString()
        dayView = true
    }
    val dateLabel = "${selected.monthValue}月${selected.dayOfMonth}日 · 周${weekdays[selected.dayOfWeek.value - 1]}"
    val showGrid = !monthView && !dayView && !inlineAgenda
    val weekCounts = remember(snapshot, weekStart, inlineAgenda) {
        if (inlineAgenda && snapshot != null) (0L..6L).map { activeCount(weekStart.plusDays(it)) ?: 0 } else null
    }
    val weekItems = remember(snapshot, weekStart, showGrid) {
        if (!showGrid) return@remember emptyList<TimetableItem>()
        snapshot?.events.orEmpty().flatMap { event ->
            if (event.completedAt != null) return@flatMap emptyList()
            val start = event.start ?: return@flatMap emptyList()
            (0L..6L).mapNotNull { offset ->
                val date = weekStart.plusDays(offset)
                val end = event.end
                if (date < start.toLocalDate() || (date != start.toLocalDate() &&
                        end?.isAfter(date.atStartOfDay(calendarZone).toOffsetDateTime()) != true)) {
                    return@mapNotNull null
                }
                val from = if (date == start.toLocalDate()) start.toLocalTime().toSecondOfDay() else 0
                val to = end?.let { if (date < it.toLocalDate()) 86400 else it.toLocalTime().toSecondOfDay() }
                val timetableKind = if (event.personal) DEFAULT_AGENDA_CATEGORY else event.metadata.category
                TimetableItem(event.title, event.placeLabel, date, from, to, timetableKind,
                    event.cancelled) { detail = event }
            }
        }
    }
    var timetableScrollReset by rememberSaveable { mutableIntStateOf(0) }
    var agendaScrollReset by rememberSaveable { mutableIntStateOf(0) }
    val timetableScroll = key(timetableScrollReset) { rememberScrollState() }
    val agendaScroll = key(agendaScrollReset) { rememberScrollState() }
    val monthScroll = rememberScrollState()
    val dayScroll = rememberScrollState()
    Column(Modifier.fillMaxSize()) {
        val agendaSelected = dayView || !timetableView
        androidx.compose.material3.TabRow(
            selectedTabIndex = if (agendaSelected) 1 else 0,
            modifier = Modifier.zIndex(1f),
        ) {
            androidx.compose.material3.Tab(selected = !agendaSelected, onClick = {
                if (agendaSelected || monthView) timetableScrollReset++
                dayView = false
                monthView = false
                timetableView = true
            }, text = { Text("课表") })
            androidx.compose.material3.Tab(selected = agendaSelected, onClick = {
                if (!agendaSelected || monthView || dayView) agendaScrollReset++
                dayView = false
                monthView = false
                timetableView = false
            }, text = { Text("日程") })
        }
        val pageKey = when {
            dayView -> "day"
            monthView -> "month"
            inlineAgenda -> "agenda"
            else -> "timetable"
        }
        val scroll = when (pageKey) {
            "day" -> dayScroll
            "month" -> monthScroll
            "agenda" -> agendaScroll
            else -> timetableScroll
        }
        // Recreate the scroll container so a new view cannot retain the old drawing layer.
        key(pageKey) {
            MonitorPage(Modifier.weight(1f).clipToBounds(), scrollState = scroll) {
                if (showGrid) {
                    Column {
                        Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
                            CalendarIconAction(CompanionSymbol.Arrow, "上周", rotation = 180f) {
                                selectedDate = selected.minusWeeks(1).toString()
                            }
                            Text("${weekStart.monthValue}/${weekStart.dayOfMonth} – ${weekEnd.monthValue}/${weekEnd.dayOfMonth}",
                                Modifier.weight(1f), style = MaterialTheme.typography.titleSmall, textAlign = TextAlign.Center)
                            CalendarIconAction(CompanionSymbol.Arrow, "下周") {
                                selectedDate = selected.plusWeeks(1).toString()
                            }
                        }
                        Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
                            val actionPadding = PaddingValues(horizontal = 4.dp, vertical = 8.dp)
                            CalendarIconAction(CompanionSymbol.Today, "回到今天", Modifier.weight(1f), day = today.dayOfMonth) {
                                selectedDate = today.toString()
                            }
                            CalendarIconAction(CompanionSymbol.Calendar, "打开月历", Modifier.weight(1f)) {
                                monthView = true
                            }
                            var scaleMenuOpen by remember { mutableStateOf(false) }
                            Box(Modifier.weight(1.6f)) {
                                TextButton(onClick = { scaleMenuOpen = true }, Modifier.fillMaxWidth(), contentPadding = actionPadding) {
                                    Text(if (hourly) "每小时 ▾" else "燕大节次 ▾", textAlign = TextAlign.Center)
                                }
                                DropdownMenu(expanded = scaleMenuOpen, onDismissRequest = { scaleMenuOpen = false }) {
                                    DropdownMenuItem(text = { Text("燕大节次") }, onClick = { hourly = false; scaleMenuOpen = false })
                                    DropdownMenuItem(text = { Text("每小时") }, onClick = { hourly = true; scaleMenuOpen = false })
                                }
                            }
                            CalendarIconAction(CompanionSymbol.Add, "新增日程", Modifier.weight(1f), enabled = snapshot != null) {
                                editingEvent = null
                                editing = true
                            }
                            CalendarIconAction(CompanionSymbol.Refresh, if (failure == null) "刷新日程" else "重试加载日程",
                                Modifier.weight(1f), enabled = connection != null && !loading) { revision++ }
                        }
                        if (connection == null) MonitorRow("尚未连接", "配对 BotHeart 后可查看你的日程。")
                        if (loading) MonitorLoading("正在读取 Bot 日程…")
                        failure?.let { MonitorRow(it, if (snapshot != null) "显示本次打开时最后读取的记录。" else null) }
                        snapshot?.let { CalendarSyncStatus(it) }
                        WeeklyTimetable(weekStart, selected, today, if (hourly) TimetableScale.Hour else TimetableScale.School,
                            snapshot?.periods.orEmpty(), weekItems, ::openDay)
                    }
                } else if (dayView) {
                    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                        TextButton(onClick = { dayView = false }) { Text(if (monthView) "返回月历" else "返回课表") }
                        CalendarIconAction(CompanionSymbol.Arrow, "前一天", rotation = 180f) { selectedDate = selected.minusDays(1).toString() }
                        CalendarIconAction(CompanionSymbol.Arrow, "后一天") { selectedDate = selected.plusDays(1).toString() }
                    }
                } else {
                    val range = if (monthView) "${month.year}年${month.monthValue}月"
                        else "${weekStart.monthValue}月${weekStart.dayOfMonth}日 – ${weekEnd.monthValue}月${weekEnd.dayOfMonth}日"
                    MonitorSection(range, titleAction = {
                        Row {
                            CalendarIconAction(CompanionSymbol.Today, "回到今天", day = today.dayOfMonth) { selectedDate = today.toString() }
                            if (monthView) {
                                TextButton(onClick = { monthView = false }) { Text(if (timetableView) "返回课表" else "返回日程") }
                            } else {
                                CalendarIconAction(CompanionSymbol.Calendar, "打开月历") { monthView = true }
                            }
                        }
                    }) {
                        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween,
                            verticalAlignment = Alignment.CenterVertically) {
                            CalendarIconAction(CompanionSymbol.Arrow, if (monthView) "上月" else "上周", rotation = 180f) {
                                if (monthView) moveMonth(-1) else selectedDate = selected.minusWeeks(1).toString()
                            }
                            if (monthView) Text("北京时间", style = MaterialTheme.typography.labelMedium)
                            else AgendaChoice(grouping.buttonLabel, agendaGroupingChoices) { grouping = it }
                            CalendarIconAction(CompanionSymbol.Arrow, if (monthView) "下月" else "下周") {
                                if (monthView) moveMonth(1) else selectedDate = selected.plusWeeks(1).toString()
                            }
                        }
                        if (monthView) CalendarMonth(month, selected, today, ::activeCount, ::openDay, ::moveMonth)
                        else CalendarWeekDays(weekStart, selected, weekCounts) { selectedDate = it.toString() }
                    }
                }
                if (!showGrid) MonitorSection(if (showAgenda) dateLabel else "日程（北京时间）", titleAction = {
                    Row {
                        if (dayView) AgendaChoice("分组", agendaGroupingChoices) { grouping = it }
                        if (connection != null && snapshot != null) CalendarIconAction(CompanionSymbol.Add, "新增日程") {
                            editingEvent = null
                            editing = true
                        }
                        if (connection != null) CalendarIconAction(CompanionSymbol.Refresh,
                            if (failure == null) "刷新日程" else "重试加载日程", enabled = !loading) { revision++ }
                    }
                }) {
                    if (connection == null && snapshot == null) MonitorRow("尚未连接", "配对 BotHeart 后可查看你的日程。")
                    if (loading) MonitorLoading("正在读取 Bot 日程…")
                    failure?.let { MonitorRow(it, if (snapshot != null) "显示本次打开时最后读取的记录。" else null) }
                    snapshot?.let { CalendarSyncStatus(it) }
                    if (snapshot != null) {
                        if (showAgenda && days.isEmpty()) MonitorRow("暂无日程") {
                            if (nextDay != null) TextButton(onClick = { selectedDate = nextDay.toString() }) { Text("下个有安排的日期") }
                        }
                    }
                    if (showAgenda) AgendaEventGroups(days, selected, grouping) { detail = it }
                }
                if (undated.isNotEmpty()) {
                    MonitorSection("日期待定") {
                        if (showAgenda) AgendaEventGroups(undated, null, grouping) { detail = it }
                        else undated.forEach { event -> CalendarEventRow(event) { detail = event } }
                    }
                }
                if (inlineAgenda && !dayView && connection != null) CalendarBusySection(connection)
            }
        }
    }
    detail?.let { event ->
        AlertDialog(onDismissRequest = { detail = null }, title = { Text(event.title) }, text = {
            val date = event.day?.toString() ?: "日期待定"
            val reminder = when {
                event.cancelled -> listOf("已跳过")
                event.completedAt != null -> listOf("已完成 · ${event.completedAt.format(calendarFullDateTime)}")
                else -> event.reminders.labels(event.deadline).ifEmpty { listOf("无提醒") }
            }
            val metadata = event.metadata
            val labels = listOfNotNull(metadata.category, "$date · ${event.timeLabel}", event.placeLabel.ifBlank { null },
                metadata.important?.let { if (it) "重要" else "不重要" },
                metadata.urgent?.let { if (it) "紧急" else "不紧急" }) + reminder
            Text(labels.joinToString("\n"), Modifier.verticalScroll(rememberScrollState()))
        }, confirmButton = { TextButton(onClick = { detail = null }) { Text("关闭") } },
            dismissButton = {
                if (event.editable && connection != null) {
                    TextButton(onClick = { detail = null; editingEvent = event; editing = true }) { Text("编辑") }
                }
            })
    }
    if (editing && connection != null) {
        CalendarEditDialog(connection, editingEvent, selected,
            supportsMetadata = snapshot?.supportsMetadata == true, supportsPatch = snapshot?.supportsPatch == true,
            onDismiss = { editing = false }, onSaved = { date ->
                editing = false
                selectedDate = date.toString()
                revision++
            })
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun CalendarIconAction(
    symbol: CompanionSymbol,
    label: String,
    modifier: Modifier = Modifier,
    enabled: Boolean = true,
    rotation: Float = 0f,
    day: Int? = null,
    onClick: () -> Unit,
) {
    val colors = MaterialTheme.colorScheme
    TooltipBox(
        positionProvider = TooltipDefaults.rememberPlainTooltipPositionProvider(),
        tooltip = { PlainTooltip { Text(label) } },
        state = rememberTooltipState(),
        modifier = modifier.wrapContentWidth(Alignment.CenterHorizontally),
    ) {
        IconButton(onClick = onClick, enabled = enabled, modifier = Modifier.semantics { contentDescription = label }) {
            val tint = if (enabled) colors.primary else colors.onSurface.copy(alpha = 0.38f)
            val icon = Modifier.rotate(rotation)
            if (day == null) {
                CompanionIcon(symbol, tint, icon)
            } else {
                val measurer = rememberTextMeasurer()
                CompanionIcon(symbol, tint, icon.drawWithCache {
                    val numeral = measurer.measure(day.toString(), style = TextStyle(fontSize = 9.dp.toSp()))
                    val position = Offset((size.width - numeral.size.width) / 2f,
                        (size.height - numeral.size.height) / 2f + 3.5.dp.toPx())
                    onDrawWithContent {
                        drawContent()
                        drawText(numeral, color = tint, topLeft = position)
                    }
                })
            }
        }
    }
}

@Composable
private fun CalendarWeekDays(week: LocalDate, selected: LocalDate, counts: List<Int>?, onSelect: (LocalDate) -> Unit) {
    val colors = MaterialTheme.colorScheme
    Row(Modifier.fillMaxWidth().selectableGroup()) {
        weekdays.forEachIndexed { index, weekday ->
            val date = week.plusDays(index.toLong())
            val active = date == selected
            val count = counts?.get(index)
            val description = "${date.monthValue}月${date.dayOfMonth}日，周$weekday"
            Column(
                Modifier.weight(1f).heightIn(min = 64.dp)
                    .background(if (active) colors.primaryContainer else colors.surface)
                    .selectable(active, role = Role.Tab, onClick = { onSelect(date) })
                    .semantics { contentDescription = if (count == null) description else "$description，${count}项日程" }
                    .padding(vertical = 6.dp),
                horizontalAlignment = Alignment.CenterHorizontally,
                verticalArrangement = Arrangement.Center,
            ) {
                Text("周$weekday", style = MaterialTheme.typography.labelSmall)
                Text("${date.monthValue}/${date.dayOfMonth}", style = MaterialTheme.typography.labelMedium)
                if (count != null) Text("$count 项", style = MaterialTheme.typography.labelSmall,
                    color = if (active) colors.onPrimaryContainer else colors.onSurfaceVariant)
            }
        }
    }
}

@Composable
private fun CalendarSyncStatus(data: BotCalendar) {
    val message = when (data.status) {
        null, "current" -> return
        "unsynced" -> "教务日程尚未同步"
        "failed" -> "教务日程同步失败"
        else -> "教务日程待更新"
    }
    val last = data.updated?.atZone(calendarZone)?.format(calendarDateTime)
    Text(
        text = if (last == null) message else "$message · 上次同步 $last",
        modifier = Modifier.padding(horizontal = 12.dp, vertical = 6.dp),
        style = MaterialTheme.typography.bodySmall,
        color = MaterialTheme.colorScheme.onSurfaceVariant,
    )
}

@Composable
private fun AgendaEventGroups(events: List<CalendarEvent>, date: LocalDate?, grouping: AgendaGrouping, onOpen: (CalendarEvent) -> Unit) {
    val groups = remember(events, date, grouping) {
        when (grouping) {
            AgendaGrouping.Time -> {
                val byTime = events.groupBy { event ->
                    event.start?.let {
                        val minute = if (event.day == date) it.toLocalTime().toSecondOfDay() / 60 else 0
                        agendaDayParts.first { band -> minute in band.start until band.end }.label
                    } ?: "时间待定"
                }
                (agendaDayParts.map { it.label } + "时间待定").mapNotNull { label -> byTime[label]?.let { label to it } }
            }
            AgendaGrouping.Type -> events.groupBy { it.metadata.category }.toList()
            AgendaGrouping.Priority -> {
                val byPriority = events.groupBy { it.metadata.priority }
                AgendaPriority.entries.mapNotNull { priority -> byPriority[priority]?.let { priority.label to it } }
            }
        }
    }
    for ((label, entries) in groups) {
        if (date != null || grouping != AgendaGrouping.Time) MonitorGroupLabel(label)
        entries.forEach { event ->
            CalendarEventRow(event, date, showTime = grouping != AgendaGrouping.Time || event.start != null,
                showCategory = grouping != AgendaGrouping.Type) { onOpen(event) }
        }
    }
}

@Composable
private fun CalendarEventRow(event: CalendarEvent, date: LocalDate? = event.day, showTime: Boolean = true,
                             showCategory: Boolean = true, onOpen: () -> Unit) {
    val colors = MaterialTheme.colorScheme
    val continuing = event.start != null && date != null && event.start.toLocalDate().isBefore(date)
    val state = when {
        event.cancelled -> "已跳过"
        event.completedAt != null -> "已完成"
        else -> ""
    }
    val secondary = listOf(if (showCategory) event.metadata.category else "", event.placeLabel, state)
        .filter(String::isNotBlank).joinToString(" · ")
    Row(Modifier.fillMaxWidth().heightIn(min = 64.dp)
        .clickable(role = Role.Button, onClickLabel = "查看日程详情", onClick = onOpen)
        .padding(horizontal = 16.dp, vertical = 12.dp), horizontalArrangement = Arrangement.spacedBy(12.dp)) {
        if (showTime) {
            Column(Modifier.width(66.dp)) {
                val start = if (continuing) "跨天持续" else event.start?.format(calendarTime) ?: "时间待定"
                val end = event.end?.let {
                    when {
                        it.toLocalDate() == date -> "至 ${it.format(calendarTime)}"
                        date != null && it.toLocalDate().isAfter(date) -> "延续至\n${it.format(calendarDateTime)}"
                        else -> null
                    }
                }
                Text(start, style = MaterialTheme.typography.labelLarge, color = if (event.active) colors.primary else colors.onSurfaceVariant)
                if (end != null) Text(end, style = MaterialTheme.typography.labelSmall, color = colors.onSurfaceVariant)
            }
        }
        Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(3.dp)) {
            Text(event.title, style = MaterialTheme.typography.bodyLarge,
                color = if (event.active) colors.onSurface else colors.onSurfaceVariant)
            if (secondary.isNotBlank()) Text(secondary, style = MaterialTheme.typography.bodySmall, color = colors.onSurfaceVariant)
        }
    }
}

@Composable
private fun CalendarMonth(
    month: YearMonth, selected: LocalDate, today: LocalDate, activeCount: (LocalDate) -> Int?,
    onSelect: (LocalDate) -> Unit, moveMonth: (Long) -> Unit,
) {
    val first = month.atDay(1)
    val offset = first.dayOfWeek.value - 1
    val colors = MaterialTheme.colorScheme
    androidx.compose.foundation.layout.Column(Modifier.fillMaxWidth().padding(bottom = 8.dp).selectableGroup()
        .pointerInput(month) {
            var distance = 0f
            detectHorizontalDragGestures(onDragStart = { distance = 0f }, onDragEnd = {
                if (distance > 48.dp.toPx()) moveMonth(-1)
                if (distance < -48.dp.toPx()) moveMonth(1)
            }) { _, delta -> distance += delta }
        }) {
        Row(Modifier.fillMaxWidth()) {
            weekdays.forEach { day ->
                Box(Modifier.weight(1f).height(28.dp), contentAlignment = Alignment.Center) {
                    Text(day, style = MaterialTheme.typography.labelSmall, color = colors.onSurfaceVariant)
                }
            }
        }
        repeat((offset + month.lengthOfMonth() + 6) / 7) { week ->
            Row(Modifier.fillMaxWidth()) {
                repeat(7) { weekday ->
                    val number = week * 7 + weekday - offset + 1
                    if (number !in 1..month.lengthOfMonth()) {
                        Box(Modifier.weight(1f).height(48.dp))
                    } else {
                        val date = month.atDay(number)
                        val chosen = date == selected
                        val count = activeCount(date)
                        Box(Modifier.weight(1f).height(48.dp).selectable(chosen, role = Role.Button, onClick = { onSelect(date) })
                            .semantics { contentDescription = "${date.monthValue}月${date.dayOfMonth}日" +
                                if (count == null) "" else "，${count}项日程" },
                            contentAlignment = Alignment.Center) {
                            Box(Modifier.size(34.dp).background(if (chosen) colors.primary else if (date == today) colors.primaryContainer
                                else colors.surface, CircleShape), contentAlignment = Alignment.Center) {
                                Text(number.toString(), color = if (chosen) colors.onPrimary else colors.onSurface)
                            }
                            if (count != null && count > 0) Box(Modifier.align(Alignment.BottomCenter).padding(bottom = 3.dp)
                                .size(4.dp).background(colors.primary, CircleShape))
                        }
                    }
                }
            }
        }
    }
}
