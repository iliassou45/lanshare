package com.example.wifisharinglaptop

import android.app.DownloadManager
import android.content.Intent
import android.net.Uri
import android.provider.Settings
import android.util.Size
import androidx.activity.compose.BackHandler
import androidx.annotation.DrawableRes
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.selection.selectable
import androidx.compose.foundation.selection.toggleable
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.ImageBitmap
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.withContext
import java.text.DateFormat
import java.util.Calendar
import java.util.Date

private enum class Tab(val label: String, @param:DrawableRes val icon: Int) {
    SEND("Share", R.drawable.ic_send), HISTORY("History", R.drawable.ic_history), SETTINGS("Settings", R.drawable.ic_settings)
}

private val Transfer.active get() = status == Transfer.Status.WAITING || status == Transfer.Status.RUNNING

private val cardShape = RoundedCornerShape(16.dp)

@Composable
fun LanShareApp(share: LanShare, pickMedia: () -> Unit, pickFiles: () -> Unit, pickFolder: () -> Unit, allowBrowse: (Boolean) -> Unit) {
    val context = LocalContext.current
    var tab by rememberSaveable { mutableStateOf(Tab.SEND) }
    var viewing by remember { mutableStateOf<Transfer?>(null) }
    var reading by remember { mutableStateOf<Transfer?>(null) }
    val open: (Transfer) -> Unit = { t ->
        if (t.text != null) reading = t
        else {
            val mime = share.mimeOf(t)
            if (mime.startsWith("image/") || mime.startsWith("video/")) viewing = t else openWithApp(context, t, mime)
        }
    }
    BackHandler(enabled = tab != Tab.SEND) { tab = Tab.SEND }
    Scaffold(
        bottomBar = {
            NavigationBar {
                Tab.entries.forEach { t ->
                    NavigationBarItem(
                        selected = tab == t, onClick = { tab = t },
                        icon = { Icon(painterResource(t.icon), contentDescription = null) }, label = { Text(t.label) },
                    )
                }
            }
        },
    ) { inner ->
        Box(
            Modifier.fillMaxSize().padding(inner).consumeWindowInsets(inner).imePadding(),
            contentAlignment = Alignment.TopCenter,
        ) {
            val page = Modifier.widthIn(max = 640.dp).fillMaxSize()
            when (tab) {
                Tab.SEND -> SendScreen(share, page, pickMedia, pickFiles, pickFolder, open,
                    showHistory = { tab = Tab.HISTORY }, showSettings = { tab = Tab.SETTINGS })
                Tab.HISTORY -> HistoryScreen(share, page, open)
                Tab.SETTINGS -> SettingsScreen(share, page, allowBrowse)
            }
        }
    }
    viewing?.let { v -> MediaViewer(v, share.mimeOf(v), onClose = { viewing = null }) }
    reading?.let { t ->
        TextViewer(share, (if (t.incoming) "Text from " else "Text to ") + t.other, t.text ?: "", copied = false) { reading = null }
    }
    Questions(share)
}

/** "X wants to send you files", "Send to X?", texts that arrived and what another app shared, over any screen. */
@Composable
private fun Questions(share: LanShare) {
    share.texts.firstOrNull()?.let { t ->
        TextViewer(share, "Text from ${t.from}", t.text, t.copied) { share.closeText(t.key) }
    }
    share.shared?.let { ShareChooser(share, it) }
    share.offers.firstOrNull()?.let { o ->
        var always by remember(o.id) { mutableStateOf(false) }
        AlertDialog(
            onDismissRequest = {},   // must answer: Accept or Decline
            title = { Text("Incoming files") },
            text = {
                Column {
                    FileList("${o.from} (${o.ip}) wants to send you ${count(o.files.size)}" +
                        (if (o.total > 0) " (${humanSize(o.total.toDouble())})." else "."), o.files.map { it.first })
                    Spacer(Modifier.height(12.dp))
                    if (o.senderId != null && o.keyHash != null) Row(
                        Modifier.fillMaxWidth().clip(RoundedCornerShape(8.dp)).toggleable(always, role = Role.Checkbox) { always = it }.padding(vertical = 8.dp),
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        Checkbox(always, onCheckedChange = null)
                        Spacer(Modifier.width(12.dp))
                        Text("Always accept from ${o.from}", color = MaterialTheme.colorScheme.onSurface)
                    } else Text("To always accept from this device, update LanShare on it first.", style = MaterialTheme.typography.bodySmall)
                }
            },
            confirmButton = { Button(onClick = { share.answerOffer(o.id, true, always) }) { Text("Accept") } },
            dismissButton = { TextButton(onClick = { share.answerOffer(o.id, false) }) { Text("Decline") } },
        )
    }
    share.folderError?.let { e ->
        AlertDialog(
            onDismissRequest = { share.folderError = null },
            title = { Text("Can't send this folder") },
            text = { Text(e) },
            confirmButton = { TextButton(onClick = { share.folderError = null }) { Text("OK") } },
        )
    }
    share.pendingSend?.let { p ->
        AlertDialog(
            onDismissRequest = { share.cancelSend() },
            title = { Text("Send to ${p.peer.name}?") },
            text = {
                val size = if (p.total > 0) " (${humanSize(p.total.toDouble())})" else ""
                if (p.folder != null) FileList("Folder \"${p.folder}\": ${count(p.names.size)}$size to ${p.peer.ip}. It arrives as the same folder.",
                    p.names.map { it.substringAfter('/') })
                else FileList(count(p.names.size) + size + " to ${p.peer.ip}", p.names)
            },
            confirmButton = { Button(onClick = { share.confirmSend() }) { Text("Yes, send") } },
            dismissButton = { TextButton(onClick = { share.cancelSend() }) { Text("Cancel") } },
        )
    }
}

