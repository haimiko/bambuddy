import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { Circle, Square, Timer, Loader2, Film, X } from 'lucide-react';
import { api, type Recording, type StartRecordingRequest } from '../api/client';
import { useToast } from '../contexts/ToastContext';
import { useAuth } from '../contexts/AuthContext';
import { formatBytes, formatDuration } from '../utils/recordingFormat';

// Settings the timelapse dialog remembers between uses (per browser).
const STORAGE_KEY = 'recordingTimelapseSettings';

interface TimelapseSettings {
  mode: 'seconds' | 'frames';
  intervalSeconds: number;
  frameSkip: number;
  outputFps: number;
  stopOnPrintEnd: boolean;
}

const FALLBACK_SETTINGS: TimelapseSettings = {
  mode: 'seconds',
  intervalSeconds: 10,
  frameSkip: 150,
  outputFps: 30,
  stopOnPrintEnd: true,
};

function loadSettings(): TimelapseSettings {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (raw) return { ...FALLBACK_SETTINGS, ...JSON.parse(raw) };
  } catch {
    // ignore
  }
  return FALLBACK_SETTINGS;
}

interface RecordingControlsProps {
  printerId: number;
  /** Printer is currently printing: enables the "stop when the print ends" option by default. */
  printing?: boolean;
  /** Approximate frames per second the camera delivers, to explain the frame-skip option. */
  cameraFps?: number;
  /** Compact icon-only buttons (embedded viewer). */
  compact?: boolean;
}

