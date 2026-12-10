package org.botheart.companion

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.CornerRadius
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.PathEffect
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import org.json.JSONObject
import kotlin.math.ceil
import kotlin.math.roundToInt

private data class UsageBar(val label: String, val minutes: Int?, val quality: String = "")

@Composable
internal fun UsageReportCharts(report: JSONObject, showDays: Boolean) {
    val daily = remember(report) {
        report.optJSONArray("days")?.let { days ->
            List(days.length()) { index ->
                val day = days.getJSONObject(index)
                val minutes = day.optInt("minutes")
                val complete = day.optBoolean("complete", report.optBoolean("complete"))
                val observed = day.optBoolean("observed", complete || minutes > 0)
                val quality = when {
                    day.optBoolean("today") -> "今天（部分）"
                    !observed -> "记录缺失"
                    !complete -> "记录不全"
                    else -> ""
                }
                UsageBar(day.getString("date").drop(5).replace('-', '/'), minutes.takeIf { observed }, quality)
            }
        }.orEmpty()
    }
    val hourly = remember(report) {
        report.optJSONArray("hours")?.let { hours ->
            // A zero bucket only proves zero use when the period has complete coverage.
            val complete = report.optBoolean("complete")
            List(hours.length()) { hour ->
                val minutes = hours.optInt(hour)
                UsageBar("%02d:00–%02d:00".format(hour, (hour + 1) % 24), minutes.takeIf { complete || it > 0 })
            }
        }.orEmpty()
    }
    if (showDays && daily.isNotEmpty()) MonitorSection("每日用量") {
        UsageBarChart(daily, "日期", tickLabels = listOf(daily.first().label, daily[daily.size / 2].label, daily.last().label).distinct(),
            coverageNote = if (daily.any { it.minutes == null }) "虚线表示缺少记录" else null)
    }
    if (hourly.isNotEmpty()) MonitorSection("使用时段") {
        UsageBarChart(hourly, "时段", tickLabels = listOf("00:00", "06:00", "12:00", "18:00", "24:00"),
            coverageNote = if (hourly.any { it.minutes == null }) "虚线时段暂无可用记录" else null)
    }
    val categories = report.optJSONArray("categories")
    if (categories != null && categories.length() > 0) MonitorSection("类别占比") {
        val totalMillis = (0 until categories.length()).sumOf { index ->
            val row = categories.getJSONObject(index)
            row.optLong("millis", row.getInt("minutes") * 60_000L)
        }
        for (index in 0 until categories.length()) {
            val row = categories.getJSONObject(index)
            val minutes = row.getInt("minutes")
            val millis = row.optLong("millis", minutes * 60_000L)
            val share = if (totalMillis > 0) (millis.toFloat() / totalMillis).coerceIn(0f, 1f) else 0f
            val percent = if (share in 0f..0.00999f && share > 0f) "<1%" else "${(share * 100).roundToInt()}%"
            val time = if (minutes == 0) "不足 1 分钟" else usageDuration(minutes)
            UsageCategoryBar(row.getString("label"), time, percent, share)
        }
    }
}

