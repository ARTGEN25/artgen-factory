package com.artgen.app

import org.junit.Assert.assertEquals
import org.junit.Test

class ExampleUnitTest {

    @Test
    fun startUrl_usesTheAssetLoaderOrigin() {
        assertEquals(
            "https://appassets.androidplatform.net/assets/www/index.html",
            AppConfig.startUrl()
        )
    }

    @Test
    fun startUrl_supportsDeepPages() {
        assertEquals(
            "https://appassets.androidplatform.net/assets/www/detail.html",
            AppConfig.startUrl("detail.html")
        )
    }
}
