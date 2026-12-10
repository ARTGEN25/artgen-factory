# Keep the WebView bridge surface if javascript interfaces are added later.
-keepclassmembers class * {
    @android.webkit.JavascriptInterface <methods>;
}
