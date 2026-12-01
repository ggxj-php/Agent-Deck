package com.agentdeck.app.ui.components

import androidx.compose.animation.core.FastOutSlowInEasing
import androidx.compose.animation.core.LinearEasing
import androidx.compose.animation.core.RepeatMode
import androidx.compose.animation.core.animateFloat
import androidx.compose.animation.core.infiniteRepeatable
import androidx.compose.animation.core.rememberInfiniteTransition
import androidx.compose.animation.core.tween
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.aspectRatio
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.BrokenImage
import androidx.compose.material.icons.rounded.InsertPhoto
import androidx.compose.material3.Icon
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.geometry.isSpecified
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Shape
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalConfiguration
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import coil.compose.AsyncImagePainter
import coil.compose.rememberAsyncImagePainter
import coil.request.CachePolicy
import coil.request.ImageRequest
import com.agentdeck.app.ui.theme.DeckPalette
import com.agentdeck.app.ui.theme.LocalPalette
import kotlin.math.roundToInt

/**
 * 图片加载中的骨架占位。
 *
 * 配色全部从 [LocalPalette] 取——也就是当前身份卡（人设）那套派生色，
 * 换角色卡时占位会跟着变，不会突然冒出一块跟主题无关的灰。
 *
 * 层次（自下而上）：
 * 1. `pinkMist -> bg` 的柔和斜渐变，跟气泡/页面底色同一色系；
 * 2. 一条扫光带，用 accent 的 9% 透明度，只画不重组（在 draw 阶段读动画值）；
 * 3. 居中的圆形托底 + 图片图标，图标做呼吸（alpha 只在 draw 阶段变）。
 */
@Composable
fun ImageLoadingPlaceholder(
    modifier: Modifier = Modifier,
    palette: DeckPalette = LocalPalette.current,
    label: String? = null,
    shape: Shape = RoundedCornerShape(10.dp),
    iconSize: Dp = 20.dp,
) {
    val transition = rememberInfiniteTransition(label = "image-skeleton")

    // 扫光：0 → 1 线性循环，1.6s 一个来回
    val sweep = transition.animateFloat(
        initialValue = 0f,
        targetValue = 1f,
        animationSpec = infiniteRepeatable(
            animation = tween(durationMillis = 1600, easing = LinearEasing),
            repeatMode = RepeatMode.Restart,
        ),
        label = "sweep",
    )
    // 呼吸：图标忽明忽暗，节奏比扫光快一点，看起来是「在等」而不是「卡住了」
    val pulse = transition.animateFloat(
        initialValue = 0.30f,
        targetValue = 0.62f,
        animationSpec = infiniteRepeatable(
            animation = tween(durationMillis = 900, easing = FastOutSlowInEasing),
            repeatMode = RepeatMode.Reverse,
        ),
        label = "pulse",
    )

    Box(
        modifier = modifier
            .clip(shape)
            .background(Brush.linearGradient(listOf(palette.pinkMist, palette.bg))),
        contentAlignment = Alignment.Center,
    ) {
        // 扫光层：drawBehind 里读动画值 → 只触发重绘，不触发重组
        Box(
            modifier = Modifier
                .matchParentSize()
                .drawBehind {
                    val w = size.width
                    val band = w * 0.62f
                    val left = -band + (w + band * 2f) * sweep.value
                    drawRect(
                        brush = Brush.linearGradient(
                            colors = listOf(
                                Color.Transparent,
                                palette.accent.copy(alpha = 0.10f),
                                Color.Transparent,
                            ),
                            start = Offset(left, 0f),
                            end = Offset(left + band, size.height),
                        ),
                    )
                },
        )

        Column(horizontalAlignment = Alignment.CenterHorizontally) {
            Box(
                modifier = Modifier
                    .size(iconSize * 1.9f)
                    .clip(CircleShape)
                    .background(Color.White.copy(alpha = 0.72f)),
                contentAlignment = Alignment.Center,
            ) {
                Icon(
                    imageVector = Icons.Rounded.InsertPhoto,
                    contentDescription = null,
                    tint = palette.accent,
                    modifier = Modifier
                        .size(iconSize)
                        .graphicsLayer { alpha = pulse.value },
                )
            }
            if (label != null) {
                Spacer(Modifier.height(7.dp))
                Text(
                    text = label,
                    fontSize = 11.sp,
                    color = palette.inkSoft.copy(alpha = 0.9f),
                )
            }
        }
    }
}

