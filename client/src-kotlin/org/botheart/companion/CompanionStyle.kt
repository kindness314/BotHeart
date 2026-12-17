package org.botheart.companion

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Shapes
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.Typography
import androidx.compose.material3.darkColorScheme
import androidx.compose.material3.lightColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.geometry.CornerRadius
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.StrokeJoin
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp

/**
 * Android 伴侣端单一色彩令牌真相源（Compose 页面与语音助理浮层共用，严格对齐 docs/BOTHEART_UI.md §3.1）。
 */
object CompanionColorTokens {
    // Light
    @JvmField val LIGHT_PRIMARY: Int = 0xFFA5314F.toInt()
    @JvmField val LIGHT_PRIMARY_CONTAINER: Int = 0xFFF9E5EB.toInt()
    @JvmField val LIGHT_ON_PRIMARY_CONTAINER: Int = 0xFF79243E.toInt()
    @JvmField val LIGHT_SECONDARY: Int = 0xFF785963.toInt()
    @JvmField val LIGHT_TERTIARY_AMBER: Int = 0xFF9A5B13.toInt()
    @JvmField val LIGHT_TERTIARY_CONTAINER: Int = 0xFFFAEBD6.toInt()
    @JvmField val LIGHT_ON_TERTIARY_CONTAINER: Int = 0xFF4F2B00.toInt()
    @JvmField val LIGHT_CYAN_ACCENT: Int = 0xFF1F6E7A.toInt()
    @JvmField val LIGHT_BACKGROUND: Int = 0xFFFCFAF7.toInt()
    @JvmField val LIGHT_ON_SURFACE: Int = 0xFF24212A.toInt()
    @JvmField val LIGHT_SURFACE_VARIANT: Int = 0xFFF4ECE8.toInt()
    @JvmField val LIGHT_ON_SURFACE_VARIANT: Int = 0xFF655B63.toInt()
    @JvmField val LIGHT_OUTLINE_VARIANT: Int = 0xFFE9DFDC.toInt()
    @JvmField val LIGHT_ERROR: Int = 0xFFA62C3E.toInt()
    @JvmField val LIGHT_ERROR_CONTAINER: Int = 0xFFFBE7E9.toInt()
    @JvmField val LIGHT_ON_ERROR_CONTAINER: Int = 0xFF811C31.toInt()

    // Dark（对齐 BotHeart 工业暗色基因 + Web --human 玫红双极）
    @JvmField val DARK_PRIMARY: Int = 0xFFE66A86.toInt()
    @JvmField val DARK_ON_PRIMARY: Int = 0xFF3E0B1A.toInt()
    @JvmField val DARK_PRIMARY_CONTAINER: Int = 0xFF591B2E.toInt()
    @JvmField val DARK_ON_PRIMARY_CONTAINER: Int = 0xFFFFD9E2.toInt()
    @JvmField val DARK_SECONDARY_STEEL: Int = 0xFF6AA8E6.toInt()
    @JvmField val DARK_ON_SECONDARY: Int = 0xFF0A2440.toInt()
    @JvmField val DARK_SECONDARY_CONTAINER: Int = 0xFF1A314A.toInt()
    @JvmField val DARK_ON_SECONDARY_CONTAINER: Int = 0xFFD4E8FF.toInt()
    @JvmField val DARK_TERTIARY_AMBER: Int = 0xFFE0A458.toInt()
    @JvmField val DARK_ON_TERTIARY: Int = 0xFF3B2200.toInt()
    @JvmField val DARK_TERTIARY_CONTAINER: Int = 0xFF4D3212.toInt()
    @JvmField val DARK_ON_TERTIARY_CONTAINER: Int = 0xFFFFE1BD.toInt()
    @JvmField val DARK_BACKGROUND: Int = 0xFF121418.toInt()
    @JvmField val DARK_SURFACE: Int = 0xFF1A1D24.toInt()
    @JvmField val DARK_ON_SURFACE: Int = 0xFFECEAE6.toInt()
    @JvmField val DARK_SURFACE_VARIANT: Int = 0xFF222630.toInt()
    @JvmField val DARK_ON_SURFACE_VARIANT: Int = 0xFFA7A3AC.toInt()
    @JvmField val DARK_OUTLINE_VARIANT: Int = 0xFF2A2F3A.toInt()
    @JvmField val DARK_ERROR: Int = 0xFFF27474.toInt()
}

