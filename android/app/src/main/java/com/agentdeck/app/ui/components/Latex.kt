package com.agentdeck.app.ui.components

import android.graphics.Bitmap
import android.graphics.Canvas
import android.os.SystemClock
import android.util.Log
import android.util.LruCache
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.clickable
import androidx.compose.foundation.Image
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.SideEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.drawWithContent
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.draw.clipToBounds
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.agentdeck.app.ui.theme.DeckPalette
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import ru.noties.jlatexmath.JLatexMathDrawable

/** 策略版本：清洗/颜色候选/拆行策略变化时递增，避免旧缓存串用。 */
internal const val LATEX_STRATEGY_VERSION = 2

/** 单张位图像素预算（纯像素数，Long 计算避免 int 溢出）；超限不分配、不重试候选。 */
internal const val LATEX_MAX_BITMAP_PIXELS = 12_000_000L

/** 公式布局模式：影响缓存键与是否允许拆行（行内公式不拆行）。 */
internal enum class LatexLayoutMode { INLINE, BLOCK }

/** 一次公式渲染请求；源始终是原始 LaTeX（用于复制/重试），候选生成在渲染器内完成。 */
internal data class LatexRequest(
    val raw: String,
    val textSizePx: Int,
    val color: Int,
    val mode: LatexLayoutMode = LatexLayoutMode.BLOCK,
) {
    val cacheKey: String
        get() = "v$LATEX_STRATEGY_VERSION|${mode.name}|$textSizePx|$color|$raw"
}

internal sealed interface LatexRenderResult {
    data class Single(val bitmap: Bitmap) : LatexRenderResult

    data class Multi(val parts: List<LatexLinePart>) : LatexRenderResult
}

internal sealed interface LatexLinePart {
    data class Image(val bitmap: Bitmap) : LatexLinePart

    data class Fallback(val text: String) : LatexLinePart
}

/**
 * 原生 LaTeX 渲染：用 JLaTeXMath 把公式画成 Bitmap，再交给 Compose 的 Image。
 * 不依赖 WebView，也就能保持滚动流畅。
 *
 * 失败处理分层：
 * - 同一公式按「原清洗版 → 颜色命令兼容版 → 去颜色保分组版」有界候选依次尝试，
 *   只有解析/兼容性失败才换下一个候选；无效尺寸、超预算、绘制失败不烧候选；
 * - 协程取消直接传播，绝不当成渲染失败缓存或回退；
 * - 整块所有候选都不行、且是块级公式时，才把独立顶层显式换行 `\\` 拆开逐行渲染，
 *   能画的保留位图、坏行单独回退文本；拆行数与总尝试次数都有上限。
 */
internal object LatexRenderer {

    private const val TAG = "AgentDeck"

    private val cache = object : LruCache<String, LatexRenderResult>(48) {}

    /** 只查缓存，不触发渲染：排版时用来拿准占位尺寸，避免文字跳一下。 */
    fun peek(request: LatexRequest): LatexRenderResult? =
        synchronized(cache) { cache.get(request.cacheKey) }

