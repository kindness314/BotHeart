package org.botheart.companion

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
import androidx.compose.material3.Button
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.FilledTonalButton
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.focus.onFocusChanged
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.layout.ContentScale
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
    val rows: List<ChatSession.Line> = emptyList(),
    val pending: ChatSession.Pending? = null,
    val staged: List<ChatAttachment> = emptyList(),
    val supportsAttachments: Boolean = false,
    val checking: Boolean = false,
    val busy: Boolean = false,
    val sending: Boolean = false,
    val restoring: Boolean = false,
    val credentialUnreadable: Boolean = false,
    val status: String = "",
)

@Composable
internal fun CompanionChatPage(
    state: CompanionChatState,
    draft: String,
    onDraftChange: (String) -> Unit,
    send: () -> Unit,
    recordingControls: (@Composable () -> Unit)?,
    pickAttachment: (String) -> Unit,
    record: () -> Unit,
    openAttachment: (ChatAttachment) -> Unit,
    voice: ChatVoicePlayback,
    toggleVoice: (ChatAttachment) -> Unit,
    removeAttachment: (ChatAttachment) -> Unit,
    pairCode: String,
    onPairCodeChange: (String) -> Unit,
    pair: () -> Unit,
    openSettings: () -> Unit,
    refresh: () -> Unit,
    retryCredential: () -> Unit,
) {
    if (state.restoring) {
        Box(Modifier.fillMaxSize(), contentAlignment = Alignment.Center) {
            CompanionStatus(state.status.ifEmpty { "正在读取设备凭据…" }, busy = true)
        }
    } else if (state.connection == null) {
        CompanionPairingPage(state, pairCode, onPairCodeChange, pair, openSettings, retryCredential)
    } else {
        CompanionConversation(state, draft, onDraftChange, send, refresh, recordingControls, pickAttachment,
            record, openAttachment, voice, toggleVoice, removeAttachment)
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
                    Button(
                        modifier = Modifier.fillMaxWidth().heightIn(min = 50.dp),
                        onClick = pair,
                        enabled = canPair,
                    ) {
                        Text(if (state.busy) "正在配对…" else "配对本机")
                    }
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
    refresh: () -> Unit,
    recordingControls: (@Composable () -> Unit)?,
    pickAttachment: (String) -> Unit,
    record: () -> Unit,
    openAttachment: (ChatAttachment) -> Unit,
    voice: ChatVoicePlayback,
    toggleVoice: (ChatAttachment) -> Unit,
    removeAttachment: (ChatAttachment) -> Unit,
) {
    val focus = LocalFocusManager.current
    var showAttachments by remember { mutableStateOf(false) }
    val editing = !state.busy && state.pending == null && recordingControls == null
    val canAdd = editing && state.supportsAttachments && state.staged.size < ChatAttachment.MAX_COUNT
    BackHandler(enabled = showAttachments && canAdd) { showAttachments = false }
    val pending = state.pending?.takeIf { state.checking }
    val count = state.rows.size + if (pending == null) 0 else 1
    val list = rememberLazyListState()
    var viewedCount by rememberSaveable { mutableIntStateOf(0) }
    var viewedTail by rememberSaveable { mutableIntStateOf(0) }
    val tail = 31 * (state.rows.lastOrNull()?.hashCode() ?: 0) + (pending?.id()?.hashCode() ?: 0)
    LaunchedEffect(count, tail) {
        if (count != viewedCount || tail != viewedTail) {
            val latestVisible = list.layoutInfo.visibleItemsInfo.lastOrNull()?.index ?: -1
            if (count > 0 && (viewedCount == 0 || latestVisible >= viewedCount - 1 || pending != null)) {
                list.scrollToItem(count - 1)
            }
            viewedCount = count
            viewedTail = tail
        }
    }
    Column(Modifier.fillMaxSize()) {
        if (state.status.isNotEmpty()) {
            CompanionStatus(state.status, state.busy, Modifier.padding(start = 20.dp, top = 12.dp, end = 20.dp))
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
            LazyColumn(
                state = list,
                modifier = Modifier.weight(1f).fillMaxWidth(),
                contentPadding = PaddingValues(horizontal = 18.dp, vertical = 18.dp),
                verticalArrangement = Arrangement.spacedBy(15.dp),
            ) {
                items(state.rows) { row ->
                    ChatBubble(row.mine(), if (row.mine()) "我" else CHAT_ASSISTANT_NAME, row.text(),
                        row.attachments(), !state.busy && recordingControls == null, openAttachment, voice, toggleVoice)
                }
                if (pending != null) {
                    item(key = "待核对") {
                        ChatBubble(true, if (state.sending) "正在发送" else "发送结果待确认", pending.text(),
                            pending.attachments(), !state.busy && recordingControls == null, openAttachment, voice, toggleVoice)
                    }
                }
            }
        }
        if (pending != null && !state.busy) {
            TextButton(onClick = refresh, modifier = Modifier.align(Alignment.End).padding(end = 14.dp)) {
                Text("核对发送结果")
            }
        }
        if (state.staged.isNotEmpty()) {
            Column(Modifier.padding(horizontal = 16.dp).heightIn(max = 152.dp).verticalScroll(rememberScrollState())) {
                state.staged.forEach { item ->
                    Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
                        if (item.mime().startsWith("audio/")) {
                            ChatVoiceControl(item, voice, editing, toggleVoice, Modifier.weight(1f))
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
            draft, onDraftChange, editing, state.staged.isNotEmpty(), state.supportsAttachments, canAdd,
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
        )
        if (recordingControls != null) {
            recordingControls()
        } else if (showAttachments && canAdd) {
            ChatAttachmentTray(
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
}

@Composable
private fun ChatBubble(
    mine: Boolean, sender: String, text: String, attachments: List<ChatAttachment>,
    canOpen: Boolean, openAttachment: (ChatAttachment) -> Unit,
    voice: ChatVoicePlayback, toggleVoice: (ChatAttachment) -> Unit,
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
                        attachments.forEach { item ->
                            if (item.mime().startsWith("audio/")) {
                                ChatVoiceControl(item, voice, canOpen, toggleVoice,
                                    Modifier.widthIn(max = 256.dp).fillMaxWidth().padding(horizontal = 14.dp, vertical = 8.dp))
                                return@forEach
                            }
                            val thumbnail = remember(item.thumbnail()) {
                                if (item.thumbnail().length !in 1..24_000) null else runCatching {
                                    val data = android.util.Base64.decode(item.thumbnail(), android.util.Base64.DEFAULT)
                                    android.graphics.BitmapFactory.decodeByteArray(data, 0, data.size)?.asImageBitmap()
                                }.getOrNull()
                            }
                            Column(
                                modifier = Modifier.clickable(enabled = canOpen, role = Role.Button, onClick = { openAttachment(item) })
                                    .heightIn(min = 48.dp).padding(horizontal = 14.dp, vertical = 10.dp),
                                verticalArrangement = Arrangement.spacedBy(6.dp, Alignment.CenterVertically),
                            ) {
                                if (thumbnail != null) Image(thumbnail, contentDescription = null,
                                    modifier = Modifier.widthIn(max = 180.dp).heightIn(max = 140.dp).clip(RoundedCornerShape(10.dp)),
                                    contentScale = ContentScale.Fit)
                                Text(attachmentLabel(item), color = if (canOpen) colors.primary else colors.onSurfaceVariant,
                                    style = MaterialTheme.typography.labelLarge, maxLines = 2,
                                    overflow = androidx.compose.ui.text.style.TextOverflow.Ellipsis)
                            }
                        }
                    }
                }
            }
        }
    }
}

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
private fun ChatAttachmentTray(pick: (String) -> Unit, record: () -> Unit) {
    Surface(color = MaterialTheme.colorScheme.surfaceContainerLow, modifier = Modifier.fillMaxWidth()) {
        Row(Modifier.padding(horizontal = 16.dp, vertical = 12.dp), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            ChatAttachmentButton("相册", CompanionSymbol.Photo, { pick("image/*") }, Modifier.weight(1f))
            ChatAttachmentButton("文件", CompanionSymbol.File, { pick("*/*") }, Modifier.weight(1f))
            ChatAttachmentButton("录音", CompanionSymbol.Microphone, record, Modifier.weight(1f))
        }
    }
}

@Composable
private fun ChatAttachmentButton(label: String, icon: CompanionSymbol, activate: () -> Unit, modifier: Modifier) {
    FilledTonalButton(onClick = activate, modifier = modifier, contentPadding = PaddingValues(horizontal = 4.dp, vertical = 8.dp)) {
        Column(horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Arrangement.spacedBy(4.dp)) {
            CompanionIcon(icon, MaterialTheme.colorScheme.onSecondaryContainer)
            Text(label, maxLines = 1)
        }
    }
}

private const val MAX_CHAT_LENGTH = 4000

@Composable
private fun ChatComposer(
    draft: String, changeDraft: (String) -> Unit, enabled: Boolean, hasAttachments: Boolean,
    supportsAttachments: Boolean, canAdd: Boolean, attachmentsExpanded: Boolean,
    toggleAttachments: () -> Unit, onInputFocus: () -> Unit, send: () -> Unit,
) {
    val colors = MaterialTheme.colorScheme
    val canSend = enabled && (draft.isNotBlank() || hasAttachments) && (!hasAttachments || supportsAttachments)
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
                onValueChange = { value ->
                    val limit = if (value.length > MAX_CHAT_LENGTH && value[MAX_CHAT_LENGTH - 1].isHighSurrogate())
                        MAX_CHAT_LENGTH - 1 else MAX_CHAT_LENGTH
                    changeDraft(value.take(limit))
                },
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
