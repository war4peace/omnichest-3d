// The 3D view's color box: a color wheel with its brightness, a hex code, how opaque
// the color is, and a search in the Filament Manager's filaments, nearest color first.
// viewer.js opens one beside the view when a color's square is pressed, and is told of
// every color picked, as it is picked. It holds no color of the model itself.

const HEX = /^#?([0-9a-f]{6})$/i;
const WHEEL_PIXELS = 360;       // drawn at twice the size it is shown at
const DIMMEST_WHEEL = 0.15;     // a black wheel would show no colors to press
const MARK_RADIUS = 9;
const ASK_AFTER_MS = 200;       // a pause in typing or dragging

function hsvToHex(hue, saturation, value) {
  const channel = (n) => {
    const k = (n + hue / 60) % 6;
    return Math.round(255 * (value - value * saturation * Math.max(0, Math.min(k, 4 - k, 1))));
  };
  return `#${[5, 3, 1].map((n) => channel(n).toString(16).padStart(2, '0')).join('')}`.toUpperCase();
}

// Hue in degrees, saturation and value 0 to 1. A gray has no hue of its
// own and keeps `hue`, so the mark does not jump as a color fades.
function hexToHsv(code, hue = 0) {
  const [r, g, b] = [1, 3, 5].map((at) => parseInt(code.slice(at, at + 2), 16) / 255);
  const most = Math.max(r, g, b);
  const spread = most - Math.min(r, g, b);
  if (!spread) return [hue, 0, most];
  const sixth = most === r ? ((g - b) / spread + 6) % 6 : most === g ? (b - r) / spread + 2 : (r - g) / spread + 4;
  return [60 * sixth, spread / most, most];
}

function element(tag, properties = {}, ...children) {
  const made = Object.assign(document.createElement(tag), properties);
  made.append(...children);
  return made;
}

// A square in a color, over a checkerboard where light passes through it.
export function paintSquare(square, code, opacity = 1) {
  const alpha = Math.round(opacity * 255).toString(16).padStart(2, '0');
  square.classList.toggle('is-translucent', opacity < 1);
  if (opacity < 1) square.style.setProperty('--seen', `${code}${alpha}`);
  else square.style.background = code;
}

function percent(opacity) {
  return `${Math.round(opacity * 100)}%`;
}

