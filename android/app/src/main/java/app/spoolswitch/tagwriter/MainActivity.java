package app.spoolswitch.tagwriter;

import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.app.PendingIntent;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.Context;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.nfc.NfcAdapter;
import android.nfc.Tag;
import android.nfc.tech.MifareClassic;
import android.os.Build;
import android.os.Bundle;
import android.os.Vibrator;
import android.text.InputType;
import android.view.Menu;
import android.view.MenuItem;
import android.webkit.JavascriptInterface;
import android.webkit.PermissionRequest;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.EditText;
import android.widget.Toast;

import org.json.JSONObject;

import java.util.Arrays;

/**
 * SpoolSwitch in a WebView, plus one native function for its Tags page: write the 16 bytes of block 4 (sector 1)
 * of a QIDI Box tag. Chrome can't do this itself, because Web NFC doesn't support MIFARE Classic.
 *
 * Only block 4 is ever written, never a sector trailer, so the keys and access bits of a tag can't be damaged.
 */
public class MainActivity extends Activity {
    private static final String PREFS = "spoolswitch";
    private static final String PREF_URL = "url";
    private static final int BLOCK_SECTOR = 1;                 // block 4 is the first block of sector 1
    private static final long WRITE_WINDOW_MS = 60_000;        // a write request waits this long for a tag
    private static final byte[] KEY_VENDOR = {(byte) 0xD3, (byte) 0xF7, (byte) 0xD3, (byte) 0xF7, (byte) 0xD3, (byte) 0xF7};

    private WebView web;
    private NfcAdapter nfc;
    private String baseUrl;
    private volatile byte[] pending;                           // 16 bytes waiting for a tag, or null
    private volatile long pendingAt;
    private volatile boolean reading;                          // a read of block 4 is waiting for a tag
    private volatile long readingAt;

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        nfc = NfcAdapter.getDefaultAdapter(this);

