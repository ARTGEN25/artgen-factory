package com.artgen.app

/**
 * Shared constants for the WebView shell.
 *
 * Content is served over https://appassets.androidplatform.net so that ES
 * modules, fetch() and WebGL all behave exactly like they do on the web — no
 * file:// origin, no CORS errors. WebViewAssetLoader maps /assets/ to the
 * APK's assets/ directory.
 */
object AppConfig {
    const val ASSET_HOST = "appassets.androidplatform.net"
    const val ASSET_ROOT = "/assets/www/"

    fun startUrl(page: String = "index.html"): String = "https://$ASSET_HOST$ASSET_ROOT$page"
}
