package org.botheart.companion

import androidx.activity.compose.BackHandler
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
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
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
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

private data class ExtensionMetricItem(
    val label: String,
    val value: String,
    val tone: String,
)

private data class ExtensionRowItem(
    val title: String,
    val detail: String,
    val badge: String,
    val tone: String,
)

private data class ExtensionCardDetail(
    val state: String,
    val reachable: Boolean = false,
    val activeRunning: Boolean = false,
    val summaryLines: List<String> = emptyList(),
    val metrics: List<ExtensionMetricItem> = emptyList(),
    val rowsTitle: String = "",
    val rows: List<ExtensionRowItem> = emptyList(),
    val bannerTone: String = "",
    val bannerLines: List<String> = emptyList(),
    val chipGroups: List<ExtensionChipGroup> = emptyList(),
    val actionRows: List<List<ExtensionActionButton>> = emptyList(),
    val error: String = "",
)

private val SAFE_EXT_SEGMENT = Regex("^[A-Za-z0-9_-]{1,64}$")

private fun isSafeExtSegment(value: String): Boolean = SAFE_EXT_SEGMENT.matches(value)

private fun fetchExtensionCardList(connection: ChatConnection): List<ExtensionCardSummary> {
    val data = connection.call("GET", "extensions/cards", null)
    val arr = data.optJSONArray("cards") ?: return emptyList()
    return buildList {
        val seenIds = HashSet<String>()
        for (i in 0 until arr.length()) {
            val item = arr.optJSONObject(i) ?: continue
            val id = item.optString("id").trim()
            val title = item.optString("title").trim()
            if (isSafeExtSegment(id) && title.isNotEmpty() && seenIds.add(id)) {
                add(ExtensionCardSummary(id = id, title = title, subtitle = item.optString("subtitle").trim()))
            }
        }
    }
}