    suspend fun render(request: LatexRequest): LatexRenderResult? {
        val cacheKey = request.cacheKey
        synchronized(cache) { cache.get(cacheKey) }?.let { return it }
        currentCoroutineContext().ensureActive()
        val started = SystemClock.elapsedRealtime()
        val sanitized = sanitizeLatex(request.raw)
        if (sanitized.isEmpty()) return null

        val limiter = LatexAttemptLimiter(LATEX_MAX_TOTAL_ATTEMPTS)
        val blockCandidates = latexCandidatesForSanitized(sanitized)
        val whole = renderCandidates(blockCandidates, request, limiter, stage = "block")
        if (whole != null) {
            currentCoroutineContext().ensureActive()
            synchronized(cache) { cache.put(cacheKey, whole) }
            logOk("block", whole, limiter.used, sanitized.length, started)
            return whole
        }
        if (request.mode == LatexLayoutMode.INLINE) return null
        if (limiter.exhausted()) return null

        val lines = splitIndependentLatexLines(sanitized, LATEX_SPLIT_MAX_LINES) ?: return null
        val parts = ArrayList<LatexLinePart>(lines.size)
        val hits = ArrayList<String>(lines.size)
        for ((lineIndex, line) in lines.withIndex()) {
            currentCoroutineContext().ensureActive()
            if (limiter.exhausted()) return null // 预算用完：不展示半截拆行结果，整块回退
            val candidates = latexCandidatesForSanitized(line)
            val one = renderCandidates(candidates, request, limiter, stage = "line#$lineIndex")
            if (one is LatexRenderResult.Single) {
                parts.add(LatexLinePart.Image(one.bitmap))
                hits.add("bitmap")
            } else {
                // 单行所有候选都失败：该行退回可读文本，其他行照常显示，不写回消息原文
                parts.add(LatexLinePart.Fallback(demathForFallback(line)))
                hits.add("text")
            }
        }
        currentCoroutineContext().ensureActive()
        val multi = LatexRenderResult.Multi(parts)
        synchronized(cache) { cache.put(cacheKey, multi) }
        Log.d(
            TAG,
            "latex render ok stage=split lines=${parts.size} hits=${hits.joinToString(",")} " +
                "attempts=${limiter.used} len=${sanitized.length} ms=${SystemClock.elapsedRealtime() - started}",
        )
        return multi
    }

    /**
     * 依次尝试候选；解析/构造失败（语法或兼容性）才换下一个候选。
     * 无效尺寸、超像素预算、分配或绘制失败不烧后续候选，直接返回 null。
     */
    private suspend fun renderCandidates(
        candidates: List<LatexCandidate>,
        request: LatexRequest,
        limiter: LatexAttemptLimiter,
        stage: String,
    ): LatexRenderResult.Single? {
        for ((index, candidate) in candidates.withIndex()) {
            currentCoroutineContext().ensureActive()
            if (!limiter.tryAcquire()) return null
            val t0 = SystemClock.elapsedRealtime()
            val drawable = try {
                JLatexMathDrawable.builder(candidate.source)
                    .textSize(request.textSizePx.toFloat())
                    .color(request.color)
                    .build()
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                // 解析/兼容性失败：记录阶段、异常类、候选序号、长度、耗时（不记公式与异常文案）
                logFail(stage, "parse", index, candidate, t0, e)
                continue
            }
            val width = drawable.intrinsicWidth
            val height = drawable.intrinsicHeight
            if (width <= 0 || height <= 0) {
                logFail(stage, "size", index, candidate, t0, null)
                return null
            }
            val pixels = width.toLong() * height.toLong()
            if (pixels <= 0L || pixels > LATEX_MAX_BITMAP_PIXELS) {
                // 分配前用 Long 校验像素预算，超限直接放弃，不重复分配
                logFail(stage, "budget", index, candidate, t0, null)
                return null
            }
            currentCoroutineContext().ensureActive()
            val bitmap = try {
                Bitmap.createBitmap(width, height, Bitmap.Config.ARGB_8888)
            } catch (e: CancellationException) {
                throw e
            } catch (e: OutOfMemoryError) {
                logFail(stage, "alloc", index, candidate, t0, e)
                return null
            } catch (e: Exception) {
                logFail(stage, "alloc", index, candidate, t0, e)
                return null
            }
            try {
                drawable.setBounds(0, 0, width, height)
                drawable.draw(Canvas(bitmap))
            } catch (e: CancellationException) {
                bitmap.recycle()
                throw e
            } catch (e: OutOfMemoryError) {
                bitmap.recycle()
                logFail(stage, "draw", index, candidate, t0, e)
                return null
            } catch (e: Exception) {
                bitmap.recycle()
                logFail(stage, "draw", index, candidate, t0, e)
                return null
            }
            Log.d(
                TAG,
                "latex render ok stage=$stage idx=$index cand=${candidate.mode.name} " +
                    "len=${candidate.source.length} ms=${SystemClock.elapsedRealtime() - t0}",
            )
            return LatexRenderResult.Single(bitmap)
        }
        return null
    }