private val LightCompanionColors = lightColorScheme(
    primary = Color(CompanionColorTokens.LIGHT_PRIMARY),
    onPrimary = Color.White,
    primaryContainer = Color(CompanionColorTokens.LIGHT_PRIMARY_CONTAINER),
    onPrimaryContainer = Color(CompanionColorTokens.LIGHT_ON_PRIMARY_CONTAINER),
    secondary = Color(CompanionColorTokens.LIGHT_SECONDARY),
    onSecondary = Color.White,
    secondaryContainer = Color(0xFFF4E9EC),
    onSecondaryContainer = Color(0xFF503841),
    tertiary = Color(CompanionColorTokens.LIGHT_TERTIARY_AMBER),
    onTertiary = Color.White,
    tertiaryContainer = Color(CompanionColorTokens.LIGHT_TERTIARY_CONTAINER),
    onTertiaryContainer = Color(CompanionColorTokens.LIGHT_ON_TERTIARY_CONTAINER),
    background = Color(CompanionColorTokens.LIGHT_BACKGROUND),
    onBackground = Color(CompanionColorTokens.LIGHT_ON_SURFACE),
    surface = Color.White,
    onSurface = Color(CompanionColorTokens.LIGHT_ON_SURFACE),
    surfaceVariant = Color(CompanionColorTokens.LIGHT_SURFACE_VARIANT),
    onSurfaceVariant = Color(CompanionColorTokens.LIGHT_ON_SURFACE_VARIANT),
    surfaceContainerLowest = Color.White,
    surfaceContainerLow = Color(0xFFFBF6F3),
    surfaceContainer = Color(0xFFF5EEEA),
    surfaceContainerHigh = Color(0xFFF0E6E2),
    surfaceContainerHighest = Color(0xFFEBDFDC),
    outline = Color(0xFF83737A),
    outlineVariant = Color(CompanionColorTokens.LIGHT_OUTLINE_VARIANT),
    error = Color(CompanionColorTokens.LIGHT_ERROR),
    onError = Color.White,
    errorContainer = Color(CompanionColorTokens.LIGHT_ERROR_CONTAINER),
    onErrorContainer = Color(CompanionColorTokens.LIGHT_ON_ERROR_CONTAINER),
    scrim = Color(0xFF2D2027),
)

private val DarkCompanionColors = darkColorScheme(
    primary = Color(CompanionColorTokens.DARK_PRIMARY),
    onPrimary = Color(CompanionColorTokens.DARK_ON_PRIMARY),
    primaryContainer = Color(CompanionColorTokens.DARK_PRIMARY_CONTAINER),
    onPrimaryContainer = Color(CompanionColorTokens.DARK_ON_PRIMARY_CONTAINER),
    secondary = Color(CompanionColorTokens.DARK_SECONDARY_STEEL),
    onSecondary = Color(CompanionColorTokens.DARK_ON_SECONDARY),
    secondaryContainer = Color(CompanionColorTokens.DARK_SECONDARY_CONTAINER),
    onSecondaryContainer = Color(CompanionColorTokens.DARK_ON_SECONDARY_CONTAINER),
    tertiary = Color(CompanionColorTokens.DARK_TERTIARY_AMBER),
    onTertiary = Color(CompanionColorTokens.DARK_ON_TERTIARY),
    tertiaryContainer = Color(CompanionColorTokens.DARK_TERTIARY_CONTAINER),
    onTertiaryContainer = Color(CompanionColorTokens.DARK_ON_TERTIARY_CONTAINER),
    background = Color(CompanionColorTokens.DARK_BACKGROUND),
    onBackground = Color(CompanionColorTokens.DARK_ON_SURFACE),
    surface = Color(CompanionColorTokens.DARK_SURFACE),
    onSurface = Color(CompanionColorTokens.DARK_ON_SURFACE),
    surfaceVariant = Color(CompanionColorTokens.DARK_SURFACE_VARIANT),
    onSurfaceVariant = Color(CompanionColorTokens.DARK_ON_SURFACE_VARIANT),
    surfaceContainerLowest = Color(0xFF0F1115),
    surfaceContainerLow = Color(0xFF171A20),
    surfaceContainer = Color(0xFF1D2028),
    surfaceContainerHigh = Color(0xFF252932),
    surfaceContainerHighest = Color(0xFF2E333E),
    outline = Color(0xFF6B6E78),
    outlineVariant = Color(CompanionColorTokens.DARK_OUTLINE_VARIANT),
    error = Color(CompanionColorTokens.DARK_ERROR),
    onError = Color(0xFF4F0914),
    errorContainer = Color(0xFF5C1722),
    onErrorContainer = Color(0xFFFFD9DD),
    scrim = Color(0xFF000000),
)

