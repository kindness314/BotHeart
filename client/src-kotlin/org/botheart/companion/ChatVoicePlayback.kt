package org.botheart.companion

import android.media.AudioAttributes
import android.media.MediaMetadataRetriever
import android.media.MediaPlayer
import android.os.Handler
import android.os.Looper
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.widthIn
import androidx.compose.material3.FilledTonalButton
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.produceState
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.unit.dp
import java.io.File
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext

internal class ChatVoicePlayback {
    var selected by mutableStateOf<ChatAttachment?>(null)
        private set
    var playing by mutableStateOf(false)
        private set
    var preparing by mutableStateOf(false)
        private set
    var failed by mutableStateOf(false)
        private set
    var duration by mutableIntStateOf(0)
        private set
    var position by mutableIntStateOf(0)
        private set

    private var player: MediaPlayer? = null
    private var request = 0L
    private val handler = Handler(Looper.getMainLooper())
    private val tick = object : Runnable {
        override fun run() {
            val active = player ?: return
            if (!playing) return
            try {
                position = active.currentPosition
                handler.postDelayed(this, 200L)
            } catch (_: IllegalStateException) {
                fail()
            }
        }
    }

    fun toggle(attachment: ChatAttachment, load: ((File) -> Unit, () -> Unit) -> Unit) {
        val active = player
        if (selected == attachment && active != null && !preparing) {
            try {
                if (playing) {
                    active.pause()
                    position = active.currentPosition
                    playing = false
                    handler.removeCallbacks(tick)
                } else {
                    if (position >= duration) {
                        active.seekTo(0)
                        position = 0
                    }
                    resume(active)
                }
            } catch (_: IllegalStateException) {
                fail()
            }
            return
        }
        stop()
        selected = attachment
        preparing = true
        val expected = request
        load(
            { file -> if (request == expected) prepare(file) },
            { if (request == expected) fail() },
        )
    }

    private fun prepare(file: File) {
        preparing = true
        val active = MediaPlayer()
        player = active
        try {
            active.setAudioAttributes(AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_MEDIA)
                .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build())
            file.inputStream().use { active.setDataSource(it.fd) }
            active.setOnPreparedListener { prepared ->
                if (player === prepared) {
                    preparing = false
                    try {
                        duration = prepared.duration.coerceAtLeast(0)
                        resume(prepared)
                    } catch (_: IllegalStateException) {
                        fail()
                    }
                }
            }
            active.setOnCompletionListener { completed ->
                if (player === completed) {
                    playing = false
                    position = duration
                    handler.removeCallbacks(tick)
                }
            }
            active.setOnErrorListener { errored, _, _ ->
                if (player === errored) fail()
                true
            }
            active.prepareAsync()
        } catch (_: Exception) {
            fail()
        }
    }

    private fun resume(active: MediaPlayer) {
        active.start()
        playing = true
        handler.post(tick)
    }

    private fun release() {
        handler.removeCallbacks(tick)
        playing = false
        preparing = false
        val active = player
        player = null
        active?.release()
    }

    private fun fail() {
        release()
        failed = true
    }

    fun stop() {
        request++
        release()
        selected = null
        failed = false
        position = 0
        duration = 0
    }
}

internal fun voiceTime(seconds: Int): String =
    "${(seconds / 60).toString().padStart(2, '0')}:${(seconds % 60).toString().padStart(2, '0')}"

@Composable
internal fun ChatVoiceControl(
    attachment: ChatAttachment,
    playback: ChatVoicePlayback,
    enabled: Boolean,
    toggle: (ChatAttachment) -> Unit,
    modifier: Modifier = Modifier,
    scope: String? = null,
) {
    val context = LocalContext.current
    val localDuration by produceState(0, scope, attachment.localName()) {
        value = 0
        val file = scope?.let { attachment.localFile(context, it) } ?: return@produceState
        value = withContext(Dispatchers.IO) {
            runCatching {
                MediaMetadataRetriever().use { metadata ->
                    metadata.setDataSource(file.absolutePath)
                    metadata.extractMetadata(MediaMetadataRetriever.METADATA_KEY_DURATION)?.toIntOrNull() ?: 0
                }
            }.getOrDefault(0)
        }
    }
    val selected = playback.selected == attachment
    val duration = if (selected && playback.duration > 0) playback.duration else localDuration
    val position = if (selected) playback.position else 0
    val preparing = selected && playback.preparing
    val playing = selected && playback.playing
    val failed = selected && playback.failed
    Row(modifier, horizontalArrangement = Arrangement.spacedBy(10.dp), verticalAlignment = Alignment.CenterVertically) {
        FilledTonalButton(
            onClick = { toggle(attachment) },
            enabled = enabled && !preparing,
            shape = CompanionActionShape,
            modifier = Modifier.widthIn(min = 68.dp).height(36.dp),
            contentPadding = PaddingValues(horizontal = 12.dp, vertical = 0.dp),
        ) {
            Text(
                when {
                    playing -> "暂停"
                    failed -> "重试"
                    else -> "播放"
                },
                style = MaterialTheme.typography.labelMedium,
                maxLines = 1,
            )
        }
        Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(6.dp)) {
            Text(when {
                failed -> "无法播放语音"
                preparing -> "正在读取语音…"
                duration > 0 -> "${voiceTime(position / 1000)} / ${voiceTime((duration + 999) / 1000)}"
                else -> "语音"
            }, style = MaterialTheme.typography.labelMedium)
            LinearProgressIndicator(
                progress = { if (duration > 0) (position.toFloat() / duration).coerceIn(0f, 1f) else 0f },
                modifier = Modifier.fillMaxWidth(),
            )
        }
    }
}