private fun fetchExtensionCardDetail(connection: ChatConnection, extId: String): ExtensionCardDetail {
    require(isSafeExtSegment(extId)) { "Invalid extension id" }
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
    val metrics = buildList {
        val arr = data.optJSONArray("metrics")
        if (arr != null) {
            for (i in 0 until arr.length()) {
                val m = arr.optJSONObject(i) ?: continue
                val lbl = m.optString("label").trim()
                val v = m.optString("value").trim()
                if (lbl.isNotEmpty() && v.isNotEmpty()) {
                    add(ExtensionMetricItem(label = lbl, value = v, tone = m.optString("tone").ifEmpty { "neutral" }))
                }
            }
        }
    }
    val rows = buildList {
        val arr = data.optJSONArray("rows")
        if (arr != null) {
            for (i in 0 until arr.length()) {
                val r = arr.optJSONObject(i) ?: continue
                val title = r.optString("title").trim()
                if (title.isNotEmpty()) {
                    add(
                        ExtensionRowItem(
                            title = title,
                            detail = r.optString("detail").trim(),
                            badge = r.optString("badge").trim(),
                            tone = r.optString("tone").ifEmpty { "neutral" },
                        )
                    )
                }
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
                val action = g.optString("action").trim()
                if (!isSafeExtSegment(action)) continue
                val itemsArr = g.optJSONArray("items")
                val seenValues = HashSet<String>()
                val items = buildList {
                    if (itemsArr != null) {
                        for (j in 0 until itemsArr.length()) {
                            val it = itemsArr.optJSONObject(j) ?: continue
                            val v = it.optString("value")
                            if (!seenValues.add(v)) continue
                            val lbl = it.optString("label").ifEmpty { v }
                            add(ExtensionChipItem(value = v, label = lbl))
                        }
                    }
                }
                if (items.isNotEmpty()) {
                    add(
                        ExtensionChipGroup(
                            title = g.optString("title"),
                            action = action,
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
                        if (!isSafeExtSegment(id) || label.isEmpty()) continue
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
        metrics = metrics,
        rowsTitle = data.optString("rows_title").trim(),
        rows = rows,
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
    require(isSafeExtSegment(extId) && isSafeExtSegment(actionId)) { "Invalid extension route segment" }
    val data = connection.call("POST", "extensions/$extId/actions/$actionId", payload)
    return data.optString("message").ifEmpty {
        if (data.optBoolean("ok", false)) "操作已提交。" else "操作未能完成。"
    }
}

@Composable
internal fun CompanionExtensionsPage(
    connection: ChatConnection?,
    openSettings: () -> Unit,
) {
    val colors = MaterialTheme.colorScheme
    var cards by remember(connection) { mutableStateOf<List<ExtensionCardSummary>>(emptyList()) }
    var listState by remember(connection) { mutableStateOf(if (connection == null) "unpaired" else "loading") }
    var listSeq by remember(connection) { mutableIntStateOf(0) }
    var refreshEpoch by remember(connection) { mutableIntStateOf(0) }
    var selectedId by rememberSaveable(connection?.scope() ?: "") { mutableStateOf<String?>(null) }
    val scope = rememberCoroutineScope()

    suspend fun loadList() {
        if (connection == null) {
            cards = emptyList()
            selectedId = null
            listState = "unpaired"
            return
        }
        val seq = ++listSeq
        if (cards.isEmpty()) listState = "loading"
        try {
            val loaded = withContext(Dispatchers.IO) { fetchExtensionCardList(connection) }
            if (seq == listSeq) {
                cards = loaded
                if (selectedId != null && loaded.none { it.id == selectedId }) selectedId = null
                listState = if (loaded.isEmpty()) "empty" else "ready"
            }
        } catch (error: CancellationException) {
            throw error
        } catch (error: ChatConnection.Failure) {
            if (seq == listSeq) {
                listState = if (error.code == 401 || error.code == 403) "denied" else "error"
            }
        } catch (_: Exception) {
            if (seq == listSeq) listState = "error"
        }
    }

    LaunchedEffect(connection) { loadList() }

    val selectedSummary = cards.firstOrNull { it.id == selectedId }
    BackHandler(enabled = selectedSummary != null) { selectedId = null }

    // 二级详情页：专注展示单个扩展功能的完整仪表盘与交互
    if (connection != null && selectedSummary != null) {
        Column(
            Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(horizontal = 20.dp, vertical = 20.dp),
            verticalArrangement = Arrangement.spacedBy(16.dp),
        ) {
            Row(
                Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically,
            ) {
                TextButton(
                    onClick = { selectedId = null },
                    contentPadding = PaddingValues(horizontal = 6.dp, vertical = 6.dp),
                ) {
                    Text("← 返回功能中心", style = MaterialTheme.typography.labelLarge)
                }
                RowActionButton(
                    label = "刷新",
                    onClick = { refreshEpoch++ },
                )
            }
            InlineExtensionCard(
                connection = connection,
                summary = selectedSummary,
                refreshEpoch = refreshEpoch,
            )
        }
        return
    }

    // 一级菜单页：清晰分隔各个独立功能入口
    Column(
        Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(horizontal = 20.dp, vertical = 24.dp),
        verticalArrangement = Arrangement.spacedBy(20.dp),
    ) {
        Row(
            Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(4.dp)) {
                Text(
                    "功能中心",
                    style = MaterialTheme.typography.headlineLarge,
                    color = colors.onSurface,
                    modifier = Modifier.semantics { heading() },
                )
                Text(
                    "选择一项功能进入独立控制与实时监控页。",
                    style = MaterialTheme.typography.bodyMedium,
                    color = colors.onSurfaceVariant,
                )
            }
            if (connection != null) {
                RowActionButton(
                    label = "刷新",
                    onClick = {
                        refreshEpoch++
                        scope.launch { loadList() }
                    },
                )
            }
        }

        when (listState) {
            "unpaired" -> CompanionSection("尚未连接") {
                Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                    Text(
                        "请先完成设备配对，配对后服务端挂载的扩展功能会自动显示在这里。",
                        style = MaterialTheme.typography.bodyMedium,
                        color = colors.onSurfaceVariant,
                    )
                    FormActionButton(
                        label = "前往连接设置",
                        onClick = openSettings,
                        primary = true,
                        modifier = Modifier.fillMaxWidth(),
                    )
                }
            }
            "loading" -> CompanionSection("加载中") {
                Row(
                    Modifier.padding(16.dp),
                    horizontalArrangement = Arrangement.spacedBy(10.dp),
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    CircularProgressIndicator(Modifier.size(18.dp), strokeWidth = 2.dp)
                    Text("正在拉取服务端功能入口…", style = MaterialTheme.typography.bodyMedium)
                }
            }
            "denied" -> CompanionSection("无访问权限") {
                Text(
                    "当前设备授权已失效或非拥有者设备，请重新配对。",
                    style = MaterialTheme.typography.bodyMedium,
                    color = colors.error,
                    modifier = Modifier.padding(16.dp),
                )
            }
            "error" -> CompanionSection("暂时无法获取功能列表") {
                Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                    Text(
                        "网络连接异常或服务端暂时不可达，请稍后重试。",
                        style = MaterialTheme.typography.bodyMedium,
                        color = colors.onSurfaceVariant,
                    )
                    FormActionButton(
                        label = "重试",
                        onClick = { scope.launch { loadList() } },
                        modifier = Modifier.fillMaxWidth(),
                    )
                }
            }
            "empty" -> CompanionSection("暂无已挂载功能") {
                Text(
                    "服务端当前未启用任何扩展功能；配置好扩展后点右上角「刷新」即可自动出现。",
                    style = MaterialTheme.typography.bodyMedium,
                    color = colors.onSurfaceVariant,
                    modifier = Modifier.padding(16.dp),
                )
            }
            else -> {
                Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
                    cards.forEach { summary ->
                        Surface(
                            modifier = Modifier
                                .fillMaxWidth()
                                .clip(RoundedCornerShape(16.dp))
                                .clickable { selectedId = summary.id },
                            shape = RoundedCornerShape(16.dp),
                            color = colors.surfaceContainerLow,
                            border = BorderStroke(1.dp, colors.outlineVariant.copy(alpha = 0.7f)),
                        ) {
                            Row(
                                Modifier
                                    .fillMaxWidth()
                                    .heightIn(min = 76.dp)
                                    .padding(horizontal = 18.dp, vertical = 14.dp),
                                horizontalArrangement = Arrangement.SpaceBetween,
                                verticalAlignment = Alignment.CenterVertically,
                            ) {
                                Column(
                                    Modifier.weight(1f).padding(end = 12.dp),
                                    verticalArrangement = Arrangement.spacedBy(4.dp),
                                ) {
                                    Text(
                                        summary.title,
                                        style = MaterialTheme.typography.titleMedium,
                                        fontWeight = FontWeight.SemiBold,
                                        color = colors.onSurface,
                                    )
                                    if (summary.subtitle.isNotEmpty()) {
                                        Text(
                                            summary.subtitle,
                                            style = MaterialTheme.typography.bodySmall,
                                            color = colors.onSurfaceVariant,
                                            maxLines = 2,
                                            overflow = TextOverflow.Ellipsis,
                                        )
                                    }
                                }
                                Surface(
                                    shape = RoundedCornerShape(999.dp),
                                    color = colors.primaryContainer,
                                ) {
                                    Text(
                                        "进入 ›",
                                        style = MaterialTheme.typography.labelMedium,
                                        color = colors.onPrimaryContainer,
                                        modifier = Modifier.padding(horizontal = 12.dp, vertical = 6.dp),
                                    )
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun InlineExtensionCard(
    connection: ChatConnection,
    summary: ExtensionCardSummary,
    refreshEpoch: Int,
) {
    var view by remember(connection, summary.id) { mutableStateOf(ExtensionCardDetail("loading")) }
    var actionBusy by remember(connection, summary.id) { mutableStateOf(false) }
    var refreshing by remember(connection, summary.id) { mutableStateOf(false) }
    var reqSeq by remember(connection, summary.id) { mutableIntStateOf(0) }
    var actionNotice by remember(connection, summary.id) { mutableStateOf("") }
    var pendingConfirm by remember(connection, summary.id) { mutableStateOf<ExtensionActionButton?>(null) }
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
        } catch (_: IllegalArgumentException) {
            if (seq == reqSeq && (!silent || view.state == "loading")) view = ExtensionCardDetail("offline")
        } finally {
            if (seq == reqSeq) refreshing = false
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
        } catch (_: IllegalArgumentException) {
            actionNotice = "扩展操作标识无效，已拒绝发送。"
        } finally {
            actionBusy = false
        }
    }

    LaunchedEffect(connection, summary.id, refreshEpoch) { refresh() }

    // 仅在页面可见、应用处于前台且存在运行中任务时每 5 秒静默刷新，后台自动暂停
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
    val colors = MaterialTheme.colorScheme

    CompanionSection(summary.title) {
        Column(
            Modifier.fillMaxWidth().padding(16.dp),
            verticalArrangement = Arrangement.spacedBy(10.dp),
        ) {
            Row(
                Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Text(
                    summary.subtitle.ifEmpty { summary.id },
                    style = MaterialTheme.typography.bodySmall,
                    color = colors.onSurfaceVariant,
                    modifier = Modifier.weight(1f),
                    maxLines = 2,
                    overflow = TextOverflow.Ellipsis,
                )
                Row(
                    horizontalArrangement = Arrangement.spacedBy(6.dp),
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    if (refreshing || actionBusy) {
                        CircularProgressIndicator(Modifier.size(16.dp), strokeWidth = 2.dp)
                    }
                    TextButton(
                        onClick = { scope.launch { refresh() } },
                        enabled = !actionBusy,
                        contentPadding = PaddingValues(horizontal = 8.dp, vertical = 4.dp),
                    ) {
                        Text("刷新")
                    }
                }
            }

            when (view.state) {
                "loading" -> Text("正在读取状态…", style = MaterialTheme.typography.bodySmall, color = colors.onSurfaceVariant)
                "denied" -> Text("此设备无权访问该扩展功能。", style = MaterialTheme.typography.bodySmall, color = colors.error)
                "unconfigured" -> Text("该扩展尚未配置或服务未启用。", style = MaterialTheme.typography.bodySmall, color = colors.onSurfaceVariant)
                "offline" -> Text(
                    view.error.ifEmpty { "暂时无法连接扩展服务，请稍后重试。" },
                    style = MaterialTheme.typography.bodySmall,
                    color = colors.onSurfaceVariant,
                )
                else -> {
                    if (view.metrics.isNotEmpty()) {
                        Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                            view.metrics.chunked(3).forEach { chunk ->
                                Row(
                                    Modifier.fillMaxWidth(),
                                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                                ) {
                                    chunk.forEach { m ->
                                        val tileBg = when (m.tone) {
                                            "danger" -> colors.errorContainer
                                            "warn" -> colors.secondaryContainer
                                            "good" -> colors.tertiaryContainer
                                            else -> colors.surfaceContainer
                                        }
                                        val tileFg = when (m.tone) {
                                            "danger" -> colors.onErrorContainer
                                            "warn" -> colors.onSecondaryContainer
                                            "good" -> colors.onTertiaryContainer
                                            else -> colors.onSurface
                                        }
                                        Surface(
                                            shape = RoundedCornerShape(12.dp),
                                            color = tileBg,
                                            modifier = Modifier.weight(1f),
                                        ) {
                                            Column(
                                                Modifier.padding(horizontal = 10.dp, vertical = 10.dp),
                                                verticalArrangement = Arrangement.spacedBy(2.dp),
                                            ) {
                                                Text(
                                                    m.value,
                                                    style = MaterialTheme.typography.titleMedium,
                                                    fontWeight = FontWeight.Bold,
                                                    color = tileFg,
                                                    maxLines = 1,
                                                    overflow = TextOverflow.Ellipsis,
                                                )
                                                Text(
                                                    m.label,
                                                    style = MaterialTheme.typography.labelSmall,
                                                    color = tileFg.copy(alpha = 0.78f),
                                                    maxLines = 1,
                                                    overflow = TextOverflow.Ellipsis,
                                                )
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }

                    if (view.summaryLines.isNotEmpty()) {
                        Surface(
                            shape = RoundedCornerShape(12.dp),
                            color = colors.surfaceContainer,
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
                                        color = if (idx == 0) colors.onSurface else colors.onSurfaceVariant,
                                    )
                                }
                            }
                        }
                    }

                    if (view.rows.isNotEmpty()) {
                        Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
                            if (view.rowsTitle.isNotEmpty()) {
                                Text(
                                    view.rowsTitle,
                                    style = MaterialTheme.typography.labelMedium,
                                    color = colors.onSurfaceVariant,
                                )
                            }
                            view.rows.forEach { r ->
                                val badgeBg = when (r.tone) {
                                    "danger" -> colors.errorContainer
                                    "warn" -> colors.secondaryContainer
                                    "good" -> colors.tertiaryContainer
                                    else -> colors.surfaceVariant
                                }
                                val badgeFg = when (r.tone) {
                                    "danger" -> colors.onErrorContainer
                                    "warn" -> colors.onSecondaryContainer
                                    "good" -> colors.onTertiaryContainer
                                    else -> colors.onSurfaceVariant
                                }
                                Surface(
                                    shape = RoundedCornerShape(10.dp),
                                    color = colors.surfaceContainerLow,
                                    modifier = Modifier.fillMaxWidth(),
                                ) {
                                    Row(
                                        Modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 9.dp),
                                        horizontalArrangement = Arrangement.SpaceBetween,
                                        verticalAlignment = Alignment.CenterVertically,
                                    ) {
                                        Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(2.dp)) {
                                            Text(
                                                r.title,
                                                style = MaterialTheme.typography.bodyMedium,
                                                fontWeight = FontWeight.SemiBold,
                                                color = colors.onSurface,
                                                maxLines = 1,
                                                overflow = TextOverflow.Ellipsis,
                                            )
                                            if (r.detail.isNotEmpty()) {
                                                Text(
                                                    r.detail,
                                                    style = MaterialTheme.typography.bodySmall,
                                                    color = colors.onSurfaceVariant,
                                                    maxLines = 1,
                                                    overflow = TextOverflow.Ellipsis,
                                                )
                                            }
                                        }
                                        if (r.badge.isNotEmpty()) {
                                            Surface(
                                                shape = RoundedCornerShape(999.dp),
                                                color = badgeBg,
                                            ) {
                                                Text(
                                                    r.badge,
                                                    style = MaterialTheme.typography.labelSmall,
                                                    color = badgeFg,
                                                    modifier = Modifier.padding(horizontal = 9.dp, vertical = 4.dp),
                                                )
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }

                    if (view.bannerLines.isNotEmpty()) {
                        val bg = when (view.bannerTone) {
                            "success" -> colors.tertiaryContainer
                            "failed" -> colors.errorContainer
                            else -> colors.secondaryContainer
                        }
                        val fg = when (view.bannerTone) {
                            "success" -> colors.onTertiaryContainer
                            "failed" -> colors.onErrorContainer
                            else -> colors.onSecondaryContainer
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
                                    color = colors.onSurfaceVariant,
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
                    color = colors.surfaceVariant,
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    Text(
                        actionNotice,
                        style = MaterialTheme.typography.bodySmall,
                        modifier = Modifier.padding(10.dp),
                    )
                }
            }

            if (view.actionRows.isNotEmpty() && (view.reachable || view.state == "offline")) {
                view.actionRows.forEach { row ->
                    Row(
                        Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.spacedBy(8.dp),
                    ) {
                        row.forEach { btn ->
                            val enabled = !actionBusy && btn.enabled && (view.reachable || view.state == "offline")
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
    }

    val confirmBtn = pendingConfirm
    if (confirmBtn != null && confirmBtn.confirm != null) {
        AlertDialog(
            onDismissRequest = { pendingConfirm = null },
            title = {
                HideDialogOverlays()
                Text(confirmBtn.confirm.title)
            },
            text = { Text(confirmBtn.confirm.message) },
            confirmButton = {
                Button(
                    enabled = !actionBusy && confirmBtn.enabled && (view.reachable || view.state == "offline"),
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
