import { useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  Clapperboard,
  Download,
  Film,
  HardDrive,
  Loader2,
  Pencil,
  Play,
  Square,
  Timer,
  Trash2,
  Video,
  X,
  AlertTriangle,
} from 'lucide-react';
import { api, type Recording, type RecordingKind } from '../api/client';
import { ConfirmModal } from '../components/ConfirmModal';
import { formatBytes, formatDuration } from '../utils/recordingFormat';
import { useToast } from '../contexts/ToastContext';

function formatDate(iso: string | null): string {
  if (!iso) return '-';
  const d = new Date(iso);
  return isNaN(d.getTime()) ? iso : d.toLocaleString();
}

function recordingTitle(rec: Recording): string {
  return rec.extra?.title || rec.print_name || rec.printer_name;
}

export function RecordingsPage() {
  const { t } = useTranslation();
  const { showToast } = useToast();
  const queryClient = useQueryClient();
  const [printerFilter, setPrinterFilter] = useState<number | ''>('');
  const [kindFilter, setKindFilter] = useState<RecordingKind | ''>('');
  const [playing, setPlaying] = useState<Recording | null>(null);
  const [deleting, setDeleting] = useState<Recording | null>(null);
  const [renaming, setRenaming] = useState<Recording | null>(null);
  const [newTitle, setNewTitle] = useState('');

  const { data, isLoading } = useQuery({
    queryKey: ['recordings'],
    queryFn: () => api.getRecordings(),
    refetchInterval: (query) =>
      query.state.data?.recordings.some((r) => r.status === 'recording' || r.status === 'finalizing') ? 3000 : 15000,
  });
  const { data: printers } = useQuery({ queryKey: ['printers'], queryFn: api.getPrinters });

  const invalidate = () => {
    queryClient.invalidateQueries({ queryKey: ['recordings'] });
    queryClient.invalidateQueries({ queryKey: ['recordings-active'] });
  };

  const stopMutation = useMutation({
    mutationFn: (rec: Recording) => api.stopRecording(rec.id),
    onSuccess: () => {
      showToast(t('recordings.toast.stopped'));
      invalidate();
    },
    onError: (e: Error) => showToast(e.message, 'error'),
  });
  const deleteMutation = useMutation({
    mutationFn: (rec: Recording) => api.deleteRecording(rec.id),
    onSuccess: () => {
      showToast(t('recordings.toast.deleted'));
      setDeleting(null);
      invalidate();
    },
    onError: (e: Error) => showToast(e.message, 'error'),
  });
  const renameMutation = useMutation({
    mutationFn: ({ rec, title }: { rec: Recording; title: string }) => api.renameRecording(rec.id, title || null),
    onSuccess: () => {
      setRenaming(null);
      invalidate();
    },
    onError: (e: Error) => showToast(e.message, 'error'),
  });

  const all = useMemo(() => data?.recordings ?? [], [data]);
  const filtered = useMemo(
    () =>
      all.filter(
        (r) => (printerFilter === '' || r.printer_id === printerFilter) && (kindFilter === '' || r.kind === kindFilter),
      ),
    [all, printerFilter, kindFilter],
  );
  const active = filtered.filter((r) => r.status === 'recording');
  const finished = filtered.filter((r) => r.status !== 'recording');

  const printerOptions = useMemo(() => {
    const map = new Map<number, string>();
    printers?.forEach((p) => map.set(p.id, p.name));
    all.forEach((r) => !map.has(r.printer_id) && map.set(r.printer_id, r.printer_name));
    return [...map.entries()].sort((a, b) => a[1].localeCompare(b[1]));
  }, [printers, all]);

  const select =
    'px-3 py-1.5 bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded text-sm text-white focus:outline-none focus:border-bambu-green';

  return (
    <div className="p-4 md:p-8">
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4 mb-6">
        <div>
          <h1 className="text-2xl font-bold text-white flex items-center gap-3">
            <Clapperboard className="w-7 h-7 text-bambu-green" />
            {t('recordings.title')}
          </h1>
          <p className="text-sm text-bambu-gray mt-1">{t('recordings.subtitle')}</p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <select
            className={select}
            value={printerFilter}
            onChange={(e) => setPrinterFilter(e.target.value === '' ? '' : Number(e.target.value))}
            aria-label={t('recordings.filterPrinter')}
          >
            <option value="">{t('recordings.allPrinters')}</option>
            {printerOptions.map(([id, name]) => (
              <option key={id} value={id}>
                {name}
              </option>
            ))}
          </select>
          <select
            className={select}
            value={kindFilter}
            onChange={(e) => setKindFilter(e.target.value as RecordingKind | '')}
            aria-label={t('recordings.filterKind')}
          >
            <option value="">{t('recordings.allKinds')}</option>
            <option value="video">{t('recordings.kind.video')}</option>
            <option value="timelapse">{t('recordings.kind.timelapse')}</option>
          </select>
          {data?.disk && (
            <span className="flex items-center gap-1.5 text-xs text-bambu-gray ml-1" title={t('recordings.diskTooltip')}>
              <HardDrive className="w-4 h-4" />
              {t('recordings.disk', { used: formatBytes(data.disk.used_bytes), free: formatBytes(data.disk.free_bytes) })}
            </span>
          )}
        </div>
      </div>

      {isLoading && (
        <div className="flex justify-center py-16">
          <Loader2 className="w-8 h-8 text-bambu-gray animate-spin" />
        </div>
      )}

      {active.length > 0 && (
        <section className="mb-8">
          <h2 className="text-sm font-semibold uppercase tracking-wide text-bambu-gray mb-3">{t('recordings.inProgress')}</h2>
          <div className="space-y-2">
            {active.map((rec) => (
              <ActiveRow
                key={rec.id}
                rec={rec}
                stopping={stopMutation.isPending && stopMutation.variables?.id === rec.id}
                onStop={() => stopMutation.mutate(rec)}
              />
            ))}
          </div>
        </section>
      )}

      {!isLoading && finished.length === 0 && active.length === 0 && (
        <div className="text-center py-16 text-bambu-gray">
          <Film className="w-12 h-12 mx-auto mb-3 opacity-50" />
          <p className="text-white mb-1">{t('recordings.empty')}</p>
          <p className="text-sm">{t('recordings.emptyHint')}</p>
        </div>
      )}

      {finished.length > 0 && (
        <div className="grid gap-4 grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 2xl:grid-cols-4">
          {finished.map((rec) => (
            <RecordingCard
              key={rec.id}
              rec={rec}
              onPlay={() => setPlaying(rec)}
              onDelete={() => setDeleting(rec)}
              onRename={() => {
                setNewTitle(rec.extra?.title || '');
                setRenaming(rec);
              }}
            />
          ))}
        </div>
      )}

      {playing && <PlayerModal rec={playing} onClose={() => setPlaying(null)} />}

      {deleting && (
        <ConfirmModal
          title={t('recordings.deleteTitle')}
          message={t('recordings.deleteMessage', { name: recordingTitle(deleting), size: formatBytes(deleting.size_bytes) })}
          confirmText={t('common.delete')}
          variant="danger"
          isLoading={deleteMutation.isPending}
          onConfirm={() => deleteMutation.mutate(deleting)}
          onCancel={() => setDeleting(null)}
        />
      )}

      {renaming && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4" onClick={() => setRenaming(null)}>
          <div
            className="w-full max-w-md bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-lg p-5"
            onClick={(e) => e.stopPropagation()}
          >
            <h3 className="text-white font-medium mb-3">{t('recordings.renameTitle')}</h3>
            <input
              autoFocus
              value={newTitle}
              placeholder={renaming.print_name || renaming.printer_name}
              onChange={(e) => setNewTitle(e.target.value)}
              onKeyDown={(e) => e.key === 'Enter' && renameMutation.mutate({ rec: renaming, title: newTitle })}
              maxLength={200}
              className="w-full px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded text-white focus:outline-none focus:border-bambu-green"
            />
            <div className="flex justify-end gap-2 mt-4">
              <button onClick={() => setRenaming(null)} className="px-3 py-1.5 text-sm text-bambu-gray hover:text-white">
                {t('common.cancel')}
              </button>
              <button
                onClick={() => renameMutation.mutate({ rec: renaming, title: newTitle })}
                disabled={renameMutation.isPending}
                className="px-3 py-1.5 text-sm bg-bambu-green text-white rounded hover:bg-bambu-green/80 disabled:opacity-50"
              >
                {t('common.save')}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

function KindBadge({ kind }: { kind: RecordingKind }) {
  const { t } = useTranslation();
  return kind === 'video' ? (
    <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[11px] bg-red-500/20 text-red-300">
      <Video className="w-3 h-3" />
      {t('recordings.kind.video')}
    </span>
  ) : (
    <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[11px] bg-amber-500/20 text-amber-300">
      <Timer className="w-3 h-3" />
      {t('recordings.kind.timelapse')}
    </span>
  );
}

function captureDescription(rec: Recording, t: (k: string, o?: Record<string, unknown>) => string): string {
  if (rec.kind === 'video') return rec.source_fps ? t('recordings.liveAt', { fps: rec.source_fps }) : '';
  const every = rec.frame_skip
    ? t('recordings.everyNthFrame', { n: rec.frame_skip })
    : t('recordings.everyNSeconds', { n: rec.interval_seconds });
  return `${every} → ${rec.output_fps} fps`;
}

function ActiveRow({ rec, stopping, onStop }: { rec: Recording; stopping: boolean; onStop: () => void }) {
  const { t } = useTranslation();
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  const started = Date.parse(rec.started_at);
  const elapsed = isNaN(started) ? rec.elapsed_seconds : (now - started) / 1000;
  return (
    <div className="flex flex-wrap items-center gap-3 bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-lg px-4 py-3">
      <span className="relative flex h-3 w-3">
        <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-red-400 opacity-75" />
        <span className="relative inline-flex rounded-full h-3 w-3 bg-red-500" />
      </span>
      <KindBadge kind={rec.kind} />
      <div className="min-w-0 flex-1">
        <div className="text-white text-sm truncate">
          {rec.printer_name}
          {rec.print_name && <span className="text-bambu-gray"> · {rec.print_name}</span>}
        </div>
        <div className="text-xs text-bambu-gray">
          {captureDescription(rec, t)}
          {rec.stop_on_print_end && ` · ${t('recordings.stopsAtPrintEnd')}`}
        </div>
      </div>
      <div className="text-xs text-bambu-gray tabular-nums text-right">
        <div className="text-white text-sm">{formatDuration(elapsed)}</div>
        <div>
          {t('recordings.framesCount', { count: rec.frames })} · {formatBytes(rec.size_bytes)}
        </div>
      </div>
      {rec.connected === false && (
        <span className="flex items-center gap-1 text-xs text-orange-400">
          <AlertTriangle className="w-3.5 h-3.5" />
          {t('recordings.waitingForCamera')}
        </span>
      )}
      <button
        onClick={onStop}
        disabled={stopping}
        className="flex items-center gap-1.5 px-3 py-1.5 text-sm bg-red-600 text-white rounded hover:bg-red-500 disabled:opacity-50"
      >
        {stopping ? <Loader2 className="w-4 h-4 animate-spin" /> : <Square className="w-3.5 h-3.5 fill-current" />}
        {t('recordings.stop')}
      </button>
    </div>
  );
}

function RecordingCard({
  rec,
  onPlay,
  onDelete,
  onRename,
}: {
  rec: Recording;
  onPlay: () => void;
  onDelete: () => void;
  onRename: () => void;
}) {
  const { t } = useTranslation();
  const playable = rec.status !== 'finalizing' && rec.size_bytes > 0;
  return (
    <div className="bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-lg overflow-hidden flex flex-col">
      <button
        onClick={playable ? onPlay : undefined}
        disabled={!playable}
        className="relative aspect-video bg-black group"
        aria-label={t('recordings.play')}
      >
        {rec.has_thumbnail ? (
          <img
            src={api.getRecordingThumbnailUrl(rec.id, rec.ended_at ?? undefined)}
            alt=""
            loading="lazy"
            className="w-full h-full object-cover"
          />
        ) : (
          <div className="w-full h-full flex items-center justify-center">
            <Film className="w-10 h-10 text-bambu-dark-tertiary" />
          </div>
        )}
        {playable && (
          <span className="absolute inset-0 flex items-center justify-center bg-black/0 group-hover:bg-black/40 transition-colors">
            <Play className="w-12 h-12 text-white opacity-0 group-hover:opacity-100 transition-opacity fill-white/80" />
          </span>
        )}
        {rec.status === 'finalizing' && (
          <span className="absolute inset-0 flex items-center justify-center bg-black/60 text-white text-sm gap-2">
            <Loader2 className="w-4 h-4 animate-spin" />
            {t('recordings.finalizing')}
          </span>
        )}
        <span className="absolute bottom-2 right-2 px-1.5 py-0.5 rounded bg-black/70 text-white text-xs tabular-nums">
          {formatDuration(rec.duration_seconds)}
        </span>
        <span className="absolute top-2 left-2">
          <KindBadge kind={rec.kind} />
        </span>
      </button>
      <div className="p-3 flex-1 flex flex-col gap-1">
        <div className="text-white text-sm font-medium truncate" title={recordingTitle(rec)}>
          {recordingTitle(rec)}
        </div>
        <div className="text-xs text-bambu-gray truncate">
          {rec.printer_name} · {formatDate(rec.started_at)}
        </div>
        <div className="text-xs text-bambu-gray">
          {captureDescription(rec, t)}
          {rec.elapsed_seconds != null && ` · ${t('recordings.recordedFor', { duration: formatDuration(rec.elapsed_seconds) })}`}
        </div>
        {(rec.status === 'interrupted' || rec.status === 'failed' || rec.error) && (
          <div className={`text-xs ${rec.status === 'failed' ? 'text-red-400' : 'text-orange-400'} flex items-start gap-1`}>
            <AlertTriangle className="w-3.5 h-3.5 shrink-0 mt-px" />
            <span className="line-clamp-2">
              {rec.status === 'interrupted' ? t('recordings.interrupted') : rec.error || t('recordings.failed')}
            </span>
          </div>
        )}
        <div className="flex items-center justify-between mt-auto pt-2">
          <span className="text-xs text-bambu-gray">{formatBytes(rec.size_bytes)}</span>
          <div className="flex items-center gap-1">
            <button onClick={onRename} className="p-1.5 rounded hover:bg-bambu-dark-tertiary" title={t('recordings.rename')}>
              <Pencil className="w-4 h-4 text-bambu-gray" />
            </button>
            {playable && (
              <a
                href={api.getRecordingVideoUrl(rec.id, true)}
                className="p-1.5 rounded hover:bg-bambu-dark-tertiary"
                title={t('recordings.download')}
              >
                <Download className="w-4 h-4 text-bambu-gray" />
              </a>
            )}
            <button onClick={onDelete} className="p-1.5 rounded hover:bg-bambu-dark-tertiary" title={t('common.delete')}>
              <Trash2 className="w-4 h-4 text-red-400" />
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

function PlayerModal({ rec, onClose }: { rec: Recording; onClose: () => void }) {
  const { t } = useTranslation();
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && onClose();
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [onClose]);
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/80 p-4" onClick={onClose}>
      <div className="w-full max-w-5xl" onClick={(e) => e.stopPropagation()}>
        <div className="flex items-center justify-between mb-2 text-white">
          <div className="min-w-0">
            <div className="font-medium truncate">{recordingTitle(rec)}</div>
            <div className="text-xs text-bambu-gray">
              {rec.printer_name} · {formatDate(rec.started_at)}
            </div>
          </div>
          <div className="flex items-center gap-1">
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
          src={api.getRecordingVideoUrl(rec.id)}
          controls
          autoPlay
          playsInline
          className="w-full max-h-[80vh] bg-black rounded"
        />
      </div>
    </div>
  );
}