    private fun logFail(
        stage: String,
        phase: String,
        index: Int,
        candidate: LatexCandidate,
        startedAt: Long,
        error: Throwable?,
    ) {
        Log.d(
            TAG,
            "latex render fail stage=$stage phase=$phase idx=$index " +
                "err=${error?.javaClass?.simpleName ?: "-"} len=${candidate.source.length} " +
                "ms=${SystemClock.elapsedRealtime() - startedAt}",
        )
    }

    private fun logOk(stage: String, result: LatexRenderResult, attempts: Int, length: Int, startedAt: Long) {
        val kind = if (result is LatexRenderResult.Single) "single" else "multi"
        Log.d(
            TAG,
            "latex render ok stage=$stage kind=$kind attempts=$attempts len=$length " +
                "ms=${SystemClock.elapsedRealtime() - startedAt}",
        )
    }
}

/* ------------------------------------------------------------------
 * LaTeX 清洗：JLaTeXMath 比 MathJax 挑剔，下面这些命令它认不了或者
 * 认了也没意义（编号、标签、排版微调），留着整条公式就会渲染失败、
 * 屏幕上露出一串 `\left` `\right`。它们不影响公式内容，删掉最安全。
 * ------------------------------------------------------------------ */

private class LatexRule(val pattern: Regex, val replacement: String)

/**
 * 清洗规则表。
 *
 * 两个坑记在这里，别再踩一遍：
 * 1. 花括号一律写成 `[{]` / `[}]`。Android 走的是 ICU 正则，比 JVM 严——
 *    虽然接受 `\{`、`\}`，但**裸露的 `}` 会直接抛 PatternSyntaxException**；
 *    单元测试跑在 JVM 上发现不了，装到手机上就是 `ExceptionInInitializerError` 整页崩溃。
 * 2. 规则在这里就尝试编译，编不过只跳过这一条。宁可少清洗一条，也不能让整个 App 起不来。
 */
private val LATEX_RULES: List<LatexRule> = buildList {
    fun rule(pattern: String, replacement: String) {
        runCatching { Regex(pattern) }
            .getOrNull()
            ?.let { add(LatexRule(it, replacement)) }
            ?: Log.w("AgentDeck", "latex rule skipped (bad pattern): $pattern")
    }
    rule("""\\tag\*?\s*[{][^{}]*[}]""", "")
    rule("""\\label\s*[{][^{}]*[}]""", "")
    rule("""\\(?:nonumber|notag|noindent|allowbreak|displaylimits)\b""", "")
    rule("""\\(?:h|v)space\*?\s*[{][^{}]*[}]""", " ")
    // align / gather 这类「带编号的显示公式环境」在数学模式里不被接受，
    // 换成内容等价、不编号的 aligned（cases、matrix 等本来就支持，不动）
    rule(
        """\\begin\s*[{]\s*(align|alignat|eqnarray|gather|equation|multline)\*?\s*[}]""",
        """\begin{aligned}""",
    )
    rule(
        """\\end\s*[{]\s*(align|alignat|eqnarray|gather|equation|multline)\*?\s*[}]""",
        """\end{aligned}""",
    )
}

