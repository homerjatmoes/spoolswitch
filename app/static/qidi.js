// Exact color, or the closest of the printer's 24 (the older format). Kept on this device, for the Tags and RFID pages.
let exact = true;
try { exact = localStorage.getItem('spoolswitch.qidiFormat') !== 'old'; } catch (e) {}
const setExact = on => { exact = on; try { localStorage.setItem('spoolswitch.qidiFormat', on ? 'exact' : 'old'); } catch (e) {} };
// Block 4 of a QIDI tag, without the zeros that follow. In the exact format byte 2 is 10 + the number of colors.
function qidiValue(block) {
  const [l, n, k] = [0, 2, 4].map(i => parseInt(block.slice(i, i + 2), 16)), end = 6 + 6 * (k - 16);
  return l >= 0x41 && l <= 0x5A && n <= 99 && k > 16 && k <= 20 && /^0*$/.test(block.slice(end)) ? block.slice(0, end).toUpperCase() : block.slice(0, 6).toUpperCase();
}
function qidiHolds(value) {
  if (value.length > 6) {
    const id = String.fromCharCode(parseInt(value.slice(0, 2), 16)) + String(parseInt(value.slice(2, 4), 16)).padStart(2, '0');
    const m = Object.keys(cfg.codes).find(k => cfg.codes[k] === value.slice(0, 4));
    return `${m ? cfg.materials[m] : 'material QF' + id}, color ${value.slice(6).match(/.{6}/g).map(c => '#' + c).join(', ')}`;
  }
  const [m, c, v] = [0, 2, 4].map(i => parseInt(value.slice(i, i + 2), 16));
  return `${cfg.materials[m] || 'material ' + m}, color #${cfg.colors[c] || '?'}` + (cfg.materials[m] && cfg.colors[c] && v < 16 ? '' : " (the printer can't read this tag)");
}
