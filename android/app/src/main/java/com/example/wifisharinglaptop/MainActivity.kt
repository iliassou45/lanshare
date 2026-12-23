package com.example.wifisharinglaptop

import android.app.Activity
import android.content.ActivityNotFoundException
import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.provider.MediaStore
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.core.content.IntentCompat
import androidx.activity.result.PickVisualMediaRequest
import androidx.activity.result.contract.ActivityResultContracts
import android.content.Context
import android.graphics.ImageDecoder
import android.widget.MediaController
import android.widget.Toast
import android.widget.VideoView
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.runtime.produceState
import androidx.compose.ui.graphics.ImageBitmap
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.viewinterop.AndroidView
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.window.DialogProperties
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.material3.Button
import androidx.compose.material3.TextButton
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.foundation.layout.size
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.example.wifisharinglaptop.ui.theme.WifiSharingLaptopTheme

private const val LOCAL_NETWORK = "android.permission.ACCESS_LOCAL_NETWORK"

/** True when Android 17+ keeps LanShare away from the other devices on the Wi-Fi. */
internal fun localNetworkBlocked(context: Context) = android.os.Build.VERSION.SDK_INT >= 37 &&
    context.checkSelfPermission(LOCAL_NETWORK) != android.content.pm.PackageManager.PERMISSION_GRANTED

class MainActivity : ComponentActivity() {
    private lateinit var share: LanShare

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        share = LanShare.get(this)
        share.attach()
        if (savedInstanceState == null) takeShared(intent)
        Updater.check(this, quiet = true)   // shows an "Update available" card if GitHub has a newer phone version
        // Android 17+: reach devices on the Wi-Fi at all. Android 13+: the "X wants to send you files"
        // notification when LanShare is in the background.
        val wanted = buildList {
            if (android.os.Build.VERSION.SDK_INT >= 37) add(LOCAL_NETWORK)
            if (android.os.Build.VERSION.SDK_INT >= 33) add("android.permission.POST_NOTIFICATIONS")
        }.filter { checkSelfPermission(it) != android.content.pm.PackageManager.PERMISSION_GRANTED }
        if (wanted.isNotEmpty()) requestPermissions(wanted.toTypedArray(), 7)
        val picker = registerForActivityResult(ActivityResultContracts.OpenMultipleDocuments()) { uris ->
            if (uris.isNotEmpty()) share.send(uris)
        }
        // Android's folder chooser: the whole folder (with subfolders) is sent and arrives as the same folder.
        val folderPicker = registerForActivityResult(ActivityResultContracts.OpenDocumentTree()) { tree ->
            if (tree != null) share.sendFolder(tree)
        }
        // Android's photo picker (thumbnails, no permission). Not present on every phone.
        val photoPicker = registerForActivityResult(ActivityResultContracts.PickMultipleVisualMedia()) { uris ->
            if (uris.isNotEmpty()) share.send(uris)
        }
        // The phone's own Gallery app (e.g. Samsung Gallery), used when the photo picker is missing.
        val galleryApp = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
            val data = result.data
            if (result.resultCode != Activity.RESULT_OK || data == null) return@registerForActivityResult
            val uris = mutableListOf<Uri>()
            data.clipData?.let { clip -> for (i in 0 until clip.itemCount) uris.add(clip.getItemAt(i).uri) }
            if (uris.isEmpty()) data.data?.let { uris.add(it) }
            if (uris.isNotEmpty()) share.send(uris)
        }
        val openGallery = {
            if (ActivityResultContracts.PickVisualMedia.isPhotoPickerAvailable(this)) {
                photoPicker.launch(PickVisualMediaRequest(ActivityResultContracts.PickVisualMedia.ImageAndVideo))
            } else {
                // Try the gallery with photos+videos, then photos-only gallery, then the system picker.
                val attempts = listOf(
                    Intent(Intent.ACTION_PICK).setDataAndType(MediaStore.Files.getContentUri("external"), "image/* video/*"),
                    Intent(Intent.ACTION_PICK).setType("image/* video/*"),
                    Intent(Intent.ACTION_PICK, MediaStore.Images.Media.EXTERNAL_CONTENT_URI)
                        .putExtra(Intent.EXTRA_MIME_TYPES, arrayOf("image/*", "video/*")),
                )
                val launched = attempts.any { intent ->
                    intent.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true)
                    try { galleryApp.launch(intent); true } catch (_: ActivityNotFoundException) { false }
                }
                if (!launched) photoPicker.launch(PickVisualMediaRequest(ActivityResultContracts.PickVisualMedia.ImageAndVideo))
            }
        }
        // Asked when the user turns on "Let laptops browse this phone".
        val mediaPermission = registerForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) { result ->
            share.updateBrowsable(true)
            if (result.values.none { it }) {
                android.widget.Toast.makeText(this, "Without photo access, laptops can only see received files.", android.widget.Toast.LENGTH_LONG).show()
            }
        }
        setContent {
            val dark = when (share.theme) { "light" -> false; "dark" -> true; else -> isSystemInDarkTheme() }
            WifiSharingLaptopTheme(dark) {
                LanShareApp(
                    share,
                    pickMedia = { share.startChoosing(); openGallery() },
                    pickFiles = { share.startChoosing(); picker.launch(arrayOf("*/*")) },
                    pickFolder = { share.startChoosing(); folderPicker.launch(null) },
                    allowBrowse = { on ->
                        if (!on) share.updateBrowsable(false)
                        else mediaPermission.launch(
                            if (android.os.Build.VERSION.SDK_INT >= 33)
                                arrayOf("android.permission.READ_MEDIA_IMAGES", "android.permission.READ_MEDIA_VIDEO")
                            else arrayOf(android.Manifest.permission.READ_EXTERNAL_STORAGE)
                        )
                    },
                )
            }
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        takeShared(intent)
    }

    /** Another app's Share button picked LanShare: keep what it shared until the user picks a device. */
    private fun takeShared(intent: Intent?) {
        val i = intent ?: return
        val uris = mutableListOf<Uri>()
        when (i.action) {
            Intent.ACTION_SEND -> IntentCompat.getParcelableExtra(i, Intent.EXTRA_STREAM, Uri::class.java)?.let { uris.add(it) }
            Intent.ACTION_SEND_MULTIPLE -> IntentCompat.getParcelableArrayListExtra(i, Intent.EXTRA_STREAM, Uri::class.java)?.let { uris.addAll(it) }
            else -> return
        }
        if (uris.isEmpty()) i.clipData?.let { clip -> for (n in 0 until clip.itemCount) clip.getItemAt(n).uri?.let { uris.add(it) } }
        val text = i.getCharSequenceExtra(Intent.EXTRA_TEXT)?.toString()?.takeIf { it.isNotBlank() }?.take(TEXT_MAX)
        if (uris.isEmpty() && text == null) {
            Toast.makeText(this, "There was nothing LanShare could send.", Toast.LENGTH_LONG).show()
            return
        }
        share.shared = Shared(uris.distinct(), if (uris.isEmpty()) text else null)
    }

    override fun onStart() { super.onStart(); share.inForeground = true; if (share.background) ReceiveService.sync(this, true) }
    override fun onStop() { share.inForeground = false; super.onStop() }

    override fun onDestroy() {
        share.detach()
        super.onDestroy()
    }
}

