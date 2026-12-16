package org.botheart.companion

import android.app.Activity
import android.content.ContextWrapper
import android.view.WindowManager
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.text.selection.SelectionContainer
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.FilledTonalButton
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.SmallFloatingActionButton
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.derivedStateOf
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.produceState
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.graphics.ImageBitmap
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.focus.onFocusChanged
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalFocusManager
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.input.KeyboardCapitalization
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.input.VisualTransformation
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp

internal data class CompanionChatState(
    val connection: ChatConnection? = null,
    val scope: String? = null,
    val rows: List<ChatSession.Line> = emptyList(),
    val pending: ChatSession.Pending? = null,
    val staged: List<ChatAttachment> = emptyList(),
    val supportsAttachments: Boolean = false,
    val supportsAttachmentStorage: Boolean = false,
    val supportsVoiceTranscription: Boolean? = null,
    val maxTextChars: Int = ChatSession.DEFAULT_TEXT_LIMIT,
    val hasOlder: Boolean = false,
    val storage: ChatSession.AttachmentStorage? = null,
    val checking: Boolean = false,
    val busy: Boolean = false,
    val sending: Boolean = false,
    val canStop: Boolean = false,
    val streamingText: String = "",
    val streamingStatus: String = "",
    val openingAttachment: Boolean = false,
    val loadingOlder: Boolean = false,
    val cachedAt: Long = 0L,
    val restoring: Boolean = false,
    val credentialUnreadable: Boolean = false,
    val recentNotices: List<ChatSession.SyncNotice> = emptyList(),
    val syncedEmotionLabel: String = "",
    val status: String = "",
)

@Composable
internal fun CompanionChatPage(
    state: CompanionChatState,
    draft: String,
    onDraftChange: (String) -> Unit,
    send: () -> Unit,
    stopGenerating: () -> Unit = {},
    recordingControls: (@Composable () -> Unit)?,
    pickAttachment: (String) -> Unit,
    record: () -> Unit,
    openAttachment: (ChatAttachment) -> Unit,
    voice: ChatVoicePlayback,
    toggleVoice: (ChatAttachment) -> Unit,
    removeAttachment: (ChatAttachment) -> Unit,
    deleteSentAttachment: (ChatAttachment) -> Unit,
    pairCode: String,
    onPairCodeChange: (String) -> Unit,
    pair: () -> Unit,
    openSettings: () -> Unit,
    refresh: () -> Unit,
    endCheck: () -> Unit = {},
    loadOlder: () -> Unit,
    retryCredential: () -> Unit,
) {
    if (state.restoring) {
        Box(Modifier.fillMaxSize(), contentAlignment = Alignment.Center) {
            CompanionStatus(state.status.ifEmpty { "正在读取设备凭据…" }, busy = true)
        }
    } else if (state.connection == null) {
        CompanionPairingPage(state, pairCode, onPairCodeChange, pair, openSettings, retryCredential)
    } else {
        CompanionConversation(state, draft, onDraftChange, send, stopGenerating, refresh, endCheck, loadOlder, recordingControls, pickAttachment,
            record, openAttachment, voice, toggleVoice, removeAttachment, deleteSentAttachment)
    }
}