/**
 * 去掉 `\\[4pt]` 里那对方括号（保留 `\\` 换行本身）。
 *
 * `\\[4pt]` 是 LaTeX 的「换行 + 额外竖直间距」，模型在 cases / aligned 里特别爱写：
 *
 * ```
 * f(y)=\begin{cases}0, & y<0\\[2pt] u, & 0\le y<8\\[4pt] 1, & y\ge 8\end{cases}
 * ```
 *
 * JLaTeXMath 的 `\\` 不认这个可选参数，`[4pt]` 会被当成正文排进公式、原样印在屏幕上
 * （`1, & y\ge 8[4pt]`），看着像渲染坏了。这点间距纯粹是排版微调，丢掉不影响语义。
 *
 * 为什么手写扫描而不用正则：Android 走的是 ICU 正则，比 JVM 严，`\[` `\]` 这种写法
 * 容易在真机上栽跟头（本文件顶部那两个坑就是这么来的）。这里是纯字符串处理，
 * 不编译正则，也就不会在低版本机型上炸。
 */
internal fun stripLatexLineGaps(source: String): String {
    // 快速通道：连 `\\`（换行符本身）都没有的公式直接返回。
    // 注意判的是两个反斜杠——`\\*[4pt]` 这种中间还夹了个星号，`\[` 在这里出现不了。
    if (!source.contains("\\\\")) return source
    val out = StringBuilder(source.length)
    var i = 0
    while (i < source.length) {
        // 只处理「两个反斜杠」开头的换行符，单个 `\[` 是行间公式定界符，不能动
        if (source[i] == '\\' && i + 1 < source.length && source[i + 1] == '\\') {
            out.append("\\\\")
            i += 2
            if (i < source.length && source[i] == '*') { // `\\*[4pt]` 变体
                out.append('*')
                i++
            }
            if (i < source.length && source[i] == '[') {
                val close = source.indexOf(']', i)
                // [4pt] / [1.5ex] / [-2pt]：只认「数字 + 明确长度单位」的短括号；
                // [x1] / [1x] / [2] 都不是长度，不能吞掉（否则 `\\[x1]` 会被误删）
                if (close in (i + 2) until minOf(source.length, i + 16)) {
                    val body = source.substring(i + 1, close)
                    if (isLatexLengthGap(body)) {
                        i = close + 1
                        continue
                    }
                }
            }
            continue
        }
        out.append(source[i])
        i++
    }
    return out.toString()
}

/**
 * 去掉「反斜杠 + 非 ASCII 字符」里的那个反斜杠。
 *
 * 模型写「左外连接」时经常写成 `\⟕`——把 Unicode 符号当命令用。LaTeX 里反斜杠后面
 * 只能跟字母（命令名）或 ASCII 标点（`\%` `\$` `\{` 这类转义符），跟非 ASCII 符号
 * 从来就不是合法写法；JLaTeXMath 会直接抛 `Unknown symbol or command: '⟕'`，
 * **整条公式**渲染失败，退回到一串半生不熟的 Unicode 文本。
 *
 * 而裸的 `⟕`（U+27D5）JLaTeXMath 反而认得——它的 msam 字体里有这个字形，
 * 渲染出来位置、大小都对。所以这里把多余的反斜杠摘掉就行，不用换写法。
 *
 * 顺手覆盖 `\⋈` `\⟖` `\⟗` `\⋉` `\ltimes` 之外的一切同类误写。
 */
internal fun stripBackslashBeforeUnicode(source: String): String {
    // 快速通道：没有反斜杠的直接返回，正文里的长段落不必逐字符扫
    if (!source.contains('\\')) return source
    val out = StringBuilder(source.length)
    var i = 0
    while (i < source.length) {
        val c = source[i]
        if (c == '\\' && i + 1 < source.length) {
            val next = source[i + 1]
            if (next == '\\') {
                // 先整对消费 `\\`（换行符）：以前逐字符处理会在 `\\中文` 的第二个反斜杠处
                // 把换行符后半截当成「反斜杠 + 非 ASCII」删掉，把换行误伤成单反斜杠
                out.append("\\\\")
                i += 2
                continue
            }
            if (next.code > 127) {
                i++ // 只丢反斜杠，符号本身留着
                continue
            }
            // 普通命令/转义符整对复制，避免下一个字符再被当成命令起点
            out.append(c).append(next)
            i += 2
            continue
        }
        out.append(c)
        i++
    }
    return out.toString()
}

