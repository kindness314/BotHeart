package org.botheart.companion

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.selection.toggleable
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Checkbox
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.unit.dp
import java.text.Collator
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext

internal enum class MonitorAppMode(val title: String) {
    Manual("监测哪些应用"),
    AiExceptions("AI 例外应用"),
    OtherExceptions("其他例外应用"),
}

private data class AppPickerOptions(
    val labels: Map<String, String>,
    val saved: Set<String>,
    val otherExceptions: Set<String>,
    val defaults: Set<String> = emptySet(),
)

@Composable
internal fun MonitorAppPicker(
    mode: MonitorAppMode,
    manualSelection: List<String> = emptyList(),
    dismiss: () -> Unit,
    save: (Set<String>) -> Unit,
) {
    val context = LocalContext.current
    val store = remember(context) { FocusStore(context) }
    val manual = mode == MonitorAppMode.Manual
    val ai = mode == MonitorAppMode.AiExceptions
    var options by remember { mutableStateOf<AppPickerOptions?>(null) }
    var loading by remember { mutableStateOf(true) }
    var draft by rememberSaveable { mutableStateOf<ArrayList<String>?>(null) }
    var sortFirst by rememberSaveable { mutableStateOf<ArrayList<String>?>(null) }
    var query by rememberSaveable { mutableStateOf("") }
    LaunchedEffect(store, mode) {
        options = withContext(Dispatchers.IO) {
            try {
                val labels = store.installedApps()
                if (manual) {
                    labels.remove(context.packageName)
                    AppPickerOptions(labels, manualSelection.toSet(), emptySet())
                } else {
                    val defaults = if (ai) StudyExceptions.AI else StudyExceptions.OTHER
                    val saved = store.exceptions(ai, labels)
                    val other = store.exceptions(!ai, labels)
                    val reset = store.defaultExceptions(ai, labels)
                    defaults.forEach { (pkg, label) -> labels.putIfAbsent(pkg, label) }
                    AppPickerOptions(labels, saved, other, reset)
                }
            } catch (_: RuntimeException) {
                null
            }
        }
        loading = false
    }
    val data = options
    val selected = draft?.toSet() ?: data?.saved.orEmpty()
    val apps = remember(data, sortFirst) {
        val initial = sortFirst?.toSet() ?: data?.saved.orEmpty()
        val labels = data?.labels.orEmpty()
        val collator = Collator.getInstance()
        (labels.keys + initial).filter { it in initial || it !in data?.otherExceptions.orEmpty() }
            .sortedWith(compareByDescending<String> { it in initial }
                .thenBy(collator) { labels[it] ?: it }.thenBy { it })
    }
    val filteredApps = remember(apps, query, data) {
        val needle = query.trim().lowercase()
        if (needle.isEmpty()) apps
        else apps.filter { pkg ->
            pkg.lowercase().contains(needle) || (data?.labels?.get(pkg)?.lowercase()?.contains(needle) == true)
        }
    }
    AlertDialog(
        onDismissRequest = dismiss,
        title = { Text("${mode.title}（已选 ${selected.size}）") },
        text = {
            when {
                loading -> Text("正在读取应用…")
                data == null -> Text("无法读取应用列表。")
                apps.isEmpty() -> Text("没有找到可选择的应用。")
                else -> Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    OutlinedTextField(
                        value = query,
                        onValueChange = { query = it.take(60) },
                        label = { Text("搜索应用名称或包名") },
                        singleLine = true,
                        modifier = Modifier.fillMaxWidth(),
                    )
                    if (!manual) {
                        TextButton(onClick = {
                            draft = ArrayList(data.defaults)
                            sortFirst = draft
                        }) { Text("恢复默认") }
                    }
                    if (filteredApps.isEmpty()) {
                        Text(
                            "没有匹配「${query.trim()}」的应用。",
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant,
                            modifier = Modifier.padding(vertical = 8.dp),
                        )
                    } else {
                        LazyColumn(Modifier.fillMaxWidth().heightIn(max = 360.dp)) {
                            items(filteredApps, key = { it }) { pkg ->
                                Row(
                                    Modifier.fillMaxWidth().heightIn(min = 48.dp).toggleable(
                                        value = pkg in selected,
                                        role = Role.Checkbox,
                                        onValueChange = { checked ->
                                            val next = ArrayList(draft ?: data.saved)
                                            if (checked) {
                                                if (!next.contains(pkg)) next.add(pkg)
                                            } else next.remove(pkg)
                                            draft = next
                                        },
                                    ),
                                    verticalAlignment = Alignment.CenterVertically,
                                    horizontalArrangement = Arrangement.spacedBy(10.dp),
                                ) {
                                    Checkbox(checked = pkg in selected, onCheckedChange = null)
                                    Column {
                                        Text(data.labels[pkg] ?: pkg)
                                        Text(pkg, style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
                                    }
                                }
                            }
                        }
                    }
                }
            }
        },
        confirmButton = {
            TextButton(enabled = apps.isNotEmpty(), onClick = { save(selected) }) { Text("保存") }
        },
        dismissButton = { TextButton(onClick = dismiss) { Text("取消") } },
    )
}
