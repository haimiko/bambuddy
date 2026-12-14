/**
 * Tests for the recording player's speed control: native playback rates up
 * to 16x, and frame skipping above that.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { screen, fireEvent } from '@testing-library/react';
import { render } from '../utils';
import { RecordingPlayerModal } from '../../components/RecordingPlayerModal';
import type { Recording } from '../../api/client';

const rec = {
  id: 'p1-20260101-120000-video-abc123',
  printer_id: 1,
  printer_name: 'Test Printer',
  kind: 'video',
  status: 'completed',
  started_at: '2026-01-01T12:00:00Z',
} as Recording;

function video(): HTMLVideoElement {
  const el = document.querySelector('video');
  if (!el) throw new Error('no video element');
  return el;
}

describe('RecordingPlayerModal', () => {
  let frames: FrameRequestCallback[];

  beforeEach(() => {
    vi.mocked(localStorage.getItem).mockReturnValue(null);
    vi.mocked(localStorage.setItem).mockClear();
    frames = [];
    vi.spyOn(window, 'requestAnimationFrame').mockImplementation((cb) => {
      frames.push(cb);
      return frames.length;
    });
    vi.spyOn(window, 'cancelAnimationFrame').mockImplementation(() => {});
  });

  afterEach(() => {
    vi.mocked(window.requestAnimationFrame).mockRestore();
    vi.mocked(window.cancelAnimationFrame).mockRestore();
    vi.mocked(localStorage.getItem).mockReset();
  });

  it('plays up to 16x at the native playback rate and remembers the choice', () => {
    render(<RecordingPlayerModal rec={rec} title="Benchy" onClose={() => {}} />);
    const select = screen.getByLabelText('Playback speed') as HTMLSelectElement;
    expect(select.value).toBe('1');

    fireEvent.change(select, { target: { value: '8' } });

    expect(video().playbackRate).toBe(8);
    expect(localStorage.setItem).toHaveBeenCalledWith('recordingPlaybackSpeed', '8');
    expect(frames).toHaveLength(0);
  });

  it('skips frames above 16x by seeking ahead while the video plays', () => {
    render(<RecordingPlayerModal rec={rec} title="Benchy" onClose={() => {}} />);
    const el = video();
    Object.defineProperty(el, 'paused', { configurable: true, get: () => false });
    Object.defineProperty(el, 'duration', { configurable: true, get: () => 600 });

    fireEvent.change(screen.getByLabelText('Playback speed'), { target: { value: '64' } });
    expect(el.playbackRate).toBe(1);

    // One frame 100 ms after the loop started: 63 extra seconds per second of
    // playback means a jump of 6.3 s.
    const start = frames.length;
    expect(start).toBeGreaterThan(0);
    const now = performance.now();
    frames[start - 1](now + 100);
    expect(el.currentTime).toBeGreaterThan(5);
    expect(el.currentTime).toBeLessThan(8);
  });

  it('starts at the remembered speed', () => {
    vi.mocked(localStorage.getItem).mockImplementation((key) => (key === 'recordingPlaybackSpeed' ? '128' : null));
    render(<RecordingPlayerModal rec={rec} title="Benchy" onClose={() => {}} />);
    expect((screen.getByLabelText('Playback speed') as HTMLSelectElement).value).toBe('128');
  });
});