/**
 * 给裸露的 `#` 补上转义。
 *
 * `#` 在 TeX 里是宏参数符，裸着出现 JLaTeXMath 直接抛
 * 「You can't use macro parameter character」，整条公式退回纯文本。
 * 模型抄筛选条件时爱写 `S#=NULL`（尤其写在行内代码里，反斜杠常被省掉），
 * 所以这里统一补成 `\#`；已经转义过的（`\#`）不动。
 *
 * 手写扫描而不是正则：Android 的 ICU 正则对 `(?<!\\)` 这类写法兼容性不一致，
 * 这里纯粹是逐字符判断，不编译正则，真机上不会栽跟头。
 */
internal fun escapeBareHash(source: String): String {
    if (!source.contains('#')) return source
    val out = StringBuilder(source.length + 4)
    for (i in source.indices) {
        val c = source[i]
        if (c == '#' && (i == 0 || source[i - 1] != '\\')) out.append('\\')
        out.append(c)
    }
    return out.toString()
}

/** 把一段 LaTeX 洗成 JLaTeXMath 能吃的样子；认不出来的命令一律保持原样，不吞内容。 */
internal fun sanitizeLatex(latex: String): String {
    var text = stripBackslashBeforeUnicode(stripLatexLineGaps(latex))
    for (rule in LATEX_RULES) {
        // 用 lambda 替换：替换串里的 "\b" 会被当成转义，反斜杠会丢
        text = rule.pattern.replace(text) { rule.replacement }
    }
    text = escapeBareHash(text)
    // 只剩对齐符没法验算的奇数行：aligned 里 & 多了会报错，简单兜一下
    text = text.replace(Regex("&{3,}"), "&")
    return text.trim()
}

/** 宽公式左右两端「还有内容」的渐隐宽度。 */
private val fadeWidth = 18.dp

/**
 * 宽公式的状态：要不要在卡片下方提示「点击放大查看」。
 *
 * 为什么不再做行内横滑：`horizontalScroll` 嵌在 `LazyColumn` 里，两套 scrollable
 * 靠 touchSlop 的方向判定争手势——手指起手带一点竖直分量、或者按在卡片留白处
 * （根本没落在滚动区里），事件就被纵向列表拿走了，表现就是「有时候根本划不动」，
 * 而且 `systemGestureExclusion` 在全面屏手势下也未必保得住边缘那几十 dp。
 * 现在改成点一下开全屏，全屏里只有公式自己，没有纵向列表抢手势。
 */
class WideFormulaState {
    /** 这张公式是否超宽（只有超宽时才值得点开放大）。 */
    var active by mutableStateOf(false)
}

/**
 * 宽公式的放大提示：一行 10.5sp 小字 + 自绘放大镜，画在公式卡片**下方**。
 *
 * 高度恒定为 20dp，公式不宽时整行不存在，普通短公式下面不会多出空隙。
 * 点区比字形大一圈（外面 3dp、右侧 6dp 的内边距都算在 clickable 里）：
 * 一行 11dp 高的灰字太难点中，用户会以为「点了没反应」，而实际上只是差两个像素。
 */
@Composable
internal fun WideFormulaHint(
    state: WideFormulaState,
    palette: DeckPalette,
    onClick: () -> Unit,
) {
    if (!state.active) return
    Box(
        modifier = Modifier
            .fillMaxWidth()
            .height(20.dp),
        contentAlignment = Alignment.CenterEnd,
    ) {
        Row(
            verticalAlignment = Alignment.CenterVertically,
            modifier = Modifier
                .clickable(onClick = onClick)
                .padding(horizontal = 6.dp, vertical = 3.dp),
        ) {
            ZoomIcon(color = palette.inkSoft.copy(alpha = 0.8f))
            Spacer(Modifier.width(4.dp))
            Text(
                text = "点击放大查看",
                fontSize = 10.5.sp,
                color = palette.inkSoft.copy(alpha = 0.8f),
            )
        }
    }
}

