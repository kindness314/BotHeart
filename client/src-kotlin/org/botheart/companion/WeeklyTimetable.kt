package org.botheart.companion

import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.selection.selectable
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clipToBounds
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import java.time.LocalDate
import java.time.LocalTime

internal enum class TimetableScale { School, Hour }

internal data class TimetableBand(val label: String, val start: Int, val end: Int)
internal fun timetableMinute(value: String): Int = LocalTime.parse(value).let { it.hour * 60 + it.minute }

internal data class TimetableItem(val title: String, val place: String, val date: LocalDate,
                                  val start: Int, val end: Int?, val kind: String, val cancelled: Boolean,
                                  val open: () -> Unit)

// The campus schedule visible in the supplied timetable is used for legacy snapshots without periods.
private val legacyPeriods = listOf("08:00–08:45", "08:50–09:35", "10:05–10:50", "10:55–11:40",
    "13:30–14:15", "14:20–15:05", "15:35–16:20", "16:25–17:10", "18:10–18:55", "19:00–19:45", "20:05–20:50")
    .mapIndexed { i, range -> TimetableBand("${i + 1}", timetableMinute(range.substringBefore('–')), timetableMinute(range.substringAfter('–'))) }

internal val agendaDayParts = listOf(
    TimetableBand("凌晨", 0, 360), TimetableBand("上午", 360, 720),
    TimetableBand("下午", 720, 1080), TimetableBand("晚上", 1080, 1440),
)

internal fun timetableBands(scale: TimetableScale, school: List<TimetableBand>): List<TimetableBand> {
    if (scale == TimetableScale.Hour) {
        return (0 until 1440 step 60).map { TimetableBand("", it, it + 60) }
    }
    val periods = school.ifEmpty { legacyPeriods }.sortedBy { it.start }
    val result = mutableListOf<TimetableBand>()
    var previous = 0
    for (period in periods) {
        if (period.start < previous || period.end !in (period.start + 1)..1440) continue
        result += period
        previous = period.end
    }
    return result
}

internal fun visibleHourlyBands(rows: List<TimetableBand>, items: List<TimetableItem>): List<TimetableBand> {
    val start = minOf(480 * 60, items.minOfOrNull { it.start } ?: 480 * 60)
    val end = maxOf(1260 * 60, items.maxOfOrNull { it.endSecond } ?: 1260 * 60)
    return rows.filter { start < it.end * 60 && end > it.start * 60 }
}

private val TimetableItem.endSecond: Int get() = maxOf(start + 1, end ?: 0)

private fun TimetableItem.overlaps(from: Int, until: Int): Boolean =
    start < until * 60 && endSecond > from * 60

internal data class TimetableSpan(val start: Float, val end: Float)

internal fun timetableSpan(rows: List<TimetableBand>, event: TimetableItem): TimetableSpan? {
    val first = rows.indexOfFirst { event.overlaps(it.start, it.end) }
    if (first == -1) return null
    val last = rows.indexOfLast { event.overlaps(it.start, it.end) }
    fun position(index: Int, second: Int): Float {
        val band = rows[index]
        val duration = (band.end - band.start) * 60
        return index + (second - band.start * 60).coerceIn(0, duration).toFloat() / duration
    }
    return TimetableSpan(position(first, event.start), position(last, event.endSecond))
}

private data class Tile(val event: TimetableItem, val top: Float, val bottom: Float, val lane: Int)
private data class TileGroup(val tiles: List<Tile>, val laneCount: Int, val bottom: Float)