@Composable
private fun CrossChannelNoticesStrip(notices: List<ChatSession.SyncNotice>) {
    val latestTs = remember(notices) { notices.maxOfOrNull { it.ts() } ?: 0L }
    var dismissedTs by rememberSaveable { mutableStateOf(-1L) }
    var expanded by rememberSaveable { mutableStateOf(false) }
    if (dismissedTs >= latestTs && latestTs > 0L) return
    val fmt = remember { java.text.SimpleDateFormat("MM-dd HH:mm", java.util.Locale.CHINA) }
    val colors = MaterialTheme.colorScheme
    Column(
        modifier = Modifier
            .fillMaxWidth()
            .padding(horizontal = 16.dp, vertical = 4.dp),
        verticalArrangement = Arrangement.spacedBy(6.dp),
    ) {
        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Surface(
                modifier = Modifier
                    .clip(RoundedCornerShape(999.dp))
                    .clickable { expanded = !expanded },
                shape = RoundedCornerShape(999.dp),
                color = colors.surfaceVariant.copy(alpha = 0.7f),
                border = BorderStroke(1.dp, colors.outlineVariant.copy(alpha = 0.45f)),
            ) {
                Text(
                    text = if (expanded) "插件与提醒（${notices.size}）▴" else "插件与提醒（${notices.size}）▾",
                    style = MaterialTheme.typography.labelMedium,
                    color = colors.onSurfaceVariant,
                    modifier = Modifier.padding(horizontal = 12.dp, vertical = 6.dp),
                )
            }
            Text(
                text = "隐藏",
                style = MaterialTheme.typography.labelMedium,
                color = colors.onSurfaceVariant,
                modifier = Modifier
                    .clip(RoundedCornerShape(999.dp))
                    .clickable {
                        expanded = false
                        dismissedTs = if (latestTs > 0L) latestTs else Long.MAX_VALUE
                    }
                    .padding(horizontal = 10.dp, vertical = 6.dp),
            )
        }
        if (expanded) {
            Surface(
                modifier = Modifier.fillMaxWidth(),
                shape = RoundedCornerShape(12.dp),
                color = colors.surfaceContainerLow,
                border = BorderStroke(1.dp, colors.outlineVariant.copy(alpha = 0.5f)),
            ) {
                Column(
                    modifier = Modifier
                        .heightIn(max = 200.dp)
                        .verticalScroll(rememberScrollState())
                        .padding(horizontal = 12.dp, vertical = 10.dp),
                    verticalArrangement = Arrangement.spacedBy(8.dp),
                ) {
                    notices.forEach { notice ->
                        val whenText = if (notice.ts() > 0L) fmt.format(java.util.Date(notice.ts())) else "近期"
                        Text(
                            "[$whenText · ${notice.source()}] ${notice.text()}",
                            style = MaterialTheme.typography.bodySmall,
                            color = colors.onSurfaceVariant,
                        )
                    }
                }
            }
        }
    }
}

@Composable
private fun CompanionPairingPage(
    state: CompanionChatState,
    code: String,
    changeCode: (String) -> Unit,
    pair: () -> Unit,
    openSettings: () -> Unit,
    retryCredential: () -> Unit,
) {
    val colors = MaterialTheme.colorScheme
    val hostContext = LocalContext.current
    DisposableEffect(hostContext) {
        val window = generateSequence(hostContext) { (it as? ContextWrapper)?.baseContext }
            .filterIsInstance<Activity>()
            .firstOrNull()
            ?.window
        window?.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        onDispose {
            window?.clearFlags(WindowManager.LayoutParams.FLAG_SECURE)
        }
    }
    var revealCode by remember { mutableStateOf(false) }
    val canPair = !state.busy && code.isNotBlank()
    BoxWithConstraints(Modifier.fillMaxSize(), contentAlignment = Alignment.TopCenter) {
        val viewportHeight = maxHeight
        Column(
            modifier = Modifier.widthIn(max = 440.dp).fillMaxWidth()
                .verticalScroll(rememberScrollState()).heightIn(min = viewportHeight)
                .padding(horizontal = 24.dp, vertical = 24.dp),
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.Center,
        ) {
            PulseSeal(large = true)
            Text(
                text = "配对手机",
                modifier = Modifier.padding(top = 20.dp).semantics { heading() },
                style = MaterialTheme.typography.headlineLarge,
                color = colors.onSurface,
                textAlign = TextAlign.Center,
            )
            Text(
                text = "在拥有者的 QQ 私聊发送「/配对手机」，然后输入收到的一次性配对码。",
                modifier = Modifier.padding(top = 8.dp, bottom = 24.dp).widthIn(max = 292.dp),
                style = MaterialTheme.typography.bodyLarge,
                color = colors.onSurfaceVariant,
                textAlign = TextAlign.Center,
            )
            Surface(
                modifier = Modifier.fillMaxWidth(),
                shape = CompanionCardShape,
                color = colors.surface,
                border = BorderStroke(1.dp, colors.outlineVariant),
            ) {
                Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
                    OutlinedTextField(
                        value = code,
                        onValueChange = changeCode,
                        modifier = Modifier.fillMaxWidth(),
                        label = { Text("一次性配对码") },
                        singleLine = true,
                        enabled = !state.busy,
                        shape = RoundedCornerShape(15.dp),
                        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password, imeAction = ImeAction.Go),
                        keyboardActions = KeyboardActions(onGo = { if (canPair) pair() }),
                        visualTransformation = if (revealCode) VisualTransformation.None else PasswordVisualTransformation(),
                        trailingIcon = {
                            if (code.isNotEmpty()) {
                                TextButton(onClick = { revealCode = !revealCode }) {
                                    Text(if (revealCode) "隐藏" else "显示")
                                }
                            }
                        },
                    )
                    if (state.status.isNotEmpty()) CompanionStatus(state.status, state.busy)
                    if (state.credentialUnreadable) {
                        TextButton(onClick = retryCredential, enabled = !state.busy) { Text("重试读取凭据") }
                    }
                    FormActionButton(
                        label = if (state.busy) "正在配对…" else "配对本机",
                        onClick = pair,
                        primary = true,
                        enabled = canPair,
                        modifier = Modifier.fillMaxWidth(),
                    )
                }
            }
            TextButton(onClick = openSettings, modifier = Modifier.padding(top = 7.dp).heightIn(min = 48.dp)) {
                Text("连接设置")
            }
        }
    }
}

