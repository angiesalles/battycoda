import { describe, it, expect, beforeEach } from 'vitest';
import { SegmentDisplay } from './segment_display.js';

describe('SegmentDisplay label column', () => {
  beforeEach(() => {
    document.body.innerHTML = '<table><tbody id="segments-list"></tbody></table>';
  });

  it('shows labels as text and leaves unlabeled segments empty', () => {
    const display = new SegmentDisplay('segment-waveform', true);
    display.renderSegmentsList([
      { id: 1, onset: 0, offset: 0.01, label: '<img src=x>' },
      { id: 2, onset: 0.02, offset: 0.03 },
    ]);
    const cells = [...document.querySelectorAll('#segments-list tr')].map((row) => row.children[3]);
    expect(cells.map((cell) => cell.textContent)).toEqual(['<img src=x>', '']);
    expect(document.querySelector('img')).toBeNull();
  });
});