private val CompanionTypography = Typography(
    displayLarge = TextStyle(fontWeight = FontWeight.Bold, fontSize = 40.sp, lineHeight = 48.sp, fontFeatureSettings = "tnum"),
    displayMedium = TextStyle(fontWeight = FontWeight.Bold, fontSize = 36.sp, lineHeight = 44.sp, fontFeatureSettings = "tnum"),
    displaySmall = TextStyle(fontWeight = FontWeight.SemiBold, fontSize = 32.sp, lineHeight = 40.sp, fontFeatureSettings = "tnum"),
    headlineLarge = TextStyle(fontWeight = FontWeight.Bold, fontSize = 30.sp, lineHeight = 38.sp, fontFeatureSettings = "tnum"),
    headlineMedium = TextStyle(fontWeight = FontWeight.Bold, fontSize = 24.sp, lineHeight = 32.sp, fontFeatureSettings = "tnum"),
    headlineSmall = TextStyle(fontWeight = FontWeight.SemiBold, fontSize = 21.sp, lineHeight = 28.sp, fontFeatureSettings = "tnum"),
    titleLarge = TextStyle(fontWeight = FontWeight.SemiBold, fontSize = 20.sp, lineHeight = 28.sp),
    titleMedium = TextStyle(fontWeight = FontWeight.SemiBold, fontSize = 16.sp, lineHeight = 23.sp),
    titleSmall = TextStyle(fontWeight = FontWeight.Medium, fontSize = 14.sp, lineHeight = 20.sp),
    bodyLarge = TextStyle(fontSize = 16.sp, lineHeight = 24.sp),
    bodyMedium = TextStyle(fontSize = 14.sp, lineHeight = 21.sp),
    bodySmall = TextStyle(fontSize = 13.sp, lineHeight = 19.sp, fontFeatureSettings = "tnum"),
    labelLarge = TextStyle(fontWeight = FontWeight.SemiBold, fontSize = 15.sp, lineHeight = 22.sp, fontFeatureSettings = "tnum"),
    labelMedium = TextStyle(fontWeight = FontWeight.Medium, fontSize = 13.sp, lineHeight = 19.sp, fontFeatureSettings = "tnum"),
    labelSmall = TextStyle(fontWeight = FontWeight.Medium, fontSize = 11.sp, lineHeight = 16.sp, fontFeatureSettings = "tnum"),
)

private val CompanionShapes = Shapes(
    extraSmall = RoundedCornerShape(8.dp),
    small = RoundedCornerShape(12.dp),
    medium = RoundedCornerShape(16.dp),
    large = RoundedCornerShape(24.dp),
    extraLarge = RoundedCornerShape(28.dp),
)

internal val CompanionCardShape = RoundedCornerShape(24.dp)
internal val CompanionActionShape = RoundedCornerShape(12.dp)

@Composable
internal fun RowActionButton(
    label: String,
    onClick: () -> Unit,
    modifier: Modifier = Modifier,
    primary: Boolean = false,
    enabled: Boolean = true,
    danger: Boolean = false,
) {
    val colors = MaterialTheme.colorScheme
    val sizing = modifier.widthIn(min = 96.dp).height(40.dp)
    val padding = PaddingValues(horizontal = 12.dp, vertical = 0.dp)
    if (primary) {
        Button(
            onClick = onClick,
            enabled = enabled,
            modifier = sizing,
            shape = CompanionActionShape,
            contentPadding = padding,
            colors = if (danger) ButtonDefaults.buttonColors(containerColor = colors.error, contentColor = colors.onError)
            else ButtonDefaults.buttonColors(),
        ) {
            Text(label, style = MaterialTheme.typography.labelMedium, maxLines = 1, softWrap = false, overflow = TextOverflow.Ellipsis)
        }
    } else {
        OutlinedButton(
            onClick = onClick,
            enabled = enabled,
            modifier = sizing,
            shape = CompanionActionShape,
            contentPadding = padding,
            border = BorderStroke(1.dp, if (danger && enabled) colors.error.copy(alpha = 0.55f) else colors.outline),
            colors = if (danger) ButtonDefaults.outlinedButtonColors(contentColor = colors.error)
            else ButtonDefaults.outlinedButtonColors(),
        ) {
            Text(label, style = MaterialTheme.typography.labelMedium, maxLines = 1, softWrap = false, overflow = TextOverflow.Ellipsis)
        }
    }
}

