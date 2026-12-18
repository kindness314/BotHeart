package org.botheart.companion

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.media.MediaRecorder
import android.net.Uri
import android.os.Bundle
import android.provider.Settings
import androidx.activity.ComponentActivity
import androidx.activity.SystemBarStyle
import androidx.activity.compose.BackHandler
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.PickVisualMediaRequest
import androidx.activity.result.contract.ActivityResultContracts
import androidx.core.content.FileProvider
import androidx.lifecycle.Lifecycle
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawingPadding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.selection.selectable
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.DrawerValue
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.PlainTooltip
import androidx.compose.material3.ModalDrawerSheet
import androidx.compose.material3.ModalNavigationDrawer
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TooltipBox
import androidx.compose.material3.TooltipDefaults
import androidx.compose.material3.rememberDrawerState
import androidx.compose.material3.rememberTooltipState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.saveable.rememberSaveableStateHolder
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.rotate
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalFocusManager
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.lifecycle.lifecycleScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import java.io.File

class ComposeActivity : ComponentActivity() {
    companion object {
        internal const val SECTION_EXTRA = "monitor_section"
    }

    private lateinit var session: ChatSession
    private var chat by mutableStateOf(CompanionChatState())
    private var draft by mutableStateOf("")
    private var usageRequestPoll: Job? = null
    private var pairCode by mutableStateOf("")
    private var origin by mutableStateOf("")
    private var autoTask by mutableStateOf<StudyTask?>(null)
    private var destination by mutableStateOf(Destination.Chat)
    private var monitorParent = Destination.Chat
    private var directOpen by mutableIntStateOf(0)
    private var usageWeekly by mutableStateOf(false)
    private var usageDate by mutableStateOf<String?>(null)
    private var permissions by mutableStateOf(CompanionPermissions())
    private val chatChanged = Runnable { readSession() }
    private var focusStorePrefs: android.content.SharedPreferences? = null
    private val focusPrefsListener = android.content.SharedPreferences.OnSharedPreferenceChangeListener { _, key ->
        if (key == FocusStore.KEEP_ALIVE_ENABLED_KEY
            || key == FocusStore.KEEP_ALIVE_STATUS_KEY
            || key == FocusStore.HIDE_FROM_RECENTS_KEY
        ) {
            runOnUiThread { readPermissions() }
        }
    }
    private var recordingPanel by mutableStateOf(false)
    private var recording by mutableStateOf(false)
    private var recorder: MediaRecorder? = null
    private var recordingScope: String? = null
    private var recordingFile: File? = null
    private val voice = ChatVoicePlayback()
    private var pickedAttachment: Pair<String, Uri>? = null
    private var pickerScope: String? = null
    private var microphoneScope: String? = null
    private var attachmentPreview by mutableStateOf<Pair<ChatAttachment, File>?>(null)
    private val attachmentPicker = registerForActivityResult(ActivityResultContracts.OpenDocument(), ::receiveAttachment)
    private val photoPicker = registerForActivityResult(ActivityResultContracts.PickVisualMedia(), ::receiveAttachment)
    private val microphonePermission = registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        val owner = microphoneScope
        microphoneScope = null
        if (destination == Destination.Chat && owner != null && owner == session.scope) {
            if (!granted) attachmentNotice("开启麦克风权限后即可录音。")
            else if (session.canStageAttachment()) recordingPanel = true
        }
    }
    private val notificationPermission = registerForActivityResult(ActivityResultContracts.RequestPermission()) {
        FocusService.reconcile(this)
        readPermissions()
        window.decorView.postDelayed({ readPermissions() }, 350L)
    }
    private val wakeWordMicPermission = registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        if (granted) {
            if (!WakeWordService.setEnabled(this, true)) {
                attachmentNotice("系统暂时阻止了语音唤醒服务启动，请重试。")
            }
        } else {
            attachmentNotice("需要麦克风权限才能启用离线唤醒词「小心小心」。")
        }
        readPermissions()
        window.decorView.postDelayed({ if (!isDestroyed && !isFinishing) readPermissions() }, 350L)
    }
    private val contactsPermission = registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        attachmentNotice(if (granted) "已授权通讯录模糊找人。" else "未授予通讯录权限，仍可直接报号码拨号。")
        readPermissions()
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        runCatching { window.setHideOverlayWindows(true) }
        enableEdgeToEdge(
            statusBarStyle = SystemBarStyle.auto(android.graphics.Color.TRANSPARENT, android.graphics.Color.TRANSPARENT),
            navigationBarStyle = SystemBarStyle.auto(android.graphics.Color.TRANSPARENT, android.graphics.Color.TRANSPARENT),
        )
        session = ChatSession.get(this)
        pickerScope = savedInstanceState?.getString("chat_picker_scope")
        microphoneScope = savedInstanceState?.getString("chat_microphone_scope")
        destination = Destination.entries.find { it.name == savedInstanceState?.getString("destination") } ?: Destination.Chat
        usageWeekly = savedInstanceState?.getBoolean("usage_weekly") ?: false
        usageDate = savedInstanceState?.getString("usage_date")
        monitorParent = Destination.entries.find { it.inDrawer && it.name == savedInstanceState?.getString("monitor_parent") }
            ?: Destination.Chat
        readSession()
        FocusService.channels(this)
        readPermissions()
        consumeDestination(intent)
        setContent { CompanionTheme { CompanionShell() } }
    }

    override fun onStart() {
        super.onStart()
        session.setForeground(true)
        session.attach(chatChanged)
        val prefs = FocusStore(this).prefs
        focusStorePrefs = prefs
        prefs.registerOnSharedPreferenceChangeListener(focusPrefsListener)
    }

    override fun onResume() {
        super.onResume()
        MailAlertJob.restore(this)
        UsageReportJob.restore(this)
        UsageReportRequests.restore(this)
        usageRequestPoll?.cancel()
        usageRequestPoll = lifecycleScope.launch(Dispatchers.IO) {
            var tick = 0
            while (isActive) {
                UsageReportRequests.poll(applicationContext)
                if (tick > 0) {
                    runOnUiThread {
                        if (!isDestroyed && !isFinishing && destination == Destination.Chat) {
                            session.refreshIfStale(25_000L)
                        }
                    }
                }
                tick++
                delay(30_000)
            }
        }
        session.refreshIfStale(15_000L)
        FocusService.reconcile(this)
        WakeWordService.startIfReady(this)
        readPermissions()
        window.decorView.postDelayed({ if (!isDestroyed && !isFinishing) readPermissions() }, 350L)
    }

    override fun onPause() {
        usageRequestPoll?.cancel()
        usageRequestPoll = null
        super.onPause()
    }

    override fun onStop() {
        focusStorePrefs?.unregisterOnSharedPreferenceChangeListener(focusPrefsListener)
        focusStorePrefs = null
        attachmentPreview = null
        dismissRecording()
        voice.stop()
        session.setForeground(false)
        session.detach(chatChanged)
        applyRecentsVisibility()
        super.onStop()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        consumeDestination(intent)
        if (destination != Destination.Chat) {
            dismissRecording()
            voice.stop()
        }
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        outState.putString("chat_picker_scope", pickerScope)
        outState.putString("chat_microphone_scope", microphoneScope)
        outState.putString("destination", destination.name)
        outState.putBoolean("usage_weekly", usageWeekly)
        outState.putString("usage_date", usageDate)
        outState.putString("monitor_parent", monitorParent.name)
    }

    private fun consumeDestination(intent: Intent) {
        val action = intent.action
        val section = intent.getStringExtra(SECTION_EXTRA)
        if (action == StudyInboxJob.OPEN_STUDY) intent.action = null
        intent.removeExtra(SECTION_EXTRA)
        when {
            action == StudyInboxJob.OPEN_STUDY || section == "study" -> {
                destination = Destination.Study
                directOpen++
            }
            section == "bedtime" -> {
                monitorParent = Destination.Reminders
                destination = Destination.Bedtime
                directOpen++
            }
            section == "calendar" -> {
                destination = Destination.Calendar
                directOpen++
            }
            section == "chat" -> {
                destination = Destination.Chat
                directOpen++
            }
            section == "usage-daily" || section == "usage-weekly" -> {
                destination = Destination.UsageReports
                usageWeekly = section == "usage-weekly"
                usageDate = intent.getStringExtra("usage_report_date")
                intent.removeExtra("usage_report_date")
                directOpen++
            }
            section == "manual" -> {
                monitorParent = Destination.Study
                destination = Destination.ManualMode
                directOpen++
            }
            section == "" || section == "settings" -> {
                destination = Destination.Settings
                directOpen++
            }
        }
    }

    private fun readSession() {
        if (chat.connection != null && chat.scope != session.scope) {
            attachmentPreview = null
            dismissRecording()
            voice.stop()
        }
        chat = CompanionChatState(
            connection = session.connection,
            scope = session.scope,
            rows = if (chat.rows == session.rows) chat.rows else session.rows.toList(),
            pending = session.pending,
            staged = session.staged,
            supportsAttachments = session.supportsAttachments,
            supportsAttachmentStorage = session.supportsAttachmentStorage,
            supportsVoiceTranscription = session.supportsVoiceTranscription,
            maxTextChars = session.maxTextChars,
            hasOlder = session.nextBefore != null,
            storage = session.storage,
            checking = session.canCheckPending(),
            busy = session.busy,
            sending = session.sending,
            canStop = session.canStopStream,
            streamingText = session.streamingText,
            streamingStatus = session.streamingStatus,
            openingAttachment = session.openingAttachment,
            loadingOlder = session.loadingOlder,
            cachedAt = session.cachedAt,
            restoring = session.restoring,
            credentialUnreadable = session.credentialUnreadable,
            recentNotices = session.recentNotices,
            syncedEmotionLabel = session.syncedEmotionLabel,
            status = session.status.displayChatStatus(),
        )
        draft = session.draft
        pairCode = session.pairCode
        origin = session.pairOrigin
        autoTask = session.studyFromSend
        consumePickedAttachment()
    }

    private fun receiveAttachment(uri: Uri?) {
        val owner = pickerScope
        pickerScope = null
        if (uri == null || owner == null) return
        pickedAttachment = owner to uri
        consumePickedAttachment()
    }

    private fun consumePickedAttachment() {
        val (owner, uri) = pickedAttachment ?: return
        if (!::session.isInitialized || session.busy || session.restoring) return
        pickedAttachment = null
        session.pickAttachment(owner, uri)
    }

    private fun chooseAttachment(mime: String) {
        if (recording || !session.canStageAttachment()) return
        pickerScope = session.scope
        try {
            if (mime == "image/*") {
                photoPicker.launch(PickVisualMediaRequest(ActivityResultContracts.PickVisualMedia.ImageOnly))
            } else {
                attachmentPicker.launch(arrayOf(mime))
            }
        } catch (_: android.content.ActivityNotFoundException) {
            pickerScope = null
            attachmentNotice("设备没有可用的文件选择器。")
        }
    }

    private fun requestRecording() {
        if (recording || !session.canStageAttachment()) return
        voice.stop()
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) recordingPanel = true
        else {
            microphoneScope = session.scope
            microphonePermission.launch(Manifest.permission.RECORD_AUDIO)
        }
    }

    private fun startRecording(): Boolean {
        if (!recordingPanel || recording || !session.canStageAttachment()) return false
        try {
            val owner = session.scope ?: return false
            val file = ChatAttachment.newDraftFile(this, owner, "audio/mp4")
            recordingScope = owner
            recordingFile = file
            val active = MediaRecorder(this)
            recorder = active
            active.setAudioSource(MediaRecorder.AudioSource.MIC)
            active.setOutputFormat(MediaRecorder.OutputFormat.MPEG_4)
            active.setAudioEncoder(MediaRecorder.AudioEncoder.AAC)
            active.setAudioEncodingBitRate(64_000)
            active.setMaxFileSize((ChatAttachment.MAX_BYTES - 64 * 1024).toLong())
            active.setOutputFile(file.absolutePath)
            active.setOnInfoListener { source, what, _ ->
                if (source === recorder && what == MediaRecorder.MEDIA_RECORDER_INFO_MAX_FILESIZE_REACHED) {
                    finishRecording(keep = true)
                }
            }
            active.setOnErrorListener { source, _, _ ->
                if (source === recorder) {
                    finishRecording(keep = false)
                    attachmentNotice("录音中断，请重试。")
                }
            }
            active.prepare()
            active.start()
            recording = true
            return true
        } catch (_: Exception) {
            finishRecording(keep = false)
            attachmentNotice("无法开始录音，请重试。")
            return false
        }
    }

    private fun finishRecording(keep: Boolean) {
        val active = recorder
        val file = recordingFile
        val owner = recordingScope
        recordingScope = null
        recorder = null
        recordingFile = null
        recordingPanel = false
        recording = false
        val completed = try {
            if (keep && active != null) active.stop()
            keep && active != null
        } catch (_: RuntimeException) {
            false
        } finally {
            active?.release()
        }
        if (file == null) return
        if (completed && owner != null && file.length() in 1L..ChatAttachment.MAX_BYTES.toLong()) {
            session.stageAttachment(owner, ChatAttachment("", "语音.m4a", "audio/mp4", file.name))
        } else {
            file.delete()
            if (keep) attachmentNotice("录音太短或无法保存，请重试。")
        }
    }

    private fun dismissRecording() {
        if (recording) finishRecording(keep = false)
        recordingPanel = false
    }

    private fun toggleVoice(attachment: ChatAttachment) {
        voice.toggle(attachment) { opened, onError ->
            session.openAttachment(attachment, opened, onError)
        }
    }

    private fun openAttachment(attachment: ChatAttachment) {
        session.openAttachment(attachment) { file ->
            if (isFinishing || !lifecycle.currentState.isAtLeast(Lifecycle.State.STARTED) || destination != Destination.Chat) {
                return@openAttachment
            }
            val rawMime = attachment.mime().substringBefore(';').trim().lowercase(java.util.Locale.ROOT)
            val normalizedMime = if (rawMime.matches(Regex("^[a-z0-9.+-]+/[a-z0-9.+-]+$"))) rawMime else "application/octet-stream"
            val safeDisplayName = attachment.name()
                .replace(Regex("[/\\\\\\u0000-\\u001F\\u007F]+"), "_")
                .replace("..", "_")
                .trim()
                .ifEmpty { file.name }
                .take(120)
            // 严格安全白名单（替换黑名单）：阻断证书安装(.crt/.cer/.p12/.pfx)、邮件/归档(.eml/.webarchive)、脚本(.mjs)与安装包(.apk)
            val allowedImageMimes = setOf("image/png", "image/jpeg", "image/jpg", "image/webp", "image/gif", "image/bmp")
            val allowedExternalMimes = setOf(
                "application/pdf",
                "text/plain",
                "text/csv",
                "text/markdown",
                "application/msword",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "application/vnd.ms-excel",
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "application/vnd.ms-powerpoint",
                "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                "audio/mpeg",
                "audio/mp4",
                "audio/wav",
                "audio/x-wav",
                "audio/ogg",
                "audio/aac",
                "audio/amr",
                "audio/flac",
                "audio/webm",
            )
            val allowedExts = setOf(
                "png", "jpg", "jpeg", "webp", "gif", "bmp",
                "pdf", "txt", "csv", "md", "markdown",
                "doc", "docx", "xls", "xlsx", "ppt", "pptx",
                "mp3", "m4a", "wav", "ogg", "opus", "aac", "amr", "flac", "webm",
            )
            fun extractExt(name: String): String {
                val stripped = name.trim().trimEnd { it == '.' || it.isWhitespace() }
                val dot = stripped.lastIndexOf('.')
                return if (dot in 0 until stripped.lastIndex) stripped.substring(dot + 1).lowercase(java.util.Locale.ROOT) else ""
            }
            val exts = listOf(attachment.name(), safeDisplayName, file.name)
                .map(::extractExt)
                .filter { it.isNotEmpty() }
            val extAllowed = exts.isEmpty() || exts.all { it in allowedExts }
            if (!extAllowed || (normalizedMime !in allowedImageMimes && normalizedMime !in allowedExternalMimes)) {
                attachmentNotice("出于安全限制，暂不支持直接打开该类型附件。")
                return@openAttachment
            }
            if (normalizedMime in allowedImageMimes) {
                attachmentPreview = attachment to file
                return@openAttachment
            }
            try {
                val uri = FileProvider.getUriForFile(this, "$packageName.chat.files", file, safeDisplayName)
                startActivity(Intent(Intent.ACTION_VIEW).setDataAndType(uri, normalizedMime)
                    .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION))
            } catch (_: android.content.ActivityNotFoundException) {
                attachmentNotice("设备没有可打开此附件的应用。")
            } catch (_: IllegalArgumentException) {
                attachmentNotice("无法打开附件，请重试。")
            }
        }
    }

    private fun attachmentNotice(message: String) {
        android.widget.Toast.makeText(this, message, android.widget.Toast.LENGTH_SHORT).show()
    }

    private fun saveOrigin(value: String): Boolean {
        if (session.busy || session.connection != null || !session.saveOrigin(value)) return false
        origin = session.pairOrigin
        return true
    }

    private fun readPermissions() {
        val store = FocusStore(this)
        val pm = getSystemService(android.os.PowerManager::class.java)
        val batteryUnrestricted = pm?.isIgnoringBatteryOptimizations(packageName) == true
        permissions = CompanionPermissions(
            usage = AndroidUsage(this).allowed(),
            studyNotifications = FocusService.notificationsAllowed(this),
            bedtimeNotifications = FocusService.notificationsAllowed(this, true),
            batteryUnrestricted = batteryUnrestricted,
            keepAliveEnabled = store.keepAliveEnabled(),
            keepAliveLive = FocusService.isKeepAliveLive(),
            keepAliveStatus = store.keepAliveStatus(),
            hideFromRecents = store.hideFromRecents(),
            defaultAssistant = AssistantStatusHelper.isDefaultAssistant(this),
            autoListenOnWake = AssistantStatusHelper.isAutoListenEnabled(this),
            wakeWordEnabled = WakeWordService.isEnabled(this),
            wakeWordLive = WakeWordService.isLive(),
            wakeWordSensitivity = WakeWordService.getSensitivity(this),
            audioSourceMode = AssistantStatusHelper.getAudioSourceMode(this),
            wakeVerifyEnabled = AssistantStatusHelper.isWakeVerifyEnabled(this),
            bargeInEnabled = AssistantStatusHelper.isBargeInEnabled(this),
            chargingScreenOffWake = AssistantStatusHelper.isChargingScreenOffWakeEnabled(this),
            voiceMetricsSummary = VoiceMetrics.formatCompactSummary(this),
            notificationListenerGranted = HeartNotificationListener.isPermissionGranted(this),
            accessibilityConnected = HeartAccessibilityService.isConnected(),
            contactsGranted = checkSelfPermission(Manifest.permission.READ_CONTACTS) == PackageManager.PERMISSION_GRANTED,
        )
        applyRecentsVisibility()
    }

    private fun applyRecentsVisibility() {
        val store = FocusStore(this)
        val shouldHide = store.keepAliveEnabled() && store.hideFromRecents()
        runCatching {
            val am = getSystemService(android.app.ActivityManager::class.java)
            am?.appTasks?.forEach { task -> task.setExcludeFromRecents(shouldHide) }
        }
    }

    private fun toggleHideFromRecents(hide: Boolean) {
        FocusStore(this).setHideFromRecents(hide)
        readPermissions()
    }

    private fun openAssistantSettings() {
        AssistantStatusHelper.openAssistantSettings(this)
    }

    private fun launchAssistantOverlay() {
        AssistantStatusHelper.launchOverlay(this)
    }

    private fun toggleAutoListen(enabled: Boolean) {
        AssistantStatusHelper.setAutoListenEnabled(this, enabled)
        readPermissions()
    }

    private fun toggleWakeWord(enable: Boolean) {
        if (enable) {
            if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
                wakeWordMicPermission.launch(Manifest.permission.RECORD_AUDIO)
                return
            }
            if (!WakeWordService.setEnabled(this, true)) {
                attachmentNotice("无法启动离线唤醒服务，请检查通知与麦克风权限。")
            }
        } else {
            WakeWordService.setEnabled(this, false)
        }
        readPermissions()
        window.decorView.postDelayed({ if (!isDestroyed && !isFinishing) readPermissions() }, 350L)
    }

    private fun cycleWakeWordSensitivity() {
        val next = WakeWordService.cycleSensitivity(this)
        attachmentNotice("唤醒灵敏度已切换为：${WakeWordService.sensitivityLabel(next)}")
        readPermissions()
        window.decorView.postDelayed({ if (!isDestroyed && !isFinishing) readPermissions() }, 350L)
    }

    private fun cycleAudioSourceMode() {
        val next = AssistantStatusHelper.cycleAudioSourceMode(this)
        WakeWordService.reloadIfRunning(this)
        attachmentNotice("收音模式已切换为：${AssistantStatusHelper.audioSourceLabel(next)}")
        readPermissions()
    }

    private fun toggleWakeVerify(enabled: Boolean) {
        AssistantStatusHelper.setWakeVerifyEnabled(this, enabled)
        readPermissions()
    }

    private fun toggleBargeIn(enabled: Boolean) {
        AssistantStatusHelper.setBargeInEnabled(this, enabled)
        readPermissions()
    }

    private fun toggleChargingScreenOffWake(enabled: Boolean) {
        AssistantStatusHelper.setChargingScreenOffWakeEnabled(this, enabled)
        readPermissions()
    }

    private fun resetVoiceMetrics() {
        VoiceMetrics.reset(this)
        attachmentNotice("已清零本机语音统计指标。")
        readPermissions()
    }

    private fun openNotificationListenerSettings() {
        HeartNotificationListener.openSettings(this)
    }

    private fun openAccessibilitySettings() {
        HeartAccessibilityService.openSettings(this)
    }

    private fun requestContactsPermission() {
        if (checkSelfPermission(Manifest.permission.READ_CONTACTS) == PackageManager.PERMISSION_GRANTED) {
            attachmentNotice("通讯录权限已开启。")
            return
        }
        contactsPermission.launch(Manifest.permission.READ_CONTACTS)
    }

    private fun toggleKeepAlive(enable: Boolean) {
        if (enable) {
            if (!FocusService.keepAliveReady(this)) {
                openNotifications()
                attachmentNotice("请先允许 BotHeart 通知权限，再开启后台守护。")
                readPermissions()
                return
            }
            if (!FocusService.enableKeepAlive(this)) {
                attachmentNotice("系统暂时阻止了后台守护启动，请重试。")
            }
        } else {
            FocusService.disableKeepAlive(this)
        }
        readPermissions()
        window.decorView.postDelayed({ if (!isDestroyed && !isFinishing) readPermissions() }, 350L)
    }

    private fun openBatteryOptimization() {
        val pkgUri = android.net.Uri.parse("package:$packageName")
        val requestIntent = Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, pkgUri)
        val fallbackIntent = Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS)
        val pm = getSystemService(android.os.PowerManager::class.java)
        if (pm?.isIgnoringBatteryOptimizations(packageName) == true) {
            openPermissionSettings(this, fallbackIntent, Intent(Settings.ACTION_SETTINGS))
        } else {
            openPermissionSettings(this, requestIntent, fallbackIntent)
        }
    }

    private fun openUsage() {
        openPermissionSettings(
            this,
            Intent(Settings.ACTION_USAGE_ACCESS_SETTINGS, android.net.Uri.fromParts("package", packageName, null)),
            Intent(Settings.ACTION_USAGE_ACCESS_SETTINGS),
        )
    }

    private fun openNotifications() {
        requestMonitorNotifications(this) { notificationPermission.launch(Manifest.permission.POST_NOTIFICATIONS) }
    }

    private fun openManualMode() = openMonitorPage(Destination.ManualMode)

    private fun openStudySettings() = openMonitorPage(Destination.StudySettings)

    private fun openMonitorPage(page: Destination) {
        if (destination.inDrawer) monitorParent = destination
        destination = page
    }

    @Composable
    private fun CompanionShell() {
        val focus = LocalFocusManager.current
        val drawer = rememberDrawerState(DrawerValue.Closed)
        val scope = rememberCoroutineScope()
        val savedPages = rememberSaveableStateHolder()
        var more by rememberSaveable { mutableStateOf(false) }
        var confirmation by rememberSaveable { mutableStateOf<DestructiveAction?>(null) }
        var storageOpen by rememberSaveable(chat.scope) { mutableStateOf(false) }
        var clearStorage by rememberSaveable(chat.scope) { mutableStateOf(false) }
        val task = autoTask
        val onTaskConsumed: () -> Unit = {
            if (session.studyFromSend === task) session.studyFromSend = null
            if (autoTask === task) autoTask = null
        }
        val navigate: (Destination) -> Unit = { selected ->
            attachmentPreview = null
            if (selected != Destination.Chat) {
                dismissRecording()
                voice.stop()
            }
            focus.clearFocus()
            more = false
            destination = selected
        }
        val openSettings = { navigate(Destination.Settings) }
        BackHandler(enabled = drawer.isOpen || destination != Destination.Chat) {
            if (drawer.isOpen) scope.launch { drawer.close() }
            else navigate(if (destination.inDrawer) Destination.Chat else monitorParent)
        }
        LaunchedEffect(directOpen, destination.inDrawer) {
            if (directOpen != 0 || !destination.inDrawer) {
                focus.clearFocus()
                more = false
                confirmation = null
                if (drawer.isOpen) drawer.close()
            }
        }
        Surface(Modifier.fillMaxSize(), color = MaterialTheme.colorScheme.background) {
            CompanionStudyBridge(this, chat.connection, task, onTaskConsumed, ::openStudySettings) {
                ModalNavigationDrawer(
                    drawerState = drawer,
                    scrimColor = MaterialTheme.colorScheme.scrim.copy(alpha = 0.28f),
                    drawerContent = {
                        CompanionDrawer(
                            selected = if (destination.inDrawer) destination else monitorParent,
                            close = { scope.launch { drawer.close() } },
                        ) {
                            navigate(it)
                            scope.launch { drawer.close() }
                        }
                    },
                ) {
                    Column(Modifier.fillMaxSize().safeDrawingPadding()) {
                        CompanionHeader(
                            destination = destination,
                            openDrawer = {
                                focus.clearFocus()
                                scope.launch { drawer.open() }
                            },
                            backToParent = { navigate(monitorParent) },
                            more = more,
                            setMore = { more = it },
                            chat = chat,
                            refresh = session::refresh,
                            settings = openSettings,
                            endCheck = { confirmation = DestructiveAction.EndCheck },
                            manageAttachments = {
                                storageOpen = true
                                session.loadStorage()
                            },
                        )
                        Box(Modifier.fillMaxSize(), contentAlignment = Alignment.TopCenter) {
                            Box(Modifier.widthIn(max = 680.dp).fillMaxSize()) {
                                val page: @Composable () -> Unit = {
                                    when (destination) {
                                        Destination.Chat -> CompanionChatPage(
                                            state = chat,
                                            draft = draft,
                                            onDraftChange = {
                                                session.updateDraft(it)
                                                draft = session.draft
                                            },
                                            send = {
                                                voice.stop()
                                                session.send()
                                            },
                                            stopGenerating = session::stopGenerating,
                                            recordingControls = if (recordingPanel) ({
                                                ChatRecordingPanel(recording, ::startRecording, ::finishRecording, ::dismissRecording)
                                            }) else null,
                                            pickAttachment = ::chooseAttachment,
                                            record = ::requestRecording,
                                            openAttachment = ::openAttachment,
                                            voice = voice,
                                            toggleVoice = ::toggleVoice,
                                            removeAttachment = { attachment ->
                                                if (voice.selected == attachment) voice.stop()
                                                session.removeAttachment(attachment)
                                            },
                                            deleteSentAttachment = { attachment ->
                                                if (voice.selected == attachment) voice.stop()
                                                session.deleteSentAttachment(attachment)
                                            },
                                            pairCode = pairCode,
                                            onPairCodeChange = {
                                                pairCode = it
                                                session.pairCode = it
                                            },
                                            pair = {
                                                focus.clearFocus()
                                                session.pair()
                                            },
                                            openSettings = openSettings,
                                            refresh = session::refresh,
                                            endCheck = { confirmation = DestructiveAction.EndCheck },
                                            loadOlder = session::loadOlder,
                                            retryCredential = session::retryCredential,
                                        )
                                        Destination.Study -> key(directOpen) {
                                            CompanionStudyPage(this@ComposeActivity, chat.connection, ::openStudySettings, ::openManualMode)
                                        }
                                        Destination.Calendar -> CompanionCalendarPage(chat.connection)
                                        Destination.Reminders -> CompanionRemindersPage(
                                            this@ComposeActivity, permissions, ::openUsage,
                                            openBedtime = { openMonitorPage(Destination.Bedtime) },
                                            openMail = { openMonitorPage(Destination.MailAlerts) },
                                        )
                                        Destination.Bedtime -> CompanionBedtimePage(
                                            this@ComposeActivity, permissions, ::openUsage,
                                        )
                                        Destination.MailAlerts -> CompanionMailAlertsPage(
                                            this@ComposeActivity, chat.connection != null, ::openNotifications,
                                        )
                                        Destination.UsageReports -> key(directOpen) {
                                            CompanionUsageReportsPage(
                                                this@ComposeActivity, chat.connection, permissions, usageWeekly, usageDate,
                                                ::openUsage, ::openNotifications,
                                            )
                                        }
                                        Destination.Extensions -> CompanionExtensionsPage(
                                            connection = chat.connection,
                                            openSettings = openSettings,
                                        )
                                        Destination.Settings -> CompanionSettingsPage(
                                            state = chat,
                                            origin = origin,
                                            permissions = permissions,
                                            saveOrigin = ::saveOrigin,
                                            openUsage = ::openUsage,
                                            openNotifications = ::openNotifications,
                                            toggleKeepAlive = ::toggleKeepAlive,
                                            toggleHideFromRecents = ::toggleHideFromRecents,
                                            openBatteryOptimization = ::openBatteryOptimization,
                                            openAssistantSettings = ::openAssistantSettings,
                                            launchAssistantOverlay = ::launchAssistantOverlay,
                                            toggleAutoListen = ::toggleAutoListen,
                                            toggleWakeWord = ::toggleWakeWord,
                                            cycleWakeWordSensitivity = ::cycleWakeWordSensitivity,
                                            cycleAudioSourceMode = ::cycleAudioSourceMode,
                                            toggleWakeVerify = ::toggleWakeVerify,
                                            toggleBargeIn = ::toggleBargeIn,
                                            toggleChargingScreenOffWake = ::toggleChargingScreenOffWake,
                                            resetVoiceMetrics = ::resetVoiceMetrics,
                                            openNotificationListenerSettings = ::openNotificationListenerSettings,
                                            openAccessibilitySettings = ::openAccessibilitySettings,
                                            requestContactsPermission = ::requestContactsPermission,
                                            revoke = { confirmation = DestructiveAction.Revoke },
                                            endCheck = { confirmation = DestructiveAction.EndCheck },
                                            goToChat = { navigate(Destination.Chat) },
                                        )
                                        Destination.ManualMode -> CompanionManualModePage(
                                            this@ComposeActivity, permissions, ::openUsage, ::openNotifications,
                                        )
                                        Destination.StudySettings -> CompanionStudySettingsPage(
                                            this@ComposeActivity, permissions, ::openUsage, ::openNotifications,
                                        )
                                    }
                                }
                                if (destination.inDrawer) savedPages.SaveableStateProvider(destination.name, page)
                                else page()
                            }
                        }
                    }
                }
            }
        }
        attachmentPreview?.let { (attachment, file) ->
            ChatAttachmentPreview(attachment, file) { attachmentPreview = null }
        }
        if (storageOpen && chat.scope != null && chat.supportsAttachmentStorage) {
            ChatAttachmentStorageDialog(
                usage = chat.storage,
                busy = chat.busy,
                status = chat.status,
                confirming = clearStorage,
                dismiss = { if (clearStorage) clearStorage = false else storageOpen = false },
                refresh = session::loadStorage,
                clear = {
                    if (!clearStorage) clearStorage = true
                    else {
                        clearStorage = false
                        voice.stop()
                        session.clearSentAttachments()
                    }
                },
            )
        }
        confirmation?.let { action ->
            CompanionDestructiveDialog(
                action = action,
                enabled = !chat.busy && when (action) {
                    DestructiveAction.Revoke -> chat.connection != null
                    DestructiveAction.EndCheck -> chat.pending != null
                },
                dismiss = { confirmation = null },
                confirm = {
                    confirmation = null
                    when (action) {
                        DestructiveAction.Revoke -> session.revoke()
                        DestructiveAction.EndCheck -> session.dismissPending()
                    }
                },
            )
        }
    }
}

