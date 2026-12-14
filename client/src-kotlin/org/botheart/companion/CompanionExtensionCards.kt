package org.botheart.companion

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.lazy.LazyRow
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.FilterChip
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.repeatOnLifecycle
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject

private data class ExtensionCardSummary(
    val id: String,
    val title: String,
    val subtitle: String,
)

private data class ExtensionChipItem(
    val value: String,
    val label: String,
)

private data class ExtensionChipGroup(
    val title: String,
    val action: String,
    val paramKey: String,
    val selected: String,
    val enabled: Boolean,
    val items: List<ExtensionChipItem>,
)

private data class ExtensionConfirmSpec(
    val title: String,
    val message: String,
    val okLabel: String,
)

private data class ExtensionActionButton(
    val id: String,
    val label: String,
    val style: String,
    val enabled: Boolean,
    val payload: JSONObject,
    val confirm: ExtensionConfirmSpec?,
)

private data class ExtensionCardDetail(
    val state: String,
    val reachable: Boolean = false,
    val activeRunning: Boolean = false,
    val summaryLines: List<String> = emptyList(),
    val bannerTone: String = "",
    val bannerLines: List<String> = emptyList(),
    val chipGroups: List<ExtensionChipGroup> = emptyList(),
    val actionRows: List<List<ExtensionActionButton>> = emptyList(),
    val error: String = "",
)

private fun fetchExtensionCardList(connection: ChatConnection): List<ExtensionCardSummary> {
    val data = connection.call("GET", "extensions/cards", null)
    val arr = data.optJSONArray("cards") ?: return emptyList()
    return buildList {
        for (i in 0 until arr.length()) {
            val item = arr.optJSONObject(i) ?: continue
            val id = item.optString("id").trim()
            val title = item.optString("title").trim()
            if (id.isNotEmpty() && title.isNotEmpty()) {
                add(ExtensionCardSummary(id = id, title = title, subtitle = item.optString("subtitle").trim()))
            }
        }
    }
}

private fun fetchExtensionCardDetail(connection: ChatConnection, extId: String): ExtensionCardDetail {
    val data = connection.call("GET", "extensions/$extId/card", null)
    val reachable = data.optBoolean("reachable", false)
    val summaryArr = data.optJSONArray("summary_lines")
    val summaryLines = buildList {
        if (summaryArr != null) {
            for (i in 0 until summaryArr.length()) {
                val line = summaryArr.optString(i).trim()
                if (line.isNotEmpty()) add(line)
            }
        }
    }
    val bannerObj = data.optJSONObject("banner")
    val bannerLines = buildList {
        val arr = bannerObj?.optJSONArray("lines")
        if (arr != null) {
            for (i in 0 until arr.length()) {
                val line = arr.optString(i).trim()
                if (line.isNotEmpty()) add(line)
            }
        }
    }
    val chipGroups = buildList {
        val arr = data.optJSONArray("chip_groups")
        if (arr != null) {
            for (i in 0 until arr.length()) {
                val g = arr.optJSONObject(i) ?: continue
                val itemsArr = g.optJSONArray("items")
                val items = buildList {
                    if (itemsArr != null) {
                        for (j in 0 until itemsArr.length()) {
                            val it = itemsArr.optJSONObject(j) ?: continue
                            val v = it.optString("value")
                            val lbl = it.optString("label").ifEmpty { v }
                            add(ExtensionChipItem(value = v, label = lbl))
                        }
                    }
                }
                if (items.isNotEmpty()) {
                    add(
                        ExtensionChipGroup(
                            title = g.optString("title"),
                            action = g.optString("action"),
                            paramKey = g.optString("param_key").ifEmpty { "value" },
                            selected = g.optString("selected"),
                            enabled = g.optBoolean("enabled", true),
                            items = items,
                        )
                    )
                }
            }
        }
    }
    val actionRows = buildList {
        val rowsArr = data.optJSONArray("action_rows")
        if (rowsArr != null) {
            for (i in 0 until rowsArr.length()) {
                val rowArr = rowsArr.optJSONArray(i) ?: continue
                val btns = buildList {
                    for (j in 0 until rowArr.length()) {
                        val b = rowArr.optJSONObject(j) ?: continue
                        val id = b.optString("id").trim()
                        val label = b.optString("label").trim()
                        if (id.isEmpty() || label.isEmpty()) continue
                        val cObj = b.optJSONObject("confirm")
                        val confirm = if (cObj != null) {
                            ExtensionConfirmSpec(
                                title = cObj.optString("title").ifEmpty { "确认操作" },
                                message = cObj.optString("message"),
                                okLabel = cObj.optString("ok_label").ifEmpty { "确认" },
                            )
                        } else {
                            null
                        }
                        val payload = b.optJSONObject("payload") ?: JSONObject()
                        add(
                            ExtensionActionButton(
                                id = id,
                                label = label,
                                style = b.optString("style").ifEmpty { "outlined" },
                                enabled = b.optBoolean("enabled", true),
                                payload = payload,
                                confirm = confirm,
                            )
                        )
                    }
                }
                if (btns.isNotEmpty()) add(btns)
            }
        }
    }
    return ExtensionCardDetail(
        state = if (reachable) "ready" else "offline",
        reachable = reachable,
        activeRunning = data.optBoolean("active_running", false),
        summaryLines = summaryLines,
        bannerTone = bannerObj?.optString("tone").orEmpty(),
        bannerLines = bannerLines,
        chipGroups = chipGroups,
        actionRows = actionRows,
        error = data.optString("error"),
    )
}

