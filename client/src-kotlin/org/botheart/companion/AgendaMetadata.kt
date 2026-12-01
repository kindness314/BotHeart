package org.botheart.companion

import androidx.compose.foundation.layout.Box
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue

internal const val DEFAULT_AGENDA_CATEGORY = "个人日程"
internal val agendaCategories = listOf(
    DEFAULT_AGENDA_CATEGORY, "学习", "作业", "复习", "科研", "工作", "会议", "面试",
    "生活", "家务", "购物", "健康", "运动", "社交", "家庭", "出行", "活动", "财务", "其他",
)

internal enum class AgendaGrouping(val label: String, val buttonLabel: String = label) {
    Time("按时间分组"), Type("按类型分组"), Priority("按重要／紧急程度分组", "按优先级分组"),
}

internal val agendaGroupingChoices = AgendaGrouping.entries.map { it to it.label }

internal enum class AgendaPriority(val label: String) {
    ImportantUrgent("重要且紧急"),
    ImportantNotUrgent("重要不紧急"),
    UrgentNotImportant("紧急不重要"),
    Neither("不重要不紧急"),
    Unset("未设置完整优先级"),
}

internal data class AgendaEventMetadata(
    val category: String = DEFAULT_AGENDA_CATEGORY,
    val important: Boolean? = null,
    val urgent: Boolean? = null,
) {
    val priority: AgendaPriority get() = when {
        important == null || urgent == null -> AgendaPriority.Unset
        important && urgent -> AgendaPriority.ImportantUrgent
        important -> AgendaPriority.ImportantNotUrgent
        urgent -> AgendaPriority.UrgentNotImportant
        else -> AgendaPriority.Neither
    }
}

@Composable
internal fun <T> AgendaChoice(label: String, choices: List<Pair<T, String>>, enabled: Boolean = true, onSelect: (T) -> Unit) {
    var expanded by remember { mutableStateOf(false) }
    Box {
        TextButton(onClick = { expanded = true }, enabled = enabled) { Text("$label ▾") }
        DropdownMenu(expanded = expanded, onDismissRequest = { expanded = false }) {
            choices.forEach { (value, text) ->
                DropdownMenuItem(text = { Text(text) }, onClick = { expanded = false; onSelect(value) })
            }
        }
    }
}