private enum class Destination(val label: String, val symbol: CompanionSymbol, val inDrawer: Boolean = true) {
    Chat("聊天", CompanionSymbol.Chat),
    Calendar("日历", CompanionSymbol.Calendar),
    Study("专注", CompanionSymbol.Study),
    Reminders("提醒", CompanionSymbol.Bell),
    UsageReports("用机报告", CompanionSymbol.Study),
    Extensions("功能中心", CompanionSymbol.Pulse),
    Settings("连接设置", CompanionSymbol.Settings),
    Bedtime("睡觉提醒", CompanionSymbol.Bedtime, inDrawer = false),
    MailAlerts("163 新邮件", CompanionSymbol.Bell, inDrawer = false),
    ManualMode("考前模式", CompanionSymbol.Study, inDrawer = false),
    StudySettings("检测设置", CompanionSymbol.Settings, inDrawer = false),
}

@Composable
private fun CompanionHeader(
    destination: Destination,
    openDrawer: () -> Unit,
    backToParent: () -> Unit,
    more: Boolean,
    setMore: (Boolean) -> Unit,
    chat: CompanionChatState,
    refresh: () -> Unit,
    settings: () -> Unit,
    endCheck: () -> Unit,
    manageAttachments: () -> Unit,
) {
    val colors = MaterialTheme.colorScheme
    Box(Modifier.fillMaxWidth().height(48.dp), contentAlignment = Alignment.Center) {
        Box(Modifier.widthIn(max = 680.dp).fillMaxWidth().padding(horizontal = 16.dp)) {
            if (destination.inDrawer) {
                ToolbarButton(CompanionSymbol.Menu, "打开菜单", openDrawer, Modifier.align(Alignment.CenterStart))
            } else {
                ToolbarButton(CompanionSymbol.Arrow, "返回", backToParent, Modifier.align(Alignment.CenterStart), rotation = 180f)
            }
            val titleInset = if (destination == Destination.Chat && chat.connection != null) 96.dp else 52.dp
            Row(
                modifier = Modifier.align(Alignment.Center).padding(horizontal = titleInset),
                horizontalArrangement = Arrangement.spacedBy(9.dp),
                verticalAlignment = Alignment.CenterVertically,
            ) {
                if (destination == Destination.Chat) ChatAvatar()
                Text(
                    text = if (destination == Destination.Chat) CHAT_ASSISTANT_NAME else destination.label,
                    style = MaterialTheme.typography.titleLarge,
                    fontWeight = FontWeight.Bold,
                    color = colors.onSurface,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis,
                    modifier = Modifier.semantics { heading() },
                )
            }
            if (destination == Destination.Chat) {
                Box(Modifier.align(Alignment.CenterEnd)) {
                    Row {
                        if (chat.connection != null) {
                            ToolbarButton(CompanionSymbol.Refresh, "刷新对话", refresh, enabled = !chat.busy)
                        }
                        ToolbarButton(CompanionSymbol.More, "更多操作", { setMore(true) })
                    }
                    DropdownMenu(expanded = more, onDismissRequest = { setMore(false) }) {
                        DropdownMenuItem(text = { Text("连接设置") }, onClick = { setMore(false); settings() })
                        if (chat.supportsAttachmentStorage) {
                            DropdownMenuItem(
                                text = { Text("附件存储") },
                                enabled = !chat.busy,
                                onClick = { setMore(false); manageAttachments() },
                            )
                        }
                        if (chat.pending != null) {
                            DropdownMenuItem(
                                text = { Text("结束核对") },
                                enabled = !chat.busy,
                                onClick = { setMore(false); endCheck() },
                            )
                        }
                    }
                }
            }
        }
    }
    HorizontalDivider(color = colors.outlineVariant)
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
internal fun ToolbarButton(
    symbol: CompanionSymbol,
    description: String,
    onClick: () -> Unit,
    modifier: Modifier = Modifier,
    enabled: Boolean = true,
    rotation: Float = 0f,
) {
    val colors = MaterialTheme.colorScheme
    TooltipBox(
        positionProvider = TooltipDefaults.rememberPlainTooltipPositionProvider(),
        tooltip = { PlainTooltip { Text(description) } },
        state = rememberTooltipState(),
        modifier = modifier,
    ) {
        IconButton(onClick = onClick, enabled = enabled, modifier = Modifier.size(48.dp).semantics { contentDescription = description }) {
            Surface(
                modifier = Modifier.size(40.dp),
                shape = RoundedCornerShape(14.dp),
                color = colors.surface,
                border = BorderStroke(1.dp, colors.outlineVariant),
            ) {
                Box(contentAlignment = Alignment.Center) {
                    val tint = if (enabled) colors.onSurfaceVariant else colors.onSurfaceVariant.copy(alpha = 0.38f)
                    CompanionIcon(symbol, tint, Modifier.size(21.dp).rotate(rotation))
                }
            }
        }
    }
}

@Composable
private fun CompanionDrawer(
    selected: Destination,
    close: () -> Unit,
    select: (Destination) -> Unit,
) {
    val colors = MaterialTheme.colorScheme
    ModalDrawerSheet(
        modifier = Modifier.widthIn(max = 352.dp).fillMaxWidth(0.90f),
        drawerShape = RoundedCornerShape(topEnd = 30.dp, bottomEnd = 30.dp),
        drawerContainerColor = colors.background,
        drawerTonalElevation = 0.dp,
    ) {
        Column(
            Modifier.fillMaxWidth().verticalScroll(rememberScrollState()).padding(horizontal = 19.dp, vertical = 19.dp),
            verticalArrangement = Arrangement.spacedBy(8.dp),
        ) {
            Row(Modifier.fillMaxWidth().padding(start = 5.dp), verticalAlignment = Alignment.CenterVertically) {
                PulseSeal(Modifier.size(46.dp))
                Text(
                    "BotHeart",
                    modifier = Modifier.weight(1f).padding(start = 12.dp).semantics { heading() },
                    style = MaterialTheme.typography.titleLarge,
                    fontWeight = FontWeight.Bold,
                    color = colors.onSurface,
                )
                ToolbarButton(CompanionSymbol.Close, "关闭菜单", close)
            }
            Spacer(Modifier.height(5.dp))
            HorizontalDivider(color = colors.outlineVariant)
            Spacer(Modifier.height(5.dp))
            for (section in Destination.entries.filter { it.inDrawer }) {
                if (section == Destination.Settings) {
                    Spacer(Modifier.height(5.dp))
                    HorizontalDivider(color = colors.outlineVariant)
                }
                val active = section == selected
                val iconColor = if (active) colors.primary else colors.onSurfaceVariant
                val shape = RoundedCornerShape(16.dp)
                Row(
                    modifier = Modifier.fillMaxWidth().heightIn(min = 54.dp).clip(shape)
                        .background(if (active) colors.primaryContainer else Color.Transparent)
                        .selectable(selected = active, onClick = { select(section) }, role = Role.Tab)
                        .padding(horizontal = 14.dp, vertical = 10.dp),
                    horizontalArrangement = Arrangement.spacedBy(13.dp),
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    CompanionIcon(section.symbol, iconColor, Modifier.size(22.dp))
                    Text(
                        text = section.label,
                        modifier = Modifier.weight(1f),
                        style = MaterialTheme.typography.titleMedium,
                        color = if (active) colors.onPrimaryContainer else colors.onSurface,
                    )
                    if (active) CompanionIcon(CompanionSymbol.Check, iconColor, Modifier.size(18.dp))
                }
            }
        }
    }
}

private fun String.displayChatStatus(): String =
    if (this == "已配对 · BotHeart 私聊") "" else replace("App 不执行", "本应用不执行")