@Composable
private fun FileList(intro: String, names: List<String>) = Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
    Text(intro)
    names.take(6).forEach {
        Row(verticalAlignment = Alignment.CenterVertically) {
            Icon(painterResource(iconFor(it)), null, Modifier.size(18.dp), tint = MaterialTheme.colorScheme.primary)
            Spacer(Modifier.width(8.dp))
            Text(it, style = MaterialTheme.typography.bodyMedium, maxLines = 1, overflow = TextOverflow.Ellipsis)
        }
    }
    if (names.size > 6) Text("and ${names.size - 6} more", style = MaterialTheme.typography.bodyMedium)
}

// ---------------------------------------------------------------------- Send
@Composable
private fun SendScreen(
    share: LanShare, modifier: Modifier, pickMedia: () -> Unit, pickFiles: () -> Unit, pickFolder: () -> Unit,
    open: (Transfer) -> Unit, showHistory: () -> Unit, showSettings: () -> Unit,
) {
    val context = LocalContext.current
    val tick = rememberTick()
    var adding by remember { mutableStateOf(false) }
    var writing by remember { mutableStateOf(false) }
    if (writing) share.selectedPeer?.let { share.peers[it] }?.let { p ->
        ComposeText(p.name, onClose = { writing = false }) { share.sendText(p, it) }
    } ?: run { writing = false }
    if (adding) TextDialog("Add a device by IP", "IP address, for example 192.168.1.4", "", "Add", onClose = { adding = false }) { share.addManual(it) }
    val peers = share.peers.values.sortedBy { it.name }
    val target = peers.firstOrNull { it.id == share.selectedPeer }
    val blocked = remember(tick) { localNetworkBlocked(context) }
    LazyColumn(modifier, contentPadding = PaddingValues(16.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
        item {
            PageTitle("LanShare")
            Text("${share.name} · ${share.myIp.ifEmpty { "no Wi-Fi" }}", style = MaterialTheme.typography.bodyMedium, color = muted())
        }
        if (Updater.available != null) item { UpdateCard() }
        if (!share.receiving) item { Notice("This phone is not accepting files.", "Open settings", showSettings) }
        if (blocked) item {
            Notice("Android is not letting LanShare reach other devices. Allow \"Nearby devices\" or \"Local network\" in its permissions.", "Open app settings") {
                context.startActivity(Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:" + context.packageName))
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
            }
        }
        item {
            Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
                SectionTitle("Devices on this Wi-Fi", Modifier.weight(1f))
                TextButton(onClick = { adding = true }) {
                    Icon(painterResource(R.drawable.ic_add), null, Modifier.size(18.dp))
                    Spacer(Modifier.width(6.dp))
                    Text("Add by IP")
                }
            }
        }
        if (peers.isEmpty()) item {
            Panel {
                Row(Modifier.padding(20.dp), verticalAlignment = Alignment.CenterVertically) {
                    CircularProgressIndicator(Modifier.size(24.dp), strokeWidth = 2.5.dp)
                    Spacer(Modifier.width(16.dp))
                    Column {
                        Text("Looking for devices…", fontWeight = FontWeight.Medium)
                        Text("Open LanShare on the laptop or other phone too.", style = MaterialTheme.typography.bodyMedium, color = muted())
                    }
                }
            }
        }
        items(peers, key = { it.id }) { p -> DeviceCard(p, p.id == target?.id) { share.selectedPeer = p.id } }
        item {
            Column(Modifier.padding(top = 4.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                SectionTitle(if (target == null) "Choose a device to send to" else "Send to ${target.name}")
                Row(horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                    SendButton("Photos & videos", R.drawable.ic_image, target != null, Modifier.weight(1f), pickMedia)
                    SendButton("Files", R.drawable.ic_file, target != null, Modifier.weight(1f), pickFiles)
                }
                Row(horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                    SendButton(if (share.scanning) "Reading folder…" else "Folder", R.drawable.ic_folder,
                        target != null && !share.scanning, Modifier.weight(1f), pickFolder)
                    SendButton("Text or link", R.drawable.ic_text, target != null, Modifier.weight(1f)) { writing = true }
                }
            }
        }
        val active = share.transfers.filter { it.active }
        val shown = active + share.transfers.filter { !it.active }.take(3)
        if (shown.isNotEmpty()) {
            item {
                Row(Modifier.fillMaxWidth().padding(top = 4.dp), verticalAlignment = Alignment.CenterVertically) {
                    SectionTitle(if (active.isEmpty()) "Recent" else "Transfers", Modifier.weight(1f))
                    TextButton(onClick = showHistory) { Text("See all") }
                }
            }
            items(shown, key = { it.key }) { TransferCard(it, tick, showDate = true, onOpen = open) }
        }
    }
}

@Composable
private fun DeviceCard(p: Peer, selected: Boolean, onClick: () -> Unit) {
    val colors = MaterialTheme.colorScheme
    Surface(
        shape = cardShape,
        color = if (selected) colors.primaryContainer else colors.surfaceContainer,
        border = BorderStroke(if (selected) 2.dp else 1.dp, if (selected) colors.primary else colors.outlineVariant),
        modifier = Modifier.fillMaxWidth().clip(cardShape).selectable(selected, role = Role.RadioButton, onClick = onClick),
    ) {
        Row(Modifier.padding(16.dp), verticalAlignment = Alignment.CenterVertically) {
            Icon(
                painterResource(when (p.device) {
                    "laptop" -> R.drawable.ic_device_laptop
                    "phone" -> R.drawable.ic_device_phone
                    else -> R.drawable.ic_device_unknown
                }),
                null, Modifier.size(28.dp), tint = colors.primary,
            )
            Spacer(Modifier.width(14.dp))
            Column(Modifier.weight(1f)) {
                Text(p.name, fontWeight = FontWeight.SemiBold, maxLines = 1, overflow = TextOverflow.Ellipsis,
                    color = if (selected) colors.onPrimaryContainer else colors.onSurface)
                Text(when (p.device) { "laptop" -> "Laptop"; "phone" -> "Phone"; else -> "Device" } + " · ${p.ip}",
                    style = MaterialTheme.typography.bodyMedium, color = if (selected) colors.onPrimaryContainer else muted())
            }
            if (selected) Icon(painterResource(R.drawable.ic_check), null, tint = colors.primary)
        }
    }
}

@Composable
private fun SendButton(label: String, @DrawableRes icon: Int, enabled: Boolean, modifier: Modifier, onClick: () -> Unit) =
    Button(onClick, modifier.heightIn(min = 56.dp), enabled = enabled, shape = cardShape, contentPadding = PaddingValues(12.dp)) {
        Icon(painterResource(icon), null, Modifier.size(20.dp))
        Spacer(Modifier.width(8.dp))
        Text(label, textAlign = TextAlign.Center)
    }

/** Another app shared files or a link with LanShare: pick the device, and it is sent at once. */
@Composable
private fun ShareChooser(share: LanShare, s: Shared) {
    val peers = share.peers.values.sortedBy { it.name }
    val what = when {
        s.uris.isEmpty() -> if (isLink(s.text ?: "")) "this link" else "this text"
        else -> count(s.uris.size)
    }
    AlertDialog(
        onDismissRequest = { share.shared = null },
        title = { Text("Send $what to…") },
        text = {
            Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                if (s.uris.isEmpty()) Text(s.text ?: "", maxLines = 3, overflow = TextOverflow.Ellipsis,
                    style = MaterialTheme.typography.bodyMedium, color = muted())
                if (peers.isEmpty()) Row(Modifier.padding(vertical = 12.dp), verticalAlignment = Alignment.CenterVertically) {
                    CircularProgressIndicator(Modifier.size(22.dp), strokeWidth = 2.5.dp)
                    Spacer(Modifier.width(14.dp))
                    Text("Looking for devices… Open LanShare on the laptop or other phone too.", style = MaterialTheme.typography.bodyMedium)
                }
                Column(Modifier.heightIn(max = 360.dp).verticalScroll(rememberScrollState()), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    peers.forEach { p -> DeviceCard(p, false) { share.sendShared(p) } }
                }
            }
        },
        confirmButton = {},
        dismissButton = { TextButton(onClick = { share.shared = null }) { Text("Cancel") } },
    )
}

/** Write or paste a text or link and send it to [to]. */
@Composable
private fun ComposeText(to: String, onClose: () -> Unit, onSend: (String) -> Unit) {
    val context = LocalContext.current
    var text by rememberSaveable { mutableStateOf("") }
    AlertDialog(
        onDismissRequest = onClose,
        title = { Text("Send text to $to") },
        text = {
            Column {
                OutlinedTextField(
                    text, { text = it.take(TEXT_MAX) }, minLines = 3, maxLines = 8, modifier = Modifier.fillMaxWidth(),
                    placeholder = { Text("Type or paste text or a link") },
                )
                TextButton(onClick = {
                    val cm = context.getSystemService(android.content.Context.CLIPBOARD_SERVICE) as android.content.ClipboardManager
                    val clip = cm.primaryClip?.takeIf { it.itemCount > 0 }?.getItemAt(0)?.coerceToText(context)?.toString()
                    if (!clip.isNullOrEmpty()) text = clip.take(TEXT_MAX)
                    else android.widget.Toast.makeText(context, "The clipboard has no text.", android.widget.Toast.LENGTH_SHORT).show()
                }, contentPadding = PaddingValues(horizontal = 0.dp)) { Text("Paste from clipboard") }
            }
        },
        confirmButton = { Button(onClick = { onSend(text); onClose() }, enabled = text.isNotBlank()) { Text("Send") } },
        dismissButton = { TextButton(onClick = onClose) { Text("Cancel") } },
    )
}

/** A received or sent text, with Copy and, for a web link, Open link. */
@Composable
private fun TextViewer(share: LanShare, title: String, text: String, copied: Boolean, onClose: () -> Unit) {
    val context = LocalContext.current
    AlertDialog(
        onDismissRequest = onClose,
        title = { Text(title) },
        text = {
            Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                if (copied) Text("Already copied. Paste it anywhere.", style = MaterialTheme.typography.bodyMedium, color = muted())
                Surface(shape = RoundedCornerShape(10.dp), color = MaterialTheme.colorScheme.surfaceContainerHighest) {
                    androidx.compose.foundation.text.selection.SelectionContainer {
                        Text(text, Modifier.heightIn(max = 320.dp).verticalScroll(rememberScrollState()).padding(12.dp))
                    }
                }
            }
        },
        confirmButton = {
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                if (isLink(text)) TextButton(onClick = {
                    runCatching {
                        context.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(text.trim())).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
                    }.onFailure { android.widget.Toast.makeText(context, "No app on this phone can open this link", android.widget.Toast.LENGTH_LONG).show() }
                }) { Text("Open link") }
                Button(onClick = {
                    if (share.copyText(text) && android.os.Build.VERSION.SDK_INT < 33)   // Android 13+ shows its own message
                        android.widget.Toast.makeText(context, "Copied", android.widget.Toast.LENGTH_SHORT).show()
                    onClose()
                }) { Text("Copy") }
            }
        },
        dismissButton = { TextButton(onClick = onClose) { Text("Close") } },
    )
}