export function RecordingControls({ printerId, printing = false, cameraFps, compact = false }: RecordingControlsProps) {
  const { t } = useTranslation();
  const { showToast } = useToast();
  const { hasPermission } = useAuth();
  const queryClient = useQueryClient();
  const canRecord = hasPermission('camera:view');
  const [showTimelapse, setShowTimelapse] = useState(false);
  const timelapseBtnRef = useRef<HTMLButtonElement>(null);
  const [now, setNow] = useState(Date.now());

  const { data: active } = useQuery({
    queryKey: ['recordings-active', printerId],
    queryFn: () => api.getActiveRecordings(printerId),
    refetchInterval: 3000,
    enabled: printerId > 0 && canRecord,
  });

  const video = active?.find((r) => r.kind === 'video' && r.status === 'recording');
  const timelapse = active?.find((r) => r.kind === 'timelapse' && r.status === 'recording');

  // Tick the elapsed counters between polls.
  useEffect(() => {
    if (!video && !timelapse) return;
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [video, timelapse]);

  const invalidate = () => {
    queryClient.invalidateQueries({ queryKey: ['recordings-active'] });
    queryClient.invalidateQueries({ queryKey: ['recordings'] });
  };

  const startMutation = useMutation({
    mutationFn: (body: StartRecordingRequest) => api.startRecording(printerId, body),
    onSuccess: (rec) => {
      showToast(rec.kind === 'video' ? t('recordings.toast.videoStarted') : t('recordings.toast.timelapseStarted'));
      invalidate();
    },
    onError: (e: Error) => showToast(e.message || t('recordings.toast.startFailed'), 'error'),
  });

  const stopMutation = useMutation({
    mutationFn: (rec: Recording) => api.stopRecording(rec.id),
    onSuccess: (rec) => {
      showToast(t('recordings.toast.saved', { size: formatBytes(rec.size_bytes) }));
      invalidate();
    },
    onError: (e: Error) => showToast(e.message || t('recordings.toast.stopFailed'), 'error'),
  });

  if (!canRecord) return null;

  const elapsed = (rec: Recording) => {
    const started = Date.parse(rec.started_at);
    return isNaN(started) ? rec.elapsed_seconds : (now - started) / 1000;
  };

  const busy = startMutation.isPending || stopMutation.isPending;
  const btn = 'flex items-center gap-1.5 px-2 py-1 rounded text-xs transition-colors disabled:opacity-50';

  return (
    <div className="relative flex items-center gap-1">
      {/* Live video recording */}
      {video ? (
        <button
          onClick={() => stopMutation.mutate(video)}
          disabled={busy}
          className={`${btn} bg-red-600/90 hover:bg-red-600 text-white`}
          title={t('recordings.stopVideo')}
        >
          {stopMutation.isPending && stopMutation.variables?.id === video.id ? (
            <Loader2 className="w-3.5 h-3.5 animate-spin" />
          ) : (
            <Square className="w-3 h-3 fill-current" />
          )}
          <span className="tabular-nums">{formatDuration(elapsed(video))}</span>
          {video.connected === false && <span title={t('recordings.waitingForCamera')}>⚠</span>}
        </button>
      ) : (
        <button
          // Started during a print, the video stops and saves when the print ends;
          // otherwise it runs until stopped.
          onClick={() => startMutation.mutate({ kind: 'video', stop_on_print_end: printing })}
          disabled={busy}
          className={`${btn} text-bambu-gray hover:text-white hover:bg-bambu-dark-tertiary`}
          title={printing ? t('recordings.startVideoTooltipPrinting') : t('recordings.startVideoTooltip')}
        >
          <Circle className="w-3.5 h-3.5 text-red-500 fill-red-500" />
          {!compact && <span>{t('recordings.record')}</span>}
        </button>
      )}

      {/* Timelapse */}
      {timelapse ? (
        <button
          onClick={() => stopMutation.mutate(timelapse)}
          disabled={busy}
          className={`${btn} bg-amber-600/90 hover:bg-amber-600 text-white`}
          title={t('recordings.stopTimelapse', { frames: timelapse.frames })}
        >
          {stopMutation.isPending && stopMutation.variables?.id === timelapse.id ? (
            <Loader2 className="w-3.5 h-3.5 animate-spin" />
          ) : (
            <Square className="w-3 h-3 fill-current" />
          )}
          <Timer className="w-3.5 h-3.5" />
          <span className="tabular-nums">{timelapse.frames}</span>
        </button>
      ) : (
        <button
          ref={timelapseBtnRef}
          onClick={() => setShowTimelapse((v) => !v)}
          disabled={busy}
          className={`${btn} text-bambu-gray hover:text-white hover:bg-bambu-dark-tertiary ${showTimelapse ? 'bg-bambu-dark-tertiary text-white' : ''}`}
          title={t('recordings.startTimelapseTooltip')}
        >
          <Timer className="w-3.5 h-3.5" />
          {!compact && <span>{t('recordings.timelapse')}</span>}
        </button>
      )}

      {showTimelapse && !timelapse && (
        <TimelapsePopover
          anchor={timelapseBtnRef}
          printing={printing}
          cameraFps={cameraFps}
          pending={startMutation.isPending}
          onClose={() => setShowTimelapse(false)}
          onStart={(body) =>
            startMutation.mutate(body, { onSuccess: () => setShowTimelapse(false) })
          }
        />
      )}
    </div>
  );
}

const POPOVER_WIDTH = 320;
const POPOVER_MARGIN = 8;

function TimelapsePopover({
  anchor,
  printing,
  cameraFps,
  pending,
  onClose,
  onStart,
}: {
  anchor: React.RefObject<HTMLButtonElement | null>;
  printing: boolean;
  cameraFps?: number;
  pending: boolean;
  onClose: () => void;
  onStart: (body: StartRecordingRequest) => void;
}) {
  const { t } = useTranslation();
  const ref = useRef<HTMLDivElement>(null);
  // Rendered in a portal with fixed positioning: the small embedded viewer
  // clips its overflow, so a popover inside it was cut off.
  const [pos, setPos] = useState<{ top: number; left: number } | null>(null);
  useLayoutEffect(() => {
    const place = () => {
      const btn = anchor.current?.getBoundingClientRect();
      if (!btn) return;
      const height = ref.current?.offsetHeight ?? 420;
      const left = Math.min(
        Math.max(btn.right - POPOVER_WIDTH, POPOVER_MARGIN),
        window.innerWidth - POPOVER_WIDTH - POPOVER_MARGIN,
      );
      let top = btn.bottom + POPOVER_MARGIN;
      if (top + height > window.innerHeight - POPOVER_MARGIN) {
        top = Math.max(POPOVER_MARGIN, Math.min(btn.top - height - POPOVER_MARGIN, window.innerHeight - height - POPOVER_MARGIN));
      }
      setPos({ top, left: Math.max(POPOVER_MARGIN, left) });
    };
    place();
    window.addEventListener('resize', place);
    window.addEventListener('scroll', place, true);
    return () => {
      window.removeEventListener('resize', place);
      window.removeEventListener('scroll', place, true);
    };
  }, [anchor]);
  const [settings, setSettings] = useState<TimelapseSettings>(() => ({ ...loadSettings(), stopOnPrintEnd: printing }));
  const { data: defaults } = useQuery({ queryKey: ['recording-defaults'], queryFn: api.getRecordingDefaults, staleTime: Infinity });

  useEffect(() => {
    const onDown = (e: MouseEvent) => {
      const target = e.target as Node;
      if (anchor.current?.contains(target)) return; // the toggle button handles itself
      if (ref.current && !ref.current.contains(target)) onClose();
    };
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && onClose();
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [onClose, anchor]);

  const update = (patch: Partial<TimelapseSettings>) => setSettings((s) => ({ ...s, ...patch }));

  // Seconds of real time per captured frame, for the estimate.
  const fps = cameraFps && cameraFps > 0 ? cameraFps : 15;
  const secondsPerFrame = settings.mode === 'seconds' ? settings.intervalSeconds : settings.frameSkip / fps;
  const speedup = settings.outputFps * secondsPerFrame;
  const estimate = useMemo(
    () => [1, 3, 8].map((hours) => ({ hours, seconds: (hours * 3600) / Math.max(speedup, 0.001) })),
    [speedup],
  );

  const minInterval = defaults?.min_interval_seconds ?? 0.5;
  const maxInterval = defaults?.max_interval_seconds ?? 3600;
  const maxSkip = defaults?.max_frame_skip ?? 10000;
  const valid =
    settings.outputFps >= 1 &&
    settings.outputFps <= 60 &&
    (settings.mode === 'seconds'
      ? settings.intervalSeconds >= minInterval && settings.intervalSeconds <= maxInterval
      : Number.isInteger(settings.frameSkip) && settings.frameSkip >= 1 && settings.frameSkip <= maxSkip);

  const start = () => {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(settings));
    onStart({
      kind: 'timelapse',
      interval_seconds: settings.mode === 'seconds' ? settings.intervalSeconds : null,
      frame_skip: settings.mode === 'frames' ? settings.frameSkip : null,
      output_fps: settings.outputFps,
      stop_on_print_end: settings.stopOnPrintEnd,
    });
  };

  const resetDefaults = () =>
    update({
      mode: 'seconds',
      intervalSeconds: defaults?.interval_seconds ?? 10,
      outputFps: defaults?.output_fps ?? 30,
    });

  const input =
    'w-24 px-2 py-1 bg-bambu-dark border border-bambu-dark-tertiary rounded text-white text-sm focus:outline-none focus:border-bambu-green';

  return createPortal(
    <div
      ref={ref}
      // Keep clicks here from reaching the embedded viewer's drag handling
      // (React bubbles portal events to the component tree).
      onMouseDown={(e) => e.stopPropagation()}
      onTouchStart={(e) => e.stopPropagation()}
      style={{ top: pos?.top ?? -9999, left: pos?.left ?? -9999, width: POPOVER_WIDTH }}
      className="no-drag fixed z-[1000] bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-lg shadow-xl p-4 text-sm text-white"
    >
      <div className="flex items-center justify-between mb-3">
        <h3 className="font-medium flex items-center gap-2">
          <Timer className="w-4 h-4 text-amber-400" />
          {t('recordings.timelapseSettings')}
        </h3>
        <button onClick={onClose} className="p-1 hover:bg-bambu-dark-tertiary rounded" aria-label={t('common.close')}>
          <X className="w-4 h-4 text-bambu-gray" />
        </button>
      </div>

      <div className="flex bg-bambu-dark rounded p-0.5 mb-3">
        {(['seconds', 'frames'] as const).map((mode) => (
          <button
            key={mode}
            onClick={() => update({ mode })}
            className={`flex-1 px-2 py-1 text-xs rounded ${settings.mode === mode ? 'bg-bambu-green text-white' : 'text-bambu-gray hover:text-white'}`}
          >
            {mode === 'seconds' ? t('recordings.byTime') : t('recordings.byFrames')}
          </button>
        ))}
      </div>

      {settings.mode === 'seconds' ? (
        <label className="flex items-center justify-between gap-2 mb-2">
          <span className="text-bambu-gray">{t('recordings.captureEvery')}</span>
          <span className="flex items-center gap-1.5">
            <input
              type="number"
              min={minInterval}
              max={maxInterval}
              step={0.5}
              value={settings.intervalSeconds}
              onChange={(e) => update({ intervalSeconds: parseFloat(e.target.value) })}
              className={input}
            />
            <span className="text-bambu-gray w-8">{t('recordings.secondsShort')}</span>
          </span>
        </label>
      ) : (
        <label className="flex items-center justify-between gap-2 mb-2">
          <span className="text-bambu-gray">{t('recordings.keepOneFrameOf')}</span>
          <span className="flex items-center gap-1.5">
            <input
              type="number"
              min={1}
              max={maxSkip}
              step={1}
              value={settings.frameSkip}
              onChange={(e) => update({ frameSkip: parseInt(e.target.value, 10) })}
              className={input}
            />
            <span className="text-bambu-gray w-8">{t('recordings.framesShort')}</span>
          </span>
        </label>
      )}
      {settings.mode === 'frames' && (
        <p className="text-xs text-bambu-gray mb-2">
          {t('recordings.frameSkipHint', { fps, seconds: secondsPerFrame.toFixed(1) })}
        </p>
      )}

      <label className="flex items-center justify-between gap-2 mb-3">
        <span className="text-bambu-gray">{t('recordings.playbackFps')}</span>
        <span className="flex items-center gap-1.5">
          <input
            type="number"
            min={1}
            max={60}
            step={1}
            value={settings.outputFps}
            onChange={(e) => update({ outputFps: parseInt(e.target.value, 10) })}
            className={input}
          />
          <span className="text-bambu-gray w-8">fps</span>
        </span>
      </label>

      <label className="flex items-center gap-2 mb-3 cursor-pointer">
        <input
          type="checkbox"
          checked={settings.stopOnPrintEnd}
          onChange={(e) => update({ stopOnPrintEnd: e.target.checked })}
          className="accent-bambu-green"
        />
        <span>{t('recordings.stopOnPrintEnd')}</span>
      </label>

      <div className="bg-bambu-dark rounded p-2 mb-3 text-xs text-bambu-gray">
        <div className="mb-1">
          {t('recordings.speedup', { speedup: Math.round(speedup) })}
        </div>
        <div className="flex justify-between">
          {estimate.map(({ hours, seconds }) => (
            <span key={hours}>
              {t('recordings.estimate', { hours, duration: formatDuration(seconds) })}
            </span>
          ))}
        </div>
      </div>

      <div className="flex items-center justify-between">
        <button onClick={resetDefaults} className="text-xs text-bambu-gray hover:text-white underline">
          {t('recordings.useDefaults')}
        </button>
        <button
          onClick={start}
          disabled={!valid || pending}
          className="flex items-center gap-1.5 px-3 py-1.5 bg-bambu-green text-white rounded hover:bg-bambu-green/80 disabled:opacity-50"
        >
          {pending ? <Loader2 className="w-4 h-4 animate-spin" /> : <Film className="w-4 h-4" />}
          {t('recordings.startTimelapse')}
        </button>
      </div>
      <p className="text-[11px] text-bambu-gray mt-3">{t('recordings.backgroundNote')}</p>
    </div>,
    document.body,
  );
}
