package com.agentdeck.app

import android.app.Application
import coil.Coil
import coil.ImageLoader
import coil.decode.SvgDecoder
import coil.disk.DiskCache
import coil.memory.MemoryCache
import com.agentdeck.app.data.CrashReporter
import com.agentdeck.app.data.DeckApi

/**
 * 进程级单例：OkHttp 连接池、cookie 仓库、图片加载器都只该有一份。
 *
 * Coil 复用带 cookie 的 OkHttpClient（图片走独立连接池，不跟聊天的长连接抢），
 * 这样 /api/uploads 的图片和 /api/artifact 的产物图（需要登录）都能直接显示；
 * 同时注册 SVG 解码器，产物图不用开 WebView。
 */
class DeckApp : Application() {

    val api: DeckApi by lazy { DeckApi(this) }

    override fun onCreate() {
        super.onCreate()
        instance = this
        val app = this
        val loader = ImageLoader.Builder(this)
            .okHttpClient { api.imageClient }
            .components { add(SvgDecoder.Factory()) }
            // 内存 + 磁盘双缓存都显式打开：表情/头像的地址是稳定的，第二次进会话
            // 不该再走一遍网络（服务端给了 max-age=300，Coil 默认尊重缓存头）
            .memoryCache {
                MemoryCache.Builder(app).maxSizePercent(0.15).build()
            }
            .diskCache {
                DiskCache.Builder()
                    .directory(app.cacheDir.resolve("image_cache"))
                    .maxSizeBytes(IMAGE_DISK_BYTES)
                    .build()
            }
            .build()
        Coil.setImageLoader(loader)

        // 装崩溃兜底：出错不闪退，先存日志、开崩溃页，再尝试上报
        CrashReporter.install(this)
        CrashReporter.uploadPending(this)

        // 只有 debug 包开远程调试：接管浏览器用的是 noVNC（跑在 WebView 的 iframe 里），
        // 黑屏时可以直接 chrome://inspect 连上去看它到底卡在哪一步
        if (BuildConfig.DEBUG) {
            android.webkit.WebView.setWebContentsDebuggingEnabled(true)
        }
    }

    /**
     * 清掉图片的内存 + 磁盘缓存。
     *
     * 图片现在「加载过就永久留在本地」（见 [com.agentdeck.app.ui.components.rememberDeckImageRequest]），
     * 所以退出登录 / 换服务器 / 换账号时必须主动清——否则上一个人的产物图、聊天截图
     * 会一直躺在 cacheDir/image_cache 里。调用方应在 IO 线程执行（这里会删文件）。
     */
    fun clearImageCaches() {
        val loader = Coil.imageLoader(this)
        loader.memoryCache?.clear()
        loader.diskCache?.clear()
    }

    companion object {
        lateinit var instance: DeckApp
            private set

        /** 图片磁盘缓存上限：整套表情 3.3MB，剩下的留给历史里的产物图。 */
        private const val IMAGE_DISK_BYTES = 100L * 1024 * 1024
    }
}