// ---------------------------------------------------------------------- History
private val documents = setOf("pdf", "doc", "docx", "odt", "rtf", "txt", "md", "xls", "xlsx", "ods", "csv", "ppt", "pptx", "odp", "epub")
private val filters = listOf("All", "Received", "Sent", "Photos", "Videos", "Documents", "Folders", "Text", "Failed")

@Composable
private fun HistoryScreen(share: LanShare, modifier: Modifier, open: (Transfer) -> Unit) {
    val tick = rememberTick()
    var query by rememberSaveable { mutableStateOf("") }
    var filter by rememberSaveable { mutableStateOf("All") }
    var clearing by remember { mutableStateOf(false) }
    if (clearing) AlertDialog(
        onDismissRequest = { clearing = false },
        title = { Text("Clear history?") },
        text = { Text("This removes the list of sent and received files. The files themselves are not deleted.") },
        confirmButton = { TextButton(onClick = { share.clearHistory(); clearing = false }) { Text("Clear") } },
        dismissButton = { TextButton(onClick = { clearing = false }) { Text("Cancel") } },
    )
    val words = query.trim().split(" ").filter { it.isNotEmpty() }
    val found = share.transfers.filter { t ->
        when (filter) {
            "Received" -> t.incoming
            "Sent" -> !t.incoming
            "Photos" -> t.text == null && iconFor(t.name) == R.drawable.ic_image
            "Videos" -> t.text == null && iconFor(t.name) == R.drawable.ic_video
            "Documents" -> t.text == null && t.name.substringAfterLast('.', "").lowercase() in documents
            "Folders" -> t.text == null && '/' in t.name
            "Text" -> t.text != null
            "Failed" -> t.status == Transfer.Status.FAILED
            else -> true
        } && words.all { t.name.contains(it, ignoreCase = true) || t.other.contains(it, ignoreCase = true) || t.text?.contains(it, ignoreCase = true) == true }
    }
    LazyColumn(modifier, contentPadding = PaddingValues(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
        item {
            Row(verticalAlignment = Alignment.CenterVertically) {
                PageTitle("History", Modifier.weight(1f))
                if (share.transfers.any { !it.active }) TextButton(onClick = { clearing = true }) { Text("Clear history") }
            }
        }
        if (share.transfers.isEmpty()) {
            item { Empty(R.drawable.ic_history, "Nothing here yet", "Files you send and receive will show up here.") }
            return@LazyColumn
        }
        item(key = "search") {
            OutlinedTextField(
                value = query, onValueChange = { query = it }, singleLine = true, modifier = Modifier.fillMaxWidth(),
                placeholder = { Text("Search files or devices") }, shape = cardShape,
                colors = OutlinedTextFieldDefaults.colors(
                    unfocusedContainerColor = MaterialTheme.colorScheme.surfaceContainer,
                    focusedContainerColor = MaterialTheme.colorScheme.surfaceContainer,
                ),
                leadingIcon = { Icon(painterResource(R.drawable.ic_search), null) },
                trailingIcon = if (query.isEmpty()) null else {
                    { IconButton(onClick = { query = "" }) { Icon(painterResource(R.drawable.ic_close), "Clear search") } }
                },
            )
            Row(Modifier.horizontalScroll(rememberScrollState()).padding(top = 4.dp), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                filters.forEach { f -> FilterChip(selected = filter == f, onClick = { filter = f }, label = { Text(f) }) }
            }
        }
        if (found.isEmpty()) item {
            Empty(R.drawable.ic_search, "No files found", if (words.isEmpty()) "Nothing in \"$filter\"." else "Try another word or filter.")
        }
        found.groupBy { dayText(it.startedAt) }.forEach { (day, list) ->
            item(key = "day $day") { SectionTitle(day, Modifier.padding(top = 6.dp)) }
            items(list, key = { it.key }) { TransferCard(it, tick, showDate = false, onOpen = open) }
        }
    }
}

@Composable
private fun TransferCard(t: Transfer, @Suppress("UNUSED_PARAMETER") tick: Long, showDate: Boolean, onOpen: (Transfer) -> Unit) {
    val canOpen = (t.status == Transfer.Status.DONE && t.uri != null) || (t.text != null && !t.active)
    val failed = t.status == Transfer.Status.FAILED
    Panel(Modifier.clip(cardShape).clickable(enabled = canOpen, onClickLabel = "Open") { onOpen(t) }) {
        Row(Modifier.padding(12.dp), verticalAlignment = Alignment.CenterVertically) {
            Thumbnail(t)
            Spacer(Modifier.width(12.dp))
            Column(Modifier.weight(1f)) {
                Text(t.name, fontWeight = FontWeight.Medium, maxLines = 1, overflow = TextOverflow.MiddleEllipsis)
                Text(if (t.incoming) "From ${t.other}" else "To ${t.other}", style = MaterialTheme.typography.bodyMedium, color = muted(),
                    maxLines = 1, overflow = TextOverflow.Ellipsis)
                val time = if (showDate) whenText(t.startedAt) else DateFormat.getTimeInstance(DateFormat.SHORT).format(Date(t.startedAt))
                Text(
                    when (t.status) {
                        Transfer.Status.WAITING -> t.note ?: "Waiting"
                        Transfer.Status.RUNNING -> t.note ?: "${humanSize(t.done.toDouble())} of ${humanSize(t.total.toDouble())} · ${humanSize(t.bytesPerSec)}/s"
                        Transfer.Status.DONE -> (if (t.text == null) humanSize(t.total.toDouble()) else if (isLink(t.text)) "Link" else "Text") + " · $time"
                        Transfer.Status.FAILED -> "Failed: ${t.error ?: "unknown error"} · $time"
                    },
                    style = MaterialTheme.typography.bodySmall, color = if (failed) MaterialTheme.colorScheme.error else muted(),
                )
                if (t.active) LinearProgressIndicator(progress = { t.fraction }, modifier = Modifier.fillMaxWidth().padding(top = 8.dp))
            }
            if (canOpen) Text("Open", Modifier.padding(start = 10.dp), style = MaterialTheme.typography.labelLarge, color = MaterialTheme.colorScheme.primary)
        }
    }
}

/** A small picture for photos and videos, otherwise an icon for the kind of file. */
@Composable
private fun Thumbnail(t: Transfer) {
    val context = LocalContext.current
    val icon = if (t.text != null) R.drawable.ic_text else iconFor(t.name)
    val picture = t.status == Transfer.Status.DONE && t.uri != null && (icon == R.drawable.ic_image || icon == R.drawable.ic_video)
    val bitmap by produceState<ImageBitmap?>(null, t.uri, picture) {
        value = if (!picture) null else withContext(Dispatchers.IO) {
            runCatching { context.contentResolver.loadThumbnail(Uri.parse(t.uri), Size(160, 160), null).asImageBitmap() }.getOrNull()
        }
    }
    Box(
        Modifier.size(48.dp).clip(RoundedCornerShape(12.dp)).background(MaterialTheme.colorScheme.primaryContainer),
        contentAlignment = Alignment.Center,
    ) {
        val b = bitmap
        if (b != null) Image(b, null, Modifier.fillMaxSize(), contentScale = ContentScale.Crop)
        else Icon(painterResource(icon), null, tint = MaterialTheme.colorScheme.onPrimaryContainer)
    }
}

// ---------------------------------------------------------------------- Settings
@Composable
private fun SettingsScreen(share: LanShare, modifier: Modifier, allowBrowse: (Boolean) -> Unit) {
    val context = LocalContext.current
    var renaming by remember { mutableStateOf(false) }
    var removing by remember { mutableStateOf<Trusted?>(null) }
    removing?.let { t ->
        AlertDialog(
            onDismissRequest = { removing = null },
            title = { Text("Stop trusting ${t.name}?") },
            text = { Text("LanShare will ask again before accepting files from it.") },
            confirmButton = { TextButton(onClick = { share.untrust(t.id); removing = null }) { Text("Remove") } },
            dismissButton = { TextButton(onClick = { removing = null }) { Text("Cancel") } },
        )
    }
    if (renaming) TextDialog("Name of this phone", "Leave empty to use the phone's own name", share.name, "Save", onClose = { renaming = false }) { share.rename(it) }
    LazyColumn(modifier, contentPadding = PaddingValues(16.dp), verticalArrangement = Arrangement.spacedBy(16.dp)) {
        item { PageTitle("Settings") }
        item {
            Group("This phone") {
                Row(Modifier.fillMaxWidth().clickable { renaming = true }.padding(16.dp), verticalAlignment = Alignment.CenterVertically) {
                    Labels("Name", share.name, Modifier.weight(1f))
                    Icon(painterResource(R.drawable.ic_edit), "Change name", Modifier.size(20.dp), tint = MaterialTheme.colorScheme.primary)
                }
                Line()
                Labels("Address", if (share.myIp.isEmpty()) "No Wi-Fi" else share.myIp + (if (share.port != HTTP_PORT) ":${share.port}" else ""),
                    Modifier.padding(16.dp))
            }
        }
        item {
            Group("Appearance") {
                listOf("system" to "Same as phone", "light" to "Light", "dark" to "Dark").forEach { (key, label) ->
                    Row(
                        Modifier.fillMaxWidth().selectable(share.theme == key, role = Role.RadioButton) { share.updateTheme(key) }
                            .padding(horizontal = 16.dp, vertical = 14.dp),
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        RadioButton(selected = share.theme == key, onClick = null)
                        Spacer(Modifier.width(14.dp))
                        Text(label)
                    }
                }
            }
        }
        item {
            Group("Receiving") {
                Toggle("Accept files", "You are asked first, unless the device is trusted.", share.receiving) { share.updateReceiving(it) }
                Line()
                Toggle("Receive in the background", "Also while another app is open or the screen is off. Uses more battery.", share.background) {
                    share.updateBackground(it)
                    ReceiveService.sync(context, it)
                }
                Line()
                Row(Modifier.fillMaxWidth().padding(16.dp), verticalAlignment = Alignment.CenterVertically) {
                    Labels("Saved in", "Downloads/LanShare", Modifier.weight(1f))
                    TextButton(onClick = {
                        runCatching { context.startActivity(Intent(DownloadManager.ACTION_VIEW_DOWNLOADS).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)) }
                    }) { Text("Open Downloads") }
                }
            }
        }
        item {
            Group("Trusted devices") {
                if (share.trusted.isEmpty()) Text(
                    "None yet. When a device sends you files, tick \"Always accept\" to stop being asked.",
                    Modifier.padding(16.dp), style = MaterialTheme.typography.bodyMedium, color = muted(),
                )
                share.trusted.values.sortedBy { it.name.lowercase() }.forEachIndexed { i, t ->
                    if (i > 0) Line()
                    Row(Modifier.fillMaxWidth().padding(start = 16.dp, end = 8.dp, top = 8.dp, bottom = 8.dp), verticalAlignment = Alignment.CenterVertically) {
                        Labels(t.name, "Files are accepted without asking", Modifier.weight(1f))
                        TextButton(onClick = { removing = t }) { Text("Remove") }
                    }
                }
            }
        }
        item {
            Group("Privacy") {
                Toggle(
                    "Let laptops browse this phone",
                    if (share.browsable) "LanShare laptops on this Wi-Fi can see and download your photos, videos and received files while this app is open."
                    else "Laptops can't look at this phone.",
                    share.browsable, allowBrowse,
                )
            }
        }
        item {
            Group("About") {
                Row(Modifier.fillMaxWidth().padding(16.dp), verticalAlignment = Alignment.CenterVertically) {
                    Labels("LanShare", "Version ${Updater.currentName(context)}", Modifier.weight(1f))
                    TextButton(onClick = { Updater.check(context) }, enabled = !Updater.busy) { Text("Check for updates") }
                }
                val status = Updater.status
                if (Updater.available == null && status != null)
                    Text(status, Modifier.padding(start = 16.dp, end = 16.dp, bottom = 16.dp), style = MaterialTheme.typography.bodyMedium, color = muted())
            }
        }
        if (Updater.available != null) item { UpdateCard() }
    }
}