private fun sendExtensionAction(
    connection: ChatConnection,
    extId: String,
    actionId: String,
    payload: JSONObject,
): String {
    val data = connection.call("POST", "extensions/$extId/actions/$actionId", payload)
    return data.optString("message").ifEmpty {
        if (data.optBoolean("ok", false)) "操作已提交。" else "操作未能完成。"
    }
}

@Composable
internal fun CompanionExtensionCards(connection: ChatConnection) {
    var cards by remember(connection) { mutableStateOf<List<ExtensionCardSummary>>(emptyList()) }
    var activeCard by remember(connection) { mutableStateOf<ExtensionCardSummary?>(null) }

    LaunchedEffect(connection) {
        cards = try {
            withContext(Dispatchers.IO) { fetchExtensionCardList(connection) }
        } catch (error: CancellationException) {
            throw error
        } catch (_: Exception) {
            emptyList()
        }
    }

    val colors = MaterialTheme.colorScheme
    cards.forEach { card ->
        HorizontalDivider(color = colors.outlineVariant)
        MonitorRow(card.title, card.subtitle.ifEmpty { "打开扩展控制面板" }) {
            RowActionButton(label = "管理", onClick = { activeCard = card })
        }
    }

    val current = activeCard
    if (current != null) {
        ExtensionCardDialog(connection = connection, summary = current) {
            activeCard = null
        }
    }
}

