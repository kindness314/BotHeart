package org.botheart.companion

import android.Manifest
import android.app.NotificationManager
import android.content.SharedPreferences
import android.content.pm.PackageManager
import androidx.activity.ComponentActivity
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.IntrinsicSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.width
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.runtime.staticCompositionLocalOf
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter

private const val EXAM_REFRESH_INTERVAL_MS = 300_000L

private class StudyUi(val panel: StudyPanel, val activity: ComponentActivity) {
    val store = FocusStore(activity)
    var revision by mutableIntStateOf(0)
}

private class ExamSelection {
    var sending by mutableStateOf(false)
    var error by mutableStateOf<String?>(null)
    var acceptedId by mutableStateOf<String?>(null)
    var exams by mutableStateOf<List<CampusExam>?>(null)
    var refreshing by mutableStateOf(false)
    var refreshFailed by mutableStateOf(false)
    var updatedAt: Long? = null
}

private val LocalStudyUi = staticCompositionLocalOf<StudyUi?> { null }
private val LocalExamSelection = staticCompositionLocalOf<ExamSelection?> { null }
private val LocalSelectExam = staticCompositionLocalOf<(String) -> Unit> { {} }

@Composable
internal fun CompanionStudyBridge(
    activity: ComponentActivity,
    connection: ChatConnection?,
    autoTask: StudyTask?,
    onAutoTaskConsumed: () -> Unit,
    openStudySettings: () -> Unit,
    content: @Composable () -> Unit,
) {
    val ui = remember(activity) { StudyUi(StudyPanel(activity, openStudySettings), activity) }
    val selection = remember(connection) { ExamSelection() }
    val scope = rememberCoroutineScope()
    val consumed by rememberUpdatedState(onAutoTaskConsumed)
    DisposableEffect(ui) {
        ui.panel.observe { ui.revision++ }
        onDispose { ui.panel.close() }
    }
    DisposableEffect(ui, connection) {
        ui.panel.connect(connection)
        onDispose { }
    }
    MonitorOnResume(activity) { ui.panel.refresh() }
    LaunchedEffect(ui, connection, autoTask) {
        if (connection != null && autoTask != null) {
            ui.panel.received(autoTask)
            consumed()
        }
    }
    val selectExam: (String) -> Unit = { id ->
        if (connection != null && !selection.sending) {
            selection.error = null
            if (!FocusService.ready(activity, false)) {
                selection.error = "请先在检测设置中授予使用情况访问并允许提醒通知。"
            } else {
                selection.sending = true
                scope.launch {
                    try {
                        val selected = withContext(Dispatchers.IO) {
                            val body = JSONObject().put("id", id)
                            StudyTask.parse(connection.call("POST", "exams", body).optJSONObject("study"))
                        }
                        when {
                            selected?.pending() == true -> {
                                selection.acceptedId = id
                                ui.panel.acceptedExam(connection, selected)
                            }
                            selected?.status() == "started" -> {
                                selection.error = "该考试的复习任务已启动。"
                                ui.panel.refresh()
                            }
                            else -> selection.error = "考试已无法开启复习检测，请刷新考试列表。"
                        }
                    } catch (cancelled: CancellationException) {
                        throw cancelled
                    } catch (failure: Exception) {
                        selection.error = when ((failure as? ChatConnection.Failure)?.code) {
                            404, 410 -> "该考试已变更，请刷新考试列表。"
                            409 -> "考试状态已变更，或已有复习任务。请查看本机检测或刷新考试列表。"
                            401, 403 -> "请检查 BotHeart 连接及账号权限。"
                            503 -> "校园考试服务暂不可用，请稍后重试。"
                            else -> "暂时无法提交考试，请重试。"
                        }
                        ui.panel.refresh()
                    } finally {
                        selection.sending = false
                    }
                }
            }
        }
    }
    CompositionLocalProvider(
        LocalStudyUi provides ui,
        LocalExamSelection provides selection,
        LocalSelectExam provides selectExam,
        content = content,
    )
    val rev = ui.revision
    if (rev >= 0 && ui.panel.isStartFailedPrompt()) {
        AlertDialog(
            onDismissRequest = { ui.panel.dismissStartFailedPrompt() },
            title = { Text("检测还未开始") },
            text = { Text("请检查使用情况访问、通知权限和考试剩余时间，再开始检测。") },
            confirmButton = {
                TextButton(onClick = {
                    ui.panel.dismissStartFailedPrompt()
                    openStudySettings()
                }) { Text("检测设置") }
            },
            dismissButton = {
                TextButton(onClick = { ui.panel.dismissStartFailedPrompt() }) { Text("稍后") }
            },
        )
    }
}