@Composable
private fun Group(title: String, content: @Composable ColumnScope.() -> Unit) = Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
    SectionTitle(title)
    Panel { Column(content = content) }
}

@Composable
private fun Line() = HorizontalDivider(color = MaterialTheme.colorScheme.outlineVariant)

@Composable
private fun Toggle(title: String, text: String, checked: Boolean, onChange: (Boolean) -> Unit) =
    Row(Modifier.fillMaxWidth().toggleable(checked, role = Role.Switch, onValueChange = onChange).padding(16.dp), verticalAlignment = Alignment.CenterVertically) {
        Labels(title, text, Modifier.weight(1f))
        Spacer(Modifier.width(12.dp))
        Switch(checked, onCheckedChange = null)
    }

@Composable
private fun Labels(title: String, text: String, modifier: Modifier = Modifier) = Column(modifier) {
    Text(title)
    Text(text, style = MaterialTheme.typography.bodyMedium, color = muted())
}

// ---------------------------------------------------------------------- shared pieces
@Composable
private fun UpdateCard() {
    val context = LocalContext.current
    val u = Updater.available ?: return
    Surface(shape = cardShape, color = MaterialTheme.colorScheme.primaryContainer, modifier = Modifier.fillMaxWidth()) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
            Text("LanShare ${u.versionName} is available", fontWeight = FontWeight.SemiBold)
            if (u.notes.isNotBlank()) Text(u.notes, style = MaterialTheme.typography.bodyMedium)
            Updater.status?.let { Text(it, style = MaterialTheme.typography.bodyMedium) }
            Button(onClick = { Updater.install(context) }, enabled = !Updater.busy) { Text("Update now") }
        }
    }
}

