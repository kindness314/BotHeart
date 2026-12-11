package org.botheart.companion

import android.os.SystemClock
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.gestures.awaitEachGesture
import androidx.compose.foundation.gestures.awaitFirstDown
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.IntrinsicSize
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.input.pointer.PointerEventPass
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.delay

@Composable
internal fun ChatRecordingPanel(
    recording: Boolean,
    start: () -> Boolean,
    finish: (Boolean) -> Unit,
    dismiss: () -> Unit,
) {
    val startRecording by rememberUpdatedState(start)
    val finishRecording by rememberUpdatedState(finish)
    var holding by remember { mutableStateOf(false) }
    var cancelling by remember { mutableStateOf(false) }
    var elapsed by remember { mutableIntStateOf(0) }
    LaunchedEffect(recording) {
        if (recording) {
            val startedAt = SystemClock.elapsedRealtime()
            while (true) {
                elapsed = ((SystemClock.elapsedRealtime() - startedAt) / 1000).toInt()
                delay(100)
            }
        }
    }

    val colors = MaterialTheme.colorScheme
    BackHandler(onBack = dismiss)
    Surface(color = colors.surfaceContainerLow, modifier = Modifier.fillMaxWidth()) {
        Column(
            Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 12.dp),
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.spacedBy(8.dp),
        ) {
            Text(voiceTime(elapsed), style = MaterialTheme.typography.headlineSmall)
            Text(
                when {
                    cancelling -> "松手取消"
                    holding -> "松手保留，上滑取消"
                    recording -> "完成后可试听再发送"
                    else -> "松手后可试听再发送"
                },
                color = if (cancelling) colors.error else colors.onSurfaceVariant,
                style = MaterialTheme.typography.bodyMedium,
            )
            Row(Modifier.height(IntrinsicSize.Min), horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                val buttonSize = Modifier.weight(1f).fillMaxHeight().heightIn(min = 48.dp)
                Button(
                    onClick = {
                        if (recording) finish(!cancelling) else start()
                    },
                    shape = CompanionActionShape,
                    colors = ButtonDefaults.buttonColors(
                        containerColor = if (cancelling) colors.error else colors.primary,
                        contentColor = if (cancelling) colors.onError else colors.onPrimary,
                    ),
                    modifier = buttonSize.pointerInput(Unit) {
                        val cancelDistance = 56.dp.toPx()
                        awaitEachGesture {
                            // Handle touch before the button's click detector. Keyboard and accessibility use onClick.
                            val down = awaitFirstDown(pass = PointerEventPass.Initial)
                            if (!startRecording()) return@awaitEachGesture
                            down.consume()
                            holding = true
                            var keep = false
                            try {
                                while (true) {
                                    val event = awaitPointerEvent(PointerEventPass.Initial)
                                    val change = event.changes.firstOrNull { it.id == down.id } ?: break
                                    if (change.isConsumed) break
                                    cancelling = down.position.y - change.position.y >= cancelDistance
                                    change.consume()
                                    if (!change.pressed) {
                                        keep = !cancelling
                                        break
                                    }
                                }
                            } finally {
                                holding = false
                                cancelling = false
                                finishRecording(keep)
                            }
                        }
                    },
                ) {
                    Text(when {
                        holding -> "正在录音"
                        recording -> "完成录音"
                        else -> "按住录音"
                    }, style = MaterialTheme.typography.titleMedium)
                }
                OutlinedButton(onClick = dismiss, modifier = buttonSize, shape = CompanionActionShape) {
                    Text("取消", style = MaterialTheme.typography.titleMedium)
                }
            }
        }
    }
}