@Composable
private fun CompanionConversation(
    state: CompanionChatState,
    draft: String,
    onDraftChange: (String) -> Unit,
    send: () -> Unit,
    stopGenerating: () -> Unit,
    refresh: () -> Unit,
    endCheck: () -> Unit,
    loadOlder: () -> Unit,
    recordingControls: (@Composable () -> Unit)?,
    pickAttachment: (String) -> Unit,
    record: () -> Unit,
    openAttachment: (ChatAttachment) -> Unit,
    voice: ChatVoicePlayback,
    toggleVoice: (ChatAttachment) -> Unit,
    removeAttachment: (ChatAttachment) -> Unit,
    deleteSentAttachment: (ChatAttachment) -> Unit,
) {
    val focus = LocalFocusManager.current
    val scope = rememberCoroutineScope()
    var showAttachments by remember { mutableStateOf(false) }
    var deleting by remember(state.scope) { mutableStateOf<ChatAttachment?>(null) }
    val editing = !state.busy && state.pending == null && recordingControls == null
    // 局部并发：发送消息期间仍允许打开历史附件和听语音，不被 180s 发送阻塞
    val canOpenHistoryAttachment = !state.openingAttachment && recordingControls == null
    val canAdd = editing && state.supportsAttachments && state.staged.size < ChatAttachment.MAX_COUNT
    BackHandler(enabled = showAttachments && canAdd) { showAttachments = false }
    val pending = state.pending?.takeIf { state.checking }
    val showStreaming = state.sending && (state.streamingText.isNotEmpty() || state.streamingStatus.isNotEmpty())
    val count = state.rows.size + (if (pending == null) 0 else 1) + (if (showStreaming) 1 else 0) + (if (state.hasOlder) 1 else 0)
    val list = rememberLazyListState()
    val showScrollBottom by remember(count) {
        derivedStateOf {
            val lastVisible = list.layoutInfo.visibleItemsInfo.lastOrNull()?.index ?: 0
            count > 3 && lastVisible < count - 2
        }
    }
    var viewedCount by rememberSaveable(state.scope) { mutableIntStateOf(0) }
    var viewedTail by rememberSaveable(state.scope) { mutableStateOf<String?>(null) }
    val tail = if (showStreaming) "streaming-${pending?.id() ?: "live"}"
        else pending?.let { "pending-${it.id()}" } ?: state.rows.lastOrNull()?.id()
    LaunchedEffect(count, tail, state.streamingText.length) {
        val latestVisible = list.layoutInfo.visibleItemsInfo.lastOrNull()?.index ?: -1
        if (tail != viewedTail) {
            if (count > 0 && (viewedCount == 0 || latestVisible >= viewedCount - 1 || pending != null)) {
                list.scrollToItem(count - 1)
            }
            viewedTail = tail
        } else if (showStreaming && count > 0 && latestVisible >= count - 2) {
            list.scrollToItem(count - 1)
        }
        viewedCount = count
    }
    Column(Modifier.fillMaxSize()) {
        if (state.status.isNotEmpty()) {
            val offlineSnapshot = state.cachedAt > 0L && (state.status.startsWith("无法读取对话") || state.status.startsWith("无法刷新对话"))
            val bannerText = if (offlineSnapshot) {
                val mins = ((System.currentTimeMillis() - state.cachedAt) / 60_000L).coerceAtLeast(0L)
                "${state.status} 当前显示本地缓存（约 ${mins} 分钟前）。"
            } else state.status
            CompanionStatus(bannerText, state.busy || state.openingAttachment, Modifier.padding(start = 20.dp, top = 12.dp, end = 20.dp))
        }
        if (state.recentNotices.isNotEmpty()) {
            CrossChannelNoticesStrip(state.recentNotices)
        }
        if (count == 0) {
            Box(Modifier.weight(1f).fillMaxWidth(), contentAlignment = Alignment.Center) {
                Column(
                    modifier = Modifier.widthIn(max = 320.dp).verticalScroll(rememberScrollState()).padding(20.dp),
                    horizontalAlignment = Alignment.CenterHorizontally,
                ) {
                    ChatAvatar(Modifier.size(110.dp))
                    val historyUnavailable = state.status.startsWith("无法读取对话") || state.status.startsWith("无法刷新对话")
                    when {
                        state.busy -> Unit
                        historyUnavailable -> TextButton(onClick = refresh, modifier = Modifier.padding(top = 14.dp)) {
                            Text("重试读取对话")
                        }
                        else -> {
                            Text(
                                "还没有消息",
                                modifier = Modifier.padding(top = 18.dp).semantics { heading() },
                                style = MaterialTheme.typography.headlineMedium,
                                color = MaterialTheme.colorScheme.onSurface,
                                textAlign = TextAlign.Center,
                            )
                            Text(
                                "输入一条消息，开始与${CHAT_ASSISTANT_NAME}对话。",
                                modifier = Modifier.padding(top = 7.dp),
                                style = MaterialTheme.typography.bodyMedium,
                                color = MaterialTheme.colorScheme.onSurfaceVariant,
                                textAlign = TextAlign.Center,
                            )
                        }
                    }
                }
            }
        } else {
            Box(Modifier.weight(1f).fillMaxWidth()) {
                LazyColumn(
                    state = list,
                    modifier = Modifier.fillMaxSize(),
                    contentPadding = PaddingValues(horizontal = 18.dp, vertical = 18.dp),
                    verticalArrangement = Arrangement.spacedBy(15.dp),
                ) {
                    if (state.hasOlder) {
                        item(key = "older") {
                            Box(Modifier.fillMaxWidth(), contentAlignment = Alignment.Center) {
                                TextButton(
                                    onClick = loadOlder,
                                    enabled = !state.loadingOlder && (!state.busy || state.sending) && recordingControls == null,
                                ) {
                                    Text(if (state.loadingOlder) "正在加载更早的消息…" else "加载更早的消息")
                                }
                            }
                        }
                    }
                    items(state.rows, key = { "message-${it.id()}" }) { row ->
                        ChatBubble(row.mine(), if (row.mine()) "我" else CHAT_ASSISTANT_NAME, row.text(),
                            row.attachments(), canOpenHistoryAttachment, openAttachment, voice, toggleVoice,
                            removed = row.attachmentRemoved(),
                            delete = if (state.supportsAttachmentStorage && !state.busy) ({ deleting = it }) else null)
                    }
                    if (pending != null) {
                        item(key = "待核对") {
                            ChatBubble(true, if (state.sending) "正在发送" else "发送结果待确认", pending.text(),
                                pending.attachments(), canOpenHistoryAttachment, openAttachment, voice, toggleVoice,
                                scope = state.scope)
                        }
                    }
                    if (showStreaming) {
                        item(key = "streaming-reply") {
                            val label = if (state.streamingStatus.isNotBlank())
                                "$CHAT_ASSISTANT_NAME · ${state.streamingStatus}"
                            else "$CHAT_ASSISTANT_NAME · 正在回复"
                            val bodyText = state.streamingText.ifEmpty { state.streamingStatus.ifEmpty { "…" } }
                            ChatBubble(false, label, bodyText, emptyList(), false, openAttachment, voice, toggleVoice)
                        }
                    }
                }
                if (showScrollBottom) {
                    SmallFloatingActionButton(
                        onClick = { scope.launch { list.animateScrollToItem((count - 1).coerceAtLeast(0)) } },
                        modifier = Modifier.align(Alignment.BottomEnd).padding(16.dp)
                            .semantics { contentDescription = "回到底部" },
                        containerColor = MaterialTheme.colorScheme.surfaceContainerHigh,
                        contentColor = MaterialTheme.colorScheme.onSurface,
                    ) {
                        Text("↓", style = MaterialTheme.typography.titleMedium)
                    }
                }
            }
        }
        if (pending != null && !state.busy) {
            Surface(
                modifier = Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 4.dp),
                shape = RoundedCornerShape(14.dp),
                color = MaterialTheme.colorScheme.surfaceContainerHigh,
            ) {
                Row(
                    Modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 6.dp),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    Text(
                        "上一条消息待确认，确认后即可继续输入",
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                        modifier = Modifier.weight(1f),
                    )
                    TextButton(onClick = refresh) { Text("核对结果") }
                    TextButton(onClick = endCheck) { Text("结束核对", color = MaterialTheme.colorScheme.error) }
                }
            }
        }
        if (state.staged.isNotEmpty()) {
            Column(Modifier.padding(horizontal = 16.dp).heightIn(max = 152.dp).verticalScroll(rememberScrollState())) {
                state.staged.forEach { item ->
                    Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
                        if (item.mime().startsWith("audio/")) {
                            ChatVoiceControl(item, voice, editing, toggleVoice, Modifier.weight(1f), scope = state.scope)
                        } else {
                            TextButton(onClick = { openAttachment(item) }, enabled = editing, modifier = Modifier.weight(1f)) {
                                Text(attachmentLabel(item), maxLines = 2, overflow = androidx.compose.ui.text.style.TextOverflow.Ellipsis)
                            }
                        }
                        TextButton(onClick = { removeAttachment(item) }, enabled = editing,
                            modifier = Modifier.semantics { contentDescription = "移除 ${item.name()}" }) { Text("移除") }
                    }
                }
            }
            if (!state.supportsAttachments && !state.busy) {
                CompanionStatus("当前服务未启用附件。移除附件后仍可发送文字。", false, Modifier.padding(horizontal = 16.dp))
            }
        }
        ChatComposer(
            draft, onDraftChange, state.maxTextChars, editing, state.canStop, state.staged.isNotEmpty(), state.supportsAttachments, canAdd,
            attachmentsExpanded = showAttachments && canAdd,
            toggleAttachments = {
                focus.clearFocus()
                showAttachments = !showAttachments
            },
            onInputFocus = { showAttachments = false },
            send = {
                showAttachments = false
                send()
            },
            stopGenerating = stopGenerating,
        )
        if (recordingControls != null) {
            recordingControls()
        } else if (showAttachments && canAdd) {
            ChatAttachmentTray(
                transcription = state.supportsVoiceTranscription,
                pick = { mime ->
                    showAttachments = false
                    pickAttachment(mime)
                },
                record = {
                    showAttachments = false
                    record()
                },
            )
        }
    }
    deleting?.let { attachment ->
        AlertDialog(
            onDismissRequest = { deleting = null },
            title = {
                HideDialogOverlays()
                Text("删除附件原件？")
            },
            text = { Text("将从当前对话的服务端存储删除「${attachment.name()}」，其他配对设备也将无法下载。") },
            confirmButton = {
                TextButton(enabled = !state.busy, onClick = {
                    deleting = null
                    deleteSentAttachment(attachment)
                }) { Text("删除原件", color = MaterialTheme.colorScheme.error) }
            },
            dismissButton = { TextButton(onClick = { deleting = null }) { Text("取消") } },
        )
    }
}