@Composable
private fun Notice(text: String, action: String, onClick: () -> Unit) =
    Surface(shape = cardShape, color = MaterialTheme.colorScheme.errorContainer, modifier = Modifier.fillMaxWidth()) {
        Column(Modifier.padding(start = 16.dp, top = 14.dp, end = 16.dp, bottom = 4.dp)) {
            Text(text, style = MaterialTheme.typography.bodyMedium)
            TextButton(onClick, contentPadding = PaddingValues(0.dp)) {
                Text(action, color = MaterialTheme.colorScheme.onErrorContainer, fontWeight = FontWeight.SemiBold)
            }
        }
    }

@Composable
private fun Empty(@DrawableRes icon: Int, title: String, text: String) =
    Column(Modifier.fillMaxWidth().padding(vertical = 56.dp), horizontalAlignment = Alignment.CenterHorizontally) {
        Box(Modifier.size(72.dp).background(MaterialTheme.colorScheme.primaryContainer, CircleShape), contentAlignment = Alignment.Center) {
            Icon(painterResource(icon), null, Modifier.size(32.dp), tint = MaterialTheme.colorScheme.onPrimaryContainer)
        }
        Spacer(Modifier.height(16.dp))
        Text(title, style = MaterialTheme.typography.titleMedium)
        Text(text, style = MaterialTheme.typography.bodyMedium, color = muted(), textAlign = TextAlign.Center)
    }