@Composable
internal fun FormActionButton(
    label: String,
    onClick: () -> Unit,
    modifier: Modifier = Modifier,
    primary: Boolean = false,
    enabled: Boolean = true,
    danger: Boolean = false,
) {
    val colors = MaterialTheme.colorScheme
    val sizing = modifier.height(48.dp)
    val padding = PaddingValues(horizontal = 14.dp, vertical = 0.dp)
    if (primary) {
        Button(
            onClick = onClick,
            enabled = enabled,
            modifier = sizing,
            shape = CompanionActionShape,
            contentPadding = padding,
            colors = if (danger) ButtonDefaults.buttonColors(containerColor = colors.error, contentColor = colors.onError)
            else ButtonDefaults.buttonColors(),
        ) {
            Text(label, style = MaterialTheme.typography.labelLarge, maxLines = 1, softWrap = false, overflow = TextOverflow.Ellipsis)
        }
    } else {
        OutlinedButton(
            onClick = onClick,
            enabled = enabled,
            modifier = sizing,
            shape = CompanionActionShape,
            contentPadding = padding,
            border = BorderStroke(1.dp, if (danger && enabled) colors.error.copy(alpha = 0.55f) else colors.outline),
            colors = if (danger) ButtonDefaults.outlinedButtonColors(contentColor = colors.error)
            else ButtonDefaults.outlinedButtonColors(),
        ) {
            Text(label, style = MaterialTheme.typography.labelLarge, maxLines = 1, softWrap = false, overflow = TextOverflow.Ellipsis)
        }
    }
}

@Composable
internal fun CompanionTheme(
    darkTheme: Boolean = isSystemInDarkTheme(),
    content: @Composable () -> Unit,
) {
    MaterialTheme(
        colorScheme = if (darkTheme) DarkCompanionColors else LightCompanionColors,
        typography = CompanionTypography,
        shapes = CompanionShapes,
        content = content,
    )
}

@Composable
internal fun CompanionSection(
    title: String,
    modifier: Modifier = Modifier,
    danger: Boolean = false,
    content: @Composable () -> Unit,
) {
    val colors = MaterialTheme.colorScheme
    Column(modifier = modifier, verticalArrangement = Arrangement.spacedBy(8.dp)) {
        Text(
            title,
            modifier = Modifier.padding(start = 4.dp).semantics { heading() },
            style = MaterialTheme.typography.titleMedium,
            color = if (danger) colors.error else colors.onSurface,
        )
        Surface(
            modifier = Modifier.fillMaxWidth(),
            shape = CompanionCardShape,
            color = colors.surface,
            border = BorderStroke(1.dp, if (danger) colors.error.copy(alpha = 0.4f) else colors.outlineVariant),
        ) {
            Column { content() }
        }
    }
}

internal const val CHAT_ASSISTANT_NAME = "心"

@Composable
internal fun ChatAvatar(modifier: Modifier = Modifier) {
    Image(
        painter = painterResource(R.drawable.chat_avatar),
        contentDescription = null,
        modifier = modifier.size(33.dp).clip(CircleShape)
            .border(1.dp, MaterialTheme.colorScheme.outlineVariant, CircleShape),
    )
}

internal enum class CompanionSymbol {
    Menu, More, Chat, Study, Calendar, Bedtime, Settings, Close, Arrow, Send, Stop, Check, Lock, Bell, Pulse, Refresh, Add,
    Today, Photo, File, Microphone,
}

@Composable
internal fun PulseSeal(modifier: Modifier = Modifier, large: Boolean = false) {
    val colors = MaterialTheme.colorScheme
    Box(
        modifier = modifier.size(if (large) 110.dp else 33.dp)
            .background(if (large) colors.surfaceContainerLow else colors.primaryContainer, CircleShape)
            .then(if (large) Modifier.border(1.dp, colors.outlineVariant, CircleShape) else Modifier),
        contentAlignment = Alignment.Center,
    ) {
        if (large) {
            Box(Modifier.size(85.dp).border(1.dp, colors.primaryContainer, CircleShape))
            Box(Modifier.size(64.dp).background(colors.primaryContainer, CircleShape))
        }
        CompanionIcon(CompanionSymbol.Pulse, colors.primary, Modifier.size(if (large) 39.dp else 21.dp))
    }
}