@Composable
private fun ChatBubble(
    mine: Boolean, sender: String, text: String, attachments: List<ChatAttachment>,
    canOpen: Boolean, openAttachment: (ChatAttachment) -> Unit,
    voice: ChatVoicePlayback, toggleVoice: (ChatAttachment) -> Unit,
    removed: Boolean = false, delete: ((ChatAttachment) -> Unit)? = null,
    scope: String? = null,
) {
    val colors = MaterialTheme.colorScheme
    BoxWithConstraints(Modifier.fillMaxWidth()) {
        val available = maxWidth
        Row(
            modifier = Modifier.align(if (mine) Alignment.CenterEnd else Alignment.CenterStart)
                .widthIn(max = available * 0.86f),
            horizontalArrangement = Arrangement.spacedBy(8.dp),
            verticalAlignment = Alignment.Top,
        ) {
            if (!mine) ChatAvatar(Modifier.padding(top = 21.dp))
            Column(horizontalAlignment = if (mine) Alignment.End else Alignment.Start) {
                Text(
                    sender,
                    modifier = Modifier.padding(start = 3.dp, end = 3.dp, bottom = 4.dp),
                    style = MaterialTheme.typography.labelMedium,
                    color = colors.onSurfaceVariant,
                )
                Surface(
                    shape = if (mine) RoundedCornerShape(19.dp, 19.dp, 5.dp, 19.dp)
                        else RoundedCornerShape(19.dp, 19.dp, 19.dp, 5.dp),
                    color = if (mine) colors.primaryContainer else colors.surface,
                    border = if (mine) null else BorderStroke(1.dp, colors.outlineVariant),
                ) {
                    Column {
                        if (text.isNotEmpty()) SelectionContainer {
                            Text(
                                text,
                                modifier = Modifier.padding(horizontal = 14.dp, vertical = 10.dp),
                                style = MaterialTheme.typography.bodyLarge,
                                color = colors.onSurface,
                            )
                        }
                        if (removed) Text("附件原件已删除", Modifier.padding(horizontal = 14.dp, vertical = 6.dp),
                            style = MaterialTheme.typography.labelMedium, color = colors.onSurfaceVariant)
                        attachments.forEach { item ->
                            if (item.mime().startsWith("audio/")) {
                                ChatVoiceControl(item, voice, canOpen, toggleVoice,
                                    Modifier.widthIn(max = 256.dp).fillMaxWidth().padding(horizontal = 14.dp, vertical = 8.dp),
                                    scope = scope)
                                if (delete != null) DeleteAttachmentButton(item, canOpen, delete)
                                return@forEach
                            }
                            val thumbnail by produceState<ImageBitmap?>(initialValue = null, key1 = item.thumbnail()) {
                                val raw = item.thumbnail()
                                value = if (raw.length !in 1..24_000) null else withContext(Dispatchers.Default) {
                                    decodeBoundedThumbnail(raw, maxEdgePx = 512)
                                }
                            }
                            Column(
                                modifier = Modifier.clickable(enabled = canOpen, role = Role.Button, onClick = { openAttachment(item) })
                                    .heightIn(min = 48.dp).padding(horizontal = 14.dp, vertical = 10.dp),
                                verticalArrangement = Arrangement.spacedBy(6.dp, Alignment.CenterVertically),
                            ) {
                                thumbnail?.let { bmp ->
                                    Image(bmp, contentDescription = null,
                                        modifier = Modifier.widthIn(max = 180.dp).heightIn(max = 140.dp).clip(RoundedCornerShape(10.dp)),
                                        contentScale = ContentScale.Fit)
                                }
                                Text(attachmentLabel(item), color = if (canOpen) colors.primary else colors.onSurfaceVariant,
                                    style = MaterialTheme.typography.labelLarge, maxLines = 2,
                                    overflow = androidx.compose.ui.text.style.TextOverflow.Ellipsis)
                            }
                            if (delete != null) DeleteAttachmentButton(item, canOpen, delete)
                        }
                    }
                }
            }
        }
    }
}