@Composable
private fun TextDialog(title: String, hint: String, initial: String, action: String, onClose: () -> Unit, onDone: (String) -> Unit) {
    var text by remember { mutableStateOf(initial) }
    AlertDialog(
        onDismissRequest = onClose,
        title = { Text(title) },
        text = { OutlinedTextField(text, { text = it }, singleLine = true, supportingText = { Text(hint) }, modifier = Modifier.fillMaxWidth()) },
        confirmButton = { Button(onClick = { onDone(text); onClose() }) { Text(action) } },
        dismissButton = { TextButton(onClick = onClose) { Text("Cancel") } },
    )
}

@Composable
private fun Panel(modifier: Modifier = Modifier, content: @Composable () -> Unit) = Surface(
    shape = cardShape, color = MaterialTheme.colorScheme.surfaceContainer,
    border = BorderStroke(1.dp, MaterialTheme.colorScheme.outlineVariant), modifier = Modifier.fillMaxWidth().then(modifier), content = content,
)

@Composable
private fun PageTitle(text: String, modifier: Modifier = Modifier) =
    Text(text, modifier.semantics { heading() }, style = MaterialTheme.typography.headlineMedium, fontWeight = FontWeight.Bold)

@Composable
private fun SectionTitle(text: String, modifier: Modifier = Modifier) =
    Text(text, modifier.semantics { heading() }, style = MaterialTheme.typography.titleSmall, fontWeight = FontWeight.SemiBold)

