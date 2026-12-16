package org.botheart.companion

import android.graphics.BitmapFactory
import android.os.SystemClock
import android.util.Base64
import androidx.compose.foundation.Image
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.unit.dp
import androidx.compose.ui.window.DialogProperties
import androidx.compose.ui.window.SecureFlagPolicy
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject

private class DouyinRecoveryView(val state: String, val image: String = "", val deadline: Long = 0)

private fun readRecovery(connection: ChatConnection, action: String?): DouyinRecoveryView {
    val route = "douyin/recovery"
    val data = if (action == null) connection.call("GET", route, null)
        else connection.call("POST", "$route/$action", JSONObject())
    val state = data.optString("state")
    if (state != "qr") return DouyinRecoveryView(state)
    val image = data.optString("image")
    val seconds = data.optLong("expires_at") - System.currentTimeMillis() / 1000
    return if (image.length in 1..98304 && seconds in 1..120)
        DouyinRecoveryView(state, image, SystemClock.elapsedRealtime() + seconds * 1000)
    else DouyinRecoveryView("expired")
}

@Composable
internal fun CompanionDouyinRecovery(connection: ChatConnection) {
    var shown by remember(connection) { mutableStateOf(false) }
    MonitorRow("抖音续火花登录", "查看服务端登录状态或扫码恢复") {
        RowActionButton(label = "管理", onClick = { shown = true })
    }
    if (shown) DouyinRecoveryDialog(connection) { shown = false }
}

@Composable
private fun DouyinRecoveryDialog(connection: ChatConnection, dismiss: () -> Unit) {
    var view by remember { mutableStateOf(DouyinRecoveryView("loading")) }
    var busy by remember { mutableStateOf(false) }
    var remainingSeconds by remember { mutableIntStateOf(0) }
    val scope = rememberCoroutineScope()
    suspend fun update(action: String?) {
        busy = true
        try {
            view = withContext(Dispatchers.IO) { readRecovery(connection, action) }
        } catch (error: CancellationException) {
            throw error
        } catch (error: ChatConnection.Failure) {
            view = DouyinRecoveryView(when (error.code) {
                401, 403 -> "denied"
                404 -> "unconfigured"
                else -> "unavailable"
            })
        } catch (_: java.io.IOException) {
            view = DouyinRecoveryView("unavailable")
        } catch (_: org.json.JSONException) {
            view = DouyinRecoveryView("unavailable")
        } finally {
            busy = false
        }
    }
    LaunchedEffect(connection) { update(null) }
    val deadline = view.deadline
    LaunchedEffect(deadline) {
        if (deadline > 0) {
            while (true) {
                val left = ((deadline - SystemClock.elapsedRealtime()) / 1000L).toInt()
                if (left <= 0) {
                    remainingSeconds = 0
                    view = DouyinRecoveryView("expired")
                    break
                }
                remainingSeconds = left
                delay(1000L)
            }
        } else {
            remainingSeconds = 0
        }
    }
    val preview = remember(view.image) {
        if (view.image.isEmpty()) null else runCatching {
            val bytes = Base64.decode(view.image, Base64.DEFAULT)
            val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
            BitmapFactory.decodeByteArray(bytes, 0, bytes.size, bounds)
            if (bounds.outWidth !in 1..1024 || bounds.outHeight !in 1..1024) null
            else BitmapFactory.decodeByteArray(bytes, 0, bytes.size)?.asImageBitmap()
        }.getOrNull()
    }
    val state = view.state
    val primary = when (state) {
        "login_required", "expired" -> "获取登录二维码" to "start"
        "qr" -> "已扫码，检查登录" to "poll"
        "checking", "unavailable", "account_mismatch" -> "检查状态" to null
        else -> null
    }
    AlertDialog(
        onDismissRequest = {
            if (state == "qr") {
                Thread { runCatching { readRecovery(connection, "cancel") } }.apply { isDaemon = true }.start()
            }
            dismiss()
        },
        properties = DialogProperties(securePolicy = SecureFlagPolicy.SecureOn),
        title = {
            HideDialogOverlays()
            Text("抖音登录")
        },
        text = {
            Column(
                Modifier.verticalScroll(rememberScrollState()),
                verticalArrangement = Arrangement.spacedBy(10.dp),
            ) {
                if (busy) {
                    Row(horizontalArrangement = Arrangement.spacedBy(10.dp), verticalAlignment = Alignment.CenterVertically) {
                        CircularProgressIndicator(Modifier.size(18.dp), strokeWidth = 2.dp)
                        Text("正在检查…")
                    }
                } else {
                    Text(when (state) {
                        "loading" -> "正在读取登录状态…"
                        "ready" -> "抖音消息页已恢复。不会自动补发消息。"
                        "login_required" -> "服务端的抖音需要重新登录。"
                        "qr" -> if (preview == null) "二维码无法显示，请取消后重试。"
                            else "用另一台已登录抖音的设备扫码并确认。扫码后回到这里检查登录。"
                        "checking" -> "恢复服务正在处理，请稍后检查。"
                        "expired" -> "二维码已失效，请重新获取。"
                        "account_mismatch" -> "登录账号不匹配，请在服务端核对。"
                        "denied" -> "此设备无权恢复抖音登录。"
                        "unconfigured" -> "抖音恢复尚未启用。"
                        else -> "暂时无法确认登录状态，请稍后重试。"
                    })
                }
                if (!busy && preview != null && state == "qr") {
                    Surface(color = Color.White, shape = RoundedCornerShape(12.dp)) {
                        Image(preview, contentDescription = "抖音短时登录二维码", modifier = Modifier.padding(12.dp))
                    }
                    if (remainingSeconds > 0) {
                        Text(
                            "二维码剩余有效期：${remainingSeconds} 秒",
                            style = MaterialTheme.typography.labelMedium,
                            color = MaterialTheme.colorScheme.onSurfaceVariant,
                        )
                    }
                }
            }
        },
        confirmButton = {
            if (primary != null) TextButton(enabled = !busy && (state != "qr" || preview != null), onClick = {
                scope.launch { update(primary.second) }
            }) { Text(primary.first) }
        },
        dismissButton = {
            TextButton(onClick = {
                if (state == "qr") {
                    Thread { runCatching { readRecovery(connection, "cancel") } }.apply { isDaemon = true }.start()
                }
                dismiss()
            }) { Text(if (state == "qr") "取消扫码" else "关闭") }
        },
    )
}
