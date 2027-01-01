// Reads QR codes with the camera, for the Slots and Spools pages. Needs jsQR.js for browsers without a reader of their own.
// Small 3DFP labels have dense QR codes: ask for a high-res stream, read the framed center at full resolution
// (alternating with the whole frame), try inverted codes too, and offer zoom where the camera supports it.
//   const cam = Camera(host, {hint, found: text => ..., paused: () => bool, changed: on => ...});  cam.start(); cam.stop(); cam.say(text)
function Camera(host, opts) {
  if (!document.getElementById('camCss')) {
    const css = document.createElement('style'); css.id = 'camCss';
    css.textContent = `.cam{margin:8px 0;position:relative;border-radius:12px;overflow:hidden;background:#000}.cam[hidden],.camzoom[hidden]{display:none!important}
.cam video{width:100%;display:block;max-height:46vh;object-fit:cover}
.cam i{position:absolute;inset:18% 18%;border:2px solid rgba(255,255,255,.7);border-radius:12px;pointer-events:none}
.camzoom{display:flex;gap:8px;align-items:center;margin:4px 0;color:var(--dim);font-size:13px}.camzoom input{flex:1;padding:0}
.cammsg{color:var(--dim);font-size:13px;margin:4px 0}`;
    document.head.append(css);
  }
  host.innerHTML = '<div class="cam" hidden><video playsinline muted></video><i></i></div><label class="camzoom" hidden>Zoom<input type="range"></label><div class="cammsg" role="status"></div>';
  const [box, zoomRow, msg] = host.children, v = box.firstChild, zoom = zoomRow.querySelector('input');
  let stream = null, detector = null, raf = 0, run = 0;               // run: which start is the current one
  const say = text => { msg.textContent = text; };
  async function start() {
    stop();
    if (!window.isSecureContext) return say('Camera needs HTTPS. Open this page through your HTTPS address (PUBLIC_URL), or use the lists below.');
    if (!navigator.mediaDevices?.getUserMedia) return say('This browser has no camera access.');
    const mine = ++run;
    let got;
    try {
      got = await navigator.mediaDevices.getUserMedia({audio: false, video: {
        facingMode: {ideal: 'environment'}, width: {ideal: 1920}, height: {ideal: 1080}}});
    } catch (e) { return say('Camera blocked: ' + e.message); }
    if (mine !== run) { got.getTracks().forEach(t => t.stop()); return; }   // stopped while the browser was asking
    stream = got;
    const track = stream.getVideoTracks()[0];
    const caps = track.getCapabilities ? track.getCapabilities() : {};
    try { if (caps.focusMode && caps.focusMode.includes('continuous')) await track.applyConstraints({advanced: [{focusMode: 'continuous'}]}); } catch (e) {}
    zoomRow.hidden = !(caps.zoom && caps.zoom.max > caps.zoom.min);
    if (!zoomRow.hidden) {
      zoom.min = caps.zoom.min; zoom.max = Math.min(caps.zoom.max, caps.zoom.min * 5); zoom.step = caps.zoom.step || 0.1;
      zoom.value = Math.min(zoom.max, caps.zoom.min * 2);
      const apply = () => track.applyConstraints({advanced: [{zoom: +zoom.value}]}).catch(() => {});
      zoom.oninput = apply; apply();
    }
    if (mine !== run) return;
    box.hidden = false; v.srcObject = stream;
    try { await v.play(); } catch (e) { if (mine === run) { stop(); say('Camera stopped: ' + e.message); } return; }
    if (mine !== run) return;
    say(opts.hint); opts.changed(true);
    if ('BarcodeDetector' in window) { try { detector = new BarcodeDetector({formats: ['qr_code']}); } catch (e) { detector = null; } }
    const cv = document.createElement('canvas'), ctx = cv.getContext('2d', {willReadFrequently: true});
    let tick = 0, busy = false;
    const paused = () => opts.paused && opts.paused();
    const found = text => { if (mine !== run || paused()) return; opts.found(text); };
    const grab = (crop, maxSide) => {
      const w = v.videoWidth, h = v.videoHeight;
      const sx = crop ? w * 0.18 : 0, sy = crop ? h * 0.18 : 0, sw = crop ? w * 0.64 : w, sh = crop ? h * 0.64 : h;
      const sc = Math.min(1, maxSide / Math.max(sw, sh));
      cv.width = Math.round(sw * sc); cv.height = Math.round(sh * sc);
      ctx.imageSmoothingEnabled = true; ctx.imageSmoothingQuality = 'high';
      ctx.drawImage(v, sx, sy, sw, sh, 0, 0, cv.width, cv.height);
      return cv;
    };
    const loop = async () => {
      if (mine !== run) return;
      if (v.readyState >= 2 && !busy && !paused() && (++tick % 2 === 0)) {
        busy = true;
        const crop = (tick / 2) % 2 === 1;   // alternate: framed center at full res / whole frame
        try {
          if (detector) {
            const codes = await detector.detect(crop ? grab(true, 1400) : v);
            const vals = [...new Set(codes.map(c => c.rawValue))];
            if (vals.length > 1) say('Several labels in view: move closer to just one.');
            else if (vals.length) found(vals[0]);
          } else {
            const c = grab(crop, crop ? 1400 : 800);   // center crop of a 1080p frame stays at full res
            const img = ctx.getImageData(0, 0, c.width, c.height);
            const r = jsQR(img.data, img.width, img.height, {inversionAttempts: crop ? 'attemptBoth' : 'dontInvert'});
            if (r && r.data) found(r.data);
          }
        } catch (e) {}
        busy = false;
      }
      raf = requestAnimationFrame(loop);
    };
    loop();
  }
  function stop() {
    run++; cancelAnimationFrame(raf);
    if (stream) stream.getTracks().forEach(t => t.stop());
    stream = null; v.srcObject = null; box.hidden = zoomRow.hidden = true; say(''); opts.changed(false);
  }
  return {start, stop, say, get on() { return !!stream; }};
}