@Composable
private fun muted(): Color = MaterialTheme.colorScheme.onSurfaceVariant

/** Changes twice a second, so speeds refresh even when nothing else does. */
@Composable
private fun rememberTick(): Long {
    var tick by remember { mutableLongStateOf(0L) }
    LaunchedEffect(Unit) { while (true) { delay(500); tick++ } }
    return tick
}

private fun count(n: Int) = "$n file${if (n == 1) "" else "s"}"

@DrawableRes
private fun iconFor(name: String): Int = when (name.substringAfterLast('.', "").lowercase()) {
    "jpg", "jpeg", "png", "gif", "webp", "heic", "heif", "bmp" -> R.drawable.ic_image
    "mp4", "mkv", "mov", "avi", "webm", "3gp", "m4v" -> R.drawable.ic_video
    "mp3", "wav", "m4a", "aac", "flac", "ogg", "opus" -> R.drawable.ic_audio
    else -> R.drawable.ic_file
}

private fun dayText(millis: Long): String {
    val day = Calendar.getInstance().apply { timeInMillis = millis }
    val now = Calendar.getInstance()
    fun same(c: Calendar) = c[Calendar.YEAR] == day[Calendar.YEAR] && c[Calendar.DAY_OF_YEAR] == day[Calendar.DAY_OF_YEAR]
    if (same(now)) return "Today"
    now.add(Calendar.DAY_OF_YEAR, -1)
    return if (same(now)) "Yesterday" else DateFormat.getDateInstance(DateFormat.LONG).format(day.time)
}

private fun whenText(millis: Long): String =
    DateFormat.getDateTimeInstance(DateFormat.SHORT, DateFormat.SHORT).format(Date(millis))
