package org.botheart.companion

import android.app.Activity
import android.content.ContextWrapper
import android.graphics.BitmapFactory
import android.util.Base64
import android.view.WindowManager
import androidx.compose.foundation.Image
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.produceState
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.ImageBitmap
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.withContext
import org.json.JSONObject

internal data class YsuLogin(
    val state: String,
    val challengeId: String,
    val image: String,
    val method: String,
) {
    companion object {
        fun read(
            connection: ChatConnection,
            id: String? = null,
            code: String? = null,
            start: Boolean = false,
            refreshCaptcha: Boolean = false,
        ): YsuLogin {
            val data = when {
                refreshCaptcha -> connection.call("POST", "ysu/login", JSONObject().put("action", "refresh"))
                start -> connection.call("POST", "ysu/login", JSONObject().put("action", "start"))
                id != null -> connection.call("POST", "ysu/login", JSONObject().put("id", id).put("code", code))
                else -> connection.call("GET", "ysu/login", null)
            }
            return YsuLogin(data.getString("state"), data.optString("id"), data.optString("image"), data.optString("method"))
        }
    }
}

@Composable
internal fun YsuLoginPanel(
    login: YsuLogin?,
    busy: Boolean,
    onRefresh: () -> Unit,
    onRetry: () -> Unit,
    onStart: () -> Unit,
    onRefreshCaptcha: () -> Unit = onStart,
    onSubmit: (String, String) -> Unit,
) {
    val state = login?.state
    val challenge = login?.takeIf { it.state == "captcha" || it.state == "mfa" }
    val canStart = state in setOf(null, "idle", "ready", "expired", "stale", "failed", "ip_frozen")
    var processingTimedOut by remember(state) { mutableStateOf(false) }

    // 验证码/MFA 展示期间对当前窗口施加防截屏保护
    val hostContext = LocalContext.current
    DisposableEffect(challenge != null, hostContext) {
        val window = generateSequence(hostContext) { (it as? ContextWrapper)?.baseContext }
            .filterIsInstance<Activity>()
            .firstOrNull()
            ?.window
        if (challenge != null && window != null) {
            window.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        }
        onDispose {
            if (challenge != null && window != null) {
                window.clearFlags(WindowManager.LayoutParams.FLAG_SECURE)
            }
        }
    }

    LaunchedEffect(state) {
        if (state == "processing") {
            processingTimedOut = false
            repeat(15) {
                delay(2_000)
                onRefresh()
            }
            processingTimedOut = true
        }
    }
    val detail = when (state) {
        "captcha" -> "请输入教务系统显示的图形验证码（已开启防截屏保护）。"
        "mfa" -> if (login?.method == "sms") "请输入学校发送到手机的短信验证码（已开启防截屏保护）。" else "请输入今日校园提供的验证码（已开启防截屏保护）。"
        "processing" -> if (processingTimedOut) "教务系统响应超过 30 秒，可点击「刷新状态」或「重新认证」重试。" else "教务系统正在拉取验证信息，稍候将自动刷新…"
        "ready" -> "认证已完成，可以重新读取考试安排。"
        "idle" -> "燕大授权已失效或尚未开始验证，点击下方「重新认证」发起登录。"
        "expired", "stale" -> "这次验证已失效，点击「重新认证」发起新一轮。"
        "ip_frozen" -> "教务系统暂时限制了服务端出口，教务查询已暂停。待解封并重新登录后恢复。"
        "failed" -> "本次认证失败，可点击「重新认证」重试。"
        "unconfigured" -> "服务端尚未启用手机端验证，请先在服务端完成配置。"
        "unavailable" -> "暂时无法读取燕大认证状态。"
        else -> "考试暂时无法读取。若教务系统要求重新登录，可点击「重新认证」。"
    }
    MonitorRow("燕大认证", detail)
    Column(Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 6.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
        if (challenge != null) {
            var code by remember(challenge.challengeId) { mutableStateOf("") }
            if (state == "captcha") {
                val image by produceState<ImageBitmap?>(null, challenge.image) {
                    value = null
                    if (challenge.image.length !in 1..262_144) return@produceState
                    value = withContext(Dispatchers.Default) {
                        runCatching {
                            val bytes = Base64.decode(challenge.image, Base64.DEFAULT)
                            val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
                            BitmapFactory.decodeByteArray(bytes, 0, bytes.size, bounds)
                            if (bounds.outWidth !in 1..2048 || bounds.outHeight !in 1..2048) null
                            else BitmapFactory.decodeByteArray(bytes, 0, bytes.size)?.asImageBitmap()
                        }.getOrNull()
                    }
                }
                image?.let { bmp ->
                    Surface(color = Color.White, shape = RoundedCornerShape(10.dp)) {
                        Image(bmp, contentDescription = "燕大图形验证码", modifier = Modifier.padding(8.dp))
                    }
                }
            }
            OutlinedTextField(
                value = code,
                onValueChange = { value -> if (value.matches(Regex("[A-Za-z0-9]{0,12}"))) code = value },
                label = { Text(if (state == "captcha") "图形验证码" else "验证码") },
                enabled = !busy,
                singleLine = true,
                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Ascii),
                modifier = Modifier.fillMaxWidth(),
            )
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                FormActionButton(
                    label = "提交验证码",
                    onClick = {
                        val entered = code
                        code = ""
                        onSubmit(challenge.challengeId, entered)
                    },
                    enabled = !busy && code.isNotEmpty(),
                    primary = true,
                    modifier = Modifier.weight(1f),
                )
                if (state == "captcha") {
                    FormActionButton(
                        label = "换一张",
                        onClick = onRefreshCaptcha,
                        enabled = !busy,
                        modifier = Modifier.weight(1f),
                    )
                }
            }
        } else {
            if (canStart || (state == "processing" && processingTimedOut)) {
                FormActionButton(
                    label = if (state == "ip_frozen") "解封后重新认证" else "重新认证",
                    onClick = onStart,
                    enabled = !busy,
                    primary = true,
                )
            }
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                FormActionButton(
                    label = "刷新状态",
                    onClick = onRefresh,
                    enabled = !busy,
                    modifier = Modifier.weight(1f),
                )
                FormActionButton(
                    label = "重试读考试",
                    onClick = onRetry,
                    enabled = !busy,
                    modifier = Modifier.weight(1f),
                )
            }
        }
    }
}