private fun timetableTileGroups(events: List<TimetableItem>, rows: List<TimetableBand>, minimumTile: Float): List<TileGroup> {
    val groups = mutableListOf<TileGroup>()
    val tiles = mutableListOf<Tile>()
    val laneEnds = mutableListOf<Float>()
    var groupEnd = 0f
    fun flush() {
        if (tiles.isEmpty()) return
        groups.add(TileGroup(tiles.toList(), laneEnds.size, groupEnd))
        tiles.clear()
        laneEnds.clear()
    }
    for (event in events) {
        val span = timetableSpan(rows, event) ?: continue
        val top = minOf(span.start, rows.size - minimumTile)
        val bottom = maxOf(span.end, top + minimumTile)
        if (top >= groupEnd) {
            flush()
            groupEnd = bottom
        } else {
            groupEnd = maxOf(groupEnd, bottom)
        }
        val lane = laneEnds.indexOfFirst { it <= top }.takeIf { it >= 0 } ?: laneEnds.size
        if (lane == laneEnds.size) laneEnds.add(bottom) else laneEnds[lane] = bottom
        tiles.add(Tile(event, top, bottom, lane))
    }
    flush()
    return groups
}
private fun timeLabel(minute: Int): String = if (minute == 1440) "24:00" else
    LocalTime.of(minute / 60, minute % 60).toString()

@Composable
private fun EdgeHours(range: String, expanded: Boolean, toggle: () -> Unit) {
    val action = if (expanded) "折叠" else "展开"
    TextButton(onClick = toggle, modifier = Modifier.semantics { contentDescription = "$action $range 空白时段" }) {
        Text("$range ${if (expanded) "▴" else "▾"}", style = MaterialTheme.typography.labelMedium)
    }
}

@Composable
internal fun WeeklyTimetable(week: LocalDate, selected: LocalDate, today: LocalDate, scale: TimetableScale,
                             school: List<TimetableBand>, items: List<TimetableItem>,
                             onSelect: (LocalDate) -> Unit) {
    val allRows = remember(scale, school) { timetableBands(scale, school) }
    val hourly = scale == TimetableScale.Hour
    val condensed = remember(hourly, allRows, items) { if (hourly) visibleHourlyBands(allRows, items) else allRows }
    var earlyExpanded by rememberSaveable(week.toString(), scale) { mutableStateOf(false) }
    var lateExpanded by rememberSaveable(week.toString(), scale) { mutableStateOf(false) }
    val first = condensed.firstOrNull()?.start ?: 0
    val last = condensed.lastOrNull()?.end ?: 1440
    val rows = remember(allRows, condensed, earlyExpanded, lateExpanded) {
        if (earlyExpanded || lateExpanded) allRows.filter {
            (earlyExpanded || it.start >= first) && (lateExpanded || it.end <= last)
        } else condensed
    }
    if (hourly && (first > 0 || last < 1440)) {
        Row(Modifier.fillMaxWidth().padding(horizontal = 4.dp), horizontalArrangement = Arrangement.SpaceEvenly) {
            if (first > 0) EdgeHours("00:00–${timeLabel(first)}", earlyExpanded) { earlyExpanded = !earlyExpanded }
            if (last < 1440) EdgeHours("${timeLabel(last)}–24:00", lateExpanded) { lateExpanded = !lateExpanded }
        }
    }
    BoxWithConstraints(Modifier.fillMaxWidth()) {
        val gridWidth = maxWidth
        Column {
            TimetableGrid(week, selected, today, scale == TimetableScale.School, rows, items, gridWidth, onSelect)
        }
    }
}

