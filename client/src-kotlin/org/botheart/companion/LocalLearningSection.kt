package org.botheart.companion

import androidx.activity.ComponentActivity
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.MaterialTheme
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
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.util.UUID

@Composable
internal fun LocalLearningRow(activity: ComponentActivity, store: FocusStore, openSettings: () -> Unit) {
    var editing by rememberSaveable { mutableStateOf(false) }
    var theme by rememberSaveable { mutableStateOf("") }
    var duration by rememberSaveable { mutableStateOf("25") }
    var submitting by remember { mutableStateOf(false) }
    var error by rememberSaveable { mutableStateOf<String?>(null) }
    var missingPermissions by rememberSaveable { mutableStateOf(false) }
    val scope = rememberCoroutineScope()

    MonitorRow("自主学习", "未允许应用累计超过 ${store.studyMinutes()} 分钟时提醒。") {
        RowActionButton(label = "开始学习", onClick = { error = null; missingPermissions = false; editing = true }, primary = true)
    }
    if (editing) {
        val minutes = duration.toIntOrNull()?.takeIf { it in 1..1440 }
        AlertDialog(
            onDismissRequest = { if (!submitting) editing = false },
            title = { Text("开始学习") },
            text = {
                Column(
                    Modifier.fillMaxWidth().verticalScroll(rememberScrollState()),
                    verticalArrangement = Arrangement.spacedBy(10.dp),
                ) {
                    OutlinedTextField(theme, { theme = it.take(80) }, label = { Text("主题（可选）") },
                        singleLine = true, enabled = !submitting, modifier = Modifier.fillMaxWidth())
                    OutlinedTextField(duration, { duration = it.filter(Char::isDigit).take(4) }, label = { Text("时长（分钟）") },
                        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                        isError = minutes == null, supportingText = { Text("1–1440 分钟") },
                        singleLine = true, enabled = !submitting, modifier = Modifier.fillMaxWidth())
                    error?.let {
                        Text(it, color = MaterialTheme.colorScheme.error, style = MaterialTheme.typography.bodySmall)
                    }
                    if (missingPermissions) {
                        TextButton(enabled = !submitting, onClick = {
                            editing = false
                            openSettings()
                        }) { Text("前往检测设置") }
                    }
                }
            },
            confirmButton = {
                TextButton(enabled = minutes != null && !submitting, onClick = {
                    if (minutes == null) return@TextButton
                    submitting = true
                    error = null
                    missingPermissions = false
                    scope.launch {
                        try {
                            if (!FocusService.ready(activity, false)) {
                                missingPermissions = true
                                error = "请先开启使用情况访问和通知权限。"
                            } else {
                                val exemptions = withContext(Dispatchers.IO) { store.studyExemptions() }
                                val endsAt = System.currentTimeMillis() + minutes * 60_000L
                                if (StudyMonitor.start(activity, "local-${UUID.randomUUID()}",
                                        theme.trim().ifEmpty { "学习" }, endsAt, exemptions)) editing = false
                                else error = "未能开始学习检测，请检查是否已有检测进行中。"
                            }
                        } catch (cancelled: CancellationException) {
                            throw cancelled
                        } catch (_: RuntimeException) {
                            error = "暂时无法开始学习检测，请稍后重试。"
                        } finally {
                            submitting = false
                        }
                    }
                }) { Text("开始") }
            },
            dismissButton = {
                TextButton(enabled = !submitting, onClick = { editing = false }) { Text("取消") }
            },
        )
    }
}
