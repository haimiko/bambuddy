import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Download, Gauge, X } from 'lucide-react';
import { api, type Recording } from '../api/client';

// Speeds the browser plays itself. Chrome caps playbackRate at 16.
const NATIVE_SPEEDS = [1, 2, 4, 8, 16];
// Faster speeds skip frames: the player jumps ahead while the video plays.
const SKIP_SPEEDS = [32, 64, 128, 256];
const MAX_NATIVE = NATIVE_SPEEDS[NATIVE_SPEEDS.length - 1];
const SPEED_KEY = 'recordingPlaybackSpeed';

function loadSpeed(): number {
  const saved = Number(localStorage.getItem(SPEED_KEY));
  return [...NATIVE_SPEEDS, ...SKIP_SPEEDS].includes(saved) ? saved : 1;
}

function formatDate(iso: string | null): string {
  if (!iso) return '-';
  const d = new Date(iso);
  return isNaN(d.getTime()) ? iso : d.toLocaleString();
}

/**
 * Plays `speed`x faster by skipping frames: while the video plays at 1x,
 * each animation frame seeks ahead by the time the extra speed covers.
 * The next jump waits for the previous seek, so a slow decoder skips more
 * frames instead of falling behind.
 */
function useFrameSkip(video: HTMLVideoElement | null, speed: number) {
  useEffect(() => {
    if (!video) return;
    if (speed <= MAX_NATIVE) {
      video.playbackRate = speed;
      return;
    }
    video.playbackRate = 1;
    let last = performance.now();
    let raf = 0;
    const tick = (now: number) => {
      if (video.paused || video.ended) {
        last = now;
      } else if (!video.seeking) {
        const dt = (now - last) / 1000;
        last = now;
        const duration = Number.isFinite(video.duration) ? video.duration : Infinity;
        video.currentTime = Math.min(video.currentTime + (speed - 1) * dt, duration);
      }
      raf = requestAnimationFrame(tick);
    };
    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
  }, [video, speed]);
}

export function RecordingPlayerModal({
  rec,
  title,
  onClose,
}: {
  rec: Recording;
  title: string;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const [video, setVideo] = useState<HTMLVideoElement | null>(null);
  const [speed, setSpeed] = useState(loadSpeed);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && onClose();
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [onClose]);

  useFrameSkip(video, speed);

  const changeSpeed = (value: number) => {
    setSpeed(value);
    localStorage.setItem(SPEED_KEY, String(value));
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/80 p-4" onClick={onClose}>
      <div className="w-full max-w-5xl" onClick={(e) => e.stopPropagation()}>
        <div className="flex items-center justify-between gap-2 mb-2 text-white">
          <div className="min-w-0">
            <div className="font-medium truncate">{title}</div>
            <div className="text-xs text-bambu-gray">
              {rec.printer_name} · {formatDate(rec.started_at)}
            </div>
          </div>
          <div className="flex items-center gap-1 shrink-0">
            <label
              className="flex items-center gap-1.5 px-2 py-1 rounded text-sm hover:bg-white/10"
              title={t('recordings.skipFramesHint', { max: MAX_NATIVE })}
            >
              <Gauge className="w-4 h-4" />
              <span className="sr-only">{t('recordings.playbackSpeed')}</span>
              <select
                value={speed}
                onChange={(e) => changeSpeed(Number(e.target.value))}
                aria-label={t('recordings.playbackSpeed')}
                className="bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded px-1.5 py-0.5 text-sm text-white"
              >
                <optgroup label={t('recordings.playbackSpeed')}>
                  {NATIVE_SPEEDS.map((s) => (
                    <option key={s} value={s}>
                      {s}×
                    </option>
                  ))}
                </optgroup>
                <optgroup label={t('recordings.skipFrames')}>
                  {SKIP_SPEEDS.map((s) => (
                    <option key={s} value={s}>
                      {s}×
                    </option>
                  ))}
                </optgroup>
              </select>
            </label>
            <a
              href={api.getRecordingVideoUrl(rec.id, true)}
              className="p-2 rounded hover:bg-white/10"
              title={t('recordings.download')}
            >
              <Download className="w-5 h-5" />
            </a>
            <button onClick={onClose} className="p-2 rounded hover:bg-white/10" aria-label={t('common.close')}>
              <X className="w-5 h-5" />
            </button>
          </div>
        </div>
        <video
          ref={setVideo}
          src={api.getRecordingVideoUrl(rec.id)}
          controls
          autoPlay
          playsInline
          // The browser resets playbackRate when a new source loads.
          onLoadedMetadata={(e) => {
            e.currentTarget.playbackRate = speed <= MAX_NATIVE ? speed : 1;
          }}
          className="w-full max-h-[80vh] bg-black rounded"
        />
      </div>
    </div>
  );
}