@Composable
private fun TimetableGrid(
    week: LocalDate, selected: LocalDate, today: LocalDate, schoolScale: Boolean,
    rows: List<TimetableBand>, items: List<TimetableItem>, gridWidth: Dp,
    onSelect: (LocalDate) -> Unit,
) {
    val colors = MaterialTheme.colorScheme
    val eventsByDay = remember(items) { items.sortedBy { it.start }.groupBy { it.date } }
    val rowHeight = if (schoolScale) 60.dp else 52.dp
    val axisWidth = if (schoolScale) 39.dp else 48.dp
    val dayWidth = (gridWidth - axisWidth).coerceAtLeast(0.dp) / 7
    val minimumTile = (if (schoolScale) 24.dp else 30.dp) / rowHeight
    val line = colors.outlineVariant.copy(alpha = 0.55f)
    val clockLabel = MaterialTheme.typography.labelSmall.copy(fontFeatureSettings = "tnum")
    val days = (0L..6L).map(week::plusDays)
    val dayNames = listOf("一", "二", "三", "四", "五", "六", "日")
    Row(Modifier.fillMaxWidth()) {
        Box(Modifier.width(axisWidth).height(52.dp), contentAlignment = Alignment.Center) {
            Text("时间", style = MaterialTheme.typography.labelSmall)
        }
        days.forEachIndexed { i, date ->
            val headerColor = when {
                date == selected -> colors.primaryContainer
                !schoolScale && i >= 5 -> colors.surfaceContainerLow
                else -> colors.surface
            }
            Column(Modifier.weight(1f).height(52.dp).background(headerColor)
                .selectable(date == selected, role = Role.Button, onClick = { onSelect(date) })
                .semantics { contentDescription = "${date.monthValue}月${date.dayOfMonth}日，周${dayNames[i]}" },
                horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Arrangement.Center) {
                Text("周${dayNames[i]}", style = MaterialTheme.typography.labelSmall,
                    color = if (!schoolScale && date != selected) colors.onSurfaceVariant else colors.onSurface)
                Text("${date.monthValue}/${date.dayOfMonth}", style = MaterialTheme.typography.labelMedium,
                    fontWeight = if (!schoolScale && date == selected) FontWeight.SemiBold else null,
                    color = if (date == today) colors.primary else colors.onSurface)
            }
        }
    }
    Row(Modifier.fillMaxWidth()) {
        Column(Modifier.width(axisWidth)) {
            rows.forEachIndexed { index, row ->
                if (schoolScale) {
                    Column(Modifier.fillMaxWidth().height(rowHeight).border(0.5.dp, line),
                        horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Arrangement.Center) {
                        if (row.label.isNotEmpty()) Text(row.label, style = MaterialTheme.typography.labelMedium)
                        Text(timeLabel(row.start), style = MaterialTheme.typography.labelSmall, maxLines = 1)
                        Text(timeLabel(row.end), style = MaterialTheme.typography.labelSmall, maxLines = 1,
                            color = colors.onSurfaceVariant)
                    }
                } else {
                    val finalRow = index == rows.lastIndex
                    Box(Modifier.fillMaxWidth().height(rowHeight).padding(horizontal = 5.dp, vertical = 4.dp)) {
                        Column(Modifier.align(Alignment.TopEnd), horizontalAlignment = Alignment.End) {
                            if (row.label.isNotEmpty()) Text(row.label, style = MaterialTheme.typography.labelMedium,
                                fontWeight = FontWeight.SemiBold, color = colors.onSurface)
                            Text(timeLabel(row.start), style = clockLabel, maxLines = 1, color = colors.onSurfaceVariant)
                        }
                        if (finalRow) Text(timeLabel(row.end), Modifier.align(Alignment.BottomEnd),
                            style = clockLabel, maxLines = 1, color = colors.onSurfaceVariant)
                    }
                }
            }
        }
        days.forEach { date ->
            val events = eventsByDay[date].orEmpty()
            val groups = remember(events, rows, minimumTile) { timetableTileGroups(events, rows, minimumTile) }
            val dayColor = when {
                date == today -> colors.primaryContainer.copy(alpha = 0.18f)
                !schoolScale && date.dayOfWeek.value >= 6 -> colors.surfaceContainerLow
                else -> colors.surface
            }
            Box(Modifier.weight(1f).height(rowHeight * rows.size).clipToBounds()) {
                if (schoolScale) {
                    Column(Modifier.fillMaxWidth().background(dayColor)) {
                        rows.forEach { _ -> Box(Modifier.fillMaxWidth().height(rowHeight).border(0.5.dp, line)) }
                    }
                } else {
                    Box(Modifier.matchParentSize().background(dayColor).drawBehind {
                        val stroke = 1.dp.toPx()
                        val bandHeight = size.height / rows.size
                        drawLine(line, Offset(stroke / 2, 0f), Offset(stroke / 2, size.height), stroke)
                        for (index in 0..rows.size) {
                            val y = (index * bandHeight).coerceIn(stroke / 2, size.height - stroke / 2)
                            drawLine(line, Offset(0f, y), Offset(size.width, y), stroke)
                        }
                    })
                }
                for (group in groups) {
                    val width = dayWidth / group.laneCount
                    if (group.laneCount > 1 && width < 21.dp) {
                        val top = group.tiles.first().top
                        val label = "${group.tiles.size} 项"
                        Surface(
                            Modifier.offset(y = rowHeight * top).fillMaxWidth().height(rowHeight * (group.bottom - top))
                                .padding(1.dp).clickable(role = Role.Button, onClick = { onSelect(date) })
                                .semantics { contentDescription = "${group.tiles.size} 项重叠日程，查看当天日程" },
                            shape = MaterialTheme.shapes.small, color = colors.secondaryContainer,
                        ) {
                            Box(contentAlignment = Alignment.TopCenter) {
                                Text(label, Modifier.padding(top = 3.dp), style = MaterialTheme.typography.labelSmall,
                                    color = colors.onSecondaryContainer)
                            }
                        }
                        continue
                    }
                    group.tiles.forEach { (event, top, bottom, lane) ->
                        val (background, foreground) = when {
                            event.cancelled -> colors.surfaceVariant to colors.onSurfaceVariant
                            event.kind == "考试" -> colors.errorContainer to colors.onErrorContainer
                            event.kind == "个人日程" -> colors.tertiaryContainer to colors.onTertiaryContainer
                            event.kind == "实验" -> colors.secondaryContainer to colors.onSecondaryContainer
                            else -> colors.primaryContainer to colors.onPrimaryContainer
                        }
                        val height = rowHeight * (bottom - top)
                        val singleLine = height < 36.dp
                        val showStart = !schoolScale && height >= 48.dp && width >= 38.dp
                        Surface(Modifier.offset(x = width * lane, y = rowHeight * top).width(width).height(height)
                            .padding(horizontal = if (schoolScale) 1.dp else 2.dp, vertical = 1.dp)
                            .clickable(role = Role.Button, onClick = event.open)
                            .semantics { contentDescription = "${event.title}，${timeLabel(event.start / 60)}${event.end?.let { "至${timeLabel(it / 60)}" }.orEmpty()}，${event.place}${if (event.cancelled) "，已跳过" else ""}" },
                            shape = MaterialTheme.shapes.small, color = background, contentColor = foreground) {
                            Row(Modifier.fillMaxSize().clipToBounds()) {
                                if (!schoolScale) {
                                    Box(Modifier.fillMaxHeight().width(2.dp).background(foreground.copy(alpha = 0.42f)))
                                }
                                Column(Modifier.fillMaxHeight().padding(horizontal = if (schoolScale) 3.dp else 2.dp,
                                    vertical = if (singleLine) 1.dp else 4.dp),
                                    verticalArrangement = if (singleLine && !schoolScale) Arrangement.Center else Arrangement.Top) {
                                    if (showStart) Text(timeLabel(event.start / 60), style = clockLabel,
                                        maxLines = 1, color = foreground.copy(alpha = 0.82f))
                                    Text(event.title, style = MaterialTheme.typography.labelSmall,
                                        fontWeight = if (schoolScale) null else FontWeight.Medium,
                                        maxLines = if (singleLine) 1 else if (height < 60.dp) 2 else 3, overflow = TextOverflow.Ellipsis)
                                    if (height >= (if (showStart) 88.dp else 72.dp) && event.place.isNotBlank()) Text(event.place,
                                        style = MaterialTheme.typography.labelSmall, maxLines = 2, overflow = TextOverflow.Ellipsis)
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}