@Composable
internal fun CompanionIcon(symbol: CompanionSymbol, color: Color, modifier: Modifier = Modifier) {
    Canvas(modifier.size(24.dp)) {
        val unit = size.minDimension / 24f
        fun at(x: Float, y: Float) = Offset(x * unit, y * unit)
        val stroke = Stroke(width = 1.75f * unit, cap = StrokeCap.Round, join = StrokeJoin.Round)
        fun line(x1: Float, y1: Float, x2: Float, y2: Float) {
            drawLine(color, at(x1, y1), at(x2, y2), stroke.width, StrokeCap.Round)
        }
        when (symbol) {
            CompanionSymbol.Photo -> {
                drawRoundRect(color, at(3f, 4f), Size(18f * unit, 16f * unit), CornerRadius(2f * unit), style = stroke)
                drawCircle(color, 1.5f * unit, at(8f, 9f))
                line(4f, 17f, 9f, 12f)
                line(9f, 12f, 12f, 15f)
                line(12f, 15f, 16f, 11f)
                line(16f, 11f, 20f, 15f)
            }
            CompanionSymbol.File -> {
                drawRoundRect(color, at(5f, 3f), Size(14f * unit, 18f * unit), CornerRadius(2f * unit), style = stroke)
                line(8f, 9f, 16f, 9f)
                line(8f, 13f, 16f, 13f)
                line(8f, 17f, 14f, 17f)
            }
            CompanionSymbol.Microphone -> {
                drawRoundRect(color, at(9f, 3f), Size(6f * unit, 11f * unit), CornerRadius(3f * unit), style = stroke)
                drawArc(color, 0f, 180f, false, at(6f, 5f), Size(12f * unit, 13f * unit), style = stroke)
                line(12f, 18f, 12f, 21f)
            }
            CompanionSymbol.Menu -> {
                line(4.5f, 7f, 19.5f, 7f)
                line(4.5f, 12f, 16f, 12f)
                line(4.5f, 17f, 12.5f, 17f)
            }
            CompanionSymbol.More -> {
                for (x in listOf(5f, 12f, 19f)) drawCircle(color, 1.4f * unit, at(x, 12f))
            }
            CompanionSymbol.Refresh -> {
                drawArc(color, 32f, 286f, false, at(4.5f, 4.5f), Size(15f * unit, 15f * unit), style = stroke)
                line(19.5f, 5.5f, 19.5f, 10f)
                line(19.5f, 10f, 15f, 10f)
            }
            CompanionSymbol.Chat -> drawPath(Path().apply {
                moveTo(20.5f * unit, 11.5f * unit)
                cubicTo(20.5f * unit, 16f * unit, 16.2f * unit, 19.7f * unit, 11f * unit, 19.1f * unit)
                lineTo(5f * unit, 21f * unit)
                lineTo(6.2f * unit, 17.8f * unit)
                cubicTo(4.4f * unit, 16.5f * unit, 3.5f * unit, 14.3f * unit, 3.5f * unit, 11.5f * unit)
                cubicTo(3.5f * unit, 7.2f * unit, 7f * unit, 4.2f * unit, 12f * unit, 4.2f * unit)
                cubicTo(17f * unit, 4.2f * unit, 20.5f * unit, 7.2f * unit, 20.5f * unit, 11.5f * unit)
                close()
            }, color, style = stroke)
            CompanionSymbol.Study -> {
                drawRoundRect(color, at(4f, 5.5f), Size(16f * unit, 15f * unit), CornerRadius(2.5f * unit), style = stroke)
                line(8f, 3.5f, 8f, 8f)
                line(16f, 3.5f, 16f, 8f)
                line(4.5f, 10f, 19.5f, 10f)
                line(9f, 15f, 11f, 17f)
                line(11f, 17f, 15f, 13f)
            }
            CompanionSymbol.Calendar, CompanionSymbol.Today -> {
                drawRoundRect(color, at(4f, 5.5f), Size(16f * unit, 15f * unit), CornerRadius(2.5f * unit), style = stroke)
                line(8f, 3.5f, 8f, 8f)
                line(16f, 3.5f, 16f, 8f)
                line(4.5f, 10f, 19.5f, 10f)
                if (symbol == CompanionSymbol.Calendar) {
                    for (x in listOf(8f, 12f, 16f)) drawCircle(color, unit, at(x, 15f))
                }
            }
            CompanionSymbol.Bedtime -> drawPath(Path().apply {
                moveTo(20.6f * unit, 14f * unit)
                cubicTo(19.4f * unit, 18.6f * unit, 14.8f * unit, 21.5f * unit, 10.2f * unit, 20.4f * unit)
                cubicTo(5.6f * unit, 19.3f * unit, 2.7f * unit, 14.7f * unit, 3.8f * unit, 10.1f * unit)
                cubicTo(4.5f * unit, 7.2f * unit, 6.6f * unit, 5f * unit, 9.4f * unit, 4.1f * unit)
                cubicTo(8.2f * unit, 7.1f * unit, 8.9f * unit, 10.3f * unit, 11.2f * unit, 12.7f * unit)
                cubicTo(13.7f * unit, 15f * unit, 17.1f * unit, 15.5f * unit, 20.6f * unit, 14f * unit)
                close()
            }, color, style = stroke)
            CompanionSymbol.Settings -> {
                line(4f, 7f, 8f, 7f)
                drawCircle(color, 2f * unit, at(10f, 7f), style = stroke)
                line(12.5f, 7f, 20f, 7f)
                line(4f, 16.5f, 13f, 16.5f)
                drawCircle(color, 2f * unit, at(15f, 16.5f), style = stroke)
                line(17.5f, 16.5f, 20f, 16.5f)
            }
            CompanionSymbol.Add -> {
                line(5f, 12f, 19f, 12f)
                line(12f, 5f, 12f, 19f)
            }
            CompanionSymbol.Close -> {
                line(6f, 6f, 18f, 18f)
                line(18f, 6f, 6f, 18f)
            }
            CompanionSymbol.Arrow -> {
                line(9f, 6f, 15f, 12f)
                line(15f, 12f, 9f, 18f)
            }
            CompanionSymbol.Send -> {
                line(12f, 18.5f, 12f, 5.5f)
                line(12f, 5.5f, 6f, 11.5f)
                line(12f, 5.5f, 18f, 11.5f)
            }
            CompanionSymbol.Stop -> {
                drawRoundRect(color, at(7.5f, 7.5f), Size(9f * unit, 9f * unit), CornerRadius(2f * unit))
            }
            CompanionSymbol.Check -> {
                line(5f, 12f, 10f, 17f)
                line(10f, 17f, 19f, 8f)
            }
            CompanionSymbol.Lock -> {
                drawArc(color, 180f, 180f, false, at(7.5f, 3f), Size(9f * unit, 9f * unit), style = stroke)
                line(7.5f, 7.5f, 7.5f, 10f)
                line(16.5f, 7.5f, 16.5f, 10f)
                drawRoundRect(color, at(5f, 10f), Size(14f * unit, 11f * unit), CornerRadius(2.5f * unit), style = stroke)
                line(12f, 14.5f, 12f, 16.5f)
            }
            CompanionSymbol.Bell -> {
                drawPath(Path().apply {
                    moveTo(4.5f * unit, 17f * unit)
                    lineTo(6.5f * unit, 14.5f * unit)
                    lineTo(6.5f * unit, 9.5f * unit)
                    cubicTo(6.5f * unit, 6.2f * unit, 8.8f * unit, 4.5f * unit, 12f * unit, 4.5f * unit)
                    cubicTo(15.2f * unit, 4.5f * unit, 17.5f * unit, 6.2f * unit, 17.5f * unit, 9.5f * unit)
                    lineTo(17.5f * unit, 14.5f * unit)
                    lineTo(19.5f * unit, 17f * unit)
                    close()
                }, color, style = stroke)
                drawArc(color, 0f, 180f, false, at(10f, 18f), Size(4f * unit, 4f * unit), style = stroke)
            }
            CompanionSymbol.Pulse -> drawPath(Path().apply {
                moveTo(2f * unit, 13f * unit)
                lineTo(7f * unit, 13f * unit)
                lineTo(10f * unit, 6f * unit)
                lineTo(14f * unit, 18f * unit)
                lineTo(17f * unit, 11f * unit)
                lineTo(22f * unit, 11f * unit)
            }, color, style = stroke)
        }
    }
}

@Composable
internal fun HideDialogOverlays() {
    val view = androidx.compose.ui.platform.LocalView.current
    androidx.compose.runtime.SideEffect {
        val window = (view.parent as? androidx.compose.ui.window.DialogWindowProvider)?.window
        runCatching { window?.setHideOverlayWindows(true) }
    }
}