@Composable
private fun UsageBarChart(bars: List<UsageBar>, unit: String, tickLabels: List<String>, coverageNote: String?) {
    val initial = remember(bars) { bars.indices.maxBy { bars[it].minutes ?: -1 } }
    var selected by remember(bars) { mutableIntStateOf(initial) }
    val current = bars[selected]
    val ceiling = maxOf(2f, ceil((bars[initial].minutes ?: 0) / 2f) * 2f)
    val colors = MaterialTheme.colorScheme
    val normal = colors.primary.copy(alpha = .68f)
    val accent = colors.primary
    val partial = colors.tertiary
    val grid = colors.outlineVariant
    val missing = colors.outline
    val selection = colors.primaryContainer
    val exact = current.minutes?.let(::usageDuration) ?: "暂无记录"
    val detail = if (current.quality.isEmpty()) exact else "$exact · ${current.quality}"
    Column(Modifier.padding(horizontal = 16.dp, vertical = 10.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
        Text(current.label, style = MaterialTheme.typography.labelLarge, color = colors.onSurfaceVariant)
        Text(detail, style = MaterialTheme.typography.titleLarge, fontWeight = FontWeight.SemiBold)
        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            Column(Modifier.height(126.dp), verticalArrangement = Arrangement.SpaceBetween) {
                for (value in listOf(ceiling.toInt(), (ceiling / 2).toInt(), 0)) {
                    Text(usageAxis(value), style = MaterialTheme.typography.labelSmall, color = colors.onSurfaceVariant)
                }
            }
            Column(Modifier.weight(1f)) {
                Canvas(Modifier.fillMaxWidth().height(126.dp)
                    .semantics { contentDescription = "${unit}柱图，已选 ${current.label}，$detail，可用下方按钮切换" }
                    .pointerInput(bars) {
                        detectTapGestures { tap -> selected = (tap.x * bars.size / size.width).toInt().coerceIn(bars.indices) }
                    }) {
                    val slot = size.width / bars.size
                    val top = 8.dp.toPx()
                    val baseline = size.height - 8.dp.toPx()
                    val height = baseline - top
                    drawRect(selection, Offset(selected * slot, 0f), Size(slot, size.height))
                    for (row in 0..2) {
                        val y = top + height * row / 2
                        drawLine(grid, Offset(0f, y), Offset(size.width, y), 1.dp.toPx())
                    }
                    val width = (slot * .65f).coerceAtMost(22.dp.toPx())
                    for ((index, bar) in bars.withIndex()) {
                        val x = slot * (index + .5f)
                        val minutes = bar.minutes
                        if (minutes == null) {
                            drawLine(missing, Offset(x, baseline - 12.dp.toPx()), Offset(x, baseline),
                                strokeWidth = 1.dp.toPx(), pathEffect = PathEffect.dashPathEffect(floatArrayOf(2.dp.toPx(), 2.dp.toPx())))
                        } else {
                            val barHeight = (height * minutes / ceiling).coerceAtLeast(1.dp.toPx())
                            val color = when {
                                index == selected -> accent
                                bar.quality.isNotEmpty() -> partial
                                else -> normal
                            }
                            drawRoundRect(color, Offset(x - width / 2, baseline - barHeight), Size(width, barHeight),
                                CornerRadius(minOf(width / 3, 3.dp.toPx())))
                        }
                    }
                }
                Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                    for (label in tickLabels) Text(label, color = colors.onSurfaceVariant, style = MaterialTheme.typography.labelSmall)
                }
            }
        }
        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween, verticalAlignment = Alignment.CenterVertically) {
            TextButton(onClick = { selected-- }, enabled = selected > 0) { Text("上一$unit") }
            TextButton(onClick = { selected++ }, enabled = selected < bars.lastIndex) { Text("下一$unit") }
        }
        if (coverageNote != null) Text(coverageNote, color = colors.onSurfaceVariant, style = MaterialTheme.typography.bodySmall)
    }
}

@Composable
private fun UsageCategoryBar(label: String, duration: String, percent: String, share: Float) {
    val colors = MaterialTheme.colorScheme
    Column(Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 7.dp), verticalArrangement = Arrangement.spacedBy(5.dp)) {
        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(10.dp), verticalAlignment = Alignment.CenterVertically) {
            Text(label, Modifier.weight(1f), style = MaterialTheme.typography.bodyMedium)
            Text("$duration · $percent", color = colors.onSurfaceVariant, style = MaterialTheme.typography.bodySmall)
        }
        val shape = RoundedCornerShape(4.dp)
        Box(Modifier.fillMaxWidth().height(7.dp).background(colors.surfaceVariant, shape)) {
            if (share > 0f) Box(Modifier.fillMaxWidth(share).height(7.dp).background(colors.primary, shape))
        }
    }
}

private fun usageAxis(minutes: Int): String = when {
    minutes == 0 -> "0"
    minutes % 60 == 0 -> "${minutes / 60} 小时"
    minutes > 60 -> "${minutes / 60}时${minutes % 60}分"
    else -> "${minutes} 分"
}

private fun usageDuration(minutes: Int): String = if (minutes >= 60) "${minutes / 60} 小时 ${minutes % 60} 分" else "$minutes 分钟"