/** Hand the file to another app: a chooser for most files, the package installer for .apk files. */
fun openWithApp(context: Context, t: Transfer, mime: String) {
    val uri = Uri.parse(t.uri ?: return)
    val view = Intent(Intent.ACTION_VIEW).setDataAndType(uri, mime)
        .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
    val intent = if (mime == "application/vnd.android.package-archive") view
    else Intent.createChooser(view, "Open ${t.name} with")
    try {
        context.startActivity(intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
    } catch (_: ActivityNotFoundException) {
        Toast.makeText(context, "No app on this phone can open this file", Toast.LENGTH_LONG).show()
    } catch (_: SecurityException) {
        Toast.makeText(context, "This file is no longer available", Toast.LENGTH_LONG).show()
    }
}

/** Full-screen viewer for photos and videos, with a button to open them in another app instead. */
@Composable
fun MediaViewer(t: Transfer, mime: String, onClose: () -> Unit) {
    val context = LocalContext.current
    val uri = remember(t.uri) { Uri.parse(t.uri) }
    var failed by remember { mutableStateOf(false) }
    Dialog(onDismissRequest = onClose, properties = DialogProperties(usePlatformDefaultWidth = false)) {
        Box(Modifier.fillMaxSize().background(Color.Black)) {
            if (mime.startsWith("image/")) {
                val bitmap by produceState<ImageBitmap?>(null, uri) {
                    value = withContext(Dispatchers.IO) {
                        runCatching {
                            ImageDecoder.decodeBitmap(ImageDecoder.createSource(context.contentResolver, uri)) { decoder, info, _ ->
                                val max = 2560
                                val w = info.size.width
                                val h = info.size.height
                                if (w > max || h > max) {
                                    val scale = max.toFloat() / maxOf(w, h)
                                    decoder.setTargetSize((w * scale).toInt().coerceAtLeast(1), (h * scale).toInt().coerceAtLeast(1))
                                }
                                decoder.allocator = ImageDecoder.ALLOCATOR_SOFTWARE
                            }.asImageBitmap()
                        }.getOrNull()
                    }
                    if (value == null) failed = true
                }
                bitmap?.let {
                    Image(it, contentDescription = t.name, contentScale = ContentScale.Fit, modifier = Modifier.fillMaxSize())
                }
            } else {
                AndroidView(
                    factory = { ctx ->
                        VideoView(ctx).apply {
                            val controls = MediaController(ctx)
                            controls.setAnchorView(this)
                            setMediaController(controls)
                            setOnPreparedListener { start() }
                            setOnErrorListener { _, _, _ -> failed = true; true }
                            setVideoURI(uri)
                        }
                    },
                    onRelease = { it.stopPlayback() },
                    modifier = Modifier.fillMaxWidth().align(Alignment.Center),
                )
            }
            if (failed) {
                Text(
                    "Can't show this file here. Try another app.",
                    color = Color.White,
                    modifier = Modifier.align(Alignment.Center).padding(24.dp),
                )
            }
            Row(
                Modifier.fillMaxWidth().align(Alignment.TopCenter).statusBarsPadding().padding(12.dp),
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Text(t.name, color = Color.White, fontWeight = FontWeight.Medium, maxLines = 1, modifier = Modifier.weight(1f))
                TextButton(onClick = onClose) { Text("Close", color = Color.White) }
            }
            Button(
                onClick = { openWithApp(context, t, mime) },
                modifier = Modifier.align(Alignment.BottomCenter).navigationBarsPadding().padding(bottom = 72.dp),
            ) { Text("Open with another app") }
        }
    }
}