private data class CampusExam(
    val id: String,
    val subject: String,
    val startsAt: Long?,
    val endsAt: Long?,
)

private fun readExams(connection: ChatConnection): List<CampusExam> {
    val entries = connection.call("GET", "exams", null).getJSONArray("exams")
    return List(entries.length()) { index ->
        val item = entries.getJSONObject(index)
        CampusExam(
            id = item.getString("id").also { require(it.isNotBlank()) },
            subject = item.getString("subject").also { require(it.isNotBlank()) },
            startsAt = item.optLong("starts_at").takeIf { it > 0 },
            endsAt = item.optLong("ends_at").takeIf { it > 0 },
        )
    }.distinctBy(CampusExam::id)
}

@Composable
internal fun CompanionStudyPage(
    activity: ComponentActivity,
    connection: ChatConnection?,
    openStudySettings: () -> Unit,
    openManualMode: () -> Unit,
) {
    val ui = checkNotNull(LocalStudyUi.current)
    val selection = checkNotNull(LocalExamSelection.current)
    var reload by remember { mutableIntStateOf(0) }
    var selectedId by rememberSaveable(connection?.origin()) { mutableStateOf<String?>(null) }
    var now by remember { mutableStateOf(System.currentTimeMillis()) }
    var manualStatus by remember(ui) { mutableStateOf(ui.store.status()) }
    DisposableEffect(ui) {
        val changed = SharedPreferences.OnSharedPreferenceChangeListener { _, name ->
            if (name == FocusStore.MANUAL_STATUS_KEY) manualStatus = ui.store.status()
        }
        ui.store.prefs.registerOnSharedPreferenceChangeListener(changed)
        onDispose { ui.store.prefs.unregisterOnSharedPreferenceChangeListener(changed) }
    }
    val selectExam = LocalSelectExam.current
    val scope = rememberCoroutineScope()
    var login by remember(connection) { mutableStateOf<YsuLogin?>(null) }
    var loginBusy by remember(connection) { mutableStateOf(false) }
    fun updateLogin(id: String? = null, code: String? = null, start: Boolean = false, refreshCaptcha: Boolean = false) {
        if (connection == null || loginBusy) return
        loginBusy = true
        scope.launch {
            try {
                val wasReady = login?.state == "ready"
                login = withContext(Dispatchers.IO) { YsuLogin.read(connection, id, code, start, refreshCaptcha) }
                if (!wasReady && login?.state == "ready") reload++
            } catch (cancelled: CancellationException) {
                throw cancelled
            } catch (_: Exception) {
                login = YsuLogin("unavailable", "", "", "")
            } finally {
                loginBusy = false
            }
        }
    }
    MonitorOnResume(activity) {
        val lastUpdate = selection.updatedAt
        if (connection != null && !selection.refreshing && !loginBusy) {
            if (selection.refreshFailed && login?.state == "processing") {
                updateLogin()
            } else if (lastUpdate != null && !selection.refreshFailed &&
                android.os.SystemClock.elapsedRealtime() - lastUpdate >= EXAM_REFRESH_INTERVAL_MS) {
                reload++
            }
        }
    }
    LaunchedEffect(connection, reload) {
        val lastUpdate = selection.updatedAt
        if (connection != null && (reload > 0 || lastUpdate == null ||
                android.os.SystemClock.elapsedRealtime() - lastUpdate >= EXAM_REFRESH_INTERVAL_MS)) {
            selection.refreshing = true
            selection.refreshFailed = false
            try {
                selection.exams = withContext(Dispatchers.IO) { readExams(connection) }
                login = null
                selection.updatedAt = android.os.SystemClock.elapsedRealtime()
            } catch (cancelled: CancellationException) {
                throw cancelled
            } catch (failure: Exception) {
                if ((failure as? ChatConnection.Failure)?.code in setOf(401, 403)) {
                    selection.exams = null
                    selection.updatedAt = null
                }
                selection.refreshFailed = true
                if ((failure as? ChatConnection.Failure)?.code == 503) updateLogin()
            } finally {
                selection.refreshing = false
            }
        }
    }
    LaunchedEffect(Unit) {
        while (true) {
            now = System.currentTimeMillis()
            delay(15_000)
        }
    }
    LaunchedEffect(selection.acceptedId) {
        if (selection.acceptedId != null) {
            if (selectedId == selection.acceptedId) selectedId = null
            selection.acceptedId = null
        }
    }
    LaunchedEffect(ui, connection) { ui.panel.refresh() }

    val revision = ui.revision
    val exams = selection.exams
    val task = remember(ui, revision) { ui.panel.currentTask() }
    val loadingTask = remember(ui, revision) { ui.panel.isLoading() }
    val reportingTask = remember(ui, revision) { ui.panel.isReporting() }
    val taskUnavailable = remember(ui, revision) { ui.panel.isUnavailable() }
    val studyAcknowledged = ui.store.studyAcknowledged()
    val active = StudyMonitor.activeId(activity) != null && studyAcknowledged
    val localStatus = ui.store.studyStatus()
    val restorable = ui.store.studyEnd() > now && StudyLifecycle.canRestore(localStatus)
    val starting = restorable && (localStatus == FocusStore.PENDING ||
        localStatus == FocusStore.ACTIVE && !studyAcknowledged)
    val canActOnTask = !loadingTask && !reportingTask
    val pending = task != null && task.pending() && task.endsAt() > now
    val startedElsewhere = task?.status() == "started" && task.endsAt() > now
    val manualRunning = manualStatus == FocusStore.ACTIVE || manualStatus == FocusStore.PENDING
    MonitorPage {
        if (manualRunning) {
            MonitorSection("考前模式") {
                MonitorRow("考前检测", if (manualStatus == FocusStore.PENDING) "正在启动检测" else focusTimeRemaining(ui.store.exam(), now)) {
                    RowActionButton(label = "停止", onClick = { FocusService.stopManual(activity) }, danger = true)
                }
            }
        }
        val canStartLearning = !active && !restorable
        val showStudyStatus = active || restorable || pending || startedElsewhere ||
            (connection != null && (loadingTask || taskUnavailable))
        if (showStudyStatus) MonitorSection("本机检测") {
            when {
                active || starting -> {
                    MonitorRow(ui.store.studySubject(), if (active) focusTimeRemaining(ui.store.studyEnd(), now) else "正在启动检测") {
                        RowActionButton(label = "停止", onClick = { StudyMonitor.stop(activity) }, danger = true)
                    }
                }
                restorable -> {
                    val detail = if (localStatus == FocusStore.PERMISSION) "恢复检测前请授予使用情况访问和通知权限。" else "检测已暂停，可以在结束时间前恢复。"
                    MonitorRow(ui.store.studySubject(), detail) {
                        Column(
                            Modifier.width(IntrinsicSize.Max),
                            verticalArrangement = androidx.compose.foundation.layout.Arrangement.spacedBy(8.dp),
                        ) {
                            RowActionButton(label = "恢复检测", onClick = { ui.panel.resumeLocal() }, primary = true, enabled = canActOnTask, modifier = Modifier.fillMaxWidth())
                            RowActionButton(label = "停止", onClick = { StudyMonitor.stop(activity) }, danger = true, modifier = Modifier.fillMaxWidth())
                        }
                    }
                }
                pending && task != null -> {
                    MonitorRow(task.subject(), "待开启 · ${monitorDate(task.endsAt())} 开考") {
                        Column(
                            Modifier.width(IntrinsicSize.Max),
                            verticalArrangement = androidx.compose.foundation.layout.Arrangement.spacedBy(8.dp),
                        ) {
                            RowActionButton(label = "开始检测", onClick = { ui.panel.startCurrent() }, primary = true, enabled = canActOnTask, modifier = Modifier.fillMaxWidth())
                            RowActionButton(label = "取消任务", onClick = { ui.panel.endRemote() }, danger = true, enabled = canActOnTask, modifier = Modifier.fillMaxWidth())
                        }
                    }
                }
                startedElsewhere && task != null -> {
                    MonitorRow(task.subject(), "任务已启动 · 此手机当前未检测") {
                        Column(
                            Modifier.width(IntrinsicSize.Max),
                            verticalArrangement = androidx.compose.foundation.layout.Arrangement.spacedBy(8.dp),
                        ) {
                            RowActionButton(label = "在本机继续", onClick = { ui.panel.startCurrent() }, primary = true, enabled = canActOnTask, modifier = Modifier.fillMaxWidth())
                            RowActionButton(label = "结束任务", onClick = { ui.panel.endRemote() }, danger = true, enabled = canActOnTask, modifier = Modifier.fillMaxWidth())
                        }
                    }
                }
                loadingTask -> MonitorLoading("正在检查复习任务…")
                taskUnavailable -> MonitorRow("无法读取复习任务") {
                    RowActionButton(label = "重试", onClick = { ui.panel.refresh() })
                }
            }
        }
        if (canStartLearning || !manualRunning) {
            MonitorSection("开始专注") {
                if (canStartLearning) LocalLearningRow(activity, ui.store, openStudySettings)
                if (!manualRunning) {
                    if (canStartLearning) MonitorDivider()
                    MonitorRow("考前模式", "设置开考时间和监测应用") {
                        RowActionButton(label = "设置", onClick = openManualMode)
                    }
                }
            }
        }
        MonitorSection("燕山大学考试", titleAction = {
            if (connection != null && exams != null && login?.state != "ip_frozen") {
                ToolbarButton(CompanionSymbol.Refresh, "刷新考试", onClick = {
                    reload++
                    ui.panel.refresh()
                }, enabled = !selection.sending && !selection.refreshing)
            }
        }) {
            if (exams != null && selection.refreshing) MonitorLoading("正在更新考试安排…")
            if (exams != null && selection.refreshFailed) MonitorRow("刷新失败，显示上次读取的考试安排")
            if (connection != null && selection.refreshFailed && login != null) {
                YsuLoginPanel(login, loginBusy, onRefresh = { updateLogin() },
                    onRetry = { reload++ }, onStart = { updateLogin(start = true) },
                    onRefreshCaptcha = { updateLogin(refreshCaptcha = true) },
                    onSubmit = { id, code -> updateLogin(id, code) })
            }
            when {
                connection == null -> MonitorRow("尚未连接", "请在设置中连接 BotHeart 后查看考试。")
                exams == null && !selection.refreshFailed -> MonitorLoading("正在读取考试安排…")
                exams == null && login == null -> MonitorRow("暂时无法读取考试安排") {
                    RowActionButton(label = "重试", onClick = { reload++ })
                }
                exams == null -> Unit
                exams.isEmpty() -> MonitorRow("暂无考试安排")
                else -> {
                    val upcoming = exams.filter { it.startsAt != null && it.startsAt > now }.sortedBy { it.startsAt }
                    val undated = exams.filter { it.startsAt == null }
                    val past = exams.filter { it.startsAt != null && it.startsAt <= now }.sortedByDescending { it.startsAt }
                    ExamGroup("即将开考", upcoming, "暂无即将开考的考试") { exam ->
                        val selected = exam.id == selectedId
                        Column {
                            MonitorRow(
                                exam.subject,
                                examSchedule(exam),
                            ) {
                                RowActionButton(
                                    label = if (selected) "收起" else "选择",
                                    onClick = {
                                        selectedId = if (selected) null else exam.id
                                        selection.error = null
                                    },
                                    enabled = !selection.sending,
                                )
                            }
                            if (selected) {
                                val blocked = active || restorable || pending || startedElsewhere
                                MonitorRow(
                                    when {
                                        selection.sending -> "正在确认考试…"
                                        blocked -> "请先处理本机检测中的任务。"
                                        else -> "检测将在开考时自动结束。"
                                    },
                                    selection.error,
                                ) {
                                    RowActionButton(
                                        label = "开始复习",
                                        onClick = { selectExam(exam.id) },
                                        primary = true,
                                        enabled = !blocked && !selection.sending,
                                    )
                                }
                            }
                        }
                    }
                    ExamGroup("时间待定", undated) { MonitorRow(it.subject, "开考时间待公布") }
                    ExamGroup("往期考试", past) { MonitorRow(it.subject, examSchedule(it)) }
                }
            }
        }
        MonitorSection("设置") {
            StudyInboxRow(activity)
            MonitorDivider()
            MonitorRow("检测设置", "管理权限及复习豁免应用") {
                RowActionButton(label = "管理", onClick = openStudySettings)
            }
        }
    }
}

