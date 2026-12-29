// Reads a BIQU AJAX TD1S over USB serial in the browser (Web Serial), and works out the middle of several readings.
// The sensor shows up as USB E4B2:0045 and sends text lines; a measurement has the TD in its 5th field and the color in its 6th
// ("18745663328,,,,0.7,243539"), as AJAX's own Moonraker component reads it. Other lines ("clearScreen") are for its display.
// It needs no start command (seen on a real one, 2026-12-29).
const TD1S = (() => {
  const USB = {usbVendorId: 0xE4B2, usbProductId: 0x0045};

  function parse(line) {
    const p = line.split(',').map(x => x.trim());
    if (p.length < 6 || !/^\d+(\.\d+)?$/.test(p[4])) return null;
    const color = p[5].replace(/^#/, '').toUpperCase();
    return /^[0-9A-F]{6}$/.test(color) && +p[4] > 0 ? {td: +p[4], color} : null;
  }

  const mid = list => { const s = [...list].sort((a, b) => a - b), n = s.length; return n % 2 ? s[(n - 1) / 2] : (s[n / 2 - 1] + s[n / 2]) / 2; };
  // The median, so one reading that went wrong doesn't pull the result along.
  function middle(readings) {
    if (!readings.length) return null;
    const part = i => mid(readings.map(r => parseInt(r.color.slice(i, i + 2), 16)));
    return {td: Math.round(mid(readings.map(r => r.td)) * 100) / 100,
      color: [0, 2, 4].map(i => Math.round(part(i)).toString(16).padStart(2, '0')).join('').toUpperCase()};
  }

  let port = null, reader = null, closing = false;
  // on: {state(text, connected, error), line(text), reading({td, color})}
  async function open(p, on) {
    if (port) return;
    port = p; closing = false;
    let rest = '', why = '';
    try {
      await p.open({baudRate: 115200});
      try { await p.setSignals({dataTerminalReady: true, requestToSend: true}); } catch (e) {}   // some boards stay silent without it
      on.state('Connected. Push the filament into the sensor.', true);
      const text = new TextDecoder();
      while (p.readable && !closing) {
        reader = p.readable.getReader();
        try {
          for (;;) {
            const {value, done} = await reader.read();
            if (done) break;
            rest += text.decode(value, {stream: true});
            const lines = rest.split(/\r\n|\n|\r/);
            rest = lines.pop().slice(-500);
            for (const l of lines.map(x => x.trim()).filter(Boolean)) { on.line(l); const r = parse(l); if (r) on.reading(r); }
          }
        } catch (e) { if (e.name === 'NetworkError') throw e; }      // a garbled byte: go on reading. Unplugged: stop.
        finally { reader.releaseLock(); reader = null; }
      }
    } catch (e) { why = e.name === 'NetworkError' && /open/i.test(e.message) ? 'open' : closing ? '' : 'gone'; }
    try { await p.close(); } catch (e) {}
    port = null;
    on.state(why === 'open' ? 'The browser found the sensor but can\'t open it.' : why ? 'The sensor was unplugged.' : 'Not connected.', false, why);
  }
  async function close() { closing = true; if (reader) try { await reader.cancel(); } catch (e) {} }

  return {USB, parse, middle, open, close, connected: () => !!port};
})();
