package com.example.wifisharinglaptop.ui.theme

import androidx.compose.material3.darkColorScheme
import androidx.compose.material3.lightColorScheme
import androidx.compose.ui.graphics.Color

// The same blue and greys as the laptop page (:root in lanshare.py).
internal val LightColors = lightColorScheme(
    primary = Color(0xFF2563EB), onPrimary = Color.White,
    primaryContainer = Color(0xFFEAF1FE), onPrimaryContainer = Color(0xFF123A99),
    secondary = Color(0xFF4B5563), onSecondary = Color.White,
    secondaryContainer = Color(0xFFEAF1FE), onSecondaryContainer = Color(0xFF123A99),
    error = Color(0xFFDC2626), onError = Color.White,
    errorContainer = Color(0xFFFEE4E2), onErrorContainer = Color(0xFF8A1C14),
    background = Color(0xFFF4F6F9), onBackground = Color(0xFF0F172A),
    surface = Color(0xFFF4F6F9), onSurface = Color(0xFF0F172A),
    surfaceVariant = Color(0xFFE9EDF3), onSurfaceVariant = Color(0xFF5B697D),
    surfaceContainerLowest = Color.White, surfaceContainerLow = Color.White, surfaceContainer = Color.White,
    surfaceContainerHigh = Color.White, surfaceContainerHighest = Color(0xFFE9EDF3),
    outline = Color(0xFF8A93A1), outlineVariant = Color(0xFFE4E7EC),
)

internal val DarkColors = darkColorScheme(
    primary = Color(0xFF8AB0FF), onPrimary = Color(0xFF0B2559),
    primaryContainer = Color(0xFF162540), onPrimaryContainer = Color(0xFFDCE7FF),
    secondary = Color(0xFFB4BCC8), onSecondary = Color(0xFF1C1F24),
    secondaryContainer = Color(0xFF162540), onSecondaryContainer = Color(0xFFDCE7FF),
    error = Color(0xFFFF8A80), onError = Color(0xFF4A0905),
    errorContainer = Color(0xFF5A1D19), onErrorContainer = Color(0xFFFFDAD6),
    background = Color(0xFF0B0F15), onBackground = Color(0xFFE7EBF1),
    surface = Color(0xFF0B0F15), onSurface = Color(0xFFE7EBF1),
    surfaceVariant = Color(0xFF1B2430), onSurfaceVariant = Color(0xFF9AA6B8),
    surfaceContainerLowest = Color(0xFF080B10), surfaceContainerLow = Color(0xFF121821), surfaceContainer = Color(0xFF121821),
    surfaceContainerHigh = Color(0xFF18202B), surfaceContainerHighest = Color(0xFF232C38),
    outline = Color(0xFF77808C), outlineVariant = Color(0xFF232C38),
)
