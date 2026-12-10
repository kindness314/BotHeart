package org.botheart.companion

import android.graphics.BitmapFactory
import android.util.Base64
import androidx.compose.foundation.Image
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import org.json.JSONObject

internal data class YsuLogin(
    val state: String,
    val challengeId: String,
    val image: String,
    val method: String,
) {
    companion object {
        fun read(connection: ChatConnection, id: String? = null, code: String? = null, start: Boolean = false): YsuLogin {
            val data = when {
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
    onSubmit: (String, String) -> Unit,
) {
    val state = login?.state
    val challenge = login?.takeIf { it.state == "captcha" || it.state == "mfa" }
    val detail = when (state) {
        "captcha" -> "请输入教务系统显示的图形验证码。"
        "mfa" -> if (login?.method == "sms") "请输入学校发送到手机的短信验证码。" else "请输入今日校园提供的验证码。"
        "processing" -> "教务系统正在处理本次认证。稍后可查看认证状态。"
        "ready" -> "认证已完成，可以重新读取考试安排。"
        "expired", "stale" -> "这次验证已失效。稍后重试读取考试可发起新一轮。"
        "ip_frozen" -> "教务系统暂时限制了服务端出口，教务查询已暂停。待解封并重新登录后恢复。"
        "failed" -> "本次认证失败。稍后重试，或在服务端重新登录。"
        "unconfigured" -> "服务端尚未启用手机端验证，请先在服务端完成配置。"
        "unavailable" -> "暂时无法读取燕大认证状态。"
        else -> "考试暂时无法读取。若教务系统要求重新登录，可查看认证状态。"
    }
    MonitorRow("燕大认证", detail)
    Column(Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 6.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            if (challenge != null) {
                var code by remember(challenge.challengeId) { mutableStateOf("") }
                if (state == "captcha") {
                    val image = remember(challenge.image) {
                        runCatching {
                            val bytes = Base64.decode(challenge.image, Base64.DEFAULT)
                            val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
                            BitmapFactory.decodeByteArray(bytes, 0, bytes.size, bounds)
                            if (bounds.outWidth !in 1..2048 || bounds.outHeight !in 1..2048) null
                            else BitmapFactory.decodeByteArray(bytes, 0, bytes.size)?.asImageBitmap()
                        }.getOrNull()
                    }
                    if (image != null) {
                        Surface(color = Color.White, shape = RoundedCornerShape(10.dp)) {
                            Image(image, contentDescription = "燕大图形验证码", modifier = Modifier.padding(8.dp))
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
                TextButton(enabled = !busy && code.isNotEmpty(), onClick = {
                    val entered = code
                    code = ""
                    onSubmit(challenge.challengeId, entered)
                }) { Text("提交验证码") }
            } else {
                TextButton(onClick = onRefresh, enabled = !busy) { Text("查看认证状态") }
                if (state == "ip_frozen") {
                    TextButton(onClick = onStart, enabled = !busy) { Text("解封后重新认证") }
                } else {
                    TextButton(onClick = onRetry, enabled = !busy) { Text("重试读取考试") }
                }
            }
    }
}