/** 加载失败的静态占位：不再扫光，避免「明明挂了还在假装加载」。 */
@Composable
fun ImageUnavailablePlaceholder(
    modifier: Modifier = Modifier,
    palette: DeckPalette = LocalPalette.current,
    label: String = "图片加载失败",
    shape: Shape = RoundedCornerShape(10.dp),
) {
    Box(
        modifier = modifier
            .clip(shape)
            .background(palette.softFill),
        contentAlignment = Alignment.Center,
    ) {
        Column(horizontalAlignment = Alignment.CenterHorizontally) {
            Icon(
                imageVector = Icons.Rounded.BrokenImage,
                contentDescription = null,
                tint = palette.inkSoft.copy(alpha = 0.7f),
                modifier = Modifier.size(19.dp),
            )
            Spacer(Modifier.height(6.dp))
            Text(text = label, fontSize = 11.sp, color = palette.inkSoft)
        }
    }
}

/**
 * 带骨架占位的异步图片。
 *
 * 为什么不用 `AsyncImage` 的 `placeholder` 参数：那个只收 `Painter`，画不了扫光这种
 * 组合动画。这里用 `rememberAsyncImagePainter` 自己读 state，加载中/失败时把占位
 * 铺在图片位置，成功后再换成图片本体。
 *
 * @param placeholderAspectRatio 加载中的占位按这个比例撑满宽度（图片还没解码，没有
 *   intrinsic size，不给比例会塌成 0 高度——那才是「一片空白」的由来）。传 null 表示
 *   由调用方的 modifier 决定高度。
 * @param maxHeight 长图内联显示的高度上限。超出就按宽度铺满、顶部对齐裁掉下半截，
 *   底部压一条渐隐提示（[longImageHint]）。不设上限的话，1:6 的长图会把整屏顶满；
 *   设成 460dp 再用 Fit 塞进去，长图就会被缩成一条，糊到看不清字——两头都不对。
 * @param longImageHint 被裁掉时底部显示的提示语，null 表示不提示。
 */
@Composable
fun DeckAsyncImage(
    model: Any?,
    contentDescription: String?,
    modifier: Modifier = Modifier,
    contentScale: ContentScale = ContentScale.FillWidth,
    shape: Shape = RoundedCornerShape(10.dp),
    placeholderAspectRatio: Float? = 3f / 2f,
    placeholderLabel: String? = null,
    errorLabel: String = "图片加载失败",
    maxHeight: Dp? = null,
    longImageHint: String? = null,
    onError: (() -> Unit)? = null,
    onClick: (() -> Unit)? = null,
) {
    val painter = rememberAsyncImagePainter(model)
    val state = painter.state
    val busy = state is AsyncImagePainter.State.Empty || state is AsyncImagePainter.State.Loading
    val failed = state is AsyncImagePainter.State.Error

    LaunchedEffect(state) {
        if (state is AsyncImagePainter.State.Error) onError?.invoke()
    }

    // 点击区跟图片一起裁圆角，水波纹不会露出直角
    val outer = if (onClick != null) {
        modifier.clip(shape).clickable { onClick() }
    } else {
        modifier
    }
    val slot = Modifier.fillMaxWidth().let {
        if (placeholderAspectRatio != null) it.aspectRatio(placeholderAspectRatio) else it
    }

    Box(modifier = outer, contentAlignment = Alignment.Center) {
        when {
            busy -> ImageLoadingPlaceholder(
                modifier = slot,
                label = placeholderLabel,
                shape = shape,
            )

            failed -> ImageUnavailablePlaceholder(
                modifier = slot,
                label = errorLabel,
                shape = shape,
            )

            else -> BoxWithConstraints(modifier = Modifier.fillMaxWidth()) {
                // 注意：intrinsicSize 为 Size.Unspecified 时，读 .width/.height 不是得到 NaN，
                // 而是直接抛 IllegalStateException("Size is unspecified")（见 Compose 的
                // Size.getWidth-impl）。这里必须先 isSpecified 兜一层——否则「state 已是
                // Success、但 drawable 还没有固有尺寸」的那一帧就会闪退。1.18.4 起真机上
                // 反复出现的那个崩溃就是这一行，栈里全是 R8 混淆名，之前一直没认出来。
                val intrinsic = painter.intrinsicSize
                val ratio = safeAspectRatio(intrinsic)
                val naturalHeight = ratio?.let { maxWidth / it }
                val cropped = maxHeight != null && naturalHeight != null && naturalHeight > maxHeight
                val limit = maxHeight
                val unknownSize = ratio == null

                Box(
                    modifier = Modifier
                        .fillMaxWidth()
                        .then(if (cropped && limit != null) Modifier.height(limit) else Modifier)
                        // 尺寸完全不可知时退回占位比例占住版面，别让这块塌成 0 高度
                        .then(
                            if (unknownSize && placeholderAspectRatio != null) {
                                Modifier.aspectRatio(placeholderAspectRatio)
                            } else {
                                Modifier
                            },
                        ),
                ) {
                    Image(
                        painter = painter,
                        contentDescription = contentDescription,
                        // 裁切时 Width 铺满、顶部对齐：先看到图的开头，而不是被裁成中间一段
                        contentScale = if (cropped) ContentScale.FillWidth else contentScale,
                        alignment = if (cropped) Alignment.TopCenter else Alignment.Center,
                        modifier = Modifier
                            .fillMaxWidth()
                            .then(if (cropped && limit != null) Modifier.height(limit) else Modifier),
                    )
                    if (cropped && longImageHint != null) {
                        Row(
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.Center,
                            modifier = Modifier
                                .align(Alignment.BottomCenter)
                                .fillMaxWidth()
                                .background(
                                    Brush.verticalGradient(
                                        listOf(Color.Transparent, Color.Black.copy(alpha = 0.45f)),
                                    ),
                                )
                                .padding(horizontal = 10.dp, vertical = 7.dp),
                        ) {
                            Text(text = longImageHint, color = Color.White, fontSize = 11.sp)
                        }
                    }
                }
            }
        }
    }
}

