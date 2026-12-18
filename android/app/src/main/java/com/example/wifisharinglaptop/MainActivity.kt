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
import androidx.activity.result.PickVisualMediaRequest
import androidx.activity.result.contract.ActivityResultContracts
import android.content.Context
import android.graphics.ImageDecoder
import android.widget.MediaController
import android.widget.Toast
import android.widget.VideoView
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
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
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.TextButton
import androidx.compose.material3.Card
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.RadioButton
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.res.painterResource
import androidx.compose.foundation.layout.size
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.example.wifisharinglaptop.ui.theme.WifiSharingLaptopTheme
import kotlinx.coroutines.delay

private const val LOCAL_NETWORK = "android.permission.ACCESS_LOCAL_NETWORK"

/** True when Android 17+ keeps LanShare away from the other devices on the Wi-Fi. */
private fun localNetworkBlocked(context: Context) = android.os.Build.VERSION.SDK_INT >= 37 &&
    context.checkSelfPermission(LOCAL_NETWORK) != android.content.pm.PackageManager.PERMISSION_GRANTED

class MainActivity : ComponentActivity() {
    private lateinit var share: LanShare

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        share = LanShare(applicationContext)
        share.start()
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
            WifiSharingLaptopTheme {
                Scaffold(modifier = Modifier.fillMaxSize()) { inner ->
                    LanShareScreen(
                        share,
                        Modifier.padding(inner),
                        pickMedia = openGallery,
                        pickFiles = { picker.launch(arrayOf("*/*")) },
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
    }

    override fun onStart() { super.onStart(); share.inForeground = true }
    override fun onStop() { share.inForeground = false; super.onStop() }

    override fun onDestroy() {
        share.stop()
        super.onDestroy()
    }
}

@Composable
fun LanShareScreen(share: LanShare, modifier: Modifier = Modifier, pickMedia: () -> Unit, pickFiles: () -> Unit, allowBrowse: (Boolean) -> Unit) {
    // tick so speeds and "last seen" refresh even when nothing else changes
    var tick by remember { mutableLongStateOf(0L) }
    LaunchedEffect(Unit) { while (true) { delay(500); tick++ } }
    var manualIp by remember { mutableStateOf("") }
    var confirmClear by remember { mutableStateOf(false) }
    var viewing by remember { mutableStateOf<Transfer?>(null) }
    val context = LocalContext.current
    viewing?.let { v -> MediaViewer(v, share.mimeOf(v), onClose = { viewing = null }) }
    val open: (Transfer) -> Unit = { t ->
        val mime = share.mimeOf(t)
        if (mime.startsWith("image/") || mime.startsWith("video/")) viewing = t else openWithApp(context, t, mime)
    }
    if (confirmClear) {
        AlertDialog(
            onDismissRequest = { confirmClear = false },
            title = { Text("Clear history?") },
            text = { Text("This removes the list of sent and received files. The files themselves are not deleted.") },
            confirmButton = { TextButton(onClick = { share.clearHistory(); confirmClear = false }) { Text("Clear") } },
            dismissButton = { TextButton(onClick = { confirmClear = false }) { Text("Cancel") } },
        )
    }
    share.offers.firstOrNull()?.let { o ->
        val n = o.files.size
        AlertDialog(
            onDismissRequest = {},   // must answer: Accept or Decline
            title = { Text("Incoming files") },
            text = {
                Column {
                    Text("${o.from} (${o.ip}) wants to send you $n file${if (n == 1) "" else "s"}" +
                        (if (o.total > 0) " (${humanSize(o.total.toDouble())})." else "."))
                    o.files.take(6).forEach { (fname, _) -> Text("• $fname", style = MaterialTheme.typography.bodySmall, maxLines = 1) }
                    if (n > 6) Text("and ${n - 6} more", style = MaterialTheme.typography.bodySmall)
                }
            },
            confirmButton = { Button(onClick = { share.answerOffer(o.id, true) }) { Text("Accept") } },
            dismissButton = { TextButton(onClick = { share.answerOffer(o.id, false) }) { Text("Decline") } },
        )
    }
    share.pendingSend?.let { p ->
        val n = p.names.size
        AlertDialog(
            onDismissRequest = { share.cancelSend() },
            title = { Text("Send to ${p.peer.name}?") },
            text = {
                Column {
                    Text("Send $n file${if (n == 1) "" else "s"}" +
                        (if (p.total > 0) " (${humanSize(p.total.toDouble())})" else "") +
                        " to ${p.peer.name} (${p.peer.ip})?")
                    p.names.take(6).forEach { Text("• $it", style = MaterialTheme.typography.bodySmall, maxLines = 1) }
                    if (n > 6) Text("and ${n - 6} more", style = MaterialTheme.typography.bodySmall)
                }
            },
            confirmButton = { Button(onClick = { share.confirmSend() }) { Text("Yes, send") } },
            dismissButton = { TextButton(onClick = { share.cancelSend() }) { Text("Cancel") } },
        )
    }
    val peers = share.peers.values.sortedBy { it.name }

    LazyColumn(
        modifier = modifier.fillMaxSize().padding(horizontal = 16.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        item {
            Spacer(Modifier.height(8.dp))
            Text("LanShare", style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.Bold)
            Text(
                "This phone: ${share.name} · ${share.myIp.ifEmpty { "no Wi-Fi" }}" +
                    (if (share.port != HTTP_PORT) ":${share.port}" else "") + " · v${Updater.currentName(context)}",
                style = MaterialTheme.typography.bodySmall,
            )
            TextButton(onClick = { Updater.check(context) }, enabled = !Updater.busy, contentPadding = PaddingValues(0.dp)) {
                Text("Check for updates")
            }
        }
        val update = Updater.available
        val updateStatus = Updater.status
        if (update != null || updateStatus != null) item {
            Card(Modifier.fillMaxWidth()) {
                Column(Modifier.padding(16.dp)) {
                    if (update != null) {
                        Text("LanShare ${update.versionName} is available", fontWeight = FontWeight.SemiBold)
                        if (update.notes.isNotBlank()) Text(update.notes, style = MaterialTheme.typography.bodySmall)
                    }
                    if (updateStatus != null) Text(updateStatus, style = MaterialTheme.typography.bodySmall)
                    if (update != null) Button(onClick = { Updater.install(context) }, enabled = !Updater.busy,
                        modifier = Modifier.padding(top = 8.dp)) { Text("Update now") }
                }
            }
        }
        item {
            Card(Modifier.fillMaxWidth()) {
                Column(Modifier.padding(16.dp)) {
                    Text("Devices on this Wi-Fi", fontWeight = FontWeight.SemiBold)
                    if (remember(tick) { localNetworkBlocked(context) }) {
                        Text(
                            "Android is not letting LanShare reach other devices. Allow \"Nearby devices\" or \"Local network\" in its permissions.",
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.error,
                            modifier = Modifier.padding(top = 8.dp),
                        )
                        OutlinedButton(onClick = {
                            context.startActivity(Intent(android.provider.Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                                Uri.parse("package:" + context.packageName)).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
                        }) { Text("Open app settings") }
                    } else if (peers.isEmpty()) {
                        Text(
                            "Looking for devices… open LanShare on the laptop or other phone too.",
                            style = MaterialTheme.typography.bodySmall,
                            modifier = Modifier.padding(top = 8.dp),
                        )
                    }
                    peers.forEach { p ->
                        Row(
                            Modifier.fillMaxWidth().clickable { share.selectedPeer = p.id }.padding(vertical = 4.dp),
                            verticalAlignment = Alignment.CenterVertically,
                        ) {
                            RadioButton(selected = share.selectedPeer == p.id, onClick = { share.selectedPeer = p.id })
                            Icon(
                                painterResource(
                                    when (p.device) {
                                        "laptop" -> R.drawable.ic_device_laptop
                                        "phone" -> R.drawable.ic_device_phone
                                        else -> R.drawable.ic_device_unknown
                                    }
                                ),
                                contentDescription = p.device,
                                tint = MaterialTheme.colorScheme.primary,
                                modifier = Modifier.size(26.dp),
                            )
                            Spacer(Modifier.width(10.dp))
                            Column(Modifier.weight(1f)) {
                                Text(p.name, fontWeight = FontWeight.Medium)
                                Text(
                                    when (p.device) { "laptop" -> "Laptop"; "phone" -> "Phone"; else -> "Device" },
                                    style = MaterialTheme.typography.bodySmall,
                                )
                            }
                            Text(p.ip, style = MaterialTheme.typography.bodySmall)
                        }
                    }
                    Row(Modifier.padding(top = 8.dp), verticalAlignment = Alignment.CenterVertically) {
                        OutlinedTextField(
                            value = manualIp,
                            onValueChange = { manualIp = it },
                            label = { Text("Add by IP") },
                            singleLine = true,
                            modifier = Modifier.weight(1f),
                        )
                        Spacer(Modifier.width(8.dp))
                        OutlinedButton(onClick = { share.addManual(manualIp); manualIp = "" }) { Text("Add") }
                    }
                }
            }
        }
        item {
            val target = peers.firstOrNull { it.id == share.selectedPeer }
            if (target == null) {
                Text("Pick a device above to send to.", style = MaterialTheme.typography.bodySmall)
            } else {
                Text("Send to ${target.name}", fontWeight = FontWeight.SemiBold)
            }
            Row(Modifier.fillMaxWidth().padding(top = 8.dp), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Button(onClick = pickMedia, enabled = target != null, modifier = Modifier.weight(1f)) {
                    Text("Photos & videos")
                }
                OutlinedButton(onClick = pickFiles, enabled = target != null, modifier = Modifier.weight(1f)) {
                    Text("Files")
                }
            }
        }
        item {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Text("Accept incoming files", Modifier.weight(1f))
                Switch(checked = share.receiving, onCheckedChange = { share.receiving = it })
            }
            Text("Received files are saved in Downloads/LanShare.", style = MaterialTheme.typography.bodySmall)
            Row(Modifier.padding(top = 8.dp), verticalAlignment = Alignment.CenterVertically) {
                Text("Let laptops browse this phone", Modifier.weight(1f))
                Switch(checked = share.browsable, onCheckedChange = allowBrowse)
            }
            Text(
                if (share.browsable) "On: your LanShare laptops on this Wi-Fi can see and download your photos, videos and received files while this app is open."
                else "Off: laptops can't look at this phone.",
                style = MaterialTheme.typography.bodySmall,
            )
        }
        if (share.transfers.isNotEmpty()) {
            item {
                HorizontalDivider()
                Row(Modifier.fillMaxWidth().padding(top = 8.dp), verticalAlignment = Alignment.CenterVertically) {
                    Text("History", fontWeight = FontWeight.SemiBold, modifier = Modifier.weight(1f))
                    TextButton(onClick = { confirmClear = true }) { Text("Clear history") }
                }
            }
        }
        items(share.transfers, key = { it.key }) { t -> TransferRow(t, tick, onOpen = open) }
        item { Spacer(Modifier.height(24.dp)) }
    }
}

@Composable
fun TransferRow(t: Transfer, @Suppress("UNUSED_PARAMETER") tick: Long, onOpen: (Transfer) -> Unit) {
    val canOpen = t.status == Transfer.Status.DONE && t.uri != null
    Column(Modifier.fillMaxWidth().clickable(enabled = canOpen) { onOpen(t) }.padding(vertical = 4.dp)) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            Text(t.name, fontWeight = FontWeight.Medium, modifier = Modifier.weight(1f))
            if (canOpen) Text("Open", style = MaterialTheme.typography.labelMedium, color = MaterialTheme.colorScheme.primary)
        }
        val dir = if (t.incoming) "from ${t.other}" else "to ${t.other}"
        val detail = when (t.status) {
            Transfer.Status.WAITING -> t.note ?: "waiting"
            Transfer.Status.RUNNING -> t.note ?: "${humanSize(t.done.toDouble())} / ${humanSize(t.total.toDouble())} · ${humanSize(t.bytesPerSec)}/s"
            Transfer.Status.DONE -> "done · ${humanSize(t.total.toDouble())} · ${whenText(t.startedAt)}"
            Transfer.Status.FAILED -> "failed: ${t.error ?: "unknown error"} · ${whenText(t.startedAt)}"
        }
        Text(
            "$dir · $detail",
            style = MaterialTheme.typography.bodySmall,
            color = if (t.status == Transfer.Status.FAILED) Color(0xFFDC2626) else Color.Unspecified,
        )
        LinearProgressIndicator(
            progress = { if (t.status == Transfer.Status.DONE) 1f else t.fraction },
            modifier = Modifier.fillMaxWidth().padding(top = 4.dp),
        )
    }
}

private fun whenText(millis: Long): String =
    java.text.DateFormat.getDateTimeInstance(java.text.DateFormat.SHORT, java.text.DateFormat.SHORT)
        .format(java.util.Date(millis))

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