private fun decodeBoundedThumbnail(base64: String, maxEdgePx: Int): ImageBitmap? = runCatching {
    val data = android.util.Base64.decode(base64, android.util.Base64.DEFAULT)
    val bounds = android.graphics.BitmapFactory.Options().apply { inJustDecodeBounds = true }
    android.graphics.BitmapFactory.decodeByteArray(data, 0, data.size, bounds)
    val width = bounds.outWidth
    val height = bounds.outHeight
    if (width <= 0 || height <= 0 || width > 16_384 || height > 16_384) return null
    var sample = 1
    while (width / sample > maxEdgePx * 2 || height / sample > maxEdgePx * 2) {
        sample *= 2
    }
    val decodeOpts = android.graphics.BitmapFactory.Options().apply { inSampleSize = sample }
    android.graphics.BitmapFactory.decodeByteArray(data, 0, data.size, decodeOpts)?.asImageBitmap()
}.getOrNull()

@Composable
private fun DeleteAttachmentButton(item: ChatAttachment, enabled: Boolean, delete: (ChatAttachment) -> Unit) {
    var menuOpen by remember(item) { mutableStateOf(false) }
    Box {
        IconButton(
            onClick = { menuOpen = true },
            enabled = enabled,
            modifier = Modifier.size(40.dp).semantics { contentDescription = "附件「${item.name()}」更多操作" },
        ) {
            CompanionIcon(CompanionSymbol.More, MaterialTheme.colorScheme.onSurfaceVariant, Modifier.size(18.dp))
        }
        DropdownMenu(expanded = menuOpen, onDismissRequest = { menuOpen = false }) {
            DropdownMenuItem(
                text = { Text("删除原件", color = MaterialTheme.colorScheme.error) },
                onClick = {
                    menuOpen = false
                    delete(item)
                },
            )
        }
    }
}