export class ColourPicker {
  // onPick({ code, name, filament, opacity }): a color was picked,
  // `filament` its id in Spoolman or null. onOpacity(opacity): the color
  // shown was made as opaque, 0.1 to 1. onFile(): back to the file's color. onSave(name):
  // resolves to nothing, or throws what to say; null for a file that has no templates.
  // onClose(): the box went.
  constructor({ onPick, onOpacity, onFile, onSave, onClose }) {
    this.onPick = onPick;
    this.onClose = onClose;
    this.hue = 0;
    this.saturation = 0;
    this.value = 1;
    this.read = false;  // Spoolman is read once, as the box opens

    this.wheel = element('canvas', { className: 'viewer-picker-wheel', width: WHEEL_PIXELS, height: WHEEL_PIXELS });
    this.wheel.setAttribute('role', 'img');
    this.wheel.setAttribute('aria-label', 'Color wheel');
    this.brightness = element('input', { type: 'range', min: 0, max: 100, autocomplete: 'off' });
    this.opacity = element('input', { type: 'range', min: 10, max: 100, step: 5, autocomplete: 'off' });
    this.opacitySaid = element('output', { className: 'meta viewer-picker-opacity' });
    this.hex = element('input', {
      type: 'text', className: 'viewer-picker-hex', maxLength: 7, spellcheck: false, autocomplete: 'off',
    });
    this.search = element('input', {
      type: 'search', placeholder: 'Search your Filament Manager', autocomplete: 'off',
    });
    this.search.setAttribute('aria-label', 'Search your Filament Manager');
    this.said = element('p', { className: 'meta', hidden: true });
    this.list = element('ul', { className: 'viewer-picker-filaments' });
    this.name = element('input', { type: 'text', maxLength: 200, placeholder: 'Optional', autocomplete: 'off' });
    this.saveButton = element('button', { type: 'submit', textContent: 'Save as template' });
    this.saveSaid = element('p', { className: 'viewer-picker-said', hidden: true });
    this.saveSaid.setAttribute('role', 'status');
    const close = element('button', { type: 'button', className: 'modal-close', innerHTML: '&times;' });
    close.setAttribute('aria-label', 'Close the color box');
    const file = element('button', { type: 'button', className: 'viewer-picker-file', textContent: 'Back to the file’s color' });
    const form = element(
      'form', { className: 'viewer-picker-save' },
      element('label', {}, 'Template name: ', this.name), this.saveButton, this.saveSaid,
    );
    form.hidden = !onSave;
    this.element = element(
      'div', { className: 'viewer-picker' },
      element('div', { className: 'viewer-picker-head' }, element('span', { textContent: 'Pick a color' }), close),
      this.wheel,
      element('label', {}, 'Brightness: ', this.brightness),
      element('label', {}, 'Opacity: ', this.opacity, this.opacitySaid),
      element('label', {}, 'Hex code: ', this.hex),
      this.search, this.said, this.list, file, form,
    );
    this.element.setAttribute('role', 'dialog');
    this.element.setAttribute('aria-label', 'Pick a color');

    close.addEventListener('click', () => this.close());
    file.addEventListener('click', () => onFile());
    this.wheel.addEventListener('pointerdown', (event) => {
      this.wheel.setPointerCapture(event.pointerId);
      this._pickAt(event);
    });
    this.wheel.addEventListener('pointermove', (event) => { if (event.buttons) this._pickAt(event); });
    this.brightness.addEventListener('input', () => {
      this.value = this.brightness.value / 100;
      this._picked(hsvToHex(this.hue, this.saturation, this.value), { placed: true });
    });
    this.opacity.addEventListener('input', () => {
      this._setOpacity(this.opacity.value / 100);
      this._say('');
      onOpacity(this.seen);
    });
    this.hex.addEventListener('input', () => {
      const typed = HEX.exec(this.hex.value.trim());
      if (typed) this._picked(`#${typed[1].toUpperCase()}`, { typing: true });
    });
    // What was typed and is no code goes back to the color shown.
    this.hex.addEventListener('change', () => { this.hex.value = this.code; });
    this.search.addEventListener('input', () => this._askSoon());
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      this.saveButton.disabled = true;
      try {
        await onSave(this.name.value.trim());
        this.name.value = '';
        this._say('Saved as a template.');
      } catch (error) {
        this.saveButton.disabled = false;
        this._say(error.message, true);
      }
    });
    // Escape closes this box, not the window the view is in. Before that
    // window's own listener, which is on the document too.
    this._onKey = (event) => {
      if (event.key !== 'Escape') return;
      event.stopPropagation();
      this.close();
    };
    document.addEventListener('keydown', this._onKey, true);
  }

  // The color the view draws now: a square was pressed, or the Colors box
  // changed under this one. `saveable` when the colors shown are picked.
  show(code, opacity, saveable) {
    this._set(code);
    this._setOpacity(opacity);
    this.setSaveable(saveable);
    this._ask();
  }

  setSaveable(saveable) {
    this.saveButton.disabled = !saveable;
  }

  close() {
    document.removeEventListener('keydown', this._onKey, true);
    clearTimeout(this._waiting);
    if (this._asked) this._asked.abort();
    this.element.remove();
    this.onClose();
  }

  _say(words, wrong = false) {
    this.saveSaid.textContent = words;
    this.saveSaid.classList.toggle('is-error', wrong);
    this.saveSaid.hidden = !words;
  }

  _set(code, { typing = false } = {}) {
    this.code = code.toUpperCase();
    [this.hue, this.saturation, this.value] = hexToHsv(this.code, this.hue);
    this.brightness.value = Math.round(this.value * 100);
    if (!typing) this.hex.value = this.code;
    this._drawWheel();
  }

  _setOpacity(opacity) {
    this.seen = opacity;
    this.opacity.value = Math.round(opacity * 100);
    this.opacitySaid.textContent = percent(opacity);
  }

  // A color with no filament behind it: the hex code's, or one `placed` on
  // the wheel or by its brightness. A place is truer than the code rounded
  // from it, and black has none, so the place is kept. It stays as opaque as
  // the slider says.
  _picked(code, { typing = false, placed = false } = {}) {
    if (placed) {
      this.code = code;
      this.brightness.value = Math.round(this.value * 100);
      this.hex.value = code;
      this._drawWheel();
    } else {
      this._set(code, { typing });
    }
    this._say('');
    this.onPick({ code, name: 'No filament', filament: null, opacity: this.seen });
    this._askSoon();
  }

  _pickAt(event) {
    const box = this.wheel.getBoundingClientRect();
    const x = event.clientX - box.left - box.width / 2;
    const y = event.clientY - box.top - box.height / 2;
    this.hue = ((Math.atan2(y, x) * 180) / Math.PI + 360) % 360;
    this.saturation = Math.min(1, Math.hypot(x, y) / (box.width / 2 - MARK_RADIUS / 2));
    if (this.value < 0.02) this.value = 1;  // from black, every place on the wheel is black
    this._picked(hsvToHex(this.hue, this.saturation, this.value), { placed: true });
  }

  _drawWheel() {
    const context = this.wheel.getContext('2d');
    const radius = WHEEL_PIXELS / 2;
    if (this._drawnAt !== this.value) {
      this._drawnAt = this.value;
      this._disc = context.createImageData(WHEEL_PIXELS, WHEEL_PIXELS);
      const shown = Math.max(this.value, DIMMEST_WHEEL);
      for (let row = 0; row < WHEEL_PIXELS; row++) {
        for (let column = 0; column < WHEEL_PIXELS; column++) {
          const x = column - radius;
          const y = row - radius;
          const out = Math.hypot(x, y) / radius;
          if (out > 1) continue;
          const hue = ((Math.atan2(y, x) * 180) / Math.PI + 360) % 360;
          const at = (row * WHEEL_PIXELS + column) * 4;
          for (const [index, n] of [5, 3, 1].entries()) {
            const k = (n + hue / 60) % 6;
            this._disc.data[at + index] = 255 * (shown - shown * out * Math.max(0, Math.min(k, 4 - k, 1)));
          }
          this._disc.data[at + 3] = 255 * Math.min(1, (1 - out) * radius);
        }
      }
    }
    context.putImageData(this._disc, 0, 0);
    const angle = (this.hue * Math.PI) / 180;
    const reach = this.saturation * (radius - MARK_RADIUS);
    context.beginPath();
    context.arc(radius + Math.cos(angle) * reach, radius + Math.sin(angle) * reach, MARK_RADIUS, 0, 2 * Math.PI);
    context.lineWidth = 5;
    context.strokeStyle = '#000';
    context.stroke();
    context.lineWidth = 3;
    context.strokeStyle = '#fff';
    context.stroke();
  }

  _askSoon() {
    clearTimeout(this._waiting);
    this._waiting = setTimeout(() => this._ask(), ASK_AFTER_MS);
  }

  // The filaments nearest to the color, of those the words typed name. The
  // server knows how far two colors look (colour_difference.py).
  async _ask() {
    clearTimeout(this._waiting);
    if (this._asked) this._asked.abort();
    const asked = new AbortController();
    this._asked = asked;
    const query = new URLSearchParams({ code: this.code, q: this.search.value.trim() });
    if (this.read) query.set('read', '1');
    let answer;
    try {
      const response = await fetch(`/filaments/near?${query}`, { signal: asked.signal });
      if (!response.ok) throw new Error(String(response.status));
      answer = await response.json();
    } catch (error) {
      if (error.name !== 'AbortError') this._list({ said: 'The filaments could not be read.', count: 0, filaments: [] });
      return;
    }
    if (asked.signal.aborted) return;
    this.read = true;
    this._list(answer);
  }

  _list({ said, count, filaments }) {
    const more = count > filaments.length ? `The nearest ${filaments.length} of ${count}.` : '';
    this.said.textContent = [said, more].filter(Boolean).join(' ');
    this.said.hidden = !this.said.textContent;
    // Nothing to search in, rather than nothing found.
    const none = !count && !this.search.value.trim();
    this.search.hidden = none;
    this.list.hidden = none;
    this.list.replaceChildren(...filaments.map((filament) => {
      const square = element('span', { className: 'colour-swatch' });
      const { codes, opacity } = filament;
      if (codes.length === 1) paintSquare(square, codes[0], opacity);
      else square.style.background = `linear-gradient(90deg, ${codes.join(', ')})`;
      if (opacity < 1) square.title = `${percent(opacity)} opacity`;
      const button = element(
        'button', { type: 'button' }, square,
        element('span', { textContent: filament.name }),
        element('span', { className: 'meta', textContent: filament.empty ? `${filament.material}, empty` : filament.material }),
      );
      button.addEventListener('click', () => {
        for (const other of this.list.querySelectorAll('[aria-pressed]')) other.removeAttribute('aria-pressed');
        button.setAttribute('aria-pressed', 'true');
        this._set(codes[0]);
        this._setOpacity(opacity);
        this._say('');
        this.onPick({ code: codes[0], name: filament.name, filament: filament.id, opacity });
      });
      return element('li', {}, button);
    }));
    if (!filaments.length) this.list.append(element('li', { className: 'meta', textContent: 'No filament matches.' }));
  }
}
