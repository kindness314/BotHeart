package org.botheart.companion

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import androidx.compose.foundation.Image
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.produceState
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.unit.dp
import java.io.File
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext

@Composable
internal fun ChatAttachmentPreview(attachment: ChatAttachment, file: File, dismiss: () -> Unit) {
    AlertDialog(
        onDismissRequest = dismiss,
        title = { Text(attachment.name()) },
        text = { ImagePreview(file, attachment.name()) },
        confirmButton = { TextButton(onClick = dismiss) { Text("关闭") } },
    )
}

@Composable
private fun ImagePreview(file: File, name: String) {
    val result by produceState<Result<Bitmap>?>(null, file) {
        value = withContext(Dispatchers.IO) {
            runCatching {
                val options = BitmapFactory.Options().apply { inJustDecodeBounds = true }
                BitmapFactory.decodeFile(file.path, options)
                var sample = 1
                while (maxOf(options.outWidth, options.outHeight) / sample > 1600) sample *= 2
                options.inSampleSize = sample
                options.inJustDecodeBounds = false
                checkNotNull(BitmapFactory.decodeFile(file.path, options))
            }
        }
    }
    val current = result
    val image = current?.getOrNull()
    when {
        current == null -> Text("正在读取图片…")
        image == null -> Text("无法预览此图片。")
        else -> Image(image.asImageBitmap(), contentDescription = name,
            modifier = Modifier.fillMaxWidth().heightIn(max = 440.dp), contentScale = ContentScale.Fit)
    }
}