@Composable
internal fun ChatAttachmentStorageDialog(
    usage: ChatSession.AttachmentStorage?, busy: Boolean, status: String, confirming: Boolean,
    dismiss: () -> Unit, refresh: () -> Unit, clear: () -> Unit,
) {
    AlertDialog(
        onDismissRequest = dismiss,
        title = {
            HideDialogOverlays()
            Text(if (confirming) "清理已发送的附件？" else "附件存储")
        },
        text = {
            if (confirming) {
                Text("将删除当前对话中已发送的附件原件，释放服务端空间。消息文字会保留。")
            } else Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
                if (usage != null) {
                    Text("已用 ${formatAttachmentSize(usage.usedBytes())} / ${formatAttachmentSize(usage.limitBytes())}")
                    Text("已发送的附件占用 ${formatAttachmentSize(usage.sentBytes())}")
                }
                if (status.isNotBlank()) Text(status, style = MaterialTheme.typography.bodySmall)
            }
        },
        confirmButton = {
            TextButton(onClick = clear, enabled = !busy && usage != null && usage.sentBytes() > 0) {
                Text(if (confirming) "清理原件" else "清理已发送附件")
            }
        },
        dismissButton = {
            Row {
                if (!confirming) TextButton(onClick = refresh, enabled = !busy) { Text("刷新") }
                TextButton(onClick = dismiss) { Text(if (confirming) "取消" else "关闭") }
            }
        },
    )
}