/** 放大镜图标：一个圆 + 斜柄 + 圆内一个「+」。 */
@Composable
private fun ZoomIcon(
    color: Color,
    size: Dp = 11.dp,
) {
    Canvas(modifier = Modifier.size(size)) {
        val sw = 1.1.dp.toPx()
        val r = this.size.width * 0.31f
        val c = Offset(this.size.width * 0.42f, this.size.height * 0.42f)
        drawCircle(color, radius = r, center = c, style = Stroke(width = sw))
        // 手柄：从圆的 45° 方向往外
        val d = r * 0.72f
        drawLine(
            color,
            Offset(c.x + d, c.y + d),
            Offset(this.size.width * 0.94f, this.size.height * 0.94f),
            strokeWidth = sw,
            cap = StrokeCap.Round,
        )
        // 圆里的加号
        val arm = r * 0.45f
        drawLine(color, Offset(c.x - arm, c.y), Offset(c.x + arm, c.y), strokeWidth = sw * 0.9f, cap = StrokeCap.Round)
        drawLine(color, Offset(c.x, c.y - arm), Offset(c.x, c.y + arm), strokeWidth = sw * 0.9f, cap = StrokeCap.Round)
    }
}

/**
 * 把一段 LaTeX 画成图片。
 *
 * [panWhenWide] 只给**独立成块的显示公式**（`$$...$$`）用：那种公式常常一路排到
 * 两三个屏宽，若按 `ContentScale.Fit` 缩进屏宽，一张 900px 高的式子会被压成
 * 一条几像素高的灰带，字全糊在一起（用户的原话是「挤在一条里，太小了看不清」）。
 * 打开后**按 1:1 原尺寸绘制**，超出屏宽的部分裁掉、右端渐隐，并提示「点击放大查看」。
 *
 * 早先是就地横滑（`horizontalScroll`），但在聊天列表里经常划不动：横向滚动和
 * `LazyColumn` 的纵向滚动要靠 touchSlop 的方向判定争手势，起手稍微斜一点、或者
 * 按在卡片留白处（没落进滚动区），事件就被列表拿走了。现在改成点开全屏看，
 * 全屏里只有公式自己，手势不再打架。
 *
 * [wideState] 传进来时会把「是不是超宽」写进去，由调用方决定提示画在哪里、能不能点。
 */
@Composable
internal fun LatexImage(
    latex: String,
    palette: DeckPalette,
    modifier: Modifier = Modifier,
    textSize: Int = 17,
    panWhenWide: Boolean = false,
    fadeColor: Color = Color.Transparent,
    wideState: WideFormulaState? = null,
    mode: LatexLayoutMode = if (panWhenWide) LatexLayoutMode.BLOCK else LatexLayoutMode.INLINE,
) {
    val density = LocalDensity.current
    val sizePx = with(density) { textSize.sp.toPx() }.toInt()
    val color = palette.ink.toArgbColor()
    val request = remember(latex, sizePx, color, mode) {
        LatexRequest(raw = latex, textSizePx = sizePx, color = color, mode = mode)
    }

    var result by remember(request) { mutableStateOf(LatexRenderer.peek(request)) }
    var failed by remember(request) { mutableStateOf(false) }

    LaunchedEffect(request) {
        if (result != null) return@LaunchedEffect
        val rendered = withContext(Dispatchers.Default) {
            LatexRenderer.render(request)
        }
        if (rendered == null) failed = true else result = rendered
    }

    when (val current = result) {
        is LatexRenderResult.Single -> SingleLatexImage(
            bitmap = current.bitmap,
            latex = latex,
            palette = palette,
            modifier = modifier,
            panWhenWide = panWhenWide,
            fadeColor = fadeColor,
            wideState = wideState,
            density = density,
        )

        is LatexRenderResult.Multi -> MultiLatexImage(
            parts = current.parts,
            latex = latex,
            palette = palette,
            modifier = modifier,
            panWhenWide = panWhenWide,
            fadeColor = fadeColor,
            wideState = wideState,
            density = density,
        )

        null -> if (failed) {
            Text(
                text = demathForFallback(latex),
                fontSize = 14.5.sp,
                color = palette.ink,
                modifier = modifier.padding(vertical = 2.dp),
            )
        } else {
            Box(modifier = modifier.height(22.dp))
        }
    }
}

