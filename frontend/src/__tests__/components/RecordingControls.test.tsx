/**
 * Tests for the camera recording controls (server-side video and timelapse).
 *
 * The API client is mocked, so the tests check what the controls send and
 * how they reflect an active recording, not the recorder itself.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, waitFor, fireEvent } from '@testing-library/react';
import { render } from '../utils';
import { RecordingControls } from '../../components/RecordingControls';
import { api, type Recording } from '../../api/client';

function activeRecording(overrides: Partial<Recording> = {}): Recording {
  return {
    id: 'p1-20260101-120000-video-abc123',
    printer_id: 1,
    printer_name: 'Test Printer',
    kind: 'video',
    status: 'recording',
    started_at: new Date().toISOString(),
    ended_at: null,
    duration_seconds: null,
    elapsed_seconds: 5,
    frames: 150,
    size_bytes: 0,
    source_fps: 30,
    output_fps: 30,
    interval_seconds: null,
    frame_skip: null,
    stop_on_print_end: false,
    print_name: null,
    stop_reason: null,
    error: null,
    has_thumbnail: false,
    extra: {},
    connected: true,
    ...overrides,
  } as Recording;
}

describe('RecordingControls', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    localStorage.removeItem('recordingTimelapseSettings');
  });

  it('starts a full video recording on the server', async () => {
    vi.spyOn(api, 'getActiveRecordings').mockResolvedValue([]);
    const start = vi.spyOn(api, 'startRecording').mockResolvedValue(activeRecording());

    render(<RecordingControls printerId={1} />);
    fireEvent.click(await screen.findByText('Record'));

    await waitFor(() => expect(start).toHaveBeenCalledWith(1, { kind: 'video', stop_on_print_end: false }));
  });

  it('stops a video started during a print when the print ends', async () => {
    vi.spyOn(api, 'getActiveRecordings').mockResolvedValue([]);
    const start = vi.spyOn(api, 'startRecording').mockResolvedValue(activeRecording({ stop_on_print_end: true }));

    render(<RecordingControls printerId={1} printing />);
    const record = await screen.findByText('Record');
    expect(record.closest('button')?.title).toMatch(/until the print finishes/);
    fireEvent.click(record);

    await waitFor(() => expect(start).toHaveBeenCalledWith(1, { kind: 'video', stop_on_print_end: true }));
  });

  it('opens timelapse settings with the recommended defaults and starts one', async () => {
    vi.spyOn(api, 'getActiveRecordings').mockResolvedValue([]);
    const start = vi
      .spyOn(api, 'startRecording')
      .mockResolvedValue(activeRecording({ kind: 'timelapse', interval_seconds: 10 }));

    render(<RecordingControls printerId={1} printing />);
    fireEvent.click(await screen.findByText('Timelapse'));
    fireEvent.click(await screen.findByText('Start timelapse'));

    await waitFor(() => expect(start).toHaveBeenCalledTimes(1));
    const [printerId, body] = start.mock.calls[0];
    expect(printerId).toBe(1);
    expect(body).toMatchObject({ kind: 'timelapse', interval_seconds: 10, output_fps: 30, stop_on_print_end: true });
    expect(body.frame_skip ?? null).toBeNull();
  });

  it('shows a stop button while a recording runs and stops it', async () => {
    const rec = activeRecording();
    vi.spyOn(api, 'getActiveRecordings').mockResolvedValue([rec]);
    const stop = vi.spyOn(api, 'stopRecording').mockResolvedValue({ ...rec, status: 'completed', size_bytes: 2048 });

    render(<RecordingControls printerId={1} />);
    const stopButton = await screen.findByTitle('Stop recording and save');
    fireEvent.click(stopButton);

    await waitFor(() => expect(stop).toHaveBeenCalledWith(rec.id));
  });
});