private fun formatAttachmentSize(bytes: Long): String =
    if (bytes == 0L) "0 MiB" else if (bytes < 1024) "$bytes B"
    else if (bytes < 1024 * 1024) "%.1f KiB".format(bytes / 1024.0)
    else "%.1f MiB".format(bytes / (1024.0 * 1024.0))

@Composable
internal fun CompanionStatus(text: String, busy: Boolean, modifier: Modifier = Modifier) {
    val colors = MaterialTheme.colorScheme
    Surface(modifier = modifier.fillMaxWidth(), shape = RoundedCornerShape(14.dp), color = colors.surfaceContainer) {
        Row(
            modifier = Modifier.padding(horizontal = 12.dp, vertical = 8.dp),
            horizontalArrangement = Arrangement.spacedBy(9.dp),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            if (busy) CircularProgressIndicator(Modifier.size(14.dp), strokeWidth = 2.dp, color = colors.primary)
            Text(
                text,
                modifier = Modifier.semantics { liveRegion = LiveRegionMode.Polite },
                style = MaterialTheme.typography.bodySmall,
                color = colors.onSurfaceVariant,
            )
        }
    }
}

private fun attachmentLabel(item: ChatAttachment): String {
    val action = when {
        item.mime().startsWith("image/") -> "查看图片"
        else -> "打开文件"
    }
    return "$action · ${item.name()}"
}