private fun focusTimeRemaining(endsAt: Long, now: Long): String {
    val minutes = (endsAt - now).coerceAtLeast(0) / 60_000
    return if (minutes == 0L) "剩余不到 1 分钟" else "剩余约 $minutes 分钟"
}

@Composable
private fun ExamGroup(
    title: String,
    exams: List<CampusExam>,
    emptyText: String? = null,
    row: @Composable (CampusExam) -> Unit,
) {
    if (exams.isEmpty() && emptyText == null) return
    MonitorGroupLabel(title)
    if (exams.isEmpty() && emptyText != null) MonitorRow(emptyText)
    exams.forEach { exam ->
        key(exam.id) {
            MonitorDivider()
            row(exam)
        }
    }
}

@Composable
private fun StudyInboxRow(activity: ComponentActivity) {
    var enabled by remember(activity) { mutableStateOf(StudyInboxJob.enabled(activity)) }
    var message by remember { mutableStateOf<String?>(null) }
    val enable = {
        enabled = StudyInboxJob.enable(activity, true)
        message = if (enabled) null else "无法开启 QQ 复习通知，请重试。"
    }
    val request = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        if (granted) enable() else message = "请在系统设置中允许通知后重试。"
    }
    MonitorOnResume(activity) { enabled = StudyInboxJob.enabled(activity) }
    MonitorRow("QQ 复习通知", message ?: "系统定期检查 QQ 私聊中的待开启任务。") {
        Switch(checked = enabled, onCheckedChange = { checked ->
            message = null
            when {
                !checked -> {
                    StudyInboxJob.enable(activity, false)
                    enabled = false
                }
                activity.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED ->
                    requestMonitorNotifications(activity) { request.launch(Manifest.permission.POST_NOTIFICATIONS) }
                !activity.getSystemService(NotificationManager::class.java).areNotificationsEnabled() ->
                    openNotificationSettings(activity)
                else -> enable()
            }
        })
    }
}

private fun examSchedule(exam: CampusExam): String {
    val start = exam.startsAt ?: return "开考时间待公布"
    val end = exam.endsAt ?: return monitorDate(start)
    val zone = ZoneId.systemDefault()
    val startTime = Instant.ofEpochMilli(start).atZone(zone)
    val endTime = Instant.ofEpochMilli(end).atZone(zone)
    val endLabel = if (startTime.toLocalDate() == endTime.toLocalDate()) {
        endTime.format(DateTimeFormatter.ofPattern("HH:mm"))
    } else {
        monitorDate(end)
    }
    return "${monitorDate(start)} – $endLabel"
}