/**
 * 从 painter 的固有尺寸里安全地算宽高比。
 *
 * `Size.Unspecified` 的 `width`/`height` getter 是**抛异常**的（不是返回 NaN），
 * 所以不能直接写 `if (size.width > 0f)`——那一行在真机上就是一次闪退。
 * 拿不到有效尺寸时返回 null，由调用方退回占位比例。
 */
internal fun safeAspectRatio(size: Size): Float? =
    if (size.isSpecified && size.width > 0f && size.height > 0f) {
        size.width / size.height
    } else {
        null
    }

/**
 * 图片请求：按**宽度**定分辨率，高度放开。
 *
 * 之前的 `.size(1600, 1600)` 语义是「整张图塞进 1600×1600 的框」。一张 1:4 的长图为了
 * 塞进高度，宽度会被压到 400px，铺到 1080px 宽的屏幕上就是放大 2.7 倍——糊得看不清字。
 * 这里把高度给到宽度的 12 倍：常见比例都能按真实宽度解码，内存仍由源图（服务端 PNG
 * 最宽 2600）和 Coil 的 2 次幂采样兜住。
 *
 * @param widthFactor 相对屏幕宽度的倍率。内联 1.1 够用；全屏预览要放大看，给 1.8。
 */
@Composable
fun rememberDeckImageRequest(
    url: String,
    widthFactor: Float = 1.1f,
): ImageRequest {
    val context = LocalContext.current
    val density = LocalDensity.current
    val screenWidthDp = LocalConfiguration.current.screenWidthDp
    val targetPx = with(density) { screenWidthDp.dp.toPx() } * widthFactor
    return remember(url, targetPx) {
        val width = targetPx.roundToInt().coerceIn(480, 3000)
        ImageRequest.Builder(context)
            .data(url)
            .size(width, width * 12)
            .crossfade(false)
            // 同一张图不论按多大尺寸解码，磁盘里只留一份（缓存的是原始字节，
            // 解码按 size 走）。内联 1.1× 和全屏 1.3× 因此共用同一条缓存。
            .diskCacheKey(url)
            .memoryCachePolicy(CachePolicy.ENABLED)
            .diskCachePolicy(CachePolicy.ENABLED)
            .networkCachePolicy(CachePolicy.ENABLED)
            .build()
    }
}

/** 头像统一解码边长：最大那处 84dp，3 倍屏约 252px。 */
private const val AVATAR_PX = 256

/**
 * 头像 / 图标。同一个地址在界面里出现好几处（顶栏 54dp、抽屉 44dp、欢迎页 84dp、
 * 消息旁 32dp），服务端那张图是 130KB 起步的原图，弱网能拖几十秒。要是各处按自己的
 * 尺寸各要一次，首屏会同时发好几个一模一样的请求互相抢带宽——用户看到的就是
 * 「头像一直在转」。
 *
 * 注意这里没用 [AsyncImage]：它会把请求的 size 换成 composable 自己的尺寸、并把
 * memoryCacheKey 重置成 null，等于把这里的统一设置全废掉（实测一次启动仍发 4 个
 * 同样的请求）。用 painter 才能把尺寸和 key 都钉死：一次下载、一次解码、几处共用。
 *
 * @param modifier 尺寸、圆角、边框由调用方给（各处不一样）
 */
@Composable
fun DeckAvatar(
    url: String,
    modifier: Modifier = Modifier,
) {
    val context = LocalContext.current
    val request = remember(url) {
        ImageRequest.Builder(context)
            .data(url)
            .size(AVATAR_PX, AVATAR_PX)
            // key 里带 url（含换头像时的版本号），换头像照样会重新取
            .memoryCacheKey("avatar|$url")
            .crossfade(false)
            .build()
    }
    Image(
        painter = rememberAsyncImagePainter(request),
        contentDescription = null,
        contentScale = ContentScale.Crop,
        modifier = modifier,
    )
}