@Composable
private fun SingleLatexImage(
    bitmap: Bitmap,
    latex: String,
    palette: DeckPalette,
    modifier: Modifier,
    panWhenWide: Boolean,
    fadeColor: Color,
    wideState: WideFormulaState?,
    density: androidx.compose.ui.unit.Density,
) {
    val image = bitmap.asImageBitmap()
    if (!panWhenWide) {
        Image(
            bitmap = image,
            contentDescription = latex,
            contentScale = ContentScale.Fit,
            // 不再用 wrapContentSize：那个会让位图突破父级约束（宽公式顶出表格单元格）。
            // 交给 Image 按 intrinsic 尺寸测量、超宽时等比缩小，表格/段落都不会被撑破。
            modifier = modifier,
        )
        return
    }
    BoxWithConstraints(
        modifier = modifier.fillMaxWidth(),
        contentAlignment = Alignment.Center,
    ) {
        // 位图是按 textSize(sp)×density 画的，这里原样换成 dp，就是「1:1 不缩放」
        val wDp = with(density) { bitmap.width.toDp() }
        val hDp = with(density) { bitmap.height.toDp() }
        val ratio = if (wDp.value > 0f) hDp.value / wDp.value else 1f
        // 按屏宽能缩到几成
        val fitScale = if (wDp.value > 0f) maxWidth.value / wDp.value else 1f
        // 渲染路径用「缩不下 18%」这个偏保守的门槛：只超一点的式子按屏宽
        // 缩一缩还看得清，为它截掉右边反而浪费空间。
        val needsExpand = wDp > maxWidth && fitScale < 0.82f
        // 但「要不要提示能放大」不能跟它用同一个门槛。早先两处共用一个值，
        // 于是比卡片宽一点点（1.0~1.2 倍）的式子既不提示、也点不动——
        // 用户看着和别的卡片一模一样，点下去没反应，就是「有的好使有的不好使」。
        // 现在只要超出可用宽度就提示，窄的虽不提示但也能点。
        val overflow = wDp > maxWidth

        SideEffect { wideState?.active = overflow }

        when {
            // 装得下就原尺寸居中放
            !needsExpand && wDp <= maxWidth -> Image(
                bitmap = image,
                contentDescription = latex,
                contentScale = ContentScale.Fit,
            )

            !needsExpand -> Image(
                bitmap = image,
                contentDescription = latex,
                contentScale = ContentScale.Fit,
                modifier = Modifier.size(maxWidth, (maxWidth.value * ratio).dp),
            )

            // 超宽：按 1:1 画、右边裁掉一截（右侧渐隐），点一下开全屏看。
            // 这里再也不放 horizontalScroll——列表里那一层纵向滚动会把它抢掉。
            else -> Box(
                modifier = Modifier
                    .fillMaxWidth()
                    .height(hDp)
                    .clipToBounds()
                    .endFade(fadeColor),
            ) {
                Image(
                    bitmap = image,
                    contentDescription = latex,
                    contentScale = ContentScale.Fit,
                    modifier = Modifier.size(wDp, hDp),
                )
            }
        }
    }
}