@Composable
private fun ExtensionCardDialog(
    connection: ChatConnection,
    summary: ExtensionCardSummary,
    dismiss: () -> Unit,
) {
    var view by remember(summary.id) { mutableStateOf(ExtensionCardDetail("loading")) }
    var actionBusy by remember(summary.id) { mutableStateOf(false) }
    var refreshing by remember(summary.id) { mutableStateOf(false) }
    var reqSeq by remember(summary.id) { mutableIntStateOf(0) }
    var actionNotice by remember(summary.id) { mutableStateOf("") }
    var pendingConfirm by remember(summary.id) { mutableStateOf<ExtensionActionButton?>(null) }
    val scope = rememberCoroutineScope()
    val lifecycleOwner = LocalLifecycleOwner.current

    suspend fun refresh(silent: Boolean = false) {
        val seq = ++reqSeq
        if (!silent) refreshing = true
        try {
            val fresh = withContext(Dispatchers.IO) { fetchExtensionCardDetail(connection, summary.id) }
            if (seq == reqSeq) view = fresh
        } catch (error: CancellationException) {
            throw error
        } catch (error: ChatConnection.Failure) {
            if (seq == reqSeq) {
                // 401/403 即使在静默轮询中也立刻退回 denied 并中止轮询，避免撤权后残留可操作界面
                if (error.code == 401 || error.code == 403) {
                    view = ExtensionCardDetail("denied")
                } else if (!silent || view.state == "loading") {
                    view = ExtensionCardDetail(if (error.code == 503) "unconfigured" else "offline")
                }
            }
        } catch (_: java.io.IOException) {
            if (seq == reqSeq && (!silent || view.state == "loading")) view = ExtensionCardDetail("offline")
        } catch (_: org.json.JSONException) {
            if (seq == reqSeq && (!silent || view.state == "loading")) view = ExtensionCardDetail("offline")
        } finally {
            if (!silent && seq == reqSeq) refreshing = false
        }
    }

    suspend fun trigger(actionId: String, payload: JSONObject) {
        if (actionBusy) return
        actionBusy = true
        actionNotice = ""
        var deliveredNotice = ""
        try {
            deliveredNotice = withContext(Dispatchers.IO) {
                sendExtensionAction(connection, summary.id, actionId, payload)
            }
            actionNotice = deliveredNotice
            // 独立刷新：即便刷新网络抖动也保留已送达的动作结果提示
            refresh(silent = false)
        } catch (error: CancellationException) {
            throw error
        } catch (error: ChatConnection.Failure) {
            if (error.code == 401 || error.code == 403) {
                view = ExtensionCardDetail("denied")
                actionNotice = "此设备无权执行该操作。"
            } else {
                actionNotice = when (error.code) {
                    409 -> "当前有冲突任务在运行，请稍后重试。"
                    503 -> "扩展服务未就绪或连接离线。"
                    else -> "操作失败（HTTP ${error.code}）。"
                }
            }
        } catch (_: ChatConnection.NotSent) {
            actionNotice = "网络不可用，未能发送指令。"
        } catch (_: java.io.IOException) {
            actionNotice = if (deliveredNotice.isNotEmpty()) deliveredNotice else "请求超时，执行结果未知，请刷新确认。"
        } catch (_: org.json.JSONException) {
            actionNotice = if (deliveredNotice.isNotEmpty()) deliveredNotice else "服务端响应格式无效。"
        } finally {
            actionBusy = false
        }
    }

    LaunchedEffect(connection, summary.id) { refresh() }

    // 仅在弹窗打开、应用处于前台且存在运行中任务时每 5 秒静默刷新，后台自动暂停、回前台立即刷新
    LaunchedEffect(lifecycleOwner, view.reachable, view.activeRunning) {
        if (!view.reachable || !view.activeRunning) return@LaunchedEffect
        lifecycleOwner.lifecycle.repeatOnLifecycle(Lifecycle.State.STARTED) {
            while (isActive) {
                delay(5_000L)
                if (!actionBusy) refresh(silent = true)
            }
        }
    }

    val controlsEnabled = !actionBusy && view.reachable && view.state == "ready"

    AlertDialog(
        onDismissRequest = { if (!actionBusy) dismiss() },
        title = {
            Row(
                Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Text(summary.title, style = MaterialTheme.typography.titleMedium)
                if (refreshing || actionBusy) {
                    CircularProgressIndicator(Modifier.size(16.dp), strokeWidth = 2.dp)
                }
            }
        },
        text = {
            Column(
                Modifier.verticalScroll(rememberScrollState()),
                verticalArrangement = Arrangement.spacedBy(10.dp),
            ) {
                when (view.state) {
                    "loading" -> Text("正在读取状态…")
                    "denied" -> Text("此设备无权访问该扩展功能。")
                    "unconfigured" -> Text("该扩展尚未配置或服务未启用。")
                    "offline" -> Text(view.error.ifEmpty { "暂时无法连接扩展服务，请稍后重试。" })
                    else -> {
                        if (view.summaryLines.isNotEmpty()) {
                            Surface(
                                shape = RoundedCornerShape(12.dp),
                                color = MaterialTheme.colorScheme.surfaceContainer,
                                modifier = Modifier.fillMaxWidth(),
                            ) {
                                Column(
                                    Modifier.padding(12.dp),
                                    verticalArrangement = Arrangement.spacedBy(4.dp),
                                ) {
                                    view.summaryLines.forEachIndexed { idx, line ->
                                        Text(
                                            line,
                                            style = if (idx == 0) MaterialTheme.typography.bodyMedium else MaterialTheme.typography.bodySmall,
                                            fontWeight = if (idx == 0) FontWeight.Medium else FontWeight.Normal,
                                            color = if (idx == 0) MaterialTheme.colorScheme.onSurface else MaterialTheme.colorScheme.onSurfaceVariant,
                                        )
                                    }
                                }
                            }
                        }

                        if (view.bannerLines.isNotEmpty()) {
                            val bg = when (view.bannerTone) {
                                "success" -> MaterialTheme.colorScheme.tertiaryContainer
                                "failed" -> MaterialTheme.colorScheme.errorContainer
                                else -> MaterialTheme.colorScheme.secondaryContainer
                            }
                            val fg = when (view.bannerTone) {
                                "success" -> MaterialTheme.colorScheme.onTertiaryContainer
                                "failed" -> MaterialTheme.colorScheme.onErrorContainer
                                else -> MaterialTheme.colorScheme.onSecondaryContainer
                            }
                            Surface(
                                shape = RoundedCornerShape(12.dp),
                                color = bg,
                                modifier = Modifier.fillMaxWidth(),
                            ) {
                                Column(
                                    Modifier.padding(10.dp),
                                    verticalArrangement = Arrangement.spacedBy(4.dp),
                                ) {
                                    view.bannerLines.forEach { line ->
                                        Text(line, style = MaterialTheme.typography.bodySmall, color = fg)
                                    }
                                }
                            }
                        }

                        view.chipGroups.forEach { group ->
                            Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
                                if (group.title.isNotEmpty()) {
                                    Text(
                                        group.title,
                                        style = MaterialTheme.typography.labelMedium,
                                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                                    )
                                }
                                LazyRow(
                                    horizontalArrangement = Arrangement.spacedBy(6.dp),
                                    contentPadding = PaddingValues(vertical = 2.dp),
                                ) {
                                    items(group.items, key = { "${group.action}:${it.value}" }) { item ->
                                        FilterChip(
                                            selected = item.value == group.selected,
                                            enabled = controlsEnabled && group.enabled,
                                            onClick = {
                                                scope.launch {
                                                    trigger(group.action, JSONObject().put(group.paramKey, item.value))
                                                }
                                            },
                                            label = {
                                                Text(item.label, maxLines = 1, overflow = TextOverflow.Ellipsis)
                                            },
                                        )
                                    }
                                }
                            }
                        }
                    }
                }

                if (actionNotice.isNotEmpty()) {
                    Surface(
                        shape = RoundedCornerShape(10.dp),
                        color = MaterialTheme.colorScheme.surfaceVariant,
                        modifier = Modifier.fillMaxWidth(),
                    ) {
                        Text(
                            actionNotice,
                            style = MaterialTheme.typography.bodySmall,
                            modifier = Modifier.padding(10.dp),
                        )
                    }
                }

                if (view.reachable) {
                    view.actionRows.forEach { row ->
                        Row(
                            Modifier.fillMaxWidth(),
                            horizontalArrangement = Arrangement.spacedBy(8.dp),
                        ) {
                            row.forEach { btn ->
                                val enabled = controlsEnabled && btn.enabled
                                val onPress: () -> Unit = {
                                    if (btn.confirm != null) {
                                        pendingConfirm = btn
                                    } else {
                                        scope.launch { trigger(btn.id, btn.payload) }
                                    }
                                }
                                if (btn.style == "primary") {
                                    Button(
                                        onClick = onPress,
                                        enabled = enabled,
                                        modifier = Modifier.weight(1f).heightIn(min = 48.dp),
                                        contentPadding = PaddingValues(horizontal = 10.dp, vertical = 8.dp),
                                    ) {
                                        Text(btn.label, maxLines = 1, overflow = TextOverflow.Ellipsis)
                                    }
                                } else {
                                    OutlinedButton(
                                        onClick = onPress,
                                        enabled = enabled,
                                        modifier = Modifier.weight(1f).heightIn(min = 48.dp),
                                        contentPadding = PaddingValues(horizontal = 10.dp, vertical = 8.dp),
                                    ) {
                                        Text(btn.label, maxLines = 1, overflow = TextOverflow.Ellipsis)
                                    }
                                }
                            }
                        }
                    }
                }
            }
        },
        confirmButton = {
            TextButton(onClick = { scope.launch { refresh() } }, enabled = !actionBusy) {
                Text("刷新")
            }
        },
        dismissButton = {
            TextButton(onClick = dismiss, enabled = !actionBusy) {
                Text("关闭")
            }
        },
    )

    val confirmBtn = pendingConfirm
    if (confirmBtn != null && confirmBtn.confirm != null) {
        AlertDialog(
            onDismissRequest = { pendingConfirm = null },
            title = { Text(confirmBtn.confirm.title) },
            text = { Text(confirmBtn.confirm.message) },
            confirmButton = {
                Button(
                    enabled = controlsEnabled && confirmBtn.enabled,
                    onClick = {
                        pendingConfirm = null
                        scope.launch { trigger(confirmBtn.id, confirmBtn.payload) }
                    },
                ) {
                    Text(confirmBtn.confirm.okLabel)
                }
            },
            dismissButton = {
                TextButton(onClick = { pendingConfirm = null }) {
                    Text("取消")
                }
            },
        )
    }
}
