package org.botheart.companion

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.input.VisualTransformation
import androidx.compose.ui.unit.dp
import androidx.compose.ui.window.DialogProperties
import androidx.compose.ui.window.SecureFlagPolicy
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject

private class AnyRouterRecoveryView(
    val state: String,
    val message: String = "",
    val quotaText: String = "",
)

private fun callAnyRouter(
    connection: ChatConnection,
    action: String?,
    payload: JSONObject? = null,
): AnyRouterRecoveryView {
    val route = "anyrouter/recovery"
    val data = if (action == null) connection.call("GET", route, null)
    else connection.call("POST", "$route/$action", payload ?: JSONObject())
    val state = data.optString("state").ifEmpty { "unavailable" }
    val message = data.optString("message")
    val quota = data.optString("quota_text")
    return AnyRouterRecoveryView(state, message, quota)
}

@Composable
internal fun CompanionAnyRouterRecovery(connection: ChatConnection) {
    var shown by remember(connection) { mutableStateOf(false) }
    TextButton(onClick = { shown = true }, modifier = Modifier.heightIn(min = 48.dp)) {
        Text("恢复 AnyRouter 登录")
    }
    if (shown) AnyRouterRecoveryDialog(connection) { shown = false }
}

@Composable
private fun AnyRouterRecoveryDialog(connection: ChatConnection, dismiss: () -> Unit) {
    var view by remember { mutableStateOf(AnyRouterRecoveryView("loading")) }
    var busy by remember { mutableStateOf(false) }
    var username by remember { mutableStateOf("") }
    var password by remember { mutableStateOf("") }
    var showPassword by remember { mutableStateOf(false) }
    val scope = rememberCoroutineScope()

    suspend fun runAction(action: String?, payload: JSONObject? = null) {
        busy = true
        try {
            view = withContext(Dispatchers.IO) { callAnyRouter(connection, action, payload) }
            if (action == "login") password = ""
        } catch (error: CancellationException) {
            throw error
        } catch (error: ChatConnection.Failure) {
            if (action == "login") password = ""
            view = AnyRouterRecoveryView(
                when (error.code) {
                    401, 403 -> "denied"
                    404 -> "unconfigured"
                    400 -> "invalid_credentials"
                    else -> "unavailable"
                }
            )
        } catch (_: java.io.IOException) {
            view = AnyRouterRecoveryView("unavailable")
        } catch (_: org.json.JSONException) {
            view = AnyRouterRecoveryView("unavailable")
        } finally {
            busy = false
        }
    }

    LaunchedEffect(connection) { runAction(null) }

    val state = view.state
    val showLoginForm = state == "login_required" || state == "invalid_credentials"
    val statusText = if (busy) "正在处理…" else buildString {
        append(
            when (state) {
                "loading" -> "正在读取 AnyRouter 登录状态…"
                "ready" -> view.message.ifEmpty { "AnyRouter 已登录。" }
                "checked_in" -> view.message.ifEmpty { "今日签到成功。" }
                "already_checked_in" -> view.message.ifEmpty { "今日已签到。" }
                "login_required" -> view.message.ifEmpty { "服务端的 AnyRouter 需要重新登录。可在此输入账号密码远程重登，或在服务端浏览器使用 GitHub / LinuxDO 登录。" }
                "invalid_credentials" -> view.message.ifEmpty { "账号或密码不正确，请检查后重试。" }
                "challenge_required" -> view.message.ifEmpty { "触发站点人机/安全验证，请在服务端浏览器人工完成后刷新状态。" }
                "denied" -> "此设备无权管理 AnyRouter 登录。"
                "unconfigured" -> "AnyRouter 恢复尚未启用。"
                else -> view.message.ifEmpty { "暂时无法确认 AnyRouter 状态，请稍后重试。" }
            }
        )
        if (view.quotaText.isNotEmpty()) {
            append("\n")
            append(view.quotaText)
        }
    }

    AlertDialog(
        onDismissRequest = { if (!busy) { password = ""; dismiss() } },
        properties = DialogProperties(securePolicy = SecureFlagPolicy.SecureOn),
        title = { Text("AnyRouter 登录与签到") },
        text = {
            Column(
                Modifier.verticalScroll(rememberScrollState()),
                verticalArrangement = Arrangement.spacedBy(10.dp),
            ) {
                if (busy) {
                    Row(horizontalArrangement = Arrangement.spacedBy(10.dp), verticalAlignment = Alignment.CenterVertically) {
                        CircularProgressIndicator(Modifier.size(18.dp), strokeWidth = 2.dp)
                        Text("正在处理…")
                    }
                } else {
                    Text(statusText)
                }
                if (showLoginForm) {
                    OutlinedTextField(
                        value = username,
                        onValueChange = { if (it.length <= 128) username = it },
                        enabled = !busy,
                        singleLine = true,
                        label = { Text("用户名或邮箱") },
                        modifier = Modifier.fillMaxWidth(),
                    )
                    OutlinedTextField(
                        value = password,
                        onValueChange = { if (it.length <= 256) password = it },
                        enabled = !busy,
                        singleLine = true,
                        label = { Text("密码（仅直传登录，不保存）") },
                        visualTransformation = if (showPassword) VisualTransformation.None else PasswordVisualTransformation(),
                        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password),
                        trailingIcon = {
                            if (password.isNotEmpty()) {
                                TextButton(onClick = { showPassword = !showPassword }) {
                                    Text(if (showPassword) "隐藏" else "显示")
                                }
                            }
                        },
                        modifier = Modifier.fillMaxWidth(),
                    )
                }
            }
        },
        confirmButton = {
            when {
                showLoginForm -> TextButton(
                    enabled = !busy && username.isNotBlank() && password.isNotEmpty(),
                    onClick = {
                        val body = JSONObject().put("username", username.trim()).put("password", password)
                        scope.launch { runAction("login", body) }
                    },
                ) { Text("远程登录") }
                state == "ready" -> TextButton(
                    enabled = !busy,
                    onClick = { scope.launch { runAction("checkin") } },
                ) { Text("立即签到") }
                state in setOf("challenge_required", "unavailable", "error") -> TextButton(
                    enabled = !busy,
                    onClick = { scope.launch { runAction(null) } },
                ) { Text("刷新状态") }
            }
        },
        dismissButton = {
            TextButton(enabled = !busy, onClick = { password = ""; dismiss() }) {
                Text("关闭")
            }
        },
    )
}