        web = new WebView(this);
        setContentView(web);
        WebSettings ws = web.getSettings();
        ws.setJavaScriptEnabled(true);
        ws.setDomStorageEnabled(true);
        ws.setMediaPlaybackRequiresUserGesture(false);
        web.addJavascriptInterface(new Bridge(), "Android");
        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri u = request.getUrl();
                Uri base = Uri.parse(baseUrl == null ? "" : baseUrl);
                if (u.getHost() != null && u.getHost().equals(base.getHost())) {
                    return false;                              // stays in the app
                }
                startActivity(new Intent(Intent.ACTION_VIEW, u));   // anything else opens in the browser
                return true;
            }
        });
        web.setWebChromeClient(new WebChromeClient() {
            @Override
            public void onPermissionRequest(final PermissionRequest request) {
                runOnUiThread(() -> request.grant(request.getResources()));   // the camera, for scanning labels
            }
        });
        web.setDownloadListener((url, ua, disposition, mime, length) ->
                startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(url))));

        if (Build.VERSION.SDK_INT >= 23 && checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.CAMERA}, 1);
        }

        baseUrl = getSharedPreferences(PREFS, MODE_PRIVATE).getString(PREF_URL, null);
        if (baseUrl == null) {
            askForUrl(true);
        } else {
            web.loadUrl(baseUrl + "/tags");
        }
        if (nfc == null) {
            Toast.makeText(this, "This phone has no NFC", Toast.LENGTH_LONG).show();
        } else if (!nfc.isEnabled()) {
            Toast.makeText(this, "Turn NFC on in the phone's settings", Toast.LENGTH_LONG).show();
        }
    }

    // ---- server address ---------------------------------------------------------------------
    private void askForUrl(final boolean first) {
        final EditText box = new EditText(this);
        box.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        box.setText(baseUrl == null ? "https://" : baseUrl);
        new AlertDialog.Builder(this)
                .setTitle("SpoolSwitch address")
                .setMessage("The address you open SpoolSwitch at, for example https://spoolswitch.example.com")
                .setView(box)
                .setCancelable(!first)
                .setPositiveButton("Open", (d, w) -> {
                    String u = box.getText().toString().trim();
                    if (u.isEmpty()) {
                        return;
                    }
                    if (!u.contains("://")) {
                        u = "https://" + u;
                    }
                    while (u.endsWith("/")) {
                        u = u.substring(0, u.length() - 1);
                    }
                    baseUrl = u;
                    getSharedPreferences(PREFS, MODE_PRIVATE).edit().putString(PREF_URL, u).apply();
                    web.loadUrl(u + "/tags");
                })
                .show();
    }

    @Override
    public boolean onCreateOptionsMenu(Menu menu) {
        menu.add(0, 1, 0, "Change address");
        menu.add(0, 2, 1, "Tags page");
        menu.add(0, 3, 2, "Slots page");
        return true;
    }

    @Override
    public boolean onOptionsItemSelected(MenuItem item) {
        if (item.getItemId() == 1) {
            askForUrl(false);
        } else if (baseUrl != null) {
            web.loadUrl(baseUrl + (item.getItemId() == 2 ? "/tags" : "/"));
        }
        return true;
    }

    @Override
    public void onBackPressed() {
        if (web.canGoBack()) {
            web.goBack();
        } else {
            super.onBackPressed();
        }
    }

    // ---- NFC --------------------------------------------------------------------------------
    @Override
    protected void onResume() {
        super.onResume();
        if (nfc == null) {
            return;
        }
        int flags = Build.VERSION.SDK_INT >= 31 ? PendingIntent.FLAG_MUTABLE : 0;
        PendingIntent pi = PendingIntent.getActivity(this, 0,
                new Intent(this, getClass()).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP), flags);
        IntentFilter[] filters = {new IntentFilter(NfcAdapter.ACTION_TECH_DISCOVERED)};
        String[][] techs = {{MifareClassic.class.getName()}};
        nfc.enableForegroundDispatch(this, pi, filters, techs);
    }

    @Override
    protected void onPause() {
        super.onPause();
        if (nfc != null) {
            nfc.disableForegroundDispatch(this);
        }
    }

    @Override
    @SuppressWarnings("deprecation")
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        final Tag tag = intent.getParcelableExtra(NfcAdapter.EXTRA_TAG);
        if (tag == null) {
            return;
        }
        if (reading && System.currentTimeMillis() - readingAt <= WRITE_WINDOW_MS) {
            reading = false;
            new Thread(() -> read(tag)).start();
            return;
        }
        final byte[] data = pending;
        if (data == null || System.currentTimeMillis() - pendingAt > WRITE_WINDOW_MS) {
            pending = null;
            status("info", "Tag seen, but nothing is waiting. Press Write tag or Read tag first.");
            return;
        }
        new Thread(() -> write(tag, data)).start();           // NFC I/O must stay off the UI thread
    }

    private void write(Tag tag, byte[] data) {
        MifareClassic mfc = MifareClassic.get(tag);
        if (mfc == null) {
            status("error", "That is not a MIFARE Classic tag.");
            return;
        }
        try {
            mfc.connect();
            boolean ok = mfc.authenticateSectorWithKeyA(BLOCK_SECTOR, MifareClassic.KEY_DEFAULT)
                    || mfc.authenticateSectorWithKeyA(BLOCK_SECTOR, KEY_VENDOR);
            if (!ok) {
                status("error", "The tag's keys are not the factory ones, so it was left alone.");
                return;
            }
            int block = mfc.sectorToBlock(BLOCK_SECTOR);
            mfc.writeBlock(block, data);
            byte[] back = mfc.readBlock(block);
            if (!Arrays.equals(back, data)) {
                status("error", "Written, but reading it back gave something different. Try again.");
                return;
            }
            pending = null;
            status("ok", hex(back).substring(0, 6) + " (read back from the tag)");
        } catch (Exception e) {
            status("error", "Could not write: " + e.getMessage() + ". Hold the tag steady against the back of the phone and try again.");
        } finally {
            try {
                mfc.close();
            } catch (Exception ignored) {
            }
        }
    }

    private void read(Tag tag) {
        MifareClassic mfc = MifareClassic.get(tag);
        if (mfc == null) {
            readResult(null, null, "That is not a MIFARE Classic tag.");
            return;
        }
        try {
            mfc.connect();
            boolean ok = mfc.authenticateSectorWithKeyA(BLOCK_SECTOR, MifareClassic.KEY_DEFAULT)
                    || mfc.authenticateSectorWithKeyA(BLOCK_SECTOR, KEY_VENDOR);
            if (!ok) {
                readResult(hex(tag.getId()), null, "The tag's keys are not the factory ones, so it can't be read here.");
                return;
            }
            byte[] block = mfc.readBlock(mfc.sectorToBlock(BLOCK_SECTOR));
            readResult(hex(tag.getId()), hex(block), "");
        } catch (Exception e) {
            readResult(null, null, "Could not read: " + e.getMessage() + ". Hold the tag steady against the back of the phone and try again.");
        } finally {
            try {
                mfc.close();
            } catch (Exception ignored) {
            }
        }
    }

    private static String hex(byte[] b) {
        StringBuilder sb = new StringBuilder();
        for (byte x : b) {
            sb.append(String.format("%02X", x));
        }
        return sb.toString();
    }

    /** Buzz and toast, so a write or read is felt even when the page is out of sight. */
    @SuppressWarnings("deprecation")
    private void feedback(final boolean ok, final String message) {
        runOnUiThread(() -> {
            Toast.makeText(this, message, Toast.LENGTH_LONG).show();
            Vibrator v = (Vibrator) getSystemService(Context.VIBRATOR_SERVICE);
            if (v != null && v.hasVibrator()) {
                if (ok) {
                    v.vibrate(150);
                } else {
                    v.vibrate(new long[]{0, 120, 100, 120, 100, 120}, -1);
                }
            }
        });
    }

    /** window.onTagRead(uid, block4Hex, error): block4Hex is null if it could not be read. */
    private void readResult(final String uid, final String block, final String error) {
        feedback(block != null, block != null ? "Read " + block.substring(0, 6) : error);
        runOnUiThread(() -> web.evaluateJavascript("window.onTagRead && window.onTagRead("
                + JSONObject.quote(uid == null ? "" : uid) + ","
                + (block == null ? "null" : JSONObject.quote(block)) + ","
                + JSONObject.quote(error) + ")", null));
    }

    /** Tell the page what happened: window.onTagStatus(state, message). */
    private void status(final String state, final String message) {
        if (state.equals("ok")) {
            feedback(true, "Tag written: " + message);
        } else if (state.equals("error")) {
            feedback(false, message);
        }
        runOnUiThread(() -> web.evaluateJavascript("window.onTagStatus && window.onTagStatus("
                + JSONObject.quote(state) + "," + JSONObject.quote(message) + ")", null));
    }

    /** What the SpoolSwitch page can call as Android.xxx(). */
    private class Bridge {
        @JavascriptInterface
        public boolean canWrite() {
            return nfc != null && nfc.isEnabled();
        }

        /** hex: 32 characters, the 16 bytes for block 4. Waits for a tag to be held to the phone. */
        @JavascriptInterface
        public void writeTag(String hex) {
            if (hex == null || !hex.matches("[0-9A-Fa-f]{32}")) {
                status("error", "Not a 16-byte value.");
                return;
            }
            if (nfc == null || !nfc.isEnabled()) {
                status("error", "NFC is off. Turn it on in the phone's settings.");
                return;
            }
            byte[] b = new byte[16];
            for (int i = 0; i < 16; i++) {
                b[i] = (byte) Integer.parseInt(hex.substring(2 * i, 2 * i + 2), 16);
            }
            reading = false;
            pendingAt = System.currentTimeMillis();
            pending = b;
            status("waiting", "Hold the tag to the back of the phone.");
        }

        /** Waits for a tag, then calls window.onTagRead with what block 4 holds. */
        @JavascriptInterface
        public void readTag() {
            if (nfc == null || !nfc.isEnabled()) {
                status("error", "NFC is off. Turn it on in the phone's settings.");
                return;
            }
            pending = null;
            readingAt = System.currentTimeMillis();
            reading = true;
            status("waiting", "Hold the tag to the back of the phone.");
        }

        @JavascriptInterface
        public void cancel() {
            pending = null;
            reading = false;
        }
    }
}