/** 拆行结果：能画的独立行原位图、坏行原样文本，避免一行坏拖垮整块。 */
@Composable
private fun MultiLatexImage(
    parts: List<LatexLinePart>,
    latex: String,
    palette: DeckPalette,
    modifier: Modifier,
    panWhenWide: Boolean,
    fadeColor: Color,
    wideState: WideFormulaState?,
    density: androidx.compose.ui.unit.Density,
) {
    if (!panWhenWide) {
        Column(modifier = modifier, horizontalAlignment = Alignment.CenterHorizontally) {
            LineParts(parts, latex, palette, density, expand = false)
        }
        return
    }
    BoxWithConstraints(
        modifier = modifier.fillMaxWidth(),
        contentAlignment = Alignment.Center,
    ) {
        val maxW = parts.filterIsInstance<LatexLinePart.Image>()
            .maxOfOrNull { with(density) { it.bitmap.width.toDp() } } ?: 0.dp
        val fitScale = if (maxW.value > 0f) maxWidth.value / maxW.value else 1f
        val needsExpand = maxW > maxWidth && fitScale < 0.82f
        val overflow = maxW > maxWidth
        SideEffect { wideState?.active = overflow }
        Column(
            modifier = if (needsExpand) {
                Modifier.fillMaxWidth().clipToBounds().endFade(fadeColor)
            } else {
                Modifier
            },
            horizontalAlignment = if (needsExpand) Alignment.Start else Alignment.CenterHorizontally,
        ) {
            LineParts(parts, latex, palette, density, expand = needsExpand)
        }
    }
}

@Composable
private fun LineParts(
    parts: List<LatexLinePart>,
    latex: String,
    palette: DeckPalette,
    density: androidx.compose.ui.unit.Density,
    expand: Boolean,
) {
    parts.forEach { part ->
        when (part) {
            is LatexLinePart.Image -> {
                val wDp = with(density) { part.bitmap.width.toDp() }
                val hDp = with(density) { part.bitmap.height.toDp() }
                Image(
                    bitmap = part.bitmap.asImageBitmap(),
                    contentDescription = latex,
                    contentScale = ContentScale.Fit,
                    modifier = if (expand) Modifier.size(wDp, hDp) else Modifier,
                )
            }

            is LatexLinePart.Fallback -> Text(
                text = part.text,
                fontSize = 14.5.sp,
                color = palette.ink,
                modifier = Modifier.padding(vertical = 2.dp),
            )
        }
    }
}

private fun Modifier.endFade(fadeColor: Color): Modifier = drawWithContent {
    drawContent()
    if (fadeColor.alpha > 0f) {
        val w = fadeWidth.toPx()
        // 末端画到完全不透明：只到 0.92 的话裁切线那里还留着
        // 一层 8% 的墨迹，看着仍然像被硬切了一刀
        val fade = fadeColor.copy(alpha = 1f)
        drawRect(
            brush = Brush.horizontalGradient(
                listOf(Color.Transparent, fade),
                startX = size.width - w,
                endX = size.width,
            ),
            topLeft = Offset(size.width - w, 0f),
            size = Size(w, size.height),
        )
    }
}

internal fun androidx.compose.ui.graphics.Color.toArgbColor(): Int = android.graphics.Color.argb(
    (alpha * 255).toInt(),
    (red * 255).toInt(),
    (green * 255).toInt(),
    (blue * 255).toInt(),
)

/**
 * 渲染失败时的兜底：把 LaTeX 命令换成可读的 Unicode（和网页端同一套规则）。
 *
 * 注意这里必须调 [demathExpr] 而不是 [demath]——传进来的是**裸 LaTeX**
 * （MathBlock 里没有 `$` 定界符），而 demath 只处理带 `$` 的片段，
 * 调它等于什么都没做，`\left(` `\right)` 会原样印在屏幕上。
 */
internal fun demathForFallback(latex: String): String = runCatching {
    demathExpr(sanitizeLatex(latex))
        .replace(Regex("""\s+"""), " ")
        .trim()
        .ifBlank { latex }
}.getOrElse { latex }