@Composable
private fun ChatAttachmentTray(transcription: Boolean?, pick: (String) -> Unit, record: () -> Unit) {
    Surface(color = MaterialTheme.colorScheme.surfaceContainerLow, modifier = Modifier.fillMaxWidth()) {
        Column(Modifier.padding(horizontal = 16.dp, vertical = 12.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                ChatAttachmentButton("相册", CompanionSymbol.Photo, { pick("image/*") }, Modifier.weight(1f))
                ChatAttachmentButton("文件", CompanionSymbol.File, { pick("*/*") }, Modifier.weight(1f))
                ChatAttachmentButton("录音", CompanionSymbol.Microphone, record, Modifier.weight(1f))
            }
            val voiceCapability = when (transcription) {
                true -> "服务端已配置语音转写。"
                false -> "可以发送录音。服务端未启用语音转写。"
                null -> "此服务未报告语音转写能力。"
            }
            Text(voiceCapability, style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
        }
    }
}

@Composable
private fun ChatAttachmentButton(label: String, icon: CompanionSymbol, activate: () -> Unit, modifier: Modifier) {
    FilledTonalButton(
        onClick = activate,
        modifier = modifier.height(64.dp),
        shape = CompanionActionShape,
        contentPadding = PaddingValues(horizontal = 8.dp, vertical = 8.dp),
    ) {
        Column(horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Arrangement.spacedBy(4.dp)) {
            CompanionIcon(icon, MaterialTheme.colorScheme.onSecondaryContainer)
            Text(label, style = MaterialTheme.typography.labelMedium, maxLines = 1)
        }
    }
}

@Composable
private fun ChatComposer(
    draft: String, changeDraft: (String) -> Unit, maxTextChars: Int, enabled: Boolean, sending: Boolean, hasAttachments: Boolean,
    supportsAttachments: Boolean, canAdd: Boolean, attachmentsExpanded: Boolean,
    toggleAttachments: () -> Unit, onInputFocus: () -> Unit, send: () -> Unit, stopGenerating: () -> Unit,
) {
    val colors = MaterialTheme.colorScheme
    val tooLong = Character.codePointCount(draft, 0, draft.length) > maxTextChars
    val canSend = enabled && !tooLong && (ChatSession.textOf(draft).isNotEmpty() || hasAttachments) &&
        (!hasAttachments || supportsAttachments)
    if (tooLong) {
        Text("消息不得超过 $maxTextChars 个字符。", Modifier.padding(horizontal = 20.dp),
            style = MaterialTheme.typography.bodySmall, color = colors.error)
    }
    var focused by remember { mutableStateOf(false) }
    Surface(
        modifier = Modifier.padding(start = 16.dp, end = 16.dp, top = 6.dp, bottom = 12.dp).fillMaxWidth(),
        shape = RoundedCornerShape(25.dp),
        color = colors.surface,
        border = BorderStroke(1.dp, if (focused) colors.primary else colors.outlineVariant),
    ) {
        Row(
            Modifier.padding(end = 3.dp, bottom = 1.dp),
            verticalAlignment = Alignment.Bottom,
        ) {
            if (supportsAttachments) {
                val label = if (attachmentsExpanded) "收起附件" else "添加附件"
                val icon = if (attachmentsExpanded) CompanionSymbol.Close else CompanionSymbol.Add
                IconButton(onClick = toggleAttachments, enabled = canAdd,
                    modifier = Modifier.size(48.dp).semantics { contentDescription = label }) {
                    CompanionIcon(icon, if (canAdd) colors.primary else colors.onSurfaceVariant)
                }
            }
            BasicTextField(
                value = draft,
                onValueChange = changeDraft,
                enabled = enabled,
                modifier = Modifier.weight(1f).onFocusChanged {
                    focused = it.isFocused
                    if (it.isFocused) onInputFocus()
                }
                    .semantics { contentDescription = "发给${CHAT_ASSISTANT_NAME}的消息" },
                textStyle = MaterialTheme.typography.bodyLarge.copy(color = colors.onSurface),
                cursorBrush = SolidColor(colors.primary),
                maxLines = 4,
                keyboardOptions = KeyboardOptions(capitalization = KeyboardCapitalization.Sentences),
                decorationBox = { inner ->
                    Box(
                        Modifier.fillMaxWidth().heightIn(min = 50.dp).padding(start = 17.dp, top = 12.dp, bottom = 12.dp, end = 6.dp),
                        contentAlignment = Alignment.CenterStart,
                    ) {
                        if (draft.isEmpty()) Text(if (hasAttachments) "添加说明（可选）" else "发给$CHAT_ASSISTANT_NAME",
                            style = MaterialTheme.typography.bodyLarge, color = colors.onSurfaceVariant)
                        inner()
                    }
                },
            )
            if (sending) {
                IconButton(
                    onClick = stopGenerating,
                    modifier = Modifier.size(48.dp).semantics { contentDescription = "停止生成" },
                ) {
                    Box(
                        Modifier.size(36.dp).background(colors.errorContainer, CircleShape),
                        contentAlignment = Alignment.Center,
                    ) {
                        CompanionIcon(CompanionSymbol.Stop, colors.onErrorContainer, Modifier.size(20.dp))
                    }
                }
            } else {
                IconButton(
                    onClick = send,
                    enabled = canSend,
                    modifier = Modifier.size(48.dp).semantics { contentDescription = "发送消息" },
                ) {
                    Box(
                        Modifier.size(36.dp).background(if (canSend) colors.primary else colors.surfaceContainerHigh, CircleShape),
                        contentAlignment = Alignment.Center,
                    ) {
                        CompanionIcon(CompanionSymbol.Send, if (canSend) colors.onPrimary else colors.onSurfaceVariant, Modifier.size(22.dp))
                    }
                }
            }
        }
    }
}
